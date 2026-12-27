"""Public zero-socket in-memory BridgeClient <-> BridgeHandler transport harness.

Routes ``BridgeClient`` HTTP traffic through ``vnflight.client.bridge_urlopen``
directly into ``BridgeHandler``'s ``do_GET`` / ``do_POST`` / ``do_OPTIONS``
credential-dispatch pipeline over ``io.BytesIO`` buffers and a deterministic
virtual clock. Exercises real ``BridgeClient._request_once`` serialization,
headers, error decoding, backoff retries, and real ``SlotManager`` /
``GameState`` admission and durability with zero OS sockets and zero sleeps.
"""
from __future__ import annotations

from dataclasses import dataclass
import email.message
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from vnflight import (
    act_settle,
    bridge as bridge_mod,
    cli,
    client as client_mod,
    handlers,
    presentation_lane,
    settle,
    slot_transactions,
)
from vnflight.bridge import BridgeHandler, GameState, SlotManager
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


class SimulatedTransportClock:
    """Deterministic monotonic + wall clock advancing on virtual sleeps."""

    def __init__(
        self,
        *,
        start_wall: float = 1_760_000_000.0,
        start_mono: float = 25_000.0,
    ) -> None:
        self.wall = float(start_wall)
        self.mono = float(start_mono)
        self.sleep_calls: list[float] = []

    def time(self) -> float:
        return self.wall

    def time_ns(self) -> int:
        return int(self.wall * 1_000_000_000)

    def monotonic(self) -> float:
        return self.mono

    def monotonic_ns(self) -> int:
        return int(self.mono * 1_000_000_000)

    def sleep(self, seconds: float) -> None:
        val = float(seconds)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError("sleep length must be finite and non-negative")
        self.sleep_calls.append(val)
        self.mono += val
        self.wall += val

    def advance(self, seconds: float) -> None:
        val = float(seconds)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError("advance delta must be finite and non-negative")
        self.mono += val
        self.wall += val

    def strftime(self, fmt: str, *args: Any) -> str:
        if args:
            return time.strftime(fmt, *args)
        return time.strftime(fmt, time.gmtime(self.wall))

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@dataclass
class TransportFault:
    """Programmable transport fault rule matched against ``(method, path)``."""

    kind: str
    method: str | None = None
    path_endswith: str | None = None
    status: int = 503
    payload: Any = None
    remaining: int = 1

    def matches(self, method: str, path: str) -> bool:
        if self.remaining <= 0:
            return False
        if self.method is not None and self.method.upper() != method.upper():
            return False
        if self.path_endswith is not None and not path.rstrip("/").endswith(
            self.path_endswith.rstrip("/")
        ):
            return False
        return True


class _InMemoryHTTPResponse:
    """Minimal context-manager HTTP response returned by ``bridge_urlopen``."""

    def __init__(
        self,
        status: int,
        raw_body: bytes,
        headers: email.message.Message,
        *,
        read_error: Exception | None = None,
    ) -> None:
        self.status = status
        self.code = status
        self.headers = headers
        self._raw_body = raw_body
        self._read_error = read_error

    def read(self) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._raw_body

    def close(self) -> None:
        return None

    def __enter__(self) -> "_InMemoryHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False


def _split_raw_http_reply(raw: bytes) -> tuple[int, str, email.message.Message, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.splitlines()
    status_parts = lines[0].decode("latin-1").split(" ", 2)
    status = int(status_parts[1])
    reason = status_parts[2] if len(status_parts) > 2 else ""
    headers = http.client.HTTPMessage()
    for line in lines[1:]:
        decoded = line.decode("latin-1")
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip()] = v.strip()
    return status, reason, headers, body


