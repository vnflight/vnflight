from credential_helpers import scripted_credential
"""Tests for vnflight.lib helpers."""

import argparse
import json
import os
import stat
import sys
import time

import pytest

# Session-based lifecycle coverage: test_session_launch.py, test_session_runtime.py,
# test_mcp_session_integration.py. See LIFECYCLE_MIGRATION.md for replaced contracts.


@pytest.mark.parametrize("older_type", ["dialogue", "progress_change"])
@pytest.mark.parametrize("handback", [False, True])
def test_auto_receipt_returns_held_predecessor_before_its_menu(monkeypatch, older_type, handback):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
    older = {"type": older_type, "text": "Older", "action_id": 75, "_seq": 10}
    current = {"type": "dialogue", "text": "Reply", "action_id": 76, "_seq": 20}
    client._track_action_nonce("current", 76)

    def get(path, params=None, timeout=3):
        if path == "/state":
            return 200, {"transcript": [older, current], "event_counter": 20}
        return 200, {"transaction": {
            "action_nonce": "current", "action_id": 76,
            "transaction_state": "settled", "events": [current], "delivery_end": 1,
            "settled_pending": {"id": "next", "type": "choice_request", "choices": ["Continue"]},
        }}

    monkeypatch.setattr(client, "_get", get)
    kwargs = {"action_nonce": "current", "include_unowned_prefetch": True} if handback else {}
    result = client.wait(timeout=1, **kwargs)
    assert result.events == [older, current]
    assert result.pending["id"] == "next"
    assert client._prefetched_events == []
    assert client.wait(timeout=1, action_nonce="current").events == []


def test_auto_wait_prefix_failure_keeps_receipt_retryable(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:18385")
    client._track_action_nonce("current", 2)
    opening = {"type": "narration", "text": "Opening", "_seq": 10}
    current = {"type": "narration", "text": "Current", "_seq": 20, "action_id": 2}
    available = [False]
    acks = []

    def get(path, params=None, timeout=3):
        assert 0 < timeout <= 3
        if path == "/state":
            return (200, {"transcript": [opening, current], "event_counter": 20}) if available[0] else (0, None)
        assert path == "/transaction"
        if (params or {}).get("ack"):
            acks.append(params["ack"])
        return 200, {"transaction": {
            "action_nonce": "current", "action_id": 2,
            "transaction_state": "settled", "events": [current],
            "delivery_end": 1,
        }}

    monkeypatch.setattr(client, "_get", get)
    failed = client.wait(timeout=1)
    assert failed.events == []
    assert failed.transaction["reason"] == "story_prefix_unavailable"
    assert not acks
    assert "current" in client._active_action_nonces
    available[0] = True
    recovered = client.wait(timeout=1)
    assert recovered.events == [opening, current]
    assert acks == ["1"]


def test_explicit_nonce_wait_does_not_fetch_ordinary_prefix(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:18385")
    current = {"type": "narration", "text": "Current", "_seq": 20, "action_id": 2}

    def get(path, **kwargs):
        assert path == "/transaction"
        return 200, {"transaction": {
            "action_nonce": "current", "action_id": 2,
            "transaction_state": "settled", "events": [current],
        }}

    monkeypatch.setattr(client, "_get", get)
    assert client.wait(timeout=1, action_nonce="current").events == [current]


def test_prefix_read_reset_does_not_publish_old_transaction(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:18385")
    client._track_action_nonce("old", 2)
    old = {"type": "narration", "text": "Abandoned timeline", "_seq": 20, "action_id": 2}

    def get(path, **kwargs):
        if path == "/state":
            return 200, {"transcript": [], "event_counter": 30, "reset_generation": 2}
        return 200, {"transaction": {
            "action_nonce": "old", "action_id": 2, "reset_generation": 1,
            "transaction_state": "settled", "events": [old],
        }}

    monkeypatch.setattr(client, "_get", get)
    result = client._wait_action_transaction("old", timeout=1, include_unowned_prefetch=True)
    assert result.events == []


def test_one_shot_poll_does_not_wait_for_empty_or_delivered_rows(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:18385")
    client._record_delivered_action_events([(2, 20)])
    calls = []

    def get(path, **kwargs):
        calls.append(path)
        return 200, {"transcript": [{"type": "narration", "_seq": 20, "action_id": 2}],
                     "event_counter": 20}

    monkeypatch.setattr(client, "_get", get)
    assert client.poll(timeout=1, one_shot=True) == []
    assert calls == ["/state"]


def test_screenshot_waits_for_requested_capture(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:9999")
    requested = {}
    def command(name, **kwargs):
        assert name == "screenshot"
        requested.update(kwargs)
        return {"success": True}
    reads = []
    def get(path, **kwargs):
        reads.append(path)
        return 200, {"screenshot": "fresh" if len(reads) > 1 else "stale",
                     "capture_id": requested["capture_id"] if len(reads) > 1 else "old"}
    monkeypatch.setattr(client, "command", command)
    monkeypatch.setattr(client, "_get", get)
    assert client.screenshot() == "fresh"
    assert len(reads) == 2


def test_screenshot_does_not_return_cache_after_failed_capture(monkeypatch):
    from vnflight.client import BridgeClient
    client = BridgeClient("http://127.0.0.1:9999")
    monkeypatch.setattr(client, "command", lambda *a, **k: {"success": False})
    monkeypatch.setattr(client, "_get", lambda *a, **k: pytest.fail("read stale cache"))
    assert client.screenshot() is None
    assert client.screenshot(timeout=0) is None


@pytest.mark.parametrize("wall_jump", [-3600, 0, 3600])
def test_screenshot_missing_matching_frame_expires(monkeypatch, wall_jump):
    import types
    import vnflight.client as module
    now = [100.0]
    wall = [1700000000.0]
    def sleep(delay):
        now[0] += delay
        wall[0] += delay + wall_jump
    monkeypatch.setattr(module, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: wall[0], sleep=sleep))
    client = module.BridgeClient("http://127.0.0.1:9999")
    monkeypatch.setattr(client, "command", lambda *a, **k: {"success": True})
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, {
        "screenshot": "stale", "capture_id": "unrelated"}))
    assert client.screenshot(timeout=0.1) is None
    assert now[0] == pytest.approx(100.1)

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_src = os.path.join(_root, "src")
# Remove vnflight.py single-file module so the package is found even when this
# file runs after build tests that put the repo root first.
for _path in (_src, _root):
    if _path in sys.path:
        sys.path.remove(_path)
sys.path.insert(0, _src)
sys.path.insert(1, _root)


def _loaded_vnflight_is_the_src_package() -> bool:
    mod = sys.modules.get("vnflight")
    if mod is None:
        return True  # nothing to purge; the next import resolves via sys.path
    path = getattr(mod, "__path__", None)
    if not path:
        return False  # the root-level single-file artifact
    try:
        first = os.path.abspath(list(path)[0])
    except Exception:
        return False
    return first.startswith(os.path.abspath(_src))


def _purge_vnflight_modules() -> None:
    for name in list(sys.modules):
        if name == "vnflight" or name.startswith("vnflight."):
            del sys.modules[name]


if not _loaded_vnflight_is_the_src_package():
    _purge_vnflight_modules()


@pytest.fixture(autouse=True)
def _force_package_vnflight():
    """Keep these tests isolated from root-level vnflight.py imports.

    Purge the loaded modules ONLY when they are not the src package.  An
    unconditional purge made every later `from vnflight.client import X`
    a different class object from the one modules imported earlier in the
    session still hold (tests/test_cli.py's `cli`), so monkeypatches on
    the fresh class never reached the sessions `cli` builds.
    """
    for _path in (_src, _root):
        if _path in sys.path:
            sys.path.remove(_path)
    sys.path.insert(0, _src)
    sys.path.insert(1, _root)
    if not _loaded_vnflight_is_the_src_package():
        _purge_vnflight_modules()


def test_find_game_install_path_config_wins_over_a_same_named_dir_in_cwd(tmp_path, monkeypatch):
    """A host process's cwd may be a repository that has a mystic_cafe/
    directory; the configured launch path (another checkout) must win over it."""
    from vnflight import lib

    cwd = tmp_path / "cwd"
    (cwd / "my_game" / "game").mkdir(parents=True)
    other = tmp_path / "elsewhere" / "my_game"
    (other / "game").mkdir(parents=True)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    (sdk / "renpy.exe").write_text("", encoding="utf-8")
    from vnflight import game_discovery
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "my_game", "launch_cmd": f"{(sdk / 'renpy.exe').as_posix()} {other.as_posix()}",
         "game_dir": None}])

    assert lib._find_game_install_path("my_game", None) == other
    # Unconfigured id that is a directory: still usable, and absolute.
    assert lib._find_game_install_path("my_game_dir_only", None) is None
    (cwd / "my_game_dir_only").mkdir()
    assert lib._find_game_install_path("my_game_dir_only", None) == (cwd / "my_game_dir_only").resolve()


