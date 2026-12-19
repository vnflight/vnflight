"""Operator checkpoints share the same admission and ownership rules as named saves."""
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_nativeop_load_traces import load_pipeline
from test_quick_save_rotation_check import engine, shared_engine, files, put, TAG


SLOT = "_vnf_dbg_checkpoint"


@pytest.mark.parametrize("existing", ["archive", "native"])
@pytest.mark.parametrize("other", [False, True])
def test_shared_debug_save_checks_each_owner(tmp_path, existing, other):
    save, a, b, _, written = shared_engine("8.5.2", tmp_path)
    save.ns["renpy"].config.savedir = a.directory
    archive = Path(a.directory, "vnflight", "_debug", SLOT + ".save")
    archive.parent.mkdir(parents=True)
    if existing == "archive":
        archive.write_text("player")
    else:
        put(b, SLOT, "player", 1700000100)
    result = save(slot=SLOT, name="agent new", overwrite=True, other=other)
    if other:
        assert result["success"] and archive.read_text() == "agent new"
        assert not files(a) and not files(b)
    else:
        assert result["reason"] == "save_not_own" and not written
        assert (archive if existing == "archive" else Path(b.filename(SLOT))).read_text() == "player"


def test_replacement_during_debug_save_is_not_clobbered(tmp_path):
    save, a, b, _, written = shared_engine("8.5.2", tmp_path)
    save.ns["renpy"].config.savedir = a.directory
    archive = Path(a.directory, "vnflight", "_debug", SLOT + ".save")
    archive.parent.mkdir(parents=True)
    archive.write_text("agent old")
    original = save.ns["_vnf_verified_save"]

    def race(*args, **kwargs):
        original(*args, **kwargs)
        archive.write_text("player")

    save.ns["_vnf_verified_save"] = race
    result = save(slot=SLOT, overwrite=True)
    assert archive.read_text() == "player"
    assert result["outcome_unconfirmed"]
    assert SLOT in files(a)


@pytest.mark.parametrize("other", [False, True])
def test_debug_load_checks_shared_owner_after_isolation_and_uses_actual_suffix(tmp_path, other):
    ns, events, *_ = load_pipeline()
    ns["_vnf_os"] = os
    native = tmp_path / (SLOT + ".sav")
    archive = tmp_path / "vnflight" / "_debug" / native.name
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"checkpoint")
    ns["renpy"].savegame_suffix = ".sav"
    ns["renpy"].config.savedir = str(tmp_path)
    ns["renpy"].store = NS(_in_replay=False)
    ns["renpy"].loadsave = NS(list_slots=lambda: [SLOT] if native.exists() else [],
                              location=NS(scan=lambda: None, json=lambda slot: {}))
    ns["_vnf_shared_save_tag"] = lambda: TAG
    seen = []
    ns["_vnf_isolate_save_locations"] = lambda: seen.append(("isolate", native.exists()))
    ns["renpy"].exports.load = lambda slot: seen.append(("load", native.read_bytes()))
    ns["_vnf_cmd_load"]("load", dict(slot=SLOT, other=other, nonce="probe"))
    assert seen == [("isolate", False)] + ([("load", b"checkpoint")] if other else [])
    if not other:
        assert events[-1]["reason"] == "save_not_own"
    assert archive.read_bytes() == b"checkpoint" and not native.exists()

def test_native_sync_during_archive_cleanup_preserves_the_new_file(tmp_path):
    save, a, b, _, written = shared_engine("8.5.2", tmp_path)
    save.ns["renpy"].config.savedir = a.directory
    copy = save.ns["_vnf_copy_checkpoint"]

    def archive_then_sync(*args):
        copy(*args)
        put(b, SLOT, "player", 1700000100)

    save.ns["_vnf_copy_checkpoint"] = archive_then_sync
    result = save(slot=SLOT, name="agent new")
    assert result["outcome_unconfirmed"]
    assert files(b) == {SLOT: "player"}
    assert Path(a.directory, "vnflight", "_debug", SLOT + ".save").read_text() == "agent new"

def test_an_untagged_checkpoint_retires_only_the_original_write(tmp_path):
    save, a, b, _, _ = engine("8.5.2", tmp_path)
    save.ns["renpy"].config.savedir = a.directory
    original = save.ns["_vnf_verified_save"]

    def sync_after_write(*args, **kwargs):
        original(*args, **kwargs)
        put(b, SLOT, "synced", 1700000100)

    save.ns["_vnf_verified_save"] = sync_after_write
    result = save(slot=SLOT, name="agent")
    assert files(b) == {SLOT: "synced"}
    assert result["outcome_unconfirmed"]


def test_a_replaced_archive_cannot_retire_the_only_native_copies(tmp_path):
    save, a, b, _, _ = shared_engine("8.5.2", tmp_path)
    save.ns["renpy"].config.savedir = a.directory
    copy = save.ns["_vnf_copy_checkpoint"]

    def sync_after_publication(*args):
        copy(*args)
        Path(args[2]).write_text("synced")

    save.ns["_vnf_copy_checkpoint"] = sync_after_publication
    result = save(slot=SLOT, name="agent")
    assert result.get("outcome_unconfirmed")
    assert files(a) == files(b) == {SLOT: "agent"}
    assert Path(a.directory, "vnflight", "_debug", SLOT + ".save").read_text() == "synced"


def test_reassigned_savedir_does_not_change_native_load_destination(tmp_path):
    save, a, b, _, _ = shared_engine("8.5.2", tmp_path)
    engine_root = tmp_path / "elsewhere"
    engine_root.mkdir()
    save.ns["renpy"].config.savedir = str(engine_root)
    assert save(slot=SLOT, name="agent")["success"]
    ns, events, *_ = load_pipeline()
    ns["_vnf_os"] = os
    ns["renpy"].config.savedir = str(engine_root)
    ns["renpy"].store = NS(_in_replay=False)
    ns["renpy"].loadsave = save.ns["renpy"].loadsave
    ns["renpy"].savelocation = save.ns["renpy"].savelocation
    ns["_vnf_shared_save_tag"] = lambda: TAG
    seen = []
    ns["renpy"].exports.load = lambda slot: seen.append(files(a))
    ns["_vnf_cmd_load"]("load", dict(slot=SLOT, nonce="probe"))
    assert seen == [{SLOT: "agent"}]
    assert not files(a) and not files(b)
