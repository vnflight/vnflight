"""What a reply delivered: its numbered table and the evidence behind it.

``act N`` is a reply to the last numbered list the reader saw, and an
abbreviation presumes the reader read its row. Both read one record of what
the last reply delivered: its ``PresentedTable``. See
docs/DESIGN_TREE_SECTIONS.md for the rules it keeps:

- Evidence is delivered-only: the rows the reply printed, recorded by the
  renderer as it emitted them (``printed_rows``), by recorded identity
  (``same_row`` and its scoped forms), never read back from the text.
- The bridge's decision is kept whole (admission needs it); the "was this
  shown" fences read only the ``delivered`` targets (``PresentedTable.fence``).
- Folded, changed and unshown rows are recorded in ``closed_sections`` and
  word the refusals (``closed_member``, ``closed_section_refusal``).

The table lives on the client as ``presented_decision`` in its persisted
form (``PresentedTable.as_dict``); the CLI session file and the MCP reader
checkpoint save it with the decision last shown and its timeline
(``shown_decision_snapshot``).

Every reply path publishes through ``publish(ctx, reply, kind=...)``; the
writers below it (``set_binding``, ``clear_binding``, ``clear_table``,
``mark_epoch``, ``retract_published``) are the only code that sets what
the reader was shown. act, adjust and drag read it through ``read_table``
and ``shown_fence``.

The client's rendered decision fields (``last_request_id``,
``last_choices``, ``last_actionable_snapshot``, which the CLI session file
saves) move with the published table, from the same binding
(``publish_binding``), or with an act's own reply (its successor binding)
and timeline clears. No read writes them: the client's reads fill only read
caches (``observed_actionable_snapshot``, ``last_presentation``), and a read
composed inside a public call binds nothing until that call's reply is
published.
"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from .input_contract import input_prompt_identity


# Rendered-reply readers: presented_table and handlers both use them.
def _pending_request_id(rendered: dict | None) -> str | None:
    """Return the raw/current pending id from rendered handler output."""
    rendered = rendered or {}
    data = rendered.get("_data") or {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw") or {}
    pending = data.get("pending") or {}
    if not isinstance(raw, dict):
        raw = {}
    if not isinstance(pending, dict):
        pending = {}
    return raw.get("id") or pending.get("id")


def _formatted_pending_labels(rendered: dict | None) -> list[str]:
    """Extract the numbered labels the text response actually exposed."""
    from .format import _normalize_label
    pending = (rendered or {}).get("pending")
    if not isinstance(pending, str):
        return []
    labels, open_row = [], False
    for line in pending.splitlines():
        # Numbered actions following the menu have their own category
        # headers. They are not entries in the request's choice list.
        if labels and line.startswith("--- ") and line.endswith(" ---"):
            break
        # A label's further lines are printed under its text, so deeper than
        # any row ("  1: ", "  - "). An unnumbered row's belong to no label.
        if line.startswith(" " * 4) and line.strip():
            if open_row:
                labels[-1] += " " + line.strip()
            continue
        number, separator, label = line.strip().partition(":")
        open_row = bool(separator and number.isdigit() and label.strip())
        if open_row:
            labels.append(label.strip())
    return [_normalize_label(label) for label in labels]


def _displayed_pending_labels(pending: dict | None) -> list[str]:
    """The numbered lines a pending request renders as, normalized.

    The text shows each enabled label with its decoration (annotation,
    selected marker) and leaves captions and disabled rows unnumbered;
    rebuild those lines with the formatter's own rule so they compare with
    ``_formatted_pending_labels``.
    """
    from .format import _is_suppressed_pending_choice, _normalize_label, choice_line_suffix
    from .render_text import render_game_label_lines
    if not isinstance(pending, dict):
        return []
    def printed(label):
        return " ".join(render_game_label_lines(label))
    shown = []
    for position, choice in enumerate(pending.get("choices") or [], 1):
        if not isinstance(choice, dict):
            if str(choice or "").strip():
                shown.append(_normalize_label(printed(str(choice).strip())))
            continue
        if (choice.get("caption") or choice.get("is_caption") or choice.get("disabled")
                or choice.get("is_disabled") or _is_suppressed_pending_choice(choice)):
            continue
        label = str(choice.get("label") or "").strip()
        if label:
            shown.append(_normalize_label(printed(label) + choice_line_suffix(
                choice, choice.get("index", position))))
    return shown



# --- The type ---------------------------------------------------------------

_TABLE_FIELDS = ("request_id", "choices", "snapshot", "decision", "interactions", "controls")


@dataclass
class PresentedTable:
    """The numbered table one reply delivered.

    ``request_id``, ``choices`` and ``snapshot`` name the decision the reply
    rendered (for admission); ``decision`` is the bridge's decision for the
    screen, kept whole. ``interactions`` is the delivered evidence (rows the
    reader was shown, with the action each had then), ``controls`` the
    numbered rows. ``closed_sections`` lists folded, changed and unshown rows
    (None: none recorded); ``delivered`` the decision targets the reader was
    shown (None: not recorded, every target counts). ``stands`` is False for
    the empty table: no reply has presented numbers.
    """
    request_id: Any = None
    choices: Any = None
    snapshot: Any = None
    decision: Any = None
    interactions: Any = None
    controls: Any = None
    closed_sections: Any = None
    delivered: Any = None
    stands: bool = False
    input_prompt: dict | None = None

    def __bool__(self) -> bool:
        return self.stands

    @classmethod
    def from_dict(cls, value) -> "PresentedTable":
        """The table a persisted record (``client.presented_decision``) holds."""
        if not isinstance(value, dict):
            return cls()
        return cls(**{name: value.get(name) for name in _TABLE_FIELDS + ("closed_sections", "delivered", "input_prompt")},
                   stands=bool(value))

    def as_dict(self) -> dict:
        """The persisted form: ``closed_sections`` and ``delivered`` only
        when recorded."""
        value = {name: getattr(self, name) for name in _TABLE_FIELDS}
        if self.closed_sections is not None:
            value["closed_sections"] = self.closed_sections
        if self.delivered is not None:
            value["delivered"] = self.delivered
        if self.input_prompt is not None:
            value["input_prompt"] = self.input_prompt
        return value

    def fence(self):
        """The decision as a fence for "was this target shown": its
        occurrences narrowed to the delivered targets, when recorded."""
        return fenced_decision(self.decision, self.delivered)

    def closed_entry(self, *, number=None, row=None) -> dict | None:
        """The closed-section entry holding a number, or an interaction the
        reader abbreviated (by id, else its label within its section)."""
        if row is None:
            return closed_member(self.closed_sections, number=number)
        from .format import choice_label_for_display
        return closed_member(self.closed_sections, identity=row.get("id"),
                             label=None if row.get("id") else
                             choice_label_for_display(row.get("display_label")),
                             section=row_section(row))

    def screenshot_marks(self):
        """Only delivered controls, with their printed numbers or compact labels."""
        from .action_surface import selectable_row
        numbers = {}
        for control in self.controls or ():
            number = control.get("number")
            if number is None or self.closed_entry(number=number):
                continue
            row = interaction_of(dict(control, _screen_choice=not self.request_id
                                      and control.get("source") == "choice"), self.interactions)
            if row and row.get("id"):
                numbers[row["id"]] = str(number)
        rows = {}
        for row in self.interactions or ():
            key = row.get("id")
            if (not key or not selectable_row(row) or self.closed_entry(row=row)
                    or self.delivers(row) is False):
                continue
            badge = numbers.get(key)
            if not badge and row.get("source") == "button" and self.delivers(row):
                badge = row.get("display_label")
            if badge:
                rows[key] = [row.get("binding_revision"), badge]
        if rows:
            return dict({k: (self.decision or {}).get(k) for k in
                         ("shim_instance", "timeline_serial", "interaction_owner")},
                        request_id=self.request_id, rows=rows)

    def digit_candidates(self) -> list:
        """Numbered controls plus selectable labels printed without a number."""
        from .target_matching import control_label_key
        from .action_surface import selectable_row
        from .format import pending_interaction_label
        controls = list(self.controls or ())
        for row in self.interactions or ():
            if (not isinstance(row, dict) or row.get("source") not in ("button", "screen")
                    or not selectable_row(row)):
                continue
            label = pending_interaction_label(row)
            if not control_label_key(label, exact=True).isdigit():
                continue
            if not any(printed_as(row, dict(control, _screen_choice=control.get("source") == "choice"))
                       for control in self.controls or ()):
                controls.append(dict(label=label, id=row.get("id"), number=None))
        return controls

    def delivers(self, row: dict) -> bool | None:
        """Whether the reader was shown this row's target; None when the
        table records no delivered targets."""
        if not isinstance(self.delivered, list):
            return None
        from .decision import decision_target_key
        return decision_target_key(row) in self.delivered


def fenced_decision(decision, delivered):
    """``decision`` as a fence for "was this target shown": its occurrences
    narrowed to the targets the reader was shown, when that is recorded."""
    if not isinstance(decision, dict) or not isinstance(delivered, list):
        return decision
    occurrences = decision.get("target_occurrences")
    if not isinstance(occurrences, dict):
        return decision
    keep = set(delivered)
    return dict(decision, target_occurrences={key: value for key, value in occurrences.items() if key in keep})


def build_table(binding, rendered) -> PresentedTable | None:
    """The numeric capability a rendered response presents (not published)."""
    from .format import presented_controls
    from .presentation import presentation_value
    request_id, choices, snapshot = binding
    rendered = rendered or {}
    data = rendered.get("_data") or {}
    value = presentation_value(data)
    if not (isinstance(value.get("decision"), dict) and isinstance(value.get("snapshot"), dict)):
        return None
    # The rows and numbers come from the part of the reply that printed them.
    shown = screen_holder(rendered)
    if shown is not rendered:
        data = shown["_data"]
    interactions = data.get("_decision_interactions", data.get("_interactions")) or []
    closed = rendered.get("_closed_sections") if isinstance(rendered.get("_closed_sections"), list) else None
    delivered = rendered.get("_delivered_interactions")
    if isinstance(delivered, list):
        # A sections reply: what it carried forward and what it showed.
        shown_rows = delivered
    else:
        # An allow-list: the rows this reply printed (printed_rows), never
        # "everything but what was left out".
        printed = printed_rows(shown)
        shown_rows = [row for row in interactions if any(
            printed_as(row, item) for item in printed)]
    table = PresentedTable(
        request_id=request_id, choices=choices, snapshot=snapshot,
        decision=value["decision"],
        input_prompt=input_prompt_identity(data.get("_pending_raw") or shown.get("_pending_raw"),
                                           value["decision"]) if shown.get("pending") else None,
        # A request-only ordinal is not observed native binding evidence.
        interactions=[row for row in (interactions if shown_rows is None else shown_rows)
                      if not row.get("_request_only")],
        controls=presented_controls(data, shown),
        # Rows of closed sections this reply did not show (sections.py).
        closed_sections=closed, stands=True)
    if shown_rows is not None:
        # The targets the reader was shown. The bridge's decision keeps every
        # target (admission needs them); the "was this shown" fences read
        # only these (fenced_decision).
        from .decision import decision_target_key
        table.delivered = sorted({decision_target_key(row) for row in shown_rows}
                                 | set(rendered.get("_delivered_request_keys") or ()))
    return PresentedTable.from_dict(copy.deepcopy(table.as_dict()))


# --- Publication -----------------------------------------------------------------
# Nested state/wait renders are candidates, not delivery: an act's own
# composition (its preflight and settle reads) and a public call's handler
# both compose under these counters, and only the final reply is published,
# once, through ``publish``. A read that shows the reader nothing (the
# sections and info tools' reads, an auto-retry's re-read, a composite
# command's action whose screen the following wait shows) runs inside
# ``private_read``.
_COMPOSING_ACT_RESPONSE: ContextVar[int] = ContextVar("vnflight_composing_act", default=0)
_COMPOSING_PUBLIC_RESPONSE: ContextVar[int] = ContextVar("vnflight_composing_response", default=0)
_PRIVATE_READS: ContextVar[int] = ContextVar("vnflight_private_reads", default=0)
_HELD_READ: ContextVar[Any] = ContextVar("vnflight_held_read", default=None)


class HeldRead:
    """What the reads of a ``private_read(hold=...)`` would have recorded:
    the last rendered decision and its timeline. ``apply`` records it after
    all, when the reply turns out to show its screen (a composite command
    whose action did not apply)."""

    _UNSET = object()

    def __init__(self):
        self.binding = None
        self.epoch = self._UNSET

    def hold(self, client, binding) -> None:
        self.binding = binding
        if getattr(client, "instance_id", None) is not None:
            self.epoch = (client.instance_id, getattr(client, "_instance_reset_generation", None))

    def apply(self, client) -> None:
        if self.binding is not None:
            set_binding(client, *self.binding)
        if self.epoch is not self._UNSET:
            client.last_rendered_epoch = self.epoch


@contextmanager
def private_read(client, *, hold: HeldRead | None = None):
    """Reads composed inside deliver nothing to the reader: they record no
    rendered decision, timeline or table. With ``client`` its read caches
    (observed snapshot, presentation) stay too. With ``hold`` what the
    reads would have recorded is kept there instead."""
    tokens = (_PRIVATE_READS.set(_PRIVATE_READS.get() + 1), _HELD_READ.set(hold))
    previous = getattr(client, "_private_state_read", False) if client is not None else None
    if client is not None:
        try:
            client._private_state_read = True
        except Exception:
            client = None
    try:
        yield
    finally:
        _HELD_READ.reset(tokens[1])
        _PRIVATE_READS.reset(tokens[0])
        if client is not None:
            try:
                client._private_state_read = previous
            except Exception:
                pass


def _reads_record_nothing() -> bool:
    """An act's composition or a private read: its reads are not delivery."""
    return bool(_COMPOSING_ACT_RESPONSE.get() or _PRIVATE_READS.get())

