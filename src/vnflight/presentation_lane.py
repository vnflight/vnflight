"""Presentation-lane ownership for public tool calls.

Every public call that can consume or expose story state runs inside one lane
per handler context, so overlapping requests cannot rebind, consume, or mutate
a single game's timeline out of order. This module owns that scope end to end:
who may hold the lane, how a lifecycle call preempts a wedged owner, the epoch
fence that stops an abandoned handler from publishing, and the single boundary
at which deferred overlay rows are released.

``handlers.handle_tool`` is the thin dispatcher over ``run_public_tool``;
nothing here imports handlers, and the handler to run is passed in.
"""

from __future__ import annotations

from contextvars import ContextVar
import time
import threading
from functools import wraps
from typing import Any, Callable

from .action_outcome import DELIVERY_NOT_SENT, action_verdict
from .call_scope import _OBSERVATION_GUARD
from .overlay_presentation import (
    _ACTIVE_PRESENTATION_INVOCATION,
    _merge_passive_overlay_text,
    _reset_timeline_context,
)


# Steps that need the released public result: optional image delivery must
# see the rows this lane's flush releases, and checkpoint with the reader.
_AFTER_FLUSH: ContextVar[list | None] = ContextVar("vnflight_after_flush", default=None)


def after_public_flush(step):
    """Run ``step(result)`` after the lane's row release; False outside a lane."""
    steps = _AFTER_FLUSH.get()
    if steps is None:
        return False
    steps.append(step)
    return True


class _PresentationSuperseded(BaseException):
    """Unwind an abandoned observation past all ordinary retry handlers."""

    def __init__(self, result=None):
        self.result = result


def presentation_wait(function):
    """Mark only the observation phase of this lane owner as interruptible."""
    @wraps(function)
    def guarded(ctx, *args, **kwargs):
        if _ACTIVE_PRESENTATION_INVOCATION.get() != id(ctx):
            return function(ctx, *args, **kwargs)
        with ctx._presentation_owner_lock:
            previous = ctx._presentation_wait_owner
            epoch = previous[1] if previous is not None else ctx._presentation_lane_epoch
            if epoch != ctx._presentation_lane_epoch:
                raise _PresentationSuperseded()
            owner = (threading.get_ident(), epoch, object())
            ctx._presentation_wait_owner = owner
        # Client reads check this between and after their requests: one read
        # can outlast the preempt budget, and a reply that lands after the
        # takeover must not move the replacement binding's cursor or prefetch.
        guard = _OBSERVATION_GUARD.set((ctx._presentation_lane_preempt.is_set,
                                        lambda: epoch != ctx._presentation_lane_epoch))
        result = None
        try:
            result = function(ctx, *args, **kwargs)
            return result
        except _PresentationSuperseded as stopped:
            result = stopped.result
            raise
        finally:
            _OBSERVATION_GUARD.reset(guard)
            # Retiring observation ownership and the takeover's epoch bump are
            # one atomic decision. Once superseded, no caller may resume a
            # resync/retry or mutate the replacement binding, even if the read
            # raised an exception that a recovery handler would normally catch.
            with ctx._presentation_owner_lock:
                if ctx._presentation_wait_owner is owner:
                    ctx._presentation_wait_owner = previous
                superseded = epoch != ctx._presentation_lane_epoch
            if superseded:
                raise _PresentationSuperseded(result)
    return guarded


def _run_lifecycle_exclusive(ctx, name, callback):
    """Own every binding transition, including recovery outside a stuck lane."""
    if not ctx._lifecycle_call_lock.acquire(blocking=False):
        return _presentation_call_busy_result(ctx, lifecycle=True)
    ctx._lifecycle_call_name = name
    try:
        return callback()
    finally:
        ctx._lifecycle_call_name = None
        ctx._lifecycle_call_lock.release()


def _preemptible_on_events(
    ctx: Any,
    on_events: Callable[[list[dict]], Any] | None,
) -> Callable[[list[dict]], Any]:
    """Wrap a wait callback so a lifecycle preemption can end the wait.

    ``BridgeClient.wait`` already supports a caller-driven early exit: any
    truthy ``on_events`` return (including on the idle tick, which runs once
    per main-loop iteration) makes it return ``interrupted=True`` with the
    events observed so far. Reusing that contract is what lets ``stop``
    reclaim the presentation lane from a long ``wait`` without inventing a
    second, less-tested abort path inside the client.

    The preempt flag is checked before delegating: the client swallows
    exceptions raised by ``on_events``, so a broken caller callback must not
    be able to mask the interrupt.
    """
    def _hook(batch: list[dict]) -> Any:
        if ctx._presentation_lane_preempt.is_set():
            return True
        if on_events is None:
            return None
        return on_events(batch)

    return _hook


