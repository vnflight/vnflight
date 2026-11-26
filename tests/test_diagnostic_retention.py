"""Retention stays bounded without acquiring ownership of unrelated files."""
import os
import threading
import time
from types import SimpleNamespace as NS

from vnflight import log_retention as logs
from test_shim_static import load_shim_functions


def test_retention_scan_interval_survives_wall_clock_steps(tmp_path, monkeypatch):
    clock = NS(wall=2_000_000.0, elapsed=1.0)
    monkeypatch.setattr(logs, 'time', NS(time=lambda: clock.wall, monotonic=lambda: clock.elapsed))
    monkeypatch.setitem(logs.LOG_RETENTION_LIMITS, 'game_', (0, 0))
    monkeypatch.delenv('VNFLIGHT_LOG_RETENTION', raising=False)
    def closed_log(name):
        path = tmp_path / name
        path.write_text('closed')
        os.utime(path, (1, 1))
        logs.note_owned_log(str(path))
        return path
    first = closed_log('game_first.log')
    assert logs.prune_owned_logs(str(tmp_path)) == [first.name]
    second = closed_log('game_second.log')
    clock.wall += 3600  # A wall-clock jump does not expire the scan interval.
    assert logs.prune_owned_logs(str(tmp_path)) == []
    clock.wall -= 7200
    clock.elapsed += logs.LOG_RETENTION_INTERVAL_SECONDS + 1
    assert logs.prune_owned_logs(str(tmp_path)) == [second.name]


def test_missing_manifest_entries_are_retired_but_io_errors_are_not(tmp_path, monkeypatch):
    missing, locked, manual = [tmp_path / name for name in (
        "game_missing.log", "game_locked.log", "game_manual.log")]
    locked.write_text("locked log", encoding="utf-8")
    manual.write_text("not owned", encoding="utf-8")
    logs.note_owned_log(str(missing))
    logs.note_owned_log(str(locked))
    original = os.stat
    def stat(path, *args, **kwargs):
        if str(path) == str(locked):
            raise PermissionError("temporary lock")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(logs.os, "stat", stat)
    monkeypatch.delenv("VNFLIGHT_LOG_RETENTION", raising=False)
    assert logs.prune_owned_logs(str(tmp_path), force=True) == []
    assert (tmp_path / logs.OWNED_LOGS_MANIFEST).read_text().splitlines() == [locked.name]
    assert locked.read_text() == "locked log" and manual.read_text() == "not owned"


def test_debug_logging_reuses_bounded_files_across_launches(tmp_path):
    legacy = tmp_path / "vnflight_debug_previous.log"
    legacy.write_text("older diagnostic stays untouched", encoding="utf-8")
    ns = load_shim_functions("_vnf_log", "_vnf_append_diagnostic_log",
        "_vnf_debug_log_file", namespace=dict(
            _vnf_text=str, _vnf_os_module=os, _vnf_time_module=time,
            _vnf_anomaly_log_lock=threading.RLock(), _vnf_debug_log_path=[None],
            _vnf_log_ring=[], vnf_player=NS(debug=True, debug_logs=str(tmp_path), _launch_id="first"),
            print=lambda *_: None,
            renpy=NS(config=NS(basedir=str(tmp_path)), exports=NS(fsdecode=os.fsdecode))))
    # Use the actual log entry point, including UTF-8 and a record larger than
    # either retained file. Reinitializing the path models a fresh shim process.
    for launch in range(3):
        ns["_vnf_debug_log_path"][0] = None
        ns["vnf_player"]._launch_id = "launch-" + str(launch)
        path = ns["_vnf_debug_log_file"]()
        with open(path, encoding="utf-8") as stream:
            assert "launch-" + str(launch) in stream.read()
        ns["_vnf_log"]("\u6771\u4eac" * (1024 * 512))
        ns["_vnf_log"]("last record")
    current = tmp_path / "vnflight_debug_current.log"
    assert current.read_text(encoding="utf-8").endswith("last record\n")
    assert {p.name for p in tmp_path.iterdir()} == {
        legacy.name, current.name, current.name + ".1"}
    assert all((tmp_path / name).stat().st_size <= 1024 * 1024
               for name in (current.name, current.name + ".1"))
    assert legacy.read_text() == "older diagnostic stays untouched"
