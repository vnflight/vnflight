"""Zero-callback BridgeSlot event-ingest, overlay-delta, restoration & state-projection kernel.

Every helper here is a deterministic in-memory operation over ``GameState`` fields
and explicit clocks with zero callbacks, zero locks, and zero disk/network I/O
(with ``truncate_state_transcript_response`` bounding a freshly assembled ``/state``
response dict in place off the state lock). ``GameState`` and ``BridgeHandler``
acquire the slot lock / read clocks and delegate in-memory transitions here.
"""

from __future__ import annotations
from typing import AbstractSet, Any, Sequence

from collections.abc import Mapping
import copy
import json
import secrets

from .action_outcome import DELIVERY_NOT_SENT
from .action_surface import request_decision_id
from .admission_outcome import SlotLifecycle
from .decision import decision_target_key
from .diagnostics import diagnostic
from .input_contract import INPUT_PROMPT_CHANGED, input_prompt_identity, public_input_record
from .slot_admission import decision_timeline
from .overlay import align_row_provenance, passive_rows_delta
from .reservations import ReservationError
from .shim_schema import TRANSPORT_HEALTH, drag_result_error, shim_payload_error
from .slot_transactions import drag_receipt_matches, touch_transaction


BACK_DECISION_IDENTITY = (
    "instance_id", "reset_generation", "epoch", "request_id", "surface", "interaction_owner",
    "timeline_serial", "shim_instance", "target_occurrences",
)

# Rows a result tells as story or a change; only these can be late.
LATE_ROW_TYPES = frozenset({
    "dialogue", "narration", "notification", "screen_text", "auto_skipped", "user_choice",
    "inventory_update", "stats_update",
})

# game_state keys that carry playthrough VALUES (as opposed to the UI
# surface: interactions / choices / screen_buttons, which must stay live
# so the main menu is still navigable after an ending).
PROGRESS_KEYS = ("stats", "inventory", "_stats_ts")
MAX_CARRIED_STORY_ROWS = 50


# ---------------------------------------------------------------------------
# 1. Sample comparison, menu retirement & gameplay-evidence predicates
# ---------------------------------------------------------------------------


def older_sample(sample: Mapping[str, Any] | None, current: Mapping[str, Any] | None) -> bool:
    """Return True when ``sample`` comes from an earlier position on ``current``'s source."""
    if not sample or not current:
        return False
    source = sample.get("_source_id")
    seq = sample.get("_source_seq")
    return bool(
        source
        and type(seq) is int
        and current.get("_source_id") == source
        and type(current.get("_source_seq")) is int
        and current["_source_seq"] > seq
    )


def early_timer_key(publication: Mapping[str, Any] | None) -> tuple[Any, Any, Any] | None:
    """Identify a unique ``_timed_choice`` control before a request acquires an ID."""
    if not publication:
        return None
    owner = publication.get("interaction_owner")
    timeline = publication.get("timeline_serial")
    if not owner or timeline is None:
        return None
    timers = [
        row
        for row in publication.get("interactions") or ()
        if row.get("screen") == "_timed_choice"
    ]
    if len(timers) == 1:
        return owner, timeline, decision_target_key(timers[0])
    return None


def without_menu_controls(frame: Mapping[str, Any], rid: str) -> dict[str, Any]:
    """Return a copy of ``frame`` with spent choice and ``_timed_choice`` controls removed."""
    updated = dict(
        frame,
        choices=[],
        full_items=[],
        choice_request_id=None,
        ended_choice_request_id=rid,
        interactions=[
            row
            for row in frame.get("interactions") or ()
            if row.get("source") != "choice" and row.get("screen") != "_timed_choice"
        ],
    )
    updated.pop("timed_choice", None)
    if "screen_buttons" in updated:
        updated["screen_buttons"] = [
            row
            for row in updated["screen_buttons"] or ()
            if row.get("screen") != "_timed_choice"
        ]
    return updated


def at_menu_screen(current_context: Mapping[str, Any] | None, current_screen: Mapping[str, Any] | None) -> bool:
    """Whether the freshest context or ``screen_content`` scrape showed the main menu.

    The shim pushes ``screen_content`` immediately before ``game_state`` in the
    same scrape, so its explicit ``main_menu`` bit (sampled from ``store.main_menu``
    rather than a screen tag) closes the ordering window before the rate-limited
    context event arrives.
    """
    if (current_context or {}).get("context") == "main_menu":
        return True
    # Screen tags are not lifecycle provenance. Ren'Py uses ``menu`` for
    # both a custom title menu and the in-game game-menu wrapper, and some
    # games leave ``main_menu`` mounted during play. The shim samples
    # store.main_menu in the same scrape, before the rate-limited context
    # event, so only that explicit bit can close the ordering window.
    return (current_screen or {}).get("main_menu") is True


def infer_endings_allowed(infer_endings: bool | None, event: Mapping[str, Any]) -> bool:
    """Operator policy outranks the adapter's runtime declaration; default is True."""
    if infer_endings is not None:
        return infer_endings
    return event.get("adapter_declared") is not True


def story_is_gameplay_evidence(event: Mapping[str, Any], current_context: Mapping[str, Any] | None) -> bool:
    """Return True when ``event`` is a live gameplay say/NVL line."""
    if event.get("type") not in ("narration", "dialogue", "say", "nvl"):
        return False
    if (
        event.get("startup") is True
        or event.get("replay") is True
        or event.get("late_delivery")
        or event.get("restored_snapshot")
        or event.get("source") in ("adapter", "vnflight")
    ):
        return False
    if "main_menu_context" in event:
        return event.get("main_menu_context") is not True
    context = current_context or {}
    return not (context.get("context") == "main_menu" and context.get("title_context") == "nested")


def request_is_gameplay_evidence(request: Mapping[str, Any]) -> bool:
    """Return True when ``request`` is a live gameplay interaction prompt."""
    return (
        request.get("startup") is not True
        and request.get("replay") is not True
        and request.get("main_menu_context") is not True
    )