# These tools touch the live client. They share one lane per HandlerContext so
# overlapping requests cannot rebind, consume, or mutate a single game's
# timeline out of order. Serialization alone does not grant overlay ownership.
_PRESENTATION_RESULT_TOOLS = {
    "saves",
    "wait",
    "act",
    "adjust",
    "drag",
    "input_text",
    "screenshot",
    "state",
    "sections",
    "info",
    "transcript",
    "back",
    "back_all",
    "advance",
    "rewind",
    "replay",
    "load",
    "save",
    "auto_skip",
    "command",
    "inspect",
    "launch",
    "stop",
    "set_profile",
    "progress",
}


# Lifecycle tools present no story of their own, and they are the only escape
# from a wedged lane: refusing them is what forced "restart the owning MCP
# process" on an agent whose `wait timeout=300` was stuck on a dead game.
# They preempt instead of refusing — see _acquire_presentation_lane_or_preempt.
_PRESENTATION_LIFECYCLE_TOOLS = {
    "launch",
    "stop",
}


# Fallback bound for how long a lifecycle tool waits for the interrupted owner
# to hand the lane back. Per-context override: _presentation_preempt_wait_seconds.
_PRESENTATION_LANE_PREEMPT_WAIT_S = 8.0


# Response budget kept back for the lifecycle call itself. handle_stop spends
# up to 15s in its CLI child; leave that plus margin rather than burning the
# caller's whole transport budget waiting for a lane that may never come back.
_PRESENTATION_LANE_PREEMPT_RESERVE_S = 20.0


# A current state snapshot can also deliver rows the reader has reached.
# Transcript and lifecycle responses cannot place a bridge-sequenced row.
_OVERLAY_PRESENTATION_RESULT_TOOLS = {
    "wait",
    "act",
    "adjust",
    "drag",
    "input_text",
    "state",
}


def _flush_public_presentation_rows(
    ctx: Any,
    result: dict,
    params: dict,
) -> None:
    """Claim safe ledger rows at the serialized public result boundary."""
    data = result.get("_data") or {}
    if (result.get("delivery") == DELIVERY_NOT_SENT or result.get("_act_not_submitted")
            or any(row.get("_state_unavailable") or row.get("unread_story")
                   for row in (result, data))):
        # A refusal or a withheld screen cannot deliver deferred story.
        return
    # The presentation-call lock excludes every production caller of the
    # overlay merge here. This RLock acquisition is consequently uncontended;
    # unlike the earlier handler merge, the operation performs no bridge I/O.
    _merge_passive_overlay_text(
        ctx,
        result,
        screen=None,
        fmt=params.get("format", ctx.output_format),
        deadline=params.get("_result_deadline"),
        sample_live=False,
        release_owner_fences=True,
    )


def recovery_guidance(ctx):
    tools = getattr(ctx, "available_tools", None)
    if tools is None or "stop" in tools:
        return "Call stop to preempt the operation, then relaunch if needed."
    if "launch" in tools:
        return "Use launch to replace the owned game if needed."
    return "Ask the operator to stop/relaunch the owned game or restart this MCP server; this tool set has no lifecycle controls."


def bridge_outage_message(ctx, bridge_url=None, *, refused=True, lead=None):
    """The one refusal wording for a bridge that did not answer (R1-1).

    Keep-the-session first: following a relaunch hint on a live private
    bridge stops its game. The lifecycle sentence names only what this
    session can call, as ``recovery_guidance`` does.
    """
    from .format import _TEXT_INTERFACE, tool_ref
    # An unconfirmed action keeps its outcome; only a refusal did nothing.
    message = ("{}{} did not answer. Keep this session and any pending action or "
               "command nonce, and retry when the bridge answers.").format(
                   lead or ("Nothing was done: the bridge" if refused
                            else "The outcome is unconfirmed because the bridge"),
                   " at " + bridge_url if bridge_url else "")
    tools = getattr(ctx, "available_tools", None)
    if _TEXT_INTERFACE[0] == "cli":
        return message + (" If its game has exited, run the CLI `stop <game>` command, then "
                          "`launch <game>`.")
    if tools is None or {"stop", "bridge_connect"} <= tools:
        return message + " If a private bridge has exited, clean up its owned game with {}, then start a new one with {}.".format(
            tool_ref("stop"), tool_ref("bridge_connect", start=True))
    return message + " If it does not come back, ask the operator to restart the game or this MCP server."


