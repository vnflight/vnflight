"""Live ownership and native polling contracts, including neighbouring paths."""
import ast
import json
import threading
import time
import urllib.request
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from hypothesis import given, settings, strategies as st

from test_bridge_http import provisioned_bridge, _assign_slot
from test_shim_static import load_shim_functions, parse_shim_python, function_node
from test_transport_recovery import shim_client
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, SHIM_OPERATION_LOCK_TIMEOUT


@pytest.mark.parametrize('source,label', [('button', 'Close'), ('choice', 'Wait here')])
def test_exact_label_tie_requires_identity_even_within_one_category(source, label):
    from test_shim_static import _load_resolve_act_interaction
    rows = [dict(id=str(i), index=i, display_label=label, source=source,
                 type=source, choice_index=i-1) for i in (1, 2)]
    resolve = _load_resolve_act_interaction(rows)['_vnf_resolve_act_interaction']
    matched, tied = resolve({'label': label})
    assert matched is None and tied == rows
    matched, tied = resolve({'id': '2'})
    assert matched == rows[1] and not tied


@settings(max_examples=50, deadline=None)
@given(called=st.booleans(), modal=st.booleans(), menu=st.booleans(),
       request=st.sampled_from([None, 'input', 'choice']), main=st.booleans())
def test_generic_continuations_respect_live_owners(called, modal, menu, request, main):
    screens = {}
    if called:
        screens['map'] = NS(transient=True, modal=False)
    if modal:
        screens['panel'] = NS(transient=False, modal=True)
    if main:
        # The title screen itself. store.main_menu without it (before_main_menu,
        # a context called from the title) leaves a presented say as story.
        screens['main_menu'] = NS(transient=False, modal=False)
    ended, events = [], []
    context = object()
    ns = load_shim_functions('_vnf_has_transient_custom_screen',
        '_vnf_story_advance_block_reason', '_vnf_cmd_advance', '_vnf_periodic_auto_advance',
        namespace={
            'vnf_player': NS(enabled=True, auto_advance=True),
            'renpy': NS(store=NS(main_menu=main, _last_say_what='Story'),
                config=NS(say_allow_dismiss=None),
                game=NS(context=lambda: context),
                exports=NS(get_screen=screens.get,
                    current_interact_type=lambda: 'screen' if called else 'say',
                    end_interaction=lambda value: ended.append(value))),
            '_vnf_get_showing_screens': lambda: list(screens.items()),
            '_vnf_has_modal_overlay': lambda: 'panel' if modal else None,
            '_vnf_request': NS(request_id='request' if request else None, is_input=request=='input'),
            '_vnf_current_menu_context': [dict(req_id='request',
                native_input=(None, 0, context, 1)) if menu else None],
            '_vnf_effective_dialogue_advance_mode': lambda: 'external',
            '_vnf_auto_advance_active': True, '_vnf_auto_advance_last_what': 'Story',
            '_vnf_auto_advance_say_time': 0,
            'say_owner': dict(serial=1, context=context, text='Story', interactive=True,
                              shown=True, shown_serial=1, started=0),
            '_vnf_refresh_transform_pause_reasons': lambda: False,
            '_vnf_auto_advanced_flag': [False],
            '_vnf_time': time, '_vnf_client': NS(push_event=events.append),
            'Return': lambda value: ('Return', value),
        })
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    queued = []
    ns['_vnf_queue_native_command'] = lambda *a, **kw: queued.append((a, kw))
    blocked = called or modal or menu or request is not None or main
    assert bool(ns['_vnf_story_advance_block_reason']()) is blocked
    ns['_vnf_cmd_advance']('advance', {})
    ns['_vnf_periodic_auto_advance']()
    assert bool(queued) is (not blocked)
    assert bool(ended) is (not blocked)
    if blocked:
        assert events[-1]['success'] is False


