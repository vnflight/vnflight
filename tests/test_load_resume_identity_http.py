"""A load observer cannot turn a later, different request into success."""
import threading
import time

import pytest

from credential_helpers import provision, shim_request
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.client import BridgeClient


@pytest.fixture
def applied_load(tmp_path, request):
    slot = getattr(request, 'param', '1-first')
    manager = SlotManager(storage_dir=str(tmp_path / "bridge"), admin_token="fixture-admin")
    server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
    thread.start()
    try:
        original = provision(server, "owned-load-resume")
        game = manager.get(original.credential.binding.slot_id)
        command = dict(name="load", nonce="first-load", instance_id=game.instance_id,
                       reset_generation=game.reset_generation, args={"slot": slot})
        code, result = original._post("/command", command)
        assert code == 200, result
        code, delivery = shim_request(original, "GET", original._url("/command"))
        assert code == 200 and delivery["command"]["nonce"] == "first-load"
        game.push_event(dict(type="game_resumed", reason="load", restore_id="restore",
                             command_nonce="first-load"))
        game.push_event(dict(type="command_result", command="load", nonce="first-load",
                             success=True, slot=slot, restore_id="restore",
                             presentation_ready=False))
        yield original, game
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("resume_args", [{}, {"slot": "1-first"}])
@pytest.mark.parametrize("explicit_nonce", [False, True])
def test_load_recovery_pins_payload_but_fresh_call_is_new_after_ready(applied_load, resume_args, explicit_nonce):
    original, game = applied_load
    observer = BridgeClient(original.bridge_url, credential=original.credential)
    pending = observer.command("load", _nonce="first-load", _deadline=time.monotonic() + .25, **resume_args)
    assert pending["pending"] and pending["applied"], pending

    game.push_event(dict(type="load_ready", restore_id="restore", command_nonce="first-load",
                         screen_content={"screens": [], "texts": ["First slot"], "main_menu": False,
                                         "buttons": []}, game_state={}, pending_request=None))
    wrong = observer.command("load", slot="1-second", _deadline=time.monotonic() + .5,
                             _nonce="first-load" if explicit_nonce else None)
    assert not wrong.get("success"), wrong
    if not explicit_nonce:
        # Ready retires the old pending load. A nonce-free call is a new load,
        # never a fabricated success from the previous restoration record.
        assert wrong['reason'] == 'load_confirmation_pending'
        code, delivery = shim_request(original, 'GET', original._url('/command'))
        assert code == 200
        assert delivery['command']['args'] == {'slot': '1-second'}
        assert delivery['command']['nonce'] != 'first-load'
        assert delivery['command']['nonce'] == wrong['command_nonce']
        # Delivery leases the new load until its receipt; the old load is gone.
        assert [command['nonce'] for command in game.pending_commands] == [wrong['command_nonce']]
        return
    assert wrong["reason"] == "load_in_progress"
    assert not game.pending_commands

    # The exact retained slot remains valid, without a second POST.
    recovered = observer.command("load", slot="1-first", _nonce="first-load",
                                 _deadline=time.monotonic() + .5)
    assert recovered["success"] and recovered["confirmed"], recovered
    assert recovered["slot"] == "1-first"
    assert not game.pending_commands


@pytest.mark.parametrize('applied_load', ['5', '1-5'], indirect=True)
@pytest.mark.parametrize('already_pending', [False, True])
def test_retry_never_assumes_a_short_name_is_the_same_physical_save(applied_load, already_pending):
    original, game = applied_load
    observer = BridgeClient(original.bridge_url, credential=original.credential)
    if already_pending:
        pending = observer.command('load', _nonce='first-load', _deadline=time.monotonic() + .1)
        assert pending['pending'] and pending['applied']
    loaded_slot = game.get_state()['restoration']['slot']
    other_slot = '1-5' if loaded_slot == '5' else '5'
    wrong = observer.command('load', slot=other_slot, _nonce='first-load',
                             _deadline=time.monotonic() + .1)
    assert wrong.get('success') is False
    assert wrong['reason'] == ('load_in_progress' if already_pending else 'load_retry_payload_mismatch')
    assert not game.pending_commands
    game.push_event(dict(type='load_ready', restore_id='restore', command_nonce='first-load',
        screen_content=dict(screens=[], texts=['Restored'], main_menu=False, buttons=[]),
        game_state={}, pending_request=None))
    recovered = observer.command('load', _nonce='first-load', _deadline=time.monotonic() + .5)
    assert recovered['success'] and recovered['confirmed'] and recovered['slot'] == loaded_slot
    assert not game.pending_commands
