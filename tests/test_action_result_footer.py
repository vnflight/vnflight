"""Action results show the one-line footer; only state() lists every stat.

In one run, back after closing a map printed the raw stats dict (hidden game
variables included) and the whole inventory, unlike act and wait. back,
load and the advance recovery now render state with footer_only=True.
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


def test_state_still_lists_the_details():
    out = format_state_text(dict(DATA), verbose=True)
    text = "\n".join(str(v) for v in out.values() if isinstance(v, str))
    assert "Stats:" in text and "hidden_flag" in text
