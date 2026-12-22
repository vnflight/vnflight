"""Shared test configuration — ensure src/vnflight package is importable."""

import os
import sys

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_src = os.path.join(_root, "src")

# Insert src/ at the front of sys.path so the vnflight *package* is found
# first.  The single-file build lives in dist/ (not on sys.path), so it
# cannot shadow the package; the guards below stay for tests that load
# the artifact on purpose.
if _src not in sys.path:
    sys.path.insert(0, _src)
if _root not in sys.path:
    sys.path.insert(1, _root)

# Clear any cached single-file vnflight import so the package is discovered.
if "vnflight" in sys.modules and not hasattr(sys.modules["vnflight"], "__path__"):
    del sys.modules["vnflight"]

# The shim calls selected built-ins through ``_vnf_bi_<name>`` aliases that its
# first init block captures from the store, since a game variable may shadow a
# built-in. Fixtures compile shim functions into plain namespaces, so expose the
# same aliases via builtins.
import builtins as _builtins
from python_runtime_helpers import SHIM_BUILTIN_ALIASES as _SHIM_BUILTIN_ALIASES
for _name in _SHIM_BUILTIN_ALIASES:
    setattr(_builtins, "_vnf_bi_" + _name, getattr(_builtins, _name))


import pytest

try:
    from hypothesis import HealthCheck as _HealthCheck, settings as _hypothesis_settings
except ImportError:  # pragma: no cover - optional only outside dev/CI environments
    _hypothesis_settings = None
else:
    # A busy machine can pause any example. Judge examples by their result, not
    # by elapsed time; the other health checks stay on.
    _untimed = dict(deadline=None, suppress_health_check=[_HealthCheck.too_slow])
    _hypothesis_settings.register_profile("local", **_untimed)
    _hypothesis_settings.register_profile("ci", derandomize=True, database=None, **_untimed)
    _active_hypothesis_profile = os.environ.get("HYPOTHESIS_PROFILE")
    if _active_hypothesis_profile:
        _hypothesis_settings.load_profile(_active_hypothesis_profile)
    elif os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        _hypothesis_settings.load_profile("ci")
    else:
        _hypothesis_settings.load_profile("local")


def pytest_configure(config):
    config.addinivalue_line('markers', 'real_connection_owner: the bridge checks registrations '
                            'against the operating system only; the test process cannot stand in for a game')


@pytest.fixture(autouse=True)
def _simulated_game_peers(request, monkeypatch):
    """Let the test process register on behalf of a game it simulates.

    The bridge registers only the process that holds the registering
    connection. Fixtures that simulate a shim send from this process while
    naming a sleeper (or another stand-in) as the game. The real lookup still
    runs: only a connection this test process really holds may name another
    PID. Tests marked ``real_connection_owner`` get the production check.
    """
    if request.node.get_closest_marker('real_connection_owner'):
        return
    from vnflight.bridge import SlotManager
    real = SlotManager.connection_owned_by
    def owned(pid, client, server):
        # A simulated PID may not exist in /proc. Check the real test peer
        # first so an absent stand-in cannot abort the connection check.
        return real(os.getpid(), client, server) or real(pid, client, server)
    monkeypatch.setattr(SlotManager, 'connection_owned_by', staticmethod(owned))


@pytest.fixture
def fixture_census_pids(monkeypatch):
    """Keep /proc reads native, limiting the census to this fixture's processes.

    Unrelated services may start during a test and deny access to their
    executables. The separate inaccessible-service case exercises that policy.
    """
    from pathlib import Path
    pids = {os.getpid()}
    if sys.platform == 'linux':
        iterdir = Path.iterdir

        def entries(directory):
            paths = iterdir(directory)
            if directory == Path('/proc'):
                return (p for p in paths if p.name.isdigit() and int(p.name) in pids)
            return paths

        monkeypatch.setattr(Path, 'iterdir', entries)
    return pids


@pytest.fixture(autouse=True)
def _private_launch_claim_store(tmp_path_factory, request, monkeypatch):
    import hashlib
    from vnflight import launch_execution
    directory = tmp_path_factory.getbasetemp() / 'claims' / hashlib.sha256(request.node.nodeid.encode()).hexdigest()
    monkeypatch.setattr(launch_execution, '_install_claim_directory', lambda: directory)


