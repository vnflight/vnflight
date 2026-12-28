"""Launch-file handshake and lockfile serialization primitives.

Lower-layer helpers shared by ``ClientState`` and ``vnflight.lib``.
"""

from __future__ import annotations

import itertools
import json
import os
import platform
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .jsonl_store import JsonlStore


# Launch-file handshake: written into the game's game/ directory at launch
# so launcher-mediated games (steam://, goggalaxy://) — which do NOT inherit
# the vnflight launcher's environment — still learn the bridge URL, slot
# token, and save slot for THIS launch.  The shim reads it at init.
LAUNCH_FILE_NAME = "vnflight_launch.json"
LAUNCH_RECEIPT_PREFIX = "vnflight_registration_"
# Claim protocol (see ``_write_launch_file``).  A game needs several seconds
# to boot far enough to read the launch file; two launches of the SAME game
# started close together would otherwise both read whichever file won the
# race.  The shim stamps ``claimed_by`` once it has adopted a file, and the
# writer waits for that stamp before overwriting.
LAUNCH_CLAIM_WAIT = 45.0  # seconds to wait for the previous launch's claim
LAUNCH_CLAIM_POLL = 0.5  # seconds between re-reads while waiting
LAUNCH_CLAIM_FRESH_HORIZON = 900.0  # matches the shim's default handoff TTL
# Writer-vs-writer serialization (see ``_write_launch_file``).  The claim
# protocol above serializes a writer against a BOOTING GAME; these serialize
# two WRITERS — two threads of a threaded launcher, or two processes.
LAUNCH_LOCK_SUFFIX = ".lock"  # sits next to the launch file
LAUNCH_LOCK_POLL = 0.1  # seconds between non-blocking OS-lock retries
# A contender may have arrived behind a writer doing the full claim wait.
# Keep acquisition bounded so an unexpected filesystem-lock failure cannot
# wedge launches forever; timeout degrades to the existing explicit warning.
LAUNCH_LOCK_ACQUIRE_WAIT = LAUNCH_CLAIM_WAIT + 20.0



def _launch_file_game_dir(install_root: Optional[Path]) -> Optional[Path]:
    """Locate the game's ``game/`` directory for the launch file."""
    if not install_root:
        return None
    game_dir = install_root / "game"
    if game_dir.is_dir():
        return game_dir
    if platform.system() == "Darwin":
        # Mirror install-shim's .app bundle probing.
        bundles = (
            [install_root]
            if install_root.suffix == ".app"
            else list(install_root.glob("*.app"))
        )
        for app in bundles:
            for sub in (
                "Contents/Resources/autorun/game",
                "Contents/Resources/game",
            ):
                cand = app / sub
                if cand.is_dir():
                    return cand
    return None


def _launch_file_awaiting_claim(
    target: Path, now: Optional[float] = None
) -> bool:
    """True when *target* holds a FRESH, UNCLAIMED launch file.

    That is the one state in which overwriting is unsafe: some game process
    was handed this file moments ago and has not yet booted far enough to
    read it.  Everything else — absent, unreadable, malformed, already
    claimed, or too old (a launch that never started, or a broken clock) —
    is fair game, because nothing is going to adopt it any more.
    """
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if "claimed_by" in data:
        return False  # a shim already adopted it; that launch is settled
    try:
        written_at = float(data.get("written_at") or 0)
    except (TypeError, ValueError):
        return False
    if written_at <= 0:
        return False
    age = (time.time() if now is None else now) - written_at
    # Symmetric horizon, mirroring the shim's freshness check: a timestamp
    # far in the future is a broken clock, not a live claim window.
    # The writer never sets a lifetime; a file's own "ttl" is ignored.
    horizon = 900
    if age > horizon or age < -horizon:
        return False
    return True


def _launch_receipt_path(launch_file_path: str | Path, launch_id: str) -> Path:
    """Return the process-owned registration receipt path for one launch."""
    target = Path(launch_file_path)
    return target.with_name(f"{LAUNCH_RECEIPT_PREFIX}{launch_id}.json")


