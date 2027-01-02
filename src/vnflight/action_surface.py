"""Pure actionable-screen and request signature policy.

The bridge uses full surface signatures for admission identity and narrower
content signatures for transaction settlement. Keeping the projections here
makes those distinctions explicit without coupling them to ``GameState``
locking, persistence, or request lifecycle state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from .decision import interaction_fingerprint, is_story_choice_row
from .lifecycle import item_is_disabled

from .shim_schema import (
    ACTIONABLE_ITEM_FIELDS,
    ACTIONABLE_REQUEST_TARGET_FIELDS,
)


def drag_request_endpoints(args: dict, interactions: list) -> tuple[dict, dict] | None:
    """Resolve both captured endpoints from one already-frozen interaction list."""
    endpoints = []
    for id_key, expected_key, role in (
            ("id", "expected_interaction", "drag_source"),
            ("target_id", "expected_target_interaction", "drop_target")):
        expected = args.get(expected_key)
        identity = args.get(id_key)
        if not isinstance(expected, dict) or not expected or not isinstance(identity, str):
            return None
        if expected.get("id") != identity:
            return None
        rows = [row for row in interactions if isinstance(row, dict) and row.get("id") == identity
                and interaction_fingerprint(row) == expected]
        if len(rows) != 1:
            return None
        row = rows[0]
        if (role not in (row.get("operations") or []) or row.get("type") != "drag"
                or type(row.get("binding_revision")) is not int or row["binding_revision"] <= 0
                or row.get("binding_support") != "snapshot"
                or any(row.get(key) for key in ("disabled", "is_disabled", "caption", "is_caption"))
                or not isinstance(row.get("control_id"), str) or not row["control_id"].startswith("input:")):
            return None
        endpoints.append(row)
    if endpoints[0]["id"] == endpoints[1]["id"] or endpoints[0]["control_id"] == endpoints[1]["control_id"]:
        return None
    return tuple(endpoints)


CHOICE_CONTENT_VOLATILE_FIELDS = frozenset({
    "id", "screen", "index", "choice_index", "wait_after_action",
})
CHOICE_CONTENT_LABEL_FIELDS = frozenset({
    "label", "display_label", "original_label",
})


def _serialize_surface(surface: object) -> str:
    try:
        return json.dumps(surface, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(surface)


def modal_overlay_tags(screen: dict | None) -> list[str]:
    """Declared-modal overlay tags currently shown, in panel order.

    A modal overlay owns the whole actionable surface, so opening or closing
    one is a surface change in its own right even when the underlying
    controls happen to project identically.
    """
    if not isinstance(screen, dict):
        return []
    tags: list[str] = []
    for raw in screen.get("modal_overlay_screens") or []:
        tag = str(raw)
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def surface_overlay_state(game_state: dict, screen: dict | None, pending: dict | None = None) -> tuple[bool, dict]:
    """Use the canonical coverage fact, including an explicit uncovered state.

    A menu's own modal renderer does not cover its choices. The shim knows
    that ownership; a list of modal screen names alone cannot decide it.
    Before the first canonical scrape, use the available screen/request.
    """
    # screen_content arrives just before its canonical game_state. A newly
    # covered surface must withdraw the old menu immediately; uncovering waits
    # for the canonical interaction list, so old controls cannot leak through.
    def covered(source):
        # overlay_active on screen_content describes blocking registered
        # panels, including their text ownership. Do not redefine that flag
        # to mean a foreign modal covering choices.
        if "choices_covered" in source:
            return bool(source["choices_covered"])
        return bool(source.get("overlay_active") or source.get("modal_screens"))

    if screen and screen.get("_seq", 0) > game_state.get("_seq", 0) and covered(screen):
        return True, screen
    if "choices_covered" in game_state:
        return bool(game_state["choices_covered"]), game_state
    if "overlay_active" in game_state:
        return bool(game_state["overlay_active"]), game_state
    for source in (screen, pending):
        if source and covered(source):
            return True, source
    return False, game_state or screen or pending or {}


def action_screen_signature(screen: dict | None) -> str:
    """Return the complete action-bearing portion of a screen snapshot."""
    if not screen:
        return ""
    surface = {
        # Pacing readiness is presentation metadata, not a changed target or
        # evidence that an outstanding action caused a successor surface.
        "interactions": [
            {key: value for key, value in row.items() if key != "_auto_advancing"}
            if isinstance(row, dict) else row
            for row in screen.get("interactions") or []
        ],
        "screen_buttons": screen.get("screen_buttons") or [],
        "choices": screen.get("choices") or [],
    }
    # Additive: absent for every surface without a declared modal panel, so
    # signatures for unmodified games are byte-identical to before.
    modal = modal_overlay_tags(screen)
    if modal:
        surface["modal_overlay_screens"] = modal
    return _serialize_surface(surface)


def normalize_choice_content_label(value: object) -> object:
    if not isinstance(value, str):
        return value
    return " ".join(value.split())


def selectable_row(row: dict) -> bool:
    """A mounted row can still be hidden, decorative or unavailable."""
    return not (row.get("hidden") or row.get("caption") or row.get("is_caption") or item_is_disabled(row))


def enabled_button_content(screen: dict | None) -> list[dict]:
    """Stable rendered button content, excluding binding/identity churn."""
    rows = []
    for row in (screen or {}).get("interactions") or []:
        if not isinstance(row, dict) or row.get("source") != "button":
            continue
        if not selectable_row(row):
            continue
        label = row.get("display_label") or row.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        rows.append({"label": normalize_choice_content_label(label),
                     "type": row.get("type"), "screen": row.get("screen")})
    return rows


def enabled_button_content_signature(screen: dict | None) -> str:
    rows = enabled_button_content(screen)
    return _serialize_surface(rows) if rows else ""


def has_new_actionable_button(screen: dict | None, initial_signature: str | None) -> bool:
    """A removed menu, persistent HUD, or navigation chrome is not a successor."""
    try:
        before = json.loads(initial_signature or "null")
    except (TypeError, ValueError):
        return False
    if not isinstance(before, list) or not before:
        return False
    return any(row.get("type") != "nav" and row not in before
               for row in enabled_button_content(screen))


def playback_in_progress(status: dict) -> bool:
    """A linked line is still advancing while its text is being revealed."""
    return status.get("pause_reason") in (None, "dialogue_revealing")


def auto_reading_line(status: object) -> bool:
    """A line that is on screen and advancing without the reader's help."""
    return bool(isinstance(status, dict) and status.get("line_awaits_click") is True
                and playback_in_progress(status)
                and (status.get("auto_advance_requested") or status.get("native_afm_enabled")))


