"""Pure story-presentation planning for composed handler results.

Bridge sequence numbers define chronology. Occurrence and overlay-delivery
identities define ownership. Keeping those rules here prevents act settling,
ordinary waits, and passive-overlay look-ahead from growing separate merge
policies again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any
from .render_text import display_number, render_game_text, render_game_label, render_speaker


Section = dict[str, Any]
Identity = tuple[str, object]


def story_extension_delta(old, new, prefix="", suffix=""):
    """Prove an append inside the engine's known text decoration."""
    if not old or not old.startswith(prefix) or not new.startswith(prefix):
        return None
    if suffix and (not old.endswith(suffix) or not new.endswith(suffix)):
        return None
    end = -len(suffix) if suffix else None
    old_body, new_body = old[len(prefix):end], new[len(prefix):end]
    return new_body[len(old_body):] if new_body.startswith(old_body) else None


def story_parts(row: Section) -> list[Section]:
    """Keep every native occurrence until composition and ordering are done."""
    return [dict(part) for part in row.get("_story_parts", [row])]


def _visible_story_part(part: Section) -> Section:
    row = dict(part)
    if row.get("_extends"):
        if isinstance(row.get("_append_text"), str) and not row.get("_edit_unverified"):
            row.update(text=row["_append_text"], continuation=True)
        else:
            row["replaces_previous"] = True
    if row.get("_story_id"):
        row["_story_parts"] = [dict(part)]
    return row


def _proven_extension(previous: Section | None, part: Section) -> str | None:
    """A link names a candidate parent; text and speaker must also agree."""
    if (previous is None or part.get("_edit_unverified") or not part.get("_extends")
            or previous.get("_story_id") != part["_extends"]):
        return None
    parent = story_parts(previous)[-1]
    same_speaker = (part.get("type") == parent.get("type")
                    and part.get("character") == parent.get("character"))
    nvl_omitted_speaker = (part.get("type") == "narration"
                          and parent.get("type") == "dialogue"
                          and part.get("_mode") == parent.get("_mode") == "nvl")
    if not (same_speaker or nvl_omitted_speaker):
        return None
    old, new = parent.get("text"), part.get("text")
    if not isinstance(old, str) or not old or not isinstance(new, str):
        return None
    decoration = part.get("_text_decoration", ("", ""))
    if decoration != parent.get("_text_decoration", ("", "")):
        return None
    proven = story_extension_delta(old, new, *decoration)
    delta = part.get("_append_text")
    return proven if not isinstance(delta, str) or delta == proven else None


def append_story_part(rows: list[Section], part: Section) -> None:
    """Fold only a proven adjacent edit, retaining every atomic occurrence."""
    previous = rows[-1] if rows else None
    delta = _proven_extension(previous, part)
    if delta is not None:
        row = dict(part)
        if "_rollback_following" in previous:
            row.setdefault("_rollback_following", previous["_rollback_following"])
        if row.get("type") == "narration" and previous.get("type") == "dialogue":
            row.update(type="dialogue", character=previous["character"])
        if previous.get("continuation"):
            row.update(text=previous["text"] + delta, continuation=True)
        parts = story_parts(previous) + [dict(part)]
        row["_story_parts"] = parts
        row["_occurrence_ids"] = [p["_occurrence_id"] for p in parts if p.get("_occurrence_id")]
        # The full line starts where its first occurrence did. Individual
        # positions remain in parts, allowing a later overlay to split it.
        if type(previous.get("_bridge_seq")) is int:
            row["_bridge_seq"] = previous["_bridge_seq"]
        rows[-1] = row
    else:
        if previous is not None and part.get("_extends") and previous.get("_story_id") == part["_extends"]:
            part = dict(part, _edit_unverified=True)
        rows.append(_visible_story_part(part))


def merge_story_rows(*groups: Iterable[Section]) -> list[Section]:
    atoms, seen = [], set()
    for group in groups:
        for row in group:
            for part in story_parts(row):
                identity = part.get("_occurrence_id")
                if identity is None and type(part.get("overlay_delivery_id")) is int:
                    identity = ("overlay", part["overlay_delivery_id"])
                if identity is not None:
                    if identity in seen:
                        continue
                    seen.add(identity)
                atoms.append(part)
    if atoms and all(type(part.get("_bridge_seq")) is int for part in atoms):
        atoms.sort(key=lambda part: part["_bridge_seq"])
    result = []
    for part in atoms:
        append_story_part(result, part)
    return result


def public_story_rows(rows: Iterable[Section]) -> list[Section]:
    return [{key: value for key, value in row.items() if not key.startswith("_")} for row in rows]


