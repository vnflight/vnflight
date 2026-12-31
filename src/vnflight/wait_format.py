"""Wait-result data assembly and text/JSON rendering."""

from __future__ import annotations

from .presentation import (
    presentation_snapshot,
    copy_presentation,
    copy_visual_view,
    append_story_part,
    public_story_rows,
    story_section,
    auto_skipped_line,
    user_choice_line,
    stat_delta_line,
)
from typing import Any
from .input_contract import (
    input_request_finished,
    public_input_record,
)
from .render_text import (
    display_number,
    render_game_label,
    render_game_text,
    render_speaker,
)
from .format_primitives import (
    tool_ref,
    _display_text,
    _story_echo_key,
)
from .interaction_format import (
    _attach_anomaly_note,
)
from .surface_format import (
    _auto_skipped_disabled_choices,
    _build_pending,
    _stat_value_text,
    _is_pending_input_prompt_echo,
    _attach_input_controls,
    _attach_playback_status,
    _json_button_summary,
    _prompt_echo,
    format_pending_text,
    hidden_menu_note,
    PresentedSurface,
    format_categorized_buttons,
    _quiet_button_categories,
    _inventory_unchanged_snapshot,
    _inventory_status_labels,
)

# ---------------------------------------------------------------------------
# Wait result: raw events -> structured data
# ---------------------------------------------------------------------------

def _delivery_gap_text(event: dict) -> str:
    count = event.get("count", 1)
    count = count if type(count) is int and count > 0 else 1
    if event.get("reason") == "unserializable_payload":
        return f"[vnflight: transcript gap; {count} observation(s) could not be encoded for delivery.]"
    if event.get("reason") == "critical_queue_full":
        return (f"[vnflight: delivery gap; {count} lifecycle delivery attempt(s) could not be queued, "
                "including retries of the same report. "
                "Affected operations may have applied; inspect their state before repeating them.]")
    if event.get("reason") == "delivery_unconfirmed":
        return (f"[vnflight: transcript gap; delivery of {count} story line(s) could not be "
                "confirmed after repeated bridge server errors; those lines may be unavailable.]")
    reason = {"delivery_rejected": "bridge rejected delivery",
              "fast_skip": "game's fast skip passed them",
              "ordered_worker_error": "delivery worker could not process the observation",
              "queue_full": "story queue was full",
              "runtime_restart": "game restarted before they were delivered"}.get(
                  event.get("reason"), "delivery failed")
    return f"[vnflight: transcript gap; {count} story line(s) unavailable because the {reason}.]"


def _without_late(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "late_delivery"}


def _late_delivery_item(late_rows: list[dict]) -> dict | None:
    """Rows the bridge received after later rows from their source: told by
    the normal rules in one marked block, never as this result's own story
    or change. Inside the block they are in story order, as in transcript."""
    from .client import story_ordered
    late_rows = story_ordered(late_rows)
    told = _format_wait_text_core(build_wait_data([_without_late(row) for row in late_rows]))
    lines = [told[key] for key in ("text", "status")
             if isinstance(told.get(key), str) and told[key] != "(no new events)"]
    if not lines:
        return None
    after = ("after the game restarted"
             if all(row.get("late_delivery") == "restart" for row in late_rows)
             else "after a connection problem")
    first = late_rows[0]
    item = {"text": "\n".join([f"(arrived late {after}:)"] + lines),
            "reason": "late_delivery", "count": len(late_rows)}
    if isinstance(first.get("_source_id"), str) and type(first.get("_source_seq")) is int:
        item["_occurrence_id"] = f"late:{first['_source_id']}:{first['_source_seq']}"
    elif type(first.get("_seq")) is int:
        item["_bridge_seq"] = first["_seq"]
    return item


# Lifecycle facts and ending events, delivered as rows in story order.
LIFECYCLE_ROW_TYPES = frozenset({
    "game_resumed", "left_to_title", "gameplay_confirmed",
    "process_exiting", "process_gone", "reservation_ended",
})


ENDING_ROW_TYPE = "ending"


def _landing_line(line: dict) -> str:
    who = line.get('who') if isinstance(line.get('who'), str) and line.get('who') else None
    return '{}"{}"'.format(render_speaker(who) + ': ' if who else '', render_game_label(line['what']))


# The load notice; it ends with "]" or with the line the save opens on.
_LOAD_NOTICE = ('[Game loaded: the story above is from before the load and stays in {}; '
                'what follows is the loaded save.')


def _load_landing(event: dict) -> dict | None:
    """The line a load landed on ({who, what}), as its restored frame names it."""
    landed = event.get('landed_after')
    if isinstance(landed, dict) and isinstance(landed.get('what'), str) and landed['what']:
        return landed
    return None


def _load_landing_text(landed: dict, subject: str = 'It') -> str:
    # The restored frame's own line, re-shown by the engine: not new story,
    # so it is quoted here rather than delivered as a story row.
    return '{} opens on the line: {}]'.format(subject, _landing_line(landed))


def _merge_load_landing(story: list[dict], event: dict) -> dict | None:
    """Quote a load's landing (its load_ready row) in that load's notice.

    The notice row comes first, at the load's start; the landing arrives
    with the restored frame. When the notice is in the same read, its text
    gains the quote. Otherwise (a reader took the notice earlier) the
    landing is returned as its own short notice.
    """
    landed = _load_landing(event)
    if landed is None:
        return None
    restore_id = event.get('restore_id')
    for item in reversed(story):
        if (item.get('source') == 'timeline_boundary' and restore_id
                and item.get('_restore_id') == restore_id):
            if not item.get('_landed_line'):
                item['text'] = _LOAD_NOTICE.format(tool_ref('transcript')) + ' ' + _load_landing_text(landed)
                item['_landed_line'] = True
            return None
    return {'type': 'narration', 'source': 'timeline_boundary', '_landed_line': True,
            'text': '[' + _load_landing_text(landed, 'The loaded save')}