@pytest.fixture(autouse=True)
def _placeholder_game_executables(monkeypatch):
    """Let an empty placeholder file stand in for a game's program image.

    On Windows a launch target must be a program image Windows can start; on
    POSIX it must carry the execute permission. Fixtures name an empty file
    as the game executable and spawn a sleeper in its place. The real checks
    still run: any file with contents, such as a text file named .exe or a
    Demo.sh without the execute bit, gets the production answer.
    """
    from vnflight import launch_isolation
    real = launch_isolation._windows_program_image
    def image(path):
        return real(path) or os.path.getsize(path) == 0
    monkeypatch.setattr(launch_isolation, '_windows_program_image', image)
    executable = launch_isolation._posix_executable
    monkeypatch.setattr(launch_isolation, '_posix_executable',
                        lambda path: executable(path) or os.path.getsize(path) == 0)


@pytest.fixture(autouse=True)
def _bridge_journals_outside_the_checkout(tmp_path_factory, request, monkeypatch):
    """A GameState without storage journals under the test's temp folder.

    Only from the checkout root: a test that changed into its own temporary
    directory keeps the working-directory default it may assert on.
    """
    import hashlib
    from vnflight import bridge
    directory = (tmp_path_factory.getbasetemp() / 'bridge-logs'
                 / hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:24])
    real = bridge.default_logs_dir
    def logs_dir():
        if os.path.normcase(os.path.realpath(os.getcwd())) == os.path.normcase(os.path.realpath(_root)):
            return str(directory)
        return real()
    monkeypatch.setattr(bridge, 'default_logs_dir', logs_dir)


@pytest.fixture(autouse=True)
def _refusal_log_outside_user_data(tmp_path_factory, monkeypatch):
    """Core refusal evidence never lands in the real per-user data folder."""
    import os
    from vnflight import refusal_log
    real = refusal_log.user_data_dir
    fallback = tmp_path_factory.getbasetemp() / "user-data"
    monkeypatch.setattr(refusal_log, "user_data_dir",
                        lambda: real() if os.environ.get("VNFLIGHT_DATA_DIR") else fallback)


@pytest.fixture(autouse=True)
def _game_text_guard_default(monkeypatch):
    """Tests see the shipped default (guard off) unless they opt in."""
    monkeypatch.delenv("VNFLIGHT_GAME_TEXT_GUARD", raising=False)


@pytest.fixture(autouse=True)
def _dedupe_echoes_default(monkeypatch):
    """Tests see the shipped default (echo deduplication on)."""
    for name in ("VNFLIGHT_DEDUPE_ECHOES", "VNFLIGHT_DEDUPE_SPOKEN_CHOICE",
                 "VNFLIGHT_DEDUPE_MENU_CAPTION"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def game_text_guard(monkeypatch):
    """Opt into quoting game text that resembles generated markers."""
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")


@pytest.fixture(autouse=True)
def _cli_text_interface():
    """run_server marks its process as MCP; each test starts as the CLI."""
    from vnflight import format as vnflight_format
    vnflight_format._TEXT_INTERFACE[0] = "cli"
    yield
    vnflight_format._TEXT_INTERFACE[0] = "cli"


@pytest.fixture(autouse=True)
def _vnflight_package_isolation():
    """Keep the src/vnflight PACKAGE discoverable for every test.

    Some test modules (test_spawners, test_cli_runner) insert the repo root
    ahead of src/ at import time and then trigger an ``import vnflight``, which
    resolves to the single-file vnflight.py and caches it in sys.modules —
    shadowing the package for any LATER test that lazily imports
    ``vnflight.format`` (e.g. test_vn_anomaly via _format_state_for_ui), whose
    output then silently changes (the import falls back to a different anomaly
    summary). After each test, drop a single-file cache and re-assert src-first
    so the package is rediscovered. Tests that need the single-file bind it at
    import time, so clearing the sys.modules cache here doesn't disturb their
    already-bound reference.
    """
    # Collection of another test tree can import the flat artifact after this
    # conftest was initialized but before the first test body runs. Repair both
    # sides of the test boundary, not only teardown from an earlier test.
    if "vnflight" in sys.modules and not hasattr(sys.modules["vnflight"], "__path__"):
        del sys.modules["vnflight"]
    try:
        sys.path.remove(_src)
    except ValueError:
        pass
    sys.path.insert(0, _src)
    yield
    if "vnflight" in sys.modules and not hasattr(sys.modules["vnflight"], "__path__"):
        del sys.modules["vnflight"]
    try:
        sys.path.remove(_src)
    except ValueError:
        pass
    sys.path.insert(0, _src)


# Engine-contract tests read Ren'Py SDK sources from ../renpy-<version>-sdk
# (or VNFLIGHT_SDK_ROOT). A checkout without that SDK skips them; an SDK that
# is present but lacks the file is still a failure.
import re as _re
import pytest as _pytest

_SDK_DIR = _re.compile(r"^(.*?[\\/]renpy-[0-9][0-9.]*-sdk)(?:[\\/]|$)")


def _missing_sdk(exc):
    if not isinstance(exc, FileNotFoundError) or not exc.filename:
        return None
    match = _SDK_DIR.match(os.fspath(exc.filename))
    if match and not os.path.isdir(match.group(1)):
        return os.path.basename(match.group(1))
    return None


@_pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item):
    try:
        return (yield)
    except FileNotFoundError as exc:
        sdk = _missing_sdk(exc)
        if sdk:
            raise _pytest.skip.Exception(sdk + " is not installed (set VNFLIGHT_SDK_ROOT)") from None
        raise


