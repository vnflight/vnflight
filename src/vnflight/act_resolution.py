"""Zero-callback act target preflight, numeric/label/drag resolution & binding policy.

Follows the strict "decide, then apply once" architecture: every helper here is
a pure, deterministic function over immutable/copied values with zero callbacks,
zero locks, and zero network/disk I/O. ``handlers.py`` performs any required
bridge state reads, calls these pure decision functions, and applies the
returned ``ResolvedActPlan`` once onto ``_ActCall``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any

from .action_outcome import DELIVERY_NOT_SENT, refusal
from .action_surface import (
    describe_surface_change,
    interaction_fingerprint,
    presentation_information,
    selectable_row,
)
from .decision import (
    DecisionRef,
    decision_interactions,
    decision_still_valid,
    decision_target_key,
)
from .format import (
    InteractionMatch,
    PresentedSurface,
    _button_category_value,
    _button_is_disabled,
    _categorize_button,
    _interaction_is_story_choice_candidate,
    _is_suppressed_pending_choice,
    _normalize_interaction_disabled,
    _normalize_label,
    _pending_choice_id,
    _resolve_label_interaction,
    build_state_data,
    button_label_for_display_index,
    choice_label_for_display,
    modal_overlay_panel_name,
    numbered_button_count,
    pending_interaction_label,
    pending_numbered_choice_count,
    resolve_with_shown_choices,
    tool_ref,
)
from .lifecycle import item_is_default_focus_chrome, item_is_disabled
from .presentation import presentation_decision, presentation_snapshot
from .presented_table import (
    PresentedTable,
    closed_section_refusal,
    same_row,
    shown_target_current,
)
from .render_text import render_game_label
from .settle import (
    _button_runs_start_action,
    _rendered_button_labels,
    _rendered_choice_labels,
)
from .target_matching import (
    control_label_key,
    control_label_match_kind,
    digit_label_conflicts,
    match_control_label,
)


# ---------------------------------------------------------------------------
# 1. Pure parameter coercion, candidate extraction & refusal formatting
# ---------------------------------------------------------------------------


def _coerce_bool(value: Any, default: bool = False) -> bool:
    """Coerce a tool param to bool, tolerating string forms."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _choice_candidate_key(item: Any) -> tuple[str, str, str]:
    if isinstance(item, dict):
        label = str(item.get("label") or item.get("caption") or "")
        annotation = str(item.get("annotation") or "")
        choice_id = str(item.get("id") or "")
        return label, annotation, choice_id
    return str(item), "", ""


def _add_choice_candidate(items: list[Any], seen: dict[tuple[str, str, str], int], item: Any) -> None:
    key = _choice_candidate_key(item)
    if not key[0] or key in seen:
        return
    has_alias_data = bool(key[1] or key[2])
    plain_key = (key[0], "", "")
    if has_alias_data and plain_key in seen:
        idx = seen.pop(plain_key)
        items[idx] = item
        seen[key] = idx
        return
    if not has_alias_data:
        for existing in seen:
            if existing[0] == key[0] and (existing[1] or existing[2]):
                return
    items.append(item)
    seen[key] = len(items) - 1


def _pending_choice_items(state: dict | None) -> list[Any]:
    pending = (state or {}).get("pending_request") or {}
    items: list[Any] = []
    seen: dict[tuple[str, str, str], int] = {}
    for item in pending.get("full_items") or []:
        if not isinstance(item, dict) or _is_suppressed_pending_choice(item):
            continue
        if item.get("is_caption") or item.get("caption") or item.get("is_disabled") or item.get("disabled"):
            continue
        if item.get("label"):
            _add_choice_candidate(items, seen, item)
    for choice in pending.get("choices") or []:
        if _is_suppressed_pending_choice(choice) or (
            isinstance(choice, dict)
            and any(choice.get(k) for k in ("caption", "is_caption", "disabled", "is_disabled"))
        ):
            continue
        _add_choice_candidate(items, seen, choice)
    try:
        rendered_pending = build_state_data(state).get("pending") or {}
        for choice in rendered_pending.get("choices") or []:
            if isinstance(choice, dict) and (
                choice.get("is_caption")
                or choice.get("caption")
                or choice.get("is_disabled")
                or choice.get("disabled")
                or _is_suppressed_pending_choice(choice)
            ):
                continue
            _add_choice_candidate(items, seen, choice)
    except Exception:
        pass
    for itr in ((state or {}).get("game_state") or {}).get("interactions", []):
        if not isinstance(itr, dict) or itr.get("type") != "choice" or itr.get("disabled") or itr.get("caption"):
            continue
        label = itr.get("display_label") or itr.get("label")
        if not label:
            continue
        candidate: dict[str, Any] = {"label": label}
        for key in ("annotation", "id", "index"):
            if itr.get(key) is not None:
                candidate[key] = itr[key]
        _add_choice_candidate(items, seen, candidate)
    return items


def _numbered_choice_labels(choices: Any) -> list[str]:
    """Normalized labels of the numbered (non-caption/disabled) choices."""
    labels: list[str] = []
    for choice in choices or []:
        if isinstance(choice, dict):
            if (
                choice.get("is_caption")
                or choice.get("caption")
                or choice.get("is_disabled")
                or choice.get("disabled")
            ):
                continue
            label = choice.get("label") or choice.get("caption")
        else:
            label = choice
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _numbered_choices_unchanged(read_choices: Any, pre_rendered: dict | None) -> bool:
    """True when the current numbered choices match what the caller last saw."""
    prev = _numbered_choice_labels(read_choices)
    if not prev:
        return False
    curr = _rendered_choice_labels(pre_rendered)
    return bool(curr) and prev == curr


def _hidden_behind_panel_refusal_text(
    target: str | None,
    panel: str,
    *,
    game_menu: bool = False,
) -> str:
    recovery = (
        "Use Return or {} to close the panel, or act on another visible menu control.".format(
            tool_ref("back")
        )
        if game_menu
        else "Close the panel (act on CLOSE) or use the panel's own buttons."
    )
    subject = repr(str(target)) if target is not None else "the underlying menu"
    return "Did not act \u2014 {} is hidden behind {}. {}".format(subject, panel, recovery)


def _modal_overlay_hidden_label_refusal(
    target: str,
    rendered: dict | None,
    *,
    unresolved: bool = False,
) -> dict | None:
    """Refuse a label act aimed at a surface an open modal panel is covering."""
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict):
        return None
    normalized = _normalize_label(str(target or ""))
    if not normalized or normalized in _rendered_button_labels(rendered):
        return None
    hidden = data.get("_hidden_menu")
    if isinstance(hidden, dict):
        covered = {
            _normalize_label(str(label))
            for label in (hidden.get("labels") or [])
            if str(label).strip()
        }
        covered_match, covered_ties, _ = match_control_label(
            target,
            [dict(display_label=label) for label in hidden.get("labels") or []],
        )
        if normalized in covered or (unresolved and (covered_match or covered_ties)):
            panel = str(hidden.get("panel") or "the panel")
            if (data.get("_lifecycle") or {}).get("suspended_game_menu_pending"):
                return refusal(
                    "target_hidden_by_panel",
                    _hidden_behind_panel_refusal_text(target, panel, game_menu=True),
                    _modal_overlay_hides_target=True,
                )
            return refusal(
                "target_hidden_by_panel",
                _hidden_behind_panel_refusal_text(target, panel),
                _modal_overlay_hides_target=True,
            )
    if not unresolved or not data.get("_modal_overlay_screens"):
        return None
    panel = str(
        data.get("_modal_overlay_panel")
        or modal_overlay_panel_name(list(data.get("_modal_overlay_screens") or []), None)
        or "the panel"
    )
    return refusal(
        "target_not_visible",
        (
            "Did not act - {!r} is not among the visible controls in {}. "
            "Use a currently shown panel control; close the panel only if "
            "you intended to act on the underlying scene."
        ).format(target, panel),
        _target_not_visible_at_act=True,
    )


