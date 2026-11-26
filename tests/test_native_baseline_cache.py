"""Baseline reuse is invalidated by inputs and cannot bypass the native oracle."""
import json
from types import SimpleNamespace

import pytest

from tools.native_differential.cache import NativeBaselineCache, baseline_inputs, value_hash, native_environment, tree_hash
from test_native_differential import key_runs


def test_native_host_facts_are_json_stable_and_invalidate_cached_baselines(tmp_path, monkeypatch):
    from tools.native_differential import cache, spawn

    version = dict(platform_version=(10, 0, 26100), major=10, minor=0, build=26100,
                   platform=2, service_pack='', service_pack_major=0,
                   service_pack_minor=0, suite_mask=256, product_type=1)
    hostname = ['owned-host']
    video = {'video': [{'DriverVersion': 'fixed'}]}

    def renderer(*args, **kwargs):
        assert spawn._factory_call.get()
        return SimpleNamespace(stdout=json.dumps(video))

    monkeypatch.setattr(cache, 'os', SimpleNamespace(**dict(vars(cache.os), name='nt', environ={})))
    monkeypatch.setattr(cache, 'sys', SimpleNamespace(getwindowsversion=lambda: SimpleNamespace(**version)))
    monkeypatch.setattr(cache, 'socket', SimpleNamespace(gethostname=lambda: hostname[0]))
    monkeypatch.setattr(cache, 'subprocess', SimpleNamespace(run=renderer))
    with spawn.process_guard():
        original = cache.host_identity()
        assert json.loads(json.dumps(original)) == original
        baselines = NativeBaselineCache(tmp_path)
        baselines.store(original, 'key_precedence', native_record())
        assert baselines.load(cache.host_identity(), 'key_precedence')
        for name, value in list(version.items()):
            version[name] = (10, 0, 26101) if isinstance(value, tuple) else (
                'Service Pack 1' if isinstance(value, str) else value + 1)
            assert baselines.load(cache.host_identity(), 'key_precedence') is None, name
            version[name] = value
        hostname[0] = 'other-host'
        assert baselines.load(cache.host_identity(), 'key_precedence') is None
        hostname[0] = 'owned-host'
        video['video'][0]['DriverVersion'] = 'changed'
        assert baselines.load(cache.host_identity(), 'key_precedence') is None
        assert baselines.load(dict(original, platform='Windows-10-old-description'), 'key_precedence') is None
        cache.os.name = 'posix'
        with pytest.raises(ValueError, match='validated Windows host adapter'):
            cache.host_identity()


def native_record():
    return dict(key_runs()['native'], driver='native')


def test_cache_round_trip_does_not_cache_agent_execution(tmp_path):
    cache = NativeBaselineCache(tmp_path)
    inputs = dict(engine='sdk', fixture='abc', host='machine')
    assert cache.load(inputs, 'key_precedence') is None
    cache.store(inputs, 'key_precedence', native_record())
    result = cache.load(inputs, 'key_precedence')
    assert result['marks'] == native_record()['marks']
    assert result['baseline_cache']['hit']
    assert cache.load(dict(inputs, fixture='changed'), 'key_precedence') is None
    assert cache.load(inputs, 'slider_integer') is None
    with pytest.raises(ValueError):
        cache.store(inputs, 'key_precedence', dict(native_record(), driver='cli'))


@pytest.mark.parametrize('defect', ['wrong_target', 'missing_marks', 'not_restored', 'no_cleanup', 'shim_present'])
def test_failed_native_evidence_is_never_reused_even_with_valid_envelope(tmp_path, defect):
    cache = NativeBaselineCache(tmp_path)
    inputs = {'engine': 'owned'}
    cache.store(inputs, 'key_precedence', native_record())
    path = tmp_path / (cache.key(inputs, 'key_precedence') + '.json')
    data = json.loads(path.read_text())
    record = data['payload']['record']
    if defect == 'wrong_target': record['marks']['cases'][0]['returned'] = 'low'
    elif defect == 'missing_marks': record.pop('marks')
    elif defect == 'not_restored': record['marks']['profile_restored'] = False
    elif defect == 'no_cleanup': record['cleanup']['owned_process_cleanup_verified'] = False
    else: record['marks']['shim_present'] = True
    data['sha256'] = value_hash(data['payload'])
    path.write_text(json.dumps(data))
    assert cache.load(inputs, 'key_precedence') is None


def test_corrupt_cache_is_a_miss(tmp_path):
    cache = NativeBaselineCache(tmp_path)
    path = tmp_path / (cache.key({}, 'key_precedence') + '.json')
    for content in ('{', 'null', '{}', '{"payload": null}'):
        path.write_text(content)
        assert cache.load({}, 'key_precedence') is None


def test_dependency_changes_invalidate_baseline_without_shim_dependency(tmp_path):
    core, sdk = tmp_path/'core', tmp_path/'sdk'
    files = [core/'tools/native_differential/fixture.rpy', core/'tools/native_differential/oracle.py',
             core/'tools/run_native_differential.py', core/'vnflight.default.json',
             sdk/'renpy.exe', sdk/'renpy.py', sdk/'renpy/common/actions.rpy',
             sdk/'lib/engine.dll', sdk/'template/screens.rpy', sdk/'resources/image.png']
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b'original')
    engine = dict(executable=str(sdk/'renpy.exe'), template=str(sdk/'template'),
                  resources={'images': str(sdk/'resources')}, family=8)
    host = dict(environment_sha256='env', display='driver')
    original = baseline_inputs(core, engine, host)
    for file in files:
        file.write_bytes(b'changed')
        assert baseline_inputs(core, engine, host) != original, file
        file.write_bytes(b'original')
    (core/'vnflight.rpy').write_text('shim changes require fresh CLI/MCP, not fresh native')
    assert baseline_inputs(core, engine, host) == original
    assert baseline_inputs(core, engine, dict(host, display='new driver')) != original
    assert baseline_inputs(core, dict(engine, family=7), host) != original
    (sdk/'renpy/new.py').write_text('added dependency')
    assert baseline_inputs(core, engine, host) != original


def test_native_environment_ignores_session_noise_but_keeps_runtime_inputs():
    env = dict(PATH='dll-path', RENPY_RENDERER='gl2', SDL_VIDEODRIVER='windows',
               PYTHONPATH='modules', LANG='de_DE', EDITOR_SESSION_ID='first')
    original = native_environment(env)
    assert native_environment(dict(env, EDITOR_SESSION_ID='second', API_TOKEN='irrelevant')) == original
    for name in ('PATH', 'RENPY_RENDERER', 'SDL_VIDEODRIVER', 'PYTHONPATH', 'LANG'):
        assert native_environment(dict(env, **{name: 'different'})) != original


def test_fixture_bytecode_is_not_a_native_input_but_engine_bytecode_is(tmp_path):
    (tmp_path/'oracle.py').write_text('fixture source')
    original = tree_hash(tmp_path, source_only=True)
    cache = tmp_path/'__pycache__'
    cache.mkdir()
    (cache/'oracle.pyc').write_bytes(b'generated bytecode')
    assert tree_hash(tmp_path, source_only=True) == original
    engine_before = tree_hash(tmp_path)
    (cache/'oracle.pyc').write_bytes(b'changed executable engine bytecode')
    assert tree_hash(tmp_path) != engine_before
