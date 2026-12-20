"""Execution evidence, independent of a frontend's success/exit-code convention."""

from dataclasses import dataclass
from contextvars import ContextVar
from typing import Literal

OutcomeKind = Literal['applied', 'pending', 'refused', 'failed', 'unconfirmed']


@dataclass(frozen=True)
class ActionVerdict:
    kind: OutcomeKind
    recovery: Literal['wait', 'state']

    @property
    def exit_code(self) -> int:
        return CLI_OUTCOME_EXIT[self.kind]

    @property
    def accepted(self) -> bool:
        return self.kind in {'applied', 'pending'}


@dataclass
class ActionSubmission:
    """Evidence captured at the send boundary, local to one handler call."""
    command_name: str = "act"
    command: dict | None = None
    response: dict | None = None
    failure: Exception | None = None
    result: dict | None = None
    request_fingerprint: str | None = None


ACTION_SUBMISSION: ContextVar[ActionSubmission | None] = ContextVar('vnflight_action_submission', default=None)


def action_request_fingerprint(target, operation="act", *, value=None, drop_target=None, by=None):
    """Bind nonce recovery to the caller's selector, before screen resolution.

    An explicit ``by`` mode is part of the selector: "1" by number and "1" by
    label are different requests. The default mode keeps the bare form.
    """
    import hashlib
    import json
    payload = dict(operation=operation, target=str(target).strip())
    if by in ("number", "label"):
        payload["by"] = by
    if operation == "adjust":
        payload["value"] = int(value) if type(value) is float and value.is_integer() else value
    if operation == "drag":
        payload["drop_target"] = str(drop_target).strip()
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
        allow_nan=False, separators=(",", ":")).encode("ascii")).hexdigest()


# argparse reserves 2 for invalid command lines. Pending means accepted, not
# completed; unconfirmed must remain distinguishable from both that and refusal.
CLI_OUTCOME_EXIT = dict(applied=0, pending=0, refused=1, failed=1, unconfirmed=3)

def unresolvable_action_guidance() -> str:
    """Built per call so the tool name follows the reading interface."""
    from .format import tool_ref
    return (
        "The action outcome remains unconfirmed and can no longer be determined "
        "from this transaction. Its payload will not be resent. {} "
        "before deciding what to do next; do not assume the action failed."
    ).format(tool_ref("state", verb="Read"))


def transaction_lookup_evidence(transaction: dict | None) -> dict:
    """Frontend fields owned by an unresolved receipt lookup, not execution."""
    if isinstance(transaction, dict) and transaction.get("transaction_state") == "read_unavailable":
        return dict(ok=False, success=False, error=transaction["error"], reason=transaction["reason"])
    if not isinstance(transaction, dict) or transaction.get("transaction_state") != "acceptance_unknown":
        return {}
    fields = dict(ok=False, success=False, outcome_unconfirmed=True,
        error=transaction.get("error") or "The action outcome is unconfirmed; do not assume it failed.")
    if transaction.get("reason"):
        fields["reason"] = transaction["reason"]
    return fields


# A command the bridge can no longer verify: it will not execute again and
# its outcome cannot be read again, so the same nonce has nothing more to say
# (R1-3). Recovery reads the current game, as for a retired command.
TERMINAL_UNKNOWN_COMMAND_REASONS = frozenset({
    "command_retry_identity_unavailable", "save_retry_identity_unavailable",
    "command_result_unavailable", "command_replay_window_expired",
})
# A load whose timeline was replaced while it was observed (R1-5): it may
# have applied, and its observation has ended.
_RETIRED_LOAD_REASONS = frozenset({"load_superseded", "load_instance_changed", "load_identity_changed"})


