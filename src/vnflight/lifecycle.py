"""Shared lifecycle classification for bridge state snapshots."""

from __future__ import annotations

from typing import Any

DEBUG_SCREEN_NAMES = {
    "vnf_command_poller",
    "vnf_player_debug",
    "llm_command_poller",
    "llm_player_debug",
}


def _live_line_frame(raw):
    """A live in-game frame with no request or modal panel in front of the line."""
    state = raw.get("game_state") or {}
    return bool(
        raw.get("status") != "ended"
        and not raw.get("pending_request")
        and (raw.get("context") or {}).get("context") in (None, "in_game")
        and not state.get("modal_overlay_screens"))


def held_for_advance(raw):
    """A held live line is a manual decision, not an idle story stream."""
    state = raw.get("game_state") or {}
    return bool(
        (state.get("playback_status") or {}).get("pause_reason") in (
            "held_for_advance", "fixed_rollback", "dialogue_links")
        and _live_line_frame(raw))


def title_waiting(raw):
    """The game shows its title and waits for a title control.

    The shim's explicit title sample (rule D1/D2, as classify_lifecycle
    reads it), a live stream and no request or command in flight: nothing
    comes until the player acts on Start, Load or another title control.
    """
    screen = raw.get("screen") or {}
    return bool(
        screen.get("title_showing", screen.get("main_menu")) is True
        and raw.get("status") != "ended"
        and not raw.get("pending_request")
        and not raw.get("has_pending_command")
        and not raw.get("has_pending_action"))


def line_held_for_click(raw):
    """The game holds its drawn line for a click and nothing is in flight.

    The rule acts settle on (action_surface.line_awaits_click: auto-advance
    and native AFM off, no pause reason, the shim reports the line or untimed
    pause ends only on a click), read from a bridge /state reply. A command
    still queued or an action still open can move the game on, so the frame
    counts only once neither is outstanding.
    """
    from .action_surface import line_awaits_click
    state = raw.get("game_state") or {}
    return bool(
        line_awaits_click(state.get("playback_status"))
        and not raw.get("has_pending_command")
        and not raw.get("has_pending_action")
        and _live_line_frame(raw))

DISABLED_ACTION_NAMES = {"NullAction", "None", "none"}
def actions_are_disabled(actions: list[Any] | tuple[Any, ...] | None) -> bool:
    """Return True if an action list can only represent a disabled/no-op UI."""
    if not actions:
        return False
    return all(str(action) in DISABLED_ACTION_NAMES for action in actions)


def item_is_disabled(item: dict[str, Any]) -> bool:
    """Shared disabled predicate for scraped buttons/interactions."""
    if item.get("disabled") is True or item.get("is_disabled") is True:
        return True
    if item.get("sensitive") is False or item.get("enabled") is False:
        return True
    # A label's own wording ("... (disabled)") is game text, not state: the
    # shim or a game adapter marks unavailable rows explicitly.
    actions = item.get("actions") or item.get("action_names") or []
    if actions_are_disabled(actions):
        return True
    return False


def item_is_default_focus_chrome(item: dict[str, Any]) -> bool:
    """Return True for default Ren'Py quick-menu widgets from focus fallback.

    One predicate for what is never printed and what act never matches
    partially (target_matching, generated into the shim).
    """
    from .target_matching import control_label_is_hidden_chrome
    return control_label_is_hidden_chrome(item)


def screen_names(screen: dict | None) -> set[str]:
    names = set((screen or {}).get("screens") or [])
    return names - DEBUG_SCREEN_NAMES


def screen_is_menu_only(screen: dict | None) -> bool:
    return screen_names(screen) == {"menu"}


def has_actionable_screen_buttons(screen: dict | None) -> bool:
    for button in (screen or {}).get("buttons") or []:
        if str(button.get("screen") or "") == "quick_menu":
            continue
        if item_is_default_focus_chrome(button):
            continue
        if str(button.get("label", "")).strip() and not item_is_disabled(button):
            return True
    return False


def has_screen_buttons(screen: dict | None) -> bool:
    return any(
        str(b.get("label", "")).strip()
        for b in (screen or {}).get("buttons") or []
    )


def has_pending_request(pending: dict | None) -> bool:
    return bool(
        pending
        and pending.get("type") in ("choice_request", "choices", "input_request")
    )


