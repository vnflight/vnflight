"""Owned native input prefers rendered text and marks a safe raw fallback."""
from types import SimpleNamespace as NS
import hashlib
import json
from pathlib import Path
import sys
import time

import pytest

from native_input_helpers import install_prompt_draw, PromptText, PromptContainer
from test_shim_static import load_shim_functions


def fixture():
    published, events, cancelled, activations = [], [], [], []
    request = NS(request_id=None, is_input=False, input_delivery={}, poll_scope=None)
    def activate(request_id, scope=None):
        activations.append(request_id)
        request.request_id, request.poll_scope, request.is_input = request_id, scope, True
        request.input_delivery = {}
    def clear(*args):
        request.request_id, request.poll_scope, request.is_input = None, None, False
        request.input_delivery = {}
    def publish(kind, **fields):
        published.append(dict(type=kind, **fields))
        return 'input-%d' % len(published)
    ns = load_shim_functions('_vnf_input_wrapper', '_vnf_wrap_screenshot_draw',
        '_vnf_refresh_screen_inputs', namespace={
        '_vnf_request': request,
        'vnf_player': NS(enabled=True, debug=False, scrape_visible_screens=False, allow_user_override=False),
        '_vnf_client': NS(push_request=publish, push_event_sync=events.append,
                          cancel_request_retry=cancelled.append),
        '_vnf_set_active_input_request': activate, '_vnf_clear_active_request': clear,
        '_vnf_suspend_foreign_menu': lambda: False,
        '_vnf_transform_input_prompt': lambda prompt, default, screen: prompt,
        '_vnf_substitute': lambda value: pytest.fail('Observer evaluated substitutions'),
        '_VNF_CONTROL_EXCEPTIONS': (),
        '_vnf_time': time,
        'renpy': NS(text=NS(extras=NS(filter_text_tags=lambda value, **kwargs: value))),
    })
    draw = install_prompt_draw(ns)
    ns['_vnf_runtime']._vnf_synthetic_input_req = None
    ns['_vnf_drag_after_draw'] = lambda: None
    ns['_vnf_screenshot_after_draw'] = lambda interface: None
    interface = object()
    ns['renpy'].display.interface = ns['renpy'].game.interface = interface
    return NS(ns=ns, r=ns['renpy'], request=request, published=published,
              events=events, cancelled=cancelled, activations=activations,
              draw=draw, interface=interface)


@pytest.mark.parametrize('raw,resolved', [
    ('Name for [hero.name]?', 'Nom pour Ava1?'),
    ('Use [[hero.name]', 'Use [hero.name]'),
    ('Name for [hero.name]?', 'Nom pour [hero.name]?'),
])
def test_request_waits_for_draw_and_copies_resolved_text_once(raw, resolved):
    p = fixture()
    def native(*args, **kwargs):
        assert args == (raw,) and kwargs == {'default': 'Ava'}
        assert p.published == [] and p.activations == []
        p.draw(raw, resolved, observe=False)
        wrapped = p.ns['_vnf_wrap_screenshot_draw'](lambda *a, **kw: 'native draw')
        assert wrapped(p.interface, object(), False, False) == 'native draw'
        assert p.published == []
        wrapped(p.interface, object(), False, True)
        wrapped(p.interface, object(), False, True)
        assert [row['prompt'] for row in p.published] == [resolved]
        assert len(p.activations) == 1
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper'](raw, default='Ava') == 'native return'
    assert len(p.events) == 1 and p.events[0]['value'] == 'native return'
    assert p.ns['_vnf_runtime'].native_input_scope is None


@pytest.mark.parametrize('problem', ['duplicate', 'opaque', 'property', 'cycle',
    'hidden', 'interpolated', 'frame'])
