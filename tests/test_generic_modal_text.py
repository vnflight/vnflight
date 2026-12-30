"""A native confirmation question travels with its current actionable surface."""
import pytest

from test_modal_reachability import engine
from test_own_modal_choice_publication import install_scraper
from test_visible_action_scrape import Text
from test_covered_menu_projection import context_for
from vnflight.format import build_state_data, build_wait_data, format_state_text, format_wait_text
from vnflight.handlers import handle_state, render_tool_result_text, _clear_stale_screen_text_for_current_decision
from vnflight.shim_schema import shim_payload_error


@pytest.mark.parametrize("scrape_text", [False, True])
def test_unregistered_modal_question_survives_scrape_bridge_state_and_wait(scrape_text):
    e = engine()
    scrape = install_scraper(e)
    e.ns["vnf_player"].scrape_screens = scrape_text
    question = "Sell your sword? You cannot buy it back."
    root = e.add("confirm_sale", modal=True, label="Yes")
    text = Text(question)
    root.children.append(text)
    root.child = text
    scrape()
    raw = e.p.bridge.get_state()
    assert raw["game_state"]["modal_texts_by_screen"]["confirm_sale"] == [question]
    data = build_state_data(raw)
    for fmt in ("text", "json"):
        public = format_state_text(data, fmt=fmt)
        assert question in str(public)
    waiting = build_wait_data(raw["transcript"])
    _clear_stale_screen_text_for_current_decision(waiting, data)
    assert question in str(format_wait_text(waiting))
    for brief in (False, True):
        ctx = context_for(raw)
        before = handle_state(ctx, {"brief": brief})
        assert before.get('unread_story') and not before.get('controls')
        # This metadata fixture rendered the complete event batch above; stamp
        # that delivery before asking state for the actionable surface.
        ctx.client.cursor = max(e['_seq'] for e in raw['transcript'])
        result = handle_state(ctx, {"brief": brief})
        assert not result.get('unread_story')
        assert question in render_tool_result_text(result)

    e.layers["screens"].clear()
    e.add("shop", label="Leave")
    scrape()
    next_data = build_state_data(e.p.bridge.get_state())
    assert question not in str(format_state_text(next_data))
    _clear_stale_screen_text_for_current_decision(waiting, next_data)
    assert question in str(format_wait_text(waiting))  # This read is its only delivery.


@pytest.mark.parametrize("value", [[], {"popup": "not a list"}, {"popup": [1]}, {"popup": ["Question?"]}])
def test_modal_context_wire_shape(value):
    assert (shim_payload_error(dict(type="game_state", modal_texts_by_screen=value)) is None) is (
        value == {"popup": ["Question?"]})
