"""The JSON a tool result reads as: friendly ``json`` or the whole ``debug`` envelope.

``format="debug"`` is the public envelope every tool returned as JSON before
(``strip_internal_result_fields``): nonces, fingerprints, binding counts, the
transaction object, the raw nested ``wait`` and discovery-only input rows.

``format="json"`` is one projection of that envelope, for every tool
(``friendly_json_result``). It keeps the fields text shows, as structured
values, and leaves out bookkeeping:

- Every tool: no fingerprints, binding counts, transaction object, clocks or
  sequence counters; nonces and request ids only while recovery needs them
  (an action still pending or unconfirmed); no ``null`` fields; no
  ``discovery_only`` input_controls rows; controls rows without the raw shim
  ``index``/``display_index``; a row's ``description``, ``tooltip`` and
  ``group_description`` only when text shows them after its label; a pending
  choice as text shows it: caption rows read as its ``prompt`` (not as
  choices), its choices and actions carry text's ``number``, not ``index``.
- Action tools (act, adjust, drag, input_text, back, back_all, rewind,
  replay, advance, load): the receipt is ``action_outcome`` with its
  ``error``/``reason``/``retry_guidance``/``warning`` and any operation result
  (adjust readback, drag phase, returned URLs), not the input record or raw
  bridge frame the receipt carried; the observation sits at the
  top level under the names wait and state use (story, pending, buttons,
  controls, input_controls, status; a wait's stat and inventory changes
  read as ``stat_changes``); the nested ``wait`` copy becomes
  ``wait: {issued, ended_by, timed_out}`` (ended_by as the loop recorded it,
  left out when nothing recorded why it stopped). Only those screen fields
  move up from the nested wait; its error or reason is not the action's.
- ``wait`` itself carries the same ``wait: {ended_by, timed_out}`` (one
  derivation and one path for both).
- ``status`` is the status line text shows at the top of state and the foot
  of act and wait (the game mod's one-line summary: day, place, HP), when
  text shows one (``recorded_status_line``), and nothing else: not an
  input's ``resolved`` (a closed game reads as
  ``stream_closed``/``process``/``reservation_ended``). The game's lifecycle
  value is ``game_status``, when state text prints one
  (``recorded_game_status``). A text render's ``brief`` is left out (the
  status line is ``status``). Drag evidence (execution_applied, gesture
  phases) stays only on drag.
- ``saves`` keeps its rows, not the ``text`` that words the same rows.
- Read-only tools (``READ_ONLY_TOOLS``) carry ``action_outcome`` only when
  the read was refused or failed; nothing was applied.
- Other tools keep their public fields (save slot, recovery paths, profile
  applied/skipped lists, games, capabilities, session files).
"""

from __future__ import annotations

from typing import Any

from .action_outcome import resume_ids
from .render_text import render_game_label
from .format import _story_echo_key, shown_control_descriptions
from .shim_schema import (
    ADJUSTMENT_RESULT_FIELDS,
    CONTROL_DESCRIPTION_FIELDS,
    DRAG_RESULT_FIELDS,
    EXTERNAL_LINK_RESULT_FIELDS,
    TIMER_RESULT_FIELDS,
)

# Agent-facing values of a tool's ``format`` argument and of set_format.
RESULT_FORMATS = ("text", "quiet", "json", "debug")


def handler_format(fmt: Any) -> Any:
    """The format handlers compose for: debug and json share one envelope."""
    return "json" if fmt == "debug" else fmt


# Tools whose result is an action receipt plus the screen it led to (the
# text renderer's ACTION_TEXT_TOOLS).
ACTION_TOOLS = frozenset({
    "act", "adjust", "drag", "input_text", "back", "back_all", "rewind", "replay", "advance", "load"})

# Tools that only read: "applied" would claim an action that never ran, so a
# successful read carries no action_outcome (a refusal or failure keeps it).
READ_ONLY_TOOLS = frozenset({
    "state", "games", "saves", "transcript", "screenshot", "inspect", "progress", "save_scan",
    "sections", "info"})

# Tools with a wait argument: their friendly result always says whether a
# wait ran (act(wait=false) -> wait.issued=false).
WAITING_TOOLS = frozenset({"act", "adjust", "drag", "input_text"})

# Identities, clocks, counters and transaction internals: never needed to act.
_BOOKKEEPING = frozenset({
    "request_fingerprint", "binding_counts", "transaction", "transaction_pending",
    "accepted_at", "applied_at", "accepted_event_seq", "initial_request_id",
    "timeline_serial", "reset_generation", "current_reset_generation",
    "delivery_cursor", "delivery_end", "drain_index", "revision", "settled_by",
    "wait_after_action", "story_entry", "causal_boundary", "transport_command",
    "confirmed", "read_only", "presentation_lane_superseded", "outcome_confirmed",
})