@pytest.mark.parametrize('masked', [False, True])
def test_unproven_prompt_publishes_marked_raw_text_after_one_owned_draw(problem, masked):
    p = fixture()
    touched, hooks, logs = [], [], []
    raw = 'Name for [hero.name]?'
    p.ns['_vnf_log'] = logs.append
    p.ns['_vnf_transform_input_prompt'] = lambda prompt, default, screen: (
        hooks.append((prompt, default, screen)) or prompt)
    class Opaque:
        @property
        def children(self):
            touched.append(True)
            raise AssertionError('Custom getter ran')
    class Frame:
        @property
        def image(self):
            touched.append(True)
            raise AssertionError('Custom image getter ran')
    def native(prompt, **kwargs):
        text = p.draw(prompt, 'Resolved', duplicate=problem == 'duplicate', observe=False)
        owner = p.r.exports.get_screen('input')
        if problem == 'opaque': owner.children.append(NS())
        elif problem == 'property': owner.children.append(Opaque())
        elif problem == 'cycle': owner.children.append(owner)
        elif problem == 'hidden': owner.children = []
        elif problem == 'interpolated': text.text_parameter = ['[prompt]']
        elif problem == 'frame': owner.children = [Frame()]
        assert p.published == []
        p.ns['_vnf_input_after_draw']()
        assert len(p.published) == 1
        assert p.published[0]['prompt_unverified'] is True
        assert p.published[0]['prompt'] == raw
        for _ in range(5):
            p.ns['_vnf_input_after_draw']()
        return 'private native answer' if masked else 'local response'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper'](raw, default='private default',
        mask='*' if masked else None) == ('private native answer' if masked else 'local response')
    assert len(p.published) == len(p.events) == len(p.activations) == 1
    assert hooks == [(raw, '' if masked else 'private default', 'input')]
    assert p.published[0]['default'] == ('' if masked else 'private default')
    assert p.published[0]['masked'] is masked
    if masked:
        public = json.dumps([p.published, p.events, hooks, logs])
        assert 'private default' not in public and 'private native answer' not in public
    assert touched == []
    assert p.ns['_vnf_runtime'].native_input_scope is None


def test_fallback_strips_tags_without_evaluating_interpolation():
    from native_text_model import filter_text_tags
    p = fixture()
    p.r.text.extras.filter_text_tags = filter_text_tags
    def native(prompt, **kwargs):
        p.draw(prompt, observe=False)
        p.r.exports.get_screen('input').children = []
        p.ns['_vnf_input_after_draw']()
        return 'local response'
    p.ns['_vnf_original_input'] = native
    p.ns['_vnf_input_wrapper']('{b}Name [hero.name]?{/b}{p}Use {{braces}')
    assert p.published[0]['prompt'] == 'Name [hero.name]?\nUse {braces}'
    assert p.published[0]['prompt_unverified'] is True


def test_fallback_never_stringifies_a_custom_prompt_object():
    p = fixture()
    class Prompt:
        def __str__(self):
            pytest.fail('Observer stringified game prompt')
    prompt = Prompt()
    def native(value, **kwargs):
        assert value is prompt
        p.draw(value, observe=False)
        p.r.exports.get_screen('input').children = []
        p.ns['_vnf_input_after_draw']()
        return 'local response'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper'](prompt) == 'local response'
    assert p.published[0]['prompt'] == ''
    assert p.published[0]['prompt_unverified'] is True


@pytest.mark.parametrize('raw', ['Literal {unfinished', 'Literal {}'])
def test_hidden_malformed_prompt_uses_empty_unverified_fallback(raw):
    from native_text_model import filter_text_tags
    p = fixture()
    p.r.text.extras.filter_text_tags = filter_text_tags
    def native(prompt, **kwargs):
        assert prompt == raw
        p.draw(prompt, observe=False)
        p.r.exports.get_screen('input').children = []
        for _ in range(5):
            p.ns['_vnf_input_after_draw']()
        return 'local response'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper'](raw) == 'local response'
    assert len(p.published) == 1
    assert p.published[0]['prompt'] == ''
    assert p.published[0]['prompt_unverified'] is True
    assert p.events[0]['success'] is True