def action_recovery(result: dict) -> str:
    """Retired uncertainty needs a current-state read, not an endless nonce wait."""
    if result.get("presentation_lane_superseded"):
        return "state"
    if result.get("command_retired") and result.get("pending") is False:
        return "state"
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    if any(view.get("reason") in TERMINAL_UNKNOWN_COMMAND_REASONS | _RETIRED_LOAD_REASONS
           for view in (transaction, result)):
        return "state"
    if (transaction.get("reason") == "result_unavailable"
            or (transaction.get("receipt_read_error") or {}).get("reason") == "result_unavailable"
            or (transaction.get("pending") is False
                and (transaction.get("reason") == "outcome_unconfirmed"
                     or transaction.get("auto_selection_retired")))):
        return "state"
    # A click can have run without a final observable frame. The bridge
    # retires that observation even when a later correction is possible.
    state = transaction.get("transaction_state")
    if state == "failed" or (state and transaction.get("pending") is False):
        if any(view.get("outcome_unconfirmed") or view.get("observation_unconfirmed")
               or view.get("mutation_may_have_applied") for view in (transaction, result)):
            return "state"
    return "wait"


# Did the act reach the game? Every act result states it in ``delivery``,
# set where the result is produced (a refusal before submission, a client
# preflight, a bridge receipt, a shim receipt):
DELIVERY_NOT_SENT = "not_sent"  # Refused before the game could receive it.
DELIVERY_QUEUED = "queued"      # Admitted by the bridge, not yet handed to the game.
DELIVERY_SENT = "sent"          # The game received it (a shim receipt or an outcome).
DELIVERY_UNKNOWN = "unknown"    # Handed off, but its receipt is unproven.


def refusal(reason, error=None, **fields) -> dict:
    """The one host pre-submission refusal: nothing was sent, nothing ran.

    The host counterpart of the shim's ``_vnf_refusal``: every refusal names
    its reason at the call site and states the evidence (execution_applied
    False, delivery not_sent) that makes each frontend read it as a refusal,
    a plain line rather than a failure. ``fields`` add context; they cannot
    override that evidence. A refusal whose wording a later layer supplies
    may omit ``error``.
    """
    result = dict(fields, ok=False, success=False, reason=reason,
                  execution_applied=False, delivery=DELIVERY_NOT_SENT)
    if error is not None:
        result["error"] = error
    return result



# The tools that take back each id a refusal names in ``resume_with``
# ({parameter: id}): the MCP schemas, plus the CLI's cmd ("command"). A
# test holds this table to mcp._TOOLS. ``resume_with`` may also say
# ``same_call: True``: the id is the refused call's own, so the resume
# repeats that call's arguments; any other id resumes alone.
RESUME_PARAMETERS = {
    "command_nonce": frozenset({"back", "advance", "rewind", "replay", "save", "load",
                                "set_profile", "auto_skip", "command"}),
    "request_id": frozenset({"input_text"}),
}


def resume_ids(name, result) -> dict:
    """The ids a refusal names to resume with that tool ``name`` can take back."""
    ids = result.get("resume_with") if isinstance(result, dict) else None
    if not isinstance(ids, dict):
        return {}
    return {key: value for key, value in ids.items()
            if name in RESUME_PARAMETERS.get(key, ()) and isinstance(value, str) and value}


def applied_superseded_load(nonce, records=()):
    """The bridge's retired record of this load's own restoration, when it applied.

    A restoration record says applied only after the shim's success receipt
    for that load (the engine restored the save). A record superseded after
    that applied, whatever the game did next; the record (or None) is what
    the load reply reports from.
    """
    return next((record for record in reversed([record for record in records if isinstance(record, dict)])
                 if record.get("command_nonce") == nonce and record.get("applied") is True
                 and record.get("restore_id") and type(record.get("boundary_seq")) is int), None)


