import hashlib
import http.client
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

import pytest

from vnflight.reservations import ReservationAuthority, ReservationError


ADMIN = [("X-VNFLIGHT-Admin-Token", "admin")]
SLOT = [("X-Slot-Token", "slot")]
SHIM = [("X-VNFlight-Shim-Token", "shim-slot")]
SHIM_ROUTES = {("GET", "action"), ("GET", "command"), ("POST", "event"), ("POST", "request"), ("POST", "transport")}

def shim_hash(token):
    return hashlib.sha256(("shim-" + token).encode("utf-8", errors="surrogatepass")).hexdigest()
# Contract list deliberately independent of the implementation's allow-list.
SLOT_ROUTES = {
    "GET": ("status", "state", "screen", "game_state", "pending", "transcript",
            "input-result", "context", "inventory", "screenshot", "transport",
            "transaction", "action", "command"),
    "POST": ("act", "command", "config", "reset", "inventory", "transport/retry",
             "event", "request", "transport", "command-result", "visual-history"),
}


@pytest.fixture
def authority():
    now = [1000.0]
    audit = []
    core = ReservationAuthority("bridge", "admin", clock=lambda: now[0], wall_clock=lambda: now[0],
                                 audit=audit.append)
    minted = core.mint_launcher(ADMIN)
    launcher = [("X-VNFLIGHT-Launcher-Token", minted["launcher_token"])]
    return core, launcher, now, audit, minted


def created(core, launcher, identity="game", token="slot"):
    status, record = core.create(launcher, game_id="ECHOES", game_launch_id=identity, slot_token=token, shim_token_hash=shim_hash(token))
    assert status == 201
    return record


def claimed(core, launcher):
    result = created(core, launcher)
    core.claim(SHIM, game_launch_id="game", game_id="echoes", game_pid=123)
    return result


def failure(status, fn, *args, **kwargs):
    with pytest.raises(ReservationError) as caught:
        fn(*args, **kwargs)
    assert caught.value.status == status
    return caught.value.code


def test_lost_create_response_replays_without_new_slot_or_extended_ttl(authority):
    core, launcher, now, _, _ = authority
    first = created(core, launcher)
    now[0] += 700
    status, replay = core.create(launcher, game_id="echoes", game_launch_id="game", slot_token="slot", shim_token_hash=shim_hash("slot"))
    assert status == 200 and replay == first
    failure(409, core.create, launcher, game_id="other", game_launch_id="game", slot_token="slot", shim_token_hash=shim_hash("slot"))
    second = core.mint_launcher(ADMIN)
    foreign = [("X-VNFLIGHT-Launcher-Token", second["launcher_token"])]
    failure(409, core.create, foreign, game_id="echoes", game_launch_id="game", slot_token="slot", shim_token_hash=shim_hash("slot"))
    assert not core.is_empty()
    now[0] = 1900
    assert core.is_empty()
    assert core.status(SLOT, "game")["state"] == "expired"
    failure(410, core.claim, SHIM, game_launch_id="game", game_id="echoes", game_pid=123)
    assert core.create(launcher, game_id="echoes", game_launch_id="game", slot_token="slot", shim_token_hash=shim_hash("slot"))[1]["state"] == "expired"


def test_claim_is_idempotent_and_binds_native_game_and_process(authority):
    core, launcher, _, _, _ = authority
    created(core, launcher)
    effects = []
    args = dict(game_launch_id="game", game_id="Echoes", game_pid=123, effect=effects.append)
    first = core.claim(SHIM, **args)
    assert core.claim(SHIM, **args) == first
    assert effects == [1]
    failure(409, core.claim, SHIM, **dict(args, game_pid=456))
    failure(409, core.claim, SHIM, **dict(args, game_id="foreign"))
    failure(403, core.claim, ADMIN, **args)
    failure(409, core.cancel, launcher, "game")


def test_effect_failure_is_retryable_without_publishing_claim_or_free(authority):
    core, launcher, _, _, _ = authority
    created(core, launcher)
    def broken(_):
        raise OSError("storage unavailable")
    failure(503, core.claim, SHIM, game_launch_id="game", game_id="echoes", game_pid=123, effect=broken)
    assert core.status(SLOT, "game")["state"] == "pending"
    core.claim(SHIM, game_launch_id="game", game_id="echoes", game_pid=123)
    failure(503, core.end, SLOT, 1, effect=broken)
    assert core.status(SLOT, "game")["state"] == "claimed"