def test_find_game_install_path_prefers_the_project_dir_over_the_sdk_exe(tmp_path, monkeypatch):
    """Absolute SDK launch: "<sdk>/renpy.exe <project>" must resolve to the
    project, not the SDK folder (which has a game/ dir of its own; the shim
    used to be installed there)."""
    from vnflight import game_discovery, lib

    sdk = tmp_path / "renpy-8.5.2-sdk"
    (sdk / "game").mkdir(parents=True)
    exe = sdk / "renpy.exe"
    exe.write_text("", encoding="utf-8")
    project = tmp_path / "my_game"
    (project / "game").mkdir(parents=True)
    launch = f"{exe.as_posix()} {project.as_posix()}"
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "my_game", "launch_cmd": launch, "game_dir": None}])

    assert lib._find_game_install_path("my_game", None) == project


def test_find_game_install_path_packaged_exe_resolves_to_its_folder(tmp_path, monkeypatch):
    from vnflight import game_discovery, lib

    folder = tmp_path / "OwnedGame"
    (folder / "game").mkdir(parents=True)
    exe = folder / "OwnedGame.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "rw", "launch_cmd": exe.as_posix(), "game_dir": None}])

    assert lib._find_game_install_path("rw", None) == folder


def _fake_sdk(root, *, launcher=True):
    (root / "renpy").mkdir(parents=True)
    (root / "game").mkdir()
    if launcher:
        (root / "launcher" / "game").mkdir(parents=True)
    (root / "renpy.exe").write_text("", encoding="utf-8")
    (root / "renpy.py").write_text("", encoding="utf-8")
    return root


@pytest.mark.parametrize("launcher", [True, False])
@pytest.mark.parametrize("project", ["the question", "nonexistent_dir"])
def test_find_game_install_path_never_resolves_to_the_sdk(tmp_path, monkeypatch, launcher, project):
    """A mistyped or unquoted project path after renpy.exe used to fall
    back to the SDK folder, and install-shim wrote into <sdk>/game/."""
    from vnflight import game_discovery, lib

    sdk = _fake_sdk(tmp_path / "renpy-8.5.2-sdk", launcher=launcher)
    monkeypatch.setattr(game_discovery, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "my_game", "launch_cmd": f"{(sdk / 'renpy.exe').as_posix()} {project}",
         "game_dir": None}])

    assert lib._find_game_install_path("my_game", None) is None
    problem = lib.install_path_problem("my_game", None)
    assert str(sdk) in problem and "Ren'Py SDK folder, not a game" in problem
    assert str(tmp_path / project.split()[0]) in problem
    assert "quote a path that contains spaces" in problem
    # The SDK folder (and its launcher project) passed as the id is refused too.
    assert lib._find_game_install_path(str(sdk), None) is None
    assert lib.install_path_problem(str(sdk), None)
    if launcher:
        assert lib._is_renpy_sdk_dir(sdk / "launcher")


def test_is_renpy_sdk_dir_keeps_real_projects(tmp_path):
    from vnflight import lib

    sdk = _fake_sdk(tmp_path / "sdk", launcher=False)
    (sdk / "game" / "vnflight.rpy").write_text("", encoding="utf-8")
    assert lib._is_renpy_sdk_dir(sdk)  # our own leftover is no game script
    (sdk / "game" / "script.rpy").write_text("", encoding="utf-8")
    assert not lib._is_renpy_sdk_dir(sdk)  # a game named renpy.exe with scripts
    packaged = tmp_path / "Game"
    (packaged / "renpy").mkdir(parents=True)
    (packaged / "game").mkdir()
    (packaged / "game" / "archive.rpa").write_text("", encoding="utf-8")
    (packaged / "Game.exe").write_text("", encoding="utf-8")
    assert not lib._is_renpy_sdk_dir(packaged)
    assert not lib._is_renpy_sdk_dir(tmp_path / "missing")


def test_install_shim_refuses_the_sdk_folder(tmp_path, monkeypatch, capsys):
    from vnflight import cli, lib

    sdk = _fake_sdk(tmp_path / "sdk")
    (tmp_path / "vnflight.rpy").write_text("# shim\n", encoding="utf-8")
    (tmp_path / "vnflight.json").write_text(json.dumps({"games": {"spaces": {
        "launch": f"{(sdk / 'renpy.exe').as_posix()} the question"}}}), encoding="utf-8")
    from vnflight import game_discovery
    monkeypatch.setattr(game_discovery, "_find_project_root", lambda: tmp_path)
    args = argparse.Namespace(game="spaces", games_dir=str(tmp_path), yes=True,
                              always_on=None, no_mods=False, json=False)
    rc = cli.cmd_install_shim(args, None)
    out = capsys.readouterr().out
    assert rc == 1
    assert "Ren'Py SDK folder, not a game" in out
    assert list((sdk / "game").iterdir()) == []


def test_session_launch_refuses_the_sdk_folder(tmp_path, monkeypatch):
    from vnflight import game_discovery, lib
    from vnflight.credentials import CredentialError
    from vnflight.session_runtime import prepare_session_launch

    sdk = _fake_sdk(tmp_path / "sdk")
    fake_games = lambda games_dir=None: [
        {"id": "baddir", "launch_cmd": f"{(sdk / 'renpy.exe').as_posix()} nonexistent_dir",
         "game_dir": None}]
    monkeypatch.setattr(lib, "discover_games", fake_games)
    monkeypatch.setattr(game_discovery, "discover_games", fake_games)
    with pytest.raises(CredentialError, match="Ren'Py SDK folder, not a game"):
        prepare_session_launch("baddir", str(tmp_path))


def test_parse_launch_cmd_keeps_windows_backslash_paths(monkeypatch):
    from vnflight import game_discovery, lib

    monkeypatch.setattr(game_discovery, "IS_WINDOWS", True)
    parts = lib._parse_launch_cmd(r"C:\Games\sdk\renpy.exe C:\Games\my_game")
    assert parts == [r"C:\Games\sdk\renpy.exe", r"C:\Games\my_game"]
    quoted = lib._parse_launch_cmd(r'"C:\Program Files\sdk\renpy.exe" "C:\My Games\vn"')
    assert quoted == [r"C:\Program Files\sdk\renpy.exe", r"C:\My Games\vn"]


def test_find_game_install_path_prefers_configured_game_dir(tmp_path, monkeypatch):
    from vnflight import game_discovery, lib

    game_dir = tmp_path / "local_game"
    game_dir.mkdir()
    sdk_dir = tmp_path / "renpy-sdk"
    sdk_dir.mkdir()

    monkeypatch.setattr(game_discovery, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        game_discovery,
        "discover_games",
        lambda games_dir=None: [
            {
                "id": "configured_game",
                "launch_cmd": "renpy-sdk/renpy.exe local_game",
                "game_dir": "local_game",
            }
        ],
    )

    assert lib._find_game_install_path("configured_game", None) == game_dir


def test_find_project_root_prefers_parent_config_over_source_bridge(
    tmp_path, monkeypatch,
):
    from vnflight import game_discovery, lib

    source_package = tmp_path / "src" / "vnflight"
    source_package.mkdir(parents=True)
    (tmp_path / "src" / "bridge").mkdir()
    (tmp_path / "vnflight.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(game_discovery, "__file__", str(source_package / "game_discovery.py"))

    assert lib._find_project_root() == tmp_path














def test_single_file_artifact_is_none_in_package_mode():
    from vnflight import lib

    # These tests run against the src/vnflight package, whose modules have
    # __package__ == "vnflight" — never the flat single-file build.
    assert lib._single_file_artifact() is None


def test_single_file_artifact_detects_flat_deployment(monkeypatch):
    from pathlib import Path

    from vnflight import lib

    # In the built vnflight.py all module bodies share the artifact's
    # globals: __package__ is empty and __file__ is the artifact itself.
    monkeypatch.setattr(lib, "__package__", "")
    result = lib._single_file_artifact()

    assert result == Path(lib.__file__).resolve()








class _FakeProc:
    def __init__(self, stdout):
        self.stdout = stdout
        self.returncode = 0


@pytest.mark.parametrize("state,expected", [("alive", True), ("unknown", True), ("dead", False)])
def test_is_process_alive_delegates_and_fails_closed(monkeypatch, state, expected):
    from vnflight import lib
    observed = []
    monkeypatch.setattr(lib, "pid_state", lambda pid: observed.append(pid) or state)
    assert lib._is_process_alive(4321) is expected
    assert observed == [4321]


def test_launch_payload_carries_debug_settings(tmp_path):
    """Per-game debug / debug_logs reach the shim through the launch file
    (launcher-mediated games never see our environment)."""
    from vnflight import lib

    (tmp_path / "game").mkdir()
    path, warning = lib._write_launch_file(
        tmp_path, "http://127.0.0.1:8385", shim_token="t",
        launch_id="abc", debug=True, debug_logs=str(tmp_path / "dbg"),
    )
    import json as _json
    payload = _json.loads(open(path, encoding="utf-8").read())
    assert payload["debug"] is True
    assert payload["debug_logs"] == str(tmp_path / "dbg")

    path, _ = lib._write_launch_file(
        tmp_path, "http://127.0.0.1:8385", shim_token="t", launch_id="abd",
        claim_wait=0,
    )
    payload = _json.loads(open(path, encoding="utf-8").read())
    assert "debug" not in payload and "debug_logs" not in payload


# ---------------------------------------------------------------------------
# Per-game bridge config (infer_endings) — lookup + launch push
# ---------------------------------------------------------------------------


def test_extract_bridge_config_only_known_keys():
    from vnflight import lib

    game_cfg = {
        "name": "Owned Game Two",
        "launch": "steam://rungameid/1",
        "infer_endings": False,
    }
    assert lib.extract_bridge_config(game_cfg) == {"infer_endings": False}
    assert lib.extract_bridge_config({"name": "Owned Game"}) == {}


def test_discover_games_carries_bridge_config(monkeypatch, tmp_path):
    from vnflight import game_discovery, lib

    monkeypatch.setattr(game_discovery, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(game_discovery, "_load_config", lambda games_dir=None: {
        "games": {
            "owned_game_two": {
                "name": "Owned Game Two",
                "launch": "steam://rungameid/1",
                "infer_endings": False,
            },
            "owned_game": {"name": "Owned Game", "launch": "og.exe"},
        }
    })

    games = {g["id"]: g for g in lib.discover_games()}

    assert games["owned_game_two"]["bridge_config"] == {
        "infer_endings": False}
    assert games["owned_game"]["bridge_config"] == {}


# ---------------------------------------------------------------------------
# Runtime state location (per-user data dir + legacy migration)
# ---------------------------------------------------------------------------


def test_user_data_dir_env_override(monkeypatch, tmp_path):
    from vnflight import lib

    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "custom"))
    assert lib.user_data_dir() == tmp_path / "custom"


