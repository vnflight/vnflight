"""Player-visible text through pinned native tokenizer/dialogue contracts."""
from types import SimpleNamespace as NS

import pytest

from engine_visible_text import SDK, engine
from test_shim_static import load_shim_functions
from test_visible_action_scrape import Button, Return, scrape


VERSIONS = tuple(SDK['engines'])


def shim(version, *names):
    return load_shim_functions('_vnf_plain_text', *names, namespace=dict(renpy=engine(version)))


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('source,expected', [
    ('{rb}Base{/rb}{rt}reading{/rt} tail', 'Base tail'),
    ('A{rt}one{b}two{/b}{rt}three{/rt}four{/rt}Z', 'AZ'),
    ('{{rt}literal{{/rt} {{alt}literal{{/alt} {{done} end', '{rt}literal{/rt} {alt}literal{/alt} {done} end'),
    ('{{{rt}hidden{/rt} visible', '{ visible'),
    ('A{rt}hidden\n{p}line{/rt}{p}B{vspace=8}C', 'A\nB\nC'),
    ('Đinh {{p} {rt}reading{/rt} λ', 'Đinh {p}  λ'),
])
def test_native_tokens_preserve_escaped_braces_and_nested_ruby(version, source, expected):
    assert shim(version)['_vnf_plain_text'](source, allow=set()) == expected


@pytest.mark.parametrize('version', VERSIONS[2:])
@pytest.mark.parametrize('source,expected', [
    ('Hello.{alt} secret {b}bold{/b}{alt}nested{/alt}{/alt}', 'Hello.'),
    ('{noalt}<3{/noalt}{alt}heart{/alt} visible', '<3 visible'),
    ('{rb}Base{/rb}{art}reading{b}bold{/b}{/art}', 'Base'),
    ('A{alt}hidden{rt}ruby{/rt}{/alt}B{rt}ruby{alt}hidden{/alt}{/rt}C', 'ABC'),
])
def test_native_hidden_spans_do_not_become_running_text(version, source, expected):
    assert shim(version)['_vnf_plain_text'](source, allow=set()) == expected


@pytest.mark.parametrize('version', VERSIONS)
def test_allow_list_applies_only_to_visible_tags(version):
    plain = shim(version)['_vnf_plain_text']
    assert plain('{b}Visible{/b}{rt}{b}reading{/b}{/rt} {{rt}', allow={'b', 'rt'}) == '{b}Visible{/b} {rt}'


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('source', [
    'The killer is...{done} secret',
    'Known{fast} shown{nw}{done} next line',
    'Pause{p}shown{done} secret',
    'Literal {{done} shown{done=0} secret',
])
def test_done_uses_shipped_dialogue_parser_and_never_crops_ordinary_text(version, source):
    ns = shim(version)
    parsed = ns['renpy'].character.DialogueTextTags(source)
    plain = ns['_vnf_plain_text']
    assert plain(source, allow=set(), dialogue=True) == plain(parsed.text[:parsed.pause_end[-1]], allow=set())
    assert plain(source, allow=set()).endswith(' secret') or source.endswith(' next line')
    if version.startswith('6.'):
        # Both 6.99.4 and the shipped 6.99.12 parser lack {done}; their
        # native fixture escapes unsupported tags instead of drawing them.
        assert parsed.pause_end[-1] == len(source)
        assert plain(source, allow=set(), dialogue=True) == plain(source, allow=set())
    else:
        assert plain(source, allow=set(), dialogue=True).endswith(('shown', 'is...'))