def line_held_by_playback(status: object) -> bool:
    """Does the game's own pacing leave a delivered line waiting for a click?

    One rule for the bridge and the host: effective playback is vnflight's
    auto-advance or the player's native AFM. With either on, the line moves
    by itself; a pause reason means something else holds it.
    """
    return bool(isinstance(status, dict)
                and status.get("auto_advance_requested") is False
                and status.get("native_afm_enabled") is not True
                and status.get("pause_reason") is None)


def line_awaits_click(status: object) -> bool:
    """Is the game waiting for a click on the line it drew?

    One rule for the bridge and the host: playback holds the line and the
    shim positively reports a presented say segment or an untimed pause that
    ends only on a click. A {nw} or {w=N} segment, a timed pause, a drawn
    game timer, native skipping and a menu's frame end by themselves or are
    answered otherwise; a shim without the report is
    unknown, so its acts keep the inferred grace (agent cost: up to the 15 s
    choice grace before such an act returns on a held line).
    """
    return bool(line_held_by_playback(status)
                and status.get("line_awaits_click") is True)


def video_playing(status: object) -> bool:
    """Does the shim report a video with no line or question beside it?"""
    return isinstance(status, dict) and status.get("video_playing") is True


# Settings and side pages, which a splash can offer as well as a title.
_SIDE_ACTIONS = ("Toggle", "Set", "Preference", "NullAction", "ShowMenu")


def leads_on(action_names: object) -> bool:
    """Does a button do more than change a setting or open a side page?"""
    return any(not str(name).startswith(_SIDE_ACTIONS) for name in action_names or ())


