"""Executable specification for session discovery, launch handoff, stop outcomes, and claim isolation.

Split from ``tests/test_credentials_session_spec.py`` (move-only Wave T1).
"""
from __future__ import annotations
from format_helpers import patch_text_interface
from vnflight import cli_install
from vnflight import lifecycle_handlers
import argparse
from vnflight import credentials as c
from vnflight.credentials import (
    agent_session_path,
    credential_bridge_url,
    load_session,
    operator_session_path,
    record_has_no_handoff,
    record_is_settled,
    write_private_document,
)
import errno
import re
from vnflight.credentials import Credential, CredentialBinding
from vnflight.lib import LAUNCH_FILE_NAME
from host_spec_helpers import _assert_private_dacl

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
from vnflight import cli, handlers, lib, mcp
from vnflight.cli import _cli_state_key
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError, Principal, new_session, update_session
from vnflight.format import set_text_interface
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import ClientState
from vnflight.session_runtime import open_session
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
                assert "is not running in this session" in msg_e

        # Unresolved slot when reservations={} stops before get_cursor
        runtime.mutate(lambda d: d.update(active_reservation=None, reservations={}))
        st_u = ClientState(str(tmp_path / "unres"))
        with monkeypatch.context() as mp:
            mp.setattr(st_u, "get_cursor", lambda *_a: pytest.fail("Unscoped session used"))
            for hint in ("missing", None):
                with pytest.raises(ValueError, match="is not running" if hint else "No active reservation"):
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


import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from typing import Any
import pytest
from hypothesis import settings
from vnflight import archive_retention as retention, bridge as bridge_mod, cli, lib, session_runtime
from vnflight.action_outcome import action_verdict
from vnflight.client import BridgeClient
from vnflight.credentials import CredentialError
from vnflight.lib import ClientState, _launch_file_awaiting_claim, _load_config_with_error, cli_command_hint, generate_prompt
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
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
    retained, = inst1.glob(".vnflight-adapter-backup-*")
    assert {p.name for p in retained.iterdir()} == {"vnf_old.rpy", "vnf_old.rpyc", "vnf_orphan.rpyc"}
    assert all(p.read_text(encoding="utf-8") == "old adapter" for p in retained.iterdir())
    assert (g1 / "player_script.rpy").read_text(encoding="utf-8") == "player content" and lib.shim_status("mygame", str(root1))["ok"]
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
