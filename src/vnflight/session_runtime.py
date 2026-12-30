"""Credential-model entry points: bound sessions, provisioning and owned cleanup."""
from __future__ import annotations

import hashlib
import hmac
import logging
import json
import math
import os
import random
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path
from contextlib import ExitStack, nullcontext
from urllib.parse import quote, urlsplit

from .credentials import (
    Credential, CredentialBinding, CredentialError, CredentialRole, Principal,
    agent_session_path, build_child_env, credential_bridge_url, load_credential_file,
    load_session, new_session, operator_session_path, resolve_credentials,
    session_credentials, session_lock, update_session, write_private_document, prune_session_lock,
    record_has_no_handoff, record_is_settled, SessionFormatError,
)
from .process_ownership import (read_owned_process, owned_process_state, terminate_owned_process,
                                adopt_spawned_process, held_owned_process)
from .shim_schema import SHIM_PROTOCOL_VERSION
from .game_ids import game_identity_key
from .archive_retention import archived_session_history_retired
from .launch_isolation import isolated_launch_command, plan_launch, private_storage_container

_PRIVATE_CREATOR_UNSET = object()


class BridgeOffline(CredentialError):
    """The CLI can still display a recorded end for the selected reader."""


class _PrivateBridgeStartupRetry(CredentialError):
    """A private listener may race its chosen port; retry only after cleanup."""
    cleanup_verified = False


def _credential_document(credential):
    result = dict(role=credential.role.value, token=credential.token,
                  bridge_url=credential.binding.bridge_url,
                  bridge_launch_id=credential.binding.bridge_launch_id)
    if credential.role == CredentialRole.SLOT:
        result.update(game_launch_id=credential.binding.game_launch_id,
                      slot_id=credential.binding.slot_id)
    return result


def _operator_admin_path(data_dir, binding):
    return operator_session_path(data_dir, binding).with_suffix(".admin.json")


def _bridge_owner_path(session_path):
    return Path(session_path).with_suffix(".bridge.json")


def _old_owned_session_guidance(data_dir, binding):
    """List cleanup candidates only; never select or try their credentials."""
    directory = operator_session_path(data_dir, binding).parent
    candidates = []
    for path in sorted(directory.glob("*.json")):
        if path.name.endswith((".admin.json", ".bridge.json")):
            continue
        try:
            document = load_session(path)
        except (OSError, CredentialError):
            continue
        bridge = document["bridge"]
        if (bridge["url"] == binding.bridge_url and bridge["bridge_launch_id"] != binding.bridge_launch_id
                and any("process" in record or record.get('cleanup_pending')
                        for record in document["reservations"].values())):
            candidates.append(str(path) + " (bridge " + bridge["bridge_launch_id"] + ")")
    return ("; older owned cleanup candidates, select --session-file explicitly: " + "; ".join(candidates)
            if candidates else "")


def persist_operator_bridge(data_dir, binding, token, *, archive_scope=None):
    """Called by the bound server, never from a URL-only discovery result."""
    credential = Credential("admin", binding, token)
    update_session(operator_session_path(data_dir, binding), lambda _: None, initial=new_session(binding))
    write_private_document(_operator_admin_path(data_dir, binding), _credential_document(credential))
    owner = dict(version=1, bridge_url=binding.bridge_url,
                 bridge_launch_id=binding.bridge_launch_id, process=read_owned_process(os.getpid()))
    if archive_scope is not None:
        owner['archive_scope'] = archive_scope
    write_private_document(_bridge_owner_path(operator_session_path(data_dir, binding)), owner)
    prune_operator_sessions(data_dir, binding)


def _session_retirement_snapshot(root, paths):
    if _paths_below_data_root(root, *paths) != list(paths):
        raise ValueError('Linked session cleanup path')
    result = {}
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Unverified session cleanup file')
        result[path] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return result


def retire_reader_checkpoints(session_path):
    """Remove only this session's optional visual reading state under its locks."""
    session_path = Path(session_path)
    documents = tuple(session_path.with_suffix(suffix) for suffix in ('.reader.json', '.visual.json'))
    guards = tuple(Path(str(path) + '.lock') for path in documents)
    try:
        if not any(os.path.lexists(path) for path in documents + guards):
            return True
        root = session_path.parent.resolve(strict=True)
        expected = _session_retirement_snapshot(root, documents + guards)
        with ExitStack() as locks:
            for path in sorted(documents):
                locks.enter_context(session_lock(path, timeout=.05))
            current = _session_retirement_snapshot(root, documents + guards)
            # Locks may have just been created; document replacement is not ours.
            if any(current.get(path) != expected.get(path) for path in documents):
                return False
            for path in documents:
                path.unlink(missing_ok=True)
        for path in documents:
            prune_session_lock(path)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _retire_operator_session(root, owner_path, current):
    """Under the family locks, persist retirement before removing credentials."""
    session_path = owner_path.with_name(owner_path.name[:-len('.bridge.json')] + '.json')
    admin_path = session_path.with_suffix('.admin.json')
    documents = (session_path, admin_path, session_path.with_suffix('.reader.json'),
                 session_path.with_suffix('.visual.json'), owner_path)
    guards = tuple(Path(str(path) + '.lock') for path in documents)
    paths = documents + guards
    root_info = root.stat()
    _session_retirement_snapshot(root, paths)  # Do not open a linked or hardlinked lock file.
    with ExitStack() as locks:
        for path in sorted(documents):
            locks.enter_context(session_lock(path, timeout=0))
        expected = _session_retirement_snapshot(root, paths)
        archive_records = {}

        def unchanged():
            now_root = root.lstat()
            return ((now_root.st_dev, now_root.st_ino) == (root_info.st_dev, root_info.st_ino)
                    and _session_retirement_snapshot(root, paths) == expected
                    and (not archive_records or archived_session_history_retired(
                        owner.get('archive_scope'), archive_records)))

        owner = json.loads(owner_path.read_text(encoding='utf-8'))
        if (not isinstance(owner, dict) or type(owner.get('version')) is not int or owner['version'] != 1
                or owner.get('private') is True
                or set(owner) - {'version', 'bridge_url', 'bridge_launch_id', 'process', 'session_retired', 'archive_scope'}
                or ('session_retired' in owner and owner['session_retired'] is not True)):
            return None
        binding = CredentialBinding(owner.get('bridge_url'), owner.get('bridge_launch_id'))
        if (binding.bridge_url != current.bridge_url or binding == current
                or operator_session_path(root, binding) != session_path
                or owned_process_state(owner.get('process')) != 'dead'):
            return None
        try:
            document = load_session(session_path)
        except FileNotFoundError:
            if owner.get('session_retired') is not True:
                return None
        else:
            if (document['principal'] != 'operator'
                    or document['bridge'] != {'url': binding.bridge_url, 'bridge_launch_id': binding.bridge_launch_id}):
                return None
            archive_records = document['reservations']
            if archive_records and not archived_session_history_retired(owner.get('archive_scope'), archive_records):
                # Even ended rows can authorize historical transaction reads
                # after a restart. A dead bridge is not proof of archive expiry.
                return None
        if admin_path.exists():
            credential = load_credential_file(admin_path)
            if credential.role != CredentialRole.ADMIN or credential.binding != binding:
                return None
        if not unchanged():
            return None
        if owner.get('session_retired') is not True:
            owner['session_retired'] = True
            write_private_document(owner_path, owner)
            expected[owner_path] = _session_retirement_snapshot(root, (owner_path,))[owner_path]
        for path in documents:  # Keep the retirement proof until the last unlink.
            if path not in expected:
                continue
            if not unchanged():
                return None
            path.unlink()
            del expected[path]
        return binding.bridge_launch_id


def prune_operator_sessions(data_dir, current, *, max_checks=8):
    """Bounded maintenance; a dead owner is proof, age or a failed probe is not.

    A per-endpoint cursor advances past retained records too, so repeated
    bounded scans eventually check every old identity without a background job.
    Empty sessions or history retired by a verified archive compaction qualify.
    Keep unverified history, journals and game storage; retained
    slot credentials can still read archives.
    """
    removed = []
    try:
        if max_checks <= 0:
            return removed
        root = Path(data_dir).resolve(strict=True)
        root_info = root.stat()
        directory = operator_session_path(root, current).parent
        if _paths_below_data_root(root, directory) != [directory]:
            return removed
        current_owner = _bridge_owner_path(operator_session_path(root, current))
        candidates = set()
        # Include lock-only families left by interrupted retirement. They have
        # no credential authority to discard, but still require idle OS locks.
        for path in (*directory.glob('*.bridge.json'), *directory.glob('*.json.lock')):
            name = path.name.split('.', 1)[0]
            path = directory / (name + '.bridge.json')
            if path == current_owner or len(name) != 64 or any(char not in '0123456789abcdef' for char in name):
                continue
            candidates.add(path)
        if not candidates:
            return removed
        cursor_path = directory / '.session-retirement.json'
        cursor_paths = (cursor_path, Path(str(cursor_path) + '.lock'))
        _session_retirement_snapshot(root, cursor_paths)
        with session_lock(cursor_path, timeout=0):
            expected = _session_retirement_snapshot(root, cursor_paths)
            after = ''
            if cursor_path in expected:
                cursor = json.loads(cursor_path.read_text(encoding='utf-8'))
                if (not isinstance(cursor, dict) or set(cursor) != {'version', 'after'}
                        or type(cursor['version']) is not int or cursor['version'] != 1
                        or not isinstance(cursor['after'], str) or len(cursor['after']) != 64
                        or any(char not in '0123456789abcdef' for char in cursor['after'])):
                    return removed
                after = cursor['after']
            ordered = sorted(candidates)
            batch = ([path for path in ordered if path.name[:64] > after]
                     + [path for path in ordered if path.name[:64] <= after])[:max_checks]
            for path in batch:
                try:
                    identity = _retire_operator_session(root, path, current) if path.exists() else None
                    if identity is not None:
                        removed.append(identity)
                except (OSError, ValueError, RuntimeError):
                    continue  # Retain proof for partially completed cleanup.
                documents = tuple(directory / (path.name[:64] + suffix)
                                  for suffix in ('.json', '.admin.json', '.reader.json', '.visual.json', '.bridge.json'))
                try:
                    now_root = root.lstat()
                    if (now_root.st_dev, now_root.st_ino) == (root_info.st_dev, root_info.st_ino):
                        _session_retirement_snapshot(root, documents + tuple(Path(str(p) + '.lock') for p in documents))
                        for document in documents:
                            prune_session_lock(document)
                except (OSError, ValueError, RuntimeError):
                    pass  # A later bounded scan retries idle lock maintenance.
            now_root = root.lstat()
            if ((now_root.st_dev, now_root.st_ino) == (root_info.st_dev, root_info.st_ino)
                    and _session_retirement_snapshot(root, cursor_paths) == expected):
                write_private_document(cursor_path, dict(version=1, after=batch[-1].name[:64]))
    except (OSError, ValueError, RuntimeError):
        pass  # Maintenance cannot veto bridge startup.
    return removed


def renpy_game_executables(install_root):
    """The files a distributed Ren'Py game runs as, only when confirmed.

    A Ren'Py layout (renpy/ and game/) with exactly one root .py names the
    game: its root launcher and -32 twin (the 7.x/8.x game process) and the
    game-named binary in each lib/<platform>/ folder (6.99, Linux). Generic
    runtimes (python, pythonw) and anything resolving outside the install,
    such as a link to the system interpreter, never count. Ambiguous layouts
    (several root .py files, a macOS bundle) yield nothing: the launch then
    relies on its handshake instead of refusing.
    """
    root = Path(install_root)
    stems = [path.stem for path in root.glob('*.py') if path.is_file()]
    if len(stems) != 1 or not (root / 'renpy').is_dir() or not (root / 'game').is_dir():
        return []
    stem = stems[0]
    found = [root / (stem + '.exe'), root / (stem + '-32.exe')]
    for directory in sorted(root.glob('lib/*')):
        if directory.is_dir():
            found += [directory / stem, directory / (stem + '.exe')]
    real_root = Path(os.path.realpath(root))
    # A link is never the game: Ren'Py ships its launchers and binaries as
    # files, and a game-named alias may point at a generic interpreter.
    return [path for path in found
            if path.is_file() and not path.is_symlink()
            and Path(os.path.realpath(path)).is_relative_to(real_root)]


def slow_start_message(slow, attached=True):
    """Guidance for a game that has not finished starting within the launch
    window, in the syntax of the interface reading it. Waiting for the game
    is offered only to a client attached to its slot."""
    from .format import _TEXT_INTERFACE, tool_ref
    from .reservations import PENDING_RESERVATION_SECONDS
    mcp = _TEXT_INTERFACE[0] == 'mcp'
    game = slow.get('game_id')
    if slow.get('older_engine') and not slow.get('registered'):
        from .client import ENGINE_FLOOR_MESSAGE
        return "The game has not registered within {:g} s. {}".format(slow.get('timeout', 0), ENGINE_FLOOR_MESSAGE)
    if slow.get('registered'):
        text = 'The shim registered, but no initial state arrived within {:g} s; the game may still be starting.'
    elif slow.get('store'):
        text = ('The game has not registered within {:g} s; the store client may still be starting it. '
                'If the store did not open the game, start the game from the store.')
    else:
        text = 'The game has not registered within {:g} s; it may still be starting.'
    options = ("auto-advance and the game's bridge settings were" if mcp else
               "launch options such as --no-auto or --fast-forward and the game's bridge settings were")
    relaunch = (tool_ref('launch', game_id=game, timeout=Ellipsis) if mcp
                else '`launch {} --timeout SECONDS`'.format(game))
    if not attached:
        return (text.format(slow.get('timeout', 0)) + ' If it does not start, inspect its game and shim '
                'logs, then {} and relaunch with a longer timeout ({}, at most {:g} s).').format(
                    tool_ref('stop', game=game, phrase=False), relaunch, PENDING_RESERVATION_SECONDS)
    return (text.format(slow.get('timeout', 0)) + ' {}: it picks up the game in slot {} when it is ready ({} '
            'not applied). If the game does not start, inspect its game and shim logs, then {} and relaunch '
            'with a longer timeout ({}, at most {:g} s).').format(
                tool_ref('wait', verb='Run'), slow.get('slot_id'), options,
                tool_ref('stop', game=game, phrase=False), relaunch, PENDING_RESERVATION_SECONDS)


def _foreign_port_message(url):
    parts = urlsplit(url)
    return ("Port {} on {} is in use by another program (not a vnflight bridge). Free it, or choose "
            "another port with --bridge http://127.0.0.1:<port>.".format(parts.port, parts.hostname))


class BridgeBusy(CredentialError):
    """A vnflight bridge answered, but is starting or busy; retry shortly."""


class BridgeUnanswered(BridgeBusy):
    """Something accepted the connection and sent no reply: not proof of absence."""


def _busy_port_message(url):
    parts = urlsplit(url)
    return ("The vnflight bridge on port {} of {} is starting or busy; retry in a moment.".format(
        parts.port, parts.hostname))


def _silent_port_message(url):
    parts = urlsplit(url)
    return ("The process on port {} of {} is not answering; retry in a moment. If it stays silent, "
            "end it yourself, then retry.".format(parts.port, parts.hostname))


def _status_reply_is_not_json(url, timeout):
    """Positive evidence of a foreign program: its /status body is not JSON
    (every vnflight reply, error or not, is a JSON document)."""
    import http.client
    import urllib.error
    import urllib.request

    def complete_body(reply):
        # Only a complete reply within the read limit is evidence. One cut
        # short (a bridge still starting, or busy) or too large to inspect
        # is inconclusive.
        limit = 65536
        length = reply.headers.get("Content-Length")
        if length and length.isdigit():
            if int(length) > limit:
                return None
            body = reply.read(int(length))
            return body if len(body) == int(length) else None
        body = reply.read(limit + 1)
        return body if len(body) <= limit else None
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/status", timeout=min(timeout, 2)) as reply:
            body = complete_body(reply)
    except urllib.error.HTTPError as exc:
        try:
            body = complete_body(exc)
        except (OSError, http.client.HTTPException):
            body = None
        finally:
            exc.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False  # No answer is not evidence either way.
    if body is None:
        return False
    try:
        json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        return True
    return False


def _port_accepts_connections(url):
    import socket
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=.5):
            return True
    except OSError:
        return False


def _port_refuses(url, timeout):
    """True only when nothing listens; Windows takes about two seconds to say so."""
    import socket
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=max(.01, timeout)):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def _probe_or_none(url, **options):
    """probe_bridge for callers that go on without a bridge that never replies."""
    try:
        return probe_bridge(url, **options)
    except BridgeUnanswered:
        return None