def only_video_playing(state: object) -> bool:
    """Is a video all that *state* shows: nothing to read, click or answer?"""
    if not (isinstance(state, dict) and video_playing(state.get("playback_status"))):
        return False
    if line_awaits_click(state.get("playback_status")) or any(
            state.get(key) for key in ("choice_request_id", "pending", "title_showing", "main_menu", "timed_choice")):
        return False
    if any(isinstance(row, dict) and row.get("operations") for row in state.get("input_controls") or ()):
        return False
    texts = state.get("modal_texts_by_screen")
    if isinstance(texts, dict) and any(texts.values()):
        return False
    # The quick menu beside a video is no answer to it, unless the game asks
    # for one there.
    idle = () if "quick_menu" in (state.get("awaited_screens") or ()) else ("quick_menu",)
    return not any(
        isinstance(row, dict) and not row.get("disabled") and row.get("type") != "info"
        and (row.get("screen") not in idle or row.get("type") == "choice")
        for row in state.get("interactions") or ())


def is_interaction_successor(initial_serial: object, screen: dict | None) -> bool:
    """The click's ordered frame is a new interaction awaiting a decision.

    The shim numbers every interaction (interaction_serial) and names the
    screens it awaits (awaited_screens). A Return on an awaited screen ends
    its interaction; a newer serial whose frame awaits screens and offers an
    enabled control that answers them (a control on an awaited screen, or a
    Return on another screen: a hotspot call answered from a HUD) is a fresh
    decision, same words and buttons included. A control is a row the
    agent is offered (format.interaction_is_control): an awaited screen
    with nothing to use (a chapter card a timer ends, its title a NullAction
    button) is not one, and the act settles on what follows it. restart_interaction (a page turn, a timer tick) keeps the
    serial, and the shim awaits no shown screen between two interactions,
    so a transient frame cannot pass.
    """
    from .format import interaction_is_control
    screen = screen or {}
    serial = screen.get("interaction_serial")
    awaited = screen.get("awaited_screens") or ()
    return (bool(awaited) and not screen.get("_auto_advancing")
            and type(initial_serial) is int and type(serial) is int
            and serial != initial_serial
            and any(isinstance(row, dict)
                    and (row.get("screen") in awaited or row.get("type") == "choice")
                    and interaction_is_control(row)
                    for row in screen.get("interactions") or ()))


def has_new_actionable_choice_button(
    screen: dict | None, initial_screen_signature: str | None,
    initial_request_signature: str | None,
) -> bool:
    """A new adapter choice can succeed a native menu without a new request.

    Compare visible labels against both the pre-execution screen and consumed
    request. Relabelled IDs, binding revisions, removed choices, or a different
    source for the same menu are not evidence of a new decision.
    """
    try:
        before_screen = json.loads(initial_screen_signature or "null")
        before_request = json.loads(initial_request_signature or "null")
    except (TypeError, ValueError):
        return False
    if not isinstance(before_screen, dict) or not isinstance(before_request, dict):
        return False
    labels = set()
    for before in (before_screen, before_request):
        for field in ("interactions", "screen_buttons", "choices"):
            for row in before.get(field) or []:
                if isinstance(row, dict) and not selectable_row(row):
                    continue
                values = (row.get(key) for key in CHOICE_CONTENT_LABEL_FIELDS) if isinstance(row, dict) else (row,)
                labels.update(normalize_choice_content_label(value)
                              for value in values if isinstance(value, str) and value.strip())
    if not labels:
        return False
    return any(row["type"] in ("choice", "topic") and row["label"] not in labels
               for row in enabled_button_content(screen))


def project_choice_content_items(
    items: object,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    volatile_fields: frozenset[str] = CHOICE_CONTENT_VOLATILE_FIELDS,
    label_fields: frozenset[str] = CHOICE_CONTENT_LABEL_FIELDS,
    normalize_label: Callable[[object], object] = normalize_choice_content_label,
) -> list:
    """Project rendered choices to stable decision semantics."""
    projected = []
    for item in items or []:
        if not isinstance(item, dict):
            projected.append(normalize_label(item))
            continue
        action = {
            key: item[key]
            for key in item_fields
            if key in item and key not in volatile_fields
        }
        for key in label_fields:
            if key in action:
                action[key] = normalize_label(action[key])
        aliases = action.get("aliases")
        if isinstance(aliases, (list, tuple)):
            action["aliases"] = sorted(
                (normalize_label(value) for value in aliases),
                key=lambda value: str(value),
            )
        projected.append(action)
    return projected


