import json
from types import SimpleNamespace

import pytest

from vnflight import cli, handlers, mcp, session_runtime
from vnflight.credentials import CredentialError
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('reason', ['load', 'rollback', 'start'])
def test_timeline_reset_leaves_restored_story_history_to_engine(reason):
    ns = load_shim_functions('_vnf_reset_timeline_state', namespace={
        '_vnf_label_history': (('garden', 1.0),), '_vnf_clear_active_request': lambda: None})
    ns['_vnf_reset_timeline_state'](reason)
    assert ns['_vnf_label_history'] == (('garden', 1.0),)


def test_inventory_stats_capture_is_a_value_not_a_live_reference():
    inventory, stats = [{'name':'Sword'}], {'skills':{'sword':1}}
    ns = load_shim_functions('_vnf_capture_inventory_stats', namespace={
        '_vnf_get_inventory_stats': lambda: (inventory, stats), '_VNF_CONTROL_EXCEPTIONS': ()})
    before = ns['_vnf_capture_inventory_stats']()
    inventory[0]['name'] = 'Shield'
    stats['skills']['sword'] = 2
    after = ns['_vnf_capture_inventory_stats']()
    assert before == ([{'name':'Sword'}], {'skills':{'sword':1}})
    assert after != before


def test_empty_wait_nonce_is_refused_without_touching_the_client():
    assert handlers.handle_wait(SimpleNamespace(), {'action_nonce':''})['ok'] is False


def test_cli_named_saves_use_distinct_slots(monkeypatch):
    from test_cli import ProfileCaptureSession, FakeClientState
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    monkeypatch.setattr(cli, '_emit_cli_result', lambda *a, **kw: 0)
    slots = []
    for name in ('Before boss', 'After boss'):
        session = ProfileCaptureSession()
        monkeypatch.setattr(cli, '_make_session', lambda *a: session)
        original = cli.handle_tool
        def capture(ctx, tool, params):
            result = original(ctx, tool, params)
            slots.append(result['slot'])
            return result
        with monkeypatch.context() as patch:
            patch.setattr(cli, 'handle_tool', capture)
            assert cli.cmd_save(SimpleNamespace(slot=None, name=name, json=True, quiet=True), FakeClientState()) == 0
    assert len(set(slots)) == 2
    assert all(slot.startswith('namedh-') for slot in slots)


@pytest.mark.parametrize('value', ['false', 'true', False, True, None])
def test_argument_filter_does_not_convert_public_values(value):
    assert mcp.normalize_tool_arguments({'wait': value, 'target': 'false'}) == {'wait': value, 'target': 'false'}


def test_unclaimed_owned_launch_cannot_be_overwritten(tmp_path, monkeypatch):
    from vnflight import lib
    game = tmp_path/'game'
    game.mkdir()
    (game/lib.LAUNCH_FILE_NAME).write_text(json.dumps({'launch_id':'first'}))
    monkeypatch.setattr(lib, '_launch_file_awaiting_claim', lambda path: True)
    runtime = SimpleNamespace(refresh=lambda: {'reservations':{'first':{'process':{}}}})
    with pytest.raises(CredentialError, match='unclaimed'):
        session_runtime.check_install_handoff(runtime, tmp_path, writing_launch_id='second')


@pytest.mark.parametrize("process_state", ["alive", "dead"])
def test_owned_launch_handshake_can_be_replaced(tmp_path, monkeypatch, process_state):
    from vnflight import lib
    game = tmp_path / "game"
    game.mkdir()
    (game / lib.LAUNCH_FILE_NAME).write_text(json.dumps({"launch_id": "first"}))
    monkeypatch.setattr(lib, "_launch_file_awaiting_claim", lambda path: True)
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda record: process_state)
    runtime = SimpleNamespace(refresh=lambda: {"reservations": {"first": {"process": {"pid": 123}}}})
    session_runtime.check_install_handoff(runtime, tmp_path, writing_launch_id="second")


def test_unrepresentable_claim_timestamp_refuses_without_replacing_a_live_owner(tmp_path):
    import os
    from vnflight import lib
    game = tmp_path / 'game'
    game.mkdir()
    path = game / lib.LAUNCH_FILE_NAME
    contents = json.dumps(dict(launch_id='first', claimed_by=os.getpid(), claimed_at=10**400))
    path.write_text(contents, encoding='utf-8')
    runtime = SimpleNamespace(refresh=lambda: {'reservations': {}})
    with pytest.raises(CredentialError, match='running or unverified'):
        session_runtime.check_install_handoff(runtime, tmp_path, writing_launch_id='second')
    assert path.read_text(encoding='utf-8') == contents


def test_argument_filter_never_turns_an_explicit_null_identity_into_fresh_work():
    assert mcp.normalize_tool_arguments({"start": None, "action_nonce": None}) == {"start": None, "action_nonce": None}


def test_unsupported_mapping_key_does_not_erase_other_observations():
    inventory = [{'name': 'Sword', ('unsupported',): 'ignored', 'stats': {'damage': 4}}]
    stats = {'health': 12, ('unsupported',): 1, 'skills': {'sword': 2, (1, 2): 3}}
    ns = load_shim_functions('_vnf_capture_inventory_stats', namespace={
        '_vnf_get_inventory_stats': lambda: (inventory, stats), '_VNF_CONTROL_EXCEPTIONS': ()})
    result = ns['_vnf_capture_inventory_stats']()
    assert result == ([{'name': 'Sword', 'stats': {'damage': 4}}],
                      {'health': 12, 'skills': {'sword': 2}})
    assert ('unsupported',) in inventory[0]
    stats['skills']['sword'] = 99
    assert result[1]['skills']['sword'] == 2
