"""Host-game contracts, distinct from the enabled agent path."""
import ast
import copy
import pickle
import sys
import symtable
from collections import deque
from types import SimpleNamespace, ModuleType

import pytest

from test_shim_static import exec_shim_nodes, load_shim_functions, parse_shim_python


MODULES = {'os', 'threading', 'json', 'time', 'uuid', 'atexit', 'base64'}


class PicklableCharacter:
    what_prefix, what_suffix = '', ''
    def __call__(self, what):
        return what


def test_character_bound_method_save_restores_with_and_without_shim():
    context = object()
    ns = load_shim_functions('_vnf_wrap_character_text', namespace={
        '_vnf_runtime': SimpleNamespace(timeline_serial=1),
        '_vnf_plain_text': lambda value, **kw: value,
        '_vnf_flush_nvl_entries': lambda reason: None,
        'renpy': SimpleNamespace(game=SimpleNamespace(context=lambda: context)),
        'vnf_player': SimpleNamespace(enabled=True)})
    original = PicklableCharacter.__call__
    try:
        PicklableCharacter.__call__ = ns['_vnf_wrap_character_text'](original)
        saved = pickle.dumps(PicklableCharacter().__call__)
        unbound = pickle.dumps(PicklableCharacter.__call__)
        assert pickle.loads(saved)('wrapped') == 'wrapped'
        assert pickle.loads(unbound)(PicklableCharacter(), 'wrapped') == 'wrapped'
    finally:
        PicklableCharacter.__call__ = original
    assert pickle.loads(saved)('native') == 'native'
    assert pickle.loads(unbound)(PicklableCharacter(), 'native') == 'native'


@pytest.mark.parametrize('reentrant', [False, True])
def test_menu_body_type_error_is_not_retried(reentrant):
    calls = []
    def original(items, **kwargs):
        calls.append((items, kwargs))
        raise TypeError('game menu failed')
    ns = load_shim_functions('_vnf_make_menu_wrapper', namespace={
        'vnf_player': SimpleNamespace(enabled=True),
        '_vnf_runtime': SimpleNamespace(
            _vnf_menu_wrapper_active=reentrant, active_menu_serial=None, menu_records={}),
    })
    wrapper = ns['_vnf_make_menu_wrapper'](original)
    with pytest.raises(TypeError, match='game menu failed'):
        wrapper([('Yes', 1)], interact=reentrant)
    assert len(calls) == 1


@pytest.mark.parametrize('kind', ['function', 'kwargs', 'instance', 'partial'])
@pytest.mark.parametrize('enabled', [False, True])
def test_menu_omitted_interact_stays_omitted(kind, enabled):
    from functools import partial
    calls = []
    def legacy(items):
        calls.append((items, {}))
        return 'native'
    def forwarding(items, **kwargs):
        assert kwargs == {}, 'A custom choice screen does not accept interact'
        return legacy(items)
    class Menu(object):
        def __call__(self, items):
            return legacy(items)
    original = {'function': legacy, 'kwargs': forwarding,
                'instance': Menu(), 'partial': partial(legacy)}[kind]
    ns = load_shim_functions('_vnf_make_menu_wrapper', namespace={
        'vnf_player': SimpleNamespace(enabled=enabled),
        '_vnf_runtime': SimpleNamespace(
            _vnf_menu_wrapper_active=True, active_menu_serial=None, menu_records={}),
    })
    wrapper = ns['_vnf_make_menu_wrapper'](original)
    assert wrapper([]) == 'native'
    assert calls == [([], {})]


@pytest.mark.parametrize('positional', [False, True])
def test_menu_explicit_arguments_are_preserved(positional):
    calls = []
    def original(*args, **kwargs):
        calls.append((args, kwargs))
    ns = load_shim_functions('_vnf_make_menu_wrapper', namespace={
        'vnf_player': SimpleNamespace(enabled=True),
    })
    wrapper = ns['_vnf_make_menu_wrapper'](original)
    if positional:
        wrapper([], 'menu_window', False, screen='custom')
        assert calls == [(([], 'menu_window', False), {'screen': 'custom'})]
    else:
        wrapper([], interact=False, screen='custom')
        assert calls == [(([],), {'interact': False, 'screen': 'custom'})]


def test_no_menu_path_retries_type_errors_from_game_code():
    factory = next(node for node in ast.walk(parse_shim_python())
                   if isinstance(node, ast.FunctionDef)
                   and node.name == '_vnf_make_menu_wrapper')
    # Signature inspection may refuse an opaque callable. Menu execution must
    # never infer its signature by catching an error from inside the game.
    for node in ast.walk(factory):
        if isinstance(node, ast.Try) and node.handlers:
            calls = [call for statement in node.body for call in ast.walk(statement)
                     if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                     and call.func.id == 'original_fn']
            if calls:
                assert not any(isinstance(h.type, ast.Name) and h.type.id == 'TypeError'
                               for h in node.handlers)


def test_disabled_mouse_patch_preserves_duration_and_does_not_track_pointer():
    calls, parked = [], []
    player = SimpleNamespace(enabled=False)
    ns = load_shim_functions('_vnf_set_mouse_pos', namespace={
        'vnf_player': player,
        '_vnf_mouse': SimpleNamespace(parked=lambda *args: parked.append(args)),
        '_vnf_orig_set_mouse_pos': lambda *args, **kwargs: calls.append((args, kwargs)),
    })
    tree = parse_shim_python()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == '_vnf_set_mouse_pos'):
            ns = exec_shim_nodes([node], ns)
    ns['_vnf_set_mouse_pos'](3, 4)
    assert calls == [((3, 4), {})]
    assert parked == []
    player.enabled = True
    ns['_vnf_set_mouse_pos'](5, 6)
    assert calls[-1] == ((5, 6), {'duration': 0.001})
    assert parked == [(5, 6)]


