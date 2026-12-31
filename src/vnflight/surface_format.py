"""Shared pending-decision, button, surface, modal, and inventory formatting helpers."""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List
from .lifecycle import (
    item_is_default_focus_chrome,
    item_is_disabled,
)
from .input_contract import public_input_record
from .render_text import (
    display_number,
    label_row_lines,
    render_game_fields,
    render_game_label,
)
from .format_primitives import (
    _TEXT_INTERFACE,
    tool_ref,
    _control_operation_metadata,
    _control_description_suffix,
    choice_line_suffix,
    _display_text,
    _story_echo_key,
    _normalize_input_prompt,
    _interaction_is_story_choice_candidate,
    _button_category_value,
    _button_display_label,
    _mark_disabled,
    _normalize_label,
)
from .interaction_format import (
    act_call,
    category_hint,
    get_category_meta,
    _categorize_button,
    _with_interaction_display_indices,
    _apply_display_index_offset,
    _normalize_interaction_disabled,
    _number_control_rows,
    _numbered_category,
    _ordered_categories,
    _with_display_indices,
)

def _auto_skipped_disabled_choices(event: dict) -> list[str]:
    """Optional completion information, never selectable choice rows."""
    labels = event.get("disabled_choices")
    if not isinstance(labels, list):
        return []
    return [label for label in labels if isinstance(label, str) and label]


def choice_label_for_display(label: Any) -> str:
    """One presentation boundary for selectable choices, including blank rows."""
    text = str(label or "")
    # A label of only invisible characters displays as nothing.
    from .render_text import displays_nothing
    return "[unlabelled choice]" if displays_nothing(text) else text


def _build_pending(raw: dict) -> dict:
    """Convert raw pending request to structured format."""
    ptype = raw.get("type", "")
    if ptype in ("choice_request", "choices"):
        choices = raw.get("choices") or []
        full_items = raw.get("full_items") or []
        pending_choices = []
        # Build choice ID lookup from choices list (may have {id, label}
        # dicts set by the augmenter pipeline). Key by the ENABLED-choice
        # ordinal — the same basis as choice_idx below — so a disabled or
        # caption row in `choices` (synthesized pendings where
        # choices == full_items) can't shift ids onto the wrong option.
        choice_ids: dict[int, str] = {}
        _cid_ordinal = 0
        for ch in choices:
            if isinstance(ch, dict):
                if _is_suppressed_pending_choice(ch):
                    continue
                if item_is_disabled(ch) or ch.get("is_caption"):
                    continue
                _cid_ordinal += 1
                if ch.get("id"):
                    choice_ids[_cid_ordinal] = str(ch["id"])
            else:
                _cid_ordinal += 1  # plain string = enabled choice
        # Use full_items when available — it includes disabled/caption
        # entries that choices list may omit.
        source = full_items if full_items else choices
        for i, item in enumerate(source):
            if _is_suppressed_pending_choice(item):
                continue
            if isinstance(item, dict):
                label = item.get("label", str(item))
                is_disabled = item_is_disabled(item)
                is_caption = item.get("is_caption", False)
                annotation = item.get("annotation")
            else:
                # Simple string from choices list.
                label = str(item)
                is_disabled = False
                is_caption = False
                annotation = None
            # Skip disabled entries whose label is empty or only the
            # literal "(disabled)" — they carry no info. A disabled flag
            # comes from the shim or an adapter, never from the label.
            _stripped = (label or "").strip()
            if is_disabled and (not _stripped or _stripped == "(disabled)"):
                continue
            entry: dict[str, Any] = {"label": label if is_caption else choice_label_for_display(label)}
            if isinstance(item, dict):
                entry.update(_control_operation_metadata(item))
            # Captions are menu prompt text, not selectable options — the
            # shim excludes them from its enabled-only numeric map, so they
            # must not consume an agent-visible number here either (doing so
            # shifted every following choice/button off by one).
            entry["disabled"] = bool(is_disabled)
            if is_caption:
                entry["caption"] = True
            if annotation:
                entry["annotation"] = annotation
            pending_choices.append(entry)
        pending_choices = _number_control_rows((row, not row.get("caption")) for row in pending_choices)
        choice_idx = sum(row["index"] is not None for row in pending_choices)
        for row in pending_choices:
            cid = choice_ids.get(row["index"])
            if cid:
                row["id"] = cid
        result = {"type": "choice", "id": raw.get("id", ""),
                  "choices": pending_choices}
        interactions = raw.get("interactions")
        if isinstance(interactions, list):
            promoted_actions = _promoted_actions_from_interactions(
                interactions
            )
            interaction_actions = _interaction_actions_from_interactions(
                interactions,
                display_index_offset=choice_idx,
                extra_categories=raw.get("button_categories"),
            )
        else:
            promoted_actions = _promoted_actions_from_buttons(
                raw.get("promoted_buttons") or []
            )
            interaction_actions = []
        promoted_ids = {
            action.get("id")
            for action in promoted_actions
            if action.get("id") is not None
        }
        promoted_labels = {
            str(action.get("label") or "").strip()
            for action in promoted_actions
            if str(action.get("label") or "").strip()
        }
        for action in interaction_actions:
            action_id = action.get("id")
            label = str(action.get("label") or "").strip()
            if (
                (action_id is not None and action_id in promoted_ids)
                or (action_id is None and label in promoted_labels)
            ):
                continue
            if _repeats_pending_choice(action, pending_choices, enabled_rows=False):
                continue
            promoted_actions.append(action)
        if promoted_actions:
            result["actions"] = promoted_actions
        # Carry game-registered category metadata (headers / compact flags)
        # so the pending renderer can group trailing non-choice actions under
        # their category header the same way state()'s screen rendering does.
        button_categories = raw.get("button_categories")
        if isinstance(button_categories, dict) and button_categories:
            result["_button_categories"] = button_categories
        # Tag auto-advancing choices so agents know not to act.
        # The shim is authoritative here; a single visible choice can still
        # require manual action when auto-skip is paused or blocked.
        if raw.get("_auto_advancing"):
            result["auto_advancing"] = True
        return result
    elif ptype == "input_request":
        raw = public_input_record(raw)
        # Only the game's default is a default: text typed into the field is
        # not one. A numeric 0 is a real default.
        default = raw.get("default")
        if default is None:
            default = ""
        result = {"type": "input", "id": raw.get("id", ""),
                "prompt": _normalize_input_prompt(raw.get("prompt", "Enter text")),
                "default": default, "masked": raw.get("masked") is True}
        if raw.get("prompt_unverified") is True:
            result["prompt_unverified"] = True
        return result
    return {"type": ptype}


def _without_disabled_marker(label: Any) -> str:
    """A label without its trailing "(disabled)" marker (game- or ours)."""
    text = str(label or "").rstrip()
    if text.endswith("(disabled)"):
        text = text[:-len("(disabled)")].rstrip()
    return text


def _repeats_pending_choice(row: dict, pending_choices: list, *, enabled_rows: bool = True) -> bool:
    """A choices-category button that is one of the menu's own rows.

    A call-screen Return() button repeats its enabled, numbered choice; a
    disabled hint button (Roadwarden's greyed NVL row) repeats a disabled
    menu row and was listed again under a second CHOICE REQUIRED header
    A same-label button in another category is a real action, and
    a button matching a disabled row stays unless it is disabled too.
    """
    if (row.get("_category") or row.get("category")) != "choices":
        return False
    exact = str(row.get("label") or "").strip()
    unmarked = _without_disabled_marker(_button_display_label(row) or row.get("label")).strip()
    disabled = item_is_disabled(row)
    for choice in pending_choices or ():
        if not isinstance(choice, dict) or choice.get("caption"):
            continue
        if choice.get("disabled"):
            if disabled and unmarked and _without_disabled_marker(choice.get("label")).strip() == unmarked:
                return True
        elif (enabled_rows and exact and choice.get("index") is not None
              and str(choice.get("label") or "").strip() == exact):
            return True
    return False


