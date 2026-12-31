"""Source-executed SDK input contracts; scene storage and event loop are modeled.

No renderer or native process is started. Input.event/update_text, native input
exports, screen lookup and nested-context entry execute their audited SDK code.
"""
import ast
import hashlib
import json
from pathlib import Path
import threading
import time
import types
from types import SimpleNamespace as N

from native_screen_context import install_native_screen_context
import test_shim_static

FIXTURES = Path(__file__).parent / 'fixtures'
SDK = json.loads((FIXTURES / 'engine_input_submission.json').read_text(encoding='utf-8'))
EXPORTS = json.loads((FIXTURES / 'engine_input_exports.json').read_text(encoding='utf-8'))
PROPERTIES = json.loads((FIXTURES / 'engine_input_property_precedence.json').read_text(encoding='utf-8'))
DISPATCH = json.loads((FIXTURES / 'engine_input_screen_dispatch.json').read_text(encoding='utf-8'))


def execute_sdk(row, namespace):
    assert hashlib.sha256(row['source'].encode()).hexdigest() == row['source_sha256']
    # SDK6 syntax-only translation for this Python3 test host. The stored
    # source and hash remain exactly the audited Python2 SDK function.
    source = row['source'].replace('except renpy.game.JumpOutException, e:',
                                 'except renpy.game.JumpOutException as e:')
    exec(compile(source, row['path'], 'exec'), namespace)


def screen_input_properties(widget_properties, **screen_properties):
    """Execute the SDK8 screen/id precedence before constructing native Input."""
    namespace = dict(keywords=dict(id='input', **screen_properties),
                     screen=N(widget_properties=widget_properties))
    execute_sdk(PROPERTIES, namespace)
    return namespace['keywords']


def install_input_dispatch(p):
    """Use SDK screen/container event dispatch, including its screen context."""
    screen_ns = vars(p.renpy.display.screen)
    screen_ns.update(OLD=4, HIDE=3)
    execute_sdk(DISPATCH[p.version]['screen_event'], screen_ns)
    layout_ns = dict(renpy=p.renpy, xrange=range)
    execute_sdk(DISPATCH[p.version]['container_event'], layout_ns)
    execute_sdk(DISPATCH[p.version]['run'], p.sdk_ns)
    p.renpy.display.behavior.run = p.sdk_ns['run']
    p.renpy.python = N(py_eval=lambda expression, **kwargs: expression)
    p.renpy.display.layout.check_modal = lambda *args: False

    def root():
        owner = p.current.scene_lists.screens['screens', 'input' if p.version == '6.99.4' else 'custom_input']
        owner.phase, owner.copied_from, owner.screen.sensitive = 1, None, True
        owner.event = screen_ns['event'].__get__(owner)
        owner.child.event = layout_ns['event'].__get__(owner.child)
        owner.child.offsets = [(0, 0)] * len(owner.child.children)
        for child in owner.child.children:
            if type(child) is Text:
                child.event = lambda *args: None
        return owner
    return root


def load_shim(names, namespace):
    names = list(names) + test_shim_static.shown_input_helpers(names, namespace)
    source = test_shim_static.SHIM.read_text(encoding='utf-8')
    tree, index = test_shim_static._fixture_source_index(source, str(test_shim_static.SHIM))
    selected = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    assert set(names) == {node.name for node in selected}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(test_shim_static.SHIM), 'exec'), namespace)


class IgnoreEvent(Exception):
    pass


class EndInteraction(Exception):
    def __init__(self, value):
        self.value = value
        super().__init__(value)


class InteractionStillOpen(Exception):
    pass


class ScreenDisplayable:
    pass


class Container:
    pass


class Text:
    def __init__(self, prompt):
        self.text_parameter = [prompt]
        self.text = [prompt]
        self.tokenized = False
        self.mask = None


class _InputFields:
    def __init__(self, props, action=None):
        self.__dict__.update(props)
        self.content = props['default']
        self.caret_pos = len(self.content)
        self.old_caret_pos = self.caret_pos
        self.action = action
        self.value = None
        self.changed = None
        self.edit_text = ''
        self.prefix = self.suffix = ''
        self.caret = '|'
        self.style = N(caret=None)
        self.mask = props.get('mask')
        self.multiline = props.get('multiline', False)

    def set_text(self, values):
        self.rendered_text = values


