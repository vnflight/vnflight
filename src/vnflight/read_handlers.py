"""Handler context, shared delivery/timeline tracking, and read-only state/info/sections/transcript handlers."""

from __future__ import annotations

from dataclasses import dataclass, field
import inspect
import json
import threading
import time
from typing import Any, Callable, Protocol

from .act_settle import note_wait_again
from .action_outcome import _session_ended_text, refusal
from .action_surface import selectable_row
from .call_scope import cancellation_requested
from .client import (
    ENDED_GAME_MESSAGE,
    _command_observation_unavailable,
    _save_preflight_refusal,
    actionable_state_snapshot,
    unclaimed_reservation_error,
)
from .client_decisions import _watched_outcome, shown_control_key
from .delivery_ownership import (
    ActionDeliveryOwnership,
    _VISIBLE_STORY_EVENT_TYPES,
    row_shown_in_story_order,
)
from .format import format_state_text, tool_ref
from .lifecycle import has_actionable_screen_buttons
from .overlay_presentation import OverlayPresentationState, _reset_timeline_context
from .presentation import clear_presentation
from .presented_table import (
    UNBOUND_NUMBERS_GUIDANCE,
    private_read,
    publish,
    sections_table,
    table_record,
)
from .settle import (
    _call_with_timeout,
    _has_actionable_rendered_state,
    _rendered_text_follows,
    screen_signature,
)
from .wait_reconcile import (
    _WITHHELD_DECISION_FIELDS,
    _build_decision_state_data,
    _rendered_transcript_entries,
    _same_observation,
    _surface_transport_suspension,
    _transcript_event_cursor,
    collect_data_auto_taken_labels,
)


class GameClient(Protocol):
    """Minimal interface that both BridgeClient and Session satisfy."""

    def wait(self, timeout: int = 60, **kw) -> Any: ...
    def pending(self) -> dict | None: ...
    def act(self, target: int | str) -> dict: ...
    def input_text(
        self,
        text: str,
        *,
        deadline: float | None = None,
        request_id: str | None = None,
    ) -> dict: ...
    def screenshot(self, *, timeout: float = 10.0, marks: bool = True) -> str | None: ...
    def state(self) -> dict: ...
    def transcript(self, last: int = 20) -> list[dict] | None: ...
    def command(self, name: str, **kwargs: Any) -> dict: ...
    def _get(self, path: str, timeout: float = 5.0) -> tuple[int, dict | None]: ...


@dataclass
class Hooks:
    """Extension points for tool handlers.

    Each hook is optional (None = no-op / use default).
    Hooks can be replaced or chained by an integration.
    """

    # screenshot: transform image bytes (e.g. downscale).
    # fn(base64_png) -> base64_png
    format_screenshot: Callable[[str], str] | None = None

    # wait: called for each *batch* of events during wait (streaming)
    # AND once per idle main-loop iteration with an empty list (so
    # peek-only callbacks can interrupt even in quiet bridge states).
    # fn(batch: list[dict]) -> Any
    # Return a truthy value to ask wait() to return early with
    # ``WaitResult.interrupted=True``; return None / falsy to continue.
    # An integration can use the truthy-return to interrupt a long wait when
    # an operator message lands; pure forwarding callbacks just
    # forward non-empty batches and return None on the empty tick.
    on_event: Callable[[list[dict]], Any] | None = None

    # wait: post-process the structured wait data before formatting.
    # fn(data, result) -> data
    after_wait: Callable[[dict, Any], dict] | None = None

    # act: post-process after action is taken.
    # fn(action_type, target, result) -> result
    after_act: Callable[[str, str, dict], dict] | None = None

    # mutating gameplay action: called immediately before the handler
    # forwards an action to the bridge/shim. Integrations can use this as a
    # gateway to pace a visible UI before the game state changes.
    # fn(tool_name, payload) -> None
    before_action: Callable[[str, dict], None] | None = None

    # state: post-process structured state data.
    # fn(data) -> data
    after_state: Callable[[dict], dict] | None = None

    # save/load: post-process after save or load command.
    # fn(command_name, result) -> result
    after_command: Callable[[str, dict], dict] | None = None

    # lifecycle: run a vnflight CLI command.
    # fn(*args, timeout) -> {"ok": True, "output": str} or {"error": str}
    run_cli: Callable[..., dict] | None = None

    # MCP: lazily attach the shared client before a live-game call. This runs
    # inside the presentation-call lane so it cannot rebind an active call.
    ensure_attached: Callable[[], None] | None = None


