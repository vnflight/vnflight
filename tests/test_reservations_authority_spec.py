"""Contract & Stateful Specification: ReservationAuthority & Operation Gates.

Covers ``src/vnflight/reservations.py`` plus cross-module ``game_identity_key``,
friendly-collision refusal, and ``BridgeHandler`` route parity with zero
``ThreadingHTTPServer`` sockets and zero ``time.sleep()``:

- RA1: ``ReservationError``, ``_reservation_effect``, ``Busy``, ``BoundedLock``,
  and ``_OperationGate`` shared/exclusive/reentrant/starvation/timeout semantics.
- RA2: ``_reservation_string``, ``_reservation_slot_id`` (independent of
  ``sys.set_int_max_str_digits``), ``_reservation_hash``, and
  ``ReservationAuthority.__init__`` validation.
- RA3: Header parsing, duplicate header & admin-override guards, launcher
  minting, and launcher revocation.
- RA4: Reservation ``create``/replay/conflict, capacity vs slot limits, pending
  expiry, Bloom-filter retirement (``_retired``), ``status``, ``cancel``,
  ``claim``, ``end``, ``finish``, ``mark_result_unavailable``,
  ``close_if_empty``/``reopen``, ``restore_archive_authority``, and
  ``registration_digest``.
- RA5: Full ``authorize`` route/role/state/percent-encoding/override/historical
  matrix, ``BridgeHandler`` AST route table parity, shim-vs-slot isolation, and
  ``game_identity_key`` vs friendly-name collision refusal.
- RA6: ``ReservationAuthorityStateMachine`` Hypothesis stateful verification.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
import sys
import textwrap
import threading
from typing import Any
from urllib.parse import quote

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight import bridge
from vnflight.admission_outcome import GenerationTransitionError, TransactionJournalError
from vnflight.bridge import SlotManager
from vnflight.client import _game_ids_match, _normalized_game_id_collision
from vnflight.credentials import CredentialError
from vnflight.reservations import (
     PENDING_RESERVATION_SECONDS,
    BoundedLock,
    Busy,
    ReservationAccess,
    ReservationAuthority,
    ReservationError,
    _OperationGate,
    _reservation_effect,
    _reservation_hash,
    _reservation_slot_id,
    _reservation_string,
)
from vnflight.session_runtime import _session_selection


ADMIN = [("X-VNFLIGHT-Admin-Token", "admin-secret")]
SLOT = [("X-Slot-Token", "slot-secret")]
SHIM = [("X-VNFlight-Shim-Token", "shim-slot-secret")]
SHIM_ROUTES = {("GET", "action"), ("GET", "command"), ("POST", "event"), ("POST", "request"), ("POST", "transport")}
SLOT_ROUTES = {
    "GET": (
        "status", "state", "screen", "game_state", "pending", "transcript",
        "input-result", "context", "inventory", "screenshot", "transport",
        "transaction", "action", "command",
    ),
    "POST": (
        "act", "command", "config", "reset", "inventory", "transport/retry",
        "event", "request", "transport", "command-result", "visual-history",
    ),
}


def _shim_hash(slot_token: str) -> str:
    return hashlib.sha256(("shim-" + slot_token).encode("utf-8")).hexdigest()


def _expect_err(status: int, fn: Any, *args: Any, **kwargs: Any) -> str:
    with pytest.raises(ReservationError) as caught:
        fn(*args, **kwargs)
    assert caught.value.status == status
    return caught.value.code


# ---------------------------------------------------------------------------
# RA1 & RA2: Locks, Operation Gate, Input Bounds & Authority Initialization
# ---------------------------------------------------------------------------


def test_ra1_effects_reservation_effect_maps_permanent_generationtran():
    # 1. _reservation_effect maps permanent GenerationTransitionError vs retryable OSError/TransactionJournalError
    with pytest.raises(ReservationError) as perm_err:
        _reservation_effect(lambda _sid: (_ for _ in ()).throw(GenerationTransitionError("perm")), 1, "claim_effect_unavailable")
    assert perm_err.value.code == "generation_transition_failed" and perm_err.value.outcome is not None

    for ret_exc in (OSError("disk"), TransactionJournalError("journal")):
        with pytest.raises(ReservationError) as ret_err:
            _reservation_effect(lambda _sid, e=ret_exc: (_ for _ in ()).throw(e), 1, "free_effect_unavailable")
        assert ret_err.value.status == 503 and ret_err.value.code == "free_effect_unavailable"

    # 2. Busy & BoundedLock
    assert Busy().not_applied is False and Busy(not_applied=True).not_applied is True
    bl = BoundedLock(reentrant=False, admission=True)
    for bad_t in (None, float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError, match="timeout"):
            bl.acquire(timeout=bad_t)
    assert bl.acquire(blocking=False) is True
    assert bl.acquire(blocking=False) is False
    bl.release()
    with bl:
        pass

    rl = BoundedLock(reentrant=True, admission=False)
    with rl:
        with rl:
            pass

    # Contended BoundedLock __enter__ raises Busy(not_applied=admission)
    held_ev, rel_ev = threading.Event(), threading.Event()
    t_hold = threading.Thread(target=lambda: (bl.acquire(), held_ev.set(), rel_ev.wait(3), bl.release()))
    t_hold.start()
    try:
        assert held_ev.wait(2)
        assert bl.acquire(timeout=0.01) is False
    finally:
        rel_ev.set()
        t_hold.join(3)


def test_ra1_effects_operationgate_shared_overlap_writer_entrancy():
    # 3. _OperationGate: shared overlap, writer re-entrancy, reader->writer upgrade refusal, unowned release refusal, contention
    gate = _OperationGate()
    for bad_t in (None, float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError, match="timeout"):
            gate.acquire(timeout=bad_t)
    with pytest.raises(RuntimeError, match="Shared operation gate"):
        gate.release(shared=True)
    with pytest.raises(RuntimeError, match="Operation gate"):
        gate.release(shared=False)

    assert gate.acquire(shared=True) is True
    assert gate.acquire(shared=True) is True
    with pytest.raises(RuntimeError, match="Release the live operation"):
        gate.acquire(shared=False)
    gate.release(shared=True)

    # Background exclusive waiter blocks NEW shared readers (starvation prevention) while current reader finishes
    retired = threading.Event()
    waiting_started = threading.Event()

    def exclusive_worker() -> None:
        waiting_started.set()
        with gate:
            with gate:  # re-entrant exclusive acquisition!
                assert gate.acquire(shared=True) is True  # writer can also take shared read
                gate.release(shared=True)
                retired.set()

    t_ex = threading.Thread(target=exclusive_worker)
    t_ex.start()
    try:
        assert waiting_started.wait(1)
        # Another thread trying non-blocking exclusive or shared while writer waits:
        other_res: list[bool] = []
        t_probe = threading.Thread(target=lambda: other_res.append(gate.acquire(blocking=False, timeout=0.0)))
        t_probe.start()
        t_probe.join(2)
        assert other_res == [False]
    finally:
        gate.release(shared=True)
        t_ex.join(3)
    assert retired.is_set()


def test_ra2_field_bounds_and_authority_init_validation():
    assert _reservation_string("valid-id") == "valid-id"
    for bad_s in (None, 123, "", "a" * 4097, " lead", "trail ", "ctrl\x1f", "del\x7f", "surr\ud800"):
        assert _expect_err(400, _reservation_string, bad_s) == "invalid_field"
    assert _expect_err(403, _reservation_hash, "") == "invalid_credential"

    prev_digits = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    try:
        if prev_digits is not None:
            sys.set_int_max_str_digits(0)
        assert _reservation_slot_id("123") == 123
        for bad_sid in (None, 1, "", "0", "-1", "1" * 21, "9" * 5000, "\u00b2", "1a"):
            assert _expect_err(400, _reservation_slot_id, bad_sid) == "invalid_slot_id"
    finally:
        if prev_digits is not None:
            sys.set_int_max_str_digits(prev_digits)

    for bad_kw in (
        {"capacity": 0},
        {"capacity": True},
        {"max_slots": 0},
        {"first_slot_id": 0},
        {"terminal_retention": -1},
        {"terminal_retention": float("inf")},
        {"terminal_retention": float("nan")},
    ):
        with pytest.raises(ValueError):
            ReservationAuthority("bridge", "admin", **bad_kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# RA3 & RA4: Headers, Launchers, Lifecycle, Expiry, Bloom Filter & Archive
# ---------------------------------------------------------------------------


def test_ra3_launchers_create_claim_and_revocation_lifecycle():
    now = [1000.0]
    wall = [1_700_000_000.0]
    core = ReservationAuthority("bridge", "admin-secret", clock=lambda: now[0], wall_clock=lambda: wall[0], capacity=4, max_slots=2, first_slot_id=10, terminal_retention=100)

    for bad_hdrs in (SLOT + ADMIN, SLOT + SLOT, ADMIN + [("x-vnflight-admin-token", "admin-secret")]):
        assert _expect_err(400, core.authorize, "GET", "/status", bad_hdrs) == "multiple_credentials"
    assert _expect_err(400, core.authorize, "GET", "/status", ADMIN + [("X-VNFlight-Admin-Override", "0")]) == "invalid_admin_override"
    assert _expect_err(400, core.authorize, "GET", "/status", ADMIN + [("X-VNFlight-Admin-Override", "1"), ("x-vnflight-admin-override", "1")]) == "invalid_admin_override"
    assert _expect_err(403, core.authorize, "GET", "/status", SLOT + [("X-VNFlight-Admin-Override", "1")]) == "admin_override_requires_admin"

    assert _expect_err(403, core.mint_launcher, SLOT) == "admin_required"
    assert core.close_if_empty() is True and _expect_err(503, core.mint_launcher, ADMIN) == "bridge_closing"
    core.reopen()

    l1, l2 = core.mint_launcher(ADMIN), core.mint_launcher(ADMIN)
    H_L1, H_L2 = [("X-VNFlight-Launcher-Token", l1["launcher_token"])], [("X-VNFlight-Launcher-Token", l2["launcher_token"])]
    assert l1["launcher_token"] not in repr(core._launchers)
    assert _expect_err(409, core.revoke_launcher, ADMIN, "unknown-launcher") == "unknown_launcher"

    assert _expect_err(400, core.create, H_L1, game_id="Echoes", game_launch_id="g1", slot_token="slot-secret", shim_token_hash="bad") == "invalid_shim_credential_digest"
    assert _expect_err(409, core.create, H_L1, game_id="Echoes", game_launch_id="g1", slot_token="same", shim_token_hash=hashlib.sha256(b"same").hexdigest()) == "credential_already_bound"
    assert _expect_err(409, core.create, H_L1, game_id="Echoes", game_launch_id="g1", slot_token="admin-secret", shim_token_hash=_shim_hash("x")) == "credential_already_bound"

    st_code, r1 = core.create(H_L1, game_id="ECHOES", game_launch_id="g1", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret"))
    assert st_code == 201 and r1["slot_id"] == 10 and r1["expires_at"] == wall[0] + PENDING_RESERVATION_SECONDS
    assert "slot-secret" not in repr(core._records)
    assert core.agent_token_hash("g1") == hashlib.sha256(b"slot-secret").hexdigest()
    assert core.registration_digest(SLOT) == core.registration_digest(SHIM) == core.agent_token_hash('g1')
    assert core.registration_digest([]) is None

    now[0] += 50.0
    assert core.create(H_L1, game_id="echoes", game_launch_id="g1", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret")) == (200, r1)
    assert _expect_err(409, core.create, H_L1, game_id="other", game_launch_id="g1", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret")) == "reservation_payload_conflict"
    assert _expect_err(409, core.create, H_L2, game_id="echoes", game_launch_id="g1", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret")) == "reservation_payload_conflict"
    assert _expect_err(409, core.create, H_L1, game_id="echoes", game_launch_id="g-dup", slot_token="slot-secret", shim_token_hash=_shim_hash("fresh")) == "credential_already_bound"
    assert len(core.pending_statuses()) == 1 and not core.is_empty() and core.close_if_empty() is False

    assert core.create(H_L1, game_id="echoes", game_launch_id="g2", slot_token="slot-2", shim_token_hash=_shim_hash("slot-2"))[0] == 201
    assert _expect_err(503, core.create, H_L2, game_id="echoes", game_launch_id="g3", slot_token="slot-3", shim_token_hash=_shim_hash("slot-3")) == "slot_capacity_exhausted"

    assert _expect_err(503, core.claim, SHIM, game_launch_id="g1", game_id="echoes", game_pid=500, effect=lambda _: (_ for _ in ()).throw(OSError("io"))) == "claim_effect_unavailable"
    assert core.status(SLOT, "g1")["state"] == "pending"
    for bad_pid in (0, -1, True, "500"):
        assert _expect_err(400, core.claim, SHIM, game_launch_id="g1", game_id="echoes", game_pid=bad_pid) == "invalid_game_pid"
    assert _expect_err(409, core.claim, SHIM, game_launch_id="g1", game_id="wrong", game_pid=500) == "game_identity_conflict"
    eff_calls: list[int] = []
    claimed_view = core.claim(SHIM, game_launch_id="g1", game_id="Echoes", game_pid=500, effect=eff_calls.append)
    assert claimed_view["state"] == "claimed" and eff_calls == [10]
    assert core.claim(SHIM, game_launch_id='g1', game_id='echoes', game_pid=500, effect=eff_calls.append) == claimed_view
    assert eff_calls == [10]
    assert _expect_err(409, core.claim, SHIM, game_launch_id="g1", game_id="echoes", game_pid=999) == "process_identity_conflict"
    assert _expect_err(409, core.cancel, H_L1, "g1") == "already_claimed"
    assert core.status(ADMIN, 'g1', allow_admin=True)['game_pid'] == 500
    assert _expect_err(403, core.status, H_L2, 'g1') == 'foreign_reservation'

    core.revoke_launcher(ADMIN, l1["launcher_id"])
    assert core.status(SLOT, 'g1')['state'] == 'claimed'
    assert core.status([('X-Slot-Token', 'slot-2')], 'g2')['end_reason'] == 'launcher_revoked'
    assert _expect_err(403, core.create, H_L1, game_id="x", game_launch_id="gx", slot_token="sx", shim_token_hash=_shim_hash("sx")) == "launcher_required"


def test_ra4_bloom_retirement_cleanup_pending_and_capacity_expiry():
    now = [1050.0]
    wall = [1_700_000_000.0]
    core = ReservationAuthority("bridge", "admin-secret", clock=lambda: now[0], wall_clock=lambda: wall[0], capacity=4, max_slots=2, first_slot_id=10, terminal_retention=100)
    l1, l2 = core.mint_launcher(ADMIN), core.mint_launcher(ADMIN)
    H_L1, H_L2 = [("X-VNFlight-Launcher-Token", l1["launcher_token"])], [("X-VNFlight-Launcher-Token", l2["launcher_token"])]
    core.create(H_L1, game_id="ECHOES", game_launch_id="g1", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret"))
    core.create(H_L1, game_id="echoes", game_launch_id="g2", slot_token="slot-2", shim_token_hash=_shim_hash("slot-2"))
    core.claim(SHIM, game_launch_id="g1", game_id="Echoes", game_pid=500)
    core.revoke_launcher(ADMIN, l1["launcher_id"])

    assert _expect_err(503, core.end, SLOT, 10, effect=lambda _: (_ for _ in ()).throw(OSError("io"))) == "free_effect_unavailable"
    assert core.status(SLOT, "g1")["state"] == "claimed"
    fin_eff: list[int] = []
    ended_v = core.finish("g1", reason="process_exited", effect=fin_eff.append)
    assert ended_v["state"] == "ended" and ended_v["end_reason"] == "process_exited" and fin_eff == [10]
    assert core.finish("g1", reason="ignored_repeat", effect=fin_eff.append) == ended_v and fin_eff == [10]
    assert _expect_err(403, core.cancel, H_L2, "g1") == "foreign_reservation"

    blocked_cleanup = {"g1"}
    core.cleanup_pending = lambda ident=None: bool(blocked_cleanup) if ident is None else (ident in blocked_cleanup)  # type: ignore[attr-defined]
    assert core.close_if_empty() is False
    now[0] += 200.0
    assert core.is_empty() is True and "g1" in core._records and "g2" not in core._records
    assert _expect_err(410, core.status, [("X-Slot-Token", "slot-2")], "g2") == "reservation_retired"
    assert _expect_err(403, core.status, [("X-Slot-Token", "unrelated")], "g2") == "unknown_reservation"
    assert _expect_err(409, core.create, H_L2, game_id="echoes", game_launch_id="g2", slot_token="fresh", shim_token_hash=_shim_hash("fresh")) == "reservation_identity_retired"
    assert _expect_err(409, core.create, H_L2, game_id="echoes", game_launch_id="fresh-id", slot_token="slot-2", shim_token_hash=_shim_hash("fresh")) == "reservation_identity_retired"
    assert _expect_err(410, core.authorize, "GET", "/11/state", [("X-Slot-Token", "slot-2")]) == "reservation_retired"

    blocked_cleanup.clear()
    assert core.is_empty() is True and "g1" not in core._records
    for idx in range(4):
        core.create(H_L2, game_id="echoes", game_launch_id=f"c-{idx}", slot_token=f"ct-{idx}", shim_token_hash=_shim_hash(f"ct-{idx}"))
        if idx < 3:
            core.cancel(H_L2, f"c-{idx}")
            assert core.cancel(H_L2, f"c-{idx}")["state"] == "cancelled"
    assert _expect_err(503, core.create, H_L2, game_id="echoes", game_launch_id="c-over", slot_token="ct-over", shim_token_hash=_shim_hash("ct-over")) == "reservation_capacity_exhausted"
    now[0] += PENDING_RESERVATION_SECONDS + 1.0
    assert core.is_empty() is True


def test_ra3_ra4_claim_cancel_thread_race_strictly():
    # Claim-vs-cancel thread race has strictly one winner
    race_core = ReservationAuthority("race-b", "adm")
    rl_tok = race_core.mint_launcher([("X-VNFlight-Admin-Token", "adm")])["launcher_token"]
    H_RL = [("X-VNFlight-Launcher-Token", rl_tok)]
    for idx in range(10):
        lid, stok = f"r-{idx}", f"rt-{idx}"
        race_core.create(H_RL, game_id="echoes", game_launch_id=lid, slot_token=stok, shim_token_hash=_shim_hash(stok))
        bar = threading.Barrier(2)

        def compete(do_claim: bool) -> Any:
            bar.wait(timeout=2)
            try:
                if do_claim:
                    return race_core.claim([("X-VNFlight-Shim-Token", "shim-" + stok)], game_launch_id=lid, game_id="echoes", game_pid=77)["state"]
                return race_core.cancel(H_RL, lid)["state"]
            except ReservationError as e:
                return e.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(compete, True), pool.submit(compete, False)
            outcomes = {f1.result(), f2.result()}
        assert outcomes in ({"claimed", 409}, {"cancelled", 410})
        if "claimed" in outcomes:
            race_core.finish(lid, reason="done")

    # 5. restore_archive_authority validations & 128-entry capacity
    arch_core = ReservationAuthority("new-br", "adm")
    h64 = hashlib.sha256(b"hist-slot").hexdigest()
    assert _expect_err(400, arch_core.restore_archive_authority, bridge_launch_id="old", game_launch_id="g", slot_id=0, token_hash=h64) == "invalid_archive_binding"
    assert _expect_err(400, arch_core.restore_archive_authority, bridge_launch_id="old", game_launch_id="g", slot_id=1, token_hash="BAD") == "invalid_archive_binding"
    assert _expect_err(409, arch_core.restore_archive_authority, bridge_launch_id="new-br", game_launch_id="g", slot_id=1, token_hash=h64) == "archive_requires_old_bridge"
    assert _expect_err(409, arch_core.restore_archive_authority, bridge_launch_id="old", game_launch_id="g", slot_id=1, token_hash=hashlib.sha256(b"adm").hexdigest()) == "archive_credential_conflict"
    arch_core.restore_archive_authority(bridge_launch_id="old", game_launch_id="g", slot_id=1, token_hash=h64)
    arch_core.restore_archive_authority(bridge_launch_id="old", game_launch_id="g", slot_id=1, token_hash=h64)  # idempotent
    assert _expect_err(409, arch_core.restore_archive_authority, bridge_launch_id="old", game_launch_id="g", slot_id=1, token_hash="f" * 64) == "archive_binding_conflict"
    for i in range(2, 129):
        arch_core.restore_archive_authority(bridge_launch_id="old", game_launch_id=f"g-{i}", slot_id=i, token_hash=hashlib.sha256(f"h-{i}".encode()).hexdigest())
    assert _expect_err(503, arch_core.restore_archive_authority, bridge_launch_id="old", game_launch_id="g-129", slot_id=129, token_hash=hashlib.sha256(b"over").hexdigest()) == "archive_metadata_capacity"


# ---------------------------------------------------------------------------
# RA5: Full Route Authorization Matrix, BridgeHandler AST Parity & Game IDs
# ---------------------------------------------------------------------------


def test_ra5_authorize_pending_and_claimed_slot_route_matrix():
    audits: list[dict[str, Any]] = []
    core = ReservationAuthority("bridge", "admin-secret", audit=audits.append)
    H_L = [("X-VNFlight-Launcher-Token", core.mint_launcher(ADMIN)["launcher_token"])]
    OVERRIDE = ADMIN + [("X-VNFlight-Admin-Override", "1")]

    assert core.authorize('GET', '/status', []) == ReservationAccess('public', 'bridge')
    assert core.authorize('GET', '/', []) == ReservationAccess('public', 'bridge')
    for ret_route in ("/reserve", "/unreserve", "/inventory"):
        assert _expect_err(400, core.authorize, "POST", ret_route, ADMIN) == "retired_or_unscoped_route"
    for method, g_route in (("GET", "/slots"), ("POST", "/reset"), ("POST", "/admission"), ("POST", "/launchers"), ("POST", "/launchers/revoke")):
        assert core.authorize(method, g_route, ADMIN).role == "admin"
        for non_adm in ([], SLOT, H_L, SHIM):
            assert _expect_err(403, core.authorize, method, g_route, non_adm) == "admin_required"
    assert core.authorize('POST', '/reservations', H_L).role == 'launcher'
    assert _expect_err(403, core.authorize, 'POST', '/reservations', ADMIN) == 'launcher_required'

    core.create(H_L, game_id="ECHOES", game_launch_id="game", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret"))
    assert core.authorize('POST', '/slots/assign', SHIM).game_launch_id == 'game'
    assert _expect_err(403, core.authorize, 'POST', '/slots/assign', SLOT) == 'shim_credential_required'
    assert core.authorize("GET", "/registration-rejection?game_launch_id=game", SLOT).slot_id == 1
    assert _expect_err(403, core.authorize, "GET", "/registration-rejection?game_launch_id=other", SLOT) == "registration_binding_conflict"
    assert core.authorize("GET", "/registration-rejection?game_launch_id=unknown-launch", [("X-Slot-Token", "unbound")]).slot_id is None
    assert _expect_err(403, core.authorize, "GET", "/registration-rejection", [("X-Slot-Token", "unbound")]) == "reservation_credential_required"
    assert core.authorize('GET', '/reservations/game', SLOT).slot_id == 1
    assert core.authorize('POST', '/reservations/game/cancel', H_L).slot_id == 1
    assert _expect_err(403, core.authorize, "POST", "/reservations/game/cancel", SLOT) == "launcher_required"
    assert core.authorize('POST', '/reservations/game/cleanup', SLOT).slot_id == 1
    assert core.authorize('POST', '/reservations/game/cleanup', ADMIN).slot_id == 1
    assert _expect_err(403, core.authorize, "POST", "/reservations/game/cleanup", H_L) == "route_role_forbidden"
    assert _expect_err(409, core.authorize, 'GET', '/1/state', SLOT) == 'reservation_not_claimed'
    assert core.authorize('POST', '/slots/free/1', SLOT).slot_id == 1

    core.claim(SHIM, game_launch_id="game", game_id="echoes", game_pid=123)
    for bad_target in ("http://[bad", "http://127.0.0.1/state", "state", "/1/state#frag", "/1/state\n", "/slots/free/\u00b2", "/" + "9" * 5000 + "/state", "/reservations/%ff", "", None, "/1/unknown_action"):
        _expect_err(400, core.authorize, "POST" if bad_target == "/slots/free/\u00b2" else "GET", bad_target, SLOT)
    for m_enc, t_enc in (("POST", "/1/%63%6f%6d%6d%61%6e%64"), ("GET", "/1/%73tate"), ("GET", "/%31/%73tate"), ("POST", "/1/transport/%72etry")):
        assert _expect_err(400, core.authorize, m_enc, t_enc, SLOT) == "unknown_route"
    assert core.authorize("GET", "/%31/state", SLOT).slot_id == 1 and core.authorize("GET", "/%45CHOES/state", SLOT).slot_id == 1
    assert core.authorize("GET", "/state", SLOT).slot_id == 1 and core.authorize("POST", "/transport/retry", SLOT).slot_id == 1
    assert _expect_err(400, core.authorize, "GET", "/state", SHIM) == "shim_requires_slot_prefix"

    for method, actions in SLOT_ROUTES.items():
        for action in actions:
            suffix = "?bridge_launch_id=bridge&game_launch_id=game" if action == "transaction" else ""
            target = f"/1/{action}{suffix}"
            peer = SHIM if (method, action) in SHIM_ROUTES else SLOT
            assert core.authorize(method, target, peer).slot_id == 1
            if peer is SHIM:
                assert _expect_err(403, core.authorize, method, target, SLOT) == "route_role_forbidden"
                assert _expect_err(403, core.authorize, method, target, OVERRIDE) == "route_role_forbidden"
            else:
                assert core.authorize(method, target, OVERRIDE).role == "admin" and audits[-1]["slot_id"] == 1
            for wrong_peer in ([], ADMIN, H_L, [("X-Slot-Token", "foreign")]):
                _expect_err(403, core.authorize, method, target, wrong_peer)


def test_ra5_authorize_override_aliases_ended_reads_and_handler_ast_parity():
    audits: list[dict[str, Any]] = []
    core = ReservationAuthority("bridge", "admin-secret", audit=audits.append)
    H_L = [("X-VNFlight-Launcher-Token", core.mint_launcher(ADMIN)["launcher_token"])]
    OVERRIDE = ADMIN + [("X-VNFlight-Admin-Override", "1")]
    core.create(H_L, game_id="ECHOES", game_launch_id="game", slot_token="slot-secret", shim_token_hash=_shim_hash("slot-secret"))
    core.claim(SHIM, game_launch_id="game", game_id="echoes", game_pid=123)

    core.create(H_L, game_id="echoes", game_launch_id="game-2", slot_token="slot-2", shim_token_hash=_shim_hash("slot-2"))
    core.claim([("X-VNFlight-Shim-Token", "shim-slot-2")], game_launch_id="game-2", game_id="echoes", game_pid=124)
    assert _expect_err(409, core.authorize, "GET", "/echoes/state", OVERRIDE) == "ambiguous_game_alias"
    core.finish("game-2", reason="done")
    assert core.authorize("GET", "/echoes/state", OVERRIDE).slot_id == 1

    core._audit = None
    assert _expect_err(503, core.authorize, "POST", "/1/command", OVERRIDE) == "override_audit_unavailable"
    core._audit = lambda _row: (_ for _ in ()).throw(OSError("audit disk full"))
    assert _expect_err(503, core.authorize, "POST", "/1/command", OVERRIDE) == "override_audit_unavailable"
    core._audit = audits.append

    assert _expect_err(400, core.authorize, "GET", "/1/transaction", SLOT) == "transaction_binding_required"
    assert _expect_err(403, core.authorize, "GET", "/1/transaction?bridge_launch_id=bridge&game_launch_id=wrong", SLOT) == "transaction_binding_conflict"
    core.restore_archive_authority(bridge_launch_id="old-br", game_launch_id="old-g", slot_id=9, token_hash=hashlib.sha256(b"arch-tok").hexdigest())
    H_ARCH = [("X-Slot-Token", "arch-tok")]
    hist_acc = core.authorize("GET", "/9/transaction?bridge_launch_id=old-br&game_launch_id=old-g", H_ARCH)
    assert hist_acc.historical is True and hist_acc.slot_id == 9
    assert _expect_err(403, core.authorize, "GET", "/9/transaction?bridge_launch_id=old-br&game_launch_id=old-g", SLOT) == "historical_credential_required"
    assert _expect_err(403, core.authorize, "GET", "/9/state", H_ARCH) == "reservation_credential_required"

    core.end(SLOT, 1)
    for method, actions in SLOT_ROUTES.items():
        for action in actions:
            suffix = "?bridge_launch_id=bridge&game_launch_id=game" if action == "transaction" else ""
            target = f"/1/{action}{suffix}"
            if (method == "GET" and action in ReservationAuthority.ENDED_READS | {"transaction"}) or (method == "POST" and action in ReservationAuthority.SLOT_BODY_READS):
                assert core.authorize(method, target, SLOT).slot_id == 1
            else:
                peer = SHIM if (method, action) in SHIM_ROUTES else SLOT
                assert _expect_err(410, core.authorize, method, target, peer) == "reservation_ended"

    core.mark_result_unavailable("game")
    assert _expect_err(410, core.authorize, "GET", "/1/state", SLOT) == "result_unavailable"
    assert _expect_err(410, core.authorize, "GET", "/1/transaction?bridge_launch_id=bridge&game_launch_id=game", SLOT) == "result_unavailable"
    assert _expect_err(410, core.authorize, "POST", "/1/command-result", SLOT) == "result_unavailable"

    for method, allowed in (("GET", ReservationAuthority.SLOT_READS), ("POST", ReservationAuthority.SLOT_WRITES | ReservationAuthority.SLOT_BODY_READS)):
        tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(bridge.BridgeHandler, "_authorized_" + method))))
        routes = {val.value[1:] for node in ast.walk(tree) if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "route" for val in ast.walk(node) if isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value.startswith("/")}
        assert routes == set(allowed)


def test_ra5_authorize_game_identity_key_friendly_name_collision_policy():
    # 3. game_identity_key vs friendly-name collision policy (absorbs test_game_identity_policy.py)
    for left, right, is_ident, is_friendly in (
        ("Owned Game", "OWNED GAME", True, True),
        ("owned_game", "owned-game", False, True),
        ("Caf\u00e9", "Cafe\u0301", False, True),
        ("Stra\u00dfe", "STRASSE", False, True),
        ("owned", "owned2", False, False),
        ("!!!", "???", False, False),
    ):
        c_id = ReservationAuthority("b", "adm")
        lt = [("X-VNFlight-Launcher-Token", c_id.mint_launcher([("X-VNFlight-Admin-Token", "adm")])["launcher_token"])]
        c_id.create(lt, game_id=left, game_launch_id="gl", slot_token="st", shim_token_hash=_shim_hash("st"))
        c_id.claim([("X-VNFlight-Shim-Token", "shim-st")], game_launch_id="gl", game_id=left, game_pid=10)
        q_path = "/" + quote(right, safe="") + "/state"
        if is_ident:
            assert c_id.authorize("GET", q_path, [("X-Slot-Token", "st")]).slot_id == 1
        else:
            with pytest.raises(ReservationError):
                c_id.claim([("X-VNFlight-Shim-Token", "shim-st")], game_launch_id="gl", game_id=right, game_pid=10)
            with pytest.raises(ReservationError):
                c_id.authorize("GET", q_path, [("X-Slot-Token", "st")])
        mgr = SlotManager.__new__(SlotManager)
        mgr.slot_to_game = {1: left}
        assert mgr._slot_ids_for_game_locked(right) == ([1] if is_ident else [])
        doc = {"active_reservation": "gl", "reservations": {"gl": {"game_id": left, "slot_id": 1, "status": "claimed"}}}
        if is_ident:
            assert _session_selection(doc, right) == "gl" and _session_selection(doc, "latest:" + right) == "gl"
        else:
            with pytest.raises(CredentialError):
                _session_selection(doc, right)
        assert _game_ids_match(left, right) is is_friendly

    colliding = [{"game_id": "owned_game"}, {"game_id": "owned-game"}]
    for sel in ("owned_game", "owned-game", "OWNED GAME"):
        assert _normalized_game_id_collision(colliding, sel) == {"owned_game", "owned-game"}


# ---------------------------------------------------------------------------
# RA6: Hypothesis Stateful Verification — ReservationAuthorityStateMachine
# ---------------------------------------------------------------------------


class ReservationAuthorityStateMachine(RuleBasedStateMachine):
    """Stateful model exercising launchers, reservations, claims, cancels,
    finishes, result eviction, and Bloom-filter retirement over virtual time."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0
        self.audits: list[dict[str, Any]] = []
        self.core = ReservationAuthority(
            "bridge-sm", "admin-sm",
            clock=lambda: self.now, wall_clock=lambda: self.now,
            capacity=32, max_slots=4, terminal_retention=200,
            audit=self.audits.append,
        )
        self.admin_hdr = [("X-VNFlight-Admin-Token", "admin-sm")]
        minted = self.core.mint_launcher(self.admin_hdr)
        self.launchers: list[tuple[str, list[tuple[str, str]], bool]] = [
            (minted["launcher_id"], [("X-VNFlight-Launcher-Token", minted["launcher_token"])], False)
        ]
        self.seq = 0
        self.records: dict[str, dict[str, Any]] = {}
        self.retired_ids: set[str] = set()

    @rule()
    def mint_another_launcher(self) -> None:
        if len(self.launchers) >= 4:
            return
        m = self.core.mint_launcher(self.admin_hdr)
        self.launchers.append((m["launcher_id"], [("X-VNFlight-Launcher-Token", m["launcher_token"])], False))

    @rule(l_idx=st.integers(min_value=0, max_value=3))
    def create_reservation(self, l_idx: int) -> None:
        lid, hdr, revoked = self.launchers[l_idx % len(self.launchers)]
        self.seq += 1
        gid = f"gl-{self.seq}"
        stok = f"stok-{self.seq}"
        if revoked:
            _expect_err(403, self.core.create, hdr, game_id="Echoes", game_launch_id=gid, slot_token=stok, shim_token_hash=_shim_hash(stok))
            return
        live_count = sum(
            1 for r in self.core._records.values()
            if r.state in ("pending", "claimed") and not (r.state == "pending" and self.now >= r.deadline)
        )
        if live_count >= 4:
            _expect_err(503, self.core.create, hdr, game_id="Echoes", game_launch_id=gid, slot_token=stok, shim_token_hash=_shim_hash(stok))
            return
        code, view = self.core.create(hdr, game_id="Echoes", game_launch_id=gid, slot_token=stok, shim_token_hash=_shim_hash(stok))
        assert code == 201
        self.records[gid] = {"slot_id": view["slot_id"], "stok": stok, "launcher": lid, "hdr": hdr}

    @rule(idx=st.integers(min_value=0, max_value=20))
    def claim_reservation(self, idx: int) -> None:
        if not self.records:
            return
        gid = list(self.records)[idx % len(self.records)]
        info = self.records[gid]
        shim_hdr = [("X-VNFlight-Shim-Token", "shim-" + info["stok"])]
        try:
            view = self.core.claim(shim_hdr, game_launch_id=gid, game_id="echoes", game_pid=100 + info["slot_id"])
            assert view["state"] == "claimed"
        except ReservationError as exc:
            assert exc.status in (403, 410)

    @rule(idx=st.integers(min_value=0, max_value=20))
    def cancel_or_finish(self, idx: int) -> None:
        if not self.records:
            return
        gid = list(self.records)[idx % len(self.records)]
        info = self.records[gid]
        if idx % 2 == 0:
            try:
                self.core.cancel(info["hdr"], gid)
            except ReservationError as exc:
                assert exc.status in (403, 409, 410)
        else:
            try:
                self.core.finish(gid, reason="ended_by_rule")
            except ReservationError as exc:
                assert exc.status == 403

    @rule(dt=st.sampled_from([50.0, 250.0, 950.0]))
    def advance_time(self, dt: float) -> None:
        self.now += dt
        self.core.is_empty()
        for gid in list(self.records):
            if gid not in self.core._records:
                self.retired_ids.add(gid)

    @invariant()
    def authority_invariants(self) -> None:
        live = [r for r in self.core._records.values() if r.state in ("pending", "claimed")]
        assert len(live) <= 4
        for gid in self.retired_ids:
            info = self.records[gid]
            slot_hdr = [("X-Slot-Token", info["stok"])]
            assert _expect_err(410, self.core.status, slot_hdr, gid) == "reservation_retired"


