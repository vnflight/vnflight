"""Contract & Stateful Specification: Credentials & Session Storage.

Covers ``src/vnflight/credentials.py`` and ``open_session`` principal/envelope
enforcement with zero HTTP servers, zero ``time.sleep()``, and targeted real-OS
child-process identity/launch checks:

- CR1: ``reject_token_arguments``, ``is_path_link``, ``is_loopback_address``,
  and ``credential_bridge_url`` normalization & refusals.
- CR2: ``CredentialBinding``, ``Credential``, ``credential_from_document``, and
  ``resolve_credentials`` across operator/agent roles and environment rules.
- CR3: Session paths, ``validate_save_slot``, ``game_base_environment``, and
  ``build_child_env`` sanitization & flag contracts.
- CR4: ``new_session``, ``validate_session`` exhaustive v2 schema validation,
  ``record_is_settled``, ``record_install_claim``, ``record_has_no_handoff``,
  and duplicate JSON key rejection.
- CR5: ``load_session``, ``load_credential_file``, ``session_credentials``,
  ``_session_private_directory``, ``restrict_private_file``,
  ``_session_sync_directory``, and ``_session_cleanup_temporaries``.
- CR6: ``_session_file_lock``, ``session_lock``, ``prune_session_lock``,
  ``update_session``, ``write_private_document``, ACL pre-write privacy,
  clock-injected contention/replace retry, and ``open_session`` envelope checks.
- CR7: ``SessionStorageStateMachine`` Hypothesis stateful verification.
"""
from __future__ import annotations
from format_helpers import patch_text_interface
from vnflight import cli_install
from vnflight import lifecycle_handlers

import argparse
import contextlib
import errno
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from vnflight import credentials as c
from vnflight.credentials import (
    Credential,
    CredentialBinding,
    CredentialError,
    CredentialRole,
    Principal,
    SessionFormatError,
    SessionLockTimeout,
    agent_session_path,
    build_child_env,
    credential_bridge_url,
    credential_from_document,
    game_base_environment,
    is_loopback_address,
    is_path_link,
    load_credential_file,
    load_session,
    new_session,
    operator_session_directory,
    operator_session_path,
    prune_session_lock,
    record_has_no_handoff,
    record_install_claim,
    record_is_settled,
    reject_token_arguments,
    resolve_credentials,
    session_credentials,
    session_lock,
    update_session,
    validate_save_slot,
    validate_session,
    write_private_document,
)
from vnflight.session_runtime import open_session


def _binding(bridge_id: str = "bridge-a", game_id: str | None = "game-a", slot_id: int | None = 1) -> CredentialBinding:
    return CredentialBinding("http://localhost:8385/", bridge_id, game_id, slot_id)


def _cred(role: str = "slot", token: str = "private-secret", target: CredentialBinding | None = None) -> Credential:
    target = target or _binding()
    if role != "slot":
        target = target.bridge_only()
    return Credential(role, target, token)


def _row(name: str = "game-a") -> dict[str, Any]:
    return {"game_id": name, "slot_id": None, "slot_token": "secret-" + name, "status": "pending"}


def _valid_process(pid: int = 42) -> dict[str, Any]:
    return {"pid": pid, "created_at": 1234.5, "executable": "C:/Owned/game.exe"}


# ---------------------------------------------------------------------------
# CR1: CLI token argument rejection, link detection, and loopback URL rules
# ---------------------------------------------------------------------------


def test_cr1_token_arg_rejection_link_detection_and_loopback_urls(tmp_path, monkeypatch):
    # 1. reject_token_arguments
    parser = argparse.ArgumentParser()
    reject_token_arguments(parser, ["state", "--", "--token=allowed-after-double-dash"])
    for flag in ("--token", "--token=secret", "--reservation-token=s", "--replacement-token"):
        with pytest.raises(SystemExit):
            reject_token_arguments(parser, ["state", flag])

    # 2. is_path_link: missing, child under regular file, regular file, reparse/symlink, and EACCES/EIO/ELOOP propagation
    reg = tmp_path / "regular.bin"
    reg.write_bytes(b"data")
    assert is_path_link(reg) is False
    assert is_path_link(tmp_path / "missing") is False
    assert is_path_link(reg / "child" / "saves") is False

    for err_no in (errno.EACCES, errno.EIO, errno.ELOOP):
        with monkeypatch.context() as mp:
            mp.setattr(Path, "lstat", lambda _self: (_ for _ in ()).throw(OSError(err_no, "lookup failed")))
            with pytest.raises(OSError) as caught:
                is_path_link(tmp_path / "x")
            assert caught.value.errno == err_no

    with monkeypatch.context() as mp:
        mp.setattr(Path, "lstat", lambda _self: SimpleNamespace(st_mode=0o100644, st_reparse_tag=0xA0000003, st_file_attributes=0))
        assert is_path_link(reg) is True
        mp.setattr(Path, "lstat", lambda _self: SimpleNamespace(st_mode=0o100644, st_reparse_tag=0, st_file_attributes=0x400))
        assert is_path_link(reg) is True

    # 3. is_loopback_address & credential_bridge_url
    assert is_loopback_address(ipaddress.ip_address("127.0.0.1")) is True
    assert is_loopback_address(ipaddress.ip_address("::1")) is True
    assert is_loopback_address(ipaddress.ip_address("::ffff:127.0.0.1")) is True
    assert is_loopback_address(ipaddress.ip_address("::ffff:10.0.0.1")) is False
    assert is_loopback_address(ipaddress.ip_address("192.168.1.1")) is False

    assert credential_bridge_url("http://localhost:8385/") == "http://127.0.0.1:8385"
    assert credential_bridge_url("http://127.0.0.1") == "http://127.0.0.1:80"
    assert credential_bridge_url("http://[::1]:9500/") == "http://[::1]:9500"
    for bad_url in (
        "", " http://127.0.0.1:8385", "http://127.0.0.1:8385\n", "https://127.0.0.1:8385",
        "http://user@127.0.0.1:8385", "http://:pass@127.0.0.1:8385", "http://127.0.0.1:8385/sub",
        "http://127.0.0.1:8385?a=1", "http://127.0.0.1:8385#frag", "http://127.0.0.1:0",
        "http://[::1%25eth0]:8385", "http://example.com:8385", "http://10.0.0.1:8385", 123,
    ):
        with pytest.raises(CredentialError):
            credential_bridge_url(bad_url)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# CR2: Bindings, Credentials, Typed Documents & Pure Resolution
# ---------------------------------------------------------------------------


def test_cr2_bindings_credentials_documents_and_resolution():
    # 1. CredentialBinding & Credential
    b_full = _binding("b1", "g1", 3)
    assert b_full.bridge_only() == CredentialBinding("http://127.0.0.1:8385", "b1")
    for bad_b in (
        ("http://127.0.0.1:8385", ""),
        ("http://127.0.0.1:8385", " b "),
        ("http://127.0.0.1:8385", "b\x7f"),
        ("http://127.0.0.1:8385", "b1", ""),
        ("http://127.0.0.1:8385", "b1", "g1", 0),
        ("http://127.0.0.1:8385", "b1", "g1", True),
        ("http://127.0.0.1:8385", "b1", None, 1),
    ):
        with pytest.raises(CredentialError):
            CredentialBinding(*bad_b)  # type: ignore[arg-type]

    slot_c = _cred("slot", "secret-val")
    assert "secret-val" not in repr(slot_c)
    with pytest.raises(CredentialError, match="Unknown credential role"):
        Credential("shim", b_full, "tok")  # type: ignore[arg-type]
    with pytest.raises(CredentialError, match="Missing credential binding"):
        Credential(CredentialRole.SLOT, "not-binding", "tok")  # type: ignore[arg-type]
    with pytest.raises(CredentialError, match="full reservation binding"):
        Credential(CredentialRole.SLOT, CredentialBinding("http://127.0.0.1:8385", "b1", "g1", None), "tok")
    with pytest.raises(CredentialError, match="Bridge role"):
        Credential(CredentialRole.ADMIN, b_full, "tok")

    # 2. credential_from_document
    doc_slot = {"role": "slot", "token": "t", "bridge_url": "http://localhost:8385", "bridge_launch_id": "b", "game_launch_id": "g", "slot_id": 1}
    assert credential_from_document(doc_slot).binding.bridge_url == "http://127.0.0.1:8385"
    doc_admin = {"role": "admin", "token": "t", "bridge_url": "http://127.0.0.1:8385", "bridge_launch_id": "b"}
    assert credential_from_document(doc_admin).role == CredentialRole.ADMIN
    for bad_doc in (
        dict(doc_slot, extra=1),
        {k: v for k, v in doc_slot.items() if k != "slot_id"},
        dict(doc_admin, slot_id=1),
        {"role": "unknown"},
    ):
        with pytest.raises(CredentialError):
            credential_from_document(bad_doc)

    # 3. resolve_credentials
    res_ag = resolve_credentials("agent", _binding(), stored={"slot": slot_c}, environment={"VNFLIGHT_SLOT_CAPABILITY": slot_c.token})
    assert res_ag.slot == slot_c and slot_c.token not in repr(res_ag)
    assert resolve_credentials("agent", _binding(), stored={"slot": _binding()}, environment={"VNFLIGHT_SLOT_CAPABILITY": "fresh"}).slot.token == "fresh"
    exp_c = _cred("slot", "explicit-tok")
    assert resolve_credentials("agent", _binding(), explicit={"slot": exp_c}, stored={"slot": slot_c}).slot == exp_c
    op_res = resolve_credentials(
        "operator",
        _binding(),
        stored={"admin": _cred("admin"), "launcher": _binding().bridge_only(), "slot": slot_c},
        environment={"VNFLIGHT_LAUNCHER_TOKEN": "lnch-tok"},
    )
    assert op_res.admin is not None and op_res.launcher.token == "lnch-tok" and op_res.slot == slot_c

    for bad_call in (
        lambda: resolve_credentials("unknown", _binding()),
        lambda: resolve_credentials("agent", "not-binding"),
        lambda: resolve_credentials("operator", _binding(), environment={"VNFLIGHT_PRINCIPAL": "agent"}),
        lambda: resolve_credentials("agent", _binding(), environment={"VNFLIGHT_TOKEN": "legacy"}),
        lambda: resolve_credentials("agent", _binding(), explicit={"unknown_role": slot_c}),
        lambda: resolve_credentials("agent", _binding(), stored={"admin": _cred("admin")}),
        lambda: resolve_credentials("agent", _binding(), explicit={"admin": _cred("admin")}),
        lambda: resolve_credentials("agent", _binding(), environment={"VNFLIGHT_ADMIN_TOKEN": "adm"}),
        lambda: resolve_credentials("agent", _binding(), environment={"VNFLIGHT_SLOT_CAPABILITY": "unbacked"}),
        lambda: resolve_credentials("agent", _binding(), stored={"slot": slot_c}, environment={"VNFLIGHT_SLOT_CAPABILITY": "mismatch"}),
        lambda: resolve_credentials("agent", _binding(), explicit={"slot": slot_c}, stored={"slot": slot_c}, environment={"VNFLIGHT_SLOT_CAPABILITY": "mismatch"}),
        lambda: resolve_credentials("agent", _binding(), stored={"slot": _binding("other")}, environment={"VNFLIGHT_SLOT_CAPABILITY": "tok"}),
        lambda: resolve_credentials("agent", _binding(), explicit={"slot": _cred("launcher")}),
        lambda: resolve_credentials("agent", _binding(), explicit={"slot": None}),
    ):
        with pytest.raises(CredentialError) as exc_info:
            bad_call()
        assert "private-secret" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# CR3: Paths, Save-Slot Validation & Child Environment Sanitization
# ---------------------------------------------------------------------------


def test_cr3_paths_save_slot_and_child_env_sanitization(tmp_path):
    assert operator_session_directory(tmp_path, "http://127.0.0.1:8385").parent.name == "operator"
    assert operator_session_path(tmp_path, _binding()) == operator_session_path(tmp_path, CredentialBinding("http://127.0.0.1:8385", "bridge-a"))
    assert operator_session_path(tmp_path, _binding()) != operator_session_path(tmp_path, _binding("bridge-b"))
    assert agent_session_path(tmp_path, "../../escape").parent == (tmp_path / "sessions" / "agents").absolute()

    assert validate_save_slot("Agent_1-A") == "agent_1-a"
    assert validate_save_slot("a" * 128) == "a" * 128
    for bad_slot in (None, "", "a" * 129, "bad/slot", "日本語", "con", "PRN", "aux", "NUL", "com1", "COM9", "lpt1", "LPT9"):
        with pytest.raises(CredentialError):
            validate_save_slot(bad_slot)
    assert validate_save_slot("com0") == "com0"

    parent = {
        "PATH": "bin", "SDL_VIDEODRIVER": "dummy", "RENPY_CUSTOM": "1", "PROTON_LOG": "1",
        "OPENAI_API_KEY": "secret-key", "VNFLIGHT_ADMIN_TOKEN": "adm", "VNFLIGHT_TOKEN": "old",
        "vnflight_shim_token": "stray-lower",
    }
    assert game_base_environment(parent) == {"PATH": "bin", "SDL_VIDEODRIVER": "dummy", "RENPY_CUSTOM": "1", "PROTON_LOG": "1"}

    ag_env = build_child_env(parent, kind="agent", data_dir=tmp_path, session_file=tmp_path / "s.json")
    assert ag_env["VNFLIGHT_PRINCIPAL"] == "agent" and ag_env["OPENAI_API_KEY"] == "secret-key"
    assert not {"VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_TOKEN", "vnflight_shim_token"} & ag_env.keys()

    gm_def = build_child_env(parent, kind="game", shim_token="sh", game_launch_id="gl", game_id="gid", bridge_url="http://localhost:8385")
    assert "OPENAI_API_KEY" not in gm_def and "vnflight_shim_token" not in gm_def
    assert gm_def["VNFLIGHT_SHIM_TOKEN"] == "sh" and gm_def["VNFLIGHT_GAME_ID"] == '"gid"'
    assert (gm_def["VNFLIGHT_ENABLED"], gm_def["VNFLIGHT_DEBUG"], gm_def["VNFLIGHT_STRICT_ACTION_BINDINGS"], gm_def["VNFLIGHT_EXTERNAL_LINKS"]) == ("1", "0", "0", "return")

    gm_cfg = build_child_env(
        parent, kind="game", shim_token="sh", game_launch_id="gl", game_id="gid",
        bridge_url="http://127.0.0.1:8385", save_slot="Slot_1", save_owner="Owner_1",
        enabled=False, debug=True, strict_action_bindings=True, move_host_pointer=True,
        external_links="open", debug_logs="trace.log",
    )
    assert gm_cfg["VNFLIGHT_SAVE_SLOT"] == "slot_1" and gm_cfg["VNFLIGHT_SAVE_OWNER"] == "owner_1"
    assert (gm_cfg["VNFLIGHT_ENABLED"], gm_cfg["VNFLIGHT_DEBUG"], gm_cfg["VNFLIGHT_STRICT_ACTION_BINDINGS"], gm_cfg["VNFLIGHT_MOVE_HOST_POINTER"]) == ("0", "1", "1", "1")
    assert gm_cfg["VNFLIGHT_EXTERNAL_LINKS"] == "open" and gm_cfg["VNFLIGHT_DEBUG_LOGS"] == "trace.log"

    for bad_env_call in (
        lambda: build_child_env(parent, kind="unknown"),
        lambda: build_child_env(parent, kind="agent", data_dir=tmp_path),
        lambda: build_child_env(parent, kind="agent", data_dir=tmp_path, session_file=tmp_path / "s.json", debug=True),
        lambda: build_child_env(parent, kind="game", data_dir=tmp_path, shim_token="s", game_launch_id="g", game_id="i", bridge_url="http://127.0.0.1:1"),
        lambda: build_child_env(parent, kind="game", shim_token="s", game_launch_id="g", game_id="i", bridge_url="http://127.0.0.1:1", enabled=1),
        lambda: build_child_env(parent, kind="game", shim_token="s", game_launch_id="g", game_id="i", bridge_url="http://127.0.0.1:1", move_host_pointer="1"),
        lambda: build_child_env(parent, kind="game", shim_token="s", game_launch_id="g", game_id="i", bridge_url="http://127.0.0.1:1", external_links="deny"),
    ):
        with pytest.raises(CredentialError):
            bad_env_call()


# ---------------------------------------------------------------------------
# CR4: Session Schema Validation & Reservation Row Predicates
# ---------------------------------------------------------------------------


def test_cr4_validate_session_schema_and_row_predicates(tmp_path):
    abs_dir = str((tmp_path / "abs").resolve())
    abs_file = str((tmp_path / "launch.json").resolve())
    proc = _valid_process()
    full_row = {
        "game_id": "g1",
        "slot_id": 1,
        "slot_token": "tok-1",
        "shim_token_hash": "a" * 64,
        "status": "claimed",
        "process": proc,
        "launched_children": [proc],
        "older_engine": False,
        "stop_requested": True,
        "cleanup_pending": False,
        "exit_observation": proc,
        "cleanup_abandoned": {"at": 123.5, "last_observation": proc, "reason": "operator"},
        "installation": abs_dir,
        "launch_resources": {"claim": abs_dir, "storage_roots": {"saves": abs_dir}},
        "launch_file": {"path": abs_file, "game_launch_id": "L1"},
    }
    sess = new_session(_binding(), Principal.AGENT)
    sess["launcher_token"] = "lnch-1"
    sess["reservations"]["L1"] = full_row
    sess["active_reservation"] = "L1"
    validated = validate_session(sess)
    assert validated == sess and validated is not sess

    # Exhaustive rejection of malformed session mutations
    bad_mutations = [
        lambda s: s.update(version=1),
        lambda s: s.update(version=True),
        lambda s: s.update(extra_top=1),
        lambda s: s.update(principal="shim"),
        lambda s: s["bridge"].update(url="http://localhost:8385"),  # non-canonical URL!
        lambda s: s["bridge"].update(extra=1),
        lambda s: s.update(launcher_token=""),
        lambda s: s.update(reservations=[]),
        lambda s: s.update(active_reservation="missing"),
        lambda s: s["reservations"]["L1"].update(unknown_key=1),
        lambda s: s["reservations"]["L1"].update(launched_children=[proc] * 33),
        lambda s: s["reservations"]["L1"].update(launched_children=[{"pid": 1}]),
        lambda s: s["reservations"]["L1"].update(older_engine=1),
        lambda s: s["reservations"]["L1"].update(stop_requested="no"),
        lambda s: s["reservations"]["L1"].update(cleanup_pending=0),
        lambda s: s["reservations"]["L1"].update(cleanup_abandoned={"at": float("nan"), "last_observation": None, "reason": "r"}),
        lambda s: s["reservations"]["L1"].update(cleanup_abandoned={"at": 1.0, "last_observation": None, "reason": ""}),
        lambda s: s["reservations"]["L1"].update(cleanup_abandoned={"at": 1.0, "last_observation": {"bad": 1}, "reason": "r"}),
        lambda s: s["reservations"]["L1"].update(exit_observation={"pid": 1}),
        lambda s: s["reservations"]["L1"].update(installation="relative/dir"),
        lambda s: s["reservations"]["L1"].update(shim_token_hash="A" * 64),
        lambda s: s["reservations"]["L1"].update(shim_token_hash="a" * 63),
        lambda s: s["reservations"]["L1"].update(launch_resources={"claim": "relative", "storage_roots": {}}),
        lambda s: s["reservations"]["L1"].update(launch_resources={"claim": None, "storage_roots": {"x": "relative"}}),
        lambda s: s["reservations"]["L1"].update(status="running"),
        lambda s: s["reservations"]["L1"].update(slot_id=None, status="claimed"),
        lambda s: s["reservations"]["L1"].update(process={"pid": 1}),
        lambda s: s["reservations"]["L1"].update(launch_file={"path": abs_file, "game_launch_id": "wrong"}),
        lambda s: s["reservations"]["L1"].update(launch_file={"path": "relative.json", "game_launch_id": "L1"}),
    ]
    for mut in bad_mutations:
        cand = validate_session(sess)
        mut(cand)
        with pytest.raises(SessionFormatError):
            validate_session(cand)

    # Row predicates: record_is_settled, record_install_claim, record_has_no_handoff
    assert record_is_settled({"status": "ended"}) is True
    assert record_is_settled({"status": "cancelled", "cleanup_pending": False}) is True
    assert record_is_settled({"status": "claimed"}) is False
    assert record_is_settled({"status": "ended", "process": proc}) is False
    assert record_is_settled({"status": "ended", "cleanup_pending": True}) is False

    assert record_install_claim({}) is None
    assert record_install_claim({"launch_resources": {"claim": abs_dir}}) == abs_dir
    assert record_has_no_handoff({}) is True
    assert record_has_no_handoff({"launch_file": {"path": abs_file}}) is False
    assert record_has_no_handoff({"launch_resources": {"claim": abs_dir}}) is False


def test_cr4_provisional_children_schema_and_settlement_predicate():
    proc = _valid_process()
    sess = new_session(_binding(), Principal.AGENT)
    sess["reservations"]["L1"] = {
        "game_id": "g1",
        "slot_id": 1,
        "slot_token": "tok-1",
        "status": "pending",
        "provisional_children": [proc],
    }
    sess["active_reservation"] = "L1"
    validated = validate_session(sess)
    assert validated["reservations"]["L1"]["provisional_children"] == [proc]

    for bad_list in ([proc] * 33, [{"pid": 1}], "not-a-list"):
        cand = validate_session(sess)
        cand["reservations"]["L1"]["provisional_children"] = bad_list
        with pytest.raises(SessionFormatError):
            validate_session(cand)

    assert record_is_settled({"status": "ended", "provisional_children": []}) is True
    assert record_is_settled({"status": "ended", "provisional_children": [proc]}) is False


# ---------------------------------------------------------------------------
# CR5 & CR6: File Storage, Locking, Reclamation, Retries & Envelope Authority
# ---------------------------------------------------------------------------


def test_cr5_file_posix_directory_sync_o077_permission(tmp_path, monkeypatch):
    class MissingRoot:
        def __init__(self, p: str | PureWindowsPath) -> None:
            self.path = PureWindowsPath(p)

        def exists(self) -> bool:
            return False

        @property
        def parent(self) -> "MissingRoot":
            return MissingRoot(self.path.parent)

        def __eq__(self, other: object) -> bool:
            return isinstance(other, MissingRoot) and self.path == other.path

        def __str__(self) -> str:
            return str(self.path)

    with pytest.raises(CredentialError, match="filesystem root: Q:"):
        c._session_private_directory(MissingRoot("Q:/missing/data"))  # type: ignore[arg-type]

    # POSIX directory sync & POSIX 0o077 permission check
    sync_calls: list[Any] = []
    fake_posix = SimpleNamespace(
        name="posix", O_RDONLY=0, O_DIRECTORY=123,
        open=lambda p, flags: sync_calls.append((p, flags)) or 42,
        fsync=lambda fd: sync_calls.append(("sync", fd)),
        close=lambda fd: sync_calls.append(("close", fd)),
    )
    with monkeypatch.context() as mp:
        mp.setattr(c, "os", fake_posix)
        c._session_sync_directory(tmp_path)
    assert sync_calls == [(tmp_path, 123), ("sync", 42), ("close", 42)]

    # 2. load_credential_file, session_credentials & duplicate JSON key refusal
    s_doc = new_session(_binding())
    s_doc["reservations"] = {"ga": _row("ga"), "gb": dict(_row("gb"), slot_id=2, status="ended")}
    assert session_credentials(s_doc) == {}
    s_doc["active_reservation"] = "ga"
    assert session_credentials(s_doc) == {}  # pending with slot_id=None yields no gameplay slot cred!
    s_doc["reservations"]["ga"].update(slot_id=1, status="claimed")
    s_doc["launcher_token"] = "ltok"
    creds = session_credentials(s_doc)
    assert creds["launcher"].token == "ltok" and creds["slot"].binding.slot_id == 1
    assert session_credentials(s_doc, "gb")["slot"].binding.slot_id == 2
    with pytest.raises(CredentialError, match="not present"):
        session_credentials(s_doc, "absent")

    cf_path = tmp_path / "cred.json"
    cf_path.write_text(json.dumps({"role": "launcher", "bridge_url": "http://localhost:8385", "bridge_launch_id": "b", "token": "s"}), encoding="utf-8")
    assert load_credential_file(cf_path).role == CredentialRole.LAUNCHER
    cf_path.write_text('{"role":"launcher","role":"admin"}', encoding="utf-8")
    with pytest.raises(CredentialError, match="Duplicate"):
        load_credential_file(cf_path)
    cf_path.write_bytes(b"\xff")
    with pytest.raises(CredentialError, match="Invalid typed credential JSON"):
        load_credential_file(cf_path)


def test_cr5_file_session_cleanup_temporaries_injected_wall_clock(tmp_path, monkeypatch):
    # 3. _session_cleanup_temporaries with injected wall_clock & ACL pre-write protection
    s_path = tmp_path / "sub" / "s.json"
    restricted_calls: list[str] = []
    real_restrict = c.restrict_private_file

    def check_empty_then_restrict(p):
        assert Path(p).read_bytes() == b""
        restricted_calls.append(str(p))
        real_restrict(p)

    with monkeypatch.context() as mp:
        mp.setattr(c, "restrict_private_file", check_empty_then_restrict)
        update_session(s_path, lambda _v: None, initial=new_session(_binding()))
        write_private_document(tmp_path / "sub" / "op.json", {"token": "sec"})
    assert len(restricted_calls) == 2

    # ACL failure preserves original file and cleans temporary file
    orig_bytes = s_path.read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(c, "restrict_private_file", lambda _p: (_ for _ in ()).throw(PermissionError("ACL refused")))
        with pytest.raises(PermissionError, match="ACL refused"):
            update_session(s_path, lambda v: v.update(launcher_token="never"))
    assert s_path.read_bytes() == orig_bytes and not list(s_path.parent.glob("*.tmp"))


def test_cr5_file_stale_recent_crash_temporaries_tmp(tmp_path):
    s_path = tmp_path / "sub" / "s.json"
    update_session(s_path, lambda _v: None, initial=new_session(_binding()))

    # Stale vs recent crash temporaries (.tmp and legacy .tmp-XXXXXXXX)
    now_t = s_path.stat().st_mtime + 1000.0
    old_t = now_t - 600.0
    stale_new = s_path.parent / "s.json.abcd1234.tmp"
    stale_leg = s_path.parent / "s.json.tmp-efgh5678"
    fresh_tmp = s_path.parent / "s.json.11112222.tmp"
    bad_len = s_path.parent / "s.json.short.tmp"
    bad_char = s_path.parent / "s.json.ZZZ-1234.tmp"
    other_file = s_path.parent / "other.json.abcd1234.tmp"
    dir_tmp = s_path.parent / "s.json.99998888.tmp"
    for f_tmp in (stale_new, stale_leg, fresh_tmp, bad_len, bad_char, other_file):
        f_tmp.write_text("x")
    dir_tmp.mkdir()
    for f_old in (stale_new, stale_leg, bad_len, bad_char, other_file, dir_tmp):
        os.utime(f_old, (old_t, old_t))
    os.utime(fresh_tmp, (now_t, now_t))

    update_session(s_path, lambda _v: None, wall_clock=lambda: now_t)
    assert not stale_new.exists() and not stale_leg.exists()
    assert fresh_tmp.exists() and bad_len.exists() and bad_char.exists() and other_file.exists() and dir_tmp.is_dir()


def test_cr6_locks_timeout_validation_and_reserved_admission_path_refusal(tmp_path):
    # 1. Timeout validation, reserved coordination path, linked admission lock refusal
    for bad_to in (float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError, match="timeout"):
            with session_lock(tmp_path / "a.json", timeout=bad_to):
                pass
        with pytest.raises(ValueError, match="timeout"):
            with c._session_file_lock(tmp_path / "a.json", timeout=bad_to):
                pass

    with pytest.raises(CredentialError, match="Reserved"):
        with session_lock(tmp_path / ".credential-admission", timeout=0):
            pass

    prot = tmp_path / "protected"
    prot.write_bytes(b"foreign")
    os.link(prot, tmp_path / ".credential-admission.lock")
    with pytest.raises(CredentialError):
        with session_lock(tmp_path / "new.json"):
            pass
    (tmp_path / ".credential-admission.lock").unlink()


def test_cr6_locks_clock_injected_lock_contention_timeout(tmp_path, monkeypatch):
    # 2. Clock-injected lock contention timeout (0ms real sleep!) & re-entrant read under held lock
    p_lock = tmp_path / "locked.json"
    update_session(p_lock, lambda _v: None, initial=new_session(_binding()))
    with session_lock(p_lock):
        assert load_session(p_lock)["principal"] == "operator"
        assert prune_session_lock(p_lock) is False

    # Simulate contended gate via virtual clock + sleep callback without spawning a child process!
    v_now = [0.0]
    v_sleeps: list[float] = []
    orig_sfl = c._session_file_lock

    @contextlib.contextmanager
    def busy_gate(target, timeout=5.0, **kw):
        if Path(target).name == ".credential-admission":
            raise SessionLockTimeout("busy")
        with orig_sfl(target, timeout, **kw) as fd:
            yield fd

    with monkeypatch.context() as mp:
        mp.setattr(c, "_session_file_lock", busy_gate)
        with pytest.raises(SessionLockTimeout):
            with session_lock(
                p_lock,
                timeout=0.12,
                clock=lambda: v_now[0],
                sleep=lambda dt: (v_sleeps.append(round(dt, 4)), v_now.__setitem__(0, v_now[0] + dt)),
            ):
                pass
    assert v_sleeps == [0.05, 0.05, 0.02]

    # Interrupted admission release cleans up already-entered session lease
    @contextlib.contextmanager
    def interrupt_on_gate_exit(target, *a, **kw):
        with orig_sfl(target, *a, **kw) as fd:
            yield fd
        if Path(target).name == ".credential-admission":
            raise KeyboardInterrupt("injected")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_session_file_lock", interrupt_on_gate_exit)
        with pytest.raises(KeyboardInterrupt):
            with session_lock(tmp_path / "intr.json"):
                pass
    with session_lock(tmp_path / "intr.json", timeout=0):
        pass

    # 3. prune_session_lock: idle absent retires; document / empty / foreign / directory / hardlink / replaced inode stay
    p_idle = tmp_path / "gone.json"
    with session_lock(p_idle):
        pass
    assert prune_session_lock(p_idle) is True and not Path(str(p_idle) + ".lock").exists()


