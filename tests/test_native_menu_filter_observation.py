"""Observe native filter results without adding another game callback."""
import ast
import os
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from python_runtime_helpers import sdk_directory


def native_execute(version, renpy):
    source = sdk_directory(version) / 'renpy/ast.py'
    if os.environ.get('VNFLIGHT_SDK_ROOT'):
        assert source.is_file(), 'Configured SDK source is missing: ' + str(source)
    if not source.exists():
        pytest.skip('Owned SDK source unavailable')
    # Parse just the class method so SDK6's unrelated Python2 syntax is not
    # translated or approximated by the fixture.
    text = source.read_text(encoding='utf-8-sig')
    menu = text[text.index('class Menu('):]
    begin = menu.index('    def execute(self):')
    end = menu.index('\n    def ', begin + 1)
    import textwrap
    node = ast.parse(textwrap.dedent(menu[begin:end]))
    ns = dict(renpy=renpy, next_node=lambda node: None,
              statement_name=lambda name: None, say_menu_with=lambda *args: None)
    exec(compile(node, str(source), 'exec'), ns)
    return ns['execute']


@pytest.mark.parametrize('version', ['6.99.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('nested', [False, True])
def test_native_filter_runs_once_and_augmenter_metadata_uses_its_result(version, nested):
    calls, snapshots = [], []
    def game_filter(label):
        calls.append(label)
        return '{}:{}'.format(len(calls), label)
    renpy = NS(config=NS(say_menu_text_filter=game_filter,
                         choice_empty_window=False, narrator_menu=True),
               game=NS(interface=NS(set_transition=lambda *a: None)),
               exports=NS(say=lambda *a, **kw: None))
    ns = load_shim_functions('_vnf_ast_menu_execute_hook', '_vnf_flush_pending_menu_caption', namespace={
        'renpy': renpy, '_vnf_raw_menu_items': [None], '_vnf_pending_menu_caption': [None]})
    native = native_execute(version, renpy)
    ns['_vnf_orig_ast_menu_execute'] = native
    def menu(label):
        return NS(items=[(label + ' prompt', True, None), (label, True, [object()])],
                  arguments=None, item_arguments=None, has_caption=True, set=None, with_=None, next=None)
    parent, child = menu('Parent'), menu('Child')
    def display(items, *args):
        snapshots.append(([row['label'] for row in ns['_vnf_raw_menu_items'][0]], list(items)))
        if nested and len(snapshots) == 1:
            ns['_vnf_ast_menu_execute_hook'](child)
        return None
    renpy.exports.menu = display
    ns['_vnf_ast_menu_execute_hook'](parent)
    expected = ['Parent prompt', 'Parent'] + (['Child prompt', 'Child'] if nested else [])
    assert calls == expected
    for index, (raw, drawn) in enumerate(snapshots):
        offset = 2 * index
        assert raw == ['{}:{}'.format(i + 1, text) for i, text in enumerate(expected[offset:offset + 2], offset)]
        assert drawn[0][0] == raw[1]
    assert renpy.config.say_menu_text_filter is game_filter


@pytest.mark.parametrize('outcome', ['error', 'jump', 'replace'])
def test_filter_error_and_replacement_keep_native_semantics(outcome):
    class Jump(Exception):
        pass
    replacement = lambda label: 'new:' + label
    calls = []
    def game_filter(label):
        calls.append(label)
        if outcome == 'replace':
            renpy.config.say_menu_text_filter = replacement
            return label
        raise (ValueError('game filter error') if outcome == 'error' else Jump('native jump'))
    renpy = NS(config=NS(say_menu_text_filter=game_filter))
    ns = load_shim_functions('_vnf_ast_menu_execute_hook', '_vnf_flush_pending_menu_caption', namespace={
        'renpy': renpy, '_vnf_raw_menu_items': [None], '_vnf_pending_menu_caption': [None],
        '_VNF_CONTROL_EXCEPTIONS': (Jump,)})
    ns['_vnf_orig_ast_menu_execute'] = lambda menu: renpy.config.say_menu_text_filter(menu.items[0][0])
    menu = NS(items=[('Choice', True, [object()])])
    if outcome == 'replace':
        assert ns['_vnf_ast_menu_execute_hook'](menu) == 'Choice'
    else:
        with pytest.raises(ValueError if outcome == 'error' else Jump):
            ns['_vnf_ast_menu_execute_hook'](menu)
    assert calls == ['Choice']
    assert renpy.config.say_menu_text_filter is (replacement if outcome == 'replace' else game_filter)
    assert ns['_vnf_raw_menu_items'] == [None]


@pytest.mark.parametrize('version', ['6.99.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('change', ['replace', 'recursive', 'shorten'])
def test_caption_metadata_requires_complete_outer_filter_observation(version, change):
    calls, spoken, presented = [], [], []
    inside = [False]
    def replacement(label):
        calls.append(('replacement', label))
        return 'filtered:' + label
    def original(label):
        calls.append(('original', label))
        if change == 'replace':
            renpy.config.say_menu_text_filter = replacement
        if change == 'shorten':
            menu.items[:] = []
        if change == 'recursive':
            if inside[0]:
                return 'inner:' + label
            inside[0] = True
            try:
                return 'outer:' + renpy.config.say_menu_text_filter(label)
            finally:
                inside[0] = False
        return 'filtered:' + label
    renpy = NS(config=NS(say_menu_text_filter=original, choice_empty_window=False, narrator_menu=True),
               game=NS(interface=NS(set_transition=lambda *a: None)), exports=NS())
    ns = load_shim_functions('_vnf_ast_menu_execute_hook', '_vnf_flush_pending_menu_caption',
        '_vnf_restore_raw_menu_captions', '_vnf_attach_pending_menu_caption',
        '_vnf_commit_pending_menu_caption', namespace={'renpy': renpy,
        '_vnf_raw_menu_items': [None], '_vnf_pending_menu_caption': [None]})
    ns['_vnf_orig_ast_menu_execute'] = native_execute(version, renpy)
    menu = NS(items=[('First', True, None), ('Second', True, None), ('Choose', True, [object()])],
              arguments=None, item_arguments=None, has_caption=True, set=None, with_=None, next=None)
    def say(who, text, **kwargs):
        spoken.append(text)
        ns['_vnf_pending_menu_caption'][0] = dict(type='narration', text=text, menu_caption=True)
    def display(items, *args):
        raw = ns['_vnf_raw_menu_items'][0]
        assert (raw is None) is (change != 'recursive')
        choices = [dict(label=row[0], index=i + 1, caption=False, disabled=False)
                   for i, row in enumerate(items) if row[2] is not None]
        ns['_vnf_restore_raw_menu_captions'](choices, raw, lambda text: text)
        ns['_vnf_attach_pending_menu_caption'](choices)
        presented.append('\n'.join(row['label'] for row in choices if row.get('caption')))
        ns['_vnf_commit_pending_menu_caption']()
        return None
    renpy.exports.say, renpy.exports.menu = say, display
    ns['_vnf_ast_menu_execute_hook'](menu)
    expected = ('filtered:First' if change == 'shorten' else
                'outer:inner:First\nouter:inner:Second' if change == 'recursive' else
                'filtered:First\nfiltered:Second')
    assert spoken == presented == [expected]
    assert len(calls) == {'replace': 3, 'recursive': 6, 'shorten': 1}[change]
    assert renpy.config.say_menu_text_filter is (replacement if change == 'replace' else original)