@dataclass
class HandlerContext:
    """Holds the client and hooks for a tool handler session."""

    client: Any  # GameClient
    hooks: Hooks = field(default_factory=Hooks)
    # Default for act(wait=...): when True, act() automatically
    # follows up with wait() and merges the results.
    act_wait: bool = True
    # Auto-retry of provably transient pre-dispatch refusals. None falls back
    # to VNFLIGHT_ACT_AUTO_RETRY / _LIMIT / VNFLIGHT_ACT_RETRY_NOTES, then to
    # the defaults (on, one retry, notes off).
    act_auto_retry: bool | None = None
    act_auto_retry_limit: int | None = None
    act_retry_notes: bool | None = None
    output_format: str = "text"
    available_tools: frozenset[str] | None = None
    # Anomaly visibility for agent-facing renders: "off", "errors"
    # (game failures only, the default) or "all". Set by set_format.
    anomaly_visibility: str = "errors"
    # Story window in seconds for act()/wait() set by set_format for this
    # session; None uses the configured default (_story_window).
    story_window: float | None = None
    # MCP's optional image delivery. CLI text rendering leaves this unset.
    visual_delivery: Any = field(default=None, repr=False)
    visual_reply_prepare: Any = field(default=None, repr=False)
    reader_continuation: Any = field(default=None, repr=False)
    reader_attach_pending: Any = field(default=None, repr=False)
    # Every occurrence ledger this session owns: booked overlay panel,
    # pending/durable/provisional delivery records, callback mirrors and the
    # presentation receipts that suppress a replay. They are cleared together
    # through the state object's reset()/baseline(), never field by field.
    overlay: OverlayPresentationState = field(default_factory=OverlayPresentationState, repr=False)
    # Public calls that can consume or expose story state are serialized per
    # game before their handlers run. A later call therefore cannot consume
    # bridge rows while an earlier response is still being composed.
    _presentation_call_lock: Any = field(default_factory=threading.Lock, repr=False)
    _lifecycle_call_lock: Any = field(default_factory=threading.Lock, repr=False)
    _lifecycle_call_name: str | None = field(default=None, repr=False)
    _presentation_call_thread: int | None = field(default=None, repr=False)
    _presentation_wait_owner: Any = field(default=None, repr=False)
    _presentation_owner_lock: Any = field(default_factory=threading.Lock, repr=False)
    # Diagnostic lease for the serialized presentation lane. The lock remains
    # fail-closed; if a handler wedges, overlapping callers receive the owner
    # and age instead of an opaque refusal that looks identical forever.
    _presentation_call_name: str | None = field(default=None, repr=False)
    _presentation_call_started_at: float = field(default=0.0, repr=False)
    _presentation_call_watchdog_seconds: float = field(default=305.0, repr=False)
    _presentation_call_watchdog_at: float = field(default=0.0, repr=False)
    # Lifecycle tools (stop/launch/bridge_connect) must stay reachable while
    # the lane is wedged, otherwise an agent whose `wait timeout=300` is stuck
    # on a dead game has no escape short of killing the MCP process. Setting
    # this asks the live observation to abandon itself at its next poll; the
    # incoming lifecycle call clears it once it owns the lane.
    _presentation_lane_preempt: Any = field(default_factory=threading.Event, repr=False)
    # How long a lifecycle tool waits for the interrupted owner to hand the
    # lane back before it proceeds anyway. A wait poll is capped at 5s, so the
    # default leaves one full poll plus scheduling margin.
    _presentation_preempt_wait_seconds: float = field(default=8.0, repr=False)
    # Bumped whenever a lifecycle call proceeds without the lane. A handler
    # that was composing across that bump is describing a game that is gone:
    # its rows must never be released and its ledger writes are discarded.
    _presentation_lane_epoch: int = field(default=0, repr=False)
    # A process-local CLI context cannot carry provisional latest-screen rows
    # into the next command. It disables look-ahead and relies on durable
    # events; persistent MCP contexts keep the default.
    allow_live_overlay_lookahead: bool = field(default=True, repr=False)
    # Typed text per input-confirmation hook nonce, so a late hook row can
    # name its input. Bounded; see _remember_input_hook_text.
    _input_hook_texts: dict = field(default_factory=dict, repr=False)
    # Labels of sole options the shim took automatically since the agent last
    # saw a real decision. A state sample from the auto-skip delay can outlive
    # the take in any later composition step.
    _auto_taken_labels: set = field(default_factory=set, repr=False)
    config: dict | None = field(default=None, repr=False)
    games_dir: str | None = None
    # Non-zero while handle_act composes. Its internal settle waits render
    # candidate output that may never reach the caller, so they must not
    # rewrite the numeric binding; the composed act response is bound once,
    # by _bind_returned_pending. See presented_table.publish (kind "read").

    def __post_init__(self) -> None:
        register = getattr(self.client, "on_binding_reset", None)
        if callable(register):
            register(self._reset_binding_presentation)

    def _reset_binding_presentation(self) -> None:
        self.overlay.reset()
        self.overlay.timeline_source_sequences = {}


def _reconcile_applied_timeline_jump(
    ctx: HandlerContext, *, detach_slot: bool = False,
) -> None:
    """Perform no-I/O bookkeeping after an applied load or launch."""
    _reset_timeline_context(
        ctx,
        clear_client_prefetch=detach_slot,
        # Same-slot loads may complete before /state exposes the increment.
        # Retain generation-qualified ownership until that authoritative read
        # prunes it; detached/rebound slots share no occurrence identity.
        clear_client_action_delivery=detach_slot,
    )
    ctx.overlay.timeline_source_sequences = {}
    client = ctx.client
    if detach_slot:
        # A detached reservation no longer owns any command recovery.
        # Same-slot loads, including their outstanding receipt, stay intact.
        reset = getattr(client, "reset_binding", None)
        if callable(reset):
            reset()
        client.cursor = 0
    client._last_poll_pending = None
    if detach_slot:
        client.slot_prefix = ""


def _latest_fresh_timeline_boundary(
    ctx: HandlerContext, events: list[dict] | None,
) -> dict | None:
    """Return the newest lifecycle marker not yet seen by the handler."""
    latest = None
    for event in events or []:
        if not isinstance(event, dict) or event.get("type") not in {
            "game_started", "game_resumed",
        }:
            continue
        source_id = str(event.get("_source_id") or "legacy")
        source_seq = event.get("_source_seq")
        if type(source_seq) is not int:
            source_seq = event.get("_seq")
        if (
            type(source_seq) is int
            and source_seq > ctx.overlay.timeline_source_sequences.get(source_id, 0)
        ):
            latest = event
    return latest


def _timeline_boundary_action_owners(
    ctx: HandlerContext,
    events: list[dict] | None,
    *,
    fallback_action_nonce: str | None = None,
    fallback_action_id: object = None,
) -> tuple[str | None, set[str], object]:
    """Return every active action not proven older than a fresh boundary."""
    latest_boundary = _latest_fresh_timeline_boundary(ctx, events)
    if latest_boundary is None:
        return None, set(), None
    boundary_action_id = latest_boundary.get("action_id")
    try:
        normalized_boundary_id = int(boundary_action_id or 0)
    except (TypeError, ValueError):
        normalized_boundary_id = 0

    client = ctx.client
    action_nonces_for_boundary = getattr(
        client, "action_nonces_for_boundary", None)
    if callable(action_nonces_for_boundary) and normalized_boundary_id > 0:
        preserve_action_nonces = set(
            action_nonces_for_boundary(normalized_boundary_id))
    elif normalized_boundary_id <= 0:
        # Without a monotonic action id there is no proof that any unresolved
        # action belongs to the abandoned timeline. Keep all of them and let a
        # later authoritative receipt establish ownership.
        preserve_action_nonces = set(
            getattr(client, "_active_action_nonces", ()) or ())
    else:
        preserve_action_nonces = set()
        try:
            normalized_fallback_id = int(fallback_action_id or 0)
        except (TypeError, ValueError):
            normalized_fallback_id = 0
        if (
            fallback_action_nonce is not None
            and normalized_fallback_id == normalized_boundary_id
        ):
            preserve_action_nonces.add(fallback_action_nonce)

    mark_boundary_floor = getattr(client, "mark_action_boundary_floor", None)
    if callable(mark_boundary_floor) and normalized_boundary_id > 0:
        mark_boundary_floor(preserve_action_nonces, normalized_boundary_id)
    preserve_action_nonce = (
        next(iter(preserve_action_nonces))
        if len(preserve_action_nonces) == 1 else None
    )
    return (
        preserve_action_nonce,
        preserve_action_nonces,
        normalized_boundary_id if normalized_boundary_id > 0 else None,
    )