def _probe_patiently(url, attempts=3):
    """probe_bridge before ending something: one slow or dropped reply proves nothing.

    A bridge that is closing refuses connections on the next try. One that
    stays silent raises BridgeUnanswered.
    """
    unanswered = None
    for attempt in range(attempts):
        try:
            status = probe_bridge(url)
        except BridgeUnanswered as exc:
            unanswered = exc
            if attempt == attempts - 1:
                raise
            time.sleep(.3)
            continue
        if status is None and unanswered is not None and not _port_refuses(url, 3):
            raise unanswered  # It listened a moment ago, and a slow connection does not mean it left.
        return status


def probe_bridge(url, timeout=3):
    from .client import BridgeClient
    client = BridgeClient(url)
    deadline = time.monotonic() + timeout
    remaining, dropped = timeout, False
    for wait in (.2, .4, None):
        code, status = client._request("GET", client.bridge_url + "/status", timeout=remaining,
                                       connect_probe=True)
        if not (code == 0 and isinstance(status, dict) and status.get("reply_dropped")):
            break
        # A passing listener or a closing bridge drops one connection, then is
        # gone. Only a refusal shows that; a slow connection does not.
        dropped = True
        if wait is None or deadline - time.monotonic() <= wait:
            break
        time.sleep(wait)
        if _port_refuses(url, deadline - time.monotonic()):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
    # Nothing listening is no bridge; once reply headers arrived something is
    # listening, even if the body could not be read, and it is identified below.
    if code == 0 and not (isinstance(status, dict) and status.get("reply_started")):
        reason = status.get("reason") if isinstance(status, dict) else None
        if dropped:
            # "Unreachable" also covers local errors, such as too many open files.
            if reason != "bridge_unreachable" or not _port_refuses(url, deadline - time.monotonic()):
                raise BridgeUnanswered(_silent_port_message(url))
        elif reason == "request_timeout" and not status.get("request_not_sent"):
            raise BridgeUnanswered(_silent_port_message(url))
        return None
    if code != 200 or not isinstance(status, dict) or status.get("credential_model") != 1:
        vnflight_shaped = isinstance(status, dict) and (status.get("name") == "vnflight bridge" or any(
            key in status for key in ("credential_model", "bridge_launch_id", "shim_protocol_version")))
        if code == 503 and (vnflight_shaped or not _status_reply_is_not_json(url, timeout)):
            # A vnflight bridge refuses with JSON while it is starting or busy.
            raise BridgeBusy(_busy_port_message(url))
        if vnflight_shaped:
            # Positively a vnflight bridge, of another credential model.
            raise CredentialError("This bridge does not support credential model 1; stop it and migrate all "
                                  "clients together")
        if _status_reply_is_not_json(url, timeout):
            # A vnflight bridge always answers JSON: some other program holds the port.
            raise CredentialError(_foreign_port_message(url))
        # Nothing identified the listener; never advise a credential migration.
        parts = urlsplit(url)
        raise CredentialError("Port {} on {} is in use by a program that could not be identified as a vnflight "
                              "bridge. Free it, or choose another port with --bridge http://127.0.0.1:<port>."
                              .format(parts.port, parts.hostname))
    identity = status.get("bridge_launch_id")
    CredentialBinding(url, identity)
    return status


def _session_selection(document, selector):
    records = document["reservations"]
    live = [(key, value) for key, value in records.items()
            if value["status"] not in ("ended", "cancelled", "expired")]
    if selector is None:
        if len(live) > 1:
            # A launch with no slot yet is selected by its launch identity.
            choices = ", ".join("{} (slot {})".format(r["game_id"], r["slot_id"]) if r["slot_id"] is not None
                                else "{} (pending launch {})".format(r["game_id"], key)
                                for key, r in live)
            raise CredentialError("Multiple games in this session; " + _selection_hint(several=True) + ": " + choices)
        active = document["active_reservation"]
        if live and active != live[0][0]:
            return live[0][0]
        return active
    if str(selector).startswith("latest:"):
        game = game_identity_key(str(selector)[len("latest:"):])
        matches = [key for key, value in live if game_identity_key(value["game_id"]) == game]
        if matches:
            # Session writes preserve insertion order; this is reservation creation
            # order. An unconfirmed intent must be reconciled before use.
            if records[matches[-1]]["slot_id"] is None:
                raise CredentialError("Launch is pending; reconcile the pending launch before selecting its slot")
            return matches[-1]
    else:
        matches = [key for key, value in records.items() if key == selector
                   or (value["slot_id"] is not None and str(value["slot_id"]) == str(selector))]
        if not matches:
            matches = [key for key, value in live
                       if game_identity_key(value["game_id"]) == game_identity_key(selector)]
        if not matches:
            matches = [key for key, value in records.items()
                       if game_identity_key(value["game_id"]) == game_identity_key(selector)]
            # With no live launch, repeat stop against the most recent retired
            # reservation. Explicit slot/launch selectors still select history.
            matches = matches[-1:]
        if len(matches) == 1:
            return matches[0]
    if selector is not None and not matches:
        named = str(selector)
        raise CredentialError("'{}' is not running in this session; {}".format(
            named[len("latest:"):] if named.startswith("latest:") else named, _selection_hint()))
    raise CredentialError("No unique reservation in the selected session; " + _selection_hint())


def _selection_hint(several=False):
    """How the reader names one game: MCP has no --slot; its stop takes game."""
    from .format import _TEXT_INTERFACE, tool_ref
    if _TEXT_INTERFACE[0] != "mcp":
        return "use --slot" if several else "use a game ID or --slot"
    if several:
        # Only stop selects among games here; play binds the game it launched.
        return "stop the games you are not playing with " + tool_ref("stop", game=Ellipsis)
    return "name one game ID or slot number this session holds with game"


def _registration_failure_message(record):
    """Keep the bridge's protocol evidence in both launch failure paths."""
    reason = str(record.get("reason") or "registration failed")
    message = "Game shim registration failed: " + reason
    detail = record.get("message")
    if isinstance(detail, str) and detail and detail != reason:
        message += ". " + detail
    if reason == "shim_protocol_mismatch":
        expected = record.get("expected_protocol", record.get("expected"))
        received = record.get("received_protocol",
                              record.get("received", record.get("shim_protocol_version")))
        if expected is not None:
            message += "; expected protocol " + str(expected)
        if received is not None:
            message += "; received protocol " + str(received)
        message += ". Run install-shim for this game, then restart it."
    return message


def start_session_bridge(url, data_dir, *, private=False, creator_process=_PRIVATE_CREATOR_UNSET):
    """Start this build; an unexpected responder never receives the minted secret."""
    from .client import BridgeClient
    from .lib import _single_file_artifact, BRIDGE_READINESS_TIMEOUT_S
    url = credential_bridge_url(url)
    parsed = urlsplit(url)
    identity, token = secrets.token_hex(24), secrets.token_urlsafe(32)
    binding = CredentialBinding(url, identity)
    # Reuse the sanitization boundary; no parent client credential reaches the child.
    env = build_child_env(os.environ, kind="agent", data_dir=data_dir,
                          session_file=agent_session_path(data_dir, "bootstrap"))
    env.pop("VNFLIGHT_SESSION_ENVELOPE", None)
    env.pop("VNFLIGHT_PRINCIPAL", None)
    env.update(VNFLIGHT_ADMIN_TOKEN=token, VNFLIGHT_BRIDGE_LAUNCH_ID=identity,
               VNFLIGHT_KEEP_ALIVE="1", VNFLIGHT_PRIVATE_BRIDGE="1" if private else "0",
               PYTHONUNBUFFERED="1")
    env.pop("VNFLIGHT_BRIDGE_CREATOR", None)
    if private:
        if creator_process is _PRIVATE_CREATOR_UNSET:
            try:
                creator_process = read_owned_process(os.getpid())
            except (OSError, ValueError, RuntimeError):
                creator_process = None
        env["VNFLIGHT_BRIDGE_CREATOR"] = json.dumps(creator_process)
    artifact = _single_file_artifact()
    if artifact is not None:
        command = [sys.executable, str(artifact), "bridge"]
    else:
        command = [sys.executable, "-m", "vnflight.bridge"]
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    if (os.name == "nt" and sys.implementation.name == "cpython"
            and sys.prefix != sys.base_prefix):
        # CPython's Windows venv executable is a launcher. Use its own handoff
        # contract so Popen retains the actual runtime, while getpath preserves
        # the venv executable, prefixes and site-packages. Cleanup then cannot
        # strand a runtime child after killing only the launcher.
        command[0] = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    # Startup diagnostics remain in the log; routine successful HTTP polls
    # must not grow that file for the lifetime of an automatic bridge.
    command += ["--host", parsed.hostname, "--port", str(parsed.port), "--quiet"]
    runtime_dir = Path(data_dir).absolute() / "bridge"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    kwargs = dict(stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                  env=env, cwd=str(runtime_dir))
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    from .log_retention import note_owned_log, prune_owned_logs
    startup_log = runtime_dir / ("startup_" + identity + ".log")
    process = spawned = bridge_process = None
    try:
        with startup_log.open("ab") as output:
            note_owned_log(str(startup_log), handle=output)
            process = subprocess.Popen(command, stdout=output, **kwargs)
        prune_owned_logs(str(runtime_dir))
        from .process_ownership import capture_spawned_process
        spawned = capture_spawned_process(process)
        deadline = time.monotonic() + BRIDGE_READINESS_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                status = _probe_or_none(url, timeout=min(2, max(.1, deadline - time.monotonic())))
            except BridgeBusy:
                status = None  # Our own bridge may answer 503 while it starts.
            except CredentialError as exc:
                if private:
                    raise _PrivateBridgeStartupRetry(str(exc)) from exc
                raise
            if status is not None:
                if status["bridge_launch_id"] != identity:
                    error = _PrivateBridgeStartupRetry if private else CredentialError
                    raise error("Another bridge answered startup; its credentials were not replaced")
                if status.get("shim_protocol_version") != SHIM_PROTOCOL_VERSION:
                    raise CredentialError("Bridge shim protocol does not match this build; migrate all clients together")
                bridge_process = adopt_spawned_process(spawned, status.get('bridge_pid'))
                if bridge_process is None:
                    raise CredentialError('Bridge process identity changed during startup')
                return Credential("admin", binding, token), bridge_process, process
            if process.poll() is not None:
                error = _PrivateBridgeStartupRetry if private else CredentialError
                if _port_accepts_connections(url):
                    # Something holds the port but did not answer: a vnflight
                    # bridge still starting or busy, or another program.
                    parts = urlsplit(url)
                    raise error("Port {} on {} is held by a program that accepted the connection but did not "
                                "answer: a vnflight bridge that is still starting or busy, or another program. "
                                "Retry in a moment; if it persists, free the port or choose another with "
                                "--bridge http://127.0.0.1:<port>. Startup log: {}".format(
                                    parts.port, parts.hostname, startup_log))
                raise error("The new bridge exited before becoming ready; inspect the startup log: "
                            + str(startup_log))
            time.sleep(.2)
        raise CredentialError("Bridge did not become ready; inspect the startup log before retrying: " + str(startup_log))
    except BaseException as exc:
        # The retained Popen is authority even if census or log pruning failed.
        # A responding PID becomes authority only after exact spawn adoption;
        # never clean up a foreign responder or mask the original startup error.
        for record in (bridge_process, spawned):
            if record is not None:
                try:
                    terminate_owned_process(record)
                except Exception:
                    pass
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except Exception:
                    pass
        if isinstance(exc, _PrivateBridgeStartupRetry):
            # A retry creates a different incarnation. Never strand the one
            # already started, or treat a failed kill/census as proof of death.
            try:
                exc.cleanup_verified = process is not None and type(process.poll()) is int
            except Exception:
                pass
        raise