def continuation_text(text: str) -> str:
    """Add the edit marker without duplicating the story's leading space."""
    return "[continued]" + ("" if text[:1].isspace() else " ") + text


def auto_skipped_line(label: str, *, protect_text: bool = True) -> str:
    # The game offered nothing else; say so, or a line the character speaks
    # reads as chosen for the agent. Only the label is game text.
    return "(only option, taken automatically: {})".format(
        render_game_label(label) if protect_text else label)


def user_choice_line(label: str, *, protect_text: bool = True) -> str:
    # A human's pick; only the label is game text.
    return "[user chose] " + (render_game_label(label) if protect_text else label)


def stat_delta_line(deltas: Iterable[Section], *, protect_text: bool = True) -> str:
    # Where a HUD number changed in the story; only names are game text.
    return "(" + ", ".join(
        "{} {}".format(render_game_label(d["stat"]) if protect_text else d["stat"],
                       display_number(d["delta"], signed=True))
        for d in deltas) + ")"


def is_story_progress(row: Section) -> bool:
    # A HUD edit can produce text at a later source position while
    # leaving a rewind on exactly the same line.
    return (row.get("type") in ("dialogue", "narration")
            and row.get("source") in (None, "auto_skipped", "user_choice")
            and not row.get("_non_story_feedback") and not row.get("passive_overlay_snapshot"))


def story_section(row: Section, *, protect_text: bool = True) -> Section:
    marker = "[Notification] "
    if row.get("type") == "stat_delta" and isinstance(row.get("deltas"), list):
        text = stat_delta_line(row["deltas"], protect_text=protect_text)
    elif row.get("source") == "auto_skipped" and isinstance(row.get("label"), str):
        text = auto_skipped_line(row["label"], protect_text=protect_text)
    elif row.get("source") == "user_choice" and isinstance(row.get("label"), str):
        text = user_choice_line(row["label"], protect_text=protect_text)
    elif protect_text and row.get("source") == "notification" and row["text"].startswith(marker):
        # The marker is ours; only the notification body is game text.
        text = marker + render_game_text(row["text"][len(marker):])
    else:
        text = (row["text"] if not protect_text or row.get("source") == "timeline_boundary"
                else render_game_text(row["text"]))
    if row.get("continuation"):
        text = continuation_text(text)
    elif row.get("replaces_previous"):
        text = "[revised] " + text
    if row.get("type") == "dialogue":
        character = render_speaker(row["character"]) if protect_text else row["character"]
        text = ("[user] " if row.get("user") else "") + f"[{character}] {text}"
    if "_rollback_following" in row:
        text = "> " + text
        if row["_rollback_following"]:
            text += "\n  " + row["_rollback_following"]
    section = dict(channel="text", text=text)
    if is_story_progress(row):
        section["_story_progress"] = True
    if row.get("source") == "screen_text":
        # A panel/list row, not narration: the menu-caption echo rule
        # is about story lines only.
        section["panel_row"] = True
    if row.get('_visual_content_tokens'):
        section['_visual_content_tokens'] = list(row['_visual_content_tokens'])
    if row.get("passive_overlay_snapshot") and type(row.get("overlay_delivery_id")) is int:
        section["delivery_ids"] = [row["overlay_delivery_id"]]
    elif row.get("_occurrence_ids") or row.get("_occurrence_id"):
        section["occurrence_ids"] = row.get("_occurrence_ids") or [row["_occurrence_id"]]
    if type(row.get("_bridge_seq")) is int:
        section["_bridge_seq"] = row["_bridge_seq"]
    if row.get("source") == "timeline_boundary" and type(row.get("_timeline_serial")) is int:
        section["_timeline_boundary_serial"] = row["_timeline_serial"]
    if row.get("_story_parts"):
        section["_story_parts"] = story_parts(row)
    if row.get("source") == "auto_skipped" and isinstance(row.get("label"), str):
        # A composed act result can carry its story only as these sections;
        # the auto-taken record must still find the take there.
        section["auto_taken_label"] = row["label"]
    return section


def _section_atoms(sections: Iterable[Section]) -> Iterable[Section]:
    for section in sections:
        if section.get("_story_parts"):
            for part in section["_story_parts"]:
                yield story_section(_visible_story_part(part))
        else:
            yield dict(section)


def _fold_story_sections(sections: Iterable[Section]) -> list[Section]:
    result = []
    for section in sections:
        parts = section.get("_story_parts")
        previous = result[-1].get("_story_parts") if result else None
        if parts and previous and parts[0].get("_extends") == previous[-1].get("_story_id"):
            rows = merge_story_rows(previous, parts)
            result[-1:] = [story_section(row) for row in rows]
        else:
            result.append(section)
    return result


