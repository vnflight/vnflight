"""Owned fixtures bypass SDK startup benchmarking, not rendering or safety."""
import ast
import os
from pathlib import Path
import textwrap
from types import SimpleNamespace as NS

import pytest

from python_runtime_helpers import sdk_directory


FIXTURE = Path(__file__).resolve().parents[1] / 'tools/native_differential/fixture.rpy'
VERSIONS = ('6.99.12', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2')


def sdk_startup(version):
    if version == '6.99.12':
        configured = os.environ.get('VNFLIGHT_SDK69912')
        engine = (Path(configured) if configured else
                  sdk_directory('6.99.4').parent / '.vnflight/runtime-engines/renpy-6.99.12.4.2187/renpy')
        source = engine / 'common/00gltest.rpy'
    else:
        configured = os.environ.get('VNFLIGHT_SDK_ROOT')
        source = sdk_directory(version) / 'renpy/common/00gltest.rpy'
    if configured:
        assert source.is_file(), 'Configured SDK source is missing: ' + str(source)
    if not source.is_file():
        pytest.skip('Approved SDK source unavailable: ' + str(source))
    text = source.read_text(encoding='utf-8-sig')
    begin = text.index('    def __gl_test():')
    end = text.index('\n    def _gl_performance_test():', begin)
    return source, ast.parse(textwrap.dedent(text[begin:end]))


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('driver', ['native', 'cli', 'mcp'])
@pytest.mark.parametrize('safe_mode', [False, True])
def test_fixture_setup_avoids_sdk_warning_without_changing_renderer_or_safety(
        version, driver, safe_mode):
    source, guard = sdk_startup(version)
    renderer = object()
    config = NS(performance_test=True, gl_enable=True, renderer=renderer,
                save_directory='template')
    safety_calls, benchmarks = [], []

    class PerformanceWarning(Exception):
        pass

    def benchmark():
        benchmarks.append('injected warning')
        raise PerformanceWarning('SDK startup would await a warning-screen choice')

    renpy = NS(display=NS(interface=NS(safe_mode=safe_mode)),
               call_in_new_context=safety_calls.append)
    namespace = dict(config=config, renpy=renpy, _restart=False,
                     _gl_performance_test=benchmark, nd_driver=driver,
                     nd_options={'driver': driver, 'case': 'input_covered_masked'})
    exec(compile(guard, str(source), 'exec'), namespace)
    # Positive fault control: the actual SDK guard reaches the blocking callback.
    with pytest.raises(PerformanceWarning, match='await a warning-screen choice'):
        namespace['__gl_test']()
    assert benchmarks == ['injected warning']
    assert safety_calls == (['_choose_renderer'] if safe_mode else [])
    benchmarks.clear()
    safety_calls.clear()

    text = FIXTURE.read_text(encoding='utf-8')
    init = ast.parse(textwrap.dedent(text.split('init 999 python:\n', 1)[1].split('\nscreen ', 1)[0]))
    # Execute the real shared configuration statements, without engine imports
    # or the unrelated fixture event machinery. No copied performance policy.
    settings = [node for node in init.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                        and t.value.id == 'config' for t in node.targets)]
    exec(compile(ast.Module(body=settings, type_ignores=[]), str(FIXTURE), 'exec'), namespace)
    namespace['__gl_test']()
    assert benchmarks == []
    assert safety_calls == (['_choose_renderer'] if safe_mode else [])
    assert config.gl_enable is True and config.renderer is renderer
    assert config.save_directory is None