def test_user_data_dir_windows_uses_localappdata(monkeypatch, tmp_path):
    from vnflight import lib

    monkeypatch.delenv("VNFLIGHT_DATA_DIR", raising=False)
    monkeypatch.setattr(lib.platform, "system", lambda: "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    assert lib.user_data_dir() == tmp_path / "AppData" / "Local" / "vnflight"


def test_user_data_dir_linux_uses_xdg(monkeypatch, tmp_path):
    from vnflight import lib

    monkeypatch.delenv("VNFLIGHT_DATA_DIR", raising=False)
    monkeypatch.setattr(lib.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert lib.user_data_dir() == tmp_path / "xdg" / "vnflight"


def test_default_state_dir_not_inside_package(monkeypatch, tmp_path):
    """Runtime state must not be written into the installed package
    directory — that breaks pip installs into site-packages."""
    from vnflight import lib

    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    state_dir = lib.default_state_dir()
    assert state_dir == str(tmp_path / "data")
    assert os.path.isdir(state_dir)
    pkg_dir = os.path.dirname(os.path.abspath(lib.__file__))
    assert os.path.abspath(state_dir) != pkg_dir


def test_runtime_log_dir_routes_package_root_to_data_dir(monkeypatch, tmp_path):
    from pathlib import Path

    from vnflight import lib

    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    pkg_dir = Path(lib.__file__).resolve().parent

    # Fallback root == package dir (pip install, no project around):
    # logs must NOT be written next to the package.
    assert lib._runtime_log_dir(pkg_dir) == tmp_path / "data" / "logs"

    # A real project root keeps the historical bridge/logs location.
    project_root = tmp_path / "project"
    project_root.mkdir()
    assert lib._runtime_log_dir(project_root) == project_root / "bridge" / "logs"


# ---------------------------------------------------------------------------
# Launch-file handshake (steam:// / goggalaxy:// launches don't inherit env)
# ---------------------------------------------------------------------------


def _make_install_root(tmp_path):
    install_root = tmp_path / "SlayThePrincess"
    (install_root / "game").mkdir(parents=True)
    return install_root


def test_write_launch_file_atomic_with_contents(tmp_path, monkeypatch):
    """The launch file is written tmp-then-os.replace with all values."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    replaces = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replaces.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(lib.os, "replace", spy_replace)

    before = time.time()
    path, warning = lib._write_launch_file(
        install_root,
        "http://127.0.0.1:9611",
        shim_token="tok-123",
        save_slot="slot-a",
        move_host_pointer=False,
    )

    assert warning is None
    target = install_root / "game" / "vnflight_launch.json"
    assert path == str(target)
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["bridge_url"] == "http://127.0.0.1:9611"
    assert data["shim_token"] == "tok-123"
    assert data["save_slot"] == "slot-a"
    assert data["move_host_pointer"] is False
    assert before <= data["written_at"] <= time.time()
    # Atomicity: content lands via a tmp file + os.replace, no leftovers.
    assert len(replaces) == 1
    assert replaces[0][1] == str(target)
    assert replaces[0][0] != str(target)
    leftovers = [
        p.name
        for p in (install_root / "game").iterdir()
        if p.name not in {
            lib.LAUNCH_FILE_NAME,
            lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX,
        }
    ]
    assert leftovers == []


def test_write_launch_file_always_includes_bridge_url(tmp_path):
    """Even a default-port launch records bridge_url -- a fresh file must
    fully describe this launch (env may be stale or absent)."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    path, warning = lib._write_launch_file(
        install_root, lib.DEFAULT_BRIDGE_URL, shim_token=None, save_slot=None
    )

    assert warning is None
    data = json.loads((install_root / "game" / lib.LAUNCH_FILE_NAME).read_text(
        encoding="utf-8"))
    assert data["bridge_url"] == lib.DEFAULT_BRIDGE_URL
    assert "shim_token" not in data
    assert "save_slot" not in data
    assert data["written_at"] > 0


def test_write_launch_file_waits_out_unclaimed_fresh_file(tmp_path):
    """A fresh, UNCLAIMED file means some game is still booting toward it.
    With waiting disabled we overwrite anyway -- but say so, and the warning
    has to read sensibly even though the file WAS written."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": time.time(),
    }), encoding="utf-8")

    path, warning = lib._write_launch_file(
        install_root, "http://127.0.0.1:9612", claim_wait=0
    )

    assert path == str(target)
    assert warning
    assert "WAS written" in warning
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["bridge_url"] == "http://127.0.0.1:9612"


def test_write_launch_file_claimed_file_does_not_block(tmp_path):
    """Once a shim stamps claimed_by, that launch is settled -- write now."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": time.time(),
        "claimed_by": 4321,
        "claimed_at": time.time(),
    }), encoding="utf-8")

    started = time.monotonic()
    path, warning = lib._write_launch_file(install_root, "http://127.0.0.1:9612")

    assert warning is None
    assert path == str(target)
    assert time.monotonic() - started < 1.0, "a claimed file must not be waited on"
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["bridge_url"] == "http://127.0.0.1:9612"
    assert "claimed_by" not in data  # fresh launch, fresh (unclaimed) file