def _timeline_boundary_text(event: dict, *, adjacent_landing: str = "") -> str | None:
    """Wait and transcript readers see the same lifecycle and ending rows,
    rendered once. gameplay_confirmed is a consumer signal with no line."""
    etype = event.get('type')
    if etype == 'game_resumed':
        landed = event.get('landed_after')
        if event.get('reason') == 'rollback' and isinstance(landed, dict) and isinstance(landed.get('what'), str):
            # The shim names the row the restored step published (a say line,
            # a terminal row), or, on a step that showed only a decision, the
            # row before it; it names nothing when it cannot tell. Context
            # either side: the row shown before it, and the row that followed
            # it before the rewind (the next one the game shows).
            before, after = (landed.get(key) if isinstance(landed.get(key), dict)
                             and isinstance(landed[key].get('what'), str) else None
                             for key in ('before', 'after'))
            if before is None and after is None:
                if adjacent_landing:
                    return '[Game rolled back to the story line {}.]'.format(adjacent_landing)
                return '[Game rolled back; the last line shown where it landed: {}]'.format(_landing_line(landed))
            lines = ['[Game rolled back. The last lines shown, > where it landed{}:]'.format(
                '; the line after it was shown before the rewind' if after is not None else '')]
            if before is not None:
                lines.append('  ' + _landing_line(before))
            if adjacent_landing == "below":
                return '\n'.join(lines)  # The actual story row carries the marker and following quote.
            lines.append('> ' + ('(story line {})'.format(adjacent_landing) if adjacent_landing else _landing_line(landed)))
            if after is not None:
                lines.append('  ' + _landing_line(after))
            return '\n'.join(lines)
        return {
            # Every load keeps the earlier story in the transcript, a load
            # command included. The line the loaded save opens on comes with
            # its restored frame (load_ready), quoted where both are read.
            'load': _LOAD_NOTICE.format(tool_ref('transcript')) + ']',
            'rollback': '[Game rolled back: the following scene resumes an earlier point in the story.]',
        }.get(event.get('reason'))
    if etype == 'ending':
        if event.get('basis') == 'adapter':
            label = event.get('label') or event.get('node')
            return '[Ending reached{}.]'.format(': ' + render_game_label(label) if label else '')
        return '[Ending reached (inferred: the game returned to its title after play).]'
    if etype == 'left_to_title':
        if event.get('caused_by') == 'agent':
            return '[Returned to the title (your Main Menu action).]'
        return '[Returned to the title.]'
    if etype == 'process_exiting':
        return '[Game closing ({}).]'.format(render_game_label(event.get('reason') or 'exit'))
    if etype == 'process_gone':
        return '[Game process gone ({}).]'.format(render_game_label(event.get('reason') or 'exit'))
    if etype == 'reservation_ended':
        process = event.get('process') or 'unconfirmed'
        return ('[Reservation ended; game exit unconfirmed.]' if process == 'unconfirmed'
                else '[Reservation ended; game {}.]'.format(render_game_label(process)))
    return None


def _lifecycle_entry(event: dict) -> dict:
    """Public, per-result record of a delivered lifecycle or ending row."""
    entry = {key: event[key] for key in (
        "type", "reason", "basis", "node", "label", "caused_by", "process", "timeline_serial",
        "instance_id", "reset_generation")
        if event.get(key) is not None}
    if type(event.get("_seq")) is int:
        entry["seq"] = event["_seq"]
    return entry


def _append_story_occurrence(story: list[dict], item: dict, event: dict) -> None:
    """Apply only explicit native extension links, never textual overlap."""
    if event.get('_visual_content_tokens'):
        item['_visual_content_tokens'] = list(event['_visual_content_tokens'])
    story_id, parent = event.get("story_id"), event.get("extends")
    if story_id:
        item["_story_id"] = story_id
        item.setdefault("_occurrence_id", "story:" + story_id)
    if event.get("mode"):
        item["_mode"] = event["mode"]
    if "text_prefix" in event or "text_suffix" in event:
        item["_text_decoration"] = tuple(_display_text(event.get(key, ""))
                                         for key in ("text_prefix", "text_suffix"))
    if parent:
        item["_extends"] = parent
        if isinstance(event.get("append_text"), str):
            item["_append_text"] = _display_text(event["append_text"])
    append_story_part(story, item)


def _append_stat_delta_row(story: list[dict], deltas: list[dict],
                           occurrence_prefix: str | None, bridge_seq: Any) -> None:
    """Place one stats_update's numeric deltas where it happened.

    A human sees the HUD number change between two lines, so the change is
    told there. Changes with no story between them read as one change: they
    merge into the previous row, and a net zero leaves nothing to tell.
    """
    if not deltas:
        return
    previous = story[-1] if story and story[-1].get("type") == "stat_delta" else None
    if previous is None:
        row: dict[str, Any] = {"type": "stat_delta", "source": "stat_delta", "deltas": []}
        if occurrence_prefix:
            row["_occurrence_id"] = occurrence_prefix + ":stats"
        if type(bridge_seq) is int:
            row["_bridge_seq"] = bridge_seq
        story.append(row)
    else:
        row = previous
        if occurrence_prefix:
            row["_occurrence_ids"] = (
                row.get("_occurrence_ids")
                or ([row["_occurrence_id"]] if row.get("_occurrence_id") else [])
            ) + [occurrence_prefix + ":stats"]
    merged = {d["stat"]: d["delta"] for d in row["deltas"]}
    for d in deltas:
        merged[d["stat"]] = merged.get(d["stat"], 0) + d["delta"]
    row["deltas"] = [{"stat": name, "delta": delta} for name, delta in merged.items() if delta]
    if not row["deltas"]:
        story.pop()
        return
    row["text"] = stat_delta_line(row["deltas"], protect_text=False)


