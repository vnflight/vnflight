"""Shared zero-socket in-memory SlotManager + BridgeHandler + BridgeClient helper for kernel specs."""
from __future__ import annotations
from format_helpers import patch_text_interface

import email.message
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import threading
from types import SimpleNamespace as NS
from typing import Any
from urllib.parse import urlsplit

from vnflight.bridge import BridgeHandler, SlotManager
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def _inmem_bridge_client(tmp_path: Path, game_id: str = "owned-inmem", *, claim: bool = True):
    """Provision an in-memory SlotManager + BridgeHandler + BridgeClient with zero sockets."""
    mgr = SlotManager(storage_dir=str(tmp_path / f"inmem_{game_id}_{secrets.token_hex(3)}"), require_token=True, load_archives=False)
    mgr.connection_owned_by = staticmethod(lambda *_a, **_k: True)
    bridge_id = secrets.token_hex(12)
    mgr.activate_credentials(bridge_id)
    base_url = "http://127.0.0.1:59502"
    server_stub = NS(
        slots=mgr,
        bridge_launch_id=bridge_id,
        keep_alive=True,
        verbose=False,
        allowed_hosts=set(),
        log=lambda *_a, **_k: None,
        admit_authorized_request=lambda _r, _a: True,
        header_complete=lambda _r: None,
        _diagnostics=NS(status=lambda: {"pending": 0, "dropped": 0}),
        _closed=NS(is_set=lambda: False),
        _shutdown_deadline=None,
        _lifecycle_lock=threading.Lock(),
    )

    def dispatch(method: str, url_or_path: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        parsed = urlsplit(url_or_path)
        path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        msg = email.message.Message()
        msg["Host"] = "127.0.0.1:59502"
        if method.upper() == "POST":
            msg["Content-Type"] = "application/json"
            msg["Content-Length"] = str(len(raw))
        for k, v in (headers or {}).items():
            if k in msg:
                del msg[k]
            msg[k] = str(v)
        h = BridgeHandler.__new__(BridgeHandler)
        h.server = server_stub
        h.client_address = ("127.0.0.1", 50002)
        h.request = object()
        h.connection = NS(
            gettimeout=lambda: None,
            settimeout=lambda _t: None,
            shutdown=lambda _how: None,
            getsockname=lambda: ("127.0.0.1", 59502),
        )
        h.requestline = f"{method.upper()} {path_q} HTTP/1.1"
        h.request_version = "HTTP/1.1"
        h.command = method.upper()
        h.path = path_q
        h.headers = msg
        h.rfile = io.BytesIO(raw)
        h.wfile = io.BytesIO()
        h.close_connection = False
        h._headers_buffer = []
        if method.upper() == "GET":
            h.do_GET()
        else:
            h.do_POST()
        head, _, out_body = h.wfile.getvalue().partition(b"\r\n\r\n")
        code = int(head.splitlines()[0].decode("latin-1").split()[1])
        return code, (json.loads(out_body.decode("utf-8")) if out_body else {})

    class _MemClient(BridgeClient):
        def _request_once(self, method, url, data=None, timeout=5.0, *, connect_probe=False, deadline=None):
            hdrs = {"Content-Type": "application/json"}
            if urlsplit(url).path.rstrip("/").endswith("/reset"):
                hdrs["X-VNFlight-Shim-Protocol"] = str(SHIM_PROTOCOL_VERSION)
            if self.credential is not None:
                hdr = {
                    CredentialRole.ADMIN: "X-VNFLIGHT-Admin-Token",
                    CredentialRole.LAUNCHER: "X-VNFLIGHT-Launcher-Token",
                    CredentialRole.SLOT: "X-Slot-Token",
                }[self.credential.role]
                hdrs[hdr] = self.credential.token
            code, payload = dispatch(method, url, body=data, headers=hdrs)
            if code:
                self._mark_up()
            self.last_http_status = code or None
            return code, payload

    binding = CredentialBinding(base_url, bridge_id)
    admin = _MemClient(base_url, credential=Credential("admin", binding, mgr.admin_token))
    c_l, minted = admin._request("POST", base_url + "/launchers", {})
    assert c_l == 201
    launcher = _MemClient(base_url, credential=Credential("launcher", binding, minted["launcher_token"]))
    launch_id = secrets.token_hex(12)
    slot_token = secrets.token_urlsafe(24)
    shim_token = secrets.token_urlsafe(32)
    c_r, reserved = launcher._request(
        "POST",
        base_url + "/reservations",
        {
            "game_id": game_id,
            "game_launch_id": launch_id,
            "slot_token": slot_token,
            "shim_token_hash": hashlib.sha256(shim_token.encode()).hexdigest(),
        },
    )
    assert c_r == 201
    slot_id = int(reserved["slot_id"])
    client = _MemClient(base_url, credential=Credential("slot", CredentialBinding(base_url, bridge_id, launch_id, slot_id), slot_token))
    shim_inst = secrets.token_hex(12)
    seq_box = [0]

    def shim_call(method: str, route: str, payload: dict[str, Any] | None = None):
        hdrs = {
            "X-VNFlight-Shim-Token": shim_token,
            "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION),
        }
        if route == "/slots/assign":
            return dispatch(method, route, body=payload, headers=hdrs)
        wire = dict(payload) if isinstance(payload, dict) else payload
        if method.upper() == "POST" and isinstance(wire, dict):
            seq_box[0] += 1
            wire.setdefault("_shim_instance", shim_inst)
            wire.setdefault("_source_id", shim_inst)
            wire.setdefault("_source_seq", seq_box[0])
            wire.setdefault("_source_lane", "story")
        return dispatch(method, f"/{slot_id}/{route.lstrip('/')}", body=wire, headers=hdrs)

    if claim:
        c_a, rep = shim_call(
            "POST",
            "/slots/assign",
            {
                "game_id": game_id,
                "game_pid": os.getpid(),
                "launch_id": launch_id,
                "shim_instance": shim_inst,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION,
            },
        )
        assert c_a == 200, rep
    return mgr, client, shim_call, launch_id, shim_inst, _MemClient


def _inmem_bridge_server(tmp_path: Path, monkeypatch: Any):
    """Zero-socket stand-in for ``running_bridge`` routing all ``BridgeClient`` and ``shim_request`` HTTP calls in-memory."""
    import credential_helpers

    mgr = SlotManager(storage_dir=str(tmp_path / f"inmem_srv_{secrets.token_hex(3)}"), require_token=True, load_archives=False)
    mgr.connection_owned_by = staticmethod(lambda *_a, **_k: True)
    bridge_id = secrets.token_hex(12)
    mgr.activate_credentials(bridge_id)
    base_url = "http://127.0.0.1:59503"
    server_stub = NS(
        slots=mgr,
        port=59503,
        server_port=59503,
        url=base_url,
        bridge_launch_id=bridge_id,
        keep_alive=True,
        verbose=False,
        allowed_hosts=set(),
        log=lambda *_a, **_k: None,
        admit_authorized_request=lambda _r, _a: True,
        header_complete=lambda _r: None,
        _diagnostics=NS(status=lambda: {"pending": 0, "dropped": 0}),
        _closed=NS(is_set=lambda: False),
        _shutdown_deadline=None,
        _lifecycle_lock=threading.Lock(),
    )

    def dispatch(method: str, url_or_path: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        parsed = urlsplit(url_or_path)
        path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        msg = email.message.Message()
        msg["Host"] = "127.0.0.1:59503"
        if method.upper() == "POST":
            msg["Content-Type"] = "application/json"
            msg["Content-Length"] = str(raw and len(raw) or 0)
        for k, v in (headers or {}).items():
            if k in msg:
                del msg[k]
            msg[k] = str(v)
        h = BridgeHandler.__new__(BridgeHandler)
        h.server = server_stub
        h.client_address = ("127.0.0.1", 50003)
        h.request = object()
        h.connection = NS(
            gettimeout=lambda: None,
            settimeout=lambda _t: None,
            shutdown=lambda _how: None,
            getsockname=lambda: ("127.0.0.1", 59503),
        )
        h.requestline = f"{method.upper()} {path_q} HTTP/1.1"
        h.request_version = "HTTP/1.1"
        h.command = method.upper()
        h.path = path_q
        h.headers = msg
        h.rfile = io.BytesIO(raw)
        h.wfile = io.BytesIO()
        h.close_connection = False
        h._headers_buffer = []
        if method.upper() == "GET":
            h.do_GET()
        else:
            h.do_POST()
        head, _, out_body = h.wfile.getvalue().partition(b"\r\n\r\n")
        code = int(head.splitlines()[0].decode("latin-1").split()[1])
        return code, (json.loads(out_body.decode("utf-8")) if out_body else {})

    orig_req_once = BridgeClient._request_once

    def _patched_req_once(self, method, url, data=None, timeout=5.0, *, connect_probe=False, deadline=None):
        if (urlsplit(str(url)).scheme, urlsplit(str(url)).netloc) != (urlsplit(base_url).scheme, urlsplit(base_url).netloc):
            return orig_req_once(self, method, url, data=data, timeout=timeout, connect_probe=connect_probe, deadline=deadline)
        hdrs = {"Content-Type": "application/json"}
        if urlsplit(url).path.rstrip("/").endswith("/reset"):
            hdrs["X-VNFlight-Shim-Protocol"] = str(SHIM_PROTOCOL_VERSION)
        if self.credential is not None:
            hdr = {
                CredentialRole.ADMIN: "X-VNFLIGHT-Admin-Token",
                CredentialRole.LAUNCHER: "X-VNFLIGHT-Launcher-Token",
                CredentialRole.SLOT: "X-Slot-Token",
            }[self.credential.role]
            hdrs[hdr] = self.credential.token
        for k, v in (getattr(self, "_extra_headers", None) or {}).items():
            hdrs[k] = v
        code, payload = dispatch(method, url, body=data, headers=hdrs)
        if code:
            self._mark_up()
        self.last_http_status = code or None
        return code, payload

    orig_shim_req = credential_helpers.shim_request

    def _patched_shim_req(client, method, url, data=None, timeout=5.0):
        if (urlsplit(str(url)).scheme, urlsplit(str(url)).netloc) != (urlsplit(base_url).scheme, urlsplit(base_url).netloc):
            return orig_shim_req(client, method, url, data=data, timeout=timeout)
        return dispatch(
            method,
            url,
            body=data,
            headers={
                "Content-Type": "application/json",
                "X-VNFlight-Shim-Token": client.fixture_shim_token,
                "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION),
            },
        )

    monkeypatch.setattr(BridgeClient, "_request_once", _patched_req_once)
    monkeypatch.setattr(credential_helpers, "shim_request", _patched_shim_req)
    server_stub.dispatch = dispatch
    return server_stub


class _InMemScriptedGame:
    """Zero-socket, zero-thread, virtual-clock scripted game peer for kernel specs."""

    AUTO = {"auto_advance_requested": True, "mode": "shim", "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": False}
    HELD = {"auto_advance_requested": False, "mode": None, "native_afm_enabled": False, "pause_reason": None, "line_awaits_click": True}

    def __init__(self, tmp_path: Path, name: str, monkeypatch: Any, sim_clock: Any):
        from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
        from vnflight import format as vf, handlers, slot_transactions as slot_tx_mod

        patch_text_interface(monkeypatch, ["mcp"])
        install_clock(monkeypatch, sim_clock, (*BRIDGE_CLOCK_MODULES, slot_tx_mod))
        mgr, client, _shim_call, _lid, sid, _ = _inmem_bridge_client(tmp_path, name)
        self.mgr = mgr
        self.client = client
        self.state = mgr.get(client.credential.binding.slot_id)
        self.ctx = handlers.HandlerContext(client)
        self.sim_clock = sim_clock
        self.seq = 0
        self.serial = 1
        self.sid = sid
        self.script: dict[str, Any] = {}
        self.log: list[dict[str, Any]] = []
        self._scheduled: list[tuple[float, Any]] = []

        orig_once = client._request_once

        def _hooked_once(method, url, data=None, timeout=5.0, **kw):
            self._drain_scheduled()
            code, payload = orig_once(method, url, data=data, timeout=timeout, **kw)
            while True:
                cmd = self.state.consume_command()
                if not cmd:
                    break
                self.log.append(cmd)
                fn = self.script.get(cmd.get("name"))
                if fn:
                    fn(self, cmd)
            self._drain_scheduled()
            return code, payload

        client._request_once = _hooked_once
        orig_sleep = sim_clock.sleep

        def _hooked_sleep(dt: float):
            orig_sleep(dt)
            self._drain_scheduled()

        monkeypatch.setattr(sim_clock, "sleep", _hooked_sleep)

    def schedule(self, delay_s: float, callback: Any) -> None:
        self._scheduled.append((self.sim_clock.monotonic() + delay_s, callback))
        self._scheduled.sort(key=lambda item: item[0])

    def _drain_scheduled(self) -> None:
        now = self.sim_clock.monotonic()
        while self._scheduled and self._scheduled[0][0] <= now:
            _, fn = self._scheduled.pop(0)
            fn()

    def ev(self, kind: str, **fields: Any) -> None:
        self.seq += 1
        row = {"type": kind, "_source_id": self.sid, "_shim_instance": self.sid, "_source_lane": "story", "_source_seq": self.seq, "timeline_serial": 0}
        row.update(fields)
        self.state.push_event(row)

    def frame(self, interactions=(), buttons=(), new: bool = False, status: dict[str, Any] | None = None, **extra: Any) -> None:
        if new:
            self.serial += 1
        st = self.AUTO if status is None else status
        self.ev("game_state", interactions=list(interactions), screen_buttons=list(buttons), interaction_serial=self.serial, playback_status=dict(st), **extra)

    def menu(self, rid: str, labels: list[str], status: dict[str, Any] | None = None, extra_inter=(), extra_btn=(), disabled=()) -> None:
        st = self.AUTO if status is None else status
        items = [{"label": l, "is_disabled": l in disabled, "is_caption": False} for l in labels]
        enabled = [l for l in labels if l not in disabled]
        choices = [{"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "display_label": l, "disabled": l in disabled} for i, l in enumerate(labels, 1)]
        self.serial += 1
        self.seq += 1
        self.state.set_pending_request({
            "type": "choice_request", "id": rid, "full_items": items, "choices": enabled,
            "timeline_serial": 0, "interactions": choices + list(extra_inter),
            "_source_id": self.sid, "_shim_instance": self.sid, "_source_lane": "story", "_source_seq": self.seq,
        })
        self.frame(choices + list(extra_inter), extra_btn, status=st, choices=enabled, full_items=items, choice_request_id=rid)

    def ack_choice(self, command: dict[str, Any], label: str) -> None:
        nonce = command["nonce"]
        self.ev("command_result", command="act", nonce=nonce, success=True, execution_pending=True, resolved_as="choice", interaction_type="choice", label=label)
        self.ev("command_result", command="act", nonce=nonce, success=True, execution_pending=False, target_hovered=True, click_executed=True, resolved_as="choice", interaction_type="choice", click_render_pending=True, label=label)
        req = self.state.pending_request
        if req:
            self.ev("choice_resolved", request_id=req.get("id"), id=req.get("id"), label=label, resolved_by="shim")

    def close(self) -> None:
        self.state._durability.close()
