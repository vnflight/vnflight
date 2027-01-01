"""A game can draw picture buttons beside every line. Once listed, they do not end a wait."""
import json

import pytest

from scripted_game import call, running_bridge, virtual_clock, virtual_game  # noqa: F401
from vnflight.client_decisions import (
    SHOWN_CONTROLS_KEPT, _only_playback_shortcuts, shown_control_key, still_shown_controls)

AFM = dict(auto_advance_requested=True, mode='afm', native_afm_enabled=True,
           pause_reason=None, line_awaits_click=True)
ARROW = ('[image button, bottom right, x1199 y528]', 'Function')
BACK = ('[image button, bottom right, x1823 y940]', 'Rollback')


def draw(g, *specs, status=AFM, **frame):
    rows, buttons = [], []
    for index, (label, action) in enumerate(specs, 1):
        same = dict(id='_focus_list:' + label, screen='_focus_list', index=index, action_strs=[action],
                    category='other')
        rows.append(dict(same, display_label=label, source='button', type='other', disabled=False,
                         action_names=[action], binding_revision=g.serial))
        buttons.append(dict(same, label=label, actions=[action]))
    g.ev('screen_content', interactions=rows, buttons=buttons, screens=[])
    g.frame(rows, buttons, new=True, status=status, **frame)


def story(g, *lines, gap=9.0, buttons=(ARROW,)):
    """Long lines: each stays up well past the wait's quiet check."""
    for index, line in enumerate(lines):
        g.after(gap * (index + 1), lambda line=line: (g.ev('narration', text=line), draw(g, *buttons)))


def test_listed_picture_buttons_do_not_end_the_next_wait(virtual_game):
    g = virtual_game('beside')
    g.ev('narration', text='Line one.')
    draw(g, ARROW)
    first = call(g.ctx, 'wait', {'timeout': 60})[1]
    assert 'Line one.' in first and ARROW[0] in first
    story(g, 'Line two.', 'Line three.')
    g.after(27.0, lambda: g.menu('fork', ['Left', 'Right']))
    text = call(g.ctx, 'wait', {'timeout': 60})[1]
    assert 'Line two.' in text and 'Line three.' in text and '1: Left' in text, text


def test_a_new_button_beside_the_story_still_ends_the_wait(virtual_game):
    g = virtual_game('beside-new')
    g.ev('narration', text='Line one.')
    draw(g, ARROW)
    call(g.ctx, 'wait', {'timeout': 60})
    story(g, 'Line two.', 'Line three.', buttons=(ARROW, BACK))
    text = call(g.ctx, 'wait', {'timeout': 60})[1]
    assert 'Line two.' in text and BACK[0] in text and 'Line three.' not in text, text


DESK = ('[image button, middle center, x600 y400]', 'Function')


def test_a_listed_button_that_went_away_is_news_when_it_returns(virtual_game):
    g = virtual_game('beside-returns')
    g.ev('narration', text='Line one.')
    draw(g, ARROW, DESK)
    call(g.ctx, 'wait', {'timeout': 60})
    for at, line, buttons in ((9, 'Two.', (ARROW,)), (18, 'Three.', (ARROW,)), (27, 'Four.', (ARROW, DESK)),
                              (36, 'Five.', (ARROW,))):
        g.after(at, lambda line=line, buttons=buttons: (g.ev('narration', text=line), draw(g, *buttons)))
    text = call(g.ctx, 'wait', {'timeout': 100})[1]
    assert 'Three.' in text and 'Four.' in text and DESK[0] in text and 'Five.' not in text, text


@pytest.mark.parametrize('boundary', [('game_resumed', dict(reason='load')), ('game_resumed', dict(reason='rollback')),
                                      ('game_started', {})])
def test_listed_buttons_are_news_again_after_a_load_rewind_or_new_game(virtual_game, boundary):
    g = virtual_game('beside-boundary')
    g.ev('narration', text='Line one.')
    draw(g, ARROW, DESK)
    call(g.ctx, 'wait', {'timeout': 60})
    g.ev(boundary[0], **boundary[1])
    g.ev('narration', text='Back at line one.')
    draw(g, ARROW, DESK)
    g.after(9, lambda: (g.ev('narration', text='Past it.'), draw(g, ARROW)))
    text = call(g.ctx, 'wait', {'timeout': 60})[1]
    assert 'Back at line one.' in text and DESK[0] in text and 'Past it.' not in text, text