def test_write_launch_file_stale_file_does_not_block(tmp_path):
    """An old file is a launch that never arrived -- never wait on it."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": time.time() - (lib.LAUNCH_CLAIM_FRESH_HORIZON + 60),
    }), encoding="utf-8")

    started = time.monotonic()
    path, warning = lib._write_launch_file(install_root, "http://127.0.0.1:9612")

    assert warning is None
    assert path == str(target)
    assert time.monotonic() - started < 1.0
    assert json.loads(target.read_text(encoding="utf-8"))["bridge_url"] == (
        "http://127.0.0.1:9612")


def test_write_launch_file_proceeds_once_claim_lands(tmp_path):
    """The real path: the other game boots, claims, and we write straight
    after -- well inside the deadline and with nothing to warn about."""
    import threading

    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": time.time(),
    }), encoding="utf-8")

    def claim_later():
        time.sleep(0.3)
        data = json.loads(target.read_text(encoding="utf-8"))
        data["claimed_by"] = 4321
        data["claimed_at"] = time.time()
        target.write_text(json.dumps(data), encoding="utf-8")

    claimer = threading.Thread(target=claim_later)
    claimer.start()
    try:
        started = time.monotonic()
        path, warning = lib._write_launch_file(
            install_root, "http://127.0.0.1:9612", claim_wait=2.0
        )
        elapsed = time.monotonic() - started
    finally:
        claimer.join()

    assert warning is None
    assert path == str(target)
    assert 0.2 < elapsed < 1.8, f"waited {elapsed:.2f}s"
    assert json.loads(target.read_text(encoding="utf-8"))["bridge_url"] == (
        "http://127.0.0.1:9612")


@pytest.mark.parametrize("released", [True, False])
def test_launch_file_write_waits_briefly_for_a_reader(tmp_path, monkeypatch, released):
    from types import SimpleNamespace
    from vnflight import jsonl_store, lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text("{}", encoding="utf-8")
    replace, now, attempts = os.replace, [0.0], []

    def held(source, destination):
        attempts.append(now[0])
        if not released or len(attempts) < 3:
            error = PermissionError(13, "Access is denied")
            error.winerror = 5
            raise error
        replace(source, destination)

    monkeypatch.setattr(os, "replace", held)
    monkeypatch.setattr(jsonl_store, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay)))
    path, warning = lib._write_launch_file(install_root, "http://127.0.0.1:9701", claim_wait=0)
    if released:
        assert path == str(target) and len(attempts) == 3
        assert json.loads(target.read_text(encoding="utf-8"))["bridge_url"] == "http://127.0.0.1:9701"
    else:
        assert path is None and "Access is denied" in warning
        assert 0.5 < now[0] < 2 and target.read_text(encoding="utf-8") == "{}"
    assert not list(target.parent.glob("*.tmp-*"))


def test_write_launch_file_serializes_concurrent_writers(tmp_path):
    """A concurrent-writer repro, made deterministic.

    Two launcher threads write the SAME game's launch file at once while a
    third thread plays the booting shim, stamping claimed_by shortly after
    each file appears.  Unserialized, both writers see a safe state, both
    write, only one bridge_url survives and the shim claims once.  Serialized,
    the second writer waits behind the first, sees the first's file, waits for
    ITS claim, and only then overwrites -- so the shim claims BOTH urls in
    completion order and the surviving file is the second writer's, intact.
    """
    import threading

    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    urls = {
        "a": "http://127.0.0.1:9701",
        "b": "http://127.0.0.1:9702",
    }
    results = {}
    completions = []
    completions_lock = threading.Lock()
    barrier = threading.Barrier(2)
    stop = threading.Event()
    claims = []

    def writer(name):
        barrier.wait()
        path, warning = lib._write_launch_file(
            install_root, urls[name], claim_wait=1.5
        )
        with completions_lock:
            completions.append((name, time.monotonic()))
            results[name] = (path, warning)

    def shim():
        """Claim any fresh unclaimed file, 0.25s after spotting it."""
        seen = set()
        while not stop.is_set():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.02)
                continue
            url = data.get("bridge_url")
            if "claimed_by" in data or url in seen:
                time.sleep(0.02)
                continue
            time.sleep(0.25)  # a real game needs time to boot before claiming
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if "claimed_by" in data or data.get("bridge_url") != url:
                continue
            data["claimed_by"] = 4321
            data["claimed_at"] = time.time()
            target.write_text(json.dumps(data), encoding="utf-8")
            seen.add(url)
            claims.append(url)

    claimer = threading.Thread(target=shim, daemon=True)
    claimer.start()
    threads = [threading.Thread(target=writer, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    try:
        for t in threads:
            t.join(timeout=20)
            assert not t.is_alive(), "a writer never returned -- deadlock?"
        # Let the shim finish claiming the second file before shutting it down.
        waited = time.monotonic()
        while len(claims) < 2 and time.monotonic() - waited < 3.0:
            time.sleep(0.02)
    finally:
        stop.set()
        claimer.join(timeout=5)

    # Both launches got their file written, neither timed out on the claim.
    assert set(results) == {"a", "b"}
    for name in ("a", "b"):
        path, warning = results[name]
        assert path == str(target), f"{name}: {warning}"
        assert warning is None, f"{name} warned: {warning}"

    order = [name for name, _ in sorted(completions, key=lambda x: x[1])]
    # Serialization evidence: the shim claimed BOTH urls, in completion order
    # (a racing pair would clobber one another and only ever be claimed once),
    # and the second writer finished a claim-delay after the first.
    assert claims == [urls[order[0]], urls[order[1]]], claims
    stamps = sorted(t for _, t in completions)
    assert stamps[1] - stamps[0] >= 0.2, (
        f"writers did not serialize: {stamps[1] - stamps[0]:.3f}s apart")

    # No corruption, and the last writer owns the file.
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["bridge_url"] == urls[order[1]]
    leftovers = [
        p.name
        for p in (install_root / "game").iterdir()
        if p.name not in {
            lib.LAUNCH_FILE_NAME,
            lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX,
        }
    ]
    assert leftovers == [], leftovers


def test_launch_tmp_paths_are_unique_per_thread_and_call(tmp_path):
    """Tmp names must not collide across threads in ONE process.

    The in-process lock makes two writers genuinely concurrent inside the
    write impossible, so this pins the name generator directly (the simpler,
    sufficient option offered in the brief): repeat calls on one thread and
    calls from different threads all differ.
    """
    import threading

    from vnflight import lib

    game_dir = _make_install_root(tmp_path) / "game"
    names = []
    names_lock = threading.Lock()

    def generate():
        got = [str(lib._launch_tmp_path(game_dir)) for _ in range(5)]
        with names_lock:
            names.extend(got)

    threads = [threading.Thread(target=generate) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(names) == 20
    assert len(set(names)) == 20, "tmp names collided"
    assert all(str(os.getpid()) in n for n in names)


def _lock_path(install_root):
    from vnflight import lib

    return install_root / "game" / (
        lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX)


def test_write_launch_file_waits_for_advisory_lock_holder(tmp_path):
    """A contender waits for the OS lock even with claim waiting disabled."""
    import threading

    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    lock_path = _lock_path(install_root)
    holder, warning = lib._acquire_launch_lockfile(lock_path, 45.0)
    assert holder is not None and warning is None
    result = {}

    def contend():
        started = time.monotonic()
        result["path"], result["warning"] = lib._write_launch_file(
            install_root, "http://127.0.0.1:9612", claim_wait=0
        )
        result["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=contend)
    thread.start()
    try:
        time.sleep(0.35)
        assert thread.is_alive(), "contender bypassed a held advisory lock"
    finally:
        lib._release_launch_lockfile(holder, lock_path)
        thread.join(timeout=20)
    assert not thread.is_alive(), "the contender never returned"

    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    assert result["path"] == str(target), result["warning"]
    assert result["warning"] is None
    assert result["elapsed"] >= 0.3, (
        f"did not wait out the holder's expiry: {result['elapsed']:.2f}s")
    assert lock_path.exists(), "the persistent coordination file disappeared"


def test_advisory_lock_is_released_when_holder_descriptor_closes(tmp_path):
    """Process death closes descriptors, so no stale-lock stealing is needed."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    lock_path = _lock_path(install_root)
    holder, warning = lib._acquire_launch_lockfile(lock_path, 45.0)
    assert holder is not None and warning is None
    os.close(holder)  # simulate abrupt process exit without explicit unlock

    replacement, warning = lib._acquire_launch_lockfile(lock_path, 0.0)
    assert replacement is not None and warning is None
    lib._release_launch_lockfile(replacement, lock_path)


def test_two_advisory_lock_contenders_serialize_after_holder_exits(tmp_path):
    """Two waiters cannot both acquire when a crashed holder releases."""
    import threading

    from vnflight import lib

    lock_path = _lock_path(_make_install_root(tmp_path))
    holder, warning = lib._acquire_launch_lockfile(lock_path, 45.0)
    assert holder is not None and warning is None
    barrier = threading.Barrier(2)
    guard = threading.Lock()
    active = 0
    max_active = 0
    results = []

    def contend():
        nonlocal active, max_active
        barrier.wait()
        acquired, got_warning = lib._acquire_launch_lockfile(lock_path, 0.0)
        if acquired is None or got_warning is not None:
            with guard:
                results.append((False, got_warning))
            return
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.15)
        with guard:
            active -= 1
            results.append((True, None))
        lib._release_launch_lockfile(acquired, lock_path)

    threads = [threading.Thread(target=contend) for _ in range(2)]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    lib._release_launch_lockfile(holder, lock_path)
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert results == [(True, None), (True, None)]
    assert max_active == 1


def test_advisory_lock_serializes_a_separate_process(tmp_path):
    """The coordination primitive is process-wide, not merely thread-local."""
    import subprocess

    from vnflight import lib

    lock_path = _lock_path(_make_install_root(tmp_path))
    holder, warning = lib._acquire_launch_lockfile(lock_path, 45.0)
    assert holder is not None and warning is None
    code = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(_src)!r}); "
        "from vnflight import lib; "
        "fd, warning = lib._acquire_launch_lockfile(Path(sys.argv[1]), 0.0); "
        "print('acquired' if fd is not None else warning, flush=True); "
        "lib._release_launch_lockfile(fd, Path(sys.argv[1]))"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.35)
        assert child.poll() is None, "child bypassed a lock held by this process"
    finally:
        lib._release_launch_lockfile(holder, lock_path)
    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stderr
    assert stdout.strip() == "acquired"


def test_remove_launch_file_only_when_current_payload_is_owned(tmp_path):
    from vnflight import lib

    game_dir = _make_install_root(tmp_path) / "game"
    target = game_dir / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:18385-b",
        "shim_token": "token-b",
        "written_at": time.time(),
    }), encoding="utf-8")

    removed, warning = lib._remove_launch_file_if_owned(
        str(target), "http://127.0.0.1:18385-a", shim_token="token-a"
    )
    assert removed is False and warning is None
    assert target.exists(), "an older slot removed the newer slot's handshake"

    removed, warning = lib._remove_launch_file_if_owned(
        str(target), "http://127.0.0.1:18385-b", shim_token="wrong-token"
    )
    assert removed is False and warning is None
    assert target.exists()

    removed, warning = lib._remove_launch_file_if_owned(
        str(target), "http://127.0.0.1:18385-b", shim_token="token-b"
    )
    assert removed is True and warning is None
    assert not target.exists()


def test_remove_launch_file_rechecks_owner_after_waiting_for_writer(tmp_path):
    """Cleanup queued behind a writer judges the generation left by it."""
    import threading

    from vnflight import lib

    game_dir = _make_install_root(tmp_path) / "game"
    target = game_dir / lib.LAUNCH_FILE_NAME
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:18385-a",
        "shim_token": "token-a",
        "written_at": time.time(),
    }), encoding="utf-8")
    lock_path = game_dir / (lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX)
    holder, warning = lib._acquire_launch_lockfile(lock_path, 0.0)
    assert holder is not None and warning is None
    result = {}

    def clean_old_slot():
        result["value"] = lib._remove_launch_file_if_owned(
            str(target), "http://127.0.0.1:18385-a", shim_token="token-a"
        )

    thread = threading.Thread(target=clean_old_slot)
    thread.start()
    time.sleep(0.25)
    assert thread.is_alive()
    target.write_text(json.dumps({
        "bridge_url": "http://127.0.0.1:18385-b",
        "shim_token": "token-b",
        "written_at": time.time(),
    }), encoding="utf-8")
    lib._release_launch_lockfile(holder, lock_path)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert result["value"] == (False, None)
    assert json.loads(target.read_text(encoding="utf-8"))["bridge_url"] == (
        "http://127.0.0.1:18385-b")