def _prune_stale_launch_receipts(game_dir: Path) -> None:
    """Remove abandoned per-launch receipts after their live retry horizon."""
    cutoff = time.time() - LAUNCH_CLAIM_FRESH_HORIZON
    for path in game_dir.glob(f"{LAUNCH_RECEIPT_PREFIX}*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


_launch_tmp_counter = itertools.count()
_launch_write_locks: Dict[str, "threading.Lock"] = {}
_launch_write_locks_guard = threading.Lock()


def _launch_tmp_path(game_dir: Path) -> Path:
    """A tmp path that cannot collide with any other writer, anywhere.

    A pid-only suffix is NOT enough: a launcher may be threaded, so two writers in
    ONE process would share the path and interleave their writes into it.
    pid + thread ident + a process-wide counter is unique across processes,
    across threads, and across repeat calls on one thread (ident is recycled
    once a thread dies).
    """
    return game_dir / (
        LAUNCH_FILE_NAME
        + ".tmp-%d-%d-%d" % (
            os.getpid(), threading.get_ident(), next(_launch_tmp_counter)
        )
    )


def _launch_write_lock(target: Path) -> "threading.Lock":
    """The in-process lock guarding *target*, created on first use.

    Keyed on the normalized absolute path so two spellings of the same file
    (relative vs absolute, differing case on Windows) share one lock.
    """
    key = os.path.normcase(os.path.abspath(str(target)))
    with _launch_write_locks_guard:
        lock = _launch_write_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _launch_write_locks[key] = lock
        return lock


def _try_launch_file_lock(fd: int) -> bool:
    """Try to take the platform's non-blocking exclusive lock on *fd*."""
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError):
        return False
    return True


def _acquire_launch_lockfile(
    lock_path: Path, _claim_wait: float, *, timeout: Optional[float] = None
) -> Tuple[Optional[int], Optional[str]]:
    """Take the cross-process lock for a launch file.

    Returns ``(handle, warning)``.  ``handle`` is None when we could not take
    the lock; the caller then proceeds ANYWAY (a launch must never deadlock)
    with the returned warning, which — like the claim-timeout warning — is
    written to stand on its own, because callers branch on the returned path,
    not on warning text.

    The file is persistent; ownership is the OS advisory lock, not the
    pathname's existence.  POSIX ``flock`` and Windows byte-range locks are
    released automatically when the descriptor closes, including process
    death, so there is no stale file to identify or unlink.  That matters:
    check-then-unlink stale recovery cannot be made generation-safe when two
    contenders inspect the same abandoned pathname concurrently.
    """
    def unavailable(exc):
        return None, (
            f"the launch file WAS written, but without a cross-process "
            f"lock ({lock_path.name} could not be opened: {exc}); a second "
            f"launcher writing the same game at this moment could overwrite it"
        )

    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        return unavailable(exc)

    deadline = time.monotonic() + (LAUNCH_LOCK_ACQUIRE_WAIT if timeout is None else max(0, timeout))
    while not _try_launch_file_lock(fd):
        if time.monotonic() >= deadline:
            try:
                os.close(fd)
            except OSError:
                pass
            return None, (
                f"the launch file WAS written, but only after waiting for "
                f"another launcher process to release {lock_path.name}, which "
                f"it never did; that launch and this one may now disagree "
                f"about which bridge this game talks to"
            )
        time.sleep(LAUNCH_LOCK_POLL)
    # A byte-range lock can extend beyond EOF. Initialize its marker
    # only while owning the range, just like the CLI state lock.
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    except OSError as exc:
        os.close(fd)
        return unavailable(exc)
    return fd, None


def _release_launch_lockfile(
    lock: Optional[int], lock_path: Path
) -> None:
    """Release the OS lock and close its descriptor.  Never raises."""
    if lock is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(lock, 0, os.SEEK_SET)
            msvcrt.locking(lock, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock)
    except OSError:
        pass


