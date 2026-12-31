"""Text transformations use the shipped SDK processor and its rendered tokens."""
from types import SimpleNamespace as N
import threading

import pytest

from engine_visible_text import CUSTOM, engine
from test_rendered_text_fidelity import SDK as RENDERED_SDK, engine as rendered_engine
from test_shim_static import load_shim_functions, _character_callback_env, _FakeSayNode
from test_visible_action_scrape import Button, Return, scrape


def native_tokens(renpy, value):
    return renpy.text.text.Text().apply_custom_tags(renpy.text.textsupport.tokenize(value))


def redactor(renpy):
    calls = []
    def redact(tag, argument, contents):
        calls.append((tag, argument))
        return [(renpy.text.textsupport.TEXT, 'REDACTED')]
    renpy.config.custom_text_tags['redact'] = redact
    return calls


@pytest.mark.parametrize('version', CUSTOM)
def test_raw_dialogue_and_choices_match_native_custom_tag_output(version):
    renpy = engine(version)
    redactor(renpy)
    value = 'The traitor is {redact}Marcus{/redact}.'
    assert native_tokens(renpy, value) == [(1, 'The traitor is '), (1, 'REDACTED'), (1, '.')]
    ns = load_shim_functions('_vnf_plain_text', '_vnf_player_visible_text',
        namespace=dict(renpy=renpy, _vnf_substitute=lambda value: value))
    assert ns['_vnf_plain_text'](value, allow=[], dialogue=True) == 'The traitor is REDACTED.'
    assert ns['_vnf_player_visible_text'](value) == 'The traitor is REDACTED.'


@pytest.mark.parametrize('version', [v for v, row in CUSTOM.items() if row['self_closing']])
def test_self_closing_tag_and_nested_transform_output(version):
    renpy = engine(version)
    renpy.config.self_closing_custom_text_tags['balance'] = lambda *_: [(1, '120 gold')]
    renpy.config.custom_text_tags['redact'] = lambda *_: [(2, 'alt'), (1, 'secret'), (2, '/alt'), (1, 'safe')]
    ns = load_shim_functions('_vnf_plain_text', namespace=dict(renpy=renpy))
    assert ns['_vnf_plain_text']('You have {balance}.', allow=[]) == 'You have 120 gold.'
    assert ns['_vnf_plain_text']('{redact}other secret{/redact}', allow=[]) == 'safe'


@pytest.mark.parametrize('version', [v for v, row in CUSTOM.items() if row['replacement']])
def test_replacement_text_is_literal_not_reparsed_as_tags(version):
    renpy = engine(version)
    renpy.config.replace_text = lambda value: value.replace('source', '{alt}literal{/alt}')
    ns = load_shim_functions('_vnf_plain_text', namespace=dict(renpy=renpy))
    assert native_tokens(renpy, 'A source B') == [(1, 'A {alt}literal{/alt} B')]
    assert ns['_vnf_plain_text']('A source B', allow=[]) == 'A {alt}literal{/alt} B'


@pytest.mark.parametrize('version', CUSTOM)
def test_character_callback_never_publishes_pre_transform_dialogue(version):
    callback, events = _character_callback_env(_FakeSayNode(), None, 'raw')
    ns = callback.__globals__
    native = engine(version)
    redactor(native)
    ns['renpy'].text = native.text
    ns['renpy'].config = native.config
    ns['_vnf_runtime'].display_say_payload = (None, 'Secret: {redact}Marcus{/redact}')
    callback('begin', True, type='adv')
    assert events[-1]['text'] == 'Secret: REDACTED'
    assert 'Marcus' not in repr(events)


def screen_engine(version):
    renpy, widget, ns = rendered_engine(version)
    native = engine(version)
    Text = type(widget(''))
    Text.apply_custom_tags = native.text.text.Text.__dict__['apply_custom_tags']
    renpy.text = N(text=N(Text=Text), textsupport=native.text.textsupport, extras=native.text.extras)
    renpy.config.custom_text_tags = {}
    renpy.config.self_closing_custom_text_tags = {}
    renpy.config.replace_text = None
    # The recorded method refers to native.config; share that exact object.
    native.config = renpy.config
    return renpy, widget, ns