def split_sections_at_sequence(sections: Iterable[Section], boundary: object):
    """Split at proven admission chronology, including parts of an extend."""
    if type(boundary) is not int:
        return [], list(sections)
    before, after = [], []
    for section in _section_atoms(sections):
        seq = section.get("_bridge_seq")
        target = before if type(boundary) is int and type(seq) is int and seq <= boundary else after
        target.append(section)
    return _fold_story_sections(before), _fold_story_sections(after)


def normalize_sections(value: object) -> list[Section]:
    """Validate private render sections without inventing provenance."""
    if not isinstance(value, list):
        return []
    normalized: list[Section] = []
    for raw in value:
        if (
            not isinstance(raw, dict)
            or raw.get("channel") not in ("text", "screen_text")
            or not isinstance(raw.get("text"), str)
            or not raw["text"].strip()
        ):
            continue
        section = dict(raw)
        ids = section.get("delivery_ids")
        if not (
            isinstance(ids, list)
            and len(ids) == 1
            and type(ids[0]) is int
        ):
            section.pop("delivery_ids", None)
        occurrences = section.get("occurrence_ids")
        if not (
            isinstance(occurrences, list)
            and occurrences
            and all(isinstance(identity, str) for identity in occurrences)
            and len(set(occurrences)) == len(occurrences)
        ):
            section.pop("occurrence_ids", None)
        if type(section.get("_bridge_seq")) is not int:
            section.pop("_bridge_seq", None)
        normalized.append(section)
    return normalized


def section_identities(section: Section) -> set[Identity]:
    return {
        (kind, value)
        for kind, values in (
            ("delivery", section.get("delivery_ids", [])),
            ("occurrence", section.get("occurrence_ids", [])),
        )
        for value in values
    }


def merge_sections(
    groups: Iterable[Iterable[Section]],
    *,
    join_story_text: Callable[[str, str], str],
) -> list[Section]:
    """Merge sections once, deduplicating only explicit occurrences."""
    merged: list[Section] = []
    seen: set[Identity] = set()
    for group in groups:
        for raw in _section_atoms(group):
            section = dict(raw)
            identities = section_identities(section)
            if identities and identities.issubset(seen):
                continue
            seen.update(identities)
            text = str(section.get("text") or "").strip()
            channel = section.get("channel")
            if not text or channel not in ("text", "screen_text"):
                continue
            section["text"] = text
            if (
                merged
                and merged[-1]["channel"] == channel
                and not section_identities(merged[-1])
                and type(merged[-1].get("_bridge_seq")) is not int
                and not identities
                and type(section.get("_bridge_seq")) is not int
            ):
                if channel == "screen_text":
                    merged[-1]["text"] += "\n" + text
                else:
                    merged[-1]["text"] = join_story_text(
                        merged[-1]["text"], text)
            else:
                merged.append(section)
    if merged and all(type(item.get("_bridge_seq")) is int for item in merged):
        merged.sort(key=lambda item: item["_bridge_seq"])
    return _fold_story_sections(merged)


def merge_sections_by_bridge_sequence(
    sections: Iterable[Section],
    additions: Iterable[Section],
    *,
    join_story_text: Callable[[str, str], str],
) -> list[Section]:
    """Insert newly observed authoritative rows at their bridge position."""
    base = list(_section_atoms(merge_sections([sections], join_story_text=join_story_text)))
    incoming = list(_section_atoms(merge_sections([additions], join_story_text=join_story_text)))
    result = list(base)
    seen = {identity for section in base for identity in section_identities(section)}
    for section in incoming:
        identities = section_identities(section)
        if identities and identities.issubset(seen):
            continue
        bridge_seq = section.get("_bridge_seq")
        if type(bridge_seq) is not int:
            result.append(section)
        else:
            insert_at = len(result)
            for index, existing in enumerate(result):
                existing_seq = existing.get("_bridge_seq")
                if type(existing_seq) is int and existing_seq > bridge_seq:
                    insert_at = index
                    break
            result.insert(insert_at, section)
        seen.update(identities)
    return _fold_story_sections(result)


def render_sections(sections: Iterable[Section]) -> str:
    rendered = ""
    previous_channel = None
    for section in sections:
        if rendered:
            rendered += "\n" if section["channel"] == previous_channel else "\n\n"
        rendered += section["text"]
        previous_channel = section["channel"]
    return rendered


# ---------------------------------------------------------------------------
# Story text joining and shim source provenance
# ---------------------------------------------------------------------------