def test_cr6_locks_path_session_lock_write(tmp_path):
    for kind in ("document", "empty", "foreign", "directory", "hardlink"):
        pk = tmp_path / f"keep_{kind}.json"
        with session_lock(pk):
            pass
        lk = Path(str(pk) + ".lock")
        if kind == "document":
            pk.write_text("{}")
        elif kind == "empty":
            lk.write_bytes(b"")
        elif kind == "foreign":
            lk.write_bytes(b"foreign")
        elif kind == "directory":
            lk.unlink()
            lk.mkdir()
        elif kind == "hardlink":
            os.link(lk, tmp_path / "hl_extra.lock")
        assert prune_session_lock(pk) is False and lk.exists()


def test_cr6_locks_session_lock_orig_sfl(tmp_path, monkeypatch):
    orig_sfl = c._session_file_lock
    p_rep = tmp_path / "rep_inode.json"
    with session_lock(p_rep):
        pass

    @contextlib.contextmanager
    def swap_on_close(target, *a, **kw):
        with orig_sfl(target, *a, **kw) as fd:
            yield fd
        if Path(target) == p_rep:
            r_tmp = tmp_path / "swap_new"
            r_tmp.write_bytes(b"0")
            os.replace(r_tmp, Path(str(p_rep) + ".lock"))

    with monkeypatch.context() as mp:
        mp.setattr(c, "_session_file_lock", swap_on_close)
        assert prune_session_lock(p_rep) is False

    # 4. _replace_private_file retry (2 failures succeed, 5 failures fail cleanly), directory sync non-retry, corrupt/binding/principal immutability
    p_mut = tmp_path / "mut.json"
    with pytest.raises(FileNotFoundError):
        load_session(p_mut)
    with pytest.raises(FileNotFoundError):
        update_session(p_mut, lambda _v: None)
    update_session(p_mut, lambda _v: None, initial=new_session(_binding()))

    for fail_n in (2, 5):
        real_rep = os.replace
        cnt = [0]
        r_sleeps: list[float] = []

        def flaky(s, t):
            cnt[0] += 1
            if cnt[0] <= fail_n:
                raise PermissionError("sharing")
            real_rep(s, t)

        before_b = p_mut.read_bytes()
        with monkeypatch.context() as mp:
            mp.setattr(c.os, "replace", flaky)
            if fail_n == 5:
                with pytest.raises(PermissionError):
                    update_session(p_mut, lambda v: v.update(launcher_token="x"), sleep=r_sleeps.append)
                assert p_mut.read_bytes() == before_b and len(r_sleeps) == 4
            else:
                update_session(p_mut, lambda v: v.update(launcher_token="recovered"), sleep=r_sleeps.append)
                assert load_session(p_mut)["launcher_token"] == "recovered" and r_sleeps == [0.05, 0.1]

    # Bridge & principal immutability (both via mutate and conflicting initial!)
    with pytest.raises(SessionFormatError, match="another bridge"):
        update_session(p_mut, lambda _v: None, initial=new_session(_binding("other-bridge")))
    with pytest.raises(SessionFormatError, match="another principal"):
        update_session(p_mut, lambda _v: None, initial=new_session(_binding(), Principal.AGENT))
    with pytest.raises(SessionFormatError, match="bridge binding"):
        update_session(p_mut, lambda v: v["bridge"].update(bridge_launch_id="other"))
    with pytest.raises(SessionFormatError, match="principal"):
        update_session(p_mut, lambda v: v.update(principal="agent"))

    # Corrupt file is never overwritten even when initial is supplied
    for raw_bad in (b"{", b"\xff", b'{"version":1,"version":2}', b'{"version":99}'):
        p_cor = tmp_path / "corrupt.json"
        p_cor.write_bytes(raw_bad)
        with pytest.raises(SessionFormatError):
            update_session(p_cor, lambda _v: None, initial=new_session(_binding()))
        assert p_cor.read_bytes() == raw_bad


def test_cr6_locks_open_session_agent_envelope_authority_absorbs(tmp_path, monkeypatch):
    # 5. open_session agent envelope authority (absorbs test_session_authority.py without HTTP or subprocesses!)
    ag_a = tmp_path / "agents" / "a.json"
    ag_b = tmp_path / "agents" / "b.json"
    op_p = tmp_path / "op" / "op.json"
    for p_ag, gid, sid in ((ag_a, "ga", 1), (ag_b, "gb", 2)):
        init_ag = new_session(_binding(), Principal.AGENT)
        init_ag["reservations"][gid] = {"game_id": gid, "slot_id": sid, "slot_token": f"tok-{gid}", "status": "claimed"}
        init_ag["active_reservation"] = gid
        update_session(p_ag, lambda _v: None, initial=init_ag)
    update_session(op_p, lambda _v: None, initial=new_session(_binding(), Principal.OPERATOR))

    env_a = {"VNFLIGHT_PRINCIPAL": "agent", "VNFLIGHT_DATA_DIR": str(tmp_path), "VNFLIGHT_SESSION_ENVELOPE": str(ag_a)}
    with pytest.raises(CredentialError, match="provisioned"):
        open_session(session_file=ag_b, environment=env_a)
    with pytest.raises(CredentialError, match="provision"):
        open_session(session_file=ag_a, environment={"VNFLIGHT_PRINCIPAL": "agent", "VNFLIGHT_DATA_DIR": str(tmp_path)})
    with pytest.raises(CredentialError, match="principal"):
        open_session(environment=dict(env_a, VNFLIGHT_SESSION_ENVELOPE=str(op_p)))

    import vnflight.session_runtime as sr_mod
    monkeypatch.setattr(sr_mod, "probe_bridge", lambda _url: {"bridge_launch_id": "bridge-a"})
    same_spelling = ag_a.parent / "." / ag_a.name
    rt_a = open_session(session_file=same_spelling, environment=env_a)
    assert rt_a.client().credential.binding.slot_id == 1

    #Tampering principal on disk after open_session is caught by runtime.client()
    tampered = json.loads(ag_a.read_text(encoding="utf-8"))
    tampered["principal"] = "operator"
    ag_a.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(CredentialError):
        rt_a.client()


# ---------------------------------------------------------------------------
# CR7: Hypothesis Stateful Verification — SessionStorageStateMachine
# ---------------------------------------------------------------------------


class SessionStorageStateMachine(RuleBasedStateMachine):
    """Stateful model exercising atomic session creation, reservation lifecycle
    mutations, active selection, credential projection, and lock pruning."""

    def __init__(self) -> None:
        super().__init__()
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "session.json"
        self.binding = CredentialBinding("http://127.0.0.1:8385", "bridge-sm")
        self.exists = False
        self.model: dict[str, Any] = new_session(self.binding, Principal.OPERATOR)

    def teardown(self) -> None:
        self._tmp.cleanup()

    @rule()
    def ensure_created(self) -> None:
        if not self.exists:
            update_session(self.path, lambda _v: None, initial=new_session(self.binding), sleep=lambda _s: None)
            self.exists = True

    @rule(idx=st.integers(min_value=1, max_value=5), claimed=st.booleans())
    def upsert_reservation(self, idx: int, claimed: bool) -> None:
        self.ensure_created()
        lid = f"launch-{idx}"
        row = {
            "game_id": f"game-{idx}",
            "slot_id": idx if claimed else None,
            "slot_token": f"secret-{idx}",
            "status": "claimed" if claimed else "pending",
        }
        update_session(
            self.path,
            lambda doc: (doc["reservations"].__setitem__(lid, dict(row)), doc.__setitem__("active_reservation", lid)),
            sleep=lambda _s: None,
        )
        self.model["reservations"][lid] = dict(row)
        self.model["active_reservation"] = lid

    @rule(idx=st.integers(min_value=1, max_value=5), cleanup_pending=st.booleans())
    def end_reservation(self, idx: int, cleanup_pending: bool) -> None:
        if not self.exists:
            return
        lid = f"launch-{idx}"
        if lid not in self.model["reservations"]:
            return
        update_session(
            self.path,
            lambda doc: doc["reservations"][lid].update(status="ended", cleanup_pending=cleanup_pending),
            sleep=lambda _s: None,
        )
        self.model["reservations"][lid].update(status="ended", cleanup_pending=cleanup_pending)

    @rule()
    def remove_and_prune_lock(self) -> None:
        if not self.exists:
            return
        self.path.unlink()
        self.exists = False
        self.model = new_session(self.binding, Principal.OPERATOR)
        assert prune_session_lock(self.path) is True
        assert not Path(str(self.path) + ".lock").exists()

    @invariant()
    def storage_matches_model(self) -> None:
        if not self.exists:
            assert not self.path.exists()
            return
        loaded = load_session(self.path)
        assert loaded == self.model
        creds = session_credentials(loaded)
        active = self.model["active_reservation"]
        if active and self.model["reservations"][active]["slot_id"] is not None:
            assert creds["slot"].binding.slot_id == self.model["reservations"][active]["slot_id"]
        else:
            assert "slot" not in creds
        for r in loaded["reservations"].values():
            expected_settled = r["status"] in ("ended", "cancelled", "expired") and not r.get("cleanup_pending")
            assert record_is_settled(r) is expected_settled


TestSessionStorageStateful = SessionStorageStateMachine.TestCase
TestSessionStorageStateful.settings = settings(max_examples=30, stateful_step_count=20, deadline=None)


def _assert_private_dacl(path: Path) -> None:
    import stat

    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    size = wintypes.DWORD()
    api.GetFileSecurityW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    api.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    assert api.GetFileSecurityW(str(path), 4, buffer, size, ctypes.byref(size))
    control, revision = wintypes.WORD(), wintypes.DWORD()
    assert api.GetSecurityDescriptorControl(buffer, ctypes.byref(control), ctypes.byref(revision))
    assert control.value & 0x1000  # SE_DACL_PROTECTED


def test_cs_credential_text_control_chars_and_bridge_url_port_bounds():
    # 1. _credential_text ord 32 (' ') vs ord 31, credential_bridge_url port=1 vs port=0, build_child_env ensure_ascii=True
    assert credential_bridge_url("http://127.0.0.1:1") == "http://127.0.0.1:1"
    with pytest.raises(CredentialError):
        credential_bridge_url("http://127.0.0.1:0")
    with pytest.raises(CredentialError):
        c._credential_text("bad\x1fchar", "field")
    assert c._credential_text("space allowed", "field") == "space allowed"

    g_env = build_child_env(
        {},
        kind="game",
        shim_token="shim-s",
        game_launch_id="gl-1",
        game_id="echoes é",
        bridge_url="http://127.0.0.1:8385",
    )
    assert g_env["VNFLIGHT_GAME_ID"] == '"echoes \\u00e9"'


def test_cs_resolve_credentials_rejects_mismatched_env_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import copy

    # 2. resolve_credentials: env credential bound to mismatched stored target rejected even when explicit overrides!
    b_target = _binding("b1", "g1", 1)
    b_other = CredentialBinding("http://127.0.0.1:8385", "other-bridge")
    with pytest.raises(CredentialError, match="does not match target"):
        resolve_credentials(
            Principal.OPERATOR,
            b_target,
            explicit={"launcher": Credential(CredentialRole.LAUNCHER, b_target.bridge_only(), "good-tok")},
            environment={"VNFLIGHT_LAUNCHER_TOKEN": "bad-tok"},
            stored={"launcher": Credential(CredentialRole.LAUNCHER, b_other, "bad-tok")},
        )

    # 3. validate_session: 32 vs 33 launched_children, persisted=True owned records, extra launch_resources key
    valid_child = {"pid": 100, "created_at": 1.5, "executable": str((tmp_path / "game.exe").resolve())}
    unpersisted_rec = {"pid": 100, "created_at": 1.5, "executable": "relative.exe"}

    s32 = new_session(b_target.bridge_only())
    s32["reservations"]["g1"] = {
        "game_id": "echoes",
        "slot_id": 1,
        "slot_token": "tok",
        "status": "claimed",
        "launched_children": [dict(valid_child, pid=100 + i) for i in range(32)],
    }
    assert len(validate_session(s32)["reservations"]["g1"]["launched_children"]) == 32
    s33 = copy.deepcopy(s32)
    s33["reservations"]["g1"]["launched_children"].append(dict(valid_child, pid=500))
    with pytest.raises(SessionFormatError):
        validate_session(s33)

    for bad_mut in (
        lambda r: r.update(launched_children=[unpersisted_rec]),
        lambda r: r.update(cleanup_abandoned={"at": 1.0, "last_observation": unpersisted_rec, "reason": "r"}),
        lambda r: r.update(exit_observation=unpersisted_rec),
        lambda r: r.update(process=unpersisted_rec),
        lambda r: r.update(launch_resources={"claim": None, "storage_roots": {}, "extra": str(tmp_path)}),
    ):
        s_bad = copy.deepcopy(s32)
        s_bad["reservations"]["g1"]["launched_children"] = []
        bad_mut(s_bad["reservations"]["g1"])
        with pytest.raises(SessionFormatError):
            validate_session(s_bad)

    # 4. Private DACL protection BEFORE writing content (both update_session and write_private_document)
    for kind in ("session", "doc"):
        p_priv = tmp_path / f"priv_{kind}.json"
        seen_empty: list[bool] = []
        orig_restrict = c.restrict_private_file

        def check_restrict(target_p: Any) -> None:
            tp = Path(target_p)
            assert tp.read_bytes() == b""
            orig_restrict(target_p)
            _assert_private_dacl(tp)
            seen_empty.append(True)

        with monkeypatch.context() as mp:
            mp.setattr(c, "restrict_private_file", check_restrict)
            if kind == "session":
                update_session(
                    p_priv,
                    lambda doc: doc["reservations"].update(
                        {"g1": {"game_id": "café-é", "slot_id": None, "slot_token": "t", "status": "pending"}}
                    ),
                    initial=new_session(b_target.bridge_only()),
                )
                assert "café-é" in p_priv.read_text(encoding="utf-8")  # ensure_ascii=False in update_session
            else:
                write_private_document(p_priv, {"label": "café-é"})
                assert "\\u00e9" in p_priv.read_text(encoding="utf-8")  # ensure_ascii=True in write_private_document
        assert seen_empty == [True]
        _assert_private_dacl(p_priv)


