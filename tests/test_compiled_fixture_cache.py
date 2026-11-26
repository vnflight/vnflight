"""Compilation reuse never reuses evidence or crosses source/SDK ownership."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from tools.native_differential.compiled import CompiledFixtures, discard, key
from optional_tools import needs_tool


def setup(tmp_path):
    sdk = tmp_path / "sdk"
    (sdk / "renpy").mkdir(parents=True)
    (sdk / "renpy/script.py").write_text("# owned compiler")
    (sdk / "lib").mkdir()
    (sdk / "lib/python.dll").write_bytes(b"owned interpreter")
    (sdk / "renpy.exe").write_bytes(b"owned engine")
    engine = {"executable": str(sdk / "renpy.exe"), "family": 8}
    game = tmp_path / "first/game"
    game.mkdir(parents=True)
    (game / "tutorial.rpy").write_text("label tutorial: pass")
    (game / "fixture.rpy").write_text("label start: pass")
    cache = CompiledFixtures(tmp_path / "compiled", engine)
    expected = cache.inputs(game)
    (game / "tutorial.rpyc").write_bytes(b"compiled tutorial")
    (game / "fixture.rpyc").write_bytes(b"compiled fixture")
    (game / "cache").mkdir()
    (game / "cache/bytecode-313.rpyb").write_bytes(b"compiled Python")
    (game / "cache/screen-analysis").write_bytes(b"not compilation")
    (game / "saves").mkdir()
    (game / "saves/private.save").write_bytes(b"never copy saves")
    assert cache.capture(game, expected)["stored_files"] == 3
    other = tmp_path / "second/game"
    other.mkdir(parents=True)
    for path in game.glob("*.rpy"):
        shutil.copyfile(path, other / path.name)
    return cache, engine, game, other, expected


def test_reuse_copies_only_matching_compilation_without_shared_files(tmp_path):
    cache, _, game, other, _ = setup(tmp_path)
    assert cache.restore(other)["restored_files"] == 3
    assert {p.relative_to(other).as_posix() for p in other.rglob("*") if p.is_file()} == {
        "tutorial.rpy", "fixture.rpy", "tutorial.rpyc", "fixture.rpyc", "cache/bytecode-313.rpyb"}
    (other / "tutorial.rpyc").write_bytes(b"modified independently")
    assert (game / "tutorial.rpyc").read_bytes() == b"compiled tutorial"
    third = tmp_path / "third"
    third.mkdir()
    shutil.copyfile(game / "tutorial.rpy", third / "tutorial.rpy")
    cache.restore(third)
    assert (third / "tutorial.rpyc").read_bytes() == b"compiled tutorial"


@pytest.mark.parametrize("change", ["edit", "rename", "add"])
def test_changed_fixture_recompiles_and_invalidates_python_cache(tmp_path, change):
    cache, _, _, other, _ = setup(tmp_path)
    if change == "edit":
        (other / "fixture.rpy").write_text("label start: # injected fault")
    elif change == "rename":
        (other / "fixture.rpy").rename(other / "different.rpy")
    else:
        (other / "extra.rpy").write_text("init python: pass")
    cache.restore(other)
    assert (other / "tutorial.rpyc").exists()
    if change != "add":
        assert not (other / "fixture.rpyc").exists()
    assert not (other / "different.rpyc").exists()
    assert not (other / "cache").exists()


@pytest.mark.parametrize("file", ["renpy.exe", "renpy/script.py", "lib/python.dll"])
def test_changed_engine_never_reuses_compilation(tmp_path, file):
    cache, engine, _, other, _ = setup(tmp_path)
    (Path(engine["executable"]).parent / file).write_bytes(b"other SDK")
    cache = CompiledFixtures(cache.root, engine)
    assert cache.restore(other)["restored_files"] == 0


def test_changed_sources_cannot_publish_mismatched_private_compilation(tmp_path):
    cache, _, game, _, expected = setup(tmp_path)
    (game / "fixture.rpy").write_text("changed after prepare")
    assert cache.capture(game, expected) == dict(stored_files=0, reason="sources_changed")


def test_corrupt_compiled_blob_is_a_cache_miss(tmp_path):
    cache, _, _, other, expected = setup(tmp_path)
    entry = dict(cache.entries(expected))["fixture.rpyc"]
    record = json.loads((cache.root / (entry + ".json")).read_text())
    (cache.root / (record["sha256"] + ".bin")).write_bytes(b"damaged")
    cache.restore(other)
    assert not (other / "fixture.rpyc").exists()
    assert (other / "tutorial.rpyc").exists()


def test_foreign_paths_in_bytecode_listing_are_ignored(tmp_path):
    cache, _, _, other, expected = setup(tmp_path)
    cache._store(key(dict(engine=cache.engine, bytecode=expected)),
                 json.dumps({"../foreign.rpyb": "../escape", "bytecode.rpyb": "../escape"}).encode())
    cache.restore(other)
    assert not (other.parent / "foreign.rpyb").exists()
    assert not (other / "cache").exists()


def test_cleanup_only_removes_the_gates_derived_cache(tmp_path):
    root = tmp_path / "gate"
    cache = root / "compiled-fixtures"
    cache.mkdir(parents=True)
    (cache / "derived.bin").write_bytes(b"compiled")
    evidence = root / "report.json"
    evidence.write_text("{}")
    with pytest.raises(ValueError, match="gate directory"):
        discard(root, tmp_path)
    assert discard(cache, root) == dict(removed=True, bytes=8)
    assert evidence.read_text() == "{}"


@pytest.mark.parametrize("location", ["cache_root", "source", "target", "cleanup"])
def test_linked_paths_are_refused_without_touching_the_target(tmp_path, location):
    cache, engine, game, other, _ = setup(tmp_path)
    target = tmp_path / "foreign"
    target.mkdir()
    (target / "sentinel").write_bytes(b"keep")
    if location == "cache_root":
        link = tmp_path / "linked_cache"
    elif location == "source":
        link = other / "linked"
    elif location == "target":
        link = other / "cache"
    else:
        link = tmp_path / "gate/compiled-fixtures/link"
        link.parent.mkdir(parents=True)
    if os.name == "nt":
        # Directory junctions need no symlink privilege. All paths are fresh
        # children of this test's owned directory; never touch real SDK roots.
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match="linked"):
            if location == "cache_root":
                CompiledFixtures(link, engine)
            elif location == "cleanup":
                discard(link.parent, link.parent.parent)
            else:
                cache.restore(other)
        assert {p.name for p in target.iterdir()} == {"sentinel"}
        assert (target / "sentinel").read_bytes() == b"keep"
    finally:
        if os.name == "nt":
            assert link.lstat().st_file_attributes & 0x400
            os.rmdir(link)  # Remove the owned junction itself, never its target.
        else:
            link.unlink()
    assert (target / "sentinel").read_bytes() == b"keep"


@needs_tool('run_native_differential.py')
def test_prepare_override_runs_before_restore_and_ready_precedes_capture(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import run_native_differential as runner
    from native_differential import compiled
    engine = {"executable": str(tmp_path / "engine.exe")}
    root = tmp_path / "run"
    root.mkdir()
    run = runner.Run(root, engine, "native", "owned")
    order = []
    def prepare():
        run.game.mkdir(parents=True)
        (run.game / "script.rpy").write_text("final overridden source")
        runner.write(run.game / 'owned_probe_root.json', dict(project=str(run.project)))
        run.record['probe_config_sha256'] = runner.digest(run.game / 'owned_probe_root.json')
        order.append("prepare")
    class Cache:
        def __init__(self, *args): pass
        def restore(self, game):
            assert (game / "script.rpy").read_text() == "final overridden source"
            order.append("restore")
            return dict(sources={"source": "hash"}, restored_files=1)
        def capture(self, game, expected):
            assert expected == {"source": "hash"}
            order.append("capture")
            return dict(stored_files=1)
    monkeypatch.setenv(compiled.ENVIRONMENT_KEY, str(tmp_path / "cache"))
    monkeypatch.setattr(compiled, "CompiledFixtures", Cache)
    monkeypatch.setattr(run, "prepare", prepare)
    monkeypatch.setattr(run, "_record_processes", lambda: None)
    monkeypatch.setattr(run.process_ledger, "spawn", lambda *a, **kw: order.append("spawn"))
    monkeypatch.setattr(runner, "validate_engine_manifest", lambda *_: None)
    monkeypatch.setattr(runner, "wait_for", lambda *a, **kw: order.append("ready"))
    run.start()
    assert order == ["prepare", "restore", "spawn", "ready", "capture"]