def test_write_launch_file_releases_lock_on_failure(tmp_path, monkeypatch):
    """A failed write must not leave the lock (or a tmp file) behind, and it
    must not swallow the failure either."""
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    game_dir = install_root / "game"
    lock_path = game_dir / (lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX)
    real_dump = json.dump

    def boom(*args, **kwargs):
        raise OSError("disk on fire")

    monkeypatch.setattr(lib.json, "dump", boom)
    path, warning = lib._write_launch_file(install_root, "http://127.0.0.1:9611")
    assert path is None
    assert "could not write" in warning
    assert lock_path.exists(), "persistent lockfile should remain"

    # An UNEXPECTED exception must propagate untouched and still release.
    def worse(*args, **kwargs):
        raise RuntimeError("nope")

    monkeypatch.setattr(lib.json, "dump", worse)
    with pytest.raises(RuntimeError):
        lib._write_launch_file(install_root, "http://127.0.0.1:9611")
    assert lock_path.exists(), "persistent lockfile should remain"

    monkeypatch.setattr(lib.json, "dump", real_dump)
    path, warning = lib._write_launch_file(install_root, "http://127.0.0.1:9612")
    assert path == str(game_dir / lib.LAUNCH_FILE_NAME)
    assert warning is None
    leftovers = [
        p.name for p in game_dir.iterdir()
        if p.name not in {
            lib.LAUNCH_FILE_NAME,
            lib.LAUNCH_FILE_NAME + lib.LAUNCH_LOCK_SUFFIX,
        }
    ]
    assert leftovers == [], leftovers


def test_write_launch_file_missing_game_dir_warns(tmp_path):
    from vnflight import lib

    path, warning = lib._write_launch_file(
        tmp_path / "NoSuchGame", "http://127.0.0.1:9611"
    )
    assert path is None
    assert "game/ directory" in warning

    path, warning = lib._write_launch_file(None, "http://127.0.0.1:9611")
    assert path is None
    assert warning


def test_launch_write_prunes_stale_registration_receipts(tmp_path):
    from vnflight import lib

    install_root = _make_install_root(tmp_path)
    receipt = install_root / "game" / "vnflight_registration_abandoned.json"
    receipt.write_text("{}", encoding="utf-8")
    old = time.time() - lib.LAUNCH_CLAIM_FRESH_HORIZON - 10
    os.utime(receipt, (old, old))

    path, warning = lib._write_launch_file(
        install_root, "http://127.0.0.1:8385", launch_id="fresh",
    )
    assert path is not None
    assert warning is None
    assert not receipt.exists()


def test_launch_preflight_does_not_wait_for_handoff_writer(monkeypatch, tmp_path):
    from vnflight import launch_lock, lib

    install_root = _make_install_root(tmp_path)
    monkeypatch.setattr(
        launch_lock, "_acquire_launch_lockfile",
        lambda *a, **k: pytest.fail("advisory probe waited on launch lock"),
    )
    monkeypatch.setattr(
        launch_lock, "_launch_write_lock",
        lambda *a, **k: pytest.fail("advisory probe waited on process lock"),
    )

    assert lib._probe_launch_file_writable(install_root) is None


def test_launch_preflight_does_not_apply_windows_readonly_rule_on_posix(
    monkeypatch, tmp_path,
):
    from vnflight import launch_lock, lib

    install_root = _make_install_root(tmp_path)
    target = install_root / "game" / lib.LAUNCH_FILE_NAME
    target.write_text("{}", encoding="utf-8")
    target.chmod(stat.S_IRGRP | stat.S_IWGRP)
    monkeypatch.setattr(launch_lock.os, "name", "posix")
    monkeypatch.setattr(
        launch_lock, "_acquire_launch_lockfile", lambda path, wait: (None, None)
    )
    monkeypatch.setattr(launch_lock, "_release_launch_lockfile", lambda lock, path: None)

    try:
        assert lib._probe_launch_file_writable(install_root) is None
    finally:
        target.chmod(stat.S_IWRITE | stat.S_IREAD)


# ---------------------------------------------------------------------------
# Slot-token persistence (bridge sharing between MCP clients)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('payload', [b'\xff', b'[]', b'null', b'{"bridge":[]}', b'{"bridge":{"cursor":"bad"}}',
    b'{"bridge":{"active_actions":[1]}}', b'{"bridge":{"rendered_epoch":5}}',
    b'[' * 1500 + b']' * 1500])
def test_client_state_quarantines_invalid_continuations(tmp_path, payload):
    from vnflight.lib import ClientState, STATE_FILENAME
    target = tmp_path/STATE_FILENAME
    target.write_bytes(payload)
    state = ClientState(str(tmp_path))
    assert state.get_cursor('bridge') == 0
    assert next(tmp_path.glob(STATE_FILENAME + '.corrupt-*')).read_bytes() == payload
    state.set_cursor('bridge', 4)
    state.save()
    assert ClientState(str(tmp_path)).get_cursor('bridge') == 4


def test_client_state_deferred_events_roundtrip(tmp_path):
    from vnflight.lib import ClientState

    rows = [{"type": "narration", "text": "x", "_seq": 41}]
    state = ClientState(str(tmp_path))
    state.set_cursor("http://b/slot-1", 45)
    state.set_deferred_events("http://b/slot-1", rows + ["not a row"])
    state.save()

    reloaded = ClientState(str(tmp_path))
    assert reloaded.get_cursor("http://b/slot-1") == 45
    assert reloaded.get_deferred_events("http://b/slot-1") == rows
    assert reloaded.get_deferred_events("http://b/other") == []

    reloaded.set_deferred_events("http://b/slot-1", [])
    reloaded.save()
    assert ClientState(str(tmp_path)).get_deferred_events("http://b/slot-1") == []


def test_client_state_delivered_action_events_roundtrip(tmp_path):
    from vnflight.lib import ClientState

    state = ClientState(str(tmp_path))
    assert state.get_delivered_action_events("http://b/slot-1") == {
        "reset_generation": None, "ownership": []}
    state.set_delivered_action_events("http://b/slot-1", {
        "reset_generation": 3,
        "ownership": [(3, 7, 41), [3, 7, 42], "junk", [1, 2]],
    })
    state.save()

    reloaded = ClientState(str(tmp_path))
    assert reloaded.get_delivered_action_events("http://b/slot-1") == {
        "reset_generation": 3, "ownership": [[3, 7, 41], [3, 7, 42]]}
    assert reloaded.get_delivered_action_events("http://b/other") == {
        "reset_generation": None, "ownership": []}

    reloaded.set_delivered_action_events("http://b/slot-1", {})
    reloaded.save()
    assert ClientState(str(tmp_path)).get_delivered_action_events("http://b/slot-1") == {
        "reset_generation": None, "ownership": []}




def test_client_state_parallel_saves_merge_distinct_slot_cursors(tmp_path):
    from vnflight.lib import ClientState

    url = "http://127.0.0.1:8385"
    first = ClientState(str(tmp_path))
    second = ClientState(str(tmp_path))
    first.set_cursor(url + "/1", 12)
    second.set_cursor(url + "/2", 34)

    first.save()
    second.save()

    reloaded = ClientState(str(tmp_path))
    assert reloaded.get_cursor(url + "/1") == 12
    assert reloaded.get_cursor(url + "/2") == 34


def test_client_state_mutations_preserve_additions_and_apply_deletions(tmp_path):
    from vnflight.lib import ClientState

    url = "http://127.0.0.1:8385"
    seed = ClientState(str(tmp_path))
    seed.set_cursor(url + "/1", 12)
    seed.set_deferred_events(url + "/1", [{"text": "held"}])
    seed.save()

    first = ClientState(str(tmp_path))
    second = ClientState(str(tmp_path))
    first.set_cursor(url + "/2", 34)
    second.clear(url + "/1")
    first.save()
    second.save()

    reloaded = ClientState(str(tmp_path))
    assert reloaded.get_cursor(url + "/1") == 0
    assert reloaded.get_deferred_events(url + "/1") == []
    assert reloaded.get_cursor(url + "/2") == 34










def test_client_state_clear_all_persists(tmp_path):
    from vnflight.lib import ClientState

    state = ClientState(str(tmp_path))
    state.set_cursor("http://127.0.0.1:18385", 42)
    state.save()
    state.clear()
    state.save()

    assert ClientState(str(tmp_path)).data == {"http://127.0.0.1:18385": {}}


