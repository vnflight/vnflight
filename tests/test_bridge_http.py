"""HTTP-surface security tests for the vnflight bridge.

These exercise BridgeHandler end-to-end over a real socket: token gating
on consuming/data-bearing routes, CORS removal, the Host-header
allowlist (DNS rebinding), the JSON Content-Type requirement on POSTs
(browser "simple request" blocker), and the /reserve semantics.
"""

from credential_helpers import bound_act_command
import http.client
import json
import os
import sys
import threading
from urllib.parse import urlsplit
from credential_helpers import provision

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import vnflight.bridge as bridge
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

ADMIN_TOKEN = "admin-secret-token"
SLOT_TOKEN = "slot-secret-token"
PROVISIONED = object()


@pytest.mark.parametrize('image', [None, True, [], 'not base64!', 'aGVsbG8='])
def test_bad_screenshot_refuses_before_mutation_and_png_read_stays_connected(provisioned_bridge, image):
    slot = _assign_slot(provisioned_bridge)
    gs = provisioned_bridge.manager.get(slot)
    before = gs.event_counter
    code, body, _ = provisioned_bridge.post(f'/{slot}/event', dict(type='screenshot', image=image))
    assert code == 400 and body['error_reason'] == 'invalid_payload'
    assert gs.event_counter == before and gs.latest_screenshot is None
    # A corrupt/legacy retained value must produce an HTTP error, not EOF.
    gs.latest_screenshot = image or 'not base64!'
    code, body, headers = provisioned_bridge.get(f'/{slot}/screenshot', headers={'Accept': 'image/png'})
    assert code == 409 and body['error_reason'] == 'screenshot_unavailable'
    assert headers['Content-Type'].startswith('application/json')


def test_back_success_http_requires_scoped_rendered_snapshot(provisioned_bridge):
    slot_id = _assign_slot(provisioned_bridge)
    gs = provisioned_bridge.manager.get(slot_id)
    path = f"/{slot_id}"
    gs.push_event({"type": "screen_content", "screens": ["preferences"]})
    code, _, _ = provisioned_bridge.post(path + "/command", {"name": "back", "nonce": "native-back"})
    assert code == 200
    native = provisioned_bridge.get(path + "/command")[1]["command"]
    result = {"type": "command_result", "command": "back", "nonce": "native-back", "success": True}
    assert provisioned_bridge.post(path + "/event", result)[0] == 400
    result.update(instance_id=native["instance_id"], reset_generation=native["reset_generation"],
                  presentation_ready=True, context={"context": "in_game"}, screen_content={"screens": ["story"]},
                  game_state={"interactions": []}, pending_request={
                      "type": "choice_request", "id": "story-menu", "choices": ["Continue"]})
    assert provisioned_bridge.post(path + "/event", result)[0] == 200
    state = provisioned_bridge.get(path + "/state")[1]
    assert state["screen"]["screens"] == ["story"]
    assert state["pending_request"]["id"] == "story-menu"
    assert state["transcript"][-1]["presentation_ready"] is True


def test_overlapping_back_http_retains_outcomes_without_rewinding_screen(provisioned_bridge):
    slot_id = _assign_slot(provisioned_bridge)
    path = f"/{slot_id}"
    results = []
    for nonce in ("first", "second"):
        assert provisioned_bridge.post(path + "/command", {"name": "back", "nonce": nonce})[0] == 200
        native = provisioned_bridge.get(path + "/command")[1]["command"]
        results.append({
            "type": "command_result", "command": "back", "nonce": nonce, "success": True,
            "instance_id": native["instance_id"], "reset_generation": native["reset_generation"],
            "presentation_ready": True, "context": {"context": "in_game"},
            "screen_content": {"screens": [nonce]}, "game_state": {"interactions": []},
            "pending_request": None,
        })
        # FIFO delivery releases the first command only on its receipt.
        assert provisioned_bridge.post(path + "/event", results[-1])[0] == 200
    for result in reversed(results):
        assert provisioned_bridge.post(path + "/event", result)[0] == 200
    state = provisioned_bridge.get(path + "/state")[1]
    assert state["screen"]["screens"] == ["second"]
    outcomes = {e["nonce"]: e for e in state["transcript"] if e.get("command") == "back"}
    assert outcomes["first"]["success"] is True
    assert outcomes["first"]["presentation_superseded"] is True
    assert "screen_content" not in outcomes["first"]
    assert outcomes["second"]["presentation_ready"] is True


def test_input_delivery_survives_dropped_response_and_requires_native_receipt(provisioned_bridge):
    slot_id = _assign_slot(provisioned_bridge)
    gs = provisioned_bridge.manager.get(slot_id)
    gs.set_pending_request({"type": "input_request", "id": "name", "prompt": "Name?"})
    path = f"/{slot_id}"
    assert provisioned_bridge.get(path + "/input-result?request_id=name", token=None)[0] == 403
    code, result, _ = provisioned_bridge.get(path + "/input-result?request_id=name", token=SLOT_TOKEN)
    assert code == 200 and result["status"] == "available"
    action = {"type": "input", "request_id": "name", "text": "Alex",
              "instance_id": gs.instance_id, "reset_generation": gs.reset_generation}
    code, result, _ = provisioned_bridge.post(path + "/act", action, token=SLOT_TOKEN)
    assert code == 200 and result["accepted"] and not result["confirmed"] and not result["success"]
    # Discard the first GET response as a transport fault would.
    first = provisioned_bridge.get(path + "/action?request_id=name", token=PROVISIONED)[1]
    second = provisioned_bridge.get(path + "/action?request_id=name", token=PROVISIONED)[1]
    assert first == second
    delivered = second["action"]
    assert delivered["input_nonce"] == result["input_nonce"]
    outcome = {"type": "input_resolved", "request_id": "name",
               "input_nonce": delivered["input_nonce"], "success": True,
               "value": "Alex", "resolved_by": "external"}
    assert provisioned_bridge.post(path + "/event", outcome, token=PROVISIONED)[0] == 200
    assert provisioned_bridge.get(path + "/action?request_id=name", token=PROVISIONED)[1]["action"] is None
    result = provisioned_bridge.get(path + "/input-result?request_id=name", token=SLOT_TOKEN)[1]
    assert result["status"] == "resolved" and result["success"] and result["value"] == "Alex"
    replay = provisioned_bridge.post(path + "/act", action, token=SLOT_TOKEN)[1]
    assert replay["confirmed"] is True
    assert gs.pending_action is None


@pytest.mark.parametrize("action", [
    {"type": "act", "request_id": "menu", "index": 1},
    {"type": "choose", "index": 1}, {"type": "click", "label": "Go"},
    {"type": "unknown"}, {},
])
def test_legacy_choice_http_refuses_without_consuming_menu(provisioned_bridge, action):
    slot_id = _assign_slot(provisioned_bridge)
    gs = provisioned_bridge.manager.get(slot_id)
    gs.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Go"]})
    before = gs.get_state()["decision"]
    code, result, _ = provisioned_bridge.post(f"/{slot_id}/act", action)
    assert code == 400
    assert result["reason"] == "unsupported_legacy_action"
    assert result["success"] is False
    assert "nonce-bound act command" in result["error"]
    for _ in range(2):
        assert provisioned_bridge.get(f"/{slot_id}/action?request_id=menu")[1] == {"action": None}
    assert gs.get_pending_request()["id"] == "menu"
    assert gs.requests_by_id["menu"]["resolution"] is None
    assert gs.pending_action is None and gs.pending_commands == []
    assert gs.get_state()["decision"] == before
    # The supported command path remains available on exactly that decision.
    command = {"name": "act", "nonce": "modern-choice", "reset_generation": gs.reset_generation,
               "args": {"index": 1, "decision": before}}
    assert provisioned_bridge.post(f"/{slot_id}/command", command)[0] == 200
    first = provisioned_bridge.get(f"/{slot_id}/command")[1]["command"]
    assert first["nonce"] == "modern-choice"
    # Re-delivery after the reserve delay is leased, not consume-on-fetch.
    gs._act_transactions["modern-choice"]["reserved_at"] = 0
    second = provisioned_bridge.get(f"/{slot_id}/command")[1]["command"]
    assert first == second
    assert gs.requests_by_id["menu"]["resolution"] is None


@pytest.mark.parametrize("action", [[], {"type": []}, {"type": "input", "request_id": []}])
def test_malformed_input_transport_remains_a_400(provisioned_bridge, action):
    slot_id = _assign_slot(provisioned_bridge)
    code, result, _ = provisioned_bridge.post(f"/{slot_id}/act", action)
    assert code == 400
    assert "error" in result
    assert provisioned_bridge.manager.get(slot_id).pending_action is None