def _promoted_actions_from_interactions(interactions: list) -> list[dict]:
    actions = []
    for interaction in interactions or []:
        if not isinstance(interaction, dict) or not interaction.get("promoted"):
            continue
        if _is_suppressed_pending_action(interaction):
            continue
        if item_is_default_focus_chrome(interaction):
            continue
        if item_is_disabled(interaction):
            continue
        label = _button_display_label(interaction)
        if not str(label).strip():
            continue
        action: dict[str, Any] = {"label": label}
        action.update(_control_operation_metadata(interaction))
        if interaction.get("annotation"):
            action["annotation"] = interaction["annotation"]
        if interaction.get("id") is not None:
            action["id"] = interaction["id"]
        actions.append(action)
    return actions


def _promoted_actions_from_buttons(buttons: list) -> list[dict]:
    actions = []
    for button in buttons or []:
        if not isinstance(button, dict):
            continue
        if _is_suppressed_pending_action(button):
            continue
        if item_is_default_focus_chrome(button):
            continue
        if item_is_disabled(button):
            continue
        label = _button_display_label(button)
        if not str(label).strip():
            continue
        action: dict[str, Any] = {"label": label}
        action.update(_control_operation_metadata(button))
        if button.get("annotation"):
            action["annotation"] = button["annotation"]
        if button.get("id") is not None:
            action["id"] = button["id"]
        actions.append(action)
    return actions