# Ids that name an operation for recovery: kept only while it is unresolved.
# A refusal names the id to resume with in ``resume_with``, kept only when
# this tool can take that id back.
_RECOVERY_IDS = ("action_nonce", "command_nonce", "nonce", "input_nonce", "request_id",
                 "auto_confirm_nonce", "nonce_kind", "nonce_guidance")

# An action's own execution evidence, which action_outcome states once.
_ACTION_EVIDENCE = frozenset({
    "ok", "success", "action_id", "slot_id", "submitted_target", "transaction_state",
    "delivery", "click_executed", "target_hovered", "execution_applied",
    "execution_pending", "resolved_as", "interaction_type", "screen", "note",
    "action_names", "action_strs", "matched", "index",
    # The input record input_text resolved (the shim's identities and what
    # it read back); a person's own value is in the warning text shows.
    "instance_id", "current_instance_id", "submitted_text", "value", "masked",
    "resolved_by", "auto_confirm_skipped", "input_applied",
    # The raw frame a navigation receipt carries (back renders it): the
    # observation is the composed story/pending/buttons/controls.
    "pending_request", "game_state", "screen_content", "context", "decision",
    "presentation_ready",
})

# Operation results an action reports (adjust readback, returned URLs);
# drag adds its phases and evidence (DRAG_RESULT_FIELDS) on drag alone.
_OPERATION_FIELDS = ADJUSTMENT_RESULT_FIELDS | EXTERNAL_LINK_RESULT_FIELDS | TIMER_RESULT_FIELDS

# What a transaction view may know that its envelope did not promote.
_TRANSACTION_VERDICT_FIELDS = ("error", "reason", "retry_safe", "recovery_required",
                               "outcome_unconfirmed", "mutation_may_have_applied")

_WAIT_META = ("issued", "ended_by", "timed_out")

# Why a wait stopped, as the wait/settle loop records it on the result
# (internal ``_ended_by``: handlers.handle_wait from client.wait's
# stop_reason, act_settle's story hand-back). action_pending comes from the
# verdict, game_ended also from stream_closed. Nothing recorded: no ended_by.
ENDED_BY_VALUES = ("decision", "story_window", "idle", "game_ended", "interrupted",
                   "deadline", "action_pending", "held_line")
_TIMED_OUT = frozenset({"story_window", "idle", "deadline", "action_pending"})

# The screen a nested wait saw, under the names wait and state use: the only
# nested fields that may stand in for a missing top-level one (a cancelled
# call's story). Its error or reason is the wait's, not the action's.
STORY_KEYS = ("text", "screen_text", "pending", "buttons", "brief")
_LIFTED_WAIT_KEYS = frozenset(STORY_KEYS) | {
    "story", "controls", "input_controls", "status", "stat_changes", "playback_status", "_footer"}


def recorded_status_line(result: Any) -> str | None:
    """The status line text shows, on a composed (not yet stripped) result.

    That is the game mod's one-line summary: state renders it as its brief
    line, act and wait as their footer (``_footer``, which a render drops
    when the sampled stats disagree with the deltas it shows). A JSON render
    carries it only in its source data (``_data``) or, for state, as
    ``_status_line`` (state_format.state_status_line: the summary) or ``_stats_summary``. None
    when text shows no such line.
    """
    if not isinstance(result, dict) or result.get("surface_current") is False:
        return None  # Text drops a recovered observation's status line.
    for view in (result, result.get("wait")):
        if not isinstance(view, dict):
            continue
        for source in (view, view.get("_data")):
            if not isinstance(source, dict):
                continue
            if isinstance(source.get("_status_line"), str) and source["_status_line"]:
                return source["_status_line"]
            footer = source.get("_footer")
            if isinstance(footer, str) and footer.strip():
                return footer.strip()
            if source.get("_stats_summary"):
                return render_game_label(source["_stats_summary"])
    return None


def recorded_ended_by(result: Any) -> str | None:
    """The loop's own stop reason on a composed (not yet stripped) result."""
    if not isinstance(result, dict):
        return None
    for view in (result, result.get("wait")):
        if isinstance(view, dict) and view.get("_ended_by") in ENDED_BY_VALUES:
            return view["_ended_by"]
    return None


def debug_wait_result(public: dict, result: Any) -> dict:
    """Expose the poll exit separately from the composed reply's decision."""
    if not isinstance(result, dict):
        return public
    reason = result.get("_wait_stop_reason")
    ended = recorded_ended_by(result)
    if not reason and not ended:
        return public
    out = dict(public)
    if reason:
        out["stop_reason"] = reason
    if ended:
        out["ended_by"] = ended
    return out