def test_disabled_ast_menu_hook_does_not_filter_or_capture_game_objects():
    calls = []
    filtered = []
    player = SimpleNamespace(enabled=False)
    def original(menu):
        calls.append(menu)
        ns['renpy'].config.say_menu_text_filter(menu.items[0][0])
        if player.enabled:
            assert ns['_vnf_raw_menu_items'][0] == [{
                'label': 'Choice', 'condition': True, 'ast_index': 0,
                'has_block': True, 'is_caption': False}]
        return 'engine result'
    def game_filter(text):
        filtered.append(text)
        return text
    marker = object()
    ns = load_shim_functions('_vnf_ast_menu_execute_hook', '_vnf_flush_pending_menu_caption', namespace={
        'vnf_player': player,
        'renpy': SimpleNamespace(config=SimpleNamespace(say_menu_text_filter=game_filter)),
        '_vnf_raw_menu_items': [marker], '_vnf_orig_ast_menu_execute': original,
    })
    for node in ast.walk(parse_shim_python()):
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == '_vnf_ast_menu_execute_hook'):
            ns = exec_shim_nodes([node], ns)
    class Menu:
        items = [('Choice', True, ['block'])]
        execute = ns['_vnf_ast_menu_execute_hook']
    menu = Menu()
    assert menu.execute() == 'engine result'
    assert calls == [menu]
    assert filtered == ['Choice']
    assert ns['_vnf_raw_menu_items'] == [marker]
    player.enabled = True
    assert menu.execute() == 'engine result'
    assert calls == [menu, menu]
    assert filtered == ['Choice', 'Choice']  # Once per native invocation.
    assert ns['_vnf_raw_menu_items'] == [None]


def test_public_installations_gate_exact_engine_calls_at_call_time():
    installs = [node for node in ast.walk(parse_shim_python())
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == '_VNFPublicCallable'
                and getattr(node.targets[0], 'id', None) != '_vnf_init_save_location']
    assert {'renpy.show', 'renpy.hide', 'renpy.scene'} <= {
        node.value.args[1].value for node in installs
        if isinstance(node.value.args[1], ast.Constant)}
    cases = []
    for node in installs:
        public_name = node.value.args[1]
        names = {part.id for part in ast.walk(public_name) if isinstance(part, ast.Name)}
        assert names <= {'name'}, ast.unparse(public_name)
        cases.extend((node, name) for name in (
            ('open', 'open_new', 'open_new_tab') if names else (None,)))
    for installation, browser_name in cases:
        installation = copy.deepcopy(installation)
        callback, public_name, fallback = installation.value.args
        installation.value.args[0] = ast.copy_location(ast.Name(id='probe_callback', ctx=ast.Load()), callback)
        installation.value.args[2] = ast.copy_location(ast.Name(id='probe_original', ctx=ast.Load()), fallback)
        calls = []
        cfg = SimpleNamespace(enabled=False)
        def original(*args, **kwargs):
            calls.append((args, kwargs))
            raise TypeError('body error must not be retried')
        ns = exec_shim_nodes([installation], {
            'vnf_player': cfg, 'probe_callback': lambda *a, **kw: 'observed',
            'probe_original': original, 'name': browser_name,
            'renpy': SimpleNamespace(config=SimpleNamespace(), persistent=SimpleNamespace(),
                                     savelocation=SimpleNamespace(), ui=SimpleNamespace(),
                                     exports=SimpleNamespace()),
        })
        wrapped = eval(compile(ast.parse(ast.unparse(installation.targets[0]), mode='eval'),
                               '<public installation>', 'eval'), ns)
        public_name = eval(compile(ast.Expression(public_name), '<public name>', 'eval'), ns)
        for enabled in (False, True, False):
            cfg.enabled = enabled
            if enabled:
                assert wrapped('value', custom=True) == 'observed', public_name
            else:
                with pytest.raises(TypeError, match='body error'):
                    wrapped('value', custom=True)
        assert calls == [(('value',), {'custom': True})] * 2, public_name


def test_save_namespace_wrapper_is_the_only_ungated_public_installation():
    calls = [node for node in ast.walk(parse_shim_python())
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == '_VNFPublicCallable']
    ungated = [node for node in calls if len(node.args) == 2]
    assert len(ungated) == 1
    assert ungated[0].args[1].value == 'renpy.savelocation.init'


