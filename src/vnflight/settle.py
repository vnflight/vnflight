"""Post-action settle observer, zero-callback settle classification, render signatures & story handback helpers."""

from __future__ import annotations

from typing import Any, Callable

from contextvars import ContextVar
import inspect
import re
import time
from types import SimpleNamespace

from .act_settle import (
    ACT_STORY_PAUSE_SECONDS, STORY_CAP_SECONDS, STORY_COMPOSITION_SECONDS, WAIT_IDLE_SECONDS,
    _ACT_POST_ACTION_MIN_WAIT_FLOOR, _ACT_PRE_GAMEPLAY_WAIT_SECONDS, _ACT_SETTLE_CONTINUE,
    _ACT_SETTLE_QUIET_SECONDS, _ACT_SETTLE_STORY_HANDBACK, _ACT_STORY_HANDBACK_SECONDS,
    _ActSettleEvidence, _STORY_ENTRY_LABELS, _act_settle_positive_verdict, _act_settle_verdict,
    _post_action_sample_is_after, navigation_receipt_completed, story_handback_seconds,
    text_follows_remaining,
)
from .action_surface import (
    _utility_selection_signature, auto_reading_line, line_awaits_click, line_held_by_playback,
    playback_in_progress, playback_shortcut, screen_signature, selectable_row,
    utility_selection_signature,
)
from .call_scope import cancellation_requested
from .delivery_ownership import ActionDeliveryOwnership
from .format import (
    PresentedSurface, _button_category_value, _button_display_label, _categorize_button,
    _is_suppressed_pending_choice, _normalize_label, categorize_buttons_indexed, get_category_meta,
    has_selectable_prompt_button, interaction_is_numbered_control, presented_controls,
)
from .presented_table import _pending_request_id, poll_unpublished, same_row

_STORY_TRANSITION_DRAIN_CHUNK_SECONDS = 8.0
_SUCCESSOR_DECISION_CATEGORIES = ("choices", "topics", "shop")
_SUCCESSOR_SETTLED_BY = frozenset(
    {"interaction_successor", "native_choice_screen_successor", "choice_request_successor"}
)