def pending_kind(pending: dict | None) -> str | None:
    if not pending:
        return None
    ptype = pending.get("type")
    if ptype in ("choice_request", "choices"):
        return "choice"
    if ptype == "input_request":
        return "input"
    return None


def classify_lifecycle(raw: dict | None) -> dict[str, Any]:
    """Classify a raw bridge state into an agent-facing lifecycle phase.

    Raw bridge status is transport-oriented and can briefly say "ended" while
    menus, overlays, or pending requests are still actionable. This helper keeps
    that raw status available while naming the effective state consumers should
    render or act on.
    """
    raw = raw or {}
    raw_status = raw.get("status", "unknown")
    raw_context = (raw.get("context") or {}).get("context")
    pending = raw.get("pending_request")
    game_state = raw.get("game_state") or {}
    screen = raw.get("screen") or {}
    # screen_content is pushed immediately before game_state, while context
    # updates are rate-limited. At the title boundary its explicit
    # store.main_menu sample is therefore newer than a lingering in_game
    # context.
    screen_main_menu_boundary = bool(
        # Rule D1 when the shim publishes it; main_menu alone is the context.
        screen.get("title_showing", screen.get("main_menu")) is True
    )
    context = "main_menu" if screen_main_menu_boundary else raw_context
    if (context == "main_menu" and not screen_main_menu_boundary
            and (raw.get("context") or {}).get("title_context") == "nested"):
        # Rule D: before_main_menu or a scene called from the title is not the
        # title; classify its interactions like ordinary story.
        context = "in_game"
    action_buttons = (
        screen.get("buttons") or []
        if screen_main_menu_boundary
        else game_state.get("screen_buttons", screen.get("buttons")) or []
    )
    screen_for_actions = {
        "buttons": action_buttons
    }
    # Ren'Py reports a bare in_game context while its splash/title interaction
    # is still coming up.  The bridge deliberately does not treat that context
    # alone as gameplay evidence; mirror that contract here instead of telling
    # an agent the game is "playing" before any screen or decision exists.
    awaiting_first_interaction = bool(
        raw.get("gameplay_seen") is False
        and raw_status == "running"
        and raw_context == "in_game"
        and not has_pending_request(pending)
        and not has_actionable_screen_buttons(screen_for_actions)
    )

    pkind = pending_kind(pending)
    has_pending = pkind is not None
    has_actions = has_actionable_screen_buttons(screen_for_actions)
    stale_menu_overlay = bool(
        pkind == "choice"
        and context == "in_game"
        and screen_is_menu_only(screen)
    )
    stale_main_menu_pending = bool(
        pkind == "choice"
        and context in ("main_menu", "menu")
        and has_actions
    )
    suspended_game_menu_pending = bool(
        pkind == "choice" and context == "game_menu"
        and "interactions" in game_state
        and not any(isinstance(item, dict)
                    and (item.get("source") == "choice" or item.get("type") == "choice")
                    for item in (game_state.get("interactions") or []))
    )

    if suspended_game_menu_pending:
        phase = "screen_actions" if has_actions else "menu"
    elif pkind == "input":
        phase = "blocked_on_input"
    elif pkind == "choice" and not stale_main_menu_pending:
        phase = "blocked_on_choice"
    elif has_actions:
        phase = "screen_actions"
    elif raw_status == "ended":
        phase = "ended"
    elif context in ("main_menu", "menu"):
        phase = "menu"
    elif context in ("setup", "preferences"):
        phase = "setup"
    elif awaiting_first_interaction:
        phase = "starting"
    elif held_for_advance(raw):
        phase = "awaiting_advance"
    elif context == "in_game":
        phase = "playing"
    else:
        phase = raw_status

    terminal = raw_status == "ended" and phase == "ended"
    return {
        "raw_status": raw_status,
        "effective_status": phase,
        "context": context,
        "raw_context": raw_context,
        "screen_main_menu_boundary": screen_main_menu_boundary,
        "awaiting_first_interaction": awaiting_first_interaction,
        "terminal": terminal,
        "has_pending": has_pending,
        "pending_kind": pkind,
        "has_screen_actions": has_actions,
        "has_screen_buttons": has_screen_buttons(screen_for_actions),
        "stale_menu_overlay": stale_menu_overlay,
        "stale_main_menu_pending": stale_main_menu_pending,
        "suspended_game_menu_pending": suspended_game_menu_pending,
        "suppress_raw_ended": raw_status == "ended" and not terminal,
    }
