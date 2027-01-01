"""vnflight bridge client library.

Core HTTP client for communicating with the vnflight bridge server.
Used by the vnflight CLI, the MCP server and custom integrations.
"""

from __future__ import annotations

from functools import wraps
from typing import Set

from .reset_outcomes import summarize_reset
from .call_scope import cancellation_requested, observation_superseded
from .action_outcome import (DELIVERY_NOT_SENT, DELIVERY_UNKNOWN, applied_superseded_load, bridge_outage_refusal,
                             load_superseded_result, refusal, reservation_ended_refusal,
                             transport_timeout_before_submission)
from .decision import (DecisionRef, decision_change, decision_interactions, interaction_fingerprint)
from .process_ownership import pid_state
from .presented_table import (clear_binding, clear_table, decisions_equivalent, forget_shown_decision,
                              poll_unpublished, presented_input_prompt, private_read,
                              publish_polled_input, read_table, record_direct_input)

import json
import http.client
import io
import os
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable, Optional

from .credentials import Credential, CredentialRole, CredentialError, credential_bridge_url
from .action_surface import screen_signature
from .delivery_ownership import (
    ActionDeliveryOwnership, _event_seq, _VISIBLE_STORY_EVENT_TYPES, retired_receipt_delivery_key,
    row_shown_in_story_order, stream_drained,
)
from .lifecycle import has_actionable_screen_buttons
from .shim_schema import (
    transport_health, retryable_write_refusal, SHIM_PROTOCOL_VERSION, SHIM_READ_COMMANDS,
)
from .client_decisions import (
    ENGINE_FLOOR_MESSAGE, HELD_LINE_QUIET_SECONDS, PERSISTED_ACTION_RETIREMENTS,
    RESERVATION_PENDING_MESSAGE, STATUS_ONLY, UNCONFIRMED_ACTION_RETIREMENTS, UnreadableState,
    WaitResult, _AUTO_ACTION_NONCE_MAX_AGE_SECONDS, _AUTO_ACTION_NONCE_UNKNOWN_STREAK,
    _CommandSubmission, _DYNAMIC_SLOT_PREFIX, _LIVE_SLOT_STATUSES,
    _SCOPED_DRAIN_EXTEND_SECONDS, _SINGLE_CONTINUE_DEADLINE_MARGIN,
    _SINGLE_CONTINUE_PENDING_GRACE, _bridge_rejection, _bridge_url_is_local,
    _command_observation_unavailable, _decode_bridge_json, _ended_command_result,
    _game_ids_match, _is_dynamic_slot_selector, _is_single_continue_pending, _load_in_progress,
    _load_redelivery, _load_retry_payload_matches, _normalized_game_id_collision,
    _nvl_continue_signature, _only_playback_shortcuts, _project_actionable_items, SHOWN_CONTROLS_KEPT, still_shown_controls,
    _read_through_screen_decision,
    _save_preflight_refusal, _screen_read_caught_up, _sole_option_auto_advancing, _superseded_reply,
    _timeline_history_row, _transcript_starts_after, _unconfirmed_check,
    actionable_snapshots_equivalent, actionable_state_snapshot, build_compact_drag_claim,
    build_input_unavailable_reply, build_load_pending_result, build_transcript_gap_notices,
    live_input_prompt,
    build_unresolved_action_view, classify_transaction_poll_error, client_notice,
    command_continuation_metadata, command_receipt_watches, command_replay_pins, compute_anomaly_key,
    compute_late_command_receipt_tags, compute_poll_backoff_delay, compute_receipt_source_window,
    compute_reset_gap_bounds, compute_seen_events_cursor, compute_unread_transcript_gap,
    decide_act_preflight, decide_act_submission_outcome, decide_input_poll_outcome,
    decide_instance_rebind, decide_load_command_preflight, decide_load_readiness_step,
    decide_new_input_preflight, drag_fingerprint_hash, filter_rendered_action_receipt_events,
    hold_back_unprefetched_receipt, input_continuation_metadata, load_superseded_after_seq,
    normalize_bridge_url, partition_ordinary_action_events, partition_rendered_action_prefetch,
    recover_command_exception, reservation_busy_reply, reset_read_position, select_input_request_id,
    should_prefetch_during_command_wait, should_renew_applied_action_age, state_read_error_payload,
    story_ordered, story_read_failure_text, transcript_gap, update_command_receipt_watches,
    validate_act_arguments, validate_cached_act_command, validate_uncertain_act_resubmission,
)


def _below_engine_floor(client):
    """Only the launch that established the engine floor may report it."""
    runtime = getattr(client, "session_runtime", None)
    binding = getattr(getattr(client, "credential", None), "binding", None)
    identity = getattr(binding, "game_launch_id", None)
    reservations = getattr(runtime, "document", {}).get("reservations", {})
    return bool(identity and reservations.get(identity, {}).get("older_engine") is True)


def unclaimed_reservation_error(client):
    if _below_engine_floor(client):
        return {"error": "The game has not registered. " + ENGINE_FLOOR_MESSAGE,
                "reason": "unsupported_engine", "retry_safe": False, "http_status": 409}
    return {"error": RESERVATION_PENDING_MESSAGE, "reason": "reservation_pending",
            "retry_safe": True, "http_status": 409}


def _local_pid_alive(pid: Any) -> bool | None:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    return {"alive": True, "dead": False, "unknown": None}[pid_state(pid)]


def action_requires_observation(client, nonce):
    """A local retry failure cannot disprove a previously submitted identity."""
    return bool(nonce) and (
        nonce in getattr(client, '_uncertain_act_commands', {})
        or nonce in getattr(client, '_active_action_nonces', ())
        or getattr(client, '_auto_action_nonce_retired', {}).get(nonce)
        in UNCONFIRMED_ACTION_RETIREMENTS)


def preserve_prefetched_events(client: Any, events: list[dict]) -> None:
    """Return observed non-command events to the next poll() consumer."""
    if not events:
        return
    ActionDeliveryOwnership._restore_held_events(client, events)


def drain_stale_pending_request(
    client: Any,
    pending: dict,
    *,
    timeout: float = 8.0,
    poll_interval: float = 1.0,
    sleep_interval: float = 0.05,
) -> dict:
    """Wait briefly for a newer pending request without swallowing events.

    Screen-button actions can return before the shim has replaced the old
    pending request.  Poll for a request with a different id and preserve
    narration/dialogue events so the next wait() still formats them.
    """
    old_id = pending.get("id") if isinstance(pending, dict) else None
    budget = max(0.0, timeout)
    deadline = time.monotonic() + budget
    latest = pending
    buffered_events: list[dict] = []
    restored_events = False

    def restore_buffered_events() -> None:
        nonlocal restored_events
        if restored_events:
            return
        preserve_prefetched_events(client, buffered_events)
        restored_events = True

    try:
        while time.monotonic() < deadline and not cancellation_requested():
            # (start + budget) - now can round above budget; never exceed it.
            remaining = min(budget, max(0.0, deadline - time.monotonic()))
            events = poll_unpublished(client, timeout=min(poll_interval, remaining))
            for index, event in enumerate(events or []):
                if event.get("type") not in ("choice_request", "input_request"):
                    buffered_events.append(event)
                    continue
                event_id = event.get("id")
                if event_id and event_id != old_id:
                    buffered_events.extend(events[index:])
                    restore_buffered_events()
                    return event
                latest = event

            with private_read(None):
                candidate = client.pending()
            if candidate:
                candidate_id = candidate.get("id")
                if candidate_id and candidate_id != old_id:
                    restore_buffered_events()
                    return candidate
                latest = candidate

            remaining = max(0.0, deadline - time.monotonic())
            if remaining:
                time.sleep(min(sleep_interval, remaining))

        restore_buffered_events()
        return latest
    except Exception:
        restore_buffered_events()
        raise


class _BridgeNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _BridgeDeadlineReader(io.RawIOBase):
    """Limit every socket receive, including buffered header/body reads."""
    def __init__(self, raw, sock, deadline):
        super().__init__()
        self.raw = raw
        self.sock = sock
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Bridge response deadline exceeded")
        self.sock.settimeout(remaining)
        return self.raw.readinto(buffer)

    def close(self):
        try:
            self.raw.close()
        finally:
            super().close()


class _BridgeHTTPResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, deadline=None, **kwargs):
        super().__init__(sock, *args, **kwargs)
        if deadline is not None:
            self.fp = io.BufferedReader(_BridgeDeadlineReader(
                self.fp.detach(), sock, deadline))


