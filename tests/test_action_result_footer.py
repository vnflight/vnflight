"""Action results show the one-line footer; only info() lists every stat.

In one run, back after closing a map printed the raw stats dict (hidden game
variables included) and the whole inventory, unlike act and wait. back,
load and the advance recovery now render state with footer_only=True. A
full state render keeps that footer and lists no stats either: the info
tool reads them.
Game text is invented.
"""
from vnflight.format import format_state_text

DATA = {
    "status": "running",
    "_stats_summary": "Day 2 | HP 3/4 | Coins: 5",
    "stats": {"hp": 3, "hidden_flag": "secret", "coins": 5},
    "inventory": {"current": ["Rope", "Lantern"]},
    "_screen_texts": ["A sign creaks in the wind."],
}


def test_footer_only_keeps_summary_and_screen_text_but_no_details():
    out = format_state_text(dict(DATA), verbose=True, footer_only=True)
    text = "\n".join(str(v) for v in out.values() if isinstance(v, str))
    assert "Day 2 | HP 3/4 | Coins: 5" in text
    assert "A sign creaks in the wind." in text
    assert "Stats:" not in text and "hidden_flag" not in text and "Rope" not in text


def test_a_full_state_render_keeps_the_footer_and_lists_no_details():
    out = format_state_text(dict(DATA), verbose=True)
    text = "\n".join(str(v) for v in out.values() if isinstance(v, str))
    assert "Day 2 | HP 3/4 | Coins: 5" in text
    assert "Stats:" not in text and "hidden_flag" not in text and "Rope" not in text


def test_an_action_footer_carries_no_lifecycle_word():
    """load, back and the advance recovery merge this view into their reply;
    the game's lifecycle value ("playing") is not part of it."""
    from vnflight.handlers import render_tool_result_text
    data = dict(DATA, _effective_status="playing")
    out = format_state_text(data, verbose=True, footer_only=True)
    assert "status" not in out
    assert "playing" not in render_tool_result_text(out).splitlines()


def test_a_status_word_never_renders_as_a_bare_line():
    """A lifecycle or receipt word reads as a labelled fact, not a story line."""
    from vnflight.handlers import render_tool_result_text
    full = format_state_text(dict(DATA, _effective_status="awaiting_advance", _stats_summary=None),
                             verbose=True)
    lines = render_tool_result_text(full).splitlines()
    assert "awaiting_advance" not in lines and "status: awaiting_advance" in lines
    pending_act = {"ok": True, "status": "accepted", "text": "Action accepted; execution is not yet confirmed.",
                   "transaction": {"transaction_state": "accepted"}}
    lines = render_tool_result_text(pending_act).splitlines()
    assert "Action accepted; execution is not yet confirmed." in lines
    assert "accepted" not in lines and "status: accepted" not in lines


def test_form_caption_is_presented_once_with_the_input():
    data = {"status": "running", "_screen_texts": ["Name?", "Other caption"],
            "pending": {"type": "input", "prompt": "Name?"}}
    for fmt in ("text", "json"):
        result = format_state_text(data, fmt=fmt)
        assert "Name?" in str(result["pending"])
        assert "Name?" not in result["screen_text"]
        assert "Other caption" in result["screen_text"]