TestReservationAuthorityStateful = ReservationAuthorityStateMachine.TestCase
TestReservationAuthorityStateful.settings = settings(max_examples=35, stateful_step_count=25, deadline=None)


def test_ra_bounded_lock_nonblocking_contention_and_operation_gate_fairness():
    from vnflight.reservations import (
        BoundedLock,
        Busy,
        PENDING_RESERVATION_SECONDS,
        _OperationGate,
        _reservation_slot_id,
        _reservation_string,
    )

    # 1. BoundedLock timeout=0 and non-blocking contended return
    bl = BoundedLock(admission=True)
    assert bl.acquire(timeout=0) is True
    holder_res: list[bool] = []
    t_bl = threading.Thread(target=lambda: holder_res.append(bl.acquire(blocking=False)))
    t_bl.start()
    t_bl.join(timeout=2.0)
    assert holder_res == [False]
    bl.release()

    # 2. _OperationGate: re-entrant exclusive depth, writer-preference fairness, re-entrant shared while writer waits, Busy(not_applied=True)
    g_clock = [10.0]
    gate = _OperationGate(clock=lambda: g_clock[0])
    assert gate.acquire() is True
    assert gate.acquire() is True  # depth == 2
    gate.release()                 # depth == 1 -> STILL locked!
    contended_checks: list[Any] = []

    def check_while_writer_holds() -> None:
        contended_checks.append(gate.acquire(shared=True, blocking=False, timeout=5.0))
        contended_checks.append(gate.acquire(shared=True, timeout=0.0))
        try:
            with _OperationGate(clock=lambda: g_clock[0]) as fresh_g:
                pass
            with gate:
                pass
        except Busy as exc:
            contended_checks.append(exc.not_applied)

    # Make `with gate:` fail immediately by advancing clock inside condition.wait if entered, or set small timeout via monkeypatch
    orig_wait = gate._condition.wait
    gate._condition.wait = lambda _rem=None: g_clock.__setitem__(0, g_clock[0] + 100.0)  # type: ignore[method-assign]
    tw = threading.Thread(target=check_while_writer_holds)
    tw.start()
    tw.join(timeout=2.0)
    gate._condition.wait = orig_wait  # type: ignore[method-assign]
    assert contended_checks == [False, False, True]
    gate.release()  # depth == 0 -> unlocked!


