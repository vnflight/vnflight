"""An explicit owned-gate renderer is applied and proved, never inferred."""
import ast
from contextlib import nullcontext
import copy
import json
import os
from pathlib import Path
import textwrap
from types import SimpleNamespace as N

import pytest

from tools.native_differential import renderer, engines, cache
from optional_tools import TOOLS, needs_tool
try:
    from tools import validation_gate as gate
    from test_validation_gate import repo, evidence
except ImportError:  # A tree without the release gate.
    gate = None


@pytest.fixture(autouse=True)
def owned_runner_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))


@needs_tool('validation_gate.py')
@pytest.mark.parametrize('value', [None, '', 'auto', 'gl', 'angle', 'SW', True, {}, []])
def test_manifest_rejects_unsupported_renderer_before_a_run(repo, value):
    engine = dict(executable=str(repo.parent/'approved-engines/752/renpy.exe'), renderer=value)
    with pytest.raises(ValueError, match='renderer override'):
        gate.validate_engine_manifest({'752': engine}, repo=repo)


def test_environment_is_per_engine_and_restored_on_failed_launch(monkeypatch):
    monkeypatch.setenv('RENPY_RENDERER', 'gl')
    original = dict(os.environ)
    assert renderer.engine_environment({'renderer': 'sw'}, original)['RENPY_RENDERER'] == 'sw'
    assert renderer.engine_environment({}, original) == original
    with pytest.raises(RuntimeError):
        with renderer.renderer_scope({'renderer': 'sw'}):
            assert os.environ['RENPY_RENDERER'] == 'sw'
            raise RuntimeError('failed owned launch')
    assert dict(os.environ) == original
    monkeypatch.delenv('RENPY_RENDERER')
    with renderer.renderer_scope({'renderer': 'sw'}):
        assert os.environ['RENPY_RENDERER'] == 'sw'
    assert 'RENPY_RENDERER' not in os.environ


def test_worker_spawn_applies_renderer_before_its_cache_capture(tmp_path, monkeypatch):
    from test_native_engine_workers import child_report
    seen = {}
    monkeypatch.setenv('RENPY_RENDERER', 'gl')
    monkeypatch.setattr(engines.HostLoad, 'sample', lambda self: {})
    class Ledger:
        def __init__(self, row):
            self.job = N(wait_empty=lambda **kw: None)
        def spawn(self, command, **kw):
            manifest = json.loads(Path(command[command.index('--engines')+1]).read_text())
            name, = manifest
            seen[name] = kw['env']['RENPY_RENDERER']
            output = Path(command[command.index('--output')+1]); output.mkdir()
            (output/'summary.json').write_text(json.dumps(child_report(name)))
            return N(poll=lambda: 0)
        def finish(self):
            return {'owned_process_cleanup_verified': True}
    monkeypatch.setattr(engines, 'ProcessLedger', Ledger)
    assert engines.run_engines(tmp_path/'unused.py', {'a': {'renderer': 'sw'}, 'b': {}},
                               tmp_path/'run', workers=1, timeout=10) == 0
    assert seen == {'a': 'sw', 'b': 'gl'}
    assert os.environ['RENPY_RENDERER'] == 'gl'


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('driver', ['native', 'disabled', 'cli', 'mcp'])
def test_run_environment_and_probe_use_runtime_value_after_startup(tmp_path, monkeypatch, driver):
    import run_native_differential as differential
    monkeypatch.setenv('RENPY_RENDERER', 'gl')
    run = differential.Run(tmp_path, {'renderer': 'sw'}, driver, 'nvl_absent_fresh')
    assert run.env['RENPY_RENDERER'] == 'sw'
    game = tmp_path/'game'; game.mkdir()
    output = tmp_path/'renderer.json'
    monkeypatch.setenv('OWNED_DIFFERENTIAL_ROOT', str(tmp_path))
    renderer.install_renderer_probe(run.engine, game)
    source = (game/'owned_renderer.rpy').read_text()
    callbacks, actual = [], ['sw']
    ns = dict(config=N(interact_callbacks=callbacks),
              renpy=N(get_renderer_info=lambda: {'renderer': actual[0]}))
    exec(textwrap.dedent(source.split('python:\n', 1)[1]), ns)
    assert len(callbacks) == 1 and not output.exists()
    callbacks[0]()
    renderer.record_renderer(run.engine, run.record, output)
    renderer.validate_renderer_evidence(run.engine, run.record)
    assert run.record['renderer']['observations']['interaction']['renderer'] == 'sw'
    actual[0] = 'gl'
    ns['owned_renderer_recorded'] = False
    callbacks[0]()
    with pytest.raises(ValueError, match='differs'):
        renderer.record_renderer(run.engine, run.record, output)
    assert os.environ['RENPY_RENDERER'] == 'gl'


def test_default_engine_installs_no_observer_and_requires_no_new_evidence(tmp_path):
    renderer.install_renderer_probe({}, tmp_path)
    assert list(tmp_path.iterdir()) == []
    renderer.record_renderer({}, {}, tmp_path/'absent.json')
    renderer.validate_renderer_evidence({}, {})