def test_python2_native_byte_name_and_layer_are_owned(tmp_path):
    """Run the actual draw guard with unicode_literals and native SDK byte strings."""
    import ast
    import subprocess
    from python_runtime_helpers import python_script_command, sdk_python
    from test_shim_static import function_node, parse_shim_python

    guard = ast.unparse(function_node(parse_shim_python(), '_vnf_input_after_draw'))
    probe = tmp_path / 'input_guard.py'
    probe.write_text('# coding: utf-8\nfrom __future__ import unicode_literals\n' + guard + '''
class Obj(object):
    def __init__(self, **kw): self.__dict__.update(kw)
class Screen(Obj): pass
class Input(Obj): pass
prompt = object()
root = Screen(scope={'prompt':prompt}, widgets={'input':Input()})
delivery = {'masked': False}
scope = Obj(input_delivery=delivery, input_previous_screen=None,
            input_prompt=prompt, request_id=None, publication_refused=True)
_vnf_runtime = Obj(native_input_scope=scope)
renpy = Obj(exports=Obj(current_interact_type=lambda: 'input', get_screen=lambda *a, **k: root),
            display=Obj(screen=Obj(ScreenDisplayable=Screen), behavior=Obj(Input=Input)))
_VNF_NATIVE_DICT_TYPE = dict
_vnf_binding_instance_dict = vars
_vnf_native_input_current = lambda scope: True
_vnf_capture_input_privacy = lambda *args: None
for sdk, request in ((str, unicode), (unicode, str), (str, str)):
    root.screen_name, root.layer = (sdk('input'),), sdk('screens')
    delivery.update(screen=request('input'), screen_layer=request('screens'))
    scope.input_privacy_widget = None
    _vnf_input_after_draw()
    if scope.input_privacy_widget is not root.widgets['input']:
        raise RuntimeError('input owner missed')
''', encoding='utf-8')
    subprocess.run(python_script_command(sdk_python('7.5.2'), probe),
                   cwd=tmp_path, check=True, timeout=30)


@pytest.mark.parametrize('problem', [
    'wrong_name', 'wrong_layer', 'scope_prompt', 'old_screen', 'context', 'location', 'timeline',
    'byte_name', 'byte_layer'])
def test_unowned_input_does_not_publish_fallback_or_prevent_native_return(problem):
    p = fixture()
    def native(prompt, **kwargs):
        p.draw(prompt, 'Resolved', observe=False)
        scope = p.ns['_vnf_runtime'].native_input_scope
        owner = p.r.exports.get_screen('input')
        owner.children = []  # Would use fallback if this were the owned screen.
        if problem == 'wrong_name': owner.screen_name = ('different_definition',)
        elif problem == 'wrong_layer': owner.layer = 'other'
        elif problem == 'byte_name':
            owner.screen_name = (scope.input_delivery['screen'].encode(),)
            scope.input_delivery['screen'] = owner.screen_name[0]
        elif problem == 'byte_layer':
            owner.layer = scope.input_delivery['screen_layer'] = b'screens'
        elif problem == 'scope_prompt': owner.scope['prompt'] = 'different'
        elif problem == 'old_screen': scope.input_previous_screen = owner
        elif problem == 'context': p.r.game.context = lambda: NS(current=scope.poll_location)
        elif problem == 'location': scope.poll_context.current = object()
        elif problem == 'timeline': p.ns['_vnf_runtime'].timeline_serial += 1
        for _ in range(5):
            p.ns['_vnf_input_after_draw']()
        return 'local response'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Name?', show__layer='screens') == 'local response'
    assert p.published == p.events == p.activations == []
    assert p.ns['_vnf_runtime'].native_input_scope is None


def test_nested_native_input_withdraws_old_request_and_restores_parent_observation():
    p = fixture()
    contexts = [p.r.game.context()]
    p.r.game.context = lambda: contexts[-1]
    def native(prompt, **kwargs):
        assert p.request.request_id is None  # No earlier request is actionable.
        p.draw(prompt, prompt + ' rendered')
        parent = p.ns['_vnf_runtime'].native_input_scope
        if prompt == 'Parent':
            contexts.append(NS(current=object()))
            assert p.ns['_vnf_input_wrapper']('Child') == 'Child answer'
            contexts.pop()
            assert p.ns['_vnf_runtime'].native_input_scope is parent
            assert p.request.request_id is None
            p.draw(prompt, prompt + ' resumed')
        return prompt + ' answer'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Parent') == 'Parent answer'
    assert [row['prompt'] for row in p.published] == [
        'Parent rendered', 'Child rendered', 'Parent resumed']
    assert [row['success'] for row in p.events] == [False, True, True]
    assert p.published[2]['logical_request_id'] == 'input-1'
    assert p.ns['_vnf_runtime'].native_input_scope is None


