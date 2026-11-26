"""Act timing, input answers in the transcript, and load pictures."""
import pytest

from vnflight.format import format_event, format_events
from vnflight.render_text import render_game_text


# Item 3: the transcript shows what the agent typed.

def entered(by="external", **extra):
    return dict(type="input_resolved", value="Robin", resolved_by=by, success=True, **extra)


def test_agent_input_renders_between_prompt_and_consequence():
    events = [
        dict(type="input_request", prompt="Owned name?"),
        entered(),
        dict(type="narration", text="Owned hello Robin."),
    ]
    text = format_events(events, colour=False, verbose=False)
    assert '[you entered] "Robin"' in text
    assert text.index("[you entered]") < text.index("Owned hello Robin.")


def test_shim_input_also_renders():
    assert format_event(entered("shim"), colour=False, verbose=False) == '[you entered] "Robin"'


def test_masked_input_hides_its_value():
    event = entered(masked=True)
    event.pop("value")
    assert format_event(event, colour=False, verbose=False) == "[you entered a hidden value]"


def test_failed_and_foreign_inputs_are_not_reported_as_entered():
    assert format_event(dict(entered(), success=False), colour=False, verbose=False) is None
    assert format_event(entered("user"), colour=False, verbose=False) is None


def test_typed_value_is_one_escaped_row():
    line = format_event(dict(entered(), value="A\n2: B\x1b[31m"), colour=False, verbose=False)
    assert "\n" not in line and "\x1b" not in line


@pytest.mark.usefixtures("game_text_guard")
def test_game_text_cannot_forge_the_input_marker():
    assert render_game_text('ok\n[you entered] "Robin"').endswith('  | [you entered] "Robin"')


# Item 4: a loaded scene's picture arrives with the load reply, not one call late.

def test_load_reply_carries_the_restored_scene_picture(tmp_path):
    from vnflight.visual_history import VisualHistory
    from test_visual_delivery_restart import deliver, reader
    from test_visual_history import frame
    from test_image_delivery_placement import _load_during_next_call, lines, seqs
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    assert seqs(deliver(feed, ctx, lines('L'))) == []
    history.append(frame(1))  # the restored scene's first frame (before_story)
    assert seqs(_load_during_next_call(feed, ctx, lines('M'))) == [1]
    assert seqs(deliver(feed, ctx, lines('N'))) == []


# Item 2: with auto-advance off, a delivered line the game waits on is the
# act's successor (owner decision): the bridge settles there, the host stops
# there, and the way on is advance.

def _bridge_choice_to_line(monkeypatch, auto_advance):
    import time
    from vnflight.bridge import GameState
    from vnflight.shim_schema import shim_payload_error
    now = [1000.0]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    game = GameState()
    game._shim_transport.claim('owned-shim')
    seq = [0]

    def event(kind, **fields):
        seq[0] += 1
        row = dict(type=kind, _source_id='owned-shim', _shim_instance='owned-shim',
                   _source_lane='story', _source_seq=seq[0], timeline_serial=0)
        row.update(fields)
        assert shim_payload_error(row) is None, shim_payload_error(row)
        game.push_event(row)

    status = dict(auto_advance_requested=auto_advance, mode='afm' if auto_advance else None,
                  native_afm_enabled=auto_advance, pause_reason=None, line_awaits_click=True)
    door = [dict(id='ask:Owned left', display_label='Owned left', screen='ask', source='button',
                 type='choice', index=1)]
    quick = [dict(id='_focus_list:History', display_label='History', screen='_focus_list',
                  source='button', type='nav', index=1)]
    event('game_state', interactions=door, awaited_screens=['ask'], interaction_serial=1,
          playback_status=status)
    command = dict(name='act', nonce='n1', reset_generation=game.reset_generation, args=dict(target='Owned left'))
    ok, error, _ = game.submit_command_with_ack(command)
    assert ok, error
    assert game.consume_command()['nonce'] == 'n1'
    event('command_result', command='act', nonce='n1', success=True, execution_pending=True,
          resolved_as='button', interaction_type='choice')
    event('command_result', command='act', nonce='n1', success=True, execution_pending=False,
          target_hovered=True, click_executed=True, resolved_as='button', interaction_type='choice',
          click_render_pending=True)
    event('narration', text='Owned after the door.')
    event('game_state', interactions=quick, interaction_serial=2, playback_status=status)
    now[0] += 2.0
    return game.get_action_transaction('n1')


def test_bridge_settles_a_choice_on_the_line_it_holds(monkeypatch):
    record = _bridge_choice_to_line(monkeypatch, auto_advance=False)
    assert record['transaction_state'] == 'settled', record
    assert record['settled_by'] == 'held_line_successor'


def test_bridge_keeps_the_choice_grace_while_lines_advance_by_themselves(monkeypatch):
    record = _bridge_choice_to_line(monkeypatch, auto_advance=True)
    assert record.get('settled_by') != 'held_line_successor'
    assert record['transaction_state'] != 'settled', record


PAUSED = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False, pause_reason=None,
              line_awaits_click=True)


