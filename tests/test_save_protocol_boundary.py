"""Save submission verifies the real slot-status protocol contract."""
import time
from types import SimpleNamespace as NS

import pytest

from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_command, handle_save
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


@pytest.mark.parametrize('generic', [False, True])
@pytest.mark.parametrize('overwrite', [False, True])
@pytest.mark.parametrize('status', [{}, {'shim_protocol_version': 9},
    {'shim_protocol_version': '10'}, {'shim_protocol_version': True},
    {'shim_protocol_version': SHIM_PROTOCOL_VERSION + 1}, None])
def test_old_unknown_or_unreachable_bridge_never_receives_save(monkeypatch, generic, overwrite, status):
    client = BridgeClient('http://127.0.0.1:1')
    reads = []
    def get(path, **kwargs):
        reads.append(path)
        if path == '/state':
            return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
        assert path == '/status' and 0 < kwargs['timeout'] <= 2
        return (200, status) if status is not None else (0, None)
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Unsafe save POST'))
    ctx = HandlerContext(client=client)
    args = {'slot': '1-1', 'overwrite': overwrite}
    result = handle_command(ctx, {'name': 'save', 'args': args}) if generic else handle_save(ctx, args)
    assert result['success'] is False
    assert result['reason'] == 'save_protocol_unverified'
    assert result['accepted'] is False and result['mutation_may_have_applied'] is False
    assert reads == ['/state', '/status']


