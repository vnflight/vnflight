"""The native fixture's explicit engine checks survive optimize=2."""
import ast
import json
from pathlib import Path

import pytest

from test_preference_ledger import preference_session
from test_shim_static import iter_python_blocks, load_shim_functions


@pytest.mark.parametrize('break_release', [False, True])
def test_owned_native_preference_fixture_checks_real_operations_under_optimization(tmp_path, break_release):
    ns, _, _ = preference_session()
    ns['renpy'].version_string = 'owned controlled-engine dry run'
    ns['renpy'].config.basedir = str(tmp_path)
    ns['config'] = ns['renpy'].config
    marks = []
    ns['_probe_mark'] = marks.append
    from types import SimpleNamespace
    ns['_vnf_client'] = SimpleNamespace(push_event=lambda event: None)
    ns = load_shim_functions('_vnf_cmd_fast_forward_on', '_vnf_cmd_fast_forward_off',
                             '_vnf_cmd_auto_advance_on', namespace=ns)
    if break_release:
        ns['_vnf_disable_fast_forward'] = lambda: None
    path = Path(__file__).parents[1] / 'tools/fixtures/playback_preferences_acceptance.rpy'
    for _, block in iter_python_blocks(path.read_text(encoding='utf-8')):
        parsed = ast.parse(block)
        assert not any(isinstance(node, ast.Assert) for node in ast.walk(parsed))
        exec(compile(parsed, str(path), 'exec', optimize=2), ns)
    if break_release:
        with pytest.raises(RuntimeError, match='borrowed auto survived FF off'):
            ns['_probe_pref_run']()
    else:
        ns['_probe_pref_run']()
    result = json.loads((tmp_path / 'playback-preferences.json').read_text())
    assert result['status'] == ('fail' if break_release else 'pass')
    assert marks == ([] if break_release else ['preferences:passed'])
    if not break_release:
        assert len(result['cases']) == 15
