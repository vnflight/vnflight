"""Real SDK timers retain route proof through the shim's actual init order."""
import ast
import json
import subprocess
import textwrap
from types import SimpleNamespace as NS

import pytest

from python_runtime_helpers import python_script_command, sdk_python
from test_shim_static import SHIM, load_shim_functions, shim_nodes
from test_timed_choices import ENGINES, SDK_ROOT, native_timer


def timer_route(engine):
    p = native_timer(engine)
    timer_type = type(p.timer)
    p.renpy.display.behavior = NS(Timer=timer_type)
    p.renpy.display.screen = NS()
    p.renpy.text = NS(text=NS())
    # The pointer walker checks these unrelated engine classes before Timer.
    for namespace, names in ((p.renpy.display, ('im', 'image')),):
        for name in names:
            setattr(namespace, name, NS())
    for namespace, names in ((p.renpy.display.im, ('Image', 'Tile')),
                             (p.renpy.display.image, ('ImageReference',)),
                             (p.renpy.display.layout, ('LiveTile',))):
        for name in names:
            setattr(namespace, name, type(name, (), {}))
    runtime = NS()
    registry = NS(_vnf_patch_originals={})
    ns = load_shim_functions('_vnf_capture_key_route_types', '_vnf_save_original',
        '_vnf_drag_pointer_tree', '_vnf_wrap_timer_init', namespace={
            'renpy': p.renpy, '_vnf_runtime': runtime, '_vnf_sys_mod': registry})
    ns['_vnf_drag_passive'] = lambda _node: False
    # Exercise early capture, then the *actual* later installation statements.
    # Do not construct a second approximation of the wrapper registration here.
    source = SHIM.read_text(encoding='utf-8')
    early = source.index('    _vnf_runtime.key_route_types = _vnf_capture_key_route_types()')
    start = source.index('    _vnf_timer_type = renpy.display.behavior.Timer')
    end = source.index('    _vnf_runtime._vnf_auto_advance_say_time = None', start)
    assert early < start
    install_code = compile(textwrap.dedent(source[start:end]), str(SHIM), 'exec')

    def capture():
        runtime.key_route_types = ns['_vnf_capture_key_route_types']()

    def install():
        exec(install_code, ns)

    capture()
    return NS(p=p, ns=ns, runtime=runtime, registry=registry, cls=timer_type,
              native=timer_type.event, capture=capture, install=install,
              kind=lambda: ns['_vnf_key_route_type'](p.timer),
              pointer=lambda: ns['_vnf_drag_pointer_tree'](p.timer, object(), ()),
              key=lambda: ns['_vnf_key_route_facts'](p.timer, st=10))


@pytest.mark.parametrize('engine', ENGINES)
def test_spent_sdk_timer_is_passive_before_after_install_and_reload(engine):
    q = timer_route(engine)
    q.p.timer.state.started = True
    q.p.timer.state.next_event = None
    assert q.kind() == 'Timer' and q.pointer() and q.key() == 'pass'
    for _reload in range(3):
        q.capture()
        q.install()
        assert q.cls.event is not q.native
        assert q.kind() == 'Timer' and q.pointer() and q.key() == 'pass'
        assert not q.p.fired  # Route proof must never execute timer callbacks.


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('callback', ['_vnf_poller_scrape_tick', '_vnf_nvl_auto_scroll_tick', 'game_callback'])
def test_owned_poller_timer_keeps_drag_route_but_game_timer_still_refuses(engine, callback):
    q = timer_route(engine)

    def internal():
        pytest.fail('route proof ran a callback')

    class Function:
        def __init__(self, function):
            self.callable, self.args, self.kwargs, self.update_screens = function, (), {}, False

        def __call__(self):
            pytest.fail('route proof dispatched a timer action')

    q.ns[callback] = internal
    q.runtime.drag_function_type = Function
    q.runtime.drag_function_call = q.ns['_vnf_key_function'](Function.__call__)
    q.p.timer.function = Function(internal)
    q.install()
    assert q.kind() == 'Timer'
    assert q.pointer() is (callback != 'game_callback')
    q.p.timer.state.started = True
    q.p.timer.state.next_event = 9
    assert q.key() == 'unknown'  # A due timer remains opaque to key routing.


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('change', [
    'class_before_install', 'class_after_install', 'instance_shadow', 'wrapper_code',
    'original_code', 'saved_original', 'class_before_reload', 'wrapper_code_before_reload',
    'original_code_before_reload', 'wrapper_original', 'wrapper_original_before_reload',
    'empty_wrapper_original', 'empty_wrapper_original_before_reload'])
def test_route_refuses_game_replacements_and_mutated_wrappers_across_reload(engine, change):
    q = timer_route(engine)
    q.p.timer.state.started = True
    q.p.timer.state.next_event = None

    def foreign(*args, **kwargs):
        pytest.fail('route proof ran a game replacement')

    if change == 'class_before_install':
        q.cls.event = foreign
    elif change == 'saved_original':
        q.registry._vnf_patch_originals['Timer.event'] = foreign
    q.install()
    if change in ('class_after_install', 'class_before_reload'):
        q.cls.event = foreign
    elif change == 'instance_shadow':
        q.p.timer.event = foreign
    elif change.startswith('wrapper_code'):
        # Preserve the closure shape so this is a valid in-place code change.
        q.cls.event.__code__ = q.ns['_vnf_wrap_timer_render'](q.native).__code__
    elif change.startswith('original_code'):
        q.native.__code__ = foreign.__code__
    elif change.startswith('wrapper_original'):
        q.cls.event.__closure__[0].cell_contents = foreign
    elif change.startswith('empty_wrapper_original'):
        del q.cls.event.__closure__[0].cell_contents
    if change.endswith('_before_reload'):
        q.capture()
        q.install()
    assert q.kind() is None and not q.pointer() and q.key() == 'unknown'
    assert not q.p.fired