def _observe_timeline_boundaries(
    ctx: HandlerContext,
    events: list[dict] | None,
    *,
    preserve_action_nonce: str | None = None,
    preserve_action_nonces: set[str] | None = None,
    preserve_action_id: object = None,
    observed_state: dict | None = None,
) -> None:
    """Reset timeline-local ledgers once for each fresh lifecycle marker."""
    latest_boundary = _latest_fresh_timeline_boundary(ctx, events)
    for event in events or []:
        if not isinstance(event, dict):
            continue
        source_id = str(event.get("_source_id") or "legacy")
        source_seq = event.get("_source_seq")
        if type(source_seq) is not int:
            source_seq = event.get("_seq")
        if type(source_seq) is not int:
            continue
        previous = ctx.overlay.timeline_source_sequences.get(source_id, 0)
        is_fresh = source_seq > previous
        if is_fresh:
            ctx.overlay.timeline_source_sequences[source_id] = source_seq
    if latest_boundary is None:
        return
    try:
        event_action_id = int(latest_boundary.get("action_id", 0) or 0)
        owner_action_id = int(preserve_action_id or 0)
    except (TypeError, ValueError):
        event_action_id = 0
        owner_action_id = 0
    owner_matches = (
        event_action_id == owner_action_id
        if event_action_id > 0 else preserve_action_id is None
    )
    boundary_owner_nonce = preserve_action_nonce if owner_matches else None
    boundary_owner_nonces = (
        set(preserve_action_nonces or ()) if owner_matches else set()
    )
    # Production client paths have already observed this lifecycle boundary
    # before filtering and recording the returned rows. Preserve that fresh
    # occurrence ownership while resetting abandoned presentation state.
    rescued = set(ctx.overlay.transcript_rescued_seqs)
    # A command wait can already have fetched the new timeline, advancing the
    # stream cursor past it. Discarding that buffer would lose the story for
    # good. Bridge positions distinguish it from the abandoned timeline.
    # Unread story fetched before a rollback or restart marker is kept as
    # well: the game showed it first, and a wait reading the same rows in one
    # batch prints them ahead of the marker. A load abandons that story; its
    # lines are counted for the usual skip notice, never dropped silently.
    boundary_seq = latest_boundary.get("_seq")
    is_load = (latest_boundary.get("type") == "game_resumed"
               and latest_boundary.get("reason") == "load")
    from .format import ENDING_ROW_TYPE, LIFECYCLE_ROW_TYPES
    held = [event for event in getattr(ctx.client, "_prefetched_events", ())
            if isinstance(event, dict)]
    kept = [
        event for event in held
        if (
            # Endings and lifecycle facts are history, never stale presentation.
            event.get("type") in (ENDING_ROW_TYPE, "game_started")
            or event.get("type") in LIFECYCLE_ROW_TYPES
            or (not is_load and event.get("type") in _VISIBLE_STORY_EVENT_TYPES)
            or (type(boundary_seq) is int
                and type(event.get("_seq")) is int and event["_seq"] >= boundary_seq))
    ]
    note_abandoned = getattr(ctx.client, "_note_abandoned_unread", None)
    if callable(note_abandoned):
        kept_ids = {id(event) for event in kept}
        note_abandoned([event for event in held if id(event) not in kept_ids])
    ActionDeliveryOwnership._retain_held_events(ctx.client, kept)
    # A fresh CLI context may encounter the start marker again after the
    # caller has already seen that very game's controls.
    prior = table_record(ctx.client)
    same_start = bool(latest_boundary.get("type") == "game_started"
                      and observed_state and prior and prior.get("decision") and prior.get("snapshot")
                      and prior["decision"] == observed_state.get("decision")
                      and prior.get("snapshot") == actionable_state_snapshot(observed_state))
    _reset_timeline_context(
        ctx,
        preserve_number_table=same_start,
        clear_client_prefetch=False,
        clear_client_action_delivery=False,
        preserve_client_action_nonce=boundary_owner_nonce,
        preserve_client_action_nonces=boundary_owner_nonces,
    )
    ctx.overlay.transcript_rescued_seqs.update(rescued)


def _shown_button_keys(rendered: dict, screen: dict) -> list:
    """The buttons of *screen* as the reply listed them.

    The reply can have taken a newer sample than *screen*: a button that left
    was not shown, and one whose text or action changed was shown as it is now.
    """
    def place(row):
        return row.get("screen"), row.get("id") or row.get("label")
    rows = [row for row in screen.get("buttons") or () if selectable_row(row)]
    data = rendered.get("_data")
    if not isinstance(data, dict):
        return [shown_control_key(row) for row in rows]
    sampled = {place(row): row for row in rows}
    # The listed rows are exactly what was displayed, so a tooltip they lack
    # was not shown. Only what a button does comes from elsewhere: last from the
    # rows that the reply's own numbers are bound to.
    actions = {place(row): row["action_strs"] for key in ("_interactions", "_decision_interactions")
               for row in data.get(key) or () if isinstance(row, dict) and row.get("action_strs")}
    keys = []
    for listed in data.get("buttons") or ():
        if not (isinstance(listed, dict) and selectable_row(listed)):
            continue
        key = place(listed)
        before = sampled.get(key) or {}
        if key in actions and (before.get("action_strs") or not before):
            does = actions[key]
        else:
            does = before.get("action_strs") or before.get("actions")
        keys.append(shown_control_key(dict(listed, action_strs=does)))
    return keys


def _remember_delivered_actionable_screen(
    ctx: HandlerContext,
    rendered: dict,
    screen: dict | None,
    *,
    record_presentation: bool = True,
) -> None:
    """Cache only a raw screen decision that this response actually exposed."""
    if not isinstance(screen, dict):
        if record_presentation:
            ctx.overlay.ordinary_screen_presentation_receipt = None
        return
    if record_presentation:
        _record_ordinary_screen_presentation(ctx, rendered, screen)
    if (
        not has_actionable_screen_buttons(screen)
        or not _has_actionable_rendered_state(rendered)
    ):
        invalidate = getattr(
            ctx.client, "_invalidate_delivered_screen_hint", None,
        )
        if callable(invalidate):
            invalidate()
        else:
            ctx.client._last_delivered_actionable_screen = None
            ctx.client._last_delivered_actionable_screen_signature = ()
        return
    remember = getattr(ctx.client, "remember_shown_controls", None)
    if callable(remember):
        remember(_shown_button_keys(rendered, screen))
    ctx.client._last_delivered_actionable_screen = dict(screen)
    ctx.client._last_delivered_actionable_screen_signature = screen_signature(
        screen,
    )


def _ordinary_screen_presentation_signature(screen: dict | None) -> tuple | None:
    """Stable contributor identity plus the full visible ordinary-screen body."""
    if not isinstance(screen, dict):
        return None
    rows = tuple(
        str(text).strip()
        for text in (screen.get("texts") or [])
        if str(text).strip()
    )
    return (
        tuple(sorted(str(tag) for tag in (screen.get("screens") or []))),
        tuple(sorted(
            str(tag)
            for tag in (
                list(screen.get("modal_screens") or [])
                # A declared-modal overlay owns the surface even when the
                # game never marked its screen Ren'Py-modal, so opening or
                # closing one must retire the previous presentation receipt.
                + list(screen.get("modal_overlay_screens") or [])
            )
        )),
        "\n".join(rows),
    )