def _stop_meta(result: dict, outcome: Any, recorded: str | None) -> dict:
    """Why a wait returned (the wait tool's or an action's): the recorded reason, never wording."""
    if recorded == "game_ended" or result.get("stream_closed"):
        ended_by = "game_ended"
    elif outcome == "pending":
        ended_by = "action_pending"
    elif recorded is not None:
        ended_by = recorded
    elif (result.get("pending") and not isinstance(result["pending"], bool)) or result.get("controls"):
        # A screen-only settle reads state, not the wait loop: no stop reason
        # was recorded, but a decision on screen is one.
        ended_by = "decision"
    else:
        return {"timed_out": False}
    return {"ended_by": ended_by, "timed_out": ended_by in _TIMED_OUT}


def _wait_meta(result: dict, outcome: Any, recorded: str | None) -> dict:
    """An action's nested wait: whether it ran, and why it returned."""
    if not isinstance(result.get("wait"), dict):
        return {"issued": False}
    return dict({"issued": True}, **_stop_meta(result, outcome, recorded))


def _operable_rows(rows: Any) -> list:
    if not isinstance(rows, list):
        return []
    return [row for row in rows
            if not (isinstance(row, dict) and row.get("availability") == "discovery_only")]


def _described_row(row: Any) -> Any:
    """A listed row keeps author text only when text shows it after the label."""
    if not isinstance(row, dict):
        return row
    shown = shown_control_descriptions(row)
    return {key: value for key, value in row.items()
            if key != "playback_control" and not (key in CONTROL_DESCRIPTION_FIELDS and key not in shown)}


