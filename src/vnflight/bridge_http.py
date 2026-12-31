"""Threaded HTTP bridge request handler, header deadline reader, and server runner."""

from __future__ import annotations

from .process_ownership import owned_process_state
import ipaddress
import io
import json
import math
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import Any
from urllib.parse import parse_qs, urlparse
from .action_outcome import TERMINAL_UNKNOWN_COMMAND_REASONS
from .shim_schema import (
    transport_health, bridge_error_payload,
)
from . import __version__
from .reservations import (
    ReservationAuthority, ReservationError, Busy,
)
from .credentials import (
    credential_bridge_url, is_loopback_address,
)
from .diagnostics import (
    DiagnosticLog, diagnostic,
)
from .shim_schema import (
    write_refusal, SHIM_PROTOCOL_VERSION, SHIM_OPERATION_LOCK_TIMEOUT,
)
from .admission_outcome import (
    AdmissionOutcome, ApplicationEvidence, SlotLifecycle, TransactionJournalError,
    GenerationTransitionError,
)
from .reset_outcomes import summarize_reset
from .action_outcome import DELIVERY_NOT_SENT
from .input_contract import INPUT_PROMPT_CHANGED, input_prompt_changed_refusal
from .slot_ingest import project_archived_state_response


def _schedule_shutdown(server: "ThreadedHTTPServer") -> None:
    """Shut down the server after a grace period, unless a new game connects.

    Setting VNFLIGHT_KEEP_ALIVE=1 in the bridge's environment disables
    the auto-shutdown so the bridge stays up even when all games have
    disconnected.  Useful for interactive human-in-the-loop workflows
    where the bridge needs to survive game restarts.
    """
    if server.keep_alive:
        diagnostic("[slots] All games disconnected — staying alive "
              "(VNFLIGHT_KEEP_ALIVE=1).")
        return
    server.schedule_idle_shutdown()


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------


_JSON_SURROGATE = re.compile("[\ud800-\udfff]")