def _hidden_choice_labels(rendered: dict | None) -> set[str]:
    """Normalized labels of story choices a modal panel currently covers."""
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict):
        return set()
    hidden = data.get("_hidden_menu")
    if not isinstance(hidden, dict):
        return set()
    return {
        _normalize_label(str(label))
        for label in (hidden.get("labels") or [])
        if str(label).strip()
    }


def _ambiguous_act_candidate_desc(itr: dict, controls: list | None = None) -> str:
    label = render_game_label(itr.get("display_label") or "")
    if len(label) > 60:
        label = label[:57].rstrip() + "..."
    is_choice = itr.get("source") == "choice" or (
        not itr.get("source") and itr.get("type") == "choice"
    )
    label = '"{}"'.format(label)
    for row in controls or ():
        if (
            not isinstance(row, dict)
            or type(row.get("number")) is not int
            or (row.get("source") == "choice") != is_choice
        ):
            continue
        if (
            row.get("id") == itr["id"]
            if itr.get("id")
            else is_choice
            and row.get("label") == choice_label_for_display(itr.get("display_label"))
        ):
            return "{}: {}".format(row["number"], label)
    if itr.get("id"):
        return "{} (id {})".format(label, render_game_label(str(itr["id"])))
    return label


def _ambiguous_act_target_refusal(
    target: object,
    candidates: list,
    controls: list | None = None,
) -> dict:
    """Refuse a label act that reached more than one interaction."""
    described = "; ".join(
        _ambiguous_act_candidate_desc(itr, controls)
        for itr in candidates
        if isinstance(itr, dict)
    )
    return refusal(
        "ambiguous_target",
        "Did not act \u2014 {!r} matches more than one thing: {}. "
        "Send its number or id instead.".format(str(target), described),
        _ambiguous_act_target=True,
    )


def _nothing_actionable_before_act(pre_rendered: dict | None) -> bool:
    if not isinstance(pre_rendered, dict):
        return False
    data = pre_rendered.get("_data")
    if not isinstance(data, dict):
        return False
    if data.get("pending") or _rendered_button_labels(pre_rendered):
        return False
    return True


def _target_looks_like_auto_continue(target: object) -> bool:
    label = str(target or "").strip()
    return len(label) >= 3 and label.startswith("[") and label.endswith("]")


def _target_was_visible_before_act(target: object, rendered: dict | None) -> bool:
    """Return whether a string target matched pre-action visible options."""
    target_str = str(target or "").strip()
    if not target_str:
        return False
    if target_str.isdigit():
        return True
    labels = _rendered_choice_labels(rendered) + _rendered_button_labels(rendered)
    match = _resolve_label_interaction(
        target_str,
        [{"display_label": label} for label in dict.fromkeys(labels)],
    )
    return match.matched is not None


def _target_was_visible_in_snapshot(target: object, snapshot: dict | None) -> bool:
    """Return whether the caller-bound actionable snapshot exposed a target."""
    target_str = str(target or "").strip()
    if not target_str or target_str.isdigit() or not isinstance(snapshot, dict):
        return False
    labels: list[str] = []
    for surface in (snapshot.get("request"), snapshot.get("screen")):
        if not isinstance(surface, dict):
            continue
        for items in surface.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                label = str(
                    item.get("display_label") or item.get("label") or item.get("text") or ""
                ).strip()
                if label:
                    labels.append(label)
    match = _resolve_label_interaction(
        target_str,
        [{"display_label": label} for label in dict.fromkeys(labels)],
    )
    return match.matched is not None


def _all_options_disabled_hint(state: str = "other") -> str:
    if state == "none":
        return "Every listed option is disabled and no other control on screen is usable."
    return "Every listed option is disabled; use {} on one of the other controls shown.".format(
        tool_ref("act")
    )


def _disabled_options_state(rendered: dict) -> str | None:
    """"other"/"none" when the game waits on a menu whose every option is disabled."""
    data = rendered.get("_data") or {}
    pending = data.get("pending") or {}
    if pending.get("type") != "choice":
        return None
    options = [
        c
        for c in pending.get("choices") or []
        if isinstance(c, dict)
        and not _is_suppressed_pending_choice(c)
        and not c.get("caption")
        and not c.get("is_caption")
    ]
    if not options or not all(item_is_disabled(c) for c in options):
        return None
    surface = PresentedSurface(data)
    sources = {
        row.get("id"): row
        for row in list(data.get("buttons") or []) + list(pending.get("actions") or [])
        if isinstance(row, dict) and row.get("id")
    }
    shown: list[tuple[Any, dict]] = []
    if rendered.get("pending"):
        for row in (surface.pending or {}).get("actions") or []:
            source = sources.get(row.get("id"), row)
            shown.append((_button_category_value(source) or _categorize_button(source), row))
    if rendered.get("buttons"):
        cats = rendered.get("_buttons_categorized")
        shown += [
            (category, row)
            for category, rows in surface.buttons.items()
            if cats is None or category in cats
            for row in rows
        ]
    usable = any(
        str(b.get("label") or "").strip()
        and not item_is_disabled(b)
        and not item_is_default_focus_chrome(sources.get(b.get("id"), b))
        and category not in (None, "info")
        for category, b in shown
    )
    return "other" if usable else "none"


def _button_label_for_rendered_index(rendered: dict | None, idx: int | None) -> str | None:
    if idx is None:
        return None
    data = (rendered or {}).get("_data") or {}
    buttons = data.get("buttons") or []
    return button_label_for_display_index(
        buttons,
        idx,
        data.get("_button_categories"),
        display_index_offset=(
            pending_numbered_choice_count(data.get("pending"))
            if not data.get("_overlay_active")
            else 0
        ),
    )


def _choice_label_for_rendered_index(rendered: dict | None, idx: int | None) -> str | None:
    if idx is None:
        return None
    data = (rendered or {}).get("_data") or {}
    pending = data.get("pending") or {}
    if pending.get("type") != "choice":
        return None
    for choice in pending.get("choices") or []:
        if not isinstance(choice, dict) or _is_suppressed_pending_choice(choice):
            continue
        if choice.get("disabled") or choice.get("caption"):
            continue
        if choice.get("index") == idx:
            label = str(choice.get("label", "")).strip()
            return label or None
    return None


def _game_menu_page_note() -> str:
    return (
        "A game menu page is open and waits for one of its controls; use {} on one of them, "
        "or {} to return.".format(tool_ref("act"), tool_ref("back"))
    )


def _nothing_numbered_refusal(idx: object, data: dict) -> dict:
    if ((data or {}).get("_lifecycle") or {}).get("context") == "game_menu":
        return refusal(
            "nothing_numbered",
            "Nothing is numbered on this game menu page; nothing was submitted. "
            + _game_menu_page_note()
            + " (target {})".format(idx),
            _nothing_numbered_at_act=True,
        )
    return refusal(
        "nothing_numbered",
        "Did not act \u2014 nothing is numbered right now "
        "(narration in progress or controls disabled). Use {} or {}, or "
        "{} by label for UI buttons. (target {})".format(
            tool_ref("wait"), tool_ref("advance"), tool_ref("act"), idx
        ),
        _nothing_numbered_at_act=True,
    )