class SceneLists:
    def __init__(self):
        self.screens = {}

    def get_displayable_by_tag(self, layer, tag):
        return self.screens.get((layer, tag))

    def get_displayable_by_name(self, layer, name):
        return next((screen for (lay, _), screen in self.screens.items()
                     if lay == layer and screen.screen_name == name), None)

    @property
    def layers(self):
        return {layer: [N(tag=tag, displayable=screen)
                        for (lay, tag), screen in self.screens.items() if lay == layer]
                for layer in ('screens', 'overlay')}


class Context:
    def __init__(self, rollback=False, parent=None, clear=False):
        self.current = object()
        self.scene_lists = SceneLists()
        if parent is not None:
            self.scene_lists.screens = dict(parent.scene_lists.screens)
        # Test config.context_clear_layers=[] preserves all copied layers,
        # including SDK6/7's unconditional Context(clear=True).

    do_deferred_rollback = lambda self: None
    pop_all_dynamic = lambda self: None


class Client:
    def __init__(self):
        self.events = []
        self.requests = []
        self._closed = False
        self.slot_id = 1
        self._cfg = N(bridge_url='http://127.0.0.1:1')

    def push_event(self, event):
        self.events.append(dict(event))

    push_event_sync = push_event

    def push_request(self, kind, **kwargs):
        request_id = 'probe-request-' + str(len(self.requests) + 1)
        self.requests.append(dict(type=kind, id=request_id, **kwargs))
        return request_id

    def cancel_request_retry(self, request_id):
        pass

    def has_pending_critical_events(self):
        return False


def noop(*args, **kwargs):
    pass