def _remove_launch_file_if_owned(
    launch_file: str,
    bridge_url: str,
    shim_token: Optional[str] = None,
    *, token_hash: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Remove a handshake only if its current payload still belongs to us.

    ``vnflight_launch.json`` is one shared pathname per game.  An older slot
    therefore must not blindly unlink the path during teardown: a newer slot
    may already have written its own still-unclaimed handshake there.  Read
    and remove under the same writer locks used by ``_write_launch_file`` and
    require the current bridge URL and shim-secret digest to match the owner
    being stopped.

    Returns ``(removed, warning)``.  A missing or foreign file is a normal
    no-op; malformed/unreadable state and lock failures are reported but left
    untouched because ownership cannot be proved safely.
    """
    target = Path(launch_file)
    lock_path = target.parent / (LAUNCH_FILE_NAME + LAUNCH_LOCK_SUFFIX)
    with _launch_write_lock(target):
        lock, lock_warning = _acquire_launch_lockfile(lock_path, 0.0)
        if lock is None:
            return False, lock_warning
        try:
            try:
                with open(target, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except FileNotFoundError:
                return False, None
            except (OSError, ValueError) as exc:
                return False, (
                    f"could not verify ownership of {target}: {exc}"
                )
            if not isinstance(payload, dict):
                return False, (
                    f"could not verify ownership of {target}: invalid payload"
                )
            if str(payload.get("bridge_url") or "") != str(bridge_url):
                return False, None
            import hashlib
            expected_hash = token_hash or (hashlib.sha256(shim_token.encode('utf-8')).hexdigest()
                                           if shim_token else None)
            actual = payload.get('shim_token')
            if (expected_hash is None or not isinstance(actual, str)
                    or hashlib.sha256(actual.encode('utf-8')).hexdigest() != expected_hash):
                return False, None
            try:
                os.remove(str(target))
            except FileNotFoundError:
                return False, None
            except OSError as exc:
                return False, f"could not remove {target}: {exc}"
            return True, None
        finally:
            _release_launch_lockfile(lock, lock_path)


def _await_launch_claim(target: Path, wait: float) -> Optional[str]:
    """Wait for a fresh, unclaimed *target* to be claimed; warn on timeout.

    The deadline starts HERE — i.e. when the caller entered the critical
    section, not when it called ``_write_launch_file`` — so a writer that
    queued behind another writer still gets its full claim wait for the
    file that writer left behind.
    """
    deadline = time.monotonic() + max(wait, 0.0)
    while _launch_file_awaiting_claim(target):
        if time.monotonic() >= deadline:
            return (
                f"the launch file WAS written, but only after waiting "
                f"{max(wait, 0.0):.0f}s for the previous launch of this game "
                f"to claim the existing {LAUNCH_FILE_NAME}; if that game is "
                f"still booting it may now read THIS bridge's URL"
            )
        time.sleep(LAUNCH_CLAIM_POLL)
    return None


def _write_launch_file(
    install_root: Optional[Path],
    bridge_url: str,
    shim_token: Optional[str] = None,
    game_id: Optional[str] = None,
    save_slot: Optional[str] = None,
    claim_wait: Optional[float] = None,
    move_host_pointer: Optional[bool] = None,
    launch_id: Optional[str] = None,
    debug: Optional[bool] = None,
    debug_logs: Optional[str] = None,
    before_write=None,
    strict_action_bindings: Optional[bool] = None,
    external_links: str = "return",
    save_owner: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Atomically write ``game/vnflight_launch.json`` for the shim.

    Launcher-mediated games (steam://rungameid/..., goggalaxy://...) are
    started by the PLATFORM launcher, not by us — the environment set on
    the process we spawn (VNFLIGHT_BRIDGE_URL / VNFLIGHT_SHIM_TOKEN /
    VNFLIGHT_SAVE_SLOT) never reaches the game, so the shim would dial
    the default port tokenless and miss per-slot bridges entirely.  This
    file carries those values through the filesystem. An explicit native
    environment identity takes precedence. Direct executable and SDK launches
    do not write a launch file.

    CLAIM PROTOCOL.  There is exactly ONE such file per game, so two
    launches of the SAME game race: the second write can land inside the
    first game's multi-second Ren'Py boot window, and BOTH shims then read
    the second slot's bridge_url — one bridge sees no game, the other sees
    two.  The file therefore doubles as the serializer.  A shim that adopts
    a file rewrites it with ``claimed_by`` (its pid); this writer waits up
    to *claim_wait* seconds for a fresh, unclaimed file to pick up its
    claim before overwriting it.  Absent, malformed, already-claimed, and
    stale files (see ``_launch_file_awaiting_claim``) never wait.

    *claim_wait* defaults to ``LAUNCH_CLAIM_WAIT``; 0 disables waiting
    (the state is still inspected, so the caller still gets the warning).

    WRITER VS WRITER.  The claim protocol serializes a writer against a
    booting GAME; it does nothing about two WRITERS, which both observe a
    safe state and both write — and a threaded launcher can start slots
    near-simultaneously.  So the whole inspect/wait/write section runs
    under two locks: a per-target ``threading.Lock`` (in-process, covering
    launcher threads) and an OS advisory lock on a persistent file next to the
    target (cross-process, covering two CLIs or a CLI and a launcher).  After waiting for
    the writer lock, a contender re-runs the claim loop against the previous
    writer's now-present fresh file.  Its full *claim_wait* starts only after
    it owns the writer lock, not when it called this function.

    Returns ``(path, warning)``: the written file path (None on failure)
    and a human-readable warning.  Note both can be set at once — waiting
    out the deadline writes anyway and warns — so the warning text is
    written to stand on its own rather than to imply "not written".
    """
    game_dir = _launch_file_game_dir(install_root)
    if game_dir is None:
        where = f" under {install_root}" if install_root else ""
        return None, f"could not locate the game's game/ directory{where}"
    target = game_dir / LAUNCH_FILE_NAME
    wait = max(
        LAUNCH_CLAIM_WAIT if claim_wait is None else float(claim_wait), 0.0
    )
    lock_path = game_dir / (LAUNCH_FILE_NAME + LAUNCH_LOCK_SUFFIX)
    notes: List[str] = []
    with _launch_write_lock(target):
        lock, lock_warning = (_acquire_launch_lockfile(lock_path, wait, timeout=5)
                              if before_write is not None else _acquire_launch_lockfile(lock_path, wait))
        if lock_warning:
            notes.append(lock_warning)
        try:
            if before_write is not None:
                from .credentials import CredentialError
                if lock is None:
                    raise CredentialError("Launch handshake is busy; no file written and no game spawned")
                # Activation checks current ownership under the writer lock,
                # so a concurrent launch cannot pass two stale preflights.
                before_write()
                claim_warning = None
            else:
                claim_warning = _await_launch_claim(target, wait)
            if claim_warning:
                notes.append(claim_warning)
            _prune_stale_launch_receipts(game_dir)
            path, write_warning = _write_launch_payload(
                game_dir,
                target,
                bridge_url,
                shim_token,
                save_slot,
                move_host_pointer,
                launch_id,
                debug=debug,
                debug_logs=debug_logs,
                strict_action_bindings=strict_action_bindings,
                external_links=external_links,
                game_id=game_id,
                save_owner=save_owner,
            )
        finally:
            _release_launch_lockfile(lock, lock_path)
    if write_warning:
        notes.append(write_warning)
    return path, ("; ".join(notes) if notes else None)


def _write_launch_payload(
    game_dir: Path,
    target: Path,
    bridge_url: str,
    shim_token: Optional[str],
    save_slot: Optional[str],
    move_host_pointer: Optional[bool],
    launch_id: Optional[str],
    debug: Optional[bool] = None,
    debug_logs: Optional[str] = None,
    strict_action_bindings: Optional[bool] = None,
    game_id: Optional[str] = None,
    external_links: str = "return",
    save_owner: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """tmp-write + atomic replace of the launch file itself.

    Call only while holding the target's locks (see ``_write_launch_file``).
    """
    payload: Dict[str, Any] = {
        # ALWAYS include the bridge URL (even the default) — a fresh file
        # must fully describe this launch, not depend on leftover env.
        "bridge_url": bridge_url,
        "written_at": time.time(),
    }
    if shim_token:
        payload["shim_token"] = shim_token
    if game_id:
        payload["game_id"] = game_id
    if save_slot:
        payload["save_slot"] = save_slot
    if save_owner is not None:
        from .credentials import validate_save_slot
        # The launcher's slot that owns this launch's saves (shared saves).
        payload["save_owner"] = validate_save_slot(save_owner)
    if move_host_pointer is not None:
        payload["move_host_pointer"] = bool(move_host_pointer)
    if launch_id:
        payload["launch_id"] = launch_id
    if debug is not None:
        payload["debug"] = bool(debug)
    if debug_logs:
        payload["debug_logs"] = str(debug_logs)
    if strict_action_bindings is not None:
        if type(strict_action_bindings) is not bool:
            raise ValueError("strict_action_bindings must be a boolean")
        payload["strict_action_bindings"] = strict_action_bindings
    if external_links not in ("return", "open"):
        raise ValueError("external_links must be return or open")
    payload["external_links"] = external_links
    tmp = _launch_tmp_path(game_dir)
    replaced = False
    try:
        from .credentials import restrict_private_file
        # Create exclusively: never follow a planted temporary-file symlink.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            restrict_private_file(tmp)
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        # On Windows, a game or scanner reading the old file briefly blocks this.
        JsonlStore.publish(str(tmp), str(target))
        replaced = True
    except OSError as exc:
        return None, f"could not write {target}: {exc}"
    finally:
        # Clean up after ANY failure, not just OSError — an unexpected
        # exception must not leave a half-written tmp file behind either.
        if not replaced:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return str(target), None


def _probe_launch_file_writable(
    install_root: Optional[Path],
) -> Optional[str]:
    """Non-destructively verify that a mediated launch can write its handoff."""
    game_dir = _launch_file_game_dir(install_root)
    if game_dir is None:
        where = f" under {install_root}" if install_root else ""
        return f"could not locate the game's game/ directory{where}"
    target = game_dir / LAUNCH_FILE_NAME
    probe = _launch_tmp_path(game_dir)
    replaced = probe.with_name(probe.name + ".replaced")
    # This is an advisory directory/target permission probe, not a handoff
    # writer. Its temp paths are process-unique, so waiting behind the real
    # launch serializer only turns legitimate same-game contention into a
    # false "not writable" result.
    try:
        if target.exists():
            try:
                mode = target.stat().st_mode
            except OSError as exc:
                return f"could not inspect {target}: {exc}"
            if (
                os.name == "nt"
                and (not (mode & stat.S_IWRITE) or not os.access(target, os.W_OK))
            ):
                return f"existing launch file is not writable: {target}"
        with open(probe, "wb") as f:
            f.write(b"{}")
        os.replace(str(probe), str(replaced))
    except OSError as exc:
        return f"could not write in {game_dir}: {exc}"
    finally:
        for path in (probe, replaced):
            try:
                path.unlink()
            except OSError:
                pass
    return None