def _presentation_call_busy_result(ctx: Any | None = None, *, lifecycle=False) -> dict:
    active_tool = None
    active_for = 0.0
    watchdog_seconds = 305.0
    if ctx is not None:
        active_tool = ((ctx._lifecycle_call_name if lifecycle else None)
                       or ctx._presentation_call_name)
        started_at = float(ctx._presentation_call_started_at or 0.0)
        if started_at > 0:
            active_for = max(0.0, time.monotonic() - started_at)
        watchdog_seconds = float(
            ctx._presentation_call_watchdog_seconds or watchdog_seconds)
    watchdog_at = float(
        getattr(ctx, "_presentation_call_watchdog_at", 0.0) or 0.0
    ) if ctx is not None else 0.0
    watchdog_exceeded = (
        time.monotonic() >= watchdog_at
        if watchdog_at > 0 else active_for >= watchdog_seconds
    )
    owner = active_tool or "unknown presentation tool"
    error = (
        "Did not consume or mutate game state - an earlier presentation "
        "call ({}) has been active for {:.1f}s. Retry after it returns."
    ).format(owner, active_for)
    if watchdog_exceeded:
        error += (
            " The presentation-lane watchdog threshold was exceeded; "
            + recovery_guidance(ctx)
        )
    return {
        "ok": False,
        "success": False,
        "reason": "presentation_call_in_flight",
        "_tool_error": True,
        "error": error,
        "active_tool": active_tool,
        "active_for_seconds": round(active_for, 3),
        "watchdog_exceeded": watchdog_exceeded,
    }


def _presentation_watchdog_at(
    ctx: Any,
    name: str,
    params: dict,
    started_at: float,
) -> float:
    """Return the monotonic point after which a call is unexpectedly live."""
    grace = 5.0
    result_deadline = params.get("_result_deadline")
    if isinstance(result_deadline, (int, float)):
        remaining = max(0.0, float(result_deadline) - time.monotonic())
        return started_at + remaining + grace
    if name == "wait":
        try:
            timeout = params.get("timeout")
            wait_budget = max(0.0, float(60 if timeout is None else timeout))
        except (TypeError, ValueError):
            wait_budget = 60.0
        # Direct callers do not carry the MCP result deadline. Include the
        # wait's bounded post-observation composition plus scheduling margin.
        return started_at + wait_budget + grace
    return started_at + float(
        ctx._presentation_call_watchdog_seconds or 305.0)


def _presentation_preempt_budget(
    ctx: Any, params: dict,
) -> float:
    """Return how long a lifecycle call may wait for the wedged lane owner."""
    cap = float(
        getattr(ctx, "_presentation_preempt_wait_seconds", 0.0)
        or _PRESENTATION_LANE_PREEMPT_WAIT_S
    )
    # The MCP servers stamp the transport/response budget for this call onto
    # params. Holding the response back past it would turn a recoverable stop
    # into a transport timeout, so the caller's own deadline bounds the wait.
    deadline = params.get("_response_deadline")
    if not isinstance(deadline, (int, float)):
        deadline = params.get("_transport_deadline")
    if isinstance(deadline, (int, float)):
        cap = min(
            cap,
            float(deadline) - time.monotonic()
            - _PRESENTATION_LANE_PREEMPT_RESERVE_S,
        )
    return max(0.0, cap)