def load_superseded_result(nonce, records=(), error=None) -> dict:
    """A superseded load's receipt, from the bridge's invalidation records.

    Records that all state dispatch_started=False describe a queued load
    discarded before the shim received it: nothing ran, so a new load is
    safe. Any other supersession (a restoration began, or the load may have
    been handed to the game) leaves its effects unknown.
    """
    records = [record for record in records
               if isinstance(record, dict) and record.get("command_nonce") == nonce]
    if records and all(record.get("dispatch_started") is False for record in records):
        return refusal("load_superseded_before_dispatch",
                       "Load not applied: the timeline changed before the game received it. "
                       "Load again when ready.",
                       command_nonce=nonce, confirmed=True, mutation_may_have_applied=False,
                       outcome_unconfirmed=False, retry_safe=True)
    return dict(ok=False, success=False, command_nonce=nonce, confirmed=False,
        reason="load_superseded", outcome_unconfirmed=True,
        mutation_may_have_applied=True, retry_safe=False,
        error=error or "The load's restoration was superseded; it may have applied. Inspect state.")


def bridge_outage_refusal(error="Nothing was done: the bridge did not answer.", **fields) -> dict:
    """The one refusal for a bridge that did not answer: nothing was sent.

    Client and handlers share it for every tool (state, act, commands,
    input, wait). ``handlers.handle_tool`` replaces this placeholder wording
    with ``presentation_lane.bridge_outage_message``, which names only the
    recovery tools the session has.
    """
    return refusal("bridge_unavailable", error, _tool_error=True, **fields)


def _session_ended_text(process):
    fact = {"gone": "The game process exited.", "exiting": "The game is exiting."}.get(
        process, "The reservation ended. Game exit is unconfirmed.")
    return fact + " This session is over. Launch the game again to continue."


def reservation_ended_refusal(process=None, **fields) -> dict:
    """The one refusal for any game tool after its reservation ended (R1-6).

    Nothing was sent: an ended reservation has no live controls. ``process``
    is what is known about the game process, as wait reports it.
    """
    return refusal("reservation_ended", _session_ended_text(process),
                   stream_closed=True, process=process or "unconfirmed", **fields)


def transport_timeout_before_submission() -> dict:
    """The one refusal for a call whose budget expired before anything was sent.

    Client and handlers share it, so every frontend reads it as a refusal
    (nothing ran) with its own sentence, never as a bare reason.
    """
    return refusal("transport_timeout_before_submission",
                   "Did not mutate the game - the response time budget expired.")

@dataclass(frozen=True)
class OutcomeEvidence:
    """An act's execution evidence, normalised once from a result or receipt.

    The transaction view outranks its envelope for delivery, state and reason.
    ``applied`` is True when either says something ran (execution_applied,
    click_executed or target_hovered), False only when every stated
    execution_applied is False, None when neither says. ``unconfirmed`` is
    True when either states outcome_unconfirmed, False when one states it
    False and none True.
    """
    delivery: str | None
    state: str | None
    reason: str | None
    applied: bool | None
    may_have_applied: bool
    unconfirmed: bool | None
    retry_safe: bool | None

    @property
    def positive(self) -> bool:
        """Something may have run."""
        return self.applied is True or self.may_have_applied or self.unconfirmed is True


def outcome_evidence(result: dict) -> OutcomeEvidence:
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else {}
    views = (transaction, result)

    def first(key):
        for view in views:
            if view.get(key) is not None:
                return view[key]
        return None

    stated = [view.get("execution_applied") for view in views if view.get("execution_applied") is not None]
    ran = any(value is True for value in stated) or any(
        view.get(key) is True for view in views for key in ("click_executed", "target_hovered"))
    applied = True if ran else (False if stated and all(value is False for value in stated) else None)
    flags = [view.get("outcome_unconfirmed") for view in views if view.get("outcome_unconfirmed") is not None]
    unconfirmed = True if any(flags) else (False if flags else None)
    return OutcomeEvidence(
        delivery=first("delivery"), state=first("transaction_state"), reason=first("reason"),
        applied=applied, may_have_applied=any(bool(view.get("mutation_may_have_applied")) for view in views),
        unconfirmed=unconfirmed, retry_safe=first("retry_safe"))