def test_session_update_waits_for_a_reader_before_replacing(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    update_session(path, lambda doc: None, initial=new_session(_binding()))
    delays = []
    with path.open("rb") as reader:
        def release_reader(seconds):
            delays.append(seconds)
            reader.close()

        # Exercise the default sleep binding without waiting on a wall clock.
        monkeypatch.setattr(c, "time", SimpleNamespace(**dict(vars(c.time), sleep=release_reader)))
        if os.name != "nt":
            # A native Windows reader blocks replacement. Emulate it on POSIX.
            def replace(source, target):
                if not reader.closed:
                    raise PermissionError("reader still open")
                os.replace(source, target)

            monkeypatch.setattr(c, "os", SimpleNamespace(**dict(vars(os), replace=replace)))
        update_session(path, lambda doc: doc.update(launcher_token="after-close"))
        assert delays == [0.05]
        assert load_session(path)["launcher_token"] == "after-close"



def test_cs_credentials_replace_private_file_retry_false_raises_permissi(tmp_path: Path):
    p_held = tmp_path / "held_doc.json"
    with session_lock(p_held, timeout=0.1):
        write_private_document(p_held, {"ok": 1})
    assert json.loads(p_held.read_text(encoding="utf-8")) == {"ok": 1}

    # _replace_private_file retry=False raises PermissionError on attempt 1 without sleeping
    with pytest.raises(PermissionError):
        c._replace_private_file(
            tmp_path / "src_no_retry",
            tmp_path / "dst_no_retry",
            retry=False,
            sleep=lambda _dt: pytest.fail("must not sleep when retry=False"),
            replace_fn=lambda _s, _d: (_ for _ in ()).throw(PermissionError("posix deny")),
        )


def test_cs_credentials_read_private_json_uses_session_lock_create_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import errno
    import threading

    # _read_private_json uses session_lock(..., create=False) on Windows when .lock exists and lock is not held
    lock_calls: list[bool] = []
    orig_sl = c.session_lock

    @contextlib.contextmanager
    def spy_sl(target: Any, *a: Any, **kw: Any) -> Any:
        lock_calls.append(kw.get("create", True))
        with orig_sl(target, *a, **kw):
            yield

    p_read = tmp_path / "priv_session.json"
    update_session(
        p_read,
        lambda doc: doc["reservations"].update({"g1": {"game_id": "café-é", "slot_id": None, "slot_token": "t", "status": "pending"}}),
        initial=new_session(_binding()),
    )
    assert Path(str(p_read) + ".lock").exists()
    with monkeypatch.context() as mp:
        mp.setattr(c, "session_lock", spy_sl)
        assert load_session(p_read)["reservations"]["g1"]["game_id"] == "café-é"
    if os.name == "nt":
        assert lock_calls == [False]

    # session_lock(..., create=False) on missing lock raises FileNotFoundError without creating .lock
    p_missing_lk = tmp_path / "no_such_lock.json"
    with pytest.raises(FileNotFoundError):
        with session_lock(p_missing_lk, create=False):
            pass
    assert not Path(str(p_missing_lk) + ".lock").exists()

    # 5. _session_file_lock contended retry, exact deadline=0 timeout, non-lock errno, fresh-thread TLS init
    if os.name == "nt":
        import msvcrt

        p_fl = tmp_path / "fl_test.json"
        fl_now = [100.0]
        fl_sleeps: list[float] = []
        lk_events: list[int] = []
        real_locking = msvcrt.locking

        def contended_once(fd: int, mode: int, nbytes: int) -> None:
            lk_events.append(mode)
            if mode == msvcrt.LK_NBLCK and lk_events.count(msvcrt.LK_NBLCK) == 1:
                raise OSError(errno.EACCES, "locked")
            real_locking(fd, mode, nbytes)

        with monkeypatch.context() as mp:
            mp.setattr(msvcrt, "locking", contended_once)
            with c._session_file_lock(
                p_fl,
                timeout=0.2,
                clock=lambda: fl_now[0],
                sleep=lambda dt: (fl_sleeps.append(round(dt, 4)), fl_now.__setitem__(0, fl_now[0] + dt)),
            ):
                pass
        assert fl_sleeps == [0.05] and msvcrt.LK_UNLCK in lk_events

        # Exact remaining == 0 timeout without calling sleep(0)
        fl_now2 = [50.0]
        with monkeypatch.context() as mp:
            mp.setattr(msvcrt, "locking", lambda _fd, _m, _n: (_ for _ in ()).throw(OSError(errno.EACCES, "busy")))
            with pytest.raises(SessionLockTimeout):
                with c._session_file_lock(
                    p_fl,
                    timeout=0.0,
                    clock=lambda: fl_now2[0],
                    sleep=lambda _dt: pytest.fail("must not sleep when remaining == 0"),
                ):
                    pass

        # Non-retryable errno raises OSError immediately without sleeping
        with monkeypatch.context() as mp:
            mp.setattr(msvcrt, "locking", lambda _fd, _m, _n: (_ for _ in ()).throw(OSError(errno.EBADF, "bad fd")))
            with pytest.raises(OSError):
                with c._session_file_lock(
                    p_fl,
                    timeout=1.0,
                    clock=lambda: 10.0,
                    sleep=lambda _dt: pytest.fail("must not sleep on EBADF"),
                ):
                    pass

    # Fresh thread initializes _session_held_locks.paths cleanly
    th_ok: list[bool] = []

    def run_in_fresh_thread() -> None:
        with session_lock(tmp_path / "th_fresh.json"):
            th_ok.append(True)

    t_fresh = threading.Thread(target=run_in_fresh_thread)
    t_fresh.start()
    t_fresh.join(timeout=5.0)
    assert th_ok == [True]


def test_cs_session_lock_admission_gate_deadline_and_lease_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # session_lock: gate receives max(0, deadline - now_fn()), and entered lease is released on post-enter timeout/error
    gate_timeouts: list[float] = []
    orig_sfl = c._session_file_lock

    @contextlib.contextmanager
    def spy_gate_and_fail_once(target: Any, timeout: float = 5.0, **kw: Any) -> Any:
        if Path(target).name == ".credential-admission":
            gate_timeouts.append(round(timeout, 4))
            with orig_sfl(target, timeout, **kw) as fd:
                yield fd
            if len(gate_timeouts) == 1:
                raise SessionLockTimeout("simulated post-enter gate timeout")
            return
        with orig_sfl(target, timeout, **kw) as fd:
            yield fd

    sl_now = [20.0]
    sl_sleeps: list[float] = []
    with monkeypatch.context() as mp:
        mp.setattr(c, "_session_file_lock", spy_gate_and_fail_once)
        with session_lock(
            tmp_path / "sl_retry.json",
            timeout=0.2,
            clock=lambda: sl_now[0],
            sleep=lambda dt: (sl_sleeps.append(round(dt, 4)), sl_now.__setitem__(0, sl_now[0] + dt)),
        ):
            pass
    assert gate_timeouts == [0.2, 0.15] and sl_sleeps == [0.05]

    # 6. _session_private_directory exist_ok, prune_session_lock missing parent & 1-byte non-'0', _session_cleanup_temporaries exact cutoff & symlink
    race_dir = tmp_path / "race_priv_dir"
    race_dir.mkdir(mode=0o700)
    seen_ex = [0]
    orig_exists = Path.exists

    def fake_exists(self: Path) -> bool:
        if self == race_dir and seen_ex[0] == 0:
            seen_ex[0] += 1
            return False
        return orig_exists(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", fake_exists)
        c._session_private_directory(race_dir)

    missing_parent = tmp_path / "absent_parent_dir" / "s.json"
    assert prune_session_lock(missing_parent) is False
    assert not missing_parent.parent.exists()

    p_one_byte = tmp_path / "one_byte.json"
    with session_lock(p_one_byte):
        pass
    Path(str(p_one_byte) + ".lock").write_bytes(b"1")  # st_size == 1, content != b'0'
    assert prune_session_lock(p_one_byte) is False and Path(str(p_one_byte) + ".lock").exists()


def test_cs_credentials_write_text_utime_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    p_tmp_target = tmp_path / "cut.json"
    t_exact = tmp_path / "cut.json.abcdefgh.tmp"
    t_old = tmp_path / "cut.json.12345678.tmp"
    t_exact.write_text("keep")
    t_old.write_text("drop")
    os.utime(t_exact, (700.0, 700.0))  # cutoff = 1000.0 - 300 = 700.0 -> mtime == cutoff stays!
    os.utime(t_old, (699.0, 699.0))    # mtime < cutoff unlinked!
    c._session_cleanup_temporaries(p_tmp_target, now_wall=1000.0)
    assert t_exact.exists() and not t_old.exists()

    class FakeTmpSym:
        name = "cut.json.sym12345.tmp"
        path = str(t_exact)

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            mode = stat.S_IFREG if follow_symlinks else stat.S_IFLNK
            return type("St", (), {"st_mode": mode, "st_mtime": 100.0})()

    class FakeScandirCtx:
        def __enter__(self) -> list[Any]:
            return [FakeTmpSym()]

        def __exit__(self, *exc: Any) -> None:
            pass

    with monkeypatch.context() as mp:
        mp.setattr(c.os, "scandir", lambda _p: FakeScandirCtx())
        c._session_cleanup_temporaries(p_tmp_target, now_wall=1000.0)
    assert t_exact.exists()


def test_cs_launch_executable_resolution_windows_junction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import subprocess
    import sys
    from types import SimpleNamespace as NS
    from vnflight import cli, handlers, launch_isolation, lib, mcp, process_ownership, session_runtime as sr

    # 1. Launch executable resolution (Windows junction relative to cwd, PATH preservation, protocol URL env stripping, POSIX spelling).
    if os.name == "nt":
        from host_spec_helpers import junction
        cfg_root = tmp_path / "configured root"
        cfg_root.mkdir()
        shell_dir = tmp_path / "shell" / "nested"
        shell_dir.mkdir(parents=True)
        marker = cfg_root / "child.txt"
        base_exe = Path(getattr(sys, "_base_executable", sys.executable))
        eng = cfg_root / "engine"
        junction(eng, base_exe.parent)
        rel_cmd = [os.path.join("engine", base_exe.name), "-c", 'from pathlib import Path; Path("child.txt").write_text("started")']
        orig_cmd = list(rel_cmd)
        kids: list[subprocess.Popen[Any]] = []
        real_popen = subprocess.Popen
        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", lambda *a, **kw: (kids.append(real_popen(*a, **kw)), kids[-1])[1])
            mp.chdir(shell_dir)
            try:
                l_pid, l_err = lib._launch_subprocess(rel_cmd, cwd=str(cfg_root))
                assert l_pid is not None, l_err
                assert kids[0].wait(timeout=15) == 0
                assert marker.read_text() == "started" and rel_cmd == orig_cmd
            finally:
                for ch in kids:
                    if ch.poll() is None:
                        ch.kill()
                    ch.wait(timeout=10)
                os.rmdir(eng)

    cap_popen: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", lambda cmd, **kw: (cap_popen.append((cmd, kw)), NS(pid=123))[1])
        assert lib._launch_subprocess(["on-path-command", "game"], cwd=str(tmp_path)) == (123, "")
        assert cap_popen[-1][0] == ["on-path-command", "game"]

    for proto_url in ("steam://run/123?a=1&b=2", "goggalaxy://launchGame/123?x=%PATH%&y=^x|y"):
        launched_runs: list[Any] = []
        from vnflight import game_discovery
        with monkeypatch.context() as mp:
            mp.setattr(game_discovery, "IS_WINDOWS", True)
            for k_env in ("VNFLIGHT_ADMIN_TOKEN", "VNFLIGHT_SESSION_ENVELOPE", "VNFLIGHT_SLOT_TOKEN", "VNFLIGHT_DEBUG_LOGS"):
                mp.setenv(k_env, "secret-value")
            mp.setattr(os, "startfile", lambda *_a: pytest.fail("parent environment used"), raising=False)
            mp.setattr(subprocess, "run", lambda cmd, **kw: (launched_runs.append((cmd, kw)), NS(returncode=0))[1])
            assert lib._parse_launch_cmd(proto_url) == [proto_url]
            assert lib._open_windows_protocol_url('"' + proto_url + '"') is None
            r_cmd, r_opts = launched_runs[0]
            assert r_cmd == [sys.executable, "-I", "-c", "import os,sys; os.startfile(sys.argv[1])", proto_url]
            assert not any(k.upper().startswith("VNFLIGHT_") for k in r_opts["env"]) and not r_opts.get("shell")

    for posix_cmd in ("python", "venv/bin/python"):
        loc = tmp_path / "posix_root" / posix_cmd
        loc.parent.mkdir(parents=True, exist_ok=True)
        loc.write_text("not an executable")
        p_cap: list[Any] = []
        with monkeypatch.context() as mp:
            mp.setattr(lib, "IS_WINDOWS", False)
            mp.setattr(subprocess, "Popen", lambda cmd, **kw: (p_cap.append((cmd, kw)), NS(pid=123))[1])
            assert lib._launch_subprocess([posix_cmd, "game"], cwd=str(tmp_path / "posix_root")) == (123, "")
            assert p_cap[0][0] == [posix_cmd, "game"] and p_cap[0][1]["cwd"] == str(tmp_path / "posix_root")


def test_cs_write_text_materialize_plan(tmp_path: Path):
    from unittest.mock import patch
    from vnflight import cli, handlers, launch_isolation, lib, mcp, process_ownership, session_runtime as sr
    from vnflight.launch_isolation import materialize_plan
    iso_src = tmp_path / "iso_src"
    iso_chap = iso_src / "game" / "chapters"
    iso_chap.mkdir(parents=True)
    (iso_chap / "story.rpy").write_text("label owned_example:\n    return\n", encoding="utf-8")
    iso_proj = tmp_path / "iso_priv"
    iso_plan: dict[str, Any] = {"copy_source": str(iso_src), "copy_project": str(iso_proj)}
    materialize_plan(iso_plan)
    iso_rpyc = iso_proj / "game" / "chapters" / "story.rpyc"
    iso_rpyc.write_bytes(b"private statement names")
    iso_saves = iso_proj / "game" / "saves"
    iso_saves.mkdir()
    (iso_saves / "checkpoint.save").write_bytes(b"checkpoint")
    iso_marker = iso_proj / ".vnflight-private-project.json"
    marker_before = iso_marker.read_bytes()
    orig_scandir = os.scandir

    def _deny_scandir(blocked: Path, log_hits: list[str]):
        def _fn(p: Any):
            if isinstance(p, int):
                return orig_scandir(p)
            if os.path.normcase(os.path.abspath(p)) == os.path.normcase(str(blocked)):
                log_hits.append(str(p))
                raise PermissionError(13, "Access is denied", str(p))
            return orig_scandir(p)
        return _fn

    hits: list[str] = []
    with patch("os.scandir", _deny_scandir(iso_chap, hits)):
        with pytest.raises(CredentialError, match="private inputs were retained") as exc_iso:
            materialize_plan(iso_plan)
        assert str(iso_chap) in str(exc_iso.value)
        with pytest.raises(CredentialError, match="Cannot read directory"):
            launch_isolation._source_manifest(iso_src, iso_proj)
    assert hits and (iso_proj / "game" / "chapters" / "story.rpy").is_file()
    assert iso_rpyc.read_bytes() == b"private statement names" and (iso_saves / "checkpoint.save").is_file()
    assert iso_marker.read_bytes() == marker_before
    materialize_plan(iso_plan)
    assert iso_plan["materialization"]["refreshed_files"] == 0

    sweep_src = tmp_path / "sw_src"
    (sweep_src / "game").mkdir(parents=True)
    (sweep_src / "game" / "script.rpy").write_text("label start:\n    return\n", encoding="utf-8")
    sweep_priv = tmp_path / "sw_priv"
    sweep_old = sweep_priv / "game" / "old"
    sweep_priv.mkdir(mode=0o700)
    sweep_old.mkdir(parents=True)
    (sweep_old / "removed.rpyc").write_bytes(b"orphan")
    sw_plan: dict[str, Any] = {"copy_source": str(sweep_src), "copy_project": str(sweep_priv)}
    with patch("os.scandir", _deny_scandir(sweep_old, [])):
        with pytest.raises(CredentialError, match="Cannot read directory"):
            materialize_plan(sw_plan)
    assert json.loads((sweep_priv / ".vnflight-private-project.json").read_text())["state"] != "complete"
    assert "materialization" not in sw_plan


def test_cs_owned_process_fail_touch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    from vnflight import cli, handlers, launch_isolation, lib, mcp, process_ownership, session_runtime as sr
    from vnflight.session_runtime import StopIncomplete
    class FakeProcPath:
        def __init__(self, p: str): self.path = p
        def is_dir(self) -> bool: return True
        def read_text(self, **_kw: Any) -> str:
            return "boot" if self.path.endswith("boot_id") else ("123 (foreign) " + " ".join(["S"] + ["0"] * 18 + ["200"]))

    with monkeypatch.context() as mp:
        mp.setattr(process_ownership, "Path", FakeProcPath)
        mp.setattr(process_ownership, "os", NS(name="posix"))
        mp.setattr(process_ownership, "read_owned_process", lambda _: pytest.fail("foreign exe must not be read"))
        assert process_ownership.owned_process_state({
            "pid": 123, "created_at": 1, "executable": "/old", "linux_start_ticks": 100, "linux_boot_id": "boot",
        }) == "dead"

    # 4. Launch replacement stop (StopIncomplete + alias same-install stop), move_host_pointer, default profile --auto, game_dir, timeout, CLI attach & malformed URL.
    seen_ret: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(sr, "stop_reservation", lambda _rt, _id, **kw: (seen_ret.append(kw.get("retained_raises")), (_ for _ in ()).throw(StopIncomplete("retained", signalled=True))))
        mp.setattr(sr, "prepare_launch_options", lambda *_a, **_kw: ({}, [], False))
        mp.setattr(sr, "check_install_handoff", lambda *_a: None)
        mp.setattr(sr, "probe_bridge", lambda *_a: {"bridge_launch_id": "bridge", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION})
        mp.setattr(sr, "owned_process_state", lambda *_a: "alive")
        (tmp_path / "owned.exe").touch()
        rt_rep = NS(
            binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge"),
            data_dir=tmp_path,
            refresh=lambda: {"reservations": {"old": {"game_id": "fixture-game", "status": "claimed", "slot_id": 1, "process": {"pid": 1}}}, "active_reservation": "old"},
            reserve_game=lambda *_a: pytest.fail("must not reserve after retained stop"),
        )
        prep = {"game": {}, "command": "owned.exe", "timeout": 1, "root": tmp_path, "install_root": tmp_path, "canonical": "fixture-game", "store_launch": False, "shim_note": None, "launch_plan": {"installation": str(tmp_path)}}
        with pytest.raises(StopIncomplete):
            sr.launch_in_session(rt_rep, "fixture-game", str(tmp_path), None, prepared=prep)
        assert seen_ret == [True]


def test_cs_launch_session_throw_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    from argparse import Namespace
    from types import SimpleNamespace as NS
    from credential_helpers import scripted_credential
    from vnflight import cli, handlers, launch_isolation, lib, mcp, process_ownership, session_runtime as sr
    from vnflight.client import BridgeClient
    from vnflight.lib import ClientState

    stopped_alias: list[str] = []
    class _ReservedDone(Exception):
        pass

    with monkeypatch.context() as mp:
        mp.setattr(sr, "prepare_launch_options", lambda *_a, **_kw: ({}, [], False))
        mp.setattr(sr, "check_install_handoff", lambda *_a: None)
        mp.setattr(sr, "probe_bridge", lambda *_a: {"bridge_launch_id": "bridge", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION})
        mp.setattr(sr, "owned_process_state", lambda *_a: "dead")
        mp.setattr(sr, "stop_reservation", lambda _rt, ident, **_kw: stopped_alias.append(ident))
        rt_alias = NS(
            binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge"),
            data_dir=tmp_path,
            refresh=lambda: {"reservations": {"old-launch": {"game_id": "alias-one", "status": "claimed", "process": {"pid": 123}, "installation": str(tmp_path)}}, "active_reservation": "old-launch"},
            reserve_game=lambda *_a: (_ for _ in ()).throw(_ReservedDone()) if stopped_alias == ["old-launch"] else pytest.fail("old alias not stopped"),
        )
        prep_a = {"game": {}, "command": "owned.exe", "timeout": 1, "root": tmp_path, "install_root": tmp_path, "canonical": "alias-two", "store_launch": False, "shim_note": None, "launch_plan": {"installation": str(tmp_path)}}
        with pytest.raises(_ReservedDone):
            sr.launch_in_session(rt_alias, "alias-two", str(tmp_path), None, prepared=prep_a)

    # move_host_pointer config vs environment inheritance
    mhp_dir = tmp_path / "mhp_cfg"
    mhp_dir.mkdir()
    (mhp_dir / "vnflight.json").write_text(json.dumps({"games": {"FixtureGame": {"launch": "fixture/run.exe", "move_host_pointer": False}}}), encoding="utf-8")
    class _Planned(Exception):
        pass
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_MOVE_HOST_POINTER", "1")
        mp.setattr(sr, "plan_launch", lambda *_a, **kw: (_ for _ in ()).throw(_Planned(kw["environment"].get("VNFLIGHT_MOVE_HOST_POINTER"))))
        row_f = next(g for g in lib.discover_games(str(mhp_dir)) if g["id"] == "FixtureGame")
        assert row_f["move_host_pointer"] is False
        prep_f = {"game": row_f, "canonical": "fixturegame", "root": mhp_dir, "command": "fixture/run.exe"}
        with pytest.raises(_Planned) as pl_f:
            sr.prepare_launch_options(prep_f, "http://127.0.0.1:1")
        assert prep_f["move_host_pointer"] is False and pl_f.value.args == ("0",)
        (mhp_dir / "vnflight.json").write_text(json.dumps({"games": {"FixtureGame": {"launch": "fixture/run.exe"}}}), encoding="utf-8")
        row_t = next(g for g in lib.discover_games(str(mhp_dir)) if g["id"] == "FixtureGame")
        prep_t = {"game": row_t, "canonical": "fixturegame", "root": mhp_dir, "command": "fixture/run.exe"}
        with pytest.raises(_Planned):
            sr.prepare_launch_options(prep_t, "http://127.0.0.1:1")
        assert prep_t["move_host_pointer"] is True

    # MCP launch default_profile preserves --auto (omits auto_advance & auto_advance_on_start)
    from handler_fakes import FakeClient
    fc_l = FakeClient(command_result=lambda _n, kw: {"type": "command_result", "success": True, "ok": True, "applied": [{"key": k, "value": v, "old_value": None} for k, v in kw.get("changes", {}).items()]})
    fc_l.slot_prefix = ""
    fc_l.session_runtime = NS(refresh=lambda: {}, client=lambda selector=None: NS(credential=object()))
    fc_l.bind_credential = lambda _c: None
    ctx_l = handlers.HandlerContext(fc_l)
    ctx_l.config = {"profiles": {"calm": {"auto_advance": False, "auto_advance_on_start": False, "text_cps": 30}}, "games": {"g1": {"default_profile": "calm"}}}
    ctx_l.hooks.run_cli = lambda *_a, timeout=0: {"ok": True, "output": json.dumps({"success": True, "slot_id": 3, "message": "launched"})}
    with monkeypatch.context() as mp:
        mp.setattr(lifecycle_handlers, "_launch_startup_reserve", lambda _c: 15.0)
        mp.setattr(lifecycle_handlers, "_validated_setting_application_receipt", lambda app, _ch: (app, None))
        res_l = handlers.handle_tool(ctx_l, "launch", {"game_id": "g1"})
    assert res_l.get("profile") == "calm" and [kw.get("changes") for _n, kw in fc_l.commands] == [{"text_cps": 30}]

    # Explicit game_dir wins over store URL; non-finite/non-positive connect_timeout refused
    (tmp_path / "mygame" / "game").mkdir(parents=True)
    from vnflight import game_discovery
    with monkeypatch.context() as mp:
        mp.setattr(game_discovery, "discover_games", lambda _d: [{"id": "steamy", "launch_cmd": "steam://rungameid/123", "game_dir": "mygame"}])
        mp.setattr(game_discovery, "_find_steam_game_path", lambda _app: None)
        assert lib._find_game_install_path("steamy", str(tmp_path)) == tmp_path / "mygame"
        mp.setattr(lib, "discover_games", lambda _d: [{"id": "g", "launch_cmd": "game.exe", "game_dir": "."}])
        for bad_to in (float("nan"), float("inf"), 0, -1):
            ok_to, msg_to, _ = lib.launch_game("g", "http://127.0.0.1:1", None, False, False, NS(), connect_timeout=bad_to)
            assert ok_to is False and "greater than zero" in msg_to

    # First explicit CLI attach marks current history seen; malformed --bridge URL exits with code 2
    st_att = {
        "instance_id": "inst-A", "reset_generation": 3, "event_counter": 50, "transcript_floor": 1, "status": "running",
        "transcript": [{"type": "narration", "text": f"old {i}", "_seq": i} for i in range(1, 50)] + [{"type": "choice_request", "id": "r9", "choices": ["x"], "_seq": 50}],
        "pending_request": {"type": "choice_request", "id": "r9", "choices": ["x"], "_seq": 50},
    }
    with monkeypatch.context() as mp:
        mp.setattr(BridgeClient, "_get", lambda _s, path, params=None, timeout=5.0: (200, {"slots": [{"slot_id": 1, "game_id": "g"}]} if path == "/slots" else dict(st_att, transcript=[e for e in st_att["transcript"] if e["_seq"] > int((params or {}).get("since", 0))])))
        mp.setattr(BridgeClient, "list_slots", lambda _s, timeout=3.0: [{"slot_id": 1, "game_id": "g"}])
        att_args = Namespace(bridge="http://127.0.0.1:1", target_slot="1", token=None, json=False)
        mp.setattr(cli, "_select_cli_session", lambda a, _st: BridgeClient(a.bridge, credential=scripted_credential(a.bridge)))
        att_sess = cli._make_session(att_args, ClientState(str(tmp_path / "att_cs")))
        assert not att_sess._cli_has_saved_cursor
        cli._mark_current_events_seen_for_explicit_wait(att_sess, att_args)
        assert not [e for e in att_sess.poll(one_shot=True) if str(e.get("text", "")).startswith("old")]

    capsys.readouterr()


def test_cs_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    from vnflight import cli, handlers, launch_isolation, lib, mcp, process_ownership, session_runtime as sr
    with monkeypatch.context() as mp:
        mp.setattr("sys.argv", ["vnflight", "--bridge", "http://127.0.0.1:99999", "state"])
        with pytest.raises(SystemExit) as ex_url:
            cli.main()
        assert ex_url.value.code == 2 and "--bridge: Port out of range" in capsys.readouterr().err


def _make_inmem_session_request(auth: Any, br_url: str, retained_cleanups: set[str]):
    from vnflight import session_runtime as sr
    from vnflight.client import BridgeClient
    from vnflight.reservations import ReservationError

    def _mem_request(self_c: BridgeClient, method: str, url: str, body: Any = None, *_a: Any, **_kw: Any) -> tuple[int, Any]:
        hdrs: list[tuple[str, str]] = []
        if self_c.credential is not None:
            role_hdr = {"admin": "X-VNFlight-Admin-Token", "launcher": "X-VNFlight-Launcher-Token", "slot": "X-Slot-Token"}[self_c.credential.role.value]
            hdrs = [(role_hdr, self_c.credential.token)]
        path = url[len(br_url):] if url.startswith(br_url) else url
        try:
            if path in ("/health", "/status"):
                self_c.last_http_status = 200
                return 200, {"bridge_launch_id": "br-mem", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION}
            if path == "/admission" and method == "POST":
                auth.authorize("POST", "/admission", hdrs)
                op = (body or {}).get("operation")
                if op == "close":
                    self_c.last_http_status = 200
                    return 200, {"closed": auth.close_if_empty()}
                if op == "reopen":
                    auth.reopen()
                    self_c.last_http_status = 200
                    return 200, {"closed": False}
            if path == "/launchers" and method == "POST":
                return 201, auth.mint_launcher(hdrs)
            if path == "/reservations" and method == "POST":
                b = body or {}
                return auth.create(hdrs, game_id=b["game_id"], game_launch_id=b["game_launch_id"], slot_token=b["slot_token"], shim_token_hash=b["shim_token_hash"])
            if path.startswith("/reservations/") and path.endswith("/cancel") and method == "POST":
                return 200, auth.cancel(hdrs, path[len("/reservations/"):-len("/cancel")])
            if path.startswith("/reservations/") and path.endswith("/cleanup") and method == "POST":
                retained_cleanups.add(path[len("/reservations/"):-len("/cleanup")])
                self_c.last_http_status = 200
                return 200, {"cleanup": {"pending": True}}
            if path.startswith("/reservations/") and method == "GET":
                gid = path[len("/reservations/"):]
                st_v = dict(auth.status(hdrs, gid))
                rec_obj = auth._records.get(gid)
                if rec_obj is not None and rec_obj.game_pid:
                    st_v["game_pid"] = rec_obj.game_pid
                if gid in retained_cleanups:
                    st_v["cleanup"] = {"pending": True}
                return 200, st_v
            if path == "/slots":
                auth.authorize("GET", "/slots", hdrs)
                self_c.last_http_status = 200
                return 200, {"slots": []}
            if path.startswith("/slots/free") and method == "POST":
                self_c.last_http_status = 200
                return 200, {"status": "freed", "freed": True, "cleanup": {"pending": True}}
            if path.endswith("/command") and method == "POST":
                self_c.last_http_status = 200
                return 200, {"ok": True}
            if path.endswith("/state") and method == "GET":
                self_c.last_http_status = 200
                return 200, {"status": "running", "instance_id": "i1", "reset_generation": 0, "event_counter": 1, "transcript": []}
        except ReservationError as r_err:
            self_c.last_http_status = r_err.status
            return r_err.status, {"error": r_err.code, "error_reason": r_err.code}
        self_c.last_http_status = 404
        return 404, {"error": "not_found"}

    return _mem_request


def test_cs_closing_bridge_refusal_and_bridge_stop_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
):
    import itertools
    from vnflight import session_runtime as sr
    from vnflight.client import BridgeClient
    from vnflight.process_ownership import SIGNALLED_EXIT_UNCONFIRMED
    from vnflight.reservations import ReservationAuthority

    auth = ReservationAuthority("br-mem", "fixture-admin")
    br_url = "http://127.0.0.1:9677"
    _mem_request = _make_inmem_session_request(auth, br_url, set())
    data_mem = tmp_path / "mem_sr_data"
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_DATA_DIR", str(data_mem))
        mp.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
        mp.delenv("VNFLIGHT_PRINCIPAL", raising=False)
        mp.setattr(BridgeClient, "_request", _mem_request)
        mp.setattr(sr, "probe_bridge", lambda _u: {"bridge_launch_id": "br-mem", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION})

        sr.persist_operator_bridge(str(data_mem), CredentialBinding(br_url, "br-mem"), "fixture-admin")
        rt = sr.open_session(bridge_url=br_url)
        rt.ensure_launcher()

        prev_sel = rt.refresh()["active_reservation"]
        assert rt.client("admin")._request("POST", br_url + "/admission", {"operation": "close"})[1]["closed"] is True
        with pytest.raises(CredentialError, match="refused: bridge_closing"):
            rt.reserve_game("fixture-game")
        doc_after = rt.refresh()
        assert [r["status"] for r in doc_after["reservations"].values()] == ["cancelled"] and doc_after["active_reservation"] == prev_sel
        rt.client("admin")._request("POST", br_url + "/admission", {"operation": "reopen"})
        fin_id, _, fin_client = rt.reserve_game("fixture-game")
        assert rt.refresh()["active_reservation"] == fin_id and fin_client.credential is not None

        assert rt.client("launcher")._request("POST", f"{br_url}/reservations/{fin_id}/cancel", {})[0] == 200
        rt.reconcile_reservations()
        assert rt.client("admin")._request("POST", br_url + "/admission", {"operation": "close"})[1]["closed"] is True
        with pytest.raises(CredentialError, match="refused"):
            rt.reserve_game("fixture-game")
        assert rt.selected()[0] == fin_id and rt.client().credential is not None

        rt.mutate(lambda doc: doc["reservations"].update(intent={"game_id": "fixture-game", "slot_id": None, "slot_token": "fixture-slot-token-0001", "shim_token_hash": "0" * 64, "status": "pending"}))
        sr.stop_reservation(rt, "intent", retained_raises=True)
        assert rt.refresh()["reservations"]["intent"]["status"] in ("ended", "cancelled")
        rt.client("admin")._request("POST", br_url + "/admission", {"operation": "reopen"})

        rt.mutate(lambda doc: (doc["reservations"].clear(), doc.update(active_reservation=None)))
        owner_proc = {"pid": 99991, "created_at": 12.0, "executable": str((tmp_path / "owned.exe").resolve())}
        write_private_document(sr._bridge_owner_path(rt.path), {"version": 1, "bridge_url": rt.binding.bridge_url, "bridge_launch_id": rt.binding.bridge_launch_id, "process": owner_proc})

        def _run_bridge_stop(terminated: Any, states_iter: Any, reopen_ok: bool = False, recheck_s: float = 0.0):
            sent_l, chk_l, cln_l = [], [], []
            with monkeypatch.context() as mp_s:
                mp_s.setattr(sr, "time", simulated_host_time)
                mp_s.setattr(sr, "_BRIDGE_EXIT_RECHECK_S", recheck_s)
                mp_s.setattr(sr, "terminate_owned_process", lambda p: (sent_l.append(p), terminated)[1])
                mp_s.setattr(sr, "owned_process_state", lambda p: "alive" if not sent_l else (chk_l.append(p), next(states_iter))[1])
                mp_s.setattr(sr, "prune_operator_sessions", lambda *a: cln_l.append(a))
                mp_s.setattr(BridgeClient, "_request", lambda self_c, m, u, b=None, *a, **k: ((200, {"closed": False}) if reopen_ok else (0, {"error": "connection_failed"})) if b == {"operation": "reopen"} else _mem_request(self_c, m, u, b, *a, **k))
                sr.stop_session_bridge(rt)
            return sent_l, chk_l, cln_l

        s_ok, c_ok, cln_ok = _run_bridge_stop(False, itertools.chain(["alive", "alive", "alive"], itertools.repeat("dead")), recheck_s=0.5)
        assert s_ok == [owner_proc] and len(c_ok) == 4 and cln_ok == [(rt.data_dir, rt.binding)]

        for st_bad in ("unknown", "mismatch", "alive"):
            rt.client("admin")._request("POST", br_url + "/admission", {"operation": "reopen"})
            with pytest.raises(CredentialError, match="nothing stopped. Reopening its admission failed"):
                _run_bridge_stop(False, itertools.repeat(st_bad), reopen_ok=False, recheck_s=0.05)

        for ro_ok in (True, False):
            rt.client("admin")._request("POST", br_url + "/admission", {"operation": "reopen"})
            with pytest.raises(CredentialError) as sig_exc:
                _run_bridge_stop(SIGNALLED_EXIT_UNCONFIRMED, itertools.repeat("alive"), reopen_ok=ro_ok, recheck_s=0.0)
            msg_sig = str(sig_exc.value)
            assert msg_sig.startswith("Bridge was told to stop and may still be exiting") and "nothing stopped" not in msg_sig
            assert ("Reopening its admission failed" in msg_sig) is (not ro_ok)


def test_cs_delegated_agent_credential_switch_and_unconfirmed_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
):
    import io as _io
    import types
    from argparse import Namespace
    from credential_helpers import agent_environment
    from vnflight import cli, mcp, process_ownership, session_runtime as sr
    from vnflight.action_outcome import action_verdict
    from vnflight.client import BridgeClient
    from vnflight.lib import ClientState
    from vnflight.reservations import ReservationAuthority

    auth = ReservationAuthority("br-mem", "fixture-admin")
    br_url = "http://127.0.0.1:9677"
    _mem_request = _make_inmem_session_request(auth, br_url, set())
    data_mem = tmp_path / "mem_ag_data"
    with monkeypatch.context() as mp:
        mp.setenv("VNFLIGHT_DATA_DIR", str(data_mem))
        mp.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
        mp.delenv("VNFLIGHT_PRINCIPAL", raising=False)
        mp.setattr(BridgeClient, "_request", _mem_request)
        mp.setattr(sr, "probe_bridge", lambda _u: {"bridge_launch_id": "br-mem", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION})

        sr.persist_operator_bridge(str(data_mem), CredentialBinding(br_url, "br-mem"), "fixture-admin")
        rt = sr.open_session(bridge_url=br_url)
        rt.ensure_launcher()

        ag_id, _ag_shim_tok, ag_slot_client = rt.reserve_game("delegated-game")
        ag_slot_client.fixture_game_id = "delegated-game"
        ag_slot_client.fixture_shim_token = _ag_shim_tok
        ag_env = agent_environment(ag_slot_client, tmp_path / "ag_del", {})
        for ek, ev in ag_env.items():
            mp.setenv(ek, ev)
        ag_rt = sr.open_session(environment=ag_env, principal="agent")
        with pytest.raises(CredentialError, match="no admin authority"):
            ag_rt.client("admin")
        ag_c = ag_rt.client()
        assert ag_c.list_slots() is None and ag_c.last_http_status == 403

        bare_c = BridgeClient(br_url)
        mcp.switch_bridge_credential(bare_c, br_url + "/", ag_rt.path)
        assert bare_c.credential == ag_slot_client.credential and bare_c.state() is not None

        auth._records[ag_id].state = "claimed"
        auth._records[ag_id].game_pid = 88881
        with monkeypatch.context() as mp_d:
            mp_d.setattr(sr, "time", simulated_host_time)
            mp_d.setattr(process_ownership, "pid_state", lambda _pid: "alive")
            mp_d.setattr(sr, "terminate_owned_process", lambda _: pytest.fail("delegation must never grant kill authority"))
            mp_d.setattr(cli, "_cli_runtime", lambda *_a, **_k: ag_rt)
            buf_s = _io.StringIO()
            with contextlib.redirect_stdout(buf_s):
                rc_s = cli.cmd_stop(Namespace(game=ag_id, target_slot=None, bridge_only=False, abandon_unverified=False, json=True, quiet=False), ClientState(str(tmp_path / "c_st")))
            rec_s = json.loads(buf_s.getvalue())
            assert rc_s == 3 and rec_s["reason"] == "stop_cleanup_unconfirmed" and rec_s["stop_phase"] == "after_signal"
            assert action_verdict(rec_s).kind == 'unconfirmed'
            assert rec_s['cleanup_unconfirmed'] is True
            assert ag_rt.selected(ag_id)[1]['cleanup_pending'] is True

        ag_rt.mutate(lambda d: d["reservations"][ag_id].update(status="claimed", cleanup_pending=False))
        with monkeypatch.context() as mp_m:
            mp_m.setattr(sr, "time", simulated_host_time)
            mp_m.setattr(process_ownership, "pid_state", lambda _pid: "alive")
            mp_m.setattr(sr, "terminate_owned_process", lambda _: pytest.fail("delegation must never kill"))
            res_mcp_stop = mcp.stop_owned_games(types.SimpleNamespace(client=types.SimpleNamespace(session_runtime=ag_rt)))
            assert len(res_mcp_stop) == 1 and res_mcp_stop[0]["ok"] is False and res_mcp_stop[0]["reason"] == "stop_cleanup_unconfirmed"