@pytest.mark.parametrize('generic', [False, True])
def test_current_protocol_submits_and_confirms_save(monkeypatch, generic):
    client = BridgeClient('http://127.0.0.1:1')
    posts = []
    monkeypatch.setattr(client, '_get', lambda path, **kw: (200,
        {'shim_protocol_version': SHIM_PROTOCOL_VERSION} if path == '/status' else {
            'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}))
    def post(path, body, **kwargs):
        posts.append((path, body))
        return 200, {'command_result': {'type': 'command_result', 'command': 'save',
            'nonce': body['nonce'], 'success': True, 'overwritten': False}}
    monkeypatch.setattr(client, '_post', post)
    ctx = HandlerContext(client=client)
    result = handle_command(ctx, {'name': 'save', 'args': {'slot': '1-1'}}) if generic else handle_save(ctx, {'slot': '1-1'})
    assert result['success'] and result['overwritten'] is False
    assert len(posts) == 1 and posts[0][0] == '/command'


def test_confirmed_nonce_retry_reads_old_receipt_without_save_post(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    receipt = {'type': 'command_result', 'command': 'save', 'nonce': 'confirmed', 'success': True}
    def get(path, **kw):
        assert path == '/state'
        return 200, {'transcript': [receipt]}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Save retry POST'))
    result = handle_command(HandlerContext(client=client), {'name': 'save', 'command_nonce': 'confirmed'})
    assert result == receipt


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("shared", [False, True])
def test_withdrawing_shared_permission_cannot_resend_a_lost_save(monkeypatch, generic, shared):
    client = BridgeClient("http://127.0.0.1:1")
    ctx = HandlerContext(client=client)
    posts = []
    monkeypatch.setattr(client, "_get", lambda path, **kw: (200,
        {"shim_protocol_version": SHIM_PROTOCOL_VERSION} if path == "/status" else {
            "transcript": [], "instance_id": "owned", "reset_generation": 0, "command_replay_epoch": 0}))

    def post(path, body, **kwargs):
        posts.append((path, body))
        if len(posts) == 1:
            return 0, {"error": "Lost before admission"}
        if path == "/command-result":
            return 409, dict(reason="command_not_received", accepted=False,
                             retry_safe=True, mutation_may_have_applied=False)
        return 200, dict(command_result=dict(command="save", nonce=body["nonce"], success=True))

    def save(**args):
        if generic:
            return handle_command(ctx, dict(name="save", args=args))
        return handle_save(ctx, args)

    monkeypatch.setattr(client, "_post", post)
    first = save(slot="1-1", other=shared, overwrite=True)
    assert first["acceptance_unknown"]
    nonce = first["command_nonce"]
    assert save(command_nonce=nonce, overwrite=None)["reason"] == "invalid_save_arguments"
    assert len(posts) == 1
    result = save(command_nonce=nonce, other=False)
    if shared:
        assert result["reason"] == "command_retry_payload_mismatch" and len(posts) == 1, result
        result = save(command_nonce=nonce)
    assert result["success"], result
    assert [path for path, _ in posts] == ["/command", "/command-result", "/command"]
    assert posts[0] == posts[-1]


def test_save_receipt_miss_cannot_resubmit_without_a_protocol_check(monkeypatch):
    client = BridgeClient("http://127.0.0.1:1")
    posts = []
    def get(path, **kw):
        if path == "/status":
            if posts:
                return 503, {"error": "busy"}
            return 200, {"shim_protocol_version": SHIM_PROTOCOL_VERSION}
        return 200, {"instance_id": "owned", "reset_generation": 0, "command_replay_epoch": 0}

    def post(path, body, **kw):
        posts.append(path)
        if path == "/command-result":
            return 409, dict(reason="command_not_received", accepted=False,
                             retry_safe=True, mutation_may_have_applied=False)
        return 0, {"error": "Lost before admission"}

    monkeypatch.setattr(client, "_get", get)
    monkeypatch.setattr(client, "_post", post)
    ctx = HandlerContext(client=client)
    first = handle_save(ctx, {"slot": "1-1", "overwrite": True})
    observed = handle_save(ctx, {"command_nonce": first["command_nonce"]})
    assert observed["reason"] == "command_not_received"
    assert posts == ["/command", "/command-result"]


@pytest.mark.parametrize('prior_attempt_here', [False, True])
def test_unverified_save_continuation_does_not_deny_prior_effect(monkeypatch, prior_attempt_here):
    client = BridgeClient('http://127.0.0.1:1')
    posts = []
    compatible = [True]
    def get(path, **kw):
        if path == '/status':
            return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION} if compatible[0] else {}
        # The original receipt may be lost/compacted, even after a real write.
        assert path == '/state'
        return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
    def post(path, body, **kw):
        posts.append(body)
        return 0, {'error': 'response lost after acceptance'}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    nonce = 'caller-provided-history-unknown'
    if prior_attempt_here:
        first = client.command('save', slot='1-1')
        assert first['acceptance_unknown'] and first['mutation_may_have_applied']
        nonce = first['command_nonce']
    compatible[0] = False
    result = handle_command(HandlerContext(client=client), {
        'name': 'save', 'args': {'slot': '1-1'}, 'command_nonce': nonce})
    assert result['reason'] == 'save_protocol_unverified'
    assert result['submission_attempted'] is False
    assert result['acceptance_unknown'] and result['mutation_may_have_applied']
    assert 'accepted' not in result  # No evidence about any original acceptance.
    assert result['command_nonce'] == nonce and result['retry_safe'] is False
    assert len(posts) == int(prior_attempt_here)


def test_protocol_probe_spends_submission_budget(monkeypatch):
    client = BridgeClient('http://127.0.0.1:1')
    clock = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    def status(path, **kw):
        assert path == '/status'
        assert kw['timeout'] == 0.25
        clock[0] += 0.3
        return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION}
    monkeypatch.setattr(client, '_get', status)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Save after deadline'))
    result = client._send_command('save', timeout=0.25)
    assert not result.ok and result.response['reason'] == 'transport_timeout_before_submission'


@pytest.mark.parametrize('entry', ['client', 'public_generic', 'public_named'])
@pytest.mark.parametrize('stage', ['initial', 'state', 'status'])
@pytest.mark.parametrize('resume', [False, True])
def test_save_deadline_exits_distinguish_current_attempt_from_prior_effect(monkeypatch, entry, stage, resume):
    client = BridgeClient('http://127.0.0.1:1')
    clock = [100.0]
    reads, posts = [], []
    exhaust = [False]
    monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
    def get(path, **kwargs):
        reads.append(path)
        if exhaust[0] and path == '/' + stage:
            clock[0] = 100.3  # The read uses up a 100.25 submission deadline.
        if path == '/status':
            return 200, {'shim_protocol_version': SHIM_PROTOCOL_VERSION}
        assert path == '/state'
        return 200, {'transcript': [], 'instance_id': 'owned', 'reset_generation': 0, 'command_replay_epoch': 0}
    def post(path, body, **kwargs):
        posts.append(body)
        return 0, {'error': 'response lost after acceptance'}
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    nonce = None
    if resume:
        first = handle_command(HandlerContext(client=client), {'name': 'save', 'args': {'slot': '1-1'}})
        assert first['acceptance_unknown'] and first['mutation_may_have_applied']
        nonce = first['command_nonce']
    prior_posts = len(posts)
    reads.clear()
    exhaust[0] = True
    deadline = 100.0 if stage == 'initial' else 100.25
    if entry == 'client':
        result = client.command('save', slot='1-1', _nonce=nonce, _deadline=deadline)
    elif entry == 'public_named':
        result = handle_save(HandlerContext(client=client), {
            'slot': '1-1', **({'command_nonce': nonce} if resume else {}), '_transport_deadline': deadline})
    else:
        result = handle_command(HandlerContext(client=client), {
            'name': 'save', 'args': {'slot': '1-1'},
            **({'command_nonce': nonce} if resume else {}), '_transport_deadline': deadline})
    assert len(posts) == prior_posts  # The refused attempt never POSTs.
    assert reads == {'initial': [], 'state': ['/state'], 'status': ['/state', '/status']}[stage]
    assert result['reason'] == 'transport_timeout_before_submission'
    assert result['submission_attempted'] is False
    assert result['acceptance_unknown'] is resume
    assert result['mutation_may_have_applied'] is resume
    if resume:
        assert 'accepted' not in result and result['command_nonce'] == nonce
        assert result['transaction_state'] == 'acceptance_unknown'
        assert 'budget' in result['error'] and 'compatibility' not in result['error']
    else:
        assert result['accepted'] is False


def test_cli_save_refusal_uses_flag_and_leaves_tool_guidance(monkeypatch, capsys):
    from vnflight import cli
    original = {'success': False, 'reason': 'save_exists', 'slot': '1-1',
                'error': 'Choose another slot or explicitly pass overwrite=true.'}
    monkeypatch.setattr(cli, '_make_session', lambda *a: object())
    monkeypatch.setattr(cli, '_cli_context', lambda *a: object())
    monkeypatch.setattr(cli, 'handle_tool', lambda *a: original)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    args = NS(slot='1-1', name='Checkpoint', json=False, quiet=False)
    assert cli.cmd_save(args, object()) == 1
    output = capsys.readouterr().out
    assert '--overwrite' in output and 'overwrite=true' not in output
    assert 'overwrite=true' in original['error']