def test_disabled_say_and_window_hooks_leave_runtime_untouched():
    runtime = SimpleNamespace(display_say_payload='unchanged', drawing_empty_window=False,
                              character_text='unchanged')
    ns = load_shim_functions('_vnf_wrap_display_say', '_vnf_wrap_empty_window',
                             '_vnf_wrap_character_text',
                             namespace={'_vnf_runtime': runtime,
                                        '_vnf_flush_nvl_entries': lambda reason: pytest.fail(reason),
                                        'vnf_player': SimpleNamespace(enabled=False)})
    seen = []
    def original(*args, **kwargs):
        seen.append((args, kwargs))
        assert runtime.display_say_payload == 'unchanged'
        assert runtime.drawing_empty_window is False
        assert runtime.character_text == 'unchanged'
        return 'native'
    assert ns['_vnf_wrap_display_say'](original)('speaker', 'text', interact=False) == 'native'
    window = ns['_vnf_wrap_empty_window'](original)
    assert window._vnf_empty_window_wrapper
    assert window() == 'native'
    character = SimpleNamespace(what_prefix='[do_not_evaluate]', what_suffix='')
    assert ns['_vnf_wrap_character_text'](original)(character, 'text') == 'native'
    assert seen == [(('speaker', 'text'), {'interact': False}), ((), {}), ((character, 'text'), {})]


@pytest.mark.parametrize('modern', [False, True])
def test_label_gate_preserves_game_callback_and_deduplicates_mod_registration(modern):
    calls = []
    game = lambda *args: calls.append('game')
    mod = lambda *args: calls.append('mod')
    config = (SimpleNamespace(label_callbacks=[game]) if modern
              else SimpleNamespace(label_callback=game))
    player = SimpleNamespace(enabled=False)
    ns = load_shim_functions('_vnf_register_label_callback', '_vnf_reassert_label_callbacks',
                             namespace={'renpy': SimpleNamespace(config=config), 'vnf_player': player})
    for _ in range(3):
        ns['_vnf_register_label_callback'](mod)
        ns['_vnf_reassert_label_callbacks']()
    def invoke():
        callbacks = config.label_callbacks if modern else [config.label_callback]
        for callback in callbacks:
            callback('start', False)
    invoke()
    assert calls == ['game']
    player.enabled = True
    invoke()
    # Legacy observers must see the label before a game callback can Jump out;
    # engines with a native callback list retain the engine's list ordering.
    enabled_calls = ['game', 'mod'] if modern else ['mod', 'game']
    assert calls == ['game'] + enabled_calls
    del ns['vnf_player']  # Store-clean/reload must still delegate to the game.
    invoke()
    assert calls == ['game'] + enabled_calls + ['game']


def test_disabled_exception_hook_only_calls_the_game_handler():
    calls = []
    ns = load_shim_functions('_vnf_exception_handler', '_vnf_exception_passthrough', '_vnf_call_exception_handler', namespace={
        'vnf_player': SimpleNamespace(enabled=False),
        '_vnf_original_exception_handler': lambda *args: calls.append(args) or 'game-result',
    })
    # The real observer would need mouse, filesystem and client dependencies;
    # none exists in this fixture, so invoking any of it fails the test.
    wrapped = ns['_VNFPublicCallable'](ns['_vnf_exception_handler'],
                                      'renpy.config.exception_handler', ns['_vnf_exception_passthrough'])
    assert wrapped('error', 'trace') == 'game-result'
    assert calls == [('error', 'trace')]
    ns['_vnf_original_exception_handler'] = None
    assert wrapped('error') is False


def test_disabled_legacy_label_callback_preserves_game_errors():
    calls = []
    def game(*args):
        calls.append(args)
        raise ValueError('game error')
    config = SimpleNamespace(label_callback=game)
    ns = load_shim_functions('_vnf_register_label_callback', namespace={
        'renpy': SimpleNamespace(config=config), 'vnf_player': SimpleNamespace(enabled=False),
        '_vnf_log': lambda message: pytest.fail('disabled shim logged a game error'),
    })
    ns['_vnf_register_label_callback'](lambda *args: pytest.fail('disabled mod ran'))
    with pytest.raises(ValueError, match='game error'):
        config.label_callback('start', False)
    assert calls == [('start', False)]


def test_legacy_poller_is_gated_before_reading_clock_or_client():
    ticks = []
    player = SimpleNamespace(enabled=False)
    ns = load_shim_functions('_vnf_6x_poll_and_execute', namespace={
        'vnf_player': player, '_vnf_time': SimpleNamespace(time=lambda: ticks.append(1) or 10),
        '_vnf_client': type('Client', (), {'slot_id': property(lambda self: ticks.append(1))})(),
    })
    installation = next(node for node in ast.walk(parse_shim_python())
                        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                        and node.targets[0].id == '_vnf_6x_poll_and_execute')
    exec(compile(ast.Module(body=[installation], type_ignores=[]), '<poller installation>', 'exec'), ns)
    ns['_vnf_6x_poll_and_execute']()
    assert not ticks
    player.enabled = True
    ns['_vnf_6x_poll_and_execute']()
    assert ticks == [1]


def test_engine_observer_registrations_use_the_shared_enabled_gate():
    tree = parse_shim_python()
    guarded = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                and node.value.func.id in ('_vnf_guard_hook', '_vnf_safe_periodic', '_vnf_observer_hook', '_vnf_install_hook')):
            guarded.add(node.targets[0].id)
    callback_lists = {'periodic_callbacks', 'interact_callbacks', 'all_character_callbacks',
                      'all_nvl_callbacks', 'after_load_callbacks', 'start_callbacks', 'overlay_functions'}
    registrations = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == '_vnf_register_engine_callback'
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in callback_lists):
            registrations.append(node.args[1])
            continue
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ('append', 'insert')):
            continue
        owner = node.func.value
        if not (isinstance(owner, ast.Attribute) and owner.attr in callback_lists
                and isinstance(owner.value, ast.Attribute) and owner.value.attr == 'config'
                and isinstance(owner.value.value, ast.Name) and owner.value.value.id == 'renpy'):
            continue
        registrations.append(node.args[-1])
    for callback in registrations:
        if isinstance(callback, ast.Call):
            assert callback.func.id in ('_vnf_guard_hook', '_vnf_safe_periodic', '_vnf_observer_hook', '_vnf_install_hook')
        else:
            # Terminal cleanup restores preferences after enabled becomes false.
            # Cleanup must remain runnable after enabled becomes false; both
            # exceptions act only on outstanding state owned by this shim.
            assert callback.id in guarded | {'_vnf_finish_retirement', '_vnf_retry_mouse_cleanup'}, callback.id
    assert len(registrations) >= 20


