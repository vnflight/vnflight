"""Real CLI processes against isolated HTTP slots; no native processes killed."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from vnflight.lib import ClientState
from vnflight.bridge import GameState
from vnflight.credentials import Credential, CredentialBinding, new_session, update_session, build_child_env, write_private_document
from vnflight.session_runtime import _credential_document, _operator_admin_path


@pytest.fixture
def slots(tmp_path):
    entered, release = threading.Event(), threading.Event()
    records = [{'slot_id': n, 'game_id': 'fixture%d' % n,
                'reservation_id': 'generation%d' % n, 'game_launch_id': 'generation%d' % n, 'status': 'connected'}
               for n in (1, 2)]
    posts = []
    slot_reads = []
    game = GameState()
    game.push_event({'type': 'context', 'context': 'in_game'})
    game.set_pending_request({'type': 'choice_request', 'id': 'choice', 'choices': ['Continue']})

    class Endpoint(BaseHTTPRequestHandler):
        def reply(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            if self.path == '/status':
                self.reply({'credential_model': 1, 'bridge_launch_id': 'concurrency-bridge'})
                return
            if self.path.startswith('/reservations/'):
                identity = self.path.rsplit('/', 1)[-1]
                match = next((row for row in records if row['game_launch_id'] == identity), None)
                snapshot = dict(match, state='claimed') if match is not None else None
                slot_reads.append(time.monotonic())
                if snapshot is None:
                    self.reply({'error': 'ended'}, 403)
                else:
                    self.reply(snapshot)
                return
            if self.path.startswith('/slots'):
                self.reply({'slots': records})
                slot_reads.append(time.monotonic())
                return
            if self.path.startswith('/1/state') and not release.is_set():
                entered.set()
                release.wait(20)
            # Even after stop, an old in-flight response can finish. The
            # writer must not republish this response over stop's checkpoint.
            since = int(parse_qs(urlsplit(self.path).query).get('since', ['0'])[0])
            self.reply(game.get_state(since))

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            posts.append((self.path, json.loads(body or '{}')))
            if self.path.startswith('/slots/free/'):
                slot_id = int(self.path.rsplit('/', 1)[-1])
                records[:] = [s for s in records if s['slot_id'] != slot_id]
            self.reply({'success': True})

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / 'src'),
               VNFLIGHT_DATA_DIR=str(tmp_path), PYTHONIOENCODING='utf-8')
    url = 'http://127.0.0.1:%d' % server.server_port
    binding = CredentialBinding(url, 'concurrency-bridge')
    document = new_session(binding, "agent")
    for n in (1, 2):
        document['reservations']['generation%d' % n] = dict(
            game_id='fixture%d' % n, slot_id=n, slot_token='slot-secret-%d' % n, status='claimed')
    document['active_reservation'] = 'generation1'
    session_file = tmp_path / 'sessions' / 'concurrency.json'
    update_session(session_file, lambda _: None, initial=document)
    write_private_document(_operator_admin_path(tmp_path, binding),
                           _credential_document(Credential('admin', binding, 'operator-admin')))
    child_env = build_child_env(env, kind='agent', data_dir=tmp_path, session_file=session_file)
    children = []

    def start(slot, *verb, alias=False):
        bridge = url.replace('127.0.0.1', 'localhost') + '/' if alias else url
        command = [sys.executable, '-m', 'vnflight.cli', '--bridge', bridge, '--json']
        if slot is not None:
            command += ['--slot', str(slot)]
        process_env = child_env
        if 'reset' in verb:
            process_env = dict(env, VNFLIGHT_SESSION_ENVELOPE=str(session_file))
            process_env.pop('VNFLIGHT_PRINCIPAL', None)
        child = subprocess.Popen(command + list(verb), env=process_env, cwd=tmp_path,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding='utf-8')
        children.append(child)
        return child

    def wait_entered(child):
        # Process startup is setup, not the concurrency behavior under test.
        # Detect an early failure immediately and retain a generous bounded guard
        # for cold Windows interpreters under full-suite load.
        deadline = time.monotonic() + 30
        while not entered.wait(.05):
            if child.poll() is not None:
                out, err = child.communicate()
                pytest.fail("CLI exited before reaching state: " + out + err)
            assert time.monotonic() < deadline, "CLI never reached the state route"

    def finish(child, expected=0):
        out, err = child.communicate(timeout=30)
        assert child.returncode == expected, out + err
        return out

    try:
        yield SimpleNamespace(start=start, finish=finish, entered=entered,
                              release=release, wait_entered=wait_entered, url=url, directory=tmp_path,
                              posts=posts, records=records, slot_reads=slot_reads, binding=binding)
    finally:
        release.set()
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_different_slots_progress_during_wait(slots):
    owner = slots.start(1, 'wait', '--timeout', '10')
    slots.wait_entered(owner)
    slots.finish(slots.start(2, 'state'))
    assert owner.poll() is None
    slots.release.set()
    slots.finish(owner)
    state = ClientState(str(slots.directory))
    def has_slot_cursor(slot):  # rows are per session: <bridge>/<slot>#<session>
        return any(state.has_cursor(key) for key in state.data
                   if key == slots.url + slot or key.startswith(slots.url + slot + '#'))
    assert has_slot_cursor('/1')
    assert has_slot_cursor('/2')


def test_bare_stop_refuses_without_contacting_any_slot(slots):
    output = slots.finish(slots.start(None, 'stop'), expected=1)
    assert 'Specify a game or --slot' in output
    assert slots.posts == [] and len(slots.records) == 2


def test_named_reserved_stop_quits_and_frees_that_slot_only(slots):
    slots.finish(slots.start(2, 'stop'))
    assert any(path == '/2/command' and body.get('name') == 'quit' for path, body in slots.posts)
    assert any(path == '/slots/free/2' for path, _ in slots.posts)
    assert [s['slot_id'] for s in slots.records] == [1]


def test_stop_with_explicit_credential_file_uses_the_selected_binding(slots):
    path = slots.directory / 'sessions' / 'slot-two.json'
    credential = Credential('slot', CredentialBinding(slots.url, 'concurrency-bridge', 'generation2', 2), 'slot-secret-2')
    write_private_document(path, _credential_document(credential))
    slots.finish(slots.start(2, '--slot-token-file', str(path), 'stop'))
    assert any(path == '/2/command' and body.get('name') == 'quit' for path, body in slots.posts)


def test_launch_admission_does_not_lock_other_slots(slots):
    owner = slots.start(1, 'wait', '--timeout', '10')
    slots.wait_entered(owner)
    output = slots.finish(slots.start(None, 'launch', 'nonexistent-fixture'), expected=1)
    assert 'continuation' not in output.lower()
    assert owner.poll() is None
    slots.release.set()
    slots.finish(owner)


def test_same_slot_game_and_url_alias_wait_then_resume(slots):
    owner = slots.start(1, 'wait', '--timeout', '1')
    slots.wait_entered(owner)
    contender = slots.start('fixture1', 'state', alias=True)
    time.sleep(.4)
    assert contender.poll() is None, contender.communicate()
    slots.release.set()
    slots.finish(owner)
    slots.finish(contender)


@pytest.mark.parametrize('target', [1, 2])
def test_stop_bypasses_wait_and_fences_stopped_slot_checkpoint(slots, target):
    seed = ClientState(str(slots.directory))
    seed.set_cursor(slots.url + '/1', 99)
    seed.set_deferred_events(slots.url + '/1', [{'type': 'narration', 'text': 'held'}])
    seed.save()
    owner = slots.start(1, 'wait', '--timeout', '10')
    slots.wait_entered(owner)
    slots.finish(slots.start(target, 'stop', alias=True))
    assert owner.poll() is None
    assert any(path == '/slots/free/%d' % target for path, _ in slots.posts)
    slots.release.set()
    out, err = owner.communicate(timeout=30)
    assert owner.returncode == (1 if target == 1 else 0), out + err
    json.loads(out)  # One JSON document; a fenced checkpoint is a stderr note.
    if target == 1:
        assert 'invalidated by stop' in err
        state = ClientState(str(slots.directory))
        assert state.get_cursor(slots.url + '/1') == 0
        assert state.get_deferred_events(slots.url + '/1') == []


def test_bridge_reset_waits_for_all_slot_consumers(slots):
    owner = slots.start(1, 'wait', '--timeout', '1')
    slots.wait_entered(owner)
    reset = slots.start(None, 'reset', '--bridge')
    time.sleep(.4)
    assert reset.poll() is None, reset.communicate()
    assert not slots.posts
    slots.release.set()
    slots.finish(owner)
    slots.finish(reset)
    assert any(path == '/reset' for path, _ in slots.posts)
    assert not ClientState(str(slots.directory)).has_cursor(slots.url + '/1')


def test_slot_replacement_while_queued_refuses_before_story_read(slots):
    owner = slots.start(1, 'wait', '--timeout', '1')
    slots.wait_entered(owner)
    before = len(slots.slot_reads)
    contender = slots.start('fixture1', 'state')
    # Bound sessions require one reservation probe before taking the lock.
    deadline = time.monotonic() + 30
    while len(slots.slot_reads) < before + 1:
        assert time.monotonic() < deadline
        assert contender.poll() is None, contender.communicate()
        time.sleep(.01)
    assert contender.poll() is None, contender.communicate()
    slots.records[0]['game_launch_id'] = 'replacement'
    slots.release.set()
    slots.finish(owner)
    # The selected reservation is gone: the bridge's own refusal, not a slot change.
    out = slots.finish(contender, expected=1)
    assert '"error": "ended"' in out and 'Selected slot changed' not in out


def test_lock_wait_is_bounded_and_global_operation_excludes_new_slots(tmp_path):
    first, second = ClientState(str(tmp_path)), ClientState(str(tmp_path))
    with first.invocation('http://localhost:1/'):
        start = time.monotonic()
        with pytest.raises(RuntimeError, match='timed out'):
            with second.invocation('http://127.0.0.1:1', slot='2', timeout=.1):
                pytest.fail('global operation admitted a new slot')
        assert .08 <= time.monotonic() - start < 1
    with second.invocation('http://127.0.0.1:1', slot='2', timeout=.1):
        pass


@pytest.mark.parametrize("explicit", [False, True])
def test_launch_wait_uses_the_returned_slot(slots, monkeypatch, explicit):
    import sys
    from vnflight import cli
    slots.release.set()
    argv = ["vnflight", "--bridge", slots.url,
            "--session-file", str(slots.directory / "sessions/concurrency.json")]
    if explicit:
        argv += ["--slot", "1"]
    argv += ["launch", "fixture2", "--wait", "--timeout", "3"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(slots.directory))
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(slots.directory))

    def started(*args, runtime_factory, **kw):
        runtime_factory().mutate(lambda d: d.update(active_reservation="generation2"))
        return True, "Launched fixture2 on slot 2", 2

    monkeypatch.setattr(cli, "launch_game", started)
    got = []
    monkeypatch.setattr(cli, "_auto_apply_default_profile",
                        lambda a, s, cs: got.append(("profile", s.slot_prefix)))
    real_wait = cli._perform_wait

    def wait(session, *args, **kw):
        got.append(("wait", session.slot_prefix))
        return real_wait(session, *args, **kw)

    monkeypatch.setattr(cli, "_perform_wait", wait)
    cli.main()
    assert got == [("profile", "/2"), ("wait", "/2")]


@pytest.mark.parametrize("change", ["exited", "reregistered"])
def test_lock_recheck_compares_identity_only_across_processes(slots, change):
    slots.records[0].update(game_pid=4242, registered_at=100.0)
    owner = slots.start(1, "wait", "--timeout", "1")
    slots.wait_entered(owner)
    before = len(slots.slot_reads)
    contender = slots.start("fixture1", "state")
    deadline = time.monotonic() + 30
    while len(slots.slot_reads) < before + 1:
        assert time.monotonic() < deadline
        assert contender.poll() is None, contender.communicate()
        time.sleep(.01)
    if change == "exited":
        del slots.records[0]["game_pid"], slots.records[0]["registered_at"]
    else:
        slots.records[0].update(game_pid=4343, registered_at=200.0)
    slots.release.set()
    slots.finish(owner)
    if change == "exited":
        assert "Selected slot changed" not in slots.finish(contender)
    else:
        assert "Selected slot changed" in slots.finish(contender, expected=1)


@pytest.mark.parametrize("seed", ["plain", "session"])
def test_stop_fences_inflight_wait_with_session_scoped_row(slots, seed):
    from credential_helpers import cli_state_key_for

    session_file = Path(slots.directory) / "sessions" / "concurrency.json"
    env = build_child_env(dict(os.environ), kind="agent", data_dir=slots.directory, session_file=session_file)
    key = (
        slots.url + "/1"
        if seed == "plain"
        else cli_state_key_for(SimpleNamespace(bridge_url=slots.url, slot_prefix="/1"), env)
    )
    state = ClientState(str(slots.directory))
    state.set_cursor(key, 99)
    state.set_deferred_events(key, [{"type": "narration", "text": "held"}])
    state.save()
    owner = slots.start(1, "wait", "--timeout", "10")
    slots.wait_entered(owner)
    slots.finish(slots.start(1, "stop", alias=True))
    slots.release.set()
    out, err = owner.communicate(timeout=30)
    assert owner.returncode == 1 and "invalidated by stop" in err and "The command ran" in err
    json.loads(out)
    assert ClientState(str(slots.directory)).data[key].get("cursor", 0) == 0