def _open_panel_note(rendered: dict | None) -> str:
    data = (rendered or {}).get("_data")
    if not isinstance(data, dict) or not data.get("_overlay_active"):
        return ""
    panel = data.get("_overlay_panel")
    return " The {} panel is open.".format(panel) if panel else " A panel is open."


def _control_operation_refusal(
    control: dict | None,
    operation: str,
    rendered: dict | None = None,
) -> dict | None:
    """Operation permission is independent of a control's shared number."""
    if control is None:
        return None
    if control.get("caption") or control.get("is_caption"):
        return refusal(
            "menu_caption",
            "{!r} is the menu's prompt, not a choice.".format(
                str(control.get("display_label") or control.get("label") or "")[:80]
            ),
        )
    if control.get("disabled") or _button_is_disabled(control):
        note = _open_panel_note(rendered)
        return refusal(
            "interaction_disabled",
            "Interaction is disabled: {!r}{}".format(
                str(control.get("display_label") or control.get("label") or control.get("id"))[:80],
                ("." + note) if note else "",
            ),
        )
    operations = control.get("operations")
    if operations is None:
        operations = [] if control.get("type") in {"bar", "drag"} else ["act"]
    if operation not in operations:
        return refusal(
            "unsupported_operation",
            "This control does not support {}. Read state and use its listed operations.".format(
                operation
            ),
        )
    return None


def _act_target_mode(params: dict) -> str:
    mode = params.get("by")
    return mode if mode in ("number", "label") else "auto"


def _act_target_mode_error(
    params: dict,
    target_keys: tuple[str, ...] = ("target",),
) -> dict | None:
    if "action_nonce" in params and (
        not isinstance(params["action_nonce"], str) or not params["action_nonce"].strip()
    ):
        return refusal(
            "invalid_arguments",
            "action_nonce must be a non-empty string when supplied.",
            accepted=False,
            submission_attempted=False,
        )
    mode = params.get("by")
    if mode not in (None, "", "auto", "number", "label"):
        return refusal("invalid_argument", 'by must be "auto", "number" or "label".')
    if mode == "number":
        for key in target_keys:
            value = params.get(key)
            text = str(value).strip() if value is not None else ""
            if not (isinstance(value, int) and not isinstance(value, bool)) and not (
                text.isascii() and text.isdigit()
            ):
                return refusal(
                    "invalid_target",
                    'by="number" needs a displayed number; {!r} is not one.'.format(value),
                )
    return None


def _label_only_match(
    target: Any,
    interactions: Any,
    hidden_choice_labels: Any = None,
) -> InteractionMatch:
    originals: dict[int, dict] = {}
    pool: list[dict] = []
    for row in interactions or []:
        row_copy = dict(row)
        row_copy.pop("id", None)
        originals[id(row_copy)] = row
        pool.append(row_copy)
    match = _resolve_label_interaction(target, pool, hidden_choice_labels)
    return InteractionMatch(
        matched=originals.get(id(match.matched), match.matched) if match.matched else None,
        ambiguous=[originals.get(id(r), r) for r in match.ambiguous]
        if match.ambiguous
        else match.ambiguous,
        exact=match.exact,
    )


def _digit_target_refusal(target: Any, controls: Any, tool: str = "act") -> dict | None:
    from .format import _TEXT_INTERFACE

    def by(mode: str) -> str:
        return 'by="{}"'.format(mode) if _TEXT_INTERFACE[0] == "mcp" else "--by " + mode

    conflicts = digit_label_conflicts(target, controls or [])
    if not conflicts:
        return None
    numbered = [row for row in controls or [] if row.get("number") == int(target)]
    if not numbered and all(row.get("number") is None for row in conflicts):
        message = (
            "Repeat the {} with {}.".format(tool, by("label"))
            if len(conflicts) == 1
            else "Several controls share that label. Use a unique displayed control ID."
        )
        return refusal(
            "ambiguous_digit_target",
            "Target {!r} is a label without a displayed number. {}".format(str(target), message),
            ambiguous_controls=[
                {key: row.get(key) for key in ("number", "id", "label")} for row in conflicts
            ],
        )
    alternatives_rows = numbered + conflicts

    def alternative(row: dict) -> str:
        ways: list[str] = []
        if row.get("number") is not None:
            ways.append("number {} with {}".format(row["number"], by("number")))
        elif len(conflicts) == 1 and row is conflicts[0]:
            ways.append("label {!r} with {}".format(row["label"], by("label")))
        if row.get("id") is not None and not str(row["id"]).isdigit():
            ways.append("id {!r}".format(row["id"]))
        return "{} for {!r}".format(" or ".join(ways) or "no direct form", row.get("label"))

    alternatives = "; ".join(alternative(row) for row in alternatives_rows)
    why = (
        "is both a number and another control's label, so it does not select either"
        if numbered
        else "is a control's label, not a displayed number"
    )
    return refusal(
        "ambiguous_digit_target",
        "Target {!r} {}. Repeat the {} with {} or {}: {}.".format(
            str(target), why, tool, by("number"), by("label"), alternatives
        ),
        ambiguous_controls=[
            {key: row.get(key) for key in ("number", "id", "label")} for row in alternatives_rows
        ],
    )


def _describe_decision_change(before: dict | None, after: dict | None) -> str | None:
    before, after = before or {}, after or {}
    names = {
        "request_id": "menu re-registered",
        "timeline_serial": "timeline",
        "interaction_owner": "interaction owner",
        "epoch": "rollback epoch",
        "instance_id": "game instance",
        "reset_generation": "slot reset",
    }
    parts = [label for key, label in names.items() if before.get(key) != after.get(key)]
    rows = describe_surface_change(before.get("surface_rows"), after.get("surface_rows"))
    if rows:
        parts.append(rows)
    elif before.get("surface") != after.get("surface") and not parts:
        parts.append("controls")
    return "; ".join(parts) or None


def _act_sameness() -> str:
    value = (os.environ.get("VNFLIGHT_ACT_SAMENESS") or "seen").strip().lower()
    return "raw" if value == "raw" else "seen"


def _numbered_screen_choice(data: dict, control: dict) -> bool:
    return control.get("source") == "choice" and bool(
        (data.get("_pending_raw") or {}).get("_screen_choices")
    )