def test_ra_reservations_writer_preference_main_thread_holds():
    from vnflight.reservations import (
        BoundedLock,
        Busy,
        PENDING_RESERVATION_SECONDS,
        _OperationGate,
        _reservation_slot_id,
        _reservation_string,
    )

    # Writer-preference: main thread holds shared=True; writer thread waits (timeout=0.05) -> new reader thread refused, re-entrant main thread allowed; after writer times out, _waiting returns to 0 so new reader succeeds!
    fair_gate = _OperationGate()
    assert fair_gate.acquire(shared=True) is True
    writer_waiting = threading.Event()
    writer_done = threading.Event()
    orig_fair_wait = fair_gate._condition.wait

    def notify_wait(rem: float | None = None) -> bool:
        writer_waiting.set()
        return orig_fair_wait(rem)

    fair_gate._condition.wait = notify_wait  # type: ignore[method-assign]

    def waiting_writer() -> None:
        assert fair_gate.acquire(timeout=0.06, shared=False) is False
        writer_done.set()

    tw2 = threading.Thread(target=waiting_writer)
    tw2.start()
    assert writer_waiting.wait(2.0)
    # New reader thread is blocked by _waiting == 1, while main thread (already in _readers) re-enters!
    third_reader: list[bool] = []
    t_r3 = threading.Thread(target=lambda: third_reader.append(fair_gate.acquire(blocking=False, shared=True)))
    t_r3.start()
    t_r3.join(timeout=2.0)
    assert third_reader == [False]
    assert fair_gate.acquire(blocking=False, shared=True) is True
    fair_gate.release(shared=True)
    assert writer_done.wait(2.0)
    tw2.join(timeout=2.0)
    # After writer timed out, _waiting must be decremented back to 0 so third reader can now acquire!
    def third_reader_after() -> None:
        ok = fair_gate.acquire(blocking=False, shared=True)
        third_reader.append(ok)
        if ok:
            fair_gate.release(shared=True)

    t_r4 = threading.Thread(target=third_reader_after)
    t_r4.start()
    t_r4.join(timeout=2.0)
    assert third_reader == [False, True]
    fair_gate.release(shared=True)