def build_wait_data(events: list[dict], pending: dict | None = None,
                    stream_closed: bool = False) -> dict:
    """Build structured wait data from raw bridge events.

    This is the canonical intermediate format -- formatters consume
    this to produce output for different targets.
    """
    if input_request_finished(pending, events):
        pending = None
    elif pending:
        pending = public_input_record(pending)
    story: list[dict] = []
    delivery_gaps: list[dict] = []
    status: dict[str, list] = {"stats": [], "auto_skipped": [], "resolved": []}
    buttons: list[dict] = []
    # Wording cannot distinguish a menu caption from genuine narration.
    # Retain story events; format_pending_text deduplicates only explicit
    # caption rows against story already rendered in the same response.
    inventory_events: list[dict] = []
    command_results: list[dict] = []
    control_notices: list[dict] = []
    endings: list[dict] = []
    lifecycle_rows: list[dict] = []

    landing_notices = []
    late_rows: list[dict] = []
    for ev in events:
        etype = ev.get("type", "")
        if ev.get("late_delivery") and etype != "delivery_gap":
            # Overtaken by later rows: told in its own block below, never as
            # this result's story or change; transcript has it in story order.
            late_rows.append(ev)
            continue
        if ev.get("replay") is True:
            pass  # a gallery replay is not the playthrough's history
        elif etype == ENDING_ROW_TYPE:
            endings.append(_lifecycle_entry(ev))
        elif etype in LIFECYCLE_ROW_TYPES:
            lifecycle_rows.append(_lifecycle_entry(ev))
        notice = _control_notice_text(ev)
        if notice:
            control_notices.append(dict(type=etype, text=notice,
                                        _bridge_seq=ev.get("_seq"),
                                        request_id=ev.get("request_id") or ev.get("new_req_id")))
        if etype == "command_result" and ev.get("late_command_result"):
            # Confirmation evidence travels with the row: a late hook success
            # proves submission only with an executed confirm click.
            command_results.append({key: ev[key] for key in (
                "command", "nonce", "success", "error", "reason", "slot", "name",
                "outcome_unconfirmed", "click_executed", "handled",
                "auto_confirm_skipped") if key in ev})
        source_id = ev.get("_source_id")
        source_seq = ev.get("_source_seq")
        bridge_seq = ev.get("_seq")
        occurrence_prefix = None
        if ev.get("event_gap") and isinstance(ev.get("_occurrence_id"), str):
            # A notice the client made names its own occurrence (client_notice).
            occurrence_prefix = ev["_occurrence_id"]
        elif type(source_seq) is int:
            occurrence_prefix = (
                f"source:{source_id}:{source_seq}"
                if isinstance(source_id, str) and source_id
                else f"source:{source_seq}"
            )
        elif type(bridge_seq) is int:
            occurrence_prefix = f"bridge:{bridge_seq}"

        boundary = _timeline_boundary_text(ev)
        if boundary:
            item = {"type": "narration", "source": "timeline_boundary",
                    "text": boundary}
            if isinstance(ev.get("landed_after"), dict):
                item["_landed_line"] = True
                if ev.get("reason") == "rollback":
                    landing_notices.append((len(story), item, ev))
            if etype == "game_resumed" and ev.get("reason") == "load" and ev.get("restore_id"):
                item["_restore_id"] = ev["restore_id"]  # Its load_ready row adds the landing.
            if occurrence_prefix:
                item["_occurrence_id"] = occurrence_prefix + ":" + str(ev.get('reason') or etype)
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            if type(ev.get("timeline_serial")) is int:
                # The timeline this notice starts: images captured in it
                # come after the notice (visual_history).
                item["_timeline_serial"] = ev["timeline_serial"]
            story.append(item)
        elif etype == "load_ready":
            item = _merge_load_landing(story, ev)
            if item is not None:
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":landing"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)
        elif etype == "delivery_gap":
            item = {"text": _delivery_gap_text(ev), "reason": ev.get("reason"),
                    "count": ev.get("count", 1)}
            if occurrence_prefix:
                item["_occurrence_id"] = occurrence_prefix
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            delivery_gaps.append(item)
        elif etype == "dialogue":
            who = ev.get("character") or ev.get("who") or "Narrator"
            text = _display_text(ev.get("text") or ev.get("what", ""))
            user = ev.get("user_initiated", False)
            item = {"type": "dialogue", "character": who, "text": text,
                    **({"user": True} if user else {})}
            delivery_id = ev.get("overlay_delivery_id")
            if type(delivery_id) is int:
                item["overlay_delivery_id"] = delivery_id
                item["passive_overlay_snapshot"] = True
                item["_occurrence_id"] = f"overlay:{delivery_id}"
            if occurrence_prefix:
                item.setdefault("_occurrence_id", occurrence_prefix)
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            _append_story_occurrence(story, item, ev)

        elif etype in ("narration", "text_overlay", "notification"):
            text = _display_text(ev.get("text", ""))
            if text.strip():
                item = {"type": "narration", "text": text}
                if etype == "notification":
                    item.update(source="notification", text="[Notification] " + text)
                elif etype == "text_overlay" or ev.get("source") in ("adapter", "vnflight"):
                    item["_non_story_feedback"] = True
                delivery_id = ev.get("overlay_delivery_id")
                if type(delivery_id) is int:
                    item["overlay_delivery_id"] = delivery_id
                    item["passive_overlay_snapshot"] = True
                    item["_occurrence_id"] = f"overlay:{delivery_id}"
                if occurrence_prefix:
                    item.setdefault("_occurrence_id", occurrence_prefix)
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                _append_story_occurrence(story, item, ev)

        elif etype == "stats_update":
            if ev.get("post_terminal"):
                # Ren'Py reset its store on the return to the menu: every
                # stat "changed" back to its default.  The bridge tagged the
                # event; rendering the phantom deltas reads as an unearned
                # end-of-run reset (the same false report the game_state
                # freeze exists to prevent).
                continue
            changed = ev.get("changed", {})
            previous = ev.get("previous", {})
            removed = set(ev.get("removed") or [])
            full_stats = ev.get("stats")
            if (
                isinstance(full_stats, dict)
                and full_stats.get("_suppress_brief")
            ):
                # A game can retire its compact progress surface at a story
                # boundary. Suppress only keys removed by that teardown;
                # semantic Act 3 evidence/resource changes remain visible.
                teardown_names = removed | {
                    key for key in changed if key not in full_stats
                }
                changed = {
                    key: value for key, value in changed.items()
                    if key not in teardown_names
                }
                previous = {
                    key: value for key, value in previous.items()
                    if key in changed
                }
                removed = set()
                if not changed:
                    continue
            event_deltas: list[dict] = []
            for k, v in changed.items():
                if k.startswith("_"):
                    continue
                entry: dict[str, Any] = {"stat": k, "value": v}
                if (
                    k in removed
                    or (isinstance(full_stats, dict) and k not in full_stats)
                    or (
                        not isinstance(full_stats, dict)
                        and k in previous
                        and previous[k] is not None
                        and v is None
                    )
                ):
                    # Null is a valid stat value. Explicit removal provenance
                    # (or absence from the accompanying full map) is what
                    # distinguishes a deleted key.
                    entry["delta"] = "removed"
                elif k in previous:
                    old = previous[k]
                    if not isinstance(v, bool) and not isinstance(old, bool):
                        try:
                            entry["delta"] = v - old
                        except (TypeError, ValueError):
                            pass
                status["stats"].append(entry)
                delta = entry.get("delta")
                if isinstance(delta, (int, float)) and not isinstance(delta, bool) and delta:
                    event_deltas.append({"stat": k, "delta": delta})
            _append_stat_delta_row(story, event_deltas, occurrence_prefix, bridge_seq)

        elif etype == "auto_skipped":
            label = ev.get("label", ev.get("text", ""))
            if label:
                status["auto_skipped"].append(label)
                # Told where it happened: after the narration that led to it
                # and before the reply (agents read the answer first).
                item = {"type": "narration", "source": "auto_skipped", "label": label,
                        "text": auto_skipped_line(label, protect_text=False)}
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":auto_skipped"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)
                disabled = _auto_skipped_disabled_choices(ev)
                if disabled:
                    status.setdefault("auto_skipped_details", []).append({
                        "label": label, "disabled_choices": disabled,
                    })

        elif etype in ("request_resolved", "user_choice"):
            if etype == "user_choice":
                chosen, by = ev.get("label", ""), "user"
            else:
                chosen = ev.get("value") or ev.get("chosen_label") or ev.get("label", ev.get("choice", ""))
                by = ev.get("by", "agent")
            if chosen and chosen != "__aborted__":
                # __aborted__ is the engine's flow change, not a pick; text
                # never told it, and JSON must not either.
                status["resolved"].append({"label": chosen, "by": by})
            if chosen and by == "user":
                # A human pick renders where it happened, before its own
                # consequences, as the transcript shows it.
                item = {"type": "narration", "source": "user_choice", "label": chosen,
                        "text": user_choice_line(chosen, protect_text=False)}
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":user_choice"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)

        elif etype == "choice_resolved" and ev.get("resolved_by") == "other":
            # A timer, HUD control or game code ended the menu.
            status["resolved"].append({"label": "", "by": "other"})

        elif etype == "anomaly":
            kind = ev.get("kind", "unknown")
            details = ev.get("details")
            if not isinstance(details, dict):
                details = {}
            msg = ev.get("message", details.get("message", ""))
            # Anomalies go to status, not story — they're diagnostic noise.
            status.setdefault("anomalies", []).append("%s: %s" % (kind, msg))

        elif etype == "screen_text":
            # Modal screen text (dialog/confirm popups) — surface as narration.
            delivery_ids = ev.get("overlay_delivery_ids") or []
            for index, t in enumerate(ev.get("texts", [])):
                t = _display_text(t).strip()
                if t:
                    item = {"type": "narration", "text": t,
                            "source": "screen_text"}
                    if ev.get('_visual_content_tokens'):
                        item['_visual_content_tokens'] = list(ev['_visual_content_tokens'])
                    if ev.get("screens"):
                        item["_screen_tags"] = list(ev["screens"])
                    if ev.get("passive_overlay_snapshot"):
                        item["passive_overlay_snapshot"] = True
                    if index < len(delivery_ids):
                        item["overlay_delivery_id"] = delivery_ids[index]
                        item["_occurrence_id"] = (
                            f"overlay:{delivery_ids[index]}")
                    elif occurrence_prefix:
                        item["_occurrence_id"] = (
                            f"{occurrence_prefix}:row:{index}")
                    if type(bridge_seq) is int:
                        item["_bridge_seq"] = bridge_seq
                    story.append(item)

        elif etype == "inventory_update":
            if not ev.get("post_terminal"):
                inventory_events.append(ev)

    # A single wait can contain several updates for the same stat.  Report the
    # final value and net numeric delta once; rendering every intermediate
    # sample makes ordinary progress look like duplicated state.
    if status["stats"]:
        coalesced: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for entry in status["stats"]:
            name = entry["stat"]
            if name not in coalesced:
                coalesced[name] = dict(entry)
                order.append(name)
                continue
            merged = coalesced[name]
            merged["value"] = entry.get("value")
            old_delta = merged.get("delta")
            new_delta = entry.get("delta")
            if (
                isinstance(old_delta, (int, float))
                and isinstance(new_delta, (int, float))
            ):
                merged["delta"] = old_delta + new_delta
            elif new_delta == "removed":
                merged["delta"] = new_delta
            else:
                # A missing original baseline or a re-add/retype breaks the
                # numeric chain. Later samples cannot establish a net delta
                # from the start of this wait.
                merged.pop("delta", None)
        status["stats"] = [coalesced[name] for name in order]

    if inventory_events:
        status["inventory"] = _inventory_status_labels(inventory_events)
        if _inventory_unchanged_snapshot(inventory_events):
            status["inventory_current"] = True

    # Strip empty status sections.
    status = {k: v for k, v in status.items() if v}
    if "inventory" not in status:
        # A flag about an empty snapshot is no output: as the only key it read
        # as an unread delta and refused the next act (gate q, 6.99 quit).
        status.pop("inventory_current", None)

    late_item = _late_delivery_item(late_rows) if late_rows else None
    if late_item:
        delivery_gaps.append(late_item)

    # Keep every delivered occurrence. Shorten only the notice that would
    # quote the same speaker and line directly beside the actual story.
    def quotes(row, line):
        return (isinstance(line, dict) and row.get("type") in ("dialogue", "narration")
                # Passive terminal rows survive the modal screen-text filter.
                and (not row.get("source") or row.get("passive_overlay_snapshot"))
                and row.get("text") == line.get("what")
                and (row.get("character") or None) == (line.get("who") or None))

    for index, item, event in landing_notices:
        if index >= len(story) or story[index] is not item:
            continue
        landed = event["landed_after"]
        # The last unread line before a rewind can also be the notice's
        # optional following line. Keep the actual occurrence in order.
        if index and quotes(story[index - 1], landed.get("after")):
            event = dict(event, landed_after=dict(landed, after=None))
            item["text"] = _timeline_boundary_text(event)
        for neighbor, direction in ((index + 1, "below"), (index - 1, "above")):
            if not 0 <= neighbor < len(story):
                continue
            if quotes(story[neighbor], landed):
                item["text"] = _timeline_boundary_text(event, adjacent_landing=direction)
                after = event["landed_after"].get("after")
                following = isinstance(after, dict) and isinstance(after.get("what"), str)
                if direction == "below" and (following or isinstance(landed.get("before"), dict)
                                             and isinstance(landed["before"].get("what"), str)):
                    # Keep this row's occurrence, speaker and pictures. An
                    # empty following quote still marks the landing itself.
                    row = story[neighbor]
                    row["_rollback_following"] = _landing_line(after) if following else ""
                    # Composition rebuilds extended lines from their atoms.
                    if row.get("_story_parts"):
                        row["_story_parts"][-1]["_rollback_following"] = row["_rollback_following"]
                break
    out: dict[str, Any] = {"story": story}
    if command_results:
        out["command_results"] = command_results
    if control_notices:
        out["control_notices"] = control_notices
    if delivery_gaps:
        out["delivery_gaps"] = delivery_gaps
    if status:
        out["status"] = status
    if pending:
        out["pending"] = _build_pending(pending)
        out["_pending_raw"] = pending
    if buttons:
        out["buttons"] = buttons
    if endings:
        out["endings"] = endings
    if lifecycle_rows:
        out["lifecycle"] = lifecycle_rows
    if stream_closed:
        out["stream_closed"] = True
    if not out.get("story") and not out.get("pending") and not out.get("buttons"):
        pass  # Empty result -- caller decides what to show.
    return out