def action_delivery(result: dict) -> str | None:
    """The act's ``delivery``; a transaction view outranks its envelope."""
    return outcome_evidence(result).delivery


def evidence_not_executed(evidence: OutcomeEvidence) -> bool:
    """Is it proven that nothing of this act ran?

    Any positive evidence (something ran, may have applied, or an
    unconfirmed outcome) answers no. Otherwise: never sent; refused by the
    bridge; a receipt without delivery whose reason is a bridge non-dispatch
    (the shim's stale_surface states delivery "sent", and its own refusal
    says execution_applied=False); or an explicit execution_applied=False,
    which is how the shim states a pre-execution refusal and how other tools
    state non-execution. A failed receipt without delivery or
    execution_applied still counts when its timeline was superseded with the
    outcome stated confirmed.
    """
    from .shim_schema import reason_category
    if evidence.positive:
        return False
    if (evidence.delivery == DELIVERY_NOT_SENT or evidence.state == "rejected"
            or (evidence.delivery is None and reason_category(evidence.reason) == "not_dispatched")):
        return True
    if evidence.applied is False:
        return evidence.state == "failed" or evidence.delivery is None
    if evidence.delivery is not None or evidence.state != "failed":
        return False
    return evidence.reason == "timeline_superseded" and evidence.unconfirmed is False


def action_not_executed(result: dict) -> bool:
    return evidence_not_executed(outcome_evidence(result))


def _classify_action(result: dict) -> OutcomeKind:
    if result.get("action_submitted") is False:
        # Refused before submission. A transaction it carries is an earlier
        # act's, kept for recovery; it is not this act's evidence.
        return "refused"
    evidence = outcome_evidence(result)
    state = evidence.state
    if state in {"rejected", "read_unavailable"}:
        return "refused"
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else {}
    if (result.get("observation_unconfirmed") or transaction.get("observation_unconfirmed")
            or result.get("outcome_unknown") or result.get("outcome_unconfirmed")
            or result.get("auto_confirm_unconfirmed")
            or ((result.get("presentation_lane_superseded") or result.get('interrupted') or result.get('_interrupted'))
                and result.get("outcome_confirmed") is False)
            or result.get("reason") in {"input_outcome_unknown", "input_outcome_unverified"}
            or result.get("stopped_by") == "outcome_unconfirmed"):
        return "unconfirmed"
    if state == "failed":
        # Proven non-execution is a refusal: never dispatched, or the shim's
        # own pre-execution refusal (execution_applied=False). A failure
        # whose effects may have applied (a hover ran, the click did not) is
        # unconfirmed; other failures stay failures.
        if evidence_not_executed(evidence):
            return "refused"
        return "unconfirmed" if evidence.may_have_applied or evidence.unconfirmed else "failed"
    if (result.get("acceptance_unknown")
            or result.get("mutation_may_have_applied")
            or result.get("_bridge_unreachable")
            or state == "acceptance_unknown"):
        return "unconfirmed"
    if (result.get("execution_applied") is True
            and (result.get("error") or result.get("success", result.get("ok")) is False)):
        return "unconfirmed"
    if result.get("error"):
        # Pre-submission refusals state delivery="not_sent" (the act
        # pipeline's "Did not act" results); nothing reached the game.
        return "refused" if evidence_not_executed(evidence) else "failed"
    # input_pending also retains a prompt after a refused attempt. Only a
    # confirmed admission makes that flag a successful pending submission.
    pending_input = (result.get("input_pending") and result.get("accepted") is True
                     and result.get("ok") is True)
    # A drag completes only when its render is observed (settled); its
    # release receipt alone (applied) still awaits that check.
    # A wait's result names the operation in its transaction view.
    applied_drag = state == "applied" and (transaction.get("operation") or result.get("operation")) == "drag"
    if state == "accepted" or result.get("execution_pending") or pending_input or applied_drag:
        return "pending"
    if result.get("outcome_confirmed") is False:
        return "unconfirmed"
    if result.get("error") or result.get("success", result.get("ok")) is False:
        return "refused" if evidence_not_executed(evidence) else "failed"
    if not (set(result) - {"action_outcome", "command", "type", "nonce", "command_nonce",
                          "action_nonce", "warning", "retry_guidance", "surface_current"}):
        return "unconfirmed"  # Metadata alone proves no execution or observation.
    return "applied"