def test_observer_source_is_identical_across_drivers_with_separate_runtime_outputs(tmp_path, monkeypatch):
    sources, outputs = [], []
    for driver in ('native', 'cli', 'mcp'):
        project = tmp_path/driver
        game = project/'game'; game.mkdir(parents=True)
        renderer.install_renderer_probe({'renderer': 'sw'}, game)
        source = (game/'owned_renderer.rpy').read_bytes()
        sources.append(source)
        assert str(project).encode() not in source
        callbacks = []
        ns = dict(config=N(interact_callbacks=callbacks),
                  renpy=N(get_renderer_info=lambda: {'renderer': 'sw'}))
        exec(textwrap.dedent((game/'owned_renderer.rpy').read_text().split('python:\n', 1)[1]), ns)
        monkeypatch.setenv('OWNED_DIFFERENTIAL_ROOT', str(project))
        callbacks[0]()
        output = project/'renderer.json'
        assert json.loads(output.read_text()) == {'renderer': 'sw'}
        outputs.append(output)
    assert sources[0] == sources[1] == sources[2]
    assert len(set(outputs)) == 3 and all(path.is_file() for path in outputs)


@pytest.mark.parametrize('override', [False, True])
def test_preferences_apply_renderer_and_observe_each_real_phase(tmp_path, monkeypatch, override):
    import run_preference_crash_native as preferences
    monkeypatch.setenv('RENPY_RENDERER', 'gl')
    seen = []
    class Ledger:
        def __init__(self, record): self.job = N(wait_empty=lambda **kw: None)
        def spawn(self, command, **kw):
            env = kw['env']; phase = env['VNF_PREF_PHASE']
            seen.append((phase, env['RENPY_RENDERER']))
            mark = 'after-persist-live' if phase == 'crash' else phase
            values = dict(afm_enable=phase == 'crash', afm_time=6 if phase == 'crash' else 0, text_cps=41)
            (tmp_path/(mark+'.json')).write_text(json.dumps(values))
            if env['VNF_PREF_RENDERER_PROBE'] == '1':
                (tmp_path/(phase+'.renderer.json')).write_text(json.dumps({'renderer': 'sw'}))
            return N(wait=lambda **kw: None)
        def finish(self): return {'owned_process_cleanup_verified': True}
    monkeypatch.setattr(preferences, 'ProcessLedger', Ledger)
    monkeypatch.setattr(preferences, 'cleanup', lambda root: {'path_matches': []})
    engine = {'executable': str(tmp_path/'sdk/renpy.exe')}
    if override: engine['renderer'] = 'sw'
    result = preferences.run(tmp_path, engine)
    assert seen == [(p, 'sw' if override else 'gl') for p in ('baseline', 'crash', 'without-shim', 'again')]
    if override:
        renderer.validate_renderer_evidence(engine, result, ('baseline','crash','without-shim','again'))
    else:
        assert 'renderer' not in result


@needs_tool('verify_launch_containment.py')
def test_containment_spawn_uses_scope_and_restores_parent_on_failure(monkeypatch):
    source = (TOOLS/'verify_launch_containment.py').read_text()
    node = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == 'start_slot')
    seen = []
    def fail(slot):
        seen.append(os.environ['RENPY_RENDERER'])
        raise RuntimeError('owned launch failure')
    ns = dict(renderer_scope=renderer.renderer_scope, engine={'renderer':'sw'},
              ledger=N(contain_spawns=lambda *mods:nullcontext()), launch_modules=(), vn=N(_start_slot=fail))
    monkeypatch.setenv('RENPY_RENDERER', 'gl')
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<actual containment spawn>', 'exec'), ns)
    with pytest.raises(RuntimeError): ns['start_slot']({})
    assert seen == ['sw'] and os.environ['RENPY_RENDERER'] == 'gl'


@needs_tool('verify_launch_containment.py')
@pytest.mark.parametrize('phase', ['v1','v2'])
def test_containment_runtime_observation_does_not_echo_requested_environment(tmp_path, phase):
    import io
    source = (TOOLS/'verify_launch_containment.py').read_text()
    fixture = next(ast.literal_eval(n.value) for n in ast.parse(source).body
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id=='SCRIPT' for t in n.targets))
    block = textwrap.dedent(fixture.replace('RENDERER_PROBE','True').replace('BUILD_VERSION',phase)
                           .split('    python:\n',1)[1].split('    while True:',1)[0])
    ns = dict(probe_json=json, config=N(basedir=str(tmp_path),savedir='private'),
        vnf_player=N(enabled=True,save_slot='probe'),probe_mp=N(_filename='private/mp'),
        renpy=N(get_renderer_info=lambda:{'renderer':'gl'},version=lambda:'owned',file=lambda _:io.BytesIO(b'asset'),
                loadsave=N(location=N(locations=[N(directory='private')]))))
    exec(block,ns)
    with pytest.raises(ValueError,match='differs'):
        renderer.record_renderer({'renderer':'sw'}, {}, tmp_path/('renderer-'+phase+'.json'))