def _seen_numbered_follow(call: Any) -> dict | bool | None:
    """Prove a number against the shown table; follow its control if it moved."""
    current_decision = presentation_decision(call.pre_data)
    shown = call.table.controls
    if (
        not isinstance(call.expected_decision, dict)
        or not isinstance(current_decision, dict)
        or not shown
    ):
        return None
    same_identity = dict(call.expected_decision, surface=current_decision.get("surface"))
    if not decision_still_valid(
        DecisionRef.from_binding(same_identity, numbered=True),
        current_decision,
        presentation_only=True,
    ):
        return None
    from .format import presented_controls

    current = presented_controls(call.pre_data, call.pre_state_result or {})
    if not current:
        return None

    def key(row: dict) -> tuple:
        return (row.get("number"), row.get("label"), row.get("source"), row.get("section"))

    picked = [row for row in shown if row.get("number") == call.idx]
    if len(picked) != 1:
        return None
    row = picked[0]
    if [key(item) for item in shown] == [key(item) for item in current]:
        number = call.idx
    else:
        if call.pre_data.get("_prefix_unread"):
            return None
        if not row.get("id") and row.get("label") == "[unlabelled choice]":
            return None
        found = [
            now
            for now in current
            if now.get("source") == row.get("source")
            and now.get("label") == row.get("label")
            and (not row.get("id") or now.get("id") == row.get("id"))
        ]
        if not found:
            return refusal(
                "stale_numbered_surface",
                "Did not act: that choice is no longer on screen.",
                _stale_numeric_act=True,
            )
        if len(found) > 1:
            return refusal(
                "stale_numbered_surface",
                "Did not act: that choice now appears more than once. Choose from the current list.",
                _stale_numeric_act=True,
            )
        number = found[0].get("number")
    now_row = next((item for item in current if item.get("number") == number), row)

    def recorded(rows: Any, control: dict) -> list[dict]:
        is_choice = control.get("source") == "choice"
        if not control.get("id") and not is_choice:
            return []

        def same(it: dict) -> bool:
            if control.get("id"):
                return it.get("id") == control.get("id")
            return pending_interaction_label(it) == control.get("label")

        screen_choice = _numbered_screen_choice(call.pre_data, control)
        return [
            it
            for it in rows or ()
            if isinstance(it, dict)
            and same(it)
            and not it.get("_request_only")
            and (
                _interaction_is_story_choice_candidate(it)
                if screen_choice
                else (it.get("source") == "choice") == is_choice
            )
        ]

    before = recorded(call.table.interactions, row)
    after = recorded(
        call.pre_data.get("_decision_interactions", call.pre_data.get("_interactions")),
        now_row,
    )
    if (
        len(before) != 1
        or len(after) != 1
        or interaction_fingerprint(before[0]) != interaction_fingerprint(after[0])
    ):
        return None
    if before[0].get("source") != "choice":
        tkey = decision_target_key(before[0])
        shown_occurrences = call.expected_decision.get("target_occurrences") or {}
        live_occurrences = current_decision.get("target_occurrences") or {}
        if tkey not in shown_occurrences or shown_occurrences[tkey] != live_occurrences.get(tkey):
            return None
    call.seen_number = number
    return True


def _shown_partial_target(table: PresentedTable, matched: dict) -> bool:
    if (
        matched.get("source") == "button"
        and matched.get("id")
        and _pending_choice_id(matched) is None
        and _interaction_is_story_choice_candidate(matched)
    ):
        label = pending_interaction_label(matched)
        return (
            table.delivers(matched) is True
            and sum(
                1
                for row in table.controls or ()
                if row.get("label") == label
                and (
                    row.get("id") == matched.get("id")
                    or (row.get("source") == "choice" and not row.get("id"))
                )
            )
            == 1
        )
    is_choice = matched.get("source") == "choice" or (
        not matched.get("source") and matched.get("type") == "choice"
    )
    return any(
        row.get("id") == matched.get("id")
        and row.get("label") == choice_label_for_display(matched.get("display_label"))
        and (row.get("source") == "choice") == is_choice
        for row in table.controls or ()
    )


def _available_navigation_hint(table_interactions: Any, interactions: Any) -> str:
    shown = {(row.get("id"), row.get("display_label")) for row in table_interactions or ()}
    labels = [
        render_game_label(row["display_label"])
        for row in interactions
        if row.get("display_label")
        and selectable_row(row)
        and (row.get("id"), row["display_label"]) in shown
        and (row.get("type") == "nav" or row.get("category") == "navigation")
    ]
    return " Available navigation includes {}.".format(", ".join(labels[:5])) if labels else ""


def _information_stem_refusal(
    target_str: str,
    table_interactions: Any,
    matched: dict,
    interactions: Any,
) -> dict | None:
    if not presentation_information(matched):
        return None
    label = control_label_key(matched.get("display_label") or matched.get("label"), exact=True)
    target = control_label_key(target_str, exact=True)
    if not target or control_label_match_kind(label, target, True) not in (2, 3):
        return None
    hint = _available_navigation_hint(table_interactions, interactions)
    return refusal(
        "target_not_visible",
        "Did not act: {!r} is not a visible control.{} Call {} for the current options.".format(
            target_str, hint, tool_ref("state")
        ),
        _target_not_visible_at_act=True,
    )


def _numbered_buttons_beside(read: dict) -> bool:
    try:
        return numbered_button_count(read.get("buttons"), read.get("_button_categories")) > 0
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 2. Frozen ResolvedActPlan & zero-callback target resolution decisions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedActPlan:
    """Immutable value plan produced by pure target preflight & resolution."""

    target_str: str
    is_numeric: bool
    by: str = "auto"
    idx: int | None = None
    target_is_interaction_id: bool = False
    expected_snapshot: dict | None = None
    expected_interaction: dict | None = None
    drag_target: str | None = None
    expected_target_interaction: dict | None = None
    expected_decision: dict | None = None
    expected_epoch: tuple | None = None
    do_wait: bool = True
    seen_mode: bool = False
    seen_number: int | None = None
    starts_timeline: bool = False
    retry_match_updates: dict[str, Any] = field(default_factory=dict)


def apply_resolved_act_plan(call: Any, plan: ResolvedActPlan) -> None:
    """Apply an immutable ``ResolvedActPlan`` onto a mutable ``_ActCall`` once."""
    call.target_str = plan.target_str
    call.is_numeric = plan.is_numeric
    call.by = plan.by
    call.idx = plan.idx
    call.target_is_interaction_id = plan.target_is_interaction_id
    call.expected_snapshot = plan.expected_snapshot
    call.expected_interaction = plan.expected_interaction
    call.drag_target = plan.drag_target
    call.expected_target_interaction = plan.expected_target_interaction
    call.expected_decision = plan.expected_decision
    call.expected_epoch = plan.expected_epoch
    call.do_wait = plan.do_wait
    call.seen_mode = plan.seen_mode
    call.seen_number = plan.seen_number
    call.starts_timeline = plan.starts_timeline
    if plan.retry_match_updates and isinstance(call.params.get("_retry_match"), dict):
        call.params["_retry_match"].update(plan.retry_match_updates)


def parse_initial_act_selector(
    *,
    target: Any,
    params: dict[str, Any],
    default_wait: bool,
    operation: str,
    presented: PresentedTable,
    instance_id: str | None,
    reset_generation: Any,
    last_rendered_epoch: Any,
) -> ResolvedActPlan:
    """Pure initial selector normalization and presented-epoch capture."""
    target_str = str(target).strip()
    by = _act_target_mode(params)
    looks_numeric = isinstance(target, int) and not isinstance(target, bool) or (
        target_str.isascii() and target_str.isdigit()
    )
    is_numeric = looks_numeric and by != "label"
    idx = int(target_str) if is_numeric else None
    do_wait = _coerce_bool(params.get("wait"), default_wait)
    expected_decision = presented.decision if (is_numeric or operation == "drag") else None
    expected_epoch = None
    if (is_numeric or operation == "drag") and instance_id is not None:
        expected_epoch = last_rendered_epoch or (instance_id, reset_generation)
    return ResolvedActPlan(
        target_str=target_str,
        is_numeric=is_numeric,
        by=by,
        idx=idx,
        do_wait=do_wait,
        expected_decision=expected_decision,
        expected_epoch=expected_epoch,
    )


