"""Display-cache retention never discards a continuation or another writer."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from vnflight.jsonl_store import JsonlStore
from vnflight.lib import ClientState


def test_display_cache_is_bounded_but_cursors_and_uncertainty_survive(tmp_path):
    state = ClientState(str(tmp_path))
    count = 1000
    for slot in range(count):
        key = "http://127.0.0.1:8385/" + str(slot)
        state.set_cursor(key, slot + 1)
        state.set_continuation_metadata(key, {
            "presented_decision": {"caption": "owned " * 1000},
            "last_choices": ["Old choice"], "last_request_id": "menu-" + str(slot),
            "uncertain_act_commands": {"lost": {"name": "act", "nonce": "lost"}},
            "retired_actions": {"older": "timeline_reset"},
            "deferred_events": [{"type": "narration", "text": "Not shown yet"}],
        })
    state.save()
    restored = ClientState(str(tmp_path))
    cached = [row for row in restored.data.values() if row.get("presented_decision")]
    assert len(cached) == state._DISPLAY_CACHE_LIMIT
    assert Path(state.path).stat().st_size < 2_000_000
    for slot in range(count):
        row = restored.data["http://127.0.0.1:8385/" + str(slot)]
        assert row["cursor"] == slot + 1
        assert row["uncertain_act_commands"]["lost"]["nonce"] == "lost"
        assert row["retired_actions"] == {"older": "timeline_reset"}
        assert row["deferred_events"][0]["text"] == "Not shown yet"
        if slot < count - state._DISPLAY_CACHE_LIMIT:
            assert not any(field in row for field in state._DISPLAY_CACHE_FIELDS)


def test_recently_updated_cache_survives_and_stop_drops_its_old_surface(tmp_path, monkeypatch):
    monkeypatch.setattr(ClientState, "_DISPLAY_CACHE_LIMIT", 2)
    state = ClientState(str(tmp_path))
    for key in ("first", "second"):
        state.set_continuation_metadata(key, {"last_choices": [key], "last_request_id": key})
    state.save()
    state.set_cursor("first", 99)
    state.set_continuation_metadata("third", {"last_choices": ["third"]})
    state.save()
    assert state.data["first"]["last_choices"] == ["first"]
    assert "last_choices" not in state.data["second"]
    state.invalidate_continuation("first")
    state.save()
    assert not any(name in state.data["first"] for name in state._DISPLAY_CACHE_FIELDS)
    assert state.data["first"]["cursor"] == 99
    assert state.data["_cli_control_epochs"]["first"] == 1


def test_dead_checkpoint_stages_are_reaped_but_live_and_unrelated_files_remain(tmp_path):
    state = ClientState(str(tmp_path))
    script = (
        "import os,sys; from vnflight.jsonl_store import JsonlStore; "
        "fd,path=JsonlStore.stage(sys.argv[1]); os.write(fd,b'owned stage'); "
        "os.close(fd); print(os.getpid()); print(path)"
    )
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-B", "-c", script, state.path],
                            capture_output=True, text=True, check=True, env=env, timeout=10)
    pid, dead_path = result.stdout.strip().splitlines()
    dead = Path(dead_path)
    legacy_dead = Path(state.path + ".tmp-" + pid + "-1")
    legacy_dead.write_bytes(b"dead legacy checkpoint")
    live_fd, live_path = JsonlStore.stage(state.path)
    os.close(live_fd)
    live = Path(live_path)
    legacy_live = Path(state.path + ".tmp-" + str(os.getpid()) + "-2")
    legacy_live.write_bytes(b"live checkpoint")
    lock = tmp_path / "cli-owned-slot-test.lock"
    lock.write_bytes(b"lock")
    unrelated = tmp_path / "keep.tmp"
    unrelated.write_bytes(b"unrelated")
    state.set_cursor("owned", 4)
    state.save()
    assert not dead.exists() and not legacy_dead.exists()
    assert live.exists() and legacy_live.read_bytes() == b"live checkpoint"
    assert lock.read_bytes() == b"lock" and unrelated.read_bytes() == b"unrelated"
    assert ClientState(str(tmp_path)).get_cursor("owned") == 4


@pytest.mark.parametrize("liveness", ["alive", "unknown"])
def test_legacy_stage_is_not_deleted_without_a_dead_owner(tmp_path, monkeypatch, liveness):
    state = ClientState(str(tmp_path))
    stage = Path(state.path + ".tmp-99-1")
    stage.write_bytes(b"unconfirmed owner")
    monkeypatch.setattr("vnflight.lib.pid_state", lambda pid: liveness)
    state.set_cursor("owned", 3)
    state.save()
    assert stage.read_bytes() == b"unconfirmed owner"


def test_checkpoint_housekeeping_never_follows_a_link(tmp_path, monkeypatch):
    state = ClientState(str(tmp_path))
    class Link:
        name = Path(state.path).name + ".tmp-99-1"
        path = "must-not-unlink"
        def is_file(self, *, follow_symlinks=True):
            assert follow_symlinks is False
            return False
    monkeypatch.setattr(JsonlStore, "cleanup_stages", lambda path: None)
    monkeypatch.setattr("vnflight.lib.os.scandir", lambda path: [Link()])
    monkeypatch.setattr("vnflight.lib.os.unlink", lambda path: pytest.fail("A link was removed"))
    state._cleanup_stages(Path(state.path))
