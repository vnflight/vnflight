"""Stops and launches say when an earlier game's cleanup is unconfirmed.

MCP's private shutdown once counted a
stop with retained cleanup as clean, and a launch blocked by this session's
own unconfirmed cleanup row blamed a delegated reservation.
"""
from types import SimpleNamespace as NS

import pytest

from vnflight import mcp, session_runtime
from vnflight.credentials import CredentialError
from test_session_runtime import running_bridge, sleepers, runtime_for  # noqa: F401  (fixtures)
from credential_helpers import provision


@pytest.mark.parametrize("retained", [False, True])
def test_private_shutdown_reports_a_retained_cleanup_as_incomplete(monkeypatch, retained):
    document = {"reservations": {"one": {"status": "claimed", "process": {"pid": 1}}}}
    def stop(runtime, identity, warnings=None, **kw):
        document["reservations"][identity].update(status="ended")
        if retained:
            document["reservations"][identity]["cleanup_pending"] = True
    monkeypatch.setattr(mcp, "stop_reservation", stop)
    runtime = NS(refresh=lambda: document)
    results = mcp.stop_owned_games(NS(client=NS(session_runtime=runtime)))
    assert results[0]["ok"] is (not retained)
    assert results[0].get("cleanup_unconfirmed", False) is retained


def test_a_launch_blocked_by_its_own_unconfirmed_cleanup_says_so(monkeypatch, tmp_path):
    old = dict(game_id="fixture", status="ended", cleanup_pending=True, installation=str(tmp_path))
    runtime = NS(binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge"),
                 data_dir=tmp_path, refresh=lambda: {"reservations": {"old": old}, "active_reservation": None},
                 reserve_game=lambda *a: pytest.fail("must not reserve"))
    monkeypatch.setattr(session_runtime, "prepare_launch_options", lambda *a, **kw: ({}, [], False))
    monkeypatch.setattr(session_runtime, "check_install_handoff", lambda *a: None)
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a: dict(bridge_launch_id="bridge",
        shim_protocol_version=session_runtime.SHIM_PROTOCOL_VERSION))
    prepared = dict(game={}, command="owned.exe", timeout=1, root=tmp_path, install_root=tmp_path,
                    canonical="fixture", store_launch=False, shim_note=None,
                    launch_plan=dict(installation=str(tmp_path)))
    with pytest.raises(CredentialError, match="cleanup is unconfirmed"):
        session_runtime.launch_in_session(runtime, "fixture", str(tmp_path), None, prepared=prepared)


def _delegated_stop_with_peer_pending(tmp_path, monkeypatch, *, pid, verify_code):
    # A peer's stop ends the reservation with a pending cleanup obligation
    # while this delegated stop polls after its quit. No OS process is used.
    from unittest.mock import patch
    from vnflight import process_ownership
    binding = NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge")
    record = dict(game_id="fixture", slot_id=1, status="claimed")
    document = dict(reservations={"one": record})
    ended = dict(state="ended", end_reason="freed", cleanup=dict(pending=True))
    replies = iter([dict(state="claimed", game_pid=123), ended, ended, ended])
    posts = []

    def request(method, url, body=None, **kw):
        posts.append(body["operation"])
        return (verify_code, dict(cleanup=dict(pending=False))) if body["operation"] == "verify" else (
            200, dict(cleanup=dict(pending=True)))
    client = NS(last_http_status=200, _send_command=lambda *a, **kw: NS(response={}), _request=request)
    runtime = NS(binding=binding, data_dir=tmp_path, selected=lambda _: ("one", record),
                 mutate=lambda change: change(document), refresh=lambda: document,
                 client=lambda **kw: client, reservation_status=lambda _: (200, next(replies)))
    monkeypatch.setattr(process_ownership, "pid_state", lambda value: pid)
    warnings = []
    with patch.object(session_runtime, "probe_bridge", return_value=dict(bridge_launch_id="bridge")):
        try:
            slot = session_runtime.stop_reservation(runtime, "one", quit_wait=1, warnings=warnings,
                                                    retained_raises=True)
        except session_runtime.StopIncomplete as exc:
            slot = exc
    return slot, record, warnings, posts


def test_a_delegated_stop_keeps_a_peer_reported_pending_cleanup(tmp_path, monkeypatch):
    slot, record, warnings, posts = _delegated_stop_with_peer_pending(
        tmp_path, monkeypatch, pid="alive", verify_code=409)
    assert isinstance(slot, session_runtime.StopIncomplete)
    assert record["cleanup_pending"] is True and record["status"] == "ended"
    assert warnings and "Retry stop" in warnings[0]