# ---------------------------------------------------------------------------
# Text formatting (for agents and CLI)
# ---------------------------------------------------------------------------

# Row types whose rendering wait already decides (build_wait_data or the
# composed wait). Any other type is unknown here and counts as visible.
_RENDER_DECIDED_ROW_TYPES = frozenset({
    "narration", "dialogue", "auto_skipped", "screen_text", "text_overlay", "notification",
    "stats_update", "inventory_update", "delivery_gap", "anomaly", "command_result",
    "choice_resolved", "request_resolved", "user_choice", ENDING_ROW_TYPE,
    "screen_content", "choice_request", "input_request",
    "game_state", "screenshot", "mod_loaded", "context", "pause",
    "nvl_clear", "nvl_show", "nvl_hide", "observation_started", "observation_progress",
    "scene", "show", "hide", "game_started", "progress_change",
    "choice_withdrawn", "input_resolved", "input_blocked",
}) | LIFECYCLE_ROW_TYPES


# Delivery data beside the rendered lines, not lines the reader sees.
_RENDER_DATA_KEYS = frozenset({"controls", "lifecycle", "endings", "command_results", "delivery_gaps"})


def row_rendered_for_reader(event) -> bool:
    """True when wait would show this undelivered row to the reader.

    The one rule for whether a row must be read before a later decision:
    decided by rendering the row exactly as wait does, so it cannot drift
    from the formatter (a delivery gap's note counts; a stats baseline
    without changes, rendered as nothing, does not). Passive overlay text
    arrives as screen_content and is told by the composed wait. Decisions
    are fenced by their callers. Unknown row types count as visible.
    """
    if not isinstance(event, dict):
        return True
    etype = event.get("type")
    if etype == "screen_content":
        return bool(event.get("passive_overlay_delta"))
    if etype in ("choice_request", "input_request"):
        return False
    try:
        out = format_wait_text(build_wait_data([dict(event)], None, False), fmt="text")
    except Exception:
        return True
    if any(value and not (key == "text" and value == "(no new events)")
           for key, value in out.items()
           if not key.startswith("_") and key not in _RENDER_DATA_KEYS):
        return True
    return etype not in _RENDER_DECIDED_ROW_TYPES


