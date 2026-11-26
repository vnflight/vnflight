"""The decision a reader was last shown, carried across process restarts.

Both continuations (the CLI's session file and the MCP reader checkpoint)
save and restore it through these functions. Acting relies on it: a numbered
act replies to the table that was presented, and an exact label act is fenced
against unread story that led to a newer decision. A restart that forgot it
would let an old answer bind to a newer decision the reader never saw.
"""
from __future__ import annotations


def shown_decision_snapshot(client) -> dict:
    """JSON-ready record of the last presented decision and its timeline."""
    epoch = getattr(client, "last_rendered_epoch", None)
    return {
        "presented_decision": getattr(client, "presented_decision", None),
        "last_shown_decision": getattr(client, "last_shown_decision", None),
        "rendered_epoch": list(epoch) if epoch else None,
    }


def check_shown_decision(saved) -> None:
    """Raise ValueError unless ``saved`` is a well-formed snapshot."""
    if not isinstance(saved, dict):
        raise ValueError("Invalid shown decision checkpoint")
    epoch = saved.get("rendered_epoch")
    if (not isinstance(saved.get("presented_decision"), (dict, type(None)))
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
    client.presented_decision = None
    client.last_shown_decision = None