# The tools whose settle can park story rows ahead of the decision they show.
_QUEUED_STORY_TOOLS = frozenset({"act", "drag", "adjust"})
# What act answers when the successor of a consumed choice is still settling.
AWAITING_SUCCESSOR = "__resolved_choice_waiting_for_successor__"
KEEP_BINDING = object()

UNBOUND_NUMBERS_GUIDANCE = ("These numbers are not confirmed for the current menu. "
                            "{} before choosing by number.")
QUEUED_STORY_HINT = "Earlier story is queued; call wait to read it before choosing."


def reply_kind(tool: str, reply, *, screen_deferred: bool = False) -> str:
    """How ``publish`` treats a public tool's reply.

    ``sections``: a read of part of the screen; ``info``: game information,
    not the screen; ``deferred``: a composite command's applied action, whose
    screen the wait that follows shows; ``screen``: every other reply.
    """
    if tool == "sections":
        return "sections"
    if tool == "info":
        return "info"
    if screen_deferred and isinstance(reply, dict):
        from .action_outcome import action_verdict
        if action_verdict(reply).kind == "applied":
            return "deferred"
    return "screen"


def publish(ctx, reply, *, kind: str, tool: str | None = None, fold_as: str | None = None,
            arguments=None, epoch=None):
    """Publish what ``reply`` delivered; return the reply as delivered.

    The one entry point every reply path uses:

    - ``screen``: a public reply that ends with the screen (``reply_kind``),
      after its handler ran, inside the presentation lane at ``epoch``. Story
      queued ahead of the reply's decision joins it or withholds the decision;
      closed sections fold (``sections.present_sections``, as ``fold_as``
      shows the screen); a numbered menu no request names is bound by one
      atomic read or said to grant nothing; then the table is published.
    - ``sections``: the table a sections reply carries (``_sections_table``);
      the decision last shown does not move.
    - ``deferred``: the reply without its screen; nothing is published.
    - ``info``: nothing is published.
    - ``read``: a state or wait handler's own rendered reply: the rendered
      decision fields and the timeline move with it (outside an act's
      composition); its table is published when no public call composes it.
    - ``act``: an act, drag or adjust handler's reply, published when no act
      composes it and no public call does.
    """
    if kind == "screen":
        return _publish_screen(ctx, reply, tool=tool, fold_as=fold_as or tool,
                               arguments=arguments, epoch=epoch)
    if kind == "sections":
        _publish_sections_table(ctx, reply, epoch)
        return reply
    if kind == "deferred":
        return without_screen(reply)
    if kind == "info":
        return reply
    if kind == "read":
        _publish_read(ctx, reply)
        return reply
    if kind == "act":
        if not _reads_record_nothing():
            publish_binding(ctx, rendered_binding(reply), reply)
        return reply
    raise ValueError("unknown publication kind: {!r}".format(kind))