def _control_row(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    # Raw shim indices are diagnostic; act takes the number.
    return {key: value for key, value in _described_row(row).items()
            if key not in ("index", "display_index")
            and not (key in ("disabled", "is_selected") and value is False)}


def _numbered_row(row: Any, numbered: bool = True) -> Any:
    """A pending row as a controls row: the number act takes, when text numbers it."""
    if not isinstance(row, dict):
        return row
    out = _control_row(row)
    number = row.get("index")
    if numbered and type(number) is int:
        out["number"] = number
    return out


def _pending_view(pending: dict, story: Any) -> dict:
    """A choice as text presents it: the menu's caption reads as its
    ``prompt`` (left out when the story above already shows that line), and
    its choices and actions carry the number text shows, not shim indices."""
    if pending.get("type") != "choice":
        return pending
    view = {key: value for key, value in pending.items() if key not in ("choices", "actions")}
    seen ={_story_echo_key(row.get("text")) for row in story or ()
            if isinstance(row, dict) and row.get("type") in ("narration", "dialogue")
            and str(row.get("text") or "").strip()}
    numbered = not pending.get("auto_advancing")  # Text: "taken automatically", no number.
    captions, choices = [], []
    for row in pending.get("choices") if isinstance(pending.get("choices"), list) else ():
        if isinstance(row, dict) and row.get("caption"):
            caption = str(row.get("label") or "").strip()
            if caption and _story_echo_key(caption) not in seen:
                captions.append(caption)
            continue
        choices.append(_numbered_row(row, numbered))
    if captions:
        view["prompt"] = "\n\n".join(captions)
    view["choices"] = choices
    if isinstance(pending.get("actions"), list):
        view["actions"] = [_numbered_row(row) for row in pending["actions"]]
    return view


def recorded_game_status(result: Any) -> str | None:
    """The lifecycle value state text prints (format.state_game_status), recorded
    on a JSON state render as ``_game_status``; None when text prints none."""
    if not isinstance(result, dict) or result.get("surface_current") is False:
        return None
    value = result.get("_game_status")
    return value if isinstance(value, str) and value else None


def friendly_json_result(name: str | None, public: Any, *, ended_by: str | None = None,
                         status_line: str | None = None, game_status: str | None = None) -> Any:
    """Project one public envelope (the debug JSON) into friendly JSON.

    ``public`` is the finalized result after ``strip_internal_result_fields``;
    ``ended_by``, ``status_line`` and ``game_status`` are ``recorded_ended_by``,
    ``recorded_status_line`` and ``recorded_game_status`` of the result before
    stripping (without a status line,
    the status line is the public ``_footer``). The projection never reads
    private fields and never adds values.
    """
    if not isinstance(public, dict):
        return public
    outcome = public.get("action_outcome")
    action = name in ACTION_TOOLS
    transaction = public.get("transaction") if isinstance(public.get("transaction"), dict) else {}
    unresolved = (outcome in ("pending", "unconfirmed") or bool(public.get("recovery_required"))
                  or bool(transaction.get("recovery_required")))
    operation_fields = _OPERATION_FIELDS | (DRAG_RESULT_FIELDS if name == "drag" else frozenset())
    if status_line is None:
        status_line = recorded_status_line(public)
    # An action's receipt, or a wait (observing one or not): its execution
    # evidence is stated once, by action_outcome.
    evidence = action or name == "wait"
    out: dict = {}
    source = dict(public)
    nested = public.get("wait")
    if isinstance(nested, dict):
        # The top level is the composed observation; a screen field only the
        # nested wait carries (a cancelled call's story) moves up, never copied.
        for key, value in nested.items():
            if key in _LIFTED_WAIT_KEYS:
                source.setdefault(key, value)
    for key, value in source.items():
        if value is None or key in _BOOKKEEPING or key == "wait" or key in _WAIT_META:
            continue
        if key.endswith("_fingerprint"):
            continue
        if key in _RECOVERY_IDS and not unresolved:
            continue
        if key == "resume_with":
            value = resume_ids(name, public)
            if not value:
                continue
        if evidence and key not in operation_fields and (
                key in _ACTION_EVIDENCE
                or (outcome == "applied" and key in _TRANSACTION_VERDICT_FIELDS)):
            continue  # Evidence and an applied verdict are action_outcome's; operation results stay.
        if action and key == "binding_validation" and outcome in ("applied", "pending"):
            continue  # As text: a clue on a failure, noise on a success.
        if action and key == "message" and isinstance(value, str) and (
                value.startswith("Command '") and value.endswith("' submitted.")):
            continue  # The generic submission ack; action_outcome says more.
        if key == "type" and value == "command_result":
            continue
        if key == "pending" and isinstance(value, bool):
            continue  # "No decision pending" is action_outcome's; pending names the decision.
        out[key] = value
    if public.get("action_submitted") is not False:
        # A refusal before submission may carry an earlier act's transaction
        # for recovery; its verdict is not this call's (action_outcome).
        for key in _TRANSACTION_VERDICT_FIELDS:
            if outcome == "applied":
                break  # An applied action's verdict is action_outcome.
            if key not in out and transaction.get(key) is not None:
                out[key] = transaction[key]
        if unresolved and "action_nonce" not in out and transaction.get("action_nonce"):
            out["action_nonce"] = transaction["action_nonce"]
    if name in READ_ONLY_TOOLS and out.get("action_outcome") == "applied":
        del out["action_outcome"]
    if name == "wait" and not (transaction or public.get("action_nonce")):
        out.pop("action_outcome", None)  # No action's transaction: nothing ran.
    out.pop("_footer", None)  # The status line, below.
    out.pop("brief", None)  # A text render's line: the status line or the lifecycle value.
    if "input_controls" in out:
        rows = [_described_row(row) for row in _operable_rows(out["input_controls"])]
        if rows:
            out["input_controls"] = rows
        else:
            del out["input_controls"]
    if isinstance(out.get("controls"), list):
        # Keep the binding stable when an automatic hint flickers. Omit
        # only the automatic choice from the public list of actions.
        pending = out.get("pending")
        automatic = isinstance(pending, dict) and pending.get("auto_advancing")
        out["controls"] = [_control_row(row) for row in out["controls"]
                           if not (automatic and isinstance(row, dict) and row.get("source") == "choice")]
    if isinstance(out.get("pending"), dict):
        out["pending"] = _pending_view(out["pending"], out.get("story"))
    if isinstance(out.get("status"), dict):
        # A wait's status block is stat and inventory changes; status keeps
        # meaning the screen's status line, as state reports it.
        changes = dict(out.pop("status"))
        if changes.pop("inventory_current", None) is True and "inventory" in changes:
            # A post-load snapshot is the inventory now ("[inventory]" in
            # text), not a change.
            out.setdefault("inventory", changes.pop("inventory"))
        if changes:
            out["stat_changes"] = changes
    elif action or name in ("state", "wait"):
        out.pop("status", None)  # A lifecycle or receipt value, not the status line.
    if status_line:
        out["status"] = status_line
    if game_status:
        out["game_status"] = game_status
    if name == "saves" and isinstance(out.get("saves"), list):
        out.pop("text", None)  # The rows are the listing; text words the same rows.
    if name == "wait":
        # Stop metadata describes a wait that ran; a refused wait has none.
        # wait(action_nonce) reports the observed action's error or refusal:
        # that wait ran, so only the wait's own refusal drops it.
        refused_wait = (public.get("requested_tool_was_run") is False
                        or (public.get("delivery") == "not_sent" and not public.get("action_nonce")))
        if not refused_wait:
            out["wait"] = _stop_meta(public, outcome, ended_by)
    elif name in WAITING_TOOLS or isinstance(public.get("wait"), dict):
        out["wait"] = _wait_meta(public, outcome, ended_by)
    return out
