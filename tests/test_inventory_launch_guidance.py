"""Launch guidance describes the authority and installation actually present."""
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, lib, session_runtime
from vnflight.credentials import CredentialError, Principal
from test_cli import _install_args, FakeClientState
from test_install_receipt import install_fixture


@pytest.mark.parametrize("override", [False, True])
def test_missing_shim_cannot_be_repaired_by_a_stale_override(tmp_path, monkeypatch, override):
    root, install = install_fixture(tmp_path)
    shim = install / "game/vnflight.rpy"
    shim.unlink(missing_ok=True)
    monkeypatch.setenv(lib.ALLOW_STALE_SHIM_ENV, "1" if override else "0")
    refusal, _ = lib.shim_report("mygame", str(root))
    assert "no installed vnflight shim" in refusal
    assert "install-shim mygame" in refusal
    assert "stale" not in refusal and lib.ALLOW_STALE_SHIM_ENV not in refusal


def test_receipt_activation_wins_over_a_later_config_change(tmp_path):
    root, install = install_fixture(tmp_path)
    # The fixture config asks for always-on, but the explicit install does not.
    assert cli.cmd_install_shim(_install_args("mygame", root, always_on=False), FakeClientState()) == 0
    result = lib.shim_status("mygame", str(root))
    assert result["ok"] is True
    assert result["installation"]["always_on"] is False


def test_delegated_launch_names_its_missing_capability_without_asking_for_admin():
    runtime = NS(principal=Principal.AGENT, credentials=NS(launcher=None),
                 client=lambda *a: pytest.fail("must not attempt operator authority"))
    with pytest.raises(CredentialError, match="delegated session") as raised:
        session_runtime.SessionRuntime.ensure_launcher(runtime)
    assert "launch authority" in str(raised.value)
    assert "no admin" not in str(raised.value)


def test_unlocated_store_install_requires_configuration_before_reinstall(tmp_path, monkeypatch):
    monkeypatch.setattr(lib, "shim_report", lambda *a: (None, None))
    monkeypatch.setattr(lib, "discover_games", lambda *a: [dict(id="owned", launch_cmd="steam://run/1")])
    monkeypatch.setattr(lib, "_find_game_install_path", lambda *a: None)
    with pytest.raises(CredentialError, match="game_dir") as raised:
        session_runtime.prepare_session_launch("owned", str(tmp_path))
    assert "containing game/" in str(raised.value)
    assert "always-on shim" not in str(raised.value)