def _call_with_timeout(method: Callable[..., Any], timeout: float) -> Any:
    """Pass a bounded timeout when the client method supports that contract."""
    try:
        parameters = inspect.signature(method).parameters.values()
        supports_timeout = any(
            parameter.name == "timeout"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        supports_timeout = True
    if supports_timeout:
        return method(timeout=max(0.0, timeout))
    return method()


def button_labels(screen: dict | None) -> list[str]:
    """Return non-empty button labels from a screen snapshot."""
    if not screen:
        return []
    return [
        str(btn.get("label", "")).strip()
        for btn in screen.get("buttons", [])
        if str(btn.get("label", "")).strip()
    ]


def is_single_enter_screen(screen: dict | None) -> bool:
    """True for Roadwarden's transient one-button Enter shell."""
    return button_labels(screen) == ["Enter"]


def restore_prefetched_events(client: Any, events: list[dict]) -> None:
    """Put internally-polled events back so the next wait can format them."""
    if not events:
        return
    try:
        ActionDeliveryOwnership._restore_held_events(client, events)
    except Exception:
        pass


def poll_preserving_events(client: Any, *, timeout: float=0.0, include_prefetched: bool=True) -> list[dict]:
    """Poll a client without consuming events from the caller's next wait."""
    events = poll_unpublished(client, timeout=timeout, include_prefetched=include_prefetched)
    restore_prefetched_events(client, events)
    return events


def rendered_state_signature(rendered: dict | None) -> tuple:
    """Compact signature for formatted state/wait changes."""
    rendered = rendered or {}
    data = rendered.get("_data") or {}
    pending = data.get("pending") or {}
    buttons = data.get("buttons") or []
    return (
        data.get("status"), pending.get("id"),
        tuple((b.get("label"), b.get("screen", ""), bool(b.get("disabled"))) for b in buttons),
        rendered.get("text"), rendered.get("pending"), rendered.get("buttons"), rendered.get("brief"),
        rendered.get("_footer"), utility_selection_signature(data.get("_interactions") or []),
        utility_selection_signature(buttons),
    )


def rendered_ended(rendered: dict | None) -> bool:
    """One 'the game has ended' rule for both state and wait render shapes."""
    rendered = rendered if isinstance(rendered, dict) else {}
    data = rendered.get("_data")
    if not isinstance(data, dict):
        data = {}
    return bool(
        rendered.get("stream_closed")
        or data.get("stream_closed")
        or data.get("_closure_pending")
        or data.get("status") == "ended"
    )


def rendered_action_surface_signature(rendered: dict | None) -> tuple:
    """Decision, controls, and screen identity changed by an action landing."""
    rendered = rendered or {}
    data = rendered.get("_data") or {}
    pending = data.get("pending")
    if not isinstance(pending, dict):
        pending = {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw")
    if not isinstance(raw, dict):
        raw = {}
    buttons = [b for b in data.get("buttons") or [] if isinstance(b, dict)]
    return (
        raw.get("id") or pending.get("id"),
        tuple(
            (c.get("label"), bool(c.get("disabled")))
            if isinstance(c, dict)
            else (str(c), False)
            for c in pending.get("choices") or []
        ),
        tuple((b.get("label"), b.get("screen", ""), bool(b.get("disabled"))) for b in buttons),
        rendered.get("pending") or "",
        rendered.get("buttons") or "",
        utility_selection_signature(data.get("_interactions") or []),
        utility_selection_signature(buttons),
        tuple(str(tag) for tag in data.get("_modal_overlay_screens") or []),
        rendered_ended(rendered),
    )


def wait_for_stable_change(*, fetch: Callable[[], T | None], signature: Callable[[T | None], tuple], initial: T | None=None, initial_signature: tuple | None=None, timeout: float=3.0, settle_delay: float=0.6, poll_interval: float=0.3, accept: Callable[[T], bool] | None=None, return_initial_when_stable: bool=False, interrupted: Callable[[], bool] | None=None, clock: Callable[[], float] | None=None, sleep: Callable[[float], None] | None=None) -> T | None:
    """Return the latest value after it changes and remains stable briefly."""
    _now = time.monotonic if clock is None else clock
    _sleep = time.sleep if sleep is None else sleep
    current = initial
    current_sig = initial_signature
    if current is not None and current_sig is None:
        current_sig = signature(current)

    last_observed = current
    changed_value = None
    changed_sig = None
    changed_at = None
    initial_stable_since = _now()
    deadline = initial_stable_since + timeout

    while _now() < deadline:
        if cancellation_requested() or (interrupted and interrupted()):
            break
        _sleep(poll_interval)
        fresh = fetch()
        if fresh is None:
            continue
        last_observed = fresh
        fresh_sig = signature(fresh)
        now = _now()
        if current_sig is not None and fresh_sig == current_sig:
            changed_value = changed_sig = changed_at = None
            if (
                return_initial_when_stable
                and accept is None
                and now - initial_stable_since >= settle_delay
            ):
                return fresh
            continue
        initial_stable_since = now
        if accept is not None and not accept(fresh):
            changed_value = changed_sig = changed_at = None
            continue
        if fresh_sig != changed_sig:
            changed_value = fresh
            changed_sig = fresh_sig
            changed_at = now
            continue
        if changed_at is None or now - changed_at >= settle_delay:
            return fresh

    return changed_value if changed_value is not None else last_observed


class StoryWindow:
    """Track story arrivals separately from screen and status refreshes."""

    _DIGIT_RUN_RE = re.compile(r"\d+")

    def __init__(self, since: float | None, seconds: float, idle_seconds: float | None, *, now: float | None=None, clock: Callable[[], float] | None=None) -> None:
        self._clock = clock
        self.started = since
        self.seconds = seconds
        self.idle_seconds = idle_seconds
        self.last_activity = ((time.monotonic() if clock is None else clock()) if now is None else now)
        self.last_story = None
        self._screen_lines = {}
        self._panels = {}
        # Asked now and then during silence: does the game play something
        # that has no text, such as a video? Given the seconds it may take.
        self.still_playing: Callable[[float], bool] | None = None
        # When the call itself ends, whatever plays.
        self.call_ends: float | None = None
        self._asked_playing = self.last_activity

    def new_story(self, event: dict) -> bool:
        """Clock evidence only. Always deliver the original, unfiltered batch."""
        if event.get("late_delivery"):
            return False
        if event.get("type") not in ("screen_text", "screen_content"):
            return True
        texts = event.get("passive_overlay_delta", event.get("texts"))
        if not isinstance(texts, (list, tuple)):
            texts = (event.get("text"),)
        panel = event.get("overlay_texts")
        fresh = False
        if isinstance(panel, (list, tuple)) and "passive_overlay_delta" in event:
            owner = tuple(
                str(tag)
                for tag in event.get("overlay_screens") or event.get("screens") or ()
            )
            previous = self._panels.get(owner, ())
            retained = len(panel) - len(texts)
            scrolled = (
                0 < retained < len(previous)
                and previous[-retained:] == tuple(panel[:retained])
                and previous[:retained] != previous[-retained:]
            )
            fresh = (len(panel) > len(previous) or scrolled) and any(
                str(line or "").strip() for line in texts
            )
            if owner not in self._panels and len(self._panels) >= 32:
                self._panels.pop(next(iter(self._panels)))
            self._panels[owner] = tuple(panel)
        for line in texts:
            text = str(line or "").strip()
            if text:
                key = self._DIGIT_RUN_RE.sub("#", text)
                if key not in self._screen_lines:
                    if len(self._screen_lines) >= 1024:
                        self._screen_lines.pop(next(iter(self._screen_lines)))
                    self._screen_lines[key] = None
                    fresh = True
        return fresh

    def observe(self, now: float) -> None:
        if self.started is None:
            self.started = now
        self.last_story = self.last_activity = now

    def _hold_while_playing(self, now: float) -> None:
        """A playing video is activity: silence counts from its end."""
        if (self.still_playing is None or self.idle_seconds is None or self.capped(now)
                or now < max(self.last_activity, self._asked_playing) + PLAYING_RECHECK_SECONDS):
            return
        left = 1.0
        if self.call_ends is not None:
            if self.last_activity + self.idle_seconds >= self.call_ends:
                return  # Silence cannot end this call before its own limit.
            left = min(left, self.call_ends - now)
            if left <= 0:
                return
        self._asked_playing = now
        if self.still_playing(left):
            self.last_activity = now

    def idle_remaining(self, now: float) -> float:
        self._hold_while_playing(now)
        return max(0.0, self.last_activity + self.idle_seconds - now)

    def idle(self, now: float) -> bool:
        return self.idle_seconds is not None and not self.idle_remaining(now)

    def capped(self, now: float) -> bool:
        return self.started is not None and now - self.started >= self.seconds

    @property
    def deadline(self) -> float:
        self._hold_while_playing(time.monotonic() if self._clock is None else self._clock())
        return min(self.started + self.seconds, self.last_activity + self.idle_seconds)


# During silence, how often the idle clock asks whether a video plays.
PLAYING_RECHECK_SECONDS = 5.0
STORY_READ = ContextVar("story_read", default=None)


class WaitStoryHandback:
    """Deliver batches to the caller first, then test story and decision boundaries."""

    _STORY_EVENT_TYPES = (
        "narration", "dialogue", "notification", "auto_skipped", "screen_text", "screen_content",
    )
    _DECISION_EVENT_TYPES = (
        "choice_request", "input_request", "left_to_title", "process_exiting", "process_gone",
        "reservation_ended",
    )
    _RESOLVED_EVENT_TYPES = (
        "choice_resolved", "choice_withdrawn", "request_resolved", "input_resolved",
    )
    caption_probe: str | None = None

    def __init__(self, inner: Callable[[Any], Any] | None, *, seconds: float, armed: bool, since: float | None=None, idle_seconds: float | None=None, answered_requests: tuple=(), window: StoryWindow | None=None, clock: Callable[[], float] | None=None) -> None:
        self._clock = clock
        self._answered_requests = answered_requests
        self._inner = inner
        self._armed = armed
        self.window = window or STORY_READ.get() or StoryWindow(
            since, seconds, idle_seconds, clock=clock
        )
        self._saw_story = False
        self.idle_fired = False
        self.fired = False

    def _now(self, now: float | None=None) -> float:
        if now is not None:
            return now
        return time.monotonic() if self._clock is None else self._clock()

    def caption_received(self, pending: Any) -> bool:
        if not self.caption_probe:
            return False
        if not self._armed or (self.caption_probe == "first" and self._saw_story):
            return True
        return bool(
            isinstance(pending, dict)
            and pending.get("id")
            and pending["id"] not in self._answered_requests
            and not pending.get("_auto_advancing")
        )

    def poll_budget(self, remaining: float, *, now: float | None=None) -> float:
        if self.caption_probe:
            return remaining
        if self._armed and self.window.idle_seconds is not None:
            until = (
                self.window.deadline
                if self._saw_story
                else (self.window.last_activity + self.window.idle_seconds)
            )
            if self.window.still_playing is not None:
                remaining = min(remaining, PLAYING_RECHECK_SECONDS)
            return min(remaining, max(0.1, until - self._now(now)))
        return remaining

    def __call__(self, batch: Any, *, now: float | None=None) -> bool | None:
        if self._inner is not None:
            inner_verdict = self._inner(batch)
            if inner_verdict:
                return inner_verdict
        if not self._armed:
            return None
        current_now = self._now(now)
        spent = {
            row.get("request_id") or row.get("id")
            for row in batch or ()
            if isinstance(row, dict) and row.get("type") in self._RESOLVED_EVENT_TYPES
        }
        for event in batch or ():
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type in ("choice_request", "input_request") and any(
                key and (key in self._answered_requests or key in spent)
                for key in (event.get("id"), event.get("logical_request_id"))
            ):
                continue
            if event_type in self._DECISION_EVENT_TYPES and not event.get("_auto_advancing"):
                self._armed = False
                return None
            if event_type in self._STORY_EVENT_TYPES:
                if not self.window.new_story(event):
                    continue
                self._saw_story = True
                self.window.observe(current_now)
        if self.caption_probe:
            return None
        if self.window.idle(current_now):
            self.idle_fired = self.window.last_story is None
            self.fired = not self.idle_fired
            return True
        if not self.window.capped(current_now) or not self._saw_story:
            return None
        self.fired = True
        return True


# ---------------------------------------------------------------------------
# Pure rendered-output, surface-change & playback-boundary predicates
# ---------------------------------------------------------------------------


def _is_story_decision_button(btn: object, categories: tuple=('choices', 'topics')) -> bool:
    """An enabled screen button that offers a story decision (choices, topics)."""
    return (
        isinstance(btn, dict)
        and not btn.get("disabled")
        and btn.get("enabled", True) is not False
        and (_button_category_value(btn) or _categorize_button(btn)) in categories
    )


def _decision_button_labels(rendered: dict | None) -> frozenset[str]:
    """The normalized labels of the decision buttons *rendered* draws."""
    data = rendered.get("_data") if isinstance(rendered, dict) else None
    buttons = data.get("buttons") if isinstance(data, dict) else None
    return frozenset(
        _normalize_label(str(btn.get("label") or ""))
        for btn in (buttons if isinstance(buttons, list) else ())
        if _is_story_decision_button(btn, _SUCCESSOR_DECISION_CATEGORIES)
    )


def _button_decision_successor(rendered: dict | None, pre_rendered: dict | None, pre_left: bool=False) -> bool:
    """Does *rendered* draw a new decision as buttons, not the pre-click one?"""
    shown = _decision_button_labels(rendered)
    return bool(shown) and (pre_left or shown != _decision_button_labels(pre_rendered))


def _game_screen_labels(rendered: dict | None) -> set[str]:
    """Labels of the enabled buttons a game screen draws, without the quick menu."""
    return {_normalize_label(str(button.get("label") or ""))
            for button in ((rendered or {}).get("_data") or {}).get("buttons") or ()
            if isinstance(button, dict) and selectable_row(button)
            and button.get("screen") not in ("quick_menu", "menu", "_focus_list")}


def _shown_texts(rendered: dict | None) -> tuple[set[str], set[str]]:
    """The question texts *rendered* shows and the called screens that are up."""
    data = (rendered or {}).get("_data") or {}
    texts = {str(text).strip() for text in data.get("_screen_texts") or ()} - {""}
    owners = {str(tag) for key in ("_screen_text_owners", "_live_prompt_screens") for tag in data.get(key) or () if tag}
    return texts, owners


def _other_screen_shown(rendered: dict | None, pre_rendered: dict | None) -> bool:
    """Was another called screen with only text (a chapter card) shown since the act?

    It is still up, or it already closed and is told as story. Text of the
    answered screen itself proves nothing: it can be redrawn while it closes.
    """
    before, asked = _shown_texts(pre_rendered)
    texts, owners = _shown_texts(rendered)
    if not before or not asked:
        return False
    if texts and owners and not owners & asked and not texts & before and not _game_screen_labels(rendered):
        return True
    return any(
        isinstance(row, dict) and row.get("source") == "screen_text" and not row.get("passive_overlay_snapshot")
        and row.get("_screen_tags") and not set(map(str, row["_screen_tags"])) & (asked | owners)
        and str(row.get("text") or "").strip() not in texts | before | {""}
        for row in ((rendered or {}).get("_data") or {}).get("story") or ())


def _asks_something_else(rendered: dict | None, pre_rendered: dict | None) -> bool:
    """Does a game screen offer buttons under a question the answered one did not show?"""
    texts, before = _shown_texts(rendered)[0], _shown_texts(pre_rendered)[0]
    return bool(texts and before) and not texts & before and bool(_game_screen_labels(rendered))


def _has_actionable_rendered_state(rendered: dict) -> bool:
    """True when rendered state has a real decision, not just quick nav."""
    data = rendered.get("_data") or {}
    pending = data.get("pending")
    if pending:
        if pending.get("type") != "choice":
            return True
        return any(
            not _is_suppressed_pending_choice(c) and selectable_row(c)
            for c in pending.get("choices", [])
        )
    for button in data.get("buttons") or []:
        if not selectable_row(button):
            continue
        screen = button.get("screen", "")
        if screen not in ("quick_menu", "menu"):
            return True
    return False


def _rendered_numbered_controls(rendered: dict) -> bool:
    """Does the reply number a control (or hold a non-menu request)?"""
    data = rendered.get("_data") or {}
    pending = data.get("pending")
    if pending and pending.get("type") != "choice":
        return True
    try:
        return any(row.get("number") is not None for row in presented_controls(data, rendered))
    except ValueError:
        return False


def _rendered_successor_controls(rendered: dict) -> bool:
    """Does this reply hold a selectable control the reader can act on?"""
    if _rendered_numbered_controls(rendered):
        return True
    data = rendered.get("_data") or {}
    buttons = [b for b in data.get("buttons") or () if isinstance(b, dict)]
    numbered = (
        [row for section, _cat, row in PresentedSurface(data).rows if section == "buttons"]
        if buttons
        else []
    )

    def paired_button(row):
        if not isinstance(row, dict) or row.get("source") != "button":
            return None
        if row.get("id") is not None:
            matches = [b for b in buttons if b.get("id") == row.get("id")]
        else:
            key = (row.get("screen", ""), _button_display_label(row))
            matches = [
                b
                for b in buttons
                if b.get("id") is None and (b.get("screen", ""), _button_display_label(b)) == key
            ]
        return matches[0] if len(matches) == 1 else None

    def numbered_control(row):
        button = paired_button(row)
        if button is not None:
            return any(same_row(button, shown) for shown in numbered)
        return interaction_is_numbered_control(row, data.get("_button_categories"))

    return any(numbered_control(row) for row in data.get("_decision_interactions") or ())


def _meaningful_rendered_output(rendered: dict) -> bool:
    if rendered.get("status"):
        return True
    if rendered.get("story"):
        return True
    text = str(rendered.get("text") or "").strip()
    if text and text != "(no new events)":
        return True
    if rendered.get("screen_text"):
        return True
    if _has_actionable_rendered_state(rendered):
        return True
    return False


def _rendered_has_story_text(rendered: dict) -> bool:
    text = str(rendered.get("text") or "").strip()
    if rendered.get("story"):
        return True
    return bool(text and text != "(no new events)") or bool(rendered.get("screen_text"))


def _rendered_has_script_story(rendered: dict | None) -> bool:
    """True when rendered output carries the game's own say/narration lines."""
    story = ((rendered or {}).get("_data") or {}).get("story")
    if not isinstance(story, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("type") in ("dialogue", "narration")
        and item.get("source") != "screen_text"
        and str(item.get("text") or "").strip()
        for item in story
    )


def _visible_output_signature(rendered: dict | None) -> tuple:
    rendered = rendered or {}
    return (
        rendered.get("text") or "", tuple(repr(item) for item in (rendered.get("story") or [])),
        rendered.get("screen_text") or "", rendered.get("pending") or "", rendered.get("buttons") or "",
        rendered.get("brief") or "", rendered.get("status") or "", rendered.get("_footer") or "",
        bool(rendered.get("stream_closed")),
    )


def _has_game_menu_controls(rendered: dict | None) -> bool:
    """The game menu's own page controls (the `menu` screen) are rendered."""
    return any(
        isinstance(button, dict) and button.get("screen") == "menu" and not button.get("disabled")
        for button in (((rendered or {}).get("_data") or {}).get("buttons") or ())
    )


def _action_surface_changed(rendered: dict | None, pre_surface_sig: tuple | None, *, game_menu: bool=False) -> bool:
    if not isinstance(rendered, dict) or pre_surface_sig is None:
        return False
    if not (_meaningful_rendered_output(rendered) or (game_menu and _has_game_menu_controls(rendered))):
        return False
    return rendered_action_surface_signature(rendered) != pre_surface_sig


def _rendered_surface_left_pre_act_screen(rendered: dict | None, pre_surface_sig: tuple | None, *, game_menu: bool=False) -> bool:
    """True when *rendered* is a new actionable surface, not the pre-act one."""
    if not isinstance(rendered, dict):
        return False
    if not (
        _has_actionable_rendered_state(rendered)
        or (game_menu and _has_game_menu_controls(rendered))
    ):
        return False
    return _action_surface_changed(rendered, pre_surface_sig, game_menu=game_menu)


def _rendered_choice_labels(rendered: dict | None) -> list[str]:
    data = (rendered or {}).get("_data") or {}
    pending = data.get("pending") or {}
    labels = []
    if isinstance(pending, dict):
        for choice in pending.get("choices") or []:
            label = choice.get("label") if isinstance(choice, dict) else choice
            label = str(label or "").strip()
            if label:
                labels.append(_normalize_label(label))
    if labels:
        return labels
    raw = data.get("_pending_raw") or {}
    for choice in raw.get("choices") or []:
        label = (choice.get("label") or choice.get("caption")) if isinstance(choice, dict) else choice
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _rendered_button_labels(rendered: dict | None) -> list[str]:
    data = (rendered or {}).get("_data") or {}
    labels = []
    for button in data.get("buttons") or []:
        label = button.get("label") if isinstance(button, dict) else button
        label = str(label or "").strip()
        if label:
            labels.append(_normalize_label(label))
    return labels


def _rendered_has_map_buttons(rendered: dict | None) -> bool:
    data = (rendered or {}).get("_data") or {}
    for button in data.get("buttons") or []:
        if not isinstance(button, dict):
            continue
        marker = " ".join(
            str(button.get(key) or "") for key in ("screen", "label", "_category")
        ).lower()
        if "map" in marker:
            return True
    return False


def _rendered_buttons_repeat_pre_choices(rendered: dict | None, pre_rendered: dict | None) -> bool:
    pre_labels = set(_rendered_choice_labels(pre_rendered))
    btn_labels = set(_rendered_button_labels(rendered))
    return bool(pre_labels and btn_labels and pre_labels <= btn_labels)


def _playback_status(rendered: dict) -> object:
    return rendered.get("playback_status") or (rendered.get("_data") or {}).get("playback_status")


def _auto_advance_off(rendered: dict) -> bool:
    return line_held_by_playback(_playback_status(rendered))


def _line_awaits_click(rendered: dict) -> bool:
    return line_awaits_click(_playback_status(rendered))


def _line_held_for_click(rendered: dict) -> bool:
    return (
        _line_awaits_click(rendered)
        and _rendered_has_story_text(rendered)
        and not rendered.get("pending")
        and not (rendered.get("_data") or {}).get("pending")
    )


def _pending_auto_advancing(rendered: dict) -> bool:
    """Is a sole option the game takes by itself what this reply shows?"""
    data = rendered.get("_data") or {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw")
    if isinstance(raw, dict) and raw.get("type") == "choice_request":
        return raw.get("_auto_advancing") is True and bool(
            rendered.get("pending") or data.get("pending")
        )
    if (
        rendered.get("_sole_option_auto_advancing") is True
        or data.get("_sole_option_auto_advancing") is True
    ):
        return True
    return bool(rendered.get("pending") or data.get("pending")) and (
        isinstance(raw, dict) and raw.get("_auto_advancing") is True
    )


def _only_menu_shortcut(rendered: dict, *, include_navigation: bool=False, toolbar: bool=False) -> bool:
    data = rendered.get("_data") or {}
    if any(
        data.get(k)
        for k in (
            "_live_prompt_screens", "_overlay_active", "_modal_overlay_screens", "timed_choice",
            "pending",
        )
    ):
        return False
    rows = [r for r in data.get("_interactions") or () if isinstance(r, dict) and selectable_row(r)]
    if toolbar:
        return bool(rows) and all(
            row.get("source") == "button" and playback_shortcut(row) for row in rows
        )
    return (
        len(rows) == 1
        and rows[0].get("source") == "button"
        and not rows[0].get("modal")
        and rows[0].get("action_names") == ["ShowMenu"]
        and (
            rows[0].get("screen") == "_focus_list"
            or (include_navigation and rows[0].get("type") == "nav")
        )
    )


def _automatic_passage_frame(rendered: dict) -> bool:
    """An advancing line, including a redraw beside a lone menu shortcut."""
    status = _playback_status(rendered)
    if auto_reading_line(status):
        return True
    return (
        isinstance(status, dict)
        and status.get("line_awaits_click") is False
        and bool(status.get("native_afm_enabled"))
        and playback_in_progress(status)
        and _only_menu_shortcut(rendered)
    )


def _owned_passage_continues(rendered: dict) -> bool:
    if _automatic_passage_frame(rendered):
        return True
    status = _playback_status(rendered)
    return (
        isinstance(status, dict)
        and status.get("auto_advance_requested")
        and status.get("line_awaits_click") is False
        and playback_in_progress(status)
        and _rendered_has_script_story(rendered)
    )


def _delivered_rollback_hold(rendered: dict) -> bool:
    data = rendered.get("_data") or {}
    status = _playback_status(rendered)
    return (
        isinstance(status, dict)
        and status.get("pause_reason") == "held_for_advance"
        and any(
            row.get("type") == "game_resumed" and row.get("reason") == "rollback"
            for row in rendered.get("lifecycle") or data.get("lifecycle") or ()
        )
    )


def _rendered_game_controls(rendered: dict, *, compact_only: bool=False) -> bool:
    """Does the reply list buttons beyond persistent navigation and HUD info?"""
    data = rendered.get("_data") or {}
    if "buttons" not in data:
        return not compact_only and bool(rendered.get("buttons"))
    enabled = [
        row for row in data.get("buttons") or () if isinstance(row, dict) and selectable_row(row)
    ]
    if not enabled:
        return False
    if not compact_only and has_selectable_prompt_button(dict(data, buttons=enabled)):
        return True
    try:
        categories = set(categorize_buttons_indexed(enabled))
        if compact_only or auto_reading_line(_playback_status(rendered)):
            meta, _ = get_category_meta(data.get("_button_categories"))
            game = categories - {"navigation", "info"}
            compact = {cat for cat in game if cat in meta and meta[cat][2]}
            if (
                compact
                and compact == game
                and auto_reading_line(_playback_status(rendered))
                and not has_selectable_prompt_button(dict(data, buttons=enabled))
            ):
                return False
            if compact_only:
                return bool(compact)
    except Exception:
        return not compact_only
    if not categories or categories - {"navigation", "info"}:
        return True
    if len(enabled) == 1:
        if enabled[0].get("screen") == "_focus_list" and _automatic_passage_frame(rendered):
            return False
        if _rendered_has_script_story(rendered) and _only_menu_shortcut(
            rendered, include_navigation=True
        ):
            return False
    return (
        len(enabled) == 1
        and enabled[0].get("screen") not in (None, "", "quick_menu", "hud")
        and bool(enabled[0].get("label"))
        and "navigation" in categories
    )


def _story_tail_has_boundary(rendered: dict, *, allow_derived_terminal: bool=False) -> bool:
    """True when a story-tail drain reached a real presentation boundary."""
    del allow_derived_terminal
    if (
        rendered_ended(rendered)
        or rendered.get("_title_boundary")
        or rendered.get("_foreign_action_boundary")
        or _delivered_rollback_hold(rendered)
    ):
        return True
    data = rendered.get("_data") or {}
    modal = bool(data.get("_overlay_active") or data.get("_modal_overlay_screens"))
    if _line_held_for_click(rendered):
        return True
    if modal:
        return _has_actionable_rendered_state(rendered)
    if _pending_auto_advancing(rendered):
        return False
    return _rendered_numbered_controls(rendered) or _rendered_game_controls(rendered, compact_only=True)


def wait_reached_stop(result: dict) -> bool:
    """Did this wait() reply reach a point a looping caller stops at?"""
    return bool(
        result.get("_ended_by") in ("held_line", "decision", "game_ended", "interrupted")
        or any(
            result.get(key)
            for key in ("pending", "buttons", "stream_closed", "error", "_title_boundary")
        )
    )


def _completed_image_click(transaction: dict, result: dict) -> bool:
    label = (
        transaction.get("resolved_label")
        or transaction.get("label")
        or result.get("resolved_label")
        or result.get("label")
    )
    return (
        transaction.get("resolved_as") == "button"
        and transaction.get("transaction_state") == "settled"
        and transaction.get("click_executed") is True
        and "[image button, " in str(label)
    )


def _before_first_line(rendered: dict) -> bool:
    return (
        _only_menu_shortcut(rendered, include_navigation=True)
        and not _story_tail_has_boundary(rendered)
        and not _rendered_has_story_text(rendered)
        and not any(
            rendered.get(key)
            for key in ("error", "pending", "_outage_reported", "unread_story")
        )
    )


def _nothing_shown_yet(rendered: dict) -> bool:
    """Has the reply nothing to read, answer or operate, beside the quick menu?"""
    data = rendered.get("_data") if isinstance(rendered.get("_data"), dict) else {}
    every = [row for row in data.get("_interactions") or () if isinstance(row, dict)]
    # A title may be drawn by a screen of any name, "menu" included.
    if every and (rendered.get("_title_boundary") or data.get("title_showing") or data.get("_title_controls")):
        return False
    # So may the question the game waits for.
    if has_selectable_prompt_button(data):
        return False
    rows = [row for row in every if row.get("screen") not in ("quick_menu", "menu")]
    return not (
        _rendered_has_story_text(rendered)
        or _story_tail_has_boundary(rendered)
        or any(rendered.get(key) for key in (
            "error", "pending", "screen_text", "_outage_reported", "unread_story", "stream_closed"))
        or data.get("timed_choice")
        or _line_awaits_click(rendered)
        or any(isinstance(row, dict) and row.get("operations")
               for row in rendered.get("input_controls") or data.get("input_controls") or ())
        or (rows and not _only_menu_shortcut(rendered, include_navigation=True))
        or (not every and rendered.get("buttons")))


def _rendered_new_controls(rendered: dict, pre_rendered: dict | None) -> bool:
    """Does *rendered* offer something to operate that the pre-act screen did not?"""

    def parts(render):
        if not isinstance(render, dict):
            return [], []
        data = render.get("_data") if isinstance(render.get("_data"), dict) else {}
        buttons = list(render.get("buttons") or []) + list(data.get("buttons") or [])
        controls = list(render.get("input_controls") or []) + list(data.get("input_controls") or [])
        return [b for b in buttons if isinstance(b, dict)], controls

    buttons, controls = parts(rendered)
    if any(isinstance(row, dict) and row.get("operations") for row in controls):
        return True
    enabled = [b for b in buttons if b.get("label") and selectable_row(b)]
    labels = {_normalize_label(str(b["label"])) for b in enabled}
    categories = {}
    try:
        for category, rows in categorize_buttons_indexed(enabled).items():
            for row in rows:
                categories[_normalize_label(str(row.get("label") or ""))] = category
    except Exception:
        pass
    before = {
        _normalize_label(str(b.get("label") or ""))
        for b in parts(pre_rendered)[0]
        if selectable_row(b)
    }
    for b in enabled:
        label = _normalize_label(str(b["label"]))
        if label in before:
            continue
        category = b.get("_category") or categories.get(label)
        if category in ("navigation", "info") and (
            len(labels) > 1
            or b.get("screen") == "quick_menu"
            or (b.get("screen") == "_focus_list" and _automatic_passage_frame(rendered))
        ):
            continue
        return True
    return False


def _rendered_text_follows(client: Any, rendered: dict, now: float | None=None) -> bool:
    """Is this reply's surface one whose declared text is still on its way?"""
    data = rendered.get("_data") or {}
    marker = rendered.get("_text_follows") or data.get("_text_follows")
    if not isinstance(marker, dict) or rendered_ended(rendered):
        return False
    state = getattr(client, "__dict__", None)
    if not isinstance(state, dict):
        return False
    seen = state.setdefault("_text_follows_seen", {})
    return text_follows_remaining(marker, seen, time.monotonic() if now is None else now) > 0


def _button_runs_start_action(result: dict, pre_rendered: dict | None, *, button_context: bool=False, target: object=None, actions: frozenset[str]=frozenset({'Start'})) -> bool:
    """Does the clicked button run Ren'Py's Start(), whatever its label says?"""
    resolved = result.get("resolved_as")
    if resolved != "button" and not (resolved is None and button_context):
        return False
    if any(str(a) in actions for a in (result.get("actions") or result.get("action_names") or ())):
        return True
    label = str(
        result.get("label")
        or result.get("matched")
        or (target if isinstance(target, str) else "")
        or ""
    ).strip()
    if not label or not isinstance(pre_rendered, dict):
        return False
    data = pre_rendered.get("_data") if isinstance(pre_rendered.get("_data"), dict) else {}
    rows = [
        row
        for key in ("buttons", "_interactions")
        for row in list(pre_rendered.get(key) or []) + list(data.get(key) or [])
        if isinstance(row, dict)
    ]
    wanted = _normalize_label(label)
    return any(
        _normalize_label(str(row.get("display_label") or row.get("label") or "")) == wanted
        and any(str(a) in actions for a in (row.get("action_names") or row.get("actions") or ()))
        for row in rows
    )


def _button_action_is_story_entry(result: dict) -> bool:
    """True for Start-like buttons whose click runs script."""
    if result.get("story_entry") or result.get("_story_entry"):
        return True
    label = str(result.get("label") or result.get("matched") or "").strip().lower()
    return label in _STORY_ENTRY_LABELS


def _click_render_receipt_completed(transaction: Any) -> bool:
    return bool(
        isinstance(transaction, dict)
        and transaction.get("transaction_state") == "settled"
        and transaction.get("settled_by") == "click_render_completed"
        and transaction.get("resolved_as") == "button"
        and transaction.get("click_executed") is True
    )


def _float_param(params: dict, *keys: str, default: float) -> float:
    for key in keys:
        if key not in params:
            continue
        try:
            return float(params[key])
        except (TypeError, ValueError):
            return default
    return default


def _story_transition_drain_deadline(params: dict, default: float=STORY_CAP_SECONDS, *, now: float | None=None) -> float:
    current_now = time.monotonic() if now is None else now
    followup_timeout = params.get("timeout", default)
    try:
        followup_timeout = float(followup_timeout)
    except (TypeError, ValueError):
        followup_timeout = default
    hard_cap = _float_param(
        params, "_story_transition_hard_timeout", "story_transition_hard_timeout",
        default=STORY_CAP_SECONDS,
    )
    deadline = current_now + min(max(0.1, followup_timeout), max(0.1, hard_cap))
    result_deadline = params.get("_result_deadline")
    if isinstance(result_deadline, (int, float)):
        deadline = min(deadline, float(result_deadline))
    return deadline


def _story_transition_idle_deadline(params: dict, hard_deadline: float, *, now: float | None=None) -> float:
    current_now = time.monotonic() if now is None else now
    idle_seconds = _float_param(
        params, "_story_transition_idle_timeout", "story_transition_idle_timeout",
        default=WAIT_IDLE_SECONDS,
    )
    if idle_seconds <= 0:
        return hard_deadline
    window = STORY_READ.get()
    return min(hard_deadline, window.deadline if window else current_now + idle_seconds)


def _story_transition_wait_params(params: dict, hard_deadline: float, idle_deadline: float, *, now: float | None=None) -> dict:
    current_now = time.monotonic() if now is None else now
    remaining = min(hard_deadline, idle_deadline) - current_now
    followup_params = {
        "timeout": min(_STORY_TRANSITION_DRAIN_CHUNK_SECONDS, max(0.1, remaining)), "_min_wait": 1,
    }
    if isinstance(params.get("_result_deadline"), (int, float)):
        followup_params["_result_deadline"] = params["_result_deadline"]
    if "format" in params:
        followup_params["format"] = params["format"]
    if params.get("_ordinary_only"):
        followup_params["_ordinary_only"] = True
        if params.get("_ordinary_action_id") is not None:
            followup_params["_ordinary_action_id"] = params["_ordinary_action_id"]
    return followup_params


def _clamp_chunk_to_handback(followup_params: dict, settle: Any, *, now: float | None=None) -> None:
    """Never let a drain's poll chunk overshoot the story hand-back."""
    if getattr(settle, "quiet_poll", False):
        followup_params["timeout"] = min(
            followup_params.get("timeout", _STORY_TRANSITION_DRAIN_CHUNK_SECONDS),
            _ACT_SETTLE_QUIET_SECONDS,
        )
    handback_at = getattr(settle, "story_handback_at", None) if settle else None
    if handback_at is None:
        return
    current_now = time.monotonic() if now is None else now
    followup_params["timeout"] = min(
        followup_params.get("timeout", _STORY_TRANSITION_DRAIN_CHUNK_SECONDS),
        max(0.1, handback_at - current_now),
    )


# ---------------------------------------------------------------------------
# Zero-callback act-settle observer & post-action classification plans
# ---------------------------------------------------------------------------


_UNSET_SAMPLE = object()
_SKIP_SAMPLE = object()


class _ActSettleObserver:
    """Evaluates act-settle policy over caller-supplied renders and game-state samples.

    Production callers supply ``pre_gameplay_wait_seconds`` and drive post-action
    ``game_state`` sampling at the handler I/O boundary via
    ``needs_post_action_sample()`` + ``sampled_game_state``; direct test callers
    may also supply a ``ctx`` whose ``client.game_state`` stub is sampled when
    ``sampled_game_state`` is omitted.
    """

    _SAMPLE_INTERVAL_SECONDS = 0.5

    def __init__(self, ctx: Any=None, *, pre_surface_sig: tuple | None, story_entry: bool, rescrape_expected: bool, acted_request_id: str | None=None, pre_pending_id: str | None=None, pre_act_seq: int | None=None, allow_empty_probe: bool=False, allow_derived_terminal: bool=False, issued_at: float | None=None, handback_seconds: float | None=None, pre_rendered: dict | None=None, pre_gameplay_wait_seconds: float | None=None, gameplay_seen: bool | None=None) -> None:
        self._ctx = ctx
        self._handback_seconds = handback_seconds
        self._pre_gameplay_wait_seconds = (
            float(pre_gameplay_wait_seconds)
            if isinstance(pre_gameplay_wait_seconds, (int, float))
            else None
        )
        self._gameplay_seen = (gameplay_seen if isinstance(gameplay_seen, bool) else None)
        self._text_follows_seen = {}
        self._pre_rendered = pre_rendered
        self.pre_surface_left = False
        self._other_screen_seen = False
        self._issued_at = (
            float(issued_at) if isinstance(issued_at, (int, float)) else time.monotonic()
        )
        self._pre_surface_sig = pre_surface_sig
        self.pre_game_menu = (
            (((pre_rendered or {}).get("_data") or {}).get("_lifecycle") or {}).get("context")
            == "game_menu"
        )
        self._story_entry = bool(story_entry)
        self._rescrape_expected = bool(rescrape_expected)
        self._stale_request_ids = {
            request_id for request_id in (acted_request_id, pre_pending_id) if request_id
        }
        self._admission_seq = (pre_act_seq if type(pre_act_seq) is int and pre_act_seq > 0 else None)
        self._source_id = None
        self._source_seq = None
        self._allow_derived_terminal = bool(allow_derived_terminal)
        self._empty_probe_rounds = 2 if allow_empty_probe else 0
        self._settled = False
        self._navigation_completed = False
        self._applied = False
        self._pre_gameplay_since = None
        self._post_action_sample = False
        self._last_sample_at = None
        self._story_seen_at = None
        self._story_signature = None
        self._script_story_at = None
        self._script_story_signature = None
        self._settled_story_since = None
        self.verdict = _ACT_SETTLE_CONTINUE
        self.positive = False
        self.story_handback = False
        self._output_seen = False
        self._successor_settled = False

    def note_transaction(self, transaction: Any) -> None:
        """Record the scoped receipt's settle state and acceptance stamp."""
        if not isinstance(transaction, dict):
            return
        state = transaction.get("transaction_state")
        if state == "settled":
            self._settled = True
            self._navigation_completed = navigation_receipt_completed(transaction)
            self._successor_settled = transaction.get("settled_by") in _SUCCESSOR_SETTLED_BY
        if state in {"applied", "settled"} or transaction.get("admission_open"):
            self._applied = True
        source_id = transaction.get("_applied_source_id", transaction.get("_source_id"))
        source_seq = transaction.get("_applied_source_seq", transaction.get("_source_seq"))
        if isinstance(source_id, str) and source_id and type(source_seq) is int:
            if (self._source_id, self._source_seq) != (source_id, source_seq):
                self._post_action_sample = False
                self._last_sample_at = None
            self._source_id = source_id
            self._source_seq = source_seq

    def note_empty_probe(self, produced_output: bool) -> None:
        """Bound the 'the action has not published anything yet' window."""
        if produced_output:
            self._empty_probe_rounds = 0
        elif self._empty_probe_rounds:
            self._empty_probe_rounds -= 1

    def note_game_state_sample(self, sample: Any, *, now: float | None=None) -> bool:
        """Record a post-action game_state sample directly without bridge I/O."""
        if isinstance(now, (int, float)):
            self._last_sample_at = float(now)
        if _post_action_sample_is_after(
            sample, source_id=self._source_id, source_seq=self._source_seq,
            admission_seq=self._admission_seq,
        ):
            self._post_action_sample = True
        return self._post_action_sample

    @property
    def anchored(self) -> bool:
        """True when E2 can be decided at all."""
        return bool(
            (self._source_id is not None and type(self._source_seq) is int)
            or type(self._admission_seq) is int
        )

    def needs_post_action_sample(self, now: float) -> bool:
        """Return True when a fresh post-action ``game_state`` sample is due at *now*."""
        return (
            not self._post_action_sample
            and self.anchored
            and (
                self._last_sample_at is None
                or now - self._last_sample_at >= self._SAMPLE_INTERVAL_SECONDS
            )
        )

    def _sample_is_post_action(self, now: float, sampled_game_state: Any=_UNSET_SAMPLE) -> bool:
        if sampled_game_state is _SKIP_SAMPLE:
            return self._post_action_sample
        if sampled_game_state is not _UNSET_SAMPLE:
            return self.note_game_state_sample(sampled_game_state, now=now)
        if not self.needs_post_action_sample(now):
            return self._post_action_sample
        self._last_sample_at = now
        client = getattr(self._ctx, "client", None)
        game_state_fn = getattr(client, "game_state", None)
        if not callable(game_state_fn):
            return self._post_action_sample
        try:
            sample = _call_with_timeout(game_state_fn, 1.0)
        except Exception:
            sample = None
        return self.note_game_state_sample(sample, now=now)

    def _effective_pre_gameplay_wait_seconds(self, override: float | None=None) -> float:
        if isinstance(override, (int, float)):
            return float(override)
        if self._pre_gameplay_wait_seconds is not None:
            return self._pre_gameplay_wait_seconds
        return float(_ACT_PRE_GAMEPLAY_WAIT_SECONDS)

    def _pre_gameplay(self, now: float, *, gameplay_seen: bool | None=None, pre_gameplay_wait_seconds: float | None=None) -> bool:
        seen = gameplay_seen if isinstance(gameplay_seen, bool) else self._gameplay_seen
        if seen is None:
            client = getattr(self._ctx, "client", None)
            seen = getattr(client, "_last_gameplay_seen", None)
        if seen is not False:
            self._pre_gameplay_since = None
            return False
        if self._pre_gameplay_since is None:
            self._pre_gameplay_since = now
        return now - self._pre_gameplay_since < self._effective_pre_gameplay_wait_seconds(
            pre_gameplay_wait_seconds
        )

    def evidence(self, rendered: Any, *, now: float | None=None, sampled_game_state: Any=_UNSET_SAMPLE, gameplay_seen: bool | None=None, pre_gameplay_wait_seconds: float | None=None) -> _ActSettleEvidence:
        now = time.monotonic() if now is None else now
        rendered = rendered if isinstance(rendered, dict) else {}
        if _rendered_has_story_text(rendered):
            story_signature = (
                rendered.get("text") or "", tuple(repr(item) for item in (rendered.get("story") or [])),
                rendered.get("screen_text") or "",
            )
            if story_signature != self._story_signature:
                self._story_signature = story_signature
                self._story_seen_at = now
        story_flowing = bool(
            self._story_seen_at is not None
            and now - self._story_seen_at <= _ACT_SETTLE_QUIET_SECONDS
        )
        pending_id = _pending_request_id(rendered)
        auto_advancing = _pending_auto_advancing(rendered)
        if (
            not self.pre_surface_left
            and _has_actionable_rendered_state(rendered)
            and _decision_button_labels(rendered) != _decision_button_labels(self._pre_rendered)
        ):
            self.pre_surface_left = True
        self._other_screen_seen = self._other_screen_seen or _other_screen_shown(
            rendered, self._pre_rendered)
        client = getattr(self._ctx, "client", None)
        evidence = _ActSettleEvidence(
            bridge_settled=self._settled,
            navigation_completed=self._navigation_completed,
            post_action_sample=self._sample_is_post_action(now, sampled_game_state),
            decision=not auto_advancing
            and (
                (
                    bool(rendered.get("pending"))
                    and (not pending_id or pending_id not in self._stale_request_ids)
                )
                or _button_decision_successor(rendered, self._pre_rendered, self.pre_surface_left)
                or (
                    self._successor_settled
                    and pending_id not in self._stale_request_ids
                    and _rendered_successor_controls(rendered)
                )
            ),
            auto_advancing=auto_advancing,
            surface_changed=_rendered_surface_left_pre_act_screen(
                rendered, self._pre_surface_sig, game_menu=self.pre_game_menu
            ) or (self._other_screen_seen and _asks_something_else(rendered, self._pre_rendered)),
            story_flowing=story_flowing,
            terminal=bool(rendered_ended(rendered) or rendered.get("_title_boundary")),
            story_boundary=_story_tail_has_boundary(
                rendered, allow_derived_terminal=self._allow_derived_terminal,
            ),
            action_applied=self._applied or self._settled,
            pending_surface=bool(rendered.get("pending")),
            pre_gameplay=self._pre_gameplay(
                now, gameplay_seen=gameplay_seen, pre_gameplay_wait_seconds=pre_gameplay_wait_seconds,
            ),
            story_entry=self._story_entry,
            rescrape_expected=self._rescrape_expected,
            empty_probe_pending=self._empty_probe_rounds > 0,
        )
        tf_owner = client if getattr(client, "__dict__", None) is not None else self
        evidence.text_follows = _rendered_text_follows(tf_owner, rendered, now)
        if _rendered_has_script_story(rendered):
            script = repr(
                [
                    item
                    for item in (rendered.get("_data") or {}).get("story") or ()
                    if isinstance(item, dict)
                    and item.get("type") in ("dialogue", "narration")
                    and item.get("source") != "screen_text"
                ]
            )
            if script != self._script_story_signature:
                self._script_story_signature = script
                self._script_story_at = now
        evidence.story_pausing = bool(
            evidence.action_applied
            and (not story_flowing or _automatic_passage_frame(rendered))
            and self._script_story_at is not None
            and now - self._script_story_at <= ACT_STORY_PAUSE_SECONDS
            and not (
                evidence.decision
                or evidence.terminal
                or evidence.story_boundary
                or evidence.pending_surface
                or _rendered_game_controls(rendered)
                or _rendered_new_controls(rendered, self._pre_rendered)
                or _line_awaits_click(rendered)
            )
        )
        if evidence.action_applied and evidence.story_flowing:
            if self._settled_story_since is None:
                self._settled_story_since = self._story_seen_at or now
        else:
            self._settled_story_since = None
        if self._settled_story_since is not None:
            evidence.settled_story_seconds = now - self._issued_at
        evidence.handback_seconds = self._handback_seconds
        return evidence

    def judge(self, rendered: Any, *, now: float | None=None, sampled_game_state: Any=_UNSET_SAMPLE, gameplay_seen: bool | None=None, pre_gameplay_wait_seconds: float | None=None) -> str:
        """Evaluate the policy against the currently rendered output."""
        evidence = self.evidence(
            rendered, now=now, sampled_game_state=sampled_game_state, gameplay_seen=gameplay_seen,
            pre_gameplay_wait_seconds=pre_gameplay_wait_seconds,
        )
        if isinstance(rendered, dict) and _meaningful_rendered_output(rendered):
            self._output_seen = True
        positive = _act_settle_positive_verdict(evidence)
        self.positive = positive is not None
        self.verdict = _act_settle_verdict(evidence)
        if self.verdict == _ACT_SETTLE_STORY_HANDBACK:
            self.story_handback = True
        return self.verdict

    @property
    def story_handback_at(self) -> float | None:
        if self._settled_story_since is None:
            return None
        return self._issued_at + (
            _ACT_STORY_HANDBACK_SECONDS
            if self._handback_seconds is None
            else self._handback_seconds
        )

    @property
    def quiet_poll(self) -> bool:
        return self._settled and self._output_seen

    @property
    def handback_clock_running(self) -> bool:
        return self._settled_story_since is not None

    @property
    def preempts(self) -> bool:
        return self.positive and self.verdict != _ACT_SETTLE_CONTINUE


def build_initial_action_wait_plan(params: dict[str, Any], *, remaining_timeout: float, story_window_setting: Any, acted_request_id: str | None, pre_pending_id: str | None, now: float, handback_seconds_fn: Callable[..., float] | None=None) -> tuple[Any, Any, Any, Any]:
    """Build the scoped post-action wait envelope and story-handback window."""
    raw_issued = params.get("_act_issued_at")
    issued_at = float(raw_issued) if isinstance(raw_issued, (int, float)) else float(now)
    raw_deadline = params.get("_result_deadline")
    act_deadline = (
        float(raw_deadline)
        if isinstance(raw_deadline, (int, float))
        else float(now) + remaining_timeout
    )
    compute_handback = story_handback_seconds if handback_seconds_fn is None else handback_seconds_fn
    handback_seconds = compute_handback(act_deadline - issued_at, story_window_setting)
    wait_params = {
        "timeout": remaining_timeout, "_min_wait": _ACT_POST_ACTION_MIN_WAIT_FLOOR,
        "_handback_seconds": handback_seconds, "_act_story_handback": True,
        "_answered_requests": (acted_request_id, pre_pending_id), "_handback_since": issued_at,
    }
    if isinstance(raw_deadline, (int, float)):
        wait_params["_result_deadline"] = raw_deadline
    if "format" in params:
        wait_params["format"] = params["format"]
    if params.get("action_nonce"):
        wait_params["action_nonce"] = params["action_nonce"]
        wait_params["_return_on_admission"] = True
    return issued_at, act_deadline, handback_seconds, wait_params


def classify_scoped_wait_outcome(*, result: dict[str, Any], wait_result: dict[str, Any], scoped_transaction: dict[str, Any] | None, params: dict[str, Any], acted_request_id: str | None, text_follows: bool) -> tuple[Any, Any]:
    """Classify the initial scoped wait outcome before entering the observer loop."""
    if scoped_transaction:
        if scoped_transaction.get("transaction_state") in {"accepted", "acceptance_unknown"}:
            return "queued_only", None
        completed_button = _click_render_receipt_completed(
            scoped_transaction
        ) and not _button_action_is_story_entry(result)
        if (
            _completed_image_click(scoped_transaction, result)
            and _before_first_line(wait_result)
            and not text_follows
        ):
            return "image_click_check", None
        if (
            completed_button
            and not (
                _automatic_passage_frame(wait_result)
                and _rendered_has_script_story(wait_result)
                and not _story_tail_has_boundary(wait_result)
            )
            and not text_follows
        ):
            return "completed_button", None
    if (
        acted_request_id
        and (wait_result.get("_data") or {}).get("_ended_choice_request_id") == acted_request_id
        and scoped_transaction
        and scoped_transaction.get("transaction_state") in ("applied", "settled")
        and not _rendered_has_story_text(wait_result)
    ):
        return "ended_choice_needs_wait", None
    if wait_result.get("story_continues"):
        return "story_continues_handback", None

    drain_params = params
    if scoped_transaction and scoped_transaction.get("transaction_state") == "settled":
        drain_params = dict(params)
        drain_params["_ordinary_only"] = True
        drain_params["_ordinary_action_id"] = scoped_transaction.get("action_id")
        drain_params["_allow_empty_story_tail"] = True
        drain_params["_allow_derived_terminal_tail"] = True
    return "observe", drain_params


def clamp_followup_timeout(params: dict[str, Any], cap: float, default: float=8.0) -> float:
    """Parse ``params['timeout']`` and clamp it to *cap*."""
    raw = params.get("timeout", default)
    try:
        return min(float(raw), cap)
    except (TypeError, ValueError):
        return default


def classify_post_verdict_followups(*, result: dict[str, Any], wait_result: dict[str, Any], scoped_transaction: dict[str, Any] | None, button_context: bool, pre_state_sig: tuple | None, pre_rendered: dict | None, pre_visible_sig: tuple | None, pre_pending_id: str | None, acted_request_id: str | None, act_deadline: Any, story_handback: bool, settle_positive: bool, pre_game_menu: bool) -> Any:
    """Pure classification of post-observer settle and stale-shell follow-up checks."""
    handback_mode = None
    if story_handback:
        handback_mode = "story_window" if _rendered_game_controls(result) else "story_continues"

    repeats_pre = bool(
        not button_context
        and pre_visible_sig is not None
        and bool(wait_result.get("buttons"))
        and not wait_result.get("pending")
        and not _rendered_has_story_text(wait_result)
        and (
            _visible_output_signature(wait_result) == pre_visible_sig
            or _rendered_buttons_repeat_pre_choices(wait_result, pre_rendered)
        )
    )
    wait_pending_id = _pending_request_id(wait_result)
    same_empty_pending = bool(
        wait_pending_id
        and wait_pending_id == pre_pending_id
        and not (wait_result.get("text") or wait_result.get("screen_text"))
    )
    empty_pending_after_choice = bool(
        not button_context
        and bool(wait_result.get("pending"))
        and not _rendered_has_story_text(wait_result)
        and ((wait_result.get("_data") or {}).get("_pending_raw") or {}).get("type")
        != "input_request"
        and not (
            scoped_transaction
            and scoped_transaction.get("transaction_state") == "settled"
            and scoped_transaction.get("settled_by")
            in {"native_choice_screen_successor", "choice_request_successor"}
            and scoped_transaction.get("action_nonce") == result.get("action_nonce")
            and (not wait_pending_id or wait_pending_id != pre_pending_id)
            and settle_positive
        )
    )
    reserve = (
        STORY_COMPOSITION_SECONDS
        if not wait_pending_id and isinstance(act_deadline, (int, float))
        else 0.0
    )
    same_pending_no_story = bool(
        not button_context
        and pre_pending_id
        and wait_pending_id == pre_pending_id
        and not _rendered_has_story_text(wait_result)
    )
    same_pending_after_button = bool(
        button_context and wait_pending_id and wait_pending_id == pre_pending_id
    )
    button_map_transition = (
        "map" in str(result.get("screen") or "").lower()
        or "[map:" in str(result.get("label") or "").lower()
    )
    changed_buttons_after_button = bool(
        button_context
        and bool(wait_result.get("buttons"))
        and _visible_output_signature(wait_result) != pre_visible_sig
    )
    wait_has_story_output = bool(
        _rendered_has_story_text(wait_result)
        or bool(wait_result.get("pending"))
        or changed_buttons_after_button
    )
    wait_shows_modal_panel = bool(
        (wait_result.get("_data") or {}).get("_modal_overlay_screens")
        or (pre_game_menu and _has_game_menu_controls(wait_result))
    )
    stale_button_shell = bool(
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("buttons"))
        and not wait_result.get("pending")
        and _rendered_has_story_text(wait_result)
        and not wait_shows_modal_panel
    )
    unverified_story_pending = bool(
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("pending"))
        and _rendered_has_story_text(wait_result)
        and (not pre_pending_id or wait_pending_id != pre_pending_id)
    )
    pending_after_button_overlay = bool(
        button_context
        and pre_state_sig is not None
        and bool(wait_result.get("pending"))
        and not pre_pending_id
    )
    same_pending_after_choice_story = bool(
        not button_context
        and wait_pending_id
        and wait_pending_id == pre_pending_id
        and _rendered_has_story_text(wait_result)
    )
    raw_pending = (
        wait_result.get("_pending_raw")
        or (wait_result.get("_data") or {}).get("_pending_raw")
        or {}
    )
    settle_proven = bool(
        settle_positive
        and not (
            (wait_pending_id and wait_pending_id in {pre_pending_id, acted_request_id})
            or (isinstance(raw_pending, dict) and raw_pending.get("_auto_advancing") is True)
            or _pending_auto_advancing(wait_result)
        )
    )
    needs_button_probe = bool(
        not settle_proven
        and (
            stale_button_shell
            or unverified_story_pending
            or pending_after_button_overlay
            or (button_map_transition and same_pending_after_button)
        )
    )
    stale_scrape_risk = bool(button_map_transition or _rendered_has_map_buttons(pre_rendered))
    return SimpleNamespace(
        story_handback_mode=handback_mode, repeats_pre_action_screen=repeats_pre,
        wait_pending_id=wait_pending_id, wait_has_same_empty_pending=same_empty_pending,
        empty_pending_after_choice=empty_pending_after_choice, empty_pending_reserve=reserve,
        same_pending_after_choice_no_story=same_pending_no_story,
        wait_has_same_pending_after_button=same_pending_after_button,
        button_map_transition=button_map_transition,
        wait_has_changed_buttons_after_button=changed_buttons_after_button,
        wait_has_story_output=wait_has_story_output, wait_has_stale_button_shell=stale_button_shell,
        wait_has_pending_after_button_overlay=pending_after_button_overlay,
        wait_has_same_pending_after_choice_story=same_pending_after_choice_story,
        settle_proven=settle_proven, needs_button_state_probe=needs_button_probe,
        stale_scrape_risk=stale_scrape_risk,
    )


def should_adopt_button_probe_render(candidate: dict[str, Any], *, wait_result: dict[str, Any], pre_rendered: dict | None, pre_surface_left: bool) -> bool:
    """Whether a post-button state/wait probe produced a distinct successor surface."""
    data = candidate.get("_data") or {}
    return bool(
        (data.get("pending") or _button_decision_successor(candidate, pre_rendered, pre_surface_left))
        and _visible_output_signature(candidate) != _visible_output_signature(wait_result)
    )


def classify_final_button_state_probe(result: dict[str, Any], plan: Any, *, button_context: bool, pre_state_sig: tuple | None, pre_pending_id: str | None) -> bool:
    """Whether a button act needs a final state-change probe after follow-up drains."""
    stale_wait_ids = {pid for pid in (pre_pending_id, plan.wait_pending_id) if pid}
    result_pending_id = _pending_request_id(result)
    result_has_fresh_pending = bool(
        result.get("pending")
        and result_pending_id
        and stale_wait_ids
        and result_pending_id not in stale_wait_ids
    )
    return bool(
        button_context
        and not plan.settle_proven
        and pre_state_sig is not None
        and not result_has_fresh_pending
        and (
            not plan.wait_has_story_output
            or plan.wait_has_same_empty_pending
            or plan.wait_has_same_pending_after_button
        )
    )