def test_disabled_quit_still_restores_player_preferences():
    calls = []
    ns = load_shim_functions('_vnf_quit_callback', namespace={
        'vnf_player': SimpleNamespace(enabled=False),
        '_vnf_pref_shutdown': lambda: calls.append('restored'),
    })
    ns['_vnf_quit_callback']()
    assert calls == ['restored']


def test_reload_removes_owned_observers_in_every_registered_engine_list():
    kinds = ('label_callbacks', 'interact_callbacks', 'periodic_callbacks', 'start_callbacks',
             'all_character_callbacks', 'all_nvl_callbacks', 'after_load_callbacks',
             'quit_callbacks', 'overlay_functions')
    ns = load_shim_functions('_vnf_guard_hook', namespace={'vnf_player': SimpleNamespace(enabled=False)})
    game = lambda: None
    owned = ns['_vnf_guard_hook'](lambda: None)  # Anonymous mod callback still belongs to the shim.
    config = SimpleNamespace(**{kind: [game, owned] for kind in kinds})
    cleanup = load_shim_functions('_vnf_retire_previous_runtime',
        namespace={'renpy': SimpleNamespace(config=config)})
    cleanup['_vnf_retire_previous_runtime'](None)
    assert all(getattr(config, kind) == [game] for kind in kinds)


def test_store_rebindings_are_limited_to_plain_timeline_data():
    # All other rebinding globals are live transport/UI state. Their rollback
    # would restore an old request pointer or timer independently of its owner.
    declarations = {name for node in ast.walk(parse_shim_python())
                    if isinstance(node, ast.Global) for name in node.names}
    assert declarations == {
        '_vnf_current_progress_node', '_vnf_label_history', '_vnf_visited_progress_nodes',
    }


def test_progress_registration_keeps_one_unsaved_mapping_and_shared_nodes():
    graph = {}
    ns = load_shim_functions('_vnf_set_progress_graph', '_vnf_add_progress_node',
                             namespace={'_vnf_progress_graph': graph})
    check = lambda: True
    node = {'check': check, 'next': []}
    source = {'start': node}
    ns['_vnf_set_progress_graph'](source)
    assert ns['_vnf_progress_graph'] is graph and graph == source
    assert graph is not source and graph['start'] is node
    node['phase'] = 'prologue'
    assert graph['start']['phase'] == 'prologue'
    # Passing the registry itself must not erase it while taking the snapshot.
    ns['_vnf_set_progress_graph'](graph)
    assert graph == {'start': node}
    ns['_vnf_add_progress_node']('end', check=check, terminal=True)
    assert graph['end']['check'] is check and graph['end']['terminal']
    assert 'end' not in source
    assert ns['_vnf_set_progress_graph'](None) is False
    assert set(graph) == {'start', 'end'}  # Invalid registration is atomic.
    ns['_vnf_set_progress_graph']({})
    assert ns['_vnf_progress_graph'] is graph and not graph


def test_live_flags_are_not_written_as_game_store_attributes():
    writes = [node.attr for node in ast.walk(parse_shim_python())
              if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
              and node.attr.startswith('_vnf_') and isinstance(node.value, ast.Attribute)
              and isinstance(node.value.value, ast.Name)
              and node.value.value.id == 'renpy' and node.value.attr == 'store']
    assert writes == []


def test_mod_callback_configuration_never_becomes_a_store_rebinding():
    runtime = ModuleType('containment_runtime')
    ns = load_shim_functions('_vnf_set_progress_interpreter', '_vnf_set_diag_state_vars',
                             namespace={'_vnf_runtime': runtime})
    callback = lambda *args: {'phase': 'current'}
    ns['_vnf_set_progress_interpreter'](callback)
    ns['_vnf_set_diag_state_vars'](['money'])
    assert runtime._vnf_progress_interpreter is callback
    assert runtime._vnf_diag_state_vars == ['money']
    assert '_vnf_progress_interpreter' not in ns and '_vnf_diag_state_vars' not in ns


def test_store_bindings_are_private_except_existing_mod_api():
    bindings = set()
    class StoreBindings(ast.NodeVisitor):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Store):
                bindings.add(node.id)
        def visit_FunctionDef(self, node):
            bindings.add(node.name)
        visit_ClassDef = visit_FunctionDef
        def visit_Import(self, node):
            bindings.update(a.asname or a.name.split('.')[0] for a in node.names)
        def visit_ImportFrom(self, node):
            bindings.update(a.asname or a.name for a in node.names)
        def visit_ExceptHandler(self, node):
            if node.name:
                bindings.add(node.name)
            self.generic_visit(node)
        def visit_Lambda(self, node):
            pass
        # List comprehensions leak their target on the supported Python 2.
        # These other expressions have their own scopes on both Python versions.
        visit_GeneratorExp = visit_Lambda
        visit_SetComp = visit_Lambda
        visit_DictComp = visit_Lambda
    StoreBindings().visit(parse_shim_python())
    public = {name for name in bindings if not name.lower().startswith(('_vnf', 'vnf'))}
    # Remaining declared compatibility bindings; screen exclusion registration
    # moved to the public adapter API and no longer exposes its mutable set.
    assert public == {'_register_periodic', '_CONTROL_EXCEPTIONS', '_time_monotonic'}