def _stat_value_text(value) -> str:
    """A stat's value: numbers without exponent form, text as game text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return display_number(value)
    return render_game_label(value)


def _no_enabled_choices_guidance(categories) -> str:
    """Point at the shown controls; mention load/rollback only when none exist.

    *categories* are the display categories of the enabled controls shown
    (None for an uncategorized story control).
    """
    if list(categories):
        # The shown controls speak for themselves (driver view, Nov 2 2026);
        # "dead end" on such screens alarmed agents in testing.
        return ""
    return ("No enabled choices are currently available. Use {} or {} if this is a dead end.".format(
        tool_ref("load", phrase=False), tool_ref("rewind", phrase=False)))


def _is_suppressed_pending_action(item: dict) -> bool:
    """Return True when a mod marked an auxiliary pending action as stale."""
    return bool(
        item.get("_suppress_pending_action")
        or item.get("suppress_pending_action")
    )


def _is_suppressed_pending_choice(item: Any) -> bool:
    """Return True when a mod marked a choice as a non-actionable container."""
    return isinstance(item, dict) and bool(
        item.get("_suppress_pending_choice")
        or item.get("suppress_pending_choice")
    )


def _screen_return_button_row(interaction: dict) -> dict:
    """A screen's own Return(value) button beside a menu (a HUD "Inventory").

    The shim types it ``choice``, but it is not one of the menu's rows; it
    stays live while the menu waits. Full state lists it under
    OTHER, so it keeps that category here and the same number.
    """
    if (interaction.get("type") == "choice" and interaction.get("source") == "button"
            and not interaction.get("category")):
        return dict(interaction, category="other")
    return interaction


def _interaction_actions_from_interactions(
    interactions: list,
    *,
    display_index_offset: int = 0,
    extra_categories: dict[str, dict] | None = None,
) -> list[dict]:
    """Return non-choice visible interactions as agent-facing actions.

    Disabled non-choice interactions are kept (tagged disabled) so the
    pending renderer can show them grouped under their category header the
    same way state() does (e.g. a quick-menu "Wait (disabled)").  They are
    never counted as actionable — see _has_actionable_wait_pending, which
    guards on item_is_disabled.
    """
    non_choice = [
        _screen_return_button_row(interaction)
        for interaction in interactions or []
        if (
            isinstance(interaction, dict)
            and (interaction.get("type") != "choice"
                 or not _interaction_is_story_choice_candidate(interaction))
            and not interaction.get("promoted")
            and not interaction.get("hidden")
            and not item_is_default_focus_chrome(interaction)
        )
    ]
    if not non_choice:
        return []
    buckets = _with_interaction_display_indices(non_choice, extra_categories)
    buckets = _apply_display_index_offset(buckets, display_index_offset)
    actions: list[dict] = []
    for category in _ordered_categories(buckets.keys(), extra_categories):
        if category == "info":
            continue
        for interaction in buckets.get(category) or []:
            label = (
                interaction.get("display_label")
                or interaction.get("label")
                or ""
            )
            if not str(label).strip():
                continue
            action: dict[str, Any] = {
                "label": label,
                "type": interaction.get("type", "other"),
                "category": category,
            }
            action.update(_control_operation_metadata(interaction))
            if interaction.get("display_index") is not None:
                action["index"] = interaction["display_index"]
            if interaction.get("id") is not None:
                action["id"] = interaction["id"]
            if interaction.get("annotation"):
                action["annotation"] = interaction["annotation"]
            if item_is_disabled(interaction):
                action["disabled"] = True
            actions.append(action)
    return actions


def pending_interaction_label(interaction: dict) -> str:
    """Match the label shown by a pending choice, including focus-list cleanup."""
    label = (_button_display_label(interaction)
             if interaction.get("source") in ("button", "screen")
             else interaction.get("display_label"))
    return choice_label_for_display(label)


def _pending_choice_id(interaction: dict):
    """Focus-list ids are private resolver keys. Never show them as numbers."""
    identity = interaction.get("id")
    if interaction.get("source") == "button" and str(identity).startswith("_focus_list:"):
        return None
    return identity


def _pending_from_choice_interactions(interactions: list[dict]) -> dict | None:
    """Build a choice pending block from live story-choice interactions."""
    items = []
    for itr in _normalize_interaction_disabled(interactions or []):
        if not _interaction_is_story_choice_candidate(itr):
            continue
        label = _button_display_label(itr)
        if not label:
            continue
        item: dict[str, Any] = {
            "label": label,
            "is_caption": bool(itr.get("caption")),
            "is_disabled": bool(
                itr.get("disabled") and not itr.get("caption")
            ),
        }
        item.update(_control_operation_metadata(itr))
        if itr.get("annotation"):
            item["annotation"] = itr["annotation"]
        interaction_id = _pending_choice_id(itr)
        if interaction_id is not None:
            item["id"] = interaction_id
        items.append(item)
    if not items:
        return None
    return {
        "type": "choice_request",
        "id": "",
        "choices": items,
        "full_items": items,
    }


def _is_pending_input_prompt_echo(text: Any, pending: dict | None) -> bool:
    """Return True when screen text duplicates the active input prompt."""
    if not pending or pending.get("type") not in ("input", "input_request"):
        return False
    prompt = _normalize_input_prompt(pending.get("prompt"))
    return _display_text(text).strip() == prompt.strip()


_NUMBER_ONLY_LABEL = re.compile(r"[-+]?[\d.,]+\s*(?:%|/\s*[\d.,]+)?")


# The screen, as one group. Every path that withholds, defers or retires a
# screen (unread story ahead of a decision, a composite command's action,
# a closed stream) removes these, never a hand-picked part of them.
#
# DECISION_FIELDS: the decision surface of composed data (build_state_data,
# a wait's data): the menu, the buttons and their interaction rows, inputs
# and the timer.
DECISION_FIELDS = ("pending", "_pending_raw", "buttons", "input_controls", "_interactions",
                   "_decision_interactions", "_button_categories", "_hidden_menu", "timed_choice",
                   "_sole_option_auto_advancing", "_text_follows", "_live_prompt_screens", "_ended_choice_request_id",
                   "_title_controls")


# BUTTON_BLOCK_FIELDS: what the renderer prints for the screen's buttons
# (and sections.present_sections folds): the block, its recorded rows, the
# numbered controls and the folded sections.
BUTTON_BLOCK_FIELDS = ("buttons", "_buttons_categorized", "controls", "closed_sections", "_closed_sections")


# SCREEN_FIELDS: everything the renderer adds to a reply for the screen:
# the button block, the menu, the screen's raw and interaction rows, the
# inputs with their guidance (a named bar's value), the decision's timer
# with its guidance and the status footer. The timer's pacing sentence is
# ``pacing_guidance`` only while it equals ``_timer_pacing``: any other
# pacing notice is not the screen's (presented_table.without_screen).
TIMER_FIELDS = ("timed_choice", "timer_guidance", "_timer_pacing")


SCREEN_FIELDS = BUTTON_BLOCK_FIELDS + ("pending", "_pending_raw", "_buttons_raw", "interactions", "choices",
                                       "_decision_interactions", "input_controls", "input_guidance",
                                       "_footer", "_status_line", "_stats_summary") + TIMER_FIELDS


def discovery_wait_suffix() -> str:
    return "; {} follows the game if it is still moving.".format(tool_ref("wait"))


def _attach_input_controls(result: dict, data: dict) -> dict:
    """Informational observations never enter the numbered control projection."""
    if "input_controls" not in data:
        return result
    result["input_controls"] = data.get("input_controls") or []
    rows = [row for row in result["input_controls"] if not row.get("operations")]
    # Unnamed keys, scroll bars and drop targets told agents nothing on every
    # response (every agent in one test run called the line noise); JSON keeps the rows.
    # A named bar can carry game state (a status meter), so its value stays.
    # A label that is only a number (the bar's own value text) names nothing.
    named = [row for row in rows if row.get("kind") == "bar" and not row.get("droppable")
             and row.get("destination") != "scroll"
             and isinstance(row.get("label"), str) and row["label"].strip().lower() not in ("", "bar")
             and not _NUMBER_ONLY_LABEL.fullmatch(row["label"].strip())]
    # Neighbouring bars an adapter grouped share one heading: "Skills: A 1/9, B 2/9".
    values, group = [], None
    for row in named:
        value = "%s %s/%s" % (render_game_label(row["label"]), row.get("value", "?"), row.get("range", "?"))
        heading = row.get("group_description") if isinstance(row.get("group_description"), str) else None
        if heading and heading == group:
            values[-1] += ", " + value
        else:
            values.append(render_game_label(heading) + ": " + value if heading else value)
        group = heading
    lines = []
    if values:
        lines.append("Bar values (not operable here): " + "; ".join(values) + ".")
    if rows and not (result.get("controls") or result.get("pending") or result.get("buttons")
                     or result.get("text") or result.get("screen_text") or result.get("story")):
        # Nothing operable and no story is shown: say why, so "vnflight
        # cannot press this" is not mistaken for a busy game. Ordinary
        # narration carries no controls and must not repeat this.
        counts = {}
        for row in rows:
            kind = ("drop target" if row.get("droppable") else
                    "scroll bar" if row.get("kind") == "bar" and row.get("destination") == "scroll"
                    else str(row.get("kind") or "input"))
            counts[kind] = counts.get(kind, 0) + 1
        lines.append("No control vnflight can operate is shown; this screen's inputs ("
                     + ", ".join("%d %s%s" % (count, kind, "" if count == 1 else "s")
                                 for kind, count in counts.items())
                     + ") are discovery only" + discovery_wait_suffix())
    if lines:
        # Keep discovery prose out of story/screen_text: settlement consumes
        # those channels before the final CLI/MCP renderer joins sections.
        result["input_guidance"] = "\n".join(lines)
    return result


def has_selectable_prompt_button(data: dict) -> bool:
    """A control belonging to the current modal or awaited screen."""
    screens = data.get("_live_prompt_screens") or ()
    decision_pause = (data.get("playback_status") or {}).get("pause_reason") == "decision_controls"
    for row in data.get("buttons") or ():
        if not isinstance(row, dict) or not row.get("label") or item_is_disabled(row) or row.get("_category") == "info":
            continue
        owner = row.get("screen")
        if owner in screens:
            return True
        if decision_pause and owner and owner != "quick_menu" and not item_is_default_focus_chrome(row):
            return True
    return False


def _has_actionable_buttons(data: dict) -> bool:
    from .lifecycle import has_actionable_screen_buttons
    buttons = data.get("buttons")
    return isinstance(buttons, list) and has_actionable_screen_buttons(dict(buttons=buttons))


def _attach_playback_status(result: dict, data: dict, fmt: str = "text", *, wall_clock: Any = None) -> dict:
    """Keep observed pacing separate from requested configuration and story."""
    if data.get("unread_story"):
        result["unread_story"] = True
        result["pacing_guidance"] = (
            "There is unread story. No decision is shown yet. Call {} "
            "to read it and receive any controls in order.".format(tool_ref("wait")))
        return result
    timed = data.get("timed_choice")
    if isinstance(timed, dict):
        timed = dict(timed)
        until = timed.pop("running_until", None)
        if (not timed.get("held") and isinstance(until, (int, float)) and not isinstance(until, bool)
                and isinstance(timed.get("remaining"), (int, float))):
            # A running timer (released, or real time) keeps counting down
            # after the game published this sample; say what is left now.
            now_wall = time.time() if wall_clock is None else wall_clock()
            timed["remaining"] = round(max(0.0, min(float(timed["remaining"]), until - now_wall)), 1)
        result["timed_choice"] = timed
        duration = ("a repeating game timer" if timed.get("countdown") else
                    "several game timers" if timed.get("remaining") is None else
                    "about {} seconds remaining".format(timed.get("remaining", "?")))
        outcomes = timed.get('outcomes')
        unknown = (isinstance(outcomes, list) and bool(outcomes)
                   and all(isinstance(row, dict) and row.get('kind') == 'game_defined' for row in outcomes))
        if unknown:
            # An unreadable game callback (a popup that hides itself through
            # Function, say) may end nothing: never state it as a deadline.
            left = ("" if timed.get("countdown") or timed.get("remaining") is None else
                    " with about {} seconds left".format(timed["remaining"]))
            subject = ("A game timer on this screen" if timed.get("timer_count", 1) == 1
                       else "Game timers on this screen")
            verb = "is" if subject.startswith("A ") else "are"
            result["pacing_guidance"] = (
                "{} {} paused{} while you decide, so take your time. "
                "Choose a control, or 'Let the time run out' to resume {}.".format(
                    subject, verb, left, "it" if verb == "is" else "them")
                if timed.get("held") and timed.get("mode") != "real_time" else
                "{} {} held{} until this decision is delivered to the agent; what it does is not known.".format(
                    subject, verb, left)
                if timed.get("held") else
                "{} {} running{}; what it does is not known.".format(subject, verb, left))
        else:
            result["pacing_guidance"] = (
                "This decision has {}. The timer is held until this decision is delivered to the agent.".format(duration)
                if timed.get("held") and timed.get("mode") == "real_time" else
                "This decision has {}. Timers are held; choose a control, or 'Let the time run out'.".format(duration)
                if timed.get("held") else
                "This decision has {}; the game timer is running.".format(duration))
        actions = []
        outcomes = timed.get('outcomes')
        for outcome in (outcomes if isinstance(outcomes, list) else [])[:8]:
            if not isinstance(outcome, dict):
                continue
            kind = outcome.get('kind')
            if kind in {'jump', 'call'} and isinstance(outcome.get('target'), str):
                description = outcome.get('description')
                actions.append(render_game_label(description) if isinstance(description, str) else
                               '{} to {}'.format(kind, render_game_label(outcome['target'])))
            elif kind == 'return':
                actions.append('return from the current interaction')
            elif kind == 'nonreturning':
                actions.append('continue with native timer actions')
            else:
                actions.append('game-defined action; no outcome inferred')
        if actions and not unknown:  # The pacing line already says it.
            # A game's description may already end its sentence.
            joined = '; '.join(actions)
            result['timer_guidance'] = 'Timer actions: ' + joined + ('' if joined.endswith(('.', '!', '?')) else '.')
        # The timer's sentence is part of the screen (SCREEN_FIELDS).
        result["_timer_pacing"] = result["pacing_guidance"]
        if (data.get("playback_status") or {}).get("pause_reason") != "fixed_rollback":
            return result
    status = data.get("playback_status")
    if not isinstance(status, dict):
        return result
    result["playback_status"] = dict(status)
    if status.get("pause_reason") == "fixed_rollback":
        if (data.get("pending") or {}).get("type") == "choice":
            # replay() returns only the recorded value and skips the game's
            # setup for that choice; acting on the choice runs it.
            result["pacing_guidance"] = (
                "This restored menu is in a fixed-rollback region: only its recorded "
                "answer can be chosen. Use {} on that choice to continue.".format(tool_ref("act")))
            return result
        result["pacing_guidance"] = (
            "This restored interaction is in a fixed-rollback region: its recorded "
            "answer cannot be changed. Use {} to follow the recorded continuation.".format(tool_ref("replay")))
        return result
    if status.get("pause_reason") == "decision_controls":
        if has_selectable_prompt_button(data) and not data.get("pending"):
            if fmt == "quiet" and not result.get("buttons"):
                result["pacing_guidance"] = "Read {} in text format to see this screen's controls.".format(
                    tool_ref("state"))
            else:
                result["pacing_guidance"] = "Choose one of this screen's controls with {}.".format(tool_ref("act"))
            return result
        result["pacing_guidance"] = (
            "This pause is held while a game decision or input form is open. "
            "Use the visible controls or answer the input prompt. You can also use "
            "{} to continue. Waiting alone will not advance the pause, but a "
            "game timer on screen may still run (only menus, called screens and "
            "input prompts hold timers).".format(tool_ref("advance")))
        return result
    if status.get("pause_reason") == "decision_unverified":
        result["pacing_guidance"] = (
            "This pause is held because the current controls could not be verified. "
            "Use {} to continue, or {} to inspect the screen.".format(
                tool_ref("advance"), tool_ref("state")))
        return result
    if status.get("pause_reason") == "dialogue_links":
        result["pacing_guidance"] = (
            "Choose a numbered link with {}, or continue without following a link "
            "with {}. Waiting alone keeps the line open.".format(
                tool_ref("act"), tool_ref("advance")))
        return result
    if status.get("pause_reason") == "held_for_advance":
        pending = data.get("pending") or {}
        returned = bool(status.get("rewind_returned"))
        screen = bool(status.get("called_screen")) or bool(pending.get("_screen_choices"))
        if returned:
            # The game's last rollback point runs straight back to this
            # interaction (Long Live the Queen's defeat page): "applied" alone
            # read as progress, and repeating it changed nothing. Whatever
            # waits here, rewinding again goes no further: said first.
            result["pacing_guidance"] = (
                "This rewind came back to where it started: the game's last rollback point leads "
                "straight back here, so rewinding again goes no further back. Use {} and {} to "
                "return to an earlier point, or continue from here.".format(
                    tool_ref("saves"), tool_ref("load")))
        elif pending.get("type") == "input":
            result["pacing_guidance"] = (
                "The restored input prompt is held for inspection. Use {} "
                "to answer it, then follow its confirmation guidance.".format(tool_ref("input_text")))
            return result
        elif screen:
            # A called screen (a game's own choice screen included) waits for
            # one of its controls; advance() cannot dismiss it.
            result["pacing_guidance"] = (
                "The restored screen is held for inspection. Use {} on one of its controls, or "
                "{} again to go further back.".format(tool_ref("act"), tool_ref("rewind")))
            return result
        elif pending.get("type") == "choice":
            result["pacing_guidance"] = (
                "The restored menu is held for inspection. Use {} on a visible choice; "
                "{} cannot answer a menu.".format(tool_ref("act"), tool_ref("advance")))
            return result
        elif status.get("line_awaits_click") is False and _has_actionable_buttons(data):
            # No line or pause waits for a click (LLtQ's weekend screen):
            # advance() has nothing to dismiss; the screen's controls go on.
            result["pacing_guidance"] = (
                "The restored screen is held for inspection. Use {} on one of its controls, or "
                "{} again to go further back.".format(tool_ref("act"), tool_ref("rewind")))
            return result
        elif status.get("auto_advance_requested") is True or status.get("auto_forward_held"):
            # The next wait, or an act that ran, releases the hold
            # (handlers._release_rewind_hold).
            result["pacing_guidance"] = (
                "The rewind landed here and holds the game. Rewind again to go further back, "
                "use {} to continue one line, or {} to release the hold and return to your "
                "current pacing settings.".format(
                    tool_ref("advance"), tool_ref("wait")))
        else:
            result["pacing_guidance"] = (
                "The rewind landed here and holds the game. Rewind again to go further back, "
                "or use {} to continue; waiting alone will not advance it.".format(tool_ref("advance")))
        # Page content only, after the last rolled-back notice: that notice
        # is a story row itself, and text before it is the abandoned page.
        rows = [row for row in (data.get("story") or ()) if isinstance(row, dict)]
        boundaries = [i for i, row in enumerate(rows) if row.get("source") == "timeline_boundary"]
        after = rows[boundaries[-1] + 1:] if boundaries else rows
        shown = (result.get("screen_text") or data.get("_screen_texts") or bool(after)
                 or bool(boundaries and rows[boundaries[-1]].get("_landed_line"))
                 or bool(pending))
        if not shown and returned:
            result["pacing_guidance"] += (
                " Text a game draws itself may not appear in replies ({} shows the "
                "screen).".format(tool_ref("screenshot")))
        elif not shown:
            # A landing with nothing to read (LLTQ's defeat page drew its own
            # text and spanned several rollback steps) says where to look.
            result["pacing_guidance"] += (
                " Text a game draws itself may not appear in replies ({} shows the "
                "screen), and one screen can span several rewind steps; {} reaches "
                "earlier saves.".format(tool_ref("screenshot"), tool_ref("load")))
        return result
    if (status.get("pause_reason") == "native_afm_disabled"
            and status.get("auto_advance_requested") is True
            and status.get("native_afm_enabled") is False
            and status.get("mode") == "afm"):
        if _TEXT_INTERFACE[0] == "mcp":
            resume = ("or, if {} is available, apply one of its listed profiles "
                      "that enables auto-advance".format(tool_ref("set_profile", ...)))
        else:
            resume = "or {} to resume automatic dialogue".format(tool_ref("cmd", "auto_advance_on"))
        result["pacing_guidance"] = (
            "Auto-advance is requested, but native auto-forward is off. "
            "Use {} to continue manually, {}.".format(tool_ref("advance"), resume))
    return result


def _has_actionable_wait_pending(pending: Any) -> bool:
    if not isinstance(pending, dict):
        return False
    actions = pending.get("actions") or []
    if any(
        isinstance(action, dict)
        and bool(str(action.get("label") or "").strip())
        and not item_is_disabled(action)
        for action in actions
    ):
        return True
    return _pending_owns_story_interaction(pending)


def _pending_owns_story_interaction(pending: Any) -> bool:
    """HUD actions printed beside a disabled menu do not hide other controls."""
    if not isinstance(pending, dict):
        return False
    if pending.get("type") in ("input", "input_request"):
        # A text prompt lists no other actions of its own: buttons beside an
        # editable field ("Random name", "Start") stay visible and numbered.
        # A modal input screen's covered buttons are already filtered out.
        return False
    if pending.get("type") != "choice":
        return True
    choices = pending.get("choices") or []
    return any(
        isinstance(choice, dict)
        and not _is_suppressed_pending_choice(choice)
        and not choice.get("disabled")
        and not choice.get("caption")
        for choice in choices
    )


def _annotation_suffix(row: dict) -> str:
    return " \u2014 {}".format(row["annotation"]) if row.get("annotation") else ""


def _json_button_summary(by_category: dict) -> dict:
    """JSON's per-category button summary: each row worded as text shows it."""
    summary = {}
    for category, rows in by_category.items():
        labels = []
        for row in rows:
            label = row['label'] + _annotation_suffix(row) + _control_description_suffix(row)
            # INFO rows are information, never controls; text marks none.
            labels.append(_mark_disabled(label) if row.get('disabled') and category != 'info' else label)
        summary[category] = labels
    return summary