@pytest.mark.parametrize("has_mutation", [False, True])
def test_client_state_read_failure_preserves_disk_and_retry(tmp_path, monkeypatch, has_mutation):
    from pathlib import Path
    from vnflight.lib import ClientState

    state = ClientState(str(tmp_path))
    state.set_cursor("http://127.0.0.1:18385-b/1", 99)
    state.set_deferred_events("http://127.0.0.1:18385-b/1", [
        {"type": "narration", "text": "held", "_seq": 100}])
    state.save()
    if has_mutation:
        state.set_cursor("http://127.0.0.1:18385-a/1", 7)
    target = Path(state.path)
    before = target.read_bytes()
    original_open = Path.open

    def deny_state_read(path, mode="r", *args, **kwargs):
        if path == target and mode == "r":
            raise PermissionError("temporary sharing violation")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", deny_state_read)
        with pytest.raises(PermissionError, match="sharing violation"):
            state.save()
        assert target.read_bytes() == before

    # A failed checkpoint must retain its pending changes and release its lock.
    state.save()
    reloaded = ClientState(str(tmp_path))
    assert reloaded.get_cursor("http://127.0.0.1:18385-b/1") == 99
    assert reloaded.get_deferred_events("http://127.0.0.1:18385-b/1")[0]["text"] == "held"
    assert reloaded.get_cursor("http://127.0.0.1:18385-a/1") == (7 if has_mutation else 0)




def test_launch_game_refuses_a_stale_shim(monkeypatch):
    """A game whose installed shim has drifted from the repo must not launch.

    Regression guard for 2026-08-01: Mystic Café ran a four-day-old shim, every
    `act(..., wait:true)` timed out while the click still landed, and two
    investigations were spent on the symptom because nothing compared the files.
    """
    from vnflight import lib

    monkeypatch.setattr(
        lib, "shim_report",
        lambda *a, **k: ("REFUSED: stale shim" + chr(10) + "  fix: install-shim", None))
    ok, message, slot_id = lib.launch_game(
        "owned_game", "http://127.0.0.1:8777", None, False, False,
        client_state=object(),
    )
    assert ok is False
    assert "REFUSED" in message and "install-shim" in message
    assert slot_id is None


def test_shim_status_fails_open_when_the_source_shim_is_absent(tmp_path):
    """No repo/release shim to compare against => report, never block.

    This is the two-file release case: if vnflight.rpy isn't found next to
    vnflight.py we cannot know whether the game is current, and refusing to
    launch on "I don't know" would be worse than proceeding.
    """
    from vnflight import lib

    st = lib.shim_status("owned_game", games_dir=str(tmp_path))
    assert st["checked"] is False
    assert st["reason"]
    assert lib.stale_shim_error("owned_game", games_dir=str(tmp_path)) is None


def test_stale_shim_gate_honours_the_override(monkeypatch, tmp_path):
    """VNFLIGHT_ALLOW_STALE_SHIM=1 lets a deliberately-modified shim run."""
    from vnflight import lib

    monkeypatch.setattr(lib, "shim_status",
                        lambda *a, **k: {"checked": True, "ok": False,
                                         "reason": None, "stale": ["vnflight.rpy"],
                                         "missing": [], "files": [
                                             {"name": "vnflight.rpy", "state": "stale",
                                              "installed": "aaaa", "expected": "bbbb"}]})
    assert lib.stale_shim_error("owned_game") is not None
    monkeypatch.setenv(lib.ALLOW_STALE_SHIM_ENV, "1")
    assert lib.stale_shim_error("owned_game") is None


def test_shim_status_reports_a_mod_whose_source_is_missing(tmp_path, monkeypatch):
    """A configured mod with no source must be REPORTED, not silently passed.

    The installer treats a missing mod source as a config error. Dropping it
    here would let a release or partial checkout approve an arbitrary installed
    copy while never having compared it.
    """
    from vnflight import lib

    root = tmp_path / "repo"
    (root).mkdir()
    (root / "vnflight.rpy").write_text("shim source\n", encoding="utf-8")
    game = tmp_path / "game_install"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").write_text("shim source\n", encoding="utf-8")
    (game / "game" / "vnf_ghost.rpy").write_text("whatever\n", encoding="utf-8")

    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: game)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *a, **k: (
        {"games": {"g": {"mods": [{"source": "mods/ghost.rpy", "target": "vnf_ghost.rpy"}]}}},
        None,
    ))

    st = lib.shim_status("g", games_dir=str(root))
    assert st["checked"] is True
    assert "vnf_ghost.rpy" in st["unchecked"]
    assert "could not verify" in (st["reason"] or "")
    # fail-open: an unverifiable mod does not block the launch...
    assert lib.stale_shim_error("g", games_dir=str(root)) is None
    # ...but it MUST still reach the operator. Recording it in the status dict
    # was not enough: production callers only consult the gate, so the note has
    # its own accessor that the launch paths print.
    warn = lib.shim_warning("g", games_dir=str(root))
    assert warn and "vnf_ghost.rpy" in warn and "not compared" in warn


def test_shim_warning_is_silent_when_everything_was_compared(tmp_path, monkeypatch):
    """No warning noise when the check actually verified every configured file."""
    from vnflight import lib

    root = tmp_path / "repo"
    root.mkdir()
    (root / "vnflight.rpy").write_text("shim source" + chr(10), encoding="utf-8")
    game = tmp_path / "game_install"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").write_text("shim source" + chr(10), encoding="utf-8")

    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: game)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *a, **k: ({"games": {"g": {}}}, None))

    assert lib.shim_status("g", games_dir=str(root))["ok"] is True
    assert lib.shim_warning("g", games_dir=str(root)) is None


def test_shim_warning_covers_every_unverifiable_state(tmp_path, monkeypatch):
    """Fail-open must never mean silent-open.

    shim_warning once only spoke up for `unchecked` mods, so the
    three states that most clearly mean "we did not confirm this game is
    current" — no source shim, unresolvable game directory, unreadable config —
    all proceeded without a word, which is the exact failure this gate exists
    to end.
    """
    from vnflight import lib

    # 1. no source shim to compare against (the two-file release, moved apart)
    refusal, warning = lib.shim_report("g", games_dir=str(tmp_path))
    assert refusal is None, "must still fail open"
    assert warning and "NOT verified" in warning

    # 2. game directory cannot be resolved
    root = tmp_path / "repo"
    root.mkdir()
    (root / "vnflight.rpy").write_text("shim" + chr(10), encoding="utf-8")
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: None)
    refusal, warning = lib.shim_report("g", games_dir=str(root))
    assert refusal is None
    assert warning and "game/ directory" in warning

    # 3. config unreadable -> the shim is still compared, but mods were not
    game = tmp_path / "inst"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").write_text("shim" + chr(10), encoding="utf-8")
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: game)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *a, **k: (None, "boom"))
    refusal, warning = lib.shim_report("g", games_dir=str(root))
    assert refusal is None
    assert warning and "incomplete" in warning


def test_shim_report_scans_once(monkeypatch):
    """Both answers must come from a single filesystem scan.

    Two scans duplicate the work and leave a window where the refusal and the
    warning could describe different states of the same launch.
    """
    from vnflight import lib

    calls = []
    monkeypatch.setattr(lib, "shim_status",
                        lambda *a, **k: (calls.append(1) or
                                         {"checked": True, "ok": True, "reason": None,
                                          "stale": [], "missing": [], "unchecked": [],
                                          "files": []}))
    lib.shim_report("g")
    assert len(calls) == 1


def test_malformed_mod_metadata_does_not_crash_a_launch(tmp_path, monkeypatch):
    """Hand-edited config must not turn a fail-open check into a crash.

    A non-string `target` was once stored raw in `unchecked`, then
    joined by the FORMATTER, which runs outside shim_status's exception guard —
    so shim_report() raised TypeError straight through launch_game().
    """
    from vnflight import lib

    root = tmp_path / "repo"
    root.mkdir()
    (root / "vnflight.rpy").write_text("shim" + chr(10), encoding="utf-8")
    game = tmp_path / "inst"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").write_text("shim" + chr(10), encoding="utf-8")

    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: game)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *a, **k: (
        {"games": {"g": {"mods": [
            {"source": "mods/x.rpy", "target": 123},   # non-string target
            {"source": 456, "target": "vnf_ok.rpy"},   # non-string source
            "not-a-dict",                              # not a mapping at all
        ]}}},
        None,
    ))

    st = lib.shim_status("g", games_dir=str(root))
    assert st["checked"] is True
    assert all(isinstance(x, str) for x in st["unchecked"])

    refusal, warning = lib.shim_report("g", games_dir=str(root))  # must not raise
    assert refusal is None, "malformed metadata must fail open, not block"
    assert warning and "not compared" in warning


def test_the_stale_shim_override_needs_an_affirmative_value(monkeypatch):
    """VNFLIGHT_ALLOW_STALE_SHIM=0 must NOT disable the safety gate."""
    from vnflight import lib

    monkeypatch.setattr(lib, "shim_status",
                        lambda *a, **k: {"checked": True, "ok": False, "reason": None,
                                         "stale": ["vnflight.rpy"], "missing": [],
                                         "unchecked": [], "files": [
                                             {"name": "vnflight.rpy", "state": "stale",
                                              "installed": "aaaa", "expected": "bbbb"}]})
    for value, bypassed in (("1", True), ("true", True), ("YES", True),
                            ("0", False), ("false", False), ("", False)):
        monkeypatch.setenv(lib.ALLOW_STALE_SHIM_ENV, value)
        refusal = lib.shim_report("g")[0]
        assert (refusal is None) is bypassed, f"{value!r} bypassed={refusal is None}"


# ---------------------------------------------------------------------------
# resolve_game_mods: explicit list, or the mods-repo manifest
# ---------------------------------------------------------------------------

