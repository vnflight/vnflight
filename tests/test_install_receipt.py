"""Installation intent must survive the real launch's stale-file check."""
import copy
import json
import os

import pytest

from vnflight import cli, lib
from test_cli import _make_install_root, _install_args, FakeClientState, _MOD_CONFIG


def install_fixture(tmp_path):
    config = copy.deepcopy(_MOD_CONFIG)
    config['games']['mygame']['always_on'] = True
    root, install = _make_install_root(tmp_path, config=config)
    (root / 'vnflight.rpy').write_text('# shim\n' + lib._ALWAYS_ON_FROM + '\n', encoding='utf-8')
    return root, install


@pytest.mark.parametrize('always_on', [False, True])
@pytest.mark.parametrize('no_mods', [False, True])
def test_explicit_install_intent_passes_launch_check(tmp_path, always_on, no_mods):
    root, install = install_fixture(tmp_path)
    (install / 'game').chmod(0o755)
    if no_mods:
        (root / 'mods' / 'thing.rpy').unlink()  # Documented escape from a broken adapter config.
        (install / 'game' / 'vnf_players_adapter.rpy').write_text('player content')
    args = _install_args('mygame', root, always_on=always_on, no_mods=no_mods)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    status = lib.shim_status('mygame', str(root))
    assert status['checked'] and status['ok'] and not status['unchecked'], status
    assert lib._shim_refusal(status, 'mygame') is None
    receipt = lib.read_install_receipt(install / 'game')
    assert receipt['always_on'] is always_on
    assert receipt['manage_adapters'] is not no_mods
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    if no_mods:
        assert (install / 'game' / 'vnf_players_adapter.rpy').read_text() == 'player content'


def test_plain_reinstall_preserves_explicit_activation_override(tmp_path):
    root, install = install_fixture(tmp_path)
    assert cli.cmd_install_shim(_install_args('mygame', root, always_on=False), FakeClientState()) == 0
    with (root / 'vnflight.rpy').open('a', encoding='utf-8') as output:
        output.write('# upgraded shim\n')
    assert not lib.shim_status('mygame', str(root))['ok']
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    assert lib.read_install_receipt(install / 'game')['always_on'] is False
    assert lib.shim_status('mygame', str(root))['ok']


def test_plain_reinstall_resumes_adapter_management(tmp_path):
    root, install = install_fixture(tmp_path)
    assert cli.cmd_install_shim(_install_args('mygame', root, no_mods=True), FakeClientState()) == 0
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    assert lib.read_install_receipt(install / 'game')['manage_adapters'] is True
    adapter = install / 'game' / 'vnf_thing.rpy'
    adapter.write_text('changed adapter')
    assert 'vnf_thing.rpy' in lib.shim_status('mygame', str(root))['stale']


@pytest.mark.parametrize('damage', ['json', 'shape', 'shim', 'source'])
def test_receipt_never_approves_unknown_shim_bytes_and_reinstall_repairs_it(tmp_path, damage):
    root, install = install_fixture(tmp_path)
    args = _install_args('mygame', root, always_on=False)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    receipt = install / 'game' / lib.INSTALL_RECEIPT_NAME
    if damage == 'json': receipt.write_text('{')
    elif damage == 'shape': receipt.write_text(json.dumps({'always_on': False}))
    elif damage == 'shim': (install / 'game' / 'vnflight.rpy').write_text('other shim')
    else: (root / 'vnflight.rpy').write_text(lib._ALWAYS_ON_FROM + '\n# version two')
    status = lib.shim_status('mygame', str(root))
    assert status['checked'] and not status['ok'] and lib._shim_refusal(status, 'mygame'), status
    refusal, _warning = lib.shim_report('mygame', str(root))
    assert refusal
    if status.get('reason'):
        assert status['reason'] in refusal
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    assert lib.shim_status('mygame', str(root))['ok']


@pytest.mark.parametrize('always_on', [False, True])
def test_plain_reinstall_repairs_an_installed_shim_that_does_not_decode(tmp_path, always_on):
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    (root / 'vnflight.rpy').write_text('# shim\n' + lib._ALWAYS_ON_FROM + '\n', encoding='utf-8')
    assert cli.cmd_install_shim(_install_args('mygame', root, always_on=always_on), FakeClientState()) == 0
    shim = install / 'game' / 'vnflight.rpy'
    expected = shim.read_bytes()
    with shim.open('ab') as output:
        output.write(bytes([0xFF]))
    assert not lib.shim_status('mygame', str(root))['ok']
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    assert shim.read_bytes() == expected
    assert lib.read_install_receipt(install / 'game')['always_on'] is always_on
    assert lib.shim_status('mygame', str(root))['ok']


