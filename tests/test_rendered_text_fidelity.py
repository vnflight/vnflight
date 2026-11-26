"""SDK Text.set_text/substitution contracts through the actual shim walkers.

Exact licensed SDK source is snapshotted with hashes. Only engine services
(translation, redraw and store) are controlled; no graphics/native launch.
Python 3's string type models SDK6's unicode input in the extracted method.
"""
import ast
import json
from pathlib import Path
import runpy
import textwrap
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions
from test_visible_action_scrape import Button, Container, Return, scrape


SDK = json.loads((Path(__file__).parent / 'fixtures/engine_rendered_text.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('callback_type', (None, 'say', 'nvl'))
def test_rendered_display_speaker_is_never_evaluated_as_character_source(version, callback_type):
    from test_shim_static import _character_callback_env, _FakeSayNode, _FakeCharacter
    calls = []
    class Marker:
        def touch(self):
            calls.append('executed')
            return 'changed'
    sdk, _, _ = engine(version, {'marker': Marker()})
    sdk.python.py_eval = lambda expr: eval(expr, {'__builtins__': {}}, vars(sdk.store))
    callback, pushed, _ = _character_callback_env(
        _FakeSayNode(), _FakeCharacter('marker.touch()'), 'Owned line', return_state=True)
    ns = callback.__globals__
    ns['renpy'].store, ns['renpy'].python = sdk.store, sdk.python
    ns['renpy'].substitutions = sdk.substitutions
    ns['_vnf_runtime'].display_say_payload = ('marker.touch()', 'Owned line')
    callback('begin', True, what='Owned line', type=callback_type)
    assert calls == []
    assert pushed[-1]['character'] == 'marker.touch()'
    assert pushed[-1]['mode'] == ('nvl' if callback_type == 'nvl' else 'adv')


@pytest.mark.parametrize('kind', (None, 'nvl'))
def test_missing_display_payload_preserves_legitimate_character_source_lookup(kind):
    from test_shim_static import _character_callback_env, _FakeSayNode, _FakeCharacter
    character = _FakeCharacter('Owned speaker', kind=kind)
    callback, pushed, _ = _character_callback_env(_FakeSayNode(), 'owned_character',
        'Owned line', characters={'owned_character': character}, return_state=True)
    ns = callback.__globals__
    calls = []
    def evaluate(source):
        calls.append(source)
        assert source == 'owned_character'
        return character
    ns['renpy'].python.py_eval = evaluate
    callback('begin', True, type=None)
    assert calls and pushed[-1]['character'] == 'Owned speaker'
    assert pushed[-1]['mode'] == ('nvl' if kind == 'nvl' else 'adv')


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('wrong_button_label', [False, True])
def test_prepared_native_oracle_walks_composite_button_screen(version, wrong_button_label):
    """SL2 can register a textbutton id as its inner Text, not its Button."""
    renpy, widget, ns = engine(version, dict(fidelity_name='Global replacement',
                                           fidelity_gold=12, fidelity_inserted='[fidelity_name]'))
    widgets = {
        'escaped': widget('Type [[fidelity_name]; [fidelity_gold] gold.'),
        'disabled': widget('[fidelity_name]', substitute=False),
        'inserted': widget('[fidelity_inserted]'),
    }
    button = Button('', Return('selected'))
    button.children = [widget('wrong' if wrong_button_label else 'Choose [[fidelity_name]')]
    button.child = button.children[0]
    widgets['button'] = button.child  # SDK6 ui._textbutton._main / SL2 id contract.
    root = Container(*list(widgets.values())[:3], button)
    renpy.get_widget = lambda screen, identifier: widgets[identifier]
    renpy.get_screen = lambda screen: root
    invoked = []
    def run(action):
        invoked.append(action)
        return action.value  # Native Return -> behavior.run -> Function result.
    renpy.run = run
    ns['_fidelity_result'] = {}
    script = runpy.run_path(str(Path(__file__).parents[1] / 'tools/probe_rendered_text_native.py'))['SCRIPT']
    init_source = textwrap.dedent(script.split('init python:', 1)[1].split('\nscreen fidelity_panel():', 1)[0])
    functions = [node for node in ast.parse(init_source).body
                 if isinstance(node, ast.FunctionDef) and node.name in ('_fidelity_require', '_fidelity_check')]
    exec(compile(ast.Module(body=functions, type_ignores=[]), 'native-fixture-oracle', 'exec'), ns)
    if wrong_button_label:
        with pytest.raises(AssertionError):
            ns['_fidelity_check']()
        assert invoked == []
    else:
        assert ns['_fidelity_check']() == 'selected'
        assert invoked == [button.action]
        assert ns['_fidelity_result']['button'] == 'Choose [fidelity_name]'


def engine(version, values=None):
    renpy = NS(store=NS(**(values or {})),
        config=NS(new_substitutions=True, interpolate_exprs=False),
        python=NS(store_dicts={}),
        translation=NS(translate_string=lambda value: value),
        game=NS(preferences=NS(language=None), context=lambda: NS(init_phase=False)),
        display=NS(predict=NS(predicting=False), render=NS(redraw=lambda *args: None)),
        text=NS(extras=NS(filter_text_tags=lambda text, **kwargs: text)),
        exports=NS(is_sensitive=lambda action: True))
    module = ast.parse(SDK[version]['substitutions'])
    module.body = [node for node in module.body
                   if not isinstance(node, ast.ImportFrom)
                   and not (isinstance(node, ast.Import)
                            and any(alias.name == 'renpy' for alias in node.names))]
    namespace = dict(renpy=renpy, basestring=(str, bytes), unicode=str)
    exec(compile(module, SDK[version]['substitution_path'], 'exec'), namespace)
    renpy.substitutions = NS(substitute=namespace['substitute'])
    text_namespace = dict(renpy=renpy, basestring=(str, bytes), unicode=str)
    if version.startswith('6.'):
        # The actual method distinguishes Python2 str from unicode. Our test
        # inputs are unicode, not legacy byte strings.
        text_namespace['str'] = bytes
    exec(compile(SDK[version]['set_text'], SDK[version]['text_path'], 'exec'), text_namespace)
    Text = type('Text', (), {'set_text': text_namespace['set_text']})

    def widget(source, scope=None, substitute=True):
        text = Text()
        text.locked, text.tokenized, text.dirty, text.text = False, False, True, None
        text.set_text(source, scope=scope, substitute=substitute)
        return text

    ns = load_shim_functions('_vnf_substitute', '_vnf_walk_screen',
        '_vnf_button_subtree', '_vnf_button_label', '_vnf_collect_button_actions',
        namespace=dict(renpy=renpy, vnf_player=NS(debug=False),
                       _vnf_action_label_hint=lambda action: ''))
    return renpy, widget, ns


@pytest.mark.parametrize('version', SDK)
def test_sdk_rendered_escape_is_not_interpolated_again(version):
    renpy, widget, ns = engine(version, dict(name='store-name', gold=12))
    source = 'Type [[name] to rename. You have [gold] gold.'
    text = widget(source)
    assert text.text_parameter == [source]
    assert text.text == ['Type [name] to rename. You have 12 gold.']
    assert scrape(ns, text)['texts'] == text.text


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('substitute', [False, True])
def test_rendered_scope_and_disabled_substitution_stay_as_drawn(version, substitute):
    renpy, widget, ns = engine(version, dict(name='global', next='wrong'))
    text = widget('[name]', scope={'name': '[next]'}, substitute=substitute)
    expected = '[next]' if substitute else '[name]'
    assert text.text == [expected]
    renpy.store.name = 'changed-after-render'
    assert scrape(ns, text)['texts'] == [expected]


@pytest.mark.parametrize('version', SDK)
def test_scraped_button_and_execution_lookup_use_identical_rendered_label(version):
    renpy, widget, ns = engine(version, dict(name='wrong'))
    button = Button('unused', Return('chosen'))
    button.children = [widget('Choose [[name]')]
    button.child = button.children[0]
    data = scrape(ns, button)
    actions = []
    ns['_vnf_collect_button_actions'](button, actions, 'panel')
    assert data['buttons'][0]['label'] == actions[0][2] == 'Choose [name]'
    assert data['buttons'][0]['_label_source'] == 'text'
    assert actions[0][1] is button.action


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('as_list', [False, True])
def test_raw_parameter_fallback_still_substitutes_once(version, as_list):
    renpy, widget, ns = engine(version, dict(name='Ana'))
    raw = 'Raw [name], literal [[name]'
    # A custom text widget still derives from native Text. A lookalike with
    # text_parameter alone is correctly excluded by the SDK-type classifier.
    text = type('CustomText', (type(widget('')),), {})()
    text.text_parameter = [raw] if as_list else raw
    assert scrape(ns, text)['texts'] == ['Raw Ana, literal [name]']


@pytest.mark.parametrize('version', SDK)
def test_empty_rendered_value_does_not_expose_raw_parameter(version):
    renpy, widget, ns = engine(version, dict(name='wrong'))
    text = widget([])
    text.set_text('[name]', substitute=True, update=False)
    assert text.text == [] and text.text_parameter == ['[name]']
    assert scrape(ns, text)['texts'] == []


@pytest.mark.parametrize('version', SDK)
def test_sdk_mixed_text_parts_preserve_literals_and_skip_inline_displayable(version):
    renpy, widget, ns = engine(version, dict(name='wrong', gold=12))
    inline_displayable = object()
    text = widget(['[[name]', inline_displayable, ' [gold]'])
    assert text.text == ['[name]', inline_displayable, ' 12']
    assert scrape(ns, text)['texts'] == ['[name] 12']


@pytest.mark.parametrize('version', SDK)
def test_raw_alt_and_action_value_labels_keep_substitution(version):
    renpy, widget, ns = engine(version, dict(name='Ana'))
    button = Button('', None)
    button.alt = 'Visit [name]'
    assert scrape(ns, button)['buttons'][0]['label'] == 'Visit Ana'
    button.alt = None
    button.action = Return('Visit [name]')
    ns['vnf_player'].infer_control_labels = True
    assert scrape(ns, button)['buttons'][0]['label'] == 'Visit Ana'


@settings(max_examples=60, deadline=None)
@given(version=st.sampled_from(list(SDK)),
       literal=st.text(alphabet='abc [] Đλ', min_size=1, max_size=40),
       value=st.text(alphabet='XYZ [] Đλ', min_size=1, max_size=25))
def test_generated_escaped_and_interpolated_text_matches_sdk_result(version, literal, value):
    renpy, widget, ns = engine(version, dict(value=value))
    source = 'Prefix ' + literal.replace('[', '[[') + ' [value] tail'
    text = widget(source)
    expected = 'Prefix ' + literal + ' ' + value + ' tail'
    assert text.text == [expected]
    assert scrape(ns, text)['texts'] == [expected]