@pytest.mark.parametrize('error', [ValueError, type('EngineJump', (BaseException,), {})])
def test_constructor_failure_preserves_original_error_without_publication(error):
    p = fixture()
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (error,) if not issubclass(error, Exception) else ()
    thrown = error('native constructor failed')
    def native(*args, **kwargs):
        assert not p.published
        raise thrown
    p.ns['_vnf_original_input'] = native
    with pytest.raises(error) as caught:
        p.ns['_vnf_input_wrapper']('Name?', unsupported='unchanged')
    assert caught.value is thrown and p.events == []
    assert p.ns['_vnf_runtime'].native_input_scope is None


def test_synthetic_discovery_is_suppressed_only_in_native_input_context():
    p = fixture()
    checked = []
    p.ns['_vnf_called_screen_owner'] = lambda **kw: checked.append(True)
    p.ns['_vnf_filled_input_screen'] = [None]
    p.ns['_vnf_runtime']._vnf_synthetic_input_req = None
    p.ns['_vnf_screen_input_eligible'] = lambda *a: False
    def native(prompt, **kwargs):
        rows = [{'_input_widgets': [('x', object())]}]
        assert p.ns['_vnf_refresh_screen_inputs'](rows)
        assert rows == [{}] and checked == []
        parent = p.r.game.context()
        child = NS(current=object())
        p.r.game.context = lambda: child
        p.r.game.contexts = [parent, child]
        assert not p.ns['_vnf_refresh_screen_inputs']([])
        assert checked == [True]
        p.r.game.context = lambda: parent
        return 'local'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Name?') == 'local'
    assert p.published == []


def test_child_call_screen_can_publish_a_synthetic_input_while_parent_prompt_waits():
    from test_custom_input_screen import _field_environment, _field, _screen
    ns, request, published, events, owners = _field_environment()
    parent, child = NS(current=object()), NS(current=object())
    ns['_vnf_runtime'].native_input_scope = NS(poll_context=parent)
    ns['renpy'].game.context = lambda: parent
    ns['renpy'].game.contexts = [parent]
    ns['_vnf_refresh_screen_inputs']([_screen(_field())])
    assert not published
    ns['renpy'].game.context = lambda: child
    ns['renpy'].game.contexts = [parent, child]
    assert ns['_vnf_refresh_screen_inputs']([_screen(_field())])
    assert len(published) == 1 and published[0]['prompt'] == 'Name'
    assert ns['_vnf_screen_input_context'][0] is child


@pytest.mark.parametrize('failure', ['refused', 'exception', 'disable', 'context'])
def test_publication_failure_is_one_attempt_and_never_changes_native_return(failure):
    p = fixture()
    attempts = []
    def publish(*args, **kwargs):
        attempts.append(kwargs)
        if failure == 'exception':
            raise ValueError('Transport unavailable')
        return None
    p.ns['_vnf_client'].push_request = publish
    def transform(prompt, default, screen):
        if failure == 'disable': p.ns['vnf_player'].enabled = False
        if failure == 'context': p.r.game.context = lambda: NS(current=object())
        return prompt
    p.ns['_vnf_transform_input_prompt'] = transform
    def native(prompt, **kwargs):
        p.draw(prompt, 'Resolved', observe=False)
        wrapped = p.ns['_vnf_wrap_screenshot_draw'](lambda *args: None)
        wrapped(p.interface, object(), False, True)
        wrapped(p.interface, object(), False, True)
        assert p.request.request_id is None and p.activations == []
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'native return'
    assert len(attempts) == (1 if failure in ('refused', 'exception') else 0)
    assert p.events == [] and p.ns['_vnf_runtime'].native_input_scope is None