def choice_resolution_for_logical_id(logical_id: Any, requests_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    """Look up a recorded resolution for ``logical_id`` or any of its choice aliases."""
    if not isinstance(logical_id, str) or not logical_id:
        return None
    root = requests_by_id.get(logical_id)
    if root is not None:
        return root.get("resolution")
    # An ending may be the only publication of its wire id. Its
    # retained logical identity closes the missing original as well.
    for entry in requests_by_id.values():
        request = entry.get("request") or {}
        if (
            request.get("logical_request_id") == logical_id
            and request.get("type") == "choice_request"
            and entry.get("resolution")
        ):
            return entry["resolution"]
    return None


def is_predecessor_frame(frame: Mapping[str, Any], *, pending_request: Mapping[str, Any] | None, current_game_state: Mapping[str, Any] | None, requests_by_id: Mapping[str, Mapping[str, Any]]) -> bool:
    """Return True when ``frame`` is a delayed scrape superseded by a newer decision/frame.

    A later frame from the same publisher supersedes even an untagged scrape or
    a redraw of the same menu. A request alone can overtake its own first frame,
    so compare against ``pending_request``'s source position only when ``frame``
    names a different menu.
    """
    current = current_game_state or {}
    rid = frame.get("choice_request_id")
    different_menu = bool(pending_request and rid and rid != pending_request.get("id"))
    if (
        different_menu
        and current.get("choice_request_id") == (pending_request or {}).get("id")
        and choice_resolution_for_logical_id(rid, requests_by_id)
    ):
        return True
    # A later frame from this publisher supersedes even an untagged
    # scrape or a redraw of the same menu. A request alone can overtake
    # its own first frame, so use its position only for a different menu.
    comparisons = (pending_request, current) if different_menu else (current,)
    return any(older_sample(frame, newer) for newer in comparisons)


# ---------------------------------------------------------------------------
# 2. Passive overlay ledger & screen-content preparation
# ---------------------------------------------------------------------------


def _prune_contributors_in_place(rows_by_screen: dict[str, tuple[str, ...]], generations: dict[str, str], row_seqs_by_screen: dict[str, tuple[int, ...]], retained: AbstractSet[str], active: AbstractSet[str] | None=None) -> None:
    active_set = active or set()
    tracked = set(rows_by_screen) | set(generations) | set(row_seqs_by_screen)
    for tag in tracked:
        if tag in active_set or tag in retained:
            continue
        rows_by_screen.pop(tag, None)
        generations.pop(tag, None)
        row_seqs_by_screen.pop(tag, None)


def _compute_aligned_row_seqs(contributors: tuple[str, ...], by_screen: Mapping[str, tuple[str, ...]], row_seqs_by_screen: Mapping[str, tuple[int, ...]]) -> tuple[dict[str, list[int]], list[int]]:
    aligned = {
        tag: list(row_seqs_by_screen.get(tag, ())[: len(by_screen.get(tag, ()))])
        for tag in contributors
    }
    flat = [seq for tag in contributors for seq in aligned.get(tag, ())]
    return aligned, flat


def reset_passive_overlay_state(slot: Any) -> None:
    """Reset all passive-overlay baseline and resume fields on ``slot``."""
    slot._passive_overlay_signature = None
    slot._passive_overlay_rows = ()
    slot._passive_overlay_rows_by_screen = {}
    slot._passive_overlay_generations = {}
    slot._passive_overlay_row_seqs = ()
    slot._passive_overlay_row_seqs_by_screen = {}
    slot._passive_overlay_resume_pending = False
    slot._passive_overlay_resume_first_snapshot = False
    slot._passive_overlay_resume_rows = ()
    slot._passive_overlay_resume_rows_by_screen = {}
    slot._passive_overlay_resume_generations = {}
    slot._passive_overlay_resume_row_seqs = ()
    slot._passive_overlay_resume_row_seqs_by_screen = {}


def retain_passive_overlay_resume(slot: Any, retained: AbstractSet[str], *, preserve_first_snapshot: bool=False) -> bool:
    """Keep only hidden contributors explicitly retained by the shim."""
    remaining = {tag for tag in slot._passive_overlay_resume_rows_by_screen if tag in retained}
    if not remaining:
        slot._passive_overlay_resume_pending = False
        slot._passive_overlay_resume_first_snapshot = False
        slot._passive_overlay_resume_rows = ()
        slot._passive_overlay_resume_rows_by_screen = {}
        slot._passive_overlay_resume_generations = {}
        slot._passive_overlay_resume_row_seqs = ()
        slot._passive_overlay_resume_row_seqs_by_screen = {}
        return False
    slot._passive_overlay_resume_pending = True
    slot._passive_overlay_resume_first_snapshot = bool(
        preserve_first_snapshot and slot._passive_overlay_resume_first_snapshot
    )
    slot._passive_overlay_resume_rows = ()
    slot._passive_overlay_resume_rows_by_screen = {
        tag: slot._passive_overlay_resume_rows_by_screen[tag] for tag in remaining
    }
    slot._passive_overlay_resume_generations = {
        tag: slot._passive_overlay_resume_generations[tag]
        for tag in remaining
        if tag in slot._passive_overlay_resume_generations
    }
    slot._passive_overlay_resume_row_seqs = ()
    slot._passive_overlay_resume_row_seqs_by_screen = {
        tag: slot._passive_overlay_resume_row_seqs_by_screen.get(tag, ())
        for tag in remaining
    }
    return True


def prepare_screen_content(slot: Any, event: Mapping[str, Any]) -> None:
    """Update passive-overlay baseline on ``slot`` and annotate ``event`` in place.

    Ordinary UI state stays latest-only, while changed passive-overlay text is
    retained as a snapshot so short-lived terminals/logs cannot appear and
    vanish between client polls. Short prefix scrapes of cumulative panels do
    not shrink the durable baseline, and registry-only hidden frames preserve
    contributor occurrence ownership without forcing a schema-upgrade replay.
    """
    # The shim already pushes every rendered screen snapshot. Keep
    # ordinary UI state latest-only, but retain changed passive
    # overlay text so a short-lived terminal/log cannot appear and
    # vanish between client polls. Exact repeats stay state-only.
    passive_texts = tuple(
        str(text).strip()
        for text in (event.get("overlay_texts") or [])
        if str(text).strip()
    )

    if not event.get("overlay_active"):
        passive_signature = None
        contributors = tuple(str(tag) for tag in (event.get("overlay_screens") or []))
        raw_by_screen = event.get("overlay_texts_by_screen")
        by_screen = {}
        if isinstance(raw_by_screen, dict):
            by_screen = {
                str(tag): tuple(str(text).strip() for text in (texts or []) if str(text).strip())
                for tag, texts in raw_by_screen.items()
                if isinstance(texts, list)
            }
        raw_generations = event.get("overlay_generations") or {}
        if not isinstance(raw_generations, dict):
            raw_generations = {}
        generations = {str(tag): str(generation) for tag, generation in raw_generations.items()}
        retained = {str(tag) for tag in (event.get("overlay_retained_screens") or [])}
        if passive_texts or contributors or by_screen:
            passive_signature = (
                contributors,
                tuple((tag, generations[tag]) for tag in contributors if tag in generations),
                tuple(tag for tag in contributors if tag in retained),
                tuple((tag, by_screen.get(tag, ())) for tag in contributors),
                passive_texts,
            )

        signature = slot._passive_overlay_signature
        rows_by_screen = slot._passive_overlay_rows_by_screen
        generations_map = slot._passive_overlay_generations
        row_seqs_by_screen = slot._passive_overlay_row_seqs_by_screen

        if (passive_signature is not None or signature is not None) and passive_signature != signature:
            event_seq = int(event["_seq"])
            event["passive_overlay_snapshot"] = True

            # 1. Prime resumed passive overlay baseline if resume_pending.
            if slot._passive_overlay_resume_pending:
                first_snapshot = slot._passive_overlay_resume_first_snapshot
                carried_rows = dict(slot._passive_overlay_resume_rows_by_screen)
                carried_generations = dict(slot._passive_overlay_resume_generations)
                carried_seqs = dict(slot._passive_overlay_resume_row_seqs_by_screen)
                seeded = False
                if by_screen:
                    for tag in contributors:
                        if tag not in carried_rows and not first_snapshot:
                            continue
                        if (
                            not first_snapshot
                            and tag in carried_generations
                            and generations.get(tag) != carried_generations[tag]
                        ):
                            continue
                        seeded = True
                        generation_changed = bool(
                            first_snapshot
                            and tag in carried_generations
                            and generations.get(tag) != carried_generations[tag]
                        )
                        current_rows = by_screen.get(tag, ())
                        baseline_rows = carried_rows.get(tag, current_rows)
                        baseline_seqs = carried_seqs.get(tag, ())
                        if (
                            first_snapshot
                            and current_rows
                            and baseline_rows[: len(current_rows)] == current_rows
                        ):
                            # Rollback restored a shorter transcript. Rows appended
                            # again are new occurrences, even with identical text.
                            baseline_rows = current_rows
                            baseline_seqs = baseline_seqs[: len(current_rows)]
                        if generation_changed:
                            # A shared prompt does not prove occurrence continuity
                            # across generations. The first synchronous scrape is
                            # restored history; later growth is fresh output.
                            baseline_rows = current_rows
                            baseline_seqs = ()
                        rows_by_screen[tag] = baseline_rows
                        row_seqs_by_screen[tag] = baseline_seqs
                        if tag in generations:
                            # A rollback can restore an older generation value. The
                            # carried rows are occurrence ownership, so compare them
                            # to this restored generation rather than replaying them
                            # merely because its value changed.
                            generations_map[tag] = generations[tag]
                elif passive_texts and (slot._passive_overlay_resume_rows or first_snapshot):
                    seeded = True
                    resume_rows = slot._passive_overlay_resume_rows
                    rows = resume_rows or passive_texts
                    row_seqs = (
                        slot._passive_overlay_resume_row_seqs
                        if resume_rows
                        else (event_seq,) * len(passive_texts)
                    )
                    if first_snapshot and rows[: len(passive_texts)] == passive_texts:
                        rows = passive_texts
                        row_seqs = row_seqs[: len(passive_texts)]
                    slot._passive_overlay_rows = rows
                    slot._passive_overlay_row_seqs = row_seqs
                if seeded:
                    event["passive_overlay_resumed_baseline"] = True
                remaining_tags = {
                    tag for tag in carried_rows if tag not in contributors and tag in retained
                }
                if remaining_tags:
                    slot._passive_overlay_resume_pending = True
                    slot._passive_overlay_resume_first_snapshot = False
                    slot._passive_overlay_resume_rows = ()
                    slot._passive_overlay_resume_rows_by_screen = {
                        tag: carried_rows[tag] for tag in remaining_tags
                    }
                    slot._passive_overlay_resume_generations = {
                        tag: carried_generations[tag]
                        for tag in remaining_tags
                        if tag in carried_generations
                    }
                    slot._passive_overlay_resume_row_seqs = ()
                    slot._passive_overlay_resume_row_seqs_by_screen = {
                        tag: carried_seqs.get(tag, ()) for tag in remaining_tags
                    }
                else:
                    slot._passive_overlay_resume_pending = False
                    slot._passive_overlay_resume_first_snapshot = False
                    slot._passive_overlay_resume_rows = ()
                    slot._passive_overlay_resume_rows_by_screen = {}
                    slot._passive_overlay_resume_generations = {}
                    slot._passive_overlay_resume_row_seqs = ()
                    slot._passive_overlay_resume_row_seqs_by_screen = {}

            # 2. Annotate passive overlay delta against current baseline.
            delta = []
            if by_screen:
                if not rows_by_screen and slot._passive_overlay_rows:
                    # A shim can gain contributor provenance while the bridge is
                    # running. Seed the richer ledger from the full snapshot, but
                    # expose only the aggregate overlap delta at that boundary.
                    delta.extend(tuple(passive_rows_delta(slot._passive_overlay_rows, passive_texts)))
                    rows_by_screen = {tag: by_screen.get(tag, ()) for tag in contributors}
                    row_seqs_by_screen = {
                        tag: (event_seq,) * len(by_screen.get(tag, ()))
                        for tag in contributors
                    }
                    generations_map = {
                        tag: generations[tag] for tag in contributors if tag in generations
                    }
                    slot._passive_overlay_rows_by_screen = rows_by_screen
                    slot._passive_overlay_row_seqs_by_screen = row_seqs_by_screen
                    slot._passive_overlay_generations = generations_map
                    slot._passive_overlay_rows = passive_texts
                    slot._passive_overlay_row_seqs = tuple(
                        seq for tag in contributors for seq in row_seqs_by_screen.get(tag, ())
                    )
                    event["passive_overlay_delta"] = delta
                    aligned, flat = _compute_aligned_row_seqs(
                        contributors, by_screen, row_seqs_by_screen
                    )
                    event["passive_overlay_row_seqs_by_screen"] = aligned
                    event["passive_overlay_row_seqs"] = flat
                else:
                    for tag in contributors:
                        tag_rows = by_screen.get(tag, ())
                        prior_gen = generations_map.get(tag)
                        gen = generations.get(tag)
                        previous = (
                            rows_by_screen.get(tag, ())
                            if gen == prior_gen and (gen is not None or tag in retained)
                            else ()
                        )
                        previous_seqs = row_seqs_by_screen.get(tag, ()) if previous else ()
                        if len(tag_rows) < len(previous) and previous[: len(tag_rows)] == tag_rows:
                            # A short prefix is commonly an asynchronous stale scrape of
                            # a cumulative panel. Do not shrink the durable baseline.
                            continue
                        # Retained overlays own their generation across an explicit
                        # empty frame; reopening the same generation is not new.
                        if not tag_rows and tag in retained and gen == prior_gen:
                            continue
                        delta.extend(tuple(passive_rows_delta(previous, tag_rows)))
                        row_seqs_by_screen[tag] = tuple(
                            align_row_provenance(previous, tag_rows, previous_seqs, event_seq)
                        )
                        rows_by_screen[tag] = tag_rows
                        if gen is not None:
                            generations_map[tag] = gen
                        else:
                            generations_map.pop(tag, None)
                    _prune_contributors_in_place(
                        rows_by_screen, generations_map, row_seqs_by_screen, retained,
                        set(contributors),
                    )
                    slot._passive_overlay_rows = passive_texts
                    slot._passive_overlay_row_seqs = tuple(
                        seq for tag in contributors for seq in row_seqs_by_screen.get(tag, ())
                    )
                    aligned, flat = _compute_aligned_row_seqs(
                        contributors, by_screen, row_seqs_by_screen
                    )
                    event["passive_overlay_row_seqs_by_screen"] = aligned
                    event["passive_overlay_row_seqs"] = flat
                    event["passive_overlay_delta"] = delta
            else:
                contributor_state = bool(rows_by_screen or generations_map or row_seqs_by_screen)
                if contributor_state and not passive_texts:
                    # A registry-only frame means the retained contributors are
                    # hidden, not that their delivered occurrences disappeared.
                    # Preserve those ledgers so an intervening passive screen
                    # cannot force a schema-upgrade reset and replay them.
                    _prune_contributors_in_place(
                        rows_by_screen, generations_map, row_seqs_by_screen, retained,
                    )
                    slot._passive_overlay_rows = ()
                    slot._passive_overlay_row_seqs = ()
                    event["passive_overlay_row_seqs_by_screen"] = {}
                    event["passive_overlay_row_seqs"] = []
                    event["passive_overlay_delta"] = delta
                else:
                    previous = slot._passive_overlay_rows
                    if not (
                        len(passive_texts) < len(previous)
                        and previous[: len(passive_texts)] == passive_texts
                    ):
                        delta.extend(tuple(passive_rows_delta(previous, passive_texts)))
                        slot._passive_overlay_row_seqs = tuple(
                            align_row_provenance(
                                previous, passive_texts, slot._passive_overlay_row_seqs, event_seq,
                            )
                        )
                        slot._passive_overlay_rows = passive_texts
                    slot._passive_overlay_rows_by_screen = rows_by_screen = {}
                    slot._passive_overlay_generations = generations_map = {}
                    slot._passive_overlay_row_seqs_by_screen = row_seqs_by_screen = {}
                    event["passive_overlay_row_seqs"] = list(slot._passive_overlay_row_seqs)
                    event["passive_overlay_delta"] = delta
        elif passive_signature is not None:
            # Protocol marker for latest-state reads: this bridge
            # evaluated the cumulative panel and found no new
            # occurrences. Absence of the field remains the legacy
            # fallback signal for older bridges.
            event["passive_overlay_delta"] = []
            if by_screen:
                aligned, flat = _compute_aligned_row_seqs(contributors, by_screen, row_seqs_by_screen)
                event["passive_overlay_row_seqs_by_screen"] = aligned
                event["passive_overlay_row_seqs"] = flat
            else:
                event["passive_overlay_row_seqs"] = list(slot._passive_overlay_row_seqs)

        slot._passive_overlay_signature = passive_signature
        _prune_contributors_in_place(
            slot._passive_overlay_rows_by_screen, slot._passive_overlay_generations,
            slot._passive_overlay_row_seqs_by_screen, retained, set(contributors),
        )
        if slot._passive_overlay_resume_pending and passive_signature is None:
            # The restored interaction has no visible passive
            # panel. Preserve only contributors the shim still
            # identifies as retained; otherwise a later panel is
            # a new story surface.
            retain_passive_overlay_resume(slot, retained)
        return

    # A blocking/modal frame is authoritative too. It cannot
    # carry passive text, but may explicitly retain hidden
    # contributors whose occurrence ownership still applies.
    retained = {str(tag) for tag in (event.get("overlay_retained_screens") or [])}
    visible_overlays = {str(tag) for tag in (event.get("overlay_screens") or [])}
    blocking_overlays = {str(tag) for tag in (event.get("active_overlays") or [])}
    visible_passive = visible_overlays - blocking_overlays
    _prune_contributors_in_place(
        slot._passive_overlay_rows_by_screen, slot._passive_overlay_generations,
        slot._passive_overlay_row_seqs_by_screen, retained, visible_passive,
    )
    tracked = (
        set(slot._passive_overlay_rows_by_screen)
        | set(slot._passive_overlay_generations)
        | set(slot._passive_overlay_row_seqs_by_screen)
    )
    if not tracked.intersection(visible_passive):
        slot._passive_overlay_signature = None
        slot._passive_overlay_rows = ()
        slot._passive_overlay_row_seqs = ()
    if slot._passive_overlay_resume_pending:
        retain_passive_overlay_resume(
            slot, retained | visible_passive, preserve_first_snapshot=bool(visible_passive),
        )


# ---------------------------------------------------------------------------
# 3. Restoration & event-ingest preflight, gate, and back/command projections
# ---------------------------------------------------------------------------


def validate_restoration_event(event: Mapping[str, Any]) -> None:
    """Reject malformed ``game_resumed(load)`` or ``load_ready`` envelopes before state mutation."""
    for key in ("restore_id", "command_nonce"):
        value = event.get(key)
        if key == "restore_id" or value is not None:
            if not isinstance(value, str) or not value or len(value) > 256:
                raise ValueError("Invalid restoration " + key)
    if event.get("type") != "load_ready":
        return
    for key in ("screen_content", "game_state"):
        value = event.get(key)
        if not isinstance(value, dict):
            raise ValueError("load_ready requires " + key)
        if value.get("type", key) != key:
            raise ValueError("Invalid load_ready snapshot type")
        for field_name in (
            "buttons", "screen_buttons", "interactions", "inventory", "screens", "choices",
            "overlay_texts", "overlay_screens", "overlay_retained_screens", "active_overlays",
        ):
            if field_name in value and not isinstance(value[field_name], list):
                raise ValueError("Invalid load_ready snapshot " + field_name)
        for field_name in ("buttons", "screen_buttons", "interactions"):
            if any(not isinstance(item, dict) for item in value.get(field_name, [])):
                raise ValueError("Invalid load_ready control")
        for field_name in ("stats", "overlay_texts_by_screen", "overlay_generations"):
            if field_name in value and not isinstance(value[field_name], dict):
                raise ValueError("Invalid load_ready snapshot " + field_name)
        if any(
            not isinstance(rows, list)
            for rows in value.get("overlay_texts_by_screen", {}).values()
        ):
            raise ValueError("Invalid load_ready overlay rows")
    if "pending_request" not in event:
        raise ValueError("load_ready requires pending_request (possibly null)")
    request = event["pending_request"]
    if request is not None:
        if (
            not isinstance(request, dict)
            or request.get("type") not in ("choice_request", "input_request")
            or not isinstance(request.get("id"), str)
            or not request["id"]
        ):
            raise ValueError("Invalid load_ready pending_request")
        if request["type"] == "choice_request" and not isinstance(request.get("choices"), list):
            raise ValueError("Invalid load_ready choices")


def validate_ingest_event(event: Mapping[str, Any]) -> bool:
    """Validate incoming ``/event`` schema and return ``is_load_begin``."""
    if not isinstance(event, Mapping):
        raise ValueError("Payload must be an object.")
    payload_error = shim_payload_error(event if isinstance(event, dict) else dict(event))
    if payload_error:
        raise ValueError(payload_error)
    is_load_begin = (
        event.get("type") == "game_resumed"
        and event.get("reason") == "load"
        and "restore_id" in event
    )
    if is_load_begin or event.get("type") == "load_ready":
        validate_restoration_event(event)
    if (
        event.get("type") == "command_result"
        and event.get("command") == "back"
        and event.get("success") is True
    ):
        if event.get("presentation_ready") is not True:
            raise ValueError("Back success requires a rendered presentation.")
        context = event.get("context")
        if not isinstance(context, dict) or context.get("context") not in {
            "in_game", "game_menu", "main_menu",
        }:
            raise ValueError("Back success requires its rendered context.")
        validate_restoration_event(dict(event, type="load_ready", restore_id="back"))
    return is_load_begin


def back_receipt_matches(slot: Any, event: Mapping[str, Any]) -> bool:
    """Return True when a ``back`` command receipt belongs to ``slot``'s active back epoch."""
    if type(event.get("success")) is not bool:
        return False
    record = slot._recent_command_nonces.get(str(event.get("nonce") or ""))
    if record and record.get("cancelled_result") == event:
        return True
    identity = record.get("back_identity") if record else None
    return bool(
        identity
        and record
        and record.get("dispatched")
        and identity == (slot.instance_id, slot.reset_generation, slot._back_epoch)
        and event.get("instance_id") == identity[0]
        and type(event.get("reset_generation")) is int
        and event["reset_generation"] == identity[1]
    )


def back_presentation_is_current(slot: Any, event: Mapping[str, Any]) -> bool:
    """Return True when a ``back`` receipt matches and carries the latest back serial."""
    record = slot._recent_command_nonces.get(str(event.get("nonce") or ""))
    return bool(
        record
        and back_receipt_matches(slot, event)
        and record.get("back_serial") == slot._back_dispatch_serial
    )


def back_decision_is_live(event: Mapping[str, Any], live_decision: Mapping[str, Any]) -> bool:
    """Return True when a ``back`` receipt's stamped decision binding matches ``live_decision``."""
    shown = event.get("decision")
    if not isinstance(shown, dict):
        return False
    return all(shown.get(key) == live_decision.get(key) for key in BACK_DECISION_IDENTITY)


def project_command_result_view(event: Mapping[str, Any], *, presentation_current: bool, decision_live: bool) -> dict[str, Any]:
    """Strip obsolete ``back`` presentation snapshots while preserving native completion."""
    # Recovering the nonce must not show a dead menu.
    if (
        event.get("type") == "command_result"
        and event.get("command") == "back"
        and event.get("success") is True
        and not (presentation_current and decision_live)
    ):
        # Project on every read, including nonce recovery after a receipt
        # was originally current. Keep the source receipt intact for logs.
        result = dict(event)
        for field_name in ("screen_content", "game_state", "context", "pending_request"):
            result.pop(field_name, None)
        result.update(
            presentation_ready=False,
            presentation_superseded=True,
            note=(
                "Native back completed; its presentation was superseded. "
                "Read state for current controls."
            ),
        )
        return result
    return dict(event) if not isinstance(event, dict) else event


def interrupted_command_result(name: str, nonce: str, reason: str, dispatched: bool) -> dict[str, Any]:
    """Synthesize a retired command receipt for a superseded timeline."""
    # Never dispatched is proven non-execution, a refusal; a dispatched
    # command keeps its uncertainty (host side).
    return dict(
        type="command_result",
        command=name,
        nonce=nonce,
        success=False,
        confirmed=not dispatched,
        pending=False,
        execution_pending=False,
        command_retired=True,
        reason="timeline_superseded",
        superseded_by=reason,
        outcome_unconfirmed=dispatched,
        mutation_may_have_applied=dispatched,
        retry_safe=not dispatched,
        **({} if dispatched else dict(delivery=DELIVERY_NOT_SENT, execution_applied=False)),
        error=(
            "The command outcome was not confirmed before "
            + reason
            + ". It will not be dispatched again; inspect state before deciding what to do next."
            if dispatched
            else "Command cancelled before dispatch by " + reason + "."
        ),
    )


def decide_retained_command_result(slot: Any, nonce: Any, *, include_cancellation: bool=True) -> dict[str, Any] | None:
    """Recover a retained non-act command receipt from fast cache, transcript, or cancellation."""
    receipt = slot._delivered_command_result_nonces.get(nonce)
    if (receipt is not None and not receipt.get("execution_pending")) or not nonce:
        return receipt
    # The fast receipt cache can expire before its transcript occurrence.
    # Prefer a later native completion over a synthetic interruption.
    pending = receipt
    for event in reversed(slot.transcript):
        if (
            event.get("type") == "command_result"
            and event.get("command") != "act"
            and event.get("nonce") == nonce
        ):
            if not event.get("execution_pending"):
                return dict(event) if not isinstance(event, dict) else event
            if pending is None:
                pending = dict(event) if not isinstance(event, dict) else event
    cancelled = (
        (slot._recent_command_nonces.get(nonce) or {}).get("cancelled_result")
        if include_cancellation
        else None
    )
    if cancelled is not None:
        return cancelled
    if pending is not None and slot._slot_phase == SlotLifecycle.CLOSED:
        return interrupted_command_result(pending["command"], str(nonce), "slot_closed", True)
    return pending


def decide_event_ingest_gate(slot: Any, event: Mapping[str, Any]) -> tuple[Any, Any, Any, Any]:
    """Evaluate pre-sequence dedup, ordering, lateness, and fence rules on ``slot`` and ``event``.

    Returns ``(accepted, historical_frame, historical_command, source_key)``.
    """
    etype = event.get("type", "")
    if etype in ("context", "screen_content"):
        current = slot.current_context if etype == "context" else slot.current_screen
        if older_sample(event, current):
            return False, False, False, None

    historical_frame = etype == "game_state" and is_predecessor_frame(
        event, pending_request=slot.pending_request, current_game_state=slot.current_game_state,
        requests_by_id=slot.requests_by_id,
    )
    if historical_frame:
        # The frame may still be the sole execution readback for an
        # active click or drag. Keep the existing correlation checks
        # below, but never install it as the live presentation.
        if not slot._active_action_nonce or slot._active_action_nonce not in (
            event.get("click_completed_nonce"), event.get("drag_completed_nonce"),
        ):
            return False, False, False, None

    historical_command = (
        etype == "command_result"
        and event.get("command") == "back"
        and not back_presentation_is_current(slot, event)
    )
    if (
        etype == "command_result"
        and event.get("command") == "back"
        and not back_receipt_matches(slot, event)
    ):
        return False, False, False, None

    if etype == "command_result" and event.get("command") == "act":
        drag_record = slot._act_transactions.get(str(event.get("nonce") or ""))
        if drag_record and drag_record.get("operation") == "drag":
            if not drag_receipt_matches(dict(drag_record), dict(event)):
                return False, False, False, None
            if not drag_record.get("outcome_unconfirmed") and (
                event.get("_source_id") != event.get("_shim_instance")
                or event.get("_shim_instance") != slot._shim_transport.instance
                or event.get("_source_lane") != "story"
                or type(event.get("_source_seq")) is not int
                or event.get("timeline_serial") != slot._shim_timeline_serial
            ):
                return False, False, False, None

    if etype == "load_ready":
        # A retained outbox item from a superseded load must never
        # overwrite the current scene, including after reset.
        restoration = slot.restoration
        if (
            restoration is None
            or restoration["ready"]
            or restoration["restore_id"] != event["restore_id"]
            or restoration["command_nonce"] != event.get("command_nonce")
        ):
            return False, False, False, None

    source_id = event.get("_source_id")
    source_seq = event.get("_source_seq")
    source_key = None
    if isinstance(source_id, str) and isinstance(source_seq, int):
        source_key = (source_id, source_seq)
        if source_key in slot._delivered_source_events:
            slot._delivered_source_events.move_to_end(source_key)
            return False, False, False, None

    # The bridge decides lateness: a row is late only when a later
    # position from its source was already accepted. The shim's flag
    # only says why it was resent (connection problem or restart).
    late_delivery_hint = event.pop("late_delivery", None)
    if (
        source_key is not None
        and etype in LATE_ROW_TYPES
        and slot._source_high_water.get(source_id, 0) > source_seq
    ):
        event["late_delivery"] = "restart" if late_delivery_hint == "restart" else "connection"

    if etype in ("choice_resolved", "choice_withdrawn", "input_resolved"):
        record = slot.requests_by_id.get(str(event.get("request_id") or ""))
        prior_resolution = record.get("resolution") if record is not None else None
        if isinstance(prior_resolution, dict) and prior_resolution.get("type") == etype:
            return False, False, False, None

    if etype == "command_result" and event.get("command") != "act":
        result_nonce = event.get("nonce")
        if isinstance(result_nonce, str) and result_nonce:
            # A reset clears receipt and source deduplication, but a replay
            # of a completed admission can only repopulate its history.
            if (slot._recent_command_nonces.get(result_nonce) or {}).get("completed"):
                if event.get("execution_pending"):
                    return False, False, False, None
                historical_command = True
            # A second reset can clear the transcript and fast cache while
            # the admission still remembers the cancellation. Ignore that
            # copy only when publishing the cancellation itself.
            prior_result = decide_retained_command_result(
                slot, result_nonce, include_cancellation=not event.get("command_retired"),
            )
            completing = (
                isinstance(prior_result, dict)
                and prior_result.get("execution_pending")
                and not event.get("execution_pending")
                and prior_result.get("command") == event.get("command")
            )
            # The synthetic retirement also carries the dispatch
            # verdict when an earlier pending acknowledgment has
            # outlived the admission cache. A never-sent command
            # has neither uncertainty nor possible mutation.
            correcting = (
                isinstance(prior_result, dict)
                and prior_result.get("command_retired")
                and prior_result.get("outcome_unconfirmed")
                and not event.get("command_retired")
                and not event.get("execution_pending")
                and prior_result.get("command") == event.get("command")
                and (
                    (slot._recent_command_nonces.get(result_nonce) or {}).get("dispatched")
                    or (
                        prior_result.get("reason") == "timeline_superseded"
                        and prior_result.get("mutation_may_have_applied") is True
                    )
                )
            )
            # Correct the original outcome without creating a fresh command
            # boundary for an act on the replacement timeline. Loads record
            # their boundary separately, sometimes before their receipt.
            if correcting or (event.get("command") == "load" and (
                (slot.restoration or {}).get("command_nonce") == result_nonce
                or any(row.get("command_nonce") == result_nonce
                       for row in slot._restoration_invalidations.values())
            )):
                historical_command = True
            if prior_result is not None and not (completing or correcting):
                slot._delivered_command_result_nonces[result_nonce] = dict(prior_result)
                slot._delivered_command_result_nonces.move_to_end(result_nonce)
                while len(slot._delivered_command_result_nonces) > slot._MAX_COMMAND_RESULT_NONCES:
                    slot._delivered_command_result_nonces.popitem(last=False)
                cmd_name = str(event.get("command") or "")
                slot.pending_commands[:] = [
                    cmd for cmd in slot.pending_commands
                    if not (cmd.get("nonce") == result_nonce and cmd.get("name") == cmd_name)
                ]
                return False, False, False, None

    if etype == "input_blocked":
        req_id = event.get("request_id")
        in_record = slot._input_results.get(str(req_id or ""))
        if (
            not isinstance(req_id, str)
            or not in_record
            or in_record.get("status") != "pending"
            or not event.get("input_nonce")
            or in_record.get("input_nonce") != event["input_nonce"]
        ):
            return False, False, False, None
        slot._input_results[req_id]["blocked"] = str(
            event.get("reason") or "Dismiss the blocking modal to resume input."
        )

    if etype == "ending" and event.get("replay") is True:
        return False, False, False, None
    if (
        etype == "ending"
        and event.get("basis") == "inferred"
        and not infer_endings_allowed(slot.infer_endings, event)
    ):
        diagnostic(
            "[bridge] inferred ending not published (infer_endings off or adapter-declared)"
        )
        return False, False, False, None

    if (not historical_command and etype not in ("game_state", "screenshot")
            and type(event.get("timeline_serial")) is int):
        slot._shim_timeline_serial = max(slot._shim_timeline_serial or 0, event["timeline_serial"])
    return True, historical_frame, historical_command, source_key


# ---------------------------------------------------------------------------
# 4. Live progress, effective game_state, request retirement & frame readback
# ---------------------------------------------------------------------------


def progress_sample_current(slot: Any, event: Mapping[str, Any], key: str) -> bool:
    # A newer line may have overtaken the latest inventory or stats.
    # Compare each sample with its own field and timeline.
    serial = event.get("timeline_serial")
    if type(serial) is int and serial < (slot._shim_timeline_serial or 0):
        return False
    previous = slot._progress_positions.get(key)
    if (
        event.get("late_delivery")
        and previous
        and previous.get("_source_id") != event.get("_source_id")
    ):
        return False
    return not older_sample(event, previous)


_progress_sample_current = progress_sample_current


def capture_live_progress(slot: Any, event: Mapping[str, Any]) -> bool:
    """Capture fresh playthrough stats/inventory samples on ``slot``; return True if captured."""
    if (
        event.get("replay") is True
        or slot._title_hold
        or slot.status == "ended"
        or slot._progress_capture_suspended
        or at_menu_screen(slot.current_context, slot.current_screen)
    ):
        return False
    progress = {
        key: event[key]
        for key in PROGRESS_KEYS
        if key in event
        and event[key] is not None
        and progress_sample_current(slot, event, key)
    }
    if not progress:
        return False
    position = {k: event.get(k) for k in ("_source_id", "_source_seq")}
    slot._progress_positions.update(dict.fromkeys(progress, position))
    # Missing fields mean an unavailable observation, not an empty
    # inventory/stat set. Keep each last valid sample independently.
    previous = slot._live_progress if slot._live_progress_current else None
    slot._live_progress = dict(previous or {}, **progress)
    slot._live_progress_current = True
    # A periodic sample can be newer than the last full frame.
    # Serve it without mutating that frame's historical record.
    if (
        event.get("type") in ("inventory_update", "stats_update")
        and slot.current_game_state
        and older_sample(slot.current_game_state, event)
    ):
        slot.current_game_state = dict(slot.current_game_state, **progress)
    # /state, /inventory and inspect read the same live sample.
    inventory = progress.get("inventory")
    if isinstance(inventory, list) and inventory != list(slot.current_inventory):
        slot.current_inventory = list(inventory)
        slot.inventory_version += 1
    return True


def project_effective_game_state(slot: Any) -> dict[str, Any] | None:
    """Project ``slot.current_game_state`` with live or frozen pre-terminal progress values."""
    current_game_state = slot.current_game_state
    if current_game_state is None:
        return None
    held_progress = (slot._live_progress or {}) if (
        slot._live_progress_current or slot._progress_capture_suspended
    ) else {}
    if not slot._title_hold:
        at_menu = at_menu_screen(slot.current_context, slot.current_screen)
        overrides = {}
        if at_menu or slot._progress_capture_suspended:
            # Back can see the reset store before either the menu context
            # or left_to_title arrives. Until gameplay resumes, keep the
            # same inventory as /inventory without latching the title.
            if "inventory" in held_progress:
                overrides["inventory"] = held_progress["inventory"]
        else:
            overrides = {key: value for key, value in held_progress.items() if key not in current_game_state}
        # Explicit unavailable values stop legacy transcript fallbacks
        # from reviving progress belonging to a previous timeline.
        for key in ("stats", "inventory"):
            if key not in current_game_state:
                overrides.setdefault(key, None)
        return dict(current_game_state, **overrides) if overrides else current_game_state
    gs = dict(current_game_state)
    if held_progress:
        gs.update(held_progress)
        gs["progress_frozen"] = True
    for key in ("stats", "inventory"):
        gs.setdefault(key, None)
    return gs


def find_post_render_choice_update(event: Mapping[str, Any], transcript: Sequence[Mapping[str, Any]]) -> tuple[int, dict[str, Any]] | None:
    """Locate the latest ``choice_request`` row to stamp with post-render ``full_items``."""
    request_id = event.get("choice_request_id")
    items = event.get("full_items")
    # Only a frame the request still owns may rewrite its row; equal labels
    # are no proof (an unidentified later menu can repeat them).
    if not isinstance(items, list) or not request_id:
        return None
    for index in range(len(transcript) - 1, max(-1, len(transcript) - 65), -1):
        row = transcript[index]
        if row.get("type") != "choice_request":
            continue
        # The latest menu only.
        if row.get("id") == request_id and not row.get("_post_render_items"):
            # Keep the pre-render items so the row's transcript cursor
            # (a hash of the row as first served) stays the same.
            return index, dict(
                row, full_items=copy.deepcopy(items), _post_render_items=True,
                _pre_render_full_items=row.get("full_items"), _pre_render_had_items="full_items" in row,
            )
        return None
    return None


def retire_menu_controls(slot: Any, retired: Sequence[Mapping[str, Any]]=()) -> dict[str, Any] | None:
    """Strip spent menu controls from ``slot.current_game_state`` when applicable."""
    current_game_state = slot.current_game_state
    if not current_game_state:
        return None
    pending_request = slot.pending_request
    requests_by_id = slot.requests_by_id
    rid = current_game_state.get("choice_request_id")
    if rid is None and retired:
        # Resync can refresh a timer binding. Only the exact early
        # binding of a just-retired alias can withdraw this frame.
        if pending_request is None or current_game_state.get("_seq", 0) < pending_request.get(
            "_seq", slot.event_counter + 1
        ):
            key = early_timer_key(current_game_state)
            if key is not None:
                rid = next((r["id"] for r in retired if r.get("early_timer_key") == key), None)
    # A successor can be published before its first frame and before
    # the previous request's end event. Never include a known predecessor
    # in the successor's dispatch signature, even on a delayed scrape.
    if not isinstance(rid, str):
        return None
    entry = requests_by_id.get(rid)
    if entry is None:
        # The root frame can arrive even if only its resync was delivered.
        entry = next(
            (
                item
                for item in requests_by_id.values()
                if (item.get("request") or {}).get("logical_request_id") == rid
                and (item.get("request") or {}).get("type") == "choice_request"
            ),
            None,
        )
    if not entry:
        return None
    known = entry["request"]
    superseded = bool(
        known.get("type") == "choice_request"
        and pending_request
        and request_decision_id(dict(known)) != request_decision_id(dict(pending_request))
    )
    if not superseded and not entry.get("resolution"):
        return None
    stripped = without_menu_controls(current_game_state, rid)
    slot.current_game_state = stripped
    return stripped


def is_terminal_input(slot: Any, request_id: Any) -> bool:
    """Return True when ``request_id`` already reached a non-pending input outcome."""
    if not isinstance(request_id, str):
        return False
    retained = slot._input_results.get(request_id)
    prior = slot.requests_by_id.get(request_id)
    return bool(
        (retained and retained.get("status") != "pending")
        or (prior and prior.get("resolution"))
    )


def build_request_identity(request: Mapping[str, Any], requests_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Build the replay-authoritative request identity record."""
    req_dict = dict(request)
    identity = dict(
        id=req_dict.get("id"), type=req_dict.get("type"),
        logical_request_id=request_decision_id(req_dict), masked=req_dict.get("masked") is True,
    )
    if req_dict.get("type") == "choice_request":
        prior = (requests_by_id.get(str(identity["id"] or "")) or {}).get("request") or {}
        key = prior.get("early_timer_key") or early_timer_key(req_dict)
        if key is not None:
            identity["early_timer_key"] = key
    return identity


def retire_nested_request(slot: Any, event: Mapping[str, Any]) -> Any:
    """Inspect a restored ``load_ready`` / ``back`` frame for closed nested requests."""
    pending_request = slot.pending_request
    requests_by_id = slot.requests_by_id
    request = event.get("pending_request") or {}
    clear_pending = False
    if request.get("type") == "input_request" and is_terminal_input(slot, request.get("id")):
        # Reissued inputs can share a logical id. Each wire id owns a
        # different submission contract and its own terminal outcome.
        clear_pending = True
        if pending_request and pending_request.get("id") != request["id"]:
            event["pending_request"] = None
            return True

    frame = event.get("game_state") or {}
    rid = frame.get("choice_request_id")
    retired_id = None
    if request.get("type") == "choice_request":
        logical_id = request_decision_id(dict(request))
        prior = requests_by_id.get(request["id"]) or {}
        resolution = prior.get("resolution") or choice_resolution_for_logical_id(
            logical_id, requests_by_id
        )
        if resolution:
            # A resync's wire id can surface here for the first time.
            if request["id"] not in requests_by_id:
                requests_by_id.setdefault(
                    request["id"],
                    dict(
                        request=build_request_identity(request, requests_by_id),
                        resolution=resolution,
                    ),
                )
            clear_pending = True
            retired_id = logical_id
            if rid is None:
                rid = request["id"]

    if clear_pending:
        event["pending_request"] = None
    if rid and choice_resolution_for_logical_id(rid, requests_by_id):
        event["game_state"] = without_menu_controls(frame, rid)
        if not request:
            known = (requests_by_id.get(rid) or {}).get("request")
            retired_id = (
                request_decision_id(dict(known)) if isinstance(known, Mapping) else None
            ) or rid

    return bool(
        retired_id
        and pending_request
        and request_decision_id(dict(pending_request)) != retired_id
    )


def decide_ending_request(slot: Any, event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Resolve which choice/input request record an ending event closes."""
    request_id = event.get("request_id")
    if not request_id:
        return None
    if slot.pending_request and slot.pending_request.get("id") == request_id:
        return slot.pending_request
    if event["type"] == "input_resolved":
        return None
    entry = slot.requests_by_id.get(request_id)
    if entry:
        prior = entry.get("request") or {}
        if prior.get("type") == "choice_request" and not entry.get("resolution"):
            return dict(prior) if not isinstance(prior, dict) else prior
        return None
    # Closing the menu can cancel its outstanding /request, while a
    # frame carrying that same wire id can still arrive on either side
    # of this event. Retain only identity, never a new pending request.
    return dict(
        type="choice_request", id=request_id,
        logical_request_id=event.get("logical_request_id") or request_id,
    )


def decide_story_entry_request_retirement(slot: Any, record: Mapping[str, Any], event: Mapping[str, Any], *, now_wall: float) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Decide whether a story-entering button click retires an active ``choice_request``."""
    if event.get("resolved_as") != "button":
        return None
    if not (event.get("story_entry") or event.get("_story_entry")):
        return None
    initial_id = record.get("initial_request_id")
    if not initial_id:
        return None
    entry = slot.requests_by_id.get(initial_id) or {}
    request = entry.get("request")
    if entry.get("resolution"):
        return None
    pending_request = slot.pending_request
    if pending_request and (
        pending_request.get("id") == initial_id
        or (
            pending_request.get("type") == "choice_request"
            and request
            and request.get("type") == "choice_request"
            and request_decision_id(pending_request) == request_decision_id(dict(request))
        )
    ):
        if slot.pending_action is not None:
            return None
        target_request = pending_request
    elif not request or request.get("type") != "choice_request":
        return None
    else:
        target_request = dict(request) if not isinstance(request, dict) else request
    retirement = {
        "type": "pending_request_retired", "request_id": initial_id,
        "action_nonce": record.get("action_nonce"), "reason": "story_entry_button",
        "timestamp": now_wall, "_seq": slot.event_counter + 1,
    }
    return target_request, retirement


def resolve_anomaly_latch(anomaly_flag: Mapping[str, Any] | None, *, etype: str, seq: Any, now_wall: float, resolving_events: AbstractSet[str]) -> dict[str, Any] | None:
    """Return an updated anomaly dict marked resolved when story progress resumes."""
    if (
        anomaly_flag is not None
        and "_resolved_at" not in anomaly_flag
        and (
            etype in resolving_events
            or (etype == "exception_screen_closed" and anomaly_flag.get("kind") == "renpy_exception")
        )
    ):
        resolved = dict(anomaly_flag)
        resolved["_resolved_at"] = now_wall
        resolved["_resolved_by"] = etype
        resolved["_resolved_seq"] = seq
        return resolved
    return None


def apply_frame_readback(slot: Any, record: Mapping[str, Any] | None, event: Mapping[str, Any], *, now_mono: float) -> Any:
    """Evaluate post-execution ``drag_render_floor`` and ``click_render_floor`` readbacks."""
    if not record:
        return None
    source_id = event.get("_source_id")
    source_seq = event.get("_source_seq")
    shim_instance = slot._shim_transport.instance
    shim_timeline_serial = slot._shim_timeline_serial
    reset_generation = slot.reset_generation
    mutated = None

    drag_floor = record.get("drag_render_floor")
    if (
        record.get("operation") == "drag"
        and drag_floor is not None
        and record.get("transaction_state") == "applied"
        and record.get("gesture_completed") is True
        and record.get("release_delivered") is True
        and record.get("drag_render_pending") is True
        and event.get("drag_completed_nonce") == record.get("action_nonce")
        and source_id == event.get("_shim_instance") == shim_instance == drag_floor[0]
        and event.get("_source_lane") == "story"
        and type(source_seq) is int
        and source_seq > drag_floor[1]
        and event.get("timeline_serial") == shim_timeline_serial == drag_floor[2]
        and record.get("reset_generation") == reset_generation
    ):
        mutated = copy.deepcopy(dict(record))
        readback = event.get("drag_readback")
        if (
            isinstance(readback, dict)
            and not drag_result_error(readback, readback=True)
            and all(
                readback.get(key) == mutated.get(key)
                for key in ("source_control_id", "target_control_id")
            )
        ):
            for key in ("final_position", "coordinate_space", "readback_status", "readback_reason"):
                if key in readback:
                    mutated[key] = copy.deepcopy(readback[key])
            # Native callback/target observations from release are
            # evidence already held, not values to re-query or
            # erase when final geometry becomes unavailable.
            if mutated.get("computed_target_status") not in ("observed", "none"):
                for key in ("computed_target_status", "computed_target_control_id"):
                    if key in readback:
                        mutated[key] = copy.deepcopy(readback[key])
            callbacks = readback.get("callback_observations")
            previous = mutated.get("callback_observations") or []
            if (
                isinstance(callbacks, list)
                and callbacks[: len(previous)] == previous
                and readback.get("callback_observation_status") != "unavailable"
            ):
                mutated["callback_observations"] = copy.deepcopy(callbacks)
                mutated["callback_observation_status"] = (
                    "truncated"
                    if mutated.get("callback_observation_status") == "truncated"
                    else readback["callback_observation_status"]
                )
            if readback.get("readback_status") == "unavailable":
                mutated.pop("final_position", None)
            elif readback.get("readback_status") == "observed" and "readback_reason" not in readback:
                # A settled snap: the release's pending reason no longer applies.
                mutated.pop("readback_reason", None)
            if mutated.get("computed_target_status") != "observed":
                mutated.pop("computed_target_control_id", None)
        else:
            mutated.update(readback_status="unavailable", readback_reason="drag_readback_missing")
            mutated.pop("final_position", None)
        mutated.update(
            drag_render_pending=False, settled_by="drag_render_completed", settle_observed=True,
            settle_observed_at=now_mono, settled_screen=dict(event),
        )
        mutated.setdefault("settle_observed_first_at", now_mono)
        mutated.pop("settle_observed_by", None)
        touch_transaction(mutated)

    base = mutated if mutated is not None else record
    floor = base.get("click_render_floor")
    if (
        floor is not None
        and base.get("transaction_state") == "applied"
        and base.get("click_render_pending") is True
        and event.get("click_completed_nonce") == base.get("action_nonce")
        and source_id == event.get("_shim_instance") == shim_instance == floor[0]
        and event.get("_source_lane") == "story"
        and type(source_seq) is int
        and source_seq > floor[1]
        and event.get("timeline_serial") == shim_timeline_serial == floor[2]
        and base.get("reset_generation") == reset_generation
        and base.get("interaction_type") != "choice"
        and not base.get("story_entry")
    ):
        if mutated is None:
            mutated = copy.deepcopy(dict(record))
        # A nonce-owned frame captured after execution completes a
        # synchronous screen click even if its controls are unchanged.
        mutated["settle_observed"] = True
        mutated["settle_observed_at"] = now_mono
        mutated.setdefault("settle_observed_first_at", now_mono)
        mutated.pop("settle_observed_by", None)
        mutated["click_render_pending"] = False
        if mutated.get("operation") == "adjust":
            readback = event.get("adjustment_readback")
            if isinstance(readback, dict) and readback.get("control_id") == mutated.get("control_id"):
                # Only this nonce-owned, post-execution frame can
                # confirm the rebuilt slider. It cannot replace the
                # requested/applied values from the execution receipt.
                for key in ("observed_value", "readback_status", "readback_reason"):
                    if key in readback:
                        mutated[key] = readback[key]
                    else:
                        mutated.pop(key, None)
            else:
                mutated.update(
                    readback_status="unavailable", readback_reason="adjustment_readback_missing",
                )
                mutated.pop("observed_value", None)
        mutated["settled_screen"] = dict(event)
        mutated["settled_by"] = "click_render_completed"
        touch_transaction(mutated)

    return mutated


# ---------------------------------------------------------------------------
# 5. Load receipts, queued-load invalidations, command cancellation & trim
# ---------------------------------------------------------------------------


def remember_load_receipt(slot: Any, event: Mapping[str, Any]) -> None:
    """Record a ``command_result(load)`` event in ``slot``'s restoration bookkeeping."""
    restore_id = event.get("restore_id")
    nonce = event.get("nonce")
    interrupted = None
    if (
        event.get("command") == "load"
        and isinstance(nonce, str)
        and not event.get("execution_pending")
    ):
        # A native result or restoration can still arrive after a timeline
        # boundary. Keep proven pre-dispatch cancellation authoritative.
        key = ("queued_load", nonce)
        prior = slot._restoration_invalidations.get(key)
        if prior and prior.get("dispatch_started"):
            interrupted = dict(slot._restoration_invalidations.pop(key))
    if (
        event.get("command") != "load"
        or event.get("success") is not True
        or event.get("execution_pending")
        or not isinstance(restore_id, str)
        or not restore_id
        or not isinstance(nonce, str)
        or not nonce
    ):
        return

    load_identity = (slot._recent_command_nonces.get(nonce) or {}).get("load_identity", {})
    # Before the matching begin, native success is the only proven
    # application boundary. It does not certify a rendered frame.
    receipt = dict(
        command_nonce=nonce, restore_id=restore_id, boundary_seq=event["_seq"],
        instance_id=slot.instance_id, reset_generation=slot.reset_generation, ready=False,
        ready_seq=None, applied=True, **load_identity,
    )
    # The shim reports the engine-normalized slot after applying the load.
    # It describes the outcome, never the requested selector.
    slot_val = event.get("slot")
    if isinstance(slot_val, str) and slot_val:
        receipt["slot"] = slot_val

    # Once a begin has arrived, its boundary and readiness outrank
    # the receipt. Late application evidence can still confirm it.
    known = (
        slot.restoration
        if slot.restoration and slot.restoration["restore_id"] == restore_id
        else slot._restoration_invalidations.get(restore_id)
    )
    if known is not None:
        if known.get("command_nonce") == nonce:
            known["applied"] = True
            if "slot" in receipt:
                known["slot"] = receipt["slot"]
        return

    if interrupted is not None:
        # Late proof of application cannot reopen a timeline that ended.
        # Keep its original interruption, including the pre-reset identity.
        interrupted.update(restore_id=restore_id, applied=True, boundary_seq=receipt["boundary_seq"])
        if "slot" in receipt:
            interrupted["slot"] = receipt["slot"]
        slot._restoration_invalidations[restore_id] = interrupted
        return

    # A replay can confirm the matching restoration above. It cannot
    # create a fresh application boundary on a different timeline.
    if (slot._recent_command_nonces.get(nonce) or {}).get("completed"):
        return
    if restore_id not in slot._load_applied_receipts:
        slot._load_applied_receipts[restore_id] = receipt
        while len(slot._load_applied_receipts) > slot._MAX_COMMAND_RESULT_NONCES:
            slot._load_applied_receipts.popitem(last=False)


def discard_queued_loads(slot: Any, reason: str, *, generation: int | None=None, restoring_nonce: str | None=None) -> None:
    """Record queued-load invalidations on ``slot`` across a timeline boundary."""
    loads = {
        cmd.get("nonce"): cmd
        for cmd in slot.pending_commands
        if cmd.get("name") == "load"
    }
    if reason != "reset":
        # A lease retry may have acknowledged handoff and removed the
        # load from the queue while the outcome was still pending.
        for nonce, accepted in slot._recent_command_nonces.items():
            if accepted.get("execution_pending") and "load_identity" in accepted:
                loads.setdefault(nonce, json.loads(accepted["signature"]))
    superseded_gen = slot.reset_generation if generation is None else generation
    for nonce, command in loads.items():
        if not isinstance(nonce, str):
            continue
        accepted = slot._recent_command_nonces.get(nonce)
        if accepted is None:
            continue
        dispatched = bool(accepted.get("dispatched") or accepted.get("execution_pending"))
        if dispatched and (reason == "reset" or nonce == restoring_nonce):
            # The load's own reset can clear the queue before its
            # receipt. Retain handoff until the next real boundary.
            if reason == "reset":
                accepted["execution_pending"] = True
            continue
        if (slot.restoration and slot.restoration.get("command_nonce") == nonce) or any(
            receipt.get("command_nonce") == nonce
            for receipt in slot._load_applied_receipts.values()
        ):
            continue
        accepted.pop("execution_pending", None)
        load_identity = accepted.get("load_identity", {})
        slot._restoration_invalidations[("queued_load", nonce)] = {
            "restore_id": None, "command_nonce": nonce, "instance_id": command.get("instance_id"),
            "reset_generation": command.get("reset_generation"), "boundary_seq": None,
            "ready": False, "ready_seq": None, "applied": False, "dispatch_started": dispatched,
            "superseded": True, "superseded_by": reason, "superseded_seq": slot.event_counter,
            "superseded_generation": superseded_gen, **load_identity,
        }
        while len(slot._restoration_invalidations) > slot._MAX_COMMAND_RESULT_NONCES:
            slot._restoration_invalidations.popitem(last=False)
    slot.pending_commands[:] = [
        command for command in slot.pending_commands if command.get("name") != "load"
    ]


def cancel_queued_commands(slot: Any, reason: str, cause_nonce: str | None=None) -> Any:
    """Retire queued or unconfirmed non-act commands on ``slot`` across a timeline retirement."""
    candidates = {command.get("nonce"): command for command in slot.pending_commands}
    for nonce, accepted in slot._recent_command_nonces.items():
        if accepted.get("execution_pending"):
            candidates.setdefault(nonce, dict(json.loads(accepted["signature"]), nonce=nonce))
    # An acknowledgement can outlive either fast cache in the bounded
    # transcript. Include it without introducing another nonce ledger.
    latest = {
        row.get("nonce"): row
        for row in slot.transcript
        if row.get("type") == "command_result" and row.get("command") != "act"
    }
    latest.update(slot._delivered_command_result_nonces)
    for nonce, receipt in latest.items():
        if receipt.get("execution_pending"):
            candidates.setdefault(nonce, dict(name=receipt["command"], nonce=nonce))

    receipts = []
    for nonce, queued in candidates.items():
        if not isinstance(nonce, str):
            continue
        qname = queued.get("name")
        # Loads have their own restoration invalidation protocol. Leave
        # their live queue entries for _discard_queued_loads_locked.
        if qname == "act" or (qname == "load" and reason != "slot_closed"):
            continue
        accepted = slot._recent_command_nonces.get(nonce)
        if (
            reason == "reset"
            and cause_nonce
            and nonce == cause_nonce
            and qname == "start"
            and accepted
            and accepted.get("dispatched")
        ):
            continue
        if reason == "game_started" and qname in ("set", "auto_advance_on", "auto_advance_off"):
            continue
        prior = latest.get(nonce)
        if (prior is not None and not prior.get("execution_pending")) or (
            accepted and accepted.get("cancelled_result")
        ):
            continue
        dispatched = bool(
            accepted is None
            or accepted.get("dispatched")
            or accepted.get("execution_pending")
            or (prior or {}).get("execution_pending")
        )
        receipt = interrupted_command_result(str(qname), nonce, reason, dispatched)
        receipts.append(receipt)
        if accepted is not None:
            accepted["cancelled_result"] = receipt
            accepted.pop("execution_pending", None)

    canceled_nonces = {r["nonce"] for r in receipts}
    slot.pending_commands[:] = [
        cmd for cmd in slot.pending_commands if cmd.get("nonce") not in canceled_nonces
    ]
    return receipts


def compute_history_rows(transcript: Sequence[dict[str, Any]], *, transcript_floor: int, kept_types: AbstractSet[str]) -> tuple[int | None, list[dict[str, Any]]]:
    """Return ``(floor, rows)`` for ``keep_history`` load resets."""
    rows = [
        row
        for row in transcript
        if row.get("type") in kept_types
        and not row.get("passive_overlay_snapshot")
        and type(row.get("_seq")) is int
    ]
    if not rows:
        return None, []
    return min(transcript_floor, rows[0]["_seq"]), rows


def compute_final_story_rows(transcript: Sequence[dict[str, Any]], *, decision_types: AbstractSet[str], story_types: AbstractSet[str], max_carried: int=MAX_CARRIED_STORY_ROWS) -> tuple[int | None, list[dict[str, Any]]]:
    """Return ``(floor, rows)`` after the last decision for ``carry_story`` restarts."""
    start = 0
    for index in range(len(transcript) - 1, -1, -1):
        if transcript[index].get("type") in decision_types:
            start = index + 1
            break
    tail = transcript[start:]
    rows = [
        row
        for row in tail
        if row.get("type") in story_types
        and not row.get("passive_overlay_snapshot")
        and type(row.get("_seq")) is int
    ]
    if not rows:
        return None, []
    if len(rows) > max_carried:
        rows = rows[-max_carried:]
        return rows[0]["_seq"], rows
    first = tail[0].get("_seq")
    floor = first if type(first) is int and first <= rows[0]["_seq"] else rows[0]["_seq"]
    return floor, rows


def compute_excess_request_keys(request_keys: Sequence[str], *, max_req: int, pending_id: str | None) -> tuple[str, ...]:
    """Select the oldest non-pending ``requests_by_id`` keys to evict.

    ``requests_by_id`` accrues one entry per request; keep a generous recent
    window, and never evict ``pending_id`` while late aliases churn through.
    """
    if len(request_keys) <= max_req:
        return ()
    excess = len(request_keys) - max_req
    evicted = []
    for old_key in list(request_keys)[: excess + 1]:
        if old_key != pending_id:
            evicted.append(old_key)
            excess -= 1
            if not excess:
                break
    return tuple(evicted)


# ---------------------------------------------------------------------------
# 6. Input submission, native input outcomes & /input-result + request_kind
# ---------------------------------------------------------------------------


def _remember_input_record(slot: Any, request_id: str, record: dict[str, Any]) -> None:
    slot._input_results[request_id] = record
    slot._input_results.move_to_end(request_id)
    while len(slot._input_results) > 256:
        slot._input_results.popitem(last=False)


def submit_input(slot: Any, action: Mapping[str, Any], *, minted_nonce: str, now_wall: float) -> tuple[Any, Any]:
    """Validate and apply leased text-input admission on ``slot``."""
    request_id = action.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return False, "Input requires a request_id."
    text = str(action.get("text", action.get("value", "")))
    prior = slot._input_results.get(request_id)
    if prior is not None:
        if any(action.get(key) != prior.get(key) for key in ("instance_id", "reset_generation")):
            return False, "This input belongs to a different timeline."
        if prior.get("masked"):
            attempt_id = action.get("attempt_id")
            if not attempt_id or not secrets.compare_digest(
                str(attempt_id).encode("utf-8"), str(prior.get("attempt_id") or "").encode("utf-8"),
            ):
                return False, "This request belongs to a different input attempt."
        elif prior.get("submitted_text") != text:
            return False, "Input request already has another submitted value."
        # Observation only: never put a completed or superseded input on
        # a new timeline, even when the acceptance response was lost.
        return True, "Input already accepted; observe its native outcome."
    if (
        action.get("instance_id") != slot.instance_id
        or type(action.get("reset_generation")) is not int
        or action["reset_generation"] != slot.reset_generation
    ):
        return False, "Input instance or reset generation is stale or missing."
    pending_request = slot.pending_request
    if (
        pending_request is None
        or pending_request.get("id") != request_id
        or pending_request.get("type") != "input_request"
    ):
        return False, "No matching pending input request."
    # Enrichment can change a question under the same id after the reader's
    # final state check. Compare under the admission lock, after replay lookup.
    if "input_prompt_fingerprint" in action:
        live = input_prompt_identity(pending_request, decision_timeline(slot))
        if not live or action["input_prompt_fingerprint"] != live["fingerprint"]:
            return False, INPUT_PROMPT_CHANGED
    attempt_id = action.get("attempt_id")
    if pending_request.get("masked") and (
        not isinstance(attempt_id, str)
        or len(attempt_id) != 32
        or any(ch not in "0123456789abcdef" for ch in attempt_id)
    ):
        return False, "Masked input requires a random attempt_id (32 hex characters)."
    action.update(text=text, input_nonce=minted_nonce, submitted_at=now_wall)
    slot.pending_action = dict(action)
    _remember_input_record(
        slot,
        request_id,
        {
            "request_id": request_id, "input_nonce": minted_nonce, "instance_id": slot.instance_id,
            "reset_generation": slot.reset_generation, "status": "pending", "submitted_text": text,
            "masked": pending_request.get("masked") is True, "attempt_id": attempt_id,
        },
    )
    return True, "Input accepted; waiting for native completion."


def record_input_outcome(slot: Any, event: Mapping[str, Any]) -> bool:
    """Validate an ``input_resolved`` event, redact secrets in place, and store its outcome."""
    request_id = event.get("request_id")
    if not isinstance(request_id, str) or type(event.get("success")) is not bool:
        return False
    prior = slot._input_results.get(request_id)
    pending_request = slot.pending_request
    masked = bool(
        (prior or {}).get("masked")
        or (
            pending_request
            and pending_request.get("id") == request_id
            and pending_request.get("masked") is True
        )
    )
    if event["success"] and not masked and not isinstance(event.get("value"), str):
        return False
    if prior is not None:
        native_without_delivery = not event.get("input_nonce") and (
            event.get("resolved_by") == "user" or event["success"] is False
        )
        if prior["status"] != "pending" or (
            event.get("input_nonce") != prior["input_nonce"]
            and not native_without_delivery
        ):
            return False
        record = dict(prior)
    else:
        if (
            pending_request is None
            or pending_request.get("id") != request_id
            or pending_request.get("type") != "input_request"
            or event.get("input_nonce")
        ):
            return False
        record = {
            "request_id": request_id, "input_nonce": None, "instance_id": slot.instance_id,
            "reset_generation": slot.reset_generation, "submitted_text": None,
        }

    # A newly masked field can cancel an originally public attempt.
    # Redact the completion without rewriting the accepted identity.
    private = masked or event.get("masked") is True
    if masked:
        record["masked"] = True
    mask_urls = False
    if event.get("external_link_returned"):
        if private:
            mask_urls = True
            urls = ["[masked]"]
        else:
            urls = list(event["urls"])
        record.update(external_link_returned=True, opened=False, urls=urls)
        if event.get("outcome_unconfirmed") is True:
            record["outcome_unconfirmed"] = True

    final_value = None if private else event.get("value")
    record.update(
        status="resolved" if event["success"] else "cancelled",
        value=final_value,
        resolved_by=event.get("resolved_by"),
        reason=event.get("reason"),
    )
    if event["success"] and event.get("ended_while_typing") is True:
        record["ended_while_typing"] = True
    if event["success"] and private and event.get("text_altered") is True:
        record["text_altered"] = True
    if event["success"] and event.get("screen_open") is True:
        # A screen input was filled but its screen is still open; the
        # agent must use the screen's own confirm control.
        record.update(screen_open=True, next_step=str(event.get("next_step") or ""))
    if not event["success"] and event.get("outcome_unconfirmed") is True:
        # Enter ran, then the field changed: not a cancellation before
        # submission, and not a confirmed result either.
        record["outcome_unconfirmed"] = True
    record.pop("blocked", None)
    if private:
        event["masked"] = True
        event.pop("value", None)
    if mask_urls:
        event["urls"] = ["[masked]"]
    _remember_input_record(slot, request_id, record)
    return True


def project_input_result_response(slot: Any, request_id: str, attempt_id: Any=None, *, archived: bool=False) -> dict[str, Any]:
    """Build the public ``/input-result`` JSON response payload for ``slot``."""
    record = slot._input_results.get(request_id)
    pending_request = slot.pending_request
    if record is None:
        restoration_pending = bool(slot.restoration and not slot.restoration["ready"])
        available = (
            slot._slot_phase == SlotLifecycle.OPEN
            and not restoration_pending
            and pending_request is not None
            and pending_request.get("id") == request_id
            and pending_request.get("type") == "input_request"
        )
        effective_record = {
            "request_id": request_id,
            "instance_id": slot.instance_id,
            "reset_generation": slot.reset_generation,
            "status": "available" if available else "unknown",
        }
    else:
        effective_record = dict(record)
    extra = {}
    if effective_record.get("masked") and effective_record.get("input_nonce"):
        extra["attempt_matches"] = bool(
            attempt_id
            and secrets.compare_digest(
                str(attempt_id).encode("utf-8"),
                str(effective_record.get("attempt_id") or "").encode("utf-8"),
            )
        )
    result = dict(
        public_input_record(effective_record), current_instance_id=slot.instance_id,
        current_reset_generation=slot.reset_generation, **extra,
        success=effective_record["status"] == "resolved",
    )
    if archived:
        result["reservation_ended"] = True
    return result


def classify_slot_request_kind(slot: Any, route: str, body: Mapping[str, Any] | None=None, *, read: bool=False) -> str:
    """Classify an incoming slot request as ``'read'``, ``'replay'``, or ``'mutation'``."""
    payload = body or {}
    if read or route in {"/command-result", "/visual-history"}:
        return "read"
    fence = slot._generation_fence
    if route in {"/event", "/request", "/reset"} and "_shim_instance" in payload:
        shim_reason = slot._shim_transport.check(route, payload)
        if shim_reason in {
            "duplicate_shim_position", "expired_shim_position", "stale_screenshot_position",
            "retired_shim_instance",
        }:
            return "replay"
        fence_source = getattr(fence, "source", None)
        if (
            route == "/reset"
            and fence_source
            and all(
                payload.get(key) == fence_source.get(key)
                for key in ("_shim_instance", "_source_id", "_source_seq", "_source_lane")
            )
        ):
            return "replay"
    nonce = payload.get("nonce")
    if route == "/command" and isinstance(nonce, str):
        if (
            payload.get("name") == "act"
            and (nonce in slot._act_transactions or nonce in slot._offloaded_transaction_nonces)
        ) or (payload.get("name") != "act" and nonce in slot._recent_command_nonces):
            return "replay"
    if route == "/act" and payload.get("type") == "input":
        req_id = payload.get("request_id")
        if isinstance(req_id, str) and req_id in slot._input_results:
            return "replay"
    if route == "/event":
        restore_id = payload.get("restore_id")
        fence_load_event = getattr(fence, "load_event", None)
        if (
            isinstance(restore_id, str)
            and payload.get("type") == "game_resumed"
            and (
                restore_id in slot._seen_restorations
                or restore_id in slot._restoration_invalidations
                or restore_id == (fence_load_event or {}).get("restore_id")
            )
        ):
            return "replay"
        pos_src = payload.get("_source_id")
        pos_seq = payload.get("_source_seq")
        if isinstance(pos_src, str) and type(pos_seq) is int:
            if (pos_src, pos_seq) in slot._delivered_source_events:
                return "replay"
    if route == "/reset" and payload.get("origin") == "client":
        request_id = payload.get("request_id")
        fence_reset_id = fence.record.get("reset_request_id") if fence is not None else None
        if isinstance(request_id, str) and (
            request_id in slot._client_reset_receipts
            or (fence is not None and request_id == fence_reset_id)
        ):
            return "replay"
    return "mutation"


# ---------------------------------------------------------------------------
# 7. Transport health/retry decisions & /state + /screen response projections
# ---------------------------------------------------------------------------


def validate_and_merge_transport_report(report: Mapping[str, Any], current_transport: Mapping[str, Any], *, shim_check_reason: str | None, now_wall: float) -> tuple[str, dict[str, Any]]:
    """Validate a shim ``/transport`` report and return ``(mode, merged_or_reply)``."""
    if shim_check_reason == "retired_shim_instance":
        return "ignored_retired", {"status": "ignored", "reason": shim_check_reason}
    if shim_check_reason == "stale_transport_report":
        return "ignored_stale", {"ignored_reason": shim_check_reason}
    if shim_check_reason:
        raise ReservationError(
            400 if shim_check_reason.startswith("invalid") else 409,
            shim_check_reason,
        )
    if not isinstance(report.get("state"), str) or report["state"] not in TRANSPORT_HEALTH:
        raise ValueError("Invalid transport state")
    if report.get("state") == "suspended" and not report.get("suspension_id"):
        raise ValueError("Missing suspension_id")
    if "suspension_id" in report and not isinstance(report["suspension_id"], str):
        raise ValueError("Invalid suspension_id")
    if "retryable" in report and not isinstance(report["retryable"], bool):
        raise ValueError("Invalid retryable flag")
    if "head_age" in report and (
        type(report["head_age"]) not in (int, float)
        or not 0 <= report["head_age"] < float("inf")
    ):
        raise ValueError("Invalid delivery head age")
    if "last_result" in report and report["last_result"] not in {
        "busy", "no_response", "server_error", "rejected", "worker_error",
    }:
        raise ValueError("Invalid delivery result class")
    if "rejected_gap_count" in report and (
        type(report["rejected_gap_count"]) is not int
        or report["rejected_gap_count"] < 0
    ):
        raise ValueError("Invalid rejected gap count")

    rejected_gap_count = max(
        current_transport.get("rejected_gap_count", 0), report.get("rejected_gap_count", 0),
    )
    retry = (
        current_transport.get("retry_requested", False)
        if report.get("suspension_id") == current_transport.get("suspension_id")
        else False
    )
    merged = {
        key: report[key]
        for key in (
            "state", "suspension_id", "source_id", "source_seq", "event_type", "attempts", "reason",
            "retryable", "head_age", "last_result", "report_seq",
        )
        if key in report
    }
    merged.update(retry_requested=retry, updated_at=now_wall)
    if rejected_gap_count:
        merged["rejected_gap_count"] = rejected_gap_count
    return "updated", merged


def project_transport_status(slot: Any, *, now_mono: float) -> dict[str, Any]:
    """Project combined shim transport, journal backlog, durability writer, and fence status."""
    result = dict(slot.transport)
    journal_attempt = slot._journal_attempt
    since = journal_attempt.get("failure_since")
    result["journal"] = dict(
        {key: value for key, value in journal_attempt.items() if not key.startswith("_")},
        event_backlog=len(slot._transaction_event_backlog),
        snapshot_backlog=len(slot._transaction_snapshot_backlog),
    )
    writer = dict(slot._durability.status())
    result["journal"]["writer"] = writer
    generation_fence = slot._generation_fence
    if generation_fence is not None:
        age = now_mono - generation_fence.started
        result["journal"]["generation_fence"] = dict(
            live=slot.reset_generation, target=generation_fence.record["reset_generation"],
            pending=True, durable=generation_fence.durable,
            transition_state=generation_fence.state,
        )
        if generation_fence.state == "faulted":
            result.update(
                state="suspended", reason="generation_transition_failed", retryable=False,
                suspension_id="generation:" + str(generation_fence.record["reset_generation"]),
            )
            result["journal"]["generation_fence"].update(
                error=generation_fence.publication_error,
                failures=generation_fence.publication_failures,
                remediation="Restart the bridge to recover the durable generation record.",
            )
            return result
        if result.get("state") != "suspended":
            result.update(
                state="degraded" if age >= 10 else "retrying",
                reason="generation_commit_pending",
                retryable=True,
            )
        return result
    if since is not None and result.get("state") != "suspended":
        result.update(
            state=(
                "degraded"
                if now_mono - journal_attempt["_failure_started"] >= 10.0
                else "retrying"
            ),
            reason="event_journal_unavailable",
            retryable=True,
        )
    elif (
        writer["pending"]
        and (writer["error"] or writer["age"] >= 10)
        and result.get("state") != "suspended"
    ):
        # Ordinary writes are healthy. A long-running write is observable
        # even when the OS has not returned an error yet.
        result.update(
            state="degraded" if writer["age"] >= 10 else "retrying",
            reason="event_journal_unavailable",
            retryable=True,
        )
        if writer["error"] and writer["error"] != "Journal write will be retried":
            result["journal"].setdefault("error", writer["error"])
    return result


def decide_retry_transport(slot: Any, suspension_id: str, *, now_mono: float) -> tuple[bool, dict[str, Any]]:
    """Decide and apply ``retry_transport`` on ``slot``."""
    projected_status = project_transport_status(slot, now_mono=now_mono)
    if (
        projected_status.get("reason") == "generation_transition_failed"
        and projected_status.get("suspension_id") == suspension_id
    ):
        return {
            "success": False, "error": "transport_requires_restart",
            "transport": dict(projected_status),
        }
    raw_transport = slot.transport
    if (
        raw_transport.get("state") != "suspended"
        or raw_transport.get("suspension_id") != suspension_id
    ):
        return {"success": False, "error": "transport_suspension_changed"}
    if not raw_transport.get("retryable", True):
        return {
            "success": False, "error": "transport_requires_restart", "transport": dict(raw_transport),
        }
    raw_transport["retry_requested"] = True
    return {
        "accepted": True, "confirmed": False, "suspension_id": suspension_id,
        "message": "Receipt delivery retry requested; no game action was replayed.",
    }


def truncate_state_transcript_response(result: dict[str, Any], events: Sequence[dict[str, Any]], *, since: int, max_bytes: int) -> dict[str, Any]:
    """Enforce the full-read ``/state`` transcript byte budget off the state lock.

    Mutates the freshly assembled ``result`` response dictionary in place when
    truncation applies and returns ``result``.
    """
    if since <= 0 and events:
        # Sized off the state lock, like the response serialization.
        kept = len(events)
        size = 0
        for index in range(len(events) - 1, -1, -1):
            size += len(json.dumps(events[index], default=str))
            if size > max_bytes:
                kept = len(events) - 1 - index
                break
        if kept < len(events):
            result["transcript"] = list(events[len(events) - kept :])
            result["transcript_truncated"] = len(events) - kept
            # For this read the first kept row is the floor, so a full
            # re-read reports the rows it skipped as the usual gap.
            first = result["transcript"][0] if kept else None
            result["transcript_floor"] = (
                int(first.get("_seq") or 0)
                if first
                else int(events[-1].get("_seq") or 0) + 1
            )
            if result["transcript_floor_reason"] == "reset":
                result["transcript_floor_reason"] = "trim"
    return result


def project_archived_state_response(state: dict[str, Any]) -> dict[str, Any]:
    """Sanitize a ``/state`` response read from an archived slot."""
    projected = dict(state)
    projected.update(
        status="ended", reservation_ended=True, screen=None, pending_request=None,
        has_pending_action=False, has_pending_command=False, pending_command_count=0,
        restoration=None, custom_commands=[], game_state={},
    )
    return projected


def project_screen_response(slot: Any, *, archived: bool=False) -> dict[str, Any]:
    """Build the ``/screen`` JSON response payload for ``slot``."""
    restoration_pending = bool(slot.restoration and not slot.restoration["ready"])
    if archived or restoration_pending:
        return {"screen": None}
    result = {"screen": copy.deepcopy(slot.current_screen)}
    if slot._snapshot_texts is not None:
        result["snapshot_texts"] = list(slot._snapshot_texts)
        # The texts belong to this game_state; a reader pairs them
        # with controls from the same observation only.
        seq = (slot.current_game_state or {}).get("_seq")
        if type(seq) is int:
            result["snapshot_texts_seq"] = seq
    return result