def make_model(version='8.5.2'):
    Input = type("Input", (_InputFields,), {})
    current = Context()
    contexts = [current]
    client = Client()
    runtime = N(timeline_serial=0, native_input_scope=None,
                action_binding_types={}, action_binding_recovery_functions={},
                _vnf_synthetic_input_req=None, rewind_hold=None,
                _vnf_old_max_default=None, request_poll_owner=None,
                poll_lock=threading.RLock(), poll_shutdown=threading.Event(),
                command_poll_epoch=object(), poll_enabled_token=object(), poll_workers={})
    player = N(enabled=True, allow_user_override=False, action_timeout=30,
               pre_resolve_enabled=False, typing_speed=100, post_typing_delay=0)
    renpy = N(game=N(context=lambda: contexts[-1], contexts=contexts, after_rollback=True,
                    log=N(current=None), JumpOutException=type('JumpOutException', (Exception,), {}),
                    RestartContext=type('RestartContext', (Exception,), {}),
                    RestartTopContext=type('RestartTopContext', (Exception,), {})),
              store=N(), config=N(disable_input=False, autosave_on_input=False,
                                   implicit_with_none=False, screen_width=800, screen_height=600,
                                   layers=['screens', 'overlay'], top_layers=[], context_clear_layers=[]),
              execution=N(Context=Context),
              emscripten=False, text=N(text=N(Text=Text)))
    renpy.display = N(layout=N(Container=Container),
                      screen=N(ScreenDisplayable=ScreenDisplayable),
                      behavior=N(Input=Input, run=lambda action: action()),
                      core=N(IgnoreEvent=IgnoreEvent, EndInteraction=EndInteraction),
                      focus=N(focus_list=[], clear_focus=noop),
                      interface=N(text_editing=None, enter_context=noop, restart_interaction=False),
                      render=N(redraw=noop))
    renpy.exports = N(in_fixed_rollback=lambda: False, mode=noop,
                      roll_forward_info=lambda: None, has_screen=lambda name: True,
                      shown_window=noop, checkpoint=noop, restart_interaction=noop,
                      current_interact_type=lambda: 'input',
                      scene_lists=lambda: renpy.game.context().scene_lists)
    renpy.easy = N(split_properties=lambda kwargs, *_: (
        {k[5:]: v for k, v in kwargs.items() if k.startswith('show_')},
        {k: v for k, v in kwargs.items() if not k.startswith('show_')}))
    sdk_ns = {'renpy': renpy, 'ScreenDisplayable': ScreenDisplayable,
              'get_screen_variant': lambda name: N(layer='screens'),
              'current_screen': lambda: None,
              'map_event': lambda event, key: event.binding == key,
              'pygame': N(KEYDOWN=1, KMOD_LALT=1, key=N(get_mods=lambda: 0)),
              'run': lambda action: action(), 'CaretBlink': type('CaretBlink', (), {}),
              'contexts': contexts, 'interface': renpy.display.interface}
    sdk_ns.update(basestring=str, unicode=str, has_screen=renpy.exports.has_screen,
                  in_fixed_rollback=renpy.exports.in_fixed_rollback)
    for name, row in SDK[version]['engine'].items():
        execute_sdk(row, sdk_ns)
    renpy.exports.get_screen = sdk_ns['get_screen']
    renpy.display.screen.get_displayable = sdk_ns.get('get_displayable', noop)
    renpy.display.screen.get_widget = sdk_ns.get('get_widget', sdk_ns.get('get_displayable'))
    renpy.exports.end_interaction = sdk_ns['end_interaction']
    for name, row in SDK[version]['functions'].items():
        execute_sdk(row, sdk_ns)
        setattr(Input, name, sdk_ns[name])
    execute_sdk(SDK[version]['engine']['input'] if version == '6.99.4' else EXPORTS[version], sdk_ns)

    ns = {'renpy': renpy, 'vnf_player': player, '_vnf_runtime': runtime,
          '_vnf_client': client, '_VNF_NATIVE_OBJECT_TYPE': object,
          '_VNF_NATIVE_DICT_TYPE': dict, '_VNF_NATIVE_LIST_TYPE': list, '_VNF_NATIVE_SET_TYPE': set,
          '_VNF_CONTROL_EXCEPTIONS': (EndInteraction,), '_vnf_EndInteraction': EndInteraction,
          '_vnf_types': types, '_vnf_time': time, '_vnf_time_module': time,
          '_vnf_elapsed_time': time.monotonic, '_vnf_time_monotonic': time.monotonic, '_vnf_is_renpy6': False,
          'basestring': str, '_vnf_text': lambda value, *args: str(value),
          '_vnf_stringify': str, '_vnf_plain_text': lambda text, **kwargs: text,
          '_vnf_is_mapping': lambda value: isinstance(value, dict),
          '_vnf_is_sequence': lambda value: isinstance(value, (tuple, list)),
          '_vnf_engine_entry': lambda callback, *args, **kwargs: callback(*args, **kwargs),
          '_vnf_original_input': sdk_ns['input'], '_vnf_log': noop,
          '_vnf_observe_rollback_resume': noop, '_vnf_suspend_foreign_menu': noop,
          '_vnf_release_choice_scroll': noop, '_vnf_stop_request_acquisition': noop,
          '_vnf_arm_request_poll': noop, '_vnf_unblock_mouse': noop,
          '_vnf_start_poll_worker': lambda kind: {'wake': threading.Event()},
          '_vnf_release_mouse_claim': noop, '_vnf_move_mouse': noop,
          '_vnf_finish_choice_attempt': noop, '_vnf_report_pending_choice': noop,
          '_vnf_choice_scroll_guard': lambda: True,
          '_vnf_pref_sync_auto_advance': noop,
          '_vnf_is_generic_game_menu_showing': lambda: False,
          '_vnf_shim_resolved_flag': [False], '_vnf_preresolve': N(reset=noop),
          '_vnf_screen_input_tag': [None], '_vnf_screen_input_widget': [None],
          '_vnf_screen_input_owner': [None], '_vnf_filled_input_screen': [None],
          '_vnf_current_menu_context': [None], '_vnf_autoskip': N(resolve_native_input=None)}
    names = ['_vnf_clock', '_VNFRequestState', '_VNFRequestScope', '_VNFExternalLinkReturned',
        '_vnf_register_engine_callback', '_vnf_rendered_text_tokens', '_vnf_binding_instance_dict',
        '_vnf_input_wrapper', '_vnf_call_native_input', '_vnf_native_input_current',
        '_vnf_native_prompt_text', '_vnf_input_after_draw', '_vnf_transform_input_prompt',
        '_vnf_retire_before_native_input', '_vnf_set_active_input_request',
        '_vnf_publish_request', '_vnf_claim_rewind_hold', '_vnf_release_rewind_hold',
        '_vnf_abandon_rewind_hold', '_vnf_accept_input_action',
        '_vnf_observation_max_duration', '_vnf_begin_observation',
        '_vnf_input_observation_current', '_vnf_find_input_widget',
        '_vnf_displayable_children', '_vnf_is_displayable',
        '_vnf_input_characters', '_vnf_constrain_input_text', '_vnf_show_input_text', '_vnf_retire_faulted_input',
        '_vnf_input_callback', '_vnf_input_widget_current', '_vnf_report_input_delivery',
        '_vnf_capture_action_binding', '_vnf_compare_action_binding_records', '_vnf_binding_reduce',
        '_vnf_binding_type_name', '_vnf_action_binding_fields', '_vnf_binding_container_kind',
        '_vnf_binding_uses_sdk_dict_equality', '_vnf_capture_binding_value', '_vnf_capture_binding_header',
        '_vnf_binding_scalar_key', '_vnf_is_lasting_callable', '_vnf_is_c_method', '_vnf_names_another_callable', '_vnf_names_another_value', '_vnf_binding_value_assessment', '_vnf_capture_sdk_action_types',
        '_vnf_input_mask_current', '_vnf_reoffer_native_input',
        '_vnf_capture_input_privacy',
        '_vnf_input_blocked_by_modal', '_vnf_input_covering_modal', '_vnf_observation_tick',
        '_vnf_execute_observation', '_vnf_finish_observation', '_vnf_clear_active_request',
        '_vnf_has_modal_overlay', '_vnf_screen_root_blocker',
        '_vnf_screen_input_snapshot', '_vnf_native_screen_displayable',
        '_vnf_screen_roots_above_modal', '_vnf_arm_request_poll',
        '_vnf_retire_request_poll', '_vnf_stop_request_acquisition',
        '_vnf_reconcile_request_input_policy', '_vnf_live_request_poll_scope',
        '_vnf_request_poll_current', '_vnf_poll_binding',
        '_vnf_collect_request_poll', '_vnf_periodic_action_poll', '_vnf_publish_polled_action']
    # Parent regression replay predates this guard and has no call sites for it.
    _, functions = test_shim_static._fixture_source_index(
        test_shim_static.SHIM.read_text(encoding='utf-8'), str(test_shim_static.SHIM))
    for dependency in ('_vnf_input_text_applied', '_vnf_observed_external_result',
                       '_vnf_observation_ready', '_vnf_prepare_observation',
                       '_vnf_checked_observation_preparation',
                       # The executors classify native exits with one rule.
                       '_vnf_native_control_transfer', '_vnf_native_exit',
                       '_vnf_native_exit_ran', '_vnf_native_exit_reason'):
        if dependency in functions:
            names.append(dependency)
    ns.setdefault('_VNF_LOAD_SUCCESS_EXCEPTIONS', ())
    ns.setdefault('_VNF_INTERRUPTED_EXITS', ('KeyboardInterrupt', 'ParseErrorException'))
    ns.setdefault('_vnf_bi_type', type)
    load_shim(names, ns)
    ns['_vnf_request'] = ns['_VNFRequestState']()
    # SDK6.99.4 and 6.99.12 have the same three current-screen functions,
    # including the historical missing global in pop_current_screen.
    install_native_screen_context(ns, version='6.99.12' if version == '6.99.4' else version)

    return N(ns=ns, renpy=renpy, client=client, runtime=runtime, current=current,
             Input=Input, sdk_ns=sdk_ns, version=version)

