"""Read-only Ren'Py save scanner for likely vnflight shim references."""

from __future__ import annotations

import os
import zipfile
import queue
import threading
import time
from pathlib import Path
from typing import Any

# The store may reference an instance through an ordinary game variable name.
# Its pickle then contains only the class name, not a lowercase vnf_ attribute.
# Keep this list explicit: a generic VNF prefix would flag unrelated game names.
SAVE_SCAN_SHIM_CLASSES = (
    "_VNFPublicCallable",
    "_VNFBridgeHTTP",
    "VNFPlayerConfig",
    "VNFBridgeClient",
    "_VNFRequestState",
    "_VNFAutoSkipState",
    "_VNFPreResolveState",
    "_VNFScrollState",
    "_VNFExceptionState",
    "_VNFMouseTracker",
    "_VNFDeferredCommand",
    "_VNFRequestScope",
    "_VNFExternalLinkReturned",
    "_VNFGuidance",
    "_VNFControlOwner",
)
SAVE_SCAN_PATTERNS = (
    "vnflight",
    "VNFLIGHT",
    "vnf_",
    "llm_",
    "llm_player",
) + SAVE_SCAN_SHIM_CLASSES
SAVE_SCAN_ENTRY_LIMIT = 16 * 1024 * 1024
SAVE_SCAN_RAW_LIMIT = SAVE_SCAN_ENTRY_LIMIT
SAVE_SCAN_ARCHIVE_LIMIT = 64 * 1024 * 1024
SAVE_SCAN_MEMBER_LIMIT = 256
MCP_SAVE_SCAN_TIMEOUT = 20.0
_ZIP_LOCAL_HEADER = b"PK\x03\x04"
_scan_capacity = threading.BoundedSemaphore(1)


class _ScanCancelled(Exception):
    pass


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise _ScanCancelled()

SAVE_SCAN_PATTERN_CATEGORIES = {
    "vnflight": "current",
    "VNFLIGHT": "current",
    "vnf_": "current",
    "llm_": "legacy",
    "llm_player": "legacy",
    **{name: "current" for name in SAVE_SCAN_SHIM_CLASSES},
}


def classify_save_scan_pattern(pattern: str) -> str:
    return SAVE_SCAN_PATTERN_CATEGORIES.get(pattern, "other")


def printable_snippet(blob: bytes, pos: int, needle_len: int) -> str:
    start = max(0, pos - 48)
    end = min(len(blob), pos + needle_len + 48)
    snippet = blob[start:end].decode("utf-8", errors="replace")
    return "".join(ch if ch.isprintable() else "." for ch in snippet)


