"""Engine call fidelity and remote command capability boundaries."""
import ast
from types import SimpleNamespace as NS
import pytest
from test_shim_static import load_shim_functions, parse_shim_python

# SDK signatures: 6.99.12 exports.py; shared7.5/8.0 exports.py;
# 7.6/8.1 added multiline; 8.5 inputexports.py retains it.
SIGNATURES = {
 '6.99.12': "prompt, default='', allow=None, exclude='{}', length=None, with_none=None, pixel_width=None, screen='input', **kwargs",
 '7.5.2': "prompt, default='', allow=None, exclude='{}', length=None, with_none=None, pixel_width=None, screen='input', mask=None, copypaste=True, **kwargs",
 '8.0': "prompt, default='', allow=None, exclude='{}', length=None, with_none=None, pixel_width=None, screen='input', mask=None, copypaste=True, **kwargs",
 '7.6': "prompt, default='', allow=None, exclude='{}', length=None, with_none=None, pixel_width=None, screen='input', mask=None, copypaste=True, multiline=False, **kwargs",
 '8.5.2': "prompt, default='', allow=None, exclude='{}', length=None, with_none=None, pixel_width=None, screen='input', mask=None, copypaste=True, multiline=False, **kwargs",
}

@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('version', list(SIGNATURES))
@pytest.mark.parametrize('form', ['minimal', 'positional', 'keywords', 'unknown'])
def test_input_preserves_call_and_engine_errors(enabled, version, form):
    engine_ns = {}
    exec('def engine('+SIGNATURES[version]+'):\n    if kwargs: raise TypeError("unknown keyword")\n    return default\n', engine_ns)
    calls=[]
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        return engine_ns['engine'](*args, **kwargs)
    request = NS(request_id='input-one', input_delivery={}, poll_scope=None)
    ns=load_shim_functions('_vnf_input_wrapper', namespace={
        'vnf_player':NS(enabled=enabled,debug=False), '_vnf_original_input':original,
        '_vnf_request':request, '_VNF_CONTROL_EXCEPTIONS':(),
        '_vnf_set_active_input_request':lambda req, scope=None:None, '_vnf_clear_active_request':lambda:None,
        '_vnf_transform_input_prompt':lambda prompt,default,screen:prompt,
        '_vnf_stringify':str, '_vnf_text':str, '_vnf_log':lambda msg:None,
        '_vnf_time':NS(time=lambda:12),
        'renpy':NS(text=NS(extras=NS(filter_text_tags=lambda text,**kwargs:text))),
        '_vnf_client':NS(push_request=lambda *a,**kw:'input-one',cancel_request_retry=lambda req:None,
                         push_event_sync=lambda event:None),
    })
    args, kwargs = ('Name?',), {}
    if form=='positional':args=('Name?', 'Alex',None,'{}',20,None,300,'custom_input')
    if form=='keywords':
        kwargs={'default':'Alex','screen':'custom_input'}
        if version in ('7.6','8.5.2'):kwargs['multiline']=True
    if form=='unknown':kwargs['unsupported']=True
    if form=='unknown':
        with pytest.raises(TypeError,match='unknown keyword'):ns['_vnf_input_wrapper'](*args,**kwargs)
    else:
        assert ns['_vnf_input_wrapper'](*args,**kwargs)==engine_ns['engine'](*args,**kwargs)
    assert calls==[(args,kwargs)]

@pytest.mark.parametrize('capability,adapter,debug,allowed', [
 ('remote',None,False,True),('launch-only',None,False,False),
 ('debug-only',None,False,False),('debug-only',None,True,True),
 ('adapter-required','writer',False,True),('adapter-required','missing',False,False),
 ('debug-adapter-required','writer',False,False),
 ('debug-adapter-required','writer',True,True),
 ('debug-adapter-required','missing',True,False)])
def test_dispatch_enforces_capability_and_preserves_nonce(capability,adapter,debug,allowed):
    events=[]; executed=[]
    client=NS(push_event=events.append,push_event_sync=events.append,has_pending_critical_events=lambda:False)
    ns=load_shim_functions('_vnf_execute_pending_command','_vnf_command_refusal', namespace={
      'vnf_player':NS(enabled=True), '_vnf_client':client,
      '_vnf_pending_command_box':[{'name':'probe','args':{},'nonce':'once'}],
      '_vnf_command_handlers':{'probe':lambda *args:executed.append(True) or {'success':True}},
      '_vnf_command_capabilities':{'probe':(capability,adapter)}, '_vnf_debug_enabled':debug,
      '_vnf_command_causal_boundaries':{}, '_vnf_command_result_cache':{},
      '_vnf_remember_command_result':lambda *a:None, '_VNF_CONTROL_EXCEPTIONS':(),
      'writer':lambda changes:None,
    })
    ns['_vnf_execute_pending_command']()
    assert bool(executed)==allowed
    assert events[-1]['success']==allowed and events[-1]['nonce']=='once'