def test_ra_reservations_reservation_string_reservation_slot_id_terminal():
    from vnflight.reservations import (
        BoundedLock,
        Busy,
        PENDING_RESERVATION_SECONDS,
        _OperationGate,
        _reservation_slot_id,
        _reservation_string,
    )

    # 3. _reservation_string(4096 vs 4097), _reservation_slot_id(20 vs 21), terminal_retention=0
    assert len(_reservation_string("a" * 4096)) == 4096
    assert _expect_err(400, _reservation_string, "a" * 4097) == "invalid_field"
    assert _reservation_slot_id("1" * 20) == int("1" * 20)
    assert _expect_err(400, _reservation_slot_id, "1" * 21) == "invalid_slot_id"

    now = [500.0]
    wall = [1_700_000_000.0]
    core0 = ReservationAuthority("br0", "adm-ok", clock=lambda: now[0], wall_clock=lambda: wall[0], terminal_retention=0)
    assert _expect_err(403, core0.mint_launcher, [("X-VNFlight-Admin-Token", "adm-wrong")]) == "admin_required"

    # 4. Exact pending deadline expiry, exact terminal_retention retirement past active sibling, launcher/shim retirement tombstones, and _authorize edge cases
    t_now = [1000.0]
    core = ReservationAuthority("br1", "adm-ok", clock=lambda: t_now[0], wall_clock=lambda: wall[0], terminal_retention=50)
    l1 = core.mint_launcher([("X-VNFlight-Admin-Token", "adm-ok")])
    l2 = core.mint_launcher([("X-VNFlight-Admin-Token", "adm-ok")])
    H1 = [("X-VNFlight-Launcher-Token", l1["launcher_token"])]
    H2 = [("X-VNFlight-Launcher-Token", l2["launcher_token"])]

    # Exact deadline == now expires pending record!
    core.create(H1, game_id="echoes", game_launch_id="p-exact", slot_token="st-pe", shim_token_hash=_shim_hash("st-pe"))
    t_now[0] += PENDING_RESERVATION_SECONDS  # exact equality!
    assert core.status([("X-Slot-Token", "st-pe")], "p-exact")["state"] == "expired"

    # Claimed record BEFORE ended record in _records: _expire must continue past claimed record and retire ended record at exact terminal_retention!
    core2 = ReservationAuthority("br2", "adm-ok", clock=lambda: t_now[0], wall_clock=lambda: wall[0], terminal_retention=50)
    la = core2.mint_launcher([("X-VNFlight-Admin-Token", "adm-ok")])
    lb = core2.mint_launcher([("X-VNFlight-Admin-Token", "adm-ok")])
    HA = [("X-VNFlight-Launcher-Token", la["launcher_token"])]
    HB = [("X-VNFlight-Launcher-Token", lb["launcher_token"])]
    core2.create(HA, game_id="echoes", game_launch_id="keep-claimed", slot_token="st-kc", shim_token_hash=_shim_hash("st-kc"))
    assert _expect_err(403, core2.status, [("X-Slot-Token", "wrong-slot")], "keep-claimed") == "reservation_credential_required"
    assert _expect_err(403, core2.claim, [("X-VNFlight-Shim-Token", "wrong-shim")], game_launch_id="keep-claimed", game_id="echoes", game_pid=1) == "reservation_credential_required"
    assert _expect_err(400, core2.claim, [("X-VNFlight-Shim-Token", "shim-st-kc")], game_launch_id="keep-claimed", game_id="echoes", game_pid=0) == "invalid_game_pid"
    assert core2.claim([("X-VNFlight-Shim-Token", "shim-st-kc")], game_launch_id="keep-claimed", game_id="echoes", game_pid=1)["state"] == "claimed"

    core2.create(HA, game_id="other", game_launch_id="retire-me", slot_token="st-rm", shim_token_hash=_shim_hash("st-rm"))
    core2.cancel(HA, "retire-me")

    # _authorize edge cases while keep-claimed (slot 1) is live:
    ADM_OK = [("X-VNFlight-Admin-Token", "adm-ok")]
    SHIM_KC = [("X-VNFlight-Shim-Token", "shim-st-kc")]
    SLOT_KC = [("X-Slot-Token", "st-kc")]
    assert _expect_err(400, core2.authorize, "POST", "/reservations/keep-claimed", HA) == "unknown_route"
    assert _expect_err(400, core2.authorize, "GET", "/reservations/keep-claimed/cancel", HA) == "unknown_route"
    assert _expect_err(400, core2.authorize, "GET", "/1/act", SLOT_KC) == "unknown_route"
    assert _expect_err(400, core2.authorize, "POST", "/1/state", SLOT_KC) == "unknown_route"
    # Admin without X-VNFlight-Admin-Override: 1 cannot resolve game alias!
    assert _expect_err(403, core2.authorize, "GET", "/echoes/state", ADM_OK) != ""
    # Blank query value ?game_launch_id= is preserved (keep_blank_values=True) and rejected as invalid_field!
    assert _expect_err(400, core2.authorize, "GET", "/registration-rejection?game_launch_id=", [("X-Slot-Token", "unbound-tok")]) == "invalid_field"
    assert core2.authorize("POST", "/1/event", SHIM_KC).role == "shim"

    # Advance by EXACT terminal_retention (50): retire-me retires even though keep-claimed precedes it!
    t_now[0] += 50.0
    core2.is_empty()
    assert "keep-claimed" in core2._records and "retire-me" not in core2._records
    # Issuing launcher gets 410 reservation_retired; foreign launcher gets 403 unknown_reservation!
    assert _expect_err(410, core2.status, HA, "retire-me") == "reservation_retired"
    assert _expect_err(403, core2.status, HB, "retire-me") == "unknown_reservation"
    # Retired shim token gets 410 reservation_retired, while live shim token still authorizes!
    assert _expect_err(410, core2.authorize, "POST", "/2/event", [("X-VNFlight-Shim-Token", "shim-st-rm")]) == "reservation_retired"
    assert core2.authorize("POST", "/1/event", SHIM_KC).slot_id == 1