class SessionRuntime:
    def __init__(self, path, document, principal, resolved, data_dir):
        self.path = Path(path).absolute()
        self.document = document
        self.principal = Principal(principal)
        self.credentials = resolved
        self.data_dir = Path(data_dir).absolute()
        self.binding = CredentialBinding(document["bridge"]["url"], document["bridge"]["bridge_launch_id"])
        self.explicit_slot = None
        self._shim_tokens = {}
        self._check_document(document)

    def refresh(self):
        document = load_session(self.path)
        self._check_document(document)
        self.document = document
        return self.document

    def mutate(self, callback):
        def checked(document):
            self._check_document(document)
            callback(document)
            self._check_document(document)
        self.document = update_session(self.path, checked)
        return self.document

    def _check_document(self, document):
        if self.principal == Principal.AGENT and document['principal'] != 'agent':
            raise CredentialError("Session principal conflicts with this caller")
        if document['bridge'] != {'url': self.binding.bridge_url,
                                  'bridge_launch_id': self.binding.bridge_launch_id}:
            raise CredentialError("Session bridge binding changed")

    def selected(self, selector=None):
        document = self.refresh()
        if selector is None:
            document = self.reconcile_reservations(document)
        identity = _session_selection(document, selector)
        if selector is None:
            if identity is None:
                guidance = (_old_owned_session_guidance(self.data_dir, self.binding)
                            if self.principal == Principal.OPERATOR else "")
                raise CredentialError("No active reservation; launch a game or select a provisioned slot" + guidance)
        return identity, document["reservations"][identity]

    def reconcile_reservations(self, document=None, include_identity=None):
        """Retire local selection only with authenticated terminal evidence.

        Process and installation cleanup records survive reservation retirement.
        Missing, offline, unauthorized and still-pending replies prove nothing.
        """
        from .client import BridgeClient
        document = document if document is not None else self.refresh()
        if self.principal != Principal.OPERATOR:
            return document
        retired = {}
        obligations = {}
        for identity, record in document['reservations'].items():
            if (record['status'] != 'claimed' and identity != include_identity) or record['slot_id'] is None:
                continue
            credential = session_credentials(document, identity)['slot']
            client = BridgeClient(self.binding.bridge_url, credential=credential)
            code, result = client._request('GET', self.binding.bridge_url + '/reservations/'
                                           + quote(identity, safe=''), timeout=.5)
            if ((code == 200 and isinstance(result, dict)
                 and result.get('game_launch_id') == identity
                 and result.get('slot_id') == record['slot_id']
                 and result.get('state') in ('ended', 'cancelled', 'expired'))
                    or (code == 410 and isinstance(result, dict)
                        and result.get('error') == 'reservation_retired')):
                retired[identity] = record
                if isinstance(result.get('cleanup'), dict):
                    obligations[identity] = result['cleanup']
        if not retired:
            return document
        def reconcile(current):
            for identity, previous in retired.items():
                if current['reservations'].get(identity) == previous:
                    if previous.get('status') == 'claimed' or previous.get('was_claimed'):
                        current['reservations'][identity]['was_claimed'] = True
                    current['reservations'][identity]['status'] = 'ended'
                    obligation = obligations.get(identity)
                    if obligation and obligation.get('pending'):
                        current['reservations'][identity]['cleanup_pending'] = True
                        if obligation.get('observation'):
                            current['reservations'][identity]['exit_observation'] = obligation['observation']
        return self.mutate(reconcile)

    def client(self, role="slot", selector=None):
        from .client import BridgeClient
        if role == "slot":
            identity, _ = self.selected(selector)
            credential = session_credentials(self.document, identity).get("slot")
            explicit = self.explicit_slot
            if explicit is not None:
                if credential is None or explicit.binding != credential.binding:
                    raise CredentialError("Explicit slot credential conflicts with selection")
                credential = explicit
        else:
            credential = getattr(self.credentials, role)
        if credential is None:
            raise CredentialError("This session has no " + role + " authority")
        client = BridgeClient(self.binding.bridge_url, credential=credential)
        client.session_runtime = self
        return client

    def ensure_launcher(self):
        if self.credentials.launcher is not None:
            return self.credentials.launcher
        if self.principal == Principal.AGENT:
            raise CredentialError(
                "This delegated session can play and stop its provisioned game, "
                "but cannot launch another. Ask the operator for a session with launch authority.")
        admin = self.client("admin")
        code, result = admin._request("POST", self.binding.bridge_url + "/launchers", {})
        if code != 201:
            raise CredentialError("Could not provision launch authority")
        token = result["launcher_token"]
        # Another process may have provisioned this session while HTTP was in
        # flight. Its token already owns reservations; adopt it under the same
        # document lock instead of stranding those reservations.
        document = self.mutate(lambda document: document.update(
            launcher_token=document.get("launcher_token") or token))
        token = document["launcher_token"]
        from dataclasses import replace
        self.credentials = replace(self.credentials, launcher=Credential("launcher", self.binding, token))
        return self.credentials.launcher

    def reserve_game(self, game_id):
        """Persist intent and reserve before a launcher spawns its game."""
        self.ensure_launcher()
        self.prune_retired_history()
        launcher = self.client("launcher")
        identity, secret = secrets.token_hex(16), secrets.token_urlsafe(32)
        import hashlib
        shim_secret = secrets.token_urlsafe(32)
        shim_hash = hashlib.sha256(shim_secret.encode('utf-8')).hexdigest()
        previous = []
        def pending(document):
            previous.append(document["active_reservation"])
            document["reservations"][identity] = dict(game_id=game_id, slot_id=None, slot_token=secret,
                                                       shim_token_hash=shim_hash, status="pending")
            document["active_reservation"] = identity
        self.mutate(pending)
        def refused(document):
            document["reservations"][identity].update(status="cancelled")
            # A refused launch never became the selection: keep the earlier
            # game's state and story reachable.
            if (document["active_reservation"] == identity
                    and (previous[-1] is None or previous[-1] in document["reservations"])):
                document["active_reservation"] = previous[-1]
        body = dict(game_id=game_id, game_launch_id=identity, slot_token=secret, shim_token_hash=shim_hash)
        result = None
        for attempt in range(2):
            code, result = launcher._request("POST", self.binding.bridge_url + "/reservations", body)
            if code in (200, 201):
                break
            # A closing bridge refuses every create before it looks up the
            # identity; one an unconfirmed first try left pending dies with
            # it or expires unclaimed. The other refusals would have refused
            # the first try too (payload, launcher revocation also cancels
            # its pending rows) or come after the lookup, where an earlier
            # acceptance answers 200.
            definitive = (code in (400, 401, 403, 409) or (code == 503 and isinstance(result, dict)
                          and result.get("error") in ("reservation_capacity_exhausted", "slot_capacity_exhausted",
                                                      "bridge_closing")))
            if definitive:
                # No child or handshake exists. Keep the identity for
                # diagnosis without blocking the next launch.
                self.mutate(refused)
                raise CredentialError("Reservation refused: " + str((result or {}).get("error")))
            if code and code < 500:
                raise CredentialError("Reservation refused: " + str((result or {}).get("error")))
        else:
            raise CredentialError("Reservation acceptance is unconfirmed; saved launch identity retained, no game spawned")
        slot_id = result["slot_id"]
        self.mutate(lambda document: document["reservations"][identity].update(slot_id=slot_id))
        client = self.client(selector=identity)
        self._shim_tokens[identity] = shim_secret
        return identity, secret, client

    def shim_environment(self, identity, **options):
        """The launcher holds the shim secret only in memory; session files do not."""
        secret = self._shim_tokens.get(identity)
        if secret is None:
            raise CredentialError("Launch handoff is unavailable; cancel this intent and create a new launch")
        record = self.refresh()['reservations'][identity]
        return build_child_env(os.environ, kind='game', shim_token=secret,
            game_launch_id=identity, game_id=record['game_id'], bridge_url=self.binding.bridge_url, **options)

    def reservation_status(self, identity, *, deadline=None):
        client = self.client(selector=identity)
        return client._request("GET", self.binding.bridge_url + "/reservations/" + quote(identity, safe=""),
                               deadline=deadline)

    def prune_retired_history(self, *, keep=128, max_checks=8):
        """Forget old local credentials only after authenticated bridge retirement.

        A timeout, archive read error, or missing result is not retirement.
        Ownership records and the active selection always survive this sweep.
        """
        from .drag_history import remove_retired_drag_history
        removed = []
        try:
            # The operator may redirect the data root with a junction. Pin its
            # physical directory before any HTTP wait; child links remain
            # forbidden by the ledger remover. A retarget/replacement during
            # retirement cannot authorize deleting a different directory.
            history_root = self.data_dir.resolve(strict=True)
            root_info = history_root.stat()
            document = self.refresh()
            records = document["reservations"]
            recent = set(list(records)[-max(1, keep):])
            candidates = [
                (identity, record) for identity, record in records.items()
                if identity not in recent and identity != document["active_reservation"]
                and record_is_settled(record) and record_has_no_handoff(record)
            ]
            # Rows the bridge still holds (cleanup pending) answer "not
            # retired" on every pass; a fixed oldest-first window would let
            # them starve the rows behind them. Sample within the same bound,
            # still visiting the chosen rows oldest first.
            chosen = sorted(random.sample(range(len(candidates)), min(len(candidates), max(0, max_checks))))
            for identity, record in (candidates[index] for index in chosen):
                slotless = record["slot_id"] is None
                if slotless:
                    # Refused on the first reply, or a reserve-only intent
                    # stopped offline: no slot credential exists to ask with.
                    # The launcher that issued it can: a retired tombstone or
                    # an unknown identity both mean no slot was ever bound.
                    if self.credentials.launcher is None:
                        continue
                    client = self.client("launcher")
                else:
                    client = self.client(selector=identity)
                code, result = client._request(
                    "GET", self.binding.bridge_url + "/reservations/" + quote(identity, safe=""),
                    timeout=.25)
                if not isinstance(result, dict) or not (
                        (code == 410 and result.get("error") == "reservation_retired")
                        or (slotless and code == 403 and result.get("error") == "unknown_reservation")):
                    continue
                binding = (None if slotless else CredentialBinding(
                    self.binding.bridge_url, self.binding.bridge_launch_id, identity, record["slot_id"]))

                def retire(current):
                    # Another stop/launch may have updated the record while
                    # HTTP was in flight. Never discard its new cleanup work.
                    if (current["active_reservation"] == identity
                            or current["reservations"].get(identity) != record):
                        return
                    if self.data_dir.resolve(strict=True) != history_root:
                        return
                    current_root = history_root.lstat()
                    if (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                        return
                    # A slot-less row never had a drag history to remove.
                    if binding is None or remove_retired_drag_history(binding, history_root):
                        del current["reservations"][identity]
                self.mutate(retire)
                if identity not in self.document["reservations"]:
                    removed.append(identity)
            # Not by retired row: a dormant delegate may not have imported
            # the handoff yet when this operator's row settles.
            prune_cleanup_handoffs(history_root)
        except (CredentialError, OSError):
            # Maintenance cannot veto a launch. Retain evidence on any doubt.
            pass
        return removed


def open_session(*, bridge_url=None, session_file=None, principal=None, selector=None,
                 explicit_files=None, environment=None, create=False, allow_offline=False):
    from .lib import user_data_dir
    environment = dict(os.environ if environment is None else environment)
    principal = Principal(principal or environment.get("VNFLIGHT_PRINCIPAL", "operator"))
    if "VNFLIGHT_TOKEN" in environment:
        raise CredentialError("VNFLIGHT_TOKEN is retired; use a provisioned session")
    if principal == Principal.AGENT and "VNFLIGHT_ADMIN_TOKEN" in environment:
        raise CredentialError("Agents cannot receive administrator credentials")
    data_dir = Path(environment.get("VNFLIGHT_DATA_DIR") or user_data_dir()).absolute()
    provisioned = environment.get("VNFLIGHT_SESSION_ENVELOPE")
    if principal == Principal.AGENT:
        if not provisioned:
            raise CredentialError("Agent session requires a provisioned VNFLIGHT_SESSION_ENVELOPE")
        if session_file is not None and Path(session_file).resolve() != Path(provisioned).resolve():
            raise CredentialError("Agent session path must match its provisioned envelope")
        path = provisioned
    else:
        path = session_file or provisioned
    supplied = bool(path)
    document = load_session(path) if supplied else None
    if document is not None and principal == Principal.AGENT and document['principal'] != 'agent':
        raise CredentialError("Session principal conflicts with this caller")
    url = credential_bridge_url(bridge_url or (document["bridge"]["url"] if document else "http://127.0.0.1:8385"))
    if document is not None and url != document["bridge"]["url"]:
        raise CredentialError("Bridge target conflicts with the selected session")
    # Offline cleanup goes on without a silent bridge; nothing may start beside one.
    status = _probe_or_none(url) if allow_offline and supplied else probe_bridge(url)
    if status is None and create and principal == Principal.OPERATOR and not supplied:
        start_session_bridge(url, data_dir)
        status = _probe_or_none(url)
    if status is None and not (allow_offline and supplied):
        if principal == Principal.AGENT:
            raise BridgeOffline("Bridge unavailable. Ask the operator to restore the bridge for this session.")
        raise BridgeOffline("Bridge unavailable. Start it or launch a game; for an old owned game, select its --session-file to clean up")
    current = CredentialBinding(url, status["bridge_launch_id"]) if status else None
    if document is not None:
        binding = CredentialBinding(url, document["bridge"]["bridge_launch_id"])
        if current is not None and current != binding and not allow_offline:
            if principal == Principal.AGENT:
                raise CredentialError("Bridge instance changed. Ask the operator for a session on the current bridge.")
            raise CredentialError("Bridge instance changed; clean the old owned game with --session-file " + str(Path(path).absolute()))
    else:
        binding = current
        path = operator_session_path(data_dir, binding)
        if path.exists():
            document = load_session(path)
        elif create:
            document = update_session(path, lambda _: None, initial=new_session(binding))
        else:
            raise CredentialError("No session for this bridge instance; launch or provision a session, or select an old --session-file for cleanup"
                                  + _old_owned_session_guidance(data_dir, binding))
    if principal == Principal.AGENT and document['principal'] != 'agent':
        raise CredentialError("Session principal conflicts with this caller")
    identity = document["active_reservation"]
    if selector is not None:
        identity = _session_selection(document, selector)
    stored = session_credentials(document, identity)
    target = stored["slot"].binding if "slot" in stored else binding
    if principal == Principal.OPERATOR:
        admin_path = _operator_admin_path(data_dir, binding)
        if admin_path.exists():
            stored["admin"] = load_credential_file(admin_path)
    explicit = {role: load_credential_file(file) for role, file in (explicit_files or {}).items() if file}
    resolved = resolve_credentials(principal, target, explicit, environment, stored)
    runtime = SessionRuntime(path, document, principal, resolved, data_dir)
    runtime.explicit_slot = explicit.get("slot") or (resolved.slot if "VNFLIGHT_SLOT_CAPABILITY" in environment else None)
    return runtime


def delegate_session(runtime, selector, destination):
    if runtime.principal != Principal.OPERATOR:
        raise CredentialError("Delegation is an operator provisioning command")
    identity, record = runtime.selected(selector)
    runtime.client(selector=identity)  # Validates the usable bound capability.
    document = new_session(runtime.binding, Principal.AGENT)
    document["reservations"][identity] = {key: record[key] for key in ("game_id", "slot_id", "slot_token", "status")}
    document["active_reservation"] = identity
    destination = Path(destination).absolute()
    if destination == runtime.path:
        raise CredentialError("Delegation destination must differ from the owner session")
    occupied = CredentialError(
        "{} already holds an earlier session, so nothing was delegated. Pass a new "
        "--out-session-file for this delegation, or delete that file once the agent "
        "using it has stopped.".format(destination))
    def create(target):
        if target != new_session(runtime.binding, Principal.AGENT):
            raise occupied
        target.update(document)
    try:
        update_session(destination, create, initial=new_session(runtime.binding, Principal.AGENT))
    except SessionFormatError as exc:
        # An earlier delegation (often for a previous bridge) or another
        # principal's file: never overwritten, but say what to do.
        if "belongs to another" in str(exc):
            raise occupied from None
        raise
    return str(destination)


def create_private_runtime(port):
    from .client import BridgeClient
    from .lib import user_data_dir
    data_dir = user_data_dir()
    try:
        creator_process = read_owned_process(os.getpid())
    except (OSError, ValueError, RuntimeError):
        creator_process = None  # Unknown ownership retains this private root.
    prune_private_runtimes(data_dir)
    for attempt in range(3):
        url = "http://127.0.0.1:" + str(port)
        try:
            admin, process_record, process = start_session_bridge(
                url, data_dir, private=True, creator_process=creator_process)
            break
        except _PrivateBridgeStartupRetry as exc:
            if not exc.cleanup_verified or attempt == 2:
                raise
            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
                candidate.bind(("127.0.0.1", 0))
                port = candidate.getsockname()[1]
    runtime = None
    try:
        owner_client = BridgeClient(url, credential=admin)
        path = agent_session_path(data_dir, secrets.token_hex(24))
        document = new_session(admin.binding, Principal.AGENT)
        update_session(path, lambda _: None, initial=document)
        write_private_document(_bridge_owner_path(path), dict(version=1, bridge_url=url,
            bridge_launch_id=admin.binding.bridge_launch_id, process=process_record,
            creator_process=creator_process, private=True))
        environment = build_child_env(os.environ, kind="agent", data_dir=data_dir, session_file=path)
        runtime = open_session(session_file=path, principal="agent", environment=environment)
        code, minted = owner_client._request("POST", url + "/launchers", {})
        if code != 201:
            raise CredentialError("Private bridge launcher provisioning failed")
        runtime.mutate(lambda document: document.update(launcher_token=minted['launcher_token']))
        from dataclasses import replace
        runtime.credentials = replace(runtime.credentials,
            launcher=Credential('launcher', admin.binding, minted['launcher_token']))
        owner_client.session_runtime = runtime
        return runtime, owner_client, process, process_record
    except BaseException:
        # No runtime has escaped yet, so this bridge cannot own a game launch.
        if terminate_owned_process(process_record) and runtime is not None:
            cleanup_private_runtime(runtime, process_record)
        raise


def _paths_below_data_root(data_dir, *paths):
    """Resolve the configured root once, then reject links strictly below it."""
    from .credentials import is_path_link
    lexical = Path(data_dir).absolute()
    root = lexical.resolve()
    result = []
    for path in paths:
        try:
            relative = Path(path).absolute().relative_to(lexical)
        except ValueError:
            return None
        if '..' in relative.parts:
            return None
        target = root
        for part in relative.parts:
            target = target / part
            if is_path_link(target):
                return None
        result.append(target)
    return result


def cleanup_private_runtime(runtime, process_record):
    """Retire only this stopped private bridge's journals and dead credentials.

    Game/save storage is owned separately and is never removed here.
    """
    import shutil
    from .credentials import is_path_link
    launch_id = runtime.binding.bridge_launch_id
    if (not isinstance(launch_id, str) or len(launch_id) != 48
            or any(char not in '0123456789abcdef' for char in launch_id)):
        return False
    checked = _paths_below_data_root(runtime.data_dir, runtime.path, _bridge_owner_path(runtime.path),
                                    runtime.data_dir / 'bridge' / 'private' / launch_id)
    if checked is None:
        return False
    session_path, owner_path, storage = checked
    try:
        owner = json.loads(owner_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if (owner.get('private') is not True or owner.get('process') != process_record
            or owner.get('bridge_launch_id') != runtime.binding.bridge_launch_id
            or owned_process_state(process_record) != 'dead'):
        return False
    document = load_session(session_path)
    if not all(record_is_settled(record) and record_has_no_handoff(record)
               for record in document['reservations'].values()):
        return False
    root = Path(runtime.data_dir).resolve()
    allowed_sessions = agent_session_path(root, 'cleanup').parent
    if session_path.parent != allowed_sessions:
        return False
    if not retire_reader_checkpoints(session_path):
        return False
    # Refuse reparse points at any depth before recursive removal on Windows.
    pending = [storage] if storage.exists() else []
    while pending:
        for path in pending.pop().iterdir():
            if is_path_link(path):
                return False
            if path.is_dir():
                pending.append(path)
    if storage.exists():
        shutil.rmtree(storage)
    session_path.unlink(missing_ok=True)
    owner_path.unlink(missing_ok=True)
    prune_cleanup_handoffs(root)
    # Their guard locks too: each goes only while idle, recognized
    # and with its document gone, so a concurrent opener keeps its lock.
    for path in (session_path, owner_path):
        prune_session_lock(path)
    return True


def prune_private_runtimes(data_dir):
    """Retire orphans only after both creator and bridge are provably dead.

    A live MCP may still need its crashed bridge's journal or session. Explicit
    owner cleanup is separate; startup pruning never revokes that ownership.
    """
    from .credentials import is_path_link
    data_dir = Path(data_dir).resolve()
    directory = agent_session_path(data_dir, 'cleanup').parent
    if _paths_below_data_root(data_dir, directory) is None:
        return 0
    removed = 0
    for owner_path in directory.glob('*.bridge.json'):
        name = owner_path.name[:-len('.bridge.json')]
        if len(name) != 64 or any(char not in '0123456789abcdef' for char in name):
            continue
        path = owner_path.with_name(name + '.json')
        if is_path_link(owner_path) or is_path_link(path):
            continue
        try:
            owner = json.loads(owner_path.read_text(encoding='utf-8'))
            if not isinstance(owner, dict) or owner.get('private') is not True:
                continue
            if owned_process_state(owner.get('creator_process')) != 'dead':
                continue
            document = load_session(path)
            runtime = SessionRuntime(path, document, 'agent', None, data_dir)
            if cleanup_private_runtime(runtime, owner.get('process')):
                removed += 1
        except Exception:
            continue  # Unreadable or unresolved ownership stays for the operator.
    return removed


def _bridge_may_answer(binding):
    """False only when nothing listens there or another bridge does."""
    try:
        status = probe_bridge(binding.bridge_url)
    except CredentialError:  # Busy, or a reply that identifies nothing.
        return True
    return status is not None and status.get("bridge_launch_id") == binding.bridge_launch_id


def _reservation_terminal(code, response):
    """Terminal evidence from the authenticated, matching bridge only."""
    if not isinstance(response, dict):
        return False
    return ((code == 200 and response.get("state") in ("ended", "cancelled", "expired"))
            or (code == 410 and response.get("error") == "reservation_retired")
            or (code == 409 and response.get("error") == "reservation_identity_retired"))


# Once the bridge saw the game close its stream after quit (process_exiting
# frees its slot), the game is exiting on its own: give it this long from the
# quit before a force-stop or an "exit unconfirmed" verdict.
_EXITING_QUIT_WAIT_S = 10.0


class StopIncomplete(CredentialError):
    """A stop that could not finish, tagged with how far it got.

    ``signalled`` is False when nothing reached the game (no quit was
    admitted, no process was signalled): a plain refusal. True once a quit
    was sent or the owned process was terminated: the game has probably
    exited, but cleanup is unconfirmed and another stop finishes it.
    """

    def __init__(self, message, *, signalled, exited=False, record_unsaved=False):
        super().__init__(message)
        self.signalled = bool(signalled)
        # The bridge saw the game close its stream, its process was seen
        # dead, or its owned process was terminated: it has probably exited.
        self.exited = bool(signalled and exited)
        # The session file could not be updated (a full disk, a sharing
        # violation, a failed read): it may not record what this stop did.
        self.record_unsaved = bool(record_unsaved)


def stop_incomplete_result(exc, **fields):
    """The one stop result for a stop that raised.

    Used by the CLI stop, MCP stop (through the CLI receipt), launch's
    pre-stop and stop_owned_games. Before any signal it is a refusal; after
    quit or terminate it is unconfirmed, with ``cleanup_unconfirmed``.
    """
    from .action_outcome import refusal
    message = str(exc).rstrip(".")
    retry = "run stop again"
    if getattr(exc, "record_unsaved", False):
        # The retry must reach the same reservation through the same session
        # file, so name both where the caller gave them.
        fields = dict(fields, session_record_unsaved=True)
        target = fields.get("game_launch_id")
        retry = ("once the session file can be written, run stop again"
                 + (" for " + str(target) if target else "")
                 + (" with session file " + str(fields["session_file"]) if fields.get("session_file") else ""))
    if getattr(exc, "signalled", False):
        if getattr(exc, "record_unsaved", False):
            message += "; the session record may not show this stop"
        return dict(fields, ok=False, success=False, reason="stop_cleanup_unconfirmed",
                    cleanup_unconfirmed=True, outcome_unconfirmed=True, mutation_may_have_applied=True,
                    stop_phase="after_signal", game_exited=bool(getattr(exc, "exited", False)),
                    error=message + (". The game was told to stop and has probably exited; "
                                     + retry + " to finish its cleanup."
                                     if getattr(exc, "exited", False) else
                                     ". The game was told to stop but may still be running; "
                                     + retry + "."))
    return refusal("stop_refused", message + ". Nothing was sent to the game"
                   + ("; " + retry + "." if getattr(exc, "record_unsaved", False) else "."),
                   stop_phase="before_signal", **fields)


def stop_reservation(runtime, selector, *, quit_wait=2.0, release_install=True, warnings=None,
                     retained_raises=False):
    """Scoped quit or exact owned cleanup; a live-binding refusal vetoes force.

    Raises StopIncomplete, tagged with whether the game was signalled.
    With ``retained_raises`` (every caller that reports a stop result), a
    stop that signalled the game but kept its cleanup record raises it too:
    the same unconfirmed result as any other stop cut short after a signal.
    """
    progress = {"signalled": False, "exited": False, "retained": None}
    try:
        slot_id = _stop_reservation(runtime, selector, quit_wait=quit_wait, release_install=release_install,
                                    warnings=warnings, progress=progress)
    except StopIncomplete:
        raise
    except CredentialError as exc:
        raise StopIncomplete(str(exc), signalled=progress["signalled"],
                             exited=progress["exited"]) from exc
    except OSError as exc:
        # Whatever stop already did (a quit sent, a process terminated, a
        # slot freed) still happened; the result names what failed.
        tagged, cause, session_file = progress.get("os_error") or (None, None, False)
        if tagged is not exc:
            cause, session_file = "Stop could not finish", False
        raise StopIncomplete(cause + " (" + (exc.strerror or str(exc)) + ")",
                             signalled=progress["signalled"], exited=progress["exited"],
                             record_unsaved=session_file) from exc
    if retained_raises and progress["retained"] and progress["signalled"]:
        raise StopIncomplete(progress["retained"], signalled=True, exited=progress["exited"])
    return slot_id


def _session_io(progress, call, *args):
    """One session-file read or write inside stop, tagged when it fails."""
    try:
        return call(*args)
    except OSError as exc:
        progress["os_error"] = (exc, "The session file could not be updated", True)
        raise


def _classify_post_capture_reservation(runtime, identity, *, status_reader=None, retries=2):
    """Shared post-census reservation verifier for both launch and stop.

    Re-verifies bridge identity and reservation claim state after enumerating
    candidate children, retrying transient probe/503 hiccups while the caller
    still holds the parent handle. Returns ``(verdict, code, reply)`` with
    ``verdict`` in ``('unclaimed', 'claimed', 'uncertain')``.
    """
    for attempt in range(retries + 1):
        try:
            current = _probe_or_none(runtime.binding.bridge_url)
        except BridgeBusy:
            if attempt < retries:
                time.sleep(0.05)
                continue
            return "uncertain", 503, None
        if current is None:
            if attempt < retries:
                time.sleep(0.05)
                continue
            return "uncertain", 0, None
        if current.get("bridge_launch_id") != runtime.binding.bridge_launch_id:
            return "uncertain", 0, None
        code, reply = (
            status_reader()
            if status_reader is not None
            else runtime.reservation_status(identity)
        )
        if code == 200 and isinstance(reply, dict):
            if (
                reply.get("state") == "claimed"
                or reply.get("was_claimed") is True
                or reply.get("game_pid") is not None
            ):
                return "claimed", code, reply
            if (
                not reply.get("was_claimed")
                and reply.get("game_pid") is None
                and reply.get("state") in ("pending", "cancelled", "expired")
            ):
                return "unclaimed", code, reply
        if (
            _reservation_terminal(code, reply)
            and isinstance(reply, dict)
            and reply.get("was_claimed") is False
            and reply.get("game_pid") is None
        ):
            return "unclaimed", code, reply
        if (
            _reservation_terminal(code, reply)
            and isinstance(reply, dict)
            and (reply.get("was_claimed") is True or reply.get("game_pid") is not None)
        ):
            return "claimed", code, reply
        if attempt < retries and code not in (401, 403):
            time.sleep(0.05)
            continue
        return "uncertain", code, reply
    return "uncertain", 0, None


def _stop_reservation(runtime, selector, *, quit_wait, release_install, warnings, progress):
    from .lib import _remove_launch_file_if_owned
    identity, record = _session_io(progress, runtime.selected, selector)
    was_claimed = bool(record.get("was_claimed") or record["status"] == "claimed")
    known_unclaimed = False
    # Recorded before stop inspects any claim: a launch still preparing this
    # reservation checks it when it records its resources and again when it
    # admits its spawn, so a stop that finds no claim yet still wins, even
    # one issued before the claim exists.
    _session_io(
        progress,
        runtime.mutate,
        lambda document: document['reservations'][identity].update(
            {"stop_requested": True, **({"was_claimed": True} if was_claimed else {})}
        ),
    )
    cleanup_problem = None
    # Read-only exit evidence is not process-kill authority. In particular an
    # operator can hold a provisioned slot without owning its process.
    exit_observation = record.get('exit_observation')
    owned = record.get("process")
    launched_children = list(record.get("launched_children") or [])
    raw_provisional_children = list(record.get("provisional_children") or [])
    confirmed_dead_children = set()
    provisional_children = []
    for cand in raw_provisional_children:
        cand_state = owned_process_state(cand)
        if cand_state == "dead" or (
            record["status"] in ("ended", "cancelled", "expired") and cand_state == "mismatch"
        ):
            confirmed_dead_children.add((cand["pid"], cand["created_at"]))
        else:
            provisional_children.append(cand)
    had_dead_provisional = bool(raw_provisional_children) and not provisional_children
    census_unresolved = False
    def retain_cleanup(reason, *, reservation_released=True):
        progress["retained"] = reason
        def pending(document):
            saved = document['reservations'][identity]
            saved['cleanup_pending'] = True
            if was_claimed or saved.get('status') == 'claimed':
                saved['was_claimed'] = True
                saved.pop('provisional_children', None)
            elif known_unclaimed and reservation_released and 'was_claimed' not in saved:
                saved['was_claimed'] = False
            if reservation_released:
                saved['status'] = 'ended'
            if exit_observation is not None:
                saved['exit_observation'] = exit_observation
            if launched_children:
                existing = list(saved.get('launched_children') or [])
                unresolved = [
                    child for child in (launched_children + existing)
                    if (child['pid'], child['created_at']) not in confirmed_dead_children
                ]
                merged = []
                seen_keys = set()
                for child in unresolved + launched_children + existing:
                    key = (child['pid'], child['created_at'])
                    if key not in seen_keys:
                        seen_keys.add(key)
                        merged.append(dict(child))
                saved['launched_children'] = merged[:32]
            if not (was_claimed or saved.get('was_claimed') or saved.get('status') == 'claimed'):
                committed_keys = {(c['pid'], c['created_at']) for c in (saved.get('launched_children') or [])}
                existing_prov = list(saved.get('provisional_children') or [])
                merged_prov = []
                seen_prov = set()
                for child in provisional_children + existing_prov:
                    key = (child['pid'], child['created_at'])
                    if key not in committed_keys and key not in confirmed_dead_children and key not in seen_prov:
                        seen_prov.add(key)
                        merged_prov.append(dict(child))
                if merged_prov:
                    saved['provisional_children'] = merged_prov[:32]
                else:
                    saved.pop('provisional_children', None)
        _session_io(progress, runtime.mutate, pending)
        message = (('Reservation released. ' if reservation_released else 'Reservation retained. ') + reason + ' The session ownership record '
                   'was retained. Any remaining installation claim still blocks another '
                   "launch. Retry stop when process-exit evidence or the bridge's cleanup "
                   'result is available; an offline session without either cannot confirm cleanup.')
        if warnings is not None:
            warnings.append(message)
        else:
            from .diagnostics import diagnostic
            diagnostic(message)
        return record['slot_id']
    process_state = owned_process_state(owned) if owned else None
    status = _probe_or_none(runtime.binding.bridge_url)
    matching = status is not None and status["bridge_launch_id"] == runtime.binding.bridge_launch_id
    terminal = record["status"] in ("ended", "cancelled", "expired")
    if (not matching and record["slot_id"] is None and not owned
            and not record.get("launch_file") and record["status"] == "pending"):
        # A reserve-only intent cannot have reached the spawn phase: that
        # phase requires a durably recorded slot and credentials first.
        terminal = True
    if matching and record["slot_id"] is None and not terminal:
        launcher = runtime.client("launcher")
        code, pending = launcher._request("GET", runtime.binding.bridge_url + "/reservations/" + quote(identity, safe=""))
        if code == 403 and isinstance(pending, dict) and pending.get("error") == "unknown_reservation":
            if not record.get('shim_token_hash'):
                raise CredentialError('Pending launch predates separate shim credentials; keep its session for explicit cleanup.')
            # The saved intent may never have reached the bridge. Replay only its
            # original payload: create authenticates the launcher and is idempotent
            # if a delayed first request arrives. Cleanup below ends it without spawn.
            code, pending = launcher._request("POST", runtime.binding.bridge_url + "/reservations", {
                "game_id": record["game_id"], "game_launch_id": identity,
                "slot_token": record["slot_token"], "shim_token_hash": record["shim_token_hash"]})
            if code == 201:
                code = 200
        closing = code == 503 and isinstance(pending, dict) and pending.get("error") == "bridge_closing"
        if closing or _reservation_terminal(code, pending):
            # Closing: unknown to a bridge that admits no new reservation, so
            # no slot was ever bound and the intent is over.
            terminal = True
        elif code != 200:
            raise CredentialError("Pending reservation is unresolved; retain its session and retry cleanup")
        else:
            _session_io(progress, runtime.mutate, lambda document: document["reservations"][identity].update(
                slot_id=pending["slot_id"]))
            identity, record = _session_io(progress, runtime.selected, identity)
    live_status = None
    exiting_since = None  # When the quit the bridge saw the game obey was sent.
    shared = None
    shared_exit_verified = False
    shared_abandoned = None
    handoff_imported = False
    slot_client = runtime.client(selector=identity) if record["slot_id"] is not None else None

    # The one place that decides "the bridge holds a cleanup obligation":
    # every status read goes through read_status, claimed or terminal, and
    # a pending obligation seen there must be verified by the bridge before
    # this stop can report clean success (a peer may have retained it
    # before or after freeing the slot).
    pending_seen = False
    pending_census = None
    blockers = {}

    def read_status(*, before_decision=True, deadline=None):
        nonlocal shared, record, exit_observation, pending_seen, was_claimed
        code, reply = (runtime.reservation_status(identity) if deadline is None else
                       runtime.reservation_status(identity, deadline=deadline))
        if code == 200 and isinstance(reply, dict) and (
            reply.get('state') == 'claimed'
            or reply.get('was_claimed') is True
            or reply.get('game_pid') is not None
        ):
            was_claimed = True
        cleanup = reply.get('cleanup') if isinstance(reply, dict) else None
        if isinstance(cleanup, dict) and cleanup.get('pending'):
            pending_seen = True
            shared = cleanup
            if before_decision:
                # Exit evidence for the cleanup decision below; once that is
                # made, a later reply only adds the obligation to verify.
                record = dict(record, cleanup_pending=True)
                exit_observation = exit_observation or cleanup.get('observation')
        return code, reply
    if matching and slot_client is not None:
        code, live_status = read_status()
        shared = live_status.get('cleanup') if isinstance(live_status, dict) else None
        if _reservation_terminal(code, live_status):
            terminal = True
            if shared and shared.get('pending') and not owned:
                verify_code, verified = slot_client._request('POST', runtime.binding.bridge_url + '/reservations/'
                    + quote(identity, safe='') + '/cleanup', {'operation': 'verify'})
                if verify_code == 200 and isinstance(verified.get('cleanup'), dict):
                    shared = verified['cleanup']
            # An operator abandonment clears the obligation, not proof that the
            # game exited. Preserve that distinction in the delegated row.
            shared_abandoned = (shared.get('abandoned') if shared
                                and shared.get('pending') is False else None)
            # Verification uses the bridge's captured observation or the death
            # of its recorded PID. Never adopt a later process with that PID.
            shared_exit_verified = bool(shared and shared.get('pending') is False
                                        and not shared.get('abandoned'))
            if shared and shared.get('pending') is False:
                pending_seen = False  # Verified or abandoned just now.
        elif code in (401, 403) and process_state != "dead":
            recheck = _probe_or_none(runtime.binding.bridge_url)
            if recheck is None or recheck["bridge_launch_id"] == runtime.binding.bridge_launch_id:
                raise CredentialError("Stop refused by the live binding; no local signal sent")
            matching = False
        elif code == 200:
            terminal = _reservation_terminal(code, live_status)
        elif process_state != "dead":
            raise CredentialError("Reservation state is unresolved; retain the session and retry stop")
        # Poll before choosing the claimed-game path. A store launch can
        # register during this grace period and must then receive quit.
        if (matching and not terminal and code == 200 and release_install
                and record.get("launch_file") and not owned and not launched_children
                and live_status.get("state") == "pending" and not live_status.get("game_pid")
                and not pending_seen):
            from .launch_execution import stopped_plan_cleanup_uncertain
            deadline = time.monotonic() + 3.0
            for attempt in range(12):
                blockers.clear()
                try:
                    pending_census = stopped_plan_cleanup_uncertain(runtime, identity, blockers=blockers)
                except (CredentialError, OSError):
                    pending_census = True
                    break
                if not pending_census or attempt == 11 or deadline - time.monotonic() <= .25:
                    break
                logging.getLogger(__name__).debug("Stop awaiting installation census: %s", blockers)
                time.sleep(.25)
                code, fresh = read_status(deadline=deadline)
                if _reservation_terminal(code, fresh):
                    raise CredentialError("Reservation changed during stop; retain the session and retry stop")
                if code != 200:
                    # No observation. Recheck the census and the reservation
                    # through normal cleanup before attempting a release.
                    pending_census = None
                    blockers.clear()
                    break
                live_status = fresh
                if fresh.get("state") != "pending" or fresh.get("game_pid") or pending_seen:
                    pending_census = None
                    blockers.clear()
                    break
        def handle_claimed_status(claimed_status):
            nonlocal owned, process_state, terminal, matching, cleanup_problem, exiting_since, was_claimed
            was_claimed = True
            provisional_children.clear()
            if not record.get("was_claimed") or record.get("provisional_children"):
                _session_io(
                    progress,
                    runtime.mutate,
                    lambda doc: (
                        doc['reservations'][identity].update(was_claimed=True),
                        doc['reservations'][identity].pop('provisional_children', None),
                    ),
                )
            registered_pid = claimed_status.get('game_pid')
            if record.get('launch_resources') and registered_pid is None and process_state != 'dead':
                cleanup_problem = 'Registered game identity is uncertain; no local signal was sent.'
            if (record.get('launch_resources') and registered_pid is not None
                    and (not owned or owned['pid'] != registered_pid)):
                from .launch_execution import confirm_plan_process, registered_plan_process
                try:
                    registered, registered_state = registered_plan_process(runtime, identity, claimed_status)
                    if registered_state != 'dead':
                        _session_io(progress, runtime.mutate, lambda doc: doc['reservations'][identity].update(
                            process=registered, was_claimed=True))
                        confirm_plan_process(runtime, identity, registered)
                        _session_io(progress, runtime.mutate, lambda doc: doc['reservations'][identity].update(
                            process=registered, status='claimed', was_claimed=True))
                    owned, process_state = registered, registered_state
                    if process_state == 'dead':
                        terminal = True
                except CredentialError as exc:
                    # Keep the refusal's own remedy (an older bridge, another launch).
                    cleanup_problem = str(exc).rstrip('.') + '; no local signal was sent.'
                except OSError:
                    cleanup_problem = 'Registered game identity is uncertain; no local signal was sent.'
            progress["signalled"] = True  # It may reach the game even without an answer.
            # The bridge accepting the quit is not the game exiting: only a
            # closed stream, a terminated or dead process, or an observed
            # exit below sets ``exited``.
            quit_submission = slot_client._send_command("quit", timeout=3)
            quit_response = getattr(quit_submission, "response", None)
            if isinstance(quit_response, dict) and (quit_response.get("mutation_may_have_applied") is False
                                                    or quit_response.get("not_applied") is True):
                # The bridge said the quit was not applied (busy, conflict,
                # cancelled before submission): nothing reached the game.
                progress["signalled"] = False
            if slot_client.last_http_status in (401, 403):
                progress["signalled"] = False  # The bridge refused it: nothing reached the game.
                recheck = _probe_or_none(runtime.binding.bridge_url)
                if recheck is None or recheck["bridge_launch_id"] == runtime.binding.bridge_launch_id:
                    raise CredentialError("Quit refused by the live binding; no local signal sent")
                matching = False
            if matching:
                quit_at = time.monotonic()
                deadline = quit_at + quit_wait
                while time.monotonic() < deadline:
                    if owned and owned_process_state(owned) == "dead":
                        break
                    end_code, end_status = read_status()
                    if _reservation_terminal(end_code, end_status):
                        # The bridge saw the game close its stream after this
                        # quit (process_exiting frees the slot): it is exiting
                        # by itself, so do not force or doubt it after 2 s.
                        terminal = True
                        progress["exited"] = True  # The bridge saw the game close its stream.
                        if quit_wait > 0 and exiting_since is None:
                            exiting_since = quit_at
                            deadline = max(deadline, quit_at + _EXITING_QUIT_WAIT_S)
                        if not owned:
                            break
                    time.sleep(.1)

        if matching and not terminal and code == 200 and live_status["state"] == "claimed":
            handle_claimed_status(live_status)
    if owned and terminal and process_state == "mismatch":
        # The reservation is authoritatively ended. Retire stale cleanup metadata
        # without signalling the process that no longer matches it.
        owned = None
    gone_before_stop = bool(owned) and owned_process_state(owned) == 'dead'
    if owned and process_state == 'unknown':
        cleanup_problem = 'Owned process identity is unavailable; no local signal was sent.'
    if (not cleanup_problem and not matching and terminal and not owned and record.get('cleanup_pending')
            and not shared_exit_verified and not shared_abandoned and record["slot_id"] is not None):
        # The bridge that held an operator's abandonment audit is gone; a
        # verified offline handoff carries the same audit.
        shared_abandoned = read_cleanup_handoff(runtime, identity, record, warnings)
        handoff_imported = bool(shared_abandoned)
    is_claimed = (
        was_claimed
        or bool(record.get("was_claimed"))
        or record["status"] == "claimed"
        or (
            isinstance(live_status, dict)
            and (
                live_status.get("state") == "claimed"
                or live_status.get("was_claimed") is True
                or live_status.get("game_pid") is not None
            )
        )
    )
    known_unclaimed = (
        not is_claimed
        and (
            record["slot_id"] is None
            or record.get("was_claimed") is False
            or (
                matching
                and isinstance(live_status, dict)
                and (
                    live_status.get("was_claimed") is False
                    or (
                        not live_status.get("was_claimed")
                        and live_status.get("game_pid") is None
                        and live_status.get("state") in ("pending", "cancelled", "expired")
                    )
                )
            )
        )
    )
    if is_claimed and provisional_children:
        provisional_children.clear()
        from .launch_execution import clear_provisional_children
        try:
            _session_io(progress, clear_provisional_children, runtime, identity)
        except (CredentialError, OSError, ValueError):
            pass
    elif known_unclaimed and provisional_children:
        for cand in provisional_children:
            if not any(cand['pid'] == old['pid'] and cand['created_at'] == old['created_at']
                       for old in launched_children):
                launched_children.append(cand)
        from .launch_execution import record_plan_children
        try:
            _session_io(progress, record_plan_children, runtime, identity, provisional_children)
        except (CredentialError, OSError, ValueError):
            pass
        provisional_children.clear()
    elif provisional_children and not cleanup_problem:
        cleanup_problem = (
            'Reservation state is unresolved; provisional child processes retained for verification on retry.'
        )

    unclaimed_launcher_chain = (
        not cleanup_problem
        and known_unclaimed
        and (
            record["status"] == "pending"
            or bool(
                (record.get("cleanup_pending") or bool(provisional_children))
                and (
                    launched_children
                    or (owned is not None and owned is record.get("process") and process_state == "alive")
                )
            )
        )
    )
    running_launcher = (
        unclaimed_launcher_chain
        and owned is not None
        and owned is record.get("process")
        and process_state == "alive"
    )

    permanently_unclaimed = (
        not is_claimed
        and (
            record["slot_id"] is None
            or record.get("was_claimed") is False
            or (
                matching
                and terminal
                and isinstance(live_status, dict)
                and not live_status.get("was_claimed")
                and live_status.get("game_pid") is None
            )
        )
    )

    def collect_unclaimed_descendants(parent, *, handle_held, is_root=False):
        """Capture provisional children, re-verify reservation status, and commit or stage."""
        nonlocal live_status, terminal, matching, cleanup_problem, was_claimed
        nonlocal is_claimed, known_unclaimed, permanently_unclaimed
        nonlocal unclaimed_launcher_chain, running_launcher, census_unresolved
        from .launch_execution import (
            clear_provisional_children,
            record_launcher_children,
            record_plan_children,
            stage_provisional_children,
        )
        from .process_ownership import capture_launched_children
        try:
            if is_root:
                provisional = record_launcher_children(
                    runtime, identity, parent, handle_held=handle_held
                )
            else:
                provisional = capture_launched_children(parent, handle_held=handle_held)
        except (CredentialError, OSError, ValueError):
            provisional = []
        new_candidates = [
            child for child in provisional
            if not any(child['pid'] == old['pid'] and child['created_at'] == old['created_at']
                       for old in launched_children)
        ]
        resolved_verdict = None
        try:
            if not permanently_unclaimed:
                if slot_client is None:
                    verdict, v_code, v_status = 'uncertain', 0, None
                else:
                    verdict, v_code, v_status = _classify_post_capture_reservation(
                        runtime,
                        identity,
                        status_reader=lambda: read_status(before_decision=False),
                        retries=2,
                    )
                if verdict == 'claimed':
                    resolved_verdict = 'claimed'
                    live_status = v_status
                    was_claimed = True
                    is_claimed = True
                    known_unclaimed = False
                    unclaimed_launcher_chain = False
                    running_launcher = False
                    provisional_children.clear()
                    if _reservation_terminal(v_code, v_status):
                        terminal = True
                        try:
                            _session_io(
                                progress,
                                runtime.mutate,
                                lambda doc: (
                                    doc['reservations'][identity].update(was_claimed=True),
                                    doc['reservations'][identity].pop('provisional_children', None),
                                ),
                            )
                        except (CredentialError, OSError, ValueError):
                            pass
                    elif isinstance(v_status, dict) and v_status.get('state') == 'claimed':
                        handle_claimed_status(v_status)
                    else:
                        try:
                            _session_io(progress, clear_provisional_children, runtime, identity)
                        except (CredentialError, OSError, ValueError):
                            pass
                    return 'claimed'
                if verdict != 'unclaimed':
                    if v_code == 0:
                        matching = False
                    return 'uncertain'
                live_status = v_status
                if _reservation_terminal(v_code, v_status):
                    terminal = True
                    permanently_unclaimed = True
            resolved_verdict = 'unclaimed'
        finally:
            if resolved_verdict is None:
                census_unresolved = True
                unclaimed_launcher_chain = False
                running_launcher = False
                for cand in new_candidates:
                    if not any(cand['pid'] == old['pid'] and cand['created_at'] == old['created_at']
                               for old in provisional_children):
                        provisional_children.append(cand)
                if new_candidates:
                    try:
                        _session_io(progress, stage_provisional_children, runtime, identity, new_candidates)
                    except (CredentialError, OSError, ValueError):
                        pass
                cleanup_problem = (
                    cleanup_problem
                    or 'Reservation state could not be confirmed after process census; retain the session and retry stop.'
                )
        to_commit = list(provisional_children) + [
            cand for cand in new_candidates
            if not any(cand['pid'] == old['pid'] and cand['created_at'] == old['created_at']
                       for old in provisional_children)
        ]
        provisional_children.clear()
        added_now = [
            cand for cand in to_commit
            if not any(cand['pid'] == old['pid'] and cand['created_at'] == old['created_at']
                       for old in launched_children)
        ]
        if added_now:
            launched_children.extend(added_now)
        if to_commit:
            try:
                _session_io(progress, record_plan_children, runtime, identity, to_commit)
            except (CredentialError, OSError, ValueError):
                pass
        return 'unclaimed'

    if cleanup_problem:
        pass  # Still release the authenticated reservation; retain every cleanup record.
    elif owned or launched_children:
        try:
            outcomes = []
            signalled_identities = set()
            child_index = 0

            def reconcile_late_claim_target():
                nonlocal cleanup_problem
                if cleanup_problem:
                    return
                if owned and (owned["pid"], owned["created_at"]) not in signalled_identities:
                    if not any(
                        c["pid"] == owned["pid"] and c["created_at"] == owned["created_at"]
                        for c in launched_children[child_index:]
                    ):
                        progress["signalled"] = True
                        signalled_identities.add((owned["pid"], owned["created_at"]))
                        outcomes.append(terminate_owned_process(owned))
                elif isinstance(live_status, dict):
                    reg_pid = live_status.get("game_pid")
                    if reg_pid is not None and not terminal:
                        already_covered = any(p == reg_pid for p, _ in signalled_identities) or any(
                            c["pid"] == reg_pid for c in launched_children[child_index:]
                        )
                        if not already_covered:
                            from .process_ownership import pid_state
                            if pid_state(reg_pid) != "dead":
                                cleanup_problem = (
                                    "Native quit is unconfirmed; this session has no verified process identity for force-stop."
                                )

            # The engine a launcher started is this launch's too: each exact
            # identity recorded at launch is checked again before its signal.
            if owned:
                root_owned = owned
                with (held_owned_process(root_owned) if running_launcher else nullcontext(False)) as pinned:
                    root_verdict = 'unclaimed'
                     # Freeze a Linux launcher before listing its children.
                     # Registered games keep their own children.
                    if running_launcher:
                        root_verdict = collect_unclaimed_descendants(
                            root_owned, handle_held=False, is_root=True
                        )
                    if not cleanup_problem and root_verdict != 'uncertain' and owned:
                        progress["signalled"] = True
                        signalled_identities.add((owned["pid"], owned["created_at"]))
                        first = terminate_owned_process(owned)
                        outcomes.append(first)
                        if pinned and first and unclaimed_launcher_chain and owned is root_owned:
                            # The launcher could start the engine between the census
                            # above and its own end. Ended now, it starts nothing
                            # more, and the held PID still names only it: one more
                            # provisional census validated against reservation status.
                            post_verdict = collect_unclaimed_descendants(
                                root_owned, handle_held=True, is_root=True
                            )
                            if post_verdict == 'claimed':
                                reconcile_late_claim_target()
            while child_index < len(launched_children) and not cleanup_problem:
                child = launched_children[child_index]
                child_index += 1
                if (child["pid"], child["created_at"]) in signalled_identities:
                    continue
                # Pin and recheck each verified live intermediate in an
                # unclaimed launcher chain independently of whether the root
                # launcher is still running.
                with (held_owned_process(child) if unclaimed_launcher_chain else nullcontext(False)) as child_pinned:
                    child_verdict = 'unclaimed'
                    if unclaimed_launcher_chain:
                        child_verdict = collect_unclaimed_descendants(
                            child, handle_held=bool(child_pinned)
                        )
                    if cleanup_problem or child_verdict == 'uncertain':
                        break
                    if child_verdict == 'claimed':
                        reconcile_late_claim_target()
                    if cleanup_problem:
                        break
                    if (child["pid"], child["created_at"]) not in signalled_identities:
                        progress["signalled"] = True
                        signalled_identities.add((child["pid"], child["created_at"]))
                        child_outcome = terminate_owned_process(child)
                        if child_outcome:
                            confirmed_dead_children.add((child["pid"], child["created_at"]))
                        outcomes.append(child_outcome)
                    else:
                        child_outcome = True
                    if child_pinned and child_outcome and unclaimed_launcher_chain:
                        post_child_verdict = collect_unclaimed_descendants(child, handle_held=True)
                        if post_child_verdict == 'claimed':
                            reconcile_late_claim_target()
            terminated = bool(outcomes) and all(outcomes)
        except OSError as exc:
            progress["os_error"] = (exc, "The game process could not be terminated", False)
            raise
        if cleanup_problem:
            progress["exited"] = False
        elif not terminated:
            progress["exited"] = False
            cleanup_problem = 'Owned process exit is unconfirmed; the game may still be running.'
        else:
            progress["exited"] = True
            process_state = "dead"
    elif not terminal or (record.get('cleanup_pending') and not shared_exit_verified and not shared_abandoned):
        # Delegation grants a native quit but never local process-kill authority.
        pid = live_status.get("game_pid") if isinstance(live_status, dict) else None
        if isinstance(live_status, dict):
            exit_observation = exit_observation or live_status.get('game_process')
        def exited(check):
            # A game the bridge saw exiting after our quit gets its time.
            end = (exiting_since + _EXITING_QUIT_WAIT_S) if exiting_since is not None else 0.0
            while not check() and time.monotonic() < end:
                time.sleep(.1)
            return check()
        if exit_observation is not None:
            if not exited(lambda: owned_process_state(exit_observation) in ('dead', 'mismatch')):
                cleanup_problem = 'Native quit and observed process exit are unconfirmed; no local signal was sent.'
            else:
                progress["exited"] = True
        elif pid:
            from .process_ownership import pid_state
            if not exited(lambda: pid_state(pid) == 'dead'):
                cleanup_problem = 'Native quit is unconfirmed; this session has no verified process identity for force-stop.'
            else:
                progress["exited"] = True
        elif record.get('cleanup_pending'):
            from .launch_execution import check_plan_cleanup
            if had_dead_provisional and not (record.get('launch_resources') or {}).get('claim'):
                exit_confirmed = True
            else:
                try:
                    exit_confirmed = check_plan_cleanup(runtime, identity)
                except (CredentialError, OSError):
                    exit_confirmed = False
            if not exit_confirmed:
                cleanup_problem = 'Process exit is unconfirmed; no local signal was sent.'
        elif not matching:
            from .launch_execution import check_plan_cleanup
            if not (had_dead_provisional and not (record.get('launch_resources') or {}).get('claim')) and not check_plan_cleanup(runtime, identity):
                raise CredentialError("No proven-dead launch claim or owned process record for offline cleanup")
    # Recheck before freeing: never send control to a replacement bridge.
    try:
        current = _probe_patiently(runtime.binding.bridge_url)
    except BridgeBusy:
        current = None
        if not (provisional_children or census_unresolved or cleanup_problem):
            raise
    matching = current is not None and current["bridge_launch_id"] == runtime.binding.bridge_launch_id
    reservation_released = terminal
    # An obligation the bridge cannot observe: this client's own claim
    # census. The same client releases it once that census proves the exit.
    installation_basis = bool(shared and shared.get('pending') and shared.get('basis') == 'installation')
    retain_body = {'operation': 'retain'}
    if not cleanup_problem and release_install and matching and slot_client is not None:
        # Decide the installation's cleanup before the release below; the
        # bridge must keep the obligation if the game may outlive it.
        from .launch_execution import stopped_plan_cleanup_uncertain
        try:
            uncertain = (pending_census if pending_census is not None else
                         stopped_plan_cleanup_uncertain(runtime, identity, stopped_process=owned,
                                                        blockers=blockers, gone_before_stop=gone_before_stop))
        except (CredentialError, OSError):
            uncertain = True
        if uncertain:
            cleanup_problem = 'Installation cleanup is unconfirmed; the game may still be running.'
            if blockers:
                cleanup_problem += " Installation census: " + ", ".join(
                    "{}={}".format(k, v) for k, v in sorted(blockers.items())) + "."
            # The census still finds a game process: never "has probably exited".
            progress["exited"] = False
            retain_body = {'operation': 'retain', 'basis': 'installation'}
    if provisional_children or census_unresolved:
        # Unresolved provisional children or an unverified live-launcher census
        # await authoritative claim-vs-unclaimed disambiguation on the next stop;
        # keep an active reservation open rather than publishing a premature
        # pid-less obligation or freeing the slot.
        if terminal and matching and slot_client is not None:
            basis_body = (
                {'operation': 'retain', 'basis': 'installation'}
                if not is_claimed
                else {'operation': 'retain'}
            )
            slot_client._request(
                'POST',
                runtime.binding.bridge_url + '/reservations/' + quote(identity, safe='') + '/cleanup',
                basis_body,
            )
        retain_cleanup(
            cleanup_problem
            or 'Reservation state is unresolved; provisional child processes retained for verification on retry.',
            reservation_released=terminal,
        )
        raise CredentialError(
            'Reservation state could not be confirmed after process census; reservation and provisional cleanup record retained'
        )
    # Publish the obligation BEFORE releasing the reservation, so another
    # client cannot observe an empty bridge in between those operations.
    if cleanup_problem and matching and slot_client is not None:
        code, shared = slot_client._request('POST', runtime.binding.bridge_url + '/reservations/'
            + quote(identity, safe='') + '/cleanup', retain_body)
        if code != 200:
            if _reservation_terminal(code, shared):
                return retain_cleanup(cleanup_problem, reservation_released=True)
            retain_cleanup(cleanup_problem, reservation_released=terminal)
            raise CredentialError('Could not record shared cleanup obligation; '
                                  + ('reservation already ended' if terminal else 'reservation retained'))
        pending_seen = True
        retained = shared.get('cleanup') if isinstance(shared, dict) else None
        installation_basis = installation_basis or (
            isinstance(retained, dict) and retained.get('basis') == 'installation')
    if matching and slot_client is not None:
        free_tried = False
        for attempt in range(4):
            # A background journal retry may already have retired this exact
            # reservation. Never retry against a slot number without its token.
            code, final = read_status(before_decision=False)
            if _reservation_terminal(code, final):
                reservation_released = True
                break
            if code != 200:
                unanswered = not isinstance(code, int) or code == 0 or code >= 500
                if unanswered and attempt < 3 and _bridge_may_answer(runtime.binding):
                    time.sleep(.1 * (2 ** attempt))
                    continue
                if (free_tried or process_state != "dead"
                        or (unanswered and _bridge_may_answer(runtime.binding))):
                    raise CredentialError("Could not confirm ended reservation; record retained")
                break
            if (final.get("state") == "claimed" and isinstance(live_status, dict)
                    and live_status.get("state") == "pending"):
                if not record.get("was_claimed"):
                    _session_io(progress, runtime.mutate,
                                lambda doc: doc['reservations'][identity].update(was_claimed=True))
                raise CredentialError("Game registered just before release; reservation retained. Retry stop.")
            free_tried = True
            ok, response = slot_client.free_slot(record["slot_id"])
            if ok:
                reservation_released = True
                break
            # An automatic free can retire the reservation after the status
            # read above. A failed free alone proves nothing: reconcile only
            # against this launch's authenticated terminal record.
            end_code, end_status = read_status(before_decision=False)
            if _reservation_terminal(end_code, end_status):
                reservation_released = True
                break
            if response.get("error_class") != "retry" or attempt == 3:
                raise CredentialError("Process cleanup finished but reservation free is unconfirmed; record retained")
            time.sleep(.1 * (2 ** attempt))
    if cleanup_problem:
        if not reservation_released:
            raise CredentialError('Reservation release and process cleanup are unconfirmed; record retained')
        return retain_cleanup(cleanup_problem)
    launch = record.get("launch_file")
    if launch:
        _remove_launch_file_if_owned(launch["path"], runtime.binding.bridge_url,
                                     token_hash=record.get("shim_token_hash"))
        if Path(launch["path"]).exists():
            # A replacement owner's file is not ours to remove; check its identity.
            try:
                document = json.loads(Path(launch["path"]).read_text(encoding="utf-8"))
                if not isinstance(document, dict):
                    raise ValueError()
            except (OSError, ValueError):
                raise CredentialError("Launch handshake cannot be read; cleanup record retained") from None
            if document.get("launch_id") == identity:
                raise CredentialError("Owned launch-file cleanup failed; record retained")
    def completed(document):
        saved = document["reservations"][identity]
        saved["status"] = "ended"
        saved.pop("process", None)
        saved.pop("launched_children", None)
        saved.pop("provisional_children", None)
        saved.pop("launch_file", None)
        saved.pop("cleanup_pending", None)
        saved.pop("exit_observation", None)
        if shared_abandoned:
            saved['cleanup_abandoned'] = dict(shared_abandoned)
    if release_install:
        from .launch_execution import release_stopped_plan
        try:
            # With the bridge, the census above already answered this.
            released = release_stopped_plan(runtime, identity, stopped_process=owned,
                                            gone_before_stop=gone_before_stop and not matching)
        except (CredentialError, OSError):
            released = False
        if not released:
            # Slot release is the escape hatch. A best-effort cleanup check
            # cannot veto it. Keep ownership metadata (and the install claim)
            # until the possibly-running handoff can be cleaned up safely.
            progress["exited"] = False  # Its census did not prove the exit.
            return retain_cleanup('Installation cleanup is unconfirmed.')
    if pending_seen:
        code, shared = slot_client._request('POST', runtime.binding.bridge_url + '/reservations/'
            + quote(identity, safe='') + '/cleanup', {'operation': 'verify'})
        if code != 200 and installation_basis and release_install:
            # The claim release above is this client's proof.
            code, shared = slot_client._request('POST', runtime.binding.bridge_url + '/reservations/'
                + quote(identity, safe='') + '/cleanup', {'operation': 'release'})
        if code != 200:
            return retain_cleanup('Bridge could not verify the game process exit.')
        finished = shared.get('cleanup') if isinstance(shared, dict) else None
        if isinstance(finished, dict) and finished.get('abandoned') and not shared_abandoned:
            shared_abandoned = finished['abandoned']  # Not proof of exit; keep the audit.
        elif finished is None and not shared_abandoned:
            # The bridge held an obligation this stop saw, but no longer has
            # its record: an abandonment audit can yield to newer obligations
            # in a full store. That is not proof of exit; carry an audit.
            shared_abandoned = dict(at=time.time(), last_observation=None,
                reason='bridge no longer holds the cleanup record (it may have been abandoned); '
                       'game may still be running')
    _session_io(progress, runtime.mutate, completed)
    if handoff_imported:
        remove_cleanup_handoff(runtime.data_dir, runtime.binding.bridge_launch_id, identity)
    if shared_abandoned and warnings is not None:
        warnings.append('Cleanup obligation was abandoned by the operator; the game may still be running.'
                        if not str(shared_abandoned.get('reason', '')).startswith('bridge no longer holds') else
                        'The bridge no longer holds this cleanup record (it may have been abandoned); '
                        'the game may still be running.')
    return record["slot_id"]


def abandon_unverified_cleanup(runtime, selector, outcome=None):
    """Operator assertion for one retired launch. Never sends a game command or signal.

    ``outcome`` (a dict), when given, receives ``claim_released``: whether an
    installation claim was actually released.
    """
    if runtime.principal != Principal.OPERATOR or not selector:
        raise CredentialError('Cleanup abandonment requires an operator and one named reservation')
    identity, record = runtime.selected(selector)
    runtime.reconcile_reservations(include_identity=identity)
    identity, record = runtime.selected(identity)
    if not record.get('cleanup_pending'):
        raise CredentialError('No unverified cleanup obligation on this reservation')
    for field in ('process', 'exit_observation'):
        if record.get(field) and owned_process_state(record[field]) == 'alive':
            raise CredentialError('A matching game process is alive; cleanup cannot be abandoned')
    for child_field in ('launched_children', 'provisional_children'):
        if any(owned_process_state(child) == 'alive' for child in (record.get(child_field) or [])):
            raise CredentialError('A matching game process is alive; cleanup cannot be abandoned')
    from .launch_execution import abandon_plan
    abandon_plan(runtime, identity, validate_only=True)
    status = _probe_patiently(runtime.binding.bridge_url)
    matching = status is not None and status['bridge_launch_id'] == runtime.binding.bridge_launch_id
    if matching:
        code, reservation = runtime.reservation_status(identity)
        if not _reservation_terminal(code, reservation):
            raise CredentialError('Bridge reservation may be live; cleanup cannot be abandoned')
    # Persist the operator's assertion before either durable release. A disk
    # failure after claim unlink must still leave the explanation on the row.
    last_obs = (
        record.get('exit_observation')
        or record.get('process')
        or ((record.get('launched_children') or record.get('provisional_children') or [None])[-1])
    )
    audit = dict(at=time.time(), last_observation=last_obs,
        reason='operator requested unverified cleanup abandonment; completion pending; game may still be running')
    runtime.mutate(lambda document: document['reservations'][identity].update(cleanup_abandoned=audit))
    if matching:
        if isinstance(reservation.get('cleanup'), dict) and reservation['cleanup'].get('pending'):
            code, result = runtime.client('admin')._request('POST', runtime.binding.bridge_url + '/reservations/'
                + quote(identity, safe='') + '/cleanup', {'operation': 'abandon'})
            if code != 200:
                raise CredentialError('Bridge cleanup could not be abandoned; record retained')
    # This independently refuses positive liveness evidence in an install claim.
    claim_released = bool(abandon_plan(runtime, identity))
    def record_abandonment(document):
        row = document['reservations'][identity]
        row['cleanup_abandoned'] = dict(audit,
            reason='operator abandoned unverified cleanup; game may still be running')
        row.update(status='ended', cleanup_pending=False)
        row.pop('process', None)
        row.pop('launched_children', None)
        row.pop('provisional_children', None)
        row.pop('exit_observation', None)
        # The handshake belongs to the abandoned launch; the row no longer
        # owns it and must not hold its history back.
        row.pop('launch_file', None)
    runtime.mutate(record_abandonment)
    # A delegated session may stay dormant until the bridge is gone; leave it
    # a statement it can verify offline. Best effort: the row above
    # and the bridge keep the authoritative audit.
    try:
        write_cleanup_handoff(runtime, identity, record, dict(audit,
            reason='operator abandoned unverified cleanup; game may still be running'))
    except Exception:
        pass  # Optional evidence must never fail the recorded abandonment.
    if isinstance(outcome, dict):
        outcome['claim_released'] = claim_released
    return identity, record['slot_id']


_HANDOFF_LABEL = b'vnflight offline cleanup handoff v1'


def _handoff_path(data_dir, bridge_launch_id, identity):
    key = hashlib.sha256((bridge_launch_id + '\0' + identity).encode('utf-8')).hexdigest()
    return Path(data_dir).absolute() / 'cleanup-handoffs' / (key + '.json')


def _handoff_mac(slot_token, statement):
    """HMAC over the statement with a key derived from the slot secret.

    The secret itself is never stored or used directly as the MAC key; only
    holders of this reservation's slot secret (one trust domain) can make or
    check the statement.
    """
    key = hmac.new(slot_token.encode('utf-8'), _HANDOFF_LABEL, hashlib.sha256).digest()
    body = json.dumps(statement, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hmac.new(key, body.encode('utf-8'), hashlib.sha256).hexdigest()


def write_cleanup_handoff(runtime, identity, record, audit):
    statement = dict(version=1, bridge_launch_id=runtime.binding.bridge_launch_id,
                     game_launch_id=identity, slot_id=record['slot_id'], audit=audit)
    write_private_document(_handoff_path(runtime.data_dir, runtime.binding.bridge_launch_id, identity),
                           dict(statement, mac=_handoff_mac(record['slot_token'], statement)))


def read_cleanup_handoff(runtime, identity, record, warnings=None):
    """The operator's verified abandonment audit, or None when none was left.

    Nothing in a file that cannot be read or verified is trusted: stop goes on
    as without a handoff (cleanup stays unconfirmed) and says why.
    """
    path = _handoff_path(runtime.data_dir, runtime.binding.bridge_launch_id, identity)
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _ignored_handoff('is unreadable', warnings)
    if not isinstance(document, dict) or not isinstance(document.get('mac'), str):
        return _ignored_handoff('is malformed', warnings)
    statement = {key: value for key, value in document.items() if key != 'mac'}
    if not hmac.compare_digest(document['mac'], _handoff_mac(record['slot_token'], statement)):
        return _ignored_handoff('failed verification', warnings)
    if (statement.get('version') != 1 or statement.get('game_launch_id') != identity
            or statement.get('bridge_launch_id') != runtime.binding.bridge_launch_id
            or statement.get('slot_id') != record['slot_id']):
        return _ignored_handoff('names another reservation or bridge', warnings)
    audit = statement.get('audit')
    if (not isinstance(audit, dict) or set(audit) != {'at', 'last_observation', 'reason'}
            or not isinstance(audit['reason'], str) or not audit['reason']):
        return _ignored_handoff('is malformed', warnings)
    return audit


def _ignored_handoff(problem, warnings):
    message = 'Offline cleanup handoff ' + problem + ' and was ignored.'
    if warnings is not None:
        warnings.append(message)
    else:
        from .diagnostics import diagnostic
        diagnostic(message)
    return None


def remove_cleanup_handoff(data_dir, bridge_launch_id, identity):
    """Best effort: an imported handoff has nothing left to say."""
    try:
        _handoff_path(data_dir, bridge_launch_id, identity).unlink(missing_ok=True)
    except OSError:
        pass


def prune_cleanup_handoffs(data_dir, *, now=None):
    """Best effort: drop handoffs older than an abandonment audit lives.

    A handoff is not tied to any one session's row: the operator's row settles
    as soon as it abandons, while the delegate that has to import the
    statement may stay dormant.  Age is the only safe bound; import deletes it
    sooner.
    """
    from .cleanup_obligations import AUDIT_RETENTION_SECONDS
    from .credentials import is_path_link
    now = time.time() if now is None else now
    directory = Path(data_dir).absolute() / 'cleanup-handoffs'
    try:
        if is_path_link(directory) or not directory.is_dir():
            return
        for path in directory.iterdir():
            name = path.name
            if (len(name) != 69 or not name.endswith('.json')
                    or any(char not in '0123456789abcdef' for char in name[:64])):
                continue
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode)
                    and now - info.st_mtime > AUDIT_RETENTION_SECONDS):
                path.unlink(missing_ok=True)
    except OSError:
        pass


_BRIDGE_EXIT_RECHECK_S = 10.0


def _bridge_exit_confirmed(process):
    """A bridge that stopped answering may be mid-exit; only exact death counts."""
    deadline = time.monotonic() + _BRIDGE_EXIT_RECHECK_S
    while owned_process_state(process) != 'dead':
        if time.monotonic() >= deadline:
            return False
        time.sleep(.1)
    return True


def stop_session_bridge(runtime):
    record_path = _bridge_owner_path(runtime.path)
    document = json.loads(record_path.read_text(encoding="utf-8"))
    if (document.get("version"), document.get("bridge_url"), document.get("bridge_launch_id")) != (
            1, runtime.binding.bridge_url, runtime.binding.bridge_launch_id):
        raise CredentialError("Bridge ownership record does not match session")
    try:
        status = _probe_patiently(runtime.binding.bridge_url)
    except BridgeUnanswered:
        # Another session may have a game on a shared bridge. A private one
        # serves this session only, whose games are checked below.
        if document.get("private") is not True:
            raise
        status = None
    matching = status is not None and status["bridge_launch_id"] == runtime.binding.bridge_launch_id
    if matching:
        if runtime.credentials.admin is not None:
            slots = runtime.client("admin").list_slots()
            empty = slots is not None and not slots
        else:
            # A hard-killed private MCP cannot run its cleanup. The operator's
            # exact local process record, not a recovered admin secret, owns it.
            empty = (runtime.principal == Principal.OPERATOR and document.get("private") is True
                     and (status.get("reservations_empty") is True or status.get('cleanup_pending') is True))
        if not empty:
            raise CredentialError("Bridge is not confirmed empty")
    records = runtime.reconcile_reservations()['reservations']
    for identity, record in records.items():
        owned = record.get('process')
        observed = record.get('exit_observation')
        if (record['status'] == 'ended' and (
                (owned and owned_process_state(owned) == 'dead')
                or (not owned and record.get('cleanup_pending') and observed
                    and owned_process_state(observed) in ('dead', 'mismatch')))):
            stop_reservation(runtime, identity, quit_wait=0)
    # Only a live game or unverified exit holds the bridge; a stale handshake
    # or install claim is local cleanup that outlives it.
    if not all(record_is_settled(r) for r in runtime.refresh()["reservations"].values()):
        raise CredentialError("Bridge session still has games or pending launches; clean them up first")
    admission = None
    if matching and runtime.credentials.admin is not None:
        # Close admission with the final emptiness check, atomically: a
        # reservation admitted before the termination would lose its bridge
        # A stop that then fails reopens it.
        admission = runtime.client('admin')
        stop_id = secrets.token_hex(8)

        def set_admission(operation):
            # Repeating it is safe: a lost reply must not leave it closed.
            for attempt in range(3):
                code, reply = admission._request('POST', runtime.binding.bridge_url + '/admission',
                                                 {'operation': operation, 'stop_id': stop_id})
                if code not in (0, None) and code < 500:
                    break
                time.sleep(.1 * (2 ** attempt))
            return code, reply
        code, closed = set_admission('close')
        if code != 200:
            set_admission('reopen')
            raise CredentialError('The bridge did not confirm that it closed to new launches; nothing stopped. '
                                  'Retry the bridge stop')
        if not isinstance(closed, dict) or closed.get('closed') is not True:
            raise CredentialError('Bridge is not empty or has unverified cleanup obligations; clean them up first')
    elif matching:
        status = _probe_or_none(runtime.binding.bridge_url)
        if status is None or status.get('reservations_empty') is not True:
            raise CredentialError('Bridge has unverified cleanup obligations; clean them up first')
    terminated = terminate_owned_process(document["process"])
    if not terminated:
        # "Nothing stopped" only when no termination was sent.
        signalled = getattr(terminated, 'signalled', False) is True
        unstopped = ("Bridge was told to stop and may still be exiting" if signalled
                     else "Bridge process identity is uncertain; nothing stopped")
        stopped = False
        if admission is not None:
            code, _ = set_admission('reopen')
            if code != 200:
                # A bridge that cannot answer its reopen may be mid-exit.
                # Only its exact identity's death makes this a stop.
                if not _bridge_exit_confirmed(document["process"]):
                    raise CredentialError(unstopped + ". Reopening its admission failed, so it refuses "
                                          "new launches; retry the bridge stop")
                stopped = True
        if not stopped:
            raise CredentialError(unstopped + ("; retry the bridge stop" if signalled else ""))
    if document.get('private') is True:
        if not cleanup_private_runtime(runtime, document['process']):
            raise CredentialError('Bridge stopped; private storage retained because cleanup ownership is unverified')
    else:
        # Retain the exact dead identity until the credential family is retired;
        # removing it alone leaves the session without a safe cleanup proof.
        prune_operator_sessions(runtime.data_dir, runtime.binding)


def prepare_session_launch(game_id, games_dir, connect_timeout=None, *, isolated=False):
    """Validate configuration before starting a bridge or creating a reservation."""
    from .reservations import PENDING_RESERVATION_SECONDS
    from .lib import (
        _expected_shim_game_id, _find_game_install_path, _find_project_root,
        _probe_launch_file_writable, _protocol_launch_url, discover_games, shim_report,
        _launch_file_game_dir, read_install_receipt, install_path_problem,
    )
    game = next((game for game in discover_games(games_dir) if game["id"] == game_id), None)
    command = game.get("launch_cmd") if game is not None else None
    # A store URL with no isolated launch configured cannot get private
    # saves: its save slot names whose saves these are in the shared folder.
    owner_only = bool(isolated and command and not game.get("isolated_launch")
                      and _protocol_launch_url(command) is not None)
    if owner_only:
        isolated = False
    # A stale shim is reported first, as before: its fix is the actionable one.
    stale, shim_note = (None, None) if isolated else shim_report(game_id, games_dir)
    if stale:
        raise CredentialError(stale)
    if game is None:
        raise CredentialError(
            "Game not found: {}. Add it under \"games\" in vnflight.json (see docs/USER.md, The config "
            "file), or list the configured ones with `games`.".format(game_id))
    if not command:
        raise CredentialError("Game has no configured launch command")
    if isolated:
        command = isolated_launch_command(command, game.get("isolated_launch"))
    store_launch = _protocol_launch_url(command) is not None
    timeout = float(connect_timeout if connect_timeout is not None else (90 if store_launch else 30))
    if not 0 < timeout < float("inf"):
        raise CredentialError("Launch timeout must be greater than zero")
    if timeout > PENDING_RESERVATION_SECONDS:
        raise CredentialError('Launch timeout must be at most {} seconds (the pending reservation lifetime)'.format(
            PENDING_RESERVATION_SECONDS))
    root = Path(games_dir) if games_dir else _find_project_root()
    install_root = _find_game_install_path(game_id, games_dir)
    path_problem = install_root is None and install_path_problem(game_id, games_dir)
    if path_problem:
        raise CredentialError(path_problem)
    canonical = _expected_shim_game_id(game, game_id)
    if store_launch:
        game_dir = _launch_file_game_dir(install_root)
        if game_dir is None:
            raise CredentialError(
                "The installation directory for " + game_id + " could not be located. "
                "Set games." + game_id + ".game_dir in vnflight.json to the installed "
                "project directory containing game/, then run install-shim "
                + game_id + " --always-on.")
        try:
            receipt = read_install_receipt(game_dir) if game_dir else None
        except (OSError, ValueError) as exc:
            raise CredentialError(str(exc)) from exc
        if not receipt:
            raise CredentialError('The install receipt is missing; rerun install-shim '
                                  + game_id + ' --always-on before this launcher-started game.')
        if receipt.get('always_on') is not True:
            raise CredentialError('Launcher-started games require an always-on shim; run '
                                  'install-shim ' + game_id + ' --always-on before launching')
        error = _probe_launch_file_writable(install_root)
        if error:
            raise CredentialError(error)
    # The launch command's shape is configuration too: refuse it here, before
    # a bridge is started for a launch that cannot run (the same check runs
    # again when the launch is planned).
    from .launch_isolation import classify_launch
    classify_launch(command, project_root=root, private=isolated,
                    handoff=(game.get('isolated_handoff') if isolated and game.get('isolated_launch')
                             else game.get('handoff')))
    return dict(game=game, command=command, timeout=timeout, root=root, install_root=install_root,
                canonical=canonical, store_launch=store_launch, shim_note=shim_note, owner_only=owner_only)


def check_install_handoff(runtime, install_root, *, writing_launch_id=None):
    """A launch file is discovery evidence, never authority to stop its owner."""
    from .lib import _launch_file_game_dir, _launch_file_awaiting_claim, LAUNCH_FILE_NAME
    game_dir = _launch_file_game_dir(install_root)
    if game_dir is None:
        return
    path = game_dir / LAUNCH_FILE_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise CredentialError("Existing launch handshake is unreadable; inspect it before launching") from None
    launch_id = payload.get("launch_id") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or (launch_id not in (None, "") and not (
            isinstance(launch_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", launch_id))):
        # The shim's rule (_vnf_safe_launch_id): null/empty is no id; any
        # other value must be a plain safe id, never a list/object.
        raise CredentialError("Existing launch handshake is malformed; inspect it before launching")
    own = runtime.refresh()["reservations"].get(payload.get("launch_id"))
    if own and own.get("process"):
        if owned_process_state(own["process"]) in ("alive", "dead"):
            return  # Replacement/cleanup still validates and stops this exact record.
        code, status = runtime.reservation_status(payload["launch_id"])
        if _reservation_terminal(code, status):
            return  # Owned terminal metadata can be retired without a process signal.
    if (writing_launch_id is not None and payload.get("launch_id") != writing_launch_id
            and payload.get("claimed_by") is None and _launch_file_awaiting_claim(path)):
        raise CredentialError("This installation has another unclaimed launch; wait for its owner to finish or clean it up")
    claimed = payload.get("claimed_by")
    if claimed is not None:
        try:
            pid = int(claimed)
        except (ValueError, TypeError, OverflowError):
            raise CredentialError("Existing launch process cannot be identified; nothing replaced") from None
        from .process_ownership import boot_started_at, process_started_at
        claimed_at = payload.get('claimed_at')
        try:
            if type(claimed_at) not in (int, float) or not math.isfinite(claimed_at):
                claimed_at = None
        except OverflowError:
            claimed_at = None
        try:
            process = read_owned_process(pid)
            if claimed_at is not None and process_started_at(process) > claimed_at:
                return  # PID was reused after the file was claimed. Never signal it.
        except ProcessLookupError:
            return
        except (OSError, ValueError, OverflowError):
            # An unreadable process cannot be the claimant if the claim is
            # older than this boot (a minute allows for clock changes).
            booted_at = boot_started_at()
            if claimed_at is not None and booted_at is not None and claimed_at < booted_at - 60:
                return
        raise CredentialError("This installation has another running or unverified launch in " + str(path) + "; ask its owner to stop it. "
                              "If the game is not running, delete that file and launch again")
    elif _launch_file_awaiting_claim(path):
        raise CredentialError("This installation has an unclaimed launch; wait for its owner to finish or clean it up")


def prepare_launch_options(prepared, bridge_url, *, save_slot=None, debug=None, isolation_root=None):
    """Validate local launch options before any existing process is stopped."""
    from .lib import resolve_operator_policy
    if save_slot is not None:
        from .credentials import validate_save_slot
        save_slot = validate_save_slot(save_slot)
    save_owner = None
    if prepared.get("owner_only"):
        # Shared saves, owned by the named slot (prepare_session_launch).
        save_owner, save_slot = save_slot, None
    game = prepared["game"]
    try:
        policy = resolve_operator_policy({}, game)
    except ValueError as exc:
        raise CredentialError(str(exc)) from exc
    effective_debug = debug if debug is not None else game.get("debug")
    if effective_debug is None:
        effective_debug = False
    if type(effective_debug) is not bool:
        raise CredentialError("debug must be a boolean")
    pointer = game.get("move_host_pointer")
    if pointer is None:
        pointer = os.environ.get("VNFLIGHT_MOVE_HOST_POINTER")
    if isinstance(pointer, str) and not pointer.strip():
        pointer = None
    if isinstance(pointer, str):
        value = pointer.strip().lower()
        if value not in ("0", "1", "false", "true", "no", "yes", "off", "on"):
            raise CredentialError("move_host_pointer must be a boolean")
        pointer = value in ("1", "true", "yes", "on")
    if pointer is not None and type(pointer) is not bool:
        raise CredentialError("move_host_pointer must be a boolean")
    prepared["move_host_pointer"] = pointer
    env = build_child_env(os.environ, kind="game", shim_token="preflight",
        game_launch_id="preflight", game_id=prepared['canonical'], bridge_url=bridge_url,
        save_slot=save_slot, debug=effective_debug, save_owner=save_owner,
        debug_logs=game.get("debug_logs") or None, move_host_pointer=pointer, **policy)
    if 'VNFLIGHT_DEBUG_LOGS' in env:
        # Freeze the operator's config-relative path before a store client or
        # game changes cwd. Both credential handoffs use this same value.
        env['VNFLIGHT_DEBUG_LOGS'] = os.path.abspath(os.path.join(
            str(prepared['root']), env['VNFLIGHT_DEBUG_LOGS']))
    private = container = None
    if save_slot:
        base = Path(isolation_root) if isolation_root else Path(prepared["root"]) / ".vnflight"
        container = private_storage_container(base, prepared["canonical"], save_slot)
        private = container / "multipersistent"
    plan = plan_launch(prepared["command"], environment=env, project_root=prepared['root'],
                       save_slot=save_slot, multipersistent_directory=private,
                       project_container=container, install_root=prepared.get('install_root'),
                       handoff=(game.get('isolated_handoff') if save_slot and game.get('isolated_launch')
                                else game.get('handoff')))
    if save_slot:
        from .launch_isolation import verify_plan_shim
        verify_plan_shim(plan, game['id'], prepared['root'])
    prepared['launch_plan'] = plan
    return plan['environment'], plan['parts'], effective_debug


def launch_in_session(runtime, game_id, games_dir, client_state, *, fast_forward=False,
                      auto_advance=False, connect_timeout=None, save_slot=None,
                      diagnostics=None, debug=None, replace=True, prepared=None):
    """Validate, reserve with pre-spawn compensation, then confirm exact claim."""
    from .lib import (_launch_subprocess, _runtime_log_dir,
                      _open_windows_protocol_url,
                      _write_launch_file, _launch_receipt_path, _remove_launch_file_if_owned)
    prepared = prepared or prepare_session_launch(game_id, games_dir, connect_timeout, isolated=bool(save_slot))
    game, command, timeout, root, install_root, canonical, store_launch, shim_note = (
        prepared[key] for key in ("game", "command", "timeout", "root", "install_root",
                                 "canonical", "store_launch", "shim_note"))
    # Validate local options and command syntax before replacing a live game or
    # creating an intent. Capacity remains an atomic reserve-time decision.
    env, parts, effective_debug = prepare_launch_options(prepared,
        runtime.binding.bridge_url, save_slot=save_slot, debug=debug, isolation_root=runtime.data_dir)
    current = _probe_or_none(runtime.binding.bridge_url)
    if current is None or current["bridge_launch_id"] != runtime.binding.bridge_launch_id:
        raise CredentialError("Bridge binding changed; use explicit owned cleanup before launching")
    if current.get("shim_protocol_version") != SHIM_PROTOCOL_VERSION:
        raise CredentialError("Bridge shim protocol does not match this build; migrate all clients together")
    check_install_handoff(runtime, install_root)
    prior = [(identity, record) for identity, record in runtime.refresh()["reservations"].items()
             if (game_identity_key(record["game_id"]) == game_identity_key(canonical)
                 or record.get('installation') == prepared['launch_plan']['installation'])
             and (record["status"] not in ("ended", "cancelled", "expired") or "process" in record
                  or record.get('cleanup_pending'))]
    if prior:
        if any(record["status"] == "pending" for _, record in prior):
            raise CredentialError("An earlier launch remains unconfirmed; inspect or explicitly stop it before retrying")
        if replace:
            if any("process" not in record and record.get("cleanup_pending") for _, record in prior):
                # This session's own earlier launch with unconfirmed cleanup,
                # not a delegated one.
                raise CredentialError("An earlier launch's cleanup is unconfirmed; run stop for it before "
                                      "launching (an operator can abandon unverified cleanup once it has exited)")
            if any("process" not in record for _, record in prior):
                raise CredentialError("A delegated reservation cannot authorize replacing its running game")
            for identity, record in prior:
                if owned_process_state(record["process"]) not in ("alive", "dead"):
                    code, status = runtime.reservation_status(identity)
                    if not _reservation_terminal(code, status):
                        raise CredentialError("An earlier game's process identity is uncertain; no replacement started")
            for identity, record in prior:
                # Only a copy that was actually running loses progress; an
                # ended row (crashed, or at its ending) can keep its process
                # record for cleanup.
                running = owned_process_state(record["process"]) == "alive"
                stop_reservation(runtime, identity, retained_raises=True)
                if running and diagnostics is not None:
                    # Said in the launch reply: the running copy was quit.
                    diagnostics.setdefault('replaced', []).append(
                        dict(game_id=record['game_id'], slot_id=record['slot_id']))
    previous_selection = runtime.refresh()['active_reservation'] if replace and prior else None
    identity, secret, client = runtime.reserve_game(canonical)
    launcher = runtime.client("launcher")
    slot_id = client.credential.binding.slot_id
    shim_secret = runtime._shim_tokens[identity]
    env.update(VNFLIGHT_SHIM_TOKEN=shim_secret, VNFLIGHT_LAUNCH_ID=identity)
    launch_file = None
    receipt_path = None
    log = None

    def cancel_unspawned():
        # Only call while no spawn may have happened. Uncertain cancellation
        # keeps the cleanup identity; it must never be reported as completed.
        code, reply = launcher._request("POST", runtime.binding.bridge_url +
            "/reservations/" + identity + "/cancel", {})
        # A stop while preparing has already ended the reservation; the
        # cancel's 410 reservation_ended is then the same terminal fact.
        if (code == 200 or _reservation_terminal(code, reply)
                or (code == 410 and isinstance(reply, dict) and reply.get("error") == "reservation_ended")):
            if diagnostics is not None:
                for key in ('partial_launch', 'slot_id', 'launch_id'):
                    diagnostics.pop(key, None)
            if launch_file:
                _remove_launch_file_if_owned(launch_file, runtime.binding.bridge_url, shim_secret)
            def cancelled(document):
                saved = document["reservations"][identity]
                saved.update(status="cancelled")
                if not launch_file or not Path(launch_file).exists():
                    saved.pop("launch_file", None)
                # Nothing was spawned and the launch released its claim: a
                # stop's retained cleanup has nothing left to clean.
                unspawned = not spawn_started or nothing_spawned
                if (unspawned and "process" not in saved and "launch_file" not in saved
                        and not (saved.get("launch_resources") or {}).get("claim")):
                    saved.pop("cleanup_pending", None)
                # A refused pre-spawn replacement must not hide the prior
                # cleanup target, or overwrite a selection made in the meantime.
                # A spawn that returned no process counts as unspawned too.
                if (unspawned and previous_selection in document['reservations']
                        and document['active_reservation'] == identity):
                    document['active_reservation'] = previous_selection
            runtime.mutate(cancelled)

    def prepare_spawn():
        nonlocal launch_file, receipt_path, log
        log = _runtime_log_dir(root) / ("game_" + identity + "_stdout.log")
        if prepared['launch_plan']['handoff'] != 'launch_file':
            return  # Direct launches have no shared credential handoff file.
        if store_launch and install_root is not None:
            # This launch now holds the installation's exclusive claim, so a
            # copy running from it is not under a current vnflight launch. A store
            # client only brings that window forward, and that copy read its
            # launch file at startup: it would never join, and the launch
            # would only time out as a slow start. Only the game's own Ren'Py
            # executables count: a bundled tool (zsync, an uninstaller) running
            # from the folder says nothing about the game.
            from .process_ownership import runtime_process_state
            executables = renpy_game_executables(install_root)
            if executables and runtime_process_state(executables) == 'alive':
                raise CredentialError(
                    game_id + ' is already running, not under a current vnflight launch. Its store client would only '
                    'bring that window forward, and that copy cannot join this launch. Close the game, then '
                    'launch again.')
        launch_file, warning = _write_launch_file(install_root, runtime.binding.bridge_url,
            shim_token=shim_secret, game_id=canonical, save_slot=env.get('VNFLIGHT_SAVE_SLOT'), launch_id=identity,
            save_owner=env.get('VNFLIGHT_SAVE_OWNER'),
            debug=effective_debug, debug_logs=env.get('VNFLIGHT_DEBUG_LOGS'),
            move_host_pointer=prepared.get("move_host_pointer"),
            strict_action_bindings=game.get("strict_action_bindings", False),
            external_links=env.get("VNFLIGHT_EXTERNAL_LINKS", "return"),
            before_write=lambda: check_install_handoff(runtime, install_root, writing_launch_id=identity))
        if launch_file:
            runtime.mutate(lambda document: document["reservations"][identity].update(
                launch_file=dict(path=str(Path(launch_file).absolute()), game_launch_id=identity)))
        elif store_launch:
            raise CredentialError("Store launch requires a writable handshake file: " + str(warning))
        receipt_path = _launch_receipt_path(launch_file, identity) if launch_file else None

    def check_receipt():
        if receipt_path is None:
            return
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if (isinstance(receipt, dict) and receipt.get("launch_id") == identity
                and receipt.get("status") == "failed"):
            raise abandon_registration(_registration_failure_message(receipt))

    native_protocol = store_launch and os.name == "nt"
    # The launcher's spawn handle, held for this whole wait: its PID then
    # names no other process, so the engine it starts is provably this
    # launch's (capture_children).
    held_launcher = []
    spawn_started = False
    nothing_spawned = False  # A spawn call that returned no process.
    def spawn(argv, child_env):
        nonlocal spawn_started
        spawn_started = True
        if diagnostics is not None:
            # Once a spawn may have happened, every failure must retain the
            # exact cleanup address. This conveys no process-kill authority.
            diagnostics.update(partial_launch=True, slot_id=slot_id, launch_id=identity)
        if native_protocol:
            try:
                _open_windows_protocol_url(command)
                return None, ''
            except subprocess.TimeoutExpired as exc:
                raise CredentialError('Protocol launch outcome is unconfirmed; use stop before relaunching') from exc
            except (OSError, ValueError) as exc:
                return None, str(exc)
        return _launch_subprocess(argv, cwd=str(root), log_file=str(log), environment=child_env,
                                  enable_shim=not store_launch, retain=held_launcher,
                                  # xdg-open/open hands off to an independent
                                  # store process. Its exit proves no game death.
                                  on_spawn=(None if store_launch else
                                      lambda record: record_plan_spawn(runtime, identity, record)))
    def adopt_claimed_process(claimed_status):
        nonlocal claimed, registered
        claimed = True
        cur_rec = runtime.refresh()["reservations"].get(identity, {})
        if not cur_rec.get("was_claimed") or "provisional_children" in cur_rec:
            runtime.mutate(lambda document: (
                document["reservations"][identity].update(was_claimed=True),
                document["reservations"][identity].pop("provisional_children", None),
            ))
        if registered is not None or not isinstance(claimed_status, dict) or claimed_status.get("state") != "claimed":
            return
        from .launch_execution import registered_plan_process
        reported, process_state = registered_plan_process(runtime, identity, claimed_status)
        if process_state != 'alive':
            raise CredentialError(exited_after_claim)
        # Store/venv launchers may report a child PID. The matching shim claim,
        # not a shared PID file or game-name match, identifies that process.
        # Recorded once: later polls only wait for the first state.
        runtime.mutate(lambda document: (
            document["reservations"][identity].update(process=reported, was_claimed=True),
            document["reservations"][identity].pop("provisional_children", None),
        ))
        confirm_plan_process(runtime, identity, reported)
        runtime.mutate(lambda document: document["reservations"][identity].update(
            status="claimed", was_claimed=True))
        registered = reported

    def capture_children(*, abandoning=False):
        """Capture launcher children while its handle is held, then verify reservation status.

        Uses the same capture -> reservation verification -> explicit commit/stage
        rule as stop so a claim arriving during a launch poll sleep never records
        a registered game's own helper into ``launched_children``.
        """
        nonlocal claimed
        if store_launch or not held_launcher or claimed:
            return
        process = runtime.refresh()['reservations'].get(identity, {}).get('process')
        if not process:
            return
        from .launch_execution import (
            clear_provisional_children,
            record_launcher_children,
            record_plan_children,
            stage_provisional_children,
        )
        provisional = record_launcher_children(runtime, identity, process, handle_held=True)
        resolved_verdict = None
        try:
            verdict, _v_code, v_status = _classify_post_capture_reservation(runtime, identity)
            if verdict == "claimed":
                resolved_verdict = "claimed"
                claimed = True
                try:
                    adopt_claimed_process(v_status)
                except (CredentialError, OSError):
                    if not abandoning:
                        raise
                    clear_provisional_children(runtime, identity)
                return
            if verdict == "unclaimed":
                resolved_verdict = "unclaimed"
                record_plan_children(runtime, identity, provisional)
                return
        finally:
            if resolved_verdict is None and provisional:
                stage_provisional_children(runtime, identity, provisional)

    def abandon_registration(message):
        """The error for a launch that stops waiting for its registration.

        The run outlives this call, and the launcher's handle is released
        with it: whatever the launcher started is captured and verified first.
        """
        if not claimed:
            capture_children(abandoning=True)
        return CredentialError(message)

    def launched_child_alive():
        """Is a process the launcher started not yet proven gone?

        It is this run's game, perhaps one that registers later: the
        installation census may not look where it runs (a wrapper can start
        an engine anywhere), so its silence must not end the run.
        """
        rec_now = runtime.refresh()['reservations'].get(identity, {})
        children = (rec_now.get('launched_children') or []) + (rec_now.get('provisional_children') or [])
        return any(owned_process_state(child) != 'dead' for child in children)

    def launcher_run_ended():
        """The launcher, everything it was seen to start, and the census are all gone."""
        from .launch_execution import check_plan_cleanup
        return not launched_child_alive() and check_plan_cleanup(runtime, identity)

    def exited_before_registering():
        """The launcher and the claim's runtime census were just seen dead.

        Finish the cleanup a stop would do while that evidence is current: a
        later stop re-runs the census from scratch, and a process row it
        cannot read then (one started since) keeps it from ever confirming
        the exit. Stop's own checks decide here too; nothing is assumed.
        """
        failed = 'Game exited before registering. Inspect its game log and ' + str(log)
        try:
            stop_reservation(runtime, identity, quit_wait=0, retained_raises=True, warnings=[])
            saved = runtime.refresh()['reservations'][identity]
        except (CredentialError, OSError):
            saved = None
        if saved is None or not (record_is_settled(saved) and record_has_no_handoff(saved)):
            return False, failed + '; use stop to finish the recorded cleanup.', slot_id
        if diagnostics is not None:
            for key in ('partial_launch', 'slot_id', 'launch_id'):
                diagnostics.pop(key, None)
        return False, failed + '. Its reservation and installation claim were released.', None

    from .launch_execution import execute_plan, confirm_plan_process, record_plan_spawn
    try:
        pid, error = execute_plan(prepared['launch_plan'], runtime, identity, spawn, before_spawn=prepare_spawn)
    except BaseException:
        if not spawn_started:
            cancel_unspawned()
        raise
    if error or (pid is None and not native_protocol):
        # A protocol open that raised also started nothing.
        nothing_spawned = pid is None and (bool(error) or not native_protocol)
        cancel_unspawned()
        raise CredentialError("Game spawn failed: " + str(error))
    started = time.monotonic()
    deadline = started + timeout
    claimed = False
    registered = None
    launcher_exit_seen = False
    exited_after_claim = ('The game registered, then exited before it was ready. Inspect its '
                          'game log and ' + str(log) + '; use stop to finish the recorded cleanup.')
    while time.monotonic() < deadline:
        check_receipt()
        remaining = deadline - time.monotonic()
        code, status = client._request("GET", runtime.binding.bridge_url + "/reservations/" + identity,
                                       timeout=min(3, remaining))
        if code in (401, 403, 410):
            raise abandon_registration("Registration binding refused; saved cleanup record retained")
        if code == 200 and status["state"] == "claimed":
            claimed = True
            if registered is None:
                adopt_claimed_process(status)
            elif owned_process_state(registered) == 'dead':
                deadline = time.monotonic()  # The deadline path reports it, with the game log.
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            live = client.state(timeout=min(3, remaining))
            check_receipt()
            if live and (live.get("reservation_ended") or live.get("process") in ("exiting", "gone")):
                return False, exited_after_claim, slot_id
            if live and (live.get("event_counter", 0) > 0 or live.get("context")):
                break
        elif code == 200 and status["state"] in ("ended", "cancelled", "expired"):
            raise abandon_registration("Reservation ended during startup: " + status["state"])
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            continue
        rejection = client.registration_rejection(game_id=canonical, launch_id=identity,
            timeout=min(1, remaining))
        check_receipt()
        if rejection and not rejection.get("transient"):
            raise abandon_registration(_registration_failure_message(rejection))
        if not claimed and not store_launch:
            # A Ren'Py launcher can exit after creating its runtime child. Only
            # the same conservative claim census used by stop proves absence.
            record = runtime.refresh()['reservations'].get(identity, {})
            process = record.get('process')
            if process and owned_process_state(process) == 'dead':
                if not launcher_exit_seen:
                    # Its children exist by now: a launcher starts them before exiting.
                    launcher_exit_seen = True
                    capture_children()
                if not claimed and launcher_run_ended():
                    return exited_before_registering()
        time.sleep(min(.2, max(0, deadline - time.monotonic())))
    else:
        check_receipt()
        if diagnostics is not None:
            diagnostics["connect_failed_after_s"] = round(time.monotonic() - started, 3)
        if not claimed:
            # The run outlives this call: whatever the launcher started is
            # recorded for stop while its handle is still held.
            capture_children()
        record = runtime.refresh()['reservations'].get(identity, {})
        process = record.get('process')
        if claimed and process and owned_process_state(process) == 'dead':
            return False, exited_after_claim, slot_id
        if not claimed and not store_launch and process and owned_process_state(process) == 'dead':
            if launcher_run_ended():
                return exited_before_registering()
        # An isolated launch's shim is checked in its private plan; a
        # shared one, a store save slot's included, uses the installed shim.
        if not claimed and not (save_slot and not prepared.get("owner_only")):
            from .lib import shim_report
            stale, _ = shim_report(game_id, games_dir)
            if stale:
                # The game cannot register without its shim.
                return False, ('The game has not registered within {:g} s, and its shim is not installed '
                               'as expected: '.format(timeout) + stale + ' Stop it, install the shim, then '
                               'launch again.'), slot_id
        # The game may still be coming up: the reservation stays open and the
        # game joins it when it registers. Never send the user to stop a game
        # that may still be starting.
        slow = dict(slot_id=slot_id, timeout=timeout, registered=claimed, game_id=game_id,
                    store=bool(store_launch and not claimed))
        if not claimed and install_root:
            from .launch_isolation import engine_versions
            try:
                versions = engine_versions(install_root)
            except (OSError, ValueError):
                versions = []
            if versions and max(versions) < (6, 99):
                slow["older_engine"] = True
                # A later CLI process reads this reservation by launch id.
                runtime.mutate(lambda doc: doc["reservations"].get(identity, {}).update(older_engine=True))
        if diagnostics is not None:
            diagnostics['slow_start'] = slow
        message = slow_start_message(slow)
        return False, message, slot_id
    if receipt_path is not None:
        try:
            receipt_path.unlink()
        except OSError:
            pass
    key = runtime.binding.bridge_url + "/" + str(slot_id)
    # The plain scope plus every session's row for it (cli._cli_state_key
    # appends "#<session>"), as the stop path resets them. Re-read first: rows
    # another process created after this one loaded are rows too.
    known = list(getattr(client_state, "data", {}))
    reload_state = getattr(client_state, "_load", None)
    if callable(reload_state):
        try:
            reload_state()
        except (OSError, RuntimeError, ValueError):
            pass  # The loaded snapshot still resets what it holds.
    known += [k for k in list(getattr(client_state, "data", {})) if k not in known]
    for row in [key] + [k for k in known if k.startswith(key + "#")]:
        client_state.set_cursor(row, 0)
        client_state.set_deferred_events(row, [])
        client_state.set_delivered_action_events(row, {})
        client_state.set_last_request_id(row, None)
    client_state.save()
    if diagnostics is not None:
        diagnostics["connected_after_s"] = round(time.monotonic() - started, 3)
        diagnostics["session_file"] = str(runtime.path)
    setup_deadline = time.monotonic() + 5
    if game.get("bridge_config"):
        configured = client.set_config(game["bridge_config"], deadline=setup_deadline)
        if not configured.get("ok"):
            return False, "Game connected, but required bridge configuration is unconfirmed", slot_id
    if fast_forward or auto_advance:
        ok, message = client._send_command("fast_forward_on" if fast_forward else "auto_advance_on",
                                          timeout=max(.1, setup_deadline - time.monotonic()))
        if not ok:
            return False, "Game connected, but launch-mode setup failed: " + message, slot_id
    if diagnostics is not None:
        diagnostics.pop('partial_launch', None)
    notes = [shim_note] if shim_note else []
    if prepared.get("owner_only") and save_slot:
        # Asked for a save slot, got shared saves: say so at once.
        notes.append("A store launch cannot be isolated: saves and the game's other player data stay "
                     "shared; its saves are marked as save slot '{}'.".format(save_slot))
    return True, "Launched '{}' (slot {}){}".format(game_id, slot_id, "".join("\n" + note for note in notes)), slot_id