WITHHELD_ROWS_KEY = "_withheld_screen_rows"


def _without_prompt_echo(data):
    """A called page can publish both its expansion and the full page.

    Prefer the page (heading first) for a trailing delta from that same
    prompt. Leave earlier story, other screens and passive deliveries alone.
    """
    story = data.get("story") or []
    texts = data.get("_screen_texts")
    if not story or not texts or story[-1].get("source") != "screen_text":
        return story
    owners = data.get("_screen_text_owners")
    if not owners:
        prompts = data.get("_live_prompt_screens") or ()
        if len(prompts) != 1:
            return story
        owners = [prompts[0]] * len(texts)
    # Consume each matching widget at most once, in display order.
    end = len(story)
    for owner, text in reversed(list(zip(owners, texts))):
        row = story[end - 1]
        if (row.get("source") != "screen_text" or row.get("passive_overlay_snapshot")
                or row.get("_visual_content_tokens") or row.get("overlay_delivery_id")):
            break
        if owner and row.get("_screen_tags") == [owner] and row.get("text") == _display_text(text).strip():
            end -= 1
            if end == 0:
                break
    return story[:end]


def format_wait_text(
    data: dict, fmt: str = "text", *, anomalies: str = "errors",
) -> dict:
    """Render wait data, attaching any agent-visible anomaly note.

    See ``anomaly_display_lines`` for what *anomalies* selects.
    """
    surface = PresentedSurface(data)
    projected = dict(data, pending=surface.pending, _button_categories=surface.categories)
    if data.get("story"):
        projected["story"] = _without_prompt_echo(data)
    result = _attach_playback_status(_attach_anomaly_note(
        _format_wait_text_core(projected, fmt, surface), data, anomalies), data, fmt)
    if isinstance(result, dict):
        withheld = (data.get("story") or [])[len(projected.get("story") or []):]
        if fmt == "json" and withheld:
            # Shown as the screen, not as story: story once that screen closes.
            result[WITHHELD_ROWS_KEY] = withheld
        # Delivery, not state: the rows THIS result carried.
        for key in ("endings", "lifecycle"):
            if data.get(key):
                result[key] = list(data[key])
    if result or fmt == 'json':
        result['controls'] = surface.controls_for(result)
    if data.get("delivery_gaps"):
        result["delivery_gaps"] = list(data["delivery_gaps"])
        result["delivery_note"] = "\n".join(row["text"] for row in data["delivery_gaps"])
        if result.get("text") == "(no new events)":
            # The late block is the news; the sentinel only means "nothing".
            del result["text"]
    if data.get("command_results"):
        result["command_results"] = list(data["command_results"])
        note = "\n".join(_late_command_result_text(row) for row in data["command_results"]
                         if _late_command_result_shown(row))
        if note:
            result["command_result_note"] = note
    if data.get("control_notices"):
        result["control_notices"] = list(data["control_notices"])
        result["control_notice"] = "\n".join(row["text"] for row in data["control_notices"])
    copy_visual_view(result, data)
    return _attach_input_controls(result, data)