def _publish_screen(ctx, result, *, tool, fold_as, arguments, epoch):
    # These two drive the handlers' own live reads (adoption, queued story),
    # so they stay there; handlers imports this module at load time.
    from .handlers import _bind_unnamed_rendered_menu, _show_queued_story_before_decision
    from .sections import present_sections
    defer_timed_ack = False
    if tool in _QUEUED_STORY_TOOLS and isinstance(result, dict):
        from .action_outcome import action_verdict
        if action_verdict(result).kind != "refused":  # A refusal leaves the queue alone.
            result, defer_timed_ack = _show_queued_story_before_decision(ctx, arguments, result)
        if defer_timed_ack:
            result = withhold_decision_behind_queued_rows(result)
            # Neither this table nor the menu the action answered grants
            # a numeric act now.
            clear_table(ctx.client)
    # Fold closed sections before the numbered table is published: the
    # table holds only rows this reply shows.
    unfolded = dict(result) if isinstance(result, dict) else None
    try:
        # A raw save/load command shows the screen as that tool does.
        present_sections(ctx, fold_as, result)
    except Exception:
        # Folding is presentation: a failure shows every section rather
        # than turning an applied action into an error reply.
        if unfolded is not None:
            result.clear()
            result.update(unfolded)
    if (not defer_timed_ack and ctx._presentation_lane_epoch == epoch
            and unbound_menu_labels(result)
            and not _bind_unnamed_rendered_menu(ctx, result, arguments, expected_epoch=epoch)):
        # The reply shows a numbered menu that cannot be bound: the
        # previous table must not answer for it.
        note_unbound_numbers(result)
        with ctx._presentation_owner_lock:
            if ctx._presentation_lane_epoch == epoch:
                clear_table(ctx.client)
    publish_binding(ctx, rendered_binding(result), result,
                    expected_epoch=epoch, defer_timed_ack=defer_timed_ack)
    return result


def _publish_read(ctx, rendered) -> None:
    """Bind numeric acts to the decision THIS response rendered.

    ``act N`` is a reply to the last numbered list the caller SAW, so every
    response that shows one has to record it.  Before this, only ``handle_act``
    reconciled its own response (``_bind_returned_pending``); ``wait`` and
    ``state`` relied on whatever ``BridgeClient._remember_pending`` happened to
    cache during their internal reads.  That cache is not a render receipt: it
    only moves when a read observes a pending, so a menu that reached the agent
    on a path where no read did — an unseen successor still absent from
    ``/state``, a failed composition read, a menu composed from live
    ``game_state`` rows — left the binding on the PREVIOUS menu.  In one Echoes
    run, two waits after the CONVERGENCE.DAT menu resolved,
    the successor was rendered from live choice interactions and the binding
    still named the consumed request, so the numeric guard refused ``act('3')``
    with the OLD menu in ``rendered_choices`` and the new one in
    ``current_choices``.  The identical retry was accepted.

    All three fields move together: a partial update would compare a fresh id
    against a stale snapshot.  Absent choices/snapshot record as None, which
    keeps the guard fail-closed rather than blessing an unrelated surface.
    """
    if _COMPOSING_ACT_RESPONSE.get():
        # handle_act's internal settle waits render candidate output that may
        # never reach the caller.  Its composed response is bound once, at the
        # end, by _bind_returned_pending.
        return
    binding = rendered_binding(rendered)
    if binding is None:
        return
    request_id, choices, snapshot = binding
    if request_id and request_id == getattr(ctx.client, "_acted_request_id", None):
        # A request this client already answered is not a decision the caller
        # can reply to, whatever a lagging render still shows.
        return
    if _PRIVATE_READS.get():
        # Shown to no one; a held read keeps it in case the reply shows it.
        held = _HELD_READ.get()
        if held is not None:
            held.hold(ctx.client, binding)
        return
    # Inside a public call this read is a candidate (a pre-read, a result
    # wait, a recovery read): the call's reply publishes, and so binds, once
    # at its end. Only a read that is itself the reply binds here.
    publish_binding(ctx, binding, rendered)


def _awaits_delivery_ack(timed) -> bool:
    """A held real-time decision whose countdown starts on delivery."""
    return (isinstance(timed, dict) and timed.get('mode') == 'real_time'
            and timed.get('start') == 'observed' and timed.get('held')
            and not timed.get('observed'))


def publish_binding(ctx, binding, rendered=None, *, expected_epoch=None, defer_timed_ack=False):
    """One writer for the numeric capability returned in a visible response:
    its table, and the rendered decision fields and timeline with it, from
    the same ``binding``. A no-op while a public call composes its reply.

    ``defer_timed_ack``: earlier rows are still queued ahead of this reply's
    decision, so a held timed decision is not acknowledged here; the read
    that delivers those rows first acknowledges it.
    """
    if _COMPOSING_PUBLIC_RESPONSE.get():
        return
    if expected_epoch is not None and expected_epoch != ctx._presentation_lane_epoch:
        return
    timed = rendered.get('timed_choice') if isinstance(rendered, dict) else None
    if _awaits_delivery_ack(timed):
        observed = getattr(ctx.client, 'observe_timed_choice', None)
        submitted = not defer_timed_ack and callable(observed) and observed(timed)
        rendered['timed_choice'] = dict(timed, observation_submitted=bool(submitted))
        timed_note = (
            'This is a timed decision. The countdown starts when the game receives '
            'this response\'s delivery acknowledgment.' if submitted else
            'This timed decision\'s countdown has not started: earlier story is still '
            'queued. Call wait to read it; the countdown starts once the decision is '
            'shown after that story.' if defer_timed_ack else
            'The timer was held at this sample. Delivery acknowledgment is unconfirmed; '
            'read state to check its countdown.')
        # Keep non-timer guidance the formatter gave (e.g. fixed rollback: use
        # replay()); the formatter's own timed sentence is superseded.
        existing = rendered.get('pacing_guidance')
        keep = existing and 'timer' not in existing.lower()
        rendered['pacing_guidance'] = (existing + ' ' + timed_note) if keep else timed_note
        rendered['_timer_pacing'] = timed_note  # without_screen removes it with the timer.
    if binding is not None:
        table = build_table(binding, rendered)
        if table is None and isinstance(rendered, dict) and (
                _formatted_pending_labels(rendered) or unbound_menu_labels(rendered)):
            note_unbound_numbers(rendered)
        # A lifecycle takeover can occur while the response is being composed.
        # Never replace its new capability with an abandoned response's table.
        with ctx._presentation_owner_lock:
            if expected_epoch is None or expected_epoch == ctx._presentation_lane_epoch:
                _set_table(ctx.client, table)
                set_binding(ctx.client, *binding)
                mark_epoch(ctx.client)
                if table is not None and isinstance(table.decision, dict):
                    ctx.client.last_shown_decision = table.fence()


def _publish_sections_table(ctx, result, epoch) -> None:
    """Publish the numbered table a sections reply leaves behind.

    The table's decision is the screen the rows came from; only the rows the
    reader was shown are in it, and the rest of that screen is recorded as
    folded (``sections_table``). ``last_shown_decision``, the decision of the
    reader's last whole reply, is not moved. A reply that may leave no table
    (None) clears the earlier one: it no longer describes the screen.
    """
    if not isinstance(result, dict) or "_sections_table" not in result:
        return
    table = result.pop("_sections_table")
    built = binding = None
    if isinstance(table, dict):
        binding = rendered_binding(table)
        built = build_table(binding, table) if binding is not None else None
    with ctx._presentation_owner_lock:
        if epoch == ctx._presentation_lane_epoch:
            # Sections show buttons only. The private read can carry an
            # unchanged question forward, but cannot publish an enrichment
            # under the same request id and button layout.
            if built is not None and built.input_prompt != presented_input_prompt(ctx.client):
                built.input_prompt = None
            _set_table(ctx.client, built, sections_only=True)
            if built is None:
                # No table stands, and so no rendered decision.
                clear_binding(ctx.client)
            else:
                # The rendered-decision fields and the timeline the table was
                # read on move with it (as a read's do).
                set_binding(ctx.client, *binding)
                mark_epoch(ctx.client)


