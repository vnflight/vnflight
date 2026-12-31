"""Journal filenames stay bounded for any registered game id, and one
unreadable archive does not pin the verified archives after it."""
from pathlib import Path
import hashlib
import os

import pytest

from vnflight.bridge import SHIM_PROTOCOL_VERSION, SlotManager
from vnflight.reservations import Busy


def claim(manager, game_id, number=1):
    authority = manager.authority
    launcher = authority.mint_launcher([('X-VNFlight-Admin-Token', manager.admin_token)])
    launch = 'synthetic-launch-' + str(number)
    shim = 'synthetic-shim-' + str(number)
    authority.create([('X-VNFlight-Launcher-Token', launcher['launcher_token'])],
                     game_id=game_id, game_launch_id=launch,
                     slot_token='synthetic-slot-' + str(number),
                     shim_token_hash=hashlib.sha256(shim.encode()).hexdigest())
    result = manager.claim_registration([('X-VNFlight-Shim-Token', shim)],
                dict(game_id=game_id, game_pid=os.getpid(), launch_id=launch,
                     shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance='test-shim'))
    return result['slot_id']


def issue_act(manager, slot):
    game = manager.get(slot)
    game.push_event(dict(type='context', context='in_game'))
    game.set_pending_request(dict(type='choice_request', id='choice', choices=['Left', 'Right']))
    return game.submit_command_with_ack(dict(name='act', args={'index': 1},
                                             nonce='select-left', reset_generation=0))


def manager_at(path, launch):
    manager = SlotManager(storage_dir=str(path), admin_token='synthetic-admin')
    manager.activate_credentials(launch)
    return manager


@pytest.mark.parametrize('game_id', ['g' * 16, 'g' * 180, 'g' * 179 + 'h'])
def test_any_registered_game_id_supports_durable_acts(tmp_path, game_id):
    manager = manager_at(tmp_path, 'synthetic-bridge')
    slot = claim(manager, game_id)
    game = manager.get(slot)
    try:
        name = Path(game._transaction_log_path).name
        assert len(name) <= 140 and name.startswith('transactions_g')
        assert issue_act(manager, slot)[0]
    finally:
        game._close_log()


def test_long_game_ids_keep_distinct_journal_names(tmp_path):
    from vnflight.bridge import GameState
    names = set()
    for game_id in ('g' * 180, 'g' * 179 + 'h'):
        state = GameState(storage_dir=str(tmp_path))
        state.configure_identity(1, game_id, 7)
        names.add(Path(state._transaction_log_path).name)
        state._close_log()
    assert len(names) == 2


def test_unavailable_oldest_archive_does_not_pin_later_verified_journals(tmp_path):
    first = manager_at(tmp_path, 'first-bridge')
    slot = claim(first, 'fixture')
    assert issue_act(first, slot)[0]
    path = Path(first.get(slot)._transaction_log_path)
    assert first.free(slot)
    moved = path.with_suffix('.temporarily-moved')
    path.rename(moved)
    recovered = manager_at(tmp_path, 'second-bridge')
    recovered._MAX_TRANSACTION_ARCHIVES = 2
    with pytest.raises(Busy):
        recovered.get_transaction_archive(slot)
    for number in range(2, 8):
        newer = claim(recovered, 'fixture', number)
        assert issue_act(recovered, newer)[0]
        assert recovered.free(newer)
    # The unreadable archive stays recoverable; the others are bounded.
    assert slot in recovered.transaction_archives
    assert len(recovered.transaction_archives) <= 3, sorted(recovered.transaction_archives)


def test_restart_with_delayed_prune_grants_recovery_to_newest_archives(tmp_path):
    import json
    count = SlotManager._MAX_TRANSACTION_ARCHIVES + 1
    with (tmp_path / "transaction_archives.jsonl").open("w", encoding="utf-8") as index:
        for slot in range(1, count + 1):
            journal = tmp_path / f"transactions_{slot}.jsonl"
            seal = f"seal-{slot}"
            journal.write_text(json.dumps(dict(journal_type="act_transaction_seal", seal_id=seal))
                               + "\n", encoding="utf-8")
            index.write(json.dumps(dict(slot_id=slot, seal_id=seal, game_id="owned", game_pid=1,
                bridge_launch_id="old", game_launch_id=f"game-{slot}", journal_path=str(journal),
                token_hash=hashlib.sha256(f"slot-{slot}".encode()).hexdigest(), timestamp=slot)) + "\n")
    manager = manager_at(tmp_path, "new")
    assert manager.get_transaction_archive(1) is not None
    assert manager.get_transaction_archive(count) is not None
    manager._prune_transaction_archives()
    assert sorted(manager.transaction_archives) == list(range(2, count + 1))
    for slot in manager.transaction_archives:
        route = f"/{slot}/transaction?bridge_launch_id=old&game_launch_id=game-{slot}"
        access = manager.authority.authorize("GET", route, [("X-Slot-Token", f"slot-{slot}")])
        assert access.historical and access.slot_id == slot