@needs_tool('validation_gate.py')
@pytest.mark.parametrize('defect', ['missing','mismatch','raw_changed','phase_missing'])
def test_gate_refuses_unproved_renderer_on_each_driver(repo, tmp_path, defect):
    _, _, bundle = evidence(repo, tmp_path)
    bundle['engine_manifest']['752']['renderer'] = 'sw'
    ref = bundle['reports']['differential']; report = gate.read(ref['path'])
    for case, case_row in report['engines']['752'].items():
        for driver, run in case_row['evidence'].items():
            path=tmp_path/(case+'-'+driver+'-renderer.json'); path.write_text('{"renderer":"sw"}')
            renderer.record_renderer({'renderer':'sw'},run,path)
    gate.write(ref['path'],report); ref['sha256']=gate.digest(ref['path'])
    gate.validate_reports(bundle,repo=repo)
    run=report['engines']['752']['key_precedence']['evidence']['mcp']
    if defect=='missing': del run['renderer']
    elif defect=='phase_missing': run['renderer']['observations']={}
    elif defect=='mismatch': run['renderer']['observations']['interaction']['renderer']='gl'
    else: Path(run['renderer']['observations']['interaction']['path']).write_text('{"renderer":"gl"}')
    gate.write(ref['path'],report); ref['sha256']=gate.digest(ref['path'])
    with pytest.raises(ValueError,match='[Rr]enderer'):
        gate.validate_reports(bundle,repo=repo)


def test_renderer_is_bound_into_existing_cache_inputs(tmp_path):
    from test_native_baseline_cache import native_record
    core=tmp_path/'core'; (core/'tools/native_differential').mkdir(parents=True)
    (core/'tools/native_differential/renderer.py').write_text('owned renderer contract')
    (core/'tools/run_native_differential.py').write_text('owned runner')
    (core/'vnflight.default.json').write_text('{}')
    sdk=tmp_path/'sdk'; sdk.mkdir(); (sdk/'renpy.exe').write_bytes(b'owned')
    for name in ('renpy','lib','template'): (sdk/name).mkdir()
    engine=dict(executable=str(sdk/'renpy.exe'),template=str(sdk/'template'))
    default=cache.baseline_inputs(core,engine,{'owned':'host'})
    selected=cache.baseline_inputs(core,dict(engine,renderer='sw'),{'owned':'host'})
    baselines=cache.NativeBaselineCache(tmp_path/'cache')
    baselines.store(default,'key_precedence',native_record())
    assert baselines.load(selected,'key_precedence') is None
    assert cache.native_environment({'RENPY_RENDERER':'sw'}) != cache.native_environment({'RENPY_RENDERER':'gl'})


@pytest.mark.parametrize('defect', ['missing', 'changed'])
def test_cache_refuses_renderer_observation_that_no_longer_verifies(tmp_path, defect):
    from test_native_baseline_cache import native_record
    engine = {'renderer': 'sw'}
    inputs = dict(engine_config=engine)
    baselines = cache.NativeBaselineCache(tmp_path/'cache')
    record = native_record()
    with pytest.raises(ValueError, match='renderer evidence'):
        baselines.store(inputs, 'key_precedence', record)
    path = tmp_path/'renderer.json'; path.write_text('{"renderer":"sw"}')
    renderer.record_renderer(engine, record, path)
    baselines.store(inputs, 'key_precedence', record)
    assert baselines.load(inputs, 'key_precedence') is not None
    if defect == 'missing':
        path.unlink()
    else:
        path.write_text('{"renderer":"gl"}')
    assert baselines.load(inputs, 'key_precedence') is None


def test_cache_hit_keeps_verified_renderer_in_the_new_run(tmp_path):
    from test_native_baseline_cache import native_record
    engine = {'renderer': 'sw'}
    inputs = dict(engine_config=engine)
    baselines = cache.NativeBaselineCache(tmp_path / 'cache')
    record = native_record()
    old = tmp_path / 'old' / 'renderer.json'
    new = tmp_path / 'new' / 'renderer.json'
    old.parent.mkdir()
    new.parent.mkdir()
    raw = b'{ "renderer": "sw" }\r\n'
    old.write_bytes(raw)
    renderer.record_renderer(engine, record, old)
    baselines.store(inputs, 'key_precedence', record)
    hit = baselines.load(inputs, 'key_precedence', renderer_path=new)
    assert hit['baseline_cache']['hit']
    old.unlink()
    old.parent.rmdir()
    assert new.read_bytes() == raw
    assert hit['renderer']['observations']['interaction']['path'] == str(new.resolve())
    renderer.validate_renderer_evidence(engine, json.loads(json.dumps(hit)))
    new.write_bytes(b'{"renderer":"sw"}')
    with pytest.raises(ValueError, match='Renderer observation'):
        renderer.validate_renderer_evidence(engine, hit)