def _prompt_echo(row: dict, pending: dict | None) -> bool:
    return (row.get("source") == "screen_text"
            and _is_pending_input_prompt_echo(row.get("text"), pending))


def _format_pending_action_groups(
    actions: list[dict],
    extra_categories: dict[str, dict] | None = None,
) -> list[str]:
    """Group categorized pending actions under `--- CATEGORY ---` headers.

    Mirrors format_interactions' per-category rendering (get_category_meta +
    compact/pipe vs. numbered) so the pending / wait() block shows trailing
    non-choice buttons (e.g. Roadwarden's quick-menu navigation) the same way
    state()'s screen rendering does, rather than as bare `act "label"` lines.
    """
    actions = render_game_fields(actions)
    meta, _order = get_category_meta(extra_categories)
    buckets: Dict[str, List[dict]] = {}
    for action in actions:
        buckets.setdefault(action["category"], []).append(action)

    lines: list[str] = []
    for cat in _ordered_categories(buckets.keys(), extra_categories):
        entries = buckets.get(cat)
        if not entries:
            continue
        header_text, _hint, compact = meta.get(
            cat, (cat.upper(), "act_label", False))
        lines.append("")
        lines.append(f"--- {render_game_label(header_text)} ---")
        if compact:
            parts = []
            for action in entries:
                label = action.get("label", "?") + _annotation_suffix(action) + _control_description_suffix(action)
                if item_is_disabled(action):
                    parts.append(_mark_disabled(label))
                else:
                    parts.append(label)
            lines.append("  " + "  |  ".join(parts))
        else:
            for action in entries:
                label = action.get("label", "?")
                annotation = action.get("annotation", "")
                ann_suffix = (f" — {annotation}" if annotation else "") + _control_description_suffix(action)
                if item_is_disabled(action):
                    lines.append(f"  -: {_mark_disabled(label)}{ann_suffix}")
                elif action.get("index") is not None:
                    lines.append(f"  {action['index']}: {label}{ann_suffix}")
                else:
                    lines.append(f'  {act_call(label)}{ann_suffix}')
        if cat in ("adjustments", "drags"):
            lines.append(category_hint(meta[cat][1]))
    return lines