def test_legacy_adapter_aliases_share_current_runtime_objects():
    aliases = {'_CONTROL_EXCEPTIONS': '_VNF_CONTROL_EXCEPTIONS',
               '_time_monotonic': '_vnf_time_monotonic'}
    clock = lambda: 123
    values = {'_VNF_CONTROL_EXCEPTIONS': (KeyboardInterrupt,),
              '_vnf_clock': clock, '_vnf_time_monotonic': clock, '_vnf_elapsed_time': clock}
    nodes = [node for node in ast.walk(parse_shim_python())
             if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id in set(aliases) | {'_vnf_time_monotonic'}]
    ns = exec_shim_nodes(nodes, values)
    for old, current in aliases.items():
        assert ns[old] is ns[current]
    assert ns['_time_monotonic']() == 123


def private_import_namespace():
    # Execute the actual imports, including imports inside compatibility tries,
    # without test-loader aliases standing in for the production bindings.
    imports = [node for node in ast.walk(parse_shim_python())
               if isinstance(node, ast.Import)
               and any(alias.name in MODULES and alias.asname ==
                       '_vnf_' + alias.name + '_module' for alias in node.names)]
    ns = {}
    exec(compile(ast.Module(body=imports, type_ignores=[]), '<shim imports>', 'exec'), ns)
    return ns


def _unscoped_module_reads(source):
    pending = [symtable.symtable(source, '<shim bindings>', 'exec')]
    found = []
    while pending:
        table = pending.pop()
        for name in MODULES.intersection(table.get_identifiers()):
            symbol = table.lookup(name)
            if symbol.is_referenced() and symbol.is_global():
                found.append((table.get_name(), name))
        pending.extend(table.get_children())
    return found


@pytest.mark.parametrize('source,unsafe', [
    ('os.getcwd()', True),
    ('def callback():\n return os.getcwd()', True),
    ('def callback():\n import os\n return os.getcwd()', False),
    ('def callback():\n import os\n def inner():\n  return os.getcwd()\n return inner', False),
    ('def callback():\n global os\n return os.getcwd()', True),
])
def test_module_guard_distinguishes_local_imports_from_game_globals(source, unsafe):
    assert bool(_unscoped_module_reads(source)) is unsafe


def test_shim_module_imports_do_not_bind_game_names():
    ns = private_import_namespace()
    assert MODULES.isdisjoint(ns)
    assert {'_vnf_' + name + '_module' for name in MODULES} <= ns.keys()
    # Helpers may import into their own function scope. A global read could
    # still resolve to a game variable, including one used by a nested helper.
    assert not _unscoped_module_reads(ast.unparse(parse_shim_python()))


def test_game_module_name_collisions_cannot_break_request_or_logging():
    ns = private_import_namespace()
    ns.update({name: 'game value: ' + name for name in MODULES})
    queued = []
    ns.update({
        '_vnf_stamp_startup_event': lambda event: event,
        '_vnf_note_gameplay_event': lambda event: None,
        '_vnf_restore_request': lambda event: None,
        '_vnf_log_ring': deque(maxlen=5),
        'vnf_player': SimpleNamespace(debug=False),
    })
    ns = load_shim_functions('push_request', '_wait_for_delivery', '_vnf_log', namespace=ns)
    client = SimpleNamespace(_queue_post=lambda *args, **kwargs: queued.append((args, kwargs)))
    from types import MethodType
    client._engine_thread = ns['_vnf_threading_module'].current_thread()
    client._wait_for_delivery = MethodType(ns['_wait_for_delivery'], client)
    request_id = ns['push_request'](client, 'choice_request', full_items=[])
    assert request_id
    assert len(queued) == 1
    ns['_vnf_log']('host names are unchanged')
    assert 'host names are unchanged' in ns['_vnf_log_ring'][-1]
    assert all(ns[name] == 'game value: ' + name for name in MODULES)


@pytest.mark.parametrize('nvl', [False, True])
def test_runtime_menu_reassignment_saves_and_loads_without_shim(monkeypatch, nvl):
    engine = ModuleType('renpy')
    python = ModuleType('renpy.python')
    engine.python = python
    python.renpy = engine
    exec('def py_eval(expression):\n    return eval(expression, globals())', python.__dict__)
    monkeypatch.setitem(sys.modules, 'renpy', engine)
    monkeypatch.setitem(sys.modules, 'renpy.python', python)
    calls = []
    def original(items, **kwargs):
        calls.append((items, kwargs))
        return 'native-result'
    ns = load_shim_functions('_vnf_make_menu_wrapper', namespace={
        'renpy': engine, 'vnf_player': SimpleNamespace(enabled=False)})
    wrapper = ns['_vnf_make_menu_wrapper'](original, is_nvl_menu=nvl)
    python.nvl_menu = engine.display_menu = wrapper
    assert wrapper([('Yes', 1)]) == 'native-result'
    assert len(calls) == 1
    # Ren'Py's runtime `menu = nvl_menu` puts this value in saved store roots.
    data = pickle.dumps({'store.menu': wrapper}, protocol=2)
    assert b'_VNFPublicCallable' not in data and b'_wrapper' not in data
    assert pickle.loads(data)['store.menu'] is wrapper
    # Simulate uninstall: only the engine's public function remains available.
    python.nvl_menu = engine.display_menu = original
    ns.clear()
    restored = pickle.loads(data)['store.menu']
    assert restored is original
    assert restored([('Yes', 1)]) == 'native-result'


