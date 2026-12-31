"""Execute storage plans under an installation claim shared by all launchers."""
import hashlib
import json
import os
import time
import shutil
import sys
import threading
from pathlib import Path, PurePath

from .credentials import CredentialError, session_lock, write_private_document, is_path_link
from .launch_isolation import is_player_save_path
from .process_ownership import owned_process_state, read_owned_process, boot_identity, runtime_process_state, process_started_at, _owned_identity_state


def _install_claim_directory():
    # Deliberately independent of the caller's per-session data directory.
    return Path.home() / '.vnflight' / 'install-claims'


def _claim_lock():
    # One registry lock for the store, plus credential admission coordination;
    # neither grows with the number of installation claims.
    return _install_claim_directory() / 'registry'


# The registry lock is machine-wide: every launch, stop and claim listing on
# this computer takes it. Holders only read or write small records, but
# several launchers starting together under heavy disk load once kept one
# waiter out past the 5 s session budget, refusing its launch as busy.
_REGISTRY_LOCK_TIMEOUT_S = 30.0


def _registry_lock():
    return session_lock(_claim_lock(), timeout=_REGISTRY_LOCK_TIMEOUT_S)


# Launches this process is executing, by claim owner. An MCP server launches
# and stops from one process, so the creator's PID alone cannot show that its
# own handoff is still in flight.
_ACTIVE_LAUNCHES = set()
_ACTIVE_LAUNCHES_LOCK = threading.Lock()


def _owner_key(owner):
    return (owner.get('session'), owner.get('launch_id')) if isinstance(owner, dict) else None


def _creator_state(claim, owner_cleanup):
    """Whether the launching process still owns an uncompleted handoff.

    Owner cleanup (stop) may ignore the creator except while a live launch is
    still preparing or spawning: phases 'prepared' and 'spawning' until the
    spawn call has returned. A stop that released the claim while spawning let
    the launch spawn anyway; one that released it while
    preparing let the old copy keep writing storage a replacement launch had
    taken. Inside the window stop asks for
    cancellation under the claim lock (_request_spawn_cancel) and keeps the
    claim; the launch stands down at admission and releases it. After it the
    recorded launcher and runtime census decide. Store and protocol launches
    record no launcher, so the window ends at spawn_returned.
    """
    creator = claim.get('creator')
    if not owner_cleanup:
        return owned_process_state(creator)
    if (claim.get('phase') not in ('prepared', 'spawning') or claim.get('spawn_returned')
            or claim.get('launcher')):
        return 'dead'
    if _owned_identity_state(creator, read_owned_process(os.getpid())) == 'alive':
        with _ACTIVE_LAUNCHES_LOCK:
            return 'alive' if _owner_key(claim.get('owner')) in _ACTIVE_LAUNCHES else 'dead'
    return owned_process_state(creator)