def _acquire_presentation_lane_or_preempt(
    ctx: Any, params: dict,
) -> bool | None:
    """Take the presentation lane for a lifecycle call, or preempt it.

    True owns the lane; False preempts a stuck observation; None refuses a
    non-observation owner. The caller holds lifecycle exclusion throughout.

    Why lifecycle calls do not simply refuse, and why they do not simply
    bypass either:

    * Refusing is what the watchdog message admitted was a dead end. A wait
      does not observe the game going away on its own: ``BridgeClient.wait``
      loops until its own deadline, and a stopped game merely makes its polls
      return nothing, so `wait timeout=300` can hold the lane for five minutes
      after the game it was watching is unreachable.
    * Bypassing outright would let ``stop`` free the slot underneath a live
      observation, and the abandoned wait would then compose and *release*
      overlay rows belonging to a game that no longer exists - into the ctx
      that the next launch inherits.

    So: ask first, take second. The preempt flag makes the live wait return
    ``interrupted=True`` at its next poll, which is a clean, already-supported
    exit; only if the owner is genuinely wedged past that bounded window do we
    proceed anyway, and then the epoch bump fences the abandoned handler out
    of publication (see handle_tool).
    """
    if ctx._presentation_call_lock.acquire(blocking=False):
        ctx._presentation_lane_preempt.clear()
        return True
    def still_waiting():
        return (owner is not None and ctx._presentation_wait_owner is owner
                and owner[0] == ctx._presentation_call_thread
                and owner[1] <= ctx._presentation_lane_epoch)
    with ctx._presentation_owner_lock:
        owner = ctx._presentation_wait_owner
        if not still_waiting():
            return None
        ctx._presentation_lane_preempt.set()
    budget = _presentation_preempt_budget(ctx, params)
    if budget > 0 and ctx._presentation_call_lock.acquire(timeout=budget):
        ctx._presentation_lane_preempt.clear()
        return True
    if ctx._presentation_call_lock.acquire(blocking=False):
        ctx._presentation_lane_preempt.clear()
        return True
    with ctx._presentation_owner_lock:
        if not still_waiting():
            ctx._presentation_lane_preempt.clear()
            return None  # The wait ended; never supersede its next mutation.
        ctx._presentation_lane_epoch += 1
    # Still wedged. Take over: everything composed across this bump belongs to
    # an abandoned timeline. Leave the preempt flag set so the stuck owner
    # keeps being asked to unwind; the next lane acquisition clears it.
    return False


def _discard_abandoned_timeline(ctx: Any) -> None:
    """Drop ledger state written for a timeline a preemption abandoned."""
    from .presented_table import clear_table
    clear_table(ctx.client)
    _reset_timeline_context(ctx, clear_client_prefetch=True)
    ctx.overlay.timeline_source_sequences = {}


def _run_preempted_lifecycle_call(
    ctx: Any,
    handler: Callable[[Any, dict], dict],
    params: dict,
) -> dict:
    """Run a lifecycle handler that had to proceed without the lane.

    ``ctx.hooks.ensure_attached`` is deliberately skipped here: lazy
    attachment mutates the client binding, and by construction some other
    call already owns the lane, so it has already attached. Running it from a
    second thread would be the one client mutation this path can avoid.
    """
    # The old wait is fenced at its observation boundary. Retire its view
    # before the lifecycle handler can publish a replacement, never after it.
    _discard_abandoned_timeline(ctx)
    result = handler(ctx, params)
    if isinstance(result, dict):
        return {**result, "presentation_lane_preempted": True}
    return result


def _binding_snapshot(ctx):
    return (getattr(ctx.client, "bridge_url", None),
            getattr(ctx.client, "slot_prefix", None), ctx.overlay)


def _finish_binding_transition(ctx, before, *, forced=False):
    """Clear only the outgoing reader, never a restored incoming timeline."""
    url, slot, outgoing = before
    # ReaderContinuation installs a new overlay together with its cursor,
    # held rows and scoped delivery evidence. They form one checkpoint.
    if ctx.overlay is not outgoing:
        return
    if forced or (url, slot) != _binding_snapshot(ctx)[:2]:
        _reset_timeline_context(ctx, clear_client_prefetch=True)
        ctx.overlay.timeline_source_sequences = {}


def run_presentation_transition(
    ctx: Any,
    callback: Callable[[], dict],
    *,
    reset_context: bool = False,
    transition_name: str = "binding_transition",
    preemptible: bool = False,
    params: dict | None = None,
) -> dict:
    return _run_lifecycle_exclusive(ctx, transition_name, lambda:
        _run_presentation_transition_in_lane(ctx, callback, reset_context=reset_context,
            transition_name=transition_name, preemptible=preemptible, params=params))