@pytest.mark.parametrize('kind', ['named', 'lambda', 'closure', 'menu'])
def test_saved_custom_menu_retains_callable_after_menu_rebinding_and_uninstall(monkeypatch, kind):
    engine, python, game = ModuleType('renpy'), ModuleType('renpy.python'), ModuleType('owned_menu')
    engine.python = python
    exec('def py_eval(expression, globals=None, locals=None):\n    return eval(expression, evaluation_globals, locals)', python.__dict__)
    exec('def custom_menu(items):\n    return "custom"', game.__dict__)
    exec('def factory():\n    value = "custom"\n    def closure(items):\n        return value\n    return closure', game.__dict__)
    for module in (engine, python, game):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    ns = load_shim_functions('_vnf_make_menu_wrapper', namespace={
        'renpy': engine, 'vnf_player': SimpleNamespace(enabled=False)})
    if kind == 'menu':
        exec('def menu(items):\n    return "custom"', game.__dict__)
    original = {'named': game.custom_menu, 'lambda': lambda items: 'custom',
                'closure': game.factory(), 'menu': getattr(game, 'menu', None)}[kind]
    wrapper = ns['_vnf_make_menu_wrapper'](original, public_name='menu')
    game.menu = wrapper
    python.evaluation_globals = dict(menu=wrapper, _vnf_make_menu_wrapper=ns['_vnf_make_menu_wrapper'])
    data = pickle.dumps({'saved_menu': wrapper}, protocol=2)
    replacement = ns['_vnf_make_menu_wrapper'](lambda items: 'replacement', public_name='menu')
    game.menu = python.evaluation_globals['menu'] = replacement
    restored = pickle.loads(data)['saved_menu']
    assert restored._vnf_public_name == 'menu'
    assert restored([]) == ('custom' if kind == 'named' else 'replacement')
    python.evaluation_globals = dict(menu=original)
    ns.clear()
    assert pickle.loads(data)['saved_menu']([]) == 'custom'
    assert b'_VNFPublicCallable' not in data


@pytest.mark.parametrize('kind', ['show', 'hide', 'scene'])
@pytest.mark.parametrize('enabled', [False, True])
def test_visual_hooks_chain_custom_config_and_export_once(kind, enabled):
    calls, events, shots = [], [], []
    def native(*args, **kwargs):
        calls.append(('engine', args, kwargs))
        return 'rendered'
    engine = SimpleNamespace(config=SimpleNamespace(), exports=SimpleNamespace())
    ns = load_shim_functions('_vnf_config_visual_hook', '_vnf_save_original',
        '_vnf_' + kind + '_wrapper', namespace={
            'renpy': engine, '_vnf_sys_mod': SimpleNamespace(_vnf_patch_originals={}),
            '_vnf_runtime': SimpleNamespace(), 'vnf_player': SimpleNamespace(enabled=enabled),
            '_vnf_client': SimpleNamespace(push_event=events.append),
            '_vnf_log': lambda *args: None, '_vnf_request_screenshot': shots.append,
            '_vnf_original_' + kind: native})
    setattr(engine.exports, kind, ns['_vnf_' + kind + '_wrapper'])
    def custom(*args, **kwargs):
        calls.append(('game', args, kwargs))
        return getattr(engine.exports, kind)(*args, **kwargs)
    setattr(engine.config, kind, custom)
    hook = ns['_vnf_config_visual_hook'](kind)
    assert hook('owned', custom_option=True) == 'rendered'
    assert calls == [('game', ('owned',), {'custom_option': True}),
                     ('engine', ('owned',), {'custom_option': True})]
    assert len(events) == int(enabled)
    assert len(shots) == int(enabled and kind != 'hide')
    def broken(*args):
        raise ValueError('game error')
    setattr(engine.config, kind, broken)
    # Developer reload replaces the game hook while the registry survives.
    with pytest.raises(ValueError, match='game error'):
        ns['_vnf_config_visual_hook'](kind)('owned')


def test_dump_tree_does_not_expose_hidden_showif_text():
    from test_visible_action_scrape import Container, Text, ShowIf
    tree = Container(Text('Visible'), ShowIf(False, Text('Hidden spoiler')),
                     ShowIf(True, Text('Shown condition')))
    ns = load_shim_functions('_vnf_cmd_dump_tree', namespace={
        'renpy': SimpleNamespace(get_screen=lambda tag: tree,
            text=SimpleNamespace(extras=SimpleNamespace(filter_text_tags=lambda text, **kw: text))),
        '_vnf_log': lambda *args: None, '_vnf_substitute': lambda text: text})
    result = ns['_vnf_cmd_dump_tree']('dump_tree', {'screen': 'owned'})
    assert result['success']
    assert 'Visible' in result['tree'] and 'Shown condition' in result['tree']
    assert 'Hidden spoiler' not in result['tree']