class InMemoryBridgeTransport:
    """Zero-socket ``SlotManager`` + ``BridgeHandler`` router wired to ``bridge_urlopen``."""

    DEFAULT_HOST = "127.0.0.1"
    DEFAULT_PORT = 59540

    def __init__(
        self,
        storage_dir: Path,
        *,
        clock: SimulatedTransportClock | None = None,
        port: int = DEFAULT_PORT,
        bridge_launch_id: str | None = None,
        load_archives: bool = True,
    ) -> None:
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.storage_dir, 0o700)
        except OSError:
            pass
        self.clock = clock or SimulatedTransportClock()
        self.port = int(port)
        self.base_url = f"http://{self.DEFAULT_HOST}:{self.port}"
        self.bridge_launch_id = bridge_launch_id or secrets.token_hex(12)
        self.manager = SlotManager(
            storage_dir=str(self.storage_dir),
            require_token=True,
            load_archives=load_archives,
        )
        self.manager.connection_owned_by = staticmethod(lambda *_a, **_k: True)
        self.manager.activate_credentials(self.bridge_launch_id)
        self.slots = self.manager
        self.server_port = self.port
        self.auto_shutdown = False

        self.request_log: list[tuple[str, str, int]] = []
        self.fault_log: list[tuple[str, str, str]] = []
        self.faults: list[TransportFault] = []
        self.before_dispatch_hooks: list[Callable[[str, str, bytes], None]] = []
        self.after_dispatch_hooks: list[Callable[[str, str, int, bytes], None]] = []
        self.admit_predicate: Callable[[Any, Any], bool] = lambda _req, _access: True

        def _schedule_idle_shutdown(delay: float = 0.0) -> None:
            with self.server_stub._lifecycle_lock:
                self.server_stub._shutdown_deadline = self.clock.monotonic() + max(0.0, float(delay))

        self.server_stub = SimpleNamespace(
            slots=self.manager,
            port=self.port,
            server_port=self.port,
            url=self.base_url,
            bridge_launch_id=self.bridge_launch_id,
            keep_alive=True,
            verbose=False,
            allowed_hosts=set(),
            log=lambda *_a, **_k: None,
            admit_authorized_request=lambda req, access: self.admit_predicate(req, access),
            header_complete=lambda _req: None,
            schedule_idle_shutdown=_schedule_idle_shutdown,
            _diagnostics=SimpleNamespace(status=lambda: {"pending": 0, "dropped": 0}),
            _closed=SimpleNamespace(is_set=lambda: False),
            _shutdown_deadline=None,
            _lifecycle_lock=threading.Lock(),
        )

    def _matches_origin(self, url: str) -> bool:
        parts = urlsplit(str(url))
        effective_port = parts.port if parts.port is not None else (80 if parts.scheme == "http" else None)
        return (parts.scheme, parts.hostname, effective_port) == ("http", self.DEFAULT_HOST, self.port)

    def install(self, monkeypatch: Any, *, patch_clocks: bool = True) -> "InMemoryBridgeTransport":
        """Route ``vnflight.client.bridge_urlopen`` and host clocks to this transport."""
        orig_urlopen = client_mod.bridge_urlopen

        def _urlopen(request: Any, timeout: float = 3.0) -> Any:
            req_obj = request if isinstance(request, urllib.request.Request) else urllib.request.Request(str(request))
            if not self._matches_origin(req_obj.full_url):
                return orig_urlopen(request, timeout=timeout)
            return self._open_urllib_request(req_obj)

        monkeypatch.setattr(client_mod, "bridge_urlopen", _urlopen)
        try:
            import credential_helpers as cred_helpers

            orig_shim_request = cred_helpers.shim_request

            def _shim_request(
                client_obj: Any,
                method: str,
                url: str,
                data: Any = None,
                timeout: float = 5.0,
            ) -> tuple[int, Any]:
                if not self._matches_origin(url):
                    return orig_shim_request(client_obj, method, url, data=data, timeout=timeout)
                return self.dispatch_json(
                    method,
                    url,
                    data,
                    headers={
                        "Content-Type": "application/json",
                        "X-VNFlight-Shim-Token": client_obj.fixture_shim_token,
                        "X-VNFlight-Shim-Protocol": str(SHIM_PROTOCOL_VERSION),
                    },
                )

            monkeypatch.setattr(cred_helpers, "shim_request", _shim_request)
            import sys as _sys

            for _mod in list(_sys.modules.values()):
                if _mod is not None and getattr(_mod, "shim_request", None) is orig_shim_request:
                    monkeypatch.setattr(_mod, "shim_request", _shim_request)
        except ImportError:
            pass
        if patch_clocks:
            for mod in (
                act_settle,
                bridge_mod,
                cli,
                client_mod,
                handlers,
                presentation_lane,
                settle,
                slot_transactions,
            ):
                if hasattr(mod, "time"):
                    monkeypatch.setattr(mod, "time", self.clock)
        return self

    def close(self) -> None:
        try:
            self.manager.stop_pid_watchdog()
        except Exception:
            pass
        seen_ids: set[int] = set()
        all_states: list[GameState] = []
        for pool in (
            list(self.manager.slots.values()),
            list(self.manager.transaction_archives.values()),
            list(getattr(self.manager, "_terminal_free_retries", {}).values()),
        ):
            for item in pool:
                gs = getattr(item, "state", item)
                if isinstance(gs, GameState) and id(gs) not in seen_ids:
                    seen_ids.add(id(gs))
                    all_states.append(gs)
        for gs in all_states:
            try:
                pending = gs._durability.close()
                if not pending:
                    gs._flush_log()
            except Exception:
                pass
            finally:
                try:
                    gs._close_log()
                except Exception:
                    pass

    def add_fault(
        self,
        kind: str,
        *,
        method: str | None = None,
        path_endswith: str | None = None,
        status: int = 503,
        payload: Any = None,
        count: int = 1,
    ) -> TransportFault:
        rule = TransportFault(
            kind=kind,
            method=method,
            path_endswith=path_endswith,
            status=status,
            payload=payload,
            remaining=count,
        )
        self.faults.append(rule)
        return rule

    def _pop_matching_fault(self, method: str, path: str) -> TransportFault | None:
        for rule in self.faults:
            if rule.matches(method, path):
                rule.remaining -= 1
                return rule
        return None

    def dispatch_raw(
        self,
        method: str,
        path_with_query: str,
        *,
        raw_body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, email.message.Message, bytes]:
        """Execute one raw HTTP request directly through ``BridgeHandler`` in memory."""
        upper = method.upper()
        for before_hook in list(self.before_dispatch_hooks):
            before_hook(upper, path_with_query, raw_body)

        msg = http.client.HTTPMessage()
        msg["Host"] = f"{self.DEFAULT_HOST}:{self.port}"
        if upper == "POST":
            msg["Content-Type"] = "application/json"
            msg["Content-Length"] = str(len(raw_body))
        for key, value in (headers or {}).items():
            if key in msg:
                del msg[key]
            msg[key] = str(value)

        handler = BridgeHandler.__new__(BridgeHandler)
        handler.server = self.server_stub
        handler.client_address = (self.DEFAULT_HOST, 51000)
        handler.request = object()
        handler.connection = SimpleNamespace(
            gettimeout=lambda: None,
            settimeout=lambda _t: None,
            shutdown=lambda _how: None,
            getsockname=lambda: (self.DEFAULT_HOST, self.port),
        )
        handler.requestline = f"{upper} {path_with_query} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.command = upper
        handler.path = path_with_query
        handler.headers = msg
        handler.rfile = io.BytesIO(raw_body)
        handler.wfile = io.BytesIO()
        handler.close_connection = False
        handler._headers_buffer = []

        if upper == "GET":
            handler.do_GET()
        elif upper == "OPTIONS":
            handler.do_OPTIONS()
        elif upper == "POST":
            handler.do_POST()
        else:
            handler.send_error(501, f"Unsupported method ({upper!r})")

        status, reason, resp_headers, out_body = _split_raw_http_reply(
            handler.wfile.getvalue()
        )
        self.request_log.append((upper, path_with_query, status))
        for after_hook in list(self.after_dispatch_hooks):
            after_hook(upper, path_with_query, status, out_body)
        return status, reason, resp_headers, out_body

    def dispatch_json(
        self,
        method: str,
        url_or_path: str,
        body: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        parsed = urlsplit(url_or_path)
        path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        status, _reason, resp_headers, out_body = self.dispatch_raw(
            method,
            path_q,
            raw_body=raw,
            headers=headers,
        )
        if not out_body:
            return status, {}
        ctype = (resp_headers.get("Content-Type") or "").lower()
        if "image/png" in ctype:
            return status, out_body
        return status, json.loads(out_body.decode("utf-8"))

    _VALID_FAULTS = frozenset({
        "connect_refused",
        "connect_timeout",
        "custom_http",
        "post_commit_timeout",
        "post_commit_oserror",
        "truncated_body",
        "read_timeout_during_body",
        "read_corrupt_utf8",
    })

    def _open_urllib_request(self, req: urllib.request.Request) -> _InMemoryHTTPResponse:
        url = req.full_url
        method = req.get_method()
        parsed = urlsplit(url)
        path_q = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        fault = self._pop_matching_fault(method, parsed.path or "/")
        if fault is not None:
            if fault.kind not in self._VALID_FAULTS:
                raise ValueError(f"Unsupported TransportFault kind: {fault.kind!r}")
            self.fault_log.append((method, path_q, fault.kind))

        if fault is not None and fault.kind == "connect_refused":
            raise urllib.error.URLError(ConnectionRefusedError("Simulated connection refused"))
        if fault is not None and fault.kind == "connect_timeout":
            raise urllib.error.URLError(TimeoutError("Simulated connection timeout"))

        req._vnflight_connected = True

        if fault is not None and fault.kind == "custom_http":
            raw_custom = (
                fault.payload
                if isinstance(fault.payload, bytes)
                else json.dumps(fault.payload if fault.payload is not None else {}).encode("utf-8")
            )
            hdrs = http.client.HTTPMessage()
            hdrs["Content-Type"] = "application/json; charset=utf-8"
            hdrs["Content-Length"] = str(len(raw_custom))
            if fault.status >= 400:
                raise urllib.error.HTTPError(
                    url, fault.status, "Fault", hdrs, io.BytesIO(raw_custom)
                )
            return _InMemoryHTTPResponse(fault.status, raw_custom, hdrs)

        raw_body = req.data or b""
        req_headers = {k: v for k, v in req.header_items()}
        status, reason, resp_headers, out_body = self.dispatch_raw(
            method,
            path_q,
            raw_body=raw_body,
            headers=req_headers,
        )

        if fault is not None:
            if fault.kind == "post_commit_timeout":
                raise urllib.error.URLError(TimeoutError("Simulated lost reply after commit"))
            if fault.kind == "post_commit_oserror":
                raise ConnectionResetError("Simulated connection reset after commit")
            if fault.kind == "truncated_body":
                return _InMemoryHTTPResponse(200, b'{"ok": tr', resp_headers)
            if fault.kind == "read_timeout_during_body":
                return _InMemoryHTTPResponse(
                    200,
                    out_body,
                    resp_headers,
                    read_error=TimeoutError("Simulated body read timeout"),
                )
            if fault.kind == "read_corrupt_utf8":
                return _InMemoryHTTPResponse(200, b"\xff\xfe\xfd", resp_headers)

        if status >= 400:
            raise urllib.error.HTTPError(
                url, status, reason, resp_headers, io.BytesIO(out_body)
            )
        return _InMemoryHTTPResponse(status, out_body, resp_headers)

    def admin_client(self) -> BridgeClient:
        binding = CredentialBinding(self.base_url, self.bridge_launch_id)
        return BridgeClient(
            self.base_url,
            credential=Credential("admin", binding, self.manager.admin_token),
        )

    def provision_slot(
        self,
        game_id: str = "owned-transport-spec",
        *,
        claim: bool = True,
        shim_instance: str | None = None,
        zero_settle_grace: bool = True,
    ) -> tuple[BridgeClient, "InMemoryShimPeer", GameState | None]:
        """Mint launcher + reservation + authenticated ``BridgeClient`` and ``InMemoryShimPeer``."""
        binding = CredentialBinding(self.base_url, self.bridge_launch_id)
        admin = self.admin_client()
        code, minted = admin._request("POST", self.base_url + "/launchers", {})
        assert code == 201, minted

        launcher = BridgeClient(
            self.base_url,
            credential=Credential("launcher", binding, minted["launcher_token"]),
        )
        launch_id = secrets.token_hex(12)
        slot_token = secrets.token_urlsafe(24)
        shim_token = secrets.token_urlsafe(32)
        code, reserved = launcher._request(
            "POST",
            self.base_url + "/reservations",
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
            CredentialBinding(self.base_url, self.bridge_launch_id, launch_id, slot_id),
            slot_token,
        )
        client = BridgeClient(self.base_url, credential=slot_cred)
        shim = InMemoryShimPeer(
            transport=self,
            slot_id=slot_id,
            game_id=game_id,
            launch_id=launch_id,
            shim_token=shim_token,
            shim_instance=shim_instance or secrets.token_hex(10),
        )
        gs: GameState | None = None
        if claim:
            c_assign, rep = shim.claim_slot()
            assert c_assign == 200, rep
            gs = self.manager.get(slot_id)
            assert gs is not None
            if zero_settle_grace:
                gs._ACTION_SETTLE_GRACE = 0.0
                gs._CHOICE_ATTRIBUTED_SETTLE_GRACE = 0.0
                gs._ATTRIBUTED_SETTLE_GRACE = 0.0
        return client, shim, gs


class InMemoryShimPeer:
    """Authenticated in-memory shim peer driving sequenced ``BridgeHandler`` routes."""

    def __init__(
        self,
        *,
        transport: InMemoryBridgeTransport,
        slot_id: int,
        game_id: str,
        launch_id: str,
        shim_token: str,
        shim_instance: str,
    ) -> None:
        self.transport = transport
        self.slot_id = int(slot_id)
        self.game_id = game_id
        self.launch_id = launch_id
        self.shim_token = shim_token
        self.shim_instance = shim_instance
        self.source_seq = 0
        self.timeline_serial = 1

    def _headers(self, protocol_version: int = SHIM_PROTOCOL_VERSION) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-VNFlight-Shim-Token": self.shim_token,
            "X-VNFlight-Shim-Protocol": str(protocol_version),
        }

    def claim_slot(
        self,
        *,
        shim_instance: str | None = None,
        protocol_version: int = SHIM_PROTOCOL_VERSION,
        game_pid: int | None = None,
    ) -> tuple[int, Any]:
        if shim_instance is not None:
            self.shim_instance = shim_instance
            self.source_seq = 0
        return self.transport.dispatch_json(
            "POST",
            "/slots/assign",
            {
                "game_id": self.game_id,
                "game_pid": os.getpid() if game_pid is None else game_pid,
                "launch_id": self.launch_id,
                "shim_instance": self.shim_instance,
                "shim_protocol_version": protocol_version,
            },
            headers=self._headers(protocol_version),
        )

    def push_event(self, payload: dict[str, Any], *, lane: str = "story") -> tuple[int, Any]:
        wire = dict(payload)
        self.source_seq += 1
        wire.setdefault("_shim_instance", self.shim_instance)
        wire.setdefault("_source_id", self.shim_instance)
        wire.setdefault("_source_seq", self.source_seq)
        wire.setdefault("_source_lane", lane)
        if wire.get("type") in {"game_state", "screen_content", "choice_request"}:
            wire.setdefault("timeline_serial", self.timeline_serial)
        return self.transport.dispatch_json(
            "POST",
            f"/{self.slot_id}/event",
            wire,
            headers=self._headers(),
        )

    def push_request(self, payload: dict[str, Any] | None) -> tuple[int, Any]:
        self.source_seq += 1
        wire: dict[str, Any] = dict(payload or {})
        wire.setdefault("_shim_instance", self.shim_instance)
        wire.setdefault("_source_id", self.shim_instance)
        wire.setdefault("_source_seq", self.source_seq)
        wire.setdefault("_source_lane", "story")
        wire.setdefault("timeline_serial", self.timeline_serial)
        return self.transport.dispatch_json(
            "POST",
            f"/{self.slot_id}/request",
            wire,
            headers=self._headers(),
        )

    def poll_command(self) -> dict[str, Any] | None:
        code, data = self.transport.dispatch_json(
            "GET",
            f"/{self.slot_id}/command",
            headers=self._headers(),
        )
        assert code == 200, data
        return data.get("command")

    def poll_action(self, request_id: str | None = None) -> dict[str, Any] | None:
        suffix = f"?request_id={request_id}" if request_id else ""
        code, data = self.transport.dispatch_json(
            "GET",
            f"/{self.slot_id}/action{suffix}",
            headers=self._headers(),
        )
        assert code == 200, data
        return data.get("action")

    def post_reset(self, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        self.source_seq += 1
        wire = dict(payload or {})
        wire.setdefault("_shim_instance", self.shim_instance)
        wire.setdefault("_source_id", self.shim_instance)
        wire.setdefault("_source_seq", self.source_seq)
        wire.setdefault("_source_lane", "story")
        return self.transport.dispatch_json(
            "POST",
            f"/{self.slot_id}/reset",
            wire,
            headers=self._headers(),
        )


def in_memory_shim_call(peer: Any, method: str, route: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    """Compatibility ``shim(peer, method, route, body)`` helper routed through ``credential_helpers.shim_request``."""
    import credential_helpers

    wire = body
    if method.upper() == "POST":
        peer.fixture_source_sequence += 1
        wire = dict(
            body or {},
            _shim_instance=peer.fixture_shim_instance,
            _source_lane="story",
            _source_seq=peer.fixture_source_sequence,
        )
    return credential_helpers.shim_request(
        peer,
        method,
        peer.bridge_url + peer.slot_prefix + "/" + route,
        wire,
    )


def in_memory_retire_peer(peer: Any) -> dict[str, Any]:
    """Compatibility ``retire(peer)`` helper without real polling sleeps."""
    assert in_memory_shim_call(peer, "POST", "event", {"type": "process_exiting", "reason": "quit"})[0] == 200
    code, final = peer._get("/state")
    assert code == 200 and final.get("reservation_ended") is True, (code, final)
    return final


def fresh_observer(peer: Any) -> BridgeClient:
    """Create a stateless ``BridgeClient`` sharing ``peer.client``'s credential."""
    return BridgeClient(peer.client.bridge_url, credential=peer.client.credential)


def load_command_payload(peer: Any, nonce: str = "original-load", slot: str = "1-owned") -> dict[str, Any]:
    """Build a pinned ``load`` command dictionary against ``peer.client``'s current state."""
    state = peer.client.state()
    return {
        "name": "load",
        "nonce": nonce,
        "args": {"slot": slot},
        "instance_id": state["instance_id"],
        "reset_generation": state["reset_generation"],
    }


class CounterPeer:
    """In-memory shim command-counter peer exercising real shim command buffering and caching."""

    def __init__(self, server: Any) -> None:
        from credential_helpers import provision, publish_shim_event
        from shim_spec_helpers import load_shim_functions

        self.client = provision(server, "owned-command-counter")
        slots = server.manager if hasattr(server, "manager") else server.slots
        self.state = slots.get(self.client.credential.binding.slot_id)
        self.effects: list[Any] = []
        self.dispatches: list[str] = []
        self.drop_receipt = False
        runtime = ModuleType("owned_counter_runtime")
        runtime.command_result_cache, runtime.command_result_order = {}, []  # type: ignore[attr-defined]
        runtime.command_result_lock = threading.RLock()  # type: ignore[attr-defined]
        runtime.command_poll_epoch = object()  # type: ignore[attr-defined]
        runtime.native_command_pending = runtime._vnf_back_pending = None  # type: ignore[attr-defined]

        def publish(event: dict[str, Any], **_kwargs: Any) -> bool:
            if self.drop_receipt:
                return False
            publish_shim_event(self.client, event)
            return True

        self.namespace = load_shim_functions(
            "_vnf_is_mapping",
            "_vnf_add_command_handler",
            "_vnf_command_refusal",
            "_vnf_flow_command_refusal",
            "_vnf_receipt",
            "_vnf_remember_command_result",
            "_vnf_buffer_polled_command",
            "_vnf_reject_stale_polled_command",
            "_vnf_execute_pending_command",
            namespace={
                "_VNF_NATIVE_DICT_TYPE": dict,
                "_VNF_NATIVE_LIST_TYPE": list,
                "_vnf_runtime": runtime,
                "_vnf_pending_command_box": [None],
                "_vnf_command_result_cache": runtime.command_result_cache,  # type: ignore[attr-defined]
                "_vnf_command_result_order": runtime.command_result_order,  # type: ignore[attr-defined]
                "_vnf_client": SimpleNamespace(
                    push_event_sync=publish,
                    push_event=publish,
                    has_pending_critical_events=lambda: False,
                ),
                "vnf_player": SimpleNamespace(enabled=True),
                "_vnf_command_handlers": {},
                "_vnf_command_capabilities": {},
                "_vnf_command_causal_boundaries": {},
                "_vnf_flow_rules": {},
                "_vnf_log": lambda *_args: None,
                "_vnf_text": lambda value, *_args: str(value),
                "_VNF_CONTROL_EXCEPTIONS": (),
            },
        )

        def counter(_name: str, args: dict[str, Any]) -> dict[str, Any]:
            self.effects.append(args["amount"])
            return {"success": True, "owned_effect_count": len(self.effects)}

        self.namespace["_vnf_add_command_handler"]("owned_counter", counter)
        self.namespace["_vnf_add_command_handler"]("owned_noop", lambda _n, _a: {"success": True})
        self.original = {"name": "owned_counter", "nonce": "original-counter", "args": {"amount": 1}}

    def dispatch(self) -> bool:
        code, body = in_memory_shim_call(self.client, "GET", "command")
        assert code == 200
        command = body["command"]
        if command is None:
            return False
        self.dispatches.append(command["nonce"])
        ns = self.namespace
        assert ns["_vnf_buffer_polled_command"](command, ns["_vnf_runtime"].command_poll_epoch)
        ns["_vnf_execute_pending_command"]()
        return True

    def complete(self, command: dict[str, Any]) -> None:
        assert self.client._post("/command", command)[0] == 200
        assert self.dispatch()

    def churn(self, count: int = 64) -> None:
        for index in range(count):
            self.complete({"name": "owned_noop", "nonce": f"other-{index}"})
        assert "original-counter" not in self.state._delivered_command_result_nonces
        assert "original-counter" not in self.namespace["_vnf_command_result_cache"]
        with self.state._lock:
            retained = self.state._recent_command_nonces.get("original-counter")
            if retained is not None:
                retained["reserved_at"] = 0

