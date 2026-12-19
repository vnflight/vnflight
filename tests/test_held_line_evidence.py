"""A held line settles an act only on the shim's positive evidence.

Native interaction_safety (6.99.12, 7.4.11): with auto-advance off, the
fixture's tagged say lines end by a game timer, then a one-option menu is
auto-taken after its 2 s delay. The bridge settled on the first line
(held_line_successor) and returned before the auto-taken option. Also:
a {nw} line is no held line either.
"""
import time
import types

import pytest

from vnflight import handlers as h
from vnflight.action_surface import line_awaits_click
from vnflight.bridge import GameState

from test_shim_static import load_shim_functions

HELD = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False, pause_reason=None,
            line_awaits_click=True)
FLOWING = dict(HELD, line_awaits_click=False)
QUICK = [dict(id='_focus_list:History', display_label='History', screen='_focus_list',
              source='button', type='nav', index=1)]
MENU = [dict(id='_focus_list:Owned continue', display_label='Owned continue', screen='_focus_list',
             source='button', type='choice', index=2)]


def _game(monkeypatch):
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

    door = [dict(id='ask:Owned left', display_label='Owned left', screen='ask', source='button',
                 type='choice', index=1)]
    event('game_state', interactions=door, awaited_screens=['ask'], interaction_serial=1,
          playback_status=HELD)
    ok, error, _ = game.submit_command_with_ack(
        dict(name='act', nonce='n1', reset_generation=game.reset_generation, args=dict(target='Owned left')))
    assert ok, error
    assert game.consume_command()['nonce'] == 'n1'
    event('command_result', command='act', nonce='n1', success=True, execution_pending=True,
          resolved_as='choice', interaction_type='choice')
    event('command_result', command='act', nonce='n1', success=True, execution_pending=False,
          target_hovered=True, click_executed=True, resolved_as='choice', interaction_type='choice',
          click_render_pending=True)
    return game, event, now


def test_one_click_rule_needs_positive_evidence():
    assert line_awaits_click(HELD)
    assert not line_awaits_click(FLOWING)
    assert not line_awaits_click({k: v for k, v in HELD.items() if k != 'line_awaits_click'})
    assert not line_awaits_click(dict(HELD, auto_advance_requested=True))


def test_bridge_does_not_settle_on_a_nw_line(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned which way?')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=FLOWING)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record.get('settled_by') != 'held_line_successor'
    assert record['transaction_state'] != 'settled', record


def test_a_line_the_game_leaves_by_itself_was_not_held(monkeypatch):
    """The native ordering: a held-looking line, then a menu frame moving on."""
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned tagged line.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)
    now[0] += 0.3
    assert game.get_action_transaction('n1')['transaction_state'] == 'applied'
    event('narration', text='Owned prompt', menu_caption=True)
    # The sole option is auto-taken after its delay: no request id yet.
    event('game_state', interactions=MENU, interaction_serial=3, playback_status=FLOWING,
          _auto_advancing=True, choice_request_id=None)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record.get('settled_by') != 'held_line_successor'
    assert record['transaction_state'] == 'applied', record.get('settled_by')
    # A later line the game does wait on is the act's successor again.
    event('narration', text='Owned after the auto-taken option.')
    event('game_state', interactions=QUICK, interaction_serial=4, playback_status=HELD)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record['transaction_state'] == 'settled', record
    assert record['settled_by'] == 'held_line_successor'


def test_a_held_line_republished_on_its_own_interaction_still_settles(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned held line.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=FLOWING)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record['transaction_state'] == 'settled', record
    assert record['settled_by'] == 'held_line_successor'


def test_host_stops_only_on_a_line_that_waits_for_a_click():
    line = dict(text='[N] Owned which way?', playback_status=FLOWING)
    assert not h._story_tail_has_boundary(line)
    result = dict(ok=True, success=True, text='[N] Owned which way?', playback_status=FLOWING)
    h._mark_story_only_act_result_continues(result)
    assert result.get('story_continues')
    assert h._story_tail_has_boundary(dict(line, playback_status=HELD))


# Shim side: the engine's own SlowDone delay for the drawn segment.

class Timer(object):
    """The SDK Timer's attributes the shim reads (6.99.12 through 8.5)."""
    def __init__(self, repeat=False, started=True, next_event=1.0, function='Return', alternatives=()):
        # alternatives: the untaken If() branches the shim recorded at init.
        self.repeat, self.function, self.alternatives = repeat, function, tuple(alternatives)
        self.state = types.SimpleNamespace(started=started, next_event=next_event)


class Node(object):
    def __init__(self, *children):
        self.children = list(children)


class Transition(object):
    def __init__(self, new_widget, old_widget):
        self.new_widget, self.old_widget = new_widget, old_widget


class ShowIf(object):
    def __init__(self, condition, child):
        self.condition, self.child = condition, child


# A stand-in for the timer classifier, which has its own tests: the fake
# Timer's function names its outcome kind directly.
OUTCOMES = {'Return': 'return', 'Jump': 'jump', 'Function': 'game_defined',
            'Hide': 'nonreturning', 'SetVariable': 'nonreturning'}