def test_known_native_wrapper_preserves_unique_prompt_and_uses_current_child():
    p = fixture()
    class Window(PromptContainer): pass
    p.r.display.layout.Window = Window
    def native(prompt, **kwargs):
        widget = p.draw(prompt, 'Resolved', observe=False)
        owner = p.r.exports.get_screen('input')
        wrapped = Window(widget, PromptText(prompt, 'inactive old child'))
        wrapped.current_child = widget
        owner.children = [PromptContainer(wrapped)]
        p.ns['_vnf_input_after_draw']()
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw', screen='custom_input') == 'native return'
    assert [row['prompt'] for row in p.published] == ['Resolved']


@pytest.mark.parametrize('parameter', ['raw', 'singleton', 'list_subclass', 'opaque_element', 'multiple'])
def test_prompt_parameter_uses_exact_primitives_and_builtin_list(parameter):
    p = fixture()
    touched = []
    class StoreList(list): pass
    class Opaque:
        def __eq__(self, other):
            touched.append(True)
            raise AssertionError('Custom equality ran')
    # Ren'Py's store list is not the builtin list used by native Text.
    p.ns['list'] = StoreList
    def native(prompt, **kwargs):
        widget = p.draw(prompt, 'Resolved', observe=False)
        widget.text_parameter = {'raw': prompt, 'singleton': [prompt],
            'list_subclass': StoreList([prompt]), 'opaque_element': [Opaque()],
            'multiple': [prompt, 'extra']}[parameter]
        p.ns['_vnf_input_after_draw']()
        return 'local'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'local'
    assert len(p.published) == 1
    assert p.published[0]['prompt'] == ('Resolved' if parameter in ('raw', 'singleton') else 'Raw')
    assert p.published[0].get('prompt_unverified', False) is (parameter not in ('raw', 'singleton'))
    assert not touched