def test_rejected_install_cannot_be_blessed_by_a_later_capture():
    q = timer_route('7.5.2')
    q.p.timer.state.started = True
    q.p.timer.state.next_event = None
    q.cls.event = lambda *args: None
    q.install()
    for _reload in range(2):
        q.capture()
        q.install()
        assert q.kind() is None and not q.pointer()


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2'])
def test_exact_unbound_delegate_and_reload_in_actual_sdk_python2(tmp_path, engine):
    source = SHIM.read_text(encoding='utf-8')
    start = source.index('    _vnf_timer_type = renpy.display.behavior.Timer')
    end = source.index('    _vnf_runtime._vnf_auto_advance_say_time = None', start)
    sdk = (SDK_ROOT / ('renpy-' + engine + '-sdk') / 'renpy/display/behavior.py').read_text(encoding='utf-8-sig')
    payload = dict(shim=str(SHIM), install=textwrap.dedent(source[start:end]),
        timer=sdk[sdk.index('class TimerState('):sdk.index('class MouseArea(')],
        functions='\n\n'.join(ast.unparse(node) for node in shim_nodes(
            '_vnf_capture_key_route_types', '_vnf_key_function', '_vnf_key_same_function',
            '_vnf_key_class_attr', '_vnf_key_route_event_current', '_vnf_key_route_type',
            '_vnf_binding_instance_dict', '_vnf_save_original',
            '_vnf_wrap_timer_event', '_vnf_wrap_timer_render', '_vnf_wrap_timer_init')))
    data = tmp_path / 'timer.json'
    data.write_text(json.dumps(payload), encoding='utf-8')
    script = tmp_path / 'probe.py'
    script.write_text(PY2_PROBE, encoding='utf-8')
    command = python_script_command(sdk_python(engine), script, data)
    result = subprocess.run([command[0], '-B', *command[1:]], capture_output=True,
                            text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'native unbound delegate and reload passed' in result.stdout


PY2_PROBE = r'''
from __future__ import print_function
import io,json,re,sys,textwrap,types

def require(value):
    if not value: raise AssertionError('timer route contract failed')

class NS(object):
    def __init__(self, **fields): self.__dict__.update(fields)

class Base(object):
    def __init__(self, **kwargs): pass
    def render(self, *args): return None

data = json.load(open(sys.argv[1]))
with io.open(data['shim'], encoding='utf-8') as stream: lines=stream.readlines()
blocks=0
for start,line in enumerate(lines):
    if not re.match(r'^(?:init .*python|python early):\s*$',line): continue
    end=start+1
    while end<len(lines) and (not lines[end].strip() or lines[end].startswith((' ','\t'))): end+=1
    compile(textwrap.dedent(''.join(lines[start+1:end])), 'shim-block', 'exec')
    blocks+=1
require(blocks>0)
renpy=NS(python=NS(RevertableObject=Base,AlwaysRollback=Base),
         display=NS(layout=NS(Null=Base),screen=NS(),core=NS(TIMEEVENT=7)),
         text=NS(text=NS()))
scope=dict(renpy=renpy)
exec(compile(data['timer'],'SDK-Timer','exec'),scope)
cls=scope['Timer']
renpy.display.behavior=NS(Timer=cls)
runtime=NS()
ns=dict(renpy=renpy,_vnf_types=types,_vnf_runtime=runtime,
        _VNF_NATIVE_DICT_TYPE=dict,_vnf_sys_mod=NS(_vnf_patch_originals={}))
exec(compile(data['functions'],'actual-shim-functions','exec'),ns)
widget=cls(3,action=lambda: None)
for reload in range(3):
    runtime.key_route_types=ns['_vnf_capture_key_route_types']()
    exec(compile(data['install'],'actual-late-init','exec'),ns)
    contract=runtime.key_route_types[id(cls)]
    require(type(contract[4]) is types.MethodType and contract[4].im_self is None)
    require(contract[4].im_func is contract[2][0])
    require(ns['_vnf_key_route_type'](widget)=='Timer')
    # Reload re-wraps the registered native __init__, never a wrapper.
    require(cls.__init__.im_func.__name__=='init')
    require(ns['_vnf_sys_mod']._vnf_patch_originals['Timer.__init__'].im_func.__name__=='__init__')
    require(cls(1, action=widget.function).function is widget.function)

# A same-code wrapper delegating elsewhere is still foreign. Python 2 cells
# are read-only, so construct that adversarial closure with FunctionType.
def foreign(*args): raise AssertionError('must not execute')
def capture(original):
    def call(): return original
    return call.func_closure
owned=cls.event.im_func
cls.event=types.FunctionType(owned.func_code,ns,'foreign',None,capture(foreign))
require(ns['_vnf_key_route_type'](widget) is None)
runtime.key_route_types=ns['_vnf_capture_key_route_types']()
exec(compile(data['install'],'actual-late-init','exec'),ns)
require(ns['_vnf_key_route_type'](widget) is None)
print('native unbound delegate and reload passed; compiled blocks:',blocks)
'''
