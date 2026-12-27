"""Cross-Kernel JSONL Stream Replay Specification.

Drives deterministic, multi-step JSONL shim event streams end-to-end across:
  ``SlotManager`` / ``ReservationAuthority`` / ``BridgeHandler`` (in-memory HTTP dispatch)
  -> ``GameState`` (durable JSONL transaction journal, passive overlay & visual history)
  -> ``BridgeClient`` (cursor, prefetch, transaction settlement, late receipt watches)
  -> ``HandlerContext`` (``handle_tool`` for ``state``, ``wait``, ``act``, ``rewind``,
     ``save``, ``load``, ``input_text``)
  -> ``MCP`` (``_mcp_result_text`` in ``text``, ``quiet``, ``json``) & ``CLI``
     (``ClientState``, ``_save_session``, ``render_tool_text``, ``cmd_choices``, ``cmd_history``)

Zero OS sockets and zero real wall sleeps are permitted anywhere in this suite.
"""
from __future__ import annotations

from argparse import Namespace
import email.message
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import time
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit

import pytest

from vnflight import (
    bridge as bridge_mod,
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    mcp,
    overlay_presentation as overlay_pres_mod,
    settle as settle_mod,
    visual_history as visual_hist_mod,
)
from vnflight.action_outcome import action_verdict
from vnflight.bridge import BridgeHandler, GameState, SlotManager
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.lib import ClientState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
from vnflight.tool_text import render_tool_text


PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAF"
    "gAI/ScLbtAAAAABJRU5ErkJggg=="
)


class VirtualReplayClock:
    """Shared deterministic monotonic & wall clock advancing on virtual sleeps."""

    def __init__(self, start_wall: float = 1_750_000_000.0, start_mono: float = 10_000.0) -> None:
        self.wall = float(start_wall)
        self.mono = float(start_mono)
        self.sleep_calls: list[float] = []

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float) -> None:
        dt = max(0.0, float(seconds))
        self.sleep_calls.append(dt)
        self.mono += dt
        self.wall += dt

    def advance(self, seconds: float) -> None:
        dt = max(0.0, float(seconds))
        self.mono += dt
        self.wall += dt

    def strftime(self, fmt: str, *args: Any) -> str:
        return time.strftime(fmt, time.gmtime(self.wall))


def _parse_raw_http_response(raw: bytes) -> tuple[int, Any]:
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.splitlines()[0].decode("latin-1")
    code = int(status_line.split()[1])
    if not body:
        return code, {}
    for header_line in head.splitlines()[1:]:
        lower = header_line.lower()
        if lower.startswith(b"content-type:") and b"image/png" in lower:
            return code, body
    return code, json.loads(body.decode("utf-8"))