RELEASED_TIMER_RAN_OUT = "[Timed choice] The game timer ran out after you released it."


def _control_notice_text(event: dict) -> str | None:
    if event.get("type") == "timed_choice_elapsed":
        if event.get("released"):
            return RELEASED_TIMER_RAN_OUT
        if event.get("answer_pending") is True:
            # The answer arrived but was still in vnflight's highlight delay.
            return ("[Timed choice] The game timer ran out after your answer arrived, before it "
                    "was applied; the game took its timeout path.")
        return "[Timed choice] The game timer ran out before an answer arrived."
    if event.get("type") == "external_timeout":
        return ("[Waiting for agent] No action arrived before the request timeout. "
                "Human input remains disabled. Choose from the current controls, or "
                "explicitly enable allow_user_override to hand control back.")
    if event.get("type") == "choices_filtered":
        return "[Choices updated] Hidden choices were removed. Use the current numbered controls."
    return None


def _late_command_result_shown(row: dict) -> bool:
    """A late confirm probe that found nothing to click told the agent nothing.

    It succeeded only as a no-op, so it proves neither submission nor a
    problem ("[Late result] Confirmation of your input … succeeded"
    after the story had moved on). The row stays as hook evidence.
    """
    return not (row.get("command") == "after_input_text" and row.get("success") is True
                and row.get("auto_confirm_skipped") and row.get("click_executed") is not True)