def test_claim_cancel_race_has_one_winner(authority):
    core, launcher, _, _, _ = authority
    for index in range(30):
        identity, token = "race-" + str(index), "token-" + str(index)
        created(core, launcher, identity, token)
        slot_headers = [("X-Slot-Token", token)]
        barrier = threading.Barrier(2)
        def compete(claim):
            barrier.wait(timeout=3)
            try:
                if claim:
                    return core.claim([("X-VNFlight-Shim-Token", "shim-" + token)], game_launch_id=identity, game_id="echoes", game_pid=123)["state"]
                return core.cancel(launcher, identity)["state"]
            except ReservationError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(compete, True), pool.submit(compete, False)
            outcomes = {a.result(), b.result()}
        assert outcomes in ({"claimed", 409}, {"cancelled", 410})
        if "claimed" in outcomes:
            core.end(slot_headers, core.status(slot_headers, identity)["slot_id"])


def test_revocation_cancels_pending_but_preserves_claimed_slot(authority):
    core, launcher, _, _, minted = authority
    claimed(core, launcher)
    created(core, launcher, "pending", "pending-token")
    core.revoke_launcher(ADMIN, minted["launcher_id"])
    assert core.status(SLOT, "game")["state"] == "claimed"
    assert core.status([("X-Slot-Token", "pending-token")], "pending")["end_reason"] == "launcher_revoked"
    failure(403, core.create, launcher, game_id="x", game_launch_id="new", slot_token="fresh", shim_token_hash=shim_hash("fresh"))
    core.authorize("GET", "/1/state", SLOT)


def test_body_eviction_preserves_terminal_token_and_metadata_capacity():
    core = ReservationAuthority("bridge", "admin", capacity=130, max_slots=1)
    token = core.mint_launcher(ADMIN)["launcher_token"]
    launcher = [("X-VNFLIGHT-Launcher-Token", token)]
    for i in range(130):
        identity, secret = str(i), "slot-" + str(i)
        record = created(core, launcher, identity, secret)
        headers = [("X-Slot-Token", secret)]
        core.end(headers, record["slot_id"])
        core.mark_result_unavailable(identity)
    headers = [("X-Slot-Token", "slot-0")]
    assert core.status(headers, "0")["state"] == "ended"
    failure(410, core.authorize, "POST", "/1/command", headers)
    assert failure(410, core.authorize, "GET", "/1/transaction?bridge_launch_id=bridge&game_launch_id=0", headers) == "result_unavailable"
    assert failure(503, core.create, launcher, game_id="x", game_launch_id="new", slot_token="new", shim_token_hash=shim_hash("new")) == "reservation_capacity_exhausted"
    assert core.create(launcher, game_id="echoes", game_launch_id="0", slot_token="slot-0", shim_token_hash=shim_hash("slot-0"))[0] == 200


def test_restart_historical_ack_never_restores_live_authority(authority):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    core.end(SLOT, 1)
    transaction = "/1/transaction?bridge_launch_id=bridge&game_launch_id=game&ack=true"
    assert core.authorize("GET", transaction, SLOT).slot_id == 1
    replacement = ReservationAuthority("replacement", "new-admin")
    replacement.restore_archive_authority(bridge_launch_id="bridge", game_launch_id="game", slot_id=1,
        token_hash=hashlib.sha256(b"slot").hexdigest())
    assert replacement.authorize("GET", transaction, SLOT).historical
    failure(403, replacement.authorize, "GET", "/1/state", SLOT)
    failure(403, replacement.authorize, "GET", "/1/input-result?request_id=name", SLOT)
    failure(403, replacement.claim, SLOT, game_launch_id="game", game_id="echoes", game_pid=123)
    failure(403, replacement.authorize, "GET", transaction.replace("game_launch_id=game", "game_launch_id=other"), SLOT)


@pytest.mark.parametrize("method,action", [(method, action) for method, actions in SLOT_ROUTES.items() for action in actions])
def test_ended_reservation_allows_only_final_agent_reads(authority, method, action):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    core.end(SLOT, 1)
    suffix = "?bridge_launch_id=bridge&game_launch_id=game" if action == "transaction" else ""
    target = "/1/" + action + suffix
    if ((method == 'GET' and action in {'state', 'status', 'screen', 'pending', 'game_state',
                                       'transcript', 'input-result', 'transaction'})
            or (method == 'POST' and action in {'command-result', 'visual-history'})):
        assert core.authorize(method, target, SLOT).slot_id == 1
    else:
        peer = SHIM if (method, action) in SHIM_ROUTES else SLOT
        failure(410, core.authorize, method, target, peer)
    if action in {'input-result', 'command-result'}:
        failure(403, core.authorize, method, target, SHIM)


