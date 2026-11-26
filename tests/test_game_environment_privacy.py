"""Game launches inherit runtime settings, not the agent's service credentials."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_shim_static import _launch_file_namespace
from vnflight import credentials, lib
from vnflight.launch_isolation import handoff_environment
from vnflight.launch_isolation import plan_launch


FAKE_SECRETS = dict(ANTHROPIC_API_KEY="fake-anthropic", OPENAI_API_KEY="fake-openai",
                   GH_TOKEN="fake-gh", GITHUB_TOKEN="fake-github", AWS_ACCESS_KEY_ID="fake-aws",
                   AWS_SECRET_ACCESS_KEY="fake-aws-secret", CUSTOM_SERVICE_PASSWORD="fake-custom",
                   PYTHONPATH="fake-agent-code", PYTHONSTARTUP="fake-startup")


def game_env(parent):
    return credentials.build_child_env(parent, kind="game", shim_token="fake-shim",
        game_launch_id="owned-launch", game_id="owned", bridge_url="http://127.0.0.1:8385")


def test_game_environment_is_an_allowlist_and_agent_environment_keeps_its_own_keys(tmp_path):
    runtime = dict(Path="owned-bin", SystemRoot="owned-windows", HOME="owned-home",
                   LANG="de_DE.UTF-8", DISPLAY=":1", XDG_RUNTIME_DIR="owned-sockets",
                   LD_LIBRARY_PATH="owned-libraries", SDL_AUDIODRIVER="dummy",
                   RENPY_RENDERER="angle2", WINEPREFIX="owned-prefix",
                   NIX_LD="owned-loader", NIX_LD_LIBRARY_PATH="owned-nix-libraries")
    parent = dict(runtime, **FAKE_SECRETS, completely_unknown="not inherited")
    before = dict(parent)
    child = game_env(parent)
    assert all(child[key] == value for key, value in runtime.items())
    assert not (set(FAKE_SECRETS) | {"completely_unknown"}) & child.keys()
    assert child["VNFLIGHT_SHIM_TOKEN"] == "fake-shim"
    assert parent == before
    agent = credentials.build_child_env(parent, kind="agent",
        data_dir=tmp_path, session_file=tmp_path / "session.json")
    assert agent["ANTHROPIC_API_KEY"] == "fake-anthropic"


@pytest.mark.parametrize("handoff", ["environment", "launch_file"])
def test_a_real_child_receives_no_ambient_api_secrets(handoff):
    environment = handoff_environment(handoff, game_env(dict(os.environ, **FAKE_SECRETS)))
    script = "import json,os; print(json.dumps(sorted(k for k in os.environ if k in %r)))" % (
        list(FAKE_SECRETS) + ["VNFLIGHT_SHIM_TOKEN"])
    result = subprocess.run([sys.executable, "-c", script], env=environment,
                            text=True, capture_output=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == (["VNFLIGHT_SHIM_TOKEN"] if handoff == "environment" else [])


def test_store_handoff_and_legacy_spawn_also_filter_the_parent(monkeypatch):
    parent = dict(PATH="owned-bin", **FAKE_SECRETS)
    assert handoff_environment("launch_file", parent) == {"PATH": "owned-bin"}
    monkeypatch.setattr(lib.os, "environ", parent)
    seen = []
    def spawn(argv, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(pid=123)
    monkeypatch.setattr(lib.subprocess, "Popen", spawn)
    assert lib._launch_subprocess(["owned.exe"]) == (123, "")
    assert seen == [dict(PATH="owned-bin", VNFLIGHT_ENABLED="1")]


@pytest.mark.parametrize("handoff", ["environment", "launch_file"])
def test_runtime_namespaces_survive_both_handoffs_without_service_secrets(handoff):
    runtime = dict(RENPY_PATH_TO_SAVES="owned-player-saves",
        RENPY_MULTIPERSISTENT="owned-player-persistent", RENPY_LANGUAGE="german",
        RENPY_SKIP_MAIN_MENU="1", RENPY_SCALE_FACTOR="1.25",
        SDL_VIDEO_CENTERED="1", SDL_VIDEO_X11_WMCLASS="OwnedGame",
        PROTON_LOG="1", PROTON_USE_WINED3D="1", XDG_CURRENT_DESKTOP="KDE",
        DESKTOP_SESSION="plasma", __EGL_VENDOR_LIBRARY_FILENAMES="owned-egl.json",
        GBM_BACKENDS_PATH="owned-gbm", LD_PRELOAD="owned-nixgl.so")
    parent = dict(runtime, **FAKE_SECRETS)
    child = handoff_environment(handoff, game_env(parent))
    assert {key: child.get(key) for key in runtime} == runtime
    assert not set(FAKE_SECRETS).intersection(child)
    assert parent == dict(runtime, **FAKE_SECRETS)


def test_filtered_environment_preserves_native_save_roots_until_private_override(tmp_path):
    source = tmp_path / "owned"
    (source / "game").mkdir(parents=True)
    executable = source / "owned.exe"
    executable.touch()
    parent = dict(RENPY_PATH_TO_SAVES="player-saves", RENPY_MULTIPERSISTENT="player-mp")
    environment = game_env(parent)
    ordinary = plan_launch(str(executable), environment=environment)
    assert ordinary["environment"]["RENPY_PATH_TO_SAVES"] == "player-saves"
    assert ordinary["environment"]["RENPY_MULTIPERSISTENT"] == "player-mp"
    private = plan_launch(str(executable), environment=environment, save_slot="owned",
        project_container=tmp_path / "private", multipersistent_directory=tmp_path / "private-mp")
    assert private["environment"]["RENPY_MULTIPERSISTENT"] == str(tmp_path / "private-mp")
    assert private["environment"]["RENPY_PATH_TO_SAVES"] != "player-saves"
    assert environment["RENPY_PATH_TO_SAVES"] == "player-saves"


def test_filtered_parent_searchpath_still_refuses_isolation(tmp_path):
    environment = game_env(dict(RENPY_SEARCHPATH="external-game-code"))
    with pytest.raises(credentials.CredentialError, match="RENPY_SEARCHPATH"):
        plan_launch(str(tmp_path / "owned.exe"), environment=environment,
            save_slot="owned", multipersistent_directory=tmp_path / "private-mp")
    assert not (tmp_path / "private-mp").exists()


def test_consumed_shim_secret_survives_engine_reload_but_cannot_change_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_ENABLED", "1")
    monkeypatch.setenv("VNFLIGHT_SHIM_TOKEN", "fake-shim")
    monkeypatch.setenv("VNFLIGHT_LAUNCH_ID", "owned-launch")
    monkeypatch.setenv("VNFLIGHT_BRIDGE_URL", "http://127.0.0.1:8385")
    ns, source = _launch_file_namespace(tmp_path)
    first = ns["VNFPlayerConfig"]()
    assert first.shim_token == "fake-shim"
    assert "VNFLIGHT_SHIM_TOKEN" not in os.environ
    exec(compile(source, "<owned reload>", "exec"), ns)
    second = ns["VNFPlayerConfig"]()
    assert second.shim_token == "fake-shim"
    assert "fake-shim" not in str(second)
    monkeypatch.setenv("VNFLIGHT_LAUNCH_ID", "another-launch")
    assert ns["VNFPlayerConfig"]().shim_token is None
    monkeypatch.setenv("VNFLIGHT_LAUNCH_ID", "owned-launch")
    monkeypatch.setenv("VNFLIGHT_BRIDGE_URL", "http://127.0.0.1:9000")
    assert ns["VNFPlayerConfig"]().shim_token is None
