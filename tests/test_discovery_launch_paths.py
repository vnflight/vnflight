"""Auto-discovery must preserve arguments and compare numeric SDK versions."""
import os

import pytest

from vnflight import lib


@pytest.mark.parametrize("windows", [False, True])
def test_discovered_launch_preserves_game_path_with_spaces(tmp_path, monkeypatch, windows):
    monkeypatch.setattr(lib, "IS_WINDOWS", windows)
    root = tmp_path / "My Projects"
    sdk = root / "renpy-8.10.0-sdk"
    sdk.mkdir(parents=True)
    exe = sdk / ("renpy.exe" if windows else "renpy.sh")
    exe.touch()
    game = root / "My Game"
    (game / "game").mkdir(parents=True)
    (game / "game" / "vnflight.rpy").touch()
    discovered = lib.discover_games(str(root))
    assert len(discovered) == 1
    assert lib._parse_launch_cmd(discovered[0]["launch_cmd"]) == [
        os.path.relpath(exe, root), os.path.relpath(game, root)]


@pytest.mark.parametrize("windows", [False, True])
def test_sdk_discovery_prefers_newest_numeric_version(tmp_path, monkeypatch, windows):
    monkeypatch.setattr(lib, "IS_WINDOWS", windows)
    for version in ("8.9.0", "8.10.0", "8.10.2", "7.5.2"):
        sdk = tmp_path / ("renpy-" + version + "-sdk")
        sdk.mkdir()
        (sdk / ("renpy.exe" if windows else "renpy.sh")).touch()
    assert [sdk["version"] for sdk in lib._discover_sdks(tmp_path)] == [
        "8.10.2", "8.10.0", "8.9.0", "7.5.2"]