def test_core_registrations_declare_capability():
    calls=[n for n in ast.walk(parse_shim_python()) if isinstance(n,ast.Call)
           and isinstance(n.func,ast.Name) and n.func.id=='_vnf_add_command_handler']
    assert len(calls)>20
    policies={n.args[0].value:next(k.value.value for k in n.keywords if k.arg=='capability') for n in calls}
    assert policies['set_save_slot']=='launch-only'
    assert policies['stats_modify']=='debug-adapter-required'
    assert policies['inventory_modify']=='debug-adapter-required'
    assert policies['debug_crash']=='debug-only'


@pytest.mark.parametrize('command', ['inventory_modify', 'stats_modify'])
@pytest.mark.parametrize('debug', [False, True])
@pytest.mark.parametrize('adapter', ['missing', 'default', 'writer'])
def test_actual_writer_registration_enforces_both_gates(command, debug, adapter):
    from test_shim_static import exec_shim_nodes
    events, writes = [], []
    hook = '_vnf_apply_' + ('inventory' if command == 'inventory_modify' else 'stats') + '_changes'
    ns = load_shim_functions('_vnf_add_command_handler', '_vnf_command_refusal',
        '_vnf_execute_pending_command', '_vnf_mod_command_names', hook, namespace={
        'vnf_player': NS(enabled=True), '_vnf_debug_enabled': debug,
        '_vnf_client': NS(push_event=events.append, push_event_sync=events.append,
                          has_pending_critical_events=lambda: False),
        '_vnf_command_handlers': {}, '_vnf_command_capabilities': {},
        '_vnf_command_causal_boundaries': {}, '_vnf_command_result_cache': {},
        '_vnf_remember_command_result': lambda *a: None, '_VNF_CONTROL_EXCEPTIONS': (),
        '_vnf_pending_command_box': [{'name': command, 'args': {}, 'nonce': 'bounded'}],
        '_vnf_cmd_' + command: lambda *a: writes.append(True) or {'success': True}})
    module = parse_shim_python()
    registration = next(n for n in module.body if isinstance(n, ast.Expr)
        and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
        and n.value.func.id == '_vnf_add_command_handler' and n.value.args[0].value == command)
    exec_shim_nodes([registration], ns)
    if adapter == 'missing':
        ns[hook] = None
    elif adapter == 'default':
        marker = next(n for n in module.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                    and t.value.id == hook for t in n.targets))
        exec_shim_nodes([marker], ns)
    else:
        ns[hook] = lambda changes: {'success': True}
    allowed = debug and adapter == 'writer'
    # Built-ins never appear as custom commands, even when their debug/domain
    # gates permit execution. Check those gates independently of advertisement.
    assert command in ns['_VNF_BUILTIN_COMMAND_NAMES']
    assert ns['_vnf_mod_command_names']() == []
    assert (ns['_vnf_command_refusal'](command) is None) is allowed
    ns['_vnf_execute_pending_command']()
    assert bool(writes) is allowed
    assert events[-1]['success'] is allowed and events[-1]['nonce'] == 'bounded'


def test_debug_adapter_registration_requires_explicit_hook():
    ns = load_shim_functions('_vnf_add_command_handler', namespace={
        '_vnf_command_handlers': {}, '_vnf_command_causal_boundaries': {},
        '_vnf_command_capabilities': {}})
    assert ns['_vnf_add_command_handler']('writer', lambda *a: None, capability='debug-adapter-required') is False
    assert not ns['_vnf_command_handlers']


@pytest.mark.parametrize('hook', ['_vnf_apply_stats_changes', '_vnf_apply_inventory_changes'])
def test_core_writers_never_mutate_store(hook):
    store=NS(affection=1,persistent=object(),vnf_player=object(),_rollback=True)
    before=vars(store).copy()
    ns=load_shim_functions(hook,namespace={'renpy':NS(store=store)})
    result=ns[hook]({key:None for key in before})
    assert not result['success'] and vars(store)==before


@pytest.mark.parametrize('size', [(0, 10), (8193, 10), [12], '1024', (True, 10), (640, 360), (8192, 8192)])
def test_screenshot_command_uses_the_settings_dimension_limit(size):
    captures=[]
    ns=load_shim_functions('_vnf_cmd_screenshot', '_vnf_validate_setting', '_vnf_setting_schema', namespace={
        '_vnf_runtime': NS(), '_vnf_log': lambda msg:None,
        '_vnf_capture_screenshot':lambda **kw:captures.append(kw) or True,
    })
    if size in ((640, 360), (8192, 8192)):
        assert ns['_vnf_cmd_screenshot']('screenshot', {'size':size})['success']
        assert captures[0]['size']==size
    else:
        with pytest.raises(ValueError):ns['_vnf_cmd_screenshot']('screenshot', {'size':size})
        assert not captures


@pytest.mark.parametrize('command,hook', [('stats_modify','_vnf_apply_stats_changes'),
                                         ('inventory_modify','_vnf_apply_inventory_changes')])
