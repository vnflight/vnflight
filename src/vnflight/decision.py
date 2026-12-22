"""Act identity, with validation appropriate to its dispatch stage."""
from dataclasses import dataclass
import hashlib
import json


BINDING_FIELDS = frozenset({"binding_revision", "binding_support"})
DECISION_TIMELINE_FIELDS = (
    "instance_id", "reset_generation", "epoch", "timeline_serial", "shim_instance",
)
DECISION_IDENTITY_FIELDS = DECISION_TIMELINE_FIELDS + ("interaction_owner",)


def is_story_choice_row(row) -> bool:
    """True for a story-menu choice row (never a screen/button ChoiceReturn row)."""
    return bool(
        row.get("source") == "choice"
        or (not row.get("source") and row.get("type") == "choice")
    )


def choice_surface_matches_request(pending, screen):
    """An explicitly owned scrape cannot supply another request's choice rows.

    An unowned scrape older than the request predates its publication: its
    rows are an earlier menu's (e.g. an option taken automatically), so a
    request whose own rows are empty must not borrow them.
    """
    owner = screen.get("choice_request_id")
    if owner is not None:
        return owner == pending.get("id")
    screen_seq, pending_seq = screen.get("_seq"), pending.get("_seq")
    return not (type(screen_seq) is int and type(pending_seq) is int
                and screen_seq < pending_seq)


def decision_interactions(state):
    """Select current panel rows, or the owning request before its scrape arrives."""
    from .action_surface import surface_overlay_state
    from .lifecycle import classify_lifecycle

    screen = state.get("game_state") or {}
    raw_screen = state.get("screen") or {}
    # Explicit canonical emptiness withdraws controls. Before that projection
    # exists, retain the identities from the same raw screen the renderer uses.
    rows = (screen if "interactions" in screen else raw_screen).get("interactions") or []
    pending = state.get("pending_request") or {}
    lifecycle = classify_lifecycle(state)
    if (surface_overlay_state(screen, raw_screen, pending)[0]
            or screen.get("modal_overlay_screens")
            or lifecycle.get("suspended_game_menu_pending")
            or lifecycle.get("stale_main_menu_pending")):
        return rows
    if (pending.get("id") and screen.get("choice_request_id") is not None
            and choice_surface_matches_request(pending, screen)):
        return rows
    if (pending.get("type") in ("choice", "choice_request")
            and isinstance(pending.get("interactions"), list)
            and not screen.get("modal_overlay_screens")):
        # The request already owns the same canonical identities that
        # PresentedSurface displays. Its buttons participate in label ties
        # and target validation before the first scrape, just like choices.
        return pending["interactions"]
    def is_choice(row):
        return row.get("source") == "choice" or (row.get("type") == "choice" and row.get("source") not in ("button", "screen"))
    choices = [row for row in pending.get("interactions") or [] if is_choice(row)]
    if not choices and pending.get("type", "choice") in ("choice", "choice_request"):
        # Reuse the scraped identities only when they describe this request.
        # A newly published inner menu must never borrow outer-menu labels.
        labels = [row.get('label', '') if isinstance(row, dict) else row
                  for row in pending.get('choices') or []]
        screen_choices = [row for row in rows if is_choice(row)]
        if labels and [row.get('display_label', row.get('label', '')) for row in screen_choices
                      if row.get('enabled', True) and not row.get('disabled') and not row.get('caption')] == labels:
            choices = screen_choices
    if not choices and pending.get("type", "choice") in ("choice", "choice_request"):
        choices = [dict(id=str(row.get("id", index) if isinstance(row, dict) else index),
                        display_label=row.get("label", "") if isinstance(row, dict) else row,
                        source="choice", type="choice", index=index, _request_only=True)
                   for index, row in enumerate(pending.get("choices") or [], 1)]
    if choices and not screen.get("modal_overlay_screens"):
        return [row for row in rows if not is_choice(row)] + choices
    return rows


def interaction_fingerprint(interaction: dict) -> dict:
    """Resolution identity carried from selection through native execution."""
    result = {key: interaction.get(key) for key in (
        "id", "display_label", "screen", "type", "source", "choice_index", "action_strs", "annotation",
        "binding_revision", "binding_support")}
    if interaction.get("type") == "drag":
        # Both endpoint roles and native control mapping belong to this
        # captured drag identity, even when a publisher retains its revision.
        result["control_id"] = interaction.get("control_id")
        roles = interaction.get("operations")
        result["operations"] = list(roles) if isinstance(roles, list) else roles
    return result


def decision_target_key(row):
    return hashlib.sha256(json.dumps(interaction_fingerprint(row),
        sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class DecisionRef:
    timeline: tuple
    request_id: object
    surface: object
    target: dict | None = None
    numbered: bool = False
    occurrences: dict | None = None
    interaction_owner: str | None = None

    @classmethod
    def from_binding(cls, binding, *, target=None, numbered=False):
        binding = binding or {}
        return cls(
            tuple(binding.get(k) for k in DECISION_TIMELINE_FIELDS),
            binding.get("request_id"), binding.get("surface"), target, numbered,
            binding.get("target_occurrences"), binding.get("interaction_owner"))


def decision_still_valid(ref, current, *, interactions=(), dispatched=False,
                         presentation_only=False):
    """After dispatch only a timeline change retires an execution lease.

    Before dispatch numbers own a complete presentation; labels/ids own their
    selected row. A story choice also owns its request. Screen buttons do not
    inherit the suspended story menu underneath them.
    """
    return decision_change(ref, current, interactions=interactions, dispatched=dispatched,
                           presentation_only=presentation_only) is None


def decision_change(ref, current, *, interactions=(), dispatched=False,
                    presentation_only=False):
    """Which check retires *ref* against *current*, or None while it is valid.

    The single rule behind decision_still_valid; the name is diagnostics
    (a label act refused as "decision changed" on an identical screen).
    """
    live = DecisionRef.from_binding(current)
    if ref.timeline != live.timeline:
        return "timeline"
    if dispatched:
        return None
    # Every generated decision carries occurrence evidence, even when empty.
    # Omitting it must not turn a selected row into a reusable capability.
    if not isinstance(ref.occurrences, dict) or not isinstance(live.occurrences, dict):
        return "occurrence_evidence_missing"
    if ref.interaction_owner != live.interaction_owner:
        return "interaction_owner"
    if ref.numbered or not ref.target:
        if ref.request_id != live.request_id:
            return "request"
        if ref.surface != live.surface:
            return "surface"
        if not ref.target:
            # Presentation validation precedes numeric resolution. The chosen
            # row's historical binding is checked once that row is selected.
            return (None if presentation_only or ref.occurrences == live.occurrences
                    else "occurrences")
    is_choice = is_story_choice_row(ref.target)
    if is_choice:
        if ref.request_id != live.request_id:
            return "request"
    if not is_choice:
        key = decision_target_key(ref.target)
        if key not in ref.occurrences:
            return "target_occurrence_not_shown"
        if ref.occurrences[key] != (live.occurrences or {}).get(key):
            return "target_occurrence {} -> {}".format(
                ref.occurrences[key], (live.occurrences or {}).get(key))
    matches = [row for row in interactions
               if all(row.get(key) == value for key, value in ref.target.items())]
    return None if len(matches) == 1 else "target_matches {}".format(len(matches))