def choice_screen_content_signature(
    screen: dict | None,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    volatile_fields: frozenset[str] = CHOICE_CONTENT_VOLATILE_FIELDS,
    label_fields: frozenset[str] = CHOICE_CONTENT_LABEL_FIELDS,
    project_items: Callable[[object], list] | None = None,
) -> str:
    """Return choice content without utility chrome or screen identity."""
    if not screen:
        return ""
    interactions = [
        item for item in (screen.get("interactions") or [])
        if isinstance(item, dict)
        and (
            item.get("source") == "choice"
            or item.get("type") == "choice"
            or item.get("category") == "choices"
            or item.get("_category") == "choices"
        )
    ]
    if project_items is None:
        def project_items(value: object) -> list:
            return project_choice_content_items(
                value,
                item_fields=item_fields,
                volatile_fields=volatile_fields,
                label_fields=label_fields,
            )
    surface = {
        "interactions": project_items(interactions),
        "choices": project_items(screen.get("choices") or []),
    }
    if not any(surface.values()):
        return ""
    return _serialize_surface(surface)


def action_request_signature(request: dict | None) -> str:
    """Return request identity excluding transport provenance fields."""
    if not request:
        return ""
    return _serialize_surface({
        key: value for key, value in request.items()
        if key not in {
            "_seq", "_set_at", "_source_id", "_source_seq", "_source_ts",
        }
    })


def project_bridge_actionable_items(
    items: object,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
) -> list:
    """Keep fields that can affect act target lookup or execution."""
    projected = []
    for item in items or []:
        if not isinstance(item, dict):
            projected.append(item)
            continue
        action = {
            key: item[key]
            for key in item_fields
            if key in item
        }
        aliases = action.get("aliases")
        if isinstance(aliases, (list, tuple)):
            action["aliases"] = sorted(aliases, key=lambda value: str(value))
        projected.append(action)
    return projected


def presentation_chrome(item: object) -> bool:
    """A row the presentation never numbers: default quick-menu chrome.

    The numbered-act surface must describe what the agent was shown. Native
    quick-menu rows (an auto-forward toggle whose selected state flips when
    vnflight itself toggles AFM) changed the digest under an unchanged menu
    and refused numbered acts as "decision changed". A row an
    adapter categorised stays part of the surface.
    """
    if not isinstance(item, dict):
        return False
    from .lifecycle import item_is_default_focus_chrome
    if item_is_default_focus_chrome(item):
        return True
    return (str(item.get("screen") or "") == "quick_menu"
            and not item.get("category") and not item.get("_category"))


_ASKING_FRAME_FIELDS = (
    "overlay_active", "modal_screens", "awaited_screens", "timed_choice", "main_menu", "title_showing",
)


def with_playback_navigation(raw: dict) -> dict:
    """List a game's own Auto and Skip buttons as navigation while the story plays.

    Offered as something to pick, they would end every read at its first
    line. Only while playback runs and no screen asks anything: otherwise
    the button can be one of the answers.
    """
    frame, screen = raw.get("game_state"), raw.get("screen")
    status = frame.get("playback_status") if isinstance(frame, dict) else None
    if (not isinstance(status, dict) or not playback_in_progress(status)
            or not (status.get("auto_advance_requested") or status.get("native_afm_enabled"))
            or raw.get("pending_request")
            or any(source.get(key) for source in (frame, screen) if isinstance(source, dict)
                   for key in _ASKING_FRAME_FIELDS)):
        return raw

    def listed(source):
        if not isinstance(source, dict):
            return source
        return {**source, **{
            key: [dict(row, category="navigation")
                  if isinstance(row, dict) and row.get("playback_control") is True and not row.get("category") else row
                  for row in source[key]]
            for key in ("interactions", "screen_buttons", "buttons") if isinstance(source.get(key), list)}}
    return dict(raw, game_state=listed(frame), screen=listed(screen))


def playback_shortcut(row: dict) -> bool:
    """A menu shortcut or stock playback control beside automatic story."""
    if row.get("modal") or (row.get("_category") or row.get("category")) not in (None, "navigation"):
        return False
    actions = row.get("actions") or row.get("action_names") or []
    if actions == ["ShowMenu"] or row.get("screen") == "quick_menu":
        return True
    # A game may draw its own Auto and Skip buttons on a screen of its own.
    # Names and descriptions prove nothing: only the shim sees the action.
    if row.get("playback_control") is True:
        return True
    if row.get("screen") != "_focus_list":
        return False
    # Some history buttons first scroll the history viewport. Never
    # generalize this to an arbitrary action paired with ShowMenu.
    from .lifecycle import item_is_default_focus_chrome
    return (actions == ["ScrollToBottom", "ShowMenu"]
            or (len(actions) == 1 and item_is_default_focus_chrome(row)))


