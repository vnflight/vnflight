"""Author text crosses the real scrape/bridge/presentation boundary unchanged."""
import json
from pathlib import Path
from types import MethodType, SimpleNamespace as NS

import pytest

from test_modal_reachability import engine
from test_own_modal_choice_publication import install_scraper
from vnflight.format import build_state_data, format_state_text
from vnflight.target_matching import match_control_label

ENGINES = json.loads((Path(__file__).parent / "fixtures/engine_author_text.json").read_text())


def author_environment(e):
    renpy = e.ns["renpy"]
    renpy.substitutions = NS(substitute=lambda text, scope=None, **kw:
        (text.replace("[text]", (scope or {}).get("text", "")), False))
    renpy.display.tts = NS(TTSDone=type("TTSDone", (str,), {}))
    renpy.minstore = NS(__=lambda text: text)
    renpy.display.behavior.alt = lambda action: getattr(action, "alt", None)
    return renpy


def install_native_tts(widget, renpy, version, text):
    native = dict(renpy=renpy, alt=renpy.display.behavior.alt)
    exec(ENGINES[version]["common"], native)
    exec(ENGINES[version]["button"], native)
    widget._tts_common = MethodType(native["_tts_common"], widget)
    widget._tts_all = MethodType(native["_tts_all"], widget)
    widget.visit = lambda: [NS(_tts=lambda *a, **kw: text)]
    widget.style.prefix = "idle_"
    widget.is_selected = lambda: False
    return native


@pytest.mark.parametrize("version", ENGINES)
@pytest.mark.parametrize("alt_source", ["style", "action"])
def test_native_author_description_preserves_label_and_number(version, alt_source):
    e = engine()
    scrape = install_scraper(e)
    renpy = author_environment(e)
    root = e.add("save", label="empty slot")
    widget = root.child
    target = widget.style if alt_source == "style" else widget.action
    target.alt = "Save slot 3: [text]"
    install_native_tts(widget, renpy, version, "empty slot")
    scrape()
    raw = e.p.bridge.get_state()
    row = next(row for row in raw["game_state"]["interactions"] if row["screen"] == "save")
    assert row["display_label"] == "empty slot"
    assert row["description"] == "Save slot 3: empty slot"
    data = build_state_data(raw)
    assert data["buttons"][0]["label"] == "empty slot"
    assert data["buttons"][0]["description"] == row["description"]
    assert "empty slot — Save slot 3: empty slot" in format_state_text(data)["buttons"]
    assert row["description"] in str(format_state_text(data, fmt="json"))
    # Shared label matching keeps the identity of the published row.
    found, tied, exact = match_control_label("Save slot 3: empty slot", [row])
    assert found is row and not tied and exact
    found, tied, exact = e.ns["_vnf_match_control_label"]("Save slot 3: empty slot", [row])
    assert found is row and not tied and exact


@pytest.mark.parametrize("version", ENGINES)
def test_author_text_can_fill_an_icon_without_a_label(version):
    e = engine()
    renpy = author_environment(e)
    root = e.add("map", label="")
    root.child.children[0].text = [""]
    root.child.style.alt = "Open the map"
    install_native_tts(root.child, renpy, version, "")
    assert e.ns["_vnf_button_facts"](root.child, root.child.action)[0] == "Open the map"


@pytest.mark.parametrize("kind", ["tooltip", "legacy_hover"])
def test_tooltip_and_group_text_are_published_without_hovering(kind):
    e = engine()
    scrape = install_scraper(e)
    renpy = author_environment(e)
    root = e.add("classes", label="Swordplay")
    root.style = NS(group_alt="Morning classes")
    if kind == "tooltip":
        root.child._get_tooltip = lambda: "Requires strength 3"
    else:
        class TooltipAction:
            value = "Requires strength 3"
            def __call__(self):
                pytest.fail("Discovery must not run a hover action")
        renpy.store._m1_00screen__TooltipAction = TooltipAction
        root.child.hovered = TooltipAction()
    scrape()
    data = build_state_data(e.p.bridge.get_state())
    row = data["buttons"][0]
    assert row["label"] == "Swordplay"
    assert row["tooltip"] == "Requires strength 3"
    assert row["group_description"] == "Morning classes"
    text = format_state_text(data)["buttons"]
    assert "Morning classes" in text and "Requires strength 3" in text