class _BridgeHTTPConnection(http.client.HTTPConnection):
    """Bound loopback connection establishment separately from the reply budget."""
    CONNECT_TIMEOUT = 0.25
    CONNECT_BUDGET = 2.5

    def __init__(self, *args, connect_probe=False, on_connect=None, deadline=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.connect_probe = connect_probe
        self.on_connect = on_connect
        self.deadline = deadline
        self.response_class = lambda *args, **kwargs: _BridgeHTTPResponse(
            *args, deadline=self.deadline, **kwargs)

    def connect(self):
        read_timeout = self.timeout
        deadline = self.deadline
        if deadline is None and isinstance(read_timeout, (int, float)):
            deadline = self.deadline = time.monotonic() + read_timeout
        connect_deadline = time.monotonic() + self.CONNECT_BUDGET
        first_attempt = True
        try:
            while True:
                connect_remaining = connect_deadline - time.monotonic()
                if connect_remaining <= 0:
                    raise ConnectionError("Bridge connection establishment timed out")
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("Bridge connection deadline exceeded")
                attempt_budget = self.CONNECT_TIMEOUT if first_attempt else connect_remaining
                self.timeout = min(attempt_budget, connect_remaining)
                if remaining is not None:
                    self.timeout = min(self.timeout, remaining)
                first_attempt = False
                try:
                    super().connect()
                    break
                except TimeoutError:
                    # connect() has not sent HTTP bytes. Retry only this phase,
                    # never a read/write timeout after a mutation was submitted.
                    if self.connect_probe or deadline is None or cancellation_requested():
                        raise
        finally:
            self.timeout = read_timeout
        if self.sock is not None:
            remaining = deadline - time.monotonic() if deadline is not None else read_timeout
            if remaining is not None and remaining <= 0:
                self.close()
                raise TimeoutError("Bridge connection deadline exceeded")
            self.sock.settimeout(remaining)
        if self.on_connect is not None:
            self.on_connect()


class _BridgeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(
            lambda host, **kwargs: _BridgeHTTPConnection(
                host, connect_probe=getattr(req, "_vnflight_connect_probe", False),
                deadline=getattr(req, "_vnflight_deadline", None),
                on_connect=lambda: setattr(req, "_vnflight_connected", True), **kwargs),
            req)


def _make_bridge_opener():
    # build_opener adds HTTPSHandler even when given an HTTPHandler. Construct
    # the HTTP-only director explicitly so no SSL context/certificate scan runs.
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler({}), _BridgeHTTPHandler(),
                    urllib.request.UnknownHandler(), urllib.request.HTTPDefaultErrorHandler(),
                    _BridgeNoRedirect(), urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


_BRIDGE_OPENER = _make_bridge_opener()


def bridge_urlopen(request, timeout=3.0):
    """Loopback only, without proxy or redirect credential forwarding."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    parts = urllib.parse.urlsplit(url)
    credential_bridge_url(urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", "")))
    return _BRIDGE_OPENER.open(request, timeout=timeout)


def _record_wait_input(method):
    """Only the outer wait's returned prompt is visible to a Python caller."""
    @wraps(method)
    def wait_for_reply(self, *args, **kwargs):
        with private_read(None):
            reply = method(self, *args, **kwargs)
        if not observation_superseded():
            pending = reply.pending or next((row for row in reversed(reply.events or ())
                                             if isinstance(row, dict) and row.get("type") == "input_request"), None)
            if pending:
                # Most requests come from the last /state snapshot. A late
                # /pending read can carry its own, newer timeline.
                row, decision = getattr(self, "_pending_timeline", (None, None))
                if pending is not row:
                    row, decision = getattr(self, "_input_event_timeline", (None, None))
                if pending is not row:
                    decision = (self.last_decision_state or {}).get("decision")
                record_direct_input(self, pending, decision)
        return reply
    return wait_for_reply


# The bridge answers 410 both for a finished game and for a launch that expired unclaimed.
ENDED_GAME_MESSAGE = (" has ended, or never connected and its launch expired. To play on, close any "
                      "window it left open and launch it again, or ask the session that launched it.")


def _command_never_admitted(code, reply, nonce):
    """The timeline can retire before lookup (409) or before the resend (400)."""
    return (code in (400, 409) and isinstance(reply, dict)
            and reply.get("reason") == "command_replay_window_expired"
            and reply.get("command_nonce") == nonce and reply.get("confirmed") is True
            and reply.get("accepted") is False and reply.get("mutation_may_have_applied") is False)


class BridgeClient(ActionDeliveryOwnership):
    """Stateful HTTP client for the vnflight bridge.

    Handles slot management, event polling with cursor tracking,
    blocking waits for decision points, and action submission.
    """

    def __init__(
        self,
        bridge_url: str = "http://127.0.0.1:8385",
        slot: str | int | None = None,
        slot_prefix: str = "",
        token: str | None = None,
        credential: Credential | None = None,
    ) -> None:
        self.bridge_url = credential_bridge_url(bridge_url)
        if token is not None:
            raise CredentialError("Raw token input is retired; supply a typed bound credential")
        if credential is not None and (not isinstance(credential, Credential) or credential.binding.bridge_url != self.bridge_url):
            raise CredentialError("Credential does not match bridge URL")
        self.credential = credential
        self.admin_override = False
        self.instance_id = None
        self._instance_reset_generation = None
        self._binding_reset_callbacks = []
        self.see_visuals = False
        self._see_visuals_observed = False
        # The caller's last visible numeric list outlives internal rebinding.
        # Only a newly rendered decision can replace that intent.
        self.last_rendered_epoch = None
        self._pending_load = None
        self._uncertain_command_submissions: dict[str, dict] = {}
        self._command_receipt_watches: dict[str, str] = {}
        self._pending_input = None
        self._delivered_input_results = []
        self.cursor: int = 0
        # The decision the reader was last shown (request id, choices,
        # actionable snapshot): what the CLI session file saves. Only a
        # published reply moves it (presented_table's writers); no read does.
        self.last_request_id: str | None = None
        self.last_choices: list | None = None
        self.last_actionable_snapshot: dict | None = None
        # Read caches of the latest non-private full state: its actionable
        # projection (unlike request ids, it survives an equivalent menu
        # re-registration without making equal labels proof of equal
        # actions), presentation and decision fields. They describe what a
        # read observed, never what the reader was shown.
        self.observed_actionable_snapshot: dict | None = None
        self.last_presentation: dict = {}
        self.last_decision_state: dict = {}
        # The numbered table the last reply presented (presented_table).
        self.presented_decision: dict | None = None
        # The last decision a response showed; survives presentation
        # clears so the label fence can still tell what the agent saw.
        self.last_shown_decision: dict | None = None
        # The last actionable screen actually rendered to the caller. A later
        # plain wait may confirm this snapshot after one ordinary event poll
        # instead of spending three idle long-poll rounds rediscovering an
        # unchanged custom-screen decision.
        self._last_delivered_actionable_screen: dict | None = None
        self._last_delivered_actionable_screen_signature: tuple = ()
        # Buttons earlier replies listed, oldest first (shown_control_key).
        self._shown_controls: list[tuple] = []
        self._acted_request_id: str | None = None
        # Nonce of the most recent logical command sent via command().  A
        # transport-timeout retry REUSES this so the bridge dedups the replay
        # (see BridgeClient.command / GameState.submit_command) instead of
        # enqueuing a duplicate act.
        self._last_command_nonce: str | None = None
        # Events observed while waiting for a command_result still belong to
        # the next user-visible wait() call.  Keep them so fast screen-button
        # actions do not swallow dialogue before act(wait=True) formats it.
        self._prefetched_events: list[dict] = []
        self._state_poll_serial = 0
        # The bridge's own "has this run reached gameplay yet" flag, cached
        # from whatever /state read happened last.  The act settle policy
        # reads it to tell a boot lull from a quiet successor; caching it off
        # the reads that already happen keeps that free.
        self._last_gameplay_seen: bool | None = None
        self._active_action_nonces: list[str] = []
        # Action ids are bridge-assigned after submission. Keep the identity
        # beside each auto-selectable nonce so a full /state lifecycle marker
        # can preserve only the transaction that caused that boundary.
        self._action_ids_by_nonce: dict[str, int] = {}
        self._action_numbers_by_nonce: dict[str, int] = {}
        self._action_boundary_floor_by_nonce: dict[str, int] = {}
        # Escape hatches for a nonce that never settles (see
        # _next_auto_action_nonce): when it was first submitted, and how many
        # consecutive 404s the auto path has seen for it.
        self._action_nonce_started: dict[str, float] = {}
        # Epoch timestamps survive CLI restarts; only these process-local
        # deadlines govern a live client's age limit after admission/restore.
        self._action_nonce_age_deadlines: dict[str, tuple[float, float]] = {}
        self._act_decision_deadlines: dict[str, tuple[object, float]] = {}
        self._action_nonce_unknown_streak: dict[str, int] = {}
        self._uncertain_act_commands: dict[str, dict] = {}
        self._accepted_act_commands: dict[str, dict] = {}
        self._retained_drag_commands: dict[str, dict] = {}
        self._pending_reset_id = None
        self._pending_reset_scope = None
        self.last_reset_result = None
        # Compact spent-nonce identities survive admission; only the existing
        # uncertain-command cache retains a full payload eligible for replay.
        from .drag_history import DragHistory
        self._drag_commands = DragHistory(self._drag_history_path)
        self._auto_action_nonce_retired: dict[str, str] = {}
        self._delivered_action_events: set[tuple[int, int]] = set()
        # The public pair set above remains a compact compatibility/debug
        # view. Ownership itself is generation-qualified so the same bridge
        # coordinates can recur after a load without colliding, and a receipt
        # from the next generation can arrive before /state catches up.
        self._delivered_action_event_ownership: set[
            tuple[int | None, int, int]
        ] = set()

        # Bridge connectivity tracking.
        self._bridge_up: bool = True
        self._consecutive_failures: int = 0
        self._DOWN_THRESHOLD: int = 3
        self._reconnected: bool = False
        self._down_notified: bool = False
        # Last HTTP exchange, for callers that need to tell an auth
        # failure (403 on a reserved slot / require-token bridge) apart
        # from "bridge dead" and "bridge up but nothing there".  The
        # convenience getters (state/pending/...) collapse non-200
        # responses to {}/None, which used to make a 403 render as
        # "no game is connected".
        self.last_http_status: int | None = None
        self.last_http_error: str | None = None
        # Per-call read failures retain retry metadata even if a later health
        # probe replaces last_http_status. Internal readers still return {}/[].
        self.state_error: dict | None = None
        self.poll_error: dict | None = None

        # Slot prefix (e.g. "/1", "/roadwarden").
        self.slot_prefix = slot_prefix or ""
        self._dynamic_slot_selector: str | None = (
            str(slot).strip() if _is_dynamic_slot_selector(slot) else None
        )
        self._dynamic_slot_resolved_at: float | None = None
        self._dynamic_slot_ttl: float = 1.0
        if credential is not None and credential.role == CredentialRole.SLOT:
            expected = str(credential.binding.slot_id)
            if slot_prefix and slot_prefix != "/" + expected:
                raise CredentialError("Slot prefix conflicts with credential binding")
            if slot is not None and str(slot) != expected:
                raise CredentialError("Resolve the game selection inside its session before constructing the client")
            self.slot_prefix = "/" + expected
            self._dynamic_slot_selector = None
        elif slot is not None or slot_prefix:
            if not self.admin_override:
                raise CredentialError("Gameplay requires a provisioned slot credential")

    @property
    def token(self):
        return self.credential.token if self.credential is not None else None

    def _drag_history_path(self):
        if self.credential is None or self.credential.role != CredentialRole.SLOT:
            return None
        from .lib import user_data_dir
        from .drag_history import drag_history_path
        root = getattr(getattr(self, 'session_runtime', None), 'data_dir', None) or user_data_dir()
        return drag_history_path(self.credential.binding, root)

    @token.setter
    def token(self, value):
        raise CredentialError("Rebinding requires a typed credential and explicit session selection")

    def bind_credential(self, credential):
        if credential is not None and credential.binding.bridge_url != self.bridge_url:
            raise CredentialError("Credential does not match bridge URL")
        if (self.slot_prefix and self.credential is not None
                and self.credential.binding != getattr(credential, "binding", None)):
            self.reset_binding()
        self.credential = credential
        self.reservation_ended = False
        self._forget_stream_closure()
        self.state_error = self.poll_error = None
        self.slot_prefix = ("/" + str(credential.binding.slot_id)
                            if credential is not None and credential.role == CredentialRole.SLOT else "")
        self._dynamic_slot_selector = None

    def _invalidate_delivered_screen_hint(self) -> None:
        """Retire the fast-wait hint before any command may change the UI."""
        self._last_delivered_actionable_screen = None
        self._last_delivered_actionable_screen_signature = ()

    def remember_shown_controls(self, keys: Iterable[Any]) -> None:
        """Keep the buttons a reply listed, newest last."""
        keys = [tuple(key) for key in keys if isinstance(key, (list, tuple))]
        kept = [key for key in getattr(self, "_shown_controls", ()) if key not in keys]
        self._shown_controls = (kept + keys)[-SHOWN_CONTROLS_KEPT:]

    # -- slot resolution -----------------------------------------------------

    def _resolve_slot(self, slot: str | int) -> None:
        if isinstance(slot, int) or str(slot).isdigit():
            self.slot_prefix = f"/{slot}"
            return
        if _is_dynamic_slot_selector(slot):
            self._dynamic_slot_selector = str(slot).strip()
        selected = self._select_slot(slot)
        if selected is not None:
            self.slot_prefix = f"/{selected['slot_id']}"
            if _is_dynamic_slot_selector(slot):
                self._dynamic_slot_resolved_at = time.monotonic()
            return
        if _is_dynamic_slot_selector(slot):
            self.slot_prefix = ""
            return
        slots = self.list_slots() or []
        if _normalized_game_id_collision(slots, slot):
            self.slot_prefix = ""
            return
        for s in slots:
            if _game_ids_match(s.get("game_id"), slot):
                self.slot_prefix = f"/{s['slot_id']}"
                return
        self.slot_prefix = f"/{slot}"

    def resolve_slot_info(self, selector, *, raise_errors=False):
        """The selected reservation's identity, or None.

        *raise_errors* turns a failed bridge read into the bridge's own error
        instead of None (a selector that does not name this slot stays None).
        """
        credential = self.credential
        if credential is None or credential.role != CredentialRole.SLOT:
            return None
        binding = credential.binding
        runtime = getattr(self, "session_runtime", None)
        record = runtime.document["reservations"].get(binding.game_launch_id, {}) if runtime else {}
        if str(selector) not in (str(binding.slot_id), str(record.get("game_id")), binding.game_launch_id):
            return None
        code, result = self._request("GET", self.bridge_url + "/reservations/" + urllib.parse.quote(binding.game_launch_id, safe=""))
        if code != 200:
            if raise_errors:
                reply = result if isinstance(result, dict) else {}
                raise RuntimeError(str(reply.get("remediation") or reply.get("message") or reply.get("error")
                                       or "Slot read failed (HTTP {})".format(code)))
            return None
        return dict(result, game_id=record.get("game_id"), launch_id=binding.game_launch_id,
                    reservation_id=binding.game_launch_id)

    def _select_slot(self, selector: str | int | None) -> dict | None:
        """Resolve selector forms that need bridge slot metadata.

        `latest:<game_id>` is intentionally explicit: plain game ids keep their
        historical first-match behavior, while MCP configs can opt into a
        restart-friendly "newest live slot for this game" policy.
        """
        if selector is None or isinstance(selector, int):
            return None
        raw = str(selector).strip()
        if not raw.lower().startswith(_DYNAMIC_SLOT_PREFIX):
            return None
        game_id = raw[len(_DYNAMIC_SLOT_PREFIX):].strip()
        if not game_id:
            return None
        candidates = [
            s for s in (self.list_slots() or [])
            if _game_ids_match(s.get("game_id"), game_id)
        ]
        if _normalized_game_id_collision(candidates, game_id):
            return None
        if not candidates:
            return None
        local_bridge = _bridge_url_is_local(self.bridge_url)

        def score(slot: dict) -> tuple[int, int, int]:
            pid_alive = (
                _local_pid_alive(slot.get("game_pid")) if local_bridge else None
            )
            live_pid_score = 1 if pid_alive is True else 0
            status = str(slot.get("status") or "").lower()
            live_status_score = 1 if status in _LIVE_SLOT_STATUSES else 0
            try:
                slot_id = int(slot.get("slot_id") or 0)
            except (TypeError, ValueError):
                slot_id = 0
            return live_pid_score, live_status_score, slot_id

        return max(candidates, key=score)

    def _refresh_dynamic_slot(self, *, force: bool = False) -> None:
        if not getattr(self, "_dynamic_slot_selector", None):
            return
        now = time.monotonic()
        resolved_at = getattr(self, "_dynamic_slot_resolved_at", None)
        if (
            not force
            and self.slot_prefix
            and resolved_at is not None
            and now - resolved_at
            < getattr(self, "_dynamic_slot_ttl", 1.0)
        ):
            return
        selected = self._select_slot(self._dynamic_slot_selector)
        if selected is None:
            return
        selected_prefix = f"/{selected['slot_id']}"
        if selected_prefix != self.slot_prefix:
            # Screen occurrence sequences are slot-local.  Carrying this
            # hint across a latest:<game> rebind could make an unrelated
            # screen with a colliding _seq qualify for the fast-wait path.
            self._invalidate_delivered_screen_hint()
            self.reset_binding()
            self.slot_prefix = selected_prefix
        self._dynamic_slot_resolved_at = now

    def _forget_stream_closure(self) -> None:
        # Closure and process knowledge belong to one binding; a stream read
        # after rebinding is another game's until it reports its own closure.
        self._stream_closed_seen = False
        self._stream_process = None

    def reset_binding(self) -> None:
        self.see_visuals = False
        self._see_visuals_observed = False
        self.reservation_ended = False
        self._forget_stream_closure()
        self.state_error = self.poll_error = None
        forget_shown_decision(self)
        self._pending_input = None
        self._pending_load = None
        self._uncertain_command_submissions.clear()
        self._command_receipt_watches.clear()
        self._delivered_input_results = []
        self.cursor = 0
        self._abandoned_story_floor = None
        # Notes owed to the old binding's reader say nothing about the next game.
        self._reading_position_lost = False
        self._load_parked_unread = None
        self.instance_id = None
        self._instance_reset_generation = None
        clear_binding(self)
        self._last_poll_pending = None
        self.observed_actionable_snapshot = None
        self.last_presentation = {}
        self.last_decision_state = {}
        self._acted_request_id = None
        self._clear_held_events()
        self._forget_reset_gap()
        self.reset_action_event_delivery()
        self._active_action_nonces.clear()
        self._uncertain_act_commands.clear()
        self._accepted_act_commands.clear()
        self._action_nonce_started.clear()
        self._action_nonce_age_deadlines.clear()
        self._act_decision_deadlines.clear()
        self._action_nonce_unknown_streak.clear()
        self._retained_drag_commands.clear()
        self._pending_reset_id = None
        self._pending_reset_scope = None
        self._action_ids_by_nonce.clear()
        self._action_numbers_by_nonce.clear()
        self._action_boundary_floor_by_nonce.clear()
        self._invalidate_delivered_screen_hint()
        self._shown_controls = []
        for callback in self._binding_reset_callbacks:
            callback()

    def on_binding_reset(self, callback: Callable[[], None]) -> None:
        """Invalidate a consumer's presentation caches with the client epoch."""
        self._binding_reset_callbacks.append(callback)

    _RESET_GAP_FIELDS = ('_reset_gap_cursor', '_reset_gap_held_min', '_reset_read_held_min')

    def unread_transcript_gap(self, data):
        """(lost, trimmed): unread positions a /state read no longer retains."""
        return compute_unread_transcript_gap(
            self.cursor, getattr(self, '_reset_gap_cursor', None),
            getattr(self, '_reset_gap_held_min', None), getattr(self, "_abandoned_story_floor", None),
            data,
        )

    def _transcript_gap_notices(self, data) -> list[dict]:
        """The notes for unread rows a /state read no longer retains, heading its rows."""
        floor = int(data.get("transcript_floor", 1) or 1)
        gap, trimmed = self.unread_transcript_gap(data)
        return build_transcript_gap_notices(floor, gap, trimmed)

    def _forget_reset_gap(self):
        """A reset's read position belongs to one binding and one poll."""
        self._reset_gap_cursor = self._reset_gap_held_min = self._reset_read_held_min = None

    def _remember_reset_gap(self, same_stream, cursor, held):
        """Keep unread positions through resets until a poll reports the gap."""
        (
            self._reset_gap_cursor, self._reset_read_held_min, self._reset_gap_held_min,
        ) = compute_reset_gap_bounds(
            same_stream, cursor, held, getattr(self, '_reset_gap_cursor', None),
            getattr(self, '_reset_read_held_min', None), getattr(self, '_reset_gap_held_min', None),
        )

    def _same_delivered_screen(self, screen: dict | None) -> bool:
        shown = getattr(self, "_last_delivered_actionable_screen", None)
        return bool(shown and _event_seq(shown) > 0 and _event_seq(screen) == _event_seq(shown)
                    and screen_signature(screen) == self._last_delivered_actionable_screen_signature)

    def restore_prompt_hint(self, saved_seq, data):
        """Recover the one-poll hint for a called page across CLI processes.

        The sequence is scoped to the already verified instance and generation.
        Rebuild from the live read, never from persisted buttons or page text.
        """
        screen = data.get("screen")
        if (type(saved_seq) is not int or saved_seq <= 0 or saved_seq != _event_seq(screen)
                or data.get("pending_request") or not (data.get("game_state") or {}).get("awaited_screens")
                or not self._live_presented_controls(data, called_only=True)):
            return
        self._last_delivered_actionable_screen = dict(screen)
        self._last_delivered_actionable_screen_signature = screen_signature(screen)

    def _shown_screen_still_awaits_action(self, data: dict) -> bool:
        """Only shorten a public poll for the decision actually presented.

        A screen scrape can outlive its interaction and stay up through story.
        Check the current binding as well as the publication, without a new read.
        """
        screen = data.get("screen")
        return (self._same_delivered_screen(screen) and self.cursor <= _event_seq(screen)
                and self._live_presented_controls(data))

    def _live_presented_controls(self, data, *, called_only=False):
        from .format import interaction_is_control, interaction_is_numbered_control, prompt_screens
        screen = data.get("screen")
        frame = data.get("game_state") or {}
        if frame.get("timed_choice") or _sole_option_auto_advancing(data):
            return False
        covered = frame.get("choices_covered")
        if covered:
            # Coverage hides the underlying story menu. An awaited modal
            # can still be the decision itself. Require both publications
            # to agree on a single modal and use only its own buttons.
            prompts = frame.get("modal_screens")
            if (not isinstance(prompts, list) or len(prompts) != 1
                    or prompts != screen.get("modal_screens")
                    or not prompts[0] or prompts[0] not in (frame.get("awaited_screens") or ())):
                return False
        else:
            prompts = frame.get("awaited_screens") if called_only else prompt_screens(frame)
        if not any(interaction_is_control(row) and row.get("source") == "button"
                   and (row.get("screen") in prompts
                        or (not called_only and not covered and interaction_is_numbered_control(row)))
                   for row in frame.get("interactions") or ()):
            return False
        shown = read_table(self)
        return (decisions_equivalent(shown.decision, data.get("decision"))
                and actionable_snapshots_equivalent(shown.snapshot, actionable_state_snapshot(data))
                and self.text_follows_hold(frame) <= 0)

    def _decision_already_shown(self, pending: dict | None, data: dict) -> bool:
        """The untimed, unanswered request this reader was last presented,
        read by the caller's own wait, with no action sent since it was shown."""
        if not getattr(self, "_caller_wait", False):
            return False
        if getattr(self, "_presented_action_serial", None) != getattr(self, "_action_serial", 0):
            return False
        if not isinstance(pending, dict) or not pending.get("id") or pending.get("_auto_advancing"):
            return False
        if pending.get("id") == getattr(self, "_acted_request_id", None):
            return False
        if (data.get("game_state") or {}).get("timed_choice") or pending.get("timed_choice"):
            return False
        if self.text_follows_hold(data.get("game_state")) > 0:
            # A declared surface whose text is still on its way: the reader
            # was shown its controls, not yet its text (act_settle).
            return False
        return read_table(self).request_id == pending.get("id")

    def _note_abandoned_unread(self, rows) -> None:
        """Record unread story rows a load drops, for one notice.

        The one accounting rule for every place a load drops rows (the
        stream's generation change, the load reply's own retain, the read
        after it): visible story only, never history, a late receipt, a
        notice or a row a scoped read already showed. Accumulates across
        loads until a notice reports it.
        """
        seqs = {int(e.get("_seq", 0) or 0) for e in rows
                if int(e.get("_seq", 0) or 0) > 0 and not _timeline_history_row(e)
                and not e.get("late_command_result") and not self._abandoned_row_was_delivered(e)}
        if seqs:
            self._load_parked_unread = sorted(set(getattr(self, "_load_parked_unread", None) or ()) | seqs)

    def take_load_skip_notice(self) -> dict | None:
        """The load's one "N unread line(s) ... skipped" row, or None.

        While rows below the load's boundary are still unread on the bridge,
        read them first (one read; rows at or after the boundary are held
        for the caller's next delivery), so a single notice counts every
        abandoned row (a held row and an unfetched one once gave two
        notices of one line each).
        """
        if getattr(self, "_abandoned_story_floor", None):
            # A fresh read past the held rows (a held late correction or a row
            # already fetched past the boundary must not stand in for it), and
            # only rows not already held are added after them (otherwise the
            # notice split and rows were delivered twice).
            held = {int(e.get("_seq", 0) or 0) for e in getattr(self, "_prefetched_events", None) or ()}
            events = poll_unpublished(self, timeout=0, one_shot=True, include_prefetched=False)
            notices = [e for e in events if e.get("_load_skip_notice")]
            self._hold_events([e for e in events if not e.get("_load_skip_notice")
                               and int(e.get("_seq", 0) or 0) not in held])
            if notices:
                return notices[0]
        return self._pop_load_skip_notice()

    def _pop_load_skip_notice(self) -> dict | None:
        """The pending "N unread line(s) ... skipped" row, once, or None."""
        seqs = getattr(self, "_load_parked_unread", None) or ()
        self._load_parked_unread = None
        if not seqs:
            return None
        return client_notice(
            "load_skip", "[vnflight: {} unread line(s) from before the load "
            "were skipped.]".format(len(seqs)), min(seqs),
            _load_skip_notice=True, gap_from=min(seqs), gap_to=max(seqs))

    # Set when a reader attached at the current decision because its saved
    # reading position could not be restored: unread lines may be skipped.
    _reading_position_lost = False

    def _pop_reading_position_notice(self, rows=()) -> dict | None:
        """The one "reading position not restored" row, heading *rows* (the
        read it opens), or None."""
        if not self._reading_position_lost:
            return None
        self._reading_position_lost = False
        from .format import tool_ref
        first = min((_event_seq(row) for row in rows if _event_seq(row) > 0),
                    default=(self.cursor or 0) + 1)
        return client_notice(
            "reading_position", "[vnflight: the saved reading position could not be restored; "
            "earlier unread lines may have been skipped ({} shows them).]".format(tool_ref("transcript")),
            first - 1)

    def _retain_after_load_boundary(self, boundary: int) -> None:
        """Keep held rows a load does not abandon; count the unread ones it does."""
        def keep(e):
            return bool(e.get("late_command_result") or e.get("event_gap")
                        or _timeline_history_row(e, self._command_receipt_watches)
                        or (int(e.get("_seq", 0) or 0) >= boundary and not e.get("restored_snapshot")))
        self._note_abandoned_unread([e for e in self._prefetched_events if not keep(e)])
        self.retain_held_events(keep)

    def _abandoned_row_was_delivered(self, event: dict) -> bool:
        """Not an unread line of the abandoned timeline: not visible story, a
        restored snapshot, or a row an action's scoped read already showed."""
        if (event.get("type") not in _VISIBLE_STORY_EVENT_TYPES
                or event.get("restored_snapshot") or event.get("event_gap")):
            return True
        try:
            key = (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
        except (TypeError, ValueError):
            return False
        return key[0] > 0 and self._action_event_was_delivered(key)

    def _observe_instance(self, data: dict) -> bool:
        return decide_instance_rebind(self, data)

    def auto_select_slot(self, game_hint: str | None = None) -> bool:
        """Attach only to an explicitly provisioned reservation, never inventory."""
        if self.credential is None or self.credential.role != CredentialRole.SLOT:
            return False
        if game_hint is not None and self.resolve_slot_info(game_hint) is None:
            return False
        return bool(self.slot_prefix)

    def prepare_reset(self) -> bool:
        """Bind one reset attempt before persisting or sending its identity."""
        if self._pending_reset_id and self._pending_reset_scope is not None:
            return True
        if self.slot_prefix:
            code, state = self._get('/state')
            if code != 200 or not isinstance(state, dict) or not state.get('instance_id'):
                return False
            scope = {key: state[key] for key in ('instance_id', 'reset_generation')}
        else:
            slots = self.list_slots()
            if slots is None:
                return False
            scope = {str(row['slot_id']): row['reset_scope'] for row in slots if 'reset_scope' in row}
        self._pending_reset_id = uuid.uuid4().hex
        self._pending_reset_scope = scope
        return True

    def reset_bridge(self) -> bool:
        """Reset the bridge state (clear events, pending requests)."""
        # Reset starts a new event-sequence namespace even when the selected
        # slot itself does not change.
        self._invalidate_delivered_screen_hint()
        if not self.prepare_reset():
            return False
        code, result = self._post_continuation('/reset', dict(origin='client', request_id=self._pending_reset_id,
                                               issued_against=self._pending_reset_scope))
        self.last_reset_result = result
        rows = result.get('slots') if isinstance(result, dict) else None
        retire = (not summarize_reset(rows)['retain_identity'] if isinstance(rows, list) else
                  code == 200 or (code == 409 and (result or {}).get('error_reason') in {
                      'reset_scope_changed', 'reset_identity_mismatch'}))
        if retire:
            self._pending_reset_id = None
            self._pending_reset_scope = None
        return summarize_reset(rows)['ok'] if isinstance(rows, list) else code == 200

    def _post_continuation(self, path, data, **kwargs):
        """Persist the identity before any send; a failed checkpoint sends nothing.

        Long-lived clients retain the continuation in memory. CLI clients bind
        a writer that stores only resumable metadata, never masked input text.
        An act at this boundary may have applied if the process dies, even if
        its eventual reply would have been a definite refusal.
        """
        generic_nonce = (data.get('nonce') if path == '/command'
                         and data.get('name') not in {'act', 'input', 'input_text'}
                         and command_replay_pins(data) else None)
        if generic_nonce:
            frozen = json.loads(json.dumps(data))
            prior = self._uncertain_command_submissions.get(generic_nonce)
            if prior is not None and json.dumps(prior, sort_keys=True) != json.dumps(frozen, sort_keys=True):
                return 409, dict(reason='command_retry_payload_mismatch', command_nonce=generic_nonce,
                    outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False,
                    submission_attempted=False,
                    error='Command nonce was already used for a different command or argument set.')
            self._uncertain_command_submissions[generic_nonce] = frozen
            data = frozen
            while len(self._uncertain_command_submissions) > 64:
                self._uncertain_command_submissions.pop(next(iter(self._uncertain_command_submissions)))
        writer = getattr(self, '_continuation_writer', None)
        if writer is not None:
            nonce = data.get('nonce') if data.get('name') == 'act' else None
            previous = self._uncertain_act_commands.get(nonce)
            if nonce:
                self._uncertain_act_commands[nonce] = data
            try:
                writer()
            finally:
                if nonce:
                    if previous is None:
                        self._uncertain_act_commands.pop(nonce, None)
                    else:
                        self._uncertain_act_commands[nonce] = previous
        evidence = None
        if path == '/command':
            from .action_outcome import ACTION_SUBMISSION
            evidence = ACTION_SUBMISSION.get()
            if evidence is not None and data.get('name') != evidence.command_name:
                evidence = None
            if evidence is not None:
                evidence.command = json.loads(json.dumps(data))
                evidence.response = evidence.failure = evidence.result = None
        try:
            answer = self._post(path, data, **kwargs)
            if generic_nonce and ((answer[0] and answer[0] < 500) or (
                    answer[0] == 0 and isinstance(answer[1], dict)
                    and answer[1].get('request_not_sent') is True and prior is None)):
                # Keep the original pins for repeat observations of a lost
                # send even if its automatic resend proved non-admission.
                if prior is None or not _command_never_admitted(answer[0], answer[1], generic_nonce):
                    self._uncertain_command_submissions.pop(generic_nonce, None)
        except Exception as exc:
            if evidence is not None:
                evidence.failure = exc
            raise
        if evidence is not None and isinstance(answer[1], dict):
            evidence.response = answer[1]
        return answer

    def mark_current_events_seen(
        self, *, allow_rewind: bool = False, require_decision: bool = False,
        preserve_story_after_pending: bool = True,
    ) -> bool:
        """Advance the local cursor to the bridge's current event counter.

        Useful for clients attaching to an already-running slot: their first
        wait() should report the current decision, not replay the entire
        historical transcript.
        Set allow_rewind after loading a save, where the bridge event counter
        may legitimately reset below the previous cursor.
        Set require_decision after loading a save to avoid marking only the
        transient reset/command-result boundary before the loaded interaction
        has pushed its active decision.
        Set preserve_story_after_pending false after a load: restored screen
        and NVL history are already visible state, not newly played story.
        """
        code, data = self._get("/state", timeout=3.0)
        if code != 200 or not isinstance(data, dict):
            return False
        # Bind the checkpoint to the same instance as this state snapshot.
        # Otherwise the next poll can reset the freshly attached cursor and
        # replay all the history that attach just marked as seen.
        self._observe_instance(data)
        self._observe_action_delivery_generation(data.get("reset_generation"))
        pending = self._enrich_pending_from_state(data.get("pending_request"), data)
        self._remember_actionable_state(data)
        self._remember_pending(pending)
        next_cursor = compute_seen_events_cursor(
            self.cursor, data, pending, allow_rewind=allow_rewind, require_decision=require_decision,
            preserve_story_after_pending=preserve_story_after_pending,
        )
        if next_cursor is None:
            return False
        self.cursor = next_cursor
        return True

    def reconcile_after_load(
        self,
        result: dict,
        *,
        timeout: float = 2.0,
    ) -> bool:
        """Retire only the abandoned side of an authoritative load boundary.

        Restored snapshots are marked by the shim. Fresh story is never
        discarded merely because it arrived while load was returning.
        """
        if result.get("success") is False or result.get("ok") is False:
            return False
        boundary = result.get("_load_boundary")
        clear_binding(self)
        self._last_poll_pending = None
        self.observed_actionable_snapshot = None
        self.last_presentation = {}
        self.last_decision_state = {}
        self._acted_request_id = None
        if boundary is not None:
            self._retain_after_load_boundary(boundary)
        return True

    def attach_to_running_slot(
        self,
        *,
        warn: Callable[[str], None] | None = None,
    ) -> bool:
        """Attach to the current bridge state without replaying old history.

        This is the standard cursor-fast-forward operation for clients that
        bind to an already-running slot.  Load handling is stricter and should
        call mark_current_events_seen(allow_rewind=True, require_decision=True)
        after clearing request caches.
        """
        try:
            marked = self.mark_current_events_seen(allow_rewind=True)
        except Exception as exc:
            if warn:
                warn(str(exc))
            return False
        if marked is False:
            if warn:
                warn("returned_false")
            return False
        return True

    # -- HTTP helpers --------------------------------------------------------

    def _url(self, path: str) -> str:
        self._refresh_dynamic_slot()
        return self.bridge_url + self.slot_prefix + path

    def _admin_url(self, path: str) -> str:
        return self.bridge_url + path


    def _request(
        self, method: str, url: str,
        data: dict | None = None, timeout: float = 5.0,
        deadline: float | None = None,
        *, connect_probe: bool = False,
    ) -> tuple[int, Any]:
        if cancellation_requested():
            # An earlier request may already have applied. This refusal is
            # only for another transport attempt, never a per-nonce verdict.
            return 0, {"error": "call_cancelled", "retryable": False,
                       "request_not_sent": True}
        def remaining_timeout() -> float | None:
            if deadline is None:
                return timeout
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            return min(timeout, remaining)

        request_timeout = remaining_timeout()
        if request_timeout is None:
            return 0, {"error": "Request deadline exceeded.", "reason": "request_timeout",
                       "request_not_sent": True}
        code, payload = self._request_once(
            method, url, data, request_timeout,
            **({"deadline": deadline} if deadline is not None else {}),
            **({"connect_probe": True} if connect_probe else {}),
        )
        return code, payload

    def _request_once(
        self, method: str, url: str,
        data: dict | None = None, timeout: float = 5.0,
        *, connect_probe: bool = False, deadline: float | None = None,
    ) -> tuple[int, Any]:
        request_deadline = time.monotonic() + max(0.0, timeout)
        if deadline is not None:
            request_deadline = min(request_deadline, deadline)
        headers = {"Content-Type": "application/json"}
        if urllib.parse.urlparse(url).path.rstrip("/").endswith("/reset"):
            headers["X-VNFlight-Shim-Protocol"] = str(SHIM_PROTOCOL_VERSION)
        credential = self.credential
        parts = urllib.parse.urlsplit(url)
        destination = credential_bridge_url(urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", "")))
        if destination != self.bridge_url:
            raise CredentialError("Request target differs from the bound bridge")
        if credential is not None:
            header = {CredentialRole.ADMIN: "X-VNFLIGHT-Admin-Token",
                      CredentialRole.LAUNCHER: "X-VNFLIGHT-Launcher-Token",
                      CredentialRole.SLOT: "X-Slot-Token"}[credential.role]
            headers[header] = credential.token
            if self.admin_override:
                if credential.role != CredentialRole.ADMIN:
                    raise CredentialError("Explicit override requires administrator authority")
                headers["X-VNFLIGHT-Admin-Override"] = "1"
        try:
            body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode() if data is not None else None
        except (UnicodeError, TypeError, ValueError):
            self.last_http_status = 400
            self.last_http_error = 'invalid_payload'
            return 400, dict(error='invalid_payload', reason='invalid_payload', message='Request cannot be encoded as JSON.',
                             not_applied=True, retryable=False)
        req = None
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            req._vnflight_connect_probe = connect_probe
            req._vnflight_deadline = request_deadline
            with bridge_urlopen(req, timeout=timeout) as resp:
                try:
                    raw = resp.read().decode("utf-8")
                except Exception as exc:
                    # The reply headers arrived, so something is listening; a
                    # body that was cut off, reset, or not UTF-8 proves nothing
                    # more.
                    if observation_superseded():
                        return _superseded_reply()
                    self._mark_up()
                    self.last_http_status = None
                    if isinstance(exc, TimeoutError):
                        self.last_http_error = f"Connection failed: {exc}"
                        return 0, {"error": self.last_http_error, "reason": "request_timeout",
                                   "reply_started": True}
                    self.last_http_error = "The bridge reply could not be read"
                    return 0, {"error": self.last_http_error, "reason": "unreadable_reply",
                               "reply_started": True}
                if observation_superseded():
                    return _superseded_reply()
                self._mark_up()
                self.last_http_status = resp.status
                self.last_http_error = None
                try:
                    return resp.status, _decode_bridge_json(raw)
                except json.JSONDecodeError:
                    # The bridge answers in JSON; a reply that does not parse
                    # (cut off early) proves nothing, so it is a transport
                    # failure, not an empty success.
                    self.last_http_status = None
                    self.last_http_error = "The bridge reply could not be read"
                    return 0, {"error": self.last_http_error, "reason": "unreadable_reply",
                               "reply_started": True}
        except urllib.error.HTTPError as exc:
            # Read the error body first: a takeover can happen while it is read,
            # and only then is it known whether this reply may touch client state.
            try:
                payload = _decode_bridge_json(exc.read().decode("utf-8"))
            except Exception:
                payload = {"error": str(exc)}
            finally:
                exc.close()
            if observation_superseded():
                return _superseded_reply()
            self._mark_up()
            self.last_http_status = exc.code
            error = payload.get("error") if isinstance(payload, dict) else None
            self.last_http_error = str(error or exc)
            return exc.code, payload
        except urllib.error.URLError as exc:
            if observation_superseded():
                return _superseded_reply()
            if getattr(req, "_vnflight_connected", False):
                self._mark_up()  # A slow read is not a failed connection.
            elif isinstance(exc.reason, OSError):
                self._mark_down()
            self.last_http_status = None
            self.last_http_error = f"Connection failed: {exc.reason}"
            failure = {"error": self.last_http_error}
            if isinstance(exc.reason, TimeoutError):
                failure["reason"] = "request_timeout"
                if not getattr(req, "_vnflight_connected", False):
                    failure["request_not_sent"] = True
            elif not getattr(req, "_vnflight_connected", False) and isinstance(exc.reason, OSError):
                failure["reason"] = "bridge_unreachable"
            elif isinstance(exc.reason, ConnectionError):
                failure["reply_dropped"] = True
            return 0, failure
        except Exception as exc:
            if observation_superseded():
                return _superseded_reply()
            if getattr(req, "_vnflight_connected", False):
                self._mark_up()
            elif isinstance(exc, OSError):
                self._mark_down()
            self.last_http_status = None
            self.last_http_error = str(exc)
            failure = {"error": str(exc)}
            if isinstance(exc, TimeoutError):
                failure["reason"] = "request_timeout"
                if not getattr(req, "_vnflight_connected", False):
                    failure["request_not_sent"] = True
            elif not getattr(req, "_vnflight_connected", False) and isinstance(exc, OSError):
                failure["reason"] = "bridge_unreachable"
            elif isinstance(exc, (ConnectionError, http.client.HTTPException)):
                failure["reply_dropped"] = True  # Connected, then closed without a whole reply.
            return 0, failure

    def _mark_up(self) -> None:
        was_down = not self._bridge_up
        self._consecutive_failures = 0
        self._bridge_up = True
        if was_down:
            self._reconnected = True

    def bridge_unreachable(self) -> bool:
        """The one outage test: the latest request could not connect.

        A slow reply on a connected bridge marks it up; a refused or timed
        out connection marks it down (R1-1).
        """
        return self._consecutive_failures > 0

    def _mark_down(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._DOWN_THRESHOLD:
            self._bridge_up = False

    def _get(self, path: str, params: dict | None = None, timeout: float = 5.0):
        visual_binding = (self.bridge_url, self.slot_prefix, self.credential)
        url = self._url(path)
        if path == "/transaction":
            credential = self.credential
            if credential is None or credential.role != CredentialRole.SLOT:
                raise CredentialError("Transaction reads require the original reservation binding")
            params = dict(params or {}, bridge_launch_id=credential.binding.bridge_launch_id,
                          game_launch_id=credential.binding.game_launch_id)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        deadline = time.monotonic() + max(0.0, float(timeout))
        code, data = self._request(
            "GET", url, timeout=timeout, deadline=deadline,
        )
        if code == 200 and isinstance(data, dict) and isinstance(data.get("transport"), dict):
            self._transport_status = dict(data["transport"])
        if (path == '/state' and code == 200 and isinstance(data, dict)
                and visual_binding == (self.bridge_url, self.slot_prefix, self.credential)):
            self._see_visuals_observed = type(data.get('see_visuals')) is bool
            if self._see_visuals_observed:
                self.see_visuals = data['see_visuals']
        return code, data

    def _post(self, path: str, data: dict, timeout: float = 5.0):
        deadline = time.monotonic() + max(0.0, float(timeout))
        delay = .05
        while True:
            code, response = self._request(
                "POST", self._url(path), data=data, timeout=timeout,
                deadline=deadline,
            )
            if not retryable_write_refusal(code, response):
                if (isinstance(response, dict) and isinstance(response.get("transport"), dict)
                        and str(response.get("reason") or "").startswith("shim_transport_")):
                    # The bridge worded this refusal for its own process; name
                    # the recovery tool in this process's interface.
                    response = dict(response, error=transport_health(response["transport"])["message"])
                return code, response
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return code, response
            time.sleep(min(delay, remaining))
            if time.monotonic() >= deadline:
                return code, response
            delay = min(.5, delay * 2)

    _reservation_busy = staticmethod(reservation_busy_reply)
    _state_read_error = staticmethod(state_read_error_payload)

    # -- admin ---------------------------------------------------------------

    def list_slots(self, *, timeout: float = 3.0) -> list[dict] | None:
        timeout = max(0.0, float(timeout))
        if timeout <= 0:
            return None
        code, data = self._request(
            "GET", self._admin_url("/slots"), timeout=timeout,
            deadline=time.monotonic() + timeout,
        )
        if code == 200 and data:
            return data.get("slots", [])
        return None

    def registration_rejection(
        self,
        *,
        timeout: float = 3.0,
        game_id: str | None = None,
        launch_id: str | None = None,
        launch_started_at: float | None = None,
    ) -> dict | None:
        """Return the assignment refusal owned by this client's exact token.

        This intentionally bypasses credential self-healing: substituting a
        stored admin or another slot token would destroy the launch correlation.
        """
        timeout = max(0.0, float(timeout))
        if timeout <= 0 or not self.token:
            return None
        params = {}
        if game_id is not None:
            params["game_id"] = str(game_id)
        if launch_id is not None:
            params["game_launch_id"] = str(launch_id)
        if launch_started_at is not None:
            params["launch_started_at"] = str(float(launch_started_at))
        path = "/registration-rejection"
        if params:
            path += "?" + urllib.parse.urlencode(params)
        code, data = self._request_once(
            "GET", self._admin_url(path), timeout=timeout,
        )
        if code == 200 and isinstance(data, dict):
            rejection = data.get("registration_rejection")
            return rejection if isinstance(rejection, dict) else None
        if code == 404:
            # Distinguish an authoritative empty ledger from transport failure
            # so callers can clear an earlier transient diagnostic.
            return {}
        return None

    def free_slot(self, slot_id: int | str) -> tuple[bool, dict]:
        code, data = self._request(
            "POST",
            self._admin_url(f"/slots/free/{slot_id}"),
            timeout=3.0,
        )
        return code == 200, data or {}

    def is_up(self, timeout: float = 2.0) -> bool:
        code, _ = self._request(
            "GET", self._admin_url("/status"), timeout=timeout,
        )
        return code == 200

    def reserve(self, slot_hint=None):
        raise CredentialError("reserve is retired; create a reservation before launch")

    def fast_forward(self) -> None:
        """Advance cursor to the latest event, skipping old history."""
        code, data = self._get("/state", params=STATUS_ONLY, timeout=3.0)
        if code == 200 and data:
            self._observe_instance(data)
            self._observe_action_delivery_generation(
                data.get("reset_generation"))
            counter = data.get("event_counter", 0)
            if counter > 0:
                self.cursor = counter

    # Cached pending_request from last poll() — avoids a separate
    # /pending round-trip that can race with auto-clear.
    _last_poll_pending: dict | None = None
    # monotonic() stamp of the last cache write. The cache is only
    # trustworthy for a moment: it exists to close a millisecond race
    # between /state and /pending, not to stand in for the bridge. A
    # stale survivor (drain_stale_pending_request re-caching the old
    # request via pending(), or poll()'s prefetched-events shortcut
    # skipping the /state refresh that would have cleared it) once
    # re-rendered a choice block 52 SECONDS after the choice was
    # resolved (run driftwood, 2026-08-18).
    _last_poll_pending_at: float = 0.0
    # Fast-path trust window (seconds) for the cached pending.
    _PENDING_CACHE_FRESH_S = 2.0

    def _fresh_cached_pending(self) -> dict | None:
        """The cached pending, but only while it is recent enough to
        still speak for the bridge."""
        if self._last_poll_pending is None:
            return None
        if time.monotonic() - self._last_poll_pending_at \
                > self._PENDING_CACHE_FRESH_S:
            return None
        return self._last_poll_pending

    def _decision_read_through(self, pending: dict | None) -> bool:
        """The stream has been read up to this decision: no row before it is
        unread or held, so it does not come ahead of its lead-up. A request
        is a stream row at its own position (_seq); /pending and other reads
        that do not move the cursor can show one the stream has not reached.
        """
        seq = _event_seq(pending)
        if seq <= 0:
            return True  # No stream position to compare (older bridges).
        if any(0 < _event_seq(event) < seq for event in self._prefetched_events or ()):
            return False
        return (self.cursor or 0) >= seq - 1

    def _read_through_cached_pending(self) -> dict | None:
        """A wait's cached decision, only once the stream has read up to it
        (a state read elsewhere can cache a newer one)."""
        pending = self._fresh_unacted_cached_pending()
        return pending if self._decision_read_through(pending) else None

    def _fresh_unacted_cached_pending(self) -> dict | None:
        """Return a fresh pending only when it is not the request just acted.

        Budget-exhausted and callback-interrupted waits cannot afford a live
        /pending reconciliation. They must still preserve the acted-echo
        invariant enforced by _poll_pending, or a slow bridge can re-present
        the exact menu whose answer was already accepted.
        """
        pending = self._fresh_cached_pending()
        if not pending:
            return None
        request_id = pending.get("id")
        if request_id and request_id == self._acted_request_id:
            self._last_poll_pending = None
            return None
        return pending

    def _enrich_pending_from_state(
        self,
        pending: dict | None,
        state: dict | None,
    ) -> dict | None:
        """Copy live game-state request flags onto cached pending metadata."""
        from .presentation import enrich_pending_auto_advancing
        return enrich_pending_auto_advancing(pending, state)

    def _remember_pending(self, pending: dict | None) -> None:
        """Keep the pending a read returned for the next pending check. An
        observation: the decision the reader was shown moves only with a
        published reply (presented_table)."""
        self._last_poll_pending = pending
        self._last_poll_pending_at = time.monotonic()

    def poll(
        self, timeout: float = 0, include_prefetched: bool = True, *,
        ordinary_action_id: int | None = None, one_shot: bool = False,
    ) -> list[dict]:
        """Fetch events newer than cursor. one_shot bounds this to one HTTP read."""
        if observation_superseded():
            return []  # Any client write here would land on the replacement binding.
        self.poll_error = None
        self._refresh_dynamic_slot()
        self._last_poll_foreign_action_boundary = False
        self._last_poll_held_for_advance = False
        self._last_poll_line_held = False
        self._last_poll_title_waiting = False
        self._last_poll_shown_decision = None
        self._last_poll_fast_screen = False
        self._last_poll_screen = None
        self._last_poll_screen_read = False
        self._last_poll_game_state = None

        def partition_action_events(events: list[dict]) -> tuple[list[dict], list[dict]]:
            return partition_ordinary_action_events(events, ordinary_action_id)

        closing_state = identity_state = None
        held_prefix = []
        if (include_prefetched and getattr(self, "_prefetched_events", None)
                and self.instance_id is not None):
            code, identity_state = self._get(
                "/state", params={"since": str(self.cursor)},
                timeout=min(3.0, timeout) if timeout > 0 else 3.0)
            if observation_superseded():
                return []
            self.poll_error = self._state_read_error(code, identity_state)
            if (code != 200 or not isinstance(identity_state, dict)
                    or not identity_state.get("instance_id")):
                # Keep held rows, but do not present an unvalidated timeline.
                return []
            rebound = self._observe_instance(identity_state)
            if not rebound and identity_state.get("status") == "ended":
                # This same-generation read already carries the tail after
                # the parked rows. Deliver it through the ordinary ledger and
                # ownership filters before wait can report closure.
                closing_state = identity_state

        if include_prefetched and getattr(self, "_prefetched_events", None):
            events = self._take_held_events()
            events, retained = partition_action_events(events)
            if retained:
                self._last_poll_foreign_action_boundary = True
                self._hold_events(retained)
            if events:
                delivered_keys = []
                for event in events:
                    try:
                        key = (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
                    except (AttributeError, TypeError, ValueError):
                        continue
                    if key[0] > 0 and key[1] > 0:
                        delivered_keys.append(key)
                self._record_delivered_action_events(delivered_keys)
                # A load observer can have read past the boundary even
                # when the requested load failed. Report its skipped rows
                # before delivering the held story, as in the fresh poll.
                floor = getattr(self, "_abandoned_story_floor", None)
                if floor and self.cursor >= floor - 1:
                    self._abandoned_story_floor = None
                    notice = self._pop_load_skip_notice()
                    if notice is not None:
                        events.insert(0, notice)
                if retained or closing_state is None:
                    # A private poll inside wait does not publish this row.
                    # Retain the timeline for the outer wait if it returns it.
                    prompt = next((e for e in reversed(events) if e.get("type") == "input_request"), None)
                    if prompt and identity_state:
                        self._input_event_timeline = prompt, identity_state.get("decision")
                    publish_polled_input(self, events, identity_state)
                    return self._tag_late_command_receipts(events)
                held_prefix = events
            if retained:
                # The retained row is an ordering fence, not merely a filter.
                # A fresh /state read here could expose later durable rows and
                # let them leapfrog the foreign action still in prefetch.
                return []

        deadline = time.monotonic() + timeout if timeout > 0 else 0

        while True:
            params = {"since": str(self.cursor)} if self.cursor > 0 else {}
            if closing_state is not None:
                code, data = 200, closing_state
                closing_state = None
            else:
                if cancellation_requested():
                    return []
                request_timeout = 3.0
                if timeout > 0:
                    request_timeout = min(request_timeout, max(0.0, deadline - time.monotonic()))
                    if request_timeout <= 0:
                        return []
                code, data = self._get("/state", params=params, timeout=request_timeout)
            if observation_superseded():
                # A takeover replaced this binding while the read was in
                # flight. Its cursor, prefetch and identity are not ours.
                return []
            self.poll_error = self._state_read_error(code, data)
            events: list[dict] = []

            if code == 200 and data:
                if self._observe_instance(data) and params:
                    # This response was filtered using another incarnation's
                    # cursor. Fetch the new stream from its beginning.
                    continue
                self.reservation_ended = bool(data.get("reservation_ended"))
                # A closed stream is a fact this read already carries; later
                # zero-budget waits report it without post-deadline traffic.
                self._stream_closed_seen = data.get("status") == "ended"
                self._stream_process = data.get("process") if self._stream_closed_seen else None
                events = data.get("transcript", [])
                gap_notices = self._transcript_gap_notices(data)
                read = reset_read_position(getattr(self, '_reset_gap_cursor', None),
                                           getattr(self, '_reset_read_held_min', None))
                if read is not None:
                    # A restart carries its final story with the old sequence
                    # numbers; rows this client already showed stay shown.
                    shown = [e for e in events if int(e.get("_seq", 0) or 0) <= read]
                    if shown:
                        events = [e for e in events if int(e.get("_seq", 0) or 0) > read]
                        self.cursor = max(self.cursor, max(int(e.get("_seq", 0) or 0) for e in shown))
                events = gap_notices + events
                self._forget_reset_gap()
                self._observe_action_delivery_generation(data.get("reset_generation"))
                self._remember_actionable_state(data)
                self._last_poll_game_state = data.get("game_state")
                if getattr(self, "_shown_controls", None):
                    self._shown_controls = still_shown_controls(
                        self._shown_controls, data.get("game_state"), events)
                from .lifecycle import held_for_advance, line_held_for_click, title_waiting
                self._last_poll_held_for_advance = held_for_advance(data)
                self._last_poll_line_held = line_held_for_click(data)
                self._last_poll_title_waiting = title_waiting(data)
                _poll_screen = data.get("screen")
                self._last_poll_screen = (_poll_screen if isinstance(_poll_screen, dict) and _poll_screen
                                          else None)
                # The bridge reports "screen" on every poll, None when it has
                # cleared it (a new game, a load reset): that is news too.
                self._last_poll_screen_read = "screen" in data
                if "gameplay_seen" in data:
                    self._last_gameplay_seen = bool(data.get("gameplay_seen"))
                pending = self._enrich_pending_from_state(data.get("pending_request"), data)
                self._remember_pending(pending)
                if pending and pending.get("type") == "input_request":
                    self._pending_timeline = pending, data.get("decision")
                self._last_poll_shown_decision = (
                    pending if self._decision_already_shown(pending, data) else None)

                # Stale cursor detection (game restarted).
                if not events and self.cursor > 0:
                    counter = data.get("event_counter", 0)
                    if 0 < counter < self.cursor:
                        self.cursor = 0
                        self._abandoned_story_floor = None
                        if one_shot:
                            return []
                        continue
                self._state_poll_serial = (getattr(self, "_state_poll_serial", 0) + 1)

            if (not events and code == 200 and data
                    and (getattr(self, "_load_parked_unread", None) or self._reading_position_lost)):
                # Nothing new to read: a skip notice still goes out now,
                # before the reader acts at the current decision.
                events = [notice for notice in (self._pop_reading_position_notice(),
                                                self._pop_load_skip_notice())
                          if notice is not None]
            if not events and held_prefix:
                # The reset gap filter may have consumed the entire tail.
                publish_polled_input(self, held_prefix, data)
                return self._tag_late_command_receipts(held_prefix)
            if events:
                max_seq = max(e.get("_seq", 0) for e in events)
                if max_seq > self.cursor:
                    self.cursor = max_seq
                floor = getattr(self, "_abandoned_story_floor", None)
                if floor:
                    # Same-stream load: skip the abandoned timeline's story,
                    # never its endings or lifecycle facts. Unread lines are
                    # not dropped silently: the reader is told how many it
                    # did not get and where they are.
                    kept = [e for e in events if e.get("event_gap")
                            or int(e.get("_seq", 0) or 0) >= floor
                            or _timeline_history_row(e, self._command_receipt_watches)]
                    kept_ids = {id(e) for e in kept}
                    # Truly skipped: unread story rows, never one an action's
                    # scoped read already showed; plus story parked for the
                    # next wait when the load came.
                    self._note_abandoned_unread([e for e in events if id(e) not in kept_ids])
                    events = kept
                    if self.cursor >= floor - 1:
                        self._abandoned_story_floor = None  # every abandoned row is read
                notice = self._pop_load_skip_notice()
                if notice is not None:
                    # Wherever the load dropped them (generation change, the
                    # load reply's retain, this read): one notice.
                    events = [notice] + events
                notice = self._pop_reading_position_notice(events)
                if notice is not None:
                    events = [notice] + events
                # Establish the chronology fence on the raw sequence. A row
                # already present in the cross-lane delivery ledger still
                # separates the prefix from everything that followed it.
                events, retained = partition_action_events(events)
                if retained:
                    self._last_poll_foreign_action_boundary = True
                    # This suffix came from a fresh durable-state read, not
                    # the prefetch lane. Do not re-prefetch action rows already
                    # delivered by a scoped receipt. (Ledger-marked rows that
                    # are already in _prefetched_events remain pending: command
                    # observation is not user delivery.) The raw row still
                    # establishes the chronology fence above.
                    retained_for_prefetch = []
                    for event in retained:
                        try:
                            key = (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
                        except (AttributeError, TypeError, ValueError):
                            key = (0, 0)
                        if key[0] > 0 and self._action_event_was_delivered(key):
                            continue
                        if event.get("restored_snapshot"):
                            continue  # rule A: never delivered, on either lane
                        retained_for_prefetch.append(event)
                    self._hold_events(retained_for_prefetch)
                events = [
                    event for event in events
                    if not self._action_event_was_delivered((
                        int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0),
                    ))
                ]
                events = [e for e in events if not e.get("restored_snapshot")]
                # Symmetric ledger: record what the ORDINARY path just served
                # so an explicit scoped drain (recovery by nonce) does not
                # redeliver it.  Pruning by cursor would defeat that — a
                # transaction's events stay drainable by nonce long after the
                # ordinary cursor has passed them.
                self._record_delivered_action_events(
                    (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
                    for event in events
                    if event.get("action_id")
                )
                if held_prefix or events:
                    events = held_prefix + events
                    publish_polled_input(self, events, data)
                    return self._tag_late_command_receipts(events)
                if retained:
                    # Fence-emptied batch. The retained rows are an ordering
                    # fence, not merely a filter: a retry read here could
                    # expose later durable rows and let them leapfrog the
                    # foreign action still parked in prefetch. Mirror the
                    # prefetch branch and let the caller's next wait drain
                    # the fence first. (A ledger-emptied batch, with nothing
                    # retained, may keep reading.)
                    return []
                if one_shot:
                    return []
                continue

            # A closed stream delivers nothing more: stop the long poll so the
            # caller can report the closure instead of idling to its deadline.
            if code == 200 and data and data.get("status") == "ended":
                return []
            if self._last_poll_held_for_advance:
                return []
            if (not events and code == 200 and data and getattr(self, "_caller_wait", False)
                    and not self._active_action_nonces and not self._prefetched_events
                    and not data.get("pending_request")
                    and self._shown_screen_still_awaits_action(data)):
                # This very read confirmed the delivered frame. Let wait check
                # pending and the live screen now instead of idling in poll.
                self._last_poll_fast_screen = True
                return []
            if ((self._last_poll_line_held or self._last_poll_title_waiting
                    or self._last_poll_shown_decision) and timeout > 0
                    and time.monotonic() - (deadline - timeout) >= HELD_LINE_QUIET_SECONDS):
                # The caller (wait) decides whether its own quiet has passed.
                return []

            # Bridge-down early exit: once the connection-failure threshold
            # trips, don't burn the rest of the poll timeout hammering a
            # dead socket.  Callers (the wait loops) own the reconnect
            # backoff policy and can distinguish "no new events" from
            # "bridge unreachable" via the connectivity tracker.
            if not self._bridge_up:
                return []

            # Access-denied early exit: a 403 (reserved slot / require-token
            # bridge, wrong or missing token) is deterministic for this
            # session — burning the rest of the poll window cannot succeed.
            # Pending registration (409) likewise belongs to the caller's
            # startup policy, rather than repeated reads inside one poll.
            # Callers see the refusal via last_http_status.
            if code in (401, 403, 409, 410):
                return []

            if one_shot or timeout <= 0 or time.monotonic() >= deadline:
                return []

            elapsed = time.monotonic() - (deadline - timeout)
            time.sleep(compute_poll_backoff_delay(elapsed))

    def _poll_pending(
        self,
        retries: int = 5,
        delay: float = 0.2,
        *,
        deadline: float | None = None,
    ) -> dict | None:
        """Poll /pending with retries for race-condition tolerance.

        Checks the cached pending from the last poll() first to avoid
        a round-trip race where /pending is cleared between /state and
        the separate /pending request.
        """
        # Fast path: use pending cached from the last poll() /state response.
        # Freshness-gated: an old cache entry no longer speaks for the
        # bridge — the request may have been resolved (auto-advance,
        # native click, another client) since it was written. Stale
        # entries fall through to the authoritative /pending below.
        if observation_superseded():
            return None
        cached = self._fresh_cached_pending()
        if cached is None and self._last_poll_pending is not None:
            self._last_poll_pending = None  # discard stale cache
        if cached is not None:
            rid = cached.get("id")
            if rid and rid == self._acted_request_id:
                self._last_poll_pending = None  # consume so we don't re-check
                # stale — fall through to /pending endpoint
            else:
                self._last_poll_pending = None  # consume
                return cached

        for _i in range(retries):
            if cancellation_requested():
                return None
            request_timeout = 2.0
            if deadline is not None:
                request_timeout = min(
                    request_timeout, max(0.0, deadline - time.monotonic()))
                if request_timeout <= 0:
                    return None
            code, data = self._get("/pending", timeout=request_timeout)
            if code == 200 and data:
                pending = data.get("pending")
                if pending is not None:
                    rid = pending.get("id")
                    if rid and rid == self._acted_request_id:
                        sleep_s = delay
                        if deadline is not None:
                            sleep_s = min(
                                sleep_s, max(0.0, deadline - time.monotonic()))
                        if sleep_s > 0:
                            time.sleep(sleep_s)
                        continue
                    if rid:
                        self._acted_request_id = None
                    if pending.get("type") == "input_request":
                        self._pending_timeline = pending, data.get("decision")
                    return pending
            sleep_s = delay
            if deadline is not None:
                sleep_s = min(
                    sleep_s, max(0.0, deadline - time.monotonic()))
            if sleep_s > 0:
                time.sleep(sleep_s)
        # Exhausted retries — clear acted flag so the next call
        # accepts the pending.  Covers pre_resolve_steps where
        # the same pending ID stays active after a choice step.
        if observation_superseded():
            return None  # The acted flag is the replacement binding's.
        self._acted_request_id = None
        return None



    def _act_decision_deadline(self, nonce: str, command: dict) -> float:
        """Bind a wire expiry once, before IO, without extending it on retry."""
        expires = command.get('decision_expires_at', 0)
        cached = self._act_decision_deadlines.get(nonce)
        if cached is None or cached[0] != expires:
            import math
            remaining = 0.0
            try:
                if type(expires) in (int, float) and math.isfinite(expires):
                    remaining = min(_AUTO_ACTION_NONCE_MAX_AGE_SECONDS,
                                    max(0.0, expires - time.time()))
            except OverflowError:
                pass
            deadline = time.monotonic() + remaining
            if cached is not None:
                deadline = min(deadline, cached[1])
            # An interrupted, unadmitted attempt must not accumulate metadata.
            # Keep established continuations and at most this unsent attempt.
            for old in list(self._act_decision_deadlines):
                if (old != nonce and old not in self._active_action_nonces
                        and old not in self._uncertain_act_commands
                        and old not in self._accepted_act_commands
                        and old not in self._retained_drag_commands):
                    self._act_decision_deadlines.pop(old, None)
            cached = (expires, deadline)
            self._act_decision_deadlines[nonce] = cached
        return cached[1]

    def _act_decision_expired(self, nonce: str, command: dict) -> bool:
        """Resolve the deadline before sampling the time used to compare it."""
        deadline = self._act_decision_deadline(nonce, command)
        return time.monotonic() >= deadline

    def _action_nonce_age_deadline(self, nonce: str) -> float:
        """Convert a persisted age once, without rebasing it on clock changes."""
        started = self._action_nonce_started.setdefault(nonce, time.time())
        cached = self._action_nonce_age_deadlines.get(nonce)
        if cached is None or cached[0] != started:
            # A restored timestamp can shorten this process's window. A future
            # timestamp (clock correction between runs) never grants extra age.
            remaining = min(_AUTO_ACTION_NONCE_MAX_AGE_SECONDS,
                max(0.0, started + _AUTO_ACTION_NONCE_MAX_AGE_SECONDS - time.time()))
            cached = (started, time.monotonic() + remaining)
            self._action_nonce_age_deadlines[nonce] = cached
        return cached[1]

    def _track_action_nonce(
        self, nonce: str, action_id: object = None,
    ) -> None:
        """Register a nonce as auto-selectable by a plain wait()."""
        self._action_serial = getattr(self, "_action_serial", 0) + 1
        try:
            normalized_action_id = int(action_id or 0)
        except (TypeError, ValueError):
            normalized_action_id = 0
        boundary_floor = getattr(
            self, "_action_boundary_floor_by_nonce", {},
        ).get(nonce, 0)
        if (
            boundary_floor > 0
            and normalized_action_id > 0
            and normalized_action_id < boundary_floor
        ):
            self._retire_auto_action_nonce(nonce, "timeline_reset")
            return
        # Re-posting a nonce is idempotent recovery of the same logical act.
        # It cannot revive an act already proven to belong to an old timeline.
        if self._auto_action_nonce_retired.get(nonce) == "timeline_reset":
            return
        self._auto_action_nonce_retired.pop(nonce, None)
        if nonce not in self._active_action_nonces:
            self._active_action_nonces.append(nonce)
        self._remember_action_id(nonce, normalized_action_id)
        self._action_nonce_started.setdefault(nonce, time.time())
        self._action_nonce_age_deadline(nonce)
        command = self._uncertain_act_commands.get(nonce)
        if command is not None:
            self._act_decision_deadline(nonce, command)
        self._action_nonce_unknown_streak.setdefault(nonce, 0)

    def _remember_action_id(self, nonce: str, action_id: object) -> None:
        """Attach bridge identity without changing nonce lifecycle state."""
        try:
            normalized_action_id = int(action_id or 0)
        except (TypeError, ValueError):
            normalized_action_id = 0
        if normalized_action_id > 0:
            identities = getattr(self, "_action_ids_by_nonce", None)
            if identities is None:
                identities = {}
                self._action_ids_by_nonce = identities
            identities[nonce] = normalized_action_id


    def action_nonces_for_boundary(self, action_id: object) -> list[str]:
        """Return active actions not proven to predate a lifecycle boundary."""
        try:
            normalized_action_id = int(action_id or 0)
        except (TypeError, ValueError):
            return []
        if normalized_action_id <= 0:
            return []
        identities = getattr(self, "_action_ids_by_nonce", {})
        # Bridge action ids are monotonic. A delayed boundary for N cannot
        # invalidate N, a newer accepted action, or an acceptance_unknown
        # action whose bridge id was lost with its response.
        return [
            nonce for nonce in self._active_action_nonces
            if nonce not in identities
            or identities.get(nonce, 0) >= normalized_action_id
        ]

    def mark_action_boundary_floor(
        self, nonces, action_id: object,
    ) -> None:
        """Fence unresolved nonces against receipts older than a lifecycle."""
        try:
            normalized_action_id = int(action_id or 0)
        except (TypeError, ValueError):
            return
        if normalized_action_id <= 0:
            return
        identities = getattr(self, "_action_ids_by_nonce", {})
        floors = getattr(self, "_action_boundary_floor_by_nonce", None)
        if floors is None:
            floors = {}
            self._action_boundary_floor_by_nonce = floors
        active = set(self._active_action_nonces)
        for nonce in nonces or ():
            if nonce not in active or nonce in identities:
                continue
            floors[nonce] = max(floors.get(nonce, 0), normalized_action_id)

    def _retire_auto_action_nonce(self, nonce: str, reason: str) -> None:
        """Drop a nonce from AUTO selection.

        Explicit waits still reach ordinary retired transactions. A
        ``timeline_reset`` is stronger: it tombstones an action proven to
        predate the active story timeline, whose replay would resurrect
        abandoned story or decisions.
        """
        if nonce in self._active_action_nonces:
            self._active_action_nonces.remove(nonce)
        getattr(self, "_action_ids_by_nonce", {}).pop(nonce, None)
        getattr(self, "_action_numbers_by_nonce", {}).pop(nonce, None)
        getattr(self, "_action_boundary_floor_by_nonce", {}).pop(nonce, None)
        self._action_nonce_started.pop(nonce, None)
        self._action_nonce_age_deadlines.pop(nonce, None)
        self._act_decision_deadlines.pop(nonce, None)
        self._action_nonce_unknown_streak.pop(nonce, None)
        self._uncertain_act_commands.pop(nonce, None)
        self._accepted_act_commands.pop(nonce, None)
        self._retained_drag_commands.pop(nonce, None)
        if self._auto_action_nonce_retired.get(nonce) != "timeline_reset":
            if reason in PERSISTED_ACTION_RETIREMENTS:
                self._auto_action_nonce_retired[nonce] = reason
            else:
                # Ordinary completed actions need no client tombstone: an
                # explicit retry reads the bridge receipt. Keep only evidence
                # that prevents resending uncertainty or reviving an old timeline.
                self._auto_action_nonce_retired.pop(nonce, None)

    def retire_auto_action_nonces(
        self,
        reason: str,
        *,
        preserve_nonce: str | None = None,
        preserve_nonces=None,
    ) -> None:
        """Stop automatic drains, tombstoning proven old-timeline actions."""
        preserved = set(preserve_nonces or ())
        if preserve_nonce is not None:
            preserved.add(preserve_nonce)
        for nonce in list(self._active_action_nonces):
            if nonce in preserved:
                continue
            self._retire_auto_action_nonce(nonce, reason)

    def _next_auto_action_nonce(self) -> str | None:
        """Oldest auto-selectable in-flight action, skipping stuck ones.

        A nonce that never settles used to hijack every plain ``wait()``
        forever: removal happened only on settled/failed/rejected, and 404s
        were swallowed on the auto path.  Two escape hatches bound that — an
        age cap and a consecutive-unknown streak. Both drop the nonce from
        AUTO selection only; ``wait(action_nonce=...)`` still reaches them.
        Timeline-reset tombstones are handled separately and suppress their
        abandoned transaction even when addressed explicitly.
        """
        for nonce in list(self._active_action_nonces):
            command = self._uncertain_act_commands.get(nonce)
            if command is not None and self._act_decision_expired(nonce, command):
                self._retire_auto_action_nonce(nonce, 'outcome_unconfirmed')
                # Retirement is an outcome the caller must see once, not
                # bookkeeping that can silently disappear from plain wait.
                return nonce
            age_deadline = self._action_nonce_age_deadline(nonce)
            if time.monotonic() >= age_deadline:
                self._retire_auto_action_nonce(nonce, "outcome_unconfirmed" if command is not None else "age_cap")
                return nonce
            if (
                self._action_nonce_unknown_streak.get(nonce, 0)
                >= _AUTO_ACTION_NONCE_UNKNOWN_STREAK
            ):
                self._retire_auto_action_nonce(nonce, "unknown_streak")
                return nonce
            return nonce
        return None

    def _unresolved_action_view(self, nonce, latest=None, lookup_error=None):
        """A local wait limit cannot prove that an occurrence did not run."""
        return build_unresolved_action_view(
            nonce, latest=latest, lookup_error=lookup_error,
            retired_reason=self._auto_action_nonce_retired.get(nonce),
        )

    def _wait_action_transaction(
        self, action_nonce: str, *, timeout: float,
        on_events: Optional[Callable[[list[dict]], Any]] = None, min_wait: float = 0,
        unknown_is_pending: bool = True, return_on_admission: bool = False,
        include_unowned_prefetch: bool = False, return_on_recovery: bool = False,
    ) -> WaitResult:
        """Drain one accepted act without consuming unrelated events.

        *return_on_recovery* is for a plain wait() that picked this nonce
        itself: once the bridge flags the act ``recovery_required`` (the shim
        never confirmed it), return that guidance instead of waiting out the
        whole timeout on a game that may be hung. A wait on an explicit nonce
        keeps waiting, since the caller asked for that receipt.

        *return_on_admission* is for the ACT path only: once the bridge
        reports ``admission_open`` it has decided this transaction may be
        stepped over, so the caller can stop burning its result timeout and
        decide whether to retry.  A plain ``wait()`` must NOT set it — late
        story text belongs to this transaction until it settles, and returning
        early there would hand the caller a drain that is not finished.
        """
        deadline = time.monotonic() + timeout
        uncertain = self._uncertain_act_commands.get(action_nonce)
        if uncertain is not None:
            self._act_decision_deadline(action_nonce, uncertain)

        # The post-action observation window matters for a scoped drain exactly
        # as much as for an ordinary wait: trailing story output keeps arriving
        # for a moment after the transaction reports settled.  New displayable
        # events extend the window, mirroring wait()'s own min_wait.
        min_wait_until = time.monotonic() + min_wait if min_wait > 0 else 0.0
        all_events: list[dict] = []
        unpositioned: dict[int, dict] = {}
        latest: dict | None = None
        lookup_error: dict | None = None
        resubmitted = False
        def finish(**fields):
            # Every exit carries the same occurrence evidence, including
            # interruption after a non-empty event callback and zero budget.
            fields["transaction"] = self._unresolved_action_view(
                action_nonce, fields.get("transaction"), lookup_error)
            result = WaitResult(**fields)
            if observation_superseded():
                # A takeover rebound this client: return this wait's own
                # observation and leave the replacement's closure alone.
                result.interrupted = True
                return result
            # Closure is a persistent fact, not a one-time delivery.
            if result.stream_closed:
                self._stream_closed_seen = True
            elif getattr(self, "_stream_closed_seen", False):
                if self._prefetched_events:
                    # The prefix read saw the end, but this receipt could
                    # only claim rows before another action. Keep the final
                    # rows together and prevent transcript rescue across it.
                    result.foreign_action_boundary = True
                    result.pending = result.screen = None
                else:
                    result.stream_closed = True
            return result

        first_lookup = True
        while ((first_lookup and timeout == 0) or time.monotonic() < deadline) and not cancellation_requested():
            first_lookup = False
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0 and timeout != 0:
                break
            code, data = self._get(
                "/transaction",
                params={"action_nonce": action_nonce},
                timeout=3.0 if timeout == 0 else min(3.0, remaining),
            )
            if observation_superseded():
                # A takeover rebound this client during the read; every
                # ledger below now belongs to the replacement binding.
                return WaitResult(events=all_events, interrupted=True)
            if code == 200 and data:
                lookup_error = None
                known_command = self._uncertain_act_commands.pop(action_nonce, None)
                if known_command is not None:
                    self._accepted_act_commands[action_nonce] = known_command
                self._action_nonce_unknown_streak[action_nonce] = 0
                latest = data.get("transaction") or {}
                self._remember_action_id(action_nonce, latest.get("action_id"))
                try:
                    revealed_action_id = int(latest.get("action_id", 0) or 0)
                except (TypeError, ValueError):
                    revealed_action_id = 0
                boundary_floor = getattr(
                    self, "_action_boundary_floor_by_nonce", {},
                ).get(action_nonce, 0)
                if (
                    boundary_floor > 0
                    and revealed_action_id > 0
                    and revealed_action_id < boundary_floor
                ):
                    self._retire_auto_action_nonce(action_nonce, "timeline_reset")
                raw_events = latest.pop("events", []) or []
                terminal = latest.get("transaction_state") in {"settled", "failed", "rejected"}
                # With no wait budget, finish one available terminal receipt
                # (one prefix read and ack). Pending acts get just the lookup.
                finish_now = timeout == 0 and terminal
                # Scoped receipts omit unattributed ADV rows. Automatic waits
                # fetch the ordinary prefix before publishing newer receipt
                # rows. Do this before checking generation: /state can reveal
                # a timeline reset that makes this receipt stale.
                receipt_seq = max((_event_seq(e) for e in raw_events), default=0)
                if include_unowned_prefetch and receipt_seq > self.cursor:
                    remaining = max(0.0, deadline - time.monotonic())
                    poll_serial = self._state_poll_serial
                    if remaining > 0 or finish_now:
                        prefix = poll_unpublished(self,
                            timeout=min(1.0, remaining), include_prefetched=False, one_shot=True,
                        )
                        if observation_superseded():
                            return WaitResult(events=all_events, interrupted=True)
                        self._hold_events(prefix, chronological=True)
                    if self._state_poll_serial == poll_serial:
                        latest = hold_back_unprefetched_receipt(latest)
                        if self.last_http_status in (401, 403, 410) or time.monotonic() >= deadline:
                            break
                        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                        continue
                transaction_generation = self._action_delivery_generation(
                    latest.get("reset_generation"))
                authoritative_generation = getattr(self, "_action_delivery_reset_generation", None)
                stale_transaction = (
                    (
                        transaction_generation is not None
                        and authoritative_generation is not None
                        and transaction_generation < authoritative_generation
                    )
                    or (self._auto_action_nonce_retired.get(action_nonce) == "timeline_reset")
                )
                settled_pending = (None if stale_transaction else latest.get("settled_pending"))
                settled_screen = (None if stale_transaction else latest.get("settled_screen"))
                source_id, source_after, source_through = compute_receipt_source_window(
                    latest, raw_events,
                )
                prefetched_events = []
                if not stale_transaction:
                    prefetched_events = self._claim_prefetched_action_events(
                        latest.get("action_id"), include_unowned=include_unowned_prefetch,
                        source_id=source_id, source_after=source_after, source_through=source_through,
                    )
                prefetched_keys = set()
                events = []
                for event in prefetched_events:
                    try:
                        key = (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
                        if key in prefetched_keys:
                            continue
                        if key[0] > 0 and key[1] > 0:
                            prefetched_keys.add(key)
                            self._record_delivered_action_events(
                                [key], reset_generation=transaction_generation,
                            )
                    except (AttributeError, TypeError, ValueError):
                        pass
                    events.append(event)
                for offset, event in enumerate(raw_events):
                    if stale_transaction:
                        continue
                    try:
                        key = (int(event.get("action_id", 0) or 0), int(event.get("_seq", 0) or 0))
                        # Retired receipts bypass the live stream. Map outbox
                        # positions 0, 1, ... to -1, -2, ... so zero is never
                        # mistaken for a missing position across CLI restarts.
                        if not key[1] and event.get("type") == "command_result":
                            retired_key = retired_receipt_delivery_key(event)
                            if retired_key is None:
                                # No lasting claim. While this drain defers its
                                # ack, repeated polls can return the same row.
                                cursor = latest.get("delivery_cursor")
                                if type(cursor) is int:
                                    index = cursor + offset
                                    if unpositioned.get(index) == event:
                                        continue
                                    unpositioned[index] = event
                                events.append(event)
                                continue
                            key = retired_key
                        if key in prefetched_keys:
                            continue
                        if self._action_event_was_delivered(
                            key, reset_generation=transaction_generation,
                        ):
                            continue
                        self._record_delivered_action_events(
                            [key], reset_generation=transaction_generation,
                        )
                    except (TypeError, ValueError):
                        pass
                    events.append(event)
                events.sort(key=_event_seq)
                if settled_pending and settled_pending.get("type") == "input_request":
                    self._pending_timeline = settled_pending, latest.get("settled_input_timeline")
                timeline = latest.get("input_event_timeline")
                if isinstance(timeline, dict) and timeline.get("seq") is not None:
                    for event in reversed(events):
                        if event.get("type") == "input_request" and event.get("_seq") == timeline["seq"]:
                            self._input_event_timeline = event, timeline
                            break
                all_events.extend(events)
                if should_renew_applied_action_age(
                    is_active=action_nonce in self._active_action_nonces,
                    stale_transaction=stale_transaction,
                    transaction_state=latest.get("transaction_state"),
                    revealed_action_id=revealed_action_id, delivered_events=events,
                ):
                    self._action_nonce_started[action_nonce] = time.time()
                    self._action_nonce_age_deadline(action_nonce)
                if events and min_wait_until:
                    min_wait_until = max(
                        min_wait_until, time.monotonic() + _SCOPED_DRAIN_EXTEND_SECONDS,
                    )
                if on_events and events:
                    try:
                        if on_events(events):
                            return finish(
                                events=all_events, pending=settled_pending, screen=settled_screen,
                                interrupted=True, transaction=latest,
                            )
                    except Exception:
                        pass
                if transport_health(getattr(self, "_transport_status", {}))["aborts_inflight_waits"]:
                    break
                caption_received = getattr(on_events, "caption_received", None)
                caption_ready = callable(caption_received) and caption_received(settled_pending) is True
                if caption_ready:
                    min_wait_until = 0.0
                # recovery_required is a warning, not an outcome: the act can
                # still complete, so keep waiting on it until the deadline.
                state = latest.get("transaction_state")
                terminal_observation_open = terminal and time.monotonic() < min_wait_until
                # A terminal transaction can still receive bounded trailing
                # story output. Do not acknowledge/compact it until the
                # observation window closes; local event dedup makes replayed
                # reads harmless in the meantime.
                ack_ok = not raw_events and not terminal_observation_open
                if raw_events and not terminal_observation_open:
                    ack_end = latest.get("delivery_end")
                    if ack_end is not None:
                        remaining = 3.0 if finish_now else deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        ack_code, _ = self._get(
                            "/transaction", params={"action_nonce": action_nonce, "ack": str(ack_end)},
                            timeout=min(3.0, remaining),
                        )
                        if observation_superseded():
                            return finish(events=all_events, pending=settled_pending,
                                          screen=settled_screen, transaction=latest)
                        ack_ok = ack_code == 200
                if terminal and ack_ok and time.monotonic() >= min_wait_until:
                    self._retire_auto_action_nonce(action_nonce, state)
                    return finish(
                        events=all_events, pending=settled_pending, screen=settled_screen,
                        transaction=latest,
                    )
                if (
                    return_on_recovery
                    and latest.get("recovery_required")
                    and ack_ok
                    and time.monotonic() >= min_wait_until
                ):
                    # Not retired: the nonce stays recoverable by an explicit
                    # wait, and a late receipt still settles it.
                    return finish(
                        events=all_events, pending=settled_pending, screen=settled_screen,
                        transaction=latest,
                    )
                if (
                    return_on_admission
                    and (latest.get("admission_open") or caption_ready)
                    and ack_ok
                    and time.monotonic() >= min_wait_until
                ):
                    # Still pending, so the nonce is deliberately NOT retired:
                    # whatever this transaction says later is still recoverable
                    # by nonce, and by a plain wait() in the meantime.
                    return finish(
                        events=all_events, pending=settled_pending, screen=settled_screen,
                        transaction=latest,
                    )
                if ack_ok and self._auto_action_nonce_retired.get(action_nonce) in UNCONFIRMED_ACTION_RETIREMENTS:
                    return finish(events=all_events, pending=settled_pending,
                        screen=settled_screen,
                        transaction=latest)
            elif code == 404 and action_nonce in self._uncertain_act_commands:
                command = self._uncertain_act_commands[action_nonce]
                decision_deadline = self._act_decision_deadline(action_nonce, command)
                current = self._preflight_state(max(0.001, deadline - time.monotonic()))
                if not current:
                    return finish(events=all_events, transaction={
                        'action_nonce': action_nonce, 'transaction_state': 'acceptance_unknown',
                        'pending': True, 'reason': 'bridge_unreachable',
                    })
                if not validate_uncertain_act_resubmission(
                    command, current, now_mono=time.monotonic(), decision_deadline=decision_deadline,
                ):
                    self._retire_auto_action_nonce(action_nonce, 'outcome_unconfirmed')
                    return finish(events=all_events, transaction={
                        'action_nonce': action_nonce, 'transaction_state': 'acceptance_unknown',
                        'pending': False, 'reason': 'outcome_unconfirmed',
                        'auto_selection_retired': True,
                        'error': 'The original decision expired or changed. The action outcome remains unconfirmed; its payload will not be resent. Read the current state instead of repeating the action.',
                    })
                if not resubmitted and deadline > time.monotonic():
                    resubmitted = True
                    retry_code, retry = self._post_continuation('/command', command,
                        timeout=min(3.0, deadline - time.monotonic()))
                    if retry_code == 200 and retry:
                        self._accepted_act_commands[action_nonce] = self._uncertain_act_commands.pop(action_nonce)
                        self._track_action_nonce(action_nonce, retry.get('action_id'))
                        latest = retry
                        continue
                    if retry_code in (400, 409, 410):
                        self._retire_auto_action_nonce(action_nonce, 'outcome_unconfirmed')
                        return finish(events=all_events, transaction={
                            'action_nonce': action_nonce, 'transaction_state': 'acceptance_unknown',
                            'pending': False, 'reason': 'outcome_unconfirmed',
                            'retry_refusal': retry, 'auto_selection_retired': True,
                        })
                lookup_error = {'action_nonce': action_nonce,
                                'transaction_state': 'acceptance_unknown', 'pending': True}
            else:
                directive, latest, lookup_error = classify_transaction_poll_error(
                    self, code, data, action_nonce=action_nonce, latest=latest,
                    lookup_error=lookup_error, unknown_is_pending=unknown_is_pending,
                    unknown_streak_limit=_AUTO_ACTION_NONCE_UNKNOWN_STREAK,
                )
                if directive == "finish":
                    return finish(events=all_events, transaction=latest)
                if directive == "break":
                    break
            if on_events:
                try:
                    if on_events([]):
                        return finish(events=all_events, interrupted=True, transaction=latest)
                except Exception:
                    pass
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        result = finish(events=all_events, transaction=latest, interrupted=cancellation_requested())
        # An applied click can still own the next lines. Record the end of
        # this read without retiring the transaction or implying a menu.
        if (not result.stop_reason and not result.interrupted and not result.stream_closed
                and (latest or {}).get("transaction_state") == "applied"
                and time.monotonic() >= deadline):
            result.stop_reason = "deadline"
        return result

    def _observe_new_anomaly(self, anomaly: Any) -> bool:
        """True the first time this latched anomaly is seen."""
        key = compute_anomaly_key(anomaly)
        if key is None or key == getattr(self, "_last_observed_anomaly_key", None):
            return False
        self._last_observed_anomaly_key = key
        return True

    def screen_decision_boundary(self):
        frame = (getattr(self, "last_decision_state", None) or {}).get("game_state") or {}
        return self.cursor, frame.get("interaction_serial")

    @_record_wait_input
    def wait(
        self,
        timeout: float = 60,
        on_events: Optional[Callable[[list[dict]], Any]] = None,
        min_wait: float = 0,
        action_nonce: str | None = None,
        return_on_admission: bool = False,
        ordinary_only: bool = False,
        ordinary_action_id: int | None = None,
        include_unowned_prefetch: bool = False,
        deliver_through: int | None = None,
        input_boundary: tuple[int, int | None] | None = None,
    ) -> WaitResult:
        """Block until a decision point: pending choice/input, screen
        buttons with no pending request (e.g. main menu), or game end.

        If *on_events* is provided, it is called with each batch of new
        events as they arrive from the bridge AND once per idle main-
        loop iteration with an empty list (so peek-only callbacks such as
        a pending-operator-message check can interrupt even in
        quiet bridge states). The callback may return a truthy value
        to ask wait() to exit early; pure streaming callbacks that
        only push non-empty batches can cheaply return None on the
        empty-tick path. The returned WaitResult has
        ``interrupted=True`` when the callback signalled exit, with
        events/pending/screen reflecting what was observed before the
        interrupt.

        *min_wait* sets a minimum time (seconds) before early-exit
        checks (screen buttons, idle) are allowed.  Useful after
        act() to let the observation phase complete before checking.
        New displayable events extend the min_wait window.

        *return_on_admission* applies to a scoped (action_nonce) drain only
        and is for the act path: return as soon as the bridge signals
        ``admission_open`` instead of waiting out a transaction the bridge has
        already agreed to let another act step over.

        *ordinary_only* bypasses automatic transaction selection. It is used
        after an explicitly scoped receipt has finished but its story is still
        crossing onto the ordinary event lane; selecting a different active
        nonce there would attribute another action's output to this wait.
        When *ordinary_action_id* is supplied, action-attributed rows owned by
        any other transaction stay prefetched for their scoped receipt.

        *include_unowned_prefetch* gives an internally selected pre-action
        receipt the same chronological prefix as an automatic wait. Explicit
        recovery waits leave it False to retain their receipt-only scope.

        *deliver_through* (a stream position the bridge already holds, such
        as a rewind landing's frame) keeps the wait reading until it has
        delivered every row before it (see delivered_through); only then do
        its usual stops apply. Its deadline, an outage or a cancellation
        still end it.
        """
        wait_started_at = time.monotonic()
        poll_serial_at_start = getattr(self, "_state_poll_serial", 0)
        single_poll = timeout == 0
        selected_nonce = action_nonce
        selected_from_active = False
        selected_automatically = False
        if selected_nonce is None and not ordinary_only:
            selected_nonce = self._next_auto_action_nonce()
            selected_from_active = selected_nonce is not None
            selected_automatically = selected_from_active
        elif selected_nonce in self._active_action_nonces:
            selected_from_active = True
        while selected_nonce is not None:
            remaining = max(0.0, timeout - (time.monotonic() - wait_started_at))
            scoped = self._wait_action_transaction(
                selected_nonce,
                timeout=remaining,
                on_events=on_events,
                min_wait=min_wait,
                unknown_is_pending=selected_from_active,
                return_on_admission=return_on_admission,
                include_unowned_prefetch=(selected_automatically or include_unowned_prefetch),
                return_on_recovery=selected_automatically,
            )
            # An explicit recovery wait is a request for this exact receipt,
            # including an empty terminal one.  A plain wait, however, may
            # auto-select several transactions left behind by fast admission
            # returns.  Do not let an empty settled receipt end the user's
            # wait while a newer action or ordinary story output is pending.
            if action_nonce is not None:
                return scoped
            transaction = scoped.transaction or {}
            if (transaction.get("transaction_state") == "acceptance_unknown"
                    and transaction.get("pending") is False):
                # The abandoned receipt does not own the new live decision.
                # Drain its ordinary prefix before presenting it, while
                # preserving the abandoned outcome on this same response.
                # Explicit recovery waits retain their receipt-only scope.
                remaining = max(0.0, timeout - (time.monotonic() - wait_started_at))
                if remaining and not scoped.interrupted:
                    tail = self.wait(timeout=min(1.0, remaining), on_events=on_events,
                                     ordinary_only=True)
                    scoped.events.extend(tail.events)
                    scoped.pending, scoped.screen = tail.pending, tail.screen
                    scoped.stream_closed, scoped.interrupted = tail.stream_closed, tail.interrupted
                    scoped.foreign_action_boundary = tail.foreign_action_boundary
            # Only a successfully settled, empty receipt is bookkeeping that
            # a plain wait may step past.  Failures and rejections are
            # actionable diagnostics and must remain visible to the caller.
            skippable = transaction.get("transaction_state") == "settled"
            meaningful = bool(
                scoped.events
                or scoped.pending
                or scoped.screen
                or scoped.stream_closed
                or scoped.foreign_action_boundary
                or scoped.interrupted
                # Native input completion/readback is itself an outcome,
                # even when it produced no story or successor screen.
                or transaction.get("operation") in {"adjust", "drag"}
            )
            if meaningful or not skippable or remaining <= 0:
                if deliver_through is not None:
                    self._read_on_through(scoped, deliver_through, poll_serial_at_start,
                                          timeout - (time.monotonic() - wait_started_at), on_events)
                return scoped
            selected_nonce = self._next_auto_action_nonce()
            selected_from_active = selected_nonce is not None
            selected_automatically = selected_from_active

        # Auto-draining empty receipts spent part of this caller's budget.
        # Preserve the original deadline for the ordinary event loop below.
        timeout = max(0.0, timeout - (time.monotonic() - wait_started_at))

        all_events: list[dict] = []
        deadline = time.monotonic() + timeout

        def request_timeout(cap: float) -> float:
            return cap if single_poll else min(cap, max(0.0, deadline - time.monotonic()))

        def read_shown_rows() -> bool:
            # Rows this wait consumed that the reader sees in story order (a
            # notification, a stat change and an ending too): a retry will
            # not show them again. Its own bridge_down/reconnected notices and
            # bookkeeping rows were not read from the story.
            return any(isinstance(event, dict)
                       and event.get("type") not in ("bridge_down", "bridge_reconnected")
                       and row_shown_in_story_order(event)
                       for event in all_events)

        def unavailable():
            if selected_nonce is None and read_shown_rows():
                # A plain wait already read rows: it delivers them and says the
                # bridge stopped answering, not "nothing was done". A wait that
                # read nothing keeps the one outage refusal.
                return WaitResult(events=all_events, stop_reason="bridge_unavailable")
            return WaitResult(events=all_events, transaction={
                "transaction_state": "read_unavailable", "recovery_required": False,
                "reason": "bridge_unavailable", "retry_safe": True,
                "error": "Nothing was done: the bridge did not answer."})

        # The latest story read's failure (poll_error), None once a read
        # succeeds. A round whose read failed returns no decision: the
        # bridge's current one can follow story this reader has not read yet
        # (rows held in prefetch, or past the cursor).
        read_failure: dict | None = None

        def story_unread():
            # A decision the bridge last reported, not returned by this wait.
            withheld = self._fresh_unacted_cached_pending() is not None
            failure = dict(read_failure, decision_withheld=withheld)
            if read_shown_rows():
                # The rows read are delivered; the reply says the next read failed.
                return WaitResult(events=all_events, stop_reason="story_read_failed",
                                  read_failure=failure)
            return WaitResult(events=all_events, transaction={
                "transaction_state": "read_unavailable", "recovery_required": False,
                "reason": "state_read_failed", "retry_safe": True,
                "http_status": read_failure.get("http_status"),
                "error_reason": read_failure.get("reason"),
                "error": story_read_failure_text(read_failure, withheld) + "; wait again."})

        idle_rounds = 0
        screen_snapshot: dict | None = None
        # When this wait last saw the game move (its start, then each current
        # row): the held-line return needs HELD_LINE_QUIET_SECONDS of quiet.
        _held_quiet_from = time.monotonic()
        deferred_nvl_continue_sigs: set[tuple] = set()
        single_continue_seen_at: dict[str, float] = {}
        single_continue_screen_seen_at: dict[tuple, float] = {}
        _min_wait_until = time.monotonic() + min_wait if min_wait > 0 else 0
        _initial_screen_sig = None
        initial_cursor, initial_serial = input_boundary or self.screen_decision_boundary()
        if min_wait > 0 and time.monotonic() < deadline:
            try:
                code, screen_data = self._get(
                    "/screen", timeout=request_timeout(2.0))
                if code == 200 and screen_data:
                    _initial_screen_sig = screen_signature(screen_data.get("screen"))
            except Exception:
                _initial_screen_sig = None
        _unchanged_story_screen_defer_until = 0.0
        # Idle long-poll length; shorter while a sole option auto-advances, so
        # a screen that ends it without story is read again within a second.
        _poll_chunk = 5.0
        # Passive overlay snapshots are event-driven, but still dynamic. A
        # decision is ready only after the overlay has been quiet for this
        # window; every changed snapshot pushes the boundary out again.
        _passive_overlay_quiet_until = 0.0
        _latest_story_seq = 0
        _latest_story_cursor = 0
        acted_request_id_at_start = (
            self._acted_request_id if min_wait > 0 else None
        )
        # Latched once on_events returns truthy; the main loop checks
        # it each iteration and bails with interrupted=True.
        _interrupted = [False]

        def _is_acted_pending(pending: dict | None) -> bool:
            if not acted_request_id_at_start or not pending:
                return False
            return pending.get("id") == acted_request_id_at_start

        def _emit(batch: list[dict]) -> None:
            all_events.extend(batch)
            if on_events and batch:
                try:
                    if on_events(batch):
                        _interrupted[0] = True
                except Exception:
                    pass

        def _tick() -> None:
            """Give on_events a chance to signal interrupt even on
            idle iterations where no bridge batch arrived. Important
            for a pending-operator-message check — a quiet VN
            scene must not block an operator message until timeout.
            Callback receives an empty list so streaming callbacks can
            cheaply early-return."""
            if on_events and not _interrupted[0]:
                try:
                    if on_events([]):
                        _interrupted[0] = True
                except Exception:
                    pass

        import sys as _sys
        _trace_wait = bool(os.environ.get("VNFLIGHT_TRACE_WAIT"))
        def _dbg(msg: str) -> None:
            if _trace_wait:
                print(f"[wait] {msg}", file=_sys.stderr, flush=True)

        def reservation_pending() -> dict:
            return {"transaction_state": "read_unavailable", "recovery_required": False,
                    **unclaimed_reservation_error(self)}

        _dbg(f"start cursor={self.cursor} last_req={self.last_request_id} acted={self._acted_request_id} slot={self.slot_prefix}")
        _loop = 0
        reservation_waiting = False

        while (_loop == 0 and single_poll) or time.monotonic() < deadline:
            _loop += 1
            reservation_waiting = False
            # Idle-tick the callback before any work this iteration —
            # if a peek-only callback (e.g. operator-message check)
            # wants to bail, we honor it even when no bridge events
            # are arriving.
            _tick()
            if observation_superseded():
                return WaitResult(events=all_events, interrupted=True)
            # on_events asked us to bail (e.g. operator message landed).
            # Return what we have so far — events stream is still valid;
            # the caller can choose whether to re-enter wait().
            if _interrupted[0] or cancellation_requested():
                _dbg(f"loop {_loop}: on_events requested early-exit")
                return WaitResult(events=all_events,
                                  pending=self._read_through_cached_pending(),
                                  screen=screen_snapshot,
                                  interrupted=True)
            # Probe once on a new call; a failed observation is not an idle
            # game. Every caller, including MCP, needs the typed failure even
            # after the one-time streaming disconnect notice was delivered.
            if not self._bridge_up:
                _dbg(f"loop {_loop}: bridge down")
                if not self._down_notified:
                    _emit([{
                        "type": "bridge_down",
                        "text": "Game bridge is unreachable. Waiting for reconnection...",
                        "ts": time.strftime("%H:%M:%S"),
                    }])
                    self._down_notified = True
                remaining = deadline - time.monotonic()
                if remaining > 0 or single_poll:
                    self._request(
                        "GET", self._url("/status"),
                        timeout=request_timeout(2.0),
                    )
                if observation_superseded():
                    # The reconnect notice and bridge health are the replacement's.
                    return WaitResult(events=all_events, interrupted=True)
                if not self._bridge_up:
                    return unavailable()

            # Reconnection event.
            if self._reconnected:
                self._reconnected = False
                self._down_notified = False
                _emit([{
                    "type": "bridge_reconnected",
                    "text": "Game bridge reconnected.",
                    "ts": time.strftime("%H:%M:%S"),
                }])

            remaining = deadline - time.monotonic()
            if remaining <= 0 and not single_poll:
                break
            # Reading through a position the bridge already holds: one read
            # fetches the rest, without long-polling for later story.
            reading_through = (deliver_through is not None and not single_poll
                               and not self.delivered_through(deliver_through, poll_serial_at_start))
            budget = getattr(on_events, "poll_budget", None)
            if budget is not None and not reading_through:
                remaining = budget(remaining)
            if ordinary_only:
                events = poll_unpublished(self,
                    timeout=0 if single_poll else min(remaining, 5.0),
                    ordinary_action_id=(
                        ordinary_action_id
                        if ordinary_action_id is not None else 0
                    ),
                    one_shot=reading_through,
                )
            else:
                events = poll_unpublished(self, timeout=0 if single_poll else min(remaining, _poll_chunk),
                                   one_shot=reading_through)
            if events:
                _poll_chunk = 5.0
            if observation_superseded():
                # Nothing read after a takeover belongs to this wait.
                return WaitResult(events=all_events, interrupted=True)
            if getattr(self, "_last_poll_screen_read", False):
                if getattr(self, "_last_poll_title_waiting", False):
                    # A title judged from this poll is returned with this
                    # poll's screen, not the splash read earlier in the wait.
                    screen_snapshot = self._last_poll_screen
                elif screen_snapshot != self._last_poll_screen:
                    # The screen moved on (or the bridge cleared it): drop the
                    # earlier read, so the reply reads the current screen with
                    # the state that can bind its controls.
                    screen_snapshot = None
            _emit(events)
            if getattr(self, "reservation_ended", False) and self.poll_error is None:
                if (ordinary_only
                        and getattr(self, "_last_poll_foreign_action_boundary", False)):
                    # Held rows (another action's, up to the closure) come
                    # first; the closure is reported with them.
                    return WaitResult(events=all_events, foreign_action_boundary=True)
                # The bridge recorded reservation_ended as the stream's final
                # row; poll has delivered what was retained.
                return WaitResult(events=all_events, stream_closed=True)
            if not self._bridge_up:
                return unavailable()
            if self.last_http_status == 409 and self.last_http_error == "reservation_not_claimed":
                # A starting game has not registered yet. Waiting is what the
                # caller asked for: keep polling until it registers, and report
                # "pending" only once this wait's own deadline passes.
                remaining = deadline - time.monotonic()
                if not single_poll and remaining > 0.5 and not _below_engine_floor(self):
                    reservation_waiting = True
                    time.sleep(min(0.5, remaining - 0.25))
                    continue
                return WaitResult(events=all_events, transaction=reservation_pending())
            if self.last_http_status in (401, 403, 410):
                ended = self.last_http_status == 410
                return WaitResult(events=all_events, transaction={
                    "transaction_state": "read_unavailable", "recovery_required": False,
                    "reason": "reservation_ended" if ended else "access_denied",
                    "error": ("This game" + ENDED_GAME_MESSAGE
                              if ended else "This session is not authorized for the reservation. Provision the correct session."),
                    "http_status": self.last_http_status, "retry_safe": False})
            if transport_health(getattr(self, "_transport_status", {}))["aborts_inflight_waits"]:
                return WaitResult(events=all_events)
            read_failure = getattr(self, "poll_error", None)
            if read_failure is not None:
                # This round's story read failed: whatever the bridge shows as
                # the decision may follow story not read yet. Read again; the
                # deadline returns story_unread(), never that decision.
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
                continue

            if (
                ordinary_only
                and getattr(self, "_last_poll_foreign_action_boundary", False)
            ):
                # The global decision surface is already beyond retained
                # output owned by another transaction. Stop at this ownership
                # boundary so its menu cannot precede its story.
                return WaitResult(
                    events=all_events,
                    foreign_action_boundary=True,
                )
            if reading_through and not self.delivered_through(deliver_through, poll_serial_at_start):
                # Rows before that position are still unread (a notice read
                # early stands alone in prefetch): read on before any stop.
                if not events:
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
                continue
            if (getattr(self, "_last_poll_held_for_advance", False)
                    and time.monotonic() >= _min_wait_until and not self._prefetched_events):
                # A restored, rewound or fixed-rollback line held for
                # advance(): the same stop as a held line, so a looping
                # caller (the CLI wait) ends here too.
                return WaitResult(events=all_events, screen=screen_snapshot,
                                  stop_reason="held_line")
            if any(not e.get("late_delivery") for e in events):
                _held_quiet_from = time.monotonic()
            if (getattr(self, "_last_poll_line_held", False)
                    and not ordinary_only
                    and not self._prefetched_events
                    and time.monotonic() - _held_quiet_from >= HELD_LINE_QUIET_SECONDS):
                # The game holds its line for a click (auto-advance off):
                # nothing more comes until advance(). Return what was read
                # instead of idling to the inactivity window.
                return WaitResult(events=all_events, screen=screen_snapshot,
                                  stop_reason="held_line")
            if (getattr(self, "_last_poll_title_waiting", False)
                    and not ordinary_only
                    and not self._prefetched_events
                    and time.monotonic() >= _min_wait_until
                    and time.monotonic() - _held_quiet_from >= HELD_LINE_QUIET_SECONDS):
                # The title waits for one of its controls: nothing comes until
                # act() (each wait() there used to run ~19 s, CLI ~26 s).
                return WaitResult(events=all_events, screen=screen_snapshot,
                                  stop_reason="decision", stop_detail="title")
            shown_decision = getattr(self, "_last_poll_shown_decision", None)
            if (shown_decision and not ordinary_only and not self._prefetched_events
                    and time.monotonic() >= _min_wait_until
                    and time.monotonic() - _held_quiet_from >= HELD_LINE_QUIET_SECONDS):
                # A wait again at the decision this reader was already shown:
                # nothing comes until it is answered (it used to cost a full
                # 5 s poll each time). A timed decision is excluded; its countdown
                # is news.
                return WaitResult(events=all_events, pending=shown_decision,
                                  screen=screen_snapshot, stop_reason="decision")

            if events:
                idle_rounds = 0
                _ev_types = [e.get("type","?") for e in events]
                _dbg(f"loop {_loop}: {len(events)} events: {_ev_types[:5]} cursor={self.cursor}")
                # Extend min_wait window when displayable events arrive
                # (narration, dialogue, choice_request, input_request).
                # A late row is earlier story, not the game moving now.
                _current_events = [e for e in events if not e.get("late_delivery")]
                if _min_wait_until > 0:
                    _displayable = {"narration", "dialogue", "notification", "choice_request",
                                    "input_request", "auto_skipped",
                                    "screen_content"}
                    if any(e.get("type") in _displayable for e in _current_events):
                        _min_wait_until = max(_min_wait_until,
                                              time.monotonic() + 3.0)
                    if any(e.get("type") in ("narration", "dialogue") for e in _current_events):
                        _latest_story_seq = max(
                            _latest_story_seq,
                            *(
                                _event_seq(e)
                                for e in _current_events
                                if e.get("type") in ("narration", "dialogue")
                            ),
                        )
                        _latest_story_cursor = max(
                            _latest_story_cursor,
                            int(self.cursor or 0),
                        )
                        _unchanged_story_screen_defer_until = max(
                            _unchanged_story_screen_defer_until,
                            time.monotonic() + max(12.0, min_wait * 4.0),
                        )
                if any(
                    e.get("type") == "screen_content"
                    and e.get("passive_overlay_snapshot")
                    for e in events
                ):
                    _passive_overlay_quiet_until = max(
                        _passive_overlay_quiet_until,
                        time.monotonic() + 3.0,
                    )
            else:
                idle_rounds += 1
                _dbg(f"loop {_loop}: 0 events, idle={idle_rounds} cursor={self.cursor}")

            _text_hold = self.text_follows_hold(
                getattr(self, "_last_poll_game_state", None), all_events)
            if _text_hold > 0 and time.monotonic() < deadline:
                # An adapter declared that this surface's text comes a moment
                # after its controls: read on until it arrives, within the
                # hold, rather than return the controls without it.
                _dbg(f"loop {_loop}: surface text follows, holding {_text_hold:.2f}s")
                _poll_chunk = max(0.1, min(_poll_chunk, _text_hold))
                continue

            if time.monotonic() < _passive_overlay_quiet_until:
                _dbg("passive overlay still inside settle window")
                time.sleep(min(
                    0.2,
                    max(0.0, deadline - time.monotonic()),
                    max(0.0, _passive_overlay_quiet_until - time.monotonic()),
                ))
                continue

            # The long poll above owns the remaining wait budget. Do not turn
            # an on-time empty/story response into post-deadline status,
            # pending, or screen traffic.
            if time.monotonic() >= deadline:
                break

            # Check for sticky anomaly flag (set by exception handler).
            code_s, data_s = self._get(
                "/status", timeout=request_timeout(2.0))
            if code_s == 200 and data_s:
                anomaly = data_s.get("anomaly")
                # A latched anomaly that is a transcript row comes in order
                # through the poll: past the cursor it is still on its way,
                # and once emitted it must not repeat (it once arrived twice,
                # or ahead of earlier story).
                anomaly_seq = anomaly.get("_seq") if isinstance(anomaly, dict) else None
                in_stream = isinstance(anomaly_seq, int) and (
                    anomaly_seq > (self.cursor or 0)
                    or any(e.get("_seq") == anomaly_seq for e in all_events))
                if anomaly and not in_stream and self._observe_new_anomaly(anomaly):
                    _emit([anomaly])
                if data_s.get("status") == "ended":
                    # Stream closed (process exiting/gone or reservation
                    # ended). The status read is not a transcript barrier:
                    # drain every row up to the closure before reporting it.
                    # Only transcript rows are deliverable; event_counter
                    # also counts screenshots and state snapshots.
                    closing_position = data_s.get("transcript_seq")
                    for _ in range(8):
                        if (isinstance(closing_position, int)
                                and (self.cursor or 0) >= closing_position):
                            break
                        budget = deadline - time.monotonic()
                        if budget <= 0 and not single_poll:
                            break  # the obligation is retained below
                        # Skip rows already emitted, by identity: the /status
                        # anomaly above carries a later _seq than undelivered
                        # story, and a max() fence dropped that story.
                        drained = set(e.get("_seq") for e in all_events if isinstance(e.get("_seq"), int))
                        fenced = ({"ordinary_action_id": ordinary_action_id if ordinary_action_id is not None else 0}
                                  if ordinary_only else {})
                        tail = [e for e in poll_unpublished(self, timeout=max(0.05, min(budget, 3.0)), one_shot=True, **fenced)
                                if not isinstance(e.get("_seq"), int) or e["_seq"] not in drained]
                        _emit(tail)
                        if ordinary_only and getattr(self, "_last_poll_foreign_action_boundary", False):
                            # Closure never widens this action's result past
                            # another action's rows.
                            return WaitResult(events=all_events, foreign_action_boundary=True)
                        if not tail:
                            break
                    if (getattr(self, "poll_error", None)
                            or (isinstance(closing_position, int)
                                and (self.cursor or 0) < closing_position)):
                        # The final rows exist but were not read: keep that
                        # obligation instead of reporting a completed stream.
                        return WaitResult(events=all_events, screen=screen_snapshot, transaction={
                            "transaction_state": "read_unavailable", "recovery_required": False,
                            "reason": "final_rows_unread", "retry_safe": True,
                            "error": "The game closed, but its last rows could not be read yet; wait again."})
                    _dbg(f"loop {_loop}: stream closed, returning")
                    return WaitResult(events=all_events, stream_closed=True,
                                      screen=screen_snapshot)

            if time.monotonic() >= deadline:
                break

            # Check pending choice/input.
            has_request_event = any(
                e.get("type") in ("choice_request", "input_request")
                for e in events
            )
            retries = 5 if has_request_event else 3
            _dbg(f"loop {_loop}: poll_pending retries={retries} has_req_ev={has_request_event} acted={self._acted_request_id}")
            pending = self._poll_pending(
                retries=retries, delay=0.2, deadline=deadline)
            if (input_boundary is not None and pending is None
                    and type(self.last_http_status) is int and self.last_http_status >= 400):
                # The input may be confirmed and its first lines delivered
                # even if the successor read consumed the remaining budget.
                read_failure = {"http_status": self.last_http_status, "reason": "pending_read_failed"}
                continue
            if pending is not None and not self._decision_read_through(pending):
                # A decision past what the stream has read (a newer request
                # from /pending): its lead-up comes first, so read on.
                _dbg(f"loop {_loop}: pending {pending.get('id')} is ahead of the read stream")
                _poll_chunk = 1.0
                continue
            caption_received = getattr(on_events, "caption_received", None)
            caption_decision = callable(caption_received) and caption_received(pending) is True
            if caption_decision and pending is None and not _interrupted[0]:
                return WaitResult(events=all_events, screen=screen_snapshot)
            if pending is not None:
                _dbg(f"loop {_loop}: got pending id={pending.get('id')} type={pending.get('type')}")
                if _is_acted_pending(pending) and time.monotonic() < _min_wait_until:
                    self._acted_request_id = acted_request_id_at_start
                    self._last_poll_pending = None
                    _dbg(f"loop {_loop}: skip acted pending id={pending.get('id')}")
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                    continue
                # During min_wait window, don't return on a new pending
                # unless we have displayable story events.  This prevents
                # returning "(no new events)" when the game transitions
                # quickly from one choice to another (e.g. attitude menus).
                _displayable_types = {"narration", "dialogue", "notification", "auto_skipped"}
                _has_story = any(e.get("type") in _displayable_types
                                 and not e.get("late_delivery") for e in all_events)
                # A confirmed input has its own pre-submit cursor. A new
                # request past it, with its lead-up read above, needs no
                # idle poll. A repeated prompt still gets the usual grace.
                after_input = (input_boundary is not None and _event_seq(pending) > initial_cursor
                               and not _is_acted_pending(pending))
                if time.monotonic() < _min_wait_until and not (_has_story or after_input or caption_decision):
                    _dbg(f"loop {_loop}: pending found but min_wait active, continuing")
                    # Stash pending for later — don't lose it.
                    self._remember_pending(pending)
                elif pending.get("_auto_advancing") and time.monotonic() < deadline:
                    _dbg(f"loop {_loop}: pending is auto-advancing, continuing")
                    # The shim will resolve this single choice once its
                    # human-readable delay elapses. Keep waiting rather than
                    # presenting it as a decision point. Story already emitted
                    # in this wait call is preserved in all_events.
                    self._remember_pending(pending)
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                    continue
                elif (
                    _is_single_continue_pending(pending)
                    and not _has_story
                    and time.monotonic() < deadline
                ):
                    # Just after load, a pending can arrive one poll before
                    # the shim publishes or resolves its auto-skip state. Give
                    # that resolver a short chance; stable manual continues
                    # still return after this grace.
                    rid = str(pending.get("id") or "")
                    now = time.monotonic()
                    first_seen = single_continue_seen_at.setdefault(rid, now)
                    if (
                        now - first_seen < _SINGLE_CONTINUE_PENDING_GRACE
                        and deadline - now > _SINGLE_CONTINUE_DEADLINE_MARGIN
                    ):
                        _dbg(f"loop {_loop}: deferring bare continue pending")
                        self._remember_pending(pending)
                        time.sleep(min(0.2, max(0.0, deadline - now)))
                        continue
                    return WaitResult(events=all_events, pending=pending,
                                      screen=screen_snapshot, stop_reason="decision")
                else:
                    return WaitResult(events=all_events, pending=pending,
                                      screen=screen_snapshot, stop_reason="decision")
            _dbg(f"loop {_loop}: no pending found")

            # Screen buttons (e.g. main menu) — query stateful /screen endpoint.
            # Use lower threshold (1) when we already have story events —
            # buttons appearing after dialogue are a decision point.
            # Skip early-exit checks during the min_wait window.
            delivered_screen = getattr(
                self, "_last_delivered_actionable_screen", None,
            )
            delivered_screen_sig = getattr(
                self, "_last_delivered_actionable_screen_signature", (),
            )
            delivered_screen_seq = _event_seq(delivered_screen)
            hint_eligible = bool(
                delivered_screen_sig
                and delivered_screen_seq > 0
                and action_nonce is None
                and not ordinary_only
                and min_wait <= 0
                and not self._prefetched_events
                and not self._active_action_nonces
            )
            if not hint_eligible:
                delivered_screen_sig = ()
            # A previously delivered custom-screen decision is a useful hint,
            # not authority. Always perform one ordinary poll first so queued
            # story wins; after that, one matching live /screen read proves the
            # unchanged decision without two more five-second idle rounds.
            _idle_threshold = 1 if all_events or delivered_screen_sig else 3
            if idle_rounds >= _idle_threshold and time.monotonic() >= _min_wait_until:
                _dbg(f"loop {_loop}: idle>=3, extra pending check")
                pending = self._poll_pending(
                    retries=3, delay=0.2, deadline=deadline)
                if pending is not None and not self._decision_read_through(pending):
                    _poll_chunk = 1.0
                    continue  # Ahead of the read stream, as above: read on.
                if pending is not None:
                    if _is_acted_pending(pending) and time.monotonic() < _min_wait_until:
                        self._acted_request_id = acted_request_id_at_start
                        self._last_poll_pending = None
                        _dbg(f"loop {_loop}: skip idle acted pending id={pending.get('id')}")
                        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                        continue
                    _dbg(f"loop {_loop}: idle pending found id={pending.get('id')}")
                    return WaitResult(events=all_events, pending=pending,
                                      screen=screen_snapshot, stop_reason="decision")
                # The screen and the game state from one bridge snapshot: the
                # auto-advancing flag must describe the controls it excuses.
                check_topic_frame = min_wait > 0 and _latest_story_seq > 0
                fast_screen = getattr(self, "_last_poll_fast_screen", False)
                state_query = {"since": str(self.cursor)} if check_topic_frame or fast_screen else STATUS_ONLY
                code, screen_data = self._get(
                    "/state", params=state_query, timeout=request_timeout(2.0))
                late_request = screen_data.get("pending_request") if code == 200 and isinstance(
                    screen_data, dict) else None
                if (isinstance(late_request, dict) and late_request.get("id")
                        and not _is_acted_pending(late_request)
                        and late_request.get("id") != self._acted_request_id):
                    # A menu published after the pending check above: its
                    # controls are the decision, not this snapshot's screen.
                    _dbg(f"loop {_loop}: request {late_request.get('id')} arrived with the snapshot")
                    if time.monotonic() < deadline:
                        # The pending path reads it next round, with its flags.
                        _poll_chunk = 1.0
                        continue
                    # No round left. The menu is the decision only when no
                    # story before it is still unread: a choice shown ahead of
                    # the line that explains it reads out of order. Otherwise
                    # the deadline stands and the next wait reads both.
                    request_seq = late_request.get("_seq")
                    last_before = (request_seq - 1 if type(request_seq) is int
                                   else screen_data.get("event_counter"))
                    if not (type(last_before) is int and last_before > (self.cursor or 0)):
                        self._remember_pending(self._enrich_pending_from_state(late_request, screen_data))
                        self._pending_timeline = self._last_poll_pending, screen_data.get("decision")
                        screen_snapshot = screen_data.get("screen") or screen_snapshot
                    break
                if code == 200 and screen_data:
                    # The pending checks take time. Re-enter ordinary delivery
                    # if a question arrived or the surface is waiting for one.
                    # This lookahead must never consume the question.
                    # Even an ordinary idle check can be the first read
                    # that sees a newly marked surface.
                    if (self.text_follows_hold(screen_data.get("game_state"), all_events) > 0
                            or ((fast_screen or check_topic_frame)
                                and not _screen_read_caught_up(screen_data, self.cursor))
                            or (fast_screen and not self._shown_screen_still_awaits_action(screen_data))):
                        _poll_chunk = 1.0
                        continue
                    screen = screen_data.get("screen")
                    if screen:
                        screen_snapshot = screen
                        _btn_count = len(screen.get("buttons", []))
                        _has_actionable_buttons = (
                            has_actionable_screen_buttons(screen)
                            and not _only_playback_shortcuts(
                                screen, screen_data.get("game_state") or {},
                                getattr(self, "_shown_controls", ())))
                        _dbg(
                            f"loop {_loop}: screen has {_btn_count} buttons, "
                            f"screen_seq={_event_seq(screen)} "
                            f"latest_story_seq={_latest_story_seq} "
                            f"latest_story_cursor={_latest_story_cursor} "
                            f"all_events={len(all_events)}"
                        )
                        if (_has_actionable_buttons and time.monotonic() < deadline
                                and _sole_option_auto_advancing(screen_data)):
                            # A sole option the shim will take after its
                            # reading delay publishes no request; only the
                            # game state says so. The game's own controls stay
                            # drawn meanwhile; they are not the decision.
                            _dbg(f"loop {_loop}: sole option is auto-advancing, continuing")
                            _poll_chunk = 1.0
                            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                            continue
                        if _has_actionable_buttons and not all_events:
                            same_delivered_occurrence = bool(
                                delivered_screen_sig
                                and self._same_delivered_screen(screen)
                            )
                            if (
                                delivered_screen_sig
                                and idle_rounds < 3
                                and not same_delivered_occurrence
                            ):
                                # The cached decision was only permission to
                                # confirm that same screen early. A changed
                                # surface may have outrun its story events, so
                                # retain the normal three-poll boundary.
                                _dbg(
                                    "defer changed screen after cached "
                                    "decision"
                                )
                                continue
                            screen_sig = _nvl_continue_signature(screen)
                            now = time.monotonic()
                            if (
                                screen_sig is not None
                                and deadline - now > _SINGLE_CONTINUE_DEADLINE_MARGIN
                            ):
                                first_seen = single_continue_screen_seen_at.setdefault(
                                    screen_sig,
                                    now,
                                )
                                if (
                                    now - first_seen
                                    < _SINGLE_CONTINUE_PENDING_GRACE
                                ):
                                    _dbg(f"loop {_loop}: defer nvl continue screen-buttons")
                                    time.sleep(min(0.2, max(0.0, deadline - now)))
                                    continue
                            _dbg(f"loop {_loop}: EXIT screen-buttons (no story events)")
                            return WaitResult(events=all_events, screen=screen_snapshot,
                                              stop_reason="decision", stop_detail="screen_buttons")
                        # Buttons visible after story events but no
                        # pending choice_request — the buttons ARE the
                        # decision point (e.g. NVL topic buttons).
                        if (
                            _has_actionable_buttons
                            and all_events
                            and pending is None
                        ):
                            screen_sig = _nvl_continue_signature(screen)
                            if (
                                screen_sig is not None
                                and screen_sig not in deferred_nvl_continue_sigs
                            ):
                                deferred_nvl_continue_sigs.add(screen_sig)
                                _dbg(f"loop {_loop}: defer nvl continue screen-buttons")
                                continue
                            if (check_topic_frame and not self._prefetched_events and screen_sig is None
                                    and _event_seq(screen) > initial_cursor
                                    and (screen_data.get("game_state") or {}).get("interaction_serial")
                                    != initial_serial
                                    and _read_through_screen_decision(screen_data, _latest_story_seq, self.cursor)):
                                return WaitResult(events=all_events, screen=screen,
                                                  stop_reason="decision", stop_detail="screen_buttons")
                            if (
                                (
                                    _latest_story_seq > 0
                                    and _event_seq(screen) <= _latest_story_seq
                                )
                                or (
                                    _latest_story_cursor > 0
                                    and _event_seq(screen) <= _latest_story_cursor
                                )
                            ):
                                _dbg(f"loop {_loop}: defer stale pre-story screen-buttons")
                                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                                continue
                            if (
                                _initial_screen_sig is not None
                                and screen_signature(screen) == _initial_screen_sig
                                and time.monotonic() < _unchanged_story_screen_defer_until
                            ):
                                _dbg(f"loop {_loop}: defer unchanged story screen-buttons")
                                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                                continue
                            _dbg(f"loop {_loop}: EXIT screen-buttons (story + no pending)")
                            return WaitResult(events=all_events, screen=screen_snapshot,
                                              stop_reason="decision", stop_detail="screen_buttons")
                        # Overlay early exit: if an overlay is active and
                        # the screen content has stabilized (idle), return
                        # without waiting for a pending choice (overlays
                        # don't produce choice_requests).
                        if (
                            screen.get("overlay_active")
                            and _has_actionable_buttons
                        ):
                            _dbg(f"loop {_loop}: EXIT overlay-active ({_btn_count} buttons)")
                            return WaitResult(events=all_events, screen=screen_snapshot,
                                              stop_reason="decision", stop_detail="overlay")

            if not events:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

        _dbg(f"timeout reached, final pending check. all_events={len(all_events)}")
        if reservation_waiting:
            # The deadline passed while the game was still registering.
            return WaitResult(events=all_events, transaction=reservation_pending())
        # A short wait can end after one or two failed requests, below the
        # down threshold; an exited bridge must not read as an idle game
        # Probe until the bridge answers or counts as down.
        for _ in range(self._DOWN_THRESHOLD):
            if not (self._bridge_up and self._consecutive_failures > 0) or cancellation_requested():
                break
            self._request("GET", self._url("/status"), timeout=1.0)
        if observation_superseded():
            # The cached pending and closure now describe the replacement.
            return WaitResult(events=all_events, screen=screen_snapshot, interrupted=True)
        if not self._bridge_up:
            return unavailable()
        if read_failure is not None and (read_failure.get("http_status") or self._prefetched_events):
            # Even a timeout leaves held rows unvalidated. Neither a cached
            # decision nor a previously observed closure may pass those rows.
            return story_unread()
        pending = self._read_through_cached_pending()
        _dbg(f"final pending: {pending.get('id') if pending else None}")
        closed = stream_drained(self)
        # The loop ran out its timeout; a decision already on screen is
        # still the decision the caller returns to.
        return WaitResult(events=all_events, pending=pending,
                          screen=screen_snapshot, stream_closed=closed,
                          stop_reason=("ended" if closed else "decision" if pending
                                       else "deadline"))

    # -- actions -------------------------------------------------------------

    _drag_fingerprint_hash = staticmethod(drag_fingerprint_hash)

    def act_transaction(
        self, target: int | str, *, action_nonce: str | None = None, accept_timeout: float = 15.0,
        deadline: float | None = None, invocation: dict | None = None,
        expected_snapshot: dict | None = None, expected_interaction: dict | None = None,
        expected_decision: dict | None = None, expected_epoch: tuple | None = None,
        operation: str = "act", value: int | float | None = None, drag_target: int | str | None = None,
        expected_target_interaction: dict | None = None, drag_selectors: tuple[str, str] | None = None,
        drag_mode: str = "auto",
    ) -> dict:
        """Submit an act and return once the bridge acknowledges it."""
        arg_err = validate_act_arguments(operation, target, drag_target, value, action_nonce)
        if arg_err is not None:
            return arg_err
        nonce = uuid.uuid4().hex if action_nonce is None else action_nonce
        self._last_command_nonce = nonce
        accept_timeout = max(0.0, float(accept_timeout))
        if isinstance(deadline, (int, float)):
            accept_timeout = min(accept_timeout, max(0.0, float(deadline) - time.monotonic()))
        accept_deadline = time.monotonic() + accept_timeout
        if self._auto_action_nonce_retired.get(nonce) in UNCONFIRMED_ACTION_RETIREMENTS:
            return self._unresolved_action_view(nonce)
        uncertain_command = self._uncertain_act_commands.get(nonce)
        accepted_command = self._accepted_act_commands.get(nonce)
        retained_command = self._retained_drag_commands.get(nonce) if operation == 'drag' else None
        from .drag_history import DragHistoryError, drag_history_refusal
        try:
            cached_command = uncertain_command or accepted_command or retained_command or (
                self._drag_commands.get(nonce) if operation == 'drag' else None)
        except DragHistoryError:
            return drag_history_refusal(nonce)
        if cached_command:
            mismatch = validate_cached_act_command(
                cached_command, nonce=nonce, operation=operation, target=target, value=value,
                drag_target=drag_target, drag_selectors=drag_selectors, drag_mode=drag_mode,
                expected_interaction=expected_interaction,
                expected_target_interaction=expected_target_interaction,
            )
            if mismatch is not None:
                return mismatch
            expected_decision = (cached_command.get('args') or {}).get('decision')
            expected_interaction = (cached_command.get('args') or {}).get('expected_interaction')
            if operation == "drag" and not (uncertain_command or retained_command):
                observed = self.action_transaction(nonce, timeout=min(3.0, max(0.0, accept_deadline - time.monotonic())))
                return dict(observed, action_nonce=nonce, deduplicated=True) if observed else {"action_nonce": nonce, "transaction_state": "acceptance_unknown",
                    "delivery": DELIVERY_UNKNOWN, "success": False, "reason": "outcome_unconfirmed", "retry_safe": False,
                    "error": "This drag was already recorded for submission. Continue with wait for its outcome; it was not repeated."}
        if (uncertain_command is not None and self._act_decision_expired(nonce, uncertain_command)):
            self._retire_auto_action_nonce(nonce, 'outcome_unconfirmed')
            return dict(self._unresolved_action_view(nonce), ok=False, success=False,
                        mutation_may_have_applied=True)
        if accepted_command or (nonce in self._active_action_nonces and not cached_command):
            if accepted_command is None:
                return dict(self._unresolved_action_view(nonce), ok=False, success=False,
                    mutation_may_have_applied=True, reason='nonce_payload_unavailable',
                    error='The original target for this active nonce is unavailable. Use wait with this nonce to observe it; no replacement action was submitted.')
            budget = max(0.0, accept_deadline - time.monotonic())
            observed = self.action_transaction(nonce, timeout=min(3.0, budget))
            return dict(observed, action_nonce=nonce, deduplicated=True) if observed else dict(self._unresolved_action_view(nonce),
                mutation_may_have_applied=True,
                error='The earlier action was admitted; its current outcome is unavailable.')
        remaining = accept_deadline - time.monotonic()
        if remaining <= 0:
            if uncertain_command:
                return dict(self._unresolved_action_view(nonce), ok=False, success=False,
                            mutation_may_have_applied=True,
                            error='The earlier action is unconfirmed; this retry expired before a new submission.')
            return refusal("result_timeout_before_submission", action_nonce=nonce,
                           transaction_state="rejected", pending=False)
        if cached_command:
            command = json.loads(json.dumps(cached_command))
        else:
            code, state = self._get("/state", params=STATUS_ONLY, timeout=min(3.0, remaining))
            if code != 200 or not isinstance(state, dict):
                return refusal("state_unavailable",
                               "Did not act: the game state could not be read before submission. "
                               "Read state and try again.",
                               action_nonce=nonce, transaction_state="rejected", pending=False)
            refusal_reply, command = decide_act_preflight(
                self, state, nonce=nonce, target=target, operation=operation, value=value,
                drag_target=drag_target, drag_selectors=drag_selectors, drag_mode=drag_mode,
                expected_snapshot=expected_snapshot, expected_interaction=expected_interaction,
                expected_target_interaction=expected_target_interaction,
                expected_decision=expected_decision, expected_epoch=expected_epoch,
                invocation=invocation, now_wall=time.time(),
                max_age_seconds=_AUTO_ACTION_NONCE_MAX_AGE_SECONDS,
            )
            if refusal_reply is not None:
                return refusal_reply
            self._act_decision_deadline(nonce, command)
        accept_deadline = min(accept_deadline, self._act_decision_deadline(nonce, command))
        remaining = accept_deadline - time.monotonic()
        if remaining <= 0:
            if uncertain_command:
                return dict(self._unresolved_action_view(nonce), ok=False, success=False,
                            mutation_may_have_applied=True,
                            error='The earlier action is unconfirmed; this retry expired before a new submission.')
            return refusal("result_timeout_before_submission", action_nonce=nonce,
                           transaction_state="rejected", pending=False)
        if operation == "drag":
            # Commit compact replay evidence before any network submission.
            # A known nonce without its uncertain payload is lookup-only.
            claim_record = build_compact_drag_claim(command["args"])
            try:
                claimed = self._drag_commands.claim(nonce, claim_record)
                if not claimed:
                    if self._drag_commands.get(nonce) != claim_record:
                        return refusal('nonce_payload_mismatch',
                                       'This nonce belongs to a different drag pair or endpoint evidence.',
                                       action_nonce=nonce, transaction_state='rejected')
                    if not (uncertain_command or retained_command):
                        observed = self.action_transaction(nonce, timeout=min(3.0, max(0.0, accept_deadline - time.monotonic())))
                        return observed or dict(action_nonce=nonce, success=False,
                            transaction_state='acceptance_unknown', reason='outcome_unconfirmed',
                            delivery=DELIVERY_UNKNOWN, retry_safe=False, error='This drag was already recorded for submission; it was not repeated.')
            except DragHistoryError:
                return drag_history_refusal(nonce)
        self._invalidate_delivered_screen_hint()
        code, response = self._post_continuation("/command", command, timeout=max(0.001, remaining / 2))
        attempt_not_sent = code == 0 and isinstance(response, dict) and response.get('request_not_sent') is True
        uncertain_before = bool(uncertain_command) or (
            (code == 0 or code >= 500) and not attempt_not_sent
            and not self._reservation_busy(code, response))
        retried = False
        previously_refused = response if code == 429 else None
        if (code in (0, 429) or code >= 500) and not attempt_not_sent:
            # The response may have been lost after acceptance. Reusing the
            # exact nonce and generation makes this retry idempotent.
            retried = True
            remaining = accept_deadline - time.monotonic()
            if remaining <= 0:
                code, response = 0, response
            else:
                code, response = self._post_continuation(
                    "/command", command, timeout=max(0.001, remaining),
                )
            attempt_not_sent = code == 0 and isinstance(response, dict) and response.get('request_not_sent') is True
        if (
            code == 409
            and isinstance(response, dict)
            and response.get("reason") == "action_in_flight"
        ):
            # Absorb at most one race with an applied prior action. Reusing the
            # nonce deliberately keeps the resubmit idempotent because the 409
            # was neither stored in the registry nor journalled; a second 409
            # falls through untouched.
            if self._await_blocking_admission(
                response, timeout=max(0.0, accept_deadline - time.monotonic()),
            ):
                remaining = accept_deadline - time.monotonic()
                if remaining > 0:
                    previously_refused = response
                    code, response = self._post_continuation(
                        "/command", command, timeout=max(0.001, remaining),
                    )
                    attempt_not_sent = code == 0 and isinstance(response, dict) and response.get('request_not_sent') is True
        return decide_act_submission_outcome(
            self, code, response, command=command, nonce=nonce, operation=operation, target=target,
            uncertain_before=uncertain_before, attempt_not_sent=attempt_not_sent, retried=retried,
            previously_refused=previously_refused,
        )

    def _retain_refused_drag(self, nonce, command):
        self._retained_drag_commands[nonce] = json.loads(json.dumps(command))
        while len(self._retained_drag_commands) > 256:
            self._retained_drag_commands.pop(next(iter(self._retained_drag_commands)))

    # One bounded absorption of an `action_in_flight` 409, never a poll loop:
    # a prior action that produced no observable outcome keeps the slot busy
    # for the bridge's full idle budget (tens of seconds), and waiting that out
    # here would turn a clear error into a hang.
    # How long the absorb-one retry will poll the BLOCKER before giving up
    # and surfacing the 409. Sized from evidence, not hope: a live run's
    # transaction journal (playthrough 40060) shows structural settles at
    # p50 1.8s / p90 3.0s / max 3.4s, and attributed-evidence boundaries
    # hold admission for the full 5.0s post-settle grace. The old 3.0s cap
    # sat exactly at p90, so every parallel test game leaked ~8-12 agent-visible
    # "action_in_flight" errors per run on ordinary quick successive acts
    # (Echoes' menu loops re-offer faster than the settle grace closes).
    # 8.0s covers the attributed grace with margin; the caller's
    # accept_timeout still bounds the total.
    _ADMISSION_RETRY_CAP = 8.0
    _ADMISSION_POLL_INTERVAL = 0.25

    def _await_blocking_admission(
        self, rejection: dict, *, timeout: float,
    ) -> bool:
        """Whether the transaction that rejected us stopped blocking in time.

        Polls the BLOCKER (identified by ``blocking_action_nonce`` on the 409
        body) rather than re-POSTing the act: ``GET /transaction`` is a peek,
        so it drains nothing and cannot double-submit while we look.
        """
        nonce = rejection.get("blocking_action_nonce")
        if not nonce:
            return False
        end = time.monotonic() + min(max(0.0, timeout), self._ADMISSION_RETRY_CAP)
        # The bridge holds the gate for an APPLIED blocker only until its
        # trailing-attribution grace has run from the first outcome it was
        # seen to produce, and it reports how long that is.  ``/transaction``
        # deliberately does NOT publish that as ``admission_open`` (which the
        # act path's scoped drain treats as an early exit), so the retry-after
        # is what the poll below has to work with.  A multi-agent test run measured the
        # alternative: two acts spent the whole 8 s cap polling a blocker
        # whose gate reopened on a clock the client could not see, and
        # surfaced a hard `action_in_flight` error at 10.2 s.
        admission_due = rejection.get("admission_retry_after")
        admission_due = (
            time.monotonic() + max(0.0, float(admission_due))
            if isinstance(admission_due, (int, float))
            and not isinstance(admission_due, bool)
            else None
        )
        while True:
            now = time.monotonic()
            if cancellation_requested():
                return False
            if admission_due is not None and now >= admission_due:
                return True
            # No poll and no sleep may run past the reported hold: the point
            # is to resubmit AT it, not one poll interval later.  The cap
            # still bounds the whole absorb, so a hold beyond it simply
            # surfaces the 409 as before.
            budget_end = end if admission_due is None else min(
                end, admission_due)
            remaining = budget_end - now
            if remaining <= 0:
                return False
            code, data = self._get("/transaction", params={"action_nonce": str(nonce)},
                                   timeout=min(1.0, remaining))
            if code == 404:
                # Unknown to the bridge (404) — it cannot be blocking us.
                return True
            if code in (401, 403, 410):
                return False
            blocking = (data.get("transaction") or {}) if code == 200 and isinstance(data, dict) else {}
            if (
                blocking.get("transaction_state")
                in {"settled", "failed", "rejected"}
                or blocking.get("admission_open")
            ):
                return True
            remaining = budget_end - time.monotonic()
            if remaining <= 0:
                # The top of the loop decides which bound was reached.
                continue
            time.sleep(min(self._ADMISSION_POLL_INTERVAL, remaining))

    def action_transaction(
        self, action_nonce: str, *, timeout: float = 3.0,
    ) -> dict | None:
        """Peek at a transaction record without draining or acknowledging it.

        ``GET /transaction`` is replayable until ``acknowledge_action_events``
        succeeds, so a peek moves no cursor and marks nothing delivered — the
        events are deliberately dropped here rather than recorded in
        ``_delivered_action_events``, leaving them for the scoped drain.
        """
        timeout = max(0.0, float(timeout))
        if timeout <= 0:
            return None
        code, data = self._get(
            "/transaction",
            params={"action_nonce": action_nonce},
            timeout=timeout,
        )
        if code != 200 or not isinstance(data, dict):
            return None
        transaction = data.get("transaction")
        if not isinstance(transaction, dict):
            return None
        # A durable record resolves admission uncertainty even for a peek.
        # Keep the active nonce and its undelivered events for the next drain.
        known_command = self._uncertain_act_commands.pop(action_nonce, None)
        if known_command is not None:
            self._accepted_act_commands[action_nonce] = known_command
        transaction = dict(transaction)
        transaction.pop("events", None)
        return transaction

    def act(self, target: int | str, *, _nonce: str | None = None) -> dict:
        """Submit a visible choice or screen button transaction.

        *_nonce* is internal: the transport-timeout retry path passes the
        original attempt's nonce so the bridge dedups the replay rather than
        applying the choice twice.  Normal callers omit it (a fresh nonce is
        minted per act).
        """
        return self.act_transaction(target, action_nonce=_nonce)

    def _preflight_state(self, timeout):
        # A preflight must not become the next call's displayed prompt.
        with private_read(None):
            return self.state(timeout=min(3.0, timeout))

    def input_text(
        self, text: str, *, deadline: float | None = None, request_id: str | None = None,
        wait: bool = True, timeout: float = 15.0, expected_request_id: str | None = None,
        expected_prompt: dict | None = None,
    ) -> dict:
        """Submit one pinned input and confirm its retained native outcome.

        Input delivery is replayable by request identity. A POST acknowledgement
        only proves admission; neither an empty wait nor a consumed GET proves
        that the native input interaction returned. ``expected_request_id``
        names the prompt the caller presented: a new input for the live
        prompt is refused when another prompt has replaced it. An empty
        expected ID means the caller checked but could not verify a prompt.
        ``expected_prompt`` also pins the timeline and privacy of that prompt.
        Direct calls use the question returned by wait(), state(), pending()
        or poll(). With no previous presentation, the first direct submission
        binds the question during preflight.
        """
        if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
            return refusal("invalid_arguments", "A retry requires a non-blank input request_id.",
                           accepted=False, confirmed=False, retry_safe=False)
        if expected_prompt is None and expected_request_id != "":
            expected_prompt = getattr(self, "_direct_input_prompt", None)
            if expected_prompt is None:
                expected_prompt = presented_input_prompt(self)
        # Raw reads pin a prompt without updating a rendered menu's binding.
        # A shown successor can take the same answer as the previous prompt.
        shown_id = (expected_prompt or {}).get("id")
        if expected_request_id is None and shown_id:
            expected_request_id = shown_id
        if deadline is not None:
            timeout = min(timeout, max(0.0, deadline - time.monotonic()))
        stop_at = time.monotonic() + max(0.0, timeout)
        continuation = getattr(self, "_pending_input", None)
        wanted = str(text)
        selected_id, needs_successor_probe = select_input_request_id(
            request_id=request_id, continuation=continuation, expected_request_id=expected_request_id,
            last_request_id=shown_id or self.last_request_id, wanted_text=wanted,
        )
        if needs_successor_probe:
            observed_id = self.last_request_id
            remaining = stop_at - time.monotonic()
            current = self._preflight_state(remaining) if remaining > 0 else {}
            prompt = current.get("pending_request") or {}
            if prompt.get("type") == "input_request" and prompt.get("id") == observed_id:
                selected_id = observed_id

        def unavailable(request, reason='input_confirmation_unavailable'):
            self._pending_input = None
            return build_input_unavailable_reply(request, reason)

        if (isinstance(continuation, dict) and selected_id
                and selected_id != continuation["body"]["request_id"]):
            # A menu-close act can complete the previous input without another
            # input_text retry. A newly observed prompt must not inherit that
            # continuation, including when both prompts receive identical text.
            # A retained terminal record proves completion; an evicted record
            # plus a fresh successor prompt reports uncertainty once.
            previous = continuation["body"]
            remaining = stop_at - time.monotonic()
            if remaining > 0:
                code, outcome = self._get("/input-result",
                    params={"request_id": previous["request_id"],
                            'attempt_id': previous.get('attempt_id')}, timeout=min(3.0, remaining))
                if code in (401, 403, 404, 410):
                    return unavailable(previous['request_id'])
                if (code == 200 and isinstance(outcome, dict)
                        and outcome.get("status") in {"resolved", "cancelled", "superseded"}
                        and all(outcome.get(key) == previous[key] for key in
                                ("request_id", "instance_id", "reset_generation"))):
                    self._pending_input = continuation = None
                elif (code == 200 and isinstance(outcome, dict)
                        and outcome.get('status') == 'unknown'
                        and outcome.get('request_id') == previous['request_id']):
                    if outcome.get('reservation_ended') is True:
                        return unavailable(previous['request_id'], 'input_outcome_unknown')
                    remaining = stop_at - time.monotonic()
                    current = self._preflight_state(remaining) if remaining > 0 else {}
                    prompt = current.get('pending_request') or {}
                    if (prompt.get('type') == 'input_request' and prompt.get('id') == selected_id
                            and current.get('instance_id') == previous['instance_id']
                            and current.get('reset_generation') == previous['reset_generation']):
                        self._pending_input = None
                        return dict(ok=False, success=False, confirmed=False,
                            request_id=previous['request_id'], reason='input_outcome_unknown',
                            input_pending=False, retry_safe=False, next_request_id=selected_id,
                            error='The previous input outcome is unavailable. A new prompt is now active; no text was sent to it. Submit text explicitly for the new request_id.')
        payload_known = False
        created_here = False
        if isinstance(continuation, dict):
            body = continuation["body"]
            if (('text' in body and wanted != body['text'])
                    or (selected_id and selected_id != body["request_id"])):
                return refusal("input_in_progress",
                               "An input is still pending. Resume its original request_id and identical text.",
                               resume_with={"request_id": body["request_id"]})
            payload_known = 'text' in body
            body = dict(body, text=wanted)
        else:
            remaining = stop_at - time.monotonic()
            if remaining <= 0:
                return transport_timeout_before_submission()
            raw = self._preflight_state(remaining)
            from .format import tool_ref
            preflight_refusal, new_body = decide_new_input_preflight(
                raw, is_outage=isinstance(raw, UnreadableState) and raw.outage, request_id=request_id,
                expected_request_id=expected_request_id, expected_prompt=expected_prompt, wanted_text=wanted,
                attempt_id=uuid.uuid4().hex, act_tool_name=tool_ref("act"),
                wait_tool_name=tool_ref("wait"),
            )
            if preflight_refusal is not None:
                return preflight_refusal
            body = new_body
            if expected_prompt is None and "input_prompt_fingerprint" in body:
                # The first direct call chose this question, or only looked
                # up a receipt. A retry must not choose another question.
                self._direct_input_prompt = (live_input_prompt(raw)
                                             if body["input_prompt_fingerprint"] else {})
            continuation = {"body": body, "submission_unknown": False}
            self._pending_input = continuation
            created_here = True
        submitted_id = body["request_id"]
        attempts = 0
        next_post = 0.0
        last_status = "unknown"

        while time.monotonic() < stop_at and not cancellation_requested():
            remaining = stop_at - time.monotonic()
            code, outcome = self._get("/input-result", params={"request_id": submitted_id,
                                      'attempt_id': body.get('attempt_id')},
                                      timeout=min(3.0, remaining))
            if code == 200 and isinstance(outcome, dict):
                last_status = outcome.get("status", "unknown")
                action, reply = decide_input_poll_outcome(
                    self, outcome, continuation=continuation, body=body, wanted_text=wanted,
                    payload_known=payload_known, created_here=created_here,
                )
                if action == "return":
                    return reply
                if action == "available" and attempts < 3 and time.monotonic() >= next_post:
                    attempts += 1
                    next_post = time.monotonic() + 1.0
                    self._invalidate_delivered_screen_hint()
                    # Only a send from this process ties the supplied value to
                    # a masked attempt. Persisted metadata cannot serve as a
                    # password verifier after a restart; mint a fresh attempt_id.
                    if not created_here and not payload_known:
                        body["attempt_id"] = uuid.uuid4().hex
                    continuation['body'] = dict(body)
                    payload_known = True
                    previously_submitted = bool(continuation.get("submitted"))
                    continuation["submitted"] = True
                    post_code, response = self._post_continuation("/act", dict(body),
                                                     timeout=min(5.0, max(0.0, stop_at - time.monotonic())))
                    if (isinstance(response, dict) and response.get("request_not_sent")
                            and not previously_submitted):
                        self._pending_input = None
                        return dict(response, ok=False, success=False, confirmed=False,
                            accepted=False, input_pending=False, request_id=submitted_id,
                            mutation_may_have_applied=False, execution_applied=False,
                            retry_safe=True)
                    continuation["submission_unknown"] = post_code == 0 or post_code >= 500
                    if post_code not in (0, 200) and post_code < 500:
                        self._pending_input = None
                        return {**(response or {}), "ok": False, "success": False,
                                "confirmed": False, "request_id": submitted_id,
                                "reason": (response or {}).get("reason", "input_rejected")}
            elif code in (401, 403, 404, 410):
                return unavailable(submitted_id)
            if not wait:
                break
            remaining = stop_at - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
        if created_here and not continuation.get("submitted"):
            # Nothing was sent: a cancel or timeout before the first POST must
            # not leave a continuation that refuses different text.
            self._pending_input = None
            cancelled = cancellation_requested()
            return refusal(
                "call_cancelled_before_submission" if cancelled
                else "transport_timeout_before_submission",
                "No text was sent. Submit it again when ready.",
                confirmed=False, accepted=False, input_pending=False,
                request_id=submitted_id, retry_safe=True)
        return {"ok": True, "success": False, "confirmed": False,
                # Admission evidence belongs to the continuation, not to this
                # call: a resumed read that times out keeps an accepted send
                # accepted, and an uncertain send uncertain.
                "accepted": last_status == "pending" or bool(
                    continuation.get("submitted") and not continuation.get("submission_unknown")),
                "input_pending": True, "request_id": submitted_id,
                "acceptance_unknown": bool(continuation.get("submission_unknown")),
                "retry_safe": True, "reason": "input_confirmation_pending",
                "message": "Input is not yet natively confirmed. Retry identical text with this request_id."}

    # -- config --------------------------------------------------------------

    def set_config(
        self, config: dict, *, deadline: float | None = None,
    ) -> dict:
        """Push bridge-side runtime config (POST /config): auto_advance,
        auto_advance_delay, infer_endings, ..."""
        timeout = 5.0
        if deadline is not None:
            timeout = min(timeout, max(0.0, deadline - time.monotonic()))
        if timeout <= 0:
            return transport_timeout_before_submission()
        code, resp = self._post_continuation(
            "/config", {"config": config}, timeout=timeout)
        return {"ok": code == 200, **(resp or {})}

    def _send_command(
        self, name: str, args: dict | None = None, nonce: str | None = None,
        *, timeout: float = 15.0, instance_id: str | None = None,
        reset_generation: int | None = None, command_replay_epoch: int | None = None,
        observe_only: bool = False,
    ) -> _CommandSubmission:
        previously_uncertain = nonce in self._uncertain_command_submissions
        cmd: dict = {"name": name}
        if args:
            cmd["args"] = args
        # Idempotency nonce: lets the bridge dedup a transport-timeout retry
        # (the POST enqueued but its response was lost) so the same logical
        # command can't double-apply.  Omitted when None for backward compat
        # with tokenless/raw callers the bridge treats exactly as before.
        if nonce:
            cmd["nonce"] = nonce
        if instance_id is not None:
            cmd["instance_id"] = instance_id
        if reset_generation is not None:
            cmd["reset_generation"] = reset_generation
        if command_replay_epoch is not None:
            cmd['command_replay_epoch'] = command_replay_epoch
        # A live bridge answers POST /command near-instantly (it just appends
        # to a queue under a lock).  A slow response means the bridge is busy
        # under lock contention — e.g. the shim's ~20/s screenshot POST flood
        # on heavy streaming runs — NOT that it is dead.  The default 5s read
        # timeout fired during those spikes and surfaced "Connection failed:
        # timed out" while the command never landed (a silent act no-op).  Ride
        # the contention out instead of false-failing the submission.
        if timeout <= 0:
            return _CommandSubmission(False, "Command deadline expired")
        verified_save = True
        if name == "save":
            # A mismatched shim could accept save args but ignore overwrite.
            # Use the authenticated SLOT status, available on old bridges too;
            # /state does not advertise this field. Registration requires the
            # shim to match the bridge, so this also checks the live shim.
            deadline = time.monotonic() + timeout
            try:
                status_code, status = self._get("/status", timeout=min(2.0, timeout))
            except Exception:
                status_code, status = 0, {}
            protocol = status.get("shim_protocol_version") if isinstance(status, dict) else None
            verified_save = (status_code == 200 and type(protocol) is int and protocol == SHIM_PROTOCOL_VERSION)
            # A failed status read still permits a receipt lookup, never
            # a new write or a resubmission of an uncertain save.
            if not verified_save and (not observe_only or status_code == 200):
                error = ("Save not submitted: cannot verify overwrite protection on this bridge/game. "
                         "Restart the bridge and game with the current vnflight version." if status_code == 200
                         else "Save not submitted: bridge status unavailable. Retry when the bridge responds.")
                return _CommandSubmission(False, error, response={
                    "reason": "save_protocol_unverified", "expected_protocol": SHIM_PROTOCOL_VERSION,
                    "received_protocol": protocol, "accepted": False,
                    "mutation_may_have_applied": False})
            timeout = max(0.0, deadline - time.monotonic())
            if timeout <= 0:
                return _CommandSubmission(False, "Command deadline expired", response={
                    "reason": "transport_timeout_before_submission", "accepted": False})
        if observe_only:
            # Observation has the same bounded body capacity as submission;
            # large accepted args must not be copied into an HTTP request line.
            original = self._uncertain_command_submissions.get(nonce)
            if original is not None:
                if original['name'] != name or (args is not None and json.dumps(args, sort_keys=True)
                                                != json.dumps(original.get('args', {}), sort_keys=True)):
                    return _CommandSubmission(False, 'Command nonce was already used for a different command or argument set.',
                        response=dict(reason='command_retry_payload_mismatch', command_nonce=nonce,
                            outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False,
                            submission_attempted=False))
                cmd = json.loads(json.dumps(original))
            deadline = time.monotonic() + timeout
            code, resp = self._post('/command-result', cmd, timeout=timeout)
            if (verified_save and original is not None and code == 409
                    and (resp or {}).get('reason') == 'command_not_received'
                    and resp.get('accepted') is False and resp.get('retry_safe') is True
                    and resp.get('mutation_may_have_applied') is False):
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._invalidate_delivered_screen_hint()
                    code, resp = self._post_continuation('/command', cmd, timeout=remaining)
            elif code == 200:
                self._uncertain_command_submissions.pop(nonce, None)
            # A timeline cutoff can still prove the original never arrived.
            # Keep its envelope pinned so the same nonce cannot be resubmitted.
            if _command_never_admitted(code, resp, nonce):
                return _CommandSubmission(False, resp.get('error', 'Command was not admitted.'), response=resp)
            if (code != 200 and code < 500 and code != 0
                    and (resp or {}).get('reason') not in {
                        'command_retry_payload_mismatch', 'nonce_family_mismatch',
                        'command_not_received'}):
                resp = _command_observation_unavailable(resp or {}, nonce)
        else:
            code, resp = self._post_continuation("/command", cmd, timeout=timeout)
        if code == 200 and resp:
            return _CommandSubmission(
                True, resp.get("message", f"Command '{name}' sent."), response=resp)
        if (code == 0 and isinstance(resp, dict) and resp.get('request_not_sent') is True
                and not observe_only and not previously_uncertain):
            expired = resp.get("reason") == "request_timeout"
            return _CommandSubmission(False,
                'The request timed out before submission; no command was sent.' if expired else
                'The call was cancelled before submission; no command was sent.',
                response=dict(resp, reason='request_timeout' if expired else 'call_cancelled_before_submission', accepted=False,
                    submission_attempted=False, execution_applied=False, not_applied=True,
                    acceptance_unknown=False, mutation_may_have_applied=False))
        return _CommandSubmission(
            False,
            (resp or {}).get("error", "Command failed"),
            acceptance_unknown=(code == 0 or code >= 500) and (observe_only or not self._reservation_busy(code, resp)),
            response=resp,
        )

    def observe_timed_choice(self, timed: dict) -> bool:
        """Publish a scoped delivery acknowledgment, without waiting on play.

        Only the final public response calls this. A transport failure leaves
        the same continuation available; it must not change an act's verdict.
        """
        if (not isinstance(timed, dict) or timed.get('mode') != 'real_time'
                or timed.get('start') != 'observed' or not timed.get('held')
                or timed.get('observed') or not isinstance(timed.get('id'), str)
                or not 0 < len(timed['id']) <= 128):
            return False
        from .action_outcome import ACTION_SUBMISSION
        evidence = ACTION_SUBMISSION.set(None)
        try:
            deadline = time.monotonic() + .75
            code, state = self._get('/state', timeout=.35)
            live = (state.get('game_state') or {}).get('timed_choice') if isinstance(state, dict) else None
            pins = command_replay_pins(state)
            if code != 200 or not pins or not isinstance(live, dict) or live.get('id') != timed['id']:
                return False
            nonce = 'timer-observed-' + timed['id']
            answer = self._send_command('timed_observed', {'timer_id': timed['id']}, nonce,
                timeout=max(0.0, deadline - time.monotonic()),
                observe_only=nonce in self._uncertain_command_submissions, **pins)
            return answer.ok
        except Exception:
            # Best effort only: a failed acknowledgment cannot turn already
            # rendered story or an applied act into a failed tool call.
            return False
        finally:
            ACTION_SUBMISSION.reset(evidence)

    def _rows_from_cursor(self, state: dict, deadline: float) -> tuple[int, Any]:
        """A full /state read whose rows still reach this reader's cursor.

        The full response keeps only its newest rows within a byte cap. When
        that cap left out rows after the cursor, the bridge still retains them:
        read them from the cursor instead of moving it past them. The full
        read's other evidence is newer in the second read. A failed second
        read moves nothing (0, None); the caller reads again.
        """
        floor = state.get("transcript_floor")
        if (not state.get("transcript_truncated") or not self.cursor
                or state.get("instance_id") != self.instance_id
                or type(floor) is not int or floor <= self.cursor + 1):
            return 200, state
        code, rows = self._get("/state", params={"since": str(self.cursor)},
                               timeout=max(0.0, min(2.0, deadline - time.monotonic())))
        if (code != 200 or not isinstance(rows, dict)
                or rows.get("instance_id") != state.get("instance_id")
                or rows.get("reset_generation") != state.get("reset_generation")):
            return 0, None
        # Rows at or before the cursor are absent from this read, as from the
        # capped one: a receipt there is still looked up by its nonce.
        return 200, dict(rows, transcript_truncated=state["transcript_truncated"])

    def _wait_load_ready(self, nonce: str, timeout: float) -> dict:
        """Observe one load through its correlated, atomically restored frame.

        The applied receipt is not readiness. Keep the begin boundary across
        polls/checkpoints so fresh after-load story before the frame is kept.
        Unknown submission delivery may resend the original pinned command
        once per call. Application evidence makes this observation-only;
        recovery never creates a fresh nonce or refreshes admission pins.
        """
        continuation = getattr(self, "_pending_load", None)
        if not isinstance(continuation, dict) or continuation.get("nonce") != nonce:
            continuation = {"nonce": nonce, "instance_id": self.instance_id}
        self._pending_load = continuation
        deadline = time.monotonic() + max(0.0, timeout)
        first_read = True
        read_failed = False
        redelivered = False
        while time.monotonic() < deadline and not cancellation_requested():
            # A resumed observer may have polled past the native failure.
            # Recover its nonce-matched receipt once from retained history.
            full_read = first_read
            code, state = self._get("/state", params={} if first_read else {"since": str(self.cursor)},
                                    timeout=min(2.0, deadline - time.monotonic()))
            if full_read and code == 200 and isinstance(state, dict):
                code, state = self._rows_from_cursor(state, deadline)
            read_failed = code != 200 or not isinstance(state, dict)
            if code == 200 and isinstance(state, dict):
                first_read = False
                identity = state.get("instance_id")
                origin = continuation.get("instance_id")
                if origin and identity and origin != identity:
                    self._pending_load = None
                    # Like a superseded load: it may have applied first.
                    return {"ok": False, "success": False, "command_nonce": nonce, "confirmed": False,
                            "reason": "load_instance_changed", "retry_safe": False,
                            "outcome_unconfirmed": True, "mutation_may_have_applied": True,
                            "error": "The bridge instance changed while loading; the load may have "
                                     "applied. Inspect state."}
                if identity:
                    continuation["instance_id"] = identity
                held_corrections = [e for e in self._prefetched_events if e.get("late_command_result")]
                previous_generation = self._instance_reset_generation
                same_instance = identity == self.instance_id
                self._observe_instance(state)
                if same_instance and previous_generation != self._instance_reset_generation:
                    # A same-bridge load abandons story, not an already
                    # observed correction to another command's outcome.
                    self._hold_events(e for e in held_corrections
                                      if not any(e is h for h in self._prefetched_events))
                # Epoch changes invalidate ordinary delivery state, not this
                # nonce-correlated observation of the operation causing them.
                self._pending_load = continuation
                self._observe_action_delivery_generation(state.get("reset_generation"))
                invalidated = [record for record in state.get("restoration_invalidations", [])
                               if isinstance(record, dict) and record.get("command_nonce") == nonce]
                # The bridge kept this load's own restoration, applied (the
                # shim's success receipt), and the game left it before its
                # first frame: a timed pause the engine skips after a load
                # ending the script, say. The load did apply; the rows that
                # follow tell what the game did next.
                left = applied_superseded_load(nonce, invalidated)
                if invalidated and left is None:
                    self._pending_load = None
                    return load_superseded_result(nonce, state.get("restoration_invalidations", []))
                rows = list(state.get("transcript") or [])
                new_rows = [e for e in rows if int(e.get("_seq", 0) or 0) > self.cursor
                            or (e.get("type") == "command_result"
                                and e.get("nonce") in self._command_receipt_watches)]
                # This read moves the cursor as poll() does, so it reports
                # rows it moves across that are no longer retained, as poll()
                # does: the notes wait with the held rows for the next wait.
                self._hold_events(self._transcript_gap_notices(state))
                self._forget_reset_gap()
                if rows:
                    self.cursor = max(self.cursor, max(int(e.get("_seq", 0) or 0) for e in rows))
                # Other commands can settle while this load owns the poll.
                # Keep their corrections for wait; this load's own receipt
                # remains owned by the matching settlement loop below.
                held_rows = self._tag_late_command_receipts(e for e in new_rows
                    if not (e.get("type") == "command_result" and e.get("nonce") == nonce))
                # A restored frame that names its line is held too: the
                # load notice quotes it (wait_format._merge_load_landing).
                self._hold_events(e for e in held_rows if (e.get("late_command_result") or e.get("type") not in {
                                      "command_result", "load_ready", "choice_request", "input_request"}
                                      or (e.get("type") == "load_ready" and e.get("landed_after")))
                                  and not e.get("restored_snapshot")
                                  and not self._action_event_was_delivered((
                                      int(e.get("action_id", 0) or 0), int(e.get("_seq", 0) or 0))))
                # Even a failed command can be followed by a native load;
                # a later load can also supersede the nonce being recovered.
                # Apply the stream's latest boundary before any early return.
                floor = getattr(self, "_abandoned_story_floor", None)
                if floor:
                    self._retain_after_load_boundary(floor)
                receipts = [event for event in rows
                            if event.get("type") == "command_result" and event.get("command") == "load"
                            and event.get("nonce") == nonce]
                # A success received before game_resumed proves admission
                # even if the original POST reply was lost. A reset can
                # discard that proof before the matching begin arrives.
                start_generation = continuation.get("receipt_generation", continuation.get("start_generation"))
                admitted = (type(continuation.get("start_seq")) is int
                            or bool(continuation.get("receipt") or continuation.get("observed_pending")))
                reset_since_admission = (admitted and start_generation is not None
                                         and start_generation != state.get("reset_generation"))
                generation_changed = previous_generation != self._instance_reset_generation
                if (not receipts and left is None
                        and (state.get("restoration") or {}).get("command_nonce") != nonce
                        and ((reset_since_admission and (full_read or generation_changed))
                             or (full_read and _transcript_starts_after(state, continuation.get("start_seq"))))):
                    # Trim can drop a receipt, as can a reset that keeps the
                    # story and its old floor. Ask the bridge before replay.
                    retained = self._retained_load_result(nonce, deadline, admitted=admitted)
                    if retained is not None:
                        receipts.append(retained)
                reply = decide_load_readiness_step(
                    self, nonce=nonce, state=state, continuation=continuation, rows=rows,
                    receipts=receipts, left=left,
                )
                if reply is not None:
                    return reply
                # Unknown delivery may mean the POST never reached the queue.
                # Retry that exact pinned submission once per call, only after
                # checking for application/supersession evidence.
                original = _load_redelivery(continuation)
                if (not continuation.get("observed_restoration") and not continuation.get("applied")
                        and original is not None and not redelivered):
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        redelivered = True
                        retry_code, retry_response = self._post_continuation(
                            "/command", original, timeout=min(15.0, remaining))
                        if retry_code == 200:
                            continuation["submission_unknown"] = False
                            if type((retry_response or {}).get('start_seq')) is int:
                                continuation['start_seq'] = retry_response['start_seq']
                                if load_superseded_after_seq(continuation['start_seq'], rows):
                                    self._pending_load = None
                                    return load_superseded_result(nonce, error="The load's timeline was replaced "
                                                                  "before readiness; it may have applied. Inspect state.")
                        elif retry_code and retry_code < 500:
                            reason = (retry_response or {}).get("reason")
                            if reason == "load_already_applied":
                                continuation["submission_unknown"] = False
                            else:
                                self._pending_load = None
                                return {**(retry_response or {}), "ok": False, "success": False,
                                        "command_nonce": nonce, "retry_safe": False,
                                        "reason": reason or "load_redelivery_rejected",
                                        "error": (retry_response or {}).get("error") or "Pinned load redelivery was rejected; inspect state."}
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
        return self._load_pending_result(nonce, continuation, read_failed)

    _load_pending_result = staticmethod(build_load_pending_result)

    def _wait_command_result(
        self, command: str, timeout: float = 3.0, *, after_seq: int | None = None,
        match: Callable[[dict], bool] | None = None, reset_after_generation: int | None = None,
        load_after_signature: tuple | None = None, caller_timeout: float | None = None,
        retained_result: dict | None = None, command_nonce: str | None = None,
    ) -> dict | None:
        if caller_timeout is not None:
            timeout = min(timeout, max(0.0, caller_timeout))
        if command == "load":
            # The submitted nonce outranks the continuation: a state read can
            # retire the continuation, never the load this call sent.
            nonce = command_nonce or (getattr(self, "_pending_load", None) or {}).get("nonce")
            if not nonce:
                return refusal("load_identity_required",
                               "A load readiness wait requires its originating command nonce.")
            return self._wait_load_ready(nonce, timeout)
        wait_started = time.monotonic()
        caller_end = (wait_started + max(0.0, caller_timeout) if caller_timeout is not None else None)
        deadline = wait_started + timeout
        # Preserve a final authoritative read for nonce-matched commands. An
        # incremental cursor can advance past a result observed by another
        # concurrent consumer; the full transcript is the durable authority.
        final_lookup_reserve = (
            min(3.0, timeout * 0.5) if match is not None and timeout >= 5.0
            else 0.0
        )
        poll_deadline = deadline - final_lookup_reserve
        deferred_seen = False
        quit_pending = None

        def observe_deferred_ack(event, *, retained=False):
            nonlocal deadline, poll_deadline, deferred_seen, quit_pending
            if (command == "quit" and match is not None and match(event)
                    and event.get("type") == "command_result"
                    and event.get("command") == command
                    and event.get("success") is True
                    and event.get("execution_pending") is True
                    and event.get("reason") == "quit_requested"
                    and (retained or event_after_boundary(event))):
                # A native quit label can require another player action. Do
                # not wait for that action here or call this a confirmed exit.
                quit_pending = dict(event, ok=True, success=False, confirmed=False,
                    accepted=True, command_nonce=event.get("nonce"),
                    transaction_state="executing",
                    message="Quit was received; the game is still running its quit flow. Read state to continue.")
            if (deferred_seen or match is None or not match(event)
                    or event.get("type") != "command_result"
                    or event.get("command") != command
                    or event.get("execution_pending") is not True
                    or (not retained and not event_after_boundary(event))):
                return
            duration = event.get("expected_duration")
            if isinstance(duration, bool) or not isinstance(duration, (float, int)):
                return
            if not 0 < duration <= 300:
                return
            deferred_seen = True
            # One extension for this nonce, bounded by the public call's budget.
            extended = max(deadline, wait_started + duration)
            deadline = min(extended, caller_end) if caller_end is not None else extended
            poll_deadline = deadline - final_lookup_reserve
        def event_sequence(event: dict) -> int:
            try:
                return int(event.get("_seq", 0) or 0)
            except (TypeError, ValueError):
                return 0

        def event_after_boundary(event: dict) -> bool:
            if after_seq is None:
                return True
            seq = event_sequence(event)
            return not seq or seq > after_seq

        def should_prefetch(event: dict, *, matched_result_seq: int | None = None) -> bool:
            return should_prefetch_during_command_wait(
                event, command=command, after_seq=after_seq, matched_result_seq=matched_result_seq,
            )

        # The deduplicated POST may return an ack older than this call's
        # preflight cursor. Its matching nonce, not its age in the transcript,
        # proves that it belongs to the command being resumed.
        if isinstance(retained_result, dict):
            if getattr(self, "reservation_ended", False):
                return _ended_command_result(command, command_nonce or retained_result.get("nonce"))
            observe_deferred_ack(retained_result, retained=True)
            if quit_pending is not None:
                return quit_pending

        while time.monotonic() < poll_deadline and not cancellation_requested():
            remaining = poll_deadline - time.monotonic()
            if remaining <= 0:
                break
            # Parallel games can put several slot requests ahead of this read in the
            # bridge's bounded worker pool.  Sub-second reads then all time out
            # even when the durable command_result already exists.  Give each
            # attempt enough time to reach the server while preserving the
            # final full-transcript lookup below.
            events = poll_unpublished(self, timeout=min(2.0, remaining), include_prefetched=False)
            # One batch can contain interruption followed by a definitive
            # receipt for that same nonce. The later evidence wins.
            for ev in reversed(events):
                observe_deferred_ack(ev)
                if (
                    ev.get("type") == "command_result"
                    and ev.get("command") == command
                    and not ev.get("execution_pending")
                    and event_after_boundary(ev)
                    and (match is None or match(ev))
                ):
                    result_seq = event_sequence(ev)
                    self._hold_events(
                        e for e in events
                        if (e is not ev and should_prefetch(e, matched_result_seq=result_seq))
                    )
                    return ev
            self._hold_events(e for e in events if should_prefetch(e))
            if getattr(self, "reservation_ended", False):
                return _ended_command_result(command, command_nonce)
            if quit_pending is not None:
                return quit_pending
            if not events:
                time.sleep(0.1)
        # The authoritative endpoint is an ordinary GET, not a long poll.  A
        # quick empty response therefore must not spend the whole reserved
        # observation window: keep checking through the caller's real
        # deadline while giving each read enough time to clear queueing under parallel games.
        while match is not None and not cancellation_requested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            code, state = self._get("/state", timeout=min(2.0, remaining))
            if code == 200 and isinstance(state, dict):
                prior_instance = self.instance_id
                self._observe_instance(state)
                # Start itself resets the generation within this stream.
                if (prior_instance is not None and self.instance_id != prior_instance
                        and state.get("transcript_floor_reason") != "archive_recovery"):
                    break
                self._observe_action_delivery_generation(state.get("reset_generation"))
                # This authoritative read also observes the decision that may
                # have raced a queued command.  Preserve it before returning
                # the matching result so a deadline-exhausted handler can
                # expose the menu without another bridge round trip.
                pending = self._enrich_pending_from_state(state.get("pending_request"), state)
                self._remember_actionable_state(state)
                self._remember_pending(pending)
                for event in reversed(state.get("transcript") or []):
                    if not isinstance(event, dict):
                        continue
                    observe_deferred_ack(event)
                    if (
                        event.get("type") == "command_result"
                        and event.get("command") == command
                        and not event.get("execution_pending")
                        and match(event)
                    ):
                        return event
                if state.get("reservation_ended"):
                    return _ended_command_result(command, command_nonce)
                if quit_pending is not None:
                    return quit_pending
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.1, remaining))
        return None

    def discard_rendered_action_transaction(
        self, action_nonce: str, *, action_id: object = None, timeout: float = 1.5,
        live_screens: Any = None,
    ) -> WaitResult:
        """Drain a screen action already represented by an authoritative state.

        Screen-only/info buttons settle through ``state()`` rather than their
        story receipt. Their durable presentation snapshots must still be
        acknowledged, otherwise the old nonce remains auto-selectable and a
        later plain wait can replay that panel ahead of newer story output.
        Semantic events such as inventory/stat changes are not represented by
        that screen snapshot, so the returned receipt preserves them.

        Neither are the game's OWN say/narration lines.  "Represented by the
        rendered state" is true of a screen scrape and of nothing else: a
        script line is an occurrence that the successor screen does not
        contain, so discarding it here is a silent drop, not a de-duplication.
        A test run lost ARIA's antenna-repair instruction (Echoes) that way.  Script
        story is therefore preserved exactly like the semantic rows -- kept in
        the prefetch stash for the next wait when it is parked there, and
        returned on the receipt when the transaction still holds it.
        *live_screens* names the screens that state shows: text told by a
        screen that has closed since is kept the same way.
        """
        try:
            rendered_action_id = int(action_id or 0)
        except (TypeError, ValueError):
            rendered_action_id = 0
        if rendered_action_id > 0:
            remaining_prefetch, delivered_keys = partition_rendered_action_prefetch(
                list(self._prefetched_events or []), rendered_action_id, live_screens,
            )
            self._retain_held_events(remaining_prefetch)
            self._record_delivered_action_events(delivered_keys)
        try:
            receipt = self._wait_action_transaction(
                action_nonce, timeout=max(0.0, float(timeout)), unknown_is_pending=False,
                include_unowned_prefetch=True,
            )
        except Exception:
            receipt = WaitResult(events=[], transaction={
                "action_nonce": action_nonce, "transaction_state": "acceptance_unknown",
                "pending": True, "reason": "rendered_action_receipt_unavailable",
            })
        finally:
            if action_nonce in self._active_action_nonces:
                self._retire_auto_action_nonce(action_nonce, "rendered_screen_state")
        receipt.events = filter_rendered_action_receipt_events(receipt.events, live_screens)
        return receipt

    def command(
        self, cmd_name: str, *, _nonce: str | None = None,
        _fresh_nonce: str | None = None, _deadline: float | None = None, **args: Any,
    ) -> dict:
        binding = (self.bridge_url, self.slot_prefix, self.credential)
        from .action_outcome import ACTION_SUBMISSION, ActionSubmission
        # Acts already have a composed handler scope. Other commands need the
        # same per-call evidence, including direct library/CLI callers.
        evidence = ActionSubmission(command_name=cmd_name) if cmd_name != "act" else None
        token = ACTION_SUBMISSION.set(evidence) if evidence is not None else None
        prior_load = getattr(self, "_pending_load", None) if cmd_name == "load" else None
        prior_nonce = _nonce or (prior_load or {}).get("nonce")
        try:
            result = self._command(cmd_name, _nonce=_nonce, _fresh_nonce=_fresh_nonce,
                                   _deadline=_deadline, **args)
        except Exception as exc:
            if evidence is None:
                raise
            recovered = recover_command_exception(
                exc,
                cmd_name=cmd_name,
                original_command=evidence.command or {},
                prior_nonce=prior_nonce,
                response=evidence.response if isinstance(evidence.response, dict) else {},
            )
            if recovered is None:
                raise
            result = recovered
        finally:
            if token is not None:
                ACTION_SUBMISSION.reset(token)
        if binding != (self.bridge_url, self.slot_prefix, self.credential):
            return result
        # A recovery poll can have parked an interruption just before
        # finding the definitive result. The caller gets the result now,
        # so a later wait must not announce the superseded uncertainty.
        if (self._prefetched_events and isinstance(result, dict)
                and result.get("type") == "command_result" and result.get("nonce")
                and result.get("command") == cmd_name):
            from .action_outcome import action_verdict
            if action_verdict(result).kind not in {"pending", "unconfirmed"}:
                self.retain_held_events(lambda row: not (
                    row.get("late_command_result") and row.get("type") == "command_result"
                    and row.get("command") == cmd_name and row.get("nonce") == result["nonce"]
                    and _event_seq(row) <= _event_seq(result)
                    and action_verdict(row).kind == "unconfirmed"))
        self._command_receipt_watches = update_command_receipt_watches(
            self._command_receipt_watches, cmd_name=cmd_name, args=args, result=result,
        )
        return result

    def _tag_late_command_receipts(self, events):
        """Retain a definitive correction for the next user-visible wait."""
        tagged, clear_pending, updated_watches = compute_late_command_receipt_tags(
            events, pending_load=getattr(self, "_pending_load", None),
            watches=self._command_receipt_watches,
        )
        if clear_pending:
            self._pending_load = None
        self._command_receipt_watches = updated_watches
        return tagged

    def _command(
        self, cmd_name: str, *, _nonce: str | None = None, _fresh_nonce: str | None = None,
        _deadline: float | None = None, **args: Any,
    ) -> dict:
        """Send a generic command and wait for result.

        Each logical command carries a fresh idempotency nonce unless
        *_nonce* is supplied to recover an earlier attempt. An unknown command
        resends only its retained first payload, after the bridge proves that
        nonce was never received within its original replay window.
        Internal callers may pin a first submission with *_fresh_nonce*.
        """
        # All local callers pass a monotonic boundary. Keep the same deadline
        # through preflight, submission and receipt observation.
        elapsed_deadline = _deadline
        if _nonce is not None and _fresh_nonce is not None:
            raise ValueError("A command cannot be both new and resumed")
        if any(value is not None and (not isinstance(value, str) or not value.strip())
               for value in (_nonce, _fresh_nonce)):
            return refusal('invalid_command_nonce', 'Command nonce must be a nonempty string when supplied.',
                           accepted=False, submission_attempted=False)
        observing = _nonce is not None and cmd_name != "act"
        pending_load = getattr(self, "_pending_load", None)
        if cmd_name in {"load", "save"} and observing and args == {"other": False}:
            # A default false flag is harmless for nonce-only reads, but it
            # cannot authorize resending an uncertain shared-save request.
            original = ((cmd_name == "load" and _load_redelivery(pending_load or {}))
                        or self._uncertain_command_submissions.get(_nonce) or {})
            if (original.get("args") or {}).get("other") is not True:
                args = {}
        if cmd_name == "load" and isinstance(pending_load, dict) and _nonce is None:
            remaining = max(0.0, elapsed_deadline - time.monotonic()) if _deadline is not None else 2.0
            pending_code, pending_state = 0, None
            if remaining > 0:
                pending_code, pending_state = self._get("/state", params=STATUS_ONLY, timeout=min(2.0, remaining))
                if pending_code == 200 and isinstance(pending_state, dict):
                    self._observe_instance(pending_state)
                    pending_load = self._pending_load
            if pending_code != 200 or not isinstance(pending_state, dict):
                return refusal("load_state_unavailable",
                    "Could not check the previous load. No new load was submitted. Read state or resume the previous command_nonce.",
                    accepted=False, submission_attempted=False,
                    resume_with={"command_nonce": pending_load["nonce"]})
        if cmd_name == "load" and isinstance(pending_load, dict):
            pending_nonce = pending_load["nonce"]
            if ((_nonce is not None and _nonce != pending_nonce)
                    or (_nonce is None and not _load_retry_payload_matches(
                        args, pending_load.get("args")))
                    or (args and not _load_retry_payload_matches(args, pending_load.get("args")))):
                return _load_in_progress(pending_nonce, (pending_load.get("args") or {}).get("slot"),
                                         "A load{} is still being observed. Resume its command_nonce first.")
            remaining = max(0.0, elapsed_deadline - time.monotonic()) if _deadline is not None else 45.0
            return self._wait_load_ready(pending_nonce, min(45.0, remaining))
        nonce = _nonce or _fresh_nonce or uuid.uuid4().hex
        self._last_command_nonce = nonce
        command_start_seq: int | None = None
        command_start_generation: int | None = None
        command_start_signature: tuple | None = None
        code = 0
        state = {}
        reset_boundary_command = cmd_name in {"start", "load"}
        remaining = (elapsed_deadline - time.monotonic() if _deadline is not None else 2.0)
        if remaining <= 0:
            result = transport_timeout_before_submission()
            if cmd_name == 'save':
                return _save_preflight_refusal(result, _nonce)
            if observing:
                return _command_observation_unavailable(result, nonce)
            return result
        try:
            # The start signature needs status, counters and the pending
            # request; only a resumed save looks for its receipt in the rows.
            code, state = self._get("/state", params=None if (observing and cmd_name == 'save' and not args)
                                    else STATUS_ONLY, timeout=min(2.0, remaining))
            if code == 200 and isinstance(state, dict):
                self._observe_action_delivery_generation(state.get("reset_generation"))
                command_start_seq = int(state.get("event_counter", 0) or 0)
                generation = state.get("reset_generation")
                if generation is not None:
                    command_start_generation = int(generation)
                pending = state.get("pending_request") or {}
                context = state.get("context")
                if isinstance(context, dict):
                    context = context.get("context")
                command_start_signature = (
                    state.get("status"), context, pending.get("type"), pending.get("id"),
                    tuple(pending.get("choices") or ()),
                )
        except Exception:
            command_start_seq = None
        if not isinstance(state, dict):
            state = {}
        replay_pins = command_replay_pins(state)
        if code == 0 and self.bridge_unreachable():
            # Nobody answered: the one outage refusal, before any submission.
            # A slow read on a live bridge still posts an act, as before.
            outage = bridge_outage_refusal(command_nonce=nonce, accepted=False, submission_attempted=False,
                                           mutation_may_have_applied=False)
            # A resumed nonce sends nothing new either, but its earlier
            # submission stays unknown: the same outage, outcome unconfirmed.
            return _command_observation_unavailable(outage, nonce) if observing else outage
        if not observing and cmd_name != 'act' and not replay_pins:
            reason = 'command_replay_protocol_mismatch' if code == 200 else 'command_identity_unavailable'
            return refusal(
                reason,
                ('Command was not submitted: the bridge does not provide a valid replay identity. '
                 'Restart the bridge with this vnflight build.' if code == 200 else
                 'Command was not submitted: the bridge replay identity could not be read. Read state and retry.'),
                command_nonce=nonce, accepted=False, submission_attempted=False,
                mutation_may_have_applied=False)
        if observing and cmd_name == 'save' and not args:
            for record in reversed(state.get('transcript') or []):
                if (isinstance(record, dict) and record.get('type') == 'command_result'
                        and record.get('command') == cmd_name and record.get('nonce') == nonce
                        and not record.get('execution_pending')):
                    return record  # Reading a retained receipt cannot execute anything.
        if cmd_name == "load":
            load_action, load_reply = decide_load_command_preflight(
                self, nonce_arg=_nonce, args=args, state=state,
            )
            if load_action == "return":
                return load_reply
            if load_action == "wait_load":
                remaining = max(0.0, elapsed_deadline - time.monotonic()) if _deadline is not None else 45.0
                return self._wait_load_ready(_nonce, min(45.0, remaining))
        remaining = (elapsed_deadline - time.monotonic() if _deadline is not None else 15.0)
        if remaining <= 0:
            result = transport_timeout_before_submission()
            if cmd_name == 'save':
                return _save_preflight_refusal(result, _nonce)
            if observing:
                return _command_observation_unavailable(result, nonce)
            return result
        # A command receipt does not deliver unread narrative. In particular,
        # raw acts must leave held story available to the next state/wait.
        if not observing:
            self._invalidate_delivered_screen_hint()
        if cmd_name == "load" and not observing:
            if not state.get("instance_id") or state.get("reset_generation") is None:
                return refusal("load_identity_unavailable",
                               "Cannot submit a load without the current bridge instance and generation. Read state and retry.")
            original = {"name": "load", "nonce": nonce, **replay_pins}
            if args:
                original["args"] = dict(args)
            self._pending_load = {"nonce": nonce, "instance_id": state["instance_id"],
                                  "submission": original, "submission_unknown": True,
                                  "args": dict(args),
                                  "start_generation": state["reset_generation"],
                                  # Preflight may precede a lifecycle boundary
                                  # that still occurs before admission. Only
                                  # the acceptance reply proves this position.
                                  "start_seq": None,
                                  "prior_restore_id": (state.get("restoration") or {}).get("restore_id")
                                  if isinstance(state, dict) else None}
        submission = self._send_command(
            cmd_name,
            args if args else None,
            nonce=nonce,
            timeout=min(15.0, remaining),
            **(replay_pins if cmd_name != 'act' and not observing else {}),
            **({'observe_only': True} if observing else {}),
        )
        if cmd_name != "act":
            from .action_outcome import ACTION_SUBMISSION
            evidence = ACTION_SUBMISSION.get()
            if evidence is not None:
                evidence.command = evidence.command or dict(name=cmd_name, nonce=nonce)
                evidence.response = getattr(submission, "response", None)
        ok, msg = submission
        post_acceptance_unknown = bool(getattr(submission, "acceptance_unknown", False))
        if cmd_name == 'load' and observing and ok:
            response = getattr(submission, 'response', None) or {}
            receipt = response.get('command_result')
            if isinstance(receipt, dict) and receipt.get('success') is False:
                return receipt
            # A nonce-only observer may follow the original queue/readiness,
            # but never constructs or retains a replacement submission.
            self._pending_load = dict(nonce=nonce,
                instance_id=response.get('instance_id') or state.get('instance_id'),
                # A pending native transfer can outlive the generic admission
                # cache. Its observer has proof of admission but no resend pins.
                observed_pending=response.get('pending') is True,
                start_generation=response.get('start_generation', command_start_generation),
                args=response.get('command_args'), start_seq=response.get('start_seq'))
        if cmd_name == "load" and self._pending_load is not None:
            self._pending_load["submission_unknown"] = post_acceptance_unknown
            response = getattr(submission, "response", None) or {}
            if type(response.get('start_seq')) is int:
                self._pending_load['start_seq'] = response['start_seq']
            if response.get("reason") == "load_already_applied":
                remaining = max(0.0, elapsed_deadline - time.monotonic()) if _deadline is not None else 45.0
                return self._wait_load_ready(nonce, min(45.0, remaining))
        if ok:
            retained = (getattr(submission, "response", None) or {}).get("command_result")
            if (cmd_name != "load" and isinstance(retained, dict)
                    and not retained.get("execution_pending")
                    and retained.get("nonce") == nonce and retained.get("command") == cmd_name):
                return retained
            if state.get("reservation_ended"):
                return _ended_command_result(cmd_name, nonce)
            result_match = lambda event: event.get("nonce") == nonce
            # Every nonce-matched command can be slow, including native saves
            # and adapter work. Poll until its receipt or the caller's deadline;
            # a fast result still returns immediately. Direct callers without
            # a budget get the same bounded default for every command kind.
            _result_timeout = (max(0.0, elapsed_deadline - time.monotonic())
                               if _deadline is not None else 45.0)
            if _result_timeout <= 0:
                return {
                    "ok": False,
                    "success": False,
                    "confirmed": False,
                    "acceptance_unknown": True,
                    "mutation_may_have_applied": True,
                    "retry_safe": False,
                    "command_nonce": nonce,
                    "transaction_state": "acceptance_unknown",
                    "reason": "transport_timeout_after_submission",
                    "error": (
                        f"Command '{cmd_name}' was submitted, but the call's time "
                        "budget ran out before the game confirmed it. Do not submit "
                        f"a fresh retry; {_unconfirmed_check(cmd_name, getattr(self, '_transport_status', None))} or check the original "
                        "outcome using the same command_nonce."
                    ),
                    "message": msg,
                }
            result = self._wait_command_result(
                cmd_name,
                timeout=_result_timeout,
                caller_timeout=(max(0.0, elapsed_deadline - time.monotonic())
                                if elapsed_deadline is not None else None),
                command_nonce=nonce,
                **({"retained_result": retained} if isinstance(retained, dict) else {}),
                after_seq=None if reset_boundary_command else command_start_seq,
                match=result_match,
                reset_after_generation=(command_start_generation if cmd_name == "load" else None),
                load_after_signature=(command_start_signature if cmd_name == "load" else None),
            )
            if result:
                if (cmd_name == "load"
                        and result.get("confirmation") in {"bridge_reset", "state_transition"}):
                    result["nonce"] = nonce
                    if args.get("slot"):
                        # The game's own name for the file outranks the alias typed.
                        result.setdefault("slot", args["slot"])
                return result
            # The command was accepted by the bridge, but the game never
            # pushed a command_result.  Reporting ok:True here made
            # save/load/etc. look successful when the shim never executed
            # them (e.g. the command was lost or the game is wedged).
            return {
                "ok": False,
                "success": False,
                "confirmed": False,
                "acceptance_unknown": True,
                "mutation_may_have_applied": True,
                "retry_safe": False,
                "command_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "reason": "command_result_timeout_after_submission",
                "error": (
                    f"Command '{cmd_name}' was submitted but not confirmed "
                    "by the game (no result within timeout). Do not submit "
                    f"a fresh retry; {_unconfirmed_check(cmd_name, getattr(self, '_transport_status', None))} or check the original "
                    "outcome using the same command_nonce."
                ),
                "message": msg,
            }
        if cmd_name == "load" and not post_acceptance_unknown:
            self._pending_load = None
        if post_acceptance_unknown:
            return {
                "ok": False,
                "success": False,
                "confirmed": False,
                "acceptance_unknown": True,
                "mutation_may_have_applied": True,
                "retry_safe": False,
                "command_nonce": nonce,
                "transaction_state": "acceptance_unknown",
                "reason": "transport_timeout_after_submission",
                "error": (
                    f"Command '{cmd_name}' may have reached the bridge. "
                    f"Do not submit a fresh retry; {_unconfirmed_check(cmd_name, getattr(self, '_transport_status', None))} or check the "
                    "original outcome using the same command_nonce."
                ),
                "message": msg,
            }
        response = getattr(submission, "response", None) or {}
        if (cmd_name == "save" and response.get("reason") in {
                "save_protocol_unverified", "transport_timeout_before_submission"}):
            return _save_preflight_refusal(dict(response, ok=False, success=False,
                                                command_nonce=nonce, error=msg), _nonce)
        if self._reservation_busy(503, response):
            return refusal("reservation_busy",
                           "Reservation busy; nothing was sent. Retry after contention clears.",
                           confirmed=False, command_nonce=nonce, retry_safe=True, accepted=False,
                           acceptance_unknown=False, mutation_may_have_applied=False,
                           # A tool that takes command_nonce may resume this one,
                           # repeating this call's arguments.
                           resume_with={"command_nonce": nonce, "same_call": True})
        if response.get("error_reason") == "reservation_ended" and not observing:
            # The credential layer refused it before admission: nothing ran.
            return reservation_ended_refusal(getattr(self, "_stream_process", None), command_nonce=nonce)
        return _bridge_rejection(response, msg, nonce)

    # -- state queries -------------------------------------------------------

    def _reading_privately(self) -> bool:
        """Inside ``presented_table.private_read``: reads observe the game
        but leave the read caches (observed snapshot, presentation) too."""
        return bool(getattr(self, "_private_state_read", False))

    def text_follows_hold(self, game_state: Any, story_rows: Any = (), *,
                          now: float | None = None) -> float:
        """Seconds a reply may still wait for this surface's text (act_settle)."""
        from .act_settle import text_follows_hold_for_state
        seen = self.__dict__.setdefault("_text_follows_seen", {})
        return text_follows_hold_for_state(
            seen, game_state, story_rows,
            now=time.monotonic() if now is None else now,
        )

    def text_follows_checkpoint(self) -> list:
        """The held surfaces, for a process-spanning session (CLI or MCP restart)."""
        from .act_settle import text_follows_checkpoint_rows
        return text_follows_checkpoint_rows(
            self.__dict__.get("_text_follows_seen"),
            now_mono=time.monotonic(),
            now_wall=time.time(),
        )

    def restore_text_follows(self, rows: Any) -> None:
        """Restore held surfaces saved by text_follows_checkpoint."""
        from .act_settle import restore_text_follows_rows
        restore_text_follows_rows(
            self.__dict__.setdefault("_text_follows_seen", {}),
            rows,
            now_mono=time.monotonic(),
            now_wall=time.time(),
        )

    def _remember_actionable_state(self, raw):
        """Cache what a full state read observed. A read never moves the
        decision the reader was shown (``last_request_id``, ``last_choices``,
        ``last_actionable_snapshot``): only a published reply does."""
        if self._reading_privately():
            return
        from .presentation import presentation_from_state
        self.observed_actionable_snapshot = actionable_state_snapshot(raw)
        self.last_presentation = presentation_from_state(raw)
        import copy
        self.last_decision_state = copy.deepcopy({
            key: raw.get(key) for key in
            ("game_state", "pending_request", "screen", "context", "decision", "status")
        }) if self.last_presentation else {}

    def state(self, *, timeout: float = 3.0) -> dict:
        """Full game state including transcript, pending, inventory."""
        self.state_error = None
        code, data = self._get("/state", timeout=max(0.0, timeout))
        if observation_superseded():
            # A takeover rebound this client: the read error is not the
            # replacement binding's.
            return UnreadableState()
        self.state_error = self._state_read_error(code, data)
        if code == 200 and data:
            self._observe_instance(data)
            self.reservation_ended = bool(data.get("reservation_ended"))
            self._observe_action_delivery_generation(
                data.get("reset_generation"))
            pending = self._enrich_pending_from_state(
                data.get("pending_request"),
                data,
            )
            if pending is not data.get("pending_request"):
                data = dict(data)
                data["pending_request"] = pending
            # Read caches only; a private read leaves them too.
            self._remember_actionable_state(data)
            self._remember_pending(pending)
            record_direct_input(self, pending, data.get("decision"))
            if "gameplay_seen" in data:
                self._last_gameplay_seen = bool(data.get("gameplay_seen"))
        return data if code == 200 and data else UnreadableState(self.state_error)

    def pending(self, *, timeout: float = 3.0) -> dict | None:
        """Current pending choice/input request, or None."""
        code, data = self._get("/pending", timeout=max(0.0, timeout))
        if code == 200 and data:
            p = data.get("pending")
            self._remember_pending(p)
            if not observation_superseded() and p and p.get("type") == "input_request":
                self._pending_timeline = p, data.get("decision")
                record_direct_input(self, p, data.get("decision"))
            return p
        return None

    def transcript(self, last: int = 20, *, timeout: float = 3.0) -> list[dict] | None:
        """Recent events from the transcript."""
        self.transcript_error = None
        code, data = self._get(
            "/transcript", params={"last": str(last)},
            timeout=max(0.0, timeout),
        )
        if observation_superseded():
            return None  # Neither the floor nor the error is the replacement's.
        if code == 200 and data:
            self.transcript_floor = (data.get("transcript_floor"), data.get("transcript_floor_reason"))
            return story_ordered(data.get("transcript", []))
        self.transcript_error = {"error": "transcript_unavailable", "http_status": code,
            "message": "Transcript read failed; retry with the same cursor."}
        return None

    def get_transcript(self, last_n: int = 20) -> list[dict] | None:
        """Alias for transcript() — used by format.py helpers."""
        return self.transcript(last=last_n)

    def visual_history(self, *, after=None, limit=None, images=True, automatic=False, timeout=2.0, eligibility=None,
                       status_only=False, view=None) -> dict:
        """Read retained frames without advancing either the game or story cursor."""
        # Coverage can reach hundreds of anchors. Keep it out of the route,
        # whose credential validator intentionally limits targets to 4 KiB.
        params = {'limit': limit, 'images': images, 'automatic': automatic}
        if status_only:
            params.update(status_only=True, view=view)
        if after is not None:
            params['after'] = after
        if eligibility is not None:
            params['eligibility'] = eligibility
        code, data = self._post('/visual-history', params, timeout=timeout)
        if code == 200 and isinstance(data, dict) and 'visual_frames' in data:
            return data
        return {'error': 'Visual history unavailable', 'http_status': code}

    def screenshot(self, *, timeout: float = 10.0, marks: bool = True) -> str | None:
        """Request a fresh frame; never substitute an unrelated cached image."""
        # Why the last capture returned None, for CLI and MCP alike.
        self.last_screenshot_failure = None
        deadline = time.monotonic() + max(0.0, timeout)
        if time.monotonic() >= deadline:
            self.last_screenshot_failure = dict(reason="screenshot_deadline_expired",
                                                error="the call's time budget expired")
            return None
        capture_id = uuid.uuid4().hex
        labels = read_table(self).screenshot_marks() if marks else None
        result = self.command("screenshot", capture_id=capture_id, hide_gui=False,
                              _deadline=deadline, **({"marks": labels} if labels else {}))
        if not result.get("success"):
            error = result.get("error")
            if result.get("acceptance_unknown") or result.get("outcome_unconfirmed"):
                # A capture changes nothing; the generic same-nonce advice
                # names an id screenshot never exposes.
                error = "the capture request was not confirmed; take another screenshot"
            self.last_screenshot_failure = dict(
                reason=result.get("reason") or "screenshot_unavailable",
                error=error if isinstance(error, str) and error else "the game did not capture a frame",
                sent=result.get("delivery") != DELIVERY_NOT_SENT)
            return None
        while time.monotonic() < deadline and not cancellation_requested():
            remaining = max(0.0, deadline - time.monotonic())
            if not remaining:
                break
            code, data = self._get("/screenshot", params={"capture_id": capture_id}, timeout=min(2.0, remaining))
            if code == 200 and data and data.get("capture_id") == capture_id:
                return data.get("screenshot")
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        self.last_screenshot_failure = dict(
            reason="screenshot_not_received", sent=True,
            error="the game accepted the capture, but its frame did not reach the bridge in time")
        return None

    def screen(self) -> dict | None:
        """Legacy screen view, with optional full observed ``snapshot_texts``.

        ``texts`` retains event-delta semantics. The separate snapshot list
        claims no additional freshness or provenance for controls/metadata.
        """
        code, data = self._get("/screen", timeout=2.0)
        if code == 200 and data:
            screen = data.get("screen")
            snapshot = data.get("snapshot_texts")
            if isinstance(snapshot, list) and all(isinstance(text, str) for text in snapshot):
                return dict(screen or {}, snapshot_texts=list(snapshot))
            return screen
        return None

    def _read_on_through(self, scoped: WaitResult, position: int, poll_serial: int,
                         remaining: float, on_events) -> None:
        """After an earlier act's receipt, read on through *position*.

        A wait that must deliver through a stream position (a rewind's
        landing) may first drain an act still in flight; its receipt ends at
        that act's rows, before the landing. The ordinary rows after it are
        read in order (that act's own trailing rows included, another
        action's rows a fence) and added to the same result.
        """
        if (remaining <= 0 or scoped.interrupted or scoped.stream_closed or scoped.foreign_action_boundary
                or self.delivered_through(position, poll_serial)):
            return
        action_id = (scoped.transaction or {}).get("action_id")
        tail = self.wait(timeout=remaining, on_events=on_events, ordinary_only=True,
                         ordinary_action_id=action_id if type(action_id) is int else None,
                         deliver_through=position)
        scoped.events.extend(tail.events)
        scoped.pending, scoped.screen = tail.pending, tail.screen
        scoped.stream_closed, scoped.interrupted = tail.stream_closed, tail.interrupted
        scoped.foreign_action_boundary = tail.foreign_action_boundary
        scoped.stop_reason = tail.stop_reason
        scoped.stop_detail = getattr(tail, "stop_detail", None)

    def delivered_through(self, position: int, poll_serial: int) -> bool:
        """Every row before stream position *position* has been delivered.

        None of them is still held in prefetch, and either the cursor passed
        the position or a fresh state read after *poll_serial* (a
        ``_state_poll_serial`` value) fetched every row after the cursor. The
        caller knows the bridge held all those rows before that serial was
        taken (a kept rewind landing names its frame only once it arrived).
        """
        if any(0 < _event_seq(event) < position for event in self._prefetched_events or ()):
            return False
        return (self.cursor or 0) >= position or getattr(self, "_state_poll_serial", 0) != poll_serial

    def _retained_load_result(self, nonce: str, deadline: float, *, admitted: bool) -> dict | None:
        """A retained receipt or definitive loss of evidence. A failed read settles nothing."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        code, data = self._post("/command-result", {"name": "load", "nonce": nonce},
                                timeout=min(2.0, remaining))
        receipt = data.get("command_result") if code == 200 and isinstance(data, dict) else None
        if (isinstance(receipt, dict) and receipt.get("command") == "load"
                and receipt.get("nonce") == nonce):
            return dict(receipt, type="command_result")
        # With no admission proof a missing identity can also mean the
        # original POST never arrived. Preserve its pinned recovery path.
        if (code == 409 and isinstance(data, dict) and data.get("command_nonce") == nonce
                and data.get("pending") is False and data.get("outcome_unconfirmed") is True
                and (data.get("reason") == "command_result_unavailable"
                     or (admitted and data.get("reason") == "command_retry_identity_unavailable"))):
            self._uncertain_command_submissions.pop(nonce, None)
            return _command_observation_unavailable(data, nonce)
        return None

    def rewind_landing(self, nonce: str, *, timeout: float = 2.0) -> dict | None:
        """The landing the bridge kept for this rewind command, or None.

        A receipt read: it moves no reader and runs nothing.
        """
        code, data = self._post("/command-result", {"name": "rewind", "nonce": nonce},
                                timeout=max(0.0, timeout))
        landing = data.get("rewind_landing") if code == 200 and isinstance(data, dict) else None
        return landing if isinstance(landing, dict) else None

    def game_state(self, *, timeout: float = 2.0) -> dict | None:
        """Current game state (post-transform interactions, stats, inventory)."""
        code, data = self._get("/game_state", timeout=max(0.0, timeout))
        if code == 200 and data:
            if isinstance(data.get("decision"), dict):
                self._remember_actionable_state(data)
            return data.get("game_state")
        return None

    def status(self, *, timeout: float = 3.0) -> dict:
        """Bridge status for this slot."""
        code, data = self._get("/status", timeout=max(0.0, timeout))
        return data if code == 200 and data else {}

    def inventory(self) -> dict:
        """Current inventory."""
        code, data = self._get("/inventory", timeout=3.0)
        return data if code == 200 and data else {}