def _late_command_result_text(row: dict) -> str:
    identity = render_game_label(row.get("command") or "command")
    if row.get("command") == "after_input_text":
        # The hook's nonce told the agent nothing; its own typed text does
        # ("I couldn't tell which input that late result referred to").
        identity = ("Confirmation of your input “" + render_game_text(row["_input_text"]) + "”"
                    if isinstance(row.get("_input_text"), str)
                    else "Confirmation of an earlier input")
    elif row.get("nonce"):
        identity += " (" + render_game_label(row["nonce"]) + ")"
    if row.get("outcome_unconfirmed") is True and row.get("success") is not True:
        return ("[Late result] " + identity + " ended with its outcome unconfirmed: "
                + render_game_text(row.get("error") or row.get("reason") or "see result")
                + " Do not repeat it blindly.")
    if row.get("success") is True:
        return "[Late result] " + identity + " succeeded" + (
            "; save slot: " + render_game_label(row["slot"]) if row.get("command") == "save" and row.get("slot") else "") + "."
    return "[Late result] " + identity + " failed: " + render_game_text(row.get("error") or row.get("reason") or "see result")


def _format_wait_text_core(data: dict, fmt: str = "text", surface=None) -> dict:
    """Format structured wait data.

    fmt:
      "text"  — separate keys: text, status, pending, buttons (default)
      "json"  — structured dicts (topics, choices as lists)
      "quiet" — same as text but suppresses navigation/info/stats
    """
    if fmt == "json":
        return _format_wait_json(data, surface)

    quiet = fmt == "quiet"
    out: dict[str, Any] = {}

    # Pending metadata.
    pending = data.get("pending")

    # Story text.  When an overlay is active and current overlay text is
    # available, drop historical screen_text events for that overlay; the
    # current screen snapshot is more authoritative and avoids modal repeats.
    story = data.get("story", [])
    story_seen_lines: set[str] = set()
    rendered_story_lines: set[str] = set()
    story_seen_occurrences: set[str] = set()
    story_seen_delivery_ids: set[int] = set()
    stat_rows: list[dict] = []
    if story:
        lines = []
        render_sections = []
        skip_screen_text_story = bool(
            data.get("_overlay_active") and data.get("_screen_texts"))
        panel_lines = {line.strip() for text in data.get("_screen_texts") or () for line in str(text).splitlines()}
        for item in story:
            if (
                skip_screen_text_story
                and item.get("source") == "screen_text"
                and not item.get("passive_overlay_snapshot")
                # A closed page's text is not in the open panel.
                and (not item.get("_screen_tags")
                     or all(line.strip() in panel_lines for line in str(item.get("text") or "").splitlines()))
            ):
                continue
            if _prompt_echo(item, pending):
                continue
            itype = item.get("type", "")
            if itype == "stat_delta":
                # Placed after the loop: only story gives a delta a position.
                if not quiet and item.get("deltas"):
                    lines.append(None)
                    render_sections.append(story_section(item))
                    stat_rows.append(item)
                continue
            section = story_section(item) if itype in {"dialogue", "narration", "anomaly"} else None
            line = section["text"] if section is not None else None
            delivery_id = item.get("overlay_delivery_id")
            identified_overlay = (
                item.get("passive_overlay_snapshot")
                and type(delivery_id) is int
            )
            occurrence_id = item.get("_occurrence_id")
            occurrence_ids = item.get("_occurrence_ids") or ([occurrence_id] if isinstance(occurrence_id, str) else [])
            identified_occurrence = bool(occurrence_ids)
            append_line = False
            if line and identified_overlay:
                if delivery_id not in story_seen_delivery_ids:
                    story_seen_delivery_ids.add(delivery_id)
                    append_line = True
            elif line and identified_occurrence:
                if any(identity not in story_seen_occurrences for identity in occurrence_ids):
                    story_seen_occurrences.update(occurrence_ids)
                    append_line = True
            elif line and line not in story_seen_lines:
                story_seen_lines.add(line)
                append_line = True
            if append_line:
                lines.append(line)
                # Screen echoes are textual; story delivery is occurrence-based.
                # Keep these independent so repeated dialogue is still delivered.
                rendered_story_lines.update(story_section(item, protect_text=False)["text"].splitlines())
                render_sections.append(section)
        if any(line is not None for line in lines):
            lines = [line if line is not None else section["text"]
                     for line, section in zip(lines, render_sections)]
        else:
            # No story: the status line tells the change, as it always did.
            lines, render_sections, stat_rows = [], [], []
        if lines:
            out["text"] = "\n".join(lines)
            # Handlers merge promoted waits using this exact occurrence plan.
            # Older shims still fall back to the aggregate text reconstruction.
            out["_story_render_sections"] = render_sections

    # Status text (suppressed in quiet mode).
    if not quiet:
        status = data.get("status", {})
        if status:
            status_lines = []
            # Stats updates are diagnostics. The current state footer already
            # carries player-facing stats, so keep them in the status channel
            # rather than as raw story/event lines.
            if status.get("stats"):
                parts = []
                # A delta told in the story is not told again here; the
                # line keeps the current value.
                told_inline = {d["stat"] for row in stat_rows for d in row["deltas"]}
                for stat in status["stats"]:
                    if not isinstance(stat, dict):
                        continue
                    name = stat.get("stat")
                    if not name:
                        continue
                    value = stat.get("value")
                    delta = stat.get("delta")
                    if isinstance(delta, (int, float)) and delta and name not in told_inline:
                        parts.append(f"{render_game_label(name)}: {_stat_value_text(value)} ({display_number(delta, signed=True)})")
                    elif delta == "removed":
                        # A stat the game stopped publishing is an absence, not
                        # an event: the agent sees it gone from the footer.
                        # "removed"/"no longer shown" read as facts about the
                        # world (Echoes' marcus_location). JSON keeps it.
                        continue
                    else:
                        parts.append(f"{render_game_label(name)}: {_stat_value_text(value)}")
                if parts:
                    status_lines.append("(stats updated: " + ", ".join(parts) + ")")
            for detail in status.get("auto_skipped_details", []):
                status_lines.append(f"(unavailable alternatives for {render_game_label(detail['label'])})")
                status_lines.extend(
                    f"  [unavailable] {render_game_label(label)}"
                    for label in _auto_skipped_disabled_choices(detail)
                )
            for r in status.get("resolved", []):
                label = r["label"]
                if label == "__aborted__":
                    continue  # Engine flow change — not a real choice.
                if r.get("by") == "other":
                    status_lines.append("[menu ended without a pick]")
                    continue
                if r.get("by") == "user":
                    continue  # In story order.
                status_lines.append(f"[chose] {render_game_label(label)}")
            if status.get("inventory"):
                status_lines.append(("[inventory] " if status.get("inventory_current") else "[inventory updated] ") + ", ".join(render_game_label(item) for item in status["inventory"]))
            if status_lines:
                out["status"] = "\n".join(status_lines)

    # Pending and buttons — handle overlay detection.
    btns = data.get("buttons", [])
    overlay_active = data.get("_overlay_active", False)

    # An input screen is often itself modal. The overlay replaces choices,
    # not its own editable prompt; state and wait must expose the same input.
    if pending and (not overlay_active or pending.get("type") == "input"):
        seen_texts = {
            _story_echo_key(item.get("text"))
            for item in data.get("story") or []
            if isinstance(item, dict)
            and item.get("type") in ("narration", "dialogue")
            and str(item.get("text") or "").strip()
        }
        out["pending"] = format_pending_text(pending, seen_texts=seen_texts)
        out["_pending_raw"] = data.get("_pending_raw")
        if isinstance(presentation_snapshot(data), dict):
            copy_presentation(out, data)

    # Overlay screen texts (e.g. journal content, character stats).
    screen_texts = data.get("_screen_texts")
    if screen_texts:
        unique_screen_texts = []
        seen_screen_texts: set[str] = set()
        # A screen that only repeats narration of this result is left out
        # whole; one that also shows other rows keeps every row (a stock row
        # equal to a story line is still in the stock). The shim
        # sends one entry per Text widget, so the owning screen decides; an
        # entry list without owners is one screen.
        owners = data.get("_screen_text_owners")
        if not (isinstance(owners, list) and len(owners) == len(screen_texts)):
            owners = [None] * len(screen_texts)
        screen_lines: dict[Any, list[str]] = {}
        for owner, text in zip(owners, screen_texts):
            if not _is_pending_input_prompt_echo(text, pending):
                screen_lines.setdefault(owner, []).extend(
                    line for line in str(text).splitlines() if line.strip())
        told_screens = {owner for owner, lines in screen_lines.items()
                        if lines and all(line in rendered_story_lines for line in lines)}
        for owner, text in zip(owners, screen_texts):
            if _is_pending_input_prompt_echo(text, pending) or owner in told_screens:
                continue
            text = _display_text(str(text)).strip()
            if not text:
                continue
            if text not in seen_screen_texts:
                seen_screen_texts.add(text)
                unique_screen_texts.append(render_game_text(text))
        if unique_screen_texts:
            out["screen_text"] = "\n".join(unique_screen_texts)
            if out.get("_story_render_sections"):
                # A render plan owns both story channels. Keep the current
                # modal body in that plan when narration also arrived.
                out["_story_render_sections"].append({
                    "channel": "screen_text", "text": out["screen_text"],
                })

    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note

    if btns:
        out["_buttons_raw"] = btns
        if 'buttons' in surface.visible_sections():
            cats = _quiet_button_categories(surface.buttons, fmt)
            formatted = format_categorized_buttons(
                cats, data.get("_button_categories"))
            if formatted:
                out["buttons"] = formatted
            out["_buttons_categorized"] = cats

    if data.get("stream_closed"):
        out["stream_closed"] = True
        if data.get("process"):
            out["process"] = data["process"]
    footer = data.get("_footer")
    if footer and isinstance(footer, str):
        out["_footer"] = footer
    if not out:
        out["text"] = "(no new events)"
    return out