def test_disabled_periodic_hook_does_not_read_clock_or_call_mod():
    callbacks, calls, clock_reads = [], [], []
    cfg = SimpleNamespace(enabled=False, debug=False)
    def clock():
        clock_reads.append(cfg.enabled)
        return 10
    ns = load_shim_functions('_register_periodic', '_vnf_safe_periodic', '_vnf_clock', namespace={
        'vnf_player': cfg,
        'renpy': SimpleNamespace(config=SimpleNamespace(periodic_callbacks=callbacks)),
        '_vnf_time_module': SimpleNamespace(monotonic=clock, time=clock),
        '_vnf_elapsed_time': clock,
    })
    ns['_register_periodic'](lambda: calls.append('mod read'), 2)
    assert len(callbacks) == 1
    callbacks[0]()
    assert calls == []
    assert clock_reads == []
    cfg.enabled = True
    callbacks[0]()
    assert calls == ['mod read']
    assert clock_reads == [True]
    cfg.enabled = False
    callbacks[0]()
    assert calls == ['mod read']
    assert clock_reads == [True]


def test_hook_gate_preserves_disabled_fallback_arguments_and_exceptions():
    cfg = SimpleNamespace(enabled=False)
    calls = []
    def native(*args, **kwargs):
        calls.append((args, kwargs))
        raise TypeError('a native function body error, not an argument mismatch')
    ns = load_shim_functions('_vnf_guard_hook', namespace={'vnf_player': cfg})
    hook = ns['_vnf_guard_hook'](lambda *a, **kw: 'enabled', native)
    with pytest.raises(TypeError, match='native function body'):
        hook('value', flag=False)
    assert calls == [(('value',), {'flag': False})]
    cfg.enabled = True
    assert hook('value', flag=False) == 'enabled'


def test_inventory_baseline_retains_game_objects_only_in_runtime():
    runtime = ModuleType('containment_runtime')
    runtime._vnf_last_inventory = runtime._vnf_last_stats = None
    events = []
    ns = load_shim_functions(
        '_vnf_stats_delta', '_vnf_inventory_delta', '_vnf_publish_inventory_stats',
        namespace={
            '_vnf_runtime': runtime,
            '_vnf_client': SimpleNamespace(push_event=events.append),
            'vnf_player': SimpleNamespace(debug=False),
            '_vnf_time': SimpleNamespace(time=lambda: 1),
        })
    stats = {'game_object': lambda: None}
    ns['_vnf_publish_inventory_stats']([], stats)
    ns['_vnf_publish_inventory_stats']([], stats)
    assert runtime._vnf_last_stats is stats
    assert runtime._vnf_last_inventory == []
    assert '_vnf_last_stats' not in ns and '_vnf_last_inventory' not in ns
    assert [event['type'] for event in events] == ['inventory_update', 'stats_update']


@pytest.mark.parametrize('arity', [1, 3])
@pytest.mark.parametrize('kind', ['function', 'instance', 'partial'])
def test_exception_dispatch_matches_engine_without_retry(arity, kind):
    from functools import partial
    calls = []
    # The engine dispatches with inspect.signature on its own interpreter.
    # Python 3.10's inspect drops the first parameter of a staticmethod
    # __call__, so the instance double uses an ordinary method, whose
    # signature reads the same on every Python 3.
    if arity == 1:
        def native(te):
            calls.append((te,))
            return 'handled'
        class Handler(object):
            def __call__(self, te):
                return native(te)
    else:
        def native(short, full, filename):
            calls.append((short, full, filename))
            return 'handled'
        class Handler(object):
            def __call__(self, short, full, filename):
                return native(short, full, filename)
    target = {'function': native, 'instance': Handler(), 'partial': partial(native)}[kind]
    ns = load_shim_functions('_vnf_call_exception_handler', namespace={})
    te = ('short', 'full', 'traceback.txt')
    assert ns['_vnf_call_exception_handler'](target, (te,)) == 'handled'
    assert calls == ([(te,)] if arity == 1 else [te])


def test_exception_handler_body_type_error_is_not_retried():
    calls = []
    def native(te):
        calls.append(te)
        raise TypeError('inside handler')
    ns = load_shim_functions('_vnf_call_exception_handler', namespace={})
    with pytest.raises(TypeError, match='inside handler'):
        ns['_vnf_call_exception_handler'](native, (('short', 'full', 'file'),))
    assert len(calls) == 1


@pytest.mark.parametrize('mapped', [False, True])
def test_init_nvl_mapping_uses_one_public_holder(mapped):
    import textwrap
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'vnflight.rpy').read_text(encoding='utf-8')
    block = source.split('    # One NVL holder', 1)[1]
    block = block[block.index('    _vnf_nvl_menu_wrapper = None'):]
    block = block.split('    # -------------------------------------------------------------------------', 1)[0]
    nvl, adv = lambda items: 'nvl', lambda items: 'adv'
    store = SimpleNamespace(nvl_menu=nvl, menu=nvl if mapped else adv)
    renpy = SimpleNamespace(store=store, exports=SimpleNamespace())
    holder = object()
    calls = []
    def make(fn, **kwargs):
        calls.append((fn, kwargs))
        return holder
    ns = dict(renpy=renpy, _vnf_original_nvl_menu=nvl,
              _vnf_original_display_menu=adv, _vnf_display_menu_wrapper=adv,
              _vnf_make_menu_wrapper=make)
    exec(compile(textwrap.dedent(block), 'actual-nvl-installation', 'exec'), ns)
    assert store.nvl_menu is holder
    assert (store.menu is store.nvl_menu) is mapped
    assert len(calls) == 1