def test_duplicate_descriptions_refuse_and_broken_optional_text_keeps_the_button():
    rows = [dict(id="a", label="A", description="Go"),
            dict(id="b", label="B", description="Go")]
    found, tied, exact = match_control_label("Go", rows)
    assert found is None and tied == rows
    e = engine()
    renpy = author_environment(e)
    root = e.add("map", label="Go")
    calls = []
    def broken():
        calls.append(True)
        raise TypeError("inside the game's method")
    root.child._tts_all = broken
    root.child._get_tooltip = broken
    assert e.ns["_vnf_author_text"](root.child, root.child.action, "Go") == {}
    assert len(calls) == 2  # each optional provider called once, never retried
    assert e.ns["_vnf_button_facts"](root.child, root.child.action)[0] == "Go"


@pytest.mark.parametrize("version", ENGINES)
def test_native_selected_state_is_metadata_not_an_author_label(version, monkeypatch):
    e = engine(); scrape = install_scraper(e); renpy = author_environment(e)
    widget = e.add("stance", label="Guard").child
    native = install_native_tts(widget, renpy, version, "Guard")
    monkeypatch.setattr(renpy.display.behavior.Button, "_tts_all", native["_tts_all"], raising=False)
    widget.is_selected = lambda: True
    widget.style.prefix = "selected_idle_"
    widget.style._hover_alt = lambda: widget.style.alt
    scrape()
    data = build_state_data(e.p.bridge.get_state())
    row = data["buttons"][0]
    assert row["label"] == "Guard" and row.get("is_selected") is True
    assert not row.get("description")
    for verbose in (False, True):
        text = format_state_text(data, verbose=verbose)["buttons"]
        assert "Guard (selected)" in text and "Guard selected" not in text
    assert "Guard (selected)" in str(format_state_text(data, fmt="json"))


@pytest.mark.parametrize("version", ENGINES)
def test_self_voicing_child_separators_do_not_repeat_the_visible_label(version):
    e = engine(); scrape = install_scraper(e); renpy = author_environment(e)
    widget = e.add("inventory", label="Rope x2").child
    install_native_tts(widget, renpy, version, "unused")
    widget.visit = lambda: [NS(_tts=lambda *a, **k: "Rope"), NS(_tts=lambda *a, **k: "x2")]
    scrape()
    data = build_state_data(e.p.bridge.get_state())
    assert data["buttons"][0]["label"] == "Rope x2"
    if version == "7.4.11":
        # This SDK's Button explicitly reverses child speech. Preserve that
        # different order; only separator changes are redundant.
        assert data["buttons"][0]["description"] == "x2: Rope"
    else:
        assert not data["buttons"][0].get("description")


def test_custom_speech_keeps_the_authors_selected_word():
    e = engine(); renpy = author_environment(e)
    widget = e.add("custom", label="Story").child
    widget._tts_all = lambda: "A story selected by the author"
    widget.is_selected = lambda: True
    assert e.ns["_vnf_author_text"](widget, widget.action, "Story")["description"] == "A story selected by the author"


@pytest.mark.parametrize("label", ["Swordplay", ""])
@pytest.mark.parametrize("kind", ["tooltip", "legacy_hover"])
def test_unfocusable_buttons_do_not_publish_unavailable_hover_text(label, kind):
    e = engine(); renpy = author_environment(e)
    widget = e.add("classes").child
    widget.focusable = False
    widget.is_sensitive = lambda: False
    if kind == "tooltip":
        widget._get_tooltip = lambda: pytest.fail("An unfocusable button cannot reveal a tooltip")
    else:
        class TooltipAction:
            value = "Hidden condition"
        renpy.store._m1_00screen__TooltipAction = TooltipAction
        widget.hovered = TooltipAction()
    assert "tooltip" not in e.ns["_vnf_author_text"](widget, widget.action, label)
    # Empty labels must not recover the same unavailable tooltip via fallback.
    actual = e.ns["_vnf_button_label"](widget, widget.action, "Button",
                                     subtree={"texts": [label]})
    assert actual == label


@pytest.mark.parametrize("verbose,fmt", [(False, "text"), (True, "text"), (False, "json")])
def test_disabled_rows_are_visible_and_unnumbered_in_every_state_mode(verbose, fmt):
    data = dict(status="playing", buttons=[
        dict(id="go", label="Go", actions=["Function"]),
        dict(id="locked", label="Locked", actions=["Function"], disabled=True)])
    result = format_state_text(data, verbose=verbose, fmt=fmt)
    assert "Locked (disabled)" in str(result["buttons"])
    assert [(r["number"], r["label"]) for r in result["controls"]] == [(1, "Go")]