def scan_save_bytes(
    blob: bytes,
    *,
    entry: str,
    patterns: tuple[str, ...] = SAVE_SCAN_PATTERNS,
    max_snippets: int = 3,
    _cancelled=None,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for pattern in patterns:
        _check_cancelled(_cancelled)
        needle = pattern.encode("utf-8")
        if not needle:
            continue
        count = blob.count(needle)
        positions: list[int] = []
        pos = blob.find(needle)
        while pos >= 0 and len(positions) < max_snippets:
            positions.append(pos)
            pos = blob.find(needle, pos + len(needle))
        if count:
            matches.append({
                "entry": entry,
                "pattern": pattern,
                "category": classify_save_scan_pattern(pattern),
                "count": count,
                "snippets": [
                    printable_snippet(blob, p, len(needle))
                    for p in positions[:max_snippets]
                ],
            })
    return matches


def scan_save_file(path: Path, *, _cancelled=None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "size": None,
        "matches": [],
        "warnings": [],
        "error": None,
    }
    try:
        _check_cancelled(_cancelled)
        result["size"] = path.stat().st_size
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                remaining = SAVE_SCAN_ARCHIVE_LIMIT
                for index, info in enumerate(zf.infolist()):
                    _check_cancelled(_cancelled)
                    if index >= SAVE_SCAN_MEMBER_LIMIT:
                        result["warnings"].append(f"stopped after {SAVE_SCAN_MEMBER_LIMIT} ZIP members")
                        break
                    if info.file_size > SAVE_SCAN_ENTRY_LIMIT:
                        result["warnings"].append(
                            f"skipped {info.filename}: {info.file_size} bytes"
                        )
                        continue
                    if info.file_size > remaining:
                        result["warnings"].append(
                            f"stopped before {info.filename}: ZIP scan exceeds {SAVE_SCAN_ARCHIVE_LIMIT} bytes"
                        )
                        break
                    # Do not rely solely on the directory. Allow one probe
                    # byte to detect overflow, then stop processing this ZIP.
                    limit = min(SAVE_SCAN_ENTRY_LIMIT, remaining)
                    with zf.open(info) as stream:
                        data = stream.read(limit + 1)
                    if len(data) > limit:
                        result["warnings"].append(f"stopped at {info.filename}: more than {limit} bytes")
                        break
                    remaining -= len(data)
                    result["matches"].extend(
                        scan_save_bytes(data, entry=info.filename, _cancelled=_cancelled)
                    )
        else:
            if result["size"] > SAVE_SCAN_RAW_LIMIT:
                result["warnings"].append(
                    f"skipped <raw>: {result['size']} bytes"
                )
            else:
                data = path.read_bytes()
                if data.startswith(_ZIP_LOCAL_HEADER):
                    # A damaged archive, not a legacy raw save: its
                    # compressed entries cannot be read, so a raw scan of
                    # the bytes proves nothing about them.
                    result["warnings"].append(
                        "unreadable ZIP archive: the file starts like a ZIP but its "
                        "directory could not be read; compressed entries were not scanned"
                    )
                result["matches"].extend(scan_save_bytes(data, entry="<raw>", _cancelled=_cancelled))
    except _ScanCancelled:
        raise
    except Exception as exc:
        result["error"] = str(exc)
    # A skipped entry was never scanned, so "none" would claim a clean
    # save that was only partly read.
    result["risk"] = (
        "error"
        if result["error"]
        else "possible_shim_reference"
        if result["matches"]
        else "incomplete"
        if result["warnings"]
        else "none"
    )
    result["categories"] = sorted({
        match.get("category") or classify_save_scan_pattern(match.get("pattern", ""))
        for match in result["matches"]
    })
    result["complete"] = save_scan_result_complete(result)
    return result


def save_scan_result_complete(result: dict[str, Any]) -> bool:
    """The one completeness verdict for a scanned file.

    An unreadable save or a skipped entry leaves bytes unread, whatever the
    matches say; the summary, the MCP reply and the CLI exit code all read
    this verdict, so none of them can call a partial scan complete.
    """
    return not result.get("error") and not result.get("warnings")


def iter_save_files(path: Path, recursive: bool = False, *, _cancelled=None,
                    errors: list | None = None) -> list[Path]:
    """List .save files; a folder that cannot be read is appended to ``errors``.

    An unreadable folder is not an empty one: callers report it so a scan
    that missed files never reads as a clean result.
    """
    def is_save_file(candidate: Path) -> bool:
        _check_cancelled(_cancelled)
        return candidate.suffix.lower() == ".save" and candidate.is_file()

    def unreadable(folder, exc):
        if errors is not None:
            errors.append({"path": str(folder), "error": str(exc)})

    _check_cancelled(_cancelled)
    if path.is_file():
        return [path] if is_save_file(path) else []
    # A recursive scan does not descend through symlinked or junctioned
    # directories: rglob followed a self-junction until the path length ran
    # out, counting one save 64 times.
    # Other reparse points (cloud placeholders) are ordinary folders here.
    found, pending = [], [path]
    while pending:
        folder = pending.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError as exc:
            unreadable(folder, exc)
            continue
        for entry in entries:
            _check_cancelled(_cancelled)
            if not recursive and not entry.name.lower().endswith(".save"):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not recursive:
                        continue
                    tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
                    if not entry.is_symlink() and tag not in _LINK_REPARSE_TAGS:
                        pending.append(Path(entry.path))
                    continue
            except OSError as exc:
                unreadable(entry.path, exc)
                continue
            candidate = Path(entry.path)
            if is_save_file(candidate):
                found.append(candidate)
    return sorted(found)


# IO_REPARSE_TAG_MOUNT_POINT (junction) and IO_REPARSE_TAG_SYMLINK.
_LINK_REPARSE_TAGS = (0xA0000003, 0xA000000C)


def bounded_save_scan(root: Path, recursive: bool = False, *, timeout: float | None = None,
                      clock=None) -> dict[str, Any]:
    """Bound the MCP response and admit at most one filesystem scan per process.

    OS reads cannot be cancelled safely by Python threads. A timed-out worker
    stops at its next cancellation point; until then further scans fail busy.
    The daemon owns no writes and cannot keep MCP shutdown waiting for a disk.
    """
    now_fn = time.monotonic if clock is None else clock
    budget = MCP_SAVE_SCAN_TIMEOUT if timeout is None else timeout
    deadline = now_fn() + budget
    base = {"path": str(root), "recursive": recursive}
    # Reject remote shares and device namespaces before any filesystem I/O.
    if str(root).replace("\\", "/").startswith(("//", "/??/")):
        return dict(base, error="invalid_arguments", incomplete=True,
                    message="Provide a local save folder without a network or device prefix.")
    capacity = _scan_capacity
    if not capacity.acquire(blocking=False):
        return dict(base, error="save_scan_busy", incomplete=True,
                    message="A previous read-only scan is still finishing. Try again later.")
    cancelled = threading.Event()
    replies = queue.Queue(maxsize=1)

    def scan():
        try:
            if not root.exists():
                result = dict(base, error="path_not_found")
            else:
                unreadable = []
                results = [scan_save_file(path, _cancelled=cancelled)
                           for path in iter_save_files(root, recursive, _cancelled=cancelled,
                                                       errors=unreadable)]
                _check_cancelled(cancelled)
                result = dict(base, **summarize_save_scan_results(results, unreadable), results=results)
            replies.put_nowait(result)
        except _ScanCancelled:
            pass
        except Exception as exc:
            replies.put_nowait(dict(base, error="save_scan_failed", incomplete=True, message=str(exc)))
        finally:
            capacity.release()

    worker = threading.Thread(target=scan, name="vnflight-save-scan", daemon=True)
    try:
        worker.start()
    except Exception:
        capacity.release()
        raise
    try:
        return replies.get(timeout=max(0.0, deadline - now_fn()))
    except queue.Empty:
        cancelled.set()
        return dict(base, error="save_scan_timed_out", incomplete=True,
                    message="The scan exceeded its time budget; no clean-save conclusion is available.")


def summarize_save_scan_results(results: list[dict[str, Any]],
                                unreadable_folders: list | None = None) -> dict[str, Any]:
    unreadable_folders = list(unreadable_folders or ())
    summary: dict[str, Any] = {
        "count": len(results),
        "possible_shim_coupled": sum(1 for r in results if r.get("matches")),
        "errors": sum(1 for r in results if r.get("error")) + len(unreadable_folders),
        "current_vnflight": 0,
        "legacy_llm": 0,
        "other": 0,
    }
    category_to_summary_key = {
        "current": "current_vnflight",
        "legacy": "legacy_llm",
        "other": "other",
    }
    for result in results:
        categories = result.get("categories")
        if not categories:
            categories = {
                match.get("category")
                or classify_save_scan_pattern(match.get("pattern", ""))
                for match in result.get("matches") or []
            }
        for category in categories:
            key = category_to_summary_key.get(category, "other")
            summary[key] += 1
    partial = sum(1 for r in results if r.get("warnings") and not r.get("error"))
    if partial:
        summary["partly_scanned"] = partial
    if unreadable_folders:
        # Files in these folders were never listed, so no count is complete.
        summary["unreadable_folders"] = unreadable_folders
    if unreadable_folders or not all(save_scan_result_complete(r) for r in results):
        summary["incomplete"] = True
    return summary


def format_save_scan_results(root: Path, results: list[dict[str, Any]],
                             unreadable_folders: list | None = None) -> str:
    risky = [r for r in results if r.get("matches")]
    errors = [r for r in results if r.get("error")]
    partial = [r for r in results if r.get("warnings") and not r.get("matches") and not r.get("error")]
    unreadable_folders = list(unreadable_folders or ())
    summary = summarize_save_scan_results(results, unreadable_folders)
    lines = [
        f"Scanned {len(results)} save file(s) under {root}",
        f"Possible shim-coupled saves: {len(risky)}",
    ]
    if partial:
        lines.append(f"Partly scanned (entries too large to read): {len(partial)}")
        for item in partial:
            for warning in item.get("warnings") or []:
                lines.append(f"  ? {item['name']}: {warning}")
    if risky:
        lines.append(
            "Categories: "
            f"current vnflight/vnf={summary['current_vnflight']}, "
            f"legacy llm={summary['legacy_llm']}, "
            f"other={summary['other']}"
        )
    if errors:
        lines.append(f"Unreadable saves: {len(errors)}")
    if unreadable_folders:
        lines.append(f"Unreadable folders (not scanned): {len(unreadable_folders)}")
        for folder in unreadable_folders:
            lines.append(f"  ? {folder['path']}: {folder['error']}")
    lines.append("")
    if not results:
        lines.append("No .save files found"
                     + (" in the folders that could be read." if unreadable_folders else "."))
        return "\n".join(lines)
    if not risky and not errors:
        lines.append("No vnflight/vnf/llm shim references found"
                     + (" in the parts that were scanned." if summary.get("incomplete") else "."))
        lines.append("This is a best-effort byte scan, not proof the saves are clean.")
        return "\n".join(lines)
    for item in results:
        if not item.get("matches") and not item.get("error"):
            continue
        marker = "!" if item.get("matches") else "?"
        lines.append(f"{marker} {item['name']}")
        if item.get("error"):
            lines.append(f"  error: {item['error']}")
        for warning in item.get("warnings") or []:
            lines.append(f"  warning: {warning}")
        for match in item.get("matches") or []:
            lines.append(
                f"  {match['entry']}: {match['pattern']} "
                f"({match.get('category', 'other')}) x{match['count']}"
            )
            for snippet in match.get("snippets") or []:
                lines.append(f"    ...{snippet}...")
    lines.append("")
    lines.append("Treat matches as warnings. Back up saves before cleanup or uninstall.")
    return "\n".join(lines)
