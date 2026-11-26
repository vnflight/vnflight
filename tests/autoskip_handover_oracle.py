"""Independent auto-skip handover timing oracle; not a shim implementation or acceptance result.

The eventual production adapter must supply observations from the actual menu
wrapper and live discovery. Unknown visibility is represented by None. The
oracle deliberately has no Ren'Py objects, request construction or transforms.
"""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ArmedMenu:
    owner: int
    depth: int
    deadline: float
    blocked_since: float | None = None
    terminal: str | None = None

    def observe(self, now, *, owner, depth, clear, enabled=True):
        """Return next state and zero or one owned effect.

        A different context cannot establish continuity of a same-context
        blockage. Returning from it starts a fresh observed interval. Request
        handover retires automatic resolution; recovery then belongs to the
        real request and cannot fire the former autoskip a second time.
        """
        if self.terminal is not None:
            return self, ()
        if not enabled or owner != self.owner:
            return replace(self, terminal="cancelled", blocked_since=None), ()
        if depth != self.depth:
            return replace(self, blocked_since=None), ()
        if clear is True:
            state = replace(self, blocked_since=None)
            if now >= self.deadline:
                return replace(state, terminal="resolved"), (("resolve", self.owner),)
            return state, ()
        since = now if self.blocked_since is None else self.blocked_since
        state = replace(self, blocked_since=since)
        if now >= self.deadline and now - since >= 1.0:
            return replace(state, terminal="requested"), (("request", self.owner),)
        return state, ()