class BridgeFixture:
    def __init__(self, server, port, manager):
        self.server = server
        self.port = port
        self.manager = manager
        self.clients = {}

    def request(self, method, path, body=None, token=PROVISIONED, headers=None,
                content_type="application/json", shim_protocol=True, role=None,
                shim_source=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            all_headers = dict(headers or {})
            payload = None
            selected = next((client for slot, client in self.clients.items()
                if path.startswith("/" + str(slot) + "/")), None)
            if shim_source and selected and isinstance(body, dict) and path.rsplit("/", 1)[-1] in {"event", "request", "reset", "transport"}:
                body = dict(body)
                selected.fixture_source_sequence += 1
                body.setdefault("_shim_instance", selected.fixture_shim_instance)
                body.setdefault("_source_lane", "screenshot" if body.get("type") == "screenshot" else "story")
                body.setdefault("_source_seq", selected.fixture_source_sequence)
                if path.endswith("/transport"):
                    body.setdefault("report_seq", selected.fixture_source_sequence)
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                if content_type:
                    all_headers.setdefault("Content-Type", content_type)
            if token is PROVISIONED:
                # This fixture contains two peers. Default calls emulate the
                # route's producer; explicit headers/tokens never gain a role.
                leaf = urlsplit(path).path.rsplit('/', 1)[-1]
                if selected and ((method == 'GET' and leaf in {'action', 'command'})
                        or (method == 'POST' and leaf in {'event', 'request', 'transport', 'reset'})):
                    token, role = selected.fixture_shim_token, 'shim'
                else:
                    token = selected.token if selected else None
            if token:
                all_headers['X-VNFlight-Shim-Token' if role == 'shim' else
                            "X-VNFLIGHT-Admin-Token" if token == ADMIN_TOKEN else "X-Slot-Token"] = token
            if selected and urlsplit(path).path.endswith("/transaction"):
                binding = selected.credential.binding
                path += ("&" if "?" in path else "?") + "bridge_launch_id=" + binding.bridge_launch_id
                path += "&game_launch_id=" + binding.game_launch_id
            if shim_protocol:
                all_headers["X-VNFlight-Shim-Protocol"] = str(
                    SHIM_PROTOCOL_VERSION
                )
            conn.request(method, path, body=payload, headers=all_headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = dict(resp.getheaders())
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = None
            return resp.status, data, resp_headers
        finally:
            conn.close()

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, body=None, **kwargs):
        return self.request("POST", path, body=body, **kwargs)


def _make_bridge(monkeypatch, tmp_path, require_token=False):
    monkeypatch.chdir(tmp_path)  # keep JSONL logs out of the repo
    manager = SlotManager(admin_token=ADMIN_TOKEN, require_token=require_token)
    server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager)
    server.verbose = False
    server.allowed_hosts = set()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return BridgeFixture(server, server.server_address[1], manager)


@pytest.fixture
def provisioned_bridge(monkeypatch, tmp_path):
    fx = _make_bridge(monkeypatch, tmp_path, require_token=False)
    yield fx
    fx.server.shutdown()
    fx.server.server_close()


@pytest.fixture
def strict_bridge(monkeypatch, tmp_path):
    fx = _make_bridge(monkeypatch, tmp_path, require_token=True)
    yield fx
    fx.server.shutdown()
    fx.server.server_close()


def _assign_slot(fx, game_id="testgame", token=None):
    token = token or (SLOT_TOKEN if not fx.clients else SLOT_TOKEN + str(len(fx.clients)))
    client = provision(fx.server, game_id, token=token)
    slot = client.credential.binding.slot_id
    fx.clients[slot] = client
    return slot


def _apply_act(gs, nonce, index=1):
    """Accept + dispatch + resolve one act directly on a slot's GameState.

    Only the setup runs in-process; every assertion below goes over HTTP,
    which is the layer these regressions are about.
    """
    command = {
        "name": "act", "args": {"index": index, "decision": gs.get_state()["decision"]}, "nonce": nonce,
        "reset_generation": gs.reset_generation,
    }
    ok, message, ack = gs.submit_command_with_ack(command)
    assert ok is True, message
    assert gs.consume_command() == bound_act_command(gs, command)
    gs.push_event({
        "type": "command_result", "command": "act", "nonce": nonce,
        "success": True, "resolved_as": "choice", "label": "Go",
    })
    return ack


def _settle_act(gs, nonce, index):
    """Push the act past its settle boundary so it can be spilled."""
    gs.set_pending_request({
        "type": "choice_request", "id": f"req-{index}", "choices": ["On"],
    })
    gs._act_transactions[nonce]["settle_observed_at"] -= (
        bridge.GameState._ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE + 1
    )


class TestSpilledTransactionRecoveryOverHttp:
    """The spill/rehydrate machinery, exercised through BridgeHandler.

    Each of these was verified by hand during the Aug 2026 review and had no
    HTTP-layer regression: the unit tests drive GameState directly, so a
    routing or serialization mistake between the handler and the registry
    would not have been caught.
    """

    def test_scoped_drain_of_a_spilled_record_reloads_from_the_journal(
        self, provisioned_bridge, monkeypatch,
    ):
        monkeypatch.setattr(bridge.GameState, "_MAX_ACT_TRANSACTION_EVENTS", 2)
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        _apply_act(gs, "spilled-events")
        spoken = [f"line {i}" for i in range(5)]
        for text in spoken:
            gs.push_event({"type": "narration", "text": text})
        assert gs._act_transactions["spilled-events"]["events_offloaded"] > 0

        status, data, _ = provisioned_bridge.get(
            f"/{slot_id}/transaction?action_nonce=spilled-events"
        )

        assert status == 200, data
        transaction = data["transaction"]
        assert [
            event["text"] for event in transaction["events"]
            if event.get("type") == "narration"
        ] == spoken
        assert transaction["events_reloaded"] > 0

    def test_offloaded_tombstone_is_read_and_acked_over_http(
        self, provisioned_bridge, monkeypatch,
    ):
        monkeypatch.setattr(bridge.GameState, "_MAX_ACT_TRANSACTIONS", 4)
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        for i in range(20):
            nonce = f"act-{i}"
            _apply_act(gs, nonce)
            gs.push_event({"type": "narration", "text": f"story {i}"})
            _settle_act(gs, nonce, i)
        assert "act-0" not in gs._act_transactions

        status, data, _ = provisioned_bridge.get(
            f"/{slot_id}/transaction?action_nonce=act-0"
        )
        assert status == 200, data
        transaction = data["transaction"]
        assert any(
            event.get("text") == "story 0" for event in transaction["events"]
        )

        status, acked, _ = provisioned_bridge.get(
            "/{}/transaction?action_nonce=act-0&ack={}".format(
                slot_id, transaction["delivery_end"])
        )
        assert status == 200, acked
        # Drained: it compacts to a tombstone, which is still readable.
        assert acked["transaction"]["compacted"] is True

    def test_command_post_deduplicates_a_spilled_nonce(
        self, provisioned_bridge, monkeypatch,
    ):
        monkeypatch.setattr(bridge.GameState, "_MAX_ACT_TRANSACTIONS", 4)
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        original_decision = gs.get_state()["decision"]
        for i in range(20):
            nonce = f"act-{i}"
            _apply_act(gs, nonce)
            _settle_act(gs, nonce, i)
        assert "act-0" not in gs._act_transactions
        queued_before = len(gs.pending_commands)
        next_action_id = gs._next_action_id

        status, data, _ = provisioned_bridge.post(f"/{slot_id}/command", {
            "name": "act",
            "args": {"index": 1, "decision": original_decision},
            "nonce": "act-0",
            "reset_generation": gs.reset_generation,
        })

        assert status == 200, data
        assert data["deduplicated"] is True
        assert data["action_id"] == 1
        # Rehydrating a spilled nonce must not mint a second action or requeue.
        assert gs._next_action_id == next_action_id
        assert len(gs.pending_commands) == queued_before


class TestTransactionStorageFailures:
    def test_transaction_read_reports_retryable_storage_failure(
        self, provisioned_bridge, monkeypatch,
    ):
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        gs._remember_offloaded_nonce_locked("stored-nonce")

        def fail_scan(_nonce=None):
            raise bridge.TransactionJournalError("temporarily unreadable")

        monkeypatch.setattr(gs, "_scan_transaction_journal", fail_scan)
        status, data, _ = provisioned_bridge.get(
            f"/{slot_id}/transaction?action_nonce=stored-nonce"
        )

        assert status == 503
        assert "temporarily unavailable" in data["error"]

    def test_duplicate_act_does_not_reapply_when_storage_is_unreadable(
        self, provisioned_bridge, monkeypatch,
    ):
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        gs._remember_offloaded_nonce_locked("stored-nonce")
        original_action_id = gs._next_action_id

        def fail_scan(_nonce=None):
            raise bridge.TransactionJournalError("temporarily unreadable")

        monkeypatch.setattr(gs, "_scan_transaction_journal", fail_scan)
        status, data, _ = provisioned_bridge.post(f"/{slot_id}/command", {
            "name": "act",
            "nonce": "stored-nonce",
            "reset_generation": gs.reset_generation,
            "index": 1,
        })

        assert status == 503
        assert data["transaction_state"] == "acceptance_unknown"
        assert data["reason"] == "storage_error"
        assert gs._next_action_id == original_action_id
        assert gs.pending_commands == []

    def test_a_second_act_while_one_is_in_flight_is_a_conflict(
        self, provisioned_bridge,
    ):
        """409, not 400: the request is well-formed, the state is busy."""
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        _apply_act(gs, "first")

        status, data, _ = provisioned_bridge.post(f"/{slot_id}/command", {
            "name": "act",
            "args": {"index": 2},
            "nonce": "second",
            "reset_generation": gs.reset_generation,
        })

        assert status == 409, data
        assert data["reason"] == "action_in_flight"