def test_adapter_capability_distinguishes_core_default_from_adapter_writer(command,hook):
    from test_shim_static import exec_shim_nodes
    ns=load_shim_functions(hook, '_vnf_command_refusal', namespace={
        '_vnf_debug_enabled': True,
        '_vnf_command_capabilities':{command:('debug-adapter-required',hook)}})
    marker=next(n for n in parse_shim_python().body if isinstance(n,ast.Assign)
        and any(isinstance(t,ast.Attribute) and isinstance(t.value,ast.Name)
            and t.value.id==hook for t in n.targets))
    exec_shim_nodes([marker],ns)
    assert ns['_vnf_command_refusal'](command)
    ns[hook]=lambda changes:{'success':True}
    assert ns['_vnf_command_refusal'](command) is None
    ns['_vnf_debug_enabled'] = False
    assert 'local debug marker' in ns['_vnf_command_refusal'](command)


@pytest.mark.parametrize('batch', [False, True])
def test_remote_debug_setting_cannot_authorize_privileged_mutation(batch):
    events = []
    ns = load_shim_functions('_vnf_cmd_set', '_vnf_set_config_key',
        '_vnf_validate_setting', '_vnf_setting_schema', '_vnf_command_refusal', namespace={
        'vnf_player': NS(debug=False), '_vnf_debug_enabled': False,
        '_vnf_runtime': NS(), '_vnf_client': NS(push_event=events.append),
        '_vnf_text': str, '_vnf_log': lambda *a: None, '_vnf_receipt': lambda **kw: kw,
        '_vnf_command_capabilities': {
            'inventory_modify': ('debug-adapter-required', 'writer'),
            'stats_modify': ('debug-adapter-required', 'writer'),
            'debug_crash': ('debug-only', None)}, 'writer': lambda changes: None})
    args = {'changes': {'debug': True}} if batch else {'key': 'debug', 'value': True}
    ns['_vnf_cmd_set']('set', args)
    assert events[-1]['success'] and ns['vnf_player'].debug
    assert not ns['_vnf_debug_enabled']
    for command in ('inventory_modify', 'stats_modify', 'debug_crash'):
        assert 'local debug marker' in ns['_vnf_command_refusal'](command)
    ns['_vnf_cmd_set']('set', {'key': '_vnf_debug_enabled', 'value': True})
    assert not events[-1]['success'] and not ns['_vnf_debug_enabled']


@pytest.mark.parametrize('renpy6', [False, True])
def test_start_callback_registration_depends_on_engine_feature(renpy6):
    callbacks=[]
    callback=lambda:None
    node=next(n for n in parse_shim_python().body if isinstance(n,ast.If)
        and ast.unparse(n.test) == "hasattr(renpy.config, 'start_callbacks')")
    ns=load_shim_functions('_vnf_register_engine_callback', namespace=dict(
        renpy=NS(config=NS(start_callbacks=callbacks)), _vnf_runtime=NS(),
        _vnf_is_renpy6=renpy6, _vnf_start_callback=callback))
    exec(compile(ast.Module(body=[node],type_ignores=[]),'start registration','exec'),ns)
    exec(compile(ast.Module(body=[node],type_ignores=[]),'start registration','exec'),ns)
    assert callbacks == [callback]
    assert ns['_vnf_runtime'].engine_callbacks['start_callbacks'] == [(callback, False)]
    del ns['renpy'].config.start_callbacks
    exec(compile(ast.Module(body=[node],type_ignores=[]),'start registration','exec'),ns)
    assert not hasattr(ns['renpy'].config, 'start_callbacks')


def test_empty_window_guard_is_already_installed_after_ordinary_game_init():
    from test_shim_static import SHIM
    text=SHIM.read_text(encoding='utf-8')
    call=text.index('    _vnf_install_empty_window_guards()')
    header=next(line for line in reversed(text[:call].splitlines()) if line.startswith('init '))
    assert header == 'init 999 python:'


def test_advertised_commands_match_current_remote_capabilities():
    ns = load_shim_functions('_vnf_mod_command_names', '_vnf_command_refusal', namespace={
        '_vnf_command_handlers': dict(set_save_slot=None, debug_crash=None, scan=None,
                                      resync=None, debug_probe=None),
        '_vnf_command_capabilities': {'set_save_slot': ('launch-only', None),
                                     'debug_crash': ('debug-only', None),
                                     'scan': ('remote', None), 'resync': ('remote', None),
                                     'debug_probe': ('debug-only', None)},
        '_vnf_debug_enabled': False,
    })
    assert ns['_vnf_mod_command_names']() == ['scan']
    ns['_vnf_debug_enabled'] = True
    assert set(ns['_vnf_mod_command_names']()) == {'scan', 'debug_probe'}
    assert ns['_vnf_command_refusal']('debug_crash') is None
    assert ns['_vnf_command_refusal']('set_save_slot') is not None
