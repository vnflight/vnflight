"""Diagnostic files belong to the configured game, not a launcher's cwd."""
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace as NS

import pytest

from test_exception_handler_reload import hook_code, install
from test_session_launch import launch_fixture
from test_session_runtime import running_bridge, sleepers
from test_shim_static import load_shim_functions
from vnflight import session_runtime


def prepared_game(tmp_path, debug_logs):
    root, install_root = tmp_path / 'configuration', tmp_path / 'installation'
    root.mkdir()
    (install_root / 'game').mkdir(parents=True)
    executable = install_root / 'owned.exe'
    executable.touch()
    return dict(root=root, install_root=install_root, canonical='owned',
                command='"' + str(executable) + '"',
                game=dict(id='owned', debug=True, debug_logs=debug_logs))


@pytest.mark.parametrize('location', ['relative', 'absolute', 'default'])
def test_launch_options_resolve_logs_once_against_config_root(tmp_path, monkeypatch, location):
    configured = ('logs/\u6771\u4eac' if location == 'relative' else
                  str(tmp_path / 'operator logs') if location == 'absolute' else None)
    prepared = prepared_game(tmp_path, configured)
    cwd = tmp_path / 'store client'
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    env, _, debug = session_runtime.prepare_launch_options(prepared, 'http://127.0.0.1:8385')
    assert debug is True
    assert prepared['game']['debug_logs'] == configured
    if configured is None:
        assert 'VNFLIGHT_DEBUG_LOGS' not in env
    else:
        expected = prepared['root'] / configured
        assert Path(env['VNFLIGHT_DEBUG_LOGS']).is_absolute()
        assert Path(env['VNFLIGHT_DEBUG_LOGS']) == expected
    assert not list(cwd.iterdir())  # Planning never creates log directories.


@pytest.mark.parametrize('store', [False, True])
def test_launch_handoffs_use_the_same_resolved_log_directory(launch_fixture, tmp_path, monkeypatch, store):
    fx = launch_fixture
    fx.game.update(debug=True, debug_logs='logs/\u6771\u4eac')
    if store:
        fx.game['launch_cmd'] = 'steam://run/fixture'
    cwd = tmp_path / 'different launcher cwd'
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    assert fx.launch()[0]
    # launch_fixture's games_dir is the install directory; the unit case above
    # also covers a config directory separate from the actual installation.
    expected = str(fx.install / 'logs' / '\u6771\u4eac')
    if store:
        payload = json.loads((fx.install / 'game' / 'vnflight_launch.json').read_text(encoding='utf-8'))
        assert payload['debug_logs'] == expected
    else:
        assert fx.spawns[-1]['environment']['VNFLIGHT_DEBUG_LOGS'] == expected
    assert not list(cwd.iterdir())


def diagnostic_writer(tmp_path, configured=None):
    basedir = tmp_path / 'installed game'
    basedir.mkdir()
    ns = load_shim_functions('_vnf_log', '_vnf_append_diagnostic_log',
        '_vnf_append_anomaly_log', '_vnf_debug_log_file', namespace=dict(
            _vnf_os_module=os, _vnf_time_module=time,
            _vnf_anomaly_log_lock=threading.RLock(), _vnf_debug_log_path=[None],
            _vnf_log_ring=[], print=lambda *args: None,
            vnf_player=NS(enabled=True, debug=True, debug_logs=configured, _launch_id='owned'),
            renpy=NS(config=NS(basedir=str(basedir)), exports=NS(fsdecode=os.fsdecode))))
    return ns, basedir


def test_private_launch_keeps_its_own_diagnostic_directory(launch_fixture):
    fx = launch_fixture
    fx.game.update(debug=True, debug_logs='operator logs')
    ok, reason, _ = fx.launch(save_slot='owned')
    assert ok, reason
    env = fx.spawns[-1]['environment']
    container = Path(env['RENPY_MULTIPERSISTENT']).parent
    assert Path(env['VNFLIGHT_DEBUG_LOGS']) == container / 'debug_logs'
    assert not (fx.install / 'operator logs').exists()


@pytest.mark.parametrize('location', ['relative', 'absolute', 'default'])
@pytest.mark.parametrize('encoded', [False, True])
def test_standalone_shim_log_path_is_independent_of_working_directory(tmp_path, monkeypatch, location, encoded):
    configured = ('diagnostics/\u6771\u4eac' if location == 'relative' else
                  str(tmp_path / 'operator logs') if location == 'absolute' else None)
    ns, basedir = diagnostic_writer(tmp_path, os.fsencode(configured) if encoded and configured else configured)
    cwd = tmp_path / 'launcher'
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    ns['_vnf_log']('owned diagnostic')
    expected = basedir / (configured or '') / 'vnflight_debug_current.log'
    assert expected.read_text(encoding='utf-8').endswith('owned diagnostic\n')
    assert Path(ns['_vnf_debug_log_file']()) == expected
    assert not list(cwd.iterdir())


@pytest.mark.parametrize('modern', [False, True])
def test_disabled_installed_exception_hook_never_writes_or_observes(tmp_path, hook_code, modern):
    ns, basedir = diagnostic_writer(tmp_path)
    calls, mouse, errors = [], [], []
    def game_handler(*args):
        calls.append(args)
        if errors:
            raise errors[0]
        return 'game handled it'
    config = NS(basedir=str(basedir), exception_handler=game_handler)
    # Save actual file writers before installing the real hook. Its ordinary
    # fixture uses recording stubs, so restore the concrete disk boundary.
    concrete = {name: ns[name] for name in ('_vnf_log', '_vnf_append_anomaly_log')}
    observations = install(ns, NS(_vnf_patch_originals={}), config, hook_code, False)
    ns.update(concrete)
    ns['renpy'].exports = NS(fsdecode=os.fsdecode)
    ns['vnf_player'].debug = True
    ns['_vnf_mouse'].sync = lambda: mouse.append('sync')
    args = (ValueError('owned failure'),) if modern else ('owned short', 'owned full', 'traceback.txt')
    assert config.exception_handler(*args) == 'game handled it'
    assert calls == [args] and not observations and not mouse
    assert not ns['_vnf_log_ring'] and not list(basedir.iterdir())
    assert not hasattr(ns['_vnf_exception'], 'exception_flag')

    ns['vnf_player'].enabled = True
    assert config.exception_handler(*args) == 'game handled it'
    assert len(observations) == 1 and mouse == ['sync']
    before = {p.name: p.read_bytes() for p in basedir.iterdir()}
    assert set(before) == {'vnflight_anomalies.log', 'vnflight_debug_current.log'}

    ns['vnf_player'].enabled = False
    errors.append(TypeError('game handler failed'))
    with pytest.raises(TypeError) as raised:
        config.exception_handler(*args)
    assert raised.value is errors[0] and calls == [args, args, args]
    assert len(observations) == 1 and mouse == ['sync']
    assert {p.name: p.read_bytes() for p in basedir.iterdir()} == before


@pytest.mark.parametrize('configured', [None, 'operator logs'])
def test_anomaly_log_shares_the_debug_log_directory(tmp_path, configured):
    # One diagnostic folder for every shim log.
    ns, basedir = diagnostic_writer(tmp_path, configured)
    assert ns['_vnf_append_anomaly_log']('owned anomaly\n')
    expected = basedir / (configured or '') / 'vnflight_anomalies.log'
    assert expected.read_text(encoding='utf-8') == 'owned anomaly\n'
