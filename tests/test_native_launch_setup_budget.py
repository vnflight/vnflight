"""Slow setup must not expand the budget for gameplay or conceal a failed launch."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from optional_tools import needs_tool


def runner(monkeypatch):
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('setup_budget_driver', tools/'run_native_differential.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('verb,seconds', [('launch', 600), ('act', 120), ('wait', 120), ('stop', 120)])
@pytest.mark.parametrize('expired', [False, True])
def test_setup_budget_is_launch_only_and_timeout_is_recorded(monkeypatch, tmp_path, verb, seconds, expired):
    module = runner(monkeypatch)
    calls = []
    def run(command, **options):
        calls.append((command, options))
        if expired:
            raise subprocess.TimeoutExpired(command, options['timeout'])
        return NS(returncode=0, stdout='{"ok":true}', stderr='')
    subject = NS(root=tmp_path, env={}, url='http://127.0.0.1:1', case='slider_integer',
                 process_ledger=NS(run=run), record={'calls': []})
    if expired:
        with pytest.raises(subprocess.TimeoutExpired):
            module.Run.cli(subject, verb)
    else:
        assert module.Run.cli(subject, verb) == {'ok': True}
    command, options = calls[0]
    assert options['timeout'] == seconds
    assert any('launch_timing.py' in part for part in command) is (verb == 'launch')
    record = json.loads((tmp_path/'calls.json').read_text())[0]
    assert record['cli'] == [verb] and record['timeout_seconds'] == seconds
    assert record.get('timed_out', False) is expired
    assert record['seconds'] >= 0


@pytest.mark.parametrize('module_name', ['vnflight.launch_isolation', '_vnflight_runtime'])
@pytest.mark.parametrize('raises', [False, True])
def test_launch_observer_preserves_output_exit_and_counts_materialization(tmp_path, raises, module_name):
    tools = Path(__file__).resolve().parents[1] / 'tools'
    artifact = tmp_path/'owned_cli.py'
    artifact.write_text('''import sys, types
module = types.ModuleType(%r)
''' % module_name + '''
exec("def materialize_plan(plan):\\n    sum(range(20000))\\n" +
     ("    raise ValueError('owned failure')\\n" if sys.argv[1] == 'raise' else "    return 42\\n"), module.__dict__)
print('owned stdout', flush=True)
assert module.materialize_plan({}) == 42
''')
    timing = tmp_path/'timing.json'
    result = subprocess.run([sys.executable, '-B', str(tools/'native_differential/launch_timing.py'),
                             str(timing), str(artifact), 'raise' if raises else 'ok'],
                            capture_output=True, text=True, timeout=20)
    assert result.stdout == 'owned stdout\n'
    assert (result.returncode != 0) is raises
    assert ('ValueError: owned failure' in result.stderr) is raises
    report = json.loads(timing.read_text())
    assert report['started'] is True and report['unwound'] is True
    assert report['seconds'] >= 0


@pytest.mark.skipif(not hasattr(sys, 'monitoring'), reason='sys.monitoring needs Python 3.12+')
def test_launch_observer_installs_no_per_call_profile_hook(tmp_path):
    # A Python profile hook runs on every call and stretched the real CLI past
    # its credential-lock waits with four native workers.
    tools = Path(__file__).resolve().parents[1] / 'tools'
    artifact = tmp_path/'owned_cli.py'
    artifact.write_text('import sys\nprint(sys.getprofile() is None, flush=True)\n')
    result = subprocess.run([sys.executable, '-B', str(tools/'native_differential/launch_timing.py'),
                             str(tmp_path/'timing.json'), str(artifact)],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'True\n'