def _rendered_screen_text_blob(rendered: dict) -> str:
    """Normalize a rendered screen_text channel for full-body comparison."""
    value = rendered.get("screen_text")
    if isinstance(value, list):
        return "\n".join(str(row).strip() for row in value if str(row).strip())
    if isinstance(value, str):
        return value.strip()
    return ""


def _record_ordinary_screen_presentation(
    ctx: HandlerContext,
    rendered: dict,
    screen: dict,
) -> None:
    """Receipt a screen body only when this response actually rendered it."""
    signature = _ordinary_screen_presentation_signature(screen)
    previous = ctx.overlay.ordinary_screen_presentation_receipt
    if (
        signature is not None
        and previous is not None
        and signature[:2] != previous[:2]
    ):
        # Crossing to a different screen owner retires the old presentation,
        # even when this response exposed only the new screen's choices.
        ctx.overlay.ordinary_screen_presentation_receipt = None
    if (
        signature is not None
        and signature[2]
        and _rendered_screen_text_blob(rendered) == signature[2]
    ):
        ctx.overlay.ordinary_screen_presentation_receipt = signature


def _story_row_delivered(ctx: HandlerContext, row: dict, generation=None) -> bool:
    """One rule for "already delivered", shared by every guidance path.

    A row is delivered when the stream cursor passed it, or when the
    delivered-action or transcript-rescue ledger records it (a scoped act
    response delivers story without moving the cursor). Held rows were
    fetched but not shown, so they are never delivered. Read only.
    """
    seq = int(row.get("_seq", 0) or 0)
    if seq in (getattr(getattr(ctx, "overlay", None), "transcript_rescued_seqs", ()) or ()):
        # Shown outside the stream (a transcript rescue, a rewind's landing):
        # a held copy of it is dropped when read, never shown again.
        return True
    held = getattr(ctx.client, "_prefetched_events", None) or ()
    if any(isinstance(event, dict) and int(event.get("_seq", 0) or 0) == seq for event in held):
        return False
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is int and 0 < seq <= cursor:
        return True
    was_delivered = getattr(ctx.client, "_action_event_was_delivered", None)
    try:
        return bool(callable(was_delivered) and was_delivered(
            (int(row.get("action_id", 0) or 0), seq), generation))
    except Exception:
        return False


def _decision_prefix_delivered(ctx: HandlerContext, raw: dict, *, story_only: bool = False) -> bool:
    """A live state read cannot jump over story held by the event stream.

    Unread rows the reader sees in story order (row_shown_in_story_order:
    story, notices, stat and inventory changes, screen text, late receipts)
    must come first. story_only leaves out earlier decisions and lifecycle
    rows: the label-act fence (an exact label still resolves on a newer
    menu that nothing visible led to).
    """
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int:
        return True  # Legacy clients without stream coordinates.
    pending = raw.get("pending_request") or {}
    # The stream tail includes toasts and ambient text emitted after a hub
    # screen was presented. Only the publication owning these controls bounds their
    # unread lead-up; unrelated later events cannot withdraw the controls.
    game_state = raw.get("game_state") or {}
    screen = raw.get("screen") or {}
    owner = pending or (game_state if any(game_state.get(key) for key in
        ("interactions", "screen_buttons", "choices")) else screen)
    receipt_seq = raw.get('_presentation_seq')
    upper = receipt_seq or owner.get("_seq") or 0
    if not isinstance(upper, int) or upper <= 0:
        return True
    if type(receipt_seq) is int and cursor < receipt_seq - 1 and raw.get("_prefix_rows_read") is not True:
        # A recovered receipt carries no transcript. Until the stream has
        # accounted for its prefix, it cannot prove that the question was read.
        return False
    unread_gap = getattr(ctx.client, "unread_transcript_gap", None)
    lost = unread_gap(raw)[0] if callable(unread_gap) else None
    if lost and lost[0] < upper:
        # Unread rows before the decision are no longer retained (the
        # transcript window moved, or a capped read left them out). The
        # controls wait until the stream reports the gap; once it has, the
        # cursor is past it and the decision is answerable again.
        return False
    # game_started resets ownership but has no visible row of its own.
    title_page = not pending and screen.get("main_menu") is True

    watches = getattr(ctx.client, "_command_receipt_watches", None)

    def counts(e):
        # Raw state precedes poll's late-result tagging. Inspect the watch
        # without consuming it until the receipt is actually delivered.
        if (e.get("type") == "command_result" and (e.get("late_command_result")
                or (isinstance(watches, dict) and _watched_outcome(e, watches)))):
            return True
        if title_page:
            # The title page's own text and toasts are that page, not story
            # before it (F-6: the first state read "unread_story" at the title).
            # An unread ending or return to the title is still what led here.
            return e.get("type") in ("narration", "dialogue", "auto_skipped") or (not story_only and e.get("type") in (
                "ending", "left_to_title"))
        return row_shown_in_story_order(e) or (not story_only and e.get("type") in (
            "game_resumed", "choice_request", "input_request"))
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    unread = [e for e in raw.get("transcript", ())
              if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor
              and not e.get("restored_snapshot")  # poll() drops these; never delivered
              and not _story_row_delivered(ctx, e, raw.get("reset_generation"))]
    # Position first: rendering a row to judge it costs more than its seq.
    return not any((0 < int(e.get("_seq", 0) or 0) < upper
                    or (int(e.get("_seq", 0) or 0) == upper
                        and e.get("type") == "screen_content"
                        and e.get("passive_overlay_delta")))
                   and counts(e)
                   for e in held + unread if isinstance(e, dict))


def _held_line_unread(ctx: HandlerContext, raw: dict) -> bool:
    """A line holds for a click, nothing but navigation is on screen, and
    unread story waits: "call advance()" would click past a line the reader
    never saw."""
    from .lifecycle import held_for_advance, line_held_for_click
    state = raw.get("game_state") or {}
    rows = [row for key in ("interactions", "screen_buttons", "choices")
            for row in state.get(key) or () if isinstance(row, dict)]
    navigation = [row for row in rows if row.get("type") == "nav" or row.get("category") == "navigation"]
    # screen_buttons repeats an interaction by id, without its category.
    ids = {row.get("id") for row in navigation} - {None, ""}
    return bool(
        not raw.get("pending_request")
        and all(row in navigation or row.get("id") in ids for row in rows)
        and (held_for_advance(raw) or line_held_for_click(raw))
        and _unread_story_ahead(ctx, raw))