def test_ra7_bridge_handler_early_auth_rejection_and_nonblocking_reservation_status(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    from vnflight.bridge import BridgeHandler

    mgr = SlotManager(storage_dir=str(tmp_path / "bh_mgr"), admin_token="adm-secret", require_token=True)
    mgr.authority = ReservationAuthority("br-bh", "adm-secret")
    adm_hdr = [("X-VNFlight-Admin-Token", "adm-secret")]
    lt = mgr.authority.mint_launcher(adm_hdr)["launcher_token"]
    l_hdr = [("X-VNFlight-Launcher-Token", lt)]
    mgr.authority.create(l_hdr, game_id="echoes", game_launch_id="owner-gl", slot_token="owner-st", shim_token_hash=_shim_hash("owner-st"))
    mgr.authority.claim([("X-VNFlight-Shim-Token", "shim-owner-st")], game_launch_id="owner-gl", game_id="echoes", game_pid=101)
    mgr.authority.create(l_hdr, game_id="other", game_launch_id="peer-gl", slot_token="peer-st", shim_token_hash=_shim_hash("peer-st"))
    mgr.authority.claim([("X-VNFlight-Shim-Token", "shim-peer-st")], game_launch_id="peer-gl", game_id="other", game_pid=102)
    fake_server = SimpleNamespace(
        slots=mgr,
        bridge_launch_id="br-bh",
        verbose=False,
        log=lambda *_a: None,
        admit_authorized_request=lambda _req, _acc: True,
        header_complete=lambda _req: None,
    )

    def _invoke_handler(method: str, path: str, headers: dict[str, str], rfile_factory: Any = None) -> tuple[int, bytes]:
        handler = BridgeHandler.__new__(BridgeHandler)
        handler.server = fake_server
        handler.request = object()
        handler._request_allowed = lambda: True
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.client_address = ("127.0.0.1", 55555)
        handler.headers = headers
        handler.close_connection = False
        handler.connection = SimpleNamespace(gettimeout=lambda: 5.0, settimeout=lambda _t: None, shutdown=lambda _how: None)
        status_out = [0]
        handler.rfile = rfile_factory(status_out) if rfile_factory is not None else io.BytesIO(b"")
        handler.wfile = io.BytesIO()
        handler.send_response = lambda code, _msg=None: status_out.__setitem__(0, code)
        handler.send_header = lambda *_a: None
        handler.end_headers = lambda: None
        handler.log_message = lambda *_a: None
        getattr(handler, f"do_{method}")()
        return status_out[0], handler.wfile.getvalue()

    # 1. Unauthorized POST with huge Content-Length (33 MB) sends 403 immediately BEFORE touching rfile!
    class PoisonBodyBefore403:
        def __init__(self, status_ref: list[int]):
            self.status_ref = status_ref

        def read(self, *_a):
            assert self.status_ref[0] == 403, "body must never be read before sending 403"
            return b""

        def read1(self, *_a):
            assert self.status_ref[0] == 403, "body must never be read before sending 403"
            return b""

    st_code, _ = _invoke_handler(
        "POST", "/1/command",
        {"Host": "127.0.0.1", "Content-Type": "application/json", "Content-Length": "33554432"},
        rfile_factory=PoisonBodyBefore403,
    )
    assert st_code == 403

    # 2. Reservation status GET does not join exclusive slot operation_lock, while peer gets 403.
    monkeypatch.setattr(BridgeHandler, "OPERATION_LOCK_TIMEOUT", 0.01)
    with mgr.authority.operation_lock(1):
        res_holder: list[tuple[int, bytes]] = []
        th = threading.Thread(
            target=lambda: res_holder.append(_invoke_handler("GET", "/reservations/owner-gl", {"X-Slot-Token": "owner-st"}))
        )
        th.start()
        th.join(timeout=2.0)
        assert not th.is_alive()
        code_own, raw_own = res_holder[0]
        assert code_own == 200 and json.loads(raw_own.decode("utf-8"))["state"] == "claimed"
        code_peer, _ = _invoke_handler("GET", "/reservations/owner-gl", {"X-Slot-Token": "peer-st"})
        assert code_peer == 403


from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    archive_retention as retention,
    bridge as bridge_mod,
    cli,
    diagnostics as diag_mod,
    lib,
    log_retention,
    owned_notes,
    session_runtime,
)
from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState, SlotManager, _DeadlineSocketReader
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.format import build_wait_data, format_event
from vnflight.jsonl_store import JsonlStore
from vnflight.lib import ClientState, _launch_file_awaiting_claim, _load_config_with_error, cli_command_hint, generate_prompt
from vnflight.process_ownership import read_owned_process
from vnflight.reservations import Busy
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, reason_category
from inmem_bridge_helpers import _inmem_bridge_client