def validate_pre_act_state_read(
    *,
    is_numeric: bool,
    operation: str,
    presented: PresentedTable,
    pre_state_result: dict[str, Any] | None,
    last_rendered_epoch: Any,
    current_epoch: tuple[Any, Any],
) -> dict[str, Any] | None:
    """Pure preflight validation of the pre-act state read before resolution."""
    read_now = (pre_state_result or {}).get("_data") or {}
    pending_now = read_now.get("pending") or {}
    if (
        is_numeric
        and operation == "act"
        and pending_now.get("type") == "input"
        and not pending_now.get("covered")
        and not _numbered_buttons_beside(read_now)
    ):
        return refusal(
            "input_requested",
            "Did not act: the game is asking for text ({}), and a number cannot "
            "answer it. Answer with {}.".format(
                str(pending_now.get("prompt") or "a text prompt"),
                tool_ref("input_text", "your text", invocation=True),
            ),
        )
    restoration = read_now.get("_restoration") or {}
    if restoration.get("restore_id") and not restoration.get("ready"):
        return refusal(
            "load_presentation_pending",
            "Did not act: the restored frame is not ready. Observe the pending load or read state again.",
        )
    if (is_numeric or operation == "drag") and not presented:
        if read_now.get("unread_story"):
            return refusal(
                "unread_story",
                "Did not act: unread story comes first. Call {} before choosing.".format(
                    tool_ref("wait")
                ),
            )
        if last_rendered_epoch is not None and tuple(last_rendered_epoch) != current_epoch:
            if (
                restoration.get("restore_id")
                and last_rendered_epoch
                and last_rendered_epoch[0] == current_epoch[0]
            ):
                return refusal(
                    "stale_numbered_surface",
                    "Did not act: the displayed numbers belong to an earlier game timeline. Read state and choose again.",
                )
            return refusal(
                "stale_game_instance",
                "Did not act: the displayed controls belong to an earlier game timeline. Read state and choose again.",
            )
        return refusal(
            "numbered_surface_not_presented",
            "Did not act: no numbered controls have been presented. Read state and choose again.",
        )
    return None


def detect_timeline_start_action(
    *,
    operation: str,
    is_numeric: bool,
    idx: int | None,
    target_str: str,
    pre_state_result: dict[str, Any] | None,
    pre_data: dict[str, Any],
) -> bool:
    """Whether this act targets a title-screen Start / New Game control."""
    timeline_label = target_str
    if is_numeric:
        timeline_label = (
            _button_label_for_rendered_index(pre_state_result, idx)
            or _choice_label_for_rendered_index(pre_state_result, idx)
            or target_str
        )
    pre_lifecycle = pre_data.get("_lifecycle") or {}
    return bool(
        operation == "act"
        and pre_lifecycle.get("context") in {"main_menu", "menu"}
        and (
            _normalize_label(timeline_label) in {"start", "new game", "newgame"}
            or _button_runs_start_action(
                {},
                pre_state_result,
                button_context=True,
                target=timeline_label,
            )
        )
    )


def _bind_snapshot_expected_interaction(
    *,
    expected_snapshot: dict | None,
    expected_interaction: dict | None,
    pre_data: dict[str, Any],
    target_str: str,
) -> dict | None:
    if expected_snapshot is None:
        return expected_interaction
    interactions = pre_data.get("_interactions") or []
    selected = [it for it in interactions if it.get("id") == target_str]
    if len(selected) == 1:
        return interaction_fingerprint(selected[0])
    return expected_interaction


def resolve_drag_endpoints(
    *,
    params: dict[str, Any],
    table: PresentedTable,
    pre_data: dict[str, Any],
    pre_state_result: dict[str, Any] | None,
    read_actionable_snapshot: Any,
    pre_actionable_snapshot: Any,
    expected_decision: dict | None,
    expected_epoch: tuple | None,
    current_epoch: tuple[Any, Any],
    expected_snapshot: dict | None,
    do_wait: bool,
) -> tuple[ResolvedActPlan | None, dict[str, Any] | None]:
    """Pure two-endpoint drag resolution against one frozen surface."""

    def refuse(reason: str, message: str) -> dict[str, Any]:
        return refusal(
            reason,
            message,
            operation="drag",
            input_started=False,
            release_delivered=False,
        )

    if expected_epoch is not None and expected_epoch != current_epoch:
        return None, refuse(
            "stale_game_instance",
            "Did not drag: the game timeline changed. Read state again.",
        )
    if (
        read_actionable_snapshot is None
        or pre_actionable_snapshot is None
        or read_actionable_snapshot != pre_actionable_snapshot
    ):
        return None, refuse(
            "stale_numbered_surface",
            "Did not drag: the displayed surface changed. Read state again.",
        )
    if not decision_still_valid(
        DecisionRef.from_binding(expected_decision, numbered=True),
        presentation_decision(pre_data),
        presentation_only=True,
    ):
        return None, refuse(
            "stale_numbered_surface",
            "Did not drag: the displayed choices changed. Read state again.",
        )
    shown = table.controls or []
    from .format import presented_controls

    current = presented_controls(pre_data, pre_state_result or {})
    live = pre_data.get("_interactions") or []
    mode = _act_target_mode(params)
    endpoints: list[dict[str, Any]] = []
    for selector, role in (
        (params["source"], "drag_source"),
        (params["drop_target"], "drop_target"),
    ):
        if mode == "auto":
            conflict = _digit_target_refusal(selector, table.digit_candidates(), "drag")
            if conflict is not None:
                return None, conflict
        numeric = selector.isascii() and selector.isdigit() and mode != "label"
        rows = [
            row
            for row in shown
            if (
                row.get("number") == int(selector)
                if numeric
                else (
                    selector
                    in (
                        (row.get("label"), render_game_label(row.get("label") or ""))
                        if mode == "label"
                        else (
                            row.get("id"),
                            row.get("label"),
                            render_game_label(row.get("label") or ""),
                        )
                    )
                )
            )
        ]
        if len(rows) != 1:
            return None, refuse(
                "drag_target_ambiguous" if rows else "drag_target_unavailable",
                "Did not drag: each endpoint must uniquely name a displayed control.",
            )
        row = rows[0]
        now = [item for item in current if item.get("id") == row.get("id")]
        before = [item for item in (table.interactions or []) if item.get("id") == row.get("id")]
        matched = [item for item in live if item.get("id") == row.get("id")]
        if (
            len(now) != 1
            or len(before) != 1
            or len(matched) != 1
            or any(now[0].get(k) != row.get(k) for k in ("number", "id", "label", "source"))
            or interaction_fingerprint(before[0]) != interaction_fingerprint(matched[0])
        ):
            return None, refuse(
                "stale_numbered_surface",
                "Did not drag: an endpoint changed since it was displayed.",
            )
        endpoint = matched[0]
        op_refusal = _control_operation_refusal(endpoint, role)
        if op_refusal is not None:
            return None, refuse(op_refusal["reason"], op_refusal["error"])
        endpoints.append(endpoint)
    if endpoints[0]["id"] == endpoints[1]["id"]:
        return None, refuse(
            "drag_same_endpoint",
            "The source and target must be different controls.",
        )
    return (
        ResolvedActPlan(
            target_str=endpoints[0]["id"],
            is_numeric=False,
            by=mode,
            idx=None,
            target_is_interaction_id=True,
            expected_snapshot=expected_snapshot,
            expected_interaction=interaction_fingerprint(endpoints[0]),
            drag_target=endpoints[1]["id"],
            expected_target_interaction=interaction_fingerprint(endpoints[1]),
            expected_decision=expected_decision,
            expected_epoch=expected_epoch,
            do_wait=do_wait,
        ),
        None,
    )