# --- Writers: the only code that sets what the reader was shown ----------------

def _set_table(client, table, *, sections_only=False) -> None:
    """The published table (None: no table stands), and which action the
    reader had sent when it was shown: a later one may have answered it
    (client._decision_already_shown)."""
    # A sections reply shows controls only. It cannot replace a raw
    # question or turn a retry into an unbound first submission.
    if not sections_only:
        if table is None:
            clear_table(client)
        else:
            client._direct_input_prompt = client._polled_input_prompt = None
    client.presented_decision = table.as_dict() if table is not None else None
    client._presented_action_serial = getattr(client, "_action_serial", 0)


def clear_table(client) -> None:
    """No numbered table stands: numbers need a fresh presentation."""
    # A reset invalidates a raw poll too. Keep the refusal on repeat calls.
    if getattr(client, "_polled_input_prompt", None) is not None:
        client._polled_input_prompt = {}
    if getattr(client, "_direct_input_prompt", None) is not None:
        client._direct_input_prompt = {}
    client.presented_decision = None


def set_binding(client, request_id=KEEP_BINDING, choices=KEEP_BINDING, snapshot=KEEP_BINDING) -> None:
    """The rendered decision fields (request id, choices, actionable
    snapshot); a field not given keeps its value."""
    if request_id is not KEEP_BINDING:
        client.last_request_id = request_id
    if choices is not KEEP_BINDING:
        client.last_choices = choices
    if snapshot is not KEEP_BINDING:
        client.last_actionable_snapshot = snapshot


def clear_binding(client, request_id=None) -> None:
    """No rendered decision; ``request_id`` may name a placeholder request
    (``AWAITING_SUCCESSOR``)."""
    set_binding(client, request_id, None, None)


def mark_epoch(client) -> None:
    """The timeline the published numbers belong to."""
    if getattr(client, "instance_id", None) is not None:
        client.last_rendered_epoch = (
            client.instance_id,
            getattr(client, "_instance_reset_generation", None))


def retract_published(client, last_shown) -> None:
    """A frontend withheld a reply after it was published (the CLI's queued
    story guard): neither its table nor an older menu grants a numeric act,
    and the label fence goes back to ``last_shown``."""
    clear_table(client)
    client.last_shown_decision = last_shown
    clear_binding(client)


# --- What decision a reply rendered ---------------------------------------------