def test_a_delegated_stop_completes_once_the_bridge_verifies_the_peer_cleanup(tmp_path, monkeypatch):
    slot, record, warnings, posts = _delegated_stop_with_peer_pending(
        tmp_path, monkeypatch, pid="dead", verify_code=200)
    assert slot == 1 and not record.get("cleanup_pending") and not warnings
    assert posts == ["verify"]


def test_a_delegated_stop_keeps_the_obligation_when_the_bridge_cannot_verify(tmp_path, monkeypatch):
    slot, record, warnings, posts = _delegated_stop_with_peer_pending(
        tmp_path, monkeypatch, pid="dead", verify_code=409)
    assert isinstance(slot, session_runtime.StopIncomplete)
    assert record["cleanup_pending"] is True
    assert "could not verify" in warnings[0]



@pytest.mark.parametrize("verify, clean", [
    ((409, dict(error="cleanup_pending")), False),
    ((200, dict(cleanup=dict(pending=False))), True),
    ((200, dict(cleanup=dict(pending=False, abandoned=dict(at=1.0, last_observation=None, reason="operator")))), True),
])
def test_cleanup_pending_on_a_claimed_reply_is_verified_after_our_own_free(tmp_path, monkeypatch, verify, clean):
    # A peer retains its obligation before freeing the slot: the final read
    # is still claimed with cleanup pending, and this stop's own free wins.
    binding = NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge")
    record = dict(game_id="fixture", slot_id=1, status="claimed")
    document = dict(reservations={"one": record})
    initial = dict(state="claimed", game_pid=None)
    statuses = iter([initial, dict(initial, cleanup=dict(pending=True))])
    operations = []

    def request(method, path, body):
        operations.append(body["operation"])
        return verify
    client = NS(last_http_status=200, _send_command=lambda *a, **kw: NS(response={}),
                free_slot=lambda slot: (True, {"freed": slot}), _request=request)
    runtime = NS(binding=binding, data_dir=tmp_path, selected=lambda _: ("one", record),
                 mutate=lambda f: f(document), refresh=lambda: document,
                 client=lambda **kw: client, reservation_status=lambda _: (200, next(statuses)))
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda _: dict(bridge_launch_id="bridge"))
    warnings = []
    try:
        slot = session_runtime.stop_reservation(runtime, "one", quit_wait=0, warnings=warnings,
                                                retained_raises=True)
    except session_runtime.StopIncomplete:
        slot = None
    assert operations == ["verify"]
    if clean:
        assert slot == 1 and not record.get("cleanup_pending")
        abandoned = verify[1]["cleanup"].get("abandoned")
        assert record.get("cleanup_abandoned") == abandoned
        assert bool(warnings) is bool(abandoned)
    else:
        assert slot is None and record["cleanup_pending"] is True and warnings


def test_a_stop_carries_the_audit_when_the_bridge_dropped_the_cleanup_record(tmp_path, monkeypatch):
    # A full store can drop a peer's abandonment audit: verify then finds
    # no record. That is not proof of exit; the stop keeps an audit and warns.
    binding = NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge")
    record = dict(game_id="fixture", slot_id=1, status="claimed")
    document = dict(reservations={"one": record})
    initial = dict(state="claimed", game_pid=None)
    statuses = iter([initial, dict(initial, cleanup=dict(pending=True))])
    client = NS(last_http_status=200, _send_command=lambda *a, **kw: NS(response={}),
                free_slot=lambda slot: (True, {"freed": slot}),
                _request=lambda method, path, body: (200, dict(cleanup=None)))
    runtime = NS(binding=binding, data_dir=tmp_path, selected=lambda _: ("one", record),
                 mutate=lambda f: f(document), refresh=lambda: document,
                 client=lambda **kw: client, reservation_status=lambda _: (200, next(statuses)))
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda _: dict(bridge_launch_id="bridge"))
    warnings = []
    assert session_runtime.stop_reservation(runtime, "one", quit_wait=0, warnings=warnings,
                                            retained_raises=True) == 1
    assert record["cleanup_abandoned"]["reason"].startswith("bridge no longer holds")
    assert len(warnings) == 1 and "may still be running" in warnings[0]
    from vnflight.credentials import validate_session
    validate_session(dict(version=2, principal="operator",
                          bridge=dict(url="http://127.0.0.1:1", bridge_launch_id="bridge"),
                          reservations=dict(one=dict(record, slot_token="synthetic")),
                          active_reservation=None))