def _format_wait_json(data: dict, surface=None) -> dict:
    """Format wait data as structured JSON (no text rendering)."""
    surface = surface or PresentedSurface(data)
    out: dict[str, Any] = {}

    # JSON tells stat changes once, structured, in status.stats.
    pending = data.get("pending")
    story = [row for row in data.get("story", [])
             if row.get("type") != "stat_delta" and not _prompt_echo(row, pending)]
    if story:
        out["story"] = public_story_rows(story)
        out["_story_rows"] = story

    status = data.get("status", {})
    if status:
        out["status"] = status

    if pending:
        out["pending"] = pending
        out["_pending_raw"] = data.get("_pending_raw")

    # The open panel or page body, as state JSON carries it.
    captions = [text for text in data.get("_screen_texts") or ()
                if not _is_pending_input_prompt_echo(text, pending)]
    if captions:
        out["screen_text"] = captions

    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note

    btns = data.get("buttons", [])
    if btns:
        out["_buttons_raw"] = btns
        if surface.buttons:
            # Keep JSON's residual category summaries, including information
            # that pending.actions deliberately omits. PresentedSurface has
            # already removed the controls listed in that pending block.
            out["buttons"] = _json_button_summary(surface.buttons)
            out["_buttons_categorized"] = surface.buttons

    if data.get("stream_closed"):
        out["stream_closed"] = True
        if data.get("process"):
            out["process"] = data["process"]
    return out