def resolve_numeric_act_target(
    *,
    target_str: str,
    by: str,
    idx: int | None,
    operation: str,
    do_wait: bool,
    starts_timeline: bool,
    table: PresentedTable,
    pre_data: dict[str, Any],
    pre_state_result: dict[str, Any] | None,
    read_request_id: Any,
    pre_pending_id: Any,
    read_choices: Any,
    read_actionable_snapshot: Any,
    pre_actionable_snapshot: Any,
    expected_decision: dict | None,
    expected_snapshot: dict | None,
    expected_interaction: dict | None,
    expected_epoch: tuple | None,
    current_epoch: tuple[Any, Any],
    seen_follow_result: dict | bool | None,
    seen_number: int | None,
) -> tuple[ResolvedActPlan | None, dict[str, Any] | None, bool]:
    """Pure numeric target resolution; returns ``(plan, refusal, needs_empty_fallback)``."""
    if by == "auto":
        conflict = _digit_target_refusal(target_str, table.digit_candidates(), operation)
        if conflict is not None:
            return None, conflict, False
    if isinstance(seen_follow_result, dict):
        return None, seen_follow_result, False
    seen_mode = seen_follow_result is True

    current_decision = presentation_decision(pre_data)
    if not seen_mode and current_decision is not None:
        if not decision_still_valid(
            DecisionRef.from_binding(expected_decision, numbered=True),
            current_decision,
            presentation_only=True,
        ):
            change = _describe_decision_change(expected_decision, current_decision)
            return (
                None,
                refusal(
                    "stale_numbered_surface",
                    "Did not act: the displayed choices changed. Read state again.",
                    _stale_numeric_act=True,
                    stale_details={
                        "rendered_request_id": read_request_id,
                        "current_request_id": pre_pending_id,
                        "rendered_choices": list(read_choices or []),
                        "current_choices": list(
                            (pre_data.get("_pending_raw") or {}).get("choices") or []
                        ),
                        "change": change,
                    },
                ),
                False,
            )
    if (
        not seen_mode
        and read_request_id
        and pre_pending_id
        and read_request_id != pre_pending_id
        and read_actionable_snapshot is None
        and (
            read_choices is None
            or read_choices != (pre_data.get("_pending_raw") or {}).get("choices")
        )
    ):
        return (
            None,
            refusal(
                "stale_numbered_surface",
                "Did not act: the state changed since you last looked. Read state and choose again.",
                _stale_numeric_act=True,
                stale_details={
                    "rendered_request_id": read_request_id,
                    "current_request_id": pre_pending_id,
                    "rendered_choices": list(read_choices or []),
                    "current_choices": list(
                        (pre_data.get("_pending_raw") or {}).get("choices") or []
                    ),
                },
            ),
            False,
        )
    if (
        not seen_mode
        and read_actionable_snapshot is not None
        and pre_actionable_snapshot is not None
        and read_actionable_snapshot != pre_actionable_snapshot
    ):
        return (
            None,
            refusal(
                "stale_numbered_surface",
                "Did not act: the state changed since you last looked. Read state and choose again.",
                _stale_numeric_act=True,
                stale_details={
                    "rendered_request_id": read_request_id,
                    "current_request_id": pre_pending_id,
                    "rendered_choices": list(read_choices or []),
                    "current_choices": list(
                        (pre_data.get("_pending_raw") or {}).get("choices") or []
                    ),
                },
            ),
            False,
        )
    if expected_epoch is not None and expected_epoch != current_epoch:
        return (
            None,
            refusal(
                "stale_game_instance",
                "Did not act: the game timeline changed since you last looked. Read state and choose again.",
                _stale_numeric_act=True,
            ),
            False,
        )

    from .format import presented_controls

    current = presented_controls(pre_data, pre_state_result or {})
    if not current:
        return None, None, True

    shown = table.controls
    if shown is None:
        return (
            None,
            {
                "ok": False,
                "reason": "numbered_surface_not_presented",
                "error": "Read state again before choosing a number.",
            },
            False,
        )
    matches = [row for row in shown if row.get("number") == idx]
    if not matches:
        closed = table.closed_entry(number=idx)
        if closed is not None:
            return None, closed_section_refusal(closed, str(idx)), False
    if len(matches) != 1:
        return (
            None,
            refusal(
                "index_out_of_range",
                "Index {} is out of range: {} option(s) displayed; disabled controls have no number. Read state again.".format(
                    idx, len(shown)
                ),
            ),
            False,
        )

    row = matches[0]
    number_now = seen_number if seen_mode else idx
    now_rows = [r for r in current if r.get("number") == number_now]
    fields = ("label", "source") if row.get("source") == "choice" else ("id", "label", "source")
    if len(now_rows) != 1 or any(row.get(k) != now_rows[0].get(k) for k in fields):
        return (
            None,
            refusal(
                "stale_numbered_surface",
                "Did not act: displayed controls changed. Read state again.",
                _stale_numeric_act=True,
            ),
            False,
        )
    resolved_idx = idx
    if seen_mode:
        row, resolved_idx = now_rows[0], number_now

    interactions = pre_data.get("_decision_interactions", pre_data.get("_interactions")) or []
    screen_choice = _numbered_screen_choice(pre_data, row)
    if screen_choice:
        candidates = [it for it in interactions if _interaction_is_story_choice_candidate(it)]
    else:
        candidates = [
            it
            for it in interactions
            if (
                it.get("source") == "choice"
                or (it.get("source") != "button" and it.get("type") == "choice")
            )
            == (row["source"] == "choice")
        ]
    matching = [
        it
        for it in candidates
        if (
            it.get("id") == row["id"]
            if row.get("id")
            else (
                pending_interaction_label(it)
                if row["source"] == "choice"
                else it.get("display_label")
            )
            == row.get("label")
        )
    ]
    if row["source"] == "choice" and not row.get("id") and not screen_choice:
        indexed = [it for it in matching if it.get("index") == row.get("index")]
        if len(indexed) == 1:
            matching = indexed
    matched = matching[0] if len(matching) == 1 else None
    if row["source"] == "choice" and candidates and matched is None:
        return (
            None,
            refusal(
                "numbered_identity_mismatch",
                "Did not act: the displayed choice has no unique interaction. Read state again.",
                _stale_numeric_act=True,
            ),
            False,
        )
    if matched is not None and row["source"] == "choice":
        if pending_interaction_label(matched) != row.get("label"):
            return (
                None,
                refusal(
                    "numbered_identity_mismatch",
                    "Did not act: the displayed choice does not match its interaction. Read state again.",
                    _stale_numeric_act=True,
                ),
                False,
            )
    op_refusal = _control_operation_refusal(matched or row, operation, pre_state_result)
    if op_refusal is not None:
        return None, op_refusal, False
    if row["source"] == "button" and candidates and matched is None:
        return (
            None,
            {
                "ok": False,
                "_unmapped_numbered_button": True,
                "error": "Numbered button has no unambiguous interaction identity. Read state again.",
            },
            False,
        )

    identity = (matched or {}).get("id") or row.get("id")
    direct_choice = bool(
        row["source"] == "choice"
        and matched
        and not screen_choice
        and matched.get("index") == resolved_idx
        and not matched.get("disabled")
    )
    resolved_target_str = target_str
    resolved_is_id = False
    resolved_is_numeric = True
    if not direct_choice and (
        identity or row["source"] == "button" or row.get("label") != "[unlabelled choice]"
    ):
        if not identity and sum(r.get("label") == row.get("label") for r in shown) != 1:
            return (
                None,
                {"ok": False, "error": "Numbered control has no unambiguous identity."},
                False,
            )
        resolved_target_str = str(identity or row["label"])
        resolved_is_id = bool(identity)
        resolved_is_numeric = False
        resolved_idx = None

    next_expected_interaction = expected_interaction
    if matched:
        previous = [
            it
            for it in (table.interactions or [])
            if isinstance(it, dict)
            and same_row(it, matched)
            and it.get("source") == matched.get("source")
        ]
        if len(previous) == 1:
            expected_fp = interaction_fingerprint(previous[0])
            if interaction_fingerprint(matched) != expected_fp:
                return (
                    None,
                    refusal(
                        "stale_numbered_surface",
                        "Did not act: the selected binding changed since it was displayed. Read state again.",
                        _stale_numeric_act=True,
                    ),
                    False,
                )
            next_expected_interaction = expected_fp
        elif matched.get("binding_revision") is not None:
            return (
                None,
                refusal(
                    "numbered_binding_not_presented",
                    "Did not act: the displayed control has no saved binding evidence. Read state again.",
                ),
                False,
            )
        else:
            next_expected_interaction = interaction_fingerprint(matched)

    next_expected_decision = expected_decision
    next_expected_snapshot = expected_snapshot
    if seen_mode:
        next_expected_decision = presentation_decision(pre_data)
        next_expected_snapshot = (
            None
            if not resolved_is_numeric or next_expected_decision is not None
            else presentation_snapshot(pre_data)
        )

    return (
        ResolvedActPlan(
            target_str=resolved_target_str,
            is_numeric=resolved_is_numeric,
            by=by,
            idx=resolved_idx,
            target_is_interaction_id=resolved_is_id,
            expected_snapshot=next_expected_snapshot,
            expected_interaction=next_expected_interaction,
            expected_decision=next_expected_decision,
            expected_epoch=expected_epoch,
            do_wait=do_wait,
            seen_mode=seen_mode,
            seen_number=seen_number,
            starts_timeline=starts_timeline,
        ),
        None,
        False,
    )