@pytest.mark.parametrize(
    "label,after_record,expected_rc",
    [
        ("unchanged", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L1", "game_pid": 4242, "registered_at": 100.0}, 0),
        ("exited", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L1"}, 0),
        ("changed_pid", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L1", "game_pid": 4343, "registered_at": 100.0}, 1),
        ("changed_registered_at", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L1", "game_pid": 4242, "registered_at": 200.0}, 1),
        ("reregistered", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L1", "game_pid": 4343, "registered_at": 200.0}, 1),
        ("changed_launch_id", {"slot_id": 1, "game_id": "fixture1", "reservation_id": "R1", "launch_id": "L2", "game_pid": 4242, "registered_at": 100.0}, 1),
    ],
)
def test_cs_cli_slot_lock_recheck_compares_identity_after_lock(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    after_record: dict[str, Any],
    expected_rc: int,
) -> None:
    import contextlib
    import io
    import sys
    from types import SimpleNamespace as NS
    from vnflight import cli

    before_record = {
        "slot_id": 1,
        "game_id": "fixture1",
        "reservation_id": "R1",
        "launch_id": "L1",
        "game_pid": 4242,
        "registered_at": 100.0,
    }
    records = iter([before_record, after_record])
    seen: list[str] = []

    @contextlib.contextmanager
    def fake_invocation(*_args: Any, **_kwargs: Any):
        seen.append("lock")
        yield

    def fake_resolve(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        seen.append("resolve")
        return next(records)

    def fake_state_handler(*_args: Any) -> int:
        seen.append("read")
        return 0

    session = NS(slot_prefix="/1", resolve_slot_info=fake_resolve)
    output = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["vnflight", "state"])
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_a, **_kw: session)
    monkeypatch.setattr(cli, "ClientState", lambda *_a, **_kw: NS(invocation=fake_invocation))
    monkeypatch.setattr(cli, "default_state_dir", lambda: ".")
    monkeypatch.setitem(cli.COMMAND_MAP, "state", fake_state_handler)
    with contextlib.redirect_stdout(output):
        rc = cli.main()
    assert rc == expected_rc, (label, rc, output.getvalue())
    expected_events = ["resolve", "lock", "resolve"] + (["read"] if expected_rc == 0 else [])
    assert seen == expected_events, (label, seen)
    assert ("Selected slot changed" in output.getvalue()) is (expected_rc != 0)


def test_cs_slot_manager_process_verification_and_cleanup_emptiness(tmp_path: Path):
    import hashlib
    import secrets
    import threading
    from types import SimpleNamespace as NS
    from vnflight import (
        bridge as bridge_mod,
        client as client_mod,
        format as fmt_mod,
        process_ownership as po,
        reservations as res_mod,
        result_json as rj,
        session_runtime as sr,
    )
    from vnflight.bridge import SlotManager, _json_unicode_scalars
    from vnflight.reservations import ReservationError
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION

    # 1. SlotManager._verify_registering_process, free_with_status, is_empty, stop_pid_watchdog, _json_unicode_scalars, ThreadedHTTPServer.server_close
    mgr = SlotManager(storage_dir=str(tmp_path / "sm_slot_mgr"), require_token=True, load_archives=False)
    assert mgr.is_empty() is True
    mgr.cleanup_obligations.retain("ob-1", mgr.cleanup_obligations.bridge_id, 1, 999)
    assert mgr.is_empty() is False
    mgr.cleanup_obligations.finish("ob-1", abandon=True)
    assert mgr.is_empty() is True

    mgr.activate_credentials(secrets.token_hex(12))
    assert mgr.is_empty() is True
    admin_hdr = [("X-VNFLIGHT-Admin-Token", mgr.admin_token)]
    ltok = mgr.authority.mint_launcher(admin_hdr)["launcher_token"]
    lhdr = [("X-VNFLIGHT-Launcher-Token", ltok)]
    shim_tok = secrets.token_urlsafe(32)
    lid = secrets.token_hex(12)
    mgr.authority.create(
        lhdr,
        game_id="g-pend",
        game_launch_id=lid,
        slot_token=secrets.token_urlsafe(24),
        shim_token_hash=hashlib.sha256(shim_tok.encode()).hexdigest(),
    )
    assert mgr.is_empty() is False
    assert mgr.free_with_status(9999) == (False, "not_found")
    assert mgr.free_with_status("missing-game") == (False, "not_found")
    mgr.authority.cancel(lhdr, lid)
    assert mgr.is_empty() is True

    lid2 = secrets.token_hex(12)
    shim_tok2 = secrets.token_urlsafe(32)
    mgr.authority.create(
        lhdr,
        game_id="g-claim",
        game_launch_id=lid2,
        slot_token=secrets.token_urlsafe(24),
        shim_token_hash=hashlib.sha256(shim_tok2.encode()).hexdigest(),
    )
    mgr.connection_owned_by = lambda *_a: True
    claimed = mgr.claim_registration(
        [("X-VNFlight-Shim-Token", shim_tok2)],
        {"game_id": "g-claim", "game_pid": os.getpid(), "launch_id": lid2, "shim_instance": "sh-1", "shim_protocol_version": SHIM_PROTOCOL_VERSION},
    )
    assert mgr.is_empty() is False
    assert mgr.free_with_status(int(claimed["slot_id"])) == (True, None)
    assert mgr.is_empty() is True

    conn_pair = (("127.0.0.1", 50001), ("127.0.0.1", 59500))
    mgr.connection_owned_by = lambda *_a: True
    mgr._verify_registering_process(1234, conn_pair)
    mgr.connection_owned_by = lambda *_a: False
    with pytest.raises(ReservationError) as exc_unowned:
        mgr._verify_registering_process(1234, conn_pair)
    assert exc_unowned.value.status == 403 and exc_unowned.value.code == "registration_process_unverified"
    mgr.connection_owned_by = lambda *_a: (_ for _ in ()).throw(po.ConnectionNotListed("closed"))
    with pytest.raises(ReservationError) as exc_closed:
        mgr._verify_registering_process(1234, conn_pair)
    assert exc_closed.value.status == 409 and exc_closed.value.code == "registration_connection_closed"
    mgr.connection_owned_by = lambda *_a: (_ for _ in ()).throw(OSError("denied"))
    with pytest.raises(ReservationError) as exc_os:
        mgr._verify_registering_process(1234, conn_pair)
    assert exc_os.value.status == 403 and exc_os.value.code == "registration_process_unverified"

    wd_joins: list[Any] = []
    mgr._pid_watchdog_thread = None
    mgr.stop_pid_watchdog()
    assert mgr._pid_watchdog_stop.is_set() is True
    mgr._pid_watchdog_thread = threading.current_thread()
    mgr.stop_pid_watchdog()
    mgr._pid_watchdog_thread = NS(join=lambda timeout=None: wd_joins.append(timeout))
    mgr.stop_pid_watchdog()
    assert wd_joins == [1.0]


def test_cs_slotmanager_unicode_scalars():
    from vnflight.bridge import SlotManager, _json_unicode_scalars

    assert _json_unicode_scalars({"a\ud800": ["x\udfff", 7]}) == {"a\ufffd": ["x\ufffd", 7]}
    with pytest.raises(ValueError, match="collide"):
        _json_unicode_scalars({"k\ud800": 1, "k\udfff": 2})


def test_cs_threadedhttpserver_server_close_branch_coverage(monkeypatch: pytest.MonkeyPatch):
    import http.server
    import threading
    from types import SimpleNamespace as NS
    from vnflight import (
        bridge as bridge_mod,
        client as client_mod,
        format as fmt_mod,
        process_ownership as po,
        reservations as res_mod,
        result_json as rj,
        session_runtime as sr,
    )

    # ThreadedHTTPServer.server_close branch coverage (None threads, current_thread, joinable threads, slots=None vs slots+archives, pending=0 vs pending>0)
    super_closes: list[bool] = []
    with monkeypatch.context() as mp:
        mp.setattr(http.server.HTTPServer, "server_close", lambda _self: super_closes.append(True))
        for th_mode in ("none", "self", "joinable"):
            srv = bridge_mod.ThreadedHTTPServer.__new__(bridge_mod.ThreadedHTTPServer)
            srv._closed = threading.Event()
            srv._header_lock = threading.Lock()
            srv._overload_connections = ["ov-1"]
            shut_ov: list[Any] = []
            srv.shutdown_request = lambda r, s=shut_ov: s.append(r)
            srv._diagnostics = NS(close=lambda: {"pending": 0, "dropped": 0})
            joined_srv: list[Any] = []
            if th_mode == "none":
                srv._lifecycle_thread = None
                srv._journal_retry_thread = None
                srv.slots = None
            elif th_mode == "self":
                srv._lifecycle_thread = threading.current_thread()
                srv._journal_retry_thread = threading.current_thread()
                srv.slots = None
            else:
                srv._lifecycle_thread = NS(join=lambda timeout=None: joined_srv.append(("life", timeout)))
                srv._journal_retry_thread = NS(join=lambda timeout=None: joined_srv.append(("retry", timeout)))
                clk_srv = [100.0]
                from clock_helpers import BRIDGE_CLOCK_MODULES, install_clock
                install_clock(mp, NS(monotonic=lambda: clk_srv[0], time=lambda: clk_srv[0], sleep=lambda _s: None), BRIDGE_CLOCK_MODULES)
                ev_srv: list[Any] = []
                st_clean = NS(
                    _durability=NS(close=lambda timeout=0.0: (ev_srv.append(("clean_close", round(timeout, 2))), clk_srv.__setitem__(0, clk_srv[0] + 1.0), 0)[2]),
                    _flush_log=lambda: ev_srv.append("clean_flush"),
                    _close_log=lambda: ev_srv.append("clean_close_log"),
                )
                st_pend = NS(
                    _durability=NS(close=lambda timeout=0.0: (ev_srv.append(("pend_close", round(timeout, 2))), 2)[1]),
                    _flush_log=lambda: ev_srv.append("pend_flush_MUST_NOT_RUN"),
                    _close_log=lambda: ev_srv.append("pend_close_log"),
                )
                srv.slots = NS(
                    stop_pid_watchdog=lambda: ev_srv.append("wd_stop"),
                    _lock=threading.Lock(),
                    slots={1: st_clean},
                    transaction_archives={1: st_clean, 2: st_pend},
                )
            srv.server_close()
            assert srv._closed.is_set() and shut_ov == ["ov-1"]
            if th_mode == "joinable":
                assert joined_srv == [("life", 1.0), ("retry", 1.0)]
                assert ev_srv == ["wd_stop", ("clean_close", 5.0), "clean_flush", "clean_close_log", ("pend_close", 4.0), "pend_close_log"]
    assert len(super_closes) == 3


def test_cs_bridge_deadline_reader_and_http_connection_deadlines(monkeypatch: pytest.MonkeyPatch):
    import http.client
    import io
    from types import SimpleNamespace as NS
    from vnflight import client as client_mod

    clk_c = [100.0]
    fake_time_c = NS(monotonic=lambda: clk_c[0], time=lambda: clk_c[0], sleep=lambda s: clk_c.__setitem__(0, clk_c[0] + float(s)))
    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "time", fake_time_c)
        sock_tos: list[Any] = []
        rdr = client_mod._BridgeDeadlineReader(io.BytesIO(b"abcde"), NS(settimeout=lambda t: sock_tos.append(t)), deadline=105.0)
        assert rdr.readable() is True
        buf = bytearray(5)
        assert rdr.readinto(buf) == 5 and bytes(buf) == b"abcde" and sock_tos == [5.0]
        clk_c[0] = 105.0
        with pytest.raises(TimeoutError):
            rdr.readinto(buf)
        rdr.close()

        fake_sock = NS(makefile=lambda *_a, **_k: io.BufferedReader(io.BytesIO(b"HTTP/1.1 200 OK\r\n\r\n")))
        assert not isinstance(client_mod._BridgeHTTPResponse(fake_sock, deadline=None).fp.raw, client_mod._BridgeDeadlineReader)
        assert isinstance(client_mod._BridgeHTTPResponse(fake_sock, deadline=110.0).fp.raw, client_mod._BridgeDeadlineReader)

        clk_c[0] = 100.0
        attempt_tos, fin_sock_tos, on_conn_hits = [], [], []
        def _fake_super_connect_retry(self_conn):
            attempt_tos.append(round(self_conn.timeout, 3))
            if len(attempt_tos) == 1:
                clk_c[0] = 100.25
                raise TimeoutError("syn timeout")
            clk_c[0] = 100.5
            self_conn.sock = NS(settimeout=lambda t: fin_sock_tos.append(round(t, 3)), close=lambda: None)

        mp.setattr(http.client.HTTPConnection, "connect", _fake_super_connect_retry)
        conn1 = client_mod._BridgeHTTPConnection("127.0.0.1:9500", timeout=1.5, on_connect=lambda: on_conn_hits.append(True))
        conn1.connect()
        assert conn1.deadline == 101.5 and conn1.timeout == 1.5
        assert attempt_tos == [0.25, 1.25] and fin_sock_tos == [1.0] and on_conn_hits == [True]

        mp.setattr(http.client.HTTPConnection, "connect", lambda self_conn: setattr(self_conn, "sock", None))
        conn_none = client_mod._BridgeHTTPConnection("127.0.0.1:9500", timeout=None, deadline=None, on_connect=None)
        conn_none.connect()
        assert conn_none.deadline is None

        none_sock_tos: list[Any] = []
        mp.setattr(http.client.HTTPConnection, "connect", lambda self_conn: setattr(self_conn, "sock", NS(settimeout=lambda t: none_sock_tos.append(t))))
        client_mod._BridgeHTTPConnection("127.0.0.1:9500", timeout=None, deadline=None, on_connect=None).connect()
        assert none_sock_tos == [None]

        clk_c[0] = 200.0
        mp.setattr(http.client.HTTPConnection, "connect", lambda _s: (clk_c.__setitem__(0, 202.5), (_ for _ in ()).throw(TimeoutError("syn")))[1])
        with pytest.raises(ConnectionError, match="establishment timed out"):
            client_mod._BridgeHTTPConnection("127.0.0.1:9500", deadline=250.0).connect()

        clk_c[0] = 300.0
        mp.setattr(http.client.HTTPConnection, "connect", lambda _s: pytest.fail("must not connect at deadline"))
        with pytest.raises(TimeoutError, match="deadline exceeded"):
            client_mod._BridgeHTTPConnection("127.0.0.1:9500", deadline=300.0).connect()

        clk_c[0] = 400.0
        closed_after: list[bool] = []
        mp.setattr(http.client.HTTPConnection, "connect", lambda sc: (clk_c.__setitem__(0, 401.0), setattr(sc, "sock", NS(settimeout=lambda _t: None, close=lambda: closed_after.append(True))))[1])
        with pytest.raises(TimeoutError, match="deadline exceeded"):
            client_mod._BridgeHTTPConnection("127.0.0.1:9500", deadline=401.0).connect()
        assert closed_after == [True]

        for probe_flag, dl_val in ((True, 510.0), (False, None)):
            clk_c[0] = 500.0
            tries = [0]
            mp.setattr(http.client.HTTPConnection, "connect", lambda _sc, tr=tries: (tr.__setitem__(0, tr[0] + 1), (_ for _ in ()).throw(TimeoutError("probe syn")))[1])
            with pytest.raises(TimeoutError):
                client_mod._BridgeHTTPConnection("127.0.0.1:9500", timeout=None, connect_probe=probe_flag, deadline=dl_val).connect()
            assert tries[0] == 1


def test_cs_client_bridgeclient_request_once_command(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace as NS
    from vnflight import client as client_mod, format as fmt_mod, result_json as rj
    from vnflight.client import BridgeClient

    clk_c = [100.0]
    fake_time_c = NS(monotonic=lambda: clk_c[0], time=lambda: clk_c[0], sleep=lambda s: clk_c.__setitem__(0, clk_c[0] + float(s)))
    with monkeypatch.context() as mp:
        mp.setattr(client_mod, "time", fake_time_c)
        cl_d = BridgeClient("http://127.0.0.1:9500")
        cl_d._caller_wait = True
        cl_d._presented_action_serial = 0
        cl_d._action_serial = 0
        cl_d.presented_decision = {"request_id": "req-ok", "controls": [], "delivered": []}
        assert cl_d._decision_already_shown(None, {}) is False and cl_d._decision_already_shown({}, {}) is False
        assert cl_d._decision_already_shown({"id": "req-ok", "_auto_advancing": True}, {}) is False
        assert cl_d._decision_already_shown({"id": "req-ok"}, {}) is True

        seen_reqs: list[Any] = []
        class _FakeResp:
            def __init__(self, raw_bytes: bytes, status: int = 200):
                self._raw, self.status = raw_bytes, status
            def __enter__(self): return self
            def __exit__(self, *_a): return False
            def read(self): return self._raw

        resp_payload = [b'{"ok": true}']
        mp.setattr(client_mod, "bridge_urlopen", lambda req, timeout=5.0: (seen_reqs.append(req), _FakeResp(resp_payload[0]))[1])
        c_ok, d_ok = cl_d._request_once("GET", "http://127.0.0.1:9500/status", data=None, timeout=4.0)
        assert c_ok == 200 and d_ok == {"ok": True} and seen_reqs[-1].data is None and seen_reqs[-1]._vnflight_deadline == 104.0

        resp_payload[0] = b'{"truncated'
        c_bad, d_bad = cl_d._request_once("GET", "http://127.0.0.1:9500/status", data=None, timeout=2.0)
        assert c_bad == 0 and d_bad["reason"] == "unreadable_reply" and d_bad["reply_started"] is True

        post_dls: list[Any] = []
        with monkeypatch.context() as mp_p:
            mp_p.setattr(cl_d, "_request_once", lambda m, u, data=None, timeout=5.0, **kw: (post_dls.append((m, round(timeout, 2), round(kw.get("deadline", 0.0), 2))), (200, {"slots": [{"slot_id": 7}], "ok": True}))[1])
            assert cl_d._post("/event", {"type": "narration"}, timeout=3.0) == (200, {"slots": [{"slot_id": 7}], "ok": True})
            assert cl_d.list_slots(timeout=2.5) == [{"slot_id": 7}] and post_dls == [("POST", 3.0, 103.0), ("GET", 2.5, 102.5)]

        cl_cmd = BridgeClient("http://127.0.0.1:9500")
        cl_cmd.slot_prefix, cl_cmd.instance_id, cl_cmd.cursor = "/1", "inst-1", 10
        cl_cmd._wait_load_ready = lambda nonce, rem: {"ok": True, "nonce": nonce, "waited": round(rem, 2)}
        cl_cmd._pending_load = {"nonce": "n-pend", "args": {"slot": "1"}, "instance_id": "inst-1"}
        assert cl_cmd._command("load", slot="1", _nonce="n-pend", _deadline=None)["waited"] == 45.0
        assert cl_cmd._command("load", slot="1", _nonce="n-pend", _deadline=111.0)["waited"] == 11.0
        cl_cmd._pending_load = None

        rest_doc: dict[str, Any] = {"command_nonce": "n-ret", "slot": "1", "instance_id": "inst-1", "reset_generation": 2, "restore_id": "rid-1", "ready": False, "applied": False, "boundary_seq": 5, "ready_seq": 8}
        cl_cmd._get = lambda _p, **_kw: (200, {"status": "running", "instance_id": "inst-1", "reset_generation": 2, "event_counter": 10, "restoration": dict(rest_doc)})
        assert cl_cmd._command("load", slot="2", _nonce="n-ret").get("reason") == "load_retry_payload_mismatch"
        assert cl_cmd._command("load", _nonce="n-ret", _deadline=None)["waited"] == 45.0
        cl_cmd._pending_load = None
        assert cl_cmd._command("load", _nonce="n-ret", _deadline=107.0)["waited"] == 7.0
        cl_cmd._pending_load = None
        rest_doc.update(ready=True, restore_id="")
        assert cl_cmd._command("load", _nonce="n-ret", _deadline=106.0)["waited"] == 6.0
        cl_cmd._pending_load = None
        rest_doc.update(ready=True, restore_id="rid-1", applied=True)
        obs_ret = cl_cmd._command("load", _nonce="n-ret", _deadline=106.0)
        assert obs_ret.get("_load_observed") is True and obs_ret.get("confirmation") == "load_ready"


def test_cs_client_text_interface_anomaly_display():
    from vnflight import client as client_mod, format as fmt_mod, result_json as rj

    try:
        fmt_mod.set_text_interface("cli")
        anom_cli = fmt_mod.anomaly_display_lines([{"severity": "error", "kind": "renpy_exception", "summary": "Boom"}], ended=False)
        assert len(anom_cli) == 1 and "for example, `act " in anom_cli[0] and "the CLI `act \"" not in anom_cli[0]
        fmt_mod.set_text_interface("mcp")
        anom = fmt_mod.anomaly_display_lines([{"severity": "error", "kind": "renpy_exception", "summary": "Boom"}], ended=False)
        assert len(anom) == 1 and 'for example, act(target="Ignore") or act(target="Rollback")' in anom[0]
        assert fmt_mod._interaction_category({"type": "choice", "source": "choice", "screen": "navigation", "action_names": ["ShowMenu('save')"]}) == "choices"
    finally:
        fmt_mod.set_text_interface("mcp")

    rj_wait = rj.friendly_json_result("wait", {"ok": False, "action_outcome": "refused", "error": "no game", "execution_applied": False, "binding_validation": "detail", "message": "Command 'wait' submitted."})
    assert 'ok' not in rj_wait
    assert 'execution_applied' not in rj_wait
    assert rj_wait.get('binding_validation') == 'detail'
    assert "Command 'wait' submitted." == rj_wait.get('message')
    rj_act = rj.friendly_json_result("act", {"ok": True, "action_outcome": "applied", "execution_applied": True, "binding_validation": "detail", "message": "Command 'act' submitted."})
    assert "ok" not in rj_act and "execution_applied" not in rj_act and "binding_validation" not in rj_act and "message" not in rj_act
    rj_state = rj.friendly_json_result("state", {"ok": True, "execution_applied": True, "binding_validation": "detail", "message": "Command 'state' submitted."})
    assert rj_state.get('ok') is True
    assert rj_state.get('execution_applied') is True
    assert rj_state.get('binding_validation') == 'detail'
    assert rj_state.get('message') == "Command 'state' submitted."


def test_cs_windows_loopback_endpoint_ipv4address_ipv6address():
    import ipaddress
    from vnflight import process_ownership as po

    assert po._loopback_endpoint(("127.0.0.1", "9500")) == (ipaddress.IPv4Address("127.0.0.1"), 9500)
    assert po._loopback_endpoint(("::1%lo0", 9500)) == (ipaddress.IPv6Address("::1"), 9500)
    assert po._loopback_endpoint(("::ffff:127.0.0.1", 9501)) == (ipaddress.IPv4Address("127.0.0.1"), 9501)
    for bad_pid in (0, -1, True, "1"):
        with pytest.raises(ValueError):
            po.tcp_connection_owned_by(bad_pid, ("127.0.0.1", 50000), ("127.0.0.1", 9500))


def test_cs_windows_pack_rows4_memmove_cast(monkeypatch: pytest.MonkeyPatch):
    import ctypes
    import ipaddress
    import socket
    from ctypes import wintypes as w
    from vnflight import process_ownership as po
    class _Row4(ctypes.Structure):
        _fields_ = [("state", w.DWORD), ("local_addr", ctypes.c_ubyte * 4), ("local_port", w.DWORD), ("remote_addr", ctypes.c_ubyte * 4), ("remote_port", w.DWORD), ("pid", w.DWORD)]
    class _Row6(ctypes.Structure):
        _fields_ = [("local_addr", ctypes.c_ubyte * 16), ("local_scope", w.DWORD), ("local_port", w.DWORD), ("remote_addr", ctypes.c_ubyte * 16), ("remote_scope", w.DWORD), ("remote_port", w.DWORD), ("state", w.DWORD), ("pid", w.DWORD)]
    def _pack_rows4(rows_spec: list[tuple[str, int, str, int, int]]) -> bytes:
        arr = (_Row4 * len(rows_spec))()
        for idx, (la, lp, ra, rp, pid_v) in enumerate(rows_spec):
            arr[idx].state = 5
            arr[idx].local_addr = (ctypes.c_ubyte * 4)(*ipaddress.IPv4Address(la).packed)
            arr[idx].local_port = socket.htons(lp)
            arr[idx].remote_addr = (ctypes.c_ubyte * 4)(*ipaddress.IPv4Address(ra).packed)
            arr[idx].remote_port = socket.htons(rp)
            arr[idx].pid = pid_v
        return bytes(w.DWORD(len(rows_spec))) + bytes(arr)
    def _pack_rows6(rows_spec: list[tuple[str, int, str, int, int]]) -> bytes:
        arr = (_Row6 * len(rows_spec))()
        for idx, (la, lp, ra, rp, pid_v) in enumerate(rows_spec):
            arr[idx].local_addr = (ctypes.c_ubyte * 16)(*ipaddress.IPv6Address(la).packed)
            arr[idx].local_port = socket.htons(lp)
            arr[idx].remote_addr = (ctypes.c_ubyte * 16)(*ipaddress.IPv6Address(ra).packed)
            arr[idx].remote_port = socket.htons(rp)
            arr[idx].state, arr[idx].pid = 5, pid_v
        return bytes(w.DWORD(len(rows_spec))) + bytes(arr)

    table_blob = [_pack_rows4([("127.0.0.1", 50001, "127.0.0.1", 9500, 0), ("127.0.0.1", 50001, "127.0.0.1", 9500, 4242), ("127.0.0.1", 50002, "127.0.0.1", 9500, 7777)])]
    table_mode = ["ok"]

    class _FakeIphlpapi:
        class _Fn:
            argtypes = None
            restype = None
            def __call__(self, buf, size_ptr, _order, family, _cls, _res):
                assert family in (socket.AF_INET, 23)
                if table_mode[0] == "err5":
                    return 5
                if table_mode[0] == "loop122":
                    ctypes.cast(size_ptr, ctypes.POINTER(w.DWORD)).contents.value = 64
                    return 122
                raw = table_blob[0]
                if buf is None:
                    if table_mode[0] == "empty_zero":
                        return 0
                    ctypes.cast(size_ptr, ctypes.POINTER(w.DWORD)).contents.value = len(raw)
                    return 122
                ctypes.memmove(buf, raw, len(raw))
                return 0
        GetExtendedTcpTable = _Fn()

    with monkeypatch.context() as mp:
        mp.setattr(po.ctypes, "WinDLL", lambda _name: _FakeIphlpapi(), raising=False)
        mp.setattr(po, "os", NS(**dict(vars(os), name="nt")))
        assert po.tcp_connection_owned_by(4242, ("127.0.0.1", 50001), ("127.0.0.1", 9500)) is True
        assert po.tcp_connection_owned_by(9999, ("127.0.0.1", 50001), ("127.0.0.1", 9500)) is False
        table_blob[0] = _pack_rows6([("::1", 50001, "::1", 9500, 6161)])
        assert po.tcp_connection_owned_by(6161, ("::1", 50001), ("::1", 9500)) is True
        table_blob[0] = _pack_rows4([("127.0.0.1", 50001, "127.0.0.1", 9500, 0)])
        with pytest.raises(po.ConnectionNotListed):
            po.tcp_connection_owned_by(4242, ("127.0.0.1", 50001), ("127.0.0.1", 9500))
        table_blob[0] = _pack_rows4([("127.0.0.1", 50001, "127.0.0.1", 9500, 111), ("127.0.0.1", 50001, "127.0.0.1", 9500, 222)])
        with pytest.raises(OSError, match="more than once"):
            po.tcp_connection_owned_by(111, ("127.0.0.1", 50001), ("127.0.0.1", 9500))
        table_mode[0] = "empty_zero"
        with pytest.raises(po.ConnectionNotListed):
            po.tcp_connection_owned_by(4242, ("127.0.0.1", 50001), ("127.0.0.1", 9500))
        table_mode[0] = "err5"
        with pytest.raises(OSError, match="error 5"):
            po.tcp_connection_owned_by(4242, ("127.0.0.1", 50001), ("127.0.0.1", 9500))
        table_mode[0] = "loop122"
        with pytest.raises(OSError, match="kept changing"):
            po.tcp_connection_owned_by(4242, ("127.0.0.1", 50001), ("127.0.0.1", 9500))


def test_cs_owned_identity_operationgate_acquire(monkeypatch: pytest.MonkeyPatch):
    import secrets
    import threading
    from vnflight import (
        bridge as bridge_mod,
        client as client_mod,
        format as fmt_mod,
        process_ownership as po,
        reservations as res_mod,
        result_json as rj,
        session_runtime as sr,
    )
    from vnflight.client import BridgeClient
    rec_win = {"pid": 100, "created_at": 50.0, "executable": "C:\\game.exe"}
    assert po._owned_identity_state(rec_win, dict(rec_win)) == "alive"
    assert po._owned_identity_state(rec_win, dict(rec_win, pid=101)) == "mismatch"
    assert po._owned_identity_state(rec_win, dict(rec_win, created_at=60.0)) == "dead"
    assert po._owned_identity_state(rec_win, dict(rec_win, executable="C:\\other.exe")) == "mismatch"

    gate = res_mod._OperationGate()
    assert gate.acquire(shared=False) is True
    assert gate.acquire(shared=False) is True
    assert gate._depth == 2
    other_got: list[bool] = []
    gate.release(shared=False)
    assert gate._depth == 1
    th_g = threading.Thread(target=lambda: other_got.append(gate.acquire(shared=False, blocking=False)))
    th_g.start()
    th_g.join(timeout=2.0)
    assert other_got == [False]
    gate.release(shared=False)
    assert gate._depth == 0 and gate._writer is None

    # session_runtime.probe_bridge
    probe_reply: list[tuple[int, Any]] = [(0, {"error": "down"})]
    not_json_flag = [False]
    with monkeypatch.context() as mp:
        mp.setattr(BridgeClient, "_request", lambda _s, *_a, **_k: probe_reply[0])
        mp.setattr(sr, "_status_reply_is_not_json", lambda *_a: not_json_flag[0])
        assert sr.probe_bridge("http://127.0.0.1:9500") is None

        probe_reply[0] = (0, {"error": "cut off", "reply_started": True})
        not_json_flag[0] = False
        with pytest.raises(CredentialError, match="could not be identified"):
            sr.probe_bridge("http://127.0.0.1:9500")
        not_json_flag[0] = True
        with pytest.raises(CredentialError):
            sr.probe_bridge("http://127.0.0.1:9500")

        not_json_flag[0] = False
        probe_reply[0] = (200, "not-a-dict")
        with pytest.raises(CredentialError, match="could not be identified"):
            sr.probe_bridge("http://127.0.0.1:9500")

        probe_reply[0] = (200, {"name": "vnflight bridge", "credential_model": 2})
        with pytest.raises(CredentialError, match="credential model 1"):
            sr.probe_bridge("http://127.0.0.1:9500")

        probe_reply[0] = (503, {"name": "vnflight bridge"})
        with pytest.raises(sr.BridgeBusy):
            sr.probe_bridge("http://127.0.0.1:9500")

        valid_id = secrets.token_hex(12)
        probe_reply[0] = (200, {"name": "vnflight bridge", "credential_model": 1, "bridge_launch_id": valid_id})
        assert sr.probe_bridge("http://127.0.0.1:9500")["bridge_launch_id"] == valid_id


from argparse import Namespace
from contextlib import contextmanager
import copy
import email.message
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from urllib.parse import urlsplit
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    bridge as bridge_mod,
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
    process_ownership as proc_own,
    session_runtime,
)
from vnflight.act_settle import act_story_handback_hint
from vnflight.action_outcome import action_outcome
from vnflight.bridge import BridgeHandler, GameState, SlotManager, TransactionJournalError
from vnflight.client import BridgeClient, input_continuation_metadata
from vnflight.credentials import Credential, CredentialBinding, CredentialError, CredentialRole
from vnflight.durability import storage_error_text
from vnflight.format import (
    build_state_data,
    build_wait_data,
    format_pending_text,
    format_state_text,
    format_wait_text,
    presented_controls,
    set_text_interface,
    tool_ref,
)
from vnflight.handlers import (
    HandlerContext,
    _open_panel_note,
    _with_input_guidance,
    handle_recover_transport,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState, ContinuationInvalidated, LAUNCH_FILE_NAME
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, shim_payload_error, transport_health
from inmem_bridge_helpers import _inmem_bridge_client


def test_cs_shared_liveness_policy_across_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    # 2a. Shared liveness policy across bridge, client, and lib + PermissionError -> unknown
    from vnflight import slot_manager

    for st_val in ("alive", "dead", "unknown"):
        with monkeypatch.context() as mp:
            for mod in (slot_manager, client_mod, lib):
                mp.setattr(mod, "pid_state", lambda _pid, s=st_val: s)
            assert bridge_mod.SlotManager(load_archives=False)._pid_alive(42) == (st_val != "dead")
            assert lib._is_process_alive(42) == (st_val != "dead")
            assert client_mod._local_pid_alive(42) is {"alive": True, "dead": False, "unknown": None}[st_val]


def test_cs_unicode_ids_live_child_liveness_and_win_wait_handles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as mp:
        def _denied(*_a, **_k):
            raise PermissionError("not ours")
        mp.setattr(proc_own if os.name == "nt" else proc_own.os, "_owned_windows_handle" if os.name == "nt" else "kill", _denied)
        assert proc_own.pid_state(42) == "unknown"

    for left, right, expected in (
        ("恋のゲーム", "游戏", False), ("игра", "游戏", False), ("游戏", "游戏", True),
        ("Echoes_of_Tomorrow", "echoes-of-tomorrow", True), ("\u0915\u093e", "\u0915\u0940", False),
        ("Caf\u00e9", "Cafe\u0301", True), ("!!!", "???", False), (None, "游戏", False),
    ):
        assert client_mod._game_ids_match(left, right) is expected

    base_exe = str(Path(getattr(sys, "_base_executable", sys.executable)))
    child = subprocess.Popen([base_exe, "-c", "import sys; sys.stdin.buffer.readline()"], stdin=subprocess.PIPE)
    try:
        assert proc_own.pid_state(child.pid) == "alive"
        child.stdin.write(b"\n")
        child.stdin.flush()
        child.wait(timeout=10)
        assert proc_own.pid_state(child.pid) == "dead"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdin.close()

    if os.name == "nt":
        c259 = subprocess.Popen([base_exe, "-c", "import os; os._exit(259)"])
        c259.wait(timeout=10)
        assert c259.returncode == 259 and proc_own.pid_state(c259.pid) == "dead"
        with pytest.raises(ProcessLookupError):
            proc_own.read_owned_process(c259.pid)

        uni_root = tmp_path / "\u0110\u01b0\u1eddng_\u65e5\u672c\u8a9e"
        uni_root.mkdir()
        ping_copy = uni_root / "owned-census.exe"
        shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32/ping.exe", ping_copy)
        p_child = subprocess.Popen([str(ping_copy), "-t", "127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            assert proc_own.runtime_process_state([uni_root]) == "alive"
        finally:
            p_child.terminate()
            p_child.wait(timeout=5)
        assert proc_own.runtime_process_state([uni_root]) == "dead"

        waits_seen: list[int] = []
        kern_mid = NS(WaitForSingleObject=lambda _h, t: (waits_seen.append(t) or (0 if t >= 1500 else 258)), TerminateProcess=lambda *_a: (_ for _ in ()).throw(AssertionError("Uncertain identity signalled")))
        @contextmanager
        def _fake_handle(_pid, terminate=False):
            yield kern_mid, 7

        rec_w = {"pid": 4242, "created_at": 123.0, "executable": "c:/owned/bridge.exe"}
        with monkeypatch.context() as mp:
            mp.setattr(proc_own, "_owned_windows_handle", _fake_handle)
            mp.setattr(proc_own, "_owned_windows_identity", lambda *_a: (_ for _ in ()).throw(OSError("Process executable unavailable")))
            assert proc_own.terminate_owned_process(rec_w) is True and waits_seen == [proc_own._STOP_EXIT_WAIT_MS]

        sent_handles: list[int] = []
        kern_sig = NS(TerminateProcess=lambda h, _code: sent_handles.append(h) or 1, WaitForSingleObject=lambda _h, _t: 258)
        @contextmanager
        def _sig_handle(_pid, terminate=False):
            yield kern_sig, 9

        with monkeypatch.context() as mp:
            mp.setattr(proc_own, "_owned_windows_handle", _sig_handle)
            mp.setattr(proc_own, "_owned_windows_identity", lambda *_a: dict(rec_w))
            sig_res = proc_own.terminate_owned_process(rec_w)
            assert sent_handles == [9] and not sig_res and getattr(sig_res, "signalled", False) is True


def test_cs_win_exit_races_and_posix_proc_census_scoping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_exe = str(Path(getattr(sys, "_base_executable", sys.executable)))
    if os.name == "nt":
        for exit_pt in ("after_liveness", "after_identity", "failed_query"):
            live_c = subprocess.Popen([base_exe, "-c", "import sys; sys.stdin.buffer.readline()"], stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                rec_live = proc_own.read_owned_process(live_c.pid)
                with monkeypatch.context() as mp:
                    if exit_pt == "failed_query":
                        orig_h = proc_own._owned_windows_handle
                        class _FailedQ:
                            def __init__(self, k):
                                self._k, self.QueryFullProcessImageNameW = k, lambda *_a: False
                            def __getattr__(self, n):
                                return getattr(self._k, n)
                        @contextmanager
                        def _wrap_fq(pid, terminate=False):
                            with orig_h(pid, terminate=terminate) as (k, held):
                                yield _FailedQ(k), held
                        mp.setattr(proc_own, "_owned_windows_handle", _wrap_fq)
                        assert proc_own.terminate_owned_process(rec_live) is False and live_c.poll() is None
                    else:
                        done_box = [False]
                        def _finish_c():
                            if not done_box[0]:
                                done_box[0] = True
                                live_c.stdin.write(b"\n")
                                live_c.stdin.flush()
                                assert live_c.wait(timeout=5) == 0
                        if exit_pt == "after_liveness":
                            orig_al = proc_own._windows_handle_alive
                            mp.setattr(proc_own, "_windows_handle_alive", lambda k, h: (res := orig_al(k, h), _finish_c() if res else None, res)[2])
                        else:
                            orig_id = proc_own._owned_windows_identity
                            mp.setattr(proc_own, "_owned_windows_identity", lambda k, h, p: (res := orig_id(k, h, p), _finish_c(), res)[2])
                        assert proc_own.terminate_owned_process(rec_live) is True and done_box[0] and live_c.poll() == 0
            finally:
                if live_c.poll() is None:
                    live_c.kill()
                live_c.wait(timeout=5)
                live_c.stdin.close()

    for cmdline, uid, exe, expected in ((b"", 1000, PermissionError(), "dead"), (b"root-service\0", 0, PermissionError(), "dead"), (b"game\0", 1000, PermissionError(), "unknown"), (b"game\0", 1000, FileNotFoundError(), "dead"), (b"game\0", 1000, "native", "alive")):
        with monkeypatch.context() as mp:
            class _Entry1:
                name = "12"
                def __truediv__(self, part): return NS(read_bytes=lambda c=cmdline: c) if part == "cmdline" else exe
                def stat(self): return NS(st_uid=uid)
            proc_dir = NS(is_dir=lambda: True, iterdir=lambda: [_Entry1()])
            def _rl(val):
                if isinstance(val, Exception): raise val
                return str(tmp_path / "game")
            mp.setattr(proc_own, "os", NS(name="posix", path=os.path, fsdecode=os.fsdecode, readlink=_rl, getuid=lambda: 1000))
            mp.setattr(proc_own, "Path", lambda v, pd=proc_dir: pd if v == "/proc" else Path(v))
            assert proc_own.runtime_process_state([tmp_path]) == expected

    for started, boot, expected in ((9, "same-boot", "dead"), (10, "same-boot", "unknown"), (11, "same-boot", "unknown"), (9, "different-boot", "unknown")):
        with monkeypatch.context() as mp:
            class _Entry2:
                name = "12"
                def __truediv__(self, part):
                    return NS(read_bytes=lambda: b"user-service\0") if part == "cmdline" else (NS(read_text=lambda **_kw: "12 (service) S " + "0 " * 18 + str(started)) if part == "stat" else self)
                def stat(self): return NS(st_uid=1000)
            proc_dir2 = NS(is_dir=lambda: True, iterdir=lambda: [_Entry2()])
            mp.setattr(proc_own, "os", NS(name="posix", path=os.path, fsdecode=os.fsdecode, readlink=lambda _v: (_ for _ in ()).throw(PermissionError()), getuid=lambda: 1000))
            mp.setattr(proc_own, "Path", lambda v, pd=proc_dir2: pd if v == "/proc" else NS(read_text=lambda: "same-boot") if v == "/proc/sys/kernel/random/boot_id" else Path(v))
            assert proc_own.runtime_process_state([tmp_path], creator={"linux_start_ticks": 10, "linux_boot_id": boot, "linux_uid": 1000}) == expected

    for c_uid, p_uid, expected in ((0, 0, "unknown"), (2000, 2000, "unknown"), (1000, 2000, "dead"), (None, 2000, "unknown")):
        with monkeypatch.context() as mp:
            class _Entry3:
                name = "12"
                def __truediv__(self, part): return NS(read_bytes=lambda: b"non-dumpable\0") if part == "cmdline" else self
                def stat(self): return NS(st_uid=p_uid)
            proc_dir3 = NS(is_dir=lambda: True, iterdir=lambda: [_Entry3()])
            mp.setattr(proc_own, "os", NS(name="posix", path=os.path, fsdecode=os.fsdecode, readlink=lambda _v: (_ for _ in ()).throw(PermissionError()), getuid=lambda: 1000))
            mp.setattr(proc_own, "Path", lambda v, pd=proc_dir3: pd if v == "/proc" else Path(v))
            assert proc_own.runtime_process_state([tmp_path], creator={"linux_uid": c_uid}) == expected


def test_cs_client_state_pending_reset_scope_validation_and_atomic_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # 2e. ClientState._read_state_locked pending_reset_id / pending_reset_scope validation
    for idx, (reset_id, scope, valid) in enumerate(
        (
            ("id", {"1": {"instance_id": "shim", "reset_generation": 3}}, True),
            ("id", {"instance_id": "shim", "reset_generation": 3}, True),
            ("id", {}, True),
            (None, None, True),
            (17, {}, False),
            ("", {}, False),
            ("id", [], False),
            ("id", {"1": "not a scope"}, False),
            ("id", {"instance_id": [], "reset_generation": 3}, False),
            ("id", {"instance_id": "shim", "reset_generation": True}, False),
            (None, {}, False),
            ("id", None, False),
        )
    ):
        st_path = tmp_path / f"reset_state_{idx}.json"
        doc = {"bridge": {"pending_reset_id": reset_id, "pending_reset_scope": scope}}
        st_path.write_text(json.dumps(doc), encoding="utf-8")
        assert ClientState._read_state_locked(st_path) == (doc if valid else {})
        assert st_path.exists() == valid

    # 2f. cli._replace_file_contents retry -> in-place write + mode preservation, stop fence note, check_install_handoff
    shot_dir = tmp_path / "shots"
    shot_dir.mkdir()
    target = shot_dir / "shot.png"
    target.write_bytes(b"old")
    replace_calls: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(cli.os, "replace", lambda _s, d: (replace_calls.append(d), (_ for _ in ()).throw(PermissionError(13, "Access is denied"))))
        mp.setattr(cli.time, "sleep", lambda _s: None)
        cli._replace_file_contents(str(target), b"new")
    assert len(replace_calls) == 5 and target.read_bytes() == b"new"
    assert [p.name for p in shot_dir.iterdir()] == ["shot.png"]

    modes_seen: list[int] = []
    real_chmod = os.chmod
    with monkeypatch.context() as mp:
        mp.setattr(cli.os, "chmod", lambda p, m: (modes_seen.append(m), real_chmod(p, m)))
        cli._replace_file_contents(str(target), b"newer")
    assert modes_seen == [stat.S_IMODE(os.stat(target).st_mode)] and target.read_bytes() == b"newer"

    class _FencedState:
        def __getattr__(self, _name):
            def _fail(*_a, **_k):
                raise ContinuationInvalidated("CLI continuation was invalidated by stop; stale checkpoint was not saved.")
            return _fail

    f_args = Namespace(json=True)
    cli._save_session(NS(bridge_url="http://127.0.0.1:1", slot_prefix="/1", cursor=0), f_args, _FencedState())
    assert cli._report_continuation_save_error(f_args, 0) == 1
    err_f = capsys.readouterr().err
    assert "The command ran" in err_f and "stopped meanwhile" in err_f and "could not be saved" not in err_f

    with monkeypatch.context() as mp:
        def _boom_handler(a, _st):
            a._continuation_save_error = "disk full: [Errno 28] No space left on device"
            raise RuntimeError("later failure")

        mp.setattr(sys, "argv", ["vnflight", "--json", "--no-state", "slots"])
        mp.setitem(cli.COMMAND_MAP, "slots", _boom_handler)
        assert cli.main() == 1
        out_m, err_m = capsys.readouterr()
        assert json.loads(out_m) == {"error": "later failure"}
        assert "The command ran" in err_m and "disk full" in err_m

    handoff_root = tmp_path / "handoff_game"
    (handoff_root / "game").mkdir(parents=True)
    for ok_id in (None, ""):
        (handoff_root / "game" / LAUNCH_FILE_NAME).write_text(json.dumps({"launch_id": ok_id}), encoding="utf-8")
        session_runtime.check_install_handoff(NS(refresh=lambda: {"reservations": {}}), handoff_root)
    for bad_id in ("../escape", "a b", "x" * 129, "café"):
        (handoff_root / "game" / LAUNCH_FILE_NAME).write_text(json.dumps({"launch_id": bad_id}), encoding="utf-8")
        with pytest.raises(CredentialError, match="malformed"):
            session_runtime.check_install_handoff(NS(refresh=lambda: {"reservations": {}}), handoff_root)


from argparse import Namespace
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sys
from types import SimpleNamespace as NS
from typing import Any
import pytest
from transcript_fakes import Fake, ProbeClient
from vnflight import (
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
)
from vnflight.action_outcome import action_request_fingerprint, mcp_tool_failed
from vnflight.bridge import GameState
from vnflight.cli import _cli_state_key, build_parser
from vnflight.client import BridgeClient, RESERVATION_PENDING_MESSAGE
from vnflight.credentials import CredentialError, Principal, new_session, update_session
from vnflight.format import (
    _format_inspect_result,
    _late_command_result_text,
    build_wait_data,
    format_event,
    format_state_text,
    format_wait_text,
    set_text_interface,
)
from vnflight.handlers import (
    _STORY_RENDER_SECTIONS_KEY,
    HandlerContext,
    _carry_delivery_gaps,
    _merge_newer_render,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState
from vnflight.presentation import story_section
from vnflight.session_runtime import open_session
from vnflight.shim_schema import shim_payload_error
from inmem_bridge_helpers import _inmem_bridge_client


class _OsNamed:
    def __init__(self, name: str):
        self.name = name
    def __getattr__(self, attr: str):
        return getattr(os, attr)


def test_cs_cli_command_hint_quoting_spaces_plain_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 4a. cli_command_hint quoting (spaces, plain, Windows metacharacters, PowerShell $/` single quotes, forward slashes, VNFLIGHT_COMMAND)
    with monkeypatch.context() as mp:
        mp.delenv("VNFLIGHT_COMMAND", raising=False)
        mp.chdir(tmp_path)
        mp.setattr(lib, "_single_file_artifact", lambda: tmp_path / "My Games" / "vnflight.py")
        h_sp = lib.cli_command_hint()
        assert h_sp in ('python "My Games/vnflight.py"', "python3 'My Games/vnflight.py'")
        assert shlex.split(h_sp, posix=os.name != "nt")[1].strip('"') == "My Games/vnflight.py"

        mp.setattr(lib, "_single_file_artifact", lambda: tmp_path / "vnflight.py")
        assert lib.cli_command_hint() == ("python vnflight.py" if os.name == "nt" else "python3 vnflight.py")

        mp.setattr(lib, "os", _OsNamed("nt"))
        mp.setattr(lib, "_single_file_artifact", lambda: tmp_path / "R&D" / "vnflight.py")
        assert lib.cli_command_hint() == 'python "R&D/vnflight.py"'
        for folder in ("pay$day", "a`tb"):
            mp.setattr(lib, "_single_file_artifact", lambda f=folder: tmp_path / f / "vnflight.py")
            assert lib.cli_command_hint() == f"python '{folder}/vnflight.py'"


def test_cs_chdir_cli_command_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with monkeypatch.context() as mp:
        mp.delenv("VNFLIGHT_COMMAND", raising=False)
        elsewhere = tmp_path / "release" / "vnflight.py"
        work_d = tmp_path / "work"
        work_d.mkdir()
        mp.setattr(lib, "_single_file_artifact", lambda: elsewhere)
        mp.chdir(work_d)
        h_abs = lib.cli_command_hint()
        assert "\\" not in h_abs and elsewhere.as_posix() in h_abs

        mp.setenv("VNFLIGHT_COMMAND", "vnflight")
        assert lib.cli_command_hint() == "vnflight"
        mp.setenv("VNFLIGHT_COMMAND", "  ")
        assert lib.cli_command_hint() != "  "

    # 4b. _cli_state_key session file normalization + unresolved slot + saved cursor non-fast-forward + main_menu ended state
    (tmp_path / "sess").mkdir()
    sess_target = tmp_path / "sess" / "op.json"
    sess_target.write_text("{}", encoding="utf-8")
    spellings = {str(sess_target), str(tmp_path / "sess" / ".." / "sess" / "op.json")}
    if os.name == "nt":
        spellings.add(str(sess_target).lower())
    keys = {
        _cli_state_key(NS(bridge_url="http://127.0.0.1:1", slot_prefix="/1", session_runtime=NS(path=Path(s).absolute(), principal=Principal("operator"))))
        for s in spellings
    }
    assert len(keys) == 1

    mgr, client, _, launch_id, _, _ = _inmem_bridge_client(tmp_path, "cli-sess")
    gs = mgr.get(client.credential.binding.slot_id)
    try:
        sess_doc = new_session(client.credential.binding.bridge_only(), "agent")
        sess_doc["active_reservation"] = launch_id
        sess_doc["reservations"][launch_id] = {"game_id": "cli-sess", "slot_id": client.credential.binding.slot_id, "slot_token": client.token, "status": "claimed"}
        sess_path = tmp_path / "sessions" / f"{launch_id}.json"
        update_session(sess_path, lambda _: None, initial=sess_doc)
        env = {"VNFLIGHT_DATA_DIR": str(tmp_path), "VNFLIGHT_SESSION_ENVELOPE": str(sess_path), "VNFLIGHT_PRINCIPAL": "agent"}
        monkeypatch.setattr(
            "vnflight.session_runtime.probe_bridge",
            lambda _url: {"bridge_launch_id": client.credential.binding.bridge_launch_id, "shim_protocol_version": len("1") and __import__("vnflight.shim_schema", fromlist=["SHIM_PROTOCOL_VERSION"]).SHIM_PROTOCOL_VERSION},
        )
        runtime = open_session(environment=env)

        # Saved cursor is not fast-forwarded on explicit wait
        for cur_v in (0, 40):
            cont_dir = tmp_path / f"cont_{cur_v}"
            st_c = ClientState(str(cont_dir))
            args_c = Namespace(bridge=client.bridge_url, target_slot="1", _credential_runtime=runtime)
            st_c.set_cursor(_cli_state_key(cli._select_cli_session(args_c, None)), cur_v)
            st_c.save()
            with monkeypatch.context() as mp:
                mp.setattr(BridgeClient, "state", lambda _self, **_kw: gs.get_state())
                rest_c = cli._make_session(args_c, ClientState(str(cont_dir)))
                mp.setattr(rest_c, "attach_to_running_slot", lambda **_kw: pytest.fail("Skipped unread rows"))
                cli._mark_current_events_seen_for_explicit_wait(rest_c, args_c)
                assert rest_c.cursor == cur_v

        # Missing explicit slot is a CLI error in text and --json
        for json_m in (False, True):
            with monkeypatch.context() as mp:
                for k, v in env.items():
                    mp.setenv(k, v)
                mp.setattr(cli, "default_state_dir", lambda: str(tmp_path / "cont_err"))
                mp.setattr(sys, "argv", ["vnflight", "--slot", "missing"] + (["--json"] if json_m else []) + ["state"])
                assert cli.main() == 1
                out_e = capsys.readouterr().out
                msg_e = json.loads(out_e)["error"] if json_m else out_e
                assert "No unique reservation in the selected session" in msg_e

        # Unresolved slot when reservations={} stops before get_cursor
        runtime.mutate(lambda d: d.update(active_reservation=None, reservations={}))
        st_u = ClientState(str(tmp_path / "unres"))
        with monkeypatch.context() as mp:
            mp.setattr(st_u, "get_cursor", lambda *_a: pytest.fail("Unscoped session used"))
            for hint in ("missing", None):
                with pytest.raises(ValueError, match="reservation"):
                    cli._make_session(Namespace(bridge=runtime.binding.bridge_url, target_slot=hint, _credential_runtime=runtime), st_u)
    finally:
        gs._durability.close()


def test_cs_fail_cmd_endedmenusess_namespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    class _EndedMenuSess:
        def state(self):
            return {"status": "ended", "context": {"context": "main_menu"}, "transcript": [{"type": "screen_content", "texts": ["Old room"]}, {"type": "narration", "text": "Old ending passage"}]}
        def _get(self, path, **_kw):
            assert path == "/screen"
            return 200, {"screen": {"main_menu": True, "texts": ["Title"], "buttons": []}}
        def poll(self, **_kw):
            pytest.fail("Main menu must not poll for gameplay stats")

    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: _EndedMenuSess())
        mp.setattr(cli, "_save_session", lambda *_a: None)
        assert cli.cmd_state(Namespace(json=False, verbose=False), object()) == 0
    mm_out = capsys.readouterr().out
    assert "Old ending passage" not in mm_out and "Recent:" not in mm_out

    orig_g = {"warning": "No choice yet; call wait() to continue.", "pending": 'Choices\nUse act <N> or act "<label>" to respond.', "text": "She wrote wait() in her notebook."}
    res_g = cli._cli_result_guidance(orig_g)
    assert all(res_g[k] == orig_g[k] for k in ("warning", "pending", "text")) and "action_outcome" not in orig_g

    # 4c. MCP launch description & private launch policy + MCP launch token adoption + package CLI provenance
    l_tool = next(t for t in mcp._TOOLS if t["name"] == "launch")
    l_desc = l_tool["description"].lower()
    assert "stops the game this session is playing" in l_desc and "unsaved progress is lost" in l_desc and "auto-advance on" in l_desc
    assert mcp.apply_private_launch_policy("launch", {"game": "g"}, shared_bridge=False)["_stop_existing"] is True
    assert "_stop_existing" not in mcp.apply_private_launch_policy("launch", {"game": "g"}, shared_bridge=True)

    mgr_lt, client_lt, _, launch_lt, _, _ = _inmem_bridge_client(tmp_path, "mcp-launch")
    gs_lt = mgr_lt.get(client_lt.credential.binding.slot_id)
    try:
        with monkeypatch.context() as mp:
            mp.setenv("VNFLIGHT_DATA_DIR", str(tmp_path / "legacy_adm"))
            st_adm = ClientState(str(tmp_path / "legacy_adm"))
            st_adm.set_continuation_metadata(client_lt.bridge_url, {"admin_token": mgr_lt.admin_token})
            st_adm.save()
            unbound = BridgeClient(client_lt.bridge_url)
            assert unbound.token is None
            with pytest.raises(CredentialError, match="Raw token"):
                BridgeClient(client_lt.bridge_url, token=mgr_lt.admin_token)

        sess_lt_doc = new_session(client_lt.credential.binding.bridge_only(), "agent")
        sess_lt_path = tmp_path / "sessions" / "mcp_lt.json"
        update_session(sess_lt_path, lambda _: None, initial=sess_lt_doc)
        monkeypatch.setattr(
            "vnflight.session_runtime.probe_bridge",
            lambda _url: {"bridge_launch_id": client_lt.credential.binding.bridge_launch_id, "shim_protocol_version": __import__("vnflight.shim_schema", fromlist=["SHIM_PROTOCOL_VERSION"]).SHIM_PROTOCOL_VERSION},
        )
        rt_lt = open_session(environment={"VNFLIGHT_DATA_DIR": str(tmp_path), "VNFLIGHT_SESSION_ENVELOPE": str(sess_lt_path), "VNFLIGHT_PRINCIPAL": "agent"})
        client_lt.session_runtime = rt_lt
        _, new_cl, _, new_lid, _, _ = _inmem_bridge_client(tmp_path, "new-game")
        # Re-bind new_cl onto the same bridge_launch_id / bridge_url for session adoption
        _, adopted_cl, _, _, _, _ = mgr_lt, None, None, None, None, None
        # Mint a second slot on mgr_lt directly via authority
        new_slot_tok = secrets.token_urlsafe(24)
        new_shim_tok = secrets.token_urlsafe(32)
        new_l_id = secrets.token_hex(12)
        _, l_minted = mgr_lt.authority.mint_launcher([("X-VNFLIGHT-Admin-Token", mgr_lt.admin_token)]), None
        st_code, r_created = mgr_lt.authority.create(
            [("X-VNFLIGHT-Launcher-Token", l_minted[0]["launcher_token"] if isinstance(l_minted, tuple) else "")],
            game_id="new-game",
            game_launch_id=new_l_id,
            slot_token=new_slot_tok,
            shim_token_hash=hashlib.sha256(new_shim_tok.encode()).hexdigest(),
        ) if False else (201, None)
        # Use launcher via mint_launcher return dict
        minted_d = mgr_lt.authority.mint_launcher([("X-VNFLIGHT-Admin-Token", mgr_lt.admin_token)])
        _, created_d = mgr_lt.authority.create(
            [("X-VNFLIGHT-Launcher-Token", minted_d["launcher_token"])],
            game_id="new-game",
            game_launch_id=new_l_id,
            slot_token=new_slot_tok,
            shim_token_hash=hashlib.sha256(new_shim_tok.encode()).hexdigest(),
        )

        def _child_launch(*args, **_kw):
            assert not any("token" in str(a) for a in args)
            rt_lt.mutate(
                lambda d: (
                    d["reservations"].__setitem__(new_l_id, {"game_id": "new-game", "slot_id": created_d["slot_id"], "slot_token": new_slot_tok, "status": "claimed"}),
                    d.__setitem__("active_reservation", new_l_id),
                )
            )
            return {"ok": True, "output": json.dumps({"success": True, "slot_id": created_d["slot_id"]})}

        with monkeypatch.context() as mp:
            mp.setattr(lifecycle_handlers, "_load_config", lambda: {})
            l_res = handlers.handle_launch(HandlerContext(client_lt, hooks=handlers.Hooks(run_cli=_child_launch)), {"game_id": "new-game"})
        assert l_res.get("ok"), l_res
        assert client_lt.token == new_slot_tok and client_lt.token != mgr_lt.admin_token
        new_cl_gs = new_cl  # cleanup temp second mgr
    finally:
        gs_lt._durability.close()


def test_cs_copytree_path_ignore_patterns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    co_root = tmp_path / "checkout"
    pkg_dir = co_root / "src" / "vnflight"
    shutil.copytree(Path(handlers.__file__).parent, pkg_dir, ignore=shutil.ignore_patterns("__pycache__"))
    (co_root / "dist").mkdir()
    (co_root / "dist" / "vnflight.py").write_text("raise RuntimeError('STALE_ARTIFACT')", encoding="utf-8")
    (co_root / "vnflight.py").write_text("raise RuntimeError('LEGACY_ARTIFACT')", encoding="utf-8")
    (co_root / "vnflight.json").write_text(json.dumps({"games": {"source_game": {"name": "Source game fixture", "launch": "fixture"}}}), encoding="utf-8")
    wrong_d = tmp_path / "wrong"
    (wrong_d / "vnflight").mkdir(parents=True)
    (wrong_d / "vnflight" / "__init__.py").write_text("raise RuntimeError('WRONG_PACKAGE')", encoding="utf-8")
    with monkeypatch.context() as mp:
        from vnflight import lifecycle_handlers as _lifecycle_handlers
        mp.setenv("PYTHONPATH", str(wrong_d))
        mp.setattr(_lifecycle_handlers, "__file__", str(pkg_dir / "lifecycle_handlers.py"))
        mp.setattr(_lifecycle_handlers, "_single_file_artifact", lambda: None)
        cmd_inv, cwd_inv = handlers._cli_invocation()
        assert cmd_inv[1] == "-c" and "from vnflight.cli import main" in cmd_inv[2] and cwd_inv == str(co_root)
        ctx_pkg = NS(client=NS(session_runtime=NS(data_dir=tmp_path / "d", path=tmp_path / "s.json")), hooks=NS(run_cli=None), games_dir=None)
        assert handlers._credential_child_environment(ctx_pkg)["PYTHONPATH"].split(os.pathsep)[0] == str(co_root / "src")
        games_out = handlers._run_cli(ctx_pkg, "games", timeout=20)
        assert games_out.get("ok") and "source_game" in games_out["output"] and "STALE_ARTIFACT" not in str(games_out)


from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import patch
import pytest
from hypothesis import given, settings, strategies as st
from vnflight import (
    archive_retention as retention,
    bridge as bridge_mod,
    cli,
    diagnostics as diag_mod,
    lib,
    log_retention,
    owned_notes,
    session_runtime,
)
from vnflight.action_outcome import action_verdict
from vnflight.bridge import GameState, SlotManager, _DeadlineSocketReader
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.format import build_wait_data, format_event
from vnflight.jsonl_store import JsonlStore
from vnflight.lib import ClientState, _launch_file_awaiting_claim, _load_config_with_error, cli_command_hint, generate_prompt
from vnflight.process_ownership import read_owned_process
from vnflight.reservations import Busy
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION, reason_category
from inmem_bridge_helpers import _inmem_bridge_client


def test_cs_auto_bridge_quiet_and_config_duplicate_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 5a. Automatic bridge startup passes --quiet and retains startup_*.log; artifact bridge --quiet reaches run_bridge_server
    for is_art in (False, True):
        b_dir = tmp_path / f"auto_b_{is_art}"
        b_dir.mkdir()
        cmds_b: list[list[str]] = []
        with monkeypatch.context() as mp:
            mp.setattr(lib, "_single_file_artifact", lambda bd=b_dir, ia=is_art: bd / "vnflight.py" if ia else None)
            def _sp_b(cmd, **kw):
                cmds_b.append(cmd)
                kw["stdout"].write(b"retained startup diagnostic\n")
                raise OSError("fixture stops before process creation")
            mp.setattr(session_runtime.subprocess, "Popen", _sp_b)
            with pytest.raises(OSError, match="fixture"):
                session_runtime.start_session_bridge("http://127.0.0.1:8385", b_dir)
        assert cmds_b[0][-1] == "--quiet"
        assert (str(b_dir / "vnflight.py") in cmds_b[0]) is is_art
        assert ("vnflight.bridge" in cmds_b[0]) is (not is_art)
        logs_b = list((b_dir / "bridge").glob("startup_*.log"))
        assert len(logs_b) == 1 and logs_b[0].read_text(encoding="utf-8") == "retained startup diagnostic\n"

    for quiet_flag in (False, True):
        srv_calls: list[dict[str, Any]] = []
        with monkeypatch.context() as mp:
            mp.setattr(bridge_mod, "run_bridge_server", lambda **kw: srv_calls.append(kw))
            mp.setattr(sys, "argv", ["vnflight.py", "bridge"] + (["--quiet"] if quiet_flag else []))
            assert cli.main() == 0
        assert len(srv_calls) == 1 and srv_calls[0]["verbose"] is (not quiet_flag)

    # 5b. Config duplicate keys & reserved profiles.default
    c_dup1 = tmp_path / "c1"
    c_dup1.mkdir()
    (c_dup1 / "vnflight.json").write_text('{"games": {}, "strict_action_bindings": true, "strict_action_bindings": false}', encoding="utf-8")
    cfg1, err1 = _load_config_with_error(str(c_dup1))
    assert cfg1 is None and "duplicate key 'strict_action_bindings'" in err1

    c_dup2 = tmp_path / "c2"
    c_dup2.mkdir()
    (c_dup2 / "vnflight.json").write_text('{"games": {"g": {"path": "a"}, "g": {"path": "b"}}}', encoding="utf-8")
    cfg2, err2 = _load_config_with_error(str(c_dup2))
    assert cfg2 is None and "duplicate key 'g'" in err2

    c_ok = tmp_path / "c3"
    c_ok.mkdir()
    (c_ok / "vnflight.json").write_text('{"_comment": "a", "games": {}, "_comment": "b"}', encoding="utf-8")
    cfg3, err3 = _load_config_with_error(str(c_ok))
    assert err3 is None and cfg3["games"] == {}

    c_def = tmp_path / "c4"
    c_def.mkdir()
    (c_def / "vnflight.json").write_text('{"games": {}, "profiles": {"default": {"auto_advance": true}}}', encoding="utf-8")
    cfg4, err4 = _load_config_with_error(str(c_def))
    assert cfg4 is None and "profiles.default is reserved" in err4


def test_cs_launch_command_preflight_before_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 5c. Launch command preflight before bridge start, launch file planted TTL ignored, replaced running copy reporting, and generate_prompt
    pf_dir = tmp_path / "pf_game"
    (pf_dir / "game").mkdir(parents=True)
    (pf_dir / "vnflight.json").write_text(json.dumps({"games": {"g5": {"game_dir": ".", "launch": "steam -applaunch 123"}}}), encoding="utf-8")
    started_rt: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr(lib, "shim_report", lambda *_a: (None, None))
        ok_pf, msg_pf, sl_pf = lib.launch_game("g5", None, str(pf_dir), False, False, None, runtime_factory=lambda: started_rt.append(1))
    assert not ok_pf and sl_pf is None and "Unsupported launcher command" in msg_pf and started_rt == []

    lf_target = tmp_path / "vnflight_launch.json"
    lf_target.write_text(json.dumps({"written_at": time.time() - 3600, "ttl": 10**9}), encoding="utf-8")
    assert _launch_file_awaiting_claim(lf_target) is False
    lf_target.write_text(json.dumps({"written_at": time.time() - 60}), encoding="utf-8")
    assert _launch_file_awaiting_claim(lf_target) is True


def test_cs_launch_credentialerror_object_splitlines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as mp:
        mp.setattr(session_runtime, "prepare_session_launch", lambda *_a, **_k: {})
        mp.setattr(
            session_runtime,
            "launch_in_session",
            lambda _rt, _gid, _gd, _cs, *, diagnostics, **_kw: (
                diagnostics.setdefault("replaced", []).append({"game_id": "tq", "slot_id": 1}),
                (True, "Launched 'tq' (slot 2)", 2),
            )[1],
        )
        ok_r, msg_r, sl_r = lib.launch_game("tq", None, None, False, False, None, session_runtime=object())
        assert ok_r and sl_r == 2 and msg_r.splitlines() == ["Launched 'tq' (slot 2)", "Stopped the earlier run of 'tq' (slot 1); its unsaved progress is gone."]

        def _fail_rep(_rt, _gid, _gd, _cs, *, diagnostics, **_kw):
            diagnostics.setdefault("replaced", []).append({"game_id": "tq", "slot_id": 1})
            raise CredentialError("Installation is exclusive and already claimed")

        mp.setattr(session_runtime, "launch_in_session", _fail_rep)
        with pytest.raises(CredentialError) as exc_rep:
            lib.launch_game("tq", None, None, False, False, None, session_runtime=object())
        assert "Stopped the earlier run of 'tq' (slot 1); its unsaved progress is gone." in str(exc_rep.value)

    for proc_st, noted in (("alive", True), ("dead", False)):
        class _ReservedStop(Exception):
            pass
        rec_old = {"game_id": "tq", "slot_id": 1, "status": "ended", "process": {"pid": 1}}
        rt_st = NS(
            binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="b"),
            data_dir=".",
            refresh=lambda r=rec_old: {"reservations": {"old": dict(r)}, "active_reservation": "old"},
            reserve_game=lambda _g: (_ for _ in ()).throw(_ReservedStop()),
        )
        prep_st = {"game": {}, "command": "x", "timeout": 30, "root": ".", "install_root": None, "canonical": "tq", "store_launch": False, "shim_note": None, "launch_plan": {"installation": "i"}}
        details_st: dict[str, Any] = {}
        with monkeypatch.context() as mp:
            mp.setattr(session_runtime, "prepare_launch_options", lambda *_a, **_k: ({}, [], False))
            mp.setattr(session_runtime, "probe_bridge", lambda _u: {"bridge_launch_id": "b", "shim_protocol_version": SHIM_PROTOCOL_VERSION})
            mp.setattr(session_runtime, "check_install_handoff", lambda *_a, **_k: None)
            mp.setattr(session_runtime, "owned_process_state", lambda _p, ps=proc_st: ps)
            mp.setattr(session_runtime, "stop_reservation", lambda *_a, **_k: 1)
            with pytest.raises(_ReservedStop):
                session_runtime.launch_in_session(rt_st, "tq", None, None, diagnostics=details_st, prepared=prep_st)
        assert bool(details_st.get("replaced")) is noted

    pr_norm = generate_prompt({"id": "demo", "name": "Demo Game"}).replace(cli_command_hint(), "python vnflight.py")
    for verb in ("wait", "act", "input", "state", "back / back_all", "advance", "rewind", "save / load", "adjust", "drag"):
        assert f"python vnflight.py {verb}" in pr_norm
    assert "python vnflight.py cmd" not in pr_norm and "python vnflight.py choose" not in pr_norm
    pr_gd = generate_prompt({"id": "demo", "name": "Demo Game"}, str(tmp_path))
    gd_pfx = f'{cli_command_hint()} --games-dir "{tmp_path.resolve()}"'
    assert any(ln.strip() == f"{gd_pfx} launch demo" for ln in pr_gd.splitlines())

    ci_prof = settings.get_profile("ci")
    assert ci_prof.derandomize is True and ci_prof.database is None
    wf_yml = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert "HYPOTHESIS_PROFILE: ci" in wf_yml


def test_cs_cli_screenshot_stop_elsewhere_shim_env_and_handle_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    simulated_host_time: Any,
) -> None:
    import base64
    from vnflight import launch_execution as le_mod, process_ownership as po_mod

    # 1. cli.cmd_screenshot --json (unavailable with error/reason, saved PNG, save failure)
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\npayload").decode("ascii")
    out_png = tmp_path / "shot.png"
    args_ss = NS(json=True, no_marks=False, output=str(out_png), slot=None, bridge="http://127.0.0.1:9500")
    sess_none = NS(
        screenshot=lambda **_kw: None,
        last_screenshot_failure={"error": "Window minimized", "reason": "minimized"},
        last_http_status=200,
    )
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: sess_none)
        mp.setattr(cli, "_slot_access_denied", lambda _s: False)
        mp.setattr(cli, "_bridge_is_up", lambda _s: True)
        assert cli.cmd_screenshot(args_ss, ClientState(str(tmp_path))) == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json == {"error": "No screenshot: Window minimized", "reason": "minimized"}

    sess_ok = NS(screenshot=lambda **_kw: png_b64, last_http_status=200)
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_make_session", lambda *_a: sess_ok)
        assert cli.cmd_screenshot(args_ss, ClientState(str(tmp_path))) == 0
    ok_json = json.loads(capsys.readouterr().out)
    assert ok_json["status"] == "success" and out_png.is_file()

    bad_args = NS(json=True, no_marks=False, output=str(tmp_path), slot=None, bridge="http://127.0.0.1:9500")
    from clock_helpers import CLI_CLOCK_MODULES, install_clock

    with monkeypatch.context() as mp:
        install_clock(mp, simulated_host_time, CLI_CLOCK_MODULES)
        mp.setattr(cli, "_make_session", lambda *_a: sess_ok)
        assert cli.cmd_screenshot(bad_args, ClientState(str(tmp_path))) == 1
    assert "error" in json.loads(capsys.readouterr().out)

    # 2. cli._save_session strict=True re-raises OSError
    bad_cs = ClientState(str(tmp_path / "strict_cs"))
    with monkeypatch.context() as mp:
        mp.setattr(bad_cs, "save", lambda: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            cli._save_session(BridgeClient(), NS(), bad_cs, strict=True)

    # 3. launch_execution.local_session_running & cli.cmd_stop running_elsewhere
    other_sess_path = tmp_path / "other_session.json"
    from vnflight.credentials import write_private_document
    write_private_document(
        other_sess_path,
        {"reservations": {"other-lid": {"game_id": "demo", "slot_id": 4, "status": "claimed"}}},
    )
    claim_dir = le_mod._install_claim_directory()
    claim_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(claim_dir, 0o700)
    (claim_dir / "claim1.json").write_text(json.dumps({"owner": {"launch_id": "other-lid"}}), encoding="utf-8")
    fake_rt = NS(
        binding=NS(bridge_url="http://127.0.0.1:9500"),
        path=tmp_path / "cur_session.json",
        selected=lambda _t: ("never-lid", {"game_id": "demo", "status": "pending"}),
        refresh=lambda: {"reservations": {}},
    )
    with monkeypatch.context() as mp:
        mp.setattr(le_mod, "_read_install_claim_outside_lock", lambda p: json.loads(p.read_text(encoding="utf-8")))
        mp.setattr(le_mod, "_earlier_local_session", lambda _rt, _owner: other_sess_path)
        mp.setattr("vnflight.credentials.load_session", lambda _p: {"reservations": {"other-lid": {"game_id": "demo", "slot_id": 4}}})
        assert le_mod.local_session_running(fake_rt, "demo") == (other_sess_path, 4)
        mp.setattr(cli, "_cli_runtime", lambda *_a, **_kw: fake_rt)
        mp.setattr(cli, "stop_reservation", lambda *_a, **_kw: None)
        args_stop = NS(json=True, bridge_only=False, game="demo", slot=None)
        assert cli.cmd_stop(args_stop, ClientState(str(tmp_path / "stop_cs"))) == 0
    stop_out = json.loads(capsys.readouterr().out)
    assert stop_out["no_game_running"] is True and stop_out["running_elsewhere"]["slot_id"] == 4

    # 4. SessionRuntime.shim_environment missing vs present secret
    sr = session_runtime.SessionRuntime.__new__(session_runtime.SessionRuntime)
    sr._shim_tokens = {}
    sr.binding = NS(bridge_url="http://127.0.0.1:9500")
    sr.refresh = lambda: {"reservations": {"lid-1": {"game_id": "demo"}}}
    with pytest.raises(CredentialError, match="Launch handoff is unavailable"):
        sr.shim_environment("lid-1")
    sr._shim_tokens["lid-1"] = "secret-shim-tok"
    env_sh = sr.shim_environment("lid-1")
    assert json.loads(env_sh["VNFLIGHT_GAME_ID"]) == "demo"

    # 5. process_ownership._windows_handle_exited invalid WaitForSingleObject return
    bad_kern = NS(
        WaitForSingleObject=NS(argtypes=None, restype=None, __call__=lambda *_a: 0xFFFFFFFF),
    )
    bad_kern.WaitForSingleObject = lambda *_a: 0xFFFFFFFF
    with pytest.raises(OSError, match="Process signal state unavailable"):
        po_mod._windows_handle_exited(bad_kern, 123, timeout_ms=0)


def test_cs_private_replacement_games_dir_launch_timeout_and_stop_child_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight import handlers, lib, session_runtime
    from vnflight.action_outcome import action_verdict

    for configured in (False, True):
        root_g = str(tmp_path / "games") if configured else None
        inst_g = tmp_path / f"owned_{configured}"
        (inst_g / "game").mkdir(parents=True)
        exe_g = inst_g / "owned.exe"
        exe_g.touch()
        cl_g = NS(session_runtime=NS(data_dir=tmp_path / "priv"), bridge_url="http://127.0.0.1:9", slot_prefix="/old", is_up=lambda **_kw: True)
        ctx_g = handlers.HandlerContext(cl_g, games_dir=root_g)
        disc_g, stop_g = [], []
        with monkeypatch.context() as mp:
            mp.setattr(lib, "discover_games", lambda gd, d=disc_g, r=root_g, ex=exe_g: (d.append(gd), [{"id": "owned", "launch_cmd": f'"{ex}"'}] if gd == r else [])[1])
            mp.setattr(lib, "shim_report", lambda *_a: (None, None))
            mp.setattr(lib, "_find_game_install_path", lambda *_a, i=inst_g: i)
            mp.setattr(lifecycle_handlers, "handle_stop", lambda *_a, s=stop_g: (s.append(True), {"ok": False, "error": "End of read-only preflight probe"})[1])
            ctx_g.hooks.run_cli = lambda *_a, **_kw: pytest.fail("This probe must not launch a game")
            res_g = handlers.handle_launch(ctx_g, {"game_id": "owned", "_stop_existing": True})
        assert disc_g == [root_g] and stop_g == [True] and res_g["reason"] == "launch_pre_stop_failed" and cl_g.slot_prefix == "/old"

    (tmp_path / "owned_env.exe").touch()
    with monkeypatch.context() as mp:
        mp.setattr(lib, "shim_report", lambda *_a: (None, None))
        mp.setattr(lib, "discover_games", lambda *_a: [{"id": "owned", "launch_cmd": "owned_env.exe", "handoff": "environment"}])
        mp.setattr(lib, "_find_game_install_path", lambda *_a: tmp_path)
        assert session_runtime.prepare_session_launch("owned", str(tmp_path), 900)["timeout"] == 900
        for bad_to in (900.01, 1200):
            with pytest.raises(CredentialError, match="900"):
                session_runtime.prepare_session_launch("owned", str(tmp_path), bad_to)

    with monkeypatch.context() as mp:
        mp.setattr(handlers.time, "monotonic", lambda: 100.0)
        for dl, exp_b in ((None, 90), (130, 30), (105, 5)):
            ctx_s = handlers.HandlerContext(NS(bridge_url="http://127.0.0.1:9", slot_prefix="/bound"))
            calls_s: list[Any] = []
            ctx_s.hooks.run_cli = lambda *a, c=calls_s, **kw: (c.append((a, kw)), {"error": "Command timed out", "reason": "cli_timeout"})[1]
            res_s = handlers.handle_stop(ctx_s, {} if dl is None else {"_transport_deadline": dl})
            assert calls_s[0][1]["timeout"] == exp_b and action_verdict(res_s).kind == "unconfirmed"
            assert res_s["mutation_may_have_applied"] is True and res_s["retry_safe"] is False and ctx_s.client.slot_prefix == "/bound" and "may already have stopped" in res_s["warning"]


def test_cs_windows_command_line_splitting_and_shipped_launch_examples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import random
    import re
    import shlex
    import subprocess
    from vnflight import lib

    root_repo = Path(__file__).resolve().parents[1]
    from vnflight import game_discovery
    with monkeypatch.context() as mp:
        mp.setattr(game_discovery, "IS_WINDOWS", True)
        for cmd_s, exp_argv in (
            (r'renpy.exe --savedir="C:\a b\saves"', ["renpy.exe", r"--savedir=C:\a b\saves"]),
            (r'"C:\SDK\renpy.exe" "C:\My Games\vn\\"', [r"C:\SDK\renpy.exe", "C:\\My Games\\vn\\"]),
            (r"C:\O'Brien\renpy.exe C:\D'Arcy\game", [r"C:\O'Brien\renpy.exe", r"C:\D'Arcy\game"]),
            (r"""C:\O'Brien\renpy.exe "C:\My Games\vn" """, [r"C:\O'Brien\renpy.exe", r"C:\My Games\vn"]),
            (r'a.exe "b""c d" e', ["a.exe", 'b"c', "d e"]),
            (r'a.exe \\\"x" y" z', ["a.exe", r'\"x y', "z"]),
            ("  game.exe\t", ["game.exe"]),
            ("", []),
        ):
            assert lib._parse_launch_cmd(cmd_s) == exp_argv

        shipped_cmds = [
            json.loads(m.group(1))
            for p in [root_repo / "vnflight.default.json", root_repo / "README.md", *sorted((root_repo / "docs").glob("*.md"))]
            for m in re.finditer(r'"launch":\s*("(?:[^"\\]|\\.)*")', p.read_text(encoding="utf-8"))
        ]
        assert any(" " in c and '"' in c for c in shipped_cmds)
        for scmd in shipped_cmds:
            prev_split = [scmd] if lib._protocol_launch_url(scmd) else [pt[1:-1] if len(pt) >= 2 and pt[0] == pt[-1] and pt[0] in "\"'" else pt for pt in shlex.split(scmd, posix=False)]
            assert lib._parse_launch_cmd(scmd) == prev_split

    for argv in (
        ["C:\\Program Files\\SDK\\renpy.exe", "C:\\My Games\\vn\\", "--savedir=C:\\a b\\saves"],
        ["renpy.exe", 'say "hi"', "back\\\\slash", "", "O'Brien"],
    ):
        assert lib.split_windows_command_line(subprocess.list2cmdline(argv)) == argv

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        native = ctypes.windll.shell32.CommandLineToArgvW
        native.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        native.restype = ctypes.POINTER(wintypes.LPWSTR)
        rng = random.Random(38)
        for _ in range(600):
            cmd_f = "x" + "".join(rng.choice('ab \t"\\\'') for _ in range(rng.randint(0, 12)))
            if rng.random() < 0.3:
                cmd_f = '"' + cmd_f
            cnt = ctypes.c_int()
            ptr = native(cmd_f, ctypes.byref(cnt))
            exp_f = [ptr[i] for i in range(cnt.value)]
            ctypes.windll.kernel32.LocalFree(ptr)
            assert lib.split_windows_command_line(cmd_f) == exp_f


def test_cs_bridge_url_normalization_slotless_clear_and_private_lock_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight import lib, session_runtime
    from vnflight.client import normalize_bridge_url
    from vnflight.credentials import agent_session_path, credential_bridge_url, new_session, update_session, write_private_document

    for url_v in ("http://127.0.0.1", "http://127.0.0.1:80/", "http://localhost", "http://127.0.0.1:8385", "http://[0:0::1]:8385", "http://[::1]"):
        assert normalize_bridge_url(url_v) == credential_bridge_url(url_v.rstrip("/"))
    assert credential_bridge_url("http://[::ffff:127.0.0.1]:8385").endswith(":8385")
    with pytest.raises(CredentialError):
        credential_bridge_url("http://[::ffff:128.0.0.1]:8385")

    st_cl = lib.ClientState(str(tmp_path / "cs_clr"))
    st_cl.data.update({
        "http://127.0.0.1:80#0123456789abcdef": {"cursor": 4},
        "http://127.0.0.1:80/slot1#0123456789abcdef": {"cursor": 5},
        "http://127.0.0.1:80": {"cursor": 6},
        "http://127.0.0.1:8385#0123456789abcdef": {"cursor": 7},
        "http://127.0.0.1:800#0123456789abcdef": {"cursor": 8},
    })
    st_cl.clear("http://127.0.0.1")
    assert {k: v for k, v in st_cl.data.items() if v} == {
        "http://127.0.0.1:8385#0123456789abcdef": {"cursor": 7},
        "http://127.0.0.1:800#0123456789abcdef": {"cursor": 8},
    }

    priv_dir = tmp_path / "priv_lks"
    priv_dir.mkdir(mode=0o700)
    lid = "a" * 48
    bnd = CredentialBinding("http://127.0.0.1:12345", lid)
    p_sess = agent_session_path(priv_dir, "priv-one")
    update_session(p_sess, lambda _: None, initial=new_session(bnd, "agent"))
    own_p = p_sess.with_suffix(".bridge.json")
    rec_p = {"pid": 42, "created_at": 1, "executable": "owned-fixture.exe"}
    write_private_document(own_p, {"version": 1, "bridge_url": bnd.bridge_url, "bridge_launch_id": lid, "process": rec_p, "private": True})
    vis_ps = [p_sess.with_suffix(s) for s in (".reader.json", ".visual.json")]
    for vp in vis_ps:
        write_private_document(vp, {"version": 1})
    oth_p = agent_session_path(priv_dir, "priv-other")
    update_session(oth_p, lambda _: None, initial=new_session(bnd, "agent"))
    with monkeypatch.context() as mp:
        mp.setattr(session_runtime, "owned_process_state", lambda _r: "dead")
        rt_p = session_runtime.SessionRuntime(p_sess, json.loads(p_sess.read_text(encoding="utf-8")), "agent", None, priv_dir)
        assert session_runtime.cleanup_private_runtime(rt_p, rec_p) is True
    assert not p_sess.exists() and not own_p.exists() and not Path(str(p_sess) + ".lock").exists() and not Path(str(own_p) + ".lock").exists()
    assert all(not vp.exists() and not Path(str(vp) + ".lock").exists() for vp in vis_ps)
    assert oth_p.exists() and Path(str(oth_p) + ".lock").exists()


def test_cs_slotless_history_pruning_and_archive_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    import secrets
    from credential_helpers import agent_environment, provision
    from inmem_bridge_helpers import _inmem_bridge_server
    from host_spec_helpers import retention_record as ret_record
    from vnflight import archive_retention as retention, session_runtime as sr
    from vnflight.client import BridgeClient

    srv = _inmem_bridge_server(tmp_path, monkeypatch)
    cls = [provision(srv, f"hist-{i}") for i in range(3)]
    data_h = tmp_path / "data_h"
    data_h.mkdir(mode=0o700)
    env_h = agent_environment(cls[0], data_h, {})
    rt_h = sr.open_session(environment=env_h)
    ref_id = secrets.token_hex(16)
    rt_h.mutate(lambda doc: (
        doc.__setitem__("launcher_token", cls[0].fixture_launcher_token),
        doc.__setitem__("reservations", {ref_id: {"game_id": "refused", "slot_id": None, "slot_token": "never-bound", "shim_token_hash": "0" * 64, "status": "cancelled"}, **{c.credential.binding.game_launch_id: {"game_id": c.fixture_game_id, "slot_id": c.credential.binding.slot_id, "slot_token": c.credential.token, "status": "ended"} for c in cls}}),
        doc.__setitem__("active_reservation", cls[-1].credential.binding.game_launch_id),
    ))
    rt_h = sr.open_session(environment=env_h)
    with monkeypatch.context() as mp:
        mp.setattr(BridgeClient, "_request", lambda *_a, **_kw: (503, {"error": "busy"}))
        assert rt_h.prune_retired_history(keep=1) == [] and ref_id in rt_h.refresh()["reservations"]
    for c in cls:
        assert c.free_slot(c.credential.binding.slot_id)[0]
    now_a = srv.slots.authority._clock() + 86401
    monkeypatch.setattr(srv.slots.authority, "_clock", lambda: now_a)
    hf_fresh = sr._handoff_path(rt_h.data_dir, rt_h.binding.bridge_launch_id, cls[0].credential.binding.game_launch_id)
    hf_fresh.parent.mkdir(parents=True, exist_ok=True)
    hf_fresh.write_text("{}", encoding="utf-8")
    hf_stale = sr._handoff_path(rt_h.data_dir, rt_h.binding.bridge_launch_id, "b" * 32)
    hf_stale.write_text("{}", encoding="utf-8")
    old_t = simulated_host_time.time() - 31 * 86400
    os.utime(hf_stale, (old_t, old_t))
    removed_h = rt_h.prune_retired_history(keep=1)
    assert set(removed_h) == {ref_id} | {c.credential.binding.game_launch_id for c in cls[:-1]}
    assert hf_fresh.exists() and not hf_stale.exists()

    with monkeypatch.context() as mp:
        mp.setattr(retention, "_retention_scope_matches", lambda _sc: tmp_path)
        mp.setattr(retention, "_retention_read", lambda *_a: (b'{"version": 1, "scope": "s", "complete": true, "index_identity": "i", "index_sha256": "d", "retired_through": 2}', None))
        mp.setattr(retention, "_retention_index", lambda _r: ({2}, 2, "i", "d"))
        slotless = dict(ret_record(status="cancelled"), slot_id=None)
        assert retention.archived_session_history_retired({"id": "s"}, {"launch": ret_record(), "refused": slotless})
        assert not retention.archived_session_history_retired({"id": "s"}, {"launch": ret_record(), "pending": dict(slotless, status="pending")})


def test_cs_delegated_offline_cleanup_handoff_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, simulated_host_time: Any
) -> None:
    from credential_helpers import agent_environment, provision
    from inmem_bridge_helpers import _inmem_bridge_server
    from vnflight import session_runtime as sr
    from vnflight.cleanup_obligations import AUDIT_RETENTION_SECONDS
    from vnflight.credentials import Credential, load_session, record_is_settled, update_session

    srv = _inmem_bridge_server(tmp_path, monkeypatch)
    for dmg in ("clean", "unreadable", "not_json", "no_mac"):
        d_root = tmp_path / f"del_{dmg}"
        d_root.mkdir(mode=0o700)
        ca, cb = provision(srv, f"ga-{dmg}"), provision(srv, f"gb-{dmg}")
        ea = agent_environment(ca, d_root / "a", {})
        eb = agent_environment(cb, d_root / "b", {})
        doc_op = load_session(ea["VNFLIGHT_SESSION_ENVELOPE"])
        doc_op["principal"] = "operator"
        doc_op["reservations"].update(load_session(eb["VNFLIGHT_SESSION_ENVELOPE"])["reservations"])
        op_p = d_root / "op" / "session.json"
        update_session(op_p, lambda _: None, initial=doc_op)
        ea.update(VNFLIGHT_SESSION_ENVELOPE=str(op_p), VNFLIGHT_PRINCIPAL="operator")
        rt_op = sr.open_session(environment=ea, principal="operator")
        ident_d = ca.credential.binding.game_launch_id
        gs_d = srv.slots.get(ca.credential.binding.slot_id)
        gs_d.game_process, gs_d.game_pid, gs_d.game_process_lifetime = None, os.getpid(), None
        del_p = sr.delegate_session(rt_op, ident_d, d_root / "delegated" / "session.json")
        ag_rt = sr.open_session(environment={"VNFLIGHT_SESSION_ENVELOPE": del_p, "VNFLIGHT_PRINCIPAL": "agent", "VNFLIGHT_DATA_DIR": str(rt_op.data_dir)}, principal="agent")
        sr.stop_reservation(ag_rt, ident_d, quit_wait=0, warnings=[])
        rt_op.credentials = NS(admin=Credential("admin", rt_op.binding, srv.slots.admin_token))
        sr.abandon_unverified_cleanup(rt_op, ident_d)
        hp_d = sr._handoff_path(rt_op.data_dir, rt_op.binding.bridge_launch_id, ident_d)
        assert record_is_settled(rt_op.refresh()["reservations"][ident_d]) and hp_d.exists()
        sr.prune_cleanup_handoffs(rt_op.data_dir)
        assert hp_d.exists()
        if dmg == "unreadable":
            hp_d.unlink()
            hp_d.mkdir()
        elif dmg != "clean":
            hp_d.write_text("{" if dmg == "not_json" else '{"version": 1}', encoding="utf-8")
        warns_d: list[str] = []
        with monkeypatch.context() as mp:
            mp.setattr(sr, "probe_bridge", lambda *_a, **_kw: None)
            sr.stop_reservation(ag_rt, ident_d, quit_wait=0, warnings=warns_d)
        rec_ag = ag_rt.refresh()["reservations"][ident_d]
        if dmg == "clean":
            assert rec_ag["cleanup_abandoned"] and not hp_d.exists()
        else:
            assert rec_ag["cleanup_pending"] and "cleanup_abandoned" not in rec_ag and any("ignored" in w for w in warns_d)

    hp_age = sr._handoff_path(tmp_path / "age_hf", "c" * 48, "e" * 32)
    hp_age.parent.mkdir(parents=True, exist_ok=True)
    hp_age.write_text("{}", encoding="utf-8")
    keep_non_hf = hp_age.parent / "deadbeef.json"
    keep_non_hf.write_text("{}", encoding="utf-8")
    t_near = simulated_host_time.time() - AUDIT_RETENTION_SECONDS + 3600
    os.utime(hp_age, (t_near, t_near))
    os.utime(keep_non_hf, (t_near - 86400, t_near - 86400))
    sr.prune_cleanup_handoffs(tmp_path / "age_hf", now=simulated_host_time.time())
    assert hp_age.exists() and keep_non_hf.exists()
    sr.prune_cleanup_handoffs(tmp_path / "age_hf", now=simulated_host_time.time() + 7200)
    assert not hp_age.exists() and keep_non_hf.exists()
    assert sr.retire_reader_checkpoints(tmp_path / "no_such_session.json") is True
    proto_line = next(ln for ln in (Path(__file__).resolve().parents[1] / "docs" / "PROTOCOL.md").read_text(encoding="utf-8").splitlines() if "cleanup-handoffs/" in ln)
    assert "ignored with a warning" in proto_line and "30 days" in proto_line and "is refused" not in proto_line


def test_cs_stale_adapter_cleanup_and_manifest_version_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    import hashlib
    from host_spec_helpers import FakeClientState, _NO_MODS_CONFIG, _install_args, _make_install_root
    from vnflight import cli, lib

    (tmp_path / "r1").mkdir()
    root1, inst1 = _make_install_root(tmp_path / "r1", config=_NO_MODS_CONFIG)
    args1 = _install_args("mygame", root1)
    assert cli.cmd_install_shim(args1, FakeClientState()) == 0
    g1 = inst1 / "game"
    for nm in ("vnf_old.rpy", "vnf_old.rpyc", "vnf_orphan.rpyc"):
        (g1 / nm).write_text("old adapter", encoding="utf-8")
    (g1 / "player_script.rpy").write_text("player content", encoding="utf-8")
    st1 = lib.shim_status("mygame", str(root1))
    assert st1["checked"] and not st1["ok"] and {"vnf_old.rpy", "vnf_old.rpyc", "vnf_orphan.rpyc"} <= set(st1["stale"])
    with monkeypatch.context() as mp:
        mp.setattr(cli_install, "_confirm", lambda _p: False)
        assert cli.cmd_install_shim(_install_args("mygame", root1, yes=False), FakeClientState()) == 1
        assert (g1 / "vnf_old.rpyc").exists() and "vnf_old.rpyc" in capsys.readouterr().out
    assert cli.cmd_install_shim(args1, FakeClientState()) == 0
    assert all(not (g1 / nm).exists() for nm in ("vnf_old.rpy", "vnf_old.rpyc", "vnf_orphan.rpyc"))
    assert not list(inst1.glob(".vnflight-adapter-backup-*")) and (g1 / "player_script.rpy").read_text(encoding="utf-8") == "player content" and lib.shim_status("mygame", str(root1))["ok"]
    (g1 / "vnf_locked.rpyc").write_bytes(b"compiled")
    orig_ul = Path.unlink
    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError("locked")) if p == (g1 / "vnf_locked.rpyc") else orig_ul(p, *a, **kw))
        assert cli.cmd_install_shim(args1, FakeClientState()) == 1 and (g1 / "vnf_locked.rpyc").exists() and not lib.shim_status("mygame", str(root1))["ok"]

    obs_dir = tmp_path / "obs_scan"
    obs_dir.mkdir()
    for nm in ("vnf_kept.rpy", "vnf_kept.rpyc", "vnf_removed.rpyc", "vnf_notes.txt", "vnf_backup.rpy.bak", "vnflight.rpy"):
        (obs_dir / nm).write_text("x", encoding="utf-8")
    (obs_dir / "nested").mkdir()
    (obs_dir / "nested" / "vnf_private.rpy").write_text("x", encoding="utf-8")
    assert [p.name for p in lib._obsolete_adapter_files(obs_dir, ["vnf_kept.rpy"])] == ["vnf_removed.rpyc"]
    assert lib.resolve_game_mods({}, "sample", {"mods": None}, tmp_path).problems == ["'mods' for 'sample' is not a list"]
    assert lib.resolve_game_mods({}, "sample", {"mods": []}, tmp_path).problems == []

    for mode in ("no-mods", "unconfigured-path"):
        (tmp_path / f"m_{mode}").mkdir()
        rt_m, in_m = _make_install_root(tmp_path / f"m_{mode}", config=_NO_MODS_CONFIG if mode == "no-mods" else None)
        own_f = in_m / "game" / "vnf_players_own_file.rpy"
        own_f.write_text("player content", encoding="utf-8")
        assert cli.cmd_install_shim(_install_args("mygame" if mode == "no-mods" else str(in_m), rt_m, no_mods=(mode == "no-mods")), FakeClientState()) == 0
        assert own_f.read_text(encoding="utf-8") == "player content"

    for idx_e, (sec_entry, removes, ver) in enumerate((({"mods": None}, False, 1), ({}, False, 1), ({"mods": []}, True, 1), ({}, False, 2), ({}, False, None), ({}, False, "1"), ({}, False, True))):
        mf_dir = tmp_path / f"mf_{idx_e}"
        (mf_dir / "owned" / "game").mkdir(parents=True)
        (mf_dir / "vnflight.rpy").write_text("init python:\n    _vnf_shim_api = 1\n", encoding="utf-8")
        src_r = mf_dir / "item.rpy"
        src_r.write_bytes(b"# first release\n")
        mod_e = {"file": src_r.name, "target": "vnf_item.rpy", "requires_shim_api": 1, "sha256": hashlib.sha256(src_r.read_bytes()).hexdigest()}
        (mf_dir / "vnflight.json").write_text(json.dumps({"mods_manifest": "manifest.json", "games": {"sample": {"game_dir": "owned", "launch": "owned.exe"}}}), encoding="utf-8")
        mf_p = mf_dir / "manifest.json"
        mf_p.write_text(json.dumps({"manifest_version": 1, "games": {"sample": {"mods": [mod_e]}}}), encoding="utf-8")
        a_mf = argparse.Namespace(game="sample", games_dir=str(mf_dir), yes=True, json=False)
        assert cli.cmd_install_shim(a_mf, None) == 0
        capsys.readouterr()
        doc2: dict[str, Any] = {"games": {"sample": sec_entry} if ver == 1 else {}}
        if ver is not None:
            doc2["manifest_version"] = ver
        mf_p.write_text(json.dumps(doc2), encoding="utf-8")
        rc_mf = cli.cmd_install_shim(a_mf, None)
        assert (rc_mf, (mf_dir / "owned" / "game" / "vnf_item.rpy").exists()) == ((0, False) if removes else (1, True))
        if ver == 2:
            res_exp = lib.resolve_game_mods({}, "sample", {"mods": [{"source": "item.rpy", "target": "vnf_item.rpy"}]}, mf_dir, shim_path=mf_dir / "vnflight.rpy")
            assert res_exp.entries == [] and "Unsupported adapter manifest_version 2" in res_exp.problems[0]


def test_cs_explicit_adapter_sha256_validation_and_multi_arg_windows_split(
    tmp_path: Path,
) -> None:
    import hashlib
    from vnflight import lib

    assert lib.split_windows_command_line("a.exe b c") == ["a.exe", "b", "c"]
    (tmp_path / "vnflight.rpy").write_text("init python:\n    _vnf_shim_api = 1\n", encoding="utf-8")
    src = tmp_path / "item.rpy"
    src.write_bytes(b"# local test adapter\n")
    good_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    cfg = {"mods_manifest": "manifest.json"}
    gcfg = {"mods": [{"source": "item.rpy", "target": "vnf_item.rpy"}]}
    for sha_v, ok_exp, msg_sub in (
        (good_sha, True, ""),
        ("0" * 64, False, "does not match the manifest sha256"),
        ("not-hex", False, "full SHA-256 digest"),
        (123, False, "full SHA-256 digest"),
    ):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"manifest_version": 1, "games": {"sample": {"mods": [{"file": "item.rpy", "target": "vnf_item.rpy", "requires_shim_api": 1, "sha256": sha_v}]}}}),
            encoding="utf-8",
        )
        res = lib.resolve_game_mods(cfg, "sample", gcfg, tmp_path, shim_path=tmp_path / "vnflight.rpy")
        if ok_exp:
            assert len(res.entries) == 1 and res.entries[0]["sha256"] == good_sha and res.problems == []
        else:
            assert res.entries == [] and any(msg_sub in p for p in res.problems)