def _json_unicode_scalars(value):
    """Replace lone UTF-16 halves after JSON has combined valid escaped pairs.

    MCP and UTF-8 clients cannot serialize lone surrogates. Repair content once
    before storing it; refuse key collisions rather than silently losing fields.
    """
    if isinstance(value, str):
        return _JSON_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_json_unicode_scalars(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            clean_key = _json_unicode_scalars(key)
            if clean_key in result:
                raise ValueError("JSON keys collide after Unicode repair")
            result[clean_key] = _json_unicode_scalars(item)
        return result
    return value


class _HeaderConnectionEvicted(ConnectionError):
    """The accept loop closed an incomplete connection before setup ran."""


class _DeadlineSocketReader(io.RawIOBase):
    """Reset the remaining header budget on every underlying socket read."""
    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        try:
            if self.deadline is not None:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTP headers exceeded deadline")
                self.connection.settimeout(remaining)
            return self.connection.recv_into(buffer)
        except TimeoutError:
            raise
        except OSError:
            # A peer reset or deliberate header eviction is EOF, not an
            # application exception that should flood the server error log.
            return 0


class BridgeHandler(BaseHTTPRequestHandler):
    """Handles HTTP requests for the bridge."""

    HEADER_TIMEOUT = 5.0
    OPERATION_LOCK_TIMEOUT = SHIM_OPERATION_LOCK_TIMEOUT
    # Shared lifetime leases allow GameState's independent lanes to progress.
    # Its state locks never cover journal writes. Exclusive operations are
    # lifecycle commit points (registration, reset and free); no live caller
    # may upgrade a shared lease to an exclusive one.
    # Every slot endpoint declares its lifetime and delivery policy here.
    # Registration and global free/reset use the same bounded exclusive gate
    # inside ReservationAuthority/SlotManager.
    ROUTES = {
        **{('GET', name): dict(gate='none', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_READS},
        **{('POST', name): dict(gate='exclusive', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_WRITES},
        **{('POST', name): dict(gate='none', delivery=False, incarnation=False)
           for name in ReservationAuthority.SLOT_BODY_READS},
    }
    for _name in ('event', 'request', 'command', 'act', 'config'):
        ROUTES['POST', _name]['gate'] = 'shared'
    for _name in ('action', 'command'):
        ROUTES['GET', _name]['gate'] = 'shared'
    for _name in ('event', 'request', 'reset'):
        ROUTES['POST', _name].update(delivery=True, incarnation=True)
    ROUTES['POST', 'transport'].update(gate='none', incarnation=True)
    ROUTES['POST', 'transport/retry']['gate'] = 'none'
    ROUTES['POST', 'event']['after_response'] = 'stream_closed'

    def _route_policy(self, method):
        if self._access.slot_id is None:
            return dict(gate='none', delivery=False, incarnation=False)
        raw_route = self._route
        if method == 'GET' and (raw_route.startswith('/reservations/') or raw_route == '/registration-rejection'):
            return dict(gate='none', delivery=False, incarnation=False)
        route = self._resolve_slot()[0].lstrip('/')
        if method == 'GET' and route == 'transaction' and 'ack' in self._parse_query():
            return dict(gate='shared', delivery=False, incarnation=False)
        return self.ROUTES.get((method, route), dict(gate='exclusive', delivery=False, incarnation=False))


    def setup(self):
        try:
            self.request.settimeout(5.0)
            super().setup()
        except OSError:
            if self.request.fileno() < 0:
                raise _HeaderConnectionEvicted() from None
            raise
        self.rfile.close()
        self._header_reader = _DeadlineSocketReader(
            self.connection, time.monotonic() + self.HEADER_TIMEOUT)
        self.rfile = io.BufferedReader(self._header_reader)

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            # Body/response paths own their existing independent budgets.
            self._header_reader.deadline = None
            try:
                self.connection.settimeout(5.0)
            except OSError:
                pass  # The accept thread may have evicted this socket.

    def log_message(self, format: str, *args: Any) -> None:
        if self.server.verbose:  # type: ignore[attr-defined]
            timestamp = datetime.now().strftime("%H:%M:%S")
            self.server.log(f"[{timestamp}] {self.address_string()} {format % args}")

    # -- helpers --

    def _read_json(self) -> dict | None:
        if hasattr(self, "_credential_body"):
            return self._credential_body
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return None
        if content_length <= 0 or content_length > 32 * 1024 * 1024:
            return None
        chunks = []
        remaining = content_length
        deadline = time.monotonic() + 5.0
        previous_timeout = self.connection.gettimeout()
        try:
            while remaining:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    return None
                self.connection.settimeout(budget)
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
        except (OSError, TimeoutError):
            self.close_connection = True
            return None
        finally:
            self.connection.settimeout(previous_timeout)
        raw = b"".join(chunks)
        try:
            def reject_constant(value):
                raise ValueError("Non-finite JSON number")
            def finite_float(value):
                import math
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError("Non-finite JSON number")
                return number
            value = json.loads(raw.decode("utf-8"), parse_constant=reject_constant, parse_float=finite_float)
            return _json_unicode_scalars(value) if isinstance(value, dict) else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None

    def _respond_json(self, data: Any, status: int = 200, *, error_reason=None) -> None:
        if status >= 400:
            data = bridge_error_payload(data, error_reason)
        if getattr(self, "_buffer_response", False):
            self._credential_response = ("json", data, status)
            return
        if self._route == "/status" and status == 200 and isinstance(data, dict):
            data = dict(data, bridge_pid=os.getpid(),
                        launch_id=self.server.bridge_launch_id,
                        bridge_launch_id=self.server.bridge_launch_id, credential_model=1,
                        reservations_empty=self.server.slots.is_empty(),
                        cleanup_pending=self.server.slots.cleanup_obligations.pending(),
                        registration_requires_authorization=self.server.slots.require_token)
        # NOTE: deliberately NO Access-Control-Allow-Origin header.  The
        # bridge has no in-browser consumers (web front ends
        # proxy through their own servers), and a CORS wildcard let any
        # webpage read full game/agent state from localhost.
        body = json.dumps(data, ensure_ascii=True, default=str).encode("ascii")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # Includes sockets deliberately closed by admission eviction.
            # The client hung up mid-response — a poll loop timing out its
            # own request and retrying.  Routine under load (a live session
            # logged 156 of these as full socketserver stack dumps); one
            # quiet line keeps the log honest without burying real errors.
            lease = getattr(self, '_dispatch_lease', None)
            if lease is not None:
                lease[0].release_undelivered_dispatch(*lease[1:])
                self._dispatch_lease = None
            self.server.log("[bridge] client closed connection mid-response "
                            f"({self.path.split('?')[0]})")

    def _respond_error(self, status: int, reason: str, message: str) -> None:
        self._respond_json({"error": message}, status=status, error_reason=reason)

    def _respond_ok(self, message: str = "ok") -> None:
        self._respond_json({"status": message})

    def _get_token(self) -> str | None:
        """Diagnostics use the authenticated caller's secret, never role inference."""
        return self.headers.get("X-VNFlight-Shim-Token") or self.headers.get("X-Slot-Token")

    def _check_shim_protocol(self) -> bool:
        """Reject shim traffic that did not complete the current handshake."""
        received = self.headers.get("X-VNFlight-Shim-Protocol")
        try:
            received_version = int(received) if received is not None else None
        except (TypeError, ValueError):
            received_version = None
        if received_version == SHIM_PROTOCOL_VERSION:
            return True
        self._respond_json(
            {
                "error": "Installed vnflight shim protocol mismatch.",
                "reason": "shim_protocol_mismatch",
                "expected": SHIM_PROTOCOL_VERSION,
                "received": received,
                "remediation": (
                    "Run install-shim for this game, then restart the game "
                    "and bridge."
                ),
            },
            status=409, error_reason="shim_protocol_mismatch",
        )
        return False

    def _check_slot_access(self, gs):
        # A refusal always answers; callers only return.
        if self._access.slot_id == gs.slot_id:
            return True
        self._respond_error(403, "route_role_forbidden", "This credential is not bound to this slot.")
        return False

    def _check_admin(self):
        if self._access.role == "admin":
            return True
        self._respond_error(403, "route_role_forbidden", "This route requires the admin credential.")
        return False

    def _slots_metadata_allowed(self):
        return self._access.role == "admin"

    # -- request-level hardening ------------------------------------------

    _LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}

    @classmethod
    def _hostname_is_local(cls, hostname: str) -> bool:
        """True for localhost names and any raw IP literal.

        IP literals are safe from DNS rebinding (the attack needs a DNS
        name the attacker controls); non-local DNS names are not.
        """
        hostname = hostname.strip("[]").lower()
        if not hostname:
            return False
        if hostname in cls._LOCAL_HOSTNAMES:
            return True
        try:
            ipaddress.ip_address(hostname)
            return True
        except ValueError:
            return False

    @classmethod
    def _origin_is_local(cls, hostname: str, extra: set) -> bool:
        """True only for loopback origins or explicitly allowed hosts.

        Unlike the Host check, an IP literal is not enough here: a page
        served from any public IP would otherwise pass as "local" and drive
        the bridge from a browser.
        """
        hostname = hostname.strip("[]").lower()
        if not hostname:
            return False
        if hostname in cls._LOCAL_HOSTNAMES or hostname in extra:
            return True
        try:
            return is_loopback_address(ipaddress.ip_address(hostname))
        except ValueError:
            return False

    def _request_allowed(self) -> bool:
        """Cheap browser-attack guards applied to every request.

        1. Host allowlist: a DNS-rebinding attack reaches the bridge with
           the attacker's hostname in the Host header.  Only localhost
           names, IP literals, and explicitly allowed hosts pass.
        2. Origin/Referer check: browser-initiated cross-origin requests
           carry an Origin (fetch/XHR/forms) or Referer (subresource
           loads) header.  Non-local web origins are rejected — this cuts
           off "simple" GET/POSTs that skip the CORS preflight entirely.

        Native clients (shim, CLI, MCP, integrations) send neither header, or send
        a local Host, so they are unaffected.  Sends 403 when denied.
        """
        host = self.headers.get("Host")
        if host:
            try:
                hostname = urlparse("//" + host).hostname or ""
            except ValueError:
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', "Malformed Host header.")
                return False
            extra = getattr(self.server, "allowed_hosts", None) or set()
            if (not self._hostname_is_local(hostname)
                    and hostname.lower() not in extra):
                self._drain_refused_body()
                self._respond_error(
                    403, 'origin_rejected', "Host not allowed (possible DNS rebinding).")
                return False
        for header in ("Origin", "Referer"):
            value = self.headers.get(header)
            if not value:
                continue
            if value == "null":
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', f"{header} not allowed.")
                return False
            try:
                origin_host = (urlparse(value).hostname or "").lower()
            except ValueError:
                self._drain_refused_body()
                self._respond_error(403, 'origin_rejected', f"Malformed {header} header.")
                return False
            extra_hosts = {h.lower() for h in (getattr(self.server, "allowed_hosts", None) or set())}
            if origin_host and not self._origin_is_local(origin_host, extra_hosts):
                self._drain_refused_body()
                self._respond_error(
                    403, 'origin_rejected', f"Cross-origin requests are not allowed ({header}).")
                return False
        return True

    def _check_post_content_type(self) -> bool:
        """Require application/json on POST bodies.

        Browsers cannot attach this Content-Type to a cross-origin
        request without triggering a CORS preflight (which the bridge
        never approves), so this single check turns every body-bearing
        POST route into a non-"simple" request.  All in-repo clients
        (shim included) already send application/json.
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._respond_error(400, 'invalid_payload', "Invalid Content-Length")
            return False
        if content_length < 0 or content_length > 32 * 1024 * 1024:
            self._respond_error(400, 'invalid_payload', "Content-Length out of range")
            return False
        if content_length == 0:
            return True
        # The media type itself must be application/json: a substring test
        # let "text/plain; x=application/json" (a CORS-safelisted type that
        # browsers send without a preflight) through.
        media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type == "application/json":
            return True
        self._drain_refused_body()
        self._respond_error(
            415, 'invalid_payload', "Content-Type must be application/json.")
        return False

    def _drain_refused_body(self) -> None:
        """Read a bounded request body before a pre-routing refusal.

        Replying while the client is still sending, or closing with its body
        unread, can turn the refusal into a TCP reset that the client sees
        instead of the status (Windows reports it as WinError 10053).
        """
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            content_length = 0
        if 0 < content_length <= 32 * 1024 * 1024:
            previous_timeout = self.connection.gettimeout()
            try:
                deadline = time.monotonic() + 2.0
                remaining = content_length
                while remaining:
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        break
                    self.connection.settimeout(budget)
                    chunk = self.rfile.read1(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except (OSError, TimeoutError):
                pass
            finally:
                self.connection.settimeout(previous_timeout)

    def _respond_png(self, data_b64: str) -> None:
        from .shim_schema import screenshot_png
        try:
            raw = screenshot_png(data_b64)
        except ValueError as error:
            self._respond_error(409, 'screenshot_unavailable', str(error))
            return
        if getattr(self, "_buffer_response", False):
            self._credential_response = ("png", data_b64, 200)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass  # The screenshot reader disconnected.


    def _parse_query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        # Flatten: take first value for each key.
        return {k: v[0] for k, v in qs.items()}

    @property
    def _route(self) -> str:
        return urlparse(self.path).path.rstrip("/") or "/"

    def _resolve_slot(self, *, load_archive=True):
        if hasattr(self, "_authorized_slot_snapshot"):
            return self._authorized_slot_snapshot
        raw = self._route
        action = raw.strip("/")
        if action not in (ReservationAuthority.SLOT_READS | ReservationAuthority.SLOT_WRITES
                          | ReservationAuthority.SLOT_BODY_READS):
            action = action.split("/", 1)[-1]
        access = self._access
        gs = self.server.slots.get(access.slot_id) if not access.historical else None
        if gs is None and action in (ReservationAuthority.ENDED_READS
                                     | ReservationAuthority.SLOT_BODY_READS | {"transaction"}):
            if load_archive:
                gs = self.server.slots.get_transaction_archive(access.slot_id)
            else:
                with self.server.slots._lock:
                    gs = self.server.slots.transaction_archives.get(access.slot_id)
            if gs is not None and (getattr(gs, "bridge_launch_id", None), gs.registration_launch_id) != (
                    access.bridge_launch_id, access.game_launch_id):
                gs = None
            self._reading_archive = gs is not None
        return "/" + action, gs, "Result unavailable" if action == "transaction" else "No registered game"

    def _shim_source_POST(self):
        """Serialize source check/apply/commit without owning command polling."""
        route, gs, _ = self._resolve_slot()
        if route == '/reset' and self._access.role == 'shim' and self._credential_body.get('origin') == 'client':
            self._respond_error(403, 'route_role_forbidden',
                                'Client reset requires the slot credential.')
            return
        if (route == '/reset' and self._access.role != 'shim'
                and any(key in self._credential_body for key in
                        ('_shim_instance', '_source_id', '_source_seq', 'cause_nonce', 'carry_story',
                        'keep_history'))):
            self._respond_error(403, 'shim_credential_required',
                                'Shim reset requires the shim credential.')
            return
        if gs is None or not self._route_policy('POST')['delivery']:
            return self._sequenced_shim_POST()
        if not gs._shim_delivery_lock.acquire(timeout=self.OPERATION_LOCK_TIMEOUT):
            raise Busy(not_applied=True)
        try:
            return self._sequenced_shim_POST()
        finally:
            gs._shim_delivery_lock.release()

    def _sequenced_shim_POST(self):
        route, gs, _ = self._resolve_slot()
        if gs is None or not self._route_policy('POST')['incarnation']:
            return self._authorized_POST()
        if route == '/transport':
            # Unsequenced health effects check their incarnation atomically
            # with the in-memory update, not before a registration can race.
            return self._authorized_POST()
        if not self._check_shim_protocol():
            return
        body = self._credential_body
        # The slot owner may reset observations without impersonating the
        # shim's sequenced outbox. This is the public BridgeClient reset.
        if route == '/reset' and body.get('origin') == 'client' and set(body) <= {'origin', 'request_id', 'issued_against'}:
            if not isinstance(body.get('request_id'), str) or not 0 < len(body['request_id']) <= 128:
                self._respond_error(400, 'invalid_payload', 'Client reset requires a request_id (1-128 characters).')
                return
            return self._authorized_POST()
        with gs._lock:
            reason = gs._shim_transport.check(route, body)
        if reason in {"retired_shim_instance", "duplicate_shim_position", "stale_screenshot_position"}:
            # Acknowledge retirement without executing *any* effect, including
            # stream-closed auto-free and reset. The old outbox can drain safely.
            # One exception: an act receipt still settles that act's outcome
            # (an in-game restart replaced the instance after it ran the act).
            if reason == "retired_shim_instance" and route == "/event" and gs._is_final_act_receipt(body):
                gs.confirm_retired_instance_act(body)
            self._respond_json({"status": "ignored", "reason": reason})
            return
        if reason:
            self._respond_json({"error": reason}, status=400 if reason.startswith("invalid") else 409, error_reason=reason)
            return
        self._authorized_POST()
        response = getattr(self, "_credential_response", None)
        if response is not None and 200 <= response[2] < 300:
            with gs._lock:
                gs._shim_transport.commit(route, body)

    def _after_stream_closed(self, gs, body):
        if body and body.get("type") in ("process_exiting", "process_gone"):  # type: ignore[union-attr]
            reason = body.get("reason", "unknown")
            slot_id = self.server.slots.find_slot_id(gs)
            if slot_id is not None:
                game_id = self.server.slots.slot_to_game.get(slot_id, "?")
                if True:
                    diagnostic(f"[slots] Game '{game_id}' closed its stream ({reason}) — freeing slot {slot_id}")
                    try:
                        freed, free_error = self.server.slots.free_with_status(slot_id)
                    except Exception:
                        with self.server.slots._lock:
                            self.server.slots._defer_terminal_free(slot_id, gs)
                        raise
                    if not freed and free_error in {"persistence_failed", "reservation_busy"}:
                        diagnostic(
                            f"[slots] Slot {slot_id} archive failed; "
                            "keeping it active for retry.",
                            file=sys.stderr,
                        )
                    if freed and self.server.slots.is_empty():
                        diagnostic("[slots] All games disconnected — scheduling shutdown.")
                        _schedule_shutdown(self.server)


    def _run_slot_operation(self, method, policy):
        """Memory commit under the gate; durability wait belongs to dispatch."""
        _, gs, _ = self._resolve_slot()
        operation = self._authorized_GET if method == 'GET' else self._shim_source_POST
        if gs is None or policy['gate'] != 'shared':
            return operation()
        query = self._parse_query() if method == 'GET' else {}
        body = getattr(self, '_credential_body', None) or {}
        nonce = ((query.get('action_nonce') or query.get('nonce'))
                 if self._route.endswith('/transaction') else
                 body.get('nonce') if body.get('name') == 'act' or self._route.endswith('/act') else None)
        if not isinstance(nonce, str):
            nonce = None
        # A late act result can correct an unconfirmed transaction long
        # after it has left the memory cache. Recover it before admission.
        if (self._route.endswith('/event') and body.get('type') == 'command_result'
                and body.get('command') == 'act' and isinstance(body.get('nonce'), str)):
            nonce = body['nonce']
        # A replay's disk recovery runs outside the memory-commit mutex. The
        # pin prevents another admission evicting it before this one uses it.
        with gs.reading_transaction(nonce):
            return self._run_memory_operation(gs, method, operation)

    def _run_memory_operation(self, gs, method, operation):
        body = getattr(self, '_credential_body', None) or {}
        query = self._parse_query() if method == 'GET' else {}
        nonce = ((query.get('action_nonce') or query.get('nonce'))
                 if self._route.endswith('/transaction') else
                 body.get('nonce') if body.get('name') == 'act' else None)
        if not isinstance(nonce, str):
            nonce = None
        route = '/' + self._route.rsplit('/', 1)[-1]
        replay = gs.request_kind(route, body) == 'replay'
        with gs._durability.batch(reserve=method != 'GET' and not replay) as ticket:
            gs.admit_request(route, body, read=method == 'GET')
            gs._acceptance_tickets = {nonce: prior for nonce, prior in gs._acceptance_tickets.items()
                                      if not prior.done.is_set()}
            gs._snapshot_tickets = {nonce: prior for nonce, prior in gs._snapshot_tickets.items()
                                    if not prior.done.is_set()}
            gs._event_tickets = {nonce: prior for nonce, prior in gs._event_tickets.items()
                                 if not prior.done.is_set()}
            operation()
        if ticket.operations:
            self._durability_ticket = ticket
        elif nonce:
            # An old nonce owes only its own record, not unrelated later work.
            with gs._lock:
                self._durability_ticket = gs._transaction_reply_ticket_locked(nonce)
        elif self._route.rsplit('/', 1)[-1] in {'event', 'request', 'transaction', 'act'} or (
                method == 'POST' and (getattr(self, '_credential_body', None) or {}).get('name') == 'act'):
            # Deduplicated replies owe the original write, even though they
            # produce no new operations. Empty polls never wait on storage.
            self._durability_ticket = getattr(ticket, 'predecessor', None)

    def _credential_dispatch(self, method):
        for field in ("_access", "_authorized_slot_snapshot", "_credential_response", "_credential_body", "_reading_archive", "_after_operation", "_durability_ticket", "_dispatch_lease", "_dispatch_handoff"):
            self.__dict__.pop(field, None)
        if not self._request_allowed():
            return
        self._buffer_response = False
        refused_body = 0
        try:
            manager = self.server.slots
            authority = manager.authority
            headers = list(self.headers.items())
            with manager._lock:
                self._access = authority.authorize(method, self.path, headers, audit=False)
                access = self._access
                # Reserve the peer's share before reading a body or waiting on
                # a slot. A slow authenticated upload must not own the pool.
                if not self.server.admit_authorized_request(self.request, access):
                    raise ReservationError(503, 'credential_overloaded')
                action = self._route.rsplit("/", 1)[-1]
                consuming = action in ("action", "command") or (
                    action == "transaction" and "ack" in self._parse_query())
                if method == "GET" and not consuming:
                    if access.slot_id in manager.slots and not access.historical:
                        self._authorized_slot_snapshot = self._resolve_slot()
            if (method == "GET" and not consuming and access.slot_id is not None
                    and not hasattr(self, '_authorized_slot_snapshot')):
                self._authorized_slot_snapshot = self._resolve_slot()
            # Only authorized requests leave the small admission budget.
            self.server.header_complete(self.request)
            if method == "POST":
                if not self._check_post_content_type():
                    return
                body = self._read_json()
                if body is None and self.headers.get("Content-Length", "0") == "0":
                    body = {}
                if body is None:
                    self._respond_error(400, 'invalid_payload', "Expected a JSON object with finite numbers.")
                    return
                self._credential_body = body
            self._buffer_response = True
            policy = self._route_policy(method)
            if policy['gate'] == 'none':
                authority.audit_access(method, self.path, access)
            if method == "GET" and policy['gate'] == 'none':
                self._authorized_GET()
            elif method == 'POST' and access.slot_id is not None and policy['gate'] == 'none':
                # Read-only body lookups and diagnostic facts carry no source
                # sequence; they remain available even during a seal.
                self._shim_source_POST()
            elif access.slot_id is not None:
                # Wait outside metadata lock; authorize again after acquiring the
                # reservation gate so a concurrent free cannot leave stale authority.
                gate = authority.operation_lock(access.slot_id)
                shared = policy['gate'] == 'shared'
                if not gate.acquire(timeout=self.OPERATION_LOCK_TIMEOUT, shared=shared):
                    raise Busy(not_applied=True)
                else:
                    try:
                        self._access = authority.authorize(method, self.path, headers)
                        self._run_slot_operation(method, policy)
                    finally:
                        gate.release(shared=shared)
            else:
                # Global authority operations lock their own metadata. No game I/O
                # runs under the bridge-wide lock, including global reset below.
                if method == "GET":
                    self._authorized_GET()
                else:
                    self._authorized_POST()
            ticket = getattr(self, '_durability_ticket', None)
            if ticket is not None:
                # No slot, delivery, admission or lifetime lock is held here.
                # A timeout is uncertain acceptance, never permission to mint
                # a replacement nonce. The writer continues independently.
                ticket.wait(self.OPERATION_LOCK_TIMEOUT)
            handoff = getattr(self, '_dispatch_handoff', None)
            if handoff is not None:
                gs, nonce, reserved_at = handoff
                # Reserve write capacity before changing attribution. This
                # short memory commit never waits for disk; a queue refusal
                # follows the same undelivered-lease path as the first wait.
                with gs._durability.batch():
                    if not gs.finalize_act_dispatch(nonce, reserved_at):
                        gs.release_undelivered_dispatch(nonce, reserved_at, proved_not_delivered=True)
                        self._respond_json({'command': None})
        except Busy as exc:
            lease = getattr(self, '_dispatch_lease', None)
            if lease is not None:
                lease[0].release_undelivered_dispatch(*lease[1:], proved_not_delivered=True)
            # A lock timeout cannot undo an earlier acceptance of this identity.
            # Recheck after the failed attempt, which may itself have admitted it.
            route, current, _ = self._resolve_slot(load_archive=False)
            kind = (current.request_kind(route, getattr(self, '_credential_body', None),
                                         read=method == 'GET') if current is not None else 'read' if method == 'GET' else 'slotless')
            outcome = AdmissionOutcome.for_exception(kind, exc,
                lifecycle=current.lifecycle if current is not None else SlotLifecycle.OPEN)
            status, refusal = outcome.response()
            self._respond_json(refusal, status=status, error_reason=outcome.reason)
        except GenerationTransitionError as exc:
            route, current, _ = self._resolve_slot()
            kind = current.request_kind(route, getattr(self, '_credential_body', None)) if current is not None else 'slotless'
            outcome = AdmissionOutcome.for_exception(kind, exc)
            status, refusal = outcome.response()
            self._respond_json(refusal, status=status, error_reason=outcome.reason)
        except TransactionJournalError:
            body = getattr(self, '_credential_body', None) or {}
            nonce = body.get('nonce') if body.get('name') == 'act' else None
            self._respond_json(dict(error='Transaction recovery storage is temporarily unavailable.',
                **({'action_nonce': nonce} if isinstance(nonce, str) else {}),
                transaction_state='acceptance_unknown', reason='storage_error', pending=True),
                status=503, error_reason='transaction_storage_unavailable')
        except ReservationError as exc:
            if method == "POST" and not hasattr(self, "_credential_body"):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length > 0:
                    refused_body = min(length, 32 * 1024 * 1024)
                self.close_connection = True
            if method == "POST" and self._route == "/slots/assign" and exc.code == "reservation_credential_required":
                body = getattr(self, "_credential_body", None) or {}
                if not body and self._get_token() and 0 < refused_body <= 16 * 1024:
                    # Stale shims need a token- and launch-scoped diagnostic.
                    # This optional metadata has an absolute small budget and
                    # remains under unauthenticated admission/eviction limits.
                    self._header_reader.deadline = time.monotonic() + .05
                    try:
                        raw = self.rfile.read(refused_body)
                        refused_body -= len(raw)
                        parsed = _json_unicode_scalars(json.loads(raw.decode("utf-8")))
                        if isinstance(parsed, dict):
                            body = parsed
                    except (OSError, ValueError, UnicodeError, RecursionError):
                        pass
                    finally:
                        self._header_reader.deadline = None
                self.server.slots.record_registration_rejection(self.server.slots.authority.registration_digest(list(self.headers.items())),
                    reason=exc.code, message="Reservation is unknown to this bridge; restart through vnflight launch.",
                    game_id=body.get("game_id"), game_pid=body.get("game_pid"),
                    launch_id=body.get("launch_id"), expected_protocol=SHIM_PROTOCOL_VERSION,
                    received_protocol=body.get("shim_protocol_version"), authorized=False)
            if exc.code == 'credential_overloaded':
                self._respond_json(dict(error='credential_overloaded', retryable=True,
                    message='Too many requests from this peer. Retry the same operation identity after outstanding requests finish.'),
                    status=503, error_reason=exc.code)
            elif exc.code in {'slot_closed', 'generation_transition_failed'}:
                route, current, _ = self._resolve_slot()
                kind = current.request_kind(route, getattr(self, '_credential_body', None)) if current is not None else 'slotless'
                lifecycle = SlotLifecycle.CLOSED if exc.code == 'slot_closed' else SlotLifecycle.FAULTED
                outcome = getattr(exc, 'outcome', None) or AdmissionOutcome.blocked(
                    kind, evidence=ApplicationEvidence.REFUSED, lifecycle=lifecycle)
                status, refusal = outcome.response()
                self._respond_json(refusal, status=status, error_reason=outcome.reason)
            elif exc.code in {'reset_scope_changed', 'reset_identity_mismatch'}:
                self._respond_json(dict(error=exc.code, outcome='scope_changed', retryable=False,
                    message='This reset identity cannot be reconciled against the current target. Observe the slot before issuing another reset.'),
                    status=exc.status, error_reason=exc.code)
            else:
                self._respond_json({"error": exc.code, "credential_model": 1,
                "remediation": (exc.detail if exc.detail else
                    "This empty bridge is shutting down. Start or connect to a new bridge."
                    if exc.code == "bridge_closing" else
                    "This reservation has ended and its retained metadata has expired."
                    if exc.code == "reservation_retired" else
                    "This reservation has ended: the game session is closed and has no live controls. "
                    "Its transcript stays readable; launch the game again for a new session."
                    if exc.code == "reservation_ended" else
                    "The bridge could not prepare this game's storage; check that its data "
                    "folder is writable and has space (see the bridge log), then retry."
                    if exc.code == "claim_effect_unavailable" else
                    "Use a provisioned session and role-specific credential; legacy open mode and generic admin tokens are not supported.")}, status=exc.status, error_reason=exc.code)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).exception("Bridge credential dispatch failed")
            # An internal error does not mean the bridge vanished, nor prove
            # that a write was rejected. Keep clients on the nonce lookup path.
            # Before authorization there is no slot to look up.
            route, current, _ = (self._resolve_slot() if hasattr(self, "_access")
                                 else (self._route, None, None))
            if current is not None and current.lifecycle == SlotLifecycle.FAULTED:
                outcome = AdmissionOutcome.for_exception(
                    current.request_kind(route, getattr(self, '_credential_body', None)),
                    exc, lifecycle=current.lifecycle)
                status, refusal = outcome.response()
                self._respond_json(refusal, status=status, error_reason=outcome.reason)
            else:
                self._respond_json({"error": "internal_error",
                    "message": "Bridge handler failed; outcome may be unconfirmed."}, status=500, error_reason="bridge_fault")
        finally:
            self._buffer_response = False
        response = getattr(self, "_credential_response", None)
        if response:
            kind, data, status = response
            if kind == "png":
                self._respond_png(data)
            else:
                self._respond_json(data, status)
        after = getattr(self, '_after_operation', None)
        if after is not None:
            # The event reply was sent; retirement still drains durability.
            # Cleanup cannot rewrite
            # its outcome; failed retirement is retained by the retry scheduler.
            try:
                after()
            except Exception as exc:
                diagnostic('[slots] Deferred retirement failed: {}'.format(exc))
        if refused_body:
            # Publish the refusal before discarding a bounded amount of input.
            # Closing with unread bytes can otherwise replace the 403 with RST.
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
                deadline = time.monotonic() + .25
                while refused_body and time.monotonic() < deadline:
                    self.connection.settimeout(max(.001, deadline - time.monotonic()))
                    chunk = self.rfile.read1(min(refused_body, 65536))
                    if not chunk:
                        break
                    refused_body -= len(chunk)
            except OSError:
                pass

    def do_GET(self):
        self._credential_dispatch("GET")

    def do_POST(self):
        self._credential_dispatch("POST")

    # -- CORS preflight --

    def do_OPTIONS(self) -> None:
        # No CORS approval headers: browser preflights fail, so pages
        # cannot make non-simple cross-origin requests to the bridge.
        if not self._request_allowed():
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- GET routes --

    def _authorized_GET(self) -> None:
        if not self._request_allowed():
            return
        raw_route = self._route
        query = self._parse_query()

        # --- Admin endpoints (no slot prefix) ---

        if raw_route == "/slots":
            if not self._slots_metadata_allowed():
                # Wording keeps the "missing token" marker that clients
                # use to detect token mismatches on /slots reads.
                self._respond_error(
                    403, 'invalid_credential', "Invalid or missing token for this bridge.")
                return
            self._respond_json({"slots": self.server.slots.list_slots()})
            return

        if raw_route == "/status":
            self._respond_json({"status": "ready", "version": __version__,
                "shim_protocol_version": SHIM_PROTOCOL_VERSION})
            return
        if raw_route == "/":
            self._respond_json({"name": "vnflight bridge", "version": __version__, "credential_model": 1,
                "help": "Provision a launcher, create a reservation, then launch its game."})
            return
        if raw_route.startswith("/reservations/"):
            from urllib.parse import unquote
            identity = unquote(raw_route[len("/reservations/"):])
            result = self.server.slots.authority.status(list(self.headers.items()), identity)
            gs = self.server.slots.get(result["slot_id"])
            if gs is not None:
                # process_verified: the reported PID held the registering
                # connection. The launcher adopts no unverified registration.
                result.update(game_pid=gs.game_pid, game_process=gs.game_process,
                              registered_at=gs.registered_at, process_verified=gs.process_verified)
            obligation = self.server.slots.cleanup_obligations.get(identity)
            if obligation is not None:
                result['cleanup'] = obligation
            self._respond_json(result)
            return

        if raw_route == "/registration-rejection":
            # A rejected reservation token is deliberately not a bridge
            # credential, but possession of it proves ownership of this one
            # diagnostic. Never permit tokenless/game-id/PID lookups.
            token = self.server.slots.authority.registration_digest(list(self.headers.items()))
            if not token:
                self._respond_error(403, 'reservation_credential_required', "Registration token required.")
                return
            rejection = self.server.slots.registration_rejection(
                token, game_id=query.get("game_id"), launch_id=query.get("game_launch_id"),
                launch_started_at=query.get("launch_started_at"),
            )
            if rejection is None:
                self._respond_error(403 if self._access.slot_id is None else 404,
                                    'registration_rejection_unavailable', "No registration rejection available for this credential and binding.")
                return
            self._respond_json({"registration_rejection": rejection})
            return

        # --- Slot-scoped endpoints ---

        route, gs, err = self._resolve_slot()
        if gs is None:
            if route.lstrip("/") in ReservationAuthority.ENDED_READS | {"transaction"}:
                self._respond_json({"error": "result_unavailable"}, status=410, error_reason="result_unavailable")
                return
            self._respond_error(400, 'no_registered_game', err or "No game state available.")
            return

        # Slot-scoped GETs carry gameplay data (/state, /transcript,
        # /screenshot) or CONSUME state (/action pops the pending action,
        # /command pops queued commands).  All of them require the slot
        # capability already checked by the role gate. There is no open mode.
        if not self._check_slot_access(gs):
            return

        if route in {"/action", "/command"}:
            if not self._check_shim_protocol():
                return

        archived = getattr(self, "_reading_archive", False)
        if route == "/status":
            diagnostics = self.server._diagnostics.status()
            with gs._lock:
                status_now, closing_seq = gs._closure_barrier_locked(archived)
                resp = {
                    "status": status_now,
                    "version": __version__,
                    "shim_protocol_version": SHIM_PROTOCOL_VERSION,
                    "diagnostics": diagnostics,
                    "end_reason": gs.end_reason,
                    "event_counter": gs.event_counter,
                    "transcript_seq": closing_seq,
                    "game_pid": gs.game_pid,
                    "has_pending_request": not archived and gs.pending_request is not None,
                    "has_pending_command": not archived and bool(gs.pending_commands),
                    "context": gs.current_context,
                    "config": {
                        "auto_advance": gs.auto_advance, "auto_advance_delay": gs.auto_advance_delay,
                        "infer_endings": gs.infer_endings,
                    },
                }
                # Include sticky anomaly flag (not cleared on read).
                if gs.anomaly_flag:
                    resp["anomaly"] = gs.anomaly_flag
            self._respond_json(resp)

        elif route == "/transport":
            self._respond_json(gs.transport_status())

        elif route == "/state":
            try:
                since = int(query.get("since", 0))
                if since < 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._respond_error(400, 'invalid_payload', "since must be a non-negative integer")
                return
            # transcript=none: a status reader skips the transcript.
            if query.get("transcript", "all") not in ("all", "none"):
                self._respond_error(400, 'invalid_payload', "transcript must be all or none")
                return
            state = gs.get_state(since=since, include_transcript=query.get("transcript", "all") == "all")
            if archived:
                state = project_archived_state_response(state)
            self._respond_json(state)

        elif route == "/screen":
            self._respond_json(gs.get_screen_response(archived=archived))

        elif route == "/game_state":
            self._respond_json(dict({"game_state": {}} if archived else gs.get_game_state(include_decision=True),
                                    reservation_ended=archived))

        elif route == "/pending":
            self._respond_json({"pending": None} if archived else gs.get_pending_response())

        elif route == "/transcript":
            last_n = query.get("last")
            try:
                last_n = int(last_n) if last_n else None
                if last_n is not None and last_n < 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._respond_error(400, 'invalid_payload', "last must be a non-negative integer")
                return
            self._respond_json(gs.get_transcript_response(last_n=last_n))

        elif route == "/action":
            request_id = query.get("request_id")
            action = gs.consume_action(request_id=request_id)
            if action is not None:
                self._respond_json({"action": action})
            else:
                self._respond_json({"action": None})

        elif route == "/input-result":
            request_id = query.get("request_id")
            if not request_id:
                self._respond_error(400, 'invalid_payload', "Missing request_id.")
                return
            self._respond_json(gs.get_input_result(request_id, query.get('attempt_id'), archived=archived))

        elif route == "/command":
            cmd = gs.consume_command(defer_handoff=True)
            if cmd is not None:
                with gs._lock:
                    records = gs._act_transactions if cmd.get('name') == 'act' else gs._recent_command_nonces
                    record = records.get(cmd.get('nonce')) or {}
                    self._dispatch_lease = (gs, cmd.get('nonce'), record.get('reserved_at'))
                    if cmd.get('name') == 'act':
                        self._dispatch_handoff = self._dispatch_lease
                self._respond_json({"command": cmd})
            else:
                self._respond_json({"command": None})

        elif route == "/transaction":
            nonce = query.get("action_nonce") or query.get("nonce")
            if not nonce:
                self._respond_error(400, 'invalid_payload', "Missing action_nonce.")
                return
            if "ack" in query:
                try:
                    acknowledged = gs.acknowledge_action_events(nonce, int(query["ack"]))
                except (TypeError, ValueError):
                    self._respond_error(400, 'invalid_payload', "Invalid transaction ack cursor.")
                    return
                if acknowledged == "unknown_nonce":
                    self._respond_error(404, 'unknown_action_nonce', "Unknown action nonce.")
                    return
                if acknowledged != "ok":
                    # Storage failure, not a missing transaction: the drain is
                    # still replayable, so the client must retry, not give up.
                    self._respond_error(
                        503,
                        'transaction_storage_unavailable', "Could not durably record the transaction ack "
                        "(reason: {}).".format(acknowledged),
                    )
                    return
            try:
                transaction = gs.get_action_transaction(nonce, independent="ack" not in query)
            except TransactionJournalError:
                self._respond_error(
                    503, 'transaction_storage_unavailable', "Transaction recovery storage is temporarily unavailable."
                )
                return
            if transaction is None:
                command_name = gs.command_name_for_nonce(nonce)
                if command_name:
                    self._respond_json(dict(
                        reason="nonce_family_mismatch", command=command_name, command_nonce=nonce,
                        error="This is a command nonce, not an action nonce. "
                              "Use the original command tool with command_nonce to observe its result."),
                        status=409, error_reason="nonce_family_mismatch")
                else:
                    self._respond_error(404, 'unknown_action_nonce', "Unknown action nonce.")
            else:
                self._respond_json({"transaction": transaction, "transport": gs.transport_status()})

        elif route == "/context":
            ctx = gs.get_context()
            self._respond_json({"context": ctx})

        elif route == "/inventory":
            with gs._lock:
                snapshot = {"inventory": list(gs.current_inventory), "version": gs.inventory_version}
            self._respond_json(snapshot)

        elif route == "/screenshot":
            snapshot = gs.get_screenshot_snapshot(query.get("capture_id"))
            screenshot = snapshot["screenshot"]
            if screenshot is None:
                self._respond_error(404, 'screenshot_unavailable', "No screenshot available.")
            else:
                accept = self.headers.get("Accept", "")
                if "image/png" in accept:
                    self._respond_png(screenshot)
                else:
                    self._respond_json(snapshot)

        else:
            self._respond_error(404, 'unknown_route', f"Unknown route: {raw_route}")

    # -- POST routes --

    @staticmethod
    def _valid_reset_scope(scope):
        return (isinstance(scope, dict) and set(scope) == {'instance_id', 'reset_generation'}
                and isinstance(scope['instance_id'], str) and bool(scope['instance_id'])
                and type(scope['reset_generation']) is int and scope['reset_generation'] >= 0)

    def _authorized_POST(self) -> None:
        if not self._request_allowed():
            return
        if not self._check_post_content_type():
            return
        raw_route = self._route
        body = self._read_json()
        if body is None and self.headers.get("Content-Length", "0") == "0":
            body = {}
        if body is None:
            self._respond_error(400, 'invalid_payload', "Expected a JSON object with finite numbers.")
            return
        def valid_fields(value, protocol_fields=False):
            if isinstance(value, dict):
                for key, item in value.items():
                    if protocol_fields and key in {"id", "request_id", "nonce", "action_nonce"} and isinstance(item, (list, dict)):
                        return False
                    if protocol_fields and key in {"name", "type", "token"} and item is not None and not isinstance(item, str):
                        return False
                    if protocol_fields and key == "config" and not isinstance(item, dict):
                        return False
                    if protocol_fields and key == "args" and not isinstance(item, dict):
                        return False
                    if protocol_fields and key == "auto_advance_delay":
                        try:
                            if not math.isfinite(float(item)) or float(item) < 0:
                                return False
                        except (ValueError, TypeError, OverflowError):
                            return False
                    if not valid_fields(item, protocol_fields and key in {
                            "config", "playback_config", "pending_request", "game_state"}):
                        return False
            elif isinstance(value, list):
                return all(valid_fields(item) for item in value)
            elif isinstance(value, float) and not math.isfinite(value):
                return False
            return True
        if not valid_fields(body, True):
            self._respond_error(400, 'invalid_payload', "Invalid request field type or non-finite number.")
            return

        # --- Admin endpoints (no slot prefix) ---

        headers = list(self.headers.items())
        authority = self.server.slots.authority
        if raw_route == "/launchers":
            self._respond_json(authority.mint_launcher(headers), 201)
            return
        if raw_route == "/admission":
            # stop --bridge-only closes admission atomically with its final
            # emptiness check (the idle shutdown's rule), and reopens it if
            # the stop then fails.
            # ``stop_id`` names the stop: a repeated close is the same close,
            # and a failed stop never undoes another's.
            stop_id = body.get("stop_id")
            if (set(body) - {"operation", "stop_id"} or body.get("operation") not in ("close", "reopen")
                    or not (stop_id is None or (isinstance(stop_id, str) and 0 < len(stop_id) <= 64))):
                self._respond_error(400, 'invalid_payload', "operation must be close or reopen")
                return
            if body["operation"] == "close":
                with self.server.slots._lock:
                    closed = self.server.slots.is_empty() and authority.close_if_empty(stop_id)
            else:
                authority.reopen(stop_id)
                closed = False
            self._respond_json({"closed": bool(closed)})
            return
        if raw_route == "/launchers/revoke":
            authority.revoke_launcher(headers, body.get("launcher_id"))
            self._respond_ok()
            return
        if raw_route == "/reservations":
            if set(body) != {"game_id", "game_launch_id", "slot_token", "shim_token_hash"}:
                raise ReservationError(400, "invalid_reservation_fields")
            status, result = authority.create(headers, **body)
            self._respond_json(result, status)
            return
        if raw_route.startswith("/reservations/") and raw_route.endswith("/cancel"):
            from urllib.parse import unquote
            identity = unquote(raw_route[len("/reservations/"):-len("/cancel")])
            self._respond_json(authority.cancel(headers, identity))
            return
        if raw_route.startswith('/reservations/') and raw_route.endswith('/cleanup'):
            from urllib.parse import unquote
            identity = unquote(raw_route[len('/reservations/'):-len('/cleanup')])
            # basis "installation": the stopping client's own claim census is
            # uncertain, which this bridge cannot observe; that client
            # releases it after its census proves the exit.
            if (set(body) - {'operation', 'basis'} or 'operation' not in body
                    or body['operation'] not in ('retain', 'verify', 'abandon', 'release')
                    or ('basis' in body and (body['operation'] != 'retain'
                                             or body['basis'] != 'installation'))):
                raise ReservationError(400, 'invalid_cleanup_operation')
            if body['operation'] == 'abandon' and self._access.role != 'admin':
                raise ReservationError(403, 'admin_required')
            record = authority.status(headers, identity, allow_admin=True)
            obligations = self.server.slots.cleanup_obligations
            if body['operation'] == 'retain':
                gs = self.server.slots.get(record['slot_id'])
                obligation = obligations.retain(identity, self.server.bridge_launch_id, record['slot_id'],
                    gs.game_pid if gs is not None else record.get('game_pid'),
                    gs.game_process if gs is not None else None,
                    gs.game_process_lifetime if gs is not None else None,
                    basis=body.get('basis'))
            else:
                try:
                    obligation = obligations.finish(identity, abandon=body['operation'] == 'abandon',
                        live=record['state'] not in ('ended', 'cancelled', 'expired'),
                        owner_release=body['operation'] == 'release')
                except ValueError as exc:
                    raise ReservationError(409, 'cleanup_unverified') from exc
            self._respond_json({'cleanup': obligation})
            if self.server.slots.is_empty():
                _schedule_shutdown(self.server)
            return
        if raw_route == "/slots/assign":
            try:
                result = self.server.slots.claim_registration(headers, body, connection=(
                    self.client_address, self.connection.getsockname()))
                self.server.slots.clear_registration_attempt(
                    self.server.slots.authority.registration_digest(list(self.headers.items())), game_id=body.get("game_id"),
                    game_pid=body.get("game_pid"), launch_id=body.get("launch_id"))
                self._respond_json(result)
            except ReservationError as exc:
                self.server.slots.record_registration_rejection(self.server.slots.authority.registration_digest(list(self.headers.items())),
                    reason=exc.code, message=exc.detail or exc.code, game_id=body.get("game_id"),
                    game_pid=body.get("game_pid"), launch_id=body.get("launch_id"),
                    expected_protocol=SHIM_PROTOCOL_VERSION, received_protocol=body.get("shim_protocol_version"),
                    retry_mode=body.get("registration_retry_mode"),
                    retry_until=body.get("registration_retry_until"),
                    first_rejected_at=body.get("registration_first_rejected_at"))
                if exc.code == "shim_protocol_mismatch":
                    self._respond_json({"error": exc.code, "reason": exc.code,
                        "expected": SHIM_PROTOCOL_VERSION,
                        "received": self.server.slots._registration_value(body.get("shim_protocol_version")),
                        "remediation": "Run install-shim for this game, then restart it."}, status=409, error_reason="shim_protocol_mismatch")
                    return
                raise
            return
        if raw_route.startswith("/slots/free/"):
            slot_id = self._access.slot_id
            def release(_):
                if self.server.slots.get(slot_id) is not None:
                    ok, error = self.server.slots.free_with_status(slot_id)
                    if not ok:
                        if error == 'reservation_busy':
                            raise Busy(not_applied=True)
                        if error == 'generation_transition_failed':
                            raise GenerationTransitionError(error)
                        raise OSError("archive_unavailable")
            self._respond_json(authority.end(headers, slot_id, effect=release, audit=False))
            if self.server.slots.is_empty():
                _schedule_shutdown(self.server)
            return

        # Global reset (no slot prefix) — admin only.
        if raw_route == "/reset":
            if not self._check_shim_protocol():
                return
            if not self._check_admin():
                return
            request_id = body.get('request_id') if body.get('origin') == 'client' else None
            if body.get('origin') == 'client' and (not isinstance(request_id, str) or not 0 < len(request_id) <= 128):
                self._respond_error(400, 'invalid_payload', 'Client reset requires a request_id (1-128 characters).')
                return
            targets = body.get('issued_against') if request_id is not None else None
            if request_id is not None and (not isinstance(targets, dict) or any(
                    not key.isascii() or not key.isdecimal() or key.startswith("0")
                    or not self._valid_reset_scope(scope) for key, scope in targets.items())):
                self._respond_error(400, 'invalid_payload', 'Reset requires the observed scope of each target slot.')
                return
            # Parse every key before touching a slot. The canonical spelling
            # must identify the same scope when the operation is applied.
            try:
                ids = [int(key) for key in targets] if targets is not None else None
            except ValueError:
                self._respond_error(400, 'invalid_payload', 'Invalid reset slot number.')
                return
            with self.server.slots._lock:
                slots = (list(self.server.slots.slots.items()) if ids is None else
                         [(sid, self.server.slots.slots.get(sid)) for sid in ids])
            results = []
            for slot_id, gs in slots:
                receipt = {}
                if gs is None:
                    results.append(dict(slot_id=slot_id, outcome='retired'))
                    continue
                try:
                    with authority.operation_lock(slot_id):
                        if self.server.slots.get(slot_id) is not gs:
                            result = 'retired'
                        else:
                            result = ('retired' if gs._sealed_transactions is not None else
                                      'reset' if gs.reset(request_id=request_id,
                                          issued_against=targets[str(slot_id)] if targets is not None else None,
                                          receipt=receipt) else 'persistence_failed')
                            if result == 'reset':
                                result = receipt['outcome']
                except Busy as exc:
                    classification = gs.request_kind('/reset', body)
                    blocked = AdmissionOutcome.for_exception(classification, exc,
                                                       lifecycle=gs.lifecycle)
                    result = ('retired' if blocked.reason == 'slot_closed' else
                              'generation_transition_failed' if blocked.retry == 'never' else
                              'busy' if blocked.applied == 'no' else 'unconfirmed')
                except ReservationError as exc:
                    result = exc.code
                except Exception as exc:
                    blocked = AdmissionOutcome.for_exception(gs.request_kind('/reset', body), exc,
                                                               lifecycle=gs.lifecycle)
                    result = ('generation_transition_failed' if blocked.reason == 'generation_transition_failed'
                              else 'unconfirmed')
                with gs._lock:
                    pending = (gs._generation_fence is not None and gs._generation_fence.kind == 'reset'
                               and gs._generation_fence.record.get('reset_request_id') == request_id)
                if pending and result not in ('reset', 'retired', 'generation_transition_failed', 'reset_identity_mismatch', 'reset_scope_changed'):
                    result = 'unconfirmed'
                slot_result = dict(slot_id=slot_id, outcome='scope_changed' if result in (
                    'reset_identity_mismatch', 'reset_scope_changed') else result)
                if slot_result['outcome'] == 'scope_changed':
                    slot_result['reason'] = result
                if result in ('reset', 'already_applied'):
                    slot_result.update(receipt)
                if pending:
                    slot_result['pending'] = True
                results.append(slot_result)
            summary = summarize_reset(results)
            status, reason = summary.pop('status'), summary.pop('error_reason')
            self._respond_json(dict(summary, slots=results), status=status, error_reason=reason)
            return

        # --- Slot-scoped endpoints ---

        if body is None and raw_route not in ("/reset",):
            # Check if it's a slot-prefixed reset.
            _, route_check, _ = self._resolve_slot()
            if route_check != "/reset":
                self._respond_error(400, 'invalid_payload', "Invalid or missing JSON body.")
                return

        if raw_route == "/inventory":
            self._respond_error(
                400,
                'invalid_payload', "Inventory updates require an explicit slot prefix.",
            )
            return

        route, gs, err = self._resolve_slot()
        if gs is None:
            if route.lstrip('/') in ReservationAuthority.SLOT_BODY_READS:
                self._respond_error(410, 'result_unavailable', 'Retained command result is unavailable.')
                return
            self._respond_error(400, 'no_registered_game', err or "No game state available.")
            return

        # Token check for slot writes.  /event and /request (shim pushes)
        # are gated too: a forged POST /event with type=process_exiting frees
        # the slot, and forged /request events poison the transcript.
        # The shim authenticates with the token handed to the game
        # process via the VNFLIGHT_SHIM_TOKEN environment variable. Agent slot secrets cannot publish shim effects.
        _GATED_ROUTES = {"/act", "/command", "/command-result", "/visual-history", "/config", "/inventory",
                         "/reset", "/event", "/request", "/transport", "/transport/retry"}
        if route in _GATED_ROUTES:
            if not self._check_slot_access(gs):
                return
        if route in {"/event", "/request", "/reset", "/transport"}:
            if not self._check_shim_protocol():
                return

        if route == '/visual-history':
            try:
                if (set(body) - {'after', 'limit', 'images', 'automatic', 'eligibility', 'status_only', 'view'}
                        or len(json.dumps(body).encode('utf-8')) > 2 * 1024 * 1024
                        or type(body.get('automatic', False)) is not bool):
                    raise ValueError('Invalid visual history request')
                history = gs.get_visual_history(**body)
            except ValueError as exc:
                self._respond_error(400, 'invalid_payload', str(exc))
                return
            self._respond_json(history)
            return

        if route == '/command-result':
            success, message, ack = gs.observe_command_result(body)
            self._respond_json(ack if success else {"error": message, **ack},
                               status=200 if success else 409,
                               error_reason=None if success
                               else 'result_unavailable' if ack.get('reason') in TERMINAL_UNKNOWN_COMMAND_REASONS
                               else 'command_rejected')
            return

        if route == "/transport":
            try:
                self._respond_json(gs.transport_status(body, check_instance=True))
            except ReservationError:
                raise
            except ValueError as exc:
                self._respond_error(400, 'invalid_transport_report', str(exc))
            return

        if route == "/transport/retry":
            result = gs.retry_transport(str(body.get("suspension_id") or ""))
            self._respond_json(result, status=409 if result.get("error") else 200, error_reason="transport_recovery_refused")
            return

        if route in {"/act", "/command"}:
            transport = gs.transport_status()
            if transport_health(transport)["blocks_commands"] and gs.request_kind(route, body) != 'replay':
                self._respond_json({"success": False,
                    "delivery": DELIVERY_NOT_SENT, "execution_applied": False, "accepted": False,
                    "error": transport_health(transport)["message"],
                    "reason": "shim_transport_" + transport["state"], "transport": transport}, status=409,
                    error_reason="shim_transport_" + transport["state"])
                return

        if route == "/event":
            from .shim_schema import shim_payload_error
            error = shim_payload_error(body)
            if error:
                self._respond_error(400, 'invalid_payload', error)
                return
            try:
                seq = gs.push_event(body)  # type: ignore[arg-type]
            except TransactionJournalError as exc:
                # No event acknowledgment: preserve the source occurrence until
                # the journal can accept it again, even after a long outage.
                # The failed flush already recorded the OS cause; this wrapper
                # ("backlog is full") must not overwrite it.
                gs._note_journal_failure(exc.__cause__ if isinstance(exc.__cause__, OSError) else None)
                self._respond_json({"error": "event_journal_unavailable",
                    "message": str(exc), "error_class": "retry",
                    "retryable": True}, status=503, error_reason="event_journal_unavailable")
                return
            except ValueError as exc:
                self._respond_error(400, 'invalid_payload', str(exc))
                return
            if seq is None:
                self._respond_error(409, 'slot_closed', "Slot is closed.")
                return
            self._respond_json({"seq": seq})

            if (body and body.get("type") in ("process_exiting", "process_gone")
                    and self._route_policy('POST').get('after_response') == 'stream_closed'):
                self._after_operation = lambda: self._after_stream_closed(gs, body)

        elif route == "/request":
            from .shim_schema import shim_payload_error
            error = shim_payload_error(body)
            if error:
                self._respond_error(400, 'invalid_payload', error)
                return
            if gs.set_pending_request(body):  # type: ignore[arg-type]
                self._respond_ok("Request registered.")
            else:
                self._respond_error(409, 'slot_closed', "Slot is closed.")

        elif route == "/act":
            success, message = gs.submit_action(body)  # type: ignore[arg-type]
            if success:
                outcome = gs.get_input_result(body["request_id"])
                self._respond_json({**outcome, "message": message,
                                    "ok": True, "accepted": True,
                                    "confirmed": outcome["status"] == "resolved",
                                    "success": outcome["status"] == "resolved"})
            elif message == _UNSUPPORTED_LEGACY_ACTION:
                self._respond_json({"error": message, "success": False,
                                    "reason": "unsupported_legacy_action"}, status=400, error_reason="unsupported_legacy_action")
            elif message == INPUT_PROMPT_CHANGED:
                self._respond_json(input_prompt_changed_refusal(), status=409, error_reason="input_conflict")
            else:
                self._respond_error(409, 'input_conflict', message)

        elif route == "/command":
            success, message, ack = gs.submit_command_with_ack(body)  # type: ignore[arg-type]
            if success:
                self._respond_json({
                    "status": "accepted", "message": message, **ack,
                })
            else:
                # 503 when recovery storage is the problem (retry the same
                # nonce), 409 for a state conflict the caller can wait out or
                # must resolve — a full queue, a stale generation, a closed
                # slot, another act still in flight — and 400 only for a
                # malformed command.  action_in_flight is a conflict, not a
                # client error: the request is well-formed and becomes valid
                # once the prior transaction settles.  client.py treats 400 and
                # 409 identically (no retry, return the body), so the change is
                # transparent to it.
                if ack.get("reason") in {"persistence_error", "storage_error"}:
                    status = 503
                elif (
                    ack.get("reason") in {
                        "queue_full", "load_presentation_pending", "back_timeline_superseded",
                        "stale_generation", "slot_closed", "stream_closed", "action_in_flight",
                        "stale_surface", "admission_revoked_before_dispatch",
                        "stale_game_instance", "load_superseded", "load_superseded_before_dispatch",
                        "load_already_applied",
                        "act_retry_payload_mismatch", "command_retry_identity_unavailable",
                        "command_result_unavailable",
                        "nonce_family_mismatch",
                    }
                ):
                    status = 409
                else:
                    status = 400
                # A retired command's outcome cannot be read again: not a
                # repairable rejection beside retry_safe=False.
                self._respond_json({"error": message, **ack}, status=status,
                    error_reason="command_storage_unavailable" if ack.get("reason") in {
                        "persistence_error", "storage_error"}
                    else "result_unavailable" if ack.get("reason") in TERMINAL_UNKNOWN_COMMAND_REASONS
                    else "command_rejected")

        elif route == "/config":
            if body:
                config = body.get("config", {})
                if "auto_advance" in config and type(config["auto_advance"]) is not bool:
                    self._respond_error(400, 'invalid_payload', "auto_advance must be a boolean.")
                    return
                if "infer_endings" in config and not (config["infer_endings"] is None
                                                      or type(config["infer_endings"]) is bool):
                    self._respond_error(400, 'invalid_payload', "infer_endings must be a boolean or null.")
                    return
                updated_config = gs.update_config(config)
                if updated_config is None:
                    self._respond_error(409, 'slot_closed', "Slot is closed.")
                    return
                self._respond_json(
                    {
                        "status": "accepted",
                        "config": updated_config,
                    }
                )
            else:
                self._respond_json(
                    {
                        "status": "ok",
                        "config": {
                            "auto_advance": gs.auto_advance,
                            "auto_advance_delay": gs.auto_advance_delay,
                            "infer_endings": gs.infer_endings,
                        },
                    }
                )

        elif route == "/reset":
            if self._access.role != 'shim' and any(key in body for key in (
                    '_shim_instance', '_source_id', '_source_seq', 'cause_nonce', 'carry_story',
                        'keep_history')):
                self._respond_error(403, 'shim_credential_required', 'Shim reset evidence requires the shim credential.')
                return
            cause_nonce = body.get("cause_nonce") if isinstance(body, dict) else None
            source = body if isinstance(body, dict) and '_shim_instance' in body else None
            request_id = body.get('request_id') if body.get('origin') == 'client' else None
            scope = body.get('issued_against') if request_id is not None else None
            if request_id is not None and not self._valid_reset_scope(scope):
                self._respond_error(400, 'invalid_payload', 'Reset requires the observed instance and generation.')
                return
            receipt = {}
            if gs.reset(cause_nonce=cause_nonce if isinstance(cause_nonce, str) else None, source=source,
                        request_id=request_id, issued_against=scope, receipt=receipt):
                self._respond_json(dict(ok=True, **receipt,
                    message='Reset already applied; no new reset performed.' if receipt.get('deduplicated') else 'State reset.'))
            elif gs._generation_fence is not None:
                if gs.lifecycle == SlotLifecycle.FAULTED:
                    raise ReservationError(409, 'generation_transition_failed')
                self._respond_json(dict(error='generation_commit_pending', retryable=True,
                    outcome='unconfirmed', pending=True,
                    message='Reset commit is pending; the same reset will retry automatically.'),
                    status=503, error_reason='generation_commit_pending')
            elif gs.lifecycle == SlotLifecycle.CLOSED:
                self._respond_error(409, 'slot_closed', "Slot is closed.")
            else:
                status, refusal = write_refusal("reset_storage_unavailable")
                self._respond_json(refusal, status=status, error_reason="reset_storage_unavailable")

        elif route == "/inventory":
            self._respond_error(410, 'inventory_writes_retired', "Inventory writes are retired. Adapter inventory_modify commands require the local operator debug marker.")

        else:
            self._respond_error(404, 'unknown_route', f"Unknown route: {raw_route}")


# ---------------------------------------------------------------------------
# Threaded HTTP Server
# ---------------------------------------------------------------------------


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """An HTTP server that handles each request in a new thread."""
    request_queue_size = 128

    def __init__(self, address, handler, *, manager=None, manager_factory=None,
                 bridge_launch_id=None, keep_alive=None, creator_process=None):
        if manager is not None and manager_factory is not None:
            raise ValueError("Supply a manager or a manager factory, not both")
        self.slots = None
        self._request_slots = threading.BoundedSemaphore(64)
        self._header_lock = threading.Lock()
        self._header_connections = {}
        self._header_limit = 16
        self._credential_limit = 8
        self._credential_requests = {}
        self._credential_counts = {}
        self._overload_connections = {}
        self._closed = threading.Event()
        self._serving = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._shutdown_deadline = None
        self._creator_process = creator_process
        self._creator_gone = False
        self._diagnostics = DiagnosticLog(start=False)
        self._access_log = self._diagnostics.queue
        self._access_log_thread = self._diagnostics.thread
        self._access_log_shutdown = None
        self.shutdown_grace_seconds = 10.0
        self.bridge_launch_id = (bridge_launch_id or os.environ.get("VNFLIGHT_BRIDGE_LAUNCH_ID")
                                 or secrets.token_hex(24))
        self.keep_alive = (os.environ.get("VNFLIGHT_KEEP_ALIVE") == "1"
                           if keep_alive is None else bool(keep_alive))
        self.allowed_hosts = set()
        host, port = address[:2]
        credential_bridge_url("http://{}:{}".format("[{}]".format(host) if ":" in host else host, port or 1))
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)
        try:
            self.slots = (manager if manager is not None else
                          manager_factory(self.server_address) if manager_factory is not None else
                          SlotManager(load_archives=False))
            self.slots.activate_credentials(self.bridge_launch_id)
            self._diagnostics.thread.start()
            self._journal_retry_thread = threading.Thread(
                target=self._retry_journals, name="bridge-journal-retry", daemon=True)
            self._journal_retry_thread.start()
            self._lifecycle_thread = threading.Thread(
                target=self._watch_lifecycle, name="bridge-lifecycle", daemon=True)
            self._lifecycle_thread.start()
        except BaseException:
            self.server_close()
            raise

    @property
    def _access_log_dropped(self):
        return self._diagnostics.status()['dropped']

    def log(self, message):
        self._diagnostics.log(message)

    def serve_forever(self, poll_interval=.5):
        self._serving.set()
        try:
            return super().serve_forever(poll_interval)
        finally:
            self._serving.clear()

    def schedule_idle_shutdown(self):
        # Repeated empty notifications share one deadline and one watcher thread.
        with self._lifecycle_lock:
            if self._shutdown_deadline is None:
                self._shutdown_deadline = time.monotonic() + self.shutdown_grace_seconds

    def _watch_lifecycle(self):
        next_creator_check = 0.0
        while not self._closed.wait(.05):
            now = time.monotonic()
            if self._creator_process is not None and not self._creator_gone and now >= next_creator_check:
                next_creator_check = now + 1.0
                try:
                    self._creator_gone = owned_process_state(self._creator_process) == "dead"
                except Exception:
                    pass  # An unavailable identity query cannot prove death.
            if self._creator_gone:
                self.schedule_idle_shutdown()
            with self._lifecycle_lock:
                if self._shutdown_deadline is None or now < self._shutdown_deadline:
                    continue
                if not self._serving.is_set():
                    continue
                self._shutdown_deadline = None
            # Reservation admission uses this same manager lock. Closing the
            # authority prevents a new launch between this check and shutdown.
            with self.slots._lock:
                stop = self.slots.is_empty() and self.slots.authority.close_if_empty()
            if stop:
                diagnostic("[slots] Empty bridge lifecycle ended — shutting down.")
                self.shutdown()
                return

    def _retry_journals(self):
        # Do not do filesystem I/O in the HTTP accept loop. Each live slot's
        # existing journal/snapshot locks serialize this with request writers.
        diagnostic_after = {}
        def failed(owner, error):
            key = (id(owner), type(error))
            now = time.monotonic()
            if now >= diagnostic_after.get(key, 0):
                diagnostic_after[key] = now + 30.0
                self.log('Journal retry failed ({}): {}'.format(type(error).__name__, error))
        while not self._closed.wait(.25):
            with self.slots._lock:
                states = list(self.slots.slots.values())
            owners = {id(self.slots)} | {id(state) for state in states}
            diagnostic_after = {key: after for key, after in diagnostic_after.items()
                                if key[0] in owners}
            for state in states:
                if self._closed.is_set():
                    return
                try:
                    state.retry_journal()
                except Busy:
                    continue
                except OSError as error:
                    state._note_journal_failure(error)
                except Exception as error:
                    # Domain failures and a broken optional task must not stop
                    # retries, terminal frees, or shutdown for every other slot.
                    state._note_journal_failure()
                    failed(state, error)
            try:
                if self.slots.retry_terminal_frees() and self.slots.is_empty():
                    _schedule_shutdown(self)
            except Busy:
                pass
            except Exception as error:
                failed(self.slots, error)

    def header_complete(self, request):
        with self._header_lock:
            self._header_connections.pop(request, None)

    def admit_authorized_request(self, request, access):
        # Authorization supplies the binding; aliases and query strings cannot
        # mint new budgets. Agent and shim retain separate shares. Slotless
        # public, operator and launcher requests each share their role's budget.
        key = (access.role, access.bridge_launch_id,
               access.game_launch_id if access.role in {'slot', 'shim'} else None)
        with self._header_lock:
            if request in self._credential_requests:
                return self._credential_requests[request] == key
            count = self._credential_counts.get(key, 0)
            if count >= self._credential_limit:
                return False
            self._credential_requests[request] = key
            self._credential_counts[key] = count + 1
            self._header_connections.pop(request, None)
            return True

    def release_request_budget(self, request):
        with self._header_lock:
            self._header_connections.pop(request, None)
            key = self._credential_requests.pop(request, None)
            if key is not None:
                remaining = self._credential_counts[key] - 1
                if remaining:
                    self._credential_counts[key] = remaining
                else:
                    del self._credential_counts[key]

    def refuse_overloaded_connection(self, request):
        # A tiny, non-blocking response needs neither a worker nor a parsed
        # request. It contains no route/credential data and grants no CORS access.
        body = json.dumps(bridge_error_payload(dict(error='bridge_overloaded', retryable=True,
            message='Bridge workers are busy. Retry the same operation identity.'),
            'bridge_overloaded')).encode('ascii')
        response = (b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n'
            b'Content-Type: application/json\r\nRetry-After: 1\r\nContent-Length: '
            + str(len(body)).encode('ascii') + b'\r\n\r\n' + body)
        try:
            request.setblocking(False)
            request.sendall(response)
            request.shutdown(socket.SHUT_WR)
        except OSError:
            self.shutdown_request(request)
            return  # A saturated/closed socket cannot stall the accept loop.
        # A close with unread request bytes can erase the reply with TCP RST.
        # Drain without workers or blocking the accept loop; retain at most one
        # header budget of sockets, each for a short bounded grace period.
        with self._header_lock:
            oldest = None
            if len(self._overload_connections) >= self._header_limit:
                oldest = next(iter(self._overload_connections))
                self._overload_connections.pop(oldest)
            self._overload_connections[request] = time.monotonic() + .25
        if oldest is not None:
            self.shutdown_request(oldest)

    def service_actions(self):
        super().service_actions()
        with self._header_lock:
            pending = list(self._overload_connections.items())
        for request, deadline in pending:
            done = time.monotonic() >= deadline
            try:
                # Read a bounded chunk per accept-loop turn, even if the peer
                # keeps sending. No body is parsed or dispatched here.
                done = not request.recv(65536) or done
            except BlockingIOError:
                pass
            except OSError:
                done = True
            if done:
                with self._header_lock:
                    self._overload_connections.pop(request, None)
                self.shutdown_request(request)

    def process_request(self, request, client_address):
        # Unauthenticated connections have a smaller, oldest-first eviction budget.
        # Keep refused bodies here too; neither slow headers nor uploads may
        # monopolize the pool used by authenticated work.
        with self._header_lock:
            oldest = None
            if len(self._header_connections) >= self._header_limit:
                oldest = next(iter(self._header_connections))
                self._header_connections.pop(oldest)
            self._header_connections[request] = None
        if oldest is not None:
            try:
                oldest.shutdown(socket.SHUT_RDWR)
                oldest.close()
            except OSError:
                pass
        # Never block the accept loop on a worker or an overload response.
        if not self._request_slots.acquire(blocking=False):
            self.header_complete(request)
            self.refuse_overloaded_connection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.header_complete(request)
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.release_request_budget(request)
            self._request_slots.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], _HeaderConnectionEvicted):
            return
        super().handle_error(request, client_address)

    def server_close(self):
        self._closed.set()
        with self._header_lock:
            overloaded = list(self._overload_connections)
            self._overload_connections.clear()
        for request in overloaded:
            self.shutdown_request(request)
        lifecycle_thread = getattr(self, "_lifecycle_thread", None)
        if lifecycle_thread is not None and lifecycle_thread is not threading.current_thread():
            lifecycle_thread.join(timeout=1.0)
        self._access_log_shutdown = self._diagnostics.close()
        if any(self._access_log_shutdown.values()):
            diagnostic('[bridge] Diagnostic shutdown: {} pending, {} dropped.'.format(
                self._access_log_shutdown['pending'], self._access_log_shutdown['dropped']))
        retry_thread = getattr(self, "_journal_retry_thread", None)
        if retry_thread is not None and retry_thread is not threading.current_thread():
            retry_thread.join(timeout=1.0)
        try:
            if self.slots is not None:
                self.slots.stop_pid_watchdog()
                with self.slots._lock:
                    active = list({id(state): state for state in (
                        list(self.slots.slots.values()) + list(self.slots.transaction_archives.values()))}.values())
                shutdown_deadline = time.monotonic() + 5.0
                for state in active:
                    try:
                        pending = state._durability.close(timeout=max(0.0, shutdown_deadline - time.monotonic()))
                        if pending:
                            diagnostic('[bridge] Shutdown with {} unacknowledged write batches.'.format(pending))
                        try:
                            if not pending:
                                state._flush_log()
                        finally:
                            state._close_log()
                    except Busy:
                        diagnostic('[bridge] Log writer still busy at shutdown; continuing cleanup.')
                    except Exception as exc:
                        diagnostic('[bridge] Slot writer cleanup failed: {}; continuing cleanup.'.format(exc))
        finally:
            super().server_close()

    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        # Windows SO_REUSEADDR permits a second listener on the same endpoint;
        # endpoint ownership also protects the bridge's durable storage.
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()
    daemon_threads = True
    verbose: bool = False
    # Extra hostnames accepted in the Host header (beyond localhost
    # names and IP literals).  Populated from the bind host and the
    # VNFLIGHT_ALLOWED_HOSTS environment variable (comma-separated).
    allowed_hosts: set[str]


def _extra_allowed_hosts(bind_host: str) -> set[str]:
    hosts = set()
    if bind_host and bind_host not in ("0.0.0.0", "::"):
        hosts.add(bind_host.lower())
    env_hosts = os.environ.get("VNFLIGHT_ALLOWED_HOSTS", "")
    for h in env_hosts.split(","):
        h = h.strip().lower()
        if h:
            hosts.add(h)
    return hosts


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def run_bridge_server(host: str = "127.0.0.1", port: int = 8385, verbose: bool = True,
                      max_slots: int = 16, admin_token: str | None = None,
                      require_token: bool = False) -> str:
    """Start the bridge server. Returns the admin token."""
    admin_token = admin_token or os.environ.get("VNFLIGHT_ADMIN_TOKEN") or secrets.token_urlsafe(32)
    if "VNFLIGHT_TOKEN" in os.environ:
        raise ValueError("VNFLIGHT_TOKEN is retired; use VNFLIGHT_ADMIN_TOKEN for bridge startup")
    def manager_factory(address):
        # Called only after bind: a duplicate endpoint must not touch its journals.
        endpoint = f"{address[0].replace(':', '_')}-{address[1]}"
        from .lib import user_data_dir
        storage_dir = os.path.join(user_data_dir(), "bridge", "logs", "endpoints", endpoint)
        if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") == "1":
            # One owned private incarnation, never a reusable per-port store.
            identity = os.environ.get("VNFLIGHT_BRIDGE_LAUNCH_ID", "")
            if not identity or any(c not in '0123456789abcdef' for c in identity):
                raise ValueError('Private bridge requires a generated launch identity')
            storage_dir = os.path.join(user_data_dir(), "bridge", "private", identity)
        return SlotManager(max_slots=max_slots, admin_token=admin_token,
                           require_token=require_token, storage_dir=storage_dir)
    creator_process = None
    if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") == "1":
        from .process_ownership import _valid_owned_record
        creator_process = json.loads(os.environ.get("VNFLIGHT_BRIDGE_CREATOR", "null"))
        if creator_process is not None and not _valid_owned_record(creator_process, persisted=True):
            raise ValueError("Private bridge creator identity is invalid")
    server = ThreadedHTTPServer((host, port), BridgeHandler, manager_factory=manager_factory,
                               creator_process=creator_process)
    slots = server.slots
    server.verbose = verbose
    server.allowed_hosts = _extra_allowed_hosts(host)

    try:
        if os.environ.get("VNFLIGHT_PRIVATE_BRIDGE") != "1":
            from .session_runtime import persist_operator_bridge
            from .credentials import CredentialBinding
            from .lib import user_data_dir
            bind_host, bind_port = server.server_address[:2]
            url_host = "[{}]".format(bind_host) if ":" in bind_host else bind_host
            persist_operator_bridge(user_data_dir(), CredentialBinding(
                "http://{}:{}".format(url_host, bind_port), server.bridge_launch_id), slots.admin_token,
                archive_scope=slots.enable_session_retention())
        diagnostic("vnflight bridge {}: credential model 1, loopback {}:{}".format(__version__, host, server.server_address[1]))

        slots.start_pid_watchdog(interval=10.0, on_empty=lambda: _schedule_shutdown(server))
    except BaseException:
        server.server_close()
        raise

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        diagnostic("\nShutting down bridge server...")
        server.shutdown()
        diagnostic("Goodbye!")
    finally:
        server.server_close()
    return slots.admin_token

from .bridge import _UNSUPPORTED_LEGACY_ACTION
from .slot_manager import SlotManager