@pytest.mark.parametrize('version', RENDERED_SDK)
def test_widget_and_button_read_native_tokens_without_rerunning_the_transform(version):
    renpy, widget, ns = screen_engine(version)
    calls = redactor(renpy)
    text = widget('Pick {redact}Marcus{/redact}')
    text.tokens = native_tokens(renpy, text.text[0])
    text.dirty = False
    assert len(calls) == 1
    # The captured display is authoritative even if game code changes later.
    renpy.config.custom_text_tags['redact'] = lambda *_: pytest.fail('Scraping re-ran a rendered transform')
    assert scrape(ns, text)['texts'] == ['Pick REDACTED']
    button = Button('', Return('chosen'))
    button.children = [text]
    button.child = text
    published = scrape(ns, button)['buttons'][0]['label']
    actions = []
    ns['_vnf_collect_button_actions'](button, actions, 'owned')
    assert published == actions[0][2] == 'Pick REDACTED'


@pytest.mark.parametrize('version', RENDERED_SDK)
def test_tokenized_text_is_already_processed_and_hides_its_layout_tail(version):
    renpy, widget, ns = screen_engine(version)
    text = widget('old source')
    text.tokenized, text.dirty = True, True
    text.text = [(1, 'Literal {redact}'), (2, '_end'), (1, 'unseen tail')]
    renpy.config.replace_text = lambda *_: pytest.fail('Tokenized Text bypasses custom transforms')
    assert scrape(ns, text)['texts'] == ['Literal {redact}']


@pytest.mark.parametrize('version', RENDERED_SDK)
def test_menu_publication_and_resolution_contain_only_the_displayed_label(version):
    from test_autoskip_handover import pipeline
    from test_shim_static import exec_shim_nodes, shim_nodes
    from vnflight.format import build_state_data, format_state_text
    p = pipeline()
    ns, native = p.ns, engine(version)
    ns['vnf_player'].auto_skip_single_choice = False
    redactor(native)
    ns['renpy'].config.custom_text_tags = native.config.custom_text_tags
    ns['renpy'].config.self_closing_custom_text_tags = {}
    ns['renpy'].config.replace_text = None
    ns['renpy'].text = native.text
    native.config = ns['renpy'].config
    exec_shim_nodes(shim_nodes('_vnf_plain_text', '_vnf_player_visible_text', '_clean_label'), ns)
    ns['_vnf_arm_request_poll'].__globals__['_vnf_start_poll_worker'] = (
        lambda kind: {'wake': threading.Event()})
    seen = []
    def menu(items):
        # Game code still receives its original markup and return values.
        assert items == [('Pick {redact}Marcus{/redact}', 'picked'), ('Leave', 'left')]
        state = p.bridge.get_state()
        data = build_state_data(state)
        seen.append((data, format_state_text(data)))
        return 'picked'
    try:
        assert ns['_vnf_make_menu_wrapper'](menu)(
            [('Pick {redact}Marcus{/redact}', 'picked'), ('Leave', 'left')]) == 'picked'
        assert len(seen) == 1 and 'Pick REDACTED' in str(seen[0][1])
        assert 'Marcus' not in repr(seen)
        assert 'Marcus' not in repr(p.events)
    finally:
        p.bridge._durability.close()


@pytest.mark.parametrize('version', RENDERED_SDK)
def test_input_prompt_uses_its_rendered_transform_without_exposing_the_source(version):
    from test_native_input_prompt import fixture
    p, native = fixture(), engine(version)
    redactor(native)
    p.r.text.textsupport, p.r.text.extras = native.text.textsupport, native.text.extras
    def original(prompt, **kwargs):
        text = p.draw(prompt, prompt, observe=False)
        text.tokens, text.dirty = native_tokens(native, prompt), False
        p.ns['_vnf_input_after_draw']()
        return 'Alice'
    p.ns['_vnf_original_input'] = original
    assert p.ns['_vnf_input_wrapper']('Name for {redact}Marcus{/redact}?') == 'Alice'
    assert [row['prompt'] for row in p.published] == ['Name for REDACTED?']
    assert 'Marcus' not in repr(p.published)


def test_a_transform_failure_never_falls_back_to_its_unredacted_source():
    from test_shim_static import exec_shim_nodes, shim_nodes
    renpy, widget, ns = screen_engine('8.5.2')
    def broken(*args):
        raise ValueError('Owned malformed tag callback')
    renpy.config.custom_text_tags['redact'] = broken
    text = widget('Secret {redact}Marcus{/redact}')
    assert scrape(ns, text)['texts'] == []
    button = Button('', Return('selected'))
    button.children, button.child = [text], text
    exec_shim_nodes(shim_nodes('_vnf_extract_widget_label'), ns)
    assert ns['_vnf_extract_widget_label'](button) is None