# ---------------------------------------------------------------------------
# Token gating on GET routes
# ---------------------------------------------------------------------------


class TestReservedSlotGetGating:
    def test_reserved_slot_state_requires_token(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)

        status, data, _ = provisioned_bridge.get(f"/{slot_id}/state", token=None)
        assert status == 403

        status, data, _ = provisioned_bridge.get(f"/{slot_id}/state", token=SLOT_TOKEN)
        assert status == 200
        assert "transcript" in data

        status, data, _ = provisioned_bridge.get(f"/{slot_id}/state", token=ADMIN_TOKEN)
        assert status == 403
        status, data, _ = provisioned_bridge.get(f"/{slot_id}/state", token=ADMIN_TOKEN,
            headers={"X-VNFLIGHT-Admin-Override": "1"})
        assert status == 200

    def test_reserved_slot_wrong_token_rejected(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)

        status, _, _ = provisioned_bridge.get(f"/{slot_id}/state", token="wrong-token")
        assert status == 403

    def test_pending_input_includes_only_its_decision_timeline(self, provisioned_bridge):
        from vnflight.decision import DECISION_TIMELINE_FIELDS

        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)

        def pending():
            status, data, _ = provisioned_bridge.get(f"/{slot_id}/pending", token=SLOT_TOKEN)
            assert status == 200
            return data

        assert pending() == {"pending": None}
        assert gs.set_pending_request(dict(type="input_request", id="r1", prompt="Name?"))
        current = gs.get_state()
        assert pending() == {
            "pending": current["pending_request"],
            "decision": {key: current["decision"][key] for key in DECISION_TIMELINE_FIELDS},
        }
        assert gs.submit_action(dict(type="input", request_id="r1", text="Alex",
                                     instance_id=gs.instance_id, reset_generation=gs.reset_generation))[0]
        assert pending() == {"pending": None}

    def test_reserved_slot_input_not_exposed_without_token(self, provisioned_bridge):
        """Authentication protects the input lease without acknowledging it."""
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        gs.set_pending_request({"type": "input_request", "id": "r1", "prompt": "Name?"})
        ok, _ = gs.submit_action({"type": "input", "request_id": "r1", "text": "Alex",
                                 "instance_id": gs.instance_id,
                                 "reset_generation": gs.reset_generation})
        assert ok is True
        status, _, _ = provisioned_bridge.get(f"/{slot_id}/action", token=None)
        assert status == 403
        assert gs.pending_action is not None
        status, data, _ = provisioned_bridge.get(f"/{slot_id}/action", token=PROVISIONED)
        assert status == 200
        assert data["action"]["text"] == "Alex"
        assert gs.pending_action == data["action"]
        assert gs.get_input_result("r1")["status"] == "pending"

    def test_reserved_slot_command_not_consumed_without_token(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        gs.submit_command({"name": "save"})

        status, _, _ = provisioned_bridge.get(f"/{slot_id}/command", token=None)
        assert status == 403
        assert gs.pending_command is not None

        status, data, _ = provisioned_bridge.get(f"/{slot_id}/command", token=PROVISIONED)
        assert status == 200
        assert data["command"]["name"] == "save"

    def test_all_data_bearing_gets_gated_when_reserved(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        for route in ("/status", "/state", "/screen", "/game_state",
                      "/pending", "/transcript", "/context", "/inventory",
                      "/screenshot"):
            status, _, _ = provisioned_bridge.get(f"/{slot_id}{route}", token=None)
            assert status == 403, route

    def test_provisioned_slot_requires_its_credential(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.get(f"/{slot_id}/state")
        assert status == 200
        assert "transcript" in data

    def test_require_token_gates_even_unreserved_slots(self, strict_bridge):
        slot_id = _assign_slot(strict_bridge, token=SLOT_TOKEN)
        # Active managers cannot allocate an unreserved slot through the old API.
        with pytest.raises(RuntimeError, match="Legacy allocator"):
            strict_bridge.manager.assign("othergame")
        sid2 = provision(strict_bridge.server, "othergame").credential.binding.slot_id
        status, _, _ = strict_bridge.get(f"/{sid2}/state", token=None)
        assert status == 403
        status, _, _ = strict_bridge.get(f"/{sid2}/state", token=ADMIN_TOKEN)
        assert status == 403


# ---------------------------------------------------------------------------
# Token gating on POST routes (incl. shim pushes)
# ---------------------------------------------------------------------------


class TestReservedSlotPostGating:
    def test_external_inventory_update_is_retired(
        self, provisioned_bridge,
    ):
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(
            f"/{slot_id}/inventory",
            {"add": [{"name": "Keycard"}]},
            shim_protocol=False,
        )
        assert status == 410
        assert "retired" in data["error"]

    def test_inventory_update_requires_explicit_slot(self, provisioned_bridge):
        _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(
            "/inventory",
            {"add": [{"name": "Keycard"}]},
            shim_protocol=False,
        )
        assert status == 400
        assert data["error"] == "retired_or_unscoped_route"

    def test_forged_process_exiting_rejected_without_token(self, provisioned_bridge):
        """POST /event with process_exiting frees the slot — must be gated."""
        slot_id = _assign_slot(provisioned_bridge)

        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/event", {"type": "process_exiting", "reason": "forged"}, token=None)
        assert status == 403
        assert provisioned_bridge.manager.get(slot_id) is not None  # not freed

        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/event",
            {"type": "dialogue", "text": "hi"},
            token=PROVISIONED,
        )
        assert status == 200

    def test_request_push_gated_when_reserved(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/request",
            {"type": "choice_request", "id": "x", "choices": ["A"]}, token=None)
        assert status == 403

    def test_act_and_command_gated_when_reserved(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, _, _ = provisioned_bridge.post(f"/{slot_id}/act", {"type": "act", "index": 1}, token=None)
        assert status == 403
        status, _, _ = provisioned_bridge.post(f"/{slot_id}/command", {"name": "save"}, token=None)
        assert status == 403

    def test_command_queue_full_returns_409(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        gs = provisioned_bridge.manager.get(slot_id)
        for i in range(gs._MAX_PENDING_COMMANDS):
            status, _, _ = provisioned_bridge.post(f"/{slot_id}/command", {"name": f"c{i}"})
            assert status == 200
        status, data, _ = provisioned_bridge.post(f"/{slot_id}/command", {"name": "overflow"})
        assert status == 409
        assert "queue is full" in data["error"]


# ---------------------------------------------------------------------------
# Slot assignment + reservation flow (shim path)
# ---------------------------------------------------------------------------


class TestAssignAndReserve:
    # Registration used to allocate a slot, reserve it and recover a freed slot.
    # Model 1 moves allocation/conflict/capacity to /reservations and makes ended
    # bindings terminal. These HTTP scenarios exercise those replacement paths.
    @staticmethod
    def pending(fx, game="testgame", token=SLOT_TOKEN, pid=None):
        client = provision(fx.server, game, token=token, game_pid=pid, claim=False)
        fx.clients[client.credential.binding.slot_id] = client
        return client

    @staticmethod
    def claim(fx, client, **changes):
        body = dict(game_id=client.fixture_game_id, game_pid=client.fixture_game_pid,
                    launch_id=client.credential.binding.game_launch_id,
                    shim_instance=client.fixture_shim_instance,
                    shim_protocol_version=SHIM_PROTOCOL_VERSION)
        body.update(changes)
        return fx.post("/slots/assign", body, token=client.fixture_shim_token, role="shim")

    @staticmethod
    def rejection(fx, client, **kwargs):
        return fx.get("/registration-rejection?game_launch_id=" + client.credential.binding.game_launch_id,
                      token=kwargs.get("token", client.token), shim_protocol=False)

    def test_assign_claims_precreated_slot_without_returning_secret(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        status, data, _ = self.claim(provisioned_bridge, client)
        assert status == 200 and data["slot_id"] == client.credential.binding.slot_id
        assert client.token not in json.dumps(data)
        assert provisioned_bridge.get(f"/{data['slot_id']}/state", token=None)[0] == 403
        assert provisioned_bridge.get(f"/{data['slot_id']}/state", token=client.token)[0] == 200

    def test_unprovisioned_registration_is_refused(self, strict_bridge):
        for token in (None, "unknown-secret", ADMIN_TOKEN):
            status, _, _ = strict_bridge.post("/slots/assign", {"game_id": "g"}, token=token)
            assert status == 403
        assert strict_bridge.manager.list_slots() == []

    @pytest.mark.parametrize("version", [None, SHIM_PROTOCOL_VERSION + 1])
    def test_assign_rejects_missing_or_wrong_shim_protocol(self, provisioned_bridge, version):
        client = self.pending(provisioned_bridge)
        status, data, _ = self.claim(provisioned_bridge, client, shim_protocol_version=version)
        assert status == 409
        assert data["reason"] == "shim_protocol_mismatch"
        assert data["expected"] == SHIM_PROTOCOL_VERSION and data["received"] == version
        assert "install-shim" in data["remediation"]
        assert provisioned_bridge.manager.get(client.credential.binding.slot_id) is None

    def test_protocol_rejection_is_visible_only_to_its_launch_token(self, provisioned_bridge):
        client = self.pending(provisioned_bridge, game="old-shim")
        assert self.claim(provisioned_bridge, client, shim_protocol_version=None)[0] == 409
        code, payload, _ = self.rejection(provisioned_bridge, client)
        assert code == 200
        record = payload["registration_rejection"]
        assert record["reason"] == "shim_protocol_mismatch"
        assert record["game_id"] == "old-shim" and record["game_pid"] == os.getpid()
        assert record["expected_protocol"] == SHIM_PROTOCOL_VERSION and record["received_protocol"] is None
        assert client.token not in json.dumps(payload)
        assert self.rejection(provisioned_bridge, client, token="foreign")[0] == 403
        assert self.rejection(provisioned_bridge, client, token=None)[0] == 403

    def test_protocol_rejection_bounds_non_scalar_diagnostics(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        code, response, _ = self.claim(provisioned_bridge, client, shim_protocol_version={"nested": ["x" * 10000]})
        assert code == 409 and response["received"] == "<dict>"
        assert len(json.dumps(response)) < 2000
        code, payload, _ = self.rejection(provisioned_bridge, client)
        assert code == 200 and payload["registration_rejection"]["received_protocol"] == "<dict>"
        assert len(json.dumps(payload)) < 2000

    def test_success_preserves_unrelated_process_rejection(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        unrelated = os.getpid() + 1
        assert self.claim(provisioned_bridge, client, shim_protocol_version=None, game_pid=unrelated)[0] == 409
        assert self.claim(provisioned_bridge, client)[0] == 200
        assert self.rejection(provisioned_bridge, client)[1]["registration_rejection"]["game_pid"] == unrelated

    def test_success_clears_exact_registration_attempt(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        assert self.claim(provisioned_bridge, client, shim_protocol_version=None)[0] == 409
        assert self.rejection(provisioned_bridge, client)[0] == 200
        assert self.claim(provisioned_bridge, client)[0] == 200
        assert self.rejection(provisioned_bridge, client)[0] == 404

    def test_capacity_refuses_before_spawn_and_recovers_after_free(self, provisioned_bridge):
        from vnflight.client import BridgeClient
        from vnflight.credentials import Credential, CredentialBinding
        fx = provisioned_bridge
        fx.manager.authority._max_slots = 1
        occupied = _assign_slot(fx, game_id="occupied")
        url = "http://127.0.0.1:" + str(fx.port)
        binding = CredentialBinding(url, fx.server.bridge_launch_id)
        admin = BridgeClient(url, credential=Credential("admin", binding, ADMIN_TOKEN))
        minted = admin._request("POST", url + "/launchers", {})[1]
        launcher = BridgeClient(url, credential=Credential("launcher", binding, minted["launcher_token"]))
        payload = dict(game_id="waiting", game_launch_id="waiting-launch", slot_token="waiting-secret", shim_token_hash=__import__("hashlib").sha256(b"waiting-shim").hexdigest())
        code, response = launcher._request("POST", url + "/reservations", payload)
        assert code == 503 and response["error"] == "slot_capacity_exhausted"
        assert "waiting-launch" not in fx.manager.authority._records
        assert fx.post(f"/slots/free/{occupied}", {}, token=SLOT_TOKEN)[0] == 200
        code, response = launcher._request("POST", url + "/reservations", payload)
        assert code == 201 and response["slot_id"] > occupied
        assert fx.manager.get(response["slot_id"]) is None

    @pytest.mark.parametrize("retry_mode", ["finite", "warm"])
    def test_freed_binding_never_reregisters_or_gets_commands(self, provisioned_bridge, retry_mode):
        client = self.pending(provisioned_bridge)
        assert self.claim(provisioned_bridge, client)[0] == 200
        slot = client.credential.binding.slot_id
        assert provisioned_bridge.post(f"/slots/free/{slot}", {}, token=client.token)[0] == 200
        for _ in range(2):
            assert self.claim(provisioned_bridge, client, registration_retry_mode=retry_mode,
                              registration_retry_until=9999999999)[0] == 410
            assert provisioned_bridge.get(f"/{slot}/command", token=client.fixture_shim_token, role="shim")[0] == 410
        assert provisioned_bridge.manager.get(slot) is None

    def test_repeat_claim_same_process_preserves_story_and_pending_command(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        assert self.claim(provisioned_bridge, client)[0] == 200
        game = provisioned_bridge.manager.get(client.credential.binding.slot_id)
        game.push_event({"type": "narration", "text": "preserved"})
        game.submit_command({"name": "save", "nonce": "save-once"})
        game.transport_status({"state": "suspended", "suspension_id": "old-poller"})
        assert self.claim(provisioned_bridge, client)[0] == 200
        assert provisioned_bridge.manager.get(client.credential.binding.slot_id) is game
        assert game.pending_command["nonce"] == "save-once"
        assert game.transcript[-1]["text"] == "preserved"
        assert game.transport_status()["state"] == "suspended"
        assert self.claim(provisioned_bridge, client, shim_instance='replacement-shim',
                          replaces=client.fixture_shim_instance)[0] == 200
        assert game.transport_status()["state"] == "healthy"
        assert game.pending_command["nonce"] == "save-once"
        assert game.transcript[-1]["text"] == "preserved"
        assert game.shim_protocol_version == SHIM_PROTOCOL_VERSION

    def test_new_process_cannot_reclaim_running_reservation(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        assert self.claim(provisioned_bridge, client)[0] == 200
        code, response, _ = self.claim(provisioned_bridge, client, game_pid=os.getpid() + 1)
        assert code == 409 and response["error"] == "process_identity_conflict"
        assert provisioned_bridge.manager.get(client.credential.binding.slot_id).game_pid == os.getpid()

    def test_rejected_shim_cannot_use_sole_slot_fallback(self, provisioned_bridge):
        slot = _assign_slot(provisioned_bridge)
        game = provisioned_bridge.manager.get(slot)
        assert game.submit_command({"name": "save", "slot": "1-1", "nonce": "header-gated-save"})[0]
        before = game.event_counter
        for supplied_header in (False, "wrong"):
            headers = {} if supplied_header is False else {"X-VNFlight-Shim-Protocol": supplied_header}
            for method, route, body in (("POST", "/event", {"type": "narration", "text": "must not arrive"}),
                                        ("GET", "/command", None), ("POST", "/reset", {})):
                code, response, _ = provisioned_bridge.request(method, f"/{slot}" + route, body,
                    token=provisioned_bridge.clients[slot].fixture_shim_token, role="shim", headers=headers, shim_protocol=False)
                assert code == 409, response
                assert game.event_counter == before
                assert game.pending_command["nonce"] == "header-gated-save"
        for method, route, body in (("GET", "/command", None), ("POST", "/event", {"type": "process_exiting"})):
            code, _, _ = provisioned_bridge.request(method, route, body, token="foreign")
            assert code in (400, 403)
        assert len(provisioned_bridge.manager.slots) == 1

    def test_foreign_token_cannot_claim_precreated_reservation(self, provisioned_bridge):
        client = self.pending(provisioned_bridge)
        payload = dict(game_id=client.fixture_game_id, game_pid=client.fixture_game_pid,
                       launch_id=client.credential.binding.game_launch_id,
                       shim_protocol_version=SHIM_PROTOCOL_VERSION)
        assert provisioned_bridge.post("/slots/assign", payload, token="foreign")[0] == 403
        assert provisioned_bridge.manager.get(client.credential.binding.slot_id) is None

    @pytest.mark.parametrize("route", ["/reserve", "/unreserve"])
    def test_retired_reservation_routes_never_mutate_authority(self, provisioned_bridge, route):
        slot = _assign_slot(provisioned_bridge)
        for token in (None, SLOT_TOKEN, ADMIN_TOKEN):
            assert provisioned_bridge.post(route, {"slot": slot, "force": True}, token=token)[0] == 400
        assert provisioned_bridge.get(f"/{slot}/state", token=SLOT_TOKEN)[0] == 200


class TestBrowserGuards:
    def test_no_cors_headers_in_responses(self, provisioned_bridge):
        _assign_slot(provisioned_bridge)
        for path in ("/", "/slots", "/status"):
            status, _, headers = provisioned_bridge.get(path, token=ADMIN_TOKEN)
            assert status == 200
            lower = {k.lower() for k in headers}
            assert "access-control-allow-origin" not in lower, path

    def test_options_no_cors_approval(self, provisioned_bridge):
        status, _, headers = provisioned_bridge.request("OPTIONS", "/")
        lower = {k.lower() for k in headers}
        assert "access-control-allow-origin" not in lower
        assert "access-control-allow-methods" not in lower

    def test_dns_rebinding_host_rejected(self, provisioned_bridge):
        status, data, _ = provisioned_bridge.get(
            "/slots", headers={"Host": "evil.example.com"}, token=ADMIN_TOKEN)
        assert status == 403

    def test_local_and_ip_literal_hosts_allowed(self, provisioned_bridge):
        for host in ("127.0.0.1:9999", "localhost", "192.168.1.4:8385", "[::1]:8385"):
            status, _, _ = provisioned_bridge.get("/slots", token=ADMIN_TOKEN, headers={"Host": host})
            assert status == 200, host

    def test_allowed_hosts_extension(self, provisioned_bridge):
        provisioned_bridge.server.allowed_hosts = {"bridge.lan"}
        status, _, _ = provisioned_bridge.get("/slots", token=ADMIN_TOKEN, headers={"Host": "bridge.lan:8385"})
        assert status == 200

    def test_cross_origin_header_rejected(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        # A browser "simple GET" (fetch no-cors / img tag) carries the
        # page's Origin or Referer — reject non-local web origins even
        # for unreserved slots.
        status, _, _ = provisioned_bridge.get(
            f"/{slot_id}/action", headers={"Origin": "https://evil.example.com"}, token=PROVISIONED)
        assert status == 403
        status, _, _ = provisioned_bridge.get(
            f"/{slot_id}/action", headers={"Referer": "https://evil.example.com/page"}, token=PROVISIONED)
        assert status == 403
        status, _, _ = provisioned_bridge.get(
            f"/{slot_id}/action", headers={"Origin": "null"}, token=PROVISIONED)
        assert status == 403

    def test_local_origin_allowed(self, provisioned_bridge):
        status, _, _ = provisioned_bridge.get(
            "/slots", headers={"Origin": "http://localhost:3000"}, token=ADMIN_TOKEN)
        assert status == 200

    def test_post_requires_json_content_type(self, provisioned_bridge):
        """Browser simple POSTs are limited to text/plain and form
        content-types; requiring application/json forces a preflight
        the bridge never approves."""
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(
            f"/{slot_id}/event", {"type": "process_exiting", "reason": "forged"},
            content_type="text/plain")
        assert status == 415

    def test_post_form_content_type_rejected(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/command", {"name": "save"},
            content_type="application/x-www-form-urlencoded")
        assert status == 415


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------


class TestAdminRoutes:
    def test_global_reset_requires_admin(self, provisioned_bridge):
        status, _, _ = provisioned_bridge.post("/reset", token=None)
        assert status == 403
        status, _, _ = provisioned_bridge.post("/reset", token=ADMIN_TOKEN)
        assert status == 200

    def test_unreserve_is_retired_even_for_admin(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        for token in (None, ADMIN_TOKEN):
            status, _, _ = provisioned_bridge.post("/unreserve", {"slot": slot_id}, token=token)
            assert status == 400
        assert provisioned_bridge.get(f"/{slot_id}/state", token=SLOT_TOKEN)[0] == 200


# ---------------------------------------------------------------------------
# GET /slots gating in require-token mode
# ---------------------------------------------------------------------------


class TestSlotsListingGating:
    """Inventory is admin-only; public health carries no slot metadata."""

    def test_slots_inventory_requires_admin(self, provisioned_bridge):
        _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.get("/slots", token=ADMIN_TOKEN)
        assert status == 200
        assert isinstance(data["slots"], list)
        assert len(data["slots"]) == 1

    def test_slots_tokenless_denied_in_require_token_mode(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/slots", token=None)
        assert status == 403
        # Clients detect a token mismatch by this exact marker.
        assert data["error"] == "admin_required"

    def test_slots_admin_token_allowed_in_require_token_mode(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/slots", token=ADMIN_TOKEN)
        assert status == 200
        assert len(data["slots"]) == 1

    def test_slots_reservation_token_cannot_read_inventory(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/slots", token=SLOT_TOKEN)
        assert status == 403

    def test_slots_wrong_token_denied_in_require_token_mode(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, _, _ = strict_bridge.get("/slots", token="wrong-token")
        assert status == 403

    def test_status_stays_200_but_redacts_slots_in_require_token_mode(self, strict_bridge):
        """is_up() probes GET /status and only checks the status code —
        the route must stay 200 tokenless, but without slot metadata
        (game ids, PIDs, sole-slot details)."""
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/status")
        assert status == 200
        assert not data.get("slots")
        assert "game_pid" not in json.dumps(data)

    def test_status_stays_minimal_even_with_admin(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/status", token=ADMIN_TOKEN)
        assert status == 200
        assert "slots" not in data

    def test_root_redacts_slots_in_require_token_mode(self, strict_bridge):
        _assign_slot(strict_bridge, token=SLOT_TOKEN)
        status, data, _ = strict_bridge.get("/")
        assert status == 200
        assert not data.get("slots")

    def test_status_and_root_never_publish_inventory(self, provisioned_bridge):
        _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.get("/status")
        assert status == 200
        assert "slots" not in data
        status, data, _ = provisioned_bridge.get("/")
        assert status == 200
        assert "slots" not in data


# ---------------------------------------------------------------------------
# POST /config — bridge-side runtime config (infer_endings)
# ---------------------------------------------------------------------------


class TestConfigRoute:
    def test_config_accepts_infer_endings(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(
            f"/{slot_id}/config",
            {"config": {"infer_endings": False}})
        assert status == 200
        assert data["config"]["infer_endings"] is False
        # Round-trips through /state alongside the auto_advance neighbors.
        status, state, _ = provisioned_bridge.get(f"/{slot_id}/state")
        assert status == 200
        assert state["config"]["infer_endings"] is False
        assert "auto_advance" in state["config"]
        assert "end_on_menu_return" not in state["config"]

    def test_config_read_reports_default_none(self, provisioned_bridge):
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(f"/{slot_id}/config", {})
        assert status == 200
        assert data["config"]["infer_endings"] is None

    @pytest.mark.parametrize('value', [0, 'junk', 'false', [], {}])
    def test_config_rejects_non_boolean_values(self, provisioned_bridge, value):
        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.post(
            f"/{slot_id}/config",
            {"config": {"infer_endings": value, "auto_advance": value}})
        assert status == 400
        assert provisioned_bridge.manager.get(slot_id).infer_endings is None

    def test_config_gate_drops_inferred_ending_over_http(self, provisioned_bridge):
        """End-to-end over the wire: opt-out set via /config, shim pushes
        gameplay, an inferred ending and left_to_title: the ending row is
        dropped, the title return is a lifecycle fact, the slot survives."""
        slot_id = _assign_slot(provisioned_bridge)
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/config", {"config": {"infer_endings": False}})
        assert status == 200
        for ev in (
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "story"},
            {"type": "ending", "basis": "inferred", "adapter_declared": False},
            {"type": "left_to_title"},
            {"type": "context", "context": "main_menu"},
        ):
            status, _, _ = provisioned_bridge.post(f"/{slot_id}/event", ev)
            assert status == 200
        status, state, _ = provisioned_bridge.get(f"/{slot_id}/state")
        assert status == 200
        assert state["status"] != "ended"
        assert "game_terminal" not in state
        kinds = [e.get("type") for e in state["transcript"]]
        assert "ending" not in kinds
        assert kinds.count("left_to_title") == 1
        # The slot survives: a title return never frees.
        status, data, _ = provisioned_bridge.get("/slots", token=ADMIN_TOKEN)
        assert status == 200
        assert len(data["slots"]) == 1

    def test_quit_still_ends_and_frees_with_gate_off(self, provisioned_bridge, monkeypatch):
        slot_id = _assign_slot(provisioned_bridge)
        # The HTTP acknowledgement precedes the stream-close callback.
        # Observe this slot's retirement before asking for the public list.
        retired = threading.Event()
        free = provisioned_bridge.manager.free_with_status

        def observe_free(key, **kwargs):
            result = free(key, **kwargs)
            if key == slot_id and result[0]:
                retired.set()
            return result

        monkeypatch.setattr(provisioned_bridge.manager, "free_with_status", observe_free)
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/config", {"config": {"infer_endings": False}})
        assert status == 200
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/event", {"type": "game_started"})
        assert status == 200
        status, _, _ = provisioned_bridge.post(
            f"/{slot_id}/event", {"type": "process_exiting", "reason": "quit"})
        assert status == 200
        # process_exiting closes the stream: the slot is auto-freed.
        assert retired.wait(timeout=5), "stream closure did not retire the slot"
        status, data, _ = provisioned_bridge.get("/slots", token=ADMIN_TOKEN)
        assert status == 200
        assert data["slots"] == []


class TestVersion:
    def test_root_and_status_carry_the_package_version(self, provisioned_bridge):
        from vnflight import __version__

        status, data, _ = provisioned_bridge.get("/")
        assert status == 200
        assert data["version"] == __version__
        assert data["name"] == "vnflight bridge"

        status, data, _ = provisioned_bridge.get("/status")
        assert status == 200
        assert data["version"] == __version__

        slot_id = _assign_slot(provisioned_bridge)
        status, data, _ = provisioned_bridge.get("/status")
        assert status == 200 and data["version"] == __version__
        status, data, _ = provisioned_bridge.get(f"/{slot_id}/status")
        assert status == 200 and data["version"] == __version__


@pytest.mark.parametrize(
    "route,body",
    [
        ("command", {"name": "advance", "nonce": "after-seal"}),
        ("event", {"type": "narration", "text": "After seal"}),
    ],
)
def test_reset_seal_contention_is_retryable(provisioned_bridge, monkeypatch, route, body):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    entered, release = threading.Event(), threading.Event()
    original = game._flush_transaction_events
    results = []

    def stalled():
        entered.set()
        assert release.wait(8)
        return original()

    def do_reset():
        with fx.manager.authority.operation_lock(slot):
            results.append(game.reset())

    monkeypatch.setattr(game, "_flush_transaction_events", stalled)
    thread = threading.Thread(target=do_reset)
    thread.start()
    try:
        assert entered.wait(3)
        code, reply, _ = fx.post(f"/{slot}/{route}", body)
        assert code == 503 and reply["error_class"] == "retry", reply
        assert reply["retryable"] and reply["reason"] == "reservation_busy"
    finally:
        release.set()
        thread.join(8)
    assert not thread.is_alive() and results == [True]
    assert fx.post(f"/{slot}/{route}", body)[0] == 200


@pytest.mark.parametrize("error", ["target", "publication"])
def test_global_reset_reports_new_fault_and_continues_other_slots(provisioned_bridge, monkeypatch, error):
    from vnflight.bridge import GenerationTransitionError

    fx = provisioned_bridge
    first, second = _assign_slot(fx), _assign_slot(fx)
    game = fx.manager.get(first)

    def fail():
        game._generation_fence.publication_failures = 2
        raise (GenerationTransitionError("target") if error == "target" else RuntimeError("publication"))

    monkeypatch.setattr(game, "_commit_generation_fence", fail)
    code, body, _ = fx.post("/reset", {}, token=ADMIN_TOKEN)
    assert code == 409 and body["error_reason"] == "generation_transition_failed", body
    assert [row["outcome"] for row in body["slots"]] == ["generation_transition_failed", "reset"]
    assert fx.manager.get(second).reset_generation == 1


def test_mixed_global_reset_retains_identity_until_pending_slot_reconciles(provisioned_bridge, monkeypatch):
    from vnflight.client import BridgeClient
    from vnflight.credentials import Credential, CredentialBinding
    from vnflight.reservations import Busy

    fx = provisioned_bridge
    slots = [_assign_slot(fx) for _ in range(3)]
    first, busy, changed = [fx.manager.get(slot) for slot in slots]
    url = "http://127.0.0.1:" + str(fx.port)
    client = BridgeClient(url, credential=Credential("admin", CredentialBinding(url, fx.server.bridge_launch_id), ADMIN_TOKEN))
    assert client.prepare_reset()
    identity = client._pending_reset_id
    assert changed.reset()

    def blocked(*_args, **_kwargs):
        raise Busy(not_applied=True)

    with monkeypatch.context() as patch:
        patch.setattr(busy, "reset", blocked)
        assert not client.reset_bridge()
    assert client._pending_reset_id == identity
    assert [row["outcome"] for row in client.last_reset_result["slots"]] == ["reset", "busy", "scope_changed"]
    first.push_event({"type": "narration", "text": "Story after reset"})
    assert not client.reset_bridge()
    assert [row["outcome"] for row in client.last_reset_result["slots"]] == ["already_applied", "reset", "scope_changed"]
    assert client._pending_reset_id is None
    assert first.reset_generation == busy.reset_generation == changed.reset_generation == 1
    assert first.transcript[-1]["text"] == "Story after reset"


def test_http_load_retries_failed_memory_publication(provisioned_bridge, monkeypatch):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    original = game._push_event_serialized
    attempts = []

    def fail_once(event, **kwargs):
        if event.get("restore_id") == "memory-fault":
            attempts.append(event)
            if len(attempts) == 1:
                raise RuntimeError("memory publication fault")
        return original(event, **kwargs)

    monkeypatch.setattr(game, "_push_event_serialized", fail_once)
    code, reply, _ = fx.post(f"/{slot}/event", {"type": "game_resumed", "reason": "load", "restore_id": "memory-fault"})
    assert code == 200, reply
    assert len(attempts) == 2
    assert game._generation_fence is None and game.reset_generation == 1
    assert sum(row.get("restore_id") == "memory-fault" for row in game.transcript) == 1


@pytest.mark.parametrize("global_reset", [False, True])
def test_reset_blocked_by_pending_load_is_not_an_automatic_reset(provisioned_bridge, monkeypatch, global_reset):
    from vnflight.bridge import TransactionJournalError

    fx = provisioned_bridge
    slot = _assign_slot(fx)
    game = fx.manager.get(slot)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(game, "_persist_transaction_meta", lambda **kwargs: False)
            with pytest.raises(TransactionJournalError):
                game.push_event({"type": "game_resumed", "reason": "load", "restore_id": "pending-load"})
            assert game._generation_fence.kind == "load"
            if global_reset:
                code, reply, _ = fx.post("/reset", {}, token=ADMIN_TOKEN)
                assert reply["slots"] == [{"slot_id": slot, "outcome": "busy"}]
            else:
                code, reply, _ = fx.post(f"/{slot}/reset", {})
                assert reply.get("pending") is not True
            assert code == 503 and reply["outcome"] == "not_applied"
            assert game.reset_generation == 0
            assert game._generation_fence.kind == "load"
    finally:
        game.retry_journal()
        game._durability.barrier(5)


def _http_claim_shim(bridge_fx, slot, instance, replaces=None):
    from credential_helpers import shim_request
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    client = bridge_fx.clients[slot]
    code, _ = shim_request(
        client,
        "POST",
        client.bridge_url + "/slots/assign",
        {
            "game_id": client.fixture_game_id,
            "game_pid": client.fixture_game_pid,
            "launch_id": client.credential.binding.game_launch_id,
            "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            "shim_instance": instance,
            "replaces": replaces,
        },
    )
    return code


def _http_send_shim(bridge_fx, slot, instance, seq, *, route="event", kind="narration", **extra):
    body = {"type": kind, "text": f"row-{seq}", "_shim_instance": instance, "_source_seq": seq, "_source_lane": "story"}
    body.update(extra)
    return bridge_fx.post(f"/{slot}/{route}", body)


def _http_dispatched_act(bridge_fx, instance="previous", nonce="open-menu"):
    slot = _assign_slot(bridge_fx)
    gs = bridge_fx.manager.get(slot)
    assert _http_claim_shim(bridge_fx, slot, instance, gs._shim_transport.instance) == 200
    assert _http_send_shim(bridge_fx, slot, instance, 1, route="reset")[0] == 200
    gs = bridge_fx.manager.get(slot)
    ok, detail, _ = gs.submit_command_with_ack(
        {"name": "act", "args": {"index": 1, "decision": gs.get_state()["decision"]}, "nonce": nonce, "reset_generation": gs.reset_generation}
    )
    assert ok, detail
    assert gs.consume_command()["nonce"] == nonce
    return slot, gs


@pytest.mark.parametrize("receipt_first", [True, False])
def test_compacted_tombstone_preserves_hover_and_unconfirmed_outcome(provisioned_bridge, receipt_first):
    from vnflight.action_outcome import action_outcome

    slot, gs = _http_dispatched_act(provisioned_bridge)
    assert _http_claim_shim(provisioned_bridge, slot, "replacement", "previous") == 200

    def receipt():
        return _http_send_shim(
            provisioned_bridge,
            slot,
            "previous",
            2,
            kind="command_result",
            command="act",
            nonce="open-menu",
            success=False,
            execution_pending=False,
            reason="click_failed",
            error="The click did not complete.",
            mutation_may_have_applied=True,
            target_hovered=True,
            retry_safe=False,
        )

    def reset():
        return _http_send_shim(provisioned_bridge, slot, "replacement", 1, route="reset")

    for step in ((receipt, reset) if receipt_first else (reset, receipt)):
        assert step()[0] == 200
    record = gs.get_action_transaction("open-menu")
    assert record["outcome_unconfirmed"] is True and not record.get("late_outcome_confirmed"), record
    assert action_outcome(record) == "unconfirmed"
    with gs._lock:
        live = gs._act_transactions["open-menu"]
        live["drain_index"] = gs._transaction_event_total(live)
        assert gs._compact_transaction_locked(live)
        tombstone = dict(live)
    assert tombstone["mutation_may_have_applied"] is True and tombstone["target_hovered"] is True
    assert action_outcome(tombstone) == "unconfirmed"


@pytest.mark.parametrize("replaced", [False, True])
def test_receipt_fields_cannot_overwrite_bridge_receipt_bookkeeping(provisioned_bridge, replaced):
    slot, gs = _http_dispatched_act(provisioned_bridge)
    if replaced:
        assert _http_claim_shim(provisioned_bridge, slot, "replacement", "previous") == 200
    assert (
        _http_send_shim(
            provisioned_bridge,
            slot,
            "previous",
            2,
            kind="command_result",
            command="act",
            nonce="open-menu",
            execution_pending=False,
            success=True,
            resolved_as="button",
            receipt_position=["previous", 99],
            retired_reason="from the receipt",
            late_outcome_confirmed=False,
        )[0]
        == 200
    )
    record = gs.get_action_transaction("open-menu")
    assert record["receipt_position"] == ["previous", 2]
    assert record.get("retired_reason") != "from the receipt"
    assert record.get("late_outcome_confirmed") is (True if replaced else None)
    assert (
        _http_send_shim(
            provisioned_bridge,
            slot,
            "previous",
            3,
            kind="command_result",
            command="act",
            nonce="open-menu",
            execution_pending=False,
            success=False,
            reason="native_exception",
            error="Failed on return.",
        )[0]
        == 200
    )
    assert gs.get_action_transaction("open-menu")["transaction_state"] == "failed"


def test_http_act_nonce_conflict_returns_409_and_keeps_original_transaction(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    client = provisioned_bridge.clients[slot]
    command = {"name": "act", "args": {"index": 1}, "nonce": "same", "reset_generation": 0}
    assert client._post("/command", command)[0] == 200
    code, rejected = client._post("/command", dict(command, args={"index": 2}))
    assert code == 409
    assert rejected["reason"] == "act_retry_payload_mismatch"
    gs = provisioned_bridge.manager.get(slot)
    assert len(gs.pending_commands) == 1
    assert gs.get_action_transaction("same")["submitted_target"] == 1


def _publish_shim_event(client, kind, **fields):
    from credential_helpers import shim_request

    client.fixture_source_sequence += 1
    payload = dict(
        type=kind,
        _shim_instance=client.fixture_shim_instance,
        _source_lane="story",
        _source_seq=client.fixture_source_sequence,
        **fields,
    )
    route = "/request" if kind == "choice_request" else "/event"
    code, result = shim_request(client, "POST", client._url(route), payload)
    assert code == 200, result
    return payload


@pytest.mark.parametrize("first", ["act", "save"])
def test_http_nonce_cannot_cross_command_families(provisioned_bridge, first):
    from credential_helpers import shim_request

    client = provision(provisioned_bridge.server, f"owned-nonce-family-{first}")
    _publish_shim_event(client, "choice_request", id="menu", choices=["Continue"])
    snapshot = client.state()
    commands = {
        "act": {
            "name": "act",
            "nonce": "shared",
            "reset_generation": snapshot["reset_generation"],
            "args": {"index": 1, "decision": snapshot["decision"]},
        },
        "save": {"name": "save", "nonce": "shared", "args": {"slot": "owned-only"}},
    }
    second = "save" if first == "act" else "act"
    code, accepted = client._post("/command", commands[first])
    assert code == 200, accepted
    code, rejected = client._post("/command", commands[second])
    assert code == 409, rejected
    assert rejected["reason"] == "nonce_family_mismatch"
    assert rejected.get("command_result") is None
    code, polled = shim_request(client, "GET", client._url("/command"))
    assert code == 200 and polled["command"]["name"] == first
    _publish_shim_event(client, "command_result", command=first, nonce="shared", success=True)
    code, polled = shim_request(client, "GET", client._url("/command"))
    assert code == 200 and polled["command"] is None
    code, replay = client._post("/command", commands[first])
    assert code == 200, replay


def _complete_http_set_command(client, command):
    from credential_helpers import shim_request

    code, response = client._post("/command", command)
    assert code == 200, response
    code, response = shim_request(client, "GET", client._url("/command"))
    assert code == 200 and response["command"]["nonce"] == command["nonce"]
    return _publish_shim_event(
        client,
        "command_result",
        command=command["name"],
        nonce=command["nonce"],
        success=True,
        value=command["args"]["value"],
    )


@pytest.mark.parametrize("changed", [False, True])
def test_http_retained_receipt_checks_payload_after_signature_churn(provisioned_bridge, changed):
    from credential_helpers import shim_request

    client = provision(provisioned_bridge.server, f"owned-command-retry-{changed}")
    state = provisioned_bridge.manager.get(client.credential.binding.slot_id)
    original = {"name": "set", "nonce": "original", "args": {"key": "typing_speed", "value": 100}}
    _complete_http_set_command(client, original)
    for index in range(state._MAX_COMMAND_NONCES):
        _complete_http_set_command(client, dict(original, nonce=f"other-{index}"))
    assert original["nonce"] in state._delivered_command_result_nonces
    retry = dict(original, args={"key": "typing_speed", "value": 999}) if changed else original
    code, response = client._post("/command", retry)
    if changed:
        assert code == 400, response
        assert "different command or argument" in response["error"]
        assert "command_result" not in response
    else:
        assert code == 200, response
        assert response["command_result"]["success"] is True
        assert response["command_result"]["value"] == 100
    code, response = shim_request(client, "GET", client._url("/command"))
    assert code == 200 and response["command"] is None
    rows = client.state()["transcript"]
    assert len([row for row in rows if row.get("nonce") == original["nonce"]]) == 1


@pytest.mark.parametrize("changed", [False, True])
def test_http_late_receipt_without_signature_refuses_reexecution(provisioned_bridge, changed):
    from credential_helpers import shim_request

    client = provision(provisioned_bridge.server, f"owned-late-receipt-{changed}")
    state = provisioned_bridge.manager.get(client.credential.binding.slot_id)
    state._MAX_COMMAND_NONCES = state._MAX_COMMAND_RESULT_NONCES = 1
    original = {"name": "set", "nonce": "original", "args": {"key": "typing_speed", "value": 100}}
    receipt = _complete_http_set_command(client, original)
    for nonce in ("second", "third"):
        _complete_http_set_command(client, dict(original, nonce=nonce))
    assert "original" not in state._recent_command_nonces
    assert "original" not in state._delivered_command_result_nonces
    client.fixture_source_sequence += 1
    code, response = shim_request(
        client,
        "POST",
        client._url("/event"),
        dict(receipt, _source_seq=client.fixture_source_sequence),
    )
    assert code == 200, response
    retry = dict(original, args={"key": "typing_speed", "value": 999}) if changed else original
    code, response = client._post("/command", retry)
    assert code == 409, response
    assert response["reason"] == "command_retry_identity_unavailable"
    assert "cannot be verified" in response["error"]
    assert "command_result" not in response
    assert not state.pending_commands
    assert "original" not in state._recent_command_nonces
    assert "original" in state._delivered_command_result_nonces
    code, response = shim_request(client, "GET", client._url("/command"))
    assert code == 200 and response["command"] is None


def _setup_title_load_peer(provisioned_bridge, monkeypatch, name):
    import time
    from types import SimpleNamespace
    from credential_helpers import shim_request
    from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock

    clock_val = [time.monotonic()]
    install_clock(
        monkeypatch,
        SimpleNamespace(time=time.time, monotonic=lambda: clock_val[0], sleep=time.sleep),
        BRIDGE_CLOCK_MODULES,
    )
    client = provision(provisioned_bridge.server, name)
    game = provisioned_bridge.manager.get(client.credential.binding.slot_id)

    def event(kind, **fields):
        _publish_shim_event(client, kind, **fields)

    def load(nonce="slow-load"):
        command = {
            "name": "load",
            "nonce": nonce,
            "args": {"slot": "1-owned"},
            "instance_id": game.instance_id,
            "reset_generation": game.reset_generation,
        }
        code, body = client._post("/command", command)
        assert code == 200, body
        code, body = shim_request(client, "GET", client._url("/command"))
        assert code == 200 and body["command"] == command, body
        return command

    def restore(kind):
        if kind == "story":
            event("dialogue", character="Narrator", text="Restored story")
        else:
            _publish_shim_event(client, "choice_request", id="restored-choice", choices=["Continue"])
        return client.state()

    event("narration", text="Before loading")
    event("left_to_title")
    event("context", context="main_menu")
    state = client.state()
    assert state["status"] != "ended" and "game_terminal" not in state
    assert game._title_hold is True
    return SimpleNamespace(client=client, game=game, clock=clock_val, event=event, load=load, restore=restore)


@pytest.mark.parametrize("kind", ["story", "choice"])
@pytest.mark.parametrize("seconds", [0, 180])
def test_restored_content_after_delivered_load_confirms_gameplay_without_time_window(
    provisioned_bridge, monkeypatch, kind, seconds
):
    peer = _setup_title_load_peer(provisioned_bridge, monkeypatch, f"load-scope-{kind}-{seconds}")
    peer.load()
    peer.clock[0] += seconds
    state = peer.restore(kind)
    assert "game_terminal" not in state
    assert state["status"] == ("running" if kind == "story" else "waiting_for_input")
    assert state["end_reason"] is None
    assert state["context"]["context"] == "in_game"
    assert [row.get("type") for row in peer.client.state()["transcript"]].count("gameplay_confirmed") == 1
    assert peer.game._title_hold is False


@pytest.mark.parametrize("nonce", ["slow-load", "unrelated-load"])
def test_load_failure_never_closes_stream_or_blocks_gameplay(provisioned_bridge, monkeypatch, nonce):
    peer = _setup_title_load_peer(provisioned_bridge, monkeypatch, f"load-fail-{nonce}")
    peer.load("slow-load")
    peer.event("command_result", command="load", nonce=nonce, success=False, error="Owned load failure")
    state = peer.restore("choice")
    assert state["status"] == "waiting_for_input" and state["end_reason"] is None
    assert [row.get("type") for row in peer.client.state()["transcript"]].count("gameplay_confirmed") == 1


@pytest.mark.parametrize("boundary", ["new_game", "load_ready"])
def test_each_title_return_opens_new_pending_start(provisioned_bridge, monkeypatch, boundary):
    peer = _setup_title_load_peer(provisioned_bridge, monkeypatch, f"title-rearm-{boundary}")
    command = peer.load()
    if boundary == "new_game":
        peer.event("game_started")
    else:
        peer.event("game_resumed", reason="load", restore_id="owned-restore", command_nonce=command["nonce"])
        peer.event(
            "command_result",
            command="load",
            nonce=command["nonce"],
            success=True,
            slot="1-owned",
            restore_id="owned-restore",
        )
        peer.event(
            "load_ready",
            restore_id="owned-restore",
            command_nonce=command["nonce"],
            screen_content={"screens": [], "texts": ["Loaded"], "buttons": []},
            game_state={},
            pending_request=None,
        )
    peer.event("narration", text="A genuinely new playthrough")
    assert peer.game._title_hold is False
    confirmed = [row.get("type") for row in peer.client.state()["transcript"]].count("gameplay_confirmed")
    peer.event("left_to_title")
    assert peer.game._title_hold is True
    state = peer.restore("choice")
    assert state["status"] == "waiting_for_input" and state["end_reason"] is None
    assert [row.get("type") for row in peer.client.state()["transcript"]].count("gameplay_confirmed") == confirmed + 1
    assert peer.game._title_hold is False


def test_external_load_retires_old_dispatch_and_rearms_title_hold(provisioned_bridge, monkeypatch):
    from credential_helpers import shim_request

    peer = _setup_title_load_peer(provisioned_bridge, monkeypatch, "external-load-retire")
    command = peer.load()
    peer.event("game_resumed", reason="load", restore_id="external-load")
    peer.event(
        "load_ready",
        restore_id="external-load",
        command_nonce=None,
        screen_content={"screens": [], "texts": ["Player loaded"], "buttons": []},
        game_state={},
        pending_request=None,
    )
    assert peer.game.reset_generation != command["reset_generation"]
    code, body = shim_request(peer.client, "GET", peer.client._url("/command"))
    assert code == 200 and body["command"] is None, body
    peer.event("narration", text="New timeline genuinely ends")
    peer.event("left_to_title")
    state = peer.client.state()
    assert state["status"] != "ended" and peer.game._title_hold is True


def _load_intent_restore(client, nonce, slot, *, receipt_first=False):
    begin = dict(reason="load", restore_id="restore", command_nonce=nonce)
    applied = dict(
        command="load",
        nonce=nonce,
        success=True,
        slot=slot,
        restore_id="restore",
        presentation_ready=False,
    )
    order = [("command_result", applied), ("game_resumed", begin)] if receipt_first else [("game_resumed", begin), ("command_result", applied)]
    for kind, fields in order:
        _publish_shim_event(client, kind, **fields)
    _publish_shim_event(
        client,
        "load_ready",
        restore_id="restore",
        command_nonce=nonce,
        screen_content={"screens": [], "texts": ["Camp"], "main_menu": False, "buttons": []},
        game_state={},
        pending_request=None,
    )


def _call_load_tool(client, *, budget=1.0, **params):
    import time
    from vnflight.handlers import HandlerContext, handle_tool

    return handle_tool(HandlerContext(client), "load", dict(params, _transport_deadline=time.monotonic() + budget))


@pytest.mark.parametrize("other", [False, True])
def test_default_false_on_nonce_read_still_observes_admitted_load(provisioned_bridge, other):
    from credential_helpers import shim_request
    from vnflight.client import BridgeClient

    physical = "1-vnfowned_named_camp"
    client = provision(provisioned_bridge.server, f"load-intent-other-{other}")
    game = provisioned_bridge.manager.get(client.credential.binding.slot_id)
    first = _call_load_tool(client, budget=0.3, name="camp", other=other)
    nonce = first["command_nonce"]
    delivered = shim_request(client, "GET", client._url("/command"))[1]["command"]
    assert delivered["args"].get("name_derived") is True
    _load_intent_restore(client, nonce, physical)
    fresh_client = BridgeClient(client.bridge_url, credential=client.credential)
    for observer in (client, fresh_client):
        result = _call_load_tool(observer, command_nonce=nonce, other=False)
        assert result["confirmed"] and result["slot"] == physical, result
    assert not game.pending_commands


@pytest.mark.parametrize("receipt_first", [False, True])
@pytest.mark.parametrize("superseded", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_stateless_retry_checks_intent_and_reports_resolved_file_all_tuples(
    provisioned_bridge, named, receipt_first, superseded
):
    from credential_helpers import shim_request
    from vnflight.client import BridgeClient

    physical = "1-vnfowned_named_camp"
    literal = {"slot": "named-camp"}
    client = provision(provisioned_bridge.server, f"load-intent-{named}-{receipt_first}-{superseded}")
    game = provisioned_bridge.manager.get(client.credential.binding.slot_id)
    original, changed = ({"name": "camp"}, literal) if named else (literal, {"name": "camp"})
    nonce = _call_load_tool(client, budget=0.3, other=True, **original)["command_nonce"]
    delivered = shim_request(client, "GET", client._url("/command"))[1]["command"]
    slot = physical if delivered["args"].get("name_derived") else delivered["args"]["slot"]
    assert slot == (physical if named else "named-camp")
    _load_intent_restore(client, nonce, slot, receipt_first=receipt_first)
    if superseded:
        assert client.reset_bridge()
    for wrong in (dict(changed, other=True), original, {"slot": physical, "other": True}):
        observer = BridgeClient(client.bridge_url, credential=client.credential)
        refused = _call_load_tool(observer, command_nonce=nonce, **wrong)
        assert refused["reason"] == "load_retry_payload_mismatch", refused
    for args in (dict(original, other=True), {}):
        observer = BridgeClient(client.bridge_url, credential=client.credential)
        answer = _call_load_tool(observer, command_nonce=nonce, **args)
        assert answer["success"] and answer["slot"] == slot, answer
    assert not game.pending_commands


def test_bridge_replay_and_queued_observation_bind_selector_kind(provisioned_bridge):
    from credential_helpers import shim_request
    from vnflight.client import BridgeClient

    named = {"slot": "named-camp", "name_derived": True, "display_name": "camp"}
    literal = {"slot": "named-camp"}
    client = provision(provisioned_bridge.server, "load-intent-queued")
    state = client.state()
    command = {
        "name": "load",
        "nonce": "camp",
        "args": named,
        "instance_id": state["instance_id"],
        "reset_generation": state["reset_generation"],
    }
    assert client._post("/command", command)[0] == 200
    for route in ("/command", "/command-result"):
        assert client._post(route, command)[0] == 200
        for args in (literal, dict(named, other=True), dict(named, display_name="other")):
            code, result = client._post(route, dict(command, args=args))
            assert code == (400 if route == "/command" else 409), result
            assert result["reason"].endswith("retry_payload_mismatch"), result
    observer = BridgeClient(client.bridge_url, credential=client.credential)
    assert _call_load_tool(observer, budget=0.3, command_nonce="camp")["pending"]
    assert _call_load_tool(observer, budget=0.3, command_nonce="camp", **literal)["reason"] == "load_in_progress"
    assert shim_request(client, "GET", client._url("/command"))[1]["command"] == command


def test_long_reader_session_does_not_silently_stop_images(provisioned_bridge):
    from types import SimpleNamespace as NS
    from test_visual_history import frame
    from vnflight.visual_history import VisualDelivery

    slot = _assign_slot(provisioned_bridge)
    gs, client = provisioned_bridge.manager.get(slot), provisioned_bridge.clients[slot]
    client.see_visuals = True
    feed = VisualDelivery()
    ctx = NS(client=client, hooks=NS(format_screenshot=None))
    for n in range(1, 281):
        anchor = "%032x" % n
        gs.push_event(frame(n, after_story_id=anchor))
        result = {
            "text": "Owned line.",
            "_story_render_sections": [
                {"channel": "text", "text": "Owned line.", "_story_parts": [{"_story_id": anchor}]}
            ],
        }
        delivered = feed.attach(ctx, result, feed.scope(client), {})
        assert [f["capture_sequence"] for f in delivered["_visual_observations"]["visual_frames"]] == [n]


def test_visual_history_body_validation_and_shim_token_rejection(provisioned_bridge):
    first, second = _assign_slot(provisioned_bridge), _assign_slot(provisioned_bridge)
    route = f"/{first}/visual-history"
    code, result, _ = provisioned_bridge.post(route, {"extra": True})
    assert code == 400 and result["error_reason"] == "invalid_payload"
    assert provisioned_bridge.post(route, {}, token=None)[0] == 403
    assert provisioned_bridge.post(route, {}, token=provisioned_bridge.clients[second].token)[0] == 403
    assert provisioned_bridge.post(route, {}, token=provisioned_bridge.clients[first].fixture_shim_token, role="shim")[0] == 403
    assert provisioned_bridge.post(route, {})[0] == 200
