"""Unknown tags use the engine's literal safe-text fallback, never hidden text."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from engine_visible_text import engine
from test_shim_static import load_shim_functions
from test_visible_action_scrape import scrape


FACTS = json.loads((Path(__file__).parent / "fixtures/engine_safe_text.json").read_text())


def native(renpy, text, safe):
    line = []
    scope = dict(renpy=renpy, text=text, line=line, style=None, tss=[None],
                 self=NS(safe=safe, create_text_segments=lambda text, *_: [text]))
    exec(FACTS["unknown_tag"], scope)
    return "".join(line)


@pytest.mark.parametrize("global_safe,widget_safe", [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize("tag", ["unknown", "unknown=value", "/unknown", "not_a_real_tag:part=7"])
def test_unknown_tag_matches_native_layout(global_safe, widget_safe, tag):
    renpy = engine("8.5.2")
    renpy.config.safe_text = global_safe
    renpy.text.extras.text_tags = FACTS["text_tags"]
    ns = load_shim_functions("_vnf_plain_text", namespace=dict(renpy=renpy))
    assert ns["_vnf_plain_text"]("A{" + tag + "}B", allow=set(), safe=widget_safe) == (
        "A" + native(renpy, tag, widget_safe) + "B")


def test_safe_text_keeps_native_formatting_hidden_spans_and_escaped_braces():
    renpy = engine("8.5.2")
    renpy.config.safe_text = True
    renpy.config.custom_text_tags = {"owned": lambda tag, argument, contents: contents}
    renpy.text.extras.text_tags = FACTS["text_tags"]
    ns = load_shim_functions("_vnf_plain_text", namespace=dict(renpy=renpy))
    assert ns["_vnf_plain_text"](
        "{b}A{/b}{rt}secret{/rt}{alt}hidden{/alt}{owned}B{/owned}"
        "{{unknown} {unknown} {p}C", allow=set()) == "AB{unknown} unknown \nC"
    assert ns["_vnf_plain_text"]("broken {unknown", allow=set()) == "broken {unknown"


def test_widget_safe_setting_reaches_the_actual_scraper():
    from test_rendered_text_fidelity import engine as rendered_engine
    renpy, widget, ns = rendered_engine("8.5.2")
    parser = engine("8.5.2")
    renpy.text.textsupport, renpy.text.extras = parser.text.textsupport, parser.text.extras
    renpy.text.extras.text_tags = FACTS["text_tags"]
    text = widget("A{unknown}B")
    text.safe = True
    assert scrape(ns, text)["texts"] == ["AunknownB"]
    text.safe = False
    assert scrape(ns, text)["texts"] == ["AB"]