def test_a_stop_whose_final_session_write_fails_keeps_its_outcome_and_retry(
        tmp_path, running_bridge, sleepers, monkeypatch, capsys):
    import errno
    import json
    import sys
    from vnflight import cli
    child = sleepers()
    client = provision(running_bridge, "owned-stop", game_pid=child.pid)
    runtime = runtime_for(client, tmp_path / "session", child)
    identity, before = runtime.selected("owned-stop")
    real_mutate = runtime.mutate
    disk_full = [True]

    def mutate(callback):
        if disk_full[0] and callback.__name__ == "completed":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_mutate(callback)

    monkeypatch.setattr(runtime, "mutate", mutate)
    monkeypatch.setattr(cli, "_cli_runtime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(tmp_path / "cli"))
    monkeypatch.setattr(sys, "argv", ["vnflight", "--json", "--no-state", "stop", "owned-stop"])
    assert cli.main() != 0
    reply = json.loads(capsys.readouterr().out)
    assert child.poll() is not None
    assert reply["stop_phase"] == "after_signal" and reply["cleanup_unconfirmed"] is True
    assert reply["game_exited"] is True and reply["session_record_unsaved"] is True
    assert reply["game_launch_id"] == identity and reply["slot_id"] == before["slot_id"]
    assert reply["session_file"] == str(runtime.path)
    assert "session file could not be updated (No space left on device)" in reply["error"]
    assert "the session record may not show this stop" in reply["error"]
    assert "once the session file can be written" in reply["error"]
    assert "run stop again for " + identity in reply["error"] and str(runtime.path) in reply["error"]
    assert runtime.refresh()["reservations"][identity]["status"] != "ended"

    disk_full[0] = False
    assert cli.main() == 0
    retried = json.loads(capsys.readouterr().out)
    assert retried["success"] is True and not retried.get("cleanup_unconfirmed")
    saved = runtime.refresh()["reservations"][identity]
    assert saved["status"] == "ended" and "process" not in saved


def test_a_session_file_failure_before_any_signal_says_only_that_nothing_was_sent():
    exc = session_runtime.StopIncomplete("The session file could not be updated (Access is denied)",
                                         signalled=False, record_unsaved=True)
    result = session_runtime.stop_incomplete_result(exc, game_launch_id="L1", session_file="s.json")
    assert result["stop_phase"] == "before_signal" and result["session_record_unsaved"] is True
    assert "Nothing was sent to the game" in result["error"]
    assert "may not show this stop" not in result["error"]
    assert "once the session file can be written, run stop again for L1 with session file s.json" in result["error"]


def test_a_refused_process_termination_is_not_reported_as_a_session_file_failure(
        tmp_path, running_bridge, sleepers, monkeypatch, capsys):
    import errno
    import json
    import sys
    from vnflight import cli
    child = sleepers()
    client = provision(running_bridge, "owned-stop", game_pid=child.pid)
    runtime = runtime_for(client, tmp_path / "session", child)
    identity, _ = runtime.selected("owned-stop")

    def refuse(record):
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(session_runtime, "terminate_owned_process", refuse)
    monkeypatch.setattr(cli, "_cli_runtime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(tmp_path / "cli"))
    monkeypatch.setattr(sys, "argv", ["vnflight", "--json", "--no-state", "stop", "owned-stop"])
    assert cli.main() != 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["stop_phase"] == "after_signal" and reply["cleanup_unconfirmed"] is True
    assert reply["game_launch_id"] == identity
    assert reply["error"].startswith("The game process could not be terminated (Access is denied)")
    assert "session_record_unsaved" not in reply and "session file" not in reply["error"]
    assert "run stop again" in reply["error"]


def test_a_completed_stop_survives_a_failed_reading_position_save(
        tmp_path, running_bridge, sleepers, monkeypatch, capsys):
    import errno
    import json
    import sys
    from unittest import mock
    from vnflight import cli
    child = sleepers()
    client = provision(running_bridge, "owned-stop", game_pid=child.pid)
    runtime = runtime_for(client, tmp_path / "session", child)
    identity, _ = runtime.selected("owned-stop")
    monkeypatch.setattr(cli, "_cli_runtime", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(cli, "default_state_dir", lambda: str(tmp_path / "cli"))
    monkeypatch.setattr(sys, "argv", ["vnflight", "--json", "stop", "owned-stop"])
    monkeypatch.setattr(cli.ClientState, "save",
                        mock.Mock(side_effect=OSError(errno.ENOSPC, "No space left on device")))
    assert cli.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert child.poll() is not None
    assert runtime.refresh()["reservations"][identity]["status"] == "ended"
    assert receipt["success"] is True and receipt["game_launch_id"] == identity
    assert any("reading position could not be saved (No space left on device)" in warning
               for warning in receipt["warnings"])