def test_unreadable_installed_shim_asks_for_an_explicit_activation_option(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    root, install = _make_install_root(tmp_path, config=_MOD_CONFIG)
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    (install / 'game' / lib.INSTALL_RECEIPT_NAME).unlink()
    shim = install / 'game' / 'vnflight.rpy'
    before = shim.read_bytes()
    read_bytes = Path.read_bytes
    def unreadable(path):
        if path == shim:
            raise PermissionError('locked')
        return read_bytes(path)
    monkeypatch.setattr(Path, 'read_bytes', unreadable)
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 1
    out = capsys.readouterr().out
    assert '--always-on' in out and '--no-always-on' in out and 'Traceback' not in out
    monkeypatch.undo()
    assert shim.read_bytes() == before


def test_receipt_publish_failure_rolls_back_shim_and_adapters(tmp_path, monkeypatch):
    root, install = install_fixture(tmp_path)
    args = _install_args('mygame', root)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    game = install / 'game'
    before = {path.name: path.read_bytes() for path in game.iterdir()}
    for path in (root / 'vnflight.rpy', root / 'mods' / 'thing.rpy'):
        with path.open('a', encoding='utf-8') as output: output.write('# new version\n')
    original = os.replace
    def fail_receipt(source, target):
        if os.fspath(target) == os.fspath(game / lib.INSTALL_RECEIPT_NAME):
            raise PermissionError('receipt locked')
        original(source, target)
    monkeypatch.setattr(cli.os, 'replace', fail_receipt)
    assert cli.cmd_install_shim(args, FakeClientState()) == 1
    assert {path.name: path.read_bytes() for path in game.iterdir()} == before


class _HeldOpen:
    """Keep one file from being removed, as a running game does on Windows.

    On Windows a separate process holds the file open, and the real unlink
    fails. POSIX lets anyone remove an open file, so there the same refusal
    is injected for that one path.
    """

    def __init__(self, path, monkeypatch):
        self.path, self.monkeypatch, self.process = path, monkeypatch, None

    def __enter__(self):
        if os.name == 'nt':
            import subprocess
            import sys
            self.process = subprocess.Popen(
                [sys.executable, '-c', 'import sys; f = open(sys.argv[1], "rb"); '
                 'print("held", flush=True); sys.stdin.read()', str(self.path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            assert self.process.stdout.readline().strip() == 'held'
        else:
            import pathlib
            original = pathlib.Path.unlink
            held = os.path.abspath(self.path)
            def unlink(path, *args, **kwargs):
                if os.path.abspath(path) == held:
                    raise PermissionError(13, 'The file is in use', str(path))
                return original(path, *args, **kwargs)
            self.monkeypatch.setattr(pathlib.Path, 'unlink', unlink)
        return self

    def __exit__(self, *exc):
        if self.process is not None:
            self.process.stdin.close()
            self.process.wait(timeout=10)
        else:
            self.monkeypatch.undo()


@pytest.mark.parametrize('held_name', ['vnflight.rpyc', 'cache/bytecode-312.rpyb'])
def test_an_uncleared_compiled_cache_refuses_the_install_and_a_rerun_retries(
        tmp_path, monkeypatch, capsys, held_name):
    # A running game on Windows kept the old vnflight.rpyc open: the install
    # replaced the shim, could not remove the compiled copy, and exited 0;
    # the rerun then said "already up to date" and left the stale file.
    root, install = install_fixture(tmp_path)
    args = _install_args('mygame', root)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    game = install / 'game'
    with (root / 'vnflight.rpy').open('a', encoding='utf-8') as output:
        output.write('# upgraded shim\n')
    compiled = {name: game / name for name in ('vnflight.rpyc', 'cache/bytecode-312.rpyb', 'cache/screens.rpyb')}
    (game / 'cache').mkdir()
    for path in compiled.values():
        path.write_bytes(b'stale compiled code')
    installed = (game / 'vnflight.rpy').read_bytes()
    receipt = (game / lib.INSTALL_RECEIPT_NAME).read_bytes()
    capsys.readouterr()

    with _HeldOpen(compiled[held_name], monkeypatch):
        assert cli.cmd_install_shim(args, FakeClientState()) == 1
    out = capsys.readouterr().out
    assert held_name in out and 'Close the game' in out and 'install-shim mygame again' in out, out
    # Nothing was replaced, so the old install still describes the game.
    assert (game / 'vnflight.rpy').read_bytes() == installed
    assert (game / lib.INSTALL_RECEIPT_NAME).read_bytes() == receipt
    assert compiled[held_name].exists()

    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    out = capsys.readouterr().out
    assert 'already up to date' not in out and held_name in out, out
    assert not any(path.exists() for path in compiled.values())
    assert (game / 'vnflight.rpy').read_bytes() != installed
    assert lib.shim_status('mygame', str(root))['ok']
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    assert 'already up to date' in capsys.readouterr().out