def test_cs_launch_handoff_refuses_non_string_launch_id_and_preserves_altered_private_copy_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from vnflight import launch_execution as execution, session_runtime
    from vnflight.launch_isolation import plan_launch
    from vnflight.lib import LAUNCH_FILE_NAME

    game_root = tmp_path / "handoff_check"
    (game_root / "game").mkdir(parents=True)
    rt_stub = SimpleNamespace(refresh=lambda: {"reservations": {}})
    for bad_id in (["x"], {"id": "x"}, 7):
        (game_root / "game" / LAUNCH_FILE_NAME).write_text(
            json.dumps({"launch_id": bad_id}), encoding="utf-8"
        )
        with pytest.raises(CredentialError, match="malformed"):
            session_runtime.check_install_handoff(rt_stub, game_root)

    claims_dir = tmp_path / "claims"
    monkeypatch.setattr(execution, "_install_claim_directory", lambda: claims_dir)
    exe = tmp_path / "Player Game" / "game.exe"
    (exe.parent / "game" / "saves").mkdir(parents=True)
    exe.touch()
    (exe.parent / "game" / "saves" / "persistent").write_bytes(b"player")
    old_dir = tmp_path / "old_slot"
    plan = plan_launch(
        f'"{exe}"',
        save_slot="old_slot",
        project_container=old_dir,
        multipersistent_directory=old_dir / "mp",
    )
    old_dir.mkdir()
    marker = old_dir / ".vnflight-storage.json"
    marker.write_text(
        json.dumps(
            {
                "container": str(old_dir),
                "storage_roots": dict(plan["storage_roots"], project=str(old_dir / "old-copy")),
            }
        ),
        encoding="utf-8",
    )
    before_bytes = marker.read_bytes()
    doc = {"reservations": {"one": {"status": "pending"}}}
    sess = SimpleNamespace(
        path=tmp_path / "session.json",
        document=doc,
        refresh=lambda: copy.deepcopy(doc),
        mutate=lambda fn: fn(doc),
    )
    with pytest.raises(CredentialError, match="layout changed"):
        execution.execute_plan(plan, sess, "one", lambda *_: pytest.fail("Old layout launched"))
    assert marker.read_bytes() == before_bytes
    assert not execution.list_claims()