def _mods_repo(tmp_path, files=None, games=None, name="mods"):
    """A mods repo dir with adapter files and a manifest.json."""
    import hashlib
    import json

    repo = tmp_path / name
    repo.mkdir()
    files = files or {"a.rpy": "# a\n", "b.rpy": "# b\n"}
    for fn, text in files.items():
        (repo / fn).write_text(text, encoding="utf-8")
    entries = {}
    for gid, mods in (games or {"g": [("a.rpy", "vnf_a.rpy"), ("b.rpy", "vnf_b.rpy")]}).items():
        entries[gid] = {"name": gid, "mods": [
            {"file": fn, "target": tgt,
             "sha256": hashlib.sha256((repo / fn).read_bytes()).hexdigest()
             if (repo / fn).exists() else "0" * 64}
            for fn, tgt in mods
        ]}
    (repo / "manifest.json").write_text(
        json.dumps({"manifest_version": 1, "games": entries}), encoding="utf-8")
    return repo


def test_resolve_game_mods_explicit_list_wins_over_the_manifest(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"),
              "games": {"g": {"mods": [{"source": "own/x.rpy", "target": "vnf_x.rpy"}]}}}

    res = resolve_game_mods(config, "g", config["games"]["g"], root)

    assert res.origin == "explicit"
    assert [e["target"] for e in res.entries] == ["vnf_x.rpy"]
    assert res.entries[0]["source"] == root / "own" / "x.rpy"
    assert res.problems == []


def test_resolve_game_mods_empty_explicit_list_means_none_not_manifest(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"),
              "games": {"g": {"mods": []}}}

    res = resolve_game_mods(config, "g", config["games"]["g"], root)

    assert res.origin == "explicit"
    assert res.entries == [] and res.problems == []


@pytest.mark.parametrize('configured', [False, True])
@pytest.mark.parametrize('shim_api', [7, 8])
def test_explicit_adapter_keeps_its_manifest_api_and_digest(tmp_path, configured, shim_api):
    import hashlib
    import json
    import warnings
    from vnflight.lib import resolve_game_mods
    repo = _mods_repo(tmp_path)
    manifest_path = repo / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['games']['g']['mods'][0]['requires_shim_api'] = 8
    manifest['games']['unrelated'] = None
    manifest['games']['g']['mods'].append(None)
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8-sig')
    shim = tmp_path / 'vnflight.rpy'
    shim.write_text('init -990 python:\n    _vnf_shim_api = %d\n' % shim_api)
    config = {'mods_manifest': str(manifest_path)} if configured else {}
    # A stale explicit declaration cannot lower the source's published API.
    game = {'mods': [{'source': str(repo / 'a.rpy'), 'target': 'vnf_renamed.rpy', 'requires_shim_api': 1}]}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        result = resolve_game_mods(config, 'unrelated_alias', game, tmp_path, shim_path=shim, warn_legacy=True)
    assert not caught
    if shim_api == 7:
        assert not result.entries and 'requires shim API 8' in result.problems[0]
    else:
        assert not result.problems and result.entries[0]['sha256']
        (repo / 'a.rpy').write_text('# edited source')
        result = resolve_game_mods(config, 'g', game, tmp_path, shim_path=shim)
        assert not result.entries and 'sha256' in result.problems[0]
        manifest['games']['g']['mods'][0]['sha256'] = hashlib.sha256((repo / 'a.rpy').read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8-sig')
        result = resolve_game_mods(config, 'g', game, tmp_path, shim_path=shim)
        assert result.entries and not result.problems


@pytest.mark.parametrize('second_target', ['vnf_a.rpy', 'vnf_A.rpy'])
def test_duplicate_adapter_targets_are_rejected_in_both_sources(tmp_path, second_target):
    from vnflight.lib import resolve_game_mods
    repo = _mods_repo(tmp_path, games={'g': [('a.rpy', 'vnf_a.rpy'), ('b.rpy', second_target)]})
    config = {'mods_manifest': str(repo / 'manifest.json')}
    for game in ({}, {'mods': [{'source': str(repo / name), 'target': target}
                             for name, target in [('a.rpy', 'vnf_a.rpy'), ('b.rpy', second_target)]]}):
        result = resolve_game_mods(config, 'g', game, tmp_path)
        assert len(result.entries) == 1
        assert len(result.problems) == 1 and 'duplicate adapter target' in result.problems[0]


@pytest.mark.parametrize('unrelated', [[], {'games': []}, {'games': {'unrelated': None}},
                                     {'games': {'unrelated': {'mods': 'other-tool'}}}])
def test_explicit_adapter_ignores_unrelated_neighbour_manifest(tmp_path, unrelated):
    from vnflight.lib import resolve_game_mods
    source = tmp_path / 'local.rpy'
    source.write_text('# owned adapter', encoding='utf-8')
    (tmp_path / 'manifest.json').write_text(json.dumps(unrelated), encoding='utf-8-sig')
    shim = tmp_path / 'vnflight.rpy'
    shim.write_text('init -990 python:\n    _vnf_shim_api = 8\n')
    game = {'mods': [{'source': str(source), 'target': 'vnf_local.rpy', 'requires_shim_api': 8}]}
    result = resolve_game_mods({}, 'local', game, tmp_path, shim_path=shim)
    assert len(result.entries) == 1 and not result.problems


def test_resolve_game_mods_from_manifest_absolute_and_relative(tmp_path):
    from vnflight.lib import resolve_game_mods

    root = tmp_path / "proj"
    root.mkdir()
    repo = _mods_repo(root, name="mods")           # sibling of vnflight.json
    for manifest_ref in (str(repo / "manifest.json"), "mods/manifest.json"):
        config = {"mods_manifest": manifest_ref, "games": {"g": {}}}
        res = resolve_game_mods(config, "g", config["games"]["g"], root)
        assert res.origin == "manifest", manifest_ref
        assert res.problems == []
        assert [(e["source"], e["target"]) for e in res.entries] == [
            (repo / "a.rpy", "vnf_a.rpy"), (repo / "b.rpy", "vnf_b.rpy")]
        assert res.entries[0]["sha256"]
        assert res.manifest_path == repo / "manifest.json"


def test_resolve_game_mods_manifest_unknown_game_is_none(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"), "games": {"other": {}}}

    res = resolve_game_mods(config, "other", {}, root)

    assert res.origin == "none" and res.entries == [] and res.problems == []


def test_resolve_game_mods_adapters_alias_reuses_another_entry(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"),
              "games": {"g_r7": {"adapters": "g"}}}

    res = resolve_game_mods(config, "g_r7", config["games"]["g_r7"], root)

    assert res.origin == "manifest"
    assert [e["target"] for e in res.entries] == ["vnf_a.rpy", "vnf_b.rpy"]


def test_resolve_game_mods_refuses_a_sha256_mismatch(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    (repo / "a.rpy").write_text("# tampered\n", encoding="utf-8")
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"), "games": {"g": {}}}

    res = resolve_game_mods(config, "g", {}, root)

    assert [e["target"] for e in res.entries] == ["vnf_b.rpy"]
    assert len(res.problems) == 1
    assert "a.rpy" in res.problems[0] and "does not match the manifest" in res.problems[0]


def test_resolve_game_mods_reports_a_missing_manifest_file(tmp_path):
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    (repo / "b.rpy").unlink()
    root = tmp_path / "proj"
    root.mkdir()
    config = {"mods_manifest": str(repo / "manifest.json"), "games": {"g": {}}}

    res = resolve_game_mods(config, "g", {}, root)

    assert [e["target"] for e in res.entries] == ["vnf_a.rpy"]
    assert len(res.problems) == 1 and "b.rpy" in res.problems[0] and "missing" in res.problems[0]


def test_resolve_game_mods_reports_a_missing_or_broken_manifest(tmp_path):
    from vnflight.lib import resolve_game_mods

    root = tmp_path / "proj"
    root.mkdir()
    res = resolve_game_mods({"mods_manifest": "nowhere/manifest.json"}, "g", {}, root)
    assert res.origin == "manifest" and res.entries == []
    assert res.problems and "not found" in res.problems[0]

    (root / "bad.json").write_text("{not json", encoding="utf-8")
    res = resolve_game_mods({"mods_manifest": "bad.json"}, "g", {}, root)
    assert res.problems and "unreadable" in res.problems[0]


def test_shim_status_compares_manifest_adapters(tmp_path, monkeypatch):
    """The stale-shim check resolves adapters the same way install-shim does."""
    from vnflight import lib

    root = tmp_path / "proj"
    root.mkdir()
    (root / "vnflight.rpy").write_text("shim source\n", encoding="utf-8")
    repo = _mods_repo(root, files={"a.rpy": "# a\n"}, games={"g": [("a.rpy", "vnf_a.rpy")]})
    game = tmp_path / "game_install"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").write_text("shim source\n", encoding="utf-8")
    (game / "game" / "vnf_a.rpy").write_text("# a\n", encoding="utf-8")

    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a, **k: game)
    monkeypatch.setattr(lib, "_load_config_with_error", lambda *a, **k: (
        {"mods_manifest": str(repo / "manifest.json"), "games": {"g": {}}}, None))

    st = lib.shim_status("g", games_dir=str(root))
    assert st["checked"] is True
    assert [f["name"] for f in st["files"]] == ["vnflight.rpy", "vnf_a.rpy"]
    assert all(f["state"] == "ok" for f in st["files"])
    assert st["unchecked"] == []


def test_discover_games_skips_template_comments_and_example_entries(tmp_path):
    """The shipped template has a string "_comment" under games and
    "_example_*" entries; `games` crashed on the string and listed the
    examples as games."""
    import json

    from vnflight.lib import discover_games

    (tmp_path / "vnflight.json").write_text(json.dumps({
        "games": {
            "_comment": "Add your games below.",
            "_example_local_renpy_game": {"name": "Example", "launch": "x y"},
            "real": {"name": "Real Game", "launch": "renpy.exe real"},
        }
    }), encoding="utf-8")

    games = discover_games(str(tmp_path))

    assert [g["id"] for g in games] == ["real"]


# --- process-identity check on every kill path -----------------------------

# -- From-zero install findings (2026-09-14) --------------------------------

def test_find_game_install_path_resolves_relative_launch_against_the_config_dir(tmp_path, monkeypatch):
    """A relative project dir in `launch` means relative to vnflight.json
    (the template says so, and launch_game runs the command from that
    directory).  The install-path finder tried the shell's cwd FIRST, so
    `install-shim` run from another checkout that also had a
    "../my_game" installed the shim into that other checkout's game."""
    from vnflight import lib

    config_dir = tmp_path / "a" / "vnflight"
    config_dir.mkdir(parents=True)
    theirs = tmp_path / "a" / "my_game"
    (theirs / "game").mkdir(parents=True)
    cwd = tmp_path / "b" / "somewhere"
    cwd.mkdir(parents=True)
    decoy = tmp_path / "b" / "my_game"
    (decoy / "game").mkdir(parents=True)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    (sdk / "renpy.exe").write_text("", encoding="utf-8")
    from vnflight import game_discovery
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "my_game", "launch_cmd": f"{(sdk / 'renpy.exe').as_posix()} ../my_game",
         "game_dir": None}])

    found = lib._find_game_install_path("my_game", str(config_dir))

    assert found is not None
    assert found.resolve() == theirs.resolve()
    assert found.resolve() != decoy.resolve()