def _withhold_unread_decision(ctx: HandlerContext, raw: dict, data: dict) -> None:
    """Observations must not expose controls ahead of their undelivered story."""
    if _decision_prefix_delivered(ctx, raw) and not _held_line_unread(ctx, raw):
        return
    for key in _WITHHELD_DECISION_FIELDS:
        data.pop(key, None)
    clear_presentation(data)
    data.update(unread_story=True, status="unread_story", _effective_status="unread_story")


def _auto_taken_labels(ctx: HandlerContext, data: dict) -> set:
    """This response's auto-taken labels, added to the session's record."""
    existing = getattr(ctx, "_auto_taken_labels", None)
    updated = collect_data_auto_taken_labels(existing if isinstance(existing, set) else None, data,)
    if isinstance(existing, set):
        existing.update(updated)
        return existing
    return updated


_CLOSING_LINE_TYPES = frozenset({
    "narration", "dialogue", "notification", "auto_skipped", "screen_text", "ending",
})


def _closing_lines_unread(ctx: HandlerContext, raw: object) -> bool:
    """Story or an ending the event stream has not delivered to this client."""
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int or not isinstance(raw, dict):
        return False
    # Story before a same-stream load's boundary is abandoned, not unread.
    floor = getattr(ctx.client, "_abandoned_story_floor", None)
    floor = floor if type(floor) is int else 0
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    return any(
        isinstance(e, dict) and e.get("type") in _CLOSING_LINE_TYPES
        and not e.get("restored_snapshot")
        and (int(e.get("_seq", 0) or 0) >= floor or e.get("type") == "ending")
        and not _story_row_delivered(ctx, e, raw.get("reset_generation"))
        for e in held + list(raw.get("transcript") or ())
    )


def _closure_note(ctx: HandlerContext, *, unread: bool | None = None) -> str:
    if unread is False:
        return _session_ended_text(getattr(ctx.client, "_stream_process", None))
    if getattr(ctx.client, "_stream_process", None) in ("exiting", "gone"):
        subject = "The game is closing"
    else:
        # A reservation can end while the game is still running.
        subject = "This session's stream is closing"
    if unread is None:
        return subject + ". Call {} to check for any remaining output.".format(tool_ref("wait"))
    return subject + "; its final lines are not read yet. Call {} again to receive them.".format(tool_ref("wait"))


def _main_menu_page_texts(ctx: HandlerContext, screen: object, deadline: object,
                          game_state: object = None) -> list[str] | None:
    """The full observed text of a main-menu-context page (rule D2)."""
    if not isinstance(screen, dict) or screen.get("main_menu") is not True:
        return None
    timeout = 1.0
    if isinstance(deadline, (int, float)):
        timeout = max(0.0, min(1.0, deadline - time.monotonic()))
    if timeout <= 0:
        return None
    try:
        code, payload = ctx.client._get("/screen", timeout=timeout)
    except Exception:
        return None
    if code != 200 or not isinstance(payload, dict):
        return None
    texts = payload.get("snapshot_texts")
    current = payload.get("screen")
    if (not isinstance(texts, list) or not all(isinstance(text, str) for text in texts)
            or not isinstance(current, dict) or current.get("main_menu") is not True):
        return None
    if not _same_observation(screen, current):
        return None
    texts_seq = payload.get("snapshot_texts_seq")
    state_seq = game_state.get("_seq") if isinstance(game_state, dict) else None
    if type(texts_seq) is int and type(state_seq) is int and texts_seq != state_seq:
        return None
    return [text for text in texts if text.strip()] or None


def _private_state_read(ctx: HandlerContext, fmt: str):
    """A state read that delivers nothing to the reader.

    Like act's preflight it publishes no numbered table, and it records no
    screen body or screen as delivered (``_private_read``). Timeline
    boundaries it observes (a load, a rollback, a new instance) still take
    effect: they describe the game, not what the reader was shown.
    """
    # The client's own read caches (last request, choices, actionable
    # snapshot and presentation) are what was rendered to the reader; a
    # private read leaves them, while it still observes the game instance.
    try:
        with private_read(ctx.client):
            return handle_state(ctx, {"brief": False, "_suppress_details": True, "format": fmt,
                                      "_private_read": True})
    except Exception:
        return None


def handle_sections(ctx: HandlerContext, params: dict) -> dict:
    """sections(show=, open=, close=): a read of the current screen's sections.

    show lists a section's current rows with their screen numbers, which the
    next numeric act may use; open also makes later replies show it in
    full, close makes them fold it. Nothing is clicked. Names resolve against
    the screen a private state read shows now (sections.show_sections); only
    the rows the reply shows count as delivered.
    """
    from .format import presented_controls
    from .sections import section_arguments, show_sections
    requested, invalid = section_arguments(params)
    if invalid is not None:
        return refusal("invalid_arguments", invalid)
    if not requested:
        return refusal("invalid_arguments", "Name a section to show, open or close.")
    fmt = params.get("format", ctx.output_format)
    # Quiet replies omit NAVIGATION and INFO; a section asked for by name is
    # still on the screen, so the private read sees every section.
    fresh = _private_state_read(ctx, "text" if fmt == "quiet" else fmt)
    data = fresh.get("_data") if isinstance(fresh, dict) else None
    if not isinstance(data, dict) or fresh.get("error") or data.get("_state_unavailable"):
        return refusal("state_unavailable", "The screen could not be read; nothing was shown or changed.")
    if data.get("unread_story"):
        return refusal("unread_story",
                       "Unread story comes before this screen; nothing was shown or changed. "
                       "Call {} to read it first.".format(tool_ref("wait")))
    result = show_sections(ctx.client, fresh, requested, fmt)
    shown = result.pop("_sections_shown", None)
    unshown = result.pop("_sections_unshown", None) or []
    if shown:
        table = sections_table(ctx, fresh, shown, unshown)
        result["_sections_table"] = table
        numbers = {number for values in shown.values() for number in values}
        if table is None:
            # The rows keep their numbers as text shows them, but no table
            # grants them: say what does. The next screen reply lists these
            # sections in full once, so that read grants them.
            from .sections import _section_game, section_view
            section_view(ctx.client)["reveal"].setdefault(_section_game(ctx.client), {}).update(
                {cat: True for cat in shown})
            if numbers:
                result["binding_guidance"] = UNBOUND_NUMBERS_GUIDANCE.format(tool_ref("state", verb="Read"))
        else:
            result["controls"] = [row for row in presented_controls(data, fresh)
                                  if row.get("section") == "buttons" and row.get("number") in numbers]
    return result


