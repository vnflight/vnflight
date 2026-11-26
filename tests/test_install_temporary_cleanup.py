"""Disposable installer copies are cleaned without touching recovery data."""
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from vnflight import cli


def test_failed_publish_discards_readonly_backup(tmp_path, monkeypatch):
    source, target = tmp_path / 'source.rpy', tmp_path / 'installed.rpy'
    source.write_bytes(b'new script')
    target.write_bytes(b'previous script')
    target.chmod(stat.S_IREAD)
    original_replace = cli.os.replace
    failure = PermissionError('installed file is read-only')

    def replace(source, destination):
        if Path(destination) == target:
            raise failure
        return original_replace(source, destination)

    monkeypatch.setattr(cli.os, 'replace', replace)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._install_script_set([(source, target, False)], [])
        assert caught.value is failure
        assert target.read_bytes() == b'previous script'
        assert not target.stat().st_mode & stat.S_IWUSR
        assert source.read_bytes() == b'new script'
        assert not list(tmp_path.glob('.vnflight-install-*'))
    finally:
        # Only make this test's files removable by the fixture runner.
        for path in [target] + list(tmp_path.glob('.vnflight-install-*')):
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


def test_failed_preparation_discards_readonly_staged_source(tmp_path, monkeypatch):
    source, target = tmp_path / 'source.rpy', tmp_path / 'installed.rpy'
    source.write_bytes(b'read-only source')
    source.chmod(stat.S_IREAD)
    target.write_bytes(b'previous script')
    original_chmod = cli.os.chmod
    failure = PermissionError('temporary attribute write failed')
    failures = []

    def chmod(path, mode, **kwargs):
        # copystat first applies the source's read-only mode. Fail the later
        # attempt to make that staged file writable, as a transient lock can.
        if (Path(path).name.startswith('.vnflight-install-')
                and mode & stat.S_IWUSR and not failures):
            failures.append(path)
            raise failure
        return original_chmod(path, mode, **kwargs)

    monkeypatch.setattr(cli.os, 'chmod', chmod)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._replace_installed_script(source, target)
        assert caught.value is failure and len(failures) == 1
        assert target.read_bytes() == b'previous script'
        assert not source.stat().st_mode & stat.S_IWUSR
        assert not list(tmp_path.glob('.vnflight-install-*'))
    finally:
        for path in [source] + list(tmp_path.glob('.vnflight-install-*')):
            original_chmod(path, path.stat().st_mode | stat.S_IWUSR)


def test_discard_never_changes_a_hardlink_target(tmp_path, monkeypatch):
    original = tmp_path / 'another-install.rpy'
    original.write_bytes(b'another installation')
    staged = tmp_path / '.vnflight-install-linked'
    os.link(original, staged)
    original.chmod(stat.S_IREAD)
    mode = original.stat().st_mode
    unlink = Path.unlink
    failure = PermissionError('read-only linked file')

    def locked(path, *args, **kwargs):
        if path == staged:
            raise failure
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', locked)
    try:
        with pytest.raises(PermissionError) as caught:
            cli._discard_install_temporary(staged)
        assert caught.value is failure
        assert original.stat().st_mode == mode
        assert original.read_bytes() == b'another installation'
        assert staged.exists()
    finally:
        original.chmod(mode | stat.S_IWUSR)


def test_discard_never_recurses_into_a_directory(tmp_path, monkeypatch):
    staged = tmp_path / '.vnflight-install-directory'
    staged.mkdir()
    (staged / 'keep').write_bytes(b'untouched')
    before = staged.stat().st_mode
    failure = PermissionError('directory cannot be unlinked')
    monkeypatch.setattr(Path, 'unlink', lambda *args, **kw: (_ for _ in ()).throw(failure))
    with pytest.raises(PermissionError) as caught:
        cli._discard_install_temporary(staged)
    assert caught.value is failure
    assert staged.stat().st_mode == before
    assert (staged / 'keep').read_bytes() == b'untouched'


@pytest.mark.parametrize('attributes', [0, stat.FILE_ATTRIBUTE_READONLY | stat.FILE_ATTRIBUTE_REPARSE_POINT])
def test_discard_does_not_clear_attributes_for_locks_or_reparse_points(tmp_path, monkeypatch, attributes):
    staged = tmp_path / '.vnflight-install-guarded'
    staged.write_bytes(b'unchanged')
    failure = PermissionError('cannot unlink')
    info = SimpleNamespace(st_mode=stat.S_IFREG | stat.S_IREAD, st_nlink=1,
                           st_file_attributes=attributes)
    calls = []

    def unlink(path):
        calls.append(path)
        raise failure

    def chmod(*args, **kwargs):
        pytest.fail('cleanup must not change these attributes')

    monkeypatch.setattr(Path, 'unlink', unlink)
    monkeypatch.setattr(Path, 'lstat', lambda path: info)
    monkeypatch.setattr(Path, 'chmod', chmod)
    with pytest.raises(PermissionError) as caught:
        cli._discard_install_temporary(staged)
    assert caught.value is failure and calls == [staged]
    assert staged.read_bytes() == b'unchanged'


def test_failed_rollback_keeps_readonly_recovery_copy(tmp_path, monkeypatch):
    source, target, adapter = [tmp_path / name for name in ('source', 'shim', 'adapter')]
    source.write_bytes(b'new script')
    target.write_bytes(b'old shim')
    adapter.write_bytes(b'old adapter')
    copy, replace = cli.shutil.copy2, cli.os.replace
    published = []

    def readonly_backup(source, destination, *args, **kwargs):
        result = copy(source, destination, *args, **kwargs)
        if Path(source) == target:
            Path(destination).chmod(stat.S_IREAD)
        return result

    def locked(source, destination):
        if destination == adapter or (destination == target and published):
            raise PermissionError('target locked')
        if destination == target:
            published.append(target)
        return replace(source, destination)

    monkeypatch.setattr(cli.shutil, 'copy2', readonly_backup)
    monkeypatch.setattr(cli.os, 'replace', locked)
    try:
        with pytest.raises(OSError, match='rollback incomplete') as caught:
            cli._install_script_set([(source, target, False), (source, adapter, False)], [])
        retained = list(tmp_path.glob('.vnflight-install-*'))
        assert len(retained) == 1
        assert retained[0].read_bytes() == b'old shim'
        assert not retained[0].stat().st_mode & stat.S_IWUSR
        assert str(retained[0]) in str(caught.value)
        assert target.read_bytes() == b'new script' and adapter.read_bytes() == b'old adapter'
    finally:
        for path in tmp_path.glob('.vnflight-install-*'):
            path.chmod(path.stat().st_mode | stat.S_IWUSR)