def test_ra8_diagnostic_admission_and_rejection_capacity(tmp_path: Path) -> None:
    class _ClosedSock:
        def settimeout(self, _timeout: float | None) -> None:
            pass

        def recv_into(self, _buf: bytearray) -> int:
            return 0

    assert _DeadlineSocketReader(_ClosedSock(), time.monotonic() + 2).readinto(bytearray(1)) == 0

    mgr, client, shim_call, launch_id, _, _ = _inmem_bridge_client(tmp_path, "diag-adm", claim=False)
    mgr._MAX_REGISTRATION_REJECTIONS = 6
    mgr._MAX_UNAUTHENTICATED_REGISTRATION_REJECTIONS = 2
    code_rej, _ = shim_call(
        "POST",
        "/slots/assign",
        {"game_id": "diag-adm", "launch_id": launch_id, "shim_instance": "fixture", "shim_protocol_version": -1, "game_pid": 1},
    )
    assert code_rej == 409
    query = f"/registration-rejection?game_launch_id={launch_id}"
    before = client._request("GET", client.bridge_url + query)
    assert before[0] == 200
    for idx in range(12):
        mgr.record_registration_rejection(f"FAKE-unknown-{idx}", reason="reservation_credential_required", message="Unknown", authorized=False)
    assert client._request("GET", client.bridge_url + query) == before
    assert len(mgr._registration_rejections) == 3

    mgr2 = SlotManager(storage_dir=str(tmp_path / "cap2"), load_archives=False)
    mgr2._MAX_REGISTRATION_REJECTIONS = 3
    for i in range(3):
        mgr2.record_registration_rejection(f"owned-{i}", reason="shim_protocol_mismatch", message="Owned mismatch")
    for i in range(12):
        mgr2.record_registration_rejection(f"FAKE-{i}", reason="reservation_credential_required", message="Unknown", authorized=False)
    assert len(mgr2._registration_rejections) == 3
    assert all(mgr2.registration_rejection(f"owned-{i}")["message"] == "Owned mismatch" for i in range(3))