@_pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    try:
        return (yield)
    except FileNotFoundError as exc:
        sdk = _missing_sdk(exc)
        if sdk:
            raise _pytest.skip.Exception(sdk + " is not installed (set VNFLIGHT_SDK_ROOT)") from None
        raise


@pytest.fixture
def simulated_story_time(monkeypatch):
    """Advance only the synchronous mock reader when it would sleep."""
    import time
    from vnflight import act_settle, handlers, presentation_lane, settle

    class Clock:
        now = time.monotonic()

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            assert seconds >= 0
            self.now += seconds

        def __getattr__(self, attr):
            return getattr(time, attr)

    clock = Clock()
    for module in (handlers, act_settle, presentation_lane, settle):
        monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.fixture
def simulated_host_time(monkeypatch):
    """Advance synchronous host client and handler poll loops when they would sleep."""
    import time
    from vnflight import act_settle, cli, client, handlers, presentation_lane, settle

    class Clock:
        now = time.monotonic()

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            assert seconds >= 0
            self.now += seconds

        def __getattr__(self, attr):
            return getattr(time, attr)

    clock = Clock()
    for module in (act_settle, cli, client, handlers, presentation_lane, settle):
        monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.fixture(autouse=True)
def _forbid_network_sockets_in_specs(request, monkeypatch):
    """Canonical *_spec.py suites are strictly in-memory; fail fast and at teardown on any socket attempt."""
    if not request.path.name.endswith("_spec.py"):
        yield
        return
    from pathlib import Path
    import socket
    import threading
    import traceback

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_bind = socket.socket.bind
    violations: list[str] = []
    violations_lock = threading.Lock()

    def _in_stdlib_socketpair() -> bool:
        return any(
            Path(fr.filename).name == "socket.py" and fr.name in ("socketpair", "_fallback_socketpair")
            for fr in traceback.extract_stack()
        )

    def _forbidden_op(op: str, address: object) -> None:
        msg = f"Network socket {op} forbidden in in-memory spec test: {address!r}"
        with violations_lock:
            violations.append(msg)
        raise AssertionError(msg)

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda address, *a, **kw: _forbidden_op("create_connection", address),
    )
    monkeypatch.setattr(
        socket,
        "create_server",
        lambda address, *a, **kw: _forbidden_op("create_server", address),
    )
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda self, address: real_connect(self, address)
        if _in_stdlib_socketpair()
        else _forbidden_op("connect", address),
    )
    monkeypatch.setattr(
        socket.socket,
        "connect_ex",
        lambda self, address: real_connect_ex(self, address)
        if _in_stdlib_socketpair()
        else _forbidden_op("connect_ex", address),
    )
    monkeypatch.setattr(
        socket.socket,
        "bind",
        lambda self, address: real_bind(self, address)
        if _in_stdlib_socketpair()
        else _forbidden_op("bind", address),
    )
    monkeypatch.setattr(
        socket.socket,
        "sendto",
        lambda self, data, *args: _forbidden_op("sendto", args[-1] if args else None),
    )
    yield
    with violations_lock:
        recorded = list(violations)
    if recorded:
        pytest.fail("Forbidden network socket attempts in spec test:\n" + "\n".join(recorded))


@pytest.fixture(autouse=True)
def _cleanup_gamestate_handles(monkeypatch):
    """Close any unclosed GameState durability writer threads and playthrough log FDs after each test."""
    import weakref
    from vnflight import bridge as bridge_mod

    constructed: weakref.WeakSet = weakref.WeakSet()
    orig_init = bridge_mod.GameState.__init__

    def _tracked_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        constructed.add(self)

    monkeypatch.setattr(bridge_mod.GameState, "__init__", _tracked_init)
    try:
        yield
    finally:
        for gs in list(constructed):
            try:
                dur = getattr(gs, "_durability", None)
                if dur is not None:
                    dur.close()
            except Exception:
                pass
            try:
                close_log = getattr(gs, "_close_log", None)
                if callable(close_log):
                    close_log()
            except Exception:
                pass