@pytest.mark.parametrize("method,action", [(method, action) for method, actions in SLOT_ROUTES.items() for action in actions])
def test_all_slot_routes_require_the_right_role_and_reservation(authority, method, action):
    core, launcher, _, audit, _ = authority
    claimed(core, launcher)
    suffix = "?bridge_launch_id=bridge&game_launch_id=game" if action == "transaction" else ""
    target = "/1/" + action + suffix
    peer = SHIM if (method, action) in SHIM_ROUTES else SLOT
    assert core.authorize(method, target, peer).slot_id == 1
    if peer is SHIM:
        failure(403, core.authorize, method, target, SLOT)
    failure(403, core.authorize, method, target, [])
    failure(403, core.authorize, method, target, ADMIN)
    failure(403, core.authorize, method, target, launcher)
    failure(403, core.authorize, method, target, [("X-Slot-Token", "foreign")])
    override = ADMIN + [("X-VNFLIGHT-Admin-Override", "1")]
    if peer is SHIM:
        failure(403, core.authorize, method, target, override)
    else:
        assert core.authorize(method, target, override).role == "admin"
        assert audit[-1]["slot_id"] == 1 and "token" not in json.dumps(audit)


def test_duplicate_headers_and_aliases_do_not_bypass_authority(authority):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    for headers in (SLOT + ADMIN, SLOT + SLOT, ADMIN + [("x-vnflight-admin-token", "admin")]):
        failure(400, core.authorize, "GET", "/status", headers)
    assert core.authorize("GET", "/state", SLOT).slot_id == 1
    assert core.authorize("GET", "/ECHOES/state", SLOT).slot_id == 1
    assert core.authorize("POST", "/transport/retry", SLOT).slot_id == 1
    failure(400, core.authorize, "GET", "/state", SHIM + [("X-VNFlight-Shim-Protocol", "5")])
    for route in ("/reserve", "/unreserve", "/inventory", "/slots/free/not-a-slot"):
        failure(400, core.authorize, "POST", route, ADMIN)
    core.end(SLOT, 1)
    # Simulate a reused routing number: the supplied ended token still resolves
    # to its terminal binding before the route's replacement is considered.
    created(core, launcher, "second", "second-token")
    core._slot_ids[1] = "second"
    failure(410, core.authorize, "POST", "/1/command", SLOT)