def test_ownership_signals_have_one_reader_for_generic_commands():
    module = parse_shim_python()
    for name in ('_vnf_story_advance_block_reason', '_vnf_periodic_auto_advance', '_vnf_cmd_back'):
        node = function_node(module, name)
        calls = {n.func.id for n in ast.walk(node)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert '_vnf_interaction_owner' in calls
        assert not calls & {'_vnf_has_modal_overlay', '_vnf_has_transient_custom_screen',
                            '_vnf_is_generic_game_menu_showing', '_vnf_get_showing_screens'}
        assert not any(isinstance(n, ast.Name) and n.id in
            {'_vnf_request', '_vnf_current_menu_context', '_vnf_autoskip'} for n in ast.walk(node))
    assert not any(isinstance(n, ast.Attribute) and n.attr == '_vnf_active_call_screen_name'
                   for n in ast.walk(module))


def configure(client, fx, token='obsolete-token', slot=1):
    client.slot_id = slot
    client._cfg = NS(enabled=True, debug=False,
        bridge_url='http://127.0.0.1:%s' % fx.port, shim_token=token,
        command_poll_interval=.01, poll_interval=.01)
    ns = client._post.__func__.__globals__
    ns.update(_VNF_HAS_URLLIB=True, _vnf_is_legacy=False,
        _vnf_urllib_request=urllib.request, _VNFLIGHT_SHIM_PROTOCOL_VERSION=SHIM_PROTOCOL_VERSION,
        _vnf_urllib_parse=__import__('urllib.parse', fromlist=['urlencode']))
    return ns


@pytest.mark.parametrize('route', ['post', 'get', 'raw_poll'])
@pytest.mark.parametrize('ended', [False, True])
def test_real_bridge_rejection_stops_transport_once(provisioned_bridge, shim_client, route, ended):
    fx, client = provisioned_bridge, shim_client
    logs = []
    token, slot = 'obsolete-token', 1
    if ended:
        slot = _assign_slot(fx)
        token = fx.clients[slot].credential.token
        assert fx.post('/slots/free/%s' % slot, {}, token=token)[0] == 200
        token = fx.clients[slot].fixture_shim_token
    ns = configure(client, fx, token, slot)
    ns['_vnf_log'] = logs.append
    code, body, _ = fx.get('/%s/command' % slot, token=token, role='shim')
    assert code == (410 if ended else 403)
    assert body['error'] == ('reservation_ended' if ended else 'reservation_credential_required')
    client.assign_slot = lambda **kw: pytest.fail('must not adopt a replacement launch')
    if route == 'post':
        assert client._post('/event', {'type': 'narration'})['_vnf_delivery_rejected']
    elif route == 'get':
        assert client._get('/command') is None
    else:
        worker_namespace(client, threading.Event())['_vnf_command_poll_worker']()
    assert client._closed and not client._cfg.enabled
    assert client._post('/event', {'type': 'narration'}) is None
    assert client._get('/command') is None
    assert client._retire_slot(410)
    assert len(logs) == 1 and 'Polling stopped' in logs[0]
    assert client.slot_id == slot and client._cfg.shim_token == token


def worker_namespace(client, shutdown):
    ns = load_shim_functions('_vnf_command_poll_worker', '_vnf_periodic_check_pending_command', namespace={
        '_vnf_command_poll_stop': False, '_vnf_command_poll_gen': [object()],
        '_vnf_time': time, '_vnf_pending_restart_last': [0.],
        '_vnf_pending_command_box': [None], '_vnf_client': client,
        'vnf_player': client._cfg, '_vnf_urlsplit': urlsplit,
        '_VNFLIGHT_SHIM_PROTOCOL_VERSION': SHIM_PROTOCOL_VERSION,
        'renpy': NS(exports=NS(restart_interaction=shutdown.set)),
    })
    ns['_vnf_runtime'].poll_shutdown = shutdown
    return ns


def test_terminal_cleanup_runs_on_engine_tick_and_cannot_disable_replacement(shim_client):
    client = shim_client
    client._cfg.fast_forward = True
    calls = []
    ns = load_shim_functions('_vnf_finish_retirement', '_vnf_set_config_key', namespace={
        '_vnf_client': client, 'vnf_player': client._cfg,
        '_vnf_validate_setting': lambda key, value, remote: value,
        '_vnf_restore_turbo': lambda: calls.append('turbo'),
        '_vnf_disable_fast_forward': lambda: calls.append('fast_forward'),
        '_vnf_pref_restore_all': lambda: calls.append('preferences'),
        '_vnf_unblock_mouse': lambda: calls.append('mouse'),
    })
    ns['_vnf_pref_restore_all'] = lambda: calls.append('preferences')
    assert client._retire_slot(403)
    assert not calls  # HTTP worker never writes engine preferences.
    ns['_vnf_finish_retirement']()
    assert calls == ['turbo', 'fast_forward', 'preferences', 'mouse']
    ns['_vnf_finish_retirement']()
    assert len(calls) == 4
    client._retirement_cleanup_pending = True
    ns['_vnf_client'] = NS(_retirement_cleanup_pending=False)
    ns['_vnf_finish_retirement']()
    assert len(calls) == 4


def test_real_poll_waits_past_slot_lock_and_receives_first_delivery(provisioned_bridge, shim_client):
    fx, client = provisioned_bridge, shim_client
    slot = _assign_slot(fx)
    registered = fx.clients[slot]
    configure(client, fx, registered.fixture_shim_token, slot)
    client._source_id = registered.fixture_shim_instance
    client.game_id = registered.fixture_game_id
    client._cfg._launch_id = registered.credential.binding.game_launch_id
    assert client.assign_slot()
    assert client.command_poll_timeout > SHIM_OPERATION_LOCK_TIMEOUT + .25
    assert fx.post('/%s/command' % slot, {'name': 'inspect', 'nonce': 'first-poll'})[0] == 200
    gate = fx.manager.authority.operation_lock(slot)
    held = threading.Event()
    def slow_write():
        with gate:
            held.set()
            time.sleep(.7)
    holder = threading.Thread(target=slow_write)
    holder.start()
    assert held.wait(1)
    shutdown = threading.Event()
    ns = worker_namespace(client, shutdown)
    worker = threading.Thread(target=ns['_vnf_command_poll_worker'])
    start = time.monotonic()
    worker.start()
    try:
        while time.monotonic() - start < 2.5 and not shutdown.is_set():
            # The worker only acquires. The existing engine periodic signaler
            # owns restart_interaction, including the first pending edge.
            ns['_vnf_periodic_check_pending_command']()
            time.sleep(.01)
        assert shutdown.is_set(), 'command lost to the five-second re-serve lease'
        assert ns['_vnf_pending_command_box'][0]['name'] == 'inspect'
        assert time.monotonic() - start < 2.5
    finally:
        shutdown.set()
        holder.join(2)
        worker.join(3)
    assert not worker.is_alive()


@pytest.mark.parametrize('code', [409, 429, 500, 502, 503])
def test_nonterminal_http_status_does_not_retire_and_next_poll_succeeds(shim_client, code):
    import urllib.error
    client = shim_client
    client.slot_id = 1
    client._cfg = NS(enabled=True, debug=False, bridge_url='http://localhost:8080', shim_token='test')
    client._get.__func__.__globals__['_VNFLIGHT_SHIM_PROTOCOL_VERSION'] = SHIM_PROTOCOL_VERSION
    attempts = []
    def urlopen(req, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise urllib.error.HTTPError(req.full_url, code, 'retry', {}, None)
        return NS(read=lambda: b'{"command":{"name":"inspect"}}')
    client._get.__func__.__globals__.update(_VNF_HAS_URLLIB=True,
        _vnf_urllib_request=NS(Request=urllib.request.Request, urlopen=urlopen))
    assert client.poll_command() is None
    assert not client._closed and client._cfg.enabled
    assert client.poll_command() == {'name': 'inspect'}
    assert attempts == [client.command_poll_timeout] * 2


@pytest.mark.parametrize('route', ['command', 'action'])
@pytest.mark.parametrize('code', [403, 410, 409, 503])
def test_worker_acquisition_uses_terminal_policy(shim_client, route, code):
    from test_legacy_transport_workers import fixture
    client = shim_client
    client.slot_id = 1
    client._cfg = NS(enabled=True, debug=False, bridge_url='http://localhost:8080',
                     shim_token='test', action_timeout=2, command_poll_interval=.1,
                     poll_interval=.1, allow_user_override=False)
    if route == 'command':
        ns = worker_namespace(client, threading.Event())
    else:
        ns, activate, *_ = fixture()
        ns['_vnf_client'] = client
        ns['vnf_player'] = client._cfg
        activate('r')
    ns['_vnf_raw_poll_get'] = lambda *args, **kwargs: (code, {})
    ns['_vnf_wait_poll_worker'] = lambda worker, interval: worker['shutdown'].set()
    ns['_vnf_command_poll_worker' if route == 'command' else '_vnf_poll_worker']()
    assert client._closed == (code in (403, 410))


@pytest.mark.parametrize('hint,expected', [(-1, 1.5), (90, 30), ('nan', 2),
    ('inf', 30), ('invalid', 2), (2.5, 2.5)])
def test_registration_poll_hint_is_bounded(provisioned_bridge, shim_client, hint, expected):
    fx, client = provisioned_bridge, shim_client
    slot = _assign_slot(fx)
    registered = fx.clients[slot]
    ns = configure(client, fx, registered.fixture_shim_token, slot)
    client._source_id = registered.fixture_shim_instance
    client.game_id = registered.fixture_game_id
    client._cfg._launch_id = registered.credential.binding.game_launch_id
    def urlopen(req, timeout):
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read())
        data['command_poll_timeout'] = hint
        return NS(read=lambda: json.dumps(data).encode())
    ns['_vnf_urllib_request'] = NS(Request=urllib.request.Request, urlopen=urlopen)
    assert client.assign_slot()
    assert client.command_poll_timeout == expected


@pytest.mark.parametrize('code,reason,flag', [
    (409, 'invalid_payload', '_vnf_delivery_rejected'),
    (429, 'reservation_busy', '_vnf_delivery_busy'),
    (500, 'bridge_fault', '_vnf_delivery_server_error'),
    (502, 'bridge_fault', '_vnf_delivery_server_error'),
    (503, 'event_journal_unavailable', '_vnf_delivery_busy'), (0, None, None)])
def test_post_preserves_declared_retry_classification(shim_client, code, reason, flag):
    import io
    import urllib.error
    from vnflight.shim_schema import bridge_error_payload
    client = shim_client
    ns = configure(client, NS(port=8080))
    def urlopen(req, timeout):
        if not code:
            raise TimeoutError('socket timeout')
        body = json.dumps(bridge_error_payload({'error': 'Diagnostic'}, reason)).encode()
        raise urllib.error.HTTPError(req.full_url, code, 'failure', {}, io.BytesIO(body))
    ns['_vnf_urllib_request'] = NS(Request=urllib.request.Request, urlopen=urlopen)
    result = client._post('/event', {'type': 'command_result', 'nonce': 'n'})
    if flag:
        assert result[flag] is True
        if flag == '_vnf_delivery_server_error':
            assert result['status'] == code
    else:
        assert result is None  # Outbox retains retryable receipts on transport failure.
    assert not client._closed and client._cfg.enabled