def test_cs_visual_checkpoint_retirement_hardlink_refusal_and_operator_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight import session_runtime

    priv = tmp_path / "sessions"
    priv.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(priv, 0o700)
    own, other = priv / "own.json", priv / "other.reader.json"
    own_docs = [own.with_suffix(sfx) for sfx in (".reader.json", ".visual.json")]
    for doc_path in [*own_docs, other]:
        write_private_document(doc_path, {"version": 1})
    assert session_runtime.retire_reader_checkpoints(own)
    assert other.exists()
    assert all(not p.exists() and not Path(str(p) + ".lock").exists() for p in own_docs)

    hl_dir = tmp_path / "hardlink"
    hl_dir.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(hl_dir, 0o700)
    keep = hl_dir / "keep"
    keep.write_text("evidence", encoding="utf-8")
    linked = hl_dir / "own.reader.json"
    os.link(keep, linked)
    assert not session_runtime.retire_reader_checkpoints(hl_dir / "own.json")
    assert linked.exists() and keep.read_text(encoding="utf-8") == "evidence"

    op_dir = tmp_path / "operator"
    op_dir.mkdir(mode=0o700)
    if os.name != "nt":
        os.chmod(op_dir, 0o700)
    url = "http://127.0.0.1:9873"
    old_binding = CredentialBinding(url, "old")
    op_path = operator_session_path(op_dir, old_binding)
    update_session(op_path, lambda _: None, initial=new_session(old_binding))
    write_private_document(
        op_path.with_suffix(".admin.json"),
        {"role": "admin", "token": "fixture-admin", "bridge_url": url, "bridge_launch_id": "old"},
    )
    write_private_document(
        op_path.with_suffix(".bridge.json"),
        {"version": 1, "bridge_url": url, "bridge_launch_id": "old", "process": {"pid": 42}},
    )
    ckpts = [op_path.with_suffix(sfx) for sfx in (".reader.json", ".visual.json")]
    for ckpt in ckpts:
        write_private_document(ckpt, {"version": 1})
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda _: "dead")
    assert session_runtime.prune_operator_sessions(op_dir, CredentialBinding(url, "current")) == ["old"]
    assert all(not p.exists() and not Path(str(p) + ".lock").exists() for p in ckpts)