def presentation_information(item: object, interaction: dict | None = None) -> bool:
    """A row the state renderer lists as information: never numbered.

    The renderer's own rule: an explicit category, else the matching
    interaction's type (nav, info), else the actions. A raw screen button
    takes *interaction*, its row from the same source; an interaction row
    is its own. In Roadwarden a coin/item notice (one
    Hide button, category info, closed by a timer seconds later) was never
    printed, yet its close changed the numbered digest inside the act and
    refused an unchanged menu.
    """
    if not isinstance(item, dict) or _is_choice_row(item):
        return False
    from .format import _button_category_value, _categorize_button
    if "source" in item or "type" in item:
        interaction = item
    category = _button_category_value(item, interaction) or _categorize_button({
        "screen": item.get("screen", ""),
        "actions": item.get("actions") or item.get("action_names") or []})
    return category == "info"


_is_choice_row = is_story_choice_row


def project_presented_actionable_items(
    items: object,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    interactions: object = None,
) -> list:
    """Actionable projection of the rows a presentation can number.

    *interactions* are the rows of the same source (the screen's for screen
    rows, the request's for request rows): a raw button is classified by its
    own source's row, never by another snapshot's.

    Chrome and information rows are left out. A button's engine ``index``
    is left out too: it counts every scraped row, so an unnumbered row that
    closes renumbers the buttons after it, while the presented number comes
    from row order, which this list keeps. A choice keeps its index, which
    is its number.
    """
    by_id = {row["id"]: row for row in interactions or []
             if isinstance(row, dict) and row.get("id") is not None and not _is_choice_row(row)}
    rows = [item for item in items or []
            if not presentation_chrome(item) and not presentation_information(
                item, by_id.get(item.get("id")) if isinstance(item, dict) else None)]
    projected = project_bridge_actionable_items(rows, item_fields=item_fields)
    for original, row in zip(rows, projected):
        if isinstance(row, dict) and not _is_choice_row(original):
            row.pop("index", None)
    return projected


def decision_surface_rows(screen: dict | None, request_surface: dict | None,
                          project_items: Callable[[object], list], *, limit: int = 60) -> list:
    """Per-row field fingerprints of a numbered surface, for refusal diffs.

    The surface digest only says "changed". These short hashes let a
    refused act name which row and field differed (StP refusals on
    menus that re-read identical).
    """
    def short(value):
        return hashlib.sha256(_serialize_surface(value).encode("utf-8", "backslashreplace")).hexdigest()[:8]
    rows = []
    groups = [("screen." + key, project_items((screen or {}).get(key)))
              for key in ("interactions", "screen_buttons", "choices")]
    groups += [("request." + key, value) for key, value in sorted((request_surface or {}).items())
               if isinstance(value, list)]
    for group, items in groups:
        for position, item in enumerate(items or []):
            if not isinstance(item, dict):
                item = {"value": item}
            rows.append({
                "k": "{}:{}".format(group, item.get("id", position)),
                "label": str(item.get("display_label") or item.get("label") or "")[:60],
                "f": {field: short(value) for field, value in sorted(item.items())},
            })
            if len(rows) >= limit:
                return rows
    return rows


def describe_surface_change(before: object, after: object) -> str | None:
    """Name what differs between two decision_surface_rows lists, briefly."""
    if not isinstance(before, list) or not isinstance(after, list):
        return None
    old = {row.get("k"): row for row in before if isinstance(row, dict)}
    new = {row.get("k"): row for row in after if isinstance(row, dict)}
    parts = []
    for key in [key for key in new if key not in old][:3]:
        parts.append("added {!r}".format(new[key].get("label") or key))
    for key in [key for key in old if key not in new][:3]:
        parts.append("removed {!r}".format(old[key].get("label") or key))
    for key in [key for key in new if key in old][:20]:
        fields = sorted(set(old[key].get("f", {})) | set(new[key].get("f", {})))
        changed = [field for field in fields if old[key].get("f", {}).get(field) != new[key].get("f", {}).get(field)]
        if changed:
            parts.append("{!r}: {}".format(new[key].get("label") or key, ", ".join(changed[:4])))
        if len(parts) >= 4:
            break
    if [row.get("k") for row in before] != [row.get("k") for row in after] and not parts:
        parts.append("row order")
    return "; ".join(parts[:4]) or None