def _has_enabled_choice(choices) -> bool:
    """A row the agent can pick (captions are prompt text, not options)."""
    return any(isinstance(c, dict) and not _is_suppressed_pending_choice(c)
               and not c.get("disabled") and not c.get("caption") for c in choices or ())


def pending_requires_choice(raw) -> bool:
    """Whether a raw pending is a menu the agent must pick from.

    The rule behind the CHOICE REQUIRED header, decided on data rather than
    the rendered text, whose labels are game-written.
    """
    if not isinstance(raw, dict) or raw.get("type") not in ("choice_request", "choices", "choice"):
        return False
    pending = raw if raw.get("type") == "choice" else _build_pending(raw)
    return not pending.get("auto_advancing") and _has_enabled_choice(pending.get("choices"))


def automatic_scene_hint() -> str:
    return "This moves on by itself; use {} to follow it.".format(tool_ref("wait"))


def format_pending_text(
    pending: dict, *, seen_texts: set[str] | None = None,
) -> str:
    """Format structured pending data as text.

    *seen_texts* (story-echo keys of narration/dialogue already rendered
    in the same output) suppresses a caption that merely repeats one of
    them: Roadwarden's epilogue menu carries the paragraph as its own
    caption, so the agent read every paragraph twice.
    """
    raw_choices = pending.get("choices") if isinstance(pending.get("choices"), list) else []
    pending = render_game_fields(pending)
    if pending["type"] == "choice":
        # Flattening keeps one label per row; the game's own line breaks
        # come from the raw label (StP: one button, three bulleted lines).
        raw_labels = {id(rendered): raw.get("label") for raw, rendered
                      in zip(raw_choices, pending.get("choices") or ())
                      if isinstance(raw, dict) and isinstance(rendered, dict)}
        choices = [
            c for c in pending.get("choices", [])
            if not _is_suppressed_pending_choice(c)
        ]
        auto_advancing = pending.get("auto_advancing", False)
        has_enabled = _has_enabled_choice(choices)
        if auto_advancing:
            lines = ["--- THE SCENE CONTINUES ---"]
        elif not has_enabled:
            # A menu with nothing selectable is usually a waypoint the game
            # expects you to leave by another control (Roadwarden: 'Use the
            # travel button'); a header read as a dead end (owner decision).
            lines = []
        else:
            lines = ["--- CHOICE REQUIRED ---"]
        # Caption(s): the menu's prompt line(s), shown unnumbered up top.
        for c in choices:
            if c.get("caption"):
                cap = _display_text(c.get("label") or "").strip()
                if not cap:
                    continue
                # Labels and story text already crossed the shim's raw-text
                # boundary. Literal braces are data here, never markup.
                if seen_texts and _story_echo_key(cap) in seen_texts:
                    continue
                lines.append(f"  | {cap}")
        # Enabled choices (numbered, or keyed by ID when available).
        for c in choices:
            if c.get("disabled") or c.get("caption"):
                continue
            raw_label = raw_labels.get(id(c), c["label"])
            if auto_advancing:
                # No number: a numbered row invites act(), which then races
                # the auto-skip (a Slay the Princess refusal). wait() follows it.
                lines.extend(label_row_lines("  (only option, will be taken automatically: ",
                                             raw_label, ")" + choice_line_suffix(c)))
                continue
            key = c["index"]
            lines.extend(label_row_lines(f"  {key}: ", raw_label, choice_line_suffix(c, key)))
        # Disabled choices (shown as unavailable hints).
        # Skip empty/whitespace labels and bare "(disabled)" sentinels —
        # they are placeholder entries that provide no information.
        def _is_real_disabled(c):
            lbl = (c.get("label") or "").strip()
            return bool(lbl) and lbl != "(disabled)"
        disabled = [c for c in choices
                    if c.get("disabled") and _is_real_disabled(c)]
        if disabled:
            lines.append("")
            lines.append("  Unavailable:")
            for c in disabled:
                raw_label = raw_labels.get(id(c), c["label"])
                lines.extend(label_row_lines("  - ", raw_label, choice_line_suffix(c)))
        # Trailing non-choice actions (promoted CTAs + screen navigation).
        # Uncategorized actions (mod-promoted story buttons) keep their bare
        # `act "label"` lines.  Categorized actions (e.g. quick-menu
        # navigation) are grouped under their `--- CATEGORY ---` header — the
        # same rendering state() uses — instead of reading as loose choices.
        actions = [
            action for action in pending.get("actions") or []
            if (
                isinstance(action, dict)
                and str(action.get("label") or "").strip()
                and not _is_suppressed_pending_action(action)
                and (action.get("category") or not item_is_disabled(action))
            )
        ]
        bare_actions = [a for a in actions if not a.get("category")]
        categorized_actions = [a for a in actions if a.get("category")]
        if bare_actions:
            lines.append("")
            for action in bare_actions:
                label = action.get("label", "?")
                annotation = action.get("annotation", "")
                suffix = (f" — {annotation}" if annotation else "") + _control_description_suffix(action)
                lines.append(f'  {act_call(label)}{suffix}')
        if categorized_actions:
            lines.extend(_format_pending_action_groups(
                categorized_actions, pending.get("_button_categories")))
        if auto_advancing:
            lines.append("")
            lines.append(automatic_scene_hint())
        elif not has_enabled:
            guidance = _no_enabled_choices_guidance(
                action.get("category") for action in actions if not item_is_disabled(action))
            if guidance:
                lines.append("")
                lines.append(guidance)
        return "\n".join(lines)
    elif pending["type"] == "input":
        prompt = pending.get("prompt", "Enter text")
        if pending.get("prompt_unverified") is True:
            prompt = f"Prompt (unverified): {prompt}"
        default = pending.get("default")
        if not pending.get("masked") and default not in (None, ""):
            prompt = f"{prompt} (default: {default})"
        if pending.get("covered"):
            back_ref = tool_ref("back")
            return (f"--- INPUT COVERED ---\n{prompt}\n\n"
                    f"Use the visible controls or {back_ref} to close the covering game menu and resume this input. "
                    "If text was already accepted, it will resume automatically; do not submit it again.")
        hint = "Answer with {}.".format(tool_ref("input_text", "your text", invocation=True))
        return f"--- INPUT REQUIRED ---\n{prompt}\n\n{hint}"
    return f"--- PENDING: {pending['type']} ---"


def _align_pending_button_indices(data: dict) -> None:
    """Use the resolver's full button list, even for a partial interaction list."""
    pending = data.get("pending") or {}
    if pending.get("type") != "choice" or not data.get("buttons"):
        return
    categories = data.get("_button_categories")
    if categories:
        pending["_button_categories"] = categories
    projected = _button_display_projection(
        data["buttons"], categories, pending_numbered_choice_count(pending))
    controls = [(category, item) for category, items in projected.items() for item in items]
    for action in pending.get("actions") or []:
        if not action.get("category"):
            continue  # Promoted actions are addressed by label, not number.
        matches = [(category, item) for category, item in controls
                   if (item.get("id") == action["id"] if action.get("id") and item.get("id")
                       else item.get("label") == action.get("label"))]
        action.pop("index", None)
        if len(matches) == 1:
            category, control = matches[0]
            action["category"] = category
            if control.get("disabled"):
                action["disabled"] = True
            if not item_is_disabled(action) and control.get("display_index") is not None:
                action["index"] = control["display_index"]


