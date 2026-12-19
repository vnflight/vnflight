"""Project-only pruning keeps private saves loadable and never wipes container stores."""
import os
from pathlib import Path

import pytest

from vnflight import launch_execution as execution, launch_isolation as isolation
from test_launch_execution import LaunchSession


def setup(root, project_name, monkeypatch):
    monkeypatch.setattr(execution, "_install_claim_directory", lambda: root / "claims")
    sdk = root / "sdk"
    (sdk / "renpy").mkdir(parents=True)
    (sdk / "renpy.exe").touch()
    source = root / "src" / project_name
    (source / "game").mkdir(parents=True)
    (source / "game/script.rpy").write_text('label start:\n    "one"\n')
    container = isolation.private_storage_container(root / ".vnflight", "fakegame", "alpha")
    plan = isolation.plan_launch('"%s" "%s"' % (sdk / "renpy.exe", source), save_slot="alpha",
        handoff="environment", project_container=container,
        multipersistent_directory=container / "multipersistent")
    session = LaunchSession(root / "session.json", "one")
    execution.execute_plan(plan, session, "one", lambda *_: (os.getpid(), ""))
    execution.release_plan(session, "one", cleanup_confirmed=True)
    return source, container, plan


def test_prune_keeps_the_private_compiled_scripts(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    (project / "game/script.rpyc").write_bytes(b"PRIVATE-COMPILE")
    save = Path(plan["save_root"]) / "1-1-LT1.save"
    save.write_bytes(b"save")
    execution.remove_private_storage(container, project_only=True)
    assert save.exists()
    assert (project / "game/script.rpyc").read_bytes() == b"PRIVATE-COMPILE"


@pytest.mark.parametrize("name", ["multipersistent", "platform", "debug_logs"])
def test_project_named_like_a_container_store_does_not_share_it(tmp_path, monkeypatch, name):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, container, plan = setup(tmp_path, name, monkeypatch)
    roots = plan["storage_roots"]
    project = Path(roots["project"]).resolve()
    for key in ("multipersistent", "logs"):
        assert Path(roots[key]).resolve() != project
    assert project != (Path(container) / "platform").resolve()


def test_relaunch_after_prune_drops_compiled_scripts_whose_source_is_gone(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    (source / "game/side.rpy").write_text('label side:\n    "side"\n')
    isolation.materialize_plan(plan)
    (project / "game/script.rpyc").write_bytes(b"PRIVATE-COMPILE")
    (project / "game/side.rpyc").write_bytes(b"SIDE-COMPILE")
    execution.remove_private_storage(container, project_only=True)
    (source / "game/side.rpy").unlink()
    isolation.materialize_plan(plan)
    assert not (project / "game/side.rpyc").exists()  # Ren'Py would still load it
    assert (project / "game/script.rpyc").read_bytes() == b"PRIVATE-COMPILE"


def test_ren_py_compiled_script_survives_prune_and_goes_with_its_source(tmp_path, monkeypatch):
    # Ren'Py 8.1+ compiles game/story_ren.py to game/story.rpyc.
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    (source / "game/story_ren.py").write_text('"""renpy\nlabel side:\n    "side"\n"""\n')
    isolation.materialize_plan(plan)
    (project / "game/story.rpyc").write_bytes(b"PRIVATE-COMPILE-REN")
    execution.remove_private_storage(container, project_only=True)
    isolation.materialize_plan(plan)
    assert (project / "game/story.rpyc").read_bytes() == b"PRIVATE-COMPILE-REN"
    (source / "game/story_ren.py").unlink()
    isolation.materialize_plan(plan)
    assert not (project / "game/story.rpyc").exists()


def test_removed_ren_py_keeps_a_compiled_file_the_source_still_ships(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, _container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    (source / "game/story_ren.py").write_text('"""renpy\nlabel side:\n    "side"\n"""\n')
    (source / "game/story.rpyc").write_bytes(b"SHIPPED")
    isolation.materialize_plan(plan)
    (source / "game/story_ren.py").unlink()
    isolation.materialize_plan(plan)
    assert (project / "game/story.rpyc").read_bytes() == b"SHIPPED"


def test_removed_ren_py_keeps_a_shipped_compiled_file_of_other_case(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    source, _container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    (source / "game/story_ren.py").write_text('"""renpy\nlabel side:\n    "side"\n"""\n')
    (source / "game/Story.rpyc").write_bytes(b"SHIPPED")
    isolation.materialize_plan(plan)
    (source / "game/story_ren.py").unlink()
    isolation.materialize_plan(plan)
    assert (project / "game/Story.rpyc").read_bytes() == b"SHIPPED"


@pytest.mark.parametrize("folder", ["saves", "saves_backup", "game/saves_backup", "SAVES_Backup"])
def test_prune_keeps_every_player_save_folder_refresh_protects(tmp_path, monkeypatch, folder):
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "data"))
    _source, container, plan = setup(tmp_path, "MyGame", monkeypatch)
    project = Path(plan["copy_project"])
    primary = Path(plan["save_root"]) / "1-1-LT1.save"
    primary.write_bytes(b"current")
    backup = project / folder / "nested" / "1-1-LT1.save"
    # Refresh and prune share one definition of the player's save folders.
    assert isolation.is_player_save_path(backup.relative_to(project))
    assert not isolation.refresh_may_manage(backup.relative_to(project).as_posix())
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"previous")
    (project / "game/notes.txt").write_text("generated input")
    execution.remove_private_storage(container, project_only=True)
    assert primary.read_bytes() == b"current"
    assert backup.read_bytes() == b"previous"
    assert not (project / "game/notes.txt").exists()