def action_exit_code(result):
    return action_verdict(result).exit_code


def action_verdict(result: dict) -> ActionVerdict:
    return ActionVerdict(_classify_action(result), action_recovery(result))


def action_outcome(result: dict) -> OutcomeKind:
    return action_verdict(result).kind


def mcp_tool_failed(name: str, result: dict) -> bool:
    """MCP errors describe the tool, independently of the game's verdict."""
    if not isinstance(result, dict):
        return False
    if result.get('reason') in ('cancelled_call_settling', 'cancelled_state_refresh_required'):
        # Both tell the agent to read state() first; for any tool that is an
        # instruction, not a failure of the tool.
        return False
    evidence = [result]
    evidence.extend(result[key] for key in ('transaction', 'retry_refusal')
                    if isinstance(result.get(key), dict))
    acknowledged = action_verdict(result).accepted and any(
        item.get('transaction_state') in {'accepted', 'applied', 'settled'}
        or item.get('accepted') is True or item.get('execution_applied') is True
        or (item.get('confirmed') is True and item.get('success') is True)
        for item in evidence)
    # A later screen read cannot revoke a known action. Its diagnostic stays
    # in the response; direct tool failures and unresolved actions still count.
    if not acknowledged and isinstance(result.get('wait'), dict):
        evidence.append(result['wait'])
    for item in evidence:
        reason = item.get('reason') or item.get('error_reason') or item.get('error')
        reason = reason if isinstance(reason, str) else None
        if (item.get('_tool_error') or item.get('_bridge_unreachable')
                or item.get('_state_unavailable')
                or item.get('transaction_state') == 'read_unavailable'
                or reason in {'bridge_unavailable', 'bridge_unreachable', 'state_read_failed', 'state_unavailable',
                              'act_state_unavailable', 'action_observation_failed', 'command_identity_unavailable',
                              'command_replay_protocol_mismatch',
                              'save_protocol_unverified', 'transport_timeout_before_submission',
                              'transport_timeout_after_submission',
                              'storage_error', 'persistence_error', 'internal_error',
                              'access_denied', 'no_game_bound', 'tool_not_enabled'}
                or (isinstance(reason, str) and reason.startswith(('reservation_', 'credential_')))):
            return True
        status = item.get('http_status')
        if type(status) is int and (status in {0, 401, 403, 404, 410} or status >= 500):
            return True
    if action_verdict(result).kind not in {'refused', 'failed'}:
        return False
    # A native receipt or action transaction is a game result, including a
    # refusal. Failed observation/admission above remains a tool failure.
    if (result.get('type') == 'command_result'
            or any(item.get('transaction_state') in {'failed', 'rejected'} for item in evidence)):
        return False
    # Invalid arguments are tool failures; disabled/stale controls and other
    # game-side preflight refusals are ordinary results from gameplay tools.
    reason = result.get('reason')
    if isinstance(reason, str) and reason.startswith('invalid_'):
        return True
    return name not in {'act', 'adjust', 'drag', 'input_text', 'back', 'back_all',
                        'advance', 'rewind', 'replay', 'save', 'load', 'command', 'auto_skip'}


def finalize_action_result(result):
    """Attach the shared verdict after a public response is fully composed."""
    if isinstance(result, dict):
        result = dict(result)
        result['action_outcome'] = action_outcome(result)
    return result