def _shim(owner=None, interact_type='say', pause=None, root=None, skipping=None, real_children=False):
    context = object()
    if owner is not None:
        owner = dict(owner, context=context)
    renpy = types.SimpleNamespace(
        game=types.SimpleNamespace(context=lambda: context, interface=types.SimpleNamespace(trans_pause=False)),
        exports=types.SimpleNamespace(current_interact_type=lambda: interact_type),
        config=types.SimpleNamespace(skipping=skipping),
        store=types.SimpleNamespace(_dismiss_pause=True),
        display=types.SimpleNamespace(behavior=types.SimpleNamespace(Timer=Timer),
                                      transition=types.SimpleNamespace(Transition=Transition),
                                      layout=types.SimpleNamespace()))
    runtime = types.SimpleNamespace(say_owner=owner, timeline_serial=3,
                                    key_event_frame=(root, context, 3) if root is not None else None,
                                    pause_scopes=[dict(pause, context=context)] if pause else [])
    names = ['_vnf_line_awaits_click', '_vnf_presented_say', '_vnf_wrap_slow_done_init', '_vnf_drawn_game_timer',
             '_vnf_current_pause', '_vnf_pause_is_timed', '_vnf_pause_ends_by_itself']
    if real_children:
        names += ['_vnf_displayable_children', '_vnf_is_displayable', '_vnf_is_sequence']
    ns = load_shim_functions(*names, namespace=dict(renpy=renpy, _vnf_runtime=runtime))
    # The loader brings the real If()-aware classifier along; its leaves (one
    # action's outcome, the recorded If() alternatives) have their own tests,
    # and test_timer_classifier_agreement joins them with SDK actions.
    ns.update(_vnf_timer_part_outcome=lambda action, bind=False, writers=None: dict(
                  kind='nonreturning' if action is None else OUTCOMES[action]),
              _vnf_timer_alternatives=lambda timer: timer.alternatives,
              _vnf_internal_timer=lambda timer: getattr(timer, 'ours', False))
    if not real_children:
        ns.update(_vnf_displayable_children=lambda node: getattr(node, 'children', []))
    return ns, owner


LINE = dict(interactive=True, shown=False, advance=True, interaction_type=None)


class SlowDone699(object):
    def __init__(self, ctc, ctc_position, callback, interact, type, cb_args, delay):
        self.delay = delay


class SlowDone852(object):
    def __init__(self, ctc, ctc_position, callback, interact, type, cb_args, delay, ctc_kwargs, last_pause,
                 no_wait):
        self.delay, self.no_wait = delay, no_wait


def _drawn(*delays, cls=SlowDone852, advance=True, **shim):
    ns, owner = _shim(dict(LINE, advance=advance), **shim)
    original = cls.__dict__['__init__']
    cls.__init__ = ns['_vnf_wrap_slow_done_init'](original)
    try:
        for delay in delays:  # one SlowDone per segment, positional as display_say builds it
            owner['shown'] = False  # the "show" callback
            extra = (None, True, delay == 0) if cls is SlowDone852 else ()
            cls(None, 'nestled', [], True, 'say', {}, delay, *extra)
            owner['shown'] = True  # show_done
    finally:
        cls.__init__ = original
    return ns['_vnf_line_awaits_click']()


def test_shim_reports_a_segment_without_delay_as_waiting():
    assert _drawn(None) is True
    assert _drawn(None, cls=SlowDone699) is True


def test_shim_does_not_report_nw_or_timed_segments():
    assert _drawn(0) is False  # {nw}
    assert _drawn(1.5, cls=SlowDone699) is False  # {w=1.5}


def test_shim_follows_the_drawn_segment():
    assert _drawn(2.0, None) is True  # "{w=2}" then the final segment
    assert _drawn(None, 0) is False  # a later {nw} segment


def test_shim_does_not_report_a_line_the_player_cannot_click_on():
    assert _drawn(None, advance=False) is False


def test_shim_does_not_report_a_line_while_the_engine_skips():
    assert _drawn(None, skipping='slow') is False


def test_a_drawn_game_timer_ends_the_line_by_itself():
    assert _drawn(None, root=Node(Node(Timer(function='Function')))) is False  # a one-shot game callback
    assert _drawn(None, root=Node(Timer(started=False))) is False
    assert _drawn(None, root=Node(Timer(repeat=True, function='Jump'))) is False  # a countdown that jumps
    assert _drawn(None, root=Node(Timer(next_event=None))) is True  # spent


def test_a_countdown_tick_whose_if_alternative_jumps_ends_the_line():
    # The cookbook countdown: timer 1.0 repeat True
    #     action If(time > 0, SetVariable("time", time - 1), [Hide("countdown"), Jump("late")])
    countdown = Timer(repeat=True, function='SetVariable', alternatives=['Jump'])
    assert _drawn(None, root=Node(countdown)) is False
    # A taken game callback keeps its own schedule: a repeating one is
    # background polling, like the timed-choice hold reads it.
    assert _drawn(None, root=Node(Timer(repeat=True, function='Function', alternatives=['Return']))) is True