@pytest.mark.parametrize('display_payload', [False, True])
@pytest.mark.parametrize('kind', ['say', 'nvl'])
def test_dialogue_callback_filters_after_exactly_one_substitution(display_payload, kind):
    from test_shim_static import _character_callback_env, _FakeSayNode
    source = 'Literal [[name] {alt}HIDDEN{/alt}{done}SECRET'
    callback, pushed, _ = _character_callback_env(_FakeSayNode(), None, source, return_state=True)
    ns = callback.__globals__
    native = engine('8.5.2')
    ns['renpy'].text, ns['renpy'].character = native.text, native.character
    calls = []
    def substitute(value):
        calls.append(value)
        return value.replace('[[', '[')
    ns['_vnf_substitute'] = substitute
    ns['_vnf_runtime'].display_say_payload = (None, source.replace('[[', '[')) if display_payload else None
    callback('begin', True, what=source, type=kind)
    assert [row['text'] for row in pushed] == ['Literal [name]' + ('' if kind == 'nvl' else ' ')]
    assert calls == ([] if display_payload else [source])


@pytest.mark.parametrize('version', VERSIONS)
def test_nvl_fallback_filters_rendered_text_without_substitution(version):
    source = ' Owned{rt}reading{/rt} ' if version.startswith('6.') else ' Owned{alt}secret{/alt}{done}HIDDEN '
    ns = shim(version, '_vnf_nvl_entry_event')
    ns['_vnf_substitute'] = lambda value: pytest.fail('rendered NVL substituted twice')
    assert ns['_vnf_nvl_entry_event']((None, source, {}))['text'] == 'Owned'


def test_scraper_and_choice_labels_share_hidden_span_filter_and_native_bounds():
    from test_rendered_text_fidelity import engine as rendered_engine
    renpy, widget, ns = rendered_engine('8.5.2', dict(name='WRONG'))
    native = engine('8.5.2')
    renpy.text.textsupport, renpy.text.extras = native.text.textsupport, native.text.extras
    regular = widget('Screen{done} tail {{alt} literal')
    assert scrape(ns, regular)['texts'] == ['Screen tail {alt} literal']
    dialogue = widget('Dialogue{done}HIDDEN')
    dialogue.start, dialogue.end = 0, len('Dialogue{done}')
    assert scrape(ns, dialogue)['texts'] == ['Dialogue']
    button = Button('', Return('selected'))
    button.children = [widget('{alt}SECRET{/alt}Red{rt}reading{/rt} [[name]')]
    button.child = button.children[0]
    actions = []
    ns['_vnf_collect_button_actions'](button, actions, 'panel')
    assert scrape(ns, button)['buttons'][0]['label'] == actions[0][2] == 'Red [name]'


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('first,end,expected', [
    ('First', 5, 'First tail'),
    ('First hidden', 5, 'First'),
    ('', 0, 'tail'),
    ('{{rt} literal', len('{{rt} literal'), '{rt} literal tail'),
])
def test_native_first_part_boundary_preserves_later_parts_only_without_hidden_tail(version, first, end, expected):
    from test_rendered_text_fidelity import engine as rendered_engine
    renpy, widget, ns = rendered_engine(version)
    native = engine(version)
    renpy.text.textsupport, renpy.text.extras = native.text.textsupport, native.text.extras
    text = widget([first, object(), ' tail'])
    text.start, text.end = 0, end
    assert scrape(ns, text)['texts'] == [expected]


def test_hidden_changes_do_not_forge_an_extension_or_expose_future_text():
    ns = shim('8.5.2', '_vnf_extend_delta')
    plain = lambda text: ns['_vnf_plain_text'](text, allow=set(), dialogue=True)
    context = ns['renpy'].game.context()
    ns['_vnf_runtime'] = NS(timeline_serial=1, extend_scope=dict(context=context, timeline=1,
        parent=dict(text=plain('Base{alt}old secret{/alt}{done}future')), consumed=False))
    assert ns['_vnf_extend_delta'](plain('Base{alt}changed secret{/alt}{done}other future')) == ''
    assert ns['_vnf_extend_delta'](plain('Base{alt}secret{/alt} plus{done}future')) == ' plus'
    assert ns['_vnf_extend_delta'](plain('Changed{alt}secret{/alt} plus{done}future')) is None