def _unread_story_ahead(ctx: HandlerContext, raw: dict) -> bool:
    """Story the reader has not been delivered is waiting: any unread row
    shown in story order, or a decision whose lead-up was not delivered,
    or unread rows this read no longer holds (a capped read or a trimmed
    transcript): the stream reports them first, menu or not."""
    if not _decision_prefix_delivered(ctx, raw):
        return True
    cursor = getattr(ctx.client, "cursor", None)
    if type(cursor) is not int:
        return False
    unread_gap = getattr(ctx.client, "unread_transcript_gap", None)
    if callable(unread_gap) and unread_gap(raw)[0]:
        return True
    held = list(getattr(ctx.client, "_prefetched_events", ()) or ())
    unread = [e for e in raw.get("transcript", ())
              if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor
              and not e.get("restored_snapshot")
              and not _story_row_delivered(ctx, e, raw.get("reset_generation"))]
    return any(isinstance(e, dict) and row_shown_in_story_order(e) for e in held + unread)


def handle_info(ctx: HandlerContext, params: dict) -> dict:
    """info(node=None): the game's read-only information, as blocks.

    One state read that delivers and records nothing: the client's read
    caches stay as they were (as for the sections tool's private read), no
    numbered table is published, no fold preference changes. While story
    the reader has not been delivered waits, it refuses: the stats would
    run ahead of the story that changes them.
    """
    from .format import run_info
    from .info import build_info_tree, info_arguments, render_info
    node, invalid = info_arguments(params)
    if invalid is not None:
        return refusal("invalid_arguments", invalid)
    fmt = params.get("format", ctx.output_format)
    with private_read(ctx.client):
        raw, refused = _read_raw_state(ctx, 3.0)
    if refused is not None:
        return refused
    if not isinstance(raw, dict) or not raw:
        return refusal("state_unavailable", "The game could not be read; nothing was shown.")
    if raw.get("reservation_ended") or raw.get("status") == "ended":
        return refusal("info_unavailable", "The game has ended; there is no game information to show.")
    run = run_info(raw)
    if run is None:
        if raw.get("status") == "starting":
            return refusal("info_unavailable", "Game information becomes available once play begins.")
        return refusal("info_unavailable",
                       "There is no game information at the title screen; start or load a game first.")
    if _unread_story_ahead(ctx, raw):
        return refusal("unread_story", "Unread story comes first; {} to read it.".format(
            tool_ref("wait", verb="call")))
    return render_info(build_info_tree(run), node, "json" if fmt in ("json", "debug") else "text")


def _bridge_unavailable_reply(**fields):
    """The one refusal for a bridge that did not answer (R1-1).

    Every tool returns it, whatever it was about to read or send; the public
    boundary (``handle_tool``) words its recovery for the session's tools.
    """
    from .action_outcome import bridge_outage_refusal
    return bridge_outage_refusal(**fields)


def _unclaimed_reservation_result(client):
    error = unclaimed_reservation_error(client)
    return dict(error, ok=False, text=error["error"],
                _data={"status": "starting", "error": error["error"]})


def _read_raw_state(ctx: HandlerContext, timeout: float):
    """One /state read: ``(raw, None)``, or ``(None, reply)`` with the reply
    every reader of the state gives when the read was refused (reservation
    pending, ended or not authorized, bridge unreachable, a read error).
    A falsy ``raw`` with no reply means nobody answered."""
    raw = _call_with_timeout(ctx.client.state, timeout)
    refused = getattr(ctx.client, "last_http_status", None)
    if (not raw and refused == 409
            and getattr(ctx.client, "last_http_error", None) == "reservation_not_claimed"):
        return None, dict(_unclaimed_reservation_result(ctx.client), _state_unavailable=True)
    if not raw and refused in (401, 403, 410):
        ended = refused == 410
        message = ("This game" + ENDED_GAME_MESSAGE if ended else
                   "This session is not authorized for the reservation. Provision the correct session.")
        return None, {"ok": False, "error": message, "text": message,
                      "reason": "reservation_ended" if ended else "access_denied", "http_status": refused,
                      "_state_unavailable": True, "_data": {"status": "unavailable", "error": message}}
    read_error = getattr(ctx.client, "state_error", None)
    if not raw and isinstance(read_error, dict):
        if read_error.get("http_status") == 0:
            return None, _bridge_unavailable_reply(
                _state_unavailable=True, _data={"status": "unavailable", "_state_unavailable": True},
                detail=read_error.get("error"))
        return None, dict(read_error, text=read_error.get("message") or read_error["error"],
                          _state_unavailable=True, _data={"status": "unavailable",
                              "error": read_error["error"], "_state_unavailable": True})
    return raw, None