class LoopbackBridgeBus:
    """In-memory ``BridgeHandler`` router backed by a real ``SlotManager`` & journal."""

    BASE_URL = "http://127.0.0.1:59500"

    def __init__(self, storage_dir: Path, clock: VirtualReplayClock, bridge_launch_id: str | None = None) -> None:
        self.storage_dir = storage_dir
        self.clock = clock
        self.bridge_launch_id = bridge_launch_id or secrets.token_hex(12)
        self.manager = SlotManager(storage_dir=str(storage_dir), require_token=True, load_archives=True)
        self.manager.connection_owned_by = staticmethod(lambda *_a, **_k: True)
        self.manager.activate_credentials(self.bridge_launch_id)
        self.post_command_hooks: list[Callable[[str, str], None]] = []
        self.server_stub = SimpleNamespace(
            slots=self.manager,
            bridge_launch_id=self.bridge_launch_id,
            keep_alive=True,
            verbose=False,
            allowed_hosts=set(),
            log=lambda *_a, **_k: None,
            admit_authorized_request=lambda _req, _access: True,
            header_complete=lambda _req: None,
            _diagnostics=SimpleNamespace(status=lambda: {"pending": 0, "dropped": 0}),
            _closed=SimpleNamespace(is_set=lambda: False),
            _shutdown_deadline=None,
            _lifecycle_lock=bridge_mod.threading.Lock(),
        )

    def close(self) -> None:
        for gs in list(self.manager.slots.values()) + list(self.manager.transaction_archives.values()):
            try:
                gs._close_log()
            except Exception:
                pass
            try:
                gs._durability.close()
            except Exception:
                pass

    def dispatch(
        self,
        method: str,
        url_or_path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        parsed = urlsplit(url_or_path)
        path_with_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        raw_body = json.dumps(body).encode("utf-8") if body is not None else b""

        msg = email.message.Message()
        msg["Host"] = "127.0.0.1:59500"
        if method.upper() == "POST":
            msg["Content-Type"] = "application/json"
            msg["Content-Length"] = str(len(raw_body))
        for k, v in (headers or {}).items():
            if k in msg:
                del msg[k]
            msg[k] = str(v)

        handler = BridgeHandler.__new__(BridgeHandler)
        handler.server = self.server_stub
        handler.client_address = ("127.0.0.1", 50001)
        handler.request = object()
        handler.connection = SimpleNamespace(
            gettimeout=lambda: None,
            settimeout=lambda _t: None,
            shutdown=lambda _how: None,
            getsockname=lambda: ("127.0.0.1", 59500),
        )
        handler.requestline = f"{method.upper()} {path_with_query} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.command = method.upper()
        handler.path = path_with_query
        handler.headers = msg
        handler.rfile = io.BytesIO(raw_body)
        handler.wfile = io.BytesIO()
        handler.close_connection = False
        handler._headers_buffer = []

        if method.upper() == "GET":
            handler.do_GET()
        else:
            handler.do_POST()

        code, payload = _parse_raw_http_response(handler.wfile.getvalue())
        if method.upper() == "POST" and 200 <= code < 300:
            for hook in list(self.post_command_hooks):
                hook(method.upper(), parsed.path)
        return code, payload

    def make_client(self, credential: Credential) -> "LoopbackBridgeClient":
        return LoopbackBridgeClient(self, credential)

    def provision_game(
        self,
        game_id: str,
        *,
        shim_instance: str = "shim-inc-1",
    ) -> tuple["LoopbackBridgeClient", "ScriptedShimPeer", GameState]:
        binding = CredentialBinding(self.BASE_URL, self.bridge_launch_id)
        admin = self.make_client(Credential("admin", binding, self.manager.admin_token))
        code, minted = admin._request("POST", self.BASE_URL + "/launchers", {})
        assert code == 201, minted

        launcher = self.make_client(Credential("launcher", binding, minted["launcher_token"]))
        launch_id = secrets.token_hex(12)
        slot_token = secrets.token_urlsafe(24)
        shim_token = secrets.token_urlsafe(32)
        code, reserved = launcher._request(
            "POST",
            self.BASE_URL + "/reservations",
            {
                "game_id": game_id,
                "game_launch_id": launch_id,
                "slot_token": slot_token,
                "shim_token_hash": hashlib.sha256(shim_token.encode()).hexdigest(),
            },
        )
        assert code == 201, reserved
        slot_id = int(reserved["slot_id"])
        slot_cred = Credential(
            "slot",
            CredentialBinding(self.BASE_URL, self.bridge_launch_id, launch_id, slot_id),
            slot_token,
        )
        client = self.make_client(slot_cred)
        shim = ScriptedShimPeer(
            bus=self,
            slot_id=slot_id,
            game_id=game_id,
            launch_id=launch_id,
            shim_token=shim_token,
            shim_instance=shim_instance,
        )
        shim.claim_slot()
        gs = self.manager.get(slot_id)
        assert gs is not None
        gs._ACTION_SETTLE_GRACE = 0.0
        gs._CHOICE_ATTRIBUTED_SETTLE_GRACE = 0.0
        gs._ATTRIBUTED_SETTLE_GRACE = 0.0
        return client, shim, gs


class LoopbackBridgeClient(BridgeClient):
    """Real ``BridgeClient`` whose ``_request_once`` traverses ``LoopbackBridgeBus`` in-memory."""

    def __init__(self, bus: LoopbackBridgeBus, credential: Credential) -> None:
        super().__init__(bus.BASE_URL, credential=credential)
        self._bus = bus

    def _credential_headers(self, url: str = "") -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if url and urlsplit(url).path.rstrip("/").endswith("/reset"):
            headers["X-VNFlight-Shim-Protocol"] = str(SHIM_PROTOCOL_VERSION)
        cred = self.credential
        if cred is not None:
            header = {
                CredentialRole.ADMIN: "X-VNFLIGHT-Admin-Token",
                CredentialRole.LAUNCHER: "X-VNFLIGHT-Launcher-Token",
                CredentialRole.SLOT: "X-Slot-Token",
            }[cred.role]
            headers[header] = cred.token
            if self.admin_override and cred.role == CredentialRole.ADMIN:
                headers["X-VNFLIGHT-Admin-Override"] = "1"
        return headers

    def _request_once(
        self,
        method: str,
        url: str,
        data: dict[str, Any] | None = None,
        timeout: float = 5.0,
        *,
        connect_probe: bool = False,
        deadline: float | None = None,
    ) -> tuple[int, Any]:
        headers = self._credential_headers(url)
        code, payload = self._bus.dispatch(method, url, body=data, headers=headers)
        if code:
            self._mark_up()
        self.last_http_status = code or None
        if code >= 400 and isinstance(payload, dict):
            self.last_http_error = payload.get("error_reason") or payload.get("reason") or payload.get("error")
        elif 200 <= code < 300:
            self.last_http_error = None
        return code, payload


class ScriptedShimPeer:
    """Simulated Ren'Py shim peer speaking the real sequenced JSONL outbox wire protocol."""

    def __init__(
        self,
        *,
        bus: LoopbackBridgeBus,
        slot_id: int,
        game_id: str,
        launch_id: str,
        shim_token: str,
        shim_instance: str,
    ) -> None:
        self.bus = bus
        self.slot_id = slot_id
        self.game_id = game_id
        self.launch_id = launch_id
        self.shim_token = shim_token
        self.shim_instance = shim_instance
        self.source_seq = 0
        self.timeline_serial = 1

    def _headers(self) -> dict[str, str]:
        return {
            "X-VNFlight-Shim-Token": self.shim_token,
            "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION),
        }

    def claim_slot(self, *, replaces: list[str] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "game_id": self.game_id,
            "game_pid": os.getpid(),
            "launch_id": self.launch_id,
            "shim_instance": self.shim_instance,
            "shim_protocol_version": SHIM_PROTOCOL_VERSION,
        }
        if replaces is not None:
            body["replaces"] = list(replaces)
        code, reply = self.bus.dispatch(
            "POST",
            "/slots/assign",
            body=body,
            headers=self._headers(),
        )
        assert code == 200, reply
        return reply

    def next_seq(self) -> int:
        self.source_seq += 1
        return self.source_seq

    def post_event(self, payload: dict[str, Any], *, lane: str = "story") -> tuple[int, Any]:
        wire = dict(payload)
        seq = wire.setdefault("_source_seq", self.next_seq())
        wire.setdefault("_shim_instance", self.shim_instance)
        wire.setdefault("_source_id", self.shim_instance)
        wire.setdefault("_source_lane", lane)
        if wire.get("type") in {"game_state", "screen_content", "choice_request"}:
            wire.setdefault("timeline_serial", self.timeline_serial)
        assert isinstance(seq, int)
        return self.bus.dispatch("POST", f"/{self.slot_id}/event", body=wire, headers=self._headers())

    def post_request(self, payload: dict[str, Any]) -> tuple[int, Any]:
        wire = dict(payload)
        wire.setdefault("_source_seq", self.next_seq())
        wire.setdefault("_shim_instance", self.shim_instance)
        wire.setdefault("_source_id", self.shim_instance)
        wire.setdefault("_source_lane", "story")
        wire.setdefault("timeline_serial", self.timeline_serial)
        return self.bus.dispatch("POST", f"/{self.slot_id}/request", body=wire, headers=self._headers())

    def post_reset(self, *, cause_nonce: str | None = None, carry_story: bool = False) -> tuple[int, Any]:
        wire: dict[str, Any] = {
            "_shim_instance": self.shim_instance,
            "_source_id": self.shim_instance,
            "_source_lane": "story",
            "_source_seq": self.next_seq(),
            "carry_story": carry_story,
        }
        if cause_nonce is not None:
            wire["cause_nonce"] = cause_nonce
        return self.bus.dispatch("POST", f"/{self.slot_id}/reset", body=wire, headers=self._headers())

    def pop_command(self) -> dict[str, Any] | None:
        code, reply = self.bus.dispatch("GET", f"/{self.slot_id}/command", headers=self._headers())
        assert code == 200, reply
        return reply.get("command")

    def pop_action(self, request_id: str | None = None) -> dict[str, Any] | None:
        q = f"?request_id={request_id}" if request_id else ""
        code, reply = self.bus.dispatch("GET", f"/{self.slot_id}/action{q}", headers=self._headers())
        assert code == 200, reply
        return reply.get("action")

    def replay_jsonl(self, jsonl_text: str) -> list[tuple[int, Any]]:
        """Replay a newline-delimited JSONL stream of ``/event`` and ``/request`` rows."""
        replies: list[tuple[int, Any]] = []
        for raw_line in jsonl_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            row = json.loads(line)
            route = row.pop("_route", "event")
            if route == "request":
                code, payload = self.post_request(row)
            elif route == "reset":
                code, payload = self.post_reset(
                    cause_nonce=row.get("cause_nonce"),
                    carry_story=bool(row.get("carry_story", False)),
                )
            else:
                lane = row.pop("_lane", "story")
                code, payload = self.post_event(row, lane=lane)
            assert code == 200, (row, code, payload)
            replies.append((code, payload))
        return replies

    def fork_replacement(self, new_instance: str) -> "ScriptedShimPeer":
        """Simulate an in-game reload creating a fresh shim incarnation on the same slot."""
        return ScriptedShimPeer(
            bus=self.bus,
            slot_id=self.slot_id,
            game_id=self.game_id,
            launch_id=self.launch_id,
            shim_token=self.shim_token,
            shim_instance=new_instance,
        )


def _jsonl(*rows: dict[str, Any]) -> str:
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)


