"""Package MCP children must run the same source package, never a stale dist."""
import os
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from vnflight import handlers


def test_package_child_ignores_stale_artifact_and_inherited_pythonpath(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    package = root / "src" / "vnflight"
    shutil.copytree(Path(handlers.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "dist").mkdir()
    (root / "dist" / "vnflight.py").write_text("raise RuntimeError('STALE_ARTIFACT')")
    (root / "vnflight.py").write_text("raise RuntimeError('LEGACY_ARTIFACT')")
    (root / "vnflight.json").write_text(json.dumps({"games": {
        "source_game": {"name": "Source game fixture", "launch": "fixture"}}}))
    wrong = tmp_path / "wrong"
    (wrong / "vnflight").mkdir(parents=True)
    (wrong / "vnflight" / "__init__.py").write_text("raise RuntimeError('WRONG_PACKAGE')")
    monkeypatch.setenv("PYTHONPATH", str(wrong))
    monkeypatch.setattr(handlers, "__file__", str(package / "handlers.py"))
    monkeypatch.setattr(handlers, "_single_file_artifact", lambda: None)
    runtime = SimpleNamespace(data_dir=tmp_path / "data", path=tmp_path / "session.json")
    ctx = SimpleNamespace(client=SimpleNamespace(session_runtime=runtime),
                          hooks=SimpleNamespace(run_cli=None), games_dir=None)
    result = handlers._run_cli(ctx, "--help", timeout=20)
    assert result.get("ok"), result
    assert "usage:" in result["output"].lower()
    assert "STALE_ARTIFACT" not in str(result)
    command, cwd = handlers._cli_invocation()
    assert command[1] == "-c"
    assert "from vnflight.cli import main" in command[2]
    assert cwd == str(root)
    assert handlers._credential_child_environment(ctx)["PYTHONPATH"].split(os.pathsep)[0] == str(root / "src")
    games = handlers._run_cli(ctx, "games", timeout=20)
    assert games.get("ok"), games
    assert "source_game" in games["output"]