@contextmanager
def core_http(core):
    """Test-only adapter. Production bridge routes remain on credential model 0."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.handle_request()
        def do_POST(self):
            self.handle_request()
        def log_message(self, *args):
            pass
        def handle_request(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or '{}')
                headers = list(self.headers.items())
                route = urlsplit(self.path).path
                access = core.authorize(self.command, self.path, headers)
                status = 200
                if route == '/launchers':
                    status, result = 201, core.mint_launcher(headers)
                elif route == '/reservations':
                    status, result = core.create(headers, **body)
                elif route == '/slots/assign':
                    result = core.claim(headers, game_launch_id=body['launch_id'],
                                        game_id=body['game_id'], game_pid=body['game_pid'])
                elif route.startswith('/reservations/'):
                    result = core.status(headers, route.split('/')[2])
                else:
                    result = dict(role=access.role, slot_id=access.slot_id)
            except ReservationError as error:
                status, result = error.status, dict(error=error.code)
            payload = json.dumps(result).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def request(method, route, headers, body=None):
        connection = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            connection.request(method, route, json.dumps(body or {}), dict(headers, **{'Content-Type': 'application/json'}))
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()
    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_http_reserved_shim_claim_and_no_admin_as_slot():
    core = ReservationAuthority('bridge', 'admin')
    with core_http(core) as request:
        code, minted = request('POST', '/launchers', ADMIN)
        assert code == 201
        launcher = [('X-VNFLIGHT-Launcher-Token', minted['launcher_token'])]
        body = dict(game_id='Echoes', game_launch_id='launch', slot_token='slot', shim_token_hash=shim_hash('slot'))
        assert request('POST', '/reservations', ADMIN, body)[0] == 403
        code, reserved = request('POST', '/reservations', launcher, body)
        assert code == 201 and reserved['slot_id'] == 1
        assert request('POST', '/reservations', launcher, body) == (200, reserved)
        assert request('POST', '/slots/assign', SHIM, dict(game_id='echoes', game_pid=123,
            launch_id='launch', shim_protocol_version=SHIM_PROTOCOL_VERSION, shim_instance='fixture-shim'))[0] == 200
        assert request('GET', '/1/state', ADMIN)[0] == 403
        assert request('GET', '/1/state', SLOT)[0] == 200
        assert request('GET', '/reservations/launch', launcher)[1]['state'] == 'claimed'
        for method, actions in SLOT_ROUTES.items():
            for action in actions:
                route = '/1/' + action
                if action == 'transaction':
                    route += '?bridge_launch_id=bridge&game_launch_id=launch'
                assert request(method, route, ADMIN)[0] == 403
                assert request(method, route, SHIM if (method, action) in SHIM_ROUTES else SLOT)[0] == 200


def test_pending_capacity_expiry_and_independent_bridges():
    now = [0.0]
    a = ReservationAuthority('a', 'admin-a', max_slots=1, clock=lambda: now[0])
    b = ReservationAuthority('b', 'admin-b')
    admin = [('X-VNFLIGHT-Admin-Token', 'admin-a')]
    token = a.mint_launcher(admin)['launcher_token']
    launcher = [('X-VNFLIGHT-Launcher-Token', token)]
    created(a, launcher)
    failure(403, b.create, launcher, game_id='echoes', game_launch_id='game', slot_token='slot', shim_token_hash=shim_hash('slot'))
    failure(503, a.create, launcher, game_id='echoes', game_launch_id='second', slot_token='second', shim_token_hash=shim_hash('second'))
    assert not a.is_empty() and b.is_empty()
    now[0] = 900
    assert a.is_empty()
    assert created(a, launcher, 'second', 'second')['slot_id'] == 2


def test_pending_registration_and_status_routes_are_bound(authority):
    core, launcher, _, _, _ = authority
    created(core, launcher)
    assert core.authorize('POST', '/slots/assign', SHIM).game_launch_id == 'game'
    target = '/registration-rejection?game_launch_id=game&game_id=echoes&launch_started_at=0'
    assert core.authorize('GET', target, SLOT).slot_id == 1
    failure(403, core.authorize, 'GET', target, launcher)
    failure(403, core.authorize, 'GET', target.replace('game_launch_id=game', 'game_launch_id=foreign'), SLOT)
    failure(403, core.authorize, 'POST', '/reservations/game/cancel', SLOT)
    core.cancel(launcher, 'game')
    assert core.status(SLOT, 'game')['state'] == 'cancelled'
    assert core.cancel(launcher, 'game')['state'] == 'cancelled'
    failure(410, core.authorize, 'POST', '/slots/assign', SHIM)


def test_global_routes_have_no_role_inheritance(authority):
    core, launcher, _, _, _ = authority
    for method, route in [('GET', '/slots'), ('POST', '/reset'), ('POST', '/launchers'), ('POST', '/launchers/revoke')]:
        assert core.authorize(method, route, ADMIN).role == 'admin'
        for headers in ([], SLOT, launcher):
            failure(403, core.authorize, method, route, headers)
    assert core.authorize('GET', '/status', []).role == 'public'
    assert core.authorize('GET', '/', []).role == 'public'
    failure(400, core.authorize, 'POST', '/slots/free/zero', SLOT)


def test_no_raw_secrets_in_status_or_records(authority):
    core, launcher, _, _, minted = authority
    secret = 'DO-NOT-LOG-reservation-secret'
    created(core, launcher, 'secret-game', secret)
    response = json.dumps(core.status([('X-Slot-Token', secret)], 'secret-game'))
    assert secret not in response and secret not in repr(core._records)
    assert minted['launcher_token'] not in repr(core._launchers)


@pytest.mark.parametrize("target", ["http://[bad", "http://127.0.0.1/state", "state",
    "/1/state#fragment", "/1/state\n", "/slots/free/\u00b2", "/\u00b2/state",
    "/" + "9" * 5000 + "/state", "/reservations/%ff", "", None])
def test_malformed_routes_refuse_with_structured_error(authority, target):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    failure(400, core.authorize, "POST" if target == "/slots/free/\u00b2" else "GET", target, SLOT)


def test_opaque_reservation_id_is_addressable_without_path_confusion(authority):
    core, launcher, _, _, _ = authority
    identity = "opaque/id?with#punctuation"
    created(core, launcher, identity)
    target = "/reservations/" + quote(identity, safe="")
    assert core.authorize("GET", target, SLOT).game_launch_id == identity
    assert core.authorize("POST", target + "/cancel", launcher).game_launch_id == identity
    failure(400, core.create, launcher, game_id="echoes", game_launch_id="bad-secret", slot_token="\ud800", shim_token_hash=shim_hash("\ud800"))


def test_admin_override_requires_a_successful_audit(authority):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    override = ADMIN + [("X-VNFLIGHT-Admin-Override", "1")]
    core._audit = None
    assert failure(503, core.authorize, "POST", "/1/command", override) == "override_audit_unavailable"
    def fail(_):
        raise OSError("cannot write audit")
    core._audit = fail
    failure(503, core.end, override, 1)
    assert core.status(SLOT, "game")["state"] == "claimed"


def test_historical_token_cannot_be_rebound_to_a_new_game(authority):
    core, launcher, _, _, _ = authority
    core.restore_archive_authority(bridge_launch_id="old", game_launch_id="prior", slot_id=1,
        token_hash=hashlib.sha256(b"slot").hexdigest())
    failure(409, core.create, launcher, game_id="echoes", game_launch_id="new", slot_token="slot", shim_token_hash=shim_hash("slot"))
    created(core, launcher, "new", "fresh")
    core.claim([("X-VNFlight-Shim-Token", "shim-fresh")], game_launch_id="new", game_id="echoes", game_pid=123)
    assert core.authorize("GET", "/1/transaction?bridge_launch_id=old&game_launch_id=prior&ack=true", SLOT).historical
    failure(403, core.authorize, "GET", "/1/state", SLOT)
    failure(403, core.authorize, "GET", "/1/transaction?bridge_launch_id=bridge&game_launch_id=new", SLOT)
    failure(403, core.authorize, "GET", "/1/transaction?bridge_launch_id=old&game_launch_id=prior",
            [("X-Slot-Token", "fresh")])


def test_trusted_reaper_ends_only_the_verified_binding_once(authority):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    created(core, launcher, "other", "other-token")
    effects = []
    ended = core.finish("game", reason="process_exited", effect=effects.append)
    assert ended["state"] == "ended" and ended["end_reason"] == "process_exited"
    assert core.finish("game", reason="repeat_reap", effect=effects.append) == ended
    assert effects == [1]
    assert core.status([("X-Slot-Token", "other-token")], "other")["state"] == "pending"
    failure(410, core.authorize, "POST", "/1/command", SLOT)
    failure(410, core.end, SLOT, 1)


def test_live_operations_overlap_but_retirement_waits_for_them():
    import threading
    from vnflight.reservations import _OperationGate
    gate = _OperationGate()
    held, release, retired = threading.Event(), threading.Event(), threading.Event()
    def delivery():
        assert gate.acquire(shared=True)
        held.set()
        try:
            assert release.wait(5)
        finally:
            gate.release(shared=True)
    worker = threading.Thread(target=delivery)
    worker.start()
    try:
        assert held.wait(1)
        assert gate.acquire(shared=True, timeout=.1)
        gate.release(shared=True)
        assert not gate.acquire(timeout=.01)
        def retire():
            with gate:
                with gate:  # Authority effects re-enter the exclusive gate.
                    retired.set()
        reaper = threading.Thread(target=retire)
        reaper.start()
        assert not retired.wait(.05)
    finally:
        release.set()
        worker.join(5)
        reaper.join(5)
    assert retired.is_set() and not worker.is_alive() and not reaper.is_alive()


def test_only_the_identity_segment_of_a_route_may_be_percent_encoded(authority):
    core, launcher, _, _, _ = authority
    claimed(core, launcher)
    # The bridge routes on the raw path: an encoded route word is unknown
    # here too, never authorized (and gated) for a route that then 404s.
    for method, target in (("POST", "/1/%63%6f%6d%6d%61%6e%64"), ("GET", "/1/%73tate"),
                           ("GET", "/%31/%73tate"), ("POST", "/1/transport/%72etry")):
        assert failure(400, core.authorize, method, target, SLOT) == "unknown_route"
    assert core.authorize("GET", "/%31/state", SLOT).slot_id == 1
    assert core.authorize("GET", "/%45CHOES/state", SLOT).slot_id == 1
    assert core.authorize("GET", "/reservations/" + quote("game", safe="").replace("g", "%67"), SLOT)