def _choice_rows(menu_id: str, labels: list[str], *, buttons: list[dict[str, Any]] | None = None, stats: dict[str, Any] | None = None, extra_gs: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    interactions = [
        {
            "id": f"choice:{idx}",
            "source": "choice",
            "type": "choice",
            "index": idx,
            "choice_index": idx,
            "display_label": label,
            "screen": "choice",
            "action_strs": [f"ChoiceReturn({idx})"],
        }
        for idx, label in enumerate(labels, 1)
    ]
    screen_buttons = [
        {
            **b,
            "index": b.get("index", len(labels) + offset),
            "display_label": b.get("display_label", b["label"]),
            "action_strs": list(b.get("action_strs") or b.get("actions") or ["NullAction()"]),
        }
        for offset, b in enumerate(buttons or [], 1)
    ]
    for b in screen_buttons:
        interactions.append(
            {
                "id": b["id"],
                "source": "button",
                "type": b.get("type", "other"),
                "index": b.get("index", 1),
                "label": b["label"],
                "display_label": b["label"],
                "screen": b.get("screen", "hud"),
                "actions": list(b.get("actions", ["NullAction()"])),
                "action_strs": list(b.get("actions", ["NullAction()"])),
            }
        )
    gs_row: dict[str, Any] = {
        "type": "game_state",
        "choice_request_id": menu_id,
        "choices": list(labels),
        "screen_buttons": screen_buttons,
        "interactions": interactions,
        "interaction_owner": f"owner-{menu_id}",
    }
    if stats is not None:
        gs_row["stats"] = dict(stats)
    if extra_gs:
        gs_row.update(extra_gs)
    return [
        {
            "_route": "request",
            "type": "choice_request",
            "id": menu_id,
            "choices": list(labels),
            "interactions": [r for r in interactions if r["source"] == "choice"],
        },
        {
            "type": "screen_content",
            "screens": ["say", "choice"] + ([b.get("screen", "hud") for b in screen_buttons]),
            "texts": list(labels),
            "buttons": screen_buttons,
            "main_menu": False,
        },
        gs_row,
    ]


@pytest.fixture
def replay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Install virtual clocks across all host kernels and forbid real sockets & wall sleeps."""
    clock = VirtualReplayClock()

    def _forbid_socket(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("OS socket creation is forbidden in test_cross_kernel_replay_spec.py")

    monkeypatch.setattr(socket, "socket", _forbid_socket)
    monkeypatch.setattr(socket, "create_connection", _forbid_socket)

    from clock_helpers import FORMAT_CLOCK_MODULES, FULL_HOST_CLOCK_MODULES, install_clock

    time_proxy = SimpleNamespace(
        time=clock.time,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        strftime=clock.strftime,
        gmtime=time.gmtime,
        localtime=time.localtime,
    )
    install_clock(
        monkeypatch,
        time_proxy,
        (*FULL_HOST_CLOCK_MODULES, *FORMAT_CLOCK_MODULES, overlay_pres_mod, visual_hist_mod),
    )

    prev_iface = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    bus = LoopbackBridgeBus(tmp_path / "bridge_logs", clock)
    try:
        yield bus, clock, tmp_path
    finally:
        fmt_mod.set_text_interface(prev_iface)
        bus.close()


# ---------------------------------------------------------------------------
# Contract XK-1: Multi-Step Choice & Button Acts, Inline Stat Deltas, and MCP/CLI Parity
# ---------------------------------------------------------------------------


def test_xk1_choice_acts_inline_stats_and_mcp_cli_chronology(replay_env) -> None:
    bus, _, _ = replay_env
    client, shim, _ = bus.provision_game("roadwarden_demo")
    hud_btn = {"id": "hud:journal", "label": "Open Journal", "screen": "hud", "type": "other", "actions": ["ShowMenu('journal')"]}

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "Mist curls over the northern road."},
            {"type": "dialogue", "character": "Aster", "text": "Keep your lantern hooded."},
            {"type": "stats_update", "changed": {"vitality": 4, "coins": 12}},
            *_choice_rows("m-crossroads", ["Scout the watchtower", "Camp by the brook"], buttons=[hud_btn], stats={"vitality": 4, "coins": 12}),
        )
    )

    def _react(_method: str, path: str) -> None:
        if not path.endswith("/command"):
            return
        cmd = shim.pop_command()
        if cmd is None or cmd.get("name") != "act" or (cmd.get("args") or {}).get("id") != "choice:1":
            return
        nonce = cmd["nonce"]
        shim.replay_jsonl(
            _jsonl(
                {"type": "command_result", "command": "act", "nonce": nonce, "success": True, "resolved_as": "choice", "interaction_type": "choice", "label": "Scout the watchtower", "index": 1, "request_id": "m-crossroads", "execution_pending": True},
                {"type": "choice_resolved", "request_id": "m-crossroads", "index": 1, "label": "Scout the watchtower"},
                {"type": "narration", "text": "You climb the mossy stone stairs."},
                {"type": "stats_update", "changed": {"vitality": 3}},
                {"type": "dialogue", "character": "Aster", "text": "Look—signal fires in the valley!"},
                {"type": "command_result", "command": "act", "nonce": nonce, "success": True, "resolved_as": "choice", "interaction_type": "choice", "label": "Scout the watchtower", "index": 1, "request_id": "m-crossroads", "execution_pending": False},
                *_choice_rows("m-tower", ["Light a reply beacon", "Descend quietly"], buttons=[hud_btn], stats={"vitality": 3, "coins": 12}),
            )
        )

    bus.post_command_hooks.append(_react)
    ctx = handlers.HandlerContext(client, output_format="text")
    mcp_wait_text = mcp._mcp_result_text("wait", {"format": "text"}, handlers.handle_tool(ctx, "wait", {"timeout": 5}), "text")
    assert "Mist curls over the northern road." in mcp_wait_text and "[Aster] Keep your lantern hooded." in mcp_wait_text
    assert "Scout the watchtower" in mcp_wait_text and "Open Journal" in mcp_wait_text

    act_res = handlers.handle_tool(ctx, "act", {"target": "1", "timeout": 5})
    assert act_res["transaction_state"] == "settled", (act_res.get("reason"), act_res.get("error"), act_res)
    mcp_act_text = mcp._mcp_result_text("act", {"target": "1", "format": "text"}, act_res, "text")
    mcp_act_json = json.loads(mcp._mcp_result_text("act", {"target": "1", "format": "json"}, act_res, "json"))
    assert "Selected 1: Scout the watchtower" in mcp_act_text and "You climb the mossy stone stairs." in mcp_act_text
    assert "vitality" in mcp_act_text.lower() and "Light a reply beacon" in mcp_act_text
    assert mcp_act_json["action_outcome"] == "applied" and mcp_act_json["presented_number"] == 1
    assert [c["label"] for c in mcp_act_json["controls"][:2]] == ["Light a reply beacon", "Descend quietly"]

    fmt_mod.set_text_interface("cli")
    try:
        cli_act_text = render_tool_text("act", act_res, {"target": "1"})
    finally:
        fmt_mod.set_text_interface("mcp")
    assert "Selected 1: Scout the watchtower" in cli_act_text and "signal fires in the valley!" in cli_act_text.lower()


def test_xk1b_screen_button_click_completed_nonce_settles_immediately(replay_env) -> None:
    bus, _, _ = replay_env
    client, shim, gs = bus.provision_game("roadwarden_button_demo")
    hud_btn = {"id": "hud:journal", "label": "Open Journal", "screen": "hud", "type": "other", "actions": ["ShowMenu('journal')"]}
    close_btn = {"id": "journal:close", "label": "Close Journal", "screen": "journal", "index": 1, "actions": ["Return()"]}

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "Campfire embers glow."},
            *_choice_rows("m-camp", ["Rest", "Watch"], buttons=[hud_btn]),
        )
    )

    def _react(_method: str, path: str) -> None:
        if not path.endswith("/command"):
            return
        cmd = shim.pop_command()
        if cmd is None or cmd.get("name") != "act" or (cmd.get("args") or {}).get("id") != "hud:journal":
            return
        nonce = cmd["nonce"]
        shim.replay_jsonl(
            _jsonl(
                {"type": "command_result", "command": "act", "nonce": nonce, "success": True, "resolved_as": "button", "interaction_type": "other", "label": "Open Journal", "click_executed": True, "execution_pending": False, "timeline_serial": shim.timeline_serial},
                {"type": "screen_content", "screens": ["journal"], "texts": ["Quest: Inspect the northern watchtower."], "buttons": [close_btn], "main_menu": False},
                {"type": "game_state", "click_completed_nonce": nonce, "timeline_serial": shim.timeline_serial, "screen_buttons": [close_btn], "interactions": [{"id": "journal:close", "source": "button", "type": "nav", "index": 1, "display_label": "Close Journal", "screen": "journal", "action_strs": ["Return()"]}]},
            )
        )

    bus.post_command_hooks.append(_react)
    ctx = handlers.HandlerContext(client, output_format="text")
    handlers.handle_tool(ctx, "wait", {"timeout": 5})
    btn_res = handlers.handle_tool(ctx, "act", {"target": "Open Journal", "timeout": 5})
    assert btn_res["transaction_state"] == "settled"
    btn_text = mcp._mcp_result_text("act", {"target": "Open Journal", "format": "text"}, btn_res, "text")
    assert "Clicked Open Journal" in btn_text and "Close Journal" in btn_text
    btn_tx = gs.get_action_transaction(btn_res["action_nonce"])
    assert btn_tx['transaction_state'] == 'settled'
    assert btn_tx.get('compacted') is True or btn_tx.get('settled_by') == 'click_render_completed'


# ---------------------------------------------------------------------------
# Contract XK-2: Mid-Act Shim Replacement, Slot /reset, & Late Receipt Reconciliation
# ---------------------------------------------------------------------------


def test_xk2_mid_act_shim_replacement_reset_and_late_receipt_recovery(replay_env) -> None:
    bus, _, _ = replay_env
    client, shim_v1, gs = bus.provision_game("reload_demo", shim_instance="shim-v1")

    shim_v1.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "An ancient mechanism hums."},
            *_choice_rows("m-lever", ["Pull the brass lever", "Step back"]),
        )
    )
    ctx = handlers.HandlerContext(client, output_format="text")
    handlers.handle_tool(ctx, "wait", {"timeout": 2})

    # Submit act without waiting; shim_v1 fetches /command (dispatched=True) before reloading
    accepted = handlers.handle_tool(ctx, "act", {"target": "1", "action_nonce": "act-reload-1", "wait": False})
    assert accepted["transaction_state"] == "accepted"
    cmd = shim_v1.pop_command()
    assert cmd is not None and cmd["nonce"] == "act-reload-1"

    # Shim reloads in-game: shim_v2 claims the slot and posts /reset with its new _shim_instance
    shim_v2 = shim_v1.fork_replacement("shim-v2")
    shim_v2.claim_slot(replaces=["shim-v1"])
    code, reset_reply = shim_v2.post_reset()
    assert code == 200, reset_reply
    assert gs.reset_generation == 1

    # Before late receipt arrives, the dispatched act is retired as unconfirmed
    unconfirmed_tx = gs.get_action_transaction("act-reload-1")
    assert unconfirmed_tx["transaction_state"] == "failed"
    assert unconfirmed_tx["outcome_unconfirmed"] is True
    assert action_verdict(unconfirmed_tx).kind == "unconfirmed"

    # Retired shim_v1 drains its final outbox receipt over POST /event:
    # BridgeHandler acknowledges retired_shim_instance while applying the final act receipt!
    code, ignored_reply = shim_v1.post_event(
        {
            "type": "command_result",
            "command": "act",
            "nonce": "act-reload-1",
            "success": True,
            "resolved_as": "choice",
            "interaction_type": "choice",
            "label": "Pull the brass lever",
            "index": 1,
            "execution_pending": False,
        }
    )
    assert code == 200 and ignored_reply.get("reason") == "retired_shim_instance"

    # Re-sending the exact same receipt position is idempotently ignored
    dup_seq = shim_v1.source_seq
    code2, _ = shim_v1.post_event(
        {
            "_source_seq": dup_seq,
            "type": "command_result",
            "command": "act",
            "nonce": "act-reload-1",
            "success": True,
            "resolved_as": "choice",
            "interaction_type": "choice",
            "label": "Pull the brass lever",
            "index": 1,
            "execution_pending": False,
        }
    )
    assert code2 == 200

    reconciled = gs.get_action_transaction("act-reload-1")
    assert reconciled["transaction_state"] == "settled"
    assert reconciled["outcome_unconfirmed"] is False
    assert reconciled["late_outcome_confirmed"] is True

    # Nonce replay through HandlerContext + MCP reports the reconciled settled outcome
    replay = handlers.handle_tool(
        ctx,
        "act",
        {"target": "1", "action_nonce": "act-reload-1", "wait": False},
    )
    assert replay["deduplicated"] is True
    assert replay["transaction_state"] == "settled"
    mcp_json = json.loads(mcp._mcp_result_text("act", {"target": "1", "format": "json"}, replay, "json"))
    assert mcp_json["action_outcome"] == "applied"

    # Durable JSONL transaction journal reload preserves the late confirmation
    reloaded_gs = GameState()
    reloaded_gs._transaction_log_path = gs._transaction_log_path
    try:
        reloaded_gs._load_transaction_journal()
        durable = reloaded_gs.get_action_transaction("act-reload-1")
        assert durable["transaction_state"] == "settled"
        assert durable["outcome_unconfirmed"] is False
        assert durable["late_outcome_confirmed"] is True
    finally:
        reloaded_gs._durability.close()


# ---------------------------------------------------------------------------
# Contract XK-3: Nonce-Tagged Rewind Landing Capture & Non-Consuming Replay Lookup
# ---------------------------------------------------------------------------


def test_xk3_nonce_tagged_rewind_landing_and_nonconsuming_lookup(replay_env) -> None:
    bus, _, _ = replay_env
    client, shim, _ = bus.provision_game("echoes_rewind")

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "dialogue", "character": "Archivist", "text": "Will you unseal the red ledger?"},
            *_choice_rows("m-ledger", ["Unseal it", "Leave it shut"]),
        )
    )
    ctx = handlers.HandlerContext(client, output_format="text")
    handlers.handle_tool(ctx, "wait", {"timeout": 2})

    # Advance past the choice first
    shim.timeline_serial = 2
    shim.replay_jsonl(
        _jsonl(
            {"type": "choice_resolved", "request_id": "m-ledger", "index": 1, "label": "Unseal it"},
            {"type": "narration", "text": "Wax scatters across the desk."},
        )
    )
    handlers.handle_tool(ctx, "wait", {"timeout": 1})

    # Hook rewind command -> emit nonce-tagged rollback + held landing frame
    def _rewind_reactor(_method: str, path: str) -> None:
        if not path.endswith("/command"):
            return
        cmd = shim.pop_command()
        if cmd is None or cmd.get("name") != "rewind":
            return
        r_nonce = cmd["nonce"]
        shim.timeline_serial = 3
        shim.replay_jsonl(
            _jsonl(
                {
                    "type": "command_result",
                    "command": "rewind",
                    "nonce": r_nonce,
                    "success": True,
                    "to": (cmd.get("args") or {}).get("to"),
                    "execution_pending": False,
                },
                {
                    "type": "game_resumed",
                    "reason": "rollback",
                    "rewind_nonce": r_nonce,
                    "timeline_serial": 3,
                },
                {"type": "dialogue", "character": "Archivist", "text": "Will you unseal the red ledger?"},
                *_choice_rows(
                    "m-ledger-restored",
                    ["Unseal it", "Leave it shut"],
                    extra_gs={
                        "timeline_serial": 3,
                        "playback_status": {
                            "rewind_nonce": r_nonce,
                            "pause_reason": "held_for_advance",
                            "line_awaits_click": True,
                        },
                    },
                ),
            )
        )

    bus.post_command_hooks.append(_rewind_reactor)

    rew = handlers.handle_tool(ctx, "rewind", {"to": "choice"})
    r_nonce = rew["command_nonce"]
    rew_text = mcp._mcp_result_text("rewind", {"to": "choice", "format": "text"}, rew, "text")
    assert "Rewound to the last choice you made." in rew_text
    assert "Will you unseal the red ledger?" in rew_text

    # Emit brand-new unread story AFTER the rewind landing
    shim.replay_jsonl(
        _jsonl(
            {"type": "narration", "text": "Unread post-rewind whisper in the stacks."},
        )
    )
    cursor_before_lookup = client.cursor

    # Lookup by command_nonce reads stored landing record without advancing story cursor
    lookup = handlers.handle_tool(ctx, "rewind", {"command_nonce": r_nonce})
    lookup_text = mcp._mcp_result_text("rewind", {"command_nonce": r_nonce, "format": "text"}, lookup, "text")
    assert "Rewound." in lookup_text
    assert "Unread post-rewind whisper in the stacks." not in lookup_text
    assert client.cursor == cursor_before_lookup

    # Subsequent wait() still delivers the unread story line intact
    after_wait = handlers.handle_tool(ctx, "wait", {"timeout": 1})
    after_text = mcp._mcp_result_text("wait", {"format": "text"}, after_wait, "text")
    assert "Unread post-rewind whisper in the stacks." in after_text


# ---------------------------------------------------------------------------
# Contract XK-4: Passive Overlays, Delta Deduplication & Visual Frame Delivery
# ---------------------------------------------------------------------------


def test_xk4_passive_overlays_and_visual_frame_delivery(replay_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VNFLIGHT_SEE_VISUALS", "1")
    bus, _, _ = replay_env
    client, shim, gs = bus.provision_game("visual_overlay_demo")
    code_cfg, _ = client._post("/visual-history", {"status_only": True})
    assert code_cfg == 200

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {
                "type": "screen_content",
                "screens": ["ticker_hud"],
                "texts": [],
                "buttons": [],
                "overlay_screens": ["ticker_hud"],
                "overlay_texts": ["Radio: Static crackles on channel 4."],
                "overlay_texts_by_screen": {"ticker_hud": ["Radio: Static crackles on channel 4."]},
                "overlay_generations": {"ticker_hud": "gen-1"},
                "main_menu": False,
            },
            {
                "type": "screen_content",
                "screens": ["ticker_hud"],
                "texts": [],
                "buttons": [],
                "overlay_screens": ["ticker_hud"],
                "overlay_texts": [
                    "Radio: Static crackles on channel 4.",
                    "Radio: Patrol inbound from sector 9.",
                ],
                "overlay_texts_by_screen": {
                    "ticker_hud": [
                        "Radio: Static crackles on channel 4.",
                        "Radio: Patrol inbound from sector 9.",
                    ]
                },
                "overlay_generations": {"ticker_hud": "gen-1"},
                "main_menu": False,
            },
            {
                "_lane": "screenshot",
                "type": "screenshot",
                "image": PNG_1X1,
                "capture_id": "cap-sector-9",
                "visual": {
                    "sequence": 1,
                    "captured_at": 1.0,
                    "timeline_serial": 1,
                    "say_serial": 2,
                    "triggers": ["scene_change"],
                    "before_story": True,
                },
            },
            {"type": "narration", "text": "Searchlights sweep across the courtyard."},
            *_choice_rows("m-courtyard", ["Hide behind crates", "Sprint for the gate"]),
        )
    )

    ctx = handlers.HandlerContext(client, output_format="text")
    res = handlers.handle_tool(ctx, "wait", {"timeout": 2})
    shown = mcp._mcp_result_text("wait", {"format": "text"}, res, "text")

    # First line was never duplicated when the cumulative panel grew to two lines
    assert shown.count("Radio: Static crackles on channel 4.") == 1
    assert shown.count("Radio: Patrol inbound from sector 9.") == 1
    assert "Searchlights sweep across the courtyard." in shown

    # Visual history & raw PNG route serve the anchored frame through BridgeHandler
    code, vh_reply = client._post("/visual-history", {"limit": 4, "images": True})
    assert code == 200, vh_reply
    assert vh_reply["visual_frames"] and vh_reply["visual_frames"][-1]["image"] == PNG_1X1

    code_png, png_bytes = bus.dispatch(
        "GET",
        f"/{client.credential.binding.slot_id}/screenshot?capture_id=cap-sector-9",
        headers={**client._credential_headers(), "Accept": "image/png"},
    )
    assert code_png == 200
    assert isinstance(png_bytes, (bytes, bytearray)) and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert gs.latest_screenshot_capture_id == "cap-sector-9"


# ---------------------------------------------------------------------------
# Contract XK-5: Named Save/Load Alias Resolution, Timeline Supersession & Input Submission
# ---------------------------------------------------------------------------


def test_xk5_named_save_load_supersession_and_input_submission(replay_env) -> None:
    bus, _, _ = replay_env
    client, shim, gs = bus.provision_game("save_load_input_demo")
    saved_slots: dict[str, dict[str, Any]] = {}

    def _reactor(_method: str, path: str) -> None:
        if path.endswith("/command"):
            while True:
                cmd = shim.pop_command()
                if cmd is None:
                    break
                name, nonce, args = cmd.get("name"), cmd["nonce"], cmd.get("args") or {}
                if name == "save":
                    slot = args.get("slot", "quick-1")
                    saved_slots[slot] = {"display_name": args.get("name"), "stats": {"sanity": 9}}
                    shim.replay_jsonl(_jsonl({"type": "command_result", "command": "save", "nonce": nonce, "success": True, "slot": slot, "execution_pending": False}))
                elif name == "load":
                    slot = args.get("slot", "")
                    assert slot in saved_slots, f"Expected derived named slot in {saved_slots}, got {slot!r}"
                    shim.timeline_serial += 1
                    restore_id = "restore-vault-1"
                    shim.replay_jsonl(
                        _jsonl(
                            {"type": "command_result", "command": "load", "nonce": nonce, "success": True, "slot": slot, "restore_id": restore_id, "presentation_ready": False},
                            {"type": "game_resumed", "reason": "load", "restore_id": restore_id, "command_nonce": nonce, "timeline_serial": shim.timeline_serial},
                            {
                                "type": "load_ready", "restore_id": restore_id, "command_nonce": nonce,
                                "screen_content": {"screens": ["choice"], "texts": ["Vault Door Checkpoint"], "main_menu": False, "buttons": []},
                                "game_state": {"stats": {"sanity": 9}},
                                "pending_request": {"type": "choice_request", "id": "m-vault-restored", "choices": ["Enter the passphrase", "Retreat to surface"]},
                            },
                        )
                    )
                else:
                    shim.replay_jsonl(_jsonl({"type": "command_result", "command": str(name), "nonce": nonce, "success": True, "execution_pending": False}))
        elif path.endswith("/act"):
            act = shim.pop_action("inp-passphrase")
            if act is not None:
                shim.replay_jsonl(
                    _jsonl(
                        {"type": "input_resolved", "request_id": "inp-passphrase", "input_nonce": act["input_nonce"], "success": True, "value": act["text"].upper(), "resolved_by": "external"},
                        {"type": "narration", "text": f"The lock clicks open for '{act['text'].upper()}'."},
                        *_choice_rows("m-inside-vault", ["Take the astrolabe", "Read the mural"]),
                    )
                )

    bus.post_command_hooks.append(_reactor)
    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "You stand before the bronze vault."},
            *_choice_rows("m-vault", ["Enter the passphrase", "Retreat to surface"], stats={"sanity": 9}),
        )
    )

    ctx = handlers.HandlerContext(client, output_format="text")
    handlers.handle_tool(ctx, "wait", {"timeout": 2})
    save_res = handlers.handle_tool(ctx, "save", {"name": "Before Vault"})
    assert save_res.get("success") is True and len(saved_slots) == 1

    shim.replay_jsonl(
        _jsonl(
            {"type": "choice_resolved", "request_id": "m-vault", "index": 1, "label": "Enter the passphrase"},
            {"_route": "request", "type": "input_request", "id": "inp-passphrase", "prompt": "Speak passphrase:"},
            {"type": "screen_content", "screens": ["input"], "texts": ["Speak passphrase:"], "buttons": [], "main_menu": False},
            {"type": "game_state", "interactions": []},
        )
    )
    handlers.handle_tool(ctx, "wait", {"timeout": 2})
    inp_res = handlers.handle_tool(ctx, "input_text", {"text": "solstice"})
    assert inp_res['confirmed'] is True
    assert 'SOLSTICE' in mcp._mcp_result_text('input_text', {'text': 'solstice', 'format': 'text'}, inp_res, 'text')

    shim.replay_jsonl(_jsonl({"type": "narration", "text": "A trap collapses the corridor!"}))
    load_res = handlers.handle_tool(ctx, "load", {"name": "Before Vault"})
    load_text = mcp._mcp_result_text("load", {"name": "Before Vault", "format": "text"}, load_res, "text")
    assert "A trap collapses the corridor!" not in load_text and "Enter the passphrase" in load_text
    assert gs.get_state()["game_state"]["stats"] == {"sanity": 9}


# ---------------------------------------------------------------------------
# Contract XK-6: CLI Session Persistence, Late Receipt Watch Restart & Slot Archive Recovery
# ---------------------------------------------------------------------------


def test_xk6_cli_session_persistence_and_late_receipt_watch_restart(
    replay_env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus, clock, tmp_path = replay_env
    client, shim, _ = bus.provision_game("cli_persist_demo")
    cli_dir = tmp_path / "cli_state"

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "Harbor bells toll twice."},
            *_choice_rows("m-harbor", ["Board the brigantine", "Inspect the manifest"]),
        )
    )

    state_store_1 = ClientState(str(cli_dir))
    ctx_1 = handlers.HandlerContext(client, output_format="text")
    assert handlers.handle_tool(ctx_1, "state", {}).get("unread_story") is True
    s_res = handlers.handle_tool(ctx_1, "wait", {"timeout": 2})
    assert 'Harbor bells toll twice.' in handlers.render_tool_result_text(s_res)
    assert 'Board the brigantine' in handlers.render_tool_result_text(s_res)

    timed_out_save = client.command("save", slot="owned-harbor", _deadline=clock.monotonic() + 0.25)
    save_nonce = timed_out_save["command_nonce"]
    assert timed_out_save["mutation_may_have_applied"] is True
    popped_save = shim.pop_command()
    assert popped_save is not None and popped_save["nonce"] == save_nonce

    cli._save_session(client, Namespace(), state_store_1)
    state_key = cli._cli_state_key(client)
    state_store_2 = ClientState(str(cli_dir))
    saved_doc = state_store_2.data[state_key]
    assert saved_doc["command_receipt_watches"] == {save_nonce: "save"}

    restored_client = bus.make_client(client.credential)
    restored_client.cursor = saved_doc["cursor"]
    restored_client.instance_id = saved_doc["instance_id"]
    restored_client._instance_reset_generation = saved_doc["instance_reset_generation"]
    restored_client._command_receipt_watches = dict(saved_doc["command_receipt_watches"])
    cli.set_binding(restored_client, state_store_2.get_last_request_id(state_key), choices=saved_doc.get("last_choices"), snapshot=saved_doc.get("actionable_snapshot"))
    cli._restore_cli_shown_decision(restored_client, saved_doc, verified=True)

    shim.replay_jsonl(_jsonl({"type": "command_result", "command": "save", "nonce": save_nonce, "success": True, "slot": "owned-harbor", "execution_pending": False}))
    rendered_wait = fmt_mod.format_wait_text(fmt_mod.build_wait_data(restored_client.wait(timeout=0).events), "text")
    assert save_nonce in handlers.render_tool_result_text(rendered_wait) and not restored_client._command_receipt_watches

    monkeypatch.setattr(cli, "_make_session", lambda *_a: restored_client)
    monkeypatch.setattr(cli, "_save_session", lambda *_a: None)
    assert cli.cmd_choices(Namespace(json=True, quiet=False), state_store_2) == 0
    assert [c["label"] for c in json.loads(capsys.readouterr().out)["controls"]] == ["Board the brigantine", "Inspect the manifest"]
    assert cli.cmd_history(Namespace(json=True, quiet=False, verbose=False, last=2, first=None, all=False), state_store_2) == 0
    assert [e.get("text") for e in json.loads(capsys.readouterr().out)["events"] if e.get("type") == "narration"] == ["Harbor bells toll twice."]


def test_xk6b_restored_continuation_act_process_exit_and_archive_recovery(replay_env) -> None:
    bus, _, tmp_path = replay_env
    client, shim, _ = bus.provision_game("cli_archive_demo")
    cli_dir = tmp_path / "cli_arch_state"

    shim.replay_jsonl(
        _jsonl(
            {"type": "game_started"},
            {"type": "context", "context": "in_game"},
            {"type": "narration", "text": "Harbor bells toll twice."},
            *_choice_rows("m-harbor", ["Board the brigantine", "Inspect the manifest"]),
        )
    )
    handlers.handle_tool(handlers.HandlerContext(client, output_format="text"), "wait", {"timeout": 2})
    store_1 = ClientState(str(cli_dir))
    cli._save_session(client, Namespace(), store_1)
    state_key = cli._cli_state_key(client)
    store_2 = ClientState(str(cli_dir))
    saved_doc = store_2.data[state_key]

    restored_client = bus.make_client(client.credential)
    restored_client.cursor = saved_doc["cursor"]
    restored_client.instance_id = saved_doc["instance_id"]
    restored_client._instance_reset_generation = saved_doc["instance_reset_generation"]
    cli.set_binding(restored_client, store_2.get_last_request_id(state_key), choices=saved_doc.get("last_choices"), snapshot=saved_doc.get("actionable_snapshot"))
    cli._restore_cli_shown_decision(restored_client, saved_doc, verified=True)

    def _act_and_quit(_method: str, path: str) -> None:
        if not path.endswith("/command"):
            return
        cmd = shim.pop_command()
        if cmd is None or cmd.get("name") != "act":
            return
        shim.replay_jsonl(
            _jsonl(
                {"type": "command_result", "command": "act", "nonce": cmd["nonce"], "success": True, "resolved_as": "choice", "interaction_type": "choice", "label": "Inspect the manifest", "index": 2, "request_id": "m-harbor", "execution_pending": False},
                {"type": "choice_resolved", "request_id": "m-harbor", "index": 2, "label": "Inspect the manifest"},
                {"type": "narration", "text": "Cargo: three crates of astronomical lenses."},
                {"type": "ending", "basis": "adapter", "label": "Harbor Ledger Complete"},
            )
        )

    bus.post_command_hooks.append(_act_and_quit)
    act_2 = handlers.handle_tool(handlers.HandlerContext(restored_client, output_format="text"), "act", {"target": "2", "timeout": 2})
    act_2_nonce = act_2["action_nonce"]
    act_2_text = handlers.render_tool_result_text(act_2)
    assert "Selected 2: Inspect the manifest" in act_2_text and "Cargo: three crates of astronomical lenses." in act_2_text
    assert "[Ending reached: Harbor Ledger Complete.]" in act_2_text

    slot_id = client.credential.binding.slot_id
    assert shim.post_event({"type": "process_exiting", "reason": "quit"})[0] == 200 and bus.manager.get(slot_id) is None
    live_archive = bus.manager.get_transaction_archive(slot_id)
    assert live_archive is not None
    live_texts = [row.get("text") for row in live_archive.get_transcript() if row.get("type") == "narration"]
    assert "Harbor bells toll twice." in live_texts and "Cargo: three crates of astronomical lenses." in live_texts

    restarted_mgr = SlotManager(storage_dir=str(bus.storage_dir), require_token=True, load_archives=True)
    restarted_mgr.activate_credentials(bus.bridge_launch_id)
    try:
        archived_gs = restarted_mgr.get_transaction_archive(slot_id)
        assert archived_gs is not None
        archived_tx = archived_gs.get_action_transaction(act_2_nonce)
        assert archived_tx is not None and archived_tx["transaction_state"] == "settled" and archived_tx["label"] == "Inspect the manifest"
    finally:
        for ags in restarted_mgr.transaction_archives.values():
            ags._durability.close()


import contextlib
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from vnflight import cli
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import ENDING_ROW_TYPE, format_events
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import ClientState
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def _crp_row(seq, text, kind="narration"):
    return dict(type=kind, _seq=seq, text=text)


def _crp_frame(identity, generation, rows, **extra):
    return 200, dict(instance_id=identity, reset_generation=generation, status="connected",
                     transcript=rows, event_counter=max([r["_seq"] for r in rows] or [0]), **extra)


class _crp_Cli:
    """A real client and session file; scripted /state answers (the last repeats)."""

    def __init__(self, tmp_path, held, frames):
        self.args = SimpleNamespace(json=True, quiet=False, all=True, wait_timeout=0)
        self.client = BridgeClient()
        self.state = ClientState(str(tmp_path), disabled=True)
        self.key = cli._cli_state_key(self.client)
        self.state.set_cursor(self.key, 12)
        self.state.set_deferred_events(self.key, held)
        self.state.set_continuation_metadata(self.key, dict(instance_id="old-run", instance_reset_generation=1))
        self.frames = list(frames)

    def get(self, path, params=None, **kwargs):
        assert path == "/state", path
        code, response = self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]
        if code != 200:
            return code, response
        since = int((params or {}).get("since", 0))
        return code, dict(response, transcript=[r for r in response["transcript"] if r["_seq"] > since])

    @contextlib.contextmanager
    def bound(self):
        with patch.object(cli, "_select_cli_session", return_value=self.client), \
                patch.object(self.client, "_get", self.get):
            yield

    def poll_all(self):
        out = io.StringIO()
        with self.bound(), contextlib.redirect_stdout(out):
            rc = cli.cmd_poll(self.args, self.state)
        return rc, json.loads(out.getvalue())

    def next_read(self):
        with patch.object(self.client, "_get", self.get):
            return [r["text"] for r in self.client.poll()]


def test_xk_crp_game_change_during_full_read_does_not_carry_old_held_story(tmp_path):
    old = _crp_frame("old-run", 1, [_crp_row(12, "OLD deferred story")])
    new = _crp_frame("new-run", 1, [_crp_row(1, "NEW opening story")])
    f = _crp_Cli(tmp_path, [_crp_row(12, "OLD deferred story")], [old, new])
    rc, shown = f.poll_all()
    assert rc == 0 and [r["text"] for r in shown["events"]] == ["NEW opening story"]
    # The new game's stream starts with its own opening; the old game's held
    # row is dropped exactly as a connected client drops it on a new game.
    assert f.next_read() == ["NEW opening story"]
    assert f.state.data[f.key]["instance_id"] == "new-run"


def test_xk_crp_game_replaced_between_full_read_and_poll_shows_the_new_game(tmp_path):
    old = _crp_frame("old-run", 1, [_crp_row(12, "old game")])
    new = _crp_frame("new-run", 1, [_crp_row(1, "new opening")])
    # Binding probe and full read see the old game; the poll sees its replacement.
    f = _crp_Cli(tmp_path, [], [old, old, new])
    rc, shown = f.poll_all()
    texts = [r["text"] for r in shown["events"]]
    assert rc == 0 and "old game" not in texts
    assert "game restarted" in texts[0] and texts[1:] == ["new opening"]
    # JSON readers can tell the notice from story; text output still shows it.
    assert shown["events"][0]["type"] == "game_restarted"
    assert shown["events"][1]["type"] == "narration"
    assert "game restarted" in format_events(shown["events"], colour=False)
    assert f.client.instance_id == "new-run" and f.state.get_cursor(f.key) == 1
    assert f.next_read() == ["new opening"]


def test_xk_crp_full_read_and_poll_of_one_game_merge(tmp_path):
    old = _crp_frame("old-run", 1, [_crp_row(12, "old game")])
    later = _crp_frame("old-run", 1, [_crp_row(12, "old game"), _crp_row(13, "new line")])
    f = _crp_Cli(tmp_path, [], [old, old, later])
    rc, shown = f.poll_all()
    assert (rc, [r["text"] for r in shown["events"]]) == (0, ["old game", "new line"])
    assert f.state.get_cursor(f.key) == 13


def test_xk_crp_failed_full_read_keeps_the_read_position(tmp_path):
    old = _crp_frame("old-run", 1, [_crp_row(11, "already read"), _crp_row(12, "also already read")])
    f = _crp_Cli(tmp_path, [], [old, (503, {"error": "temporarily unavailable"}), old])
    rc, shown = f.poll_all()
    assert rc == 1 and shown["http_status"] == 503
    assert f.state.get_cursor(f.key) == 12
    assert f.next_read() == []


def test_xk_crp_external_load_keeps_an_unread_ending_for_the_cli_as_for_a_connected_client(tmp_path):
    ending = _crp_row(12, "unread ending", ENDING_ROW_TYPE)
    loaded = _crp_frame("old-run", 2, [ending, _crp_row(13, "abandoned"), _crp_row(21, "restored")],
                    timeline_boundary=dict(instance_id="old-run", reset_generation=2, boundary_seq=20))
    f = _crp_Cli(tmp_path, [ending], [loaded])
    with f.bound():
        cli._make_session(f.args, f.state)
        cli_first = [r["text"] for r in f.client.poll()]

    connected = BridgeClient()
    connected.instance_id, connected._instance_reset_generation = "old-run", 1
    connected.cursor, connected._prefetched_events = 12, [ending]
    with patch.object(connected, "_get", return_value=loaded):
        connected.state()
        reference = [r["text"] for r in connected.poll()]
    assert cli_first == reference == ["unread ending"]


def _crp_back_receipt_state(tmp_path, later_label):
    state = GameState(storage_dir=str(tmp_path))

    def frame(label):
        control = dict(type="button", label=label, id=label, index=1, screen="map")
        return dict(screen_content=dict(screens=["map"], texts=[label], buttons=[dict(control)]),
                    game_state=dict(interactions=[control], screen_buttons=[control]))

    assert state.submit_command(dict(name="back", nonce="earlier"))[0]
    cmd = state.consume_command()
    state.push_event(dict(type="command_result", command="back", nonce=cmd["nonce"],
                          success=True, presentation_ready=True, context=dict(context="in_game"),
                          reset_generation=cmd["reset_generation"], instance_id=cmd["instance_id"],
                          pending_request=None, **frame("Enter tavern")))
    if later_label:
        for kind, data in frame(later_label).items():
            state.push_event(dict(type=kind, **data))
    client = BridgeClient()

    def get(path, params=None, timeout=3):
        if path == "/status":
            return 200, {"shim_protocol_version": SHIM_PROTOCOL_VERSION}
        if path == "/transcript":
            return 200, {"transcript": state.get_transcript()}
        return 200, state.get_state(int((params or {}).get("since", 0)))

    def post(path, body, timeout=3):
        ok, message, data = state.observe_command_result(body)
        assert ok, message
        return 200, data

    client._get, client._post = get, post
    return state, client


def test_xk_crp_recovered_back_does_not_present_controls_of_an_earlier_request_free_screen(tmp_path):
    state, client = _crp_back_receipt_state(tmp_path, "Leave port")
    try:
        result = handle_tool(HandlerContext(client, output_format="text"), "back", {"command_nonce": "earlier"})
        assert result.get("success") is True
        assert not result.get("presentation_ready")
        assert "Enter tavern" not in json.dumps(result.get("screen_content") or {})
    finally:
        state._close_log()


def test_xk_crp_recovered_back_still_presents_its_frame_while_it_is_live(tmp_path):
    state, client = _crp_back_receipt_state(tmp_path, None)
    try:
        result = handle_tool(HandlerContext(client, output_format="text"), "back", {"command_nonce": "earlier"})
        assert result.get("presentation_ready") is True
        assert result["screen_content"]["texts"] == ["Enter tavern"]
    finally:
        state._close_log()


def test_xk_crp_full_read_with_wait_shows_the_first_row_that_arrives_after_an_empty_history(tmp_path):
    empty = _crp_frame("old-run", 1, [])
    later = _crp_frame("old-run", 1, [_crp_row(1, "arrived during poll")])
    f = _crp_Cli(tmp_path, [], [empty, empty, later])
    f.state.set_cursor(f.key, 0)
    f.args.wait_timeout = 1
    with patch.object(cli, "_bridge_is_up", return_value=True):
        rc, shown = f.poll_all()
    assert rc == 0 and [e["text"] for e in shown["events"]] == ["arrived during poll"]


def test_xk_crp_full_read_shows_rows_that_arrived_after_its_history_once(tmp_path):
    history = _crp_frame("old-run", 1, [_crp_row(11, "read before"), _crp_row(12, "read before too")])
    later = _crp_frame("old-run", 1, [_crp_row(11, "read before"), _crp_row(12, "read before too"), _crp_row(13, "new row")])
    f = _crp_Cli(tmp_path, [], [history, history, later])
    rc, shown = f.poll_all()
    assert rc == 0
    assert [e["text"] for e in shown["events"]] == ["read before", "read before too", "new row"]
    assert f.state.get_cursor(f.key) == 13


def test_xk_crp_archive_recovery_continues_the_read_position_without_a_false_gap(tmp_path):
    client = BridgeClient()
    key = cli._cli_state_key(client)
    state = ClientState(str(tmp_path))
    state.set_cursor(key, 12)
    state.set_continuation_metadata(key, {"instance_id": "live", "instance_reset_generation": 0})
    state.save()
    closure = {"type": "reservation_ended", "_seq": 13, "process": "gone"}
    archive = dict(instance_id="recovered", reset_generation=0, status="ended",
                   reservation_ended=True, transcript_floor=13, event_counter=13,
                   transcript_floor_reason="archive_recovery", transcript=[closure])
    client._get = lambda path, **kwargs: (200, archive)
    connected = BridgeClient()
    connected._get = client._get
    connected.instance_id, connected._instance_reset_generation, connected.cursor = "live", 0, 12
    connected.state()
    args = SimpleNamespace(json=True, all=False, wait_timeout=0)
    out = io.StringIO()
    with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_poll(args, ClientState(str(tmp_path))) == 0
    assert json.loads(out.getvalue())["events"] == connected.poll() == [closure]


def test_xk_crp_history_last_follows_story_order_after_a_late_delivery(tmp_path):
    from vnflight.handlers import handle_transcript

    def narration(seq, arrival, text, **extra):
        return dict(type="narration", text=text, _source_id="shim", _source_seq=seq, _seq=arrival, **extra)
    # The bridge accepted line 51 before a recovered backlog of earlier lines.
    rows = [narration(51, 1, "Final line.")] + [
        narration(i, i + 1, "Earlier line %d." % i, late_delivery="connection") for i in range(1, 51)]
    client = BridgeClient()

    def get(path, params=None, **kwargs):
        if path == "/state":
            return 200, dict(instance_id="live", reset_generation=0, status="connected")
        last = int(params["last"])
        return 200, {"transcript": rows[-last:] if last else rows}
    client._get = get
    args = SimpleNamespace(json=True, all=False, first=None, last=1)
    out = io.StringIO()
    with patch.object(cli, "_select_cli_session", return_value=client), contextlib.redirect_stdout(out):
        assert cli.cmd_history(args, ClientState(str(tmp_path))) == 0
    assert json.loads(out.getvalue())["events"][0]["text"] == "Final line."
    assert handle_transcript(HandlerContext(client), {"last": 1})["text"].strip() == "Final line."


from types import SimpleNamespace as NS

import pytest

from vnflight import cli, handlers, visual_history
from vnflight.adapter_provenance import source_note
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.drag_history import DragHistory
from vnflight.durability import DurabilityTicket, Busy
from vnflight.render_text import render_speaker
from vnflight.tool_text import _fraction
from vnflight.visual_settings import byte_limit


def test_xk_rce_replayed_automatic_menu_does_not_disarm_story_idle(monkeypatch):
    from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

    clock = [0.]
    install_clock(monkeypatch, NS(monotonic=lambda: clock[0]), HANDLER_CLOCK_MODULES)
    reader = handlers._WaitStoryHandback(None, seconds=237, armed=True, since=0, idle_seconds=20)
    clock[0] = 1
    reader([dict(type="choice_request", id="only"), dict(type="choice_resolved", request_id="only"),
            dict(type="narration", text="New passage.")])
    clock[0] = 22
    assert reader([]) and reader.fired


@pytest.mark.parametrize("source", [0, 50])
def test_xk_rce_command_receipt_ownership_survives_restart(source):
    def read(client, position=source):
        def get(path, **kw):
            assert path == "/transaction"
            event = dict(type="command_result", command="act", action_id=2, nonce="n",
                         success=True, navigation_entered=True)
            if position is not None:
                event["_source_seq"] = position
            return 200, dict(transaction=dict(action_id=2, action_nonce="n", transaction_state="settled",
                                               reset_generation=1, delivery_end=51, events=[event]))
        client._get = get
        return client._wait_action_transaction("n", timeout=1, on_events=bool).events
    stored = {}
    state = NS(set_delivered_action_events=stored.__setitem__, get_delivered_action_events=stored.__getitem__)
    first = BridgeClient()
    assert read(first)
    cli._persist_delivered_ledger(first, state, "slot")
    resumed = BridgeClient()
    cli._restore_delivered_ledger(resumed, state, "slot")
    assert not read(resumed)
    # A later correction is distinct even when the first source index was zero.
    assert read(resumed, source + 1)
    assert not read(resumed, source + 1)
    # Without a position, a receipt cannot claim another correction.
    assert read(resumed, None)
    assert read(resumed, None)
    assert (2, 0) not in resumed._delivered_action_events


@pytest.mark.parametrize("lost", [True, False])
def test_xk_rce_presend_checkpoint_retracted_only_if_definitely_not_sent(tmp_path, lost):
    c = BridgeClient()
    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, "probe")
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="game_state", interactions=[dict(id="go", type="other",
        source="button", index=1, screen="hub", display_label="Go", label="Go")]))
    game.push_event(dict(type="screen_content", screens=["hub"], buttons=[dict(label="Go", screen="hub")]))
    saved, requests = [], []
    c._continuation_writer = lambda: saved.append(list(c._uncertain_act_commands))

    def get(path, params=None, **kw):
        assert path == "/state"
        return 200, game.get_state(since=int((params or {}).get("since", 0)))

    def post(path, body, **kw):
        requests.append(body["nonce"])
        if lost and len(requests) == 1:
            assert game.submit_command_with_ack(body)[0]
            return 0, {}
        return 0, dict(request_not_sent=True, reason="request_timeout")

    c._get, c._post = get, post
    try:
        c.poll()
        c.act("Go")
        assert requests and saved[0] == requests[:1]
        assert saved[-1] == (requests[:1] if lost else [])
        if lost:
            assert game.consume_command()["nonce"] == requests[0]
    finally:
        game._durability.close()


def test_xk_rce_start_receipt_in_last_lookup_survives_its_own_reset(monkeypatch):
    from vnflight import client
    c = BridgeClient()
    c._observe_instance(dict(instance_id="same", reset_generation=0))
    clock = [0.]
    monkeypatch.setattr(client, "time", NS(monotonic=lambda: clock[0], sleep=lambda t: clock.__setitem__(0, clock[0]+t)))
    def poll(**kw):
        clock[0] += 3
        return []
    receipt = dict(type="command_result", command="start", nonce="fresh", success=True)
    c.poll = poll
    c._get = lambda *a, **k: (200, dict(instance_id="same", reset_generation=1, transcript=[receipt]))
    assert c._wait_command_result("start", timeout=6, match=lambda row: row.get("nonce") == "fresh") == receipt
    assert c._instance_reset_generation == 1


def test_xk_rce_restored_frames_fence_older_samples():
    gs = GameState()
    def event(kind, seq, **data):
        gs.push_event(dict(type=kind, _source_id="shim", _source_seq=seq, **data))
    event("game_resumed", 5, reason="load", restore_id="r")
    event("load_ready", 6, restore_id="r", pending_request=None,
          screen_content=dict(texts=["New"]), game_state=dict(interactions=[]))
    event("context", 1, context="main_menu")
    event("screen_content", 2, texts=["Old"])
    event("game_state", 3, interactions=[dict(id="old", type="choice", index=1)])
    assert gs.current_context["context"] == "in_game"
    assert gs.current_screen["texts"] == ["New"]
    assert not gs.current_game_state["interactions"]


def test_xk_rce_read_only_drag_receipts_and_predecessor(tmp_path):
    import sqlite3
    path = tmp_path / "drag #1.sqlite"
    history = DragHistory(path)
    assert history.get("x") is None and not path.exists()
    history.claim("x", dict(args={"id": 1}))
    assert history.get("x")["args"] == {"id": 1}
    with history._database() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("CREATE TABLE probe (x TEXT)")
    ticket = DurabilityTicket()
    ticket.done.set()
    ticket.predecessor = DurabilityTicket()
    with pytest.raises(Busy):
        ticket.wait(0)
    ticket.predecessor.done.set()
    ticket.wait(0)


def test_xk_rce_marker_boundaries_and_extreme_settings(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")
    assert render_speaker("Username") == "Username"
    assert render_speaker("user").startswith("| ")
    assert _fraction("150%") == 1 and _fraction("0.5%") == .005
    assert _fraction(10**600) == 1
    monkeypatch.setenv("LIMIT", "9" * 800)
    with pytest.raises(ValueError):
        byte_limit("LIMIT", 16)
    with pytest.raises(ValueError):
        source_note("https://:@example.org/mod", "a" * 64)


def test_xk_rce_deferred_image_does_not_leave_its_generated_label():
    frames = [dict(seq=i, capture_sequence=i, image={"data": "image"}) for i in [1, 2]]
    pieces = visual_history.visual_content_items(dict(visual_frames=frames), debug=True)
    parts = []
    for kind, value in pieces:
        if kind == "text":
            parts.append(NS(type=kind, text=value, meta={"vnflight/motion-caption": getattr(value, "sequence", None)}))
        else:
            parts.append(NS(type=kind, data="image", mimeType="image/png",
                            meta={"vnflight/visual-sequence": 1 + sum(p.type == "image" for p in parts)}))
    result = visual_history._bound_image_reply(parts, 1)
    text = " ".join(p.text for p in result if p.type == "text")
    assert "Captured frame 1" in text and "Captured frame 2" not in text


def test_xk_rce_unpositioned_receipt_does_not_extend_one_drain_on_every_poll(monkeypatch):
    from vnflight import client

    clock = [0.]
    monkeypatch.setattr(client, "time", NS(monotonic=lambda: clock[0],
                                           sleep=lambda t: clock.__setitem__(0, clock[0] + t)))
    reader = BridgeClient()
    receipt = dict(type="command_result", command="act", action_id=2, nonce="n", success=True)

    def get(path, **kw):
        if "ack" in kw["params"]:
            return 200, {}
        rows = [receipt]
        if clock[0] >= .2:
            rows.append(dict(receipt, success=False))
        return 200, dict(transaction=dict(action_id=2, action_nonce="n", transaction_state="settled",
                                           delivery_cursor=0, delivery_end=len(rows), events=rows))

    reader._get = get
    result = reader._wait_action_transaction("n", timeout=3, min_wait=.5)
    assert [row["success"] for row in result.events] == [True, False]
    assert clock[0] < 3
    assert not reader._delivered_action_events