def test_find_game_install_path_ignores_a_relative_launch_that_only_exists_in_cwd(tmp_path, monkeypatch):
    from vnflight import lib

    config_dir = tmp_path / "a"
    config_dir.mkdir()
    cwd = tmp_path / "b" / "somewhere"
    cwd.mkdir(parents=True)
    ((tmp_path / "b" / "my_game") / "game").mkdir(parents=True)
    from vnflight import game_discovery
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(game_discovery, "discover_games", lambda games_dir=None: [
        {"id": "my_game", "launch_cmd": "renpy.exe ../my_game", "game_dir": None}])

    assert lib._find_game_install_path("my_game", str(config_dir)) is None


def test_launch_subprocess_names_the_missing_executable(tmp_path):
    """A bad `launch` used to surface as a localized "[WinError 2] ..." with
    no path in it."""
    from vnflight import lib

    exe = tmp_path / "definitely_not_here" / "renpy.exe"
    pid, err = lib._launch_subprocess([str(exe), "some_game"], cwd=str(tmp_path))

    assert pid is None
    assert "executable not found" in err
    assert str(exe) in err


def test_shim_source_path_prefers_the_explicit_root_then_the_code(tmp_path):
    from vnflight.lib import shim_source_path

    own = tmp_path / "vnflight.rpy"
    own.write_text("# a project root with its own shim\n", encoding="utf-8")
    assert shim_source_path(str(tmp_path)) == own

    bare = tmp_path / "config-only"
    bare.mkdir()
    code_adjacent = shim_source_path(str(bare))
    assert code_adjacent.exists()
    assert code_adjacent.name == "vnflight.rpy"
    assert code_adjacent.parent != bare
    assert shim_source_path(None) == code_adjacent


def test_always_on_is_the_primary_spelling_and_the_flag_list_still_works():
    from vnflight.lib import game_wants_always_on

    assert game_wants_always_on({"always_on": True}) is True
    assert game_wants_always_on({"install_shim_flags": ["--always-on"]}) is False
    assert game_wants_always_on({"always_on": True, "install_shim_flags": []}) is True
    assert game_wants_always_on({"always_on": False}) is False
    assert game_wants_always_on({"always_on": "yes"}) is False   # booleans only
    assert game_wants_always_on({"install_shim_flags": ["--no-mods"]}) is False
    assert game_wants_always_on({"install_shim_flags": "--always-on"}) is False
    assert game_wants_always_on({}) is False
    assert game_wants_always_on(None) is False


def test_project_root_resolves_from_dist_before_a_config_exists(tmp_path, monkeypatch):
    """A fresh clone has dist/vnflight.py, vnflight.rpy and the template but
    no vnflight.json yet; the root is still the folder with the shim."""
    from vnflight import game_discovery, lib

    root = tmp_path / "clone"
    (root / "dist").mkdir(parents=True)
    (root / "vnflight.rpy").write_text("# shim\n", encoding="utf-8")
    (root / "vnflight.default.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(game_discovery, "__file__", str(root / "dist" / "vnflight.py"))

    assert lib._find_project_root() == root
    assert lib.shim_source_path(None) == root / "vnflight.rpy"

    flat = tmp_path / "flat"
    flat.mkdir()
    (flat / "vnflight.rpy").write_text("# shim\n", encoding="utf-8")
    monkeypatch.setattr(game_discovery, "__file__", str(flat / "vnflight.py"))
    assert lib._find_project_root() == flat
    assert lib.shim_source_path(None) == flat / "vnflight.rpy"


@pytest.mark.parametrize("option", ["token", "reservation_token", "replacement_token"])
def test_launch_refuses_legacy_secret_arguments_before_spawn(monkeypatch, option):
    from vnflight import lib
    from vnflight.credentials import CredentialError
    monkeypatch.setattr(lib, "_launch_subprocess", lambda *a, **kw: pytest.fail("Legacy authority spawned a process"))
    with pytest.raises(CredentialError, match="Raw launch tokens are retired"):
        lib.launch_game("fixture", "http://127.0.0.1:8385", None, False, False, object(), **{option: "legacy-secret"})


def test_bare_library_stop_refuses_without_reading_shared_processes(monkeypatch):
    from vnflight import lib
    from vnflight.credentials import CredentialError
    from vnflight import session_runtime
    monkeypatch.setattr(session_runtime, "terminate_owned_process", lambda *a, **kw: pytest.fail("Bare stop killed a process"))
    with pytest.raises(CredentialError, match="Specify a reservation"):
        lib.stop_game("http://127.0.0.1:8385", object())


@pytest.mark.parametrize('content', [b'{bad json', '{}'.encode('utf-16')])
def test_unreadable_adapter_manifest_names_its_path(tmp_path, content):
    from vnflight.lib import _explicit_adapter_metadata
    source = tmp_path / 'owned.rpy'
    source.write_text('# owned adapter')
    manifest = tmp_path / 'manifest.json'
    manifest.write_bytes(content)
    with pytest.raises(ValueError, match='Cannot read adapter manifest') as exc:
        _explicit_adapter_metadata(source, None)
    assert str(manifest) in str(exc.value)


def test_resolve_game_mods_reports_an_explicit_selector_the_manifest_lacks(tmp_path):
    """A typo in "adapters" must not read as "no adapters"."""
    from vnflight.lib import resolve_game_mods

    repo = _mods_repo(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    for selector in ("gg", "", 7):
        config = {"mods_manifest": str(repo / "manifest.json"),
                  "games": {"g_r7": {"adapters": selector}}}
        res = resolve_game_mods(config, "g_r7", config["games"]["g_r7"], root)
        assert res.entries == [] and len(res.problems) == 1, selector
        assert "'adapters' for 'g_r7'" in res.problems[0]
    # Without a selector an unlisted game still simply has no adapters.
    config = {"mods_manifest": str(repo / "manifest.json"), "games": {"other": {}}}
    assert resolve_game_mods(config, "other", {}, root).problems == []


def test_resolve_game_mods_reports_a_malformed_manifest_entry(tmp_path):
    """A malformed manifest must not read as "no adapters" (install would delete them)."""
    import json
    from vnflight.lib import resolve_game_mods

    root = tmp_path / 'proj'
    root.mkdir()
    for manifest in ({'games': ['g']}, {'games': {'g': 'adapters'}}, {'games': {'g': []}}, ['g'],
                     {'games': {}, 'games': {'g': {}}}):
        path = tmp_path / 'manifest.json'
        if isinstance(manifest, dict) and len(manifest) == 1 and manifest == {'games': {'g': {}}}:
            path.write_text('{"games": {}, "games": {"g": {}}}', encoding='utf-8')
        else:
            path.write_text(json.dumps(manifest), encoding='utf-8')
        config = {'mods_manifest': str(path), 'games': {'g': {}}}
        res = resolve_game_mods(config, 'g', {}, root)
        assert res.entries == [] and len(res.problems) == 1, manifest


def test_resolve_game_mods_reports_a_selector_without_a_manifest(tmp_path):
    """"adapters" with no mods_manifest must not read as "no adapters"."""
    from vnflight.lib import resolve_game_mods

    res = resolve_game_mods({'games': {'g_r7': {'adapters': 'g'}}}, 'g_r7', {'adapters': 'g'}, tmp_path)
    assert res.entries == [] and len(res.problems) == 1 and 'mods_manifest' in res.problems[0]