def test_cosmetic_timers_do_not_end_the_line():
    assert _drawn(None, root=Node(Timer(function='Hide'))) is True  # Notify's hide timer
    assert _drawn(None, root=Node(Timer(repeat=True, function='SetVariable'))) is True  # a HUD clock
    # A HUD tick whose If() alternative is cosmetic too stays cosmetic.
    assert _drawn(None, root=Node(Timer(repeat=True, function='SetVariable', alternatives=['Hide']))) is True
    assert _drawn(None, root=Node(Timer(function=None))) is True
    # Echoes' music quantizer: timer 1.0 repeat True action Function(_eot_hub_music_poll).
    assert _drawn(None, root=Node(Timer(repeat=True, function='Function'))) is True
    assert _drawn(None, root=Node(Timer(repeat=True, function=['Hide', 'Function']))) is True
    ours = Timer()
    ours.ours = True
    assert _drawn(None, root=Node(ours)) is True


def test_timer_walk_follows_the_engine_event_tree():
    # Real child walk: a hidden ShowIf and a transition's old snapshot are
    # not on the event tree; the transition's new widget is.
    assert _drawn(None, root=Node(ShowIf(False, Timer())), real_children=True) is True
    assert _drawn(None, root=Node(ShowIf(True, Timer())), real_children=True) is False
    assert _drawn(None, root=Transition(Node(), Node(Timer())), real_children=True) is True
    assert _drawn(None, root=Transition(Node(Timer()), Node()), real_children=True) is False


def test_shim_without_segment_evidence_reports_nothing():
    ns, _ = _shim(dict(LINE, shown=True))
    assert ns['_vnf_line_awaits_click']() is False


def test_shim_menu_frame_is_not_a_presented_line():
    ns, _ = _shim(dict(LINE, shown=True, segment_waits=True), interact_type='menu')
    assert ns['_vnf_line_awaits_click']() is False


# The pause wrapper's record shapes (vnflight.rpy _vnf_pause_wrapper).
PAUSE = dict(source='bare', hard=False, dismiss_pause=True, resolved_delay=None, paced_delay=None,
             predict=False)


def test_an_unbounded_bare_pause_waits_for_a_click():
    # pause_timeout disabled: nothing ends it but the player.
    assert _shim(interact_type='pause', pause=PAUSE)[0]['_vnf_line_awaits_click']() is True
    assert _shim(interact_type='pause', pause=PAUSE, root=Node(Timer()))[0]['_vnf_line_awaits_click']() is False


@pytest.mark.parametrize('pause', [
    dict(PAUSE, source='shim_limit', resolved_delay=5.0, paced_delay=5.0),  # our pause_timeout cap
    dict(PAUSE, source='external_instant', resolved_delay=0.0, paced_delay=0.0),
    dict(PAUSE, source='fast_forward', resolved_delay=0.0),
    dict(PAUSE, predict=True),  # 8.x renpy.pause(predict=True) ends after prediction
    dict(PAUSE, source='script', resolved_delay=2.0), dict(PAUSE, hard=True),
    dict(PAUSE, dismiss_pause=False)])
def test_a_pause_that_ends_by_itself_or_refuses_a_click_does_not(pause):
    assert _shim(interact_type='pause', pause=pause)[0]['_vnf_line_awaits_click']() is False


def test_a_pause_record_outside_a_pause_interaction_is_not_evidence():
    assert _shim(interact_type='say', pause=PAUSE)[0]['_vnf_line_awaits_click']() is False


# Bridge orderings.

def test_held_held_then_untimed_pause_settles_on_the_pause(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned first.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)
    event('narration', text='Owned second.')
    event('game_state', interactions=QUICK, interaction_serial=3, playback_status=HELD)
    event('game_state', interactions=QUICK, interaction_serial=4, playback_status=HELD)  # the pause
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert (record['transaction_state'], record['settled_by']) == ('settled', 'held_line_successor')
    assert record['settled_screen']['interaction_serial'] == 4


def test_a_held_frame_without_controls_settles_on_itself(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned first.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)
    event('narration', text='Owned before a bare pause.')
    event('game_state', interactions=[], interaction_serial=3, playback_status=HELD)  # 6.99 bare pause
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert (record['transaction_state'], record['settled_by']) == ('settled', 'held_line_successor')
    assert record['settled_screen']['interaction_serial'] == 3


def test_a_frame_without_controls_also_withdraws_a_held_line(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned tagged line.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)
    now[0] += 0.1
    event('game_state', interactions=[], interaction_serial=3, playback_status=FLOWING)
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert record.get('settled_by') != 'held_line_successor'
    assert record['transaction_state'] == 'applied', record.get('settled_by')


def test_an_untimed_pause_after_story_still_settles(monkeypatch):
    game, event, now = _game(monkeypatch)
    event('narration', text='Owned line before the pause.')
    event('game_state', interactions=QUICK, interaction_serial=2, playback_status=HELD)  # shim: pause waits
    now[0] += 2.0
    record = game.get_action_transaction('n1')
    assert (record['transaction_state'], record['settled_by']) == ('settled', 'held_line_successor')