def _run_presentation_transition_in_lane(
    ctx, callback, *, reset_context, transition_name, preemptible, params,
):
    """Run a client-binding transition without racing a live tool call.

    *preemptible* opts a caller-initiated transition (bridge_connect) into the
    same lifecycle escape as stop/launch: rebinding the client is how an agent
    recovers from a bridge that stopped answering, so it must not be gated
    behind the very wait that the dead bridge wedged.
    """
    preempted = False
    if preemptible:
        acquired = _acquire_presentation_lane_or_preempt(ctx, params or {})
        if acquired is None:
            return _presentation_call_busy_result(ctx)
        if acquired is False:
            preempted = True
    elif not ctx._presentation_call_lock.acquire(blocking=False):
        return _presentation_call_busy_result(ctx)
    else:
        ctx._presentation_lane_preempt.clear()
    if preempted:
        _discard_abandoned_timeline(ctx)
        result = callback()
        if isinstance(result, dict):
            return {**result, "presentation_lane_preempted": True}
        return result
    ctx._presentation_call_name = transition_name
    ctx._presentation_call_thread = threading.get_ident()
    ctx._presentation_call_started_at = time.monotonic()
    ctx._presentation_call_watchdog_at = (
        ctx._presentation_call_started_at
        + float(ctx._presentation_call_watchdog_seconds or 305.0)
    )
    try:
        binding_before = _binding_snapshot(ctx)
        result = None
        try:
            result = callback()
            return result
        finally:
            _finish_binding_transition(ctx, binding_before, forced=bool(
                reset_context and isinstance(result, dict) and result.get("ok") is True
                and not result.get("_binding_preserved")))
    finally:
        ctx._presentation_call_name = None
        ctx._presentation_call_thread = None
        ctx._presentation_call_started_at = 0.0
        ctx._presentation_call_watchdog_at = 0.0
        ctx._presentation_call_lock.release()


def run_public_tool(
    ctx: Any,
    name: str,
    params: dict,
    handler: Callable[[Any, dict], dict],
) -> dict:
    """Run one public tool call inside the serialized presentation lane.

    ``handlers.handle_tool`` resolves the handler and delegates here; the
    ownership rules — serialization, lifecycle preemption, the epoch fence and
    the single row-release boundary — all live in this module.
    """
    if _ACTIVE_PRESENTATION_INVOCATION.get() == id(ctx):
        # Re-entrant dispatch on the context that already owns the lane. The
        # presentation-call lock is not reentrant, so run inside the caller's
        # scope rather than deadlocking against it.
        return handler(ctx, params)
    if name not in _PRESENTATION_RESULT_TOOLS:
        return handler(ctx, params)

    if name in _PRESENTATION_LIFECYCLE_TOOLS:
        return _run_lifecycle_exclusive(ctx, name, lambda:
            _run_public_tool_in_lane(ctx, name, params, handler))
    if ctx._lifecycle_call_lock.locked():
        return _presentation_call_busy_result(ctx, lifecycle=True)
    return _run_public_tool_in_lane(ctx, name, params, handler)