def test_accessibility_alternatives_do_not_receive_a_visual_replacement_twice():
    renpy = engine('8.5.2')
    renpy.config.replace_text = lambda *_: pytest.fail('Visual text replacement changed author speech')
    renpy.substitutions = N(substitute=lambda value, **kw: (value, False))
    ns = load_shim_functions('_vnf_author_text_string', namespace=dict(renpy=renpy))
    assert ns['_vnf_author_text_string']('Author {b}alternative{/b}') == 'Author alternative'


@pytest.mark.parametrize("version", RENDERED_SDK)
@pytest.mark.parametrize("suffix,expected", [
    ("{alt}Map{/alt}", "Map"),
    ("{alt}coins{/alt} Buy bread", "coins Buy bread"),
    ("{alt}{/alt} Buy bread", "Buy bread"),
    (" Buy bread{alt}hidden{/alt}", "Buy bread"),
])
def test_rendered_displayable_preserves_adjacent_icon_name(version, suffix, expected):
    renpy, widget, ns = screen_engine(version)
    support = renpy.text.textsupport

    class Icon:
        def __str__(self):
            pytest.fail("displayable content must stay opaque")

    text = widget("{image=icon}" + suffix)
    text.tokens = [(support.DISPLAYABLE, Icon())] + native_tokens(renpy, suffix)
    text.dirty = False
    button = Button("", Return("selected"))
    button.children, button.child = [text], text
    assert scrape(ns, text)["texts"] == [expected]
    assert scrape(ns, button)["buttons"][0]["label"] == expected
    actions = []
    ns["_vnf_collect_button_actions"](button, actions, "owned")
    assert actions[0][2] == expected
    spoken = ns["_vnf_plain_text"]("", tokens=text.tokens, dialogue=True, allow=[])
    assert spoken.strip() == ("Buy bread" if "Buy bread" in suffix else "")


@pytest.mark.parametrize("version", RENDERED_SDK)
@pytest.mark.parametrize("tags,visible", [
    (["0.001"], False), (["0.004"], True), (["+0.5", "-1"], False),
    (["0.5", "*0.00785"], False), (["0.5", "*0.008"], True),
    (["-2", "+0.1"], True),
])
def test_text_and_button_follow_native_opacity_bytes(version, tags, visible):
    renpy, widget, ns = screen_engine(version)
    label = "A" + "".join("{alpha=" + arg + "}" for arg in tags) + "B" + "{/alpha}" * len(tags) + "C"
    text = widget(label)
    text.tokens = native_tokens(renpy, label)
    button = Button("", Return("selected"))
    button.children, button.child = [text], text
    expected = "ABC" if visible else "AC"
    for text.dirty in (True, False):
        assert scrape(ns, text)["texts"] == [expected]
        assert scrape(ns, button)["buttons"][0]["label"] == expected


@pytest.mark.parametrize("kind", ["replacement", "tag"])
def test_fast_prefix_uses_the_same_transformed_tokens_once(kind):
    callback, rows = _character_callback_env(_FakeSayNode(), None, None)
    ns = callback.__globals__
    runtime = ns["_vnf_runtime"]
    native = engine("8.5.2")
    ns["renpy"].text, ns["renpy"].config = native.text, native.config
    ns["renpy"].character = native.character
    if kind == "tag":
        calls = redactor(native)
        base = "{redact}source{/redact}"
    else:
        calls = []
        def replace(text):
            if "source" in text:
                calls.append(text)
            return text.replace("source", "REDACTED")
        native.config.replace_text = replace
        base = "source"
    for text in (base, base + "{fast} again"):
        runtime.display_say_payload = (None, text)
        callback("begin", True, type="adv")
    assert [row["text"] for row in rows] == ["REDACTED", "REDACTED again"]
    assert len(calls) == 2
    assert rows[-1]["extends"] == rows[0]["story_id"]
    assert rows[-1]["append_text"] == " again"


def test_non_ascii_bytes_keep_the_no_wait_redraw_marker():
    callback, rows = _character_callback_env(_FakeSayNode(), None, None)
    ns = callback.__globals__
    runtime = ns["_vnf_runtime"]
    native = engine("7.5.2")
    ns["renpy"].text, ns["renpy"].character = native.text, native.character
    runtime.display_say_payload = (None, b"Caf\xc3\xa9{nw}")
    callback("begin", True, type="adv")
    assert rows[0]["text"] == "Caf\u00e9"
    assert runtime.last_story[1]["_redraw_menu_serial"] == 0
