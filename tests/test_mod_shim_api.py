"""Install/download compatibility gates use the actual source shim before writing."""
from vnflight import cli_install
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from vnflight import cli, mod_fetch
from test_cli import _install_args, FakeClientState
from test_mod_fetch import snapshot


@pytest.mark.parametrize('required', [None, True, False, -1, 1.5, '1'])
def test_invalid_requirement_refuses_download_before_adapter_requests(monkeypatch, tmp_path, required):
    digest, calls = snapshot(monkeypatch, dict(file='sample.rpy', target='vnf_sample.rpy',
        sha256='0' * 64, requires_shim_api=required))
    with pytest.raises(ValueError, match='non-negative integer'):
        mod_fetch.fetch_mods_manifest('https://example.org/manifest.json', digest, tmp_path/'out')
    assert len(calls) == 1 and not (tmp_path/'out').exists()


@pytest.mark.parametrize('version,required,ok', [(None, 1, False), (0, 1, False),
    (1, 1, True), (2, 1, True), (1, 2, False), (None, 0, True)])
def test_fetch_checks_selected_source_before_publishing_snapshot(monkeypatch, tmp_path, version, required, ok):
    shim = tmp_path/'vnflight.rpy'
    shim.write_text('# legacy\n' if version is None else 'init -999 python:\n    _vnf_shim_api = %d\n' % version)
    data = b'init python:\n    pass\n'
    digest, calls = snapshot(monkeypatch, dict(file='sample.rpy', target='vnf_sample.rpy',
        sha256=hashlib.sha256(data).hexdigest(), requires_shim_api=required), data)
    dest = tmp_path/'out'
    if ok:
        result = mod_fetch.fetch_mods_manifest('https://example.org/manifest.json', digest, dest, shim_path=shim)
        assert result.exists() and (dest/'sample.rpy').read_bytes() == data
    else:
        with pytest.raises(ValueError, match='requires shim API'):
            mod_fetch.fetch_mods_manifest('https://example.org/manifest.json', digest, dest, shim_path=shim)
        assert len(calls) == 1 and not dest.exists()


@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('built', [False, True])
@pytest.mark.parametrize('version,required,ok', [(0, 1, False), (1, 1, True),
    (2, 1, True), (1, 2, False), (1, True, False)])
def test_install_refuses_whole_pair_or_installs_matching_source(tmp_path, capsys, explicit, built, version, required, ok):
    game = tmp_path/'mygame'/'game'
    game.mkdir(parents=True)
    installed = game/'vnflight.rpy'
    installed.write_bytes(b'old installed shim')
    target = game/'vnf_sample.rpy'
    target.write_bytes(b'old installed adapter')
    source = tmp_path/'vnflight.rpy'
    source.write_text('init -999 python:\n    _vnf_shim_api = %d\n' % version)
    adapter = tmp_path/'sample.rpy'
    adapter.write_bytes(b'# new adapter\n')
    entry = dict(file='sample.rpy', target='vnf_sample.rpy', requires_shim_api=required,
                 sha256=hashlib.sha256(adapter.read_bytes()).hexdigest())
    config = dict(games=dict(mygame=dict(game_dir='mygame')))
    if explicit:
        config['games']['mygame']['mods'] = [dict(source='sample.rpy', target='vnf_sample.rpy',
                                                requires_shim_api=required)]
    else:
        manifest = tmp_path/'manifest.json'
        manifest.write_text(json.dumps(dict(manifest_version=1, games=dict(mygame=dict(mods=[entry])))))
        config['mods_manifest'] = str(manifest)
    (tmp_path/'vnflight.json').write_text(json.dumps(config))
    if built:
        run = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1]/'dist/vnflight.py'),
            '--games-dir', str(tmp_path), '--yes', 'install-shim', 'mygame'],
            capture_output=True, text=True, timeout=30)
        code, output = run.returncode, run.stdout
    else:
        code = cli.cmd_install_shim(_install_args('mygame', tmp_path), FakeClientState())
        output = capsys.readouterr().out
    if ok:
        assert code == 0
        assert installed.read_bytes() == source.read_bytes() and target.read_bytes() == adapter.read_bytes()
    else:
        assert code == 1
        assert installed.read_bytes() == b'old installed shim'
        assert target.read_bytes() == b'old installed adapter'
        assert 'shim' in output


@pytest.mark.parametrize('declaration', ['True', 'int("1")', '-1', '1\n    _vnf_shim_api = 2'])
def test_invalid_source_declaration_is_not_executed_or_guessed(tmp_path, declaration):
    shim = tmp_path/'vnflight.rpy'
    shim.write_text('init python:\n    _vnf_shim_api = ' + declaration + '\n')
    with pytest.raises(ValueError, match='invalid _vnf_shim_api'):
        mod_fetch.validate_shim_api(dict(requires_shim_api=1), shim)


def test_install_checks_exact_copy_source_not_config_root_shim(tmp_path, monkeypatch):
    from test_cli import _make_install_root
    config = dict(games=dict(mygame=dict(game_dir='mygame', mods=[dict(
        source='mods/thing.rpy', target='vnf_thing.rpy', requires_shim_api=1)])))
    root, game_dir = _make_install_root(tmp_path, config=config)
    (root/'vnflight.rpy').write_text('init python:\n    _vnf_shim_api = 1\n')
    selected = tmp_path/'selected.rpy'
    selected.write_text('# legacy source actually selected for copying\n')
    monkeypatch.setattr(cli_install, 'shim_source_path', lambda _: selected)
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 1
    assert not (game_dir/'game'/'vnflight.rpy').exists()
    assert not (game_dir/'game'/'vnf_thing.rpy').exists()
