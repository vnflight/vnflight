"""Only logs created by the launcher enter its bounded retention policy."""
import os
import time
from types import SimpleNamespace

import pytest

from vnflight import lib, log_retention


@pytest.mark.parametrize("spawn_fails", [False, True])
def test_game_stdout_creation_registers_and_prunes_owned_logs(tmp_path, monkeypatch, spawn_fails):
    old = tmp_path / "game_old_stdout.log"
    unrelated = tmp_path / "game_manual_stdout.log"
    for path in (old, unrelated):
        path.write_text("old output", encoding="utf-8")
        stamp = time.time() - 2 * log_retention.LOG_RETENTION_LIVE_SECONDS
        os.utime(path, (stamp, stamp))
    log_retention.note_owned_log(str(old))
    monkeypatch.setitem(log_retention.LOG_RETENTION_LIMITS, "game_", (0, 0))
    monkeypatch.delenv("VNFLIGHT_LOG_RETENTION", raising=False)
    fresh = tmp_path / "game_current_stdout.log"

    def spawn(command, **kwargs):
        kwargs["stdout"].write("startup diagnostic\n")
        if spawn_fails:
            raise FileNotFoundError("missing executable")
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(lib.subprocess, "Popen", spawn)
    pid, error = lib._launch_subprocess(["fixture"], log_file=str(fresh), environment={})
    assert bool(error) is spawn_fails
    assert pid == (None if spawn_fails else 12345)
    assert fresh.read_text(encoding="utf-8") == "startup diagnostic\n"
    assert fresh.name in (tmp_path / log_retention.OWNED_LOGS_MANIFEST).read_text().splitlines()
    assert not old.exists()
    assert unrelated.read_text() == "old output"