def handle_state(ctx: HandlerContext, params: dict) -> dict:
    """Check the current game state."""
    brief = params.get("brief", True)
    deadline = params.get("_result_deadline")
    state_timeout = 3.0
    if isinstance(deadline, (int, float)):
        state_timeout = max(0.0, min(3.0, deadline - time.monotonic()))
    raw, refused_reply = _read_raw_state(ctx, state_timeout)
    if refused_reply is not None:
        return refused_reply
    # A falsy read means nobody answered (bridge down, or no game bound).
    # Remember that: an empty state and "no state" render the same, but
    # an act must not blame "narration in progress" for a dead bridge.
    state_unavailable = not raw
    transcript = raw.get("transcript") if isinstance(raw, dict) else None
    (
        preserve_action_nonce,
        preserve_action_nonces,
        preserve_action_id,
    ) = _timeline_boundary_action_owners(ctx, transcript)
    _observe_timeline_boundaries(
        ctx,
        transcript,
        observed_state=raw,
        preserve_action_nonce=preserve_action_nonce,
        preserve_action_nonces=preserve_action_nonces,
        preserve_action_id=preserve_action_id,
    )

    # The state read carries its screen together with the decision binding;
    # controls are rendered and bound from that one snapshot. A later screen
    # read only adds title-page text, and only when the page still matches.
    screen = raw.get("screen") if isinstance(raw, dict) else None

    # Use the same canonical decision builder as wait(). A state render can be
    # promoted into an act result; if it exposes a numbered successor menu it
    # must carry that menu's exact actionable fingerprint, not merely labels.
    data = _build_decision_state_data(raw)
    if data.get("_text_follows") and transcript:
        # A question can arrive after the marked frame without a redraw.
        # Observe the same snapshot as wait, without consuming its story.
        hold = getattr(ctx.client, "text_follows_hold", None)
        if callable(hold):
            hold(raw.get("game_state"), transcript)
    page_texts = _main_menu_page_texts(
        ctx, screen, deadline, raw.get("game_state") if isinstance(raw, dict) else None)
    if page_texts:
        # Main-menu pages have no story stream: show the whole page, not
        # only the lines that changed since the last scrape.
        data["_screen_texts"] = page_texts
        data.pop("_screen_text_owners", None)
    if state_unavailable:
        data["_state_unavailable"] = True

    if ctx.hooks.after_state:
        data = ctx.hooks.after_state(data)

    if not params.get("_bound_act_preflight"):
        # State is an observation, not an event drain. Preserve unread story
        # for wait() and withhold the later decision until its question has
        # actually reached the caller, just as the wait composition does.
        _withhold_unread_decision(ctx, raw, data)
    elif not _decision_prefix_delivered(ctx, raw):
        # A bound act keeps the controls, but a control that moved while
        # unread story arrived is never followed (sameness 'seen').
        data["_prefix_unread"] = True

    fmt = params.get("format", ctx.output_format)
    out = format_state_text(
        data,
        verbose=not brief,
        fmt=fmt,
        include_details=not params.get("_suppress_details", False),
        anomalies=ctx.anomaly_visibility,
    )
    out["_data"] = data
    if _rendered_text_follows(ctx.client, out) and not data.get("unread_story"):
        note_wait_again(out, "This screen's text is still arriving. Call {} to read it.".format(tool_ref("wait")))
    elif data.get("_ended_choice_request_id") and not data.get("unread_story"):
        note_wait_again(out, "The previous menu has ended. Call {} for the game's next screen.".format(tool_ref("wait")))
    if out.get("stream_closed"):
        # A capped snapshot cannot rule out story between the reader and
        # its first retained row. A cursor-based wait can still fetch it.
        cursor = getattr(ctx.client, "cursor", None)
        floor = raw.get("transcript_floor") if isinstance(raw, dict) else None
        if _closing_lines_unread(ctx, raw):
            out["closure_note"] = _closure_note(ctx, unread=True)
        elif (type(floor) is int and raw.get("transcript_truncated")
              and type(cursor) is int and cursor + 1 < floor):
            out["closure_note"] = _closure_note(ctx)
        else:
            out["text"] = _session_ended_text(data.get("process"))
    if not params.get("_private_read"):
        _remember_delivered_actionable_screen(ctx, out, screen)
        publish(ctx, out, kind="read")
    if (data.get("_restoration") or {}).get("restore_id") and not data["_restoration"].get("ready"):
        # Only while the restored frame is pending; a ready one is the screen.
        out["restoration"] = data["_restoration"]
        out["warning"] = "Load applied; waiting for the restored frame before exposing controls."
    _surface_transport_suspension(out, raw.get("transport") if isinstance(raw, dict) else None)
    return out


_TRANSCRIPT_RETENTION_LIMIT = 2000


HISTORY_TRIMMED_NOTE = ("[vnflight: earlier events were trimmed from retained history; "
                        "this is the oldest retained part of the run.]")


def history_trimmed(client: Any) -> bool:
    """Whether retained history starts mid-run: its first row is not the start."""
    floor, cause = getattr(client, "transcript_floor", (None, None)) or (None, None)
    return cause == "trim" and type(floor) is int and floor > 1


def _recent_transcript_entries(
    ctx: HandlerContext,
    last: int,
) -> tuple[list[dict] | None, list[tuple[int, str, str]], bool]:
    """Widen until ``last`` rendered events or retained-history start."""
    return recent_transcript_window(ctx.client, last)


def recent_transcript_window(
    client: Any,
    last: int,
    **render: bool,
) -> tuple[list[dict] | None, list[tuple[int, str, str]], bool]:
    """The recent-history read shared by MCP transcript and CLI history.

    Widens until ``last`` rendered events or retained-history start. A
    window holding a late-delivered row reads all retained rows, since that
    row's story position can lie before the window.
    """
    fetch = min(max(last * 10, 200), _TRANSCRIPT_RETENTION_LIMIT)
    while True:
        events = client.transcript(last=fetch)
        if events is None:
            return None, [], False
        entries = _rendered_transcript_entries(events, **render)
        reached_start = (
            len(events) < fetch
            or fetch >= _TRANSCRIPT_RETENTION_LIMIT
        )
        if not reached_start and any(isinstance(event, dict) and event.get("late_delivery")
                                     for event in events):
            # A late row's story position can lie before this window. Order
            # all retained rows, as cursor pages do, so no page repeats it.
            events = client.transcript(last=0)
            if events is None:
                return None, [], False
            return events, _rendered_transcript_entries(events, **render), True
        if (
            len(entries) >= last
            or reached_start
            or fetch >= _TRANSCRIPT_RETENTION_LIMIT
        ):
            return events, entries, reached_start
        fetch = min(fetch * 2, _TRANSCRIPT_RETENTION_LIMIT)


def _transcript_read_error(ctx):
    return dict(getattr(ctx.client, "transcript_error", None) or {
        "error": "transcript_unavailable", "message": "Transcript read failed; retry with the same cursor."})


def handle_transcript(ctx: HandlerContext, params: dict) -> dict:
    """Review rendered history, optionally paging around an opaque cursor."""
    raw_last = params.get("last")
    try:
        last = 20 if raw_last is None else int(raw_last)
    except (TypeError, ValueError):
        last = 0
    if last <= 0 or isinstance(raw_last, bool):
        # As the CLI refuses --last 0: never a silent 20 rows.
        return refusal("invalid_arguments", "last must be a positive integer.")
    before = str(params.get("before") or "").strip() or None
    after = str(params.get("after") or "").strip() or None
    if before and after:
        return refusal("invalid_arguments", "Use either before or after, not both.")

    if before or after:
        # The bridge retains at most 2,000 events, so a cursor lookup is
        # bounded even though last=0 requests the whole retained transcript.
        events = ctx.client.transcript(last=0)
        if events is None:
            return _transcript_read_error(ctx)
        raw_cursors = [_transcript_event_cursor(event) for event in events]
        cursor = before or after
        try:
            pivot = raw_cursors.index(cursor)
        except ValueError:
            return refusal("transcript_cursor_expired",
                           "Transcript cursor is no longer in retained history. "
                           "Request the recent transcript again to obtain a fresh cursor.")
        entries = _rendered_transcript_entries(events)
        if before:
            candidates = [entry for entry in entries if entry[0] < pivot]
            selected = candidates[-last:]
        else:
            candidates = [entry for entry in entries if entry[0] > pivot]
            selected = candidates[:last]
        reached_start = True
    else:
        events, entries, reached_start = _recent_transcript_entries(ctx, last)
        if events is None:
            return _transcript_read_error(ctx)
        selected = entries[-last:]

    if not selected:
        cursor = before or after
        return dict(text=('(no earlier transcript entries)' if before else
                          '(no later transcript entries)' if after else '(empty transcript)'),
                    first_cursor=cursor, last_cursor=cursor,
                    has_more_before=bool(cursor and any(entry[0] < pivot for entry in entries)),
                    has_more_after=bool(cursor and any(entry[0] > pivot for entry in entries)))

    first_index, first_cursor, _first_text = selected[0]
    last_index, last_cursor, _last_text = selected[-1]
    has_more_before = bool(any(entry[0] < first_index for entry in entries) or not reached_start)
    lines = [entry[2] for entry in selected]
    result = {"first_cursor": first_cursor, "last_cursor": last_cursor,
              "has_more_before": has_more_before,
              "has_more_after": any(entry[0] > last_index for entry in entries)}
    if not has_more_before and history_trimmed(ctx.client):
        lines.insert(0, HISTORY_TRIMMED_NOTE)
        result["history_trimmed"] = True
    result["text"] = "\n".join(lines)
    return result


