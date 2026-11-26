"""Configuration mistakes must not silently change launch/install behavior."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from vnflight import cli, lib, session_runtime
from vnflight.credentials import CredentialError
from test_cli import _make_install_root, _install_args, FakeClientState
from test_diagnostic_paths import prepared_game


@pytest.mark.parametrize('config,field', [
    ({'gmaes': {}}, 'gmaes'),
    ({'profiels': {}}, 'profiels'),
    ({'mods_manfiest': 'manifest.json'}, 'mods_manfiest'),
    ({'games': {'owned': {'handof': 'environment'}}}, 'games.owned.handof'),
    ({'games': {'owned': {'default_profle': 'turbo'}}}, 'games.owned.default_profle'),
    ({'games': {'owned': {'debgu': True}}}, 'games.owned.debgu'),
    ({'games': {'owned': {'launch': ['owned.exe']}}}, 'games.owned.launch'),
    ({'games': {'owned': {'game_dir': 12}}}, 'games.owned.game_dir'),
    ({'games': {'owned': {'name': None}}}, 'games.owned.name'),
    ({'games': {'owned': {'briefing_text': []}}}, 'games.owned.briefing_text'),
    ({'games': {'owned': {'default_profile': {}}}}, 'games.owned.default_profile'),
    ({'games': {'owned': {'debug_logs': False}}}, 'games.owned.debug_logs'),
    ({'games': {'owned': {'adapters': []}}}, 'games.owned.adapters'),
    ({'games': {'owned': {'mods': {}}}}, 'games.owned.mods'),
    ({'games': {'owned': {'handoff': 'enviroment'}}}, 'games.owned.handoff'),
    ({'games': {'owned': {'isolated_handoff': True}}}, 'games.owned.isolated_handoff'),
    ({'mods_manifest': 17}, 'mods_manifest'),
    ({'mods_snapshot': []}, 'mods_snapshot'),
    ({'mods_snapshot': {'url': False, 'sha256': 'a' * 64}}, 'mods_snapshot.url'),
    ({'mods_snapshot': {'url': 'https://example.test/manifest.json', 'sha265': 'a' * 64}}, 'mods_snapshot.sha265'),
])
def test_invalid_config_fields_refuse_instead_of_falling_back(tmp_path, config, field):
    path = tmp_path / 'vnflight.json'
    path.write_text(json.dumps(config), encoding='utf-8')
    # Invalid "games" spelling must not turn on automatic discovery.
    (tmp_path / 'accidental' / 'game').mkdir(parents=True)
    (tmp_path / 'accidental' / 'game' / 'vnflight.rpy').touch()
    loaded, error = lib._load_config_with_error(str(tmp_path))
    assert loaded is None
    assert str(path) in error and field in error
    with pytest.raises(ValueError):
        lib.discover_games(str(tmp_path))


def test_config_metadata_and_registered_adapter_profile_values_are_opaque(tmp_path):
    config = dict(
        _operator_notes={'anything': [1, None]}, bridge_script='bridge.py',
        mods_snapshot=dict(url='https://example.test/manifest.json', sha256='a' * 64,
                           _publisher_notes='kept'),
        games={'owned': dict(name='Owned', launch='owned.exe', isolated_launch='private.exe',
                            game_dir='owned', handoff='environment', isolated_handoff='environment',
                            briefing='briefing.md', briefing_text='Owned game', default_profile='owned',
                            debug_logs='logs', adapters='owned', mods=[],
                            journal=False, journal_scope='agent', overlay={'custom': []},
                            default_hints=['owned'], hint_sets={'owned': []},
                            _operator_tag='kept'),
               '_disabled_example': {'handof': 'still documentation'}},
        profiles={'owned': {'adapter_option': {'native': [1, 2]}, 'text_cps': '45'},
                  '_comment': 'A profile key belongs to its runtime setting registry'})
    (tmp_path / 'vnflight.json').write_text(json.dumps(config), encoding='utf-8')
    assert lib._load_config_with_error(str(tmp_path)) == (config, None)


def test_shipped_config_template_remains_valid(tmp_path):
    template = Path(__file__).resolve().parents[1] / 'vnflight.default.json'
    raw = template.read_text(encoding='utf-8')
    (tmp_path / 'vnflight.json').write_text(raw, encoding='utf-8')
    assert lib._load_config_with_error(str(tmp_path)) == (json.loads(raw), None)


@pytest.mark.parametrize('field,value', [
    ('debug', 'false'), ('debug', 0), ('debug', []),
    ('always_on', 'true'), ('always_on', 1), ('always_on', None),
    ('move_host_pointer', 'false'), ('infer_endings', 'false'),
    ('multi_instance', 'true'),
    ('install_shim_flags', '--always-on'), ('install_shim_flags', None),
    ('install_shim_flags', ['--always_on']), ('install_shim_flags', [True]),
    ('install_shim_flags', ['--no-mods', '--unknown']),
])
def test_invalid_launch_options_name_the_config_field(tmp_path, field, value):
    path = tmp_path / 'vnflight.json'
    path.write_text(json.dumps({'games': {'owned': {field: value}}}), encoding='utf-8')
    config, error = lib._load_config_with_error(str(tmp_path))
    assert config is None
    assert str(path) in error and 'games.owned.' + field in error
    with pytest.raises(ValueError, match='games.owned.' + field):
        lib.discover_games(str(tmp_path))


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('flags', [[], ['--always-on'], ['--no-mods'], ['--always-on', '--no-mods']])
def test_valid_launch_flags_preserve_shared_config_and_profile_fields(tmp_path, enabled, flags):
    entry = dict(debug=enabled, always_on=enabled, move_host_pointer=enabled,
                 infer_endings=enabled, multi_instance=enabled,
                 install_shim_flags=flags, overlay={'title': 'owned'},
                 default_hints=['owned'], hint_sets={'owned': []})
    config = dict(bridge_script='owned bridge.py', games={'owned': entry,
                  '_example': {'debug': 'disabled documentation example'}},
                  profiles={'owned': {'auto_advance': 'false', 'text_cps': '45'}})
    (tmp_path / 'vnflight.json').write_text(json.dumps(config), encoding='utf-8')
    assert lib._load_config_with_error(str(tmp_path)) == (config, None)
    assert lib.game_wants_always_on(entry) is (enabled or '--always-on' in flags)


@pytest.mark.parametrize('field,value', [('always_on', 'true'), ('install_shim_flags', ['--always_on'])])
def test_bad_install_flag_refuses_before_replacing_scripts(tmp_path, capsys, field, value):
    config = {'games': {'mygame': {'game_dir': 'mygame', 'mods': [], field: value}}}
    root, install = _make_install_root(tmp_path, config=config)
    target = install / 'game' / 'vnflight.rpy'
    target.write_bytes(b'previous installation')
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 1
    output = capsys.readouterr()
    assert 'games.mygame.' + field in output.out + output.err
    assert target.read_bytes() == b'previous installation'
    assert not (install / 'game' / lib.INSTALL_RECEIPT_NAME).exists()


@pytest.mark.parametrize('value', ['false', 'true', 0, 1, [], {}])
@pytest.mark.parametrize('explicit', [False, True])
def test_launch_debug_is_not_coerced_before_environment_handoff(tmp_path, monkeypatch, value, explicit):
    prepared = prepared_game(tmp_path, None)
    prepared['game']['debug'] = False if explicit else value
    monkeypatch.setattr(session_runtime, 'build_child_env',
                        lambda *args, **kwargs: pytest.fail('invalid debug reached handoff'))
    with pytest.raises(CredentialError, match='debug must be a boolean'):
        session_runtime.prepare_launch_options(prepared, 'http://127.0.0.1:8385',
                                               debug=value if explicit else None)


@pytest.mark.parametrize('verb', ['games', 'launch', 'install-shim'])
def test_cli_reports_bad_boolean_before_creating_a_bridge_or_installing(tmp_path, verb):
    config = {'games': {'mygame': {'game_dir': 'mygame', 'debug': 'false', 'mods': []}}}
    root, install = _make_install_root(tmp_path, config=config)
    target = install / 'game' / 'vnflight.rpy'
    target.write_bytes(b'keep installed script')
    data = tmp_path / 'runtime-data'
    env = {key: value for key, value in os.environ.items() if not key.startswith('VNFLIGHT_')}
    env.update(VNFLIGHT_DATA_DIR=str(data), PYTHONIOENCODING='utf-8',
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    result = subprocess.run([sys.executable, '-B', '-m', 'vnflight.cli', '--games-dir',
                             str(root), '--yes', '--json', verb,
                             *([] if verb == 'games' else ['mygame'])],
                            env=env, cwd=tmp_path, capture_output=True,
                            text=True, encoding='utf-8', timeout=30)
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert 'games.mygame.debug' in output and 'vnflight.json' in output
    assert 'Traceback' not in output
    assert target.read_bytes() == b'keep installed script'
    assert not list(data.rglob('*.admin.json'))
    assert not (install / 'game' / lib.INSTALL_RECEIPT_NAME).exists()