def _run_public_tool_in_lane(ctx, name, params, handler):

    if name in _PRESENTATION_LIFECYCLE_TOOLS:
        # stop/launch present no story and are the only way out of a wedged
        # lane, so they interrupt the owner and, if that fails, take over.
        acquired = _acquire_presentation_lane_or_preempt(ctx, params)
        if acquired is None:
            return _presentation_call_busy_result(ctx)
        if acquired is False:
            return _run_preempted_lifecycle_call(ctx, handler, params)
    # Never queue overlapping calls: threading.Lock waiter selection is not
    # FIFO, and a retry could otherwise overtake the request it replaces.
    # Refusal occurs before the handler consumes or mutates any game state.
    elif not ctx._presentation_call_lock.acquire(blocking=False):
        return _presentation_call_busy_result(ctx)

    try:
        # A recovery may have taken ownership after the public precheck and
        # before an abandoned wait released this lock. Recheck under the lane
        # before attachment or any handler can touch the replacement binding.
        if name not in _PRESENTATION_LIFECYCLE_TOOLS and ctx._lifecycle_call_lock.locked():
            return _presentation_call_busy_result(ctx, lifecycle=True)
        ctx._presentation_lane_preempt.clear()
        lane_epoch = ctx._presentation_lane_epoch
        ctx._presentation_call_name = name
        ctx._presentation_call_thread = threading.get_ident()
        ctx._presentation_call_started_at = time.monotonic()
        ctx._presentation_call_watchdog_at = _presentation_watchdog_at(
            ctx, name, params, ctx._presentation_call_started_at)
        token = _ACTIVE_PRESENTATION_INVOCATION.set(id(ctx))
        try:
            binding_before = _binding_snapshot(ctx)
            if ctx.hooks.ensure_attached is not None:
                try:
                    ctx.hooks.ensure_attached()
                except Exception as exc:
                    # stop names its own target: a selection that cannot be
                    # played must never keep it from cleaning up. A bare stop
                    # still says why nothing is bound.
                    if name != "stop":
                        raise
                    params = dict(params, _attach_error=str(exc))
            _finish_binding_transition(ctx, binding_before)
            if (getattr(ctx, 'reader_attach_pending', None) is not None
                    and name not in _PRESENTATION_LIFECYCLE_TOOLS):
                from .reader_continuation import attach_reader
                if not attach_reader(ctx, mark_new=ctx.reader_attach_pending['mark_new']):
                    from .action_outcome import refusal
                    return refusal('bridge_unavailable',
                        'The reading position is not available yet. Try again when the game is ready.',
                        requested_tool_was_run=False)
            after_flush = []
            after_token = _AFTER_FLUSH.set(after_flush)
            try:
                result = handler(ctx, params)
            except _PresentationSuperseded as stopped:
                result = dict(stopped.result) if isinstance(stopped.result, dict) else {}
                transaction = result.get('transaction')
                transaction = transaction if isinstance(transaction, dict) else result
                known_outcome = (bool(transaction.get('action_nonce') or result.get('action_nonce'))
                    and transaction.get('transaction_state') in {'applied', 'settled', 'failed', 'rejected'}
                    and action_verdict(result).kind in {'applied', 'failed', 'refused'})
                # Losing observation ownership cannot revoke a terminal
                # per-nonce receipt that arrived before the takeover.
                if not known_outcome:
                    result['outcome_confirmed'] = False
                from .format import tool_ref
                result.update(_interrupted=True, interrupted=True, _ended_by="interrupted",
                    retry_safe=False, warning="Observation was interrupted by lifecycle recovery. "
                    "{} for the current game; do not automatically repeat the old action.".format(
                        tool_ref("state", verb="Read")))
            finally:
                _AFTER_FLUSH.reset(after_token)
            if ctx._presentation_lane_epoch != lane_epoch:
                # A lifecycle call gave up on this handler and stopped or
                # rebound the game underneath it. Whatever it composed
                # describes a timeline that is gone: never release its
                # deferred rows. Its ledgers were retired before the recovery
                # ran; resetting them here would erase the replacement view.
                # The observation guard prevents this old call from resuming
                # presentation writes after its wait returns.
                if isinstance(result, dict):
                    return {**result, "presentation_lane_superseded": True}
                return result
            if (
                isinstance(result, dict)
                and (name in _OVERLAY_PRESENTATION_RESULT_TOOLS
                     or (name in ("advance", "command", "rewind") and isinstance(result.get("wait"), dict)))
                and result.get("requested_tool_was_run") is not False
            ):
                # Nested waits may book rows, but the serialized composed
                # response is the only boundary allowed to release them.
                _flush_public_presentation_rows(ctx, result, params)
            for step in after_flush:
                result = step(result)
            # Image and reading cursors checkpoint together, after the release.
            # The reading checkpoint names the image checkpoint it belongs to:
            # after a crash between them, the repeated narration's images
            # are restored from the image checkpoint's previous state.
            visual = getattr(ctx, 'visual_delivery', None)
            if visual is not None:
                visual.save_pending(ctx.client)
            reader = getattr(ctx, 'reader_continuation', None)
            if reader is not None:
                reader.save(ctx)
            return result
        finally:
            _ACTIVE_PRESENTATION_INVOCATION.reset(token)
    finally:
        ctx._presentation_call_name = None
        ctx._presentation_call_thread = None
        ctx._presentation_call_started_at = 0.0
        ctx._presentation_call_watchdog_at = 0.0
        ctx._presentation_call_lock.release()