# A receipt's prefix read stops past this many bytes; its controls then stay
# withheld as for a failed read (the rows are left to wait()).
_RECEIPT_PREFIX_READ_BYTES = 1024 * 1024


def _read_receipt_prefix_rows(ctx: HandlerContext, raw: dict) -> None:
    """Read the retained rows a back receipt overtook.

    The receipt can arrive ahead of the event stream. Rows the stream has not
    delivered yet may all be invisible (screen, state and receipt events),
    which is not unread story. Only a read that covers every retained row
    after the cursor can show that; a failed, trimmed or oversized read leaves
    the gap unproven, and the controls stay withheld until wait() delivers it.
    """
    cursor = getattr(ctx.client, "cursor", None)
    upper = raw.get("_presentation_seq")
    read = getattr(ctx.client, "transcript", None)
    if type(cursor) is not int or type(upper) is not int or cursor >= upper - 1 or not callable(read):
        return
    fetch = min(max(64, 2 * (upper - cursor)), _TRANSCRIPT_RETENTION_LIMIT)
    while True:
        try:
            events = read(last=fetch)
        except Exception:
            return
        if not isinstance(events, list):
            return
        if len(json.dumps(events, default=str)) > _RECEIPT_PREFIX_READ_BYTES:
            return  # Too large to prove here: wait() delivers the prefix.
        seqs = [int(e.get("_seq", 0) or 0) for e in events if isinstance(e, dict)]
        if seqs and min(seqs) <= cursor + 1:
            break  # A contiguous tail reaching the cursor holds every later row.
        if len(events) < fetch or fetch >= _TRANSCRIPT_RETENTION_LIMIT:
            floor = (getattr(ctx.client, "transcript_floor", None) or (None,))[0]
            if type(floor) is not int or floor > cursor + 1:
                return  # Rows after the cursor were trimmed: unproven.
            break
        fetch = min(fetch * 2, _TRANSCRIPT_RETENTION_LIMIT)
    raw["transcript"] = [e for e in events if isinstance(e, dict) and int(e.get("_seq", 0) or 0) > cursor]
    raw["_prefix_rows_read"] = True


def _name_input_hook_rows(ctx: HandlerContext, data: dict) -> None:
    kept = getattr(ctx, "_input_hook_texts", None) or {}
    for row in data.get("command_results") or ():
        if (isinstance(row, dict) and row.get("command") == "after_input_text"
                and row.get("nonce") in kept):
            row["_input_text"] = kept[row["nonce"]]


def _transport_timeout_before_submission() -> dict:
    from .action_outcome import transport_timeout_before_submission
    return transport_timeout_before_submission()


def _command_nonce_argument_error(params: dict) -> dict | None:
    if 'command_nonce' in params and (not isinstance(params['command_nonce'], str)
                                      or not params['command_nonce'].strip()):
        return refusal('invalid_command_nonce',
                       'command_nonce must be a nonempty string when supplied; omit it for a new command.',
                       accepted=False, submission_attempted=False)
    return None


def _run_transport_bounded_command(
    ctx: HandlerContext, command_name: str, params: dict, **args: Any,
) -> dict:
    invalid = _command_nonce_argument_error(params)
    if invalid is not None:
        return invalid
    deadline = params.get("_transport_deadline")
    command_nonce = params.get("command_nonce")
    if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
        result = _transport_timeout_before_submission()
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    command = ctx.client.command
    try:
        supports_deadline = any(
            parameter.name == "_deadline"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in inspect.signature(command).parameters.values()
        )
    except (TypeError, ValueError):
        supports_deadline = True
    command_args = dict(args)
    if command_nonce:
        command_args["_nonce"] = command_nonce
    if supports_deadline and isinstance(deadline, (int, float)):
        return command(
            command_name,
            _deadline=deadline,
            **command_args,
        )
    if isinstance(deadline, (int, float)):
        result = {
            **_transport_timeout_before_submission(),
            "error": "Did not mutate the game - bounded command unsupported.",
        }
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    return command(command_name, **command_args)


def _release_rewind_hold(ctx: HandlerContext, deadline: float | None = None, *,
                         hold: int | None = None) -> bool:
    """A caller's wait, or an act that ran, after a rewind resumes the game's pacing.

    The landing holds auto-advance, auto-forward and single-choice auto-skip
    so a rewind reads, and repeats, from where it landed. The rewind's own
    landing read keeps the hold; the agent's next wait or applied act lets
    them run again if they were on. Only the hold this call saw is released
    (a newer rewind's stays), and only before ``deadline``. ``hold`` names
    the one serial the caller may release (an act's: the hold it was
    admitted on); another hold is left alone. True once it was released.
    """
    def held_serial(until: float):
        # The bridge's cached state, not a game round trip: a CLI call is a
        # new process without the last poll's view. A private read: it
        # delivers nothing to the caller.
        remaining = until - time.monotonic()
        if remaining <= 0 or cancellation_requested():
            return None
        with private_read(ctx.client):
            raw = _call_with_timeout(ctx.client.state, remaining)
        status = ((raw.get("game_state") or {}).get("playback_status")
                  if isinstance(raw, dict) else None)
        if not isinstance(status, dict) or status.get("pause_reason") != "held_for_advance":
            return None
        return status.get("rewind_hold")

    if deadline is None:
        deadline = time.monotonic() + 2.0
    try:
        serial = held_serial(deadline)
        if serial is None or (hold is not None and serial != hold):
            return False  # Not held, a hold without a name, or another rewind's hold.
        released = _run_transport_bounded_command(
            ctx, "release_rewind_hold", {"_transport_deadline": deadline}, hold=serial)
        if not (isinstance(released, dict) and released.get("released")):
            return False  # Still held: advance() continues, and the reply says so.
        # The wait must not return on the held sample published before the
        # release: give the next published state a moment to show it.
        until = min(deadline, time.monotonic() + 1.5)
        while held_serial(until) == serial:
            time.sleep(min(0.05, max(0.0, until - time.monotonic())))
        return True
    except Exception:
        return False
