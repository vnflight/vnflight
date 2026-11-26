"""Friendly names never become authority to select another reservation."""
from urllib.parse import quote

import pytest

from test_reservations import authority, SHIM, SLOT, shim_hash  # noqa: F401
from vnflight.bridge import SlotManager
from vnflight.client import _game_ids_match, _normalized_game_id_collision
from vnflight.credentials import CredentialError
from vnflight.reservations import ReservationError
from vnflight.session_runtime import _session_selection


# Expected outcomes are the contract, not normalization computed by the code.
@pytest.mark.parametrize("left,right,identity,friendly", [
    ("Owned Game", "OWNED GAME", True, True),
    ("owned_game", "owned-game", False, True),
    ("Caf\u00e9", "Cafe\u0301", False, True),
    ("Stra\u00dfe", "STRASSE", False, True),
    ("owned", "owned2", False, False),
    ("!!!", "???", False, False),
])
def test_identity_agrees_across_registration_routes_bridge_and_session(
        authority, left, right, identity, friendly):
    core, launcher, *_ = authority
    _, reservation = core.create(launcher, game_id=left, game_launch_id="owned-launch",
        slot_token="slot", shim_token_hash=shim_hash("slot"))
    core.claim(SHIM, game_launch_id="owned-launch", game_id=left, game_pid=123)
    path = "/" + quote(right, safe="") + "/state"
    if identity:
        core.claim(SHIM, game_launch_id="owned-launch", game_id=right, game_pid=123)
        assert core.authorize("GET", path, SLOT).slot_id == reservation["slot_id"]
    else:
        with pytest.raises(ReservationError, match="game_identity_conflict"):
            core.claim(SHIM, game_launch_id="owned-launch", game_id=right, game_pid=123)
        with pytest.raises(ReservationError):
            core.authorize("GET", path, SLOT)

    manager = SlotManager.__new__(SlotManager)
    manager.slot_to_game = {1: left}
    assert manager._slot_ids_for_game_locked(right) == ([1] if identity else [])
    document = dict(active_reservation="owned-launch", reservations={
        "owned-launch": dict(game_id=left, slot_id=1, status="claimed")})
    if identity:
        assert _session_selection(document, right) == "owned-launch"
        assert _session_selection(document, "latest:" + right) == "owned-launch"
    else:
        with pytest.raises(CredentialError):
            _session_selection(document, right)
        with pytest.raises(CredentialError):
            _session_selection(document, "latest:" + right)
    assert _game_ids_match(left, right) is friendly


def test_friendly_collision_refuses_even_an_exact_spelling():
    slots = [{"game_id": "owned_game"}, {"game_id": "owned-game"}]
    for selector in ("owned_game", "owned-game", "OWNED GAME"):
        assert _normalized_game_id_collision(slots, selector) == {"owned_game", "owned-game"}