def test_buttons_an_act_reply_left_out_were_not_shown(virtual_game, monkeypatch):
    from vnflight import act_settle_handlers
    inn = ('Inn', 'Function')
    g = virtual_game('beside-withheld')
    g.ev('narration', text='Line one.')
    draw(g, ARROW)
    call(g.ctx, 'wait', {'timeout': 60})

    def click(g, command):
        g.ev('command_result', command='act', nonce=command['nonce'], success=True, resolved_as='button',
             click_executed=True, execution_pending=False, label='x')
        draw(g, ARROW, inn)
    g.script['act'] = click
    withhold = act_settle_handlers._withhold_act_decision_behind_unread_story

    def late_line(ctx, result, params):
        g.ev('narration', text='A late line.')
        draw(g, ARROW, inn)
        return withhold(ctx, result, params)
    monkeypatch.setattr(act_settle_handlers, '_withhold_act_decision_behind_unread_story', late_line)
    assert 'Inn' not in call(g.ctx, 'act', {'target': ARROW[0], 'timeout': 2})[1]
    g.after(9, lambda: (g.ev('narration', text='Inn gone.'), draw(g, ARROW)))
    text = call(g.ctx, 'wait', {'timeout': 60})[1]
    assert 'A late line.' in text and 'Inn' in text and 'Inn gone.' not in text, text


def test_an_empty_redraw_between_lines_forgets_nothing():
    key = shown_control_key(dict(id='a', screen='map', label='Inn', actions=['Function']))
    other = dict(id='b', screen='map')
    redraw = dict(interactions=[], playback_status=dict(AFM, line_awaits_click=False))
    assert still_shown_controls([key], redraw, []) == [key]
    assert still_shown_controls([key], dict(playback_status=AFM), []) == [key]
    assert still_shown_controls([key], dict(interactions=[dict(id='a', screen='map')]), []) == [key]
    assert still_shown_controls([key], dict(redraw, playback_status=AFM), []) == []
    assert still_shown_controls([key], dict(redraw, interactions=[other]), []) == []


@pytest.mark.parametrize('frame', [
    dict(status=dict(AFM, auto_advance_requested=False, native_afm_enabled=False)),
    dict(status=dict(AFM, pause_reason='choice')),
    dict(awaited_screens=['map']),
    dict(modal_screens=['map']),
    dict(timed_choice={'seconds': 4}),
    dict(main_menu=True),
])
def test_listed_buttons_count_again_once_the_game_waits(frame):
    button = dict(id='a', screen='map', label='Inn', actions=['Function'], category='other')
    shown = [shown_control_key(button)]
    screen = dict(buttons=[button])
    assert _only_playback_shortcuts(screen, dict(playback_status=AFM), shown)
    assert not _only_playback_shortcuts(screen, dict(playback_status=AFM))
    assert not _only_playback_shortcuts(screen, dict(dict(playback_status=frame.get('status', AFM)), **frame), shown)
    renamed = dict(screen, buttons=[dict(button, action_strs=['Function other'])])
    assert not _only_playback_shortcuts(renamed, dict(playback_status=AFM), shown)


def test_the_memory_is_bounded_and_survives_a_cli_save(virtual_game):
    client = virtual_game('beside-memory').client
    keys = [('hud', str(n), 'Button', 'Function') for n in range(SHOWN_CONTROLS_KEPT + 5)]
    client.remember_shown_controls(keys)
    client.remember_shown_controls([keys[10]])
    assert len(client._shown_controls) == SHOWN_CONTROLS_KEPT and client._shown_controls[-1] == keys[10]
    saved = json.loads(json.dumps(client._shown_controls))
    client._shown_controls = []
    client.remember_shown_controls(saved)
    assert client._shown_controls[-1] == keys[10]