def _source_event_position(value: dict | None) -> tuple[str, int] | None:
    if not isinstance(value, dict):
        return None
    source_id = value.get("_source_id")
    source_seq = value.get("_source_seq")
    if isinstance(source_id, str) and source_id and type(source_seq) is int:
        return source_id, source_seq
    return None


def enrich_pending_auto_advancing(pending, state):
    """Only a current request's ordered native sample may replace its hint."""
    if not isinstance(pending, dict) or not isinstance(state, dict):
        return pending
    game = state.get("game_state") or {}
    current = state.get("pending_request") or {}
    if not isinstance(game, dict) or not isinstance(current, dict):
        return pending
    request_id = pending.get("id")
    if (not request_id or current.get("id") != request_id
            or game.get("_auto_advancing_request_id") != request_id
            or type(game.get("_auto_advancing")) is not bool):
        return pending
    position = _source_event_position(game)
    previous = pending.get("_auto_advancing_source")
    if position is None:
        return pending
    if previous is not None:
        if (not isinstance(previous, (list, tuple)) or len(previous) != 2
                or not isinstance(previous[0], str) or type(previous[1]) is not int
                or previous[0] != position[0] or previous[1] > position[1]):
            return pending
    result = dict(pending)
    result["_auto_advancing"] = game["_auto_advancing"]
    result["_auto_advancing_source"] = position
    return result


def _join_story_text(previous_text: str, new_text: str) -> str:
    """Join unidentified blocks; equal words do not prove equal occurrences.

    Identified story sections are deduplicated by occurrence in the caller.
    This fallback must preserve genuine repeated dialogue.
    """
    if not new_text:
        return previous_text
    if not previous_text:
        return new_text
    return previous_text + "\n" + new_text


# Snapshot and authority travel as one value through every render/merge path.
def presentation_value(data):
    if not isinstance(data, dict):
        return {}
    value = data.get("_presentation")
    if (isinstance(value, dict) and isinstance(value.get("snapshot"), dict)
            and isinstance(value.get("decision"), dict)):
        return value
    # Compatibility for saved render fixtures/older client checkpoints only.
    if "_actionable_snapshot" not in data and "_decision" not in data:
        return {}
    return {"snapshot": data.get("_actionable_snapshot"), "decision": data.get("_decision")}


def presentation_snapshot(data):
    return presentation_value(data).get("snapshot")


def presentation_decision(data):
    return presentation_value(data).get("decision")


def set_presentation(data, *, snapshot, decision, visual_view=None):
    """Install one complete capability; partial observations cannot bind acts."""
    clear_presentation(data)
    if isinstance(snapshot, dict) and isinstance(decision, dict):
        from copy import deepcopy
        data["_presentation"] = deepcopy(dict(snapshot=snapshot, decision=decision))
        if isinstance(visual_view, dict):
            data["_presentation"]["visual_view"] = deepcopy(visual_view)


def presentation_from_state(raw):
    from .client import actionable_state_snapshot
    data = {}
    set_presentation(data, snapshot=actionable_state_snapshot(raw), decision=raw.get("decision"))
    if data.get("_presentation"):
        view = (raw.get("game_state") or {}).get("visual_view")
        if isinstance(view, dict):
            data["_presentation"]["visual_view"] = dict(view)
    return presentation_value(data)


def copy_presentation(target, source):
    """Adopt *source*'s capability together with its binding evidence.

    The decision and the interaction rows that prove a numbered row's binding
    must come from one sample. In Slay the Princess a wait composed its menu from the
    event stream while the screen scrape still lagged; the decision was copied
    from /state but the rows stayed the stale scrape's, so the next act(3)
    had no evidence for an unchanged menu and refused it.
    """
    source = dict(source)
    value = dict(presentation_value(source))
    clear_presentation(target)
    set_presentation(target, snapshot=value.get("snapshot"), decision=value.get("decision"))
    if target.get("_presentation") and isinstance(value.get("visual_view"), dict):
        target["_presentation"]["visual_view"] = dict(value["visual_view"])
    copy_visual_view(target, source)
    if "_decision_interactions" in source:
        target["_decision_interactions"] = source["_decision_interactions"]


def clear_presentation(data):
    data.pop("_presentation", None)
    data.pop("_visual_view", None)
    data.pop("_actionable_snapshot", None)
    data.pop("_decision", None)


def copy_visual_view(target, source):
    """Observation provenance is not an action capability (e.g. a map panel)."""
    view = source.get("_visual_view") or presentation_value(source).get("visual_view")
    target.pop("_visual_view", None)
    if isinstance(view, dict):
        target["_visual_view"] = dict(view)