def _write_claim(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    write_private_document(path, value, lock_path=_claim_lock())


def _native_state(claim):
    options = ({'creator': claim['creator']} if isinstance(claim.get('creator'), dict)
               and claim['creator'].get('linux_start_ticks') else {})
    scopes = claim.get('census_scopes')
    if not isinstance(scopes, list) or not scopes:
        return 'unknown'  # Old or damaged claims cannot prove absence.
    for scope in scopes:
        if (not isinstance(scope, dict) or set(scope) != {'roots', 'project'}
                or not isinstance(scope['roots'], list) or not scope['roots']
                or any(not isinstance(root, str) or not os.path.isabs(root) for root in scope['roots'])
                or (scope['project'] is not None and
                    (not isinstance(scope['project'], str) or not os.path.isabs(scope['project'])))):
            return 'unknown'
    states = [runtime_process_state(scope['roots'], scope['project'], **options) for scope in scopes]
    return 'alive' if 'alive' in states else ('dead' if all(s == 'dead' for s in states) else 'unknown')


# How long the last processes of a game that exited by itself may take to close.
_EXITING_CHILD_WAIT_S = 2.0


_CLAIM_REQUIREMENTS = {
    'prepared': ('creator', 'launcher'),
    'spawning': ('creator', 'launcher', 'runtime'),
    'running': ('creator', 'launcher', 'runtime'),  # incomplete registration
    'registered': ('game', 'launcher', 'runtime'),
}


def claim_recovery(claim, *, owner_cleanup=False):
    """The creator owns an uncompleted handoff, not the registered game's life."""
    boot = boot_identity()
    # Linux's boot UUID is authoritative. Windows BootId is diagnostic only:
    # never discard a known live identity on a boot-counter/clock discrepancy.
    if boot and boot.startswith('linux:') and str(claim.get('boot', '')).startswith('linux:') and boot != claim['boot']:
        return dict(reclaimable=True, abandonable=True, blockers={})
    phase = 'registered' if claim.get('game') else claim.get('phase')
    required = _CLAIM_REQUIREMENTS.get(phase, _CLAIM_REQUIREMENTS['spawning'])
    states = {}
    for identity in required:
        if identity == 'runtime':
            states[identity] = _native_state(claim)
        elif identity == 'creator':
            states[identity] = _creator_state(claim, owner_cleanup)
        elif identity == 'launcher' and not claim.get(identity):
            states[identity] = 'dead'
        else:
            states[identity] = owned_process_state(claim.get(identity))
    blockers = {key: value for key, value in states.items() if value != 'dead'}
    return dict(reclaimable=not blockers,
                abandonable=not any(value == 'alive' for value in states.values()),
                blockers=blockers)


def claim_reclaimable(claim, *, owner_cleanup=False):
    return claim_recovery(claim, owner_cleanup=owner_cleanup)['reclaimable']


def list_claims(*, details=True):
    with _registry_lock():
        claims = [(path, _claim_or_error(path)) for path in _install_claim_directory().glob('*.json')]
    if not details:
        return [dict(phase=claim.get("phase"), unreadable=claim.get("unreadable"))
                for _, claim in claims if claim is not None]
    # Process census can take seconds. Listing never holds the registry lock
    # during it, and acquisition rechecks identities under its own lock.
    return [dict(claim, claim_id=path.stem,
                 **(dict(reclaimable=False, blockers={'record': 'unreadable'})
                    if claim.get('unreadable') else claim_recovery(claim)))
            for path, claim in claims if claim is not None]


def reclaim_claim(claim_id, *, abandon_unverified=False):
    if len(claim_id) != 64 or any(c not in '0123456789abcdef' for c in claim_id):
        raise CredentialError('Invalid claim id')
    with _registry_lock():
        path = _install_claim_directory() / (claim_id + '.json')
        claim = _claim_or_error(path)
    if claim is None:
        return
    if claim.get('unreadable') and not abandon_unverified:
        raise CredentialError('Unreadable claim; explicit --abandon-unverified is required')
    decision = claim_recovery(claim)
    if not decision['reclaimable'] and not (abandon_unverified and decision['abandonable']):
        raise CredentialError('Claim owner or game may still be alive; nothing released: ' +
            ', '.join(key + '=' + value for key, value in decision['blockers'].items()))
    with _registry_lock():
        current = _claim_or_error(path)
        if current is not None:
            if current != claim:
                raise CredentialError('Claim changed during inspection; retry without releasing its new owner')
            _unlink_claim(path)


def remove_private_storage(container, *, project_only=False):
    """Explicit operator deletion, never automatic expiry of checkpoints."""
    if is_path_link(container):
        raise CredentialError('Private storage container is a link')
    target = Path(container).resolve(strict=True)
    with _registry_lock():
        marker = target / '.vnflight-storage.json'
        try:
            metadata = json.loads(marker.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise CredentialError('Not a recorded vnflight private container') from None
        if (os.path.normcase(str(target)) != os.path.normcase(metadata.get('container', '')) or target == target.parent
                or not metadata.get('storage_roots') or not all(
                    Path(p).resolve().is_relative_to(target) for p in metadata['storage_roots'].values())):
            raise CredentialError('Private storage boundaries do not match their record')
        for path in _install_claim_directory().glob('*.json'):
            claim = _claim_or_error(path)
            if claim is None:
                continue
            if claim.get('unreadable') and not claim.get('scope_known'):
                raise CredentialError('Unreadable claim has unknown storage ownership: ' + path.stem)
            for value in (claim.get('storage_roots') or {}).values():
                root = Path(value).resolve()
                if root.is_relative_to(target) or target.is_relative_to(root):
                    raise CredentialError('Private storage is still claimed; stop or reclaim its owner first')
        # The resolved absolute target is exactly the named, marked container;
        # all recorded storage roots were verified to stay inside it above.
        if not project_only:
            # Check the whole tree before deleting even its first entry.
            pending = [target]
            while pending:
                for child in pending.pop().iterdir():
                    if is_path_link(child):
                        raise CredentialError('Private storage contains an unexpected link')
                    if child.is_dir():
                        pending.append(child)
            shutil.rmtree(target)
            return
        if not metadata['storage_roots'].get('project'):
            raise CredentialError('This installed game has no private project to prune; saves were retained')
        project = Path(metadata['storage_roots']['project']).resolve()
        if project == target or not project.is_relative_to(target):
            raise CredentialError('Private project boundary is invalid')
        saves = Path(metadata['storage_roots']['saves']).resolve()
        # Project-only retention never removes checkpoints, persistent, or
        # external primary/MP stores, the player's save and backup folders
        # (the same set a refresh never touches), or the private compiled
        # scripts saves depend on. Keep ancestor directories of saves too.
        def prune(directory):
            for child in directory.iterdir():
                if is_player_save_path(child.relative_to(project)):
                    continue
                resolved = child.resolve()
                if resolved == saves or resolved.is_relative_to(saves):
                    continue
                if is_path_link(child):
                    raise CredentialError('Private project contains an unexpected link')
                if not resolved.is_relative_to(project):
                    raise CredentialError('Private project path escaped containment')
                if child.is_dir():
                    prune(child)
                    if not any(child.iterdir()):
                        child.rmdir()
                elif (child.suffix in ('.rpyc', '.rpymc')
                        and child.name.lower() != 'vnflight.rpyc'):
                    # Compiled scripts carry the statement names private saves
                    # roll back to; deleting them makes kept saves unloadable.
                    # The next materialization drops any whose script is gone.
                    continue
                else:
                    child.unlink()
        if project.exists():
            prune(project)


def check_plan_cleanup(runtime, identity, *, stopped_process=None):
    """Validate cleanup without releasing its claim or session ownership.

    stopped_process is an exact identity whose exit the caller has proved.
    Only the registered game identity completes a handoff without a census.
    """
    return _dead_plan(runtime, identity, stopped_process=stopped_process, release=False)


def release_dead_plan(runtime, identity, *, stopped_process=None):
    return _dead_plan(runtime, identity, stopped_process=stopped_process, release=True)


def release_stopped_plan(runtime, identity, *, stopped_process=None, gone_before_stop=False):
    """Stop's release: only through _dead_plan's compare-and-swap.

    Stop used to follow a True from release_dead_plan (or a stale record with
    no claim yet) with release_plan(cleanup_confirmed=True), which deletes
    whatever claim is there, including one a launch admitted meanwhile.
    """
    record = runtime.refresh()['reservations'][identity]
    if not (record.get('launch_resources') or {}).get('claim'):
        return True
    if gone_before_stop and stopped_plan_cleanup_uncertain(
            runtime, identity, stopped_process=stopped_process, gone_before_stop=True):
        return False
    if not _dead_plan(runtime, identity, stopped_process=stopped_process, release=True):
        return False
    runtime.mutate(lambda doc: doc['reservations'][identity]['launch_resources'].update(claim=None))
    return True


def stopped_plan_cleanup_uncertain(runtime, identity, *, stopped_process=None, blockers=None,
                                   gone_before_stop=False):
    """Would stop's claim release leave a possibly running game?

    Asked before stop releases its reservation, so the uncertainty becomes a
    shared bridge obligation; found only after the release, it stayed local
    and a non-keep-alive bridge could shut down while the game still ran.
    A launch never admitted to spawn has no game to outlive the bridge.
    ``gone_before_stop``: the registered game exited by itself, before this
    stop's signal. It may have restarted itself, and its copy still runs.
    """
    record = runtime.refresh()['reservations'][identity]
    path = (record.get('launch_resources') or {}).get('claim')
    if not path:
        return False
    with _registry_lock():
        claim = _read_install_claim(path)
    if claim is None or claim.get('owner') != _claim_owner(runtime, identity):
        return False
    if (stopped_process and claim.get('game')
            and _owned_identity_state(claim['game'], stopped_process) == 'alive'):
        if not gone_before_stop:
            return False
        deadline = time.monotonic() + _EXITING_CHILD_WAIT_S
        while _native_state(claim) == 'alive':
            if time.monotonic() >= deadline:
                break
            time.sleep(.2)  # A helper of the exited game may be closing.
        else:
            return False
        if blockers is not None:
            blockers['runtime'] = 'alive'
        return True
    decision = claim_recovery(claim, owner_cleanup=True)
    if blockers is not None:
        blockers.update(decision['blockers'])
    if decision['reclaimable']:
        return False
    return not (set(decision['blockers']) == {'creator'} and not claim.get('spawn_admitted'))


def _dead_plan(runtime, identity, *, stopped_process, release):
    record = runtime.refresh()['reservations'][identity]
    path = (record.get('launch_resources') or {}).get('claim')
    if not path:
        return False
    with _registry_lock():
        claim = _read_install_claim(path)
    if claim is None or claim.get('owner') != _claim_owner(runtime, identity):
        return True
    registered_stopped = bool(stopped_process and claim.get('game') and
        _owned_identity_state(claim['game'], stopped_process) == 'alive')
    if not registered_stopped:
        decision = claim_recovery(claim, owner_cleanup=True)
        if not decision['reclaimable']:
            if release and 'creator' in decision['blockers']:
                # The launch may have stood down and released its own claim
                # since we read it: that is a completed release, not an
                # unconfirmed cleanup.
                return _request_spawn_cancel(path, claim, runtime, identity)
            return False
    with _registry_lock():
        current = _read_install_claim(path)
        if current is None or current.get('owner') != _claim_owner(runtime, identity):
            return True  # Another reclaimer already retired our claim.
        if current != claim:
            return False
        if release:
            _unlink_claim(path)
        return True


def _request_spawn_cancel(path, claim, runtime=None, identity=None):
    """Ask a launch that has not yet been admitted to spawn to stand down.

    The launch admits its spawn under the same lock (_admit_spawn), so exactly
    one side wins: either it sees the request and releases its own claim
    without spawning, or it was already admitted and stop keeps the claim and
    reports cleanup unconfirmed. Returns True only when the claim is already
    gone (or no longer ours): the launch stood down first and released it.
    """
    with _registry_lock():
        current = _read_install_claim(path)
        if current is None or (runtime is not None and current.get('owner') != _claim_owner(runtime, identity)):
            return True
        if current != claim or current.get('spawn_admitted'):
            return False
        current['cancel_requested'] = True
        _write_claim(_scope_path(path), _claim_scope(current))
        _write_claim(path, current)
        return False


_STOPPED_BEFORE_SPAWN = 'Launch was stopped before the game started; nothing was spawned'


def _admit_spawn(runtime, identity):
    # Read before taking the claim lock (no session lock nested inside it). A
    # stop sets stop_requested before inspecting the claim, so either this read
    # sees it, or the stop finds this claim unadmitted and cancels it below.
    record = runtime.refresh()['reservations'][identity]
    if record.get('stop_requested'):
        raise CredentialError(_STOPPED_BEFORE_SPAWN)
    # A delegated agent's stop ends the reservation at the bridge without
    # touching this session file; ask the bridge too.
    status_of = getattr(runtime, 'reservation_status', None)
    if callable(status_of):
        try:
            code, status = status_of(identity)
        except Exception:
            code, status = None, None  # Unreachable is not evidence of a stop.
        if code == 410 or (code == 200 and isinstance(status, dict)
                           and status.get('state') in ('ended', 'cancelled', 'expired')):
            raise CredentialError(_STOPPED_BEFORE_SPAWN)
    path = (record.get('launch_resources') or {}).get('claim')
    with _registry_lock():
        claim = _read_install_claim(path) if path else None
        if claim is None or claim.get('owner') != _claim_owner(runtime, identity):
            raise CredentialError('Installation claim changed; launch ownership is unconfirmed')
        if claim.get('cancel_requested'):
            raise CredentialError(_STOPPED_BEFORE_SPAWN)
        claim['spawn_admitted'] = True
        _write_claim(_scope_path(path), _claim_scope(claim))
        _write_claim(path, claim)


def _install_claim_path(plan):
    # Private SDK shells may share code, never the same writable namespace.
    scope = ('storage:' + os.path.normcase(os.path.realpath(plan['save_root']))
             if plan['concurrent_safe'] else 'installation:' + plan['installation'])
    key = hashlib.sha256(scope.encode('utf-8')).hexdigest()
    return _install_claim_directory() / (key + '.json')


def _read_install_claim(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise CredentialError('Installation claim is unreadable; retain it for owned cleanup') from None
    if not isinstance(value, dict) or value.get('version') != 1:
        raise CredentialError('Installation claim format is unknown; retain it for owned cleanup')
    return value


def _read_install_claim_outside_lock(path):
    """A claim read by a caller that does not hold the registry lock.

    Windows os.replace (the claim writer) may refuse while a reader has the
    file open, and a reader can catch the file mid-replace: read under the
    writers' lock, as credential reads do. POSIX rename needs no lock.
    """
    from .credentials import _session_held_locks
    held = getattr(_session_held_locks, 'paths', ())
    if os.name != 'nt' or os.path.normcase(str(_claim_lock().resolve())) in held:
        return _read_install_claim(path)
    with _registry_lock():
        return _read_install_claim(path)


def _scope_path(path):
    return Path(path).parent / 'scopes' / Path(path).name


def _claim_scope(claim):
    return {key: claim[key] for key in ('installation', 'exclusive', 'storage_roots',
        'phase', 'creator', 'launcher', 'game', 'census_scopes', 'boot') if key in claim}


def _claim_or_error(path):
    try:
        return _read_install_claim(path)
    except CredentialError as exc:
        try:
            scope = json.loads(_scope_path(path).read_text(encoding='utf-8'))
            if not isinstance(scope, dict) or not scope.get('installation') or not isinstance(scope.get('storage_roots'), dict):
                scope = {}
        except (OSError, ValueError):
            scope = {}
        return dict(scope, unreadable=True, error=str(exc), scope_known=bool(scope))


def _unlink_claim(path):
    Path(path).unlink(missing_ok=True)
    _scope_path(path).unlink(missing_ok=True)


def _claim_owner(runtime, identity):
    # Use the same canonical file identity as credential locking. A junction or
    # symlink spelling of this session must not strand its installation claim.
    return dict(session=os.path.normcase(os.path.realpath(runtime.path)), launch_id=identity)


def _earlier_local_session(runtime, owner):
    """The session file named by a claim owner when caller and owner are the
    same operator's sessions: both operator sessions of this operator data
    folder (a bridge restart starts a new one), so the caller may be told
    the file that can stop its game. Agent and private sessions never are:
    a session file is its owner's credential. Otherwise None."""
    from .credentials import Principal, load_session
    session = owner.get('session') if isinstance(owner, dict) else None
    data_dir = getattr(runtime, 'data_dir', None)
    if (getattr(runtime, 'principal', None) != Principal.OPERATOR or not isinstance(session, str)
            or data_dir is None or session == _claim_owner(runtime, None)['session']):
        return None
    root = os.path.normcase(os.path.realpath(os.path.join(data_dir, 'sessions', 'operator')))
    # Compare resolved forms: ".." or a link must not lead outside the folder.
    session = os.path.normcase(os.path.realpath(session))
    try:
        inside = os.path.commonpath([root, session]) == root
    except ValueError:
        inside = False
    if not inside:
        return None
    try:
        return session if load_session(session)['principal'] == Principal.OPERATOR.value else None
    except (OSError, CredentialError, KeyError, TypeError):
        return None


def stop_command_for(session, game_id):
    return 'vnflight --session-file "{}" stop {}'.format(session, game_id)


def local_session_running(runtime, game_id):
    """Another session in this data folder whose launch of ``game_id`` holds
    an installation claim, as (session file, slot) or None. Read-only."""
    from .credentials import load_session
    from .game_ids import game_identity_key
    if not isinstance(game_id, str) or not game_id:
        return None
    try:
        paths = sorted(_install_claim_directory().glob('*.json'))
    except OSError:
        return None
    for path in paths:
        try:
            claim = _read_install_claim_outside_lock(path)
        except (CredentialError, OSError):  # unreadable or busy: advisory only
            continue
        session = _earlier_local_session(runtime, (claim or {}).get('owner'))
        if session is None:
            continue
        try:
            record = load_session(session)['reservations'].get(claim['owner'].get('launch_id'))
        except (OSError, CredentialError, KeyError, TypeError):
            continue
        if record and game_identity_key(record['game_id']) == game_identity_key(game_id):
            return session, record.get('slot_id')
    return None


def _file_identity(path):
    """(st_dev, st_ino) of an existing installation; None when unknown."""
    if not isinstance(path, str) or not path:
        return None
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino) if info.st_ino else None


def _acquire_install_claim(plan, runtime, identity):
    path = _install_claim_path(plan)
    roots = [Path(p).resolve() for p in plan['storage_roots'].values()]
    installation = _file_identity(plan['installation'])
    def conflicts(other, old):
        if old is None:
            return False
        if old.get('unreadable') and not old.get('scope_known'):
            return True
        # "\\?\C:\game" and "\\localhost\C$\game" name one installation;
        # their spellings differ after realpath, their file identity does not.
        same_install = ((old.get('installation') == plan['installation']
                         or (installation is not None
                             and _file_identity(old.get('installation')) == installation))
                        and (not plan['concurrent_safe'] or old.get('exclusive', True)))
        # Resolve once per recorded root, not once per pair: repeated
        # resolution can starve concurrent launchers. Each locked recheck of
        # a candidate still resolves its paths afresh.
        old_roots = ([Path(p).resolve() for p in old.get('storage_roots', {}).values()]
                     if roots else [])
        overlap = any(a.is_relative_to(b) or b.is_relative_to(a)
            for a in roots for b in old_roots)
        return other == path or same_install or overlap
    def lexical(value):
        return PurePath(os.path.normcase(os.path.abspath(value)))
    plan_keys = ([lexical(p) for p in plan['storage_roots'].values()]
                 + [PurePath(os.path.normcase(str(p))) for p in roots])
    def candidate(other, old):
        """Whether a claim could conflict through its own spelling.

        Pure string work on the recorded paths: this claim, an unreadable one,
        the same installation spelling, or a storage root whose directory is
        related to a requested root. A link swapped at such a root re-resolves
        into a conflict, so candidates are re-resolved under the lock.
        """
        if other == path or old.get('unreadable'):
            return True
        if (isinstance(old.get('installation'), str) and old['installation']
                and lexical(old['installation']) == lexical(plan['installation'])):
            return True
        for value in (old.get('storage_roots') or {}).values():
            parent = lexical(value).parent
            if any(parent.is_relative_to(key) or key.is_relative_to(parent) for key in plan_keys):
                return True
        return False
    def read_rows():
        return [(other, _claim_or_error(other))
                for other in sorted(_install_claim_directory().glob('*.json'))]
    # Resolving every retained claim's paths under the machine-wide registry
    # lock grew with every claim ever left behind and outlasted concurrent
    # launchers' 5 s lock budget. Every claim is resolved once,
    # outside the lock; under the lock only candidates and rows whose record
    # changed are resolved again, so unrelated claims cost one file read.
    verdicts = {}
    def conflicting(rows, *, recheck):
        found = []
        for other, old in rows:
            known = verdicts.get(other)
            if (known is None or known[0] != old
                    or (recheck and old is not None and candidate(other, old))):
                known = verdicts[other] = (old, conflicts(other, old))
            if known[1]:
                found.append((other, old))
        return found
    for attempt in range(3):
        with _registry_lock():
            rows = read_rows()
        claims = conflicting(rows, recheck=False)
        retired = []
        # A slow process census must never hold the registry lock. Recheck the
        # conflicting claims atomically before removing or creating rows.
        for other, old in claims:
            if old is None:
                continue
            if old.get('unreadable') and not old.get('scope_known'):
                raise CredentialError('Unreadable claim has unknown scope: ' + other.stem +
                    '; ask the operator to inspect it with claims and verify its owner is stopped before reclaiming it')
            if old.get('unreadable'):
                raise CredentialError('Conflicting claim is unreadable: ' + other.stem)
            if not claim_reclaimable(old):
                resource = 'Save storage' if plan['concurrent_safe'] else 'Installation'
                if (old.get('owner') or {}).get('session') == _claim_owner(runtime, identity)['session']:
                    # This session's own other launch (running, or kept after
                    # a stop that could not confirm its exit), not another
                    # session.
                    raise CredentialError(resource + " is exclusive and still claimed by this session's other " +
                        'game (claim ' + other.stem + '). Stop that game, and confirm it has exited, before '
                        'launching another.')
                earlier = _earlier_local_session(runtime, old.get('owner'))
                if earlier is not None:
                    # The usual case after a bridge restart: this operator's
                    # own earlier session still owns the running game.
                    game_id = runtime.refresh()['reservations'][identity]['game_id']
                    raise CredentialError(resource + ' is exclusive and already claimed by an earlier session '
                        'in this data folder (claim ' + other.stem + '; session file ' + earlier + '). If that '
                        'game is yours, stop it with: ' + stop_command_for(earlier, game_id))
                raise CredentialError(resource + ' is exclusive and already claimed by another session ' +
                    '(claim ' + other.stem + '). Wait for its owner to stop, or ask the operator ' +
                    'to inspect it with claims and reclaim a proven-dead owner.')
            retired.append(other)
        claim = dict(version=1, owner=_claim_owner(runtime, identity),
            creator=read_owned_process(os.getpid()), boot=boot_identity(), created_at=time.time(),
            storage_roots=plan['storage_roots'],
            census_scopes=plan.get('census_scopes', []),
            installation=plan['installation'], exclusive=not plan['concurrent_safe'], phase='prepared')
        with _registry_lock():
            if conflicting(read_rows(), recheck=True) != claims:
                continue
            for other in retired:
                _unlink_claim(other)
            _write_claim(_scope_path(path), _claim_scope(claim))
            _write_claim(path, claim)
            return str(path)
    raise CredentialError('Claims changed during acquisition; retry the same launch')


def _mutate_install_claim(runtime, identity, **changes):
    record = runtime.refresh()['reservations'][identity]
    path = (record.get('launch_resources') or {}).get('claim')
    if not path:
        return
    with _registry_lock():
        claim = _read_install_claim(path)
        if claim is None or claim.get('owner') != _claim_owner(runtime, identity):
            raise CredentialError('Installation claim changed; launch ownership is unconfirmed')
        claim.update(changes)
        _write_claim(_scope_path(path), _claim_scope(claim))
        _write_claim(path, claim)


def record_plan_spawn(runtime, identity, process):
    """Persist the identity captured by the actual spawn, never reread its PID."""
    if process is not None:
        try:
            runtime.mutate(lambda document: document['reservations'][identity].update(process=process))
        finally:
            # Independent records: if one cannot be written, the other still
            # names the running process for stop.
            _mutate_install_claim(runtime, identity, launcher=process)


def _merge_bounded_children(existing, additions):
    known = list(existing or [])
    added = []
    for child in additions:
        if not any(child['pid'] == old['pid'] and child['created_at'] == old['created_at']
                   for old in known + added):
            added.append(dict(child))
    if len(known) + len(added) <= 32:
        return known + added
    if len(added) >= 32:
        return added[-32:]
    return known[-(32 - len(added)):] + added


def record_plan_children(runtime, identity, children):
    """Commit verified unclaimed launcher children as authorized stop targets.

    Merged, never replaced: a child proven unclaimed once stays recorded after
    a later census no longer lists it. When the bounded list fills, newly
    discovered children are retained ahead of older ancestors.
    """
    if not children:
        return
    def merge(document):
        saved = document['reservations'][identity]
        saved['launched_children'] = _merge_bounded_children(
            saved.get('launched_children'), children
        )
        if 'provisional_children' in saved:
            committed = {(c['pid'], c['created_at']) for c in saved['launched_children']}
            rem = [
                c for c in saved['provisional_children']
                if (c['pid'], c['created_at']) not in committed
            ]
            if rem:
                saved['provisional_children'] = rem
            else:
                saved.pop('provisional_children', None)
    runtime.mutate(merge)


def stage_provisional_children(runtime, identity, children):
    """Persist unverified child candidates separately when reservation status is unavailable.

    Provisional candidates grant zero termination authority until a matching
    bridge confirms the reservation stayed unclaimed; a winning claim discards them.
    """
    if not children:
        return
    def stage(document):
        saved = document['reservations'][identity]
        if saved.get('was_claimed') or saved.get('status') == 'claimed':
            saved.pop('provisional_children', None)
            return
        committed = {(c['pid'], c['created_at']) for c in (saved.get('launched_children') or [])}
        pending = [c for c in children if (c['pid'], c['created_at']) not in committed]
        if not pending:
            return
        saved['provisional_children'] = _merge_bounded_children(
            saved.get('provisional_children'), pending
        )
    runtime.mutate(stage)


def clear_provisional_children(runtime, identity):
    """Discard staged provisional child candidates once a claim wins or resolves."""
    def clear(document):
        document['reservations'][identity].pop('provisional_children', None)
    runtime.mutate(clear)


def record_launcher_children(runtime, identity, launcher, *, handle_held):
    """Capture-only enumeration of what the launcher provably started.

    Shared by launch and stop: enumerates children by parentage without writing
    to session storage. Callers must re-verify the matching reservation after
    enumeration and explicitly commit via ``record_plan_children`` (if unclaimed),
    ``stage_provisional_children`` (if verification is unavailable), or discard
    on claim.
    """
    from .process_ownership import capture_launched_children
    try:
        return capture_launched_children(launcher, handle_held=handle_held)
    except (CredentialError, OSError, ValueError):
        return []


def confirm_plan_process(runtime, identity, process):
    """Only the credential-bound shim registration may complete the handoff."""
    _mutate_install_claim(runtime, identity, phase='running', game=process)


def registered_plan_process(runtime, identity, status):
    """Adopt the process the bridge verified at registration, never a folder match.

    The bridge accepts a registration only with this launch's shim secret,
    handed to the game by this launch alone (environment, or the store launch
    file), and only when the operating system names the reported PID as the
    owner of the registering connection. It captures that process's identity
    at the claim. A wrapper anywhere on disk (a shell script, a batch file)
    may have started it. No fresh PID lookup can expand this authority, and
    its start time keeps a reused PID from matching later.
    """
    process = status.get('game_process')
    try:
        if (process['pid'] != status.get('game_pid')
                or process_started_at(process) > status['registered_at']):
            raise ValueError('Registration identity changed')
    except (KeyError, TypeError, ValueError):
        raise CredentialError('Registered game identity is uncertain; installation claim retained') from None
    if status.get('process_verified') is not True:
        # Only an older bridge registers without verifying the process.
        raise CredentialError('The bridge did not verify the registered game process; no process adopted. '
                              'Restart the bridge with this vnflight version, then launch the game again.')
    state = owned_process_state(process)
    if state == 'dead':
        return dict(process), state  # Grants no signal, even after claim retirement.
    if state != 'alive':
        raise CredentialError('Registered game identity is uncertain; installation claim retained')
    record = runtime.refresh()['reservations'][identity]
    resources = record.get('launch_resources') or {}
    claim = _read_install_claim_outside_lock(resources['claim']) if resources.get('claim') else None
    if claim and claim.get('owner') != _claim_owner(runtime, identity):
        raise CredentialError('Installation claim changed; launch ownership is unconfirmed')
    return dict(process), state


def release_plan(runtime, identity, *, cleanup_confirmed=False):
    """Release after owned cleanup, never solely because a wrapper exited."""
    record = runtime.refresh()['reservations'][identity]
    path = (record.get('launch_resources') or {}).get('claim')
    if not path:
        return
    with _registry_lock():
        claim = _read_install_claim(path)
        if claim is not None and claim.get('owner') == _claim_owner(runtime, identity):
            if not cleanup_confirmed and claim.get('phase') != 'prepared':
                raise CredentialError('Installation cleanup is unconfirmed; claim retained')
            _unlink_claim(path)
    runtime.mutate(lambda doc: doc['reservations'][identity]['launch_resources'].update(claim=None))


def abandon_plan(runtime, identity, *, validate_only=False):
    """Release only this operator's claim, with an explicit unverified-exit assertion.

    Returns True only when a claim file was released.
    """
    record = runtime.refresh()['reservations'][identity]
    path = (record.get('launch_resources') or {}).get('claim')
    if not path:
        return False
    with _registry_lock():
        claim = _read_install_claim(path)
    if claim is not None:
        if claim.get('owner') != _claim_owner(runtime, identity):
            raise CredentialError('Installation claim belongs to another launch')
        if not claim_recovery(claim, owner_cleanup=True)['abandonable']:
            raise CredentialError('Installation has a live process; claim retained')
        if validate_only:
            return False
        with _registry_lock():
            if _read_install_claim(path) != claim:
                raise CredentialError('Installation claim changed; retry inspection')
            _unlink_claim(path)
    if not validate_only:
        runtime.mutate(lambda doc: doc['reservations'][identity]['launch_resources'].update(claim=None))
    return claim is not None and not validate_only


def execute_plan(plan, runtime, identity, spawn, *, before_spawn=None):
    """Claim, record storage, create folders, then spawn exactly once.

    spawn(argv, env) returns (pid, error); a nonempty error guarantees no child
    was created. An exception during spawn is ambiguous and retains the claim.
    """
    # Record the cleanup address before creating external ownership. A crash at
    # either boundary then leaves no claim, or one the saved session can release.
    key = _owner_key(_claim_owner(runtime, identity))
    with _ACTIVE_LAUNCHES_LOCK:
        _ACTIVE_LAUNCHES.add(key)
    try:
        return _execute_plan(plan, runtime, identity, spawn, before_spawn=before_spawn)
    finally:
        with _ACTIVE_LAUNCHES_LOCK:
            _ACTIVE_LAUNCHES.discard(key)


def _execute_plan(plan, runtime, identity, spawn, *, before_spawn=None):
    claim = str(_install_claim_path(plan))
    def record_resources(doc):
        saved = doc['reservations'][identity]
        if saved.get('stop_requested'):
            raise CredentialError(_STOPPED_BEFORE_SPAWN)
        saved.update(installation=plan['installation'],
                     launch_resources=dict(claim=claim, storage_roots=dict(plan['storage_roots'])))
    runtime.mutate(record_resources)
    try:
        _acquire_install_claim(plan, runtime, identity)
    except BaseException:
        # Refused, or failed after our claim was written (a directory sync,
        # an interrupt). Release our own claim; otherwise the path names
        # someone else's claim (or none) and the row must not keep it.
        try:
            with _registry_lock():
                current = _read_install_claim(claim)
                if current and current.get('owner') == _claim_owner(runtime, identity):
                    _unlink_claim(claim)
            runtime.mutate(lambda doc: (doc['reservations'][identity].get('launch_resources') or {}).update(
                claim=None))
        except Exception:
            pass  # Never mask the acquisition failure itself.
        raise
    try:
        container = None
        if plan.get('storage_container'):
            container = Path(plan['storage_container']).resolve()
            if not all(Path(p).resolve().is_relative_to(container) for p in plan['storage_roots'].values()):
                raise CredentialError('Private storage roots escape their container')
            container.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker = container / '.vnflight-storage.json'
            if marker.exists():
                try:
                    previous = json.loads(marker.read_text(encoding='utf-8'))
                    old_roots = previous['storage_roots']
                    if not isinstance(old_roots, dict) or not all(isinstance(p, str) for p in old_roots.values()):
                        raise ValueError('Invalid storage roots')
                    canonical = lambda roots: {k: os.path.normcase(os.path.realpath(p)) for k, p in roots.items()}
                    same_roots = canonical(old_roots) == canonical(plan['storage_roots'])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise CredentialError('Private storage marker is unreadable; existing storage was retained.') from exc
                if not same_roots:
                    raise CredentialError('Private storage layout changed; old saves and project were retained. '
                                          'Use a new slot or inspect the old slot before migration.')
            with _registry_lock():
                write_private_document(container / '.vnflight-storage.json',
                    dict(container=str(container), storage_roots=plan['storage_roots'], state='staging',
                         owner=_claim_owner(runtime, identity), created_at=time.time()), lock_path=_claim_lock())
        # Create declared parents first. mkdir(parents=True) applies mode only
        # to the final directory; a child visited first would create a 0755
        # project under a normal POSIX umask, which cannot hold private markers.
        for directory in sorted(set(plan['storage_roots'].values()),
                                key=lambda path: (len(Path(path).parts), path)):
            Path(directory).mkdir(mode=0o700, parents=True, exist_ok=True)
        from .launch_isolation import materialize_plan, verify_plan_shim, preflight_packaged_saves
        if not plan.get('copy_project') and plan.get('source_game_dir'):
            preflight_packaged_saves(Path(plan['source_game_dir']).parent)
        materialize_plan(plan)
        if container is not None:
            with _registry_lock():
                write_private_document(container / '.vnflight-storage.json',
                    dict(container=str(container), storage_roots=plan['storage_roots'], state='complete',
                         owner=_claim_owner(runtime, identity), created_at=time.time()), lock_path=_claim_lock())
        verification = plan.get('shim_verification')
        if verification:
            verify_plan_shim(plan, verification['game_id'], verification['repository'], materialized=True)
        if before_spawn:
            before_spawn()
        _mutate_install_claim(runtime, identity, phase='spawning')
        from .launch_isolation import handoff_environment
        spawn_environment = handoff_environment(plan['handoff'], plan['environment'])
        # The last step before spawning, atomic with stop's cancel request.
        _admit_spawn(runtime, identity)
    except BaseException:
        # No spawn has happened; release only our own claim.
        if claim:
            released = False
            with _registry_lock():
                current = _read_install_claim(claim)
                if current and current.get('owner') == _claim_owner(runtime, identity):
                    _unlink_claim(claim)
                    released = True
            if released:
                # The record must not keep naming a claim this launch released
                # (a stop while preparing once left it blocking).
                runtime.mutate(lambda doc: (doc['reservations'][identity].get('launch_resources') or {}).update(
                    claim=None))
        raise
    try:
        pid, error = spawn(plan['parts'], spawn_environment)
    finally:
        # Closes the creator's window for launches that record no launcher,
        # and for an ambiguous spawn that raised: from here the claim's census
        # and recorded identities decide. Never turn a spawn into a failure.
        try:
            _mutate_install_claim(runtime, identity, spawn_returned=True)
        except Exception:
            pass
    if error:
        release_plan(runtime, identity, cleanup_confirmed=True)
        return pid, error
    return pid, error