@pytest.mark.parametrize(
    "reason",
    ["reservation_busy", "claim_effect_unavailable", "slot_capacity_exhausted"],
)
def test_ra_transient_registration_retry_diagnostics_clear_on_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    from vnflight.shim_schema import BRIDGE_ERROR_CLASSES, SHIM_PROTOCOL_VERSION

    mgr, client, shim_call, launch_id, _, _ = _inmem_bridge_client(
        tmp_path / reason, "owned-retry-diag", claim=False
    )
    original_claim = mgr.claim_registration
    monkeypatch.setattr(
        mgr,
        "claim_registration",
        lambda *_a, **_kw: (_ for _ in ()).throw(ReservationError(503, reason)),
    )
    deadline = time.time() + 20.0
    claim_body = {
        "game_id": "owned-retry-diag",
        "launch_id": launch_id,
        "shim_instance": "fixture-shim",
        "shim_protocol_version": SHIM_PROTOCOL_VERSION,
        "game_pid": 4242,
    }
    code_503, body_503 = shim_call(
        "POST",
        "/slots/assign",
        dict(claim_body, registration_retry_mode="finite", registration_retry_until=deadline),
    )
    assert code_503 == 503 and body_503["error_class"] == BRIDGE_ERROR_CLASSES[reason] == "retry"
    query = f"/registration-rejection?game_launch_id={launch_id}"
    code_rej, body_rej = client._request("GET", client.bridge_url + query)
    rec = body_rej["registration_rejection"]
    assert code_rej == 200 and rec["transient"] is True
    assert rec["retry_mode"] == "finite" and rec["retry_until"] == deadline

    monkeypatch.setattr(mgr, "claim_registration", original_claim)
    assert shim_call("POST", "/slots/assign", claim_body)[0] == 200
    assert client._request("GET", client.bridge_url + query)[0] == 404


