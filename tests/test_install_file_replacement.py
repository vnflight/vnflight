"""An install replaces directory entries, never writes through hardlinks."""
import os
import pytest
from vnflight import cli
from test_cli import _make_install_root, _install_args, FakeClientState, _MOD_CONFIG


def test_install_does_not_modify_other_hardlinks(tmp_path):
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    originals = []
    for name in ("vnflight.rpy", "vnf_thing.rpy"):
        original = tmp_path / name
        original.write_bytes(b"other game's script\n")
        os.link(original, install / "game" / name)
        originals.append(original)
    assert cli.cmd_install_shim(_install_args("mygame", root), FakeClientState()) == 0
    assert all(path.read_bytes() == b"other game's script\n" for path in originals)
    assert (install / "game" / "vnflight.rpy").read_bytes() == (root / "vnflight.rpy").read_bytes()


def test_extra_adapter_name_hardlinked_to_a_configured_one_is_removed(tmp_path):
    from vnflight import lib
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    args = _install_args("mygame", root)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    game = install / "game"
    extra = game / "vnf_old.rpy"
    os.link(game / "vnf_thing.rpy", extra)
    assert "vnf_old.rpy" in lib.shim_status("mygame", str(root))["stale"]
    (root / "mods" / "thing.rpy").write_text("# mod v2\n", encoding="utf-8")
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    assert not extra.exists()
    assert (game / "vnf_thing.rpy").read_bytes() == (root / "mods" / "thing.rpy").read_bytes()
    status = lib.shim_status("mygame", str(root))
    assert status["checked"] and status["ok"] and status["stale"] == []


def test_invalid_always_on_patch_preserves_installed_file(tmp_path):
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    target = install / "game" / "vnflight.rpy"
    target.write_bytes(b"previous valid shim\n")
    assert cli.cmd_install_shim(_install_args("mygame", root, always_on=True), FakeClientState()) == 1
    assert target.read_bytes() == b"previous valid shim\n"


def test_replace_failure_preserves_target_and_removes_staging(tmp_path, monkeypatch):
    source, target = tmp_path / "source.rpy", tmp_path / "target.rpy"
    source.write_bytes(b"replacement")
    target.write_bytes(b"original")
    def refused(*args):
        raise PermissionError("target is locked")
    monkeypatch.setattr(cli.os, "replace", refused)
    with pytest.raises(PermissionError):
        cli._replace_installed_script(source, target)
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".vnflight-install-*"))


def test_always_on_is_prepared_before_replacing_source_hardlink(tmp_path):
    source, target = tmp_path / "source.rpy", tmp_path / "target.rpy"
    original = ("# example\r\n" + cli._ALWAYS_ON_FROM + "\r\n").encode()
    source.write_bytes(original)
    os.link(source, target)
    cli._replace_installed_script(source, target, always_on=True)
    assert source.read_bytes() == original
    assert target.read_bytes() == original.replace(cli._ALWAYS_ON_FROM.encode(), cli._ALWAYS_ON_TO.encode(), 1)


@pytest.mark.parametrize("existing", [False, True])
def test_later_adapter_failure_rolls_back_earlier_shim(tmp_path, monkeypatch, existing):
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    target = install / "game" / "vnflight.rpy"
    if existing:
        target.write_bytes(b"old shim")
    adapter = install / "game" / "vnf_thing.rpy"
    adapter.write_bytes(b"old adapter")
    replace = cli.os.replace
    def fail_adapter(source, destination):
        if os.fspath(destination) == os.fspath(adapter):
            raise PermissionError("locked adapter")
        return replace(source, destination)
    monkeypatch.setattr(cli.os, "replace", fail_adapter)
    assert cli.cmd_install_shim(_install_args("mygame", root), FakeClientState()) == 1
    assert target.read_bytes() == b"old shim" if existing else not target.exists()
    assert adapter.read_bytes() == b"old adapter"


def test_obsolete_removal_failure_restores_replaced_and_removed_files(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "shim.rpy"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    first, second = tmp_path / "vnf_old.rpy", tmp_path / "vnf_old.rpyc"
    first.write_bytes(b"source")
    second.write_bytes(b"compiled")
    from pathlib import Path
    unlink = Path.unlink
    def refused(path, *args, **kwargs):
        if path == second:
            raise PermissionError("locked compiled adapter")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", refused)
    with pytest.raises(PermissionError):
        cli._install_script_set([(source, target, False)], [first, second])
    assert target.read_bytes() == b"old"
    assert first.read_bytes() == b"source"
    assert second.read_bytes() == b"compiled"
    assert not list(tmp_path.glob(".vnflight-install-*"))


def test_failed_rollback_keeps_original_backup(tmp_path, monkeypatch):
    source, target, adapter = tmp_path / "source", tmp_path / "shim", tmp_path / "adapter"
    source.write_bytes(b"new")
    target.write_bytes(b"old shim")
    adapter.write_bytes(b"old adapter")
    replace = cli.os.replace
    published = []
    def fail(source, destination):
        if destination == adapter or (destination == target and published):
            raise PermissionError("locked")
        if destination == target:
            published.append(target)
        return replace(source, destination)
    monkeypatch.setattr(cli.os, "replace", fail)
    with pytest.raises(OSError, match="rollback incomplete") as error:
        cli._install_script_set([(source, target, False), (source, adapter, False)], [])
    backups = list(tmp_path.glob(".vnflight-install-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == b"old shim"
    assert str(backups[0]) in str(error.value)
    assert adapter.read_bytes() == b"old adapter"

@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('after_replace', [False, True])
def test_install_interrupt_restores_original_even_at_replace_boundary(tmp_path, monkeypatch, existing, after_replace):
    from pathlib import Path
    source, target = tmp_path / 'new', tmp_path / 'shim'
    source.write_bytes(b'new')
    if existing: target.write_bytes(b'old')
    original = cli.os.replace
    calls = []
    def interrupt(src, dst):
        if Path(dst) == target and not calls:
            calls.append(True)
            if after_replace: original(src, dst)
            raise KeyboardInterrupt()
        return original(src, dst)
    monkeypatch.setattr(cli.os, 'replace', interrupt)
    with pytest.raises(KeyboardInterrupt): cli._install_script_set([(source, target, False)], [])
    assert target.read_bytes() == b'old' if existing else not target.exists()
    assert not list(tmp_path.glob('.vnflight-install-*'))