def screen_choice_binding(rendered: dict | None) -> tuple | None:
    """Prove an unnamed screen menu from the snapshot that rendered it.

    Labels alone cannot authorize a number: retain all action targets and
    require the snapshot's own projection to reproduce the visible list.
    A named request (including a stale, consumed one) is handled separately.
    """
    from .client import actionable_snapshots_equivalent
    from .format import _pending_from_choice_interactions, _raw_pending_labels
    from .presentation import presentation_snapshot
    if not isinstance(rendered, dict) or not rendered.get("pending"):
        return None
    data = rendered.get("_data") or {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw") or {}
    snapshot = presentation_snapshot(data) or presentation_snapshot(rendered)
    if (not isinstance(raw, dict) or raw.get("id")
            or not isinstance(snapshot, dict) or snapshot.get("request_type")):
        return None
    interactions = (snapshot.get("screen") or {}).get("interactions") or []
    if any(item.get("type") == "choice" and item.get("source") not in ("button", "screen")
           for item in interactions if isinstance(item, dict)):
        return None
    if not actionable_snapshots_equivalent(snapshot, snapshot):
        return None
    # The actionable projection omits the presentation-only category. Here
    # the rendered pending block already establishes that these choice-typed
    # controls were presented as choices, so reconstruct that classification.
    projected = _pending_from_choice_interactions([
        dict(item, category="choices") for item in interactions
        if isinstance(item, dict) and item.get("type") == "choice"
    ])
    if not projected or _raw_pending_labels(projected) != _raw_pending_labels(raw):
        return None
    pending = rendered["pending"]
    if isinstance(pending, dict):
        # Structured replies expose ids and numbers as well as labels. Prove
        # the same projection in full before granting those numbers.
        from .format import PresentedSurface
        if pending != PresentedSurface(data).pending:
            return None
        labels = _displayed_pending_labels(pending)
    else:
        labels = _formatted_pending_labels(rendered)
    if not labels or _displayed_pending_labels(raw) != labels:
        return None
    return None, list(raw.get("choices") or []), snapshot


def rendered_binding(rendered: dict | None) -> tuple | None:
    """The decision a response actually put in front of its caller.

    Returns ``(request_id, choices, snapshot)`` for a response that rendered a
    pending decision block whose request can be named, or None.  A decision
    synthesized from ordinary menu interactions carries ``id: ""`` and must
    be reconciled with the bridge's own request first. Screen Return controls
    have no request identity; their concrete snapshot proves the binding via
    ``screen_choice_binding`` instead.
    """
    from .presentation import presentation_snapshot
    if not isinstance(rendered, dict):
        return None
    screen_binding = screen_choice_binding(rendered)
    if screen_binding is not None:
        return screen_binding
    # A reply whose button block printed nothing (every section folded, or
    # every row left out by its format) still showed that screen: its table,
    # empty of numbers but with its folded sections, replaces the last one.
    screen_shown = bool(rendered.get("buttons")) or bool(rendered.get("_closed_sections")) or (
        isinstance(rendered.get("_buttons_categorized"), dict)
        and bool((rendered.get("_data") or {}).get("buttons")))
    if not rendered.get("pending") and not screen_shown:
        return None
    request_id = _pending_request_id(rendered)
    if not request_id and not screen_shown:
        return None
    data = rendered.get("_data")
    if not isinstance(data, dict):
        data = {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw") or {}
    if not isinstance(raw, dict):
        raw = {}
    choices = raw.get("choices")
    snapshot = (
        presentation_snapshot(data)
        or presentation_snapshot(rendered)
    )
    return (
        request_id,
        list(choices) if isinstance(choices, list) else None,
        snapshot if isinstance(snapshot, dict) else None,
    )


def unbound_menu_labels(rendered) -> list[str]:
    """The numbered rows a reply presents for a menu with no request identity.

    Read from the structured pending rows, so text and JSON replies follow
    one rule whether or not screen buttons are shown beside the menu. Empty
    when the reply's own presentation already binds its rows.
    """
    if not isinstance(rendered, dict):
        return []
    data = rendered.get("_data") if isinstance(rendered.get("_data"), dict) else {}
    raw = data.get("_pending_raw") or rendered.get("_pending_raw") or {}
    if (not isinstance(raw, dict) or raw.get("id") or not raw.get("choices")
            or not (data.get("pending") or rendered.get("pending"))):
        return []
    binding = rendered_binding(rendered)
    if binding is not None and build_table(binding, rendered) is not None:
        return []
    return _displayed_pending_labels(raw)


def note_unbound_numbers(rendered: dict) -> None:
    """The reply shows numbers that grant nothing: say so rather than leave
    them looking answerable."""
    from .format import automatic_scene_hint, tool_ref
    pending = rendered.get("pending")
    if (isinstance(pending, str) and pending.endswith(automatic_scene_hint())
            and not rendered.get("buttons")):
        return  # The automatic scene row shows no numbers.
    note = UNBOUND_NUMBERS_GUIDANCE.format(tool_ref("state", verb="Read"))
    existing = rendered.get("binding_guidance")
    if not (isinstance(existing, str) and note in existing):
        rendered["binding_guidance"] = " ".join(filter(None, (
            existing if isinstance(existing, str) else None, note)))


def without_screen(value: dict, *, fields=None) -> dict:
    """A reply without its screen (format.SCREEN_FIELDS: menu, buttons,
    folded-section summary, numbered controls, inputs and their guidance,
    status footer) or binding, here or in a nested wait; its data without
    the decision surface (format.DECISION_FIELDS). The outcome, story and
    notices stay."""
    from .format import DECISION_FIELDS, SCREEN_FIELDS
    from .presentation import clear_presentation
    value = dict(value)
    clear_presentation(value)
    fields = fields or SCREEN_FIELDS
    timer_pacing = value.get("_timer_pacing") if "_timer_pacing" in fields else None
    if timer_pacing and value.get("pacing_guidance") == timer_pacing:
        value.pop("pacing_guidance")  # The timer's sentence; another notice stays.
    elif timer_pacing and str(value.get("pacing_guidance") or "").endswith(" " + timer_pacing):
        value["pacing_guidance"] = value["pacing_guidance"][:-len(timer_pacing) - 1]
    for key in fields:
        if key == "pending" and isinstance(value.get(key), bool):
            continue  # Transaction acceptance, not a rendered menu.
        value.pop(key, None)
    if isinstance(value.get("wait"), dict):
        value["wait"] = without_screen(value["wait"], fields=fields)
    if isinstance(value.get("_data"), dict):
        value["_data"] = without_screen(value["_data"], fields=SCREEN_FIELDS + DECISION_FIELDS)
    return value


def withhold_decision_behind_queued_rows(result: dict) -> dict:
    """The reply without its decision: earlier rows must be read first.

    Shared by MCP and CLI act replies. The outcome and story stay; the
    controls, menu and their binding do not, so nothing can be chosen ahead
    of the queued rows (an earlier undelivered decision included). A timed
    decision is not acknowledged; the wait that shows it after those rows
    does that. A real-time timer that starts on delivery stays, to say its
    countdown has not started, but what it does when time runs out (its
    outcomes and timer actions) goes with the menu; any other timer goes
    with the screen.
    """
    from .format import SCREEN_FIELDS
    keep = ("timed_choice", "_timer_pacing") if _awaits_delivery_ack(result.get("timed_choice")) else ()
    result = without_screen(result, fields=tuple(key for key in SCREEN_FIELDS if key not in keep))
    for reply in (result, result.get("wait")) if keep else ():
        if isinstance(reply, dict) and isinstance(reply.get("timed_choice"), dict):
            reply["timed_choice"] = {key: value for key, value in reply["timed_choice"].items()
                                     if key != "outcomes"}
    result["story_continues"] = True
    if QUEUED_STORY_HINT not in (result.get("warning") or ""):
        result["warning"] = " ".join(filter(None, (result.get("warning"), QUEUED_STORY_HINT)))
    return result


# --- A sections reply's table -------------------------------------------------

def sections_table(ctx, fresh: dict, shown: dict, unshown: list) -> dict | None:
    """The numbered table after a sections reply showed ``shown`` rows, or
    None when no table may stand.

    The table's decision is the screen the private read saw (the bridge
    needs it whole to admit an act), but its evidence holds only what the
    reader was delivered: ``_delivered_interactions``. Rows the reply shows
    take their current interaction. On the screen the reader's last reply
    showed, an earlier delivered row is carried with its ORIGINAL evidence
    while its target identity, binding revision and occurrence still match;
    a row the game rebound since, or never delivered, is left out. Numbers,
    abbreviations and the unread-story fence read only delivered evidence,
    so they fail closed for every kind of row (numbered, compact, choice,
    action, key or slider); an exact label or id keeps resolving live.

    ``closed_sections`` only words the refusals: rows of unshown sections on
    a moved-on screen (``section_closed``), rebound rows (``section_changed``).
    A moved-on screen with a choice menu the reply did not show leaves no
    table: numbers and abbreviations ask for a fresh read.
    """
    from .decision import DecisionRef, decision_still_valid
    from .format import PresentedSurface, presented_controls
    from .presentation import presentation_decision
    data = fresh["_data"]
    numbers = {number for values in shown.values() for number in values}
    presented = read_table(ctx.client)
    shown_decision = presented.decision
    current = presentation_decision(data)
    same = (isinstance(shown_decision, dict) and isinstance(current, dict)
            and decision_still_valid(DecisionRef.from_binding(shown_decision),
                                     current, presentation_only=True))
    rows = presented_controls(data, fresh)
    # A numbered control row carries no category of its own: give it its
    # section from the surface, so an id-less row matches only within it.
    surface = PresentedSurface(data)
    sections_by_number = {row.get("display_index"): cat for cat, cat_rows in surface.buttons.items()
                          for row in cat_rows if type(row.get("display_index")) is int}
    rows = [dict(row, _category=sections_by_number[row.get("number")])
            if row.get("section") == "buttons" and row.get("number") in sections_by_number
            and not row.get("_category") else row for row in rows]
    live = [row for row in data.get("_decision_interactions", data.get("_interactions")) or []
            if isinstance(row, dict)]
    surface_rows = [dict(row, _scope=("buttons", cat)) for cat in shown
                    for row in (surface.buttons.get(cat) or [])]
    # Request-pinned choice rows are synthesized from the request; a table
    # never carries them as evidence (their request pins them).
    live_rows = [row for row in live if not row.get("_request_only")]
    if same:
        earlier = [row for row in presented.interactions or [] if isinstance(row, dict)]

        def unchanged(row):
            evidence = row_evidence(row, earlier, shown_decision)
            return evidence is not None and evidence == row_evidence(row, live_rows, current)
        # In screen order: a row the reply shows with its current evidence,
        # an earlier delivered row with its original evidence while its
        # action is unchanged, nothing for any other row.
        delivered, changed, new = [], [], []
        # Rows an earlier read already found changed stay changed until a
        # reply shows them: a repeated read records the same table.
        earlier_changed = [dict(member, _scope=("buttons", section.get("cat")))
                           if section.get("cat") is not None else member
                           for section in presented.closed_sections or ()
                           if isinstance(section, dict) and section.get("changed")
                           for member in section.get("members") or () if isinstance(member, dict)]
        for row in live_rows:
            if is_shown_row(row, surface_rows):
                delivered.append(row)
                continue
            previous = next((item for item in earlier if same_row(item, row)), None)
            if previous is not None and unchanged(previous):
                delivered.append(previous)
            elif previous is not None or is_shown_row(row, earlier_changed):
                changed.append(row)
            else:
                new.append(row)
        before = {(row.get("number"), row.get("section")) for row in presented.controls or ()
                  if isinstance(row, dict)}


        def stands(row):
            if row.get("section") == "buttons" and row.get("number") in numbers:
                return True
            if (row.get("number"), row.get("section")) not in before:
                return False
            if surface.screen_choices and row.get("source") == "choice":
                row = dict(row, _screen_choice=True)
            if interaction_of(row, live_rows) is None and interaction_of(row, earlier) is None:
                # No evidence either way (a request-pinned choice): the same
                # request, checked above, still holds it.
                return True
            return interaction_of(row, delivered) is not None
        controls = [row for row in rows if stands(row)]
        # Sections the reader saw folded stay folded, as the screen holds
        # them now; rows the reader was shown and that changed since are
        # "changed"; any other row the reader never saw is plain unseen.
        folded_cats = {section.get("cat") for section in presented.closed_sections or ()
                       if isinstance(section, dict) and not section.get("changed")
                       and section.get("cat") is not None}
        closed = [section for section in unshown if section.get("cat") in folded_cats]
        listed = [dict(member, _scope=("buttons", section.get("cat")))
                  if section.get("cat") is not None else member
                  for section in closed for member in section.get("members") or ()]
        closed += unseen_entries(data, [row for row in changed if not is_shown_row(row, listed)],
                                 changed=True, controls=rows)
        closed += unseen_entries(data, [row for row in new if not is_shown_row(row, listed)],
                                 changed=False, controls=rows)
        # Choices pinned by the unchanged request stay as shown.
        request_keys = request_only_keys(live)
    else:
        if fresh.get("pending") or any(row.get("section") != "buttons" for row in rows):
            return None
        controls = [row for row in rows if row.get("section") == "buttons" and row.get("number") in numbers]
        delivered = [row for row in live_rows if is_shown_row(row, surface_rows)]
        listed = [dict(member, _scope=("buttons", section.get("cat"))) if section.get("cat") is not None
                  else member for section in unshown for member in section.get("members") or ()]
        closed = list(unshown) + unseen_entries(
            data, [row for row in live if not row.get("_request_only")
                   and not is_shown_row(row, surface_rows) and not is_shown_row(row, listed)],
            changed=False, controls=rows)
        request_keys = []
    table = {key: value for key, value in fresh.items() if key.startswith("_") and key != "_footer"}
    table.update(buttons=fresh.get("buttons"), controls=controls, _closed_sections=closed,
                 _delivered_interactions=delivered, _delivered_request_keys=request_keys)
    if fresh.get("pending"):
        table["pending"] = fresh["pending"]
    return table


def request_only_keys(interactions) -> list:
    from .decision import decision_target_key
    return [decision_target_key(row) for row in interactions if row.get("_request_only")]


# --- The reader ------------------------------------------------------------------
# act, adjust and drag resolve numbers, abbreviations, closed rows and the
# unread-story fence against these, never against the live screen alone.

def table_record(client):
    """The persisted record of the table the reader was last shown, as
    stored (None when none was published)."""
    return getattr(client, "presented_decision", None)


def read_table(client, *, frozen=None) -> PresentedTable:
    """The table the reader was last shown; an auto-retry passes its own
    ``frozen`` table (verified equivalent to the shown one) instead."""
    return PresentedTable.from_dict(frozen if isinstance(frozen, dict) else table_record(client))


def poll_unpublished(client, **kwargs):
    """Internal polls observe rows without presenting a raw input prompt."""
    with private_read(None):
        return client.poll(**kwargs)


def publish_polled_input(client, events, state=None):
    """Bind the raw row the reader saw, never the possibly enriched pending."""
    if _reads_record_nothing() or _COMPOSING_PUBLIC_RESPONSE.get():
        return
    row = next((e for e in reversed(events) if e.get("type") == "input_request"), None)
    if row:
        state = state or getattr(client, "last_decision_state", None) or {}
        client._direct_input_prompt = None
        client._polled_input_prompt = input_prompt_identity(row, state.get("decision")) or {}


def record_direct_input(client, pending, decision):
    """Keep raw Python reads separate from rendered replies. A frontend
    probing state during session restore cannot publish that prompt."""
    if _reads_record_nothing() or _COMPOSING_PUBLIC_RESPONSE.get():
        return
    prompt = input_prompt_identity(pending, decision)
    if prompt is not None:
        client._direct_input_prompt = prompt


def presented_input_prompt(client) -> dict | None:
    """A delivered prompt, {} for an invalidated decision, None before any presentation."""
    polled = getattr(client, "_polled_input_prompt", None)
    if isinstance(polled, dict):
        return polled
    table = read_table(client)
    if isinstance(table.input_prompt, dict) and table.request_id == table.input_prompt.get("id"):
        return table.input_prompt
    # A rebind clears the table but retains its epoch. Repeating a refusal
    # after that reset must still require the replacement to be shown.
    epoch = getattr(client, "last_rendered_epoch", None)
    current = getattr(client, "instance_id", None), getattr(client, "_instance_reset_generation", None)
    if table or getattr(client, "last_shown_decision", None) or (epoch and epoch != current):
        return {}
    return None


def shown_fence(client):
    """The decision an exact label act is fenced against: the shown table's,
    narrowed to its delivered targets, else the last whole reply's (it
    survives the table being cleared by an instance change, a lane takeover
    or the CLI withholding a reply)."""
    return read_table(client).fence() or getattr(client, "last_shown_decision", None)


# --- Persisted form ----------------------------------------------------------
# Both continuations (the CLI's session file and the MCP reader checkpoint)
# save and restore the table through these functions. Acting relies on it: a
# numbered act replies to the table that was presented, and an exact label
# act is fenced against unread story that led to a newer decision. A restart
# that forgot it would let an old answer bind to a newer decision the reader
# never saw.

def shown_decision_snapshot(client) -> dict:
    """JSON-ready record of the last presented decision and its timeline."""
    epoch = getattr(client, "last_rendered_epoch", None)
    return {
        "presented_decision": getattr(client, "presented_decision", None),
        "last_shown_decision": getattr(client, "last_shown_decision", None),
        "rendered_epoch": list(epoch) if epoch else None,
        "polled_input_prompt": getattr(client, "_polled_input_prompt", None),
    }


def check_shown_decision(saved) -> None:
    """Raise ValueError unless ``saved`` is a well-formed snapshot."""
    if not isinstance(saved, dict):
        raise ValueError("Invalid shown decision checkpoint")
    epoch = saved.get("rendered_epoch")
    if (not isinstance(saved.get("presented_decision"), (dict, type(None)))
            or not isinstance(saved.get("polled_input_prompt"), (dict, type(None)))
            or not isinstance(saved.get("last_shown_decision"), (dict, type(None)))
            or not (epoch is None or isinstance(epoch, (list, tuple)) and len(epoch) == 2)):
        raise ValueError("Invalid shown decision checkpoint")


def restore_shown_decision(client, saved, *, verified=True) -> None:
    """Restore a snapshot onto a client whose saved instance is restored.

    ``verified`` says the saved game instance is still the live one, or is
    not yet known to differ (the client's timeline observation then clears
    the presentation on its first read, as for a reader that kept running).
    An unverified snapshot keeps only what fences acts: the decision shown
    and its timeline. Its numbered table is never restored, so a numbered
    act asks for a fresh presentation instead of binding to a newer decision.
    Raises ValueError for a malformed snapshot.
    """
    check_shown_decision(saved)
    presented = saved.get("presented_decision")
    shown = saved.get("last_shown_decision")
    epoch = saved.get("rendered_epoch")
    client._direct_input_prompt = None
    polled = saved.get("polled_input_prompt")
    # Even a raw poll with no rendered menu fences a later answer. None
    # would authorize first-use binding to the replacement game's prompt.
    client._polled_input_prompt = {} if not verified and polled is not None else polled
    client.presented_decision = presented if verified else None
    client.last_shown_decision = shown
    instance = getattr(client, "instance_id", None)
    client.last_rendered_epoch = tuple(epoch) if epoch else (
        (instance, getattr(client, "_instance_reset_generation", None))
        if instance is not None else None)
    # Shown before this process sent anything.
    client._presented_action_serial = 0


def forget_shown_decision(client) -> None:
    """A new binding: nothing shown before it describes its decisions."""
    clear_table(client)
    client.last_shown_decision = None


# --- Auto-retry equivalence ---------------------------------------------------

from .decision import DECISION_IDENTITY_FIELDS

_DECISION_IDENTITY_FIELDS = DECISION_IDENTITY_FIELDS


def _same_decision_identity(shown: object, current: object) -> bool:
    return (
        isinstance(shown, dict)
        and isinstance(current, dict)
        and all(shown.get(key) == current.get(key) for key in DECISION_IDENTITY_FIELDS)
    )


def decisions_equivalent(shown: object, current: object) -> bool:
    """Same game identity and button occurrences (table equality is separate).

    Identity (instance, reset, epoch, timeline, shim, owner) and occurrences
    must be equal. The complete ordered table is compared by
    tables_equivalent; the bounded diagnostic surface_rows are never a
    correctness proof (two swapped rows past their bound would compare equal).
    """
    return (
        _same_decision_identity(shown, current)
        and shown.get("target_occurrences") == current.get("target_occurrences")
    )


def shown_target_current(shown: dict, current: object, row: dict) -> bool:
    """The live row is the same occurrence the shown decision held."""
    from .decision import decision_target_key
    if not _same_decision_identity(shown, current):
        return False
    if ((row.get("source") == "choice" or row.get("_request_only"))
            and shown.get("request_id") != current.get("request_id")):
        return False  # A choice is pinned by its request.
    key = decision_target_key(row)
    shown_occurrences = shown.get("target_occurrences") or {}
    return key in shown_occurrences and shown_occurrences[key] == (
        current.get("target_occurrences") or {}).get(key)


def canonical_interaction(row: dict) -> tuple:
    from .decision import interaction_fingerprint
    fingerprint = interaction_fingerprint(row)
    fingerprint.pop("id", None)  # volatile across re-registration
    return tuple(sorted((key, json.dumps(value, sort_keys=True, default=str))
                        for key, value in fingerprint.items()))


def tables_equivalent(shown: dict, frozen: dict, number: int) -> bool:
    """Complete ordered control tables match, and the selected row is the same.

    Every numbered control (number, label, source, section) and every
    interaction's fingerprint (target, binding revision; ids excluded) must
    match in order, with no length cap. The agent's selected number must
    name a row whose own interaction fingerprint is identical in both.
    Both tables are in their persisted form.
    """
    # Rows of sections the reader saw closed are not part of what was shown.
    folded = {member.get("number") for section in shown.get("closed_sections") or []
              if isinstance(section, dict) for member in section.get("members") or []
              if isinstance(member, dict) and type(member.get("number")) is int}
    # A table that records what it delivered (folded, format-omitted or
    # sections-read rows left out) is compared on those rows only: the
    # frozen read is the whole screen.
    narrowed = isinstance(shown.get("delivered"), list)
    shown_numbers = {(row.get("number"), row.get("section")) for row in shown.get("controls") or ()
                     if isinstance(row, dict)}
    shown_rows = [row for row in shown.get("interactions") or () if isinstance(row, dict)]
    def controls(table):
        return [(row.get("number"), row.get("label"), row.get("source"), row.get("section"))
                for row in table.get("controls") or [] if isinstance(row, dict)
                and not (table is not shown and row.get("number") in folded)
                and not (table is not shown and narrowed
                         and (row.get("number"), row.get("section")) not in shown_numbers)]
    def interactions(table):
        return [canonical_interaction(row) for row in table.get("interactions") or []
                if isinstance(row, dict) and not row.get("_request_only")
                and not (table is not shown and narrowed
                         and not any(same_row(item, row) for item in shown_rows))]
    if controls(shown) != controls(frozen) or interactions(shown) != interactions(frozen):
        return False
    def selected(table):
        row = next((row for row in table.get("controls") or []
                    if isinstance(row, dict) and row.get("number") == number), None)
        if row is None:
            return None
        target = next((item for item in table.get("interactions") or []
                       if isinstance(item, dict) and row.get("id") is not None and item.get("id") == row.get("id")),
                      None)
        return (row.get("label"), row.get("source"),
                canonical_interaction(target) if target is not None else None)
    before, after = selected(shown), selected(frozen)
    return before is not None and before == after


def retry_rebind(ctx, deadline: float, shown: dict, number: int):
    """Privately re-read state; return a frozen equivalent table (persisted
    form), or None.

    None means the retry must not run: no shown table, story arrived, the
    game identity or occurrences changed, or the complete ordered control
    table (and the selected row) differs from the one the agent was shown.
    The published binding is never read or replaced here.
    """
    from .handlers import handle_state  # The state tool itself: handlers owns it.
    from .presentation import presentation_decision
    if not isinstance(shown, dict) or not isinstance(shown.get("decision"), dict):
        return None
    # Private: this read records nothing as presented, exactly like the
    # act's own preflight.
    try:
        with private_read(ctx.client):
            fresh = handle_state(ctx, {"brief": False, "_suppress_details": True,
                                       "_result_deadline": deadline})
    except Exception:
        return None
    if not isinstance(fresh, dict) or fresh.get("error") or fresh.get("unread_story"):
        return None
    data = fresh.get("_data") if isinstance(fresh.get("_data"), dict) else {}
    current = presentation_decision(data) or presentation_decision(fresh)
    binding = rendered_binding(fresh)
    if binding is None or not decisions_equivalent(shown["decision"], current):
        return None
    # A choice is pinned by its request, as in shown_target_current: a menu
    # re-registered with the same rows is a menu the agent never saw.
    if (any(isinstance(row, dict) and (row.get("source") == "choice" or row.get("_request_only"))
            for key in ("controls", "interactions") for row in shown.get(key) or [])
            and shown["decision"].get("request_id") != current.get("request_id")):
        return None
    frozen = build_table(binding, fresh)
    if frozen is None:
        return None
    frozen = frozen.as_dict()
    if not tables_equivalent(shown, frozen, number):
        return None
    return frozen


def retry_number(target, by, shown: dict, resolved=None) -> int | None:
    """The shown table's number for the agent's target, or None.

    The retry always submits a number pinned to the frozen table, so a label
    can never be re-resolved on a newer menu. A label must name exactly one
    shown row.
    """
    controls = [row for row in (shown.get("controls") or []) if isinstance(row, dict)]
    text = str(target).strip()
    if by != "label" and text.isascii() and text.isdigit():
        number = int(text)
        return number if any(row.get("number") == number for row in controls) else None
    if by == "number":
        return None
    matches = [row for row in controls
               if type(row.get("number")) is int and row.get("label") == text]
    if not matches and resolved:
        # A partial label or an ID was resolved on the first attempt. Only
        # retry if that exact interaction identifies one printed number.
        matches = [row for row in controls if type(row.get("number")) is int
                   and printed_as(resolved, dict(row, _screen_choice=row.get("source") == "choice"))]
    if len(matches) != 1:
        return None
    # The first attempt resolved against live interactions. In particular
    # an exact id wins over a different button with that id as its label.
    selected = matches[0]
    if resolved and not printed_as(resolved, dict(selected, _screen_choice=selected.get("source") == "choice")):
        return None
    return selected["number"]


# --- Row identity --------------------------------------------------------------
# One rule: a row is its interaction id, or, without one, its displayed label
# within the section (or pending block) that holds it, and a choice only ever
# matches a choice (``same_row``). The scoped forms below apply that rule to
# rows of a given shape: printed rows carry their scope (``_scope``), recorded
# members their section (``cat``), control rows their number.

def row_section(row: dict) -> str | None:
    """The button section a row sits in (its category), or None for a
    choice: the scope of an id-less row's label."""
    if not isinstance(row, dict) or row.get("source") == "choice" or row.get("_request_only"):
        return None
    from .format import _button_category_value, _categorize_button
    try:
        return _button_category_value(row) or _categorize_button(row)
    except Exception:
        return None


def same_row(a: dict, b: dict) -> bool:
    """Whether two rows (interactions, surface rows or recorded members)
    name the same control: by id when either has one, else by displayed
    label within the same section, and choice with choice."""
    if a.get("id") is not None or b.get("id") is not None:
        return a.get("id") == b.get("id")
    from .format import choice_label_for_display
    label_a = choice_label_for_display(a.get("display_label") or a.get("label"))
    label_b = choice_label_for_display(b.get("display_label") or b.get("label"))
    if label_a != label_b:
        return False
    scope_a = a.get("_cat", row_section(a))
    scope_b = b.get("_cat", row_section(b))
    return scope_a == scope_b


def screen_holder(rendered):
    """The part of a reply that printed its screen: the reply itself, or the
    wait it nests when only that copy shows the buttons (a raw command's
    receipt, sections.present_sections)."""
    if not isinstance(rendered, dict):
        return rendered
    nested = rendered.get("wait")
    if (isinstance(nested, dict) and not rendered.get("buttons") and not rendered.get("pending")
            and nested.get("buttons") and isinstance(nested.get("_data"), dict)):
        return nested
    return rendered


def printed_rows(result: dict) -> list:
    """The rows a reply printed, as its renderer recorded them: an allow-list
    of what the reader saw, read from no text.

    The button block records the categories it emitted, after the format's
    own filtering (quiet omits navigation and info) and after folding
    (``_buttons_categorized``; a folded section emits only its count). The
    choice block emits the surface's pending choices and actions as
    ``format_pending_text`` lists them. Each row carries its scope:
    ``("buttons", category)`` or ``("pending", "choice" | category)``, so an
    id-less row never stands for a same-label row elsewhere.
    """
    from .format import PresentedSurface, _is_suppressed_pending_action, item_is_disabled
    data = result.get("_data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return []
    printed = []
    cats = result.get("_buttons_categorized") if result.get("buttons") else None
    if isinstance(cats, dict):
        for cat, rows in cats.items():
            printed += [dict(row, _scope=("buttons", cat)) for row in rows or () if isinstance(row, dict)]
    if result.get("pending"):
        try:
            surface = PresentedSurface(data)
            pending = surface.pending or {}
        except Exception:
            return printed
        printed += [dict(row, source="choice", _scope=("pending", "choice"),
                         _screen_choice=surface.screen_choices)
                    for row in pending.get("choices") or () if isinstance(row, dict)]
        printed += [dict(row, _scope=("pending", row.get("category")))
                    for row in pending.get("actions") or () if isinstance(row, dict)
                    and str(row.get("label") or "").strip() and not _is_suppressed_pending_action(row)
                    and (row.get("category") or not item_is_disabled(row))]
    return printed


def printed_as(interaction: dict, row: dict) -> bool:
    """Whether a printed row (printed_rows) is this interaction: by id, else
    (both without one) by displayed label within the row's scope, so a
    same-label row of another section is never it. A choice row of the
    pending block is pinned by its request and printed without its
    interaction id: it is the choice interaction with its label."""
    from .format import choice_label_for_display
    is_choice = interaction.get("source") == "choice" or bool(interaction.get("_request_only"))
    if row.get("_screen_choice") and interaction.get("source") in ("button", "screen"):
        # Only a synthetic choice list may promote these buttons. An actual
        # menu and a modal button panel keep their own distinct scopes.
        from .format import _interaction_is_story_choice_candidate, _pending_choice_id, pending_interaction_label
        if not _interaction_is_story_choice_candidate(interaction):
            return False
        if row.get("id") is None and _pending_choice_id(interaction) is None:
            return pending_interaction_label(interaction) == row.get("label")
    elif (row.get("source") == "choice") != is_choice:
        return False
    label = choice_label_for_display(interaction.get("display_label"))
    if is_choice and (row.get("id") is None or interaction.get("_request_only")):
        return label == row.get("label")
    if interaction.get("id") is not None or row.get("id") is not None:
        return interaction.get("id") == row.get("id")
    scope = row.get("_scope")
    if isinstance(scope, tuple) and scope[0] == "buttons" and scope[1] is not None:
        from .format import _button_category_value, _categorize_button
        category = _button_category_value(interaction) or _categorize_button(interaction)
        if category != scope[1]:
            return False
    return label == row.get("label")


def is_shown_row(interaction: dict, rows) -> bool:
    """Whether a live interaction is one of ``rows`` (surface rows or closed
    members): by id when it has one, else by its displayed label, within the
    row's section when the row names one (``_scope``)."""
    from .format import choice_label_for_display
    label = choice_label_for_display(interaction.get("display_label") or interaction.get("label"))
    for row in rows:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("_scope"), tuple):
            if printed_as(interaction, row):
                return True
            continue
        if interaction.get("id") is not None or row.get("id") is not None:
            if row.get("id") == interaction.get("id"):
                return True
        elif row.get("label") == label:
            return True
    return False


def interaction_of(control: dict, interactions) -> dict | None:
    """The single interaction a control row stands for: by id, else a
    choice by its displayed label."""
    if control.get("_screen_choice"):
        found = [row for row in interactions or () if isinstance(row, dict) and printed_as(row, control)]
    elif control.get("id") is not None:
        found = [row for row in interactions or () if isinstance(row, dict) and row.get("id") == control["id"]]
    else:
        from .format import choice_label_for_display
        is_choice = control.get("source") == "choice"
        scope = None if is_choice else row_section(control)
        found = [row for row in interactions or () if isinstance(row, dict)
                 and (row.get("source") == "choice") == is_choice
                 and choice_label_for_display(row.get("display_label")) == control.get("label")
                 and (scope is None or row_section(row) in (None, scope))]
    return found[0] if len(found) == 1 else None


def row_evidence(interaction: dict, interactions: list, decision) -> tuple | None:
    """What ``interaction`` acts on as ``interactions`` (with ``decision``)
    hold it: the target identity and binding revision of the single row with
    its id (else its label and source) and that row's occurrence; None when
    no single row is it."""
    from .decision import decision_target_key
    found = [row for row in interactions if isinstance(row, dict) and same_row(row, interaction)]
    if len(found) != 1:
        return None
    occurrences = decision.get("target_occurrences") if isinstance(decision, dict) else None
    return (canonical_interaction(found[0]),
            (occurrences or {}).get(decision_target_key(found[0])))


def unseen_entries(data: dict, interactions: list, *, changed: bool, controls=()) -> list:
    """Closed-section entries for live rows the reader was not shown as they
    are now, grouped by the section each sits in (a row outside every
    section, such as a choice, gets an entry without a section). ``changed``
    marks rows the reader saw with another action (``section_changed``)."""
    from .format import PresentedSurface, choice_label_for_display
    from .sections import display_names, section_header
    surface = PresentedSurface(data)
    extra = surface.categories
    names = display_names(section_header(cat, extra) for cat in surface.buttons)
    grouped = {}
    for item in interactions:
        label = choice_label_for_display(item.get("display_label") or item.get("label"))
        home = None
        scope = row_section(item)
        for cat, rows in surface.buttons.items():
            for row in rows:
                if ((item.get("id") is not None and row.get("id") == item.get("id"))
                        or (item.get("id") is None and row.get("id") is None and row.get("label") == label
                            and scope in (None, cat))):
                    home = (cat, row)
                    break
            if home:
                break
        cat = home[0] if home else None
        number = home[1].get("display_index") if home else None
        if home is None:
            # Outside every section (a choice or a pending action): its
            # number, if it has one, is the table's.
            numbered = [row for row in controls or () if isinstance(row, dict) and (
                printed_as(item, dict(row, _screen_choice=True))
                if surface.screen_choices and row.get("source") == "choice" else
                (item.get("id") is not None and row.get("id") == item.get("id"))
                or (item.get("id") is None and row.get("label") == label
                    and (row.get("source") == "choice") == (item.get("source") == "choice")))]
            number = numbered[0].get("number") if len(numbered) == 1 else None
        grouped.setdefault(cat, []).append({
            "number": number, "id": item.get("id"), "label": home[1].get("label") if home else label})
    entries = []
    for cat, members in grouped.items():
        entry = {"cat": cat, "members": members, "changed": changed}
        if cat is not None:
            entry.update(section=names[section_header(cat, extra)], header=section_header(cat, extra))
        entries.append(entry)
    return entries


def closed_member(closed_sections, *, number=None, identity=None, label=None,
                  section=None) -> dict | None:
    """The closed section holding a number, control id or label, if any."""
    for entry in closed_sections or ():
        if not isinstance(entry, dict):
            continue
        for member in entry.get("members") or ():
            if not isinstance(member, dict):
                continue
            if ((number is not None and member.get("number") == number)
                    or (identity is not None and member.get("id") is not None
                        and member.get("id") == identity)
                    or (label is not None and member.get("id") is None and member.get("label") == label
                        and (section is None or entry.get("cat") in (None, section)))):
                return entry
    return None


def closed_section_refusal(section: dict, what: str) -> dict:
    """Refuse a target the reader was not shown because its section is closed."""
    from .action_outcome import refusal
    from .format import tool_ref
    name = section.get("section") or section.get("header") or ""
    if not name:
        # A row outside every section (a choice): a full read shows it.
        return refusal(
            "section_changed" if section.get("changed") else "section_closed",
            "Did not act: {} {} since your last full reply. {} to see it.".format(
                what, "changed" if section.get("changed") else "was not shown",
                tool_ref("state", verb="Read")))
    if section.get("changed"):
        return refusal(
            "section_changed",
            'Did not act: {} in "{}" changed since it was shown. {} to see it.'.format(
                what, name, tool_ref("sections", show=name, verb="Call")),
            section=name)
    return refusal(
        "section_closed",
        'Did not act: {} is in the closed section "{}". {} to see it.'.format(
            what, name, tool_ref("sections", show=name, verb="Call")),
        section=name)