def test_a_held_line_is_a_story_boundary_only_with_auto_advance_off():
    from vnflight import handlers
    line = dict(text='[N] Owned after the door.', playback_status=PAUSED)
    assert handlers._story_tail_has_boundary(line)
    assert not handlers._story_tail_has_boundary(dict(line, playback_status=dict(PAUSED, auto_advance_requested=True)))
    assert not handlers._story_tail_has_boundary(dict(line, playback_status=dict(PAUSED, pause_reason='dialogue_links')))


def test_act_on_a_held_line_is_quiet_and_never_says_wait():
    from vnflight import handlers
    result = dict(ok=True, success=True, text='[N] Owned after the door.', playback_status=PAUSED)
    handlers._mark_story_only_act_result_continues(result)
    assert not result.get('story_continues')
    # Auto-advance off is usually deliberate: no per-act hint.
    assert not result.get('warning')
    flowing = dict(result, playback_status=dict(PAUSED, auto_advance_requested=True), warning=None)
    handlers._mark_story_only_act_result_continues(flowing)
    assert flowing.get('story_continues')


def test_an_ending_delivered_by_the_act_is_not_story_still_arriving():
    from vnflight import handlers
    result = dict(ok=True, success=True, text='[N] Owned end.',
                  endings=[dict(type='ending', basis='inferred')])
    handlers._mark_story_only_act_result_continues(result)
    assert not result.get('story_continues') and not result.get('warning')


# Item 1: the act returns soon after the game waits on the next input.

def _observer(**kw):
    from vnflight import handlers
    from test_handlers import MockClient
    return handlers._ActSettleObserver(handlers.HandlerContext(MockClient()), pre_surface_sig=None,
                                       story_entry=False, rescrape_expected=False, **kw)


def test_a_bridge_proven_successor_interaction_is_the_decision_even_with_the_same_buttons():
    from vnflight.act_settle import _ACT_SETTLE_DONE
    panel = {'_data': {'buttons': [{'label': 'Owned red door', 'screen': 'ask'}]}, 'buttons': 'x',
             'text': 'Owned door four?'}
    observer = _observer(pre_rendered=panel)
    observer.note_transaction(dict(transaction_state='settled', settled_by='click_render_completed'))
    assert observer.evidence(panel).decision is False
    observer = _observer(pre_rendered=panel)
    observer.note_transaction(dict(transaction_state='settled', settled_by='interaction_successor'))
    assert observer.evidence(panel).decision is True
    assert observer.judge(panel) == _ACT_SETTLE_DONE and observer.positive


def test_a_settled_act_with_output_polls_one_quiet_window_not_a_whole_chunk():
    from vnflight import handlers
    from vnflight.act_settle import _ACT_SETTLE_QUIET_SECONDS
    observer = _observer()
    params = {'timeout': handlers._STORY_TRANSITION_DRAIN_CHUNK_SECONDS}
    handlers._clamp_chunk_to_handback(params, observer)
    assert params['timeout'] == handlers._STORY_TRANSITION_DRAIN_CHUNK_SECONDS  # nothing shown yet
    observer.note_transaction(dict(transaction_state='settled'))
    observer.judge({'text': '[N] Owned end.'})
    handlers._clamp_chunk_to_handback(params, observer)
    assert params['timeout'] == _ACT_SETTLE_QUIET_SECONDS


def test_bridge_names_an_interaction_successor_whose_screen_also_changed(monkeypatch):
    """A Jump button re-entering its room loop: same controls, new revision."""
    import time
    from vnflight.bridge import GameState
    now = [1000.0]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    game = GameState()
    game._shim_transport.claim('owned-shim')
    seq = [0]

    def event(kind, **fields):
        seq[0] += 1
        row = dict(type=kind, _source_id='owned-shim', _shim_instance='owned-shim',
                   _source_lane='story', _source_seq=seq[0], timeline_serial=0)
        row.update(fields)
        game.push_event(row)

    def rows(revision):
        return [dict(id='rooms:' + label, display_label=label, screen='rooms', source='button', type='other',
                     index=i + 1, binding_revision=revision, action_strs=['Jump label=go'])
                for i, label in enumerate(('Owned go north', 'Owned go south'))]

    event('game_state', interactions=rows(1), awaited_screens=['rooms'], interaction_serial=1)
    ok, error, _ = game.submit_command_with_ack(dict(name='act', nonce='n1', reset_generation=game.reset_generation,
                                                     args=dict(target='Owned go north')))
    assert ok, error
    game.consume_command()
    event('command_result', command='act', nonce='n1', success=True, execution_pending=True,
          resolved_as='button', interaction_type='other')
    event('command_result', command='act', nonce='n1', success=True, execution_pending=False,
          target_hovered=True, click_executed=True, resolved_as='button', interaction_type='other')
    event('screen_text', texts=['Owned you are in the north hall.'], screens=['rooms'])
    event('game_state', interactions=rows(2), awaited_screens=['rooms'], interaction_serial=2)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record['transaction_state'] == 'settled', record
    assert record['settled_by'] == 'interaction_successor'