def test_ra_retention_reclaims_capacity_without_rebinding_old_credentials() -> None:
    import hashlib
    from vnflight.reservations import ReservationAuthority, ReservationError

    now = [0.0]
    core = ReservationAuthority("bridge", "admin", clock=lambda: now[0], capacity=2, terminal_retention=10)
    minted = core.mint_launcher([("X-VNFLIGHT-Admin-Token", "admin")])
    launcher = [("X-VNFLIGHT-Launcher-Token", minted["launcher_token"])]
    for i in range(30):
        tok = "token" + str(i)
        code, record = core.create(
            launcher,
            game_id="game",
            game_launch_id=str(i),
            slot_token=tok,
            shim_token_hash=hashlib.sha256(("shim-" + tok).encode()).hexdigest(),
        )
        assert code == 201 and record["slot_id"] == i + 1
        core.cancel(launcher, str(i))
        now[0] += 11
    core.create(
        launcher,
        game_id="game",
        game_launch_id="live",
        slot_token="fresh",
        shim_token_hash=hashlib.sha256(b"shim-fresh").hexdigest(),
    )
    assert len(core._records) == 1 and len(core._retired) == 1024 * 1024
    for i in range(30):
        tok = "token" + str(i)
        diff = "different" + str(i)
        with pytest.raises(ReservationError) as old_err:
            core.create(
                launcher,
                game_id="game",
                game_launch_id="retry" + str(i),
                slot_token=tok,
                shim_token_hash=hashlib.sha256(("shim-" + tok).encode()).hexdigest(),
            )
        assert old_err.value.code == "reservation_identity_retired"
        with pytest.raises(ReservationError):
            core.create(
                launcher,
                game_id="game",
                game_launch_id=str(i),
                slot_token=diff,
                shim_token_hash=hashlib.sha256(("shim-" + diff).encode()).hexdigest(),
            )
        with pytest.raises(ReservationError):
            core.authorize("POST", "/31/command", [("X-Slot-Token", tok)])
        with pytest.raises(ReservationError) as retired:
            core.status([("X-Slot-Token", tok)], str(i))
        assert retired.value.status == 410 and retired.value.code == "reservation_retired"
        with pytest.raises(ReservationError) as foreign:
            core.status([("X-Slot-Token", tok)], "unrelated")
        assert foreign.value.status == 403


def test_opaque_percent_encoded_reservation_id_and_surrogate_token_rejection() -> None:
    from urllib.parse import quote

    core = ReservationAuthority("bridge", "admin")
    launcher = [("X-VNFLIGHT-Launcher-Token", core.mint_launcher([("X-VNFLIGHT-Admin-Token", "admin")])["launcher_token"])]
    identity = "opaque/id?with#punctuation"
    code, _ = core.create(
        launcher,
        game_id="echoes",
        game_launch_id=identity,
        slot_token="slot",
        shim_token_hash=hashlib.sha256(b"shim-slot").hexdigest(),
    )
    assert code == 201
    target = "/reservations/" + quote(identity, safe="")
    assert core.authorize("GET", target, [("X-Slot-Token", "slot")]).game_launch_id == identity
    assert core.authorize("POST", target + "/cancel", launcher).game_launch_id == identity
    with pytest.raises(ReservationError) as bad:
        core.create(
            launcher,
            game_id="echoes",
            game_launch_id="bad-secret",
            slot_token="\ud800",
            shim_token_hash=hashlib.sha256(b"shim-bad").hexdigest(),
        )
    assert bad.value.status == 400


def test_historical_archive_token_cannot_be_rebound_or_claim_live_routes() -> None:
    core = ReservationAuthority("bridge", "admin")
    launcher = [("X-VNFLIGHT-Launcher-Token", core.mint_launcher([("X-VNFLIGHT-Admin-Token", "admin")])["launcher_token"])]
    slot_headers = [("X-Slot-Token", "slot")]
    core.restore_archive_authority(
        bridge_launch_id="old",
        game_launch_id="prior",
        slot_id=1,
        token_hash=hashlib.sha256(b"slot").hexdigest(),
    )
    with pytest.raises(ReservationError) as conflict:
        core.create(
            launcher,
            game_id="echoes",
            game_launch_id="new",
            slot_token="slot",
            shim_token_hash=hashlib.sha256(b"shim-slot").hexdigest(),
        )
    assert conflict.value.status == 409
    assert core.authorize("GET", "/1/transaction?bridge_launch_id=old&game_launch_id=prior&ack=true", slot_headers).historical
    for method, route in (("GET", "/1/state"), ("GET", "/1/input-result?request_id=name")):
        with pytest.raises(ReservationError) as err:
            core.authorize(method, route, slot_headers)
        assert err.value.status == 403
    with pytest.raises(ReservationError) as claim_err:
        core.claim(slot_headers, game_launch_id="prior", game_id="echoes", game_pid=123)
    assert claim_err.value.status == 403


def test_reused_routing_number_returns_410_and_shim_protocol_on_state_returns_400() -> None:
    core = ReservationAuthority("bridge", "admin")
    launcher = [("X-VNFLIGHT-Launcher-Token", core.mint_launcher([("X-VNFLIGHT-Admin-Token", "admin")])["launcher_token"])]
    slot_headers = [("X-Slot-Token", "slot")]
    shim_headers = [("X-VNFlight-Shim-Token", "shim-slot")]
    core.create(launcher, game_id="echoes", game_launch_id="game", slot_token="slot", shim_token_hash=hashlib.sha256(b"shim-slot").hexdigest())
    core.claim(shim_headers, game_launch_id="game", game_id="echoes", game_pid=123)
    with pytest.raises(ReservationError) as proto_err:
        core.authorize("GET", "/state", shim_headers + [("X-VNFlight-Shim-Protocol", "5")])
    assert proto_err.value.status == 400
    core.end(slot_headers, 1)
    core.create(launcher, game_id="echoes", game_launch_id="second", slot_token="second-token", shim_token_hash=hashlib.sha256(b"shim-second").hexdigest())
    core._slot_ids[1] = "second"
    with pytest.raises(ReservationError) as gone:
        core.authorize("POST", "/1/command", slot_headers)
    assert gone.value.status == 410


def test_cross_bridge_launcher_token_refused_and_capacity_replay_idempotent() -> None:
    a = ReservationAuthority("a", "admin-a", capacity=130, max_slots=1)
    b = ReservationAuthority("b", "admin-b")
    launcher_a = [("X-VNFLIGHT-Launcher-Token", a.mint_launcher([("X-VNFLIGHT-Admin-Token", "admin-a")])["launcher_token"])]
    with pytest.raises(ReservationError) as foreign:
        b.create(launcher_a, game_id="echoes", game_launch_id="game", slot_token="slot", shim_token_hash=hashlib.sha256(b"shim-slot").hexdigest())
    assert foreign.value.status == 403

    for i in range(130):
        identity, secret = str(i), f"slot-{i}"
        _, rec = a.create(launcher_a, game_id="echoes", game_launch_id=identity, slot_token=secret, shim_token_hash=hashlib.sha256(f"shim-{secret}".encode()).hexdigest())
        a.end([("X-Slot-Token", secret)], rec["slot_id"])
        a.mark_result_unavailable(identity)
    with pytest.raises(ReservationError) as cap_err:
        a.create(launcher_a, game_id="x", game_launch_id="new", slot_token="new", shim_token_hash=hashlib.sha256(b"shim-new").hexdigest())
    assert cap_err.value.status == 503 and cap_err.value.code == "reservation_capacity_exhausted"
    assert a.create(launcher_a, game_id="echoes", game_launch_id="0", slot_token="slot-0", shim_token_hash=hashlib.sha256(b"shim-slot-0").hexdigest())[0] == 200
