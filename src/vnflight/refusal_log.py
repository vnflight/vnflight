"""Core evidence for refused, retried or uncertain actions, kept locally.

Core decides pre-submission refusals, which the shim never sees (a coin
pop-up's close, for example). At the refusal it captures what it knew: the table the agent was
shown, the current table, the target, the reason and both decisions'
identities. One background writer appends that to a bounded file in the
session's data folder; nothing on the action path waits for the write, and a
failed write is dropped.
"""
from __future__ import annotations

import collections
import hashlib
import json
import threading
import time
from pathlib import Path

from .lib import user_data_dir

_REFUSAL_LOG_LIMIT_BYTES = 1024 * 1024  # two files of 1 MiB, like the shim's logs
_REFUSAL_LOG_PENDING_LIMIT = 32
_REFUSAL_LOG_RECORD_BYTES = 64 * 1024  # one record always fits a file with room to spare
_REFUSAL_LOG_QUEUE_BYTES = 512 * 1024
_REFUSAL_LOG_IDENTITY = ("instance_id", "reset_generation", "epoch", "timeline_serial", "request_id",
             "interaction_owner", "surface")

_refusal_log_lock = threading.Lock()
_refusal_log_pending: collections.deque = collections.deque()
_refusal_log_state = {"writing": False, "overflow": 0, "seq": 0, "queued_bytes": 0}


def refusal_log_path(client) -> Path | None:
    """The session-scoped file, beside the drag history; None without a slot."""
    credential = getattr(client, "credential", None)
    binding = getattr(credential, "binding", None)
    if binding is None:
        return None
    root = getattr(getattr(client, "session_runtime", None), "data_dir", None) or user_data_dir()
    scope = json.dumps([binding.bridge_url, binding.bridge_launch_id,
                        binding.game_launch_id, binding.slot_id])
    return (Path(root) / "diagnostics"
            / ("core-refusals-" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16] + ".log"))


def _refusal_log_controls(table) -> list:
    return [{key: row.get(key) for key in ("number", "label", "source", "section", "id")}
            for row in table or () if isinstance(row, dict)]


def _refusal_log_identity(decision) -> dict | None:
    return {key: decision.get(key) for key in _REFUSAL_LOG_IDENTITY} if isinstance(decision, dict) else None


def refusal_log_trigger(result: dict) -> str | None:
    """'refused', 'uncertain' or 'retried' when the action deserves evidence."""
    from .action_outcome import action_outcome
    if not isinstance(result, dict):
        return None
    kind = action_outcome(result)
    if kind == "refused":
        return "refused"
    if kind == "unconfirmed":
        return "uncertain"
    attempts = result.get("attempts")
    if isinstance(attempts, list) and len(attempts) > 1:
        return "retried"
    return None


def record_refusal(client, tool: str, params: dict, shown: dict | None, result: dict,
                   current: dict | None = None) -> str | None:
    """Capture now, write later. Returns the diagnostic id, or None.

    *shown* is the table the agent chose from; *current* the surface the act
    was checked against (its pre-read), when the act got that far.
    """
    trigger = refusal_log_trigger(result)
    path = refusal_log_path(client)
    if trigger is None or path is None:
        return None
    try:
        current = current or {}
        with _refusal_log_lock:
            _refusal_log_state["seq"] += 1
            diag_id = "core-%d-%d" % (int(time.time()), _refusal_log_state["seq"])
        entry = {
            "diag_id": diag_id, "t": round(time.time(), 3), "trigger": trigger, "tool": tool,
            "target": params.get("target"), "action_nonce": result.get("action_nonce"),
            "reason": result.get("reason"), "error": result.get("error"),
            "stale_details": result.get("stale_details"),
            "attempts": result.get("attempts"),
            "shown_controls": _refusal_log_controls((shown or {}).get("controls")),
            "shown_decision": _refusal_log_identity((shown or {}).get("decision")),
            "current_controls": _refusal_log_controls(current.get("controls")),
            "current_decision": _refusal_log_identity(current.get("decision")),
        }
        line = _refusal_log_line(entry)
    except Exception:
        return None
    start = False
    with _refusal_log_lock:
        if (len(_refusal_log_pending) < _REFUSAL_LOG_PENDING_LIMIT
                and _refusal_log_state["queued_bytes"] + len(line) <= _REFUSAL_LOG_QUEUE_BYTES):
            _refusal_log_pending.append((path, line))
            _refusal_log_state["queued_bytes"] += len(line)
        else:
            _refusal_log_state["overflow"] += 1
        if not _refusal_log_state["writing"]:
            _refusal_log_state["writing"] = start = True
    if start:
        try:
            threading.Thread(target=_refusal_log_drain, name="vnflight-core-refusals", daemon=True).start()
        except Exception:
            with _refusal_log_lock:
                _refusal_log_state["writing"] = False
    return diag_id


def _refusal_log_line(entry: dict) -> str:
    """One JSON line of at most _REFUSAL_LOG_RECORD_BYTES.

    Game-authored tables and errors are unbounded: bulky fields go first,
    then long strings are cut, and the record says what it dropped.
    """
    line = json.dumps(entry, ensure_ascii=True, sort_keys=True, default=str)
    if len(line) <= _REFUSAL_LOG_RECORD_BYTES:
        return line
    original = len(line)
    slim = {key: value for key, value in entry.items()
            if key not in ("attempts", "stale_details", "shown_controls", "current_controls")}
    slim.update(truncated=True, original_bytes=original,
                dropped=["attempts", "stale_details", "shown_controls", "current_controls"])
    line = json.dumps(slim, ensure_ascii=True, sort_keys=True, default=str)
    if len(line) <= _REFUSAL_LOG_RECORD_BYTES:
        return line
    cut = {key: (value[:512] + "...") if isinstance(value, str) and len(value) > 512 else value
           for key, value in slim.items()}
    cut["shown_decision"] = cut["current_decision"] = None
    line = json.dumps(cut, ensure_ascii=True, sort_keys=True, default=str)
    if len(line) <= _REFUSAL_LOG_RECORD_BYTES:
        return line
    return json.dumps(dict(diag_id=entry.get("diag_id"), t=entry.get("t"),
                           trigger=entry.get("trigger"), truncated=True,
                           original_bytes=original), ensure_ascii=True, sort_keys=True)


def _refusal_log_append(path: Path, text: str) -> None:
    """Append within two bounded files; every record already fits one."""
    data = text.encode("utf-8", "replace")
    if len(data) > _REFUSAL_LOG_RECORD_BYTES + 128:
        # Never exceed the file cap, even for a caller that skipped the line cap.
        data = ('{"dropped_oversized_record_bytes": %d}\n' % len(data)).encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size + len(data) > _REFUSAL_LOG_LIMIT_BYTES:
        path.replace(path.with_name(path.name + ".1"))
    with open(path, "ab") as stream:
        stream.write(data)


def _refusal_log_drain() -> None:
    """The single writer: append everything pending, then exit under the lock."""
    while True:
        with _refusal_log_lock:
            if not _refusal_log_pending:
                _refusal_log_state["writing"] = False
                return
            path, line = _refusal_log_pending.popleft()
            _refusal_log_state["queued_bytes"] -= len(line)
            overflow, _refusal_log_state["overflow"] = _refusal_log_state["overflow"], 0
        try:
            note = ('{"dropped_entries": %d}\n' % overflow) if overflow else ""
            _refusal_log_append(path, note + line + "\n")
        except Exception:
            pass
