"""Load transfer is pending until its own native after_load boundary."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import credential_helpers
from credential_helpers import provision
from engine_inventory import sdk_fact
from in_memory_bridge_transport import InMemoryBridgeTransport, SimulatedTransportClock
from test_nativeop_load_traces import load_pipeline
from test_load_readiness import client, reader, frame
from test_load_readiness_bridge import begin, ready
from vnflight import (
    act_settle,
    bridge as bridge_mod,
    cli,
    client as client_mod,
    handlers,
    presentation_lane,
    settle,
)
from vnflight.bridge import GameState


@pytest.fixture(autouse=True)
def _virtual_transport_clock(monkeypatch):
    sim = SimulatedTransportClock()
    for mod in (act_settle, bridge_mod, cli, client_mod, handlers, presentation_lane, settle):
        if hasattr(mod, "time"):
            monkeypatch.setattr(mod, "time", sim)
    return sim


def _now():
    return client_mod.time.monotonic()


def shim_request(client_obj, method, url, data=None, timeout=5.0):
    return credential_helpers.shim_request(client_obj, method, url, data=data, timeout=timeout)


FACTS = json.loads((Path(__file__).parent/'fixtures/load_failure_settlement_sdk.json').read_text())


def sdk_load(version, *, fails=True, delivery_fails=False):
    ns, events, *_ = load_pipeline()
    renpy = ns['renpy']
    stores = {'store': NS()}
    # Real SDK unfreeze/failed-label methods; only stores, rollback selection
    # and the exception-owning engine loop are stand-ins. No game is launched.
    renpy.python = NS(clean_stores=lambda: None, store_dicts=stores)
    renpy.translation = NS(init_translation=lambda: None)
    renpy.display.screen = NS(before_restart=lambda: None)
    renpy.session = {}
    renpy.config.load_failed_label = 'load_failure'
    transitions = []
    renpy.exports.call_stack_depth = lambda: 0
    renpy.exports.pop_call = lambda: None
    renpy.game.contexts[0].goto_label = lambda label: transitions.append(label)
    class RestartTopContext(Exception):
        pass
    class RestartContext(Exception):
        pass
    class UnfreezeException(BaseException):
        def __init__(self, log, roots, label):
            self.log, self.roots, self.label = log, roots, label
        def perform_unfreeze(self):
            return self.log.unfreeze_core(self.roots, self.label)
    renpy.game.RestartTopContext = RestartTopContext
    renpy.game.RestartContext = RestartContext
    ns['_VNF_CONTROL_EXCEPTIONS'] = (RestartTopContext, RestartContext)
    ns['_vnf_is_load_success_exception'] = lambda exc: isinstance(exc, (RestartContext, RestartTopContext, UnfreezeException))
    env = dict(renpy=renpy, UnfreezeException=UnfreezeException, deleted=object(),
               store_dicts=stores, clean_stores=renpy.python.clean_stores)
    name = 'python.py' if version == '7.4.11' else 'rollback.py'
    exec(compile(sdk_fact(version, name+':unfreeze'), version+':unfreeze', 'exec'), env)
    for fn, source in FACTS[version]['excerpts'].items():
        exec(compile(source, version+':'+fn, 'exec'), env)
    class Log:
        def __init__(self):
            self.log = [NS(rollback=lambda: transitions.append('fallback rollback'))]
        def can_rollback(self, *args):
            return not fails
        def rollback(self, *args, **kwargs):
            if fails:
                return self.load_failed()
            raise RestartContext('restored')
        rollback_core = rollback
    Log.load_failed = ns['_vnf_wrap_load_failed'](env['load_failed'])
    Log.unfreeze = ns['_vnf_wrap_load_unfreeze'](env['unfreeze'])
    if 'unfreeze_core' in env:
        Log.unfreeze_core = env['unfreeze_core']
    log = Log()
    calls = []
    def load(slot):
        calls.append(slot)
        log.unfreeze({}, label='_after_load')
    renpy.exports.load = load
    cache = {}
    ns['_vnf_remember_command_result'] = lambda nonce, row: cache.update({nonce: dict(row)})
    if delivery_fails:
        def send(event):
            events.append(event)
            raise OSError('offline')
        ns['_vnf_client'].push_event_sync = send
    return ns, events, cache, log, calls, transitions, RestartTopContext, UnfreezeException


@pytest.mark.parametrize('version', ['7.4.11', '8.2.3', '8.5.2'])
@pytest.mark.parametrize('delivery_fails', [False, True])
def test_failed_label_retires_the_original_attempt_and_preserves_native_transfer(version, delivery_fails):
    ns, events, cache, log, calls, transitions, restart, delayed = sdk_load(version, delivery_fails=delivery_fails)
    with pytest.raises(delayed if version == '8.5.2' else restart) as caught:
        ns['_vnf_cmd_load']('load', {'slot': 'checkpoint', 'nonce': 'failed-load'})
    if version == '8.5.2':
        assert events == []
        assert cache['failed-load']['execution_pending'] is True
        assert ns['renpy'].game.log is not log
        with pytest.raises(restart):
            caught.value.perform_unfreeze()
    assert ns['renpy'].game.log is log
    assert transitions == ['fallback rollback', 'load_failure']
    assert calls == ['1-checkpoint']
    # The failure label restored the save's last entry: the timeline resets
    # as for an applied load, without borrowing the failed command.
    assert len(events) == 2 and cache['failed-load'] == events[0]
    assert events[1]['type'] == 'game_resumed' and 'command_nonce' not in events[1]
    result = events[0]
    assert result['success'] is False and result['execution_pending'] is False
    assert result['command_retired'] and result['mutation_may_have_applied']
    assert result['reason'] == 'load_failed_label' and result['retry_safe'] is False
    assert ns['_vnf_runtime']._vnf_load_attempt is None
    restore = ns['_vnf_runtime']._vnf_restore
    assert restore['restore_id'] == events[1]['restore_id'] and restore['command_nonce'] is None
    # An unrelated native load cannot borrow the failed command or save slot.
    ns['renpy'].game.log = object()
    ns['_vnf_client'].push_event_sync = events.append
    ns['_vnf_after_load_callback']()
    resumed = events[-1]
    assert resumed['type'] == 'game_resumed' and 'command_nonce' not in resumed
    assert not any(row.get('success') is True for row in events)


@pytest.mark.parametrize('version', ['7.4.11', '8.2.3', '8.5.2'])
def test_matching_after_load_is_the_first_terminal_application_proof(version):
    ns, events, cache, log, calls, _, _, delayed = sdk_load(version, fails=False)
    with pytest.raises(BaseException) as caught:
        ns['_vnf_cmd_load']('load', {'slot': 'checkpoint', 'nonce': 'owned-load'})
    assert events == [] and cache['owned-load']['execution_pending'] is True
    if isinstance(caught.value, delayed):
        with pytest.raises(ns['renpy'].game.RestartContext):
            caught.value.perform_unfreeze()
    assert ns['renpy'].game.log is log
    ns['_vnf_after_load_callback']()
    assert [row['type'] for row in events] == ['command_result', 'game_resumed']
    result, resumed = events
    assert result['success'] is True and result['execution_pending'] is False
    assert result['nonce'] == resumed['command_nonce'] == 'owned-load'
    assert result['restore_id'] == resumed['restore_id']
    assert cache['owned-load'] == result and calls == ['1-checkpoint']


def test_native_unfreeze_retires_pending_attempt_even_for_the_same_log():
    ns, events, cache, log, *_ = sdk_load('8.5.2')
    with pytest.raises(BaseException):
        ns['_vnf_cmd_load']('load', {'slot': 'checkpoint', 'nonce': 'old-load'})
    with pytest.raises(BaseException):
        log.unfreeze({}, label='_after_load')
    assert cache['old-load']['reason'] == 'load_superseded'
    assert cache['old-load']['success'] is False
    assert ns['_vnf_runtime']._vnf_load_attempt is None


@pytest.mark.parametrize('failed', [False, True])
def test_leased_nonce_replay_never_runs_unfreeze_again(failed):
    ns, events, cache, log, calls, _, _, delayed = sdk_load('8.5.2', fails=failed)
    ns['_vnf_command_result_cache'] = cache
    ns['_vnf_command_handlers'] = {'load': ns['_vnf_cmd_load']}
    ns['_vnf_command_causal_boundaries'] = {}
    ns['_vnf_command_refusal'] = lambda name: None
    ns['_vnf_flow_command_refusal'] = lambda *args: None
    command = dict(name='load', nonce='leased-load', args={'slot': 'checkpoint'})
    ns['_vnf_pending_command_box'] = [command]
    with pytest.raises(delayed) as caught:
        ns['_vnf_execute_pending_command']()
    assert calls == ['1-checkpoint'] and events == []
    ns['_vnf_pending_command_box'][0] = dict(command)
    ns['_vnf_execute_pending_command']()
    assert calls == ['1-checkpoint'] and events[-1]['execution_pending'] is True
    with pytest.raises(ns['renpy'].game.RestartTopContext if failed else ns['renpy'].game.RestartContext):
        caught.value.perform_unfreeze()
    if not failed:
        ns['_vnf_after_load_callback']()
    final = dict(cache['leased-load'])
    assert final['execution_pending'] is False and final['success'] is not failed
    ns['_vnf_pending_command_box'][0] = dict(command)
    ns['_vnf_execute_pending_command']()
    assert events[-1] == final and calls == ['1-checkpoint']


def test_pending_receipt_cannot_certify_a_bridge_restoration():
    state = GameState()
    pending = dict(type='command_result', command='load', nonce='load-1', success=True,
                   execution_pending=True, restore_id='restore-1', slot='1-checkpoint')
    state.push_event(pending)
    begin(state)
    state.push_event(ready())
    assert state.get_state()['restoration']['applied'] is False
    state.push_event(dict(pending, execution_pending=False, success=False,
        reason='load_failed_label', command_retired=True, outcome_unconfirmed=True))
    terminal = [row for row in state.get_state()['transcript'] if row.get('type') == 'command_result'][-1]
    assert terminal['success'] is False and terminal['execution_pending'] is False


def test_client_keeps_pending_transfer_unapplied_then_accepts_terminal_failure(monkeypatch):
    c = client()
    pending = dict(type='command_result', command='load', nonce='load', success=True,
                   execution_pending=True, restore_id='restore', slot='1-checkpoint', _seq=11)
    state = dict(instance_id='bridge', reset_generation=2, transcript=[pending], restoration=None)
    reader(monkeypatch, c, [state])
    result = c._wait_load_ready('load', .02)
    assert result['pending'] and result['applied'] is False
    failed = dict(pending, execution_pending=False, success=False, _seq=12,
                  reason='load_failed_label', command_retired=True, outcome_unconfirmed=True)
    reader(monkeypatch, c, [dict(state, transcript=[failed])])
    assert c._wait_load_ready('load', .1) == failed
    assert c._pending_load is None


@pytest.mark.parametrize('outcome', ['ready', 'refused', 'pending'])
@pytest.mark.parametrize('success', [False, True])
def test_load_observer_delivers_other_late_receipts_once(monkeypatch, outcome, success):
    from vnflight.format import build_wait_data, format_wait_text
    c = client()
    c._command_receipt_watches = {'earlier-save': 'save', 'load': 'load'}
    late = dict(type='command_result', command='save', nonce='earlier-save',
                success=success, slot='owned-checkpoint', _seq=11,
                error=None if success else 'write failed')
    own = dict(type='command_result', command='load', nonce='load',
               success=outcome != 'refused', execution_pending=outcome == 'pending', _seq=12)
    state = frame(ready=outcome == 'ready', applied=outcome == 'ready', rows=[late, own])
    reader(monkeypatch, c, [state])
    result = c._wait_load_ready('load', .02)
    assert bool(result.get('presentation_ready')) == (outcome == 'ready')
    c.reconcile_after_load(result)
    delivered = c.poll()
    assert [e['nonce'] for e in delivered] == ['earlier-save']
    output = format_wait_text(build_wait_data(delivered))
    assert output['command_results'][0]['success'] is success
    assert 'earlier-save' in output['command_result_note']
    assert not c.poll() and 'earlier-save' not in c._command_receipt_watches


@pytest.mark.parametrize('observed_before_boundary', [False, True])
def test_late_correction_survives_successful_load_generation_and_reconcile(monkeypatch, observed_before_boundary):
    c = client()
    c._command_receipt_watches['earlier-save'] = 'save'
    late = dict(type='command_result', command='save', nonce='earlier-save', success=True, _seq=11)
    restored = frame(ready=True, generation=3, rows=[late])
    restored['restoration']['boundary_seq'] = 12
    frames = [restored]
    if observed_before_boundary:
        frames.insert(0, dict(instance_id='bridge', reset_generation=2, transcript=[late]))
    reader(monkeypatch, c, frames)
    result = c._wait_load_ready('load', .2)
    assert result['presentation_ready']
    c.reconcile_after_load(result)
    assert c.poll() == [dict(late, late_command_result=True)]
    assert not c.poll()


def test_load_observer_does_not_rehold_a_delivered_late_receipt(monkeypatch):
    c = client()
    c._observe_action_delivery_generation(2)
    c._record_delivered_action_events([(31, 11)])
    c._command_receipt_watches['earlier-save'] = 'save'
    late = dict(type='command_result', command='save', nonce='earlier-save',
                success=True, action_id=31, _seq=11)
    reader(monkeypatch, c, [frame(ready=True, rows=[late])])
    assert c._wait_load_ready('load', .1)['presentation_ready']
    assert c._prefetched_events == [] and 'earlier-save' not in c._command_receipt_watches


@pytest.mark.parametrize('version', ['7.4.11', '8.5.2'])
def test_failed_load_http_recovery_then_native_load_never_claims_the_old_slot(tmp_path, monkeypatch, version):
    transport = InMemoryBridgeTransport(tmp_path / 'bridge_failed_load').install(monkeypatch)
    try:
        c = provision(transport, 'owned-failed-load')
        peer = c
        game = transport.slots.get(c.credential.binding.slot_id)
        submitted = c.command('load', slot='1-checkpoint', _deadline=_now() + .2)
        nonce = submitted['command_nonce']
        assert submitted['pending'] and not submitted['applied']
        code, delivery = shim_request(peer, 'GET', peer._url('/command'))
        assert code == 200 and delivery['command']['nonce'] == nonce
        ns, events, cache, _, calls, _, restart, delayed = sdk_load(version)
        responses = []
        def publish(event):
            events.append(event)
            peer.fixture_source_sequence += 1
            wire = dict(event, _shim_instance=peer.fixture_shim_instance,
                        _source_lane='story', _source_seq=peer.fixture_source_sequence)
            responses.append(shim_request(peer, 'POST', peer._url('/event'), wire))
        ns['_vnf_client'].push_event_sync = publish
        with pytest.raises(delayed if version == '8.5.2' else restart) as caught:
            ns['_vnf_cmd_load']('load', {'slot': '1-checkpoint', 'nonce': nonce})
        if version == '8.5.2':
            publish(cache[nonce])  # A leased replay can deliver the pending receipt.
            observed = c.command('load', _nonce=nonce, _deadline=_now() + .2)
            assert observed['pending'] and not observed['applied']
            with pytest.raises(restart):
                caught.value.perform_unfreeze()
        assert all(code == 200 for code, response in responses), responses
        failed = c.command('load', _nonce=nonce, _deadline=_now() + 1)
        assert failed['reason'] == 'load_failed_label' and not failed['success']
        assert c._pending_load is None and not game.pending_commands
        # The native recovery reaches its own restored frame, never the old nonce.
        ns['renpy'].game.log = object()
        ns['_vnf_after_load_callback']()
        restoration = game.get_state()['restoration']
        assert restoration['command_nonce'] is None and 'slot' not in restoration
        publish(ready(restore_id=restoration['restore_id'], nonce=None, pending=False))
        recovered = c.command('load', _nonce=nonce, _deadline=_now() + 1)
        assert not recovered['success'] and recovered['reason'] == 'load_failed_label'
        assert calls == ['1-checkpoint']
        fresh = c.command('load', slot='1-second', _deadline=_now() + .2)
        assert fresh['pending'] and fresh['command_nonce'] != nonce
        code, delivery = shim_request(peer, 'GET', peer._url('/command'))
        assert code == 200 and delivery['command']['nonce'] == fresh['command_nonce']
        assert delivery['command']['args'] == {'slot': '1-second'}
    finally:
        transport.close()


@pytest.mark.parametrize("change", ["redirect", "replace", "renamed", "unchanged"])
def test_load_receipt_belongs_to_the_requested_archive(tmp_path, change):
    """Run the SDK load, including the read before token validation and before_load."""
    import ast
    import os
    import threading
    import zipfile
    from test_shared_save_ownership import shared, TAG

    ns, events, cache, original, _, _, _, delay = sdk_load("8.5.2", fails=False)
    sdk = ns["renpy"]
    shared(ns)
    logs = {b"original": original, b"player": type(original)()}
    root = Path(os.environ.get("VNFLIGHT_SDK_ROOT", Path(__file__).resolve().parents[2]))
    base = root / "renpy-8.5.2-sdk" / "renpy"
    def function(module, name, cls=None):
        path = base / (module + ".py")
        nodes = ast.parse(path.read_text(encoding="utf-8")).body
        if cls:
            nodes = next(node for node in nodes if getattr(node, "name", None) == cls).body
        fn = next(node for node in nodes if getattr(node, "name", None) == name)
        env = dict(renpy=sdk, location=getattr(sdk.loadsave, "location", None), slot_json=lambda _: {},
                   disk_lock=threading.RLock(), zipfile=zipfile, json=json,
                   loads=lambda data: ({}, logs[data]))
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), env)
        result = env[name]
        env["json"] = json
        return result

    class FileLocation:
        def filename(self, slot):
            return str(tmp_path / (slot + ".save"))
        json = function("savelocation", "json", "FileLocation")
        load = function("savelocation", "load", "FileLocation")

    store = sdk.loadsave.location = FileLocation()
    target = "1-checkpoint"
    args = dict(slot=target, nonce="requested")
    replacement = {}
    if change == "renamed":
        from vnflight.save_names import _save_slot_from_display_name
        name = "Owned checkpoint"
        args.update(name_derived=True, display_name=name, slot=_save_slot_from_display_name(name))
        target = ns["_vnf_named_save_slots"](args["slot"], TAG)[1]
        replacement = dict(_vnf_owner=TAG, _save_name="Changed")
    for slot, metadata, data in [(target, dict(_vnf_owner=TAG, _save_name="Owned checkpoint"), b"original"),
                                 ("1-other", replacement, b"player")]:
        with zipfile.ZipFile(store.filename(slot), "w") as archive:
            archive.writestr("json", json.dumps(metadata))
            archive.writestr("log", data)
    validated = []
    sdk.savetoken = NS(check_load=lambda data, sig: validated.append(data) or True)
    sdk.loadsave.list_slots = lambda: [target, "1-other"]
    sdk.exports.load = function("loadsave", "load")
    sdk.exports.has_label = lambda x: x == "_before_load"
    def before_load(label):
        assert label == "_before_load"
        if change == "redirect" and len(validated) == 1:
            sdk.exports.load("1-other")
    sdk.exports.call_in_new_context = before_load
    remember = ns["_vnf_remember_command_result"]
    def sync_after_check(nonce, event):
        if change in ("replace", "renamed") and Path(store.filename("1-other")).exists():
            os.replace(store.filename("1-other"), store.filename(target))
        remember(nonce, event)
    ns["_vnf_remember_command_result"] = sync_after_check
    try:
        ns["_vnf_cmd_load"]("load", args)
    except delay as exc:
        with pytest.raises(sdk.game.RestartContext):
            exc.perform_unfreeze()
        ns["_vnf_after_load_callback"]()
    assert cache, events
    if change in ("replace", "renamed"):
        assert not Path(store.filename("1-other")).exists()
        assert not validated and sdk.game.log is not logs[b"player"]
    elif change == "redirect":
        assert validated == [b"original", b"player"] and sdk.game.log is logs[b"player"]
        assert cache["requested"]["reason"] == "load_superseded"
        assert not ns["_vnf_runtime"]._vnf_restore["command_nonce"]
    else:
        assert validated == [b"original"] and sdk.game.log is original
    assert cache["requested"]["success"] is (change == "unchanged")
    assert "load" not in vars(store)