SDK = json.loads((Path(__file__).parent / 'fixtures/engine_input_exports.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('version', list(SDK))
@pytest.mark.parametrize('failure', [None, 'text_constructor', 'input_constructor'])
def test_actual_sdk_bare_export_captures_both_native_widgets_and_restores_constructors(version, failure):
    p = fixture()
    built = []
    native_error = ValueError('Native constructor failed')
    class Text(PromptText):
        def __init__(self, raw, **kwargs):
            if failure == 'text_constructor' and raw == 'Name?': raise native_error
            super().__init__(raw, 'Rendered ' + raw)
            built.append(self)
    class Input:
        def __init__(self, default, **kwargs):
            if failure == 'input_constructor' and default == 'Ada': raise native_error
            self.default = default
            built.append(self)
    class Wrapper:
        def __init__(self, function): self.function = function
        def __call__(self, *args, **kwargs): return self.function(*args, **kwargs)
    p.r.text.text.Text = Text
    p.r.display.behavior.Input = Input
    p.r.ui = NS(Wrapper=Wrapper, text=Wrapper(Text), input=Wrapper(Input),
        window=lambda **kwargs: None, vbox=lambda: None, close=lambda: None)
    def mode(kind):
        # Game mode callbacks may construct unrelated Text and Input first.
        p.r.ui.text('Unrelated')
        p.r.ui.input('Unrelated')
        scope = p.ns['_vnf_runtime'].native_input_scope
        assert not hasattr(scope, 'bare_prompt_widget') and not hasattr(scope, 'bare_input_widget')
    p.r.exports.mode, p.r.exports.has_screen = mode, lambda name: False
    p.r.exports.roll_forward_info = lambda: None
    p.r.exports.shown_window = lambda: None
    p.r.exports.checkpoint = lambda value: None
    p.r.exports.in_fixed_rollback = lambda: False
    p.r.config = NS(disable_input=False, autosave_on_input=False,
                    implicit_with_none=False, web_input=False)
    p.r.game.after_rollback, p.r.emscripten = True, False
    p.r.easy = NS(split_properties=lambda kwargs, *args: ({}, kwargs))
    def interact(**kwargs):
        scope = p.ns['_vnf_runtime'].native_input_scope
        assert scope.bare_prompt_widget is built[2] and scope.bare_input_widget is built[3]
        assert p.r.ui.text.function is Text and p.r.ui.input.function is Input
        assert not p.published
        p.ns['_vnf_input_after_draw']()
        return 'Ada'
    p.r.ui.interact = interact
    sdk = SDK[version]
    assert hashlib.sha256(sdk['source'].encode()).hexdigest() == sdk['source_sha256']
    native_ns = dict(renpy=p.r, basestring=str, has_screen=p.r.exports.has_screen,
                     in_fixed_rollback=lambda: False)
    exec(compile(sdk['source'], sdk['path'], 'exec'), native_ns)
    original = p.ns['_vnf_original_input'] = native_ns['input']
    p.ns['_vnf_runtime'].bare_input_function = original
    p.ns['_vnf_runtime'].bare_input_code = original.__code__
    p.ns['_vnf_runtime'].bare_input_wrapper_code = Wrapper.__call__.__code__
    p.ns['_vnf_sys_mod'] = sys
    if failure:
        with pytest.raises(ValueError) as caught:
            p.ns['_vnf_input_wrapper']('Name?', default='Ada')
        assert caught.value is native_error and p.published == [] and p.events == []
    else:
        assert p.ns['_vnf_input_wrapper']('Name?', default='Ada') == 'Ada'
        assert [row['prompt'] for row in p.published] == ['Rendered Name?']
        assert len(p.events) == 1 and p.events[0]['success']
    assert p.r.ui.text.function is Text and p.r.ui.input.function is Input
    assert p.ns['_vnf_runtime'].native_input_scope is None


@pytest.mark.parametrize('kind', ['Keymap', 'MouseArea', 'Timer', 'RollForward', 'OnEvent'])
@pytest.mark.parametrize('custom', [False, True])
def test_native_behavior_leaves_do_not_hide_prompt_or_evaluate_actions(kind, custom):
    p = fixture()
    called = []
    def unsafe(*args, **kwargs):
        called.append(True)
        raise AssertionError('Observer called a native event or custom getter')
    native_type = type(kind, (), {'visit': unsafe, 'event': unsafe,
        'children': property(unsafe)})
    setattr(p.r.display.behavior, kind, native_type)
    actual_type = type('Custom' + kind, (native_type,), {}) if custom else native_type
    leaf = actual_type()
    leaf.keymap, leaf.action, leaf.function = {'K_ESCAPE': unsafe}, unsafe, unsafe
    leaf.hovered = leaf.unhovered = unsafe
    def native(prompt, **kwargs):
        p.draw(prompt, 'Resolved', observe=False)
        p.r.exports.get_screen('input').children.append(leaf)
        p.ns['_vnf_input_after_draw']()
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'native return'
    assert [row['prompt'] for row in p.published] == (['Raw'] if custom else ['Resolved'])
    assert p.published[0].get('prompt_unverified', False) is custom
    assert not called


@pytest.mark.parametrize('shape', ['prompt_child', 'decoration', 'duplicate', 'opaque', 'unmaterialized', 'custom'])
def test_native_imagebutton_uses_only_materialized_current_child(shape):
    p = fixture()
    called = []
    def unsafe(*args, **kwargs):
        called.append(True)
        raise AssertionError('Observer recomputed the imagebutton child')
    class ImageButton(PromptContainer):
        get_child = visit = unsafe
    class Null: pass
    p.r.display.behavior.ImageButton = ImageButton
    p.r.display.layout.Null = Null
    def native(prompt, **kwargs):
        text = p.draw(prompt, 'Resolved', observe=False)
        owner = p.r.exports.get_screen('input')
        button_type = type('CustomImageButton', (ImageButton,), {}) if shape == 'custom' else ImageButton
        button = button_type()
        button.state_children = {'idle_': PromptText(prompt, 'Inactive prompt')}
        if shape != 'unmaterialized':
            button.current_child = (text if shape == 'prompt_child' else
                PromptText(prompt, 'Duplicate') if shape == 'duplicate' else
                object() if shape == 'opaque' else Null())
        owner.children = [button] if shape == 'prompt_child' else [text, button]
        p.ns['_vnf_input_after_draw']()
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'native return'
    assert [row['prompt'] for row in p.published] == (
        ['Resolved'] if shape in ('prompt_child', 'decoration') else ['Raw'])
    assert p.published[0].get('prompt_unverified', False) is (shape not in ('prompt_child', 'decoration'))
    assert not called


@pytest.mark.parametrize('kind', ['ImageReference', 'Frame'])
@pytest.mark.parametrize('child', ['decoration', 'duplicate', 'opaque', 'missing'])
def test_image_wrappers_cannot_hide_another_prompt(kind, child):
    p = fixture()
    called = []
    def unsafe(*args, **kwargs):
        called.append(True)
        raise AssertionError('Observer resolved an image or read style.child')
    class ImageReference:
        find_target = visit = unsafe
    class Frame:
        visit = unsafe
    class Null: pass
    class Style:
        child = property(unsafe)
    p.r.display.image = NS(ImageReference=ImageReference)
    p.r.display.imagelike = NS(Frame=Frame)
    p.r.display.layout.Null = Null
    def native(prompt, **kwargs):
        p.draw(prompt, 'Resolved', observe=False)
        wrapper = ImageReference() if kind == 'ImageReference' else Frame()
        wrapper.style = Style()
        if child != 'missing':
            inner = (Null() if child == 'decoration' else
                PromptText(prompt, 'Second prompt') if child == 'duplicate' else object())
            setattr(wrapper, 'target' if kind == 'ImageReference' else 'image', inner)
        p.r.exports.get_screen('input').children.append(wrapper)
        p.ns['_vnf_input_after_draw']()
        return 'native return'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'native return'
    assert [row['prompt'] for row in p.published] == (
        ['Resolved'] if kind == 'ImageReference' and child == 'decoration' else ['Raw'])
    assert p.published[0].get('prompt_unverified', False) is not (kind == 'ImageReference' and child == 'decoration')
    assert not called


@pytest.mark.parametrize('module', ['viewport', 'layout'])
@pytest.mark.parametrize('kind', ['Viewport', 'VPGrid', 'custom'])
def test_prompt_inside_native_viewport_uses_supported_sdk_module(module, kind):
    p = fixture()
    called = []
    class Viewport(PromptContainer):
        def visit(self):
            called.append(True)
            raise AssertionError('Observer called viewport.visit')
    class VPGrid(Viewport): pass
    class CustomViewport(Viewport): pass
    api = getattr(p.r.display, module, None)
    if api is None:
        api = NS()
        setattr(p.r.display, module, api)
    api.Viewport, api.VPGrid = Viewport, VPGrid
    def native(prompt, **kwargs):
        text = p.draw(prompt, 'Resolved', observe=False)
        wrapper = {'Viewport': Viewport, 'VPGrid': VPGrid, 'custom': CustomViewport}[kind](text)
        p.r.exports.get_screen('input').children = [wrapper]
        p.ns['_vnf_input_after_draw']()
        return 'local response'
    p.ns['_vnf_original_input'] = native
    assert p.ns['_vnf_input_wrapper']('Raw') == 'local response'
    assert [row['prompt'] for row in p.published] == (['Raw'] if kind == 'custom' else ['Resolved'])
    assert p.published[0].get('prompt_unverified', False) is (kind == 'custom')
    assert not called


def test_passive_hidden_prompt_does_not_run_game_text_callbacks():
    from engine_visible_text import engine

    def unexpected(*args):
        pytest.fail('A hidden prompt invoked game text processing')

    p = fixture()
    model = engine('7.5.2')
    model.config.custom_text_tags['style'] = unexpected
    model.config.replace_text = unexpected
    p.ns['_vnf_plain_text'] = load_shim_functions(
        '_vnf_plain_text', namespace=dict(renpy=model))['_vnf_plain_text']

    def native(prompt, **kwargs):
        p.draw(prompt, observe=False)
        p.r.exports.get_screen('input').children = []
        p.ns['_vnf_input_after_draw']()
        return 'saved'
    p.ns['_vnf_original_input'] = native
    p.ns['_vnf_input_wrapper']('Name for {style}unused{/style}?')
    assert p.published[0]['prompt_unverified'] is True
    assert p.published[0]['prompt'] == 'Name for unused?'