def test_cs_empty_wait_nonce_named_saves_mcp_arg_filter_and_install_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from argparse import Namespace
    import warnings
    from host_spec_helpers import FakeClientState, ProfileCaptureSession
    from host_spec_helpers import MockClient
    from vnflight import cli, handlers, lib, mcp, session_runtime
    from vnflight.credentials import CredentialError
    from vnflight.mod_fetch import validate_shim_api

    assert handlers.handle_wait(SimpleNamespace(), {"action_nonce": ""})["ok"] is False
    for val in ("false", "true", False, True, None):
        assert mcp.normalize_tool_arguments({"wait": val, "target": "false"}) == {"wait": val, "target": "false"}
    assert mcp.normalize_tool_arguments({"start": None, "action_nonce": None}) == {"start": None, "action_nonce": None}

    slots_seen: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(cli, "_save_session", lambda *_a: None)
        mp.setattr(cli, "_emit_cli_result", lambda *_a, **_k: 0)
        orig_ht = cli.handle_tool
        for nm in ("Before boss", "After boss"):
            sess = ProfileCaptureSession()
            mp.setattr(cli, "_make_session", lambda *_a, _s=sess: _s)
            mp.setattr(cli, "handle_tool", lambda c, t, p, _o=orig_ht: (lambda r: (slots_seen.append(r["slot"]), r)[1])(_o(c, t, p)))
            assert cli.cmd_save(SimpleNamespace(slot=None, name=nm, json=True, quiet=True), FakeClientState()) == 0
    assert len(set(slots_seen)) == 2 and all(s.startswith("namedh-") for s in slots_seen)

    gm_u = tmp_path / "unclaimed" / "game"
    gm_u.mkdir(parents=True)
    (gm_u / lib.LAUNCH_FILE_NAME).write_text(json.dumps({"launch_id": "first"}), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(lib, "_launch_file_awaiting_claim", lambda _p: True)
        rt_u = SimpleNamespace(refresh=lambda: {"reservations": {"first": {"process": {}}}})
        with pytest.raises(CredentialError, match="unclaimed"):
            session_runtime.check_install_handoff(rt_u, gm_u.parent, writing_launch_id="second")
        for p_st in ("alive", "dead"):
            mp.setattr(session_runtime, "owned_process_state", lambda _rec, _s=p_st: _s)
            rt_p = SimpleNamespace(refresh=lambda: {"reservations": {"first": {"process": {"pid": 123}}}})
            session_runtime.check_install_handoff(rt_p, gm_u.parent, writing_launch_id="second")

    gm_bad = tmp_path / "bad_ts" / "game"
    gm_bad.mkdir(parents=True)
    lf_bad = gm_bad / lib.LAUNCH_FILE_NAME
    bad_txt = json.dumps({"launch_id": "first", "claimed_by": os.getpid(), "claimed_at": 10**400})
    lf_bad.write_text(bad_txt, encoding="utf-8")
    with pytest.raises(CredentialError, match="running or unverified"):
        session_runtime.check_install_handoff(SimpleNamespace(refresh=lambda: {"reservations": {}}), gm_bad.parent, writing_launch_id="second")
    assert lf_bad.read_text(encoding="utf-8") == bad_txt

    for cmd_q in ("save", "load", "back", "advance"):
        for w_story in (False, True):
            res_q: dict[str, Any] = {"success": True, "command": cmd_q, "confirmed": True, "slot": "1-1"}
            if w_story:
                res_q.update(text="A tick ✓ on the door.", pending="1: Continue")
            with monkeypatch.context() as mp:
                mp.setattr(cli, "_make_session", lambda *_a: MockClient())
                mp.setattr(cli, "_save_session", lambda *_a: None)
                mp.setattr(cli, "handle_tool", lambda *_a, _r=res_q: _r)
                assert getattr(cli, "cmd_" + cmd_q)(Namespace(json=False, quiet=True, wait=False, slot="1-1", name="Checkpoint"), None) == 0
            out_q = capsys.readouterr().out
            assert ("A tick ✓ on the door." in out_q and "1: Continue" in out_q) if w_story else (out_q == "")

    shim_f = tmp_path / "vnflight.rpy"
    shim_f.write_text("init python:\n    _vnf_shim_api = 2\n", encoding="utf-8")
    with pytest.warns(RuntimeWarning, match="assuming API 1"):
        validate_shim_api({"file": "legacy.rpy"}, shim_f)
    with warnings.catch_warnings(record=True) as caught1:
        validate_shim_api({"requires_shim_api": 1}, shim_f)
        validate_shim_api({"file": "legacy.rpy"}, shim_f, warn_legacy=False)
    assert not caught1
    with pytest.raises(ValueError, match="requires shim API 3"):
        validate_shim_api({"requires_shim_api": 3}, shim_f)


def test_cs_unknown_pid_liveness_and_empty_games_directory_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vnflight import cli, lib
    from host_spec_helpers import FakeClientState

    monkeypatch.setattr(lib, "pid_state", lambda _pid: "unknown")
    assert lib._is_process_alive(1234) is True

    empty_games = tmp_path / "empty_games"
    empty_games.mkdir()
    rc = cli.cmd_games(
        Namespace(games_dir=str(empty_games), json=True, quiet=False),
        FakeClientState(),
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["games"] == [] and "No games found" in payload["error"]


@pytest.mark.parametrize(
    "code,body,terminal",
    [
        (200, {"state": "ended"}, True),
        (200, {"state": "expired"}, True),
        (200, {"state": "cancelled"}, True),
        (410, {"error": "reservation_retired"}, True),
        (409, {"error": "reservation_identity_retired"}, True),
        (403, {"error": "unknown_reservation"}, False),
        (200, {"state": "claimed"}, False),
        (200, {"state": "pending"}, False),
        (410, {"error": "wrong_binding"}, False),
        (409, {"error": "conflict"}, False),
        (503, None, False),
    ],
)
def test_cs_terminal_reservation_status_evidence(
    code: int, body: dict[str, str] | None, terminal: bool
) -> None:
    from vnflight import session_runtime

    assert session_runtime._reservation_terminal(code, body) is terminal


@pytest.mark.parametrize(
    "code,body",
    [
        (200, {"state": "ended"}),
        (410, {"error": "reservation_retired"}),
        (409, {"error": "reservation_identity_retired"}),
    ],
)
def test_cs_terminal_reservation_status_allows_handoff_and_owned_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, body: dict[str, str]
) -> None:
    from vnflight import lib, session_runtime

    runtime = NS(
        data_dir=tmp_path,
        binding=NS(bridge_url="http://127.0.0.1:1", bridge_launch_id="bridge"),
        refresh=lambda: {
            "reservations": {"old": dict(game_id="game", status="claimed", process={"pid": 123}, slot_id=1)}
        },
        reservation_status=lambda _identity: (code, body),
    )
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda _record: "unknown")
    monkeypatch.setattr(lib, "_launch_file_game_dir", lambda _root: tmp_path)
    (tmp_path / lib.LAUNCH_FILE_NAME).write_text(json.dumps(dict(launch_id="old", claimed_by=123)), encoding="utf-8")
    session_runtime.check_install_handoff(runtime, tmp_path)
    monkeypatch.setattr(
        session_runtime,
        "probe_bridge",
        lambda _url: dict(bridge_launch_id="bridge", shim_protocol_version=session_runtime.SHIM_PROTOCOL_VERSION),
    )
    stopped: list[str] = []

    class _ReachedCleanup(Exception):
        pass

    def _stop(_rt: Any, identity: str, **_kw: Any) -> None:
        stopped.append(identity)
        raise _ReachedCleanup()

    monkeypatch.setattr(session_runtime, "stop_reservation", _stop)
    (tmp_path / "owned.exe").touch()
    (tmp_path / "game").mkdir()
    prepared = dict(
        game={},
        command="owned.exe",
        timeout=1,
        root=tmp_path,
        install_root=tmp_path,
        canonical="game",
        store_launch=False,
        shim_note="",
    )
    with pytest.raises(_ReachedCleanup):
        session_runtime.launch_in_session(runtime, "game", None, None, prepared=prepared)
    assert stopped == ["old"]

def test_cs_first_run_template_installs_without_optional_mod_download(tmp_path: Path) -> None:
    from host_spec_helpers import FakeClientState, _install_args, _make_install_root
    from vnflight import cli

    template = json.loads((Path(__file__).parents[1] / "vnflight.default.json").read_text(encoding="utf-8"))
    root, install = _make_install_root(tmp_path)
    template["games"] = {"mygame": {"game_dir": str(install)}}
    (root / "vnflight.json").write_text(json.dumps(template), encoding="utf-8")
    assert cli.cmd_install_shim(_install_args("mygame", root), FakeClientState()) == 0
    assert (install / "game" / "vnflight.rpy").exists()


@pytest.mark.parametrize("bridge_up", [True, False])
def test_cs_launch_schema_defaults_fit_public_budget(monkeypatch: pytest.MonkeyPatch, bridge_up: bool) -> None:
    from host_spec_helpers import MockClient
    from vnflight import handlers, mcp

    client = MockClient()
    client.is_up = lambda **_kw: bridge_up
    ctx = handlers.HandlerContext(client=client)
    calls = []
    ctx.hooks.run_cli = lambda *args, **kw: calls.append((args, kw)) or {"ok": True}
    monkeypatch.setattr(handlers.time, "monotonic", lambda: 100.0)
    tool = next(t for t in mcp.select_tools(mcp.parse_capabilities("all")) if t["name"] == "launch")
    schema = tool["parameters"]
    params = {name: row["default"] for name, row in schema["properties"].items() if "default" in row}
    params.update(game_id="fixture", _transport_deadline=100 + mcp._MCP_TOOL_MUTATION_BUDGET_S)
    result = handlers.handle_launch(ctx, params)
    assert calls, result
    assert result.get("reason") != "launch_timeout_exceeds_transport_window"


def _cs_retired_uncertainty_client(monkeypatch: pytest.MonkeyPatch, kind: str):
    import time as time_mod
    from vnflight.client import BridgeClient

    client = BridgeClient()
    current = dict(status="running", instance_id="owned", reset_generation=1, pending_request=None, game_state={"_seq": 5})
    client._observe_instance(dict(current))
    if kind == "retired":
        client._auto_action_nonce_retired["old"] = "outcome_unconfirmed"
    else:
        client._uncertain_act_commands["old"] = dict(
            name="act", nonce="old", args={"id": "gone"}, decision_expires_at=time_mod.time() - 1
        )
        client._track_action_nonce("old")

    def _get(path, params=None, **_kwargs):
        if path == "/transaction":
            assert params["action_nonce"] == "old"
            return 404, {"error": "gone"}
        if path in ("/state", "/status"):
            return 200, dict(current)
        return 200, dict(events=[], cursor=0)

    monkeypatch.setattr(client, "_get", _get)
    monkeypatch.setattr(client, "_post", lambda *_a, **_kw: pytest.fail("Retired payload was resent"))
    return client


@pytest.mark.parametrize("kind", ["retired", "expired_decision"])
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_cs_retired_uncertainty_directs_state_read_without_wait_loop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, frontend: str
) -> None:
    import re
    import shlex
    from vnflight import cli, format as vnflight_format
    from vnflight.handlers import HandlerContext, handle_tool

    client = _cs_retired_uncertainty_client(monkeypatch, kind)
    if frontend == "mcp":
        patch_text_interface(monkeypatch, ["mcp"])
        result = handle_tool(HandlerContext(client), "wait", dict(action_nonce="old", timeout=0.1))
        warning = result["warning"]
        assert "state()" in warning and "wait(" not in warning
    else:
        monkeypatch.setattr(cli, "_make_session", lambda *_a: client)
        monkeypatch.setattr(cli, "_save_session", lambda *_a: None)
        args = cli.build_parser().parse_args(["--json", "--debug-json", "wait", "--action-nonce", "old", "--timeout", ".1"])
        assert cli.cmd_wait(args, None) == 3
        result = json.loads(capsys.readouterr().out)
        warning = result["warning"]
        assert "wait --action-nonce" not in warning
        guidance = re.search(r"`([^`]+)`", warning).group(1)
        assert cli.build_parser().parse_args(shlex.split(guidance)).command == "state"
    assert "unconfirmed" in warning and "will not be resent" in warning
    assert result["transaction"]["pending"] is False


@pytest.mark.parametrize("unreachable", [False, True])
def test_cs_act_presentation_and_cli_guidance_preserve_retired_and_game_exception_text(
    unreachable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight import cli, format as vnflight_format
    from vnflight.handlers import finalize_act_presentation

    patch_text_interface(monkeypatch, ["mcp"])
    result = dict(
        _bridge_unreachable=unreachable,
        transaction=dict(action_nonce="old", transaction_state="acceptance_unknown", pending=False, reason="outcome_unconfirmed"),
    )
    result = finalize_act_presentation(result, actionable_decision=False)
    assert result["action_outcome"] == "unconfirmed"
    assert "state()" in result["warning"] and "wait(" not in result["warning"]

    error = "ValueError in state() while calling wait()"
    assert cli._cli_result_guidance(dict(reason="game_exception", error=error))["error"] == error
# ---------------------------------------------------------------------------
# Discovery spaced launch paths, numeric SDK sorting, private launch-file
# ACL/mode preservation across shim claim, and optional briefing fault isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("windows", [False, True])
def test_cr_discovered_launch_preserves_spaced_paths_and_sorts_numeric_sdk_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    from vnflight import game_discovery, lib

    monkeypatch.setattr(game_discovery, "IS_WINDOWS", windows)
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
        os.path.relpath(exe, root),
        os.path.relpath(game, root),
    ]

    sdk_root = tmp_path / "sdks"
    sdk_root.mkdir()
    for version in ("8.9.0", "8.10.0", "8.10.2", "7.5.2"):
        vdir = sdk_root / ("renpy-" + version + "-sdk")
        vdir.mkdir()
        (vdir / ("renpy.exe" if windows else "renpy.sh")).touch()
    assert [entry["version"] for entry in lib._discover_sdks(sdk_root)] == [
        "8.10.2",
        "8.10.0",
        "8.9.0",
        "7.5.2",
    ]


def test_cr_launch_file_stays_private_before_and_after_shim_claim(tmp_path: Path) -> None:
    from shim_spec_helpers import _launch_file_namespace
    from vnflight.lib import _write_launch_payload

    target = tmp_path / "vnflight_launch.json"
    path, error = _write_launch_payload(
        tmp_path, target, "http://127.0.0.1:8385", "secret", None, None, "launch"
    )
    assert error is None and path
    _assert_private_dacl(target)
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns["_vnf_claim_launch_file"](json.loads(target.read_text(encoding="utf-8")))
    _assert_private_dacl(target)


def _cr_unreadable_briefing_fixture(tmp_path: Path) -> None:
    (tmp_path / "vnflight.json").write_text(
        json.dumps(
            {
                "games": {
                    "island": {"briefing_text": "Explore the island."},
                    "inn": {"briefing": "inn.md"},
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "inn.md").write_text("Innkeeper’s introduction.", encoding="cp1252")


@pytest.mark.parametrize("json_output", [True, False])
def test_cr_unreadable_optional_briefing_isolates_error_per_game_in_discovery_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], json_output: bool
) -> None:
    from vnflight import cli, lib

    _cr_unreadable_briefing_fixture(tmp_path)
    games = {game["id"]: game for game in lib.discover_games(str(tmp_path))}
    assert games["island"]["has_briefing"] and "briefing_error" not in games["island"]
    assert not games["inn"]["has_briefing"] and "not valid UTF-8" in games["inn"]["briefing_error"]

    argv = ["--games-dir", str(tmp_path), *(["--json"] if json_output else []), "games"]
    args = cli.build_parser().parse_args(argv)
    rc = cli.COMMAND_MAP[args.command](args, None)
    out = capsys.readouterr().out
    assert rc == 0
    if json_output:
        listed = {game["id"]: game for game in json.loads(out)["games"]}
        assert listed["island"]["short_desc"] == "Explore the island."
        assert "not valid UTF-8" in listed["inn"]["briefing_error"]
    else:
        assert "Explore the island." in out and "briefing unreadable" in out


def test_cr_briefing_command_and_autodiscovery_isolate_invalid_utf8_briefings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from vnflight import cli, lib

    _cr_unreadable_briefing_fixture(tmp_path)
    for target_game, expected_rc, needle in (
        ("island", 0, "Explore the island."),
        ("inn", 1, "not valid UTF-8"),
    ):
        args = cli.build_parser().parse_args(
            ["--games-dir", str(tmp_path), "--json", "briefing", target_game]
        )
        rc = cli.COMMAND_MAP[args.command](args, None)
        payload = json.loads(capsys.readouterr().out)
        assert rc == expected_rc
        assert needle in payload["briefing" if expected_rc == 0 else "error"]

    auto_root = tmp_path / "auto"
    for name in ("alpha", "beta"):
        (auto_root / name / "game").mkdir(parents=True)
        (auto_root / name / "game" / "vnflight.rpy").write_text("", encoding="utf-8")
    (auto_root / "alpha" / "game_briefing.md").write_bytes(b"Caf\xe9 story.")
    (auto_root / "beta" / "game_briefing.md").write_text("Beta story.", encoding="utf-8")
    discovered = {game["id"]: game for game in lib.discover_games(str(auto_root))}
    assert discovered["beta"]["short_desc"] == "Beta story."
    assert "not valid UTF-8" in discovered["alpha"]["briefing_error"]


@pytest.mark.parametrize("live_field", ["launched_children", "provisional_children"])
@pytest.mark.parametrize("nonlive_state", ["dead", "mismatch", "unknown"])
def test_cr_abandon_unverified_refuses_live_children_and_allows_dead_reused_or_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_field: str, nonlive_state: str
) -> None:
    from vnflight import session_runtime as sr
    from vnflight.client import BridgeClient
    from vnflight.credentials import CredentialBinding, CredentialError, record_has_no_handoff, record_is_settled

    br_url = "http://127.0.0.1:9678"
    data_dir = tmp_path / "abandon_data"
    monkeypatch.setenv("VNFLIGHT_DATA_DIR", str(data_dir))
    monkeypatch.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
    monkeypatch.delenv("VNFLIGHT_PRINCIPAL", raising=False)
    monkeypatch.setattr(
        sr,
        "probe_bridge",
        lambda _u: {"bridge_launch_id": "br-off", "shim_protocol_version": sr.SHIM_PROTOCOL_VERSION},
    )
    sr.persist_operator_bridge(str(data_dir), CredentialBinding(br_url, "br-off"), "fixture-admin")
    rt = sr.open_session(bridge_url=br_url)
    monkeypatch.setattr(sr, "probe_bridge", lambda _u: None)
    monkeypatch.setattr(BridgeClient, "_request", lambda *_a, **_kw: (0, {"error": "connection_failed"}))
    child_rec = {"pid": 44441, "created_at": 10.0, "executable": str((tmp_path / "child.exe").resolve())}
    prov_rec = {"pid": 44442, "created_at": 11.0, "executable": str((tmp_path / "helper.exe").resolve())}
    rt.mutate(
        lambda doc: doc["reservations"].update(
            r1={
                "game_id": "fixture-game",
                "slot_id": 1,
                "slot_token": "fixture-slot-token-0001",
                "status": "pending",
                "cleanup_pending": True,
                "launched_children": [child_rec],
                "provisional_children": [prov_rec],
            }
        )
    )
    live_pid = 44441 if live_field == "launched_children" else 44442
    monkeypatch.setattr(sr, "owned_process_state", lambda rec: "alive" if rec["pid"] == live_pid else nonlive_state)
    with pytest.raises(CredentialError, match="matching game process is alive"):
        sr.abandon_unverified_cleanup(rt, "r1")
    retained = rt.refresh()["reservations"]["r1"]
    assert not record_is_settled(retained)
    assert retained.get("launched_children") == [child_rec]
    assert retained.get("provisional_children") == [prov_rec]

    monkeypatch.setattr(sr, "owned_process_state", lambda _rec: nonlive_state)
    sr.abandon_unverified_cleanup(rt, "r1")
    settled = rt.refresh()["reservations"]["r1"]
    assert record_is_settled(settled) and record_has_no_handoff(settled)
    assert settled["cleanup_abandoned"]["last_observation"] == child_rec


import json
from types import SimpleNamespace as NS

import pytest

from vnflight import handlers, session_runtime
from vnflight.credentials import CredentialError


def test_cr_iso_registration_receipt_retains_protocol_and_reinstall_guidance():
    message = session_runtime._registration_failure_message(dict(
        reason="shim_protocol_mismatch", shim_protocol_version=21))
    assert "received protocol 21" in message
    assert "expected protocol" not in message  # the receipt did not prove one
    assert "install-shim" in message and "restart" in message


@pytest.mark.parametrize("statuses,expected", [
    (("claimed", "claimed"), None),
    (("ended", "claimed"), "second"),
    (("claimed", "ended"), "first"),
    (("ended", "ended"), "second"),
    (("expired", "cancelled"), "second"),
])
def test_cr_iso_game_selector_prefers_live_and_only_falls_back_to_latest_retired(statuses, expected):
    document = dict(active_reservation="first", reservations={
        key: dict(game_id="fixture", slot_id=index, status=status)
        for index, (key, status) in enumerate(zip(("first", "second"), statuses), 1)})
    if expected is None:
        with pytest.raises(CredentialError, match="unique"):
            session_runtime._session_selection(document, "fixture")
    else:
        assert session_runtime._session_selection(document, "FiXtUrE") == expected
    assert session_runtime._session_selection(document, "1") == "first"


