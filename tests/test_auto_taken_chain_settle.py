"""A sole option the game takes by itself is not the act's decision.

In a Roadwarden run, one act returned after 11.3 s on a pending single option
marked _auto_advancing, inside a chain of auto-taken options; the caller's
wait then took 11.3 s more. The settle observer now reads such a pending as
settle_proven does: not a decision, keep reading what follows the take.
"""
from vnflight import act_settle_handlers as _act_settle_handlers
import time
from unittest.mock import patch

from vnflight import handlers as h
from vnflight.act_settle import _ACT_SETTLE_CONTINUE, _ACT_SETTLE_DONE
from vnflight.client import BridgeClient

from test_act_timing_transcript_pictures import _observer
from test_settle_followup_story import MENU, _render


def _auto(request_id, label):
    return dict(type='choice_request', id=request_id, choices=[label], _auto_advancing=True)


def _line(text, seq):
    return dict(type='narration', text=text, _seq=seq)


def _act(waits):
    queue = list(waits)
    transaction = dict(action_nonce='owned', action_id=1, transaction_state='settled')
    queue[0]['transaction'] = dict(transaction)
    client = BridgeClient('http://127.0.0.1:1')
    client.action_transaction = lambda *a, **kw: dict(transaction)
    client.game_state = lambda *a, **kw: None
    result = dict(success=True, action_nonce='owned', action_id=1)
    reads = []

    def wait(ctx, params):
        reads.append(params)
        return queue.pop(0) if len(queue) > 1 else dict(queue[0])

    from vnflight import wait_handlers as _wait_handlers
    with patch.object(_act_settle_handlers, 'handle_wait', wait), patch.object(_wait_handlers, 'handle_wait', wait):
        h._settle_wait_after_action(
            h.HandlerContext(client), result,
            dict(timeout=8, action_nonce='owned', _result_deadline=time.monotonic() + 8),
            button_context=False, pre_state_sig=None, pre_rendered=None, pre_visible_sig=None,
            pre_pending_id='old', pre_was_button_only=False, acted_request_id='old')
    return h.render_tool_result_text(result), len(reads)


def test_observer_reads_on_past_auto_taken_options_to_the_real_menu():
    observer = _observer(acted_request_id='old', pre_pending_id='old')
    observer.note_transaction(dict(transaction_state='settled', settled_by='choice_request_successor'))
    first = _render([_line('Owned you step outside.', 10)], _auto('a1', 'Owned look around'))
    assert observer.evidence(first).decision is False
    assert observer.judge(first) == _ACT_SETTLE_CONTINUE
    second = _render([_line('Owned the road is empty.', 11)], _auto('a2', 'Owned walk on'))
    assert observer.judge(second) == _ACT_SETTLE_CONTINUE
    real = _render([_line('Owned a fork.', 12)], MENU)
    assert observer.evidence(real).decision is True
    assert observer.judge(real) == _ACT_SETTLE_DONE


def test_act_through_two_auto_taken_options_returns_the_real_menu():
    public, _ = _act([
        _render([_line('Owned you step outside.', 10)], _auto('a1', 'Owned look around')),
        _render([_line('Owned the road is empty.', 11)], _auto('a2', 'Owned walk on')),
        _render([_line('Owned a fork.', 12)], MENU),
    ])
    assert 'Owned a fork.' in public
    assert '1: Next' in public
    assert 'Owned walk on' not in public.split('Owned a fork.')[-1]


def test_act_on_a_lone_auto_taken_option_reads_on_to_the_story():
    public, _ = _act([
        _render([_line('Owned you knock.', 10)], _auto('a1', 'Owned wait')),
        _render([_line('Owned nobody answers.', 11)]),
        _render([]),
    ])
    assert 'Owned you knock.' in public and 'Owned nobody answers.' in public


def test_a_terminal_still_ends_the_act_on_an_auto_advancing_pending():
    observer = _observer()
    observer.note_transaction(dict(transaction_state='settled'))
    ended = dict(_render([], _auto('a1', 'Owned last')), stream_closed=True)
    assert observer.judge(ended) == _ACT_SETTLE_DONE


def _story_result(*buttons):
    data = dict(buttons=[dict(label=label, screen='hud', actions=['Function'], _category=category)
                         for label, category in buttons])
    return dict(ok=True, success=True, text='[N] Owned the cart rolls on.', buttons='x', _data=data)


def test_navigation_alone_leaves_the_story_note():
    result = _story_result(('Travel', 'navigation'), ('Journal', 'navigation'), ('Day 3', 'info'))
    h._mark_story_only_act_result_continues(result)
    assert result.get('story_continues')


def test_a_compact_game_category_is_answered_by_label_and_counts():
    # Roadwarden's travel destinations are a compact "map" category: no
    # numbers, still a decision (act by label).
    result = _story_result(('Old Tunnel', 'map'), ('Travel', 'navigation'))
    h._mark_story_only_act_result_continues(result)
    assert not result.get('story_continues')


def test_navigation_on_the_prompt_answers_it():
    result = _story_result(("Proceed", "navigation"))
    result["_data"]["buttons"][0]["screen"] = "notice"
    result["_data"]["_live_prompt_screens"] = ["notice"]
    h._mark_story_only_act_result_continues(result)
    assert not result.get("story_continues")
    assert h._rendered_game_controls(result)
    result["_data"]["buttons"][0]["disabled"] = True
    assert not h._rendered_game_controls(result)


def test_unavailable_topic_beside_navigation_cannot_suppress_the_next_step():
    for flag in (dict(disabled=True), dict(hidden=True), dict(sensitive=False), dict(is_caption=True)):
        result = _story_result(("Travel", "navigation"), ("Toolkit", "topics"))
        result["_data"]["buttons"][0]["screen"] = "quick_menu"
        result["_data"]["buttons"][1].update(flag)
        h._mark_story_only_act_result_continues(result)
        assert result.get("story_continues"), flag
        assert not h._has_actionable_rendered_state(result)
        assert not h._rendered_game_controls(result)


def test_a_lone_menu_navigation_control_answers_the_page():
    result = _story_result(("Proceed", "navigation"))
    button = result["_data"]["buttons"][0]
    button["screen"] = "menu"
    h._mark_story_only_act_result_continues(result)
    assert not result.get("story_continues")
    button["screen"] = "quick_menu"
    assert not h._rendered_game_controls(result)
    button.update(screen="menu", disabled=True)
    assert not h._rendered_game_controls(result)