def test_store_original_is_refreshed_after_developer_reload():
    old_globals = {'answer': 'old'}
    new_globals = {'answer': 'new'}
    exec('def nvl_menu(items): return answer', old_globals)
    exec('def nvl_menu(items): return answer', new_globals)
    old = old_globals['nvl_menu']
    fresh = new_globals['nvl_menu']
    store = SimpleNamespace(nvl_menu=fresh)
    registry = {'nvl_menu': old}
    old_globals.clear()
    ns = load_shim_functions('_vnf_save_original', namespace={
        'renpy': SimpleNamespace(store=store),
        '_vnf_sys_mod': SimpleNamespace(_vnf_patch_originals=registry)})
    assert ns['_vnf_save_original']('nvl_menu', store, 'nvl_menu')([]) == 'new'
    store.nvl_menu = SimpleNamespace(_vnf_public_name='nvl_menu')
    assert ns['_vnf_save_original']('nvl_menu', store, 'nvl_menu') is fresh


def test_shim_class_bases_are_native_not_store_object():
    classes = [n for n in ast.walk(parse_shim_python()) if isinstance(n, ast.ClassDef)]
    assert classes
    for node in classes:
        if node.name in {'Timespec', 'Timebase'}:
            assert len(node.bases) == 1 and ast.unparse(node.bases[0]) == 'clock_ctypes.Structure'
            continue
        if node.name == '_VNFExternalLinkReturned':
            assert len(node.bases) == 1 and ast.unparse(node.bases[0]) == 'Exception'
            continue
        if node.name == '_VNFGuidance':  # Native text, never stored.
            assert len(node.bases) == 1 and ast.unparse(node.bases[0]) == "_vnf_bi_type(u'')"
            continue
        if node.name == '_VNFControlOwner':  # Native tuple, never stored.
            assert len(node.bases) == 1 and ast.unparse(node.bases[0]) == '_vnf_bi_type(())'
            continue
        if node.name == 'NoRedirect':
            assert len(node.bases) == 1 and ast.unparse(node.bases[0]) == 'module.HTTPRedirectHandler'
            continue
        assert all(isinstance(base, ast.Name) and base.id in (
                       "_VNF_NATIVE_OBJECT_TYPE", "_VNF_NATIVE_LIST_TYPE")
                   for base in node.bases), node.name


def _saved_state_declaration(source):
    import re
    # Native default/define statements require a variable name after their
    # optional init priority. Python locals named default or define do not.
    # Match Ren'Py's broader word prefix, including continued logical lines.
    source = re.sub(r"\\\r?\n", " ", source)
    return re.search(r"(?m)^[ \t]*(?:default|define)[ \t]+"
                     r"(?:[+-]?\d+[ \t]*)?[a-zA-Z_\u00a0-\ufffd]", source)


def test_shim_has_no_unconditional_saved_defaults_or_defines():
    from pathlib import Path
    source = (Path(__file__).parents[1] / 'vnflight.rpy').read_text(encoding='utf-8')
    assert not _saved_state_declaration(source)


@pytest.mark.parametrize('source', [
    'init -990 python:\n    def target():\n        default = focus.default_focus\n        return default',
    'python early:\n    define = None\n    default: object = None',
    'init python:\n    default, define = None, None\n    default += 1',
])
def test_saved_state_guard_accepts_python_local_assignments(source):
    assert not _saved_state_declaration(source)


@pytest.mark.parametrize('declaration', [
    'default _vnf_runtime = object()',
    'define _vnf_runtime = object()',
    'default -1 _vnf_runtime = None',
    'define 10 custom._vnf_runtime = None',
    'define config.callbacks += [callback]',
    'define config.values["name"] |= {"value"}',
    'default name_\u0111 = None',
    'default \u2603 = None',
    'default \\\n    _vnf_runtime = object()',
    'define -1 \\\n    custom._vnf_runtime = object()',
])
@pytest.mark.parametrize('indent', ['', 'init:\n    ', 'init:\n    if True:\n        '])
def test_saved_state_guard_rejects_native_declarations(declaration, indent):
    assert _saved_state_declaration(indent + declaration)


@pytest.mark.parametrize('callback', ['_vnf_on_label', '_vnf_start_callback'])
def test_disabled_story_callbacks_do_not_create_saved_history(callback):
    ns = load_shim_functions(callback, namespace={'vnf_player': SimpleNamespace(enabled=False)})
    ns.pop('_vnf_label_history', None)
    ns[callback](*(['garden'] if callback == '_vnf_on_label' else []))
    assert '_vnf_label_history' not in ns


def test_history_store_writes_have_only_the_enabled_callback_owners():
    tree = parse_shim_python()
    owners = set()
    for node in tree.body:
        writes = [n for n in ast.walk(node) if isinstance(n, ast.Name)
                  and isinstance(n.ctx, ast.Store) and n.id == '_vnf_label_history']
        if writes:
            assert isinstance(node, ast.FunctionDef)
            owners.add(node.name)
    assert owners == {'_vnf_on_label', '_vnf_start_callback'}
