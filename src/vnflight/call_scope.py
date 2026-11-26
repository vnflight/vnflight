"""Cooperative observation cancellation; submitted effects are never rolled back."""
from contextvars import ContextVar
from threading import Event, Lock

from .action_outcome import refusal

_CALL_CANCELLATION = ContextVar("vnflight_call_cancellation", default=None)
# (asked, superseded) callables of the presentation-lane observation running in
# this context. A lifecycle call first asks the observation to unwind, then
# takes over its binding; both end observation like a cancelled call does.
_OBSERVATION_GUARD = ContextVar("vnflight_observation_guard", default=None)


def cancellation_requested():
    state = _CALL_CANCELLATION.get()
    if state is not None and state[1] and state[0].is_set():
        return True
    guard = _OBSERVATION_GUARD.get()
    return guard is not None and (guard[0]() or guard[1]())


def observation_superseded():
    """A lifecycle call took this observation's binding: apply no reply."""
    guard = _OBSERVATION_GUARD.get()
    return guard is not None and guard[1]()


async def run_cancellable(callback, on_cancelled_result, *, interrupt_observation=True,
                          on_cancelled=None):
    """Stop further observation and retain the worker's eventual result exactly once.

    The worker remains responsible for its lane and finalizers. Cancellation of
    the async request never releases a thread's lock or claims an effect failed.
    """
    import anyio
    cancelled = Event()
    lock = Lock()
    completed = {}

    def retain_if_cancelled():
        with lock:
            if not cancelled.is_set() or "result" not in completed or completed.get("retained"):
                return
            completed["retained"] = True
            result = completed["result"]
        on_cancelled_result(result)

    def work():
        with lock:
            if cancelled.is_set():
                return completed["result"]
            completed["started"] = True
        try:
            result = callback()
        except Exception as exc:
            result = dict(error=str(exc), _tool_error=True)
        with lock:
            completed["result"] = result
        retain_if_cancelled()
        return result

    token = _CALL_CANCELLATION.set((cancelled, interrupt_observation))
    try:
        return await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
    except anyio.get_cancelled_exc_class():
        with lock:
            cancelled.set()
            if on_cancelled is not None:
                on_cancelled()
            if not completed.get("started"):
                # AnyIO may discard a task waiting for thread capacity without
                # ever calling work(). Retire that admission here, atomically
                # with the worker's dispatch check.
                completed["result"] = refusal(
                    "call_cancelled_before_dispatch",
                    "The call was cancelled before dispatch.", not_applied=True)
        retain_if_cancelled()
        raise
    finally:
        _CALL_CANCELLATION.reset(token)