def resolve_label_act_target(
    *,
    raw_target: Any,
    target_str: str,
    by: str,
    operation: str,
    do_wait: bool,
    starts_timeline: bool,
    table: PresentedTable,
    pre_data: dict[str, Any],
    pre_state_result: dict[str, Any] | None,
    expected_snapshot: dict | None,
    expected_interaction: dict | None,
    expected_epoch: tuple | None,
    current_epoch: tuple[Any, Any],
    live_state: Any,
    shown_fence_record: Any,
    last_shown_decision: Any,
    decision_prefix_delivered: bool,
) -> tuple[ResolvedActPlan | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Pure label/id target resolution against a pre-fetched live decision state."""
    if expected_epoch is not None and expected_epoch != current_epoch:
        return (
            None,
            refusal(
                "stale_game_instance",
                "Did not act: the game timeline changed since you last looked. Read state and choose again.",
                _stale_numeric_act=True,
            ),
            None,
        )
    if not isinstance(live_state, dict) or not live_state.get("decision"):
        return (
            None,
            refusal(
                "act_state_unavailable",
                "Did not act: the current decision could not be read. Read state and try again.",
            ),
            None,
        )

    interactions = _normalize_interaction_disabled(decision_interactions(live_state))
    live = {"_data": build_state_data(live_state)}
    covered = _modal_overlay_hidden_label_refusal(target_str, live)
    if covered is not None:
        return None, covered, None

    hidden_labels = _hidden_choice_labels(live)
    resolver = _label_only_match if by == "label" else _resolve_label_interaction
    printed = None if by == "label" else (live["_data"].get("pending") or {}).get("choices")
    match = resolve_with_shown_choices(
        resolver,
        target_str,
        interactions,
        _pending_choice_items(live_state),
        hidden_labels,
        printed=printed,
    )
    if match.ambiguous:
        return None, _ambiguous_act_target_refusal(target_str, match.ambiguous, table.controls), None

    matched = match.matched
    exact_match = match.exact
    if matched and not exact_match and not selectable_row(matched):
        unavailable = _information_stem_refusal(
            target_str, table.interactions, matched, interactions
        )
        if unavailable:
            return None, unavailable, None

    matched_updates = dict(matched) if isinstance(matched, dict) else None
    if (
        isinstance(shown_fence_record, dict)
        and isinstance(matched, dict)
        and not shown_target_current(shown_fence_record, live_state.get("decision"), matched)
        and not decision_prefix_delivered
    ):
        return (
            None,
            refusal(
                "unread_story",
                "Did not act: unread story came before this option appeared. "
                "Call {} before choosing.".format(tool_ref("wait")),
            ),
            matched_updates,
        )

    op_refusal = _control_operation_refusal(matched, operation, pre_state_result)
    if op_refusal is not None:
        return None, op_refusal, matched_updates

    next_expected_decision = live_state.get("decision")

    def _refusal_plan(
        dec: Any,
        inter: dict[str, Any] | None = expected_interaction,
        is_id: bool = False,
    ) -> ResolvedActPlan:
        return ResolvedActPlan(
            target_str=target_str,
            is_numeric=False,
            by=by,
            idx=None,
            target_is_interaction_id=is_id,
            expected_snapshot=expected_snapshot,
            expected_interaction=inter,
            expected_decision=dec,
            expected_epoch=expected_epoch,
            do_wait=do_wait,
            starts_timeline=starts_timeline,
            retry_match_updates=matched_updates or {},
        )

    if matched and not exact_match and table.closed_sections:
        closed = table.closed_entry(row=matched)
        if closed is not None:
            return (
                _refusal_plan(next_expected_decision),
                closed_section_refusal(closed, repr(str(raw_target).strip())),
                matched_updates,
            )

    if matched and not exact_match:
        expected_fp = interaction_fingerprint(matched)
        previous = resolve_with_shown_choices(
            resolver, str(raw_target).strip(), table.interactions or [], []
        )
        same_decision: Any = decision_still_valid(
            DecisionRef.from_binding(table.decision), next_expected_decision
        )
        if same_decision and table.delivers(matched) is not None:
            same_decision = table.delivers(matched)
        same_shown_row = (
            previous.matched is not None
            and interaction_fingerprint(previous.matched) == expected_fp
            and _shown_partial_target(table, matched)
            and decision_still_valid(
                DecisionRef.from_binding(table.decision, target=expected_fp),
                next_expected_decision,
                interactions=interactions,
            )
        )
        if not same_decision and not same_shown_row:
            if not table.decision and not table.controls and not last_shown_decision:
                return (
                    _refusal_plan(next_expected_decision),
                    refusal(
                        "unread_partial_label",
                        "Did not act: {!r} is part of a label, and no state has "
                        "been read yet to show which control it means. {} first, "
                        "or send the full label.".format(
                            str(raw_target).strip(), tool_ref("state", verb="Read")
                        ),
                    ),
                    matched_updates,
                )
            change = _describe_decision_change(table.decision, next_expected_decision)
            return (
                _refusal_plan(next_expected_decision),
                refusal(
                    "stale_presented_surface",
                    "Did not act: the displayed choices changed. Read state again.",
                    stale_details={"change": change},
                ),
                matched_updates,
            )
        next_expected_decision = table.decision

    if not matched:
        panel_refusal = _modal_overlay_hidden_label_refusal(target_str, live, unresolved=True)
        if panel_refusal is not None:
            return _refusal_plan(next_expected_decision), panel_refusal, None
        picker = "menu" in (pre_data.get("_live_prompt_screens") or ())
        note = _open_panel_note(pre_state_result) if interactions and not picker else ""
        if note:
            note += " Use its controls, or close it ({}) first if the target is outside it.".format(
                tool_ref("back")
            )
        guidance = " Call {} and act on a visible option.".format(tool_ref("state"))
        if not interactions:
            guidance = " No controls are visible yet. {} to check again.".format(
                tool_ref("wait", verb="call")
            )
        elif not note:
            guidance = _available_navigation_hint(table.interactions, interactions) or guidance
        return (
            _refusal_plan(next_expected_decision),
            refusal(
                "target_not_visible",
                "Did not act - target {!r} is not in the rendered choices or controls.{}{}".format(
                    target_str, note, guidance
                ),
                _target_not_visible_at_act=True,
            ),
            None,
        )

    next_expected_interaction = expected_interaction
    if not matched.get("_request_only"):
        next_expected_interaction = interaction_fingerprint(matched)
    resolved_target_str = target_str
    resolved_is_id = bool(target_str == matched.get("id") and by != "label")
    if not resolved_is_id:
        identity = matched.get("id")
        label = str(matched.get("display_label") or "")
        if identity:
            resolved_target_str = str(identity)
            resolved_is_id = True
        elif (
            matched.get("_request_only")
            or not label
            or label.strip().isdigit()
            or any(str(row.get("id")) == label.strip() for row in interactions)
        ):
            return (
                _refusal_plan(next_expected_decision, next_expected_interaction, resolved_is_id),
                refusal(
                    "label_identity_unavailable",
                    "Did not act: that label's row has no stable identity yet. "
                    "Read state again, then repeat the act.",
                ),
                matched_updates,
            )
        else:
            resolved_target_str = label

    next_expected_interaction = _bind_snapshot_expected_interaction(
        expected_snapshot=expected_snapshot,
        expected_interaction=next_expected_interaction,
        pre_data=pre_data,
        target_str=resolved_target_str,
    )
    return (
        ResolvedActPlan(
            target_str=resolved_target_str,
            is_numeric=False,
            by=by,
            idx=None,
            target_is_interaction_id=resolved_is_id,
            expected_snapshot=expected_snapshot,
            expected_interaction=next_expected_interaction,
            expected_decision=next_expected_decision,
            expected_epoch=expected_epoch,
            do_wait=do_wait,
            starts_timeline=starts_timeline,
            retry_match_updates=matched_updates or {},
        ),
        None,
        matched_updates,
    )


def decide_numeric_act_binding(
    *,
    is_numeric: bool,
    idx: int | None,
    operation: str,
    do_wait: bool,
    read_request_id: Any,
    pre_pending_id: Any,
    read_choices: Any,
    read_actionable_snapshot: Any,
    pre_actionable_snapshot: Any,
    pre_data: dict[str, Any],
    pre_state_result: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Pure numeric range/staleness check; returns ``(refusal, try_autoadvance_recovery)``."""
    if not (
        is_numeric
        and idx is not None
        and isinstance((pre_state_result or {}).get("_data"), dict)
    ):
        return None, False
    assert pre_state_result is not None
    try:
        from .format import presented_controls

        rd = pre_state_result["_data"]
        _is_rendered = any(
            k in pre_state_result
            for k in ("controls", "pending", "buttons", "text", "status", "brief", "_footer")
        ) or bool(rd.get("_overlay_active"))
        if _is_rendered:
            _presented = presented_controls(rd, pre_state_result)
            choice_n = sum(1 for r in _presented if r.get("source") == "choice")
            btn_n = len(_presented) - choice_n
        else:
            rd_pending = rd.get("pending") or {}
            choice_n = (
                pending_numbered_choice_count(rd_pending)
                if rd_pending.get("type") == "choice"
                else 0
            )
            btn_n = numbered_button_count(rd.get("buttons"), rd.get("_button_categories"))
        max_visible: int | None = choice_n + btn_n
    except Exception:
        choice_n = max_visible = None
        rd = pre_state_result["_data"]

    if max_visible == 0:
        if (
            pre_state_result.get("_state_unavailable")
            and type(pre_state_result.get("http_status")) is int
            and pre_state_result["http_status"] > 0
            and isinstance(pre_state_result.get("error"), str)
        ):
            return (
                refusal(
                    pre_state_result.get("reason") or "state_read_failed",
                    "Did not act: " + pre_state_result["error"],
                    http_status=pre_state_result["http_status"],
                ),
                False,
            )
        if rd.get("unread_story"):
            return (
                refusal(
                    "unread_story",
                    "Did not act: unread story comes first. Call {} before choosing.".format(
                        tool_ref("wait")
                    ),
                ),
                False,
            )
        if rd.get("_state_unavailable"):
            return (
                refusal(
                    "state_unavailable",
                    "Did not act: the game state could not be read. Read state and try again.",
                ),
                False,
            )
        hidden = rd.get("_hidden_menu")
        if isinstance(hidden, dict):
            return (
                refusal(
                    "target_hidden_by_panel",
                    _hidden_behind_panel_refusal_text(
                        None,
                        str(hidden.get("panel") or "the panel"),
                        game_menu=bool(
                            (rd.get("_lifecycle") or {}).get("suspended_game_menu_pending")
                        ),
                    ),
                    _modal_overlay_hides_target=True,
                ),
                False,
            )
        disabled_only = _disabled_options_state(pre_state_result)
        if disabled_only:
            return (
                refusal(
                    "all_options_disabled",
                    "Did not act (target {}). {}".format(
                        idx, _all_options_disabled_hint(disabled_only)
                    ),
                ),
                False,
            )
        try_recovery = bool(operation == "act" and do_wait and read_request_id)
        return _nothing_numbered_refusal(idx, rd), try_recovery

    if max_visible is not None and (idx < 1 or idx > max_visible):
        return (
            refusal(
                "index_out_of_range",
                "Index {} is out of range \u2014 {} option(s) available "
                "(1-{}). Call {} to see the current options.".format(
                    idx, max_visible, max_visible, tool_ref("state")
                ),
            ),
            False,
        )
    if choice_n is not None and idx > choice_n:
        return (
            refusal(
                "numbered_control_unavailable",
                "Numbered control is unavailable; read state again.",
                _unmapped_numbered_button=True,
            ),
            False,
        )
    if read_request_id and pre_pending_id and read_request_id != pre_pending_id:
        same_actionable = (
            read_actionable_snapshot is not None
            and read_actionable_snapshot == pre_actionable_snapshot
        )
        same_visible_menu = read_actionable_snapshot is None and _numbered_choices_unchanged(
            read_choices, pre_state_result
        )
        if not (same_actionable or same_visible_menu):
            return (
                refusal(
                    "stale_numbered_surface",
                    "Did not act \u2014 the state changed since you last "
                    "looked (the numbered choices were replaced). Call "
                    "{} to see the current decision, then act again.".format(tool_ref("wait")),
                    stale_details={
                        "rendered_request_id": read_request_id,
                        "current_request_id": pre_pending_id,
                        "rendered_choices": list(read_choices or []),
                        "current_choices": list(
                            ((pre_data.get("_pending_raw") or {}).get("choices") or [])
                        ),
                        "rendered_snapshot_present": isinstance(read_actionable_snapshot, dict),
                        "current_snapshot_present": isinstance(pre_actionable_snapshot, dict),
                    },
                    _stale_numeric_act=True,
                ),
                False,
            )
    return None, False