@pytest.mark.parametrize("prefix", ["", "Cleanup diagnostic\n"])
@pytest.mark.parametrize("body_success", [False, True])
def test_cr_iso_stop_exposes_json_error_without_detaching_on_failed_exit(monkeypatch, prefix, body_success):
    body = dict(success=body_success, game_launch_id="bound", slot_id=1,
                error="Cleanup is unconfirmed; retain the session", reason="cleanup_pending")
    raw = prefix + json.dumps(body, indent=2)
    monkeypatch.setattr(lifecycle_handlers, "_run_cli", lambda *a, **kw: dict(error=raw, output=raw))
    monkeypatch.setattr(lifecycle_handlers, "_reconcile_applied_timeline_jump",
                        lambda *a, **kw: pytest.fail("failed stop detached its reservation"))
    ctx = NS(client=NS(credential=NS(binding=NS(game_launch_id="bound"))))
    monkeypatch.setattr(lifecycle_handlers, "_bridge_args", lambda *a: [])
    result = handlers.handle_stop(ctx, dict(game="fixture"))
    assert result["error"] == body["error"] and result["reason"] == "cleanup_pending"
    assert result["ok"] is False and result["success"] is False
    assert "output" not in result


def test_cr_iso_ambiguous_stop_output_is_not_used_as_a_receipt(monkeypatch):
    raw = '{"error": "first"}\n{"error": "second"}'
    original = dict(error=raw, output=raw)
    monkeypatch.setattr(lifecycle_handlers, "_run_cli", lambda *a, **kw: original)
    monkeypatch.setattr(lifecycle_handlers, "_bridge_args", lambda *a: [])
    assert handlers.handle_stop(NS(), dict(game="fixture")) == original


@pytest.mark.parametrize("identity,ok", [
    ("bound", True), ("other", True), ("bound", False), ("other", False)])
def test_cr_iso_stop_only_detaches_a_successful_matching_receipt(monkeypatch, identity, ok):
    raw = "Cleanup diagnostic\n" + json.dumps(dict(
        success=ok, game_launch_id=identity, slot_id=1))
    monkeypatch.setattr(lifecycle_handlers, "_run_cli", lambda *a, **kw: dict(ok=ok, output=raw))
    monkeypatch.setattr(lifecycle_handlers, "_bridge_args", lambda *a: [])
    detached = []
    monkeypatch.setattr(lifecycle_handlers, "_reconcile_applied_timeline_jump",
                        lambda *a, **kw: detached.append(kw))
    ctx = NS(client=NS(credential=NS(binding=NS(game_launch_id="bound"))))
    result = handlers.handle_stop(ctx, dict(game="fixture"))
    assert result["ok"] is ok
    assert bool(detached) == (ok and identity == "bound")


def test_cr_iso_stop_with_a_misspelled_selector_stops_nothing():
    # stop(game_id=...) once fell through to stopping the bound game.
    from types import SimpleNamespace as NS
    from vnflight import handlers
    ctx = handlers.HandlerContext(NS(bridge_url='http://127.0.0.1:9', slot_prefix='/bound'))
    calls = []
    ctx.hooks.run_cli = lambda *args, **kwargs: calls.append(args) or {}
    for params in ({'game_id': 'other'}, {'slot': '2'}):
        result = handlers.handle_stop(ctx, params)
        assert result['reason'] == 'invalid_arguments' and not calls


import pytest as _iso_pytest


@_iso_pytest.mark.parametrize('tool,args', [('act', {'target': 'Go'}), ('adjust', {'target': 'Volume', 'value': 1}),
                                        ('drag', {'source': 'a', 'target': 'b'})])
@_iso_pytest.mark.parametrize('key,value', [('timeout', float('inf')), ('result_timeout', float('nan')),
                                        ('timeout', -1)])
def test_cr_iso_an_unbounded_timeout_refuses_before_the_game_is_touched(tool, args, key, value):
    # timeout=inf once ran the action in the game and then reported "not sent".
    from unittest.mock import MagicMock
    from vnflight import handlers

    client = MagicMock()
    result = handlers._dispatch_tool(handlers.HandlerContext(client), tool, dict(args, **{key: value}))
    assert result['reason'] == 'invalid_timeout'
    sent = [name for name, _a, _k in client.method_calls
            if any(word in name for word in ('request', 'command', 'act', 'adjust', 'drag', 'wait'))]
    assert sent == []


def test_cr_iso_an_auto_skip_recovery_without_its_value_is_refused_not_read():
    # Run as a read-only query it reported an unconfirmed change as nothing applied.
    from unittest.mock import MagicMock
    from vnflight import handlers
    client = MagicMock()
    result = handlers.handle_auto_skip(handlers.HandlerContext(client), {'command_nonce': 'n1'})
    assert result['reason'] == 'invalid_arguments' and 'same command_nonce' in result['error']
    assert not [name for name, _a, _k in client.method_calls if 'command' in name or 'request' in name]


def _iso_stop_call(arguments):
    import jsonschema
    from types import SimpleNamespace as NS
    from vnflight import handlers, mcp
    schema = next(tool["parameters"] for tool in mcp._TOOLS if tool["name"] == "stop")
    jsonschema.validate(arguments, schema)
    calls = []
    ctx = handlers.HandlerContext(NS(slot_prefix="/bound", bridge_url=None))
    ctx.hooks.run_cli = lambda *args, **kwargs: calls.append(args) or {"ok": True}
    handlers.handle_stop(ctx, mcp.normalize_tool_arguments(arguments))
    return calls


def test_cr_iso_stop_selectors_empty_omitted_named_and_format():
    import jsonschema
    # Only an omitted selector means the bound game.
    assert _iso_stop_call({"game": ""}) == []
    assert _iso_stop_call({})[0][-2:] == ("--", "bound")
    assert _iso_stop_call({"game": "other"})[0][-2:] == ("--", "other")
    # The documented per-call format is accepted; a misspelled selector is not.
    assert _iso_stop_call({"game": "other", "format": "json"})[0][-2:] == ("--", "other")
    with _iso_pytest.raises(jsonschema.ValidationError):
        _iso_stop_call({"game_id": "other"})


import json
from types import SimpleNamespace

import pytest

from host_spec_helpers import MockClient

@pytest.fixture
def _lso_client():
    return MockClient()

@pytest.fixture
def _lso_ctx(_lso_client):
    return handlers.HandlerContext(client=_lso_client)
from vnflight import handlers, session_runtime
from vnflight.action_outcome import action_verdict


@pytest.fixture
def _lso_replacement(_lso_ctx, monkeypatch, tmp_path):
    (tmp_path / 'fixture-game.exe').touch()
    (tmp_path / 'game').mkdir()
    monkeypatch.setattr(session_runtime, 'prepare_session_launch',
        lambda *a, **kw: dict(canonical='fixture', game={},
                             command='fixture-game.exe', root=tmp_path))
    clock = [100.0]
    monkeypatch.setattr(handlers.time, 'monotonic', lambda: clock[0])
    _lso_ctx.client.is_up = lambda **kw: True
    _lso_ctx.client.session_runtime = SimpleNamespace(data_dir=tmp_path / 'private')
    _lso_ctx.client.slot_prefix = '/old'
    _lso_ctx.client.credential = SimpleNamespace(
        binding=SimpleNamespace(game_launch_id='old-launch'))
    return _lso_ctx, clock


@pytest.mark.parametrize('elapsed,timeout,reason', [
    (90, 91, 'launch_timeout_exceeds_transport_window'),
    (180, 90, 'transport_timeout_after_pre_stop'),
    (179.5, 90, 'launch_startup_reserve_exceeds_budget_after_pre_stop'),
])
def test_cr_lso_completed_stop_is_retained_when_launch_cannot_fit(
        _lso_replacement, elapsed, timeout, reason):
    ctx, clock = _lso_replacement
    calls = []
    receipt = dict(success=True, game_launch_id='old-launch', slot_id='old')

    def run_cli(*args, **kwargs):
        calls.append(args)
        assert 'stop' in args
        clock[0] += elapsed
        return dict(ok=True, output=json.dumps(receipt))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=timeout,
        _stop_existing=True, _transport_deadline=305.0))
    assert result['reason'] == reason
    assert 'prior game was stopped' in result['error'].lower()
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    assert len(calls) == 1 and ctx.client.slot_prefix == ''


@pytest.mark.parametrize('uncertain', [False, True])
def test_cr_lso_pre_stop_timeout_is_not_reported_as_a_refusal(_lso_replacement, uncertain):
    ctx, clock = _lso_replacement
    calls = []

    def run_cli(*args, **kwargs):
        calls.append(args)
        assert 'stop' in args
        if uncertain:
            clock[0] += kwargs['timeout']
            return dict(error='Command timed out', reason='cli_timeout')
        return dict(ok=False, error='Stop refused')

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert len(calls) == 1 and ctx.client.slot_prefix == '/old'
    assert result['prior_stop']['error'] in result['error']
    if uncertain:
        assert action_verdict(result).kind == 'unconfirmed'
        assert action_verdict(result['prior_stop']).kind == 'unconfirmed'
        assert 'may already have stopped' in result['error']
        assert 'could not be stopped' not in result['error']
        assert result['retry_safe'] is False
    else:
        assert action_verdict(result).kind == 'failed'
        assert 'failed or was refused' in result['error']


def test_cr_lso_pending_stop_cannot_authorize_replacement(_lso_replacement, monkeypatch):
    ctx, _clock = _lso_replacement
    monkeypatch.setattr(lifecycle_handlers, 'handle_stop', lambda *a: dict(
        ok=True, success=True, transaction_state='accepted', execution_pending=True))
    ctx.hooks.run_cli = lambda *a, **kw: pytest.fail('Pending stop cannot launch')
    result = handlers.handle_launch(ctx, dict(game_id='fixture', _stop_existing=True))
    assert 'stop is not confirmed' in result['error']
    assert action_verdict(result['prior_stop']).kind == 'pending'
    assert ctx.client.slot_prefix == '/old'


def test_cr_lso_completed_stop_is_retained_when_the_new_launch_fails(_lso_replacement):
    from vnflight import mcp
    ctx, _clock = _lso_replacement
    calls = []

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            calls.append('stop')
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        assert 'launch' in args
        calls.append('launch')
        return dict(output=json.dumps(dict(success=False, error='New game executable unavailable')))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert calls == ['stop', 'launch'] and ctx.client.slot_prefix == ''
    assert result['success'] is False
    assert action_verdict(result).kind == 'failed'
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    text = mcp._mcp_result_text('launch', {}, result, 'text')
    assert 'prior game was stopped' in text.lower()
    assert 'New game executable unavailable' in text


@pytest.mark.parametrize('failure', ['token', 'profile'])
def test_cr_lso_completed_stop_is_retained_when_the_new_game_is_not_adopted(
        _lso_replacement, failure):
    from vnflight import mcp
    ctx, _clock = _lso_replacement

    def refresh():
        if failure == 'token':
            raise OSError('session read failed')

    ctx.client.session_runtime.refresh = refresh
    ctx.client.session_runtime.client = lambda selector: SimpleNamespace(
        credential=ctx.client.credential)
    ctx.client.bind_credential = lambda credential: None
    launched = dict(success=True, slot_id=2)
    if failure == 'profile':
        launched.update(profile_error='profile command refused', profile_name='fast')

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        return dict(ok=True, output=json.dumps(launched))

    ctx.hooks.run_cli = run_cli
    result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
        _stop_existing=True, _transport_deadline=305.0))
    assert result['partial_launch'] is True and result['slot_id'] == 2
    assert result['reason'] == ('launch_token_adoption_failed' if failure == 'token'
                                else 'launch_profile_failed')
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    text = mcp._mcp_result_text('launch', {}, result, 'text')
    assert 'prior game was stopped' in text.lower()
    assert 'slot 2' in text and 'not launched' not in text


@pytest.mark.parametrize('child_ready', [True, False])
@pytest.mark.parametrize('attaches', [True, False])
def test_cr_lso_replacement_reports_slot_and_stop_whether_or_not_it_attaches(
        _lso_replacement, child_ready, attaches):
    from vnflight import mcp
    from vnflight.format import set_text_interface, _TEXT_INTERFACE
    ctx, _clock = _lso_replacement
    bound = []

    def refresh():
        if not attaches:
            raise OSError('session read failed')

    ctx.client.session_runtime.refresh = refresh
    ctx.client.session_runtime.client = lambda selector: SimpleNamespace(
        credential='credential-' + selector)
    ctx.client.bind_credential = bound.append
    launched = dict(success=child_ready, slot_id=2, launch_id='new-launch')
    if not child_ready:
        launched.update(partial_launch=True, error='registered but not ready',
                        slow_start=dict(registered=True, slot_id=2, game_id='fixture',
                                        timeout=15, store=False))

    def run_cli(*args, **kwargs):
        if 'stop' in args:
            return dict(ok=True, output=json.dumps(
                dict(success=True, game_launch_id='old-launch', slot_id='old')))
        return dict(ok=child_ready, output=json.dumps(launched))

    ctx.hooks.run_cli = run_cli
    previous = _TEXT_INTERFACE[0]
    set_text_interface('mcp')
    try:
        result = handlers.handle_launch(ctx, dict(game_id='fixture', timeout=90,
            _stop_existing=True, _transport_deadline=305.0))
        text = mcp._mcp_result_text('launch', {}, result, 'text')
    finally:
        set_text_interface(previous)
    assert result['slot_id'] == 2 and ctx.client.slot_prefix == '/2'
    assert bound == (['credential-2'] if attaches else [])
    if child_ready and attaches:
        assert result['ok'] is True
        return
    assert result['partial_launch'] is True
    assert action_verdict(result['prior_stop']).kind == 'applied'
    assert result['prior_stop']['game_launch_id'] == 'old-launch'
    assert 'prior game was stopped' in text.lower() and 'slot 2' in text
    if not child_ready:
        assert result['launch_id'] == 'new-launch' and result['slow_start']['slot_id'] == 2
        assert result['recovery_attached'] is attaches
    if not attaches:
        assert 'session read failed' in text
        # Waiting picks the game up only for a client attached to its slot.
        assert 'wait()' not in text
    else:
        assert 'wait()' in text


def test_directory_sync_follows_replace_and_failure_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vnflight import credentials as cred_mod

    path = tmp_path / "s.json"
    binding = CredentialBinding("http://127.0.0.1:8385", "bridge-a")
    cred_mod.update_session(path, lambda value: None, initial=cred_mod.new_session(binding))
    calls: list[str] = []
    real_replace = os.replace

    def recorded_replace(source, target):
        calls.append("replace")
        real_replace(source, target)

    def failed_sync(_directory):
        calls.append("sync")
        raise PermissionError("directory sync failed")

    monkeypatch.setattr(cred_mod.os, "replace", recorded_replace)
    monkeypatch.setattr(cred_mod, "_session_sync_directory", failed_sync)
    with pytest.raises(PermissionError):
        cred_mod.update_session(path, lambda value: value.update(launcher_token="written"))
    assert calls == ["replace", "sync"]
    assert cred_mod.load_session(path)["launcher_token"] == "written"


def test_failed_session_mutation_leaves_file_untouched(tmp_path: Path) -> None:
    from vnflight import credentials as cred_mod

    path = tmp_path / "private" / "session.json"
    binding = CredentialBinding("http://127.0.0.1:8385", "bridge-a")
    reservation = {"game_id": "game-a", "slot_id": None, "slot_token": "x", "status": "pending"}
    cred_mod.update_session(
        path, lambda value: value["reservations"].update(a=reservation), initial=cred_mod.new_session(binding)
    )
    assert "a" in cred_mod.load_session(path)["reservations"]
    before = path.read_bytes()

    def failed_mutation(value):
        value["reservations"].clear()
        raise RuntimeError("interrupted update")

    with pytest.raises(RuntimeError, match="interrupted update"):
        cred_mod.update_session(path, failed_mutation)
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", ["session", "operator"])
def test_replacement_credential_file_is_protected_before_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from vnflight import credentials as cred_mod

    target = tmp_path / f"{kind}.json"
    binding = CredentialBinding("http://127.0.0.1:8385", "bridge-a")
    restricted: list[Path] = []
    original = cred_mod.restrict_private_file

    def restrict(path):
        assert Path(path).read_bytes() == b""
        original(path)
        restricted.append(Path(path))

    monkeypatch.setattr(cred_mod, "restrict_private_file", restrict)
    for _ in range(2):
        if kind == "session":
            cred_mod.update_session(target, lambda value: None, initial=cred_mod.new_session(binding))
        else:
            cred_mod.write_private_document(target, {"token": "test-secret"})
    assert len(restricted) == 2
    assert target.is_file()


@pytest.mark.parametrize("kind", ["session", "operator"])
def test_privacy_failure_preserves_original_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from vnflight import credentials as cred_mod

    target = tmp_path / f"{kind}.json"
    binding = CredentialBinding("http://127.0.0.1:8385", "bridge-a")

    def write_once():
        if kind == "session":
            cred_mod.update_session(target, lambda value: None, initial=cred_mod.new_session(binding))
        else:
            cred_mod.write_private_document(target, {"token": "test-secret"})

    write_once()
    original = target.read_bytes()

    def refused(path):
        assert Path(path).read_bytes() == b""
        raise PermissionError("ACL refused")

    monkeypatch.setattr(cred_mod, "restrict_private_file", refused)
    with pytest.raises(PermissionError, match="ACL refused"):
        write_once()
    assert target.read_bytes() == original
    assert {p.name for p in tmp_path.iterdir()} == {target.name, target.name + ".lock", ".credential-admission.lock"}


def test_retirement_unlinks_only_while_it_owns_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import credentials as cred_mod

    path = tmp_path / "gone.json"
    with cred_mod.session_lock(path):
        pass
    lock_marker = Path(str(path) + ".lock")
    native_unlink = Path.unlink
    observed: list[bool] = []

    def checked_unlink(target, *args, **kwargs):
        if target == lock_marker:
            with pytest.raises(cred_mod.SessionLockTimeout):
                with cred_mod._session_file_lock(tmp_path / ".credential-admission", 0):
                    pytest.fail("retirement does not own admission")
            observed.append(True)
        return native_unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", checked_unlink)
    assert cred_mod.prune_session_lock(path)
    assert observed == [True]


def test_mutation_opens_its_lock_only_under_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from vnflight import credentials as cred_mod

    path = tmp_path / "new.json"
    lock_marker = Path(str(path) + ".lock")
    native_open = os.open
    observed: list[bool] = []

    def checked_open(target, *args, **kwargs):
        if Path(target) == lock_marker:
            with pytest.raises(cred_mod.SessionLockTimeout):
                with cred_mod._session_file_lock(tmp_path / ".credential-admission", 0):
                    pytest.fail("writer opens a disposable inode outside admission")
            observed.append(True)
        return native_open(target, *args, **kwargs)

    monkeypatch.setattr(os, "open", checked_open)
    with cred_mod.session_lock(path):
        pass
    assert observed == [True]


class _LocalClaimSession:
    def __init__(self, path: Path, identity: str, data_dir: Path, status: str = "pending", principal=None):
        import copy
        from vnflight.credentials import Principal

        self.path = path
        self.data_dir = data_dir
        self.principal = Principal.OPERATOR if principal is None else principal
        self._copy = copy.deepcopy
        self.document = {"reservations": {identity: {"status": status, "game_id": "tq", "slot_id": 3}}}

    def refresh(self):
        return self._copy(self.document)

    def mutate(self, change):
        change(self.document)


def _setup_earlier_claim_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from vnflight import launch_execution as execution
    from vnflight.credentials import new_session, write_private_document
    from vnflight.launch_isolation import plan_launch

    monkeypatch.setattr(execution, "_install_claim_directory", lambda: tmp_path / "claims")
    exe = tmp_path / "Player Game" / "game.exe"
    (exe.parent / "game" / "saves").mkdir(parents=True)
    exe.touch()
    data = tmp_path / "data"
    old_path = data / "sessions" / "operator" / "old.json"
    document = new_session(CredentialBinding("http://127.0.0.1:8385", "old-bridge"))
    document["reservations"]["old"] = {"game_id": "tq", "slot_id": 3, "slot_token": "synthetic", "status": "claimed"}
    write_private_document(old_path, document)
    return execution, lambda: plan_launch('"' + str(exe) + '"', handoff="environment"), data, old_path


def test_claim_held_by_earlier_local_session_names_stop_command_and_matches_case_insensitively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution, make_plan, data, old_path = _setup_earlier_claim_env(tmp_path, monkeypatch)
    earlier = _LocalClaimSession(old_path, "old", data, "claimed")
    execution.execute_plan(make_plan(), earlier, "old", lambda *_: (os.getpid(), ""))
    current = _LocalClaimSession(data / "sessions" / "operator" / "new.json", "new", data)
    with pytest.raises(CredentialError) as refused:
        execution.execute_plan(make_plan(), current, "new", lambda *_: pytest.fail("spawn"))
    message = str(refused.value)
    assert "earlier session in this data folder" in message
    norm_old = os.path.normcase(os.path.realpath(old_path))
    assert execution.stop_command_for(norm_old, "tq") in message
    assert execution.local_session_running(current, "TQ") == (norm_old, 3)
    assert execution.local_session_running(current, "other") is None
    assert execution.local_session_running(earlier, "tq") is None


def test_claim_from_another_data_folder_keeps_operator_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution, make_plan, data, old_path = _setup_earlier_claim_env(tmp_path, monkeypatch)
    earlier = _LocalClaimSession(old_path, "old", data, "claimed")
    execution.execute_plan(make_plan(), earlier, "old", lambda *_: (os.getpid(), ""))
    other = _LocalClaimSession(tmp_path / "elsewhere" / "new.json", "new", tmp_path / "elsewhere")
    with pytest.raises(CredentialError, match="ask the operator") as refused:
        execution.execute_plan(make_plan(), other, "new", lambda *_: pytest.fail("spawn"))
    assert str(old_path) not in str(refused.value)


@pytest.mark.parametrize(
    "before,never_ran",
    [
        ({"status": "pending", "game_id": "tq", "slot_id": 3}, True),
        ({"status": "cancelled", "game_id": "tq", "slot_id": 3}, True),
        ({"status": "claimed", "game_id": "tq", "slot_id": 3, "process": {"pid": 1}}, False),
        ({"status": "pending", "game_id": "tq", "slot_id": 3, "process": {"pid": 1}}, False),
        ({"status": "pending", "game_id": "tq", "slot_id": 3, "launch_file": {"path": "x"}}, False),
    ],
)
def test_cli_stop_reports_no_game_running_across_reservation_states(
    monkeypatch: pytest.MonkeyPatch, capsys, before: dict[str, Any], never_ran: bool
) -> None:
    import argparse
    from types import SimpleNamespace as NS
    from vnflight import cli, launch_execution as execution

    runtime = NS(
        selected=lambda _target: ("x", dict(before)),
        refresh=lambda: {"reservations": {"x": dict(before)}},
        binding=NS(bridge_url="http://127.0.0.1:1"),
    )
    monkeypatch.setattr(cli, "_cli_runtime", lambda *a, **k: runtime)
    monkeypatch.setattr(cli, "stop_reservation", lambda *a, **k: 3)
    monkeypatch.setattr(execution, "local_session_running", lambda _rt, _game: ("C:/data/old.json", 3))
    args = argparse.Namespace(
        game="tq", target_slot=None, bridge_only=False, abandon_unverified=False, json=True, quiet=False
    )
    state = NS(
        data={},
        save=lambda: None,
        invalidate_continuation=lambda _key: None,
        set_cursor=lambda *a: None,
        set_deferred_events=lambda *a: None,
        set_delivered_action_events=lambda *a: None,
    )
    assert cli.cmd_stop(args, state) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt.get("no_game_running", False) is never_ran
    if never_ran:
        assert receipt["running_elsewhere"]["session_file"] == "C:/data/old.json"


def test_agent_and_private_sessions_never_see_another_session_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import secrets
    from vnflight.credentials import Principal, agent_session_path, new_session, write_private_document

    execution, make_plan, data, old_path = _setup_earlier_claim_env(tmp_path, monkeypatch)
    holder = agent_session_path(data, secrets.token_hex(24))
    document = new_session(CredentialBinding("http://127.0.0.1:8385", "bridge"), Principal.AGENT)
    document["reservations"]["a"] = {"game_id": "tq", "slot_id": 1, "slot_token": "synthetic", "status": "claimed"}
    write_private_document(holder, document)
    agent_a = _LocalClaimSession(holder, "a", data, "claimed", Principal.AGENT)
    execution.execute_plan(make_plan(), agent_a, "a", lambda *_: (os.getpid(), ""))
    for caller in (
        _LocalClaimSession(agent_session_path(data, secrets.token_hex(24)), "b", data, principal=Principal.AGENT),
        _LocalClaimSession(data / "sessions" / "operator" / "new.json", "b", data),
    ):
        with pytest.raises(CredentialError, match="ask the operator") as refused:
            execution.execute_plan(make_plan(), caller, "b", lambda *_: pytest.fail("spawn"))
        assert "session-file" not in str(refused.value) and str(holder) not in str(refused.value)
        assert execution.local_session_running(caller, "tq") is None


def test_earlier_local_session_rejects_dotdot_escape_and_accepts_operator_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execution, _make_plan, data, old_path = _setup_earlier_claim_env(tmp_path, monkeypatch)
    outside = data / "elsewhere" / "op.json"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(old_path.read_bytes())
    caller = _LocalClaimSession(data / "sessions" / "operator" / "new.json", "new", data)
    sneaky = str(data / "sessions" / "operator" / ".." / ".." / "elsewhere" / "op.json")
    assert execution._earlier_local_session(caller, {"session": sneaky}) is None
    assert execution._earlier_local_session(caller, {"session": str(old_path)}) == os.path.normcase(
        os.path.realpath(old_path)
    )


def test_explicit_source_install_refuses_new_bytes_pinned_by_unsupported_manifest(tmp_path: Path) -> None:
    import argparse
    import hashlib
    from vnflight import cli

    game = tmp_path / "owned" / "game"
    game.mkdir(parents=True)
    (tmp_path / "vnflight.rpy").write_text("init python:\n    _vnf_shim_api = 1\n", encoding="utf-8")
    source = tmp_path / "item.rpy"
    source.write_bytes(b"# first release\n")
    mod = {
        "file": source.name,
        "target": "vnf_item.rpy",
        "requires_shim_api": 1,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    adapted = {"game_dir": "owned", "launch": "owned.exe", "mods": [{"source": source.name, "target": mod["target"]}]}
    (tmp_path / "vnflight.json").write_text(
        json.dumps({"mods_manifest": "manifest.json", "games": {"adapted": adapted}}), encoding="utf-8"
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"manifest_version": 1, "games": {"adapted": {"mods": [mod]}}}), encoding="utf-8")
    args = argparse.Namespace(game="adapted", games_dir=str(tmp_path), yes=True, json=False)
    assert cli.cmd_install_shim(args, None) == 0
    assert (game / mod["target"]).read_bytes() == b"# first release\n"
    source.write_bytes(b"# second release\n")
    mod["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest.write_text(json.dumps({"manifest_version": 2, "games": {"adapted": {"mods": [mod]}}}), encoding="utf-8")
    assert cli.cmd_install_shim(args, None) == 1
    assert (game / mod["target"]).read_bytes() == b"# first release\n"


@pytest.mark.parametrize("version", [1, 2])
def test_explicit_adapter_reads_contract_only_from_supported_manifest_version(tmp_path: Path, version: int) -> None:
    import hashlib
    from vnflight import lib

    (tmp_path / "vnflight.rpy").write_text("init python:\n    _vnf_shim_api = 1\n", encoding="utf-8")
    source = tmp_path / "item.rpy"
    source.write_bytes(b"# local test adapter\n")
    mod = {
        "file": source.name,
        "target": "vnf_item.rpy",
        "requires_shim_api": 1,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    (tmp_path / "manifest.json").write_text(
        json.dumps({"manifest_version": version, "games": {"sample": {"mods": [mod]}}}), encoding="utf-8"
    )
    resolution = lib.resolve_game_mods(
        {}, "sample", {"mods": [{"source": "item.rpy", "target": "vnf_item.rpy"}]}, tmp_path, shim_path=tmp_path / "vnflight.rpy"
    )
    if version == 1:
        assert resolution.problems == [] and len(resolution.entries) == 1
    else:
        assert resolution.entries == [] and len(resolution.problems) == 1
        assert "Unsupported adapter manifest_version 2" in resolution.problems[0]


def test_cli_screenshot_failed_replace_keeps_previous_file_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import base64
    import errno
    from argparse import Namespace
    from types import SimpleNamespace as NS
    from vnflight import cli

    target = tmp_path / "shot.png"
    target.write_bytes(b"previous")
    session = NS(screenshot=lambda: base64.b64encode(b"new frame").decode())
    monkeypatch.setattr(cli, "_make_session", lambda _args, _state: session)
    real_replace = os.replace

    def failing_replace(_source, _destination):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli.os, "replace", failing_replace)
    args = Namespace(output=str(target), json=True)
    assert cli.cmd_screenshot(args, None) == 1
    assert target.read_bytes() == b"previous"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["shot.png"]
    monkeypatch.setattr(cli.os, "replace", real_replace)
    capsys.readouterr()
    assert cli.cmd_screenshot(args, None) == 0
    assert target.read_bytes() == b"new frame"


def test_double_failed_continuation_save_collapses_to_one_note(capsys) -> None:
    import errno
    from argparse import Namespace
    from types import SimpleNamespace as NS
    from vnflight import cli

    class Broken:
        def __getattr__(self, _name):
            def fail(*_args, **_kwargs):
                raise OSError(errno.ENOSPC, "No space left on device")

            return fail

    args = Namespace(json=True)
    session = NS(bridge_url="http://127.0.0.1:1", slot_prefix="/1", cursor=0)
    cli._save_session(session, args, Broken())
    cli._save_session(session, args, Broken())
    assert "No space left on device" in args._continuation_save_error
    print(json.dumps({"success": True}))
    assert cli._report_continuation_save_error(args, 0) == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {"success": True}
    assert "The command ran" in err and "No space left on device" in err
    with pytest.raises(OSError):
        cli._save_session(session, Namespace(json=True), Broken(), strict=True)
    assert cli._report_continuation_save_error(Namespace(), 0) == 0