def _declared_modal_overlay_tags(*sources: dict | None) -> list:
    """Modal-presentation overlay tags shown, in panel order, first source wins.

    ``modal_overlay_screens`` is additive: a shim or mod that never declares
    one emits nothing, and every caller here degrades to the pre-existing
    layered presentation.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        tags = []
        for raw in source.get("modal_overlay_screens") or []:
            tag = str(raw)
            if tag and tag not in tags:
                tags.append(tag)
        if tags:
            return tags
    return []


def modal_overlay_panel_name(tags: list, screen: dict | None) -> str:
    """The name to call the panel in agent-facing prose."""
    names = (screen or {}).get("screen_names")
    labelled = []
    for tag in tags:
        display = names.get(tag) if isinstance(names, dict) else None
        labelled.append(str(display) if display else str(tag))
    return " + ".join(labelled)


def _hidden_menu_record(
    tags: list,
    structured_pending: dict | None,
    raw_pending: dict | None,
    screen: dict | None,
) -> dict | None:
    """Describe the scene menu a modal panel is covering.

    The count is the number the menu WOULD have consumed, so the note and the
    restored numbering after the panel closes agree.
    """
    source = structured_pending or raw_pending
    count = pending_numbered_choice_count(source)
    labels = []
    disabled_count = 0
    for item in (
        (source or {}).get("choices") or (source or {}).get("full_items") or []
    ):
        if isinstance(item, dict):
            if item.get("caption") or item.get("is_caption"):
                continue
            if item.get("disabled") or item.get("is_disabled"):
                disabled_count += 1
                continue
            label = str(item.get("label") or "").strip()
        else:
            label = str(item).strip()
        if label and label not in labels:
            labels.append(label)
    if not count and not labels and not disabled_count:
        return None
    record = {
        "screens": list(tags),
        "panel": modal_overlay_panel_name(tags, screen),
        "count": count,
        "labels": labels,
    }
    if not count and disabled_count:
        record["disabled_count"] = disabled_count
    return record


def hidden_menu_note(data: dict | None) -> str:
    """One line telling the agent a decision exists behind the open panel."""
    hidden = (data or {}).get("_hidden_menu")
    if not isinstance(hidden, dict):
        return ""
    panel = str(hidden.get("panel") or "the panel")
    count = hidden.get("count")
    if count == 0 and hidden.get("disabled_count", 0) > 0:
        return "Underlying menu hidden behind {}: no selectable choices".format(panel)
    if not isinstance(count, int) or count <= 0:
        return ""
    return (
        "Underlying menu hidden behind {}: {} choice{} "
        "(close the panel to act)".format(
            panel, count, "" if count == 1 else "s")
    )


def _modal_overlay_panel_texts(screen: dict) -> list:
    """Rows owned by the declared-modal panels, in panel order.

    A modal panel replaces the scene, so its body is the story text — the map
    and HUD rows still in the raw scrape are underneath it and are not what
    the player is reading.
    """
    tags = _declared_modal_overlay_tags(screen)
    by_screen = screen.get("overlay_texts_by_screen")
    if not tags or not isinstance(by_screen, dict):
        return []
    rows: list = []
    for tag in tags:
        raw_rows = by_screen.get(tag)
        if not isinstance(raw_rows, list):
            continue
        rows.extend(raw_rows)
    return rows


def _modal_overlay_context_texts(screen: dict) -> list:
    """Return visible text owned by the active blocking/modal layer.

    ``overlay_texts_by_screen`` identifies rows contributed by registered
    overlays.  A passive terminal can stay visible behind an unrelated modal
    choice screen, so those rows must be subtracted from the flattened
    ``texts`` scrape unless that contributor is itself the active modal.
    Older shims without contributor provenance retain the legacy fallback.
    """
    panel_rows = _modal_overlay_panel_texts(screen)
    if panel_rows:
        return panel_rows
    texts = list(screen.get("texts") or [])
    overlay_active = bool(screen.get("overlay_active"))
    modal_screens = {
        str(tag) for tag in (screen.get("modal_screens") or []) if str(tag)
    }
    raw_by_screen = screen.get("overlay_texts_by_screen")

    if not modal_screens or not isinstance(raw_by_screen, dict):
        return (
            list(screen.get("overlay_texts") or texts)
            if overlay_active else texts
        )

    passive_rows: dict[str, int] = {}
    modal_rows: list = []
    for raw_tag, raw_rows in raw_by_screen.items():
        tag = str(raw_tag)
        rows = list(raw_rows or []) if isinstance(raw_rows, list) else []
        if tag in modal_screens:
            modal_rows.extend(rows)
            continue
        for row in rows:
            key = str(row)
            passive_rows[key] = passive_rows.get(key, 0) + 1

    owned = []
    for row in texts:
        key = str(row)
        remaining = passive_rows.get(key, 0)
        if remaining:
            passive_rows[key] = remaining - 1
            continue
        owned.append(row)
    for row in modal_rows:
        if row not in owned:
            owned.append(row)
    return owned


def categorize_buttons(buttons: list[dict]) -> dict[str, list[str]]:
    """Group buttons by category (topics, navigation, info, etc.).

    Returns a dict of category -> list of labels. If a button has a
    ``_category`` field (set by game-specific screen transforms), that
    is used directly. Otherwise falls back to action-based heuristics
    via _categorize_button().
    """
    by_cat: dict[str, list[str]] = {}
    for b in buttons:
        if item_is_default_focus_chrome(b):
            continue
        cat = _button_category_value(b) or _categorize_button(b)
        if cat is None:
            continue
        label = _button_display_label(b)
        if not label.strip():
            continue
        label += _control_description_suffix(b)
        if b.get("disabled"):
            label = _mark_disabled(label)
        by_cat.setdefault(cat, []).append(label)
    return by_cat


def categorize_buttons_indexed(buttons: list[dict]) -> dict[str, list[dict]]:
    """Like categorize_buttons but preserves each button's shim index.

    Returns {category: [{"label", "index", "disabled"}, ...]}. The raw
    index is preserved for diagnostics/fallbacks; rendering assigns separate
    display indices for visible clickable rows.
    """
    by_cat: dict[str, list[dict]] = {}
    for flat_idx, b in enumerate(buttons, 1):
        if item_is_default_focus_chrome(b):
            continue
        cat = _button_category_value(b) or _categorize_button(b)
        if cat is None:
            continue
        label = _button_display_label(b)
        if not label.strip():
            continue
        # Use the button's own index if present, else its position in
        # the input list (post-transform).
        idx = b.get("index", flat_idx)
        entry = {
            "label": label,
            "index": idx,
            "disabled": bool(b.get("disabled")),
        }
        entry.update(_control_operation_metadata(b))
        if b.get("id"):
            entry["id"] = b["id"]
        if b.get("annotation"):
            entry["annotation"] = b["annotation"]
        by_cat.setdefault(cat, []).append(entry)
    return by_cat


def button_label_for_display_index(
    buttons: list[dict],
    idx: int | None,
    extra_categories: dict[str, dict] | None = None,
    display_index_offset: int = 0,
) -> str | None:
    """Return the label shown for a visible button display index."""
    item = button_for_display_index(buttons, idx, extra_categories, display_index_offset)
    return (str(item.get("label", "")).strip() or None) if item else None


def _button_display_projection(buttons, extra_categories=None, display_index_offset=0):
    """Project the complete button surface before selecting or hiding rows."""
    cats = _with_display_indices(categorize_buttons_indexed(buttons), extra_categories)
    return _apply_display_index_offset(cats, display_index_offset)


class PresentedSurface:
    """One allocation shared by pending, buttons, JSON and numeric act.

    Pending-listed controls are removed before allocating the button section.
    Mod-promoted label-only actions and compact categories consume no number.
    Renderers select sections of these rows; they never reconstruct numbering.
    """
    def __init__(self, data):
        pending = data.get('pending')
        if data.get('_overlay_active') and pending and pending.get('type') != 'input':
            pending = None
        self.pending = dict(pending) if pending else None
        self.covered = bool(data.get('_overlay_active') or (pending or {}).get('covered'))
        self.screen_choices = bool((data.get('_pending_raw') or {}).get('_screen_choices'))
        extra = data.get('_button_categories') or (pending or {}).get('_button_categories')
        self.categories = extra
        meta, _ = get_category_meta(extra)
        specs = []
        if pending:
            # The auto-advance hint never changes numbering: a number seen
            # while the hint was off must bind the same control when it
            # flickers on (test_hint_only_updates_preserve_..._number_binding).
            for row in pending.get('choices') or []:
                if not _is_suppressed_pending_choice(row):
                    if not isinstance(row, dict):
                        row = {'label': str(row)}
                    specs.append(('pending', 'choice', None, row, True))
            for row in pending.get('actions') or []:
                if _is_suppressed_pending_action(row) or not str(row.get('label') or '').strip():
                    continue
                category = row.get('category')
                specs.append(('pending', 'button', category, row,
                              bool(category) and _numbered_category(category, meta)))
        buttons = _buttons_not_in_pending_actions(data.get('buttons') or [], pending or {})
        buckets = categorize_buttons_indexed(buttons)
        for category in _ordered_categories(buckets, extra):
            specs.extend(('buttons', 'button', category, row, _numbered_category(category, meta))
                         for row in buckets.get(category, []))
        allocated = _number_control_rows((row, eligible) for _, _, _, row, eligible in specs)
        self.buttons, self.rows = {}, []
        if self.pending:
            for key in ('choices', 'actions'):
                if key in self.pending:
                    self.pending[key] = []
        for (section, source, category, original, _), row in zip(specs, allocated):
            number = row['index']
            if section == 'pending':
                self.pending['choices' if source == 'choice' else 'actions'].append(row)
            else:
                # Keep the engine ordinal separate from the public number.
                row['index'] = original.get('index')
                row['display_index'] = number
                self.buttons.setdefault(category, []).append(row)
            if number is not None:
                self.rows.append((section, category, dict(row, number=number, source=source, section=section)))

    def visible_sections(self, full=False):
        """Compact state and wait share the same actionable sections.

        A native menu owns the turn and hides other buttons; choices read from
        a screen's own buttons do not (Echoes: the map hid KIT/LOG, which a
        native room menu lists under OTHER).
        """
        sections = {'pending'} if self.pending else set()
        if (full or self.covered or self.screen_choices
                or not _pending_owns_story_interaction(self.pending)):
            sections.add('buttons')
        return sections

    def controls_for(self, rendered):
        cats = rendered.get('_buttons_categorized')
        rows = [dict(row) for section, category, row in self.rows
                if rendered.get(section) and (section != 'buttons' or cats is None or category in cats)]
        return _checked_presented_controls(rows)


def _checked_presented_controls(rows):
    seen = set()
    for row in rows:
        number = row.get('number')
        if type(number) is not int or number < 1 or number in seen:
            raise ValueError('Ambiguous presented control number')
        seen.add(number)
    return rows


def presented_controls(data, rendered):
    """Read the exact projection returned by a renderer, without merging tables."""
    if 'controls' in rendered:
        return _checked_presented_controls([dict(row) for row in rendered['controls']
            if rendered.get(row.get('section', 'pending' if row.get('source') == 'choice' else 'buttons'))])
    return PresentedSurface(data).controls_for(rendered)


def button_for_display_index(buttons, idx, extra_categories=None, display_index_offset=0):
    """Return the complete control behind a rendered number, preserving identity."""
    if idx is None:
        return None
    cats = _button_display_projection(buttons, extra_categories, display_index_offset)
    for items in cats.values():
        for item in items:
            if isinstance(item, dict) and item.get("display_index") == idx:
                return item
    return None


def numbered_button_count(
    buttons: list[dict] | None,
    extra_categories: dict[str, dict] | None = None,
) -> int:
    """How many buttons render with an agent-visible number.

    Disabled/info/compact-category rows don't get a number, so this is the
    button half of the visible-index range used to detect out-of-range acts.
    """
    if not buttons:
        return 0
    cats = _button_display_projection(buttons, extra_categories)
    return sum(
        1
        for items in cats.values()
        for item in items
        if isinstance(item, dict) and item.get("display_index") is not None
    )


def format_categorized_buttons(
    by_cat: dict[str, list],
    extra_categories: dict[str, dict] | None = None,
    folded: dict[str, str] | None = None,
) -> str:
    """Render categorized buttons as text with headers and numbering.

    Accepts either {cat: [label_string]} (legacy — uses a continuous
    local counter) or {cat: [{"label", "index", "disabled"}]}. Dict entries
    render with contiguous visible display indices.

    ``folded`` marks closed sections (sections.present_sections): a
    ``{"title", "lines"}`` mapping renders the title's closed header and those
    lines instead of the rows; ``{"title", "rows": True}`` renders the closed
    header over the rows (the sections tool); "changed" marks a closed section shown in
    full because it changed.
    """
    by_cat = {cat: [render_game_fields(item) if isinstance(item, dict)
                    else render_game_label(item) for item in items]
              for cat, items in by_cat.items()}
    meta, _base_order = get_category_meta(extra_categories)
    by_cat = _with_display_indices(by_cat, extra_categories)
    order = _ordered_categories(by_cat.keys(), extra_categories)

    blocks = []
    num = 1  # Only used in legacy mode.
    for cat in order:
        items = by_cat.get(cat)
        if not items:
            continue
        cat_meta = meta.get(cat, (cat.upper(), None, False))
        header, _hint, compact = cat_meta
        fold = (folded or {}).get(cat)
        if isinstance(fold, dict) and not fold.get("rows"):
            blocks.append("\n".join([f"--- {fold['title']} (closed) ---", *fold["lines"]]))
            continue
        if isinstance(fold, dict):
            lines = [f"--- {fold['title']} (closed) ---"]
        else:
            suffix = " (closed; changed)" if fold == "changed" else ""
            lines = [f"--- {render_game_label(header)}{suffix} ---"]
        if compact:
            _labels = []
            for item in items:
                if isinstance(item, dict):
                    label = item["label"]
                    if item.get("annotation"):
                        label = f"{label} \u2014 {item['annotation']}"
                    label += _control_description_suffix(item)
                    if item.get("disabled"):
                        label = _mark_disabled(label)
                    _labels.append(label)
                else:
                    _labels.append(item)
            lines.append("  " + "  |  ".join(_labels))
        elif cat == "info":
            # A fixed marker: a game label such as "2: Give Ada..." must not
            # read as the numbered control 2.
            for item in items:
                label = item["label"] + _control_description_suffix(item) if isinstance(item, dict) else item
                lines.append(f"  | {label}")
        else:
            for item in items:
                if isinstance(item, dict):
                    label = item["label"]
                    ann = (f" \u2014 {item['annotation']}" if item.get("annotation") else "") + _control_description_suffix(item)
                    idx = item.get("display_index")
                    if item.get("disabled"):
                        lines.append(f"  -: {_mark_disabled(label)}{ann}")
                    elif idx is None:
                        lines.append(f"  -: {label}{ann}")  # disabled/unclickable
                    else:
                        lines.append(f"  {idx}: {label}{ann}")
                else:
                    lines.append(f"  {num}: {item}")
                    num += 1
        if cat in ("adjustments", "drags"):
            lines.append(category_hint(meta[cat][1]))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else ""


def pending_numbered_choice_count(pending: dict | None) -> int:
    """Number of choices that consumed an agent-visible number.

    The single source of truth for the choice/button display boundary,
    used by the renderer (button offset) and the act resolver. Naming-
    agnostic across pending shapes so a caller can't slip disabled/caption
    rows into the count:
      * structured (post _build_pending): ``index`` (None = unnumbered),
        ``disabled``, ``caption``.
      * raw bridge / synthesized pending: ``is_disabled`` / ``is_caption``;
        plain-string entries are enabled.
    Counts ``choices`` when present, else falls back to ``full_items``.
    """
    pending = pending or {}
    source = pending.get("choices") or pending.get("full_items") or []
    n = 0
    for c in source:
        if _is_suppressed_pending_choice(c):
            continue
        if not isinstance(c, dict):
            n += 1  # plain string choice = enabled
            continue
        if c.get("disabled") or c.get("is_disabled"):
            continue
        if c.get("caption") or c.get("is_caption"):
            continue
        # Structured entries carry an explicit index; None means it
        # didn't consume an agent-visible number. Absent key (raw) is fine.
        if c.get("index", "_absent") is None:
            continue
        n += 1
    return n


def _buttons_not_in_pending_actions(buttons: list, pending: dict) -> list:
    """Drop the buttons the pending block lists as actions (by id, else label)."""
    listed_ids: set[str] = set()
    listed_labels: set[str] = set()
    unidentified_labels: set[str] = set()
    for action in (pending or {}).get("actions") or []:
        if not isinstance(action, dict):
            continue
        if action.get("id") is not None:
            listed_ids.add(str(action["id"]))
        label = str(action.get("label") or "").strip().lower()
        if label:
            listed_labels.add(label)
            if action.get("id") is None:
                unidentified_labels.add(label)
    if not listed_ids and not listed_labels:
        return buttons
    kept = []
    for btn in buttons:
        if not isinstance(btn, dict):
            kept.append(btn)
            continue
        bid = btn.get("id")
        if bid is not None and str(bid) in listed_ids:
            continue
        # Different explicit identities remain different controls even when
        # their displayed labels happen to match. Legacy rows may lack IDs.
        label_fallback = listed_labels if bid is None else unidentified_labels
        if str(_button_display_label(btn) or "").strip().lower() in label_fallback:
            continue
        kept.append(btn)
    return kept


def _quiet_button_categories(cats: dict, fmt: str) -> dict:
    """Quiet is text without navigation and info, for state as for wait."""
    if fmt != "quiet":
        return cats
    return {k: v for k, v in cats.items() if k not in ("navigation", "info")}


def _inventory_item_parts(item: Any) -> tuple[str, Any]:
    """(name, quantity) for any item shape a shim or mod may send: a dict
    with name/label and quantity/count, a (name, quantity) pair, or a bare
    value. Quantity is None when the item carries none."""
    quantity = None
    if isinstance(item, dict):
        name = item.get("name") or item.get("label")
        quantity = item.get("quantity", item.get("count"))
    elif isinstance(item, (list, tuple)) and len(item) == 2 and not isinstance(item[0], (list, tuple, dict)):
        name, quantity = item
    else:
        name = item
    name = str(name).strip() if name is not None else ""
    return name, quantity


def _inventory_item_label(item: Any) -> str | None:
    """Display label for one held item, or None when it is not held.

    A quantity other than 1 is shown ("Potion x5"); a zero or negative
    quantity means the game tracks the item but the player has none.
    """
    name, quantity = _inventory_item_parts(item)
    if not name:
        return None
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
        return name
    if quantity <= 0:
        return None
    if quantity == 1:
        return name
    return "{} x{}".format(name, int(quantity) if float(quantity).is_integer() else quantity)


def _inventory_rows(value: Any) -> list:
    if isinstance(value, dict):
        value = value.get("current")
    return value if isinstance(value, list) else []


def _inventory_totals(items: Any) -> dict[str, float | int | None]:
    """Totals by displayed name; metadata changes must not imply acquisition."""
    import math
    totals: dict[str, float | int | None] = {}
    for item in _inventory_rows(items):
        name, quantity = _inventory_item_parts(item)
        if not name:
            continue
        # A bare named item represents one occurrence. Explicit malformed
        # quantities carry no arithmetic meaning; never invent a direction.
        quantity = 1 if quantity is None else quantity
        if (isinstance(quantity, bool) or not isinstance(quantity, (int, float))
                or (isinstance(quantity, float) and not math.isfinite(quantity)) or quantity < 0):
            totals[name] = None
        elif totals.get(name, 0) is not None:
            totals[name] = totals.get(name, 0) + quantity
    return totals


def _is_restored_inventory(event: dict) -> bool:
    """A full snapshot that restates the inventory rather than changing it.

    A load restarts the shim's delta baseline, so it publishes the whole
    inventory again (``baseline``); the bridge also marks a snapshot that
    repeats the last published items (baseline_unchanged).
    """
    return event.get("changed") is None and (
        event.get("baseline_unchanged") is True or event.get("baseline") is True)


def _inventory_unchanged_snapshot(events: list[dict]) -> bool:
    """Do these events end on a restated inventory with no change after it?

    A restored list is the current inventory, not an update (a
    restored list read as gained); a delta after it makes the batch an
    update, of that delta alone (_inventory_status_labels).
    """
    snapshots = [index for index, event in enumerate(events) if event.get("changed") is None]
    return bool(snapshots) and _is_restored_inventory(events[snapshots[-1]]) and all(
        event.get("changed") is None for event in events[snapshots[-1]:])


def _inventory_status_labels(events: list[dict]) -> list[str]:
    """Net inventory events once, preserving truthful counts and direction.

    The wire delta removes the old whole row and adds its replacement. Sum
    those quantities, including duplicate names, rather than treating the
    replacement as an acquisition. No item identity is inferred from order.
    A restored list followed by real changes lists only those changes: the
    restored items did not change.
    """
    facts: dict[str, dict] = {}
    restored = False
    for event in events:
        changed = event.get("changed")
        current = event.get("items", event.get("inventory"))
        if changed is None:
            facts = {name: {"current": count, "delta": None, "incremental": False}
                     for name, count in _inventory_totals(current).items()}
            restored = _is_restored_inventory(event)
            continue
        added, removed = _inventory_totals(changed), _inventory_totals(event.get("removed"))
        snapshot = _inventory_totals(current) if current is not None else None
        for name in dict.fromkeys(list(added) + list(removed)):
            fact = facts.setdefault(name, {"current": None, "delta": 0, "incremental": True})
            if not fact["incremental"]:
                fact.update(delta=0, incremental=True)
            up, down = added.get(name, 0), removed.get(name, 0)
            delta = up - down if up is not None and down is not None else None
            fact["delta"] = (fact["delta"] + delta
                             if fact["delta"] is not None and delta is not None else None)
            if snapshot is not None:
                fact["current"] = snapshot.get(name, 0)
            elif fact["current"] is not None and delta is not None:
                fact["current"] += delta
    changes_only = restored and any(fact["incremental"] for fact in facts.values())
    output = []
    for name, fact in facts.items():
        count, delta = fact["current"], fact["delta"]
        if count == 0 and not delta:
            continue  # An item acquired and exhausted within this batch.
        if changes_only and not fact["incremental"]:
            continue
        removed = count == 0
        label = name
        if count is not None and count > 0 and count != 1:
            label += " x" + display_number(count)
        if fact["incremental"]:
            suffix = display_number(delta, signed=True) if delta is not None and delta else "updated"
            if removed:
                suffix = "removed" + (", " + suffix if suffix != "updated" else "")
            label += " (" + suffix + ")"
        output.append(label)
    return output


def _inventory_display_names(inv: Any, with_quantity: bool = False) -> list[str]:
    """Item names from either inventory shape (list, or dict['current']).

    *with_quantity* is for showing what is held: quantities are included
    and zero-quantity rows dropped. Without it, bare names are returned for
    matching one inventory event against another.
    """
    items = inv
    if isinstance(inv, dict):
        items = inv.get("current")
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if with_quantity:
            name = _inventory_item_label(item)
        else:
            name = _inventory_item_parts(item)[0]
        if name:
            names.append(name)
    return names


def _choice_interactions(state: dict) -> list[dict]:
    return [
        interaction for interaction in (state.get("interactions") or [])
        if isinstance(interaction, dict)
        and (
            interaction.get("source") == "choice"
            or interaction.get("type") == "choice"
        )
    ]


def _raw_pending_labels(pending: dict | None) -> list[str]:
    """Normalize the actionable labels carried by private request metadata."""
    if not isinstance(pending, dict):
        return []
    labels = []
    for choice in pending.get("choices") or []:
        label = (
            choice.get("label") or choice.get("caption")
            if isinstance(choice, dict) else choice
        )
        if str(label or "").strip():
            labels.append(_normalize_label(str(label).strip()))
    return labels