# ---------------------------------------------------------------------------
# Echo deduplication (display only)
# ---------------------------------------------------------------------------

_ECHO_DOUBLE_QUOTES = "\"“”«»"
_ECHO_SINGLE_QUOTES = "'‘’"


def _switch_on(name: str, default: str = "1") -> bool:
    import os
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


def dedupe_echoes_enabled() -> bool:
    """On unless the operator sets VNFLIGHT_DEDUPE_ECHOES=0 (owner, Nov 6 2026).

    Each rule also has its own switch: VNFLIGHT_DEDUPE_MENU_CAPTION is on by
    default; VNFLIGHT_DEDUPE_SPOKEN_CHOICE is off by default, because the
    spoken line confirms which choice registered (owner, Nov 6 2026).
    """
    return _switch_on("VNFLIGHT_DEDUPE_ECHOES")


# vnflight's own row markers and stage directions are never echoes.
_ECHO_MARKERS = ("[Notification]", "[continued]", "[revised]", "[chose]", "[you chose]", "[you entered", "[user]", "(")


def _echo_text(text: str) -> str:
    text = text.replace("''", "")                                  # '' as a quote (StP)
    text = "".join(ch for ch in text if ch not in _ECHO_DOUBLE_QUOTES)
    words = [word.strip(_ECHO_SINGLE_QUOTES) for word in text.split()]
    return " ".join(word for word in words if word)


def _label_key(label: str) -> str:
    """A choice label without its styling: bullet, '(Explore)'-style tag, quotes.

    Case and apostrophes inside words count ("It's" and "Its" differ).
    """
    import re
    text = re.sub(r"^[•*\-]\s*", "", label.strip())
    text = re.sub(r"^\([^)\n]{1,24}\)\s*", "", text)
    return _echo_text(text)


def _line_key(line: str) -> str | None:
    """A story line without its one speaker tag; None for marker rows."""
    import re
    text = line.strip()
    if text.lower().startswith(tuple(m.lower() for m in _ECHO_MARKERS)):
        return None
    text = re.sub(r"^\[[^\]\n]{1,60}\]\s+(?=\S)", "", text)
    return _echo_text(text)


def _is_phrase(key: str | None, words: int) -> bool:
    # Short lines ("No.", "Hm.", "Please.") repeat for effect and NPCs answer
    # with them; only a real phrase is treated as an echo.
    return bool(key) and len(key.split()) >= words and len(key) >= 8


def dedupe_echoed_lines(text: str, *, selected_label: str | None = None,
                        at_choice: bool = False) -> str:
    """Drop lines that only repeat what the agent was just shown.

    Two game habits, both drawn on screen for a human too:

    * the picked option is spoken as the first line after it ("Selected 2:
      "Okay." " or "Clicked ..." followed by "[You] Okay."): that first line
      is dropped when it says the same as ``selected_label``;
    * the last line before a menu is shown again as the menu's caption (Slay
      the Princess, seen in a test recording): at a choice, a last line identical to
      one of the two lines before it is dropped.

    Display only: data, transcripts and control matching keep every line.
    """
    if not text or not dedupe_echoes_enabled():
        return text
    lines = text.split("\n")
    story = [i for i, line in enumerate(lines) if line.strip()]
    drop = set()
    if selected_label and story and _switch_on("VNFLIGHT_DEDUPE_SPOKEN_CHOICE", "0"):
        first = story[0]
        key = _label_key(selected_label)
        if _is_phrase(key, 2) and _line_key(lines[first]) == key:
            drop.add(first)
    if at_choice and _switch_on("VNFLIGHT_DEDUPE_MENU_CAPTION"):
        kept = [i for i in story if i not in drop]
        if len(kept) >= 2:
            last = kept[-1]
            line = " ".join(lines[last].split())
            if (_is_phrase(_line_key(line), 4)
                    and any(" ".join(lines[i].split()) == line for i in kept[-3:-1])):
                drop.add(last)
    if not drop:
        return text
    out = []
    for i, line in enumerate(lines):
        if i in drop:
            continue
        if (not line.strip() and (i - 1) in drop
                and (not out or not out[-1].strip())):
            # The blank that separated a dropped line goes with it; every
            # other paragraph break stays as the game wrote it.
            continue
        out.append(line)
    # Trim an end only where its line was dropped.
    if story[-1] in drop:
        while out and not out[-1].strip():
            out.pop()
    if story[0] in drop:
        while out and not out[0].strip():
            out.pop(0)
    return "\n".join(out)