def actionable_screen_signature(
    screen: dict | None,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    project_items: Callable[[object], list] | None = None,
) -> str:
    """Return the part of a game-state screen that a queued act can target."""
    if not screen:
        return ""
    if project_items is None:
        def project_items(value: object) -> list:
            return project_bridge_actionable_items(
                value, item_fields=item_fields)
    surface = {
        key: project_items(screen.get(key))
        for key in ("interactions", "screen_buttons", "choices")
    }
    modal = modal_overlay_tags(screen)
    if modal:
        surface["modal_overlay_screens"] = modal
    return _serialize_surface(surface)


def actionable_request_surface(
    request: dict | None,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    target_fields: frozenset[str] = ACTIONABLE_REQUEST_TARGET_FIELDS,
    project_items: Callable[[object], list] | None = None,
) -> dict:
    """Project a request to controls that can resolve an act."""
    if not request:
        return {}
    if project_items is None:
        def project_items(value: object) -> list:
            return project_bridge_actionable_items(
                value, item_fields=item_fields)
    surface = {}
    if "type" in request:
        surface["type"] = request["type"]
    for key in target_fields:
        surface[key] = project_items(request.get(key))
    return surface


def actionable_request_content_signature(
    request: dict | None,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    target_fields: frozenset[str] = ACTIONABLE_REQUEST_TARGET_FIELDS,
    project_request: Callable[[dict | None], dict] | None = None,
) -> str:
    """Return actionable request content without transient identity."""
    surface = (
        project_request(request)
        if project_request is not None
        else actionable_request_surface(
            request,
            item_fields=item_fields,
            target_fields=target_fields,
        )
    )
    return _serialize_surface(surface) if surface else ""


def request_decision_id(request: dict | None):
    """Keep explicit resyncs in the same logical presentation."""
    request = request or {}
    return (request.get("logical_request_id") or request.get("reissue_root_request_id")
            or request.get("reissued_from_request_id") or request.get("id"))


def actionable_request_signature(
    request: dict | None,
    *,
    item_fields: frozenset[str] = ACTIONABLE_ITEM_FIELDS,
    target_fields: frozenset[str] = ACTIONABLE_REQUEST_TARGET_FIELDS,
    project_request: Callable[[dict | None], dict] | None = None,
) -> str:
    """Return actionable content plus its logical request identity."""
    if not request:
        return ""
    surface = (
        project_request(request)
        if project_request is not None
        else actionable_request_surface(
            request,
            item_fields=item_fields,
            target_fields=target_fields,
        )
    )
    surface["request_id"] = request_decision_id(request)
    return _serialize_surface(surface)


def utility_selection_signature(items: list[dict]) -> tuple:
    """Selected controls change state; highlighted story answers do not."""
    return tuple(
        (
            item.get("screen", ""),
            item.get("display_label", item.get("label", "")),
            bool(item["is_selected"]),
        )
        for item in items
        if isinstance(item, dict)
        and "is_selected" in item
        and item.get("type") not in {"choice", "input"}
        and not set(item.get("action_names") or item.get("actions") or []).intersection(
            {"Return", "ChoiceReturn", "Jump", "Call", "Start"}
        )
    )


_utility_selection_signature = utility_selection_signature


def screen_signature(screen: dict | None) -> tuple:
    """Compact signature for screen_content changes."""
    if not screen:
        return ()
    return (
        tuple(screen.get("screens") or []),
        bool(screen.get("overlay_active")),
        tuple(screen.get("modal_screens") or []),
        tuple(
            (
                b.get("label"),
                b.get("screen"),
                tuple(b.get("actions") or []),
                tuple(b.get("action_strs") or []),
            )
            for b in screen.get("buttons") or []
        ),
        tuple(
            (
                i.get("display_label"),
                i.get("type"),
                i.get("category"),
                bool(i.get("disabled")),
            )
            for i in screen.get("interactions") or []
        ),
        tuple(str(t).strip() for t in screen.get("texts") or []),
        utility_selection_signature(screen.get("interactions") or []),
        utility_selection_signature(screen.get("buttons") or []),
    )

