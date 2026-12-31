"""Timed decisions preserve the actual TimerState contract of each supported SDK."""
import ast
import os
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_shim_static import load_shim_functions


SDK_ROOT = Path(os.environ.get('VNFLIGHT_SDK_ROOT', Path(__file__).resolve().parents[2]))
ENGINES = ('6.99.4', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2')


def native_timer(version, *, repeat=False, delay=3.0):
    # These are the SDK's Timer/TimerState classes (pinned excerpt), not a
    # rewritten timer model.
    code = sdk_fact(version, 'display/behavior.py:timer_classes')
    timeouts, fired = [], []
    class Base:
        def __init__(self, **kwargs): pass
        def render(self, *args): return None
    renpy = NS(python=NS(RevertableObject=Base, AlwaysRollback=Base),
        display=NS(layout=NS(Null=Base), core=NS(TIMEEVENT=7)),
        config=NS(modal_blocks_timer=False), game=NS(interface=NS(timeout=timeouts.append)))
    env = dict(renpy=renpy, run=lambda action, *args, **kwargs: action(*args, **kwargs))
    exec(compile(ast.parse(code), version + ' Timer', 'exec'), env)
    renpy.run = env['run']
    timer = env['Timer'](delay, action=lambda: fired.append('native action'), repeat=repeat)
    event = NS(type=7, modal=False)
    clock = {}
    step = load_shim_functions('_vnf_timer_clock')['_vnf_timer_clock']
    def tick(st, held):
        if step(timer.state, timer.delay, st, held, clock):
            return None
        return timer.event(event, 0, 0, st)
    return NS(timer=timer, tick=tick, clock=clock, timeouts=timeouts, fired=fired, renpy=renpy,
              types=env, event=event, step=step)


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('render_first', [False, True])
def test_holding_preserves_native_remaining_time_and_fires_only_after_release(engine, render_first):
    p = native_timer(engine)
    if render_first:
        p.timer.render(800, 600, 0, 0)
    p.tick(0, False)
    p.tick(1, True)
    for st in (1.1, 2, 20, 70):
        p.tick(st, True)
    assert p.fired == []
    p.tick(75, False)
    p.tick(76.99, False)
    assert p.fired == []
    p.tick(77, False)
    assert p.fired == ['native action']
    p.tick(100, True)
    p.tick(1000, False)
    assert p.fired == ['native action']  # A spent one-shot is never resurrected.


@pytest.mark.parametrize('engine', ENGINES)
def test_hold_before_first_event_and_native_repeat_schedule(engine):
    p = native_timer(engine, repeat=True, delay=.25)
    p.tick(0, True)
    p.tick(5, True)
    assert p.fired == []
    p.tick(5, False)
    p.tick(5.25, False)
    p.tick(5.5, False)
    assert len(p.fired) == 2
    p.tick(5.6, True)
    p.tick(20, True)
    p.tick(20, False)
    p.tick(20.14, False)
    assert len(p.fired) == 2
    p.tick(20.16, False)
    assert len(p.fired) == 3


@pytest.mark.parametrize('engine', ENGINES)
def test_native_state_replacement_and_external_writes_win(engine):
    p = native_timer(engine)
    p.tick(0, True)
    p.tick(5, True)
    old_state = p.timer.state
    p.timer = p.types['Timer'](3, action=lambda: p.fired.append('replacement'), replaces=p.timer)
    assert p.timer.state is old_state
    # The SDK transfers TimerState on screen re-evaluation. Keep the hold on
    # that state, not on the newly allocated displayable.
    assert p.step(p.timer.state, 3, 8, True, p.clock)
    assert p.timer.state.next_event == 11
    p.timer.state.next_event = 30  # Game explicitly rescheduled the timer.
    assert p.step(p.timer.state, 3, 10, True, p.clock)
    assert p.clock['remaining'] == 20
    assert not p.step(p.timer.state, 3, 40, False, p.clock)
    p.timer.event(p.event, 0, 0, 59.9)
    assert not p.fired
    p.timer.event(p.event, 0, 0, 60)
    assert p.fired == ['replacement']


@pytest.mark.parametrize('engine', ENGINES)
def test_never_held_timers_keep_native_initialization_and_errors(engine):
    p = native_timer(engine)
    assert not p.step(p.timer.state, 3, 0, False, p.clock)
    assert not p.timer.state.started and p.timer.state.next_event is None
    def broken(): raise ValueError('native game timer failed')
    p.timer.function = broken
    p.tick(0, False)
    with pytest.raises(ValueError, match='native game timer failed'):
        p.tick(3, False)


def decision_timer(engine, mode='hold', kind='menu'):
    p = native_timer(engine)
    context = object()
    p.renpy.game.context = lambda: context
    runtime = NS(timeline_serial=1, timer_clocks=None,
                 rewind_interact_scope=dict(kind=kind, context=context))
    player = NS(enabled=True, timed_choices=mode)
    events, faults = [], []
    ns = load_shim_functions('_vnf_wrap_timer_event', '_vnf_wrap_timer_render', '_vnf_autoskip_ready', namespace={
        'renpy': p.renpy, '_vnf_runtime': runtime, 'vnf_player': player,
        '_vnf_uuid_module': uuid, '_vnf_client': NS(push_event=events.append),
        '_vnf_log': faults.append})
    owners = dict(menu=kind == 'menu', called_screen=kind == 'screen', input_screen=kind == 'input',
                  request=None, confirmation_screen=False)
    ns['_vnf_interaction_owner'] = lambda: owners
    ns['_vnf_timer_descriptions'] = {}
    runtime.key_event_frame = (p.timer, context, runtime.timeline_serial)
    event = ns['_vnf_wrap_timer_event'](type(p.timer).event)
    render = ns['_vnf_wrap_timer_render'](type(p.timer).render)
    return NS(p=p, ns=ns, runtime=runtime, player=player, context=context, owners=owners,
        events=events, faults=faults, render=lambda st: render(p.timer, 800, 600, st, st),
        tick=lambda st: event(p.timer, p.event, 0, 0, st))


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('kind', ['menu', 'screen', 'input'])
def test_native_decision_holds_but_its_release_runs_the_real_timer(engine, kind):
    q = decision_timer(engine, kind=kind)
    q.render(0)
    q.tick(0)
    q.tick(20)
    assert not q.p.fired and not q.faults
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata['held'] and metadata['remaining'] == 3
    row, = q.ns['_vnf_timed_rows']()
    again, = q.ns['_vnf_timed_rows']()
    assert row['_native_locator'] is again['_native_locator']
    locator = row['_native_locator']
    assert q.ns['_vnf_locator_reachable'](locator, ([], []))
    q.runtime._vnf_pending_click = dict(native_locator=locator)
    owner, widget, proof = [], [], []
    action = q.ns['_vnf_live_button_action'](row['_action_obj'], row['screen'], locator,
        screen_owner=owner, live_widget=widget, binding_assessment=proof)
    assert action is row['_action_obj'] and proof == ['matched'] and owner == [None]
    action()
    assert q.ns['_vnf_timed_metadata']()['released'] is True
    assert not q.ns['_vnf_timed_rows']()
    assert not q.ns['_vnf_locator_reachable'](locator, ([], []))
    q.tick(25)
    q.tick(27.9)
    assert not q.p.fired
    q.p.timer.function = lambda: 'native timeout value'
    assert q.tick(28) == 'native timeout value'
    assert q.events[0]['type'] == 'timed_choice_elapsed' and q.events[0]['released'] is True
    q.tick(100)
    assert len(q.events) == 1 and not q.faults


def screen_timer(engine, mode):
    from types import SimpleNamespace
    q = decision_timer(engine, mode=mode, kind='screen')
    q.ns['renpy'].store = SimpleNamespace()
    return q


def screen_row(name, **changes):
    action = type(name, (), {})()
    return dict(dict(label=name, screen='puzzle', source='button', actions=[name], _action_obj=action), **changes)


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('mode', ['auto', 'hold'])
def test_a_timer_with_nothing_else_to_pick_runs_by_itself(engine, mode):
    q = screen_timer(engine, mode)
    q.p.timer.function = lambda: 'native timeout value'
    q.render(0)
    q.tick(0)
    q.tick(20)
    timed = q.ns['_vnf_timed_scope']()
    release, = q.ns['_vnf_timed_rows']()
    assert not q.events
    # The quick menu, found on its own screen or through the focus list.
    chrome = [release, screen_row('Rollback', screen='_focus_list'), screen_row('Skip', screen='_focus_list'),
              screen_row('ShowMenu', screen='quick_menu'), screen_row('Rollback', disabled=True, is_disabled=True)]
    bars = dict(_input_controls=[dict(kind='key'), dict(kind='bar', destination='volume')])
    q.ns['_vnf_timed_idle'](timed, chrome, [bars])
    assert q.ns['_vnf_timed_metadata']() is None and not q.ns['_vnf_timed_rows']()
    assert q.ns['_vnf_timed_metadata'](idle=True)['id'] == timed['id']
    q.tick(21)  # The clock runs again, with the time it had left.
    q.tick(22)
    # A control that comes later makes it a decision, with the time left then.
    q.ns['_vnf_timed_idle'](timed, chrome + [screen_row('Function')], [bars])
    q.tick(23)
    q.tick(60)
    assert q.ns['_vnf_timed_metadata']()['held'] and q.ns['_vnf_timed_rows']() and not q.events
    q.ns['_vnf_timed_idle'](timed, chrome, [bars])
    q.tick(61)
    assert q.tick(64) == 'native timeout value'
    assert not q.events and not q.faults  # Nothing was asked, so nothing expired.


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('replaces', [False, True], ids=['new state', 'same state'])
def test_the_next_timer_of_the_same_interaction_is_held_until_its_screen_is_read(engine, replaces):
    from sdk_action_bindings import install
    # A pause screen is replaced by a decision inside one ui.interact.
    q = screen_timer(engine, 'auto')
    sdk = install(q.ns, sdk_fixture(engine))
    q.p.timer.function = sdk.Return('pause')
    q.p.types['run'] = lambda action, *a, **k: q.p.fired.append(action.value)
    q.render(0)
    q.tick(0)
    q.ns['_vnf_timed_metadata'](idle=True)
    q.ns['_vnf_timed_idle'](q.ns['_vnf_timed_scope'](), [], [{}])
    q.tick(1)
    q.p.timer = q.p.types['Timer'](3, action=sdk.Return('decision'), replaces=q.p.timer if replaces else None)
    q.runtime.key_event_frame = (q.p.timer, q.context, q.runtime.timeline_serial)
    q.render(2)
    q.tick(2)
    q.tick(30)
    assert not q.p.fired and q.ns['_vnf_timed_metadata']()['held'] and not q.faults


@pytest.mark.parametrize('actions, screens', [
    (None, [{}]),  # A menu, whatever it draws.
    ([screen_row('Return')], [{}]),
    ([screen_row('Return', disabled=True, is_disabled=True)], [{}]),
    ([screen_row('none', _action_obj=None, is_disabled=True)], [{}]),
    ([dict(label='Adapter row', source='button', screen='mod', actions=[])], [{}]),
    ([screen_row('KeyBinding', _category='keys')], [{}]),
    ([], [dict(_other_interactive=True)]),
    ([], [dict(_input_widgets=[((), object())])]),
    ([], [dict(_input_controls=[dict(kind='bar')])]),
], ids=['menu', 'button', 'disabled button', 'button without action', 'adapter row', 'screen key',
        'unread control', 'input', 'slider'])
def test_anything_to_pick_keeps_the_timer_held(actions, screens):
    q = screen_timer('8.5.2', 'auto')
    q.p.timer.function = lambda: q.p.fired.append('native action')
    q.render(0)
    q.tick(0)
    q.ns['_vnf_timed_idle'](q.ns['_vnf_timed_scope'](), actions, screens)
    q.tick(20)
    assert q.ns['_vnf_timed_rows']() and not q.p.fired and not q.faults


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_a_released_timer_reports_the_time_left_now(engine, monkeypatch):
    # After "Let the time run out", state() must not keep the remaining
    # time measured at release, since the running timer is not observed again
    # until it is due and the remaining time is outside the state signature.
    import time
    from vnflight.format import build_state_data, format_state_text
    now = [1000.0]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    q = decision_timer(engine)
    q.render(0)
    q.tick(0)
    q.tick(1)
    held = q.ns['_vnf_timed_metadata']()
    assert held['held'] and held['remaining'] == 3 and 'running_until' not in held
    now[0] += 30  # Held time does not count down.
    assert q.ns['_vnf_timed_metadata']()['remaining'] == 3
    row, = q.ns['_vnf_timed_rows']()
    row['_action_obj']()
    q.tick(1.5)  # The release event: the native clock runs from here.
    now[0] += 2.0
    released = q.ns['_vnf_timed_metadata']()
    assert released['released'] and not released['held']
    assert released['remaining'] == 1.0 and released['running_until'] == 1033.0
    now[0] += 0.5  # The host renders a sample the game published earlier.
    shown = format_state_text(build_state_data(dict(status='running',
        game_state=dict(timed_choice=released, interactions=[]))))
    assert shown['timed_choice']['remaining'] == 0.5 and 'running_until' not in shown['timed_choice']
    # The fixture's timer runs an unreadable callback, so no deadline is claimed.
    assert 'is running with about 0.5 seconds left; what it does is not known' in shown['pacing_guidance']
    assert not q.p.fired and not q.faults


@pytest.mark.parametrize('kind,mode,queries', [
    ('menu', 'hold', 0), ('screen', 'hold', 0), ('input', 'hold', 0),  # the scope kind answers
    ('say', 'hold', 1),  # only the owner can tell a decision screen over dialogue
])
def test_timer_events_query_the_interaction_owner_only_when_needed(kind, mode, queries):
    # Every timer event and render once snapshotted every
    # screen through the owner query, even where the scope kind already decides.
    q = decision_timer('8.5.2', mode, kind)
    calls = []
    owners = q.owners
    q.ns['_vnf_interaction_owner'] = lambda: calls.append(1) or owners
    q.render(0)
    del calls[:]
    q.tick(1)
    assert len(calls) == queries


def test_a_timer_that_cannot_end_the_decision_never_queries_the_owner():
    q = decision_timer('8.5.2', 'auto', 'say')
    calls = []
    owners = q.owners
    q.ns['_vnf_interaction_owner'] = lambda: calls.append(1) or owners
    q.p.timer.function = lambda: None  # a clock tick, not a Jump/Return
    q.p.timer.repeat = True
    q.render(0)
    q.tick(1)  # renders and events before it is due: no query at all
    assert calls == []


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('kind,mode', [('say', 'hold'), ('pause', 'hold'), ('menu', 'real_time')])
def test_plain_dialogue_and_real_time_keep_native_timers(engine, kind, mode):
    q = decision_timer(engine, mode, kind)
    q.render(0)
    q.tick(0)
    q.tick(3)
    assert q.p.fired == ['native action'] and not q.faults
    assert not q.ns['_vnf_timed_rows']()


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('kind', ['game_defined', 'nonreturning', 'jump', 'call', 'return'])
def test_auto_mode_holds_only_timers_that_can_end_the_decision(engine, kind):
    from sdk_action_bindings import install
    q = decision_timer(engine, mode='auto')
    sdk = install(q.ns, sdk_fixture(engine))
    fired = q.p.fired
    if kind in ('jump', 'call', 'return'):
        # Exact SDK classes; a held action is never called.
        name = {'jump': 'Jump', 'call': 'Call', 'return': 'Return'}[kind]
        q.p.timer.function = (getattr(sdk, name)('owned_timeout') if hasattr(sdk, name)
                              else sdk.Jump('owned_timeout'))  # No native Call in the SDK6 fixture.
    else:
        # A game class only sharing an SDK name grants nothing; repeating, it
        # is a game poll (a clock, a music quantizer).
        name = {'game_defined': 'Function', 'nonreturning': 'SetVariable'}[kind]
        q.p.timer.function = type(name, (), {'__call__': lambda self: fired.append('native action')})()
        q.p.timer.repeat = True
    q.render(0)
    q.tick(0)
    q.tick(3)
    if kind in ('jump', 'call', 'return'):
        assert not q.p.fired and not q.faults
        metadata = q.ns['_vnf_timed_metadata']()
        assert metadata['held'] and metadata['mode'] == 'auto'
        row, = q.ns['_vnf_timed_rows']()
        assert row['label'] == 'Let the time run out'
    else:
        # Clocks, animations and game callbacks run on the game's schedule.
        assert q.p.fired == ['native action'] and not q.faults
        assert q.ns['_vnf_timed_metadata']() is None
        assert not q.ns['_vnf_timed_rows']()


def countdown_functions():
    """Repeating timer callbacks a game writes, with what may end the screen."""
    source = '''
def leave():
    renpy.jump("lost")
def progress():
    global left
    left -= 1
    if left <= 0:
        renpy.jump("lost")
def progress_through_a_helper():
    if left <= 0:
        leave()
def progress_in_a_nested_function():
    def end():
        renpy.end_interaction(True)
    if left <= 0:
        end()
def quantize_music():
    renpy.music.set_volume(0.5)
    renpy.restart_interaction()
def notify_server():
    client.call("tick")
def recursive():
    return recursive()
class Clock:
    def tick(self):
        if self.left <= 0:
            renpy.call("lost")
class Puzzle:
    def tick(self):
        if self.left <= 0:
            self.lose()
    def lose(self):
        pass
class Oven(Puzzle):
    def lose(self):
        renpy.jump("lost")
bound = Clock().tick
bound_helper = Oven().tick
bound_harmless = Puzzle().tick
class HUD:
    def __getattr__(self, name):
        raise SystemError("a game hook ran for " + name)
    def call(self, message):
        pass
    def update(self):
        pass
    def __call__(self):
        pass
hud, oven = HUD(), Oven()
def update():
    renpy.jump("lost")
def redraw_hud():
    hud.call("update")
    renpy.restart_interaction()
def namesake():
    hud.update()
def progress_through_an_object():
    oven.tick()
def progress_by_action():
    renpy.run(Jump("lost"))
def progress_through_a_bound_name():
    bound_helper()
def progress_by_import():
    import renpy
    renpy.jump("lost")
def progress_by_imported_name():
    from renpy import jump
    jump("lost")
def redraw_by_import():
    import renpy
    renpy.restart_interaction()
'''
    env = dict(left=9)
    exec(compile(source, 'owned-countdown', 'exec'), env)
    return env


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('name, holds', [
    ('progress', True), ('progress_through_a_helper', True), ('progress_in_a_nested_function', True),
    ('bound', True), ('bound_harmless', False), ('bound_helper', True), ('hud', False), ('redraw_hud', False),
    ('namesake', False), ('progress_through_an_object', True), ('progress_by_action', True),
    ('progress_through_a_bound_name', True), ('progress_by_import', True), ('progress_by_imported_name', True),
    ('redraw_by_import', False), ('quantize_music', False), ('notify_server', False), ('recursive', False)])
def test_auto_mode_holds_a_repeating_function_whose_code_can_leave_the_screen(engine, name, holds):
    # A puzzle keeps its clock in its own function: nothing is run to read it.
    from sdk_action_bindings import install
    q = decision_timer(engine, mode='auto', kind='screen')
    sdk = install(q.ns, sdk_fixture(engine))
    env = countdown_functions()
    q.p.timer.function, q.p.timer.repeat = sdk.Function(env[name]), True
    q.p.types['run'] = lambda action, *a, **k: q.p.fired.append(name)
    q.render(0)
    q.tick(0)
    q.tick(3)
    assert env['left'] == 9 and not q.faults
    if holds:
        assert not q.p.fired and q.ns['_vnf_timed_metadata']()['held']
        assert q.ns['_vnf_timed_metadata']()['outcomes'] == [{'kind': 'game_defined'}]
    else:
        assert q.p.fired and q.ns['_vnf_timed_metadata']() is None
    # A line under the same timer still waits for its click.
    assert not q.ns['_vnf_timer_may_end'](q.p.timer)


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('shape', ['function', 'setter and check', 'if branch'])
def test_one_release_lets_a_whole_game_countdown_run_out(engine, shape):
    q, sdk, store = sdk_run_timer(engine)
    q.player.timed_choices = 'auto'
    choose = q.ns['_vnf_wrap_if'](sdk_if(engine))
    jumps, env = [], dict(renpy=sdk.renpy, store=store)
    sdk.renpy.jump = jumps.append
    exec('''
def check():
    if store.time <= 0: renpy.jump("lost")
def lose():
    renpy.jump("lost")
def tick():
    store.time -= 1
    check()
''', env)
    exec(compile(sdk_fact(engine, 'display/behavior.py:run'), 'run', 'exec'), q.p.types)
    q.p.renpy.run = q.p.types['run']
    store.time = 3
    def action():
        if shape == 'function':
            return sdk.Function(env['tick'])
        lower = sdk.SetVariable('time', store.time - 1)
        if shape == 'setter and check':
            return [lower, sdk.Function(env['check'])]
        return choose(store.time > 0, lower, sdk.Function(env['lose']))
    def draw(at, old=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(timer, 1.0, action=action(), repeat=True, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(at)
        q.tick(at)
        return timer
    timer = draw(0)
    for at in (2, 4, 6):  # Held from the first tick.
        q.tick(at)
        timer = draw(at, timer)
    assert store.time == 3 and q.ns['_vnf_timed_metadata']()['held']
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    for step in range(12):
        if jumps:
            break
        at = 6 + .55 * step
        q.tick(at)
        timer = draw(at + .01, timer)
        shown = q.ns['_vnf_timed_metadata']()
        assert jumps or not shown or not shown['held']  # Never offered a second time.
    assert jumps == ['lost'] and not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('mode', ['auto', 'hold'])
@pytest.mark.parametrize('redraw', [False, True], ids=['event first', 'redraw first'])
def test_another_countdown_on_the_same_clock_is_held_again(engine, mode, redraw):
    q, sdk, store = sdk_run_timer(engine)
    q.player.timed_choices = mode
    choose = q.ns['_vnf_wrap_if'](sdk_if(engine))
    env = dict(renpy=sdk.renpy, store=store)
    exec('def check():\n    if store.time <= 0: renpy.jump("lost")\ndef lose():\n    renpy.jump("lost")\n', env)
    exec(compile(sdk_fact(engine, 'display/behavior.py:run'), 'run', 'exec'), q.p.types)
    q.p.renpy.run = q.p.types['run']
    store.time = 3
    cls = type(q.p.timer)
    def draw(action, old=None):
        timer = q.p.timer = cls.__new__(cls)
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(timer, 1.0, action=action, repeat=True, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        return timer
    timer = draw([sdk.SetVariable('time', 2), sdk.Function(env['check'])])
    q.render(0)
    q.tick(0)
    assert q.ns['_vnf_timed_metadata']()['held']
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(1)
    q.tick(2.1)
    assert store.time == 2
    draw(choose(True, sdk.SetVariable('time', 1), sdk.Function(env['lose'])), timer)
    if redraw:
        q.render(2.2)
    q.tick(4)
    q.tick(9)
    assert store.time == 2 and q.ns['_vnf_timed_metadata']()['held'] and not q.faults


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_auto_mode_holds_a_one_shot_unreadable_game_action(engine):
    # The cautious reading the held line shares (_vnf_timer_may_end): a
    # one-shot game callback may be the menu's timeout.
    q = decision_timer(engine, mode='auto')
    q.p.timer.function = lambda: q.p.fired.append('native action')
    q.render(0)
    q.tick(0)
    q.tick(3)
    assert not q.p.fired and not q.faults
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata['held'] and metadata['outcomes'] == [{'kind': 'game_defined'}]


def sdk_display_actions(q, sdk, engine):
    """The SDK's own Notify/ToggleScreen/With/audio action classes, unchanged,
    installed in the store before the shim captures its exact types."""
    env = dict(vars(sdk), basestring=str)  # The 7.x audio actions are Python 2 source.
    found = {}
    for path in ('00action_other.rpy', '00action_control.rpy', '00action_audio.rpy'):
        key = 'common/' + path + ':display_actions'
        for name, source in sdk_fact(engine, key).items():
            exec(compile(source, '{} {} {}'.format(engine, key, name), 'exec'), env)
            found[name] = env[name]
            setattr(q.ns['renpy'].store, name, env[name])
    q.ns['_vnf_runtime'].action_binding_types = q.ns['_vnf_capture_sdk_action_types']()
    return found


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_a_one_shot_sdk_popup_timer_runs_on_the_game_schedule(engine):
    # timer 2.0 action Notify("Hurry!") during a decision is an SDK popup,
    # not an unreadable game callback: it is never held as a timed choice.
    from sdk_action_bindings import install
    q = decision_timer(engine, mode='auto')
    sdk = install(q.ns, sdk_fixture(engine))
    actions = sdk_display_actions(q, sdk, engine)
    assert 'Notify' in actions and 'With' in actions
    built = dict(Notify=lambda cls: cls('Hurry!'), ToggleScreen=lambda cls: cls('hint'),
                 With=lambda cls: cls(None), SetMute=lambda cls: cls('music', True))
    for name, cls in actions.items():
        timer = q.p.timer  # The SDK's one-shot Timer.
        timer.function = built[name](cls)
        assert q.ns['_vnf_timer_outcome'](timer.function) == dict(kind='nonreturning'), name
        assert not q.ns['_vnf_timer_may_end'](timer), name
    # A game class that only shares the name still counts as a game callback.
    impostor = type('Notify', (), {'__call__': lambda self: None})()
    assert q.ns['_vnf_timer_outcome'](impostor) == dict(kind='game_defined')
    q.p.timer.function = actions['Notify']('Hurry!')
    q.p.types['run'] = lambda action, *a, **k: q.p.fired.append('notify')
    q.render(0)
    q.tick(0)
    q.tick(5)
    assert q.ns['_vnf_timed_metadata']() is None and q.p.fired == ['notify']


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_an_unreadable_held_timer_is_not_published_as_the_decisions_deadline(engine):
    # A popup that hides itself with timer 4.0 action Function(hide_popup) is
    # held on a menu (it may end it), but nothing says the menu has a deadline.
    from vnflight.format import build_state_data, format_state_text
    q = decision_timer(engine, mode='auto')
    q.p.timer.function = lambda: q.p.fired.append('hide popup')
    q.render(0)
    q.tick(0)
    q.tick(1)
    timed = q.ns['_vnf_timed_metadata']()
    assert timed['held'] and timed['outcomes'] == [{'kind': 'game_defined'}]
    row, = q.ns['_vnf_timed_rows']()
    assert 'countdown' not in row['annotation']
    shown = format_state_text(build_state_data(dict(status='running',
        game_state=dict(timed_choice=timed, interactions=[]))))
    guidance = shown['pacing_guidance']
    assert 'This decision has' not in guidance and 'remaining' not in guidance
    assert guidance.startswith('A game timer on this screen is paused with about 3.0 seconds left while you decide')
    assert "'Let the time run out'" in guidance
    # A readable ending is still the decision's deadline.
    readable = dict(timed, outcomes=[{'kind': 'jump', 'target': 'late'}])
    shown = format_state_text(build_state_data(dict(status='running',
        game_state=dict(timed_choice=readable, interactions=[]))))
    assert shown['pacing_guidance'].startswith('This decision has about 3.0 seconds remaining. Timers are held')


@pytest.mark.parametrize('layer', ['screens', 'hud_top', 'hud_bottom'])
def test_an_exempt_screen_on_a_top_or_bottom_layer_keeps_its_timer_cosmetic(layer):
    # An exempt HUD declared on screens but shown on a top or bottom layer was
    # missed by the exemption lookup, held, and offered as a release control.
    q = decision_timer('8.5.2', mode='hold')
    root = NS(children=[q.p.timer])
    q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)
    q.p.renpy.config.layers = ['master', 'screens']
    q.p.renpy.config.top_layers = ['hud_top']
    q.p.renpy.config.bottom_layers = ['hud_bottom']
    layers = {layer: {'hud_clock': root}}
    scenes = NS(get_displayable_by_tag=lambda key, tag: layers.get(key, {}).get(tag),
                get_displayable_by_name=lambda key, name: layers.get(key, {}).get(name[0]))
    def get_screen(name, layer=None, tag_only=False):
        # renpy.get_screen (8.5.2): without a layer it looks only on the
        # screen's declared layer, by tag and then by name.
        layer = 'screens' if layer is None else layer
        names = (name,) if isinstance(name, str) else name
        for tag in names:
            if scenes.get_displayable_by_tag(layer, tag) is not None:
                return scenes.get_displayable_by_tag(layer, tag)
        for tag in () if tag_only else names:
            if scenes.get_displayable_by_name(layer, (tag,)) is not None:
                return scenes.get_displayable_by_name(layer, (tag,))
        return None
    q.p.renpy.exports = NS(scene_lists=lambda: scenes, get_screen=get_screen)
    q.ns['_vnf_timer_exempt_screens'] = {'hud_clock': 'cosmetic'}
    q.render(0)
    q.tick(0)
    q.tick(4)
    assert q.p.fired == ['native action'] and not q.ns['_vnf_timed_rows']() and not q.faults


def test_auto_is_the_default_timer_policy():
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding='utf-8')
    assert 'self.timed_choices = "auto"' in source
    assert '"timed_choices": ("enum", ("auto", "hold", "real_time"), None, True)' in source


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('inside', [True, False])
def test_adapter_exempt_screen_timer_runs_natively_and_publishes_no_countdown(engine, inside):
    q = decision_timer(engine)
    screen = NS(children=[NS(children=[q.p.timer] if inside else [])])
    q.p.renpy.exports = NS(get_screen=lambda tag, layer=None: screen if tag == 'clock' else None)
    q.ns['_vnf_displayable_children'] = lambda node: list(getattr(node, 'children', ()))
    q.ns['_vnf_timer_exempt_screens'] = {'clock': 'sidebar clock'}
    q.render(0)
    q.tick(0)
    q.tick(3)
    if inside:
        # Never held, never a countdown row, never a release control.
        assert q.p.fired == ['native action'] and not q.faults
        assert q.ns['_vnf_timed_metadata']() is None
        assert not q.ns['_vnf_timed_rows']()
    else:
        assert not q.p.fired and not q.faults
        assert q.ns['_vnf_timed_metadata']()['held']
        assert len(q.ns['_vnf_timed_rows']()) == 1


@pytest.mark.parametrize('engine', ENGINES)
def test_own_command_timer_keeps_running_while_a_decision_is_held(engine):
    q = decision_timer(engine)
    class Function:
        def __init__(self, callback): self.callable = callback
        def __call__(self): return self.callable()
    callback = lambda: q.p.fired.append('command delivered')
    q.ns['_vnf_execute_pending_command'] = callback
    q.p.timer.function = Function(callback)
    q.render(0)
    q.tick(0)
    q.tick(3)
    assert q.p.fired == ['command delivered']
    assert q.ns['_vnf_timed_metadata']() is None and not q.faults


def test_late_release_cannot_affect_a_new_context_timeline_or_interaction():
    q = decision_timer('8.5.2')
    q.render(0)
    row, = q.ns['_vnf_timed_rows']()
    previous = q.runtime.rewind_interact_scope
    q.runtime.rewind_interact_scope = dict(kind='menu', context=object())
    assert q.ns['_vnf_live_button_action'](row['_action_obj'], row['screen'], row['_native_locator']) is None
    q.runtime.rewind_interact_scope = dict(kind='menu', context=q.context)
    assert q.ns['_vnf_live_button_action'](row['_action_obj'], row['screen'], row['_native_locator']) is None
    q.runtime.rewind_interact_scope = previous
    q.runtime.timeline_serial += 1
    assert q.ns['_vnf_live_button_action'](row['_action_obj'], row['screen'], row['_native_locator']) is None
    assert not q.p.fired


@pytest.mark.parametrize('engine', ENGINES)
def test_leaving_decision_or_disabling_releases_ambient_timer_remaining_time(engine):
    q = decision_timer(engine)
    q.render(0)
    q.tick(20)
    q.player.enabled = False
    q.tick(30)
    q.tick(32.9)
    assert not q.p.fired
    q.tick(33)
    assert q.p.fired == ['native action'] and not q.faults


def test_expiration_marker_does_not_swallow_native_action_errors():
    q = decision_timer('8.5.2', mode='real_time')
    class NativeExit(BaseException): pass
    q.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeExit,)
    def exit_game(): raise NativeExit()
    q.p.timer.function = exit_game
    q.render(0)
    with pytest.raises(NativeExit): q.tick(3)
    assert q.events[0]['type'] == 'timed_choice_elapsed' and not q.events[0]['released']
    q = decision_timer('6.99.4', mode='real_time')
    def broken_game(): raise ValueError('game timer failed')
    q.p.timer.function = broken_game
    q.render(0)
    q.tick(0)
    with pytest.raises(ValueError, match='game timer failed'): q.tick(3)
    assert not q.events and not q.faults


def test_release_control_crosses_bridge_surface_and_native_executor():
    from test_native_focus_actions import focus_setup
    from vnflight.format import build_state_data, format_state_text
    p = focus_setup()
    ns, runtime, renpy = p.ns, p.ns['_vnf_runtime'], p.ns['renpy']
    ns['_vnf_uuid_module'] = uuid
    ns['vnf_player'].timed_choices = 'hold'
    renpy.game.interface = NS(timeout=lambda delay: None)
    runtime.rewind_interact_scope = dict(kind='menu', context=renpy.game.context())
    ns['_vnf_interaction_owner'] = lambda: dict(menu=True, called_screen=False,
        input_screen=False, request='choice', confirmation_screen=False)
    timer = native_timer('8.5.2').timer
    runtime.key_event_frame = (timer, renpy.game.context(), runtime.timeline_serial)
    assert ns['_vnf_timer_observe'](timer, 0)
    rows = ns['_vnf_timed_rows']()
    ns['_vnf_push_game_state'](dict(texts=['Timed question'], choices=[], value_map={}, buttons=rows),
        [], [], inventory_stats=([], {}, p.e.p.env['now']))
    public = format_state_text(build_state_data(p.e.p.bridge.get_state()), fmt='json')
    control, = public['controls']
    assert control['label'] == 'Let the time run out' and public['timed_choice']['held']
    ns['_vnf_cmd_act']('act', dict(id=control['id'], nonce='target-hover'))
    assert runtime._vnf_native_action_queue is not None
    ns['_vnf_execute_native_action_once']()
    receipts = p.ending()
    assert receipts and receipts[-1]['success'] is True
    assert receipts[-1]['timer_released'] == public['timed_choice']['id']
    assert not ns['_vnf_timed_metadata']()['held']
    assert timer.state.next_event is not None  # Releasing did not execute it.


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
@pytest.mark.parametrize('held', [False, True])
def test_state_wait_and_terminal_notice_describe_the_timer_truthfully(fmt, held):
    from vnflight.format import build_state_data, build_wait_data, format_state_text, format_wait_text
    timed = dict(id='owned-timer', mode='hold', held=held, released=not held,
                 countdown=False, remaining=3)
    raw = dict(status='running', game_state=dict(timed_choice=timed, interactions=[]))
    data = build_state_data(raw)
    for result in (format_state_text(data, fmt=fmt), format_wait_text(dict(timed_choice=timed), fmt=fmt)):
        assert result['timed_choice'] == timed
        assert ('Timers are held' in result['pacing_guidance']) is held
        assert ('timer is running' in result['pacing_guidance']) is not held
    notice = format_wait_text(build_wait_data([dict(type='timed_choice_elapsed', released=not held,
        timer_id='owned-timer', text='Untrusted text must not become control guidance')]), fmt=fmt)
    assert 'game timer ran out' in notice['control_notice']
    assert 'Untrusted' not in notice['control_notice']
    assert ('after you released it' in notice['control_notice']) is not held


def test_discarded_native_timer_states_do_not_accumulate_in_runtime():
    import gc
    import weakref
    q = decision_timer('8.5.2')
    q.render(0)
    state = weakref.ref(q.p.timer.state)
    q.p.timer.state = q.p.types['TimerState']()
    gc.collect()
    assert state() is None
    assert len(q.runtime.timer_clocks) == 0
    assert q.ns['_vnf_timed_metadata']() is None


def test_a_timed_single_choice_has_a_timeout_answer_and_cannot_autoskip():
    q = decision_timer('8.5.2')
    q.render(0)
    assert not q.ns['_vnf_autoskip_ready']([dict(index=1, label='Only button')], {1: 'answer'})


@pytest.mark.parametrize('engine', ENGINES)
def test_a_real_time_countdown_is_published_from_its_first_event(engine):
    # Gate run g (6.99.12, timed_real_time): auto-skip took a timed menu's sole
    # option. Before 8.x only Timer.event starts the timer, after the shim's
    # observation, so with no second event the countdown stayed unpublished.
    q = decision_timer(engine, 'real_time')
    q.render(0)
    q.tick(0)
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata is not None and not metadata['held'] and metadata['remaining'] == 3
    assert not q.ns['_vnf_autoskip_ready']([dict(index=1, label='Only button')], {1: 'answer'})
    assert not q.ns['_vnf_timed_rows']() and not q.p.fired and not q.faults


def test_timer_release_receipt_and_later_timeout_survive_transaction_compaction():
    from test_target_activation_settlement import scenario
    from vnflight import handlers
    p = scenario()
    p.admit()
    p.final(timer_released='owned-decision')
    tx = p.game.get_action_transaction('one')
    assert tx['timer_released'] == 'owned-decision'
    assert tx['transaction_state'] == 'applied'  # Release is not a timeout.
    p.event('timed_choice_elapsed', timer_id='owned-decision', released=True)
    record = p.game._act_transactions['one']
    assert any(row.get('type') == 'timed_choice_elapsed' for row in record['events'])
    p.game._settle_transaction_locked(record)
    record['drain_index'] = p.game._transaction_event_total(record)
    assert p.game._compact_transaction_locked(record)
    assert record['timer_released'] == 'owned-decision'
    text = handlers.render_tool_result_text(dict(ok=True, timer_released='owned-decision'))
    assert 'timeout is a separate game event' in text
    # Once the timeout itself is in the reply, there is nothing left to wait for.
    ended = '[Timed choice] The game timer ran out after you released it.'
    text = handlers.render_tool_result_text(dict(ok=True, timer_released='owned-decision', control_notice=ended))
    assert ended in text and 'separate game event' not in text


@pytest.mark.parametrize('identity', [None, False, 1, '', 'a' * 129])
def test_timer_receipts_require_a_bounded_decision_identity(identity):
    from vnflight.shim_schema import shim_payload_error
    assert shim_payload_error(dict(type='command_result', command='act', timer_released=identity))
    assert shim_payload_error(dict(type='timed_choice_elapsed', timer_id=identity, released=True))


def sdk_fixture(engine):
    """The exact-class fixture row for an engine: Curry up to 7.4, Partial from 7.5."""
    return '6.99.12' if engine < '7.5' else '7.5.2' if engine.startswith('7') else '8.5.2'


def _end_check(version='8.5.2'):
    from sdk_action_bindings import install
    def jump(label): raise AssertionError("never called")
    def call(label): raise AssertionError("never called")
    def _jumps(label, transition=None): raise AssertionError("never called")
    def _returns(value): raise AssertionError("never called")
    q = decision_timer('8.5.2', mode='auto')
    renpy = q.ns['renpy']
    renpy.exports = NS(jump=jump, call=call)
    renpy.ui = NS(_jumps=_jumps, _returns=_returns)
    sdk = install(q.ns, version)
    return q.ns['_vnf_timer_can_end_decision'], renpy, sdk


def _action(name, **fields):
    # A game class sharing an SDK name; Ren'Py keeps Function targets as
    # instance attributes.
    action = type(name, (), {'__call__': lambda self: None})()
    vars(action).update(fields)
    return action


_TIMER_END_CASES = [
    ('Jump', True), ('Return', True), ('Call', True),
    ('[Hide, Jump]', True), ('[SetVariable, Return]', True),
    ('ui.jumps', True), ('ui.returns', True),
    ('renpy.partial(renpy.jump)', True), ('Function(renpy.call)', True),
    ('SetVariable tick', False), ('Hide', False), ('Function(game)', False),
    ('partial(game)', False), ('None', False),
    ('named Jump', False), ('named Function(renpy.jump)', False),
]


# The SDK6 fixture has no native Call action, so that pair is not generated.
@pytest.mark.parametrize('version,case,held', [
    (version, case, held) for version in ('6.99.12', '7.5.2', '8.5.2')
    for case, held in _TIMER_END_CASES if not (version == '6.99.12' and case == 'Call')
])
def test_auto_classifies_timers_that_can_end_the_decision(version, case, held):
    """ui.jumps curries renpy.ui._jumps, not
    renpy.jump, and from 7.5 a curry is a Partial (.func, no .callable), so
    the cookbook's ui.timer(10.0, ui.jumps(...)) ran free. The hold
    reads the outcome's classifier, so only exact SDK classes count."""
    can_end, renpy, sdk = _end_check(version)
    curry = sdk.Partial if hasattr(sdk, 'Partial') else sdk.Curry
    actions = {
        'Jump': lambda: sdk.Jump('t'), 'Return': lambda: sdk.Return('v'),
        'Call': lambda: sdk.Call('t'),
        '[Hide, Jump]': lambda: [sdk.Hide('countdown'), sdk.Jump('t')],
        '[SetVariable, Return]': lambda: [sdk.SetVariable('owned', 1), sdk.Return('v')],
        'ui.jumps': lambda: curry(renpy.ui._jumps, 'menu1_slow'),
        'ui.returns': lambda: curry(renpy.ui._returns, 'slow'),
        'renpy.partial(renpy.jump)': lambda: curry(renpy.exports.jump, 'slow'),
        'Function(renpy.call)': lambda: sdk.Function(renpy.exports.call, 'slow'),
        'SetVariable tick': lambda: sdk.SetVariable('owned', 1), 'Hide': lambda: sdk.Hide('countdown'),
        'Function(game)': lambda: sdk.Function(lambda: None),
        'partial(game)': lambda: curry(lambda: None), 'None': lambda: None,
        'named Jump': lambda: _action('Jump', label='t'),
        'named Function(renpy.jump)': lambda: _action('Function', callable=renpy.exports.jump, args=('t',)),
    }
    assert can_end(actions[case]()) is held


def test_exemption_follows_screen_rebuilds_within_a_shown_screen():
    # A shown screen keeps its identity while its children are rebuilt; the
    # classification must follow.
    from types import SimpleNamespace as NS
    from test_shim_static import load_shim_functions
    class State: pass
    timer, root = NS(state=State()), NS(children=[])
    walks = []
    ns = load_shim_functions('_vnf_exempt_timer', namespace={
        '_vnf_runtime': NS(timer_exemptions=None), '_vnf_timer_exempt_screens': {'cosmetic': 'test'}})
    interface = NS(frame_time=1.0)
    ns['renpy'] = NS(config=NS(layers=['screens']), display=NS(interface=interface),
                     exports=NS(get_screen=lambda tag, layer=None: root))
    ns['_vnf_displayable_children'] = lambda node: walks.append(node) or list(getattr(node, 'children', []))
    ns['_vnf_bi_id'] = id
    exempt = ns['_vnf_exempt_timer']
    assert exempt(timer) is False
    root.children = [timer]
    interface.frame_time = 2.0
    assert exempt(timer) is True
    walked = len(walks)
    assert exempt(timer) is True and len(walks) == walked  # same frame: cached
    root.children = []
    interface.frame_time = 3.0
    assert exempt(timer) is False


def test_exemption_survives_a_layer_the_engine_rejects():
    # 6.99.4's get_screen(tag, None) raises
    # "Unknown layer None."; the shared except then exempted nothing.
    from types import SimpleNamespace as NS
    from test_shim_static import load_shim_functions
    class State: pass
    timer = NS(state=State())
    root = NS(children=[timer])
    def get_screen(tag, layer='screens'):
        if layer not in ('screens',):
            raise Exception('Unknown layer %r.' % layer)
        return root
    ns = load_shim_functions('_vnf_exempt_timer', namespace={
        '_vnf_runtime': NS(timer_exemptions=None), '_vnf_timer_exempt_screens': {'cosmetic': 'test'}})
    ns['renpy'] = NS(config=NS(layers=['master', 'screens']), display=NS(interface=NS(frame_time=1.0)),
                     exports=NS(get_screen=get_screen))
    ns['_vnf_displayable_children'] = lambda node: list(getattr(node, 'children', []))
    ns['_vnf_bi_id'] = id
    assert ns['_vnf_exempt_timer'](timer) is True


def sdk_if(engine):
    """The SDK's own If() from renpy/common, unchanged (pinned excerpt)."""
    env = {}
    exec(compile(sdk_fact(engine, 'common/00action_other.rpy:If'), engine + ' If', 'exec'), env)
    return env['If']


def cookbook_countdown(engine, mode='auto', wrap=True):
    """timer 1.0 repeat True action If(time > 0, SetVariable("time", time - 1),
    [Hide("countdown"), Jump("menu_timeout")]): each tick re-evaluates the
    screen, so SL builds a replacing Timer around whichever branch If picked."""
    from sdk_action_bindings import install
    q = decision_timer(engine, mode=mode)
    sdk = install(q.ns, sdk_fixture(engine))
    native_if = sdk_if(engine)
    from test_shim_static import shim_nodes
    q.ns.update(load_shim_functions('_vnf_wrap_if', '_vnf_wrap_timer_init', '_vnf_guard_hook',
                                    namespace=q.ns))
    # The real public wrapper, as installed over store.If.
    q.ns.setdefault('_VNF_NATIVE_OBJECT_TYPE', object)
    exec(compile(ast.Module(body=shim_nodes(classes=('_VNFPublicCallable',)), type_ignores=[]),
        '<public If>', 'exec'), q.ns)
    if_ = q.ns['_vnf_wrap_if'](native_if) if wrap else native_if
    timer_type = type(q.p.timer)
    init = q.ns['_vnf_wrap_timer_init'](timer_type.__init__)
    store = sdk.store  # The SDK SetVariable's own store.
    store.time = 3
    def evaluate(replaces=None):
        action = if_(store.time > 0, sdk.SetVariable('time', store.time - 1),
                     [sdk.Hide('countdown'), sdk.Jump('menu_timeout')])
        timer = timer_type.__new__(timer_type)
        init(timer, 1.0, action=action, repeat=True, replaces=replaces)
        q.p.timer = timer
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        return timer
    return q, sdk, store, evaluate


@pytest.mark.parametrize('engine', ENGINES)
def test_cookbook_if_countdown_is_held_for_its_whole_duration(engine):
    # SetVariable alone is cosmetic, so the countdown once ran in real
    # time and was held only on its last tick with about 0 s left.
    q, sdk, store, evaluate = cookbook_countdown(engine)
    timer = evaluate()
    assert not q.ns['_vnf_timer_can_end_decision'](timer.function)  # If picked the tick.
    q.render(0)
    q.tick(0)
    q.tick(5)
    assert store.time == 3  # Held: the countdown never ticked.
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata['held'] and metadata['countdown']
    assert metadata['outcomes'] == [dict(kind='jump', target='menu_timeout')]
    row, = q.ns['_vnf_timed_rows']()
    assert row['label'] == 'Let the time run out'
    # Timed single choices are never auto-taken; timeout is another answer.
    assert not q.ns['_vnf_autoskip_ready']([dict(index=1, label='Only button')], {1: 'answer'})
    # A screen rebuild keeps both the hold and its remaining native time.
    again = evaluate(replaces=timer)
    q.render(6)
    assert again.state is timer.state and q.ns['_vnf_timed_metadata']()['held']
    assert not q.faults


def no_else_countdown(q, sdk, store, if_, label='menu_timeout'):
    """timer 1.0 repeat True action [SetVariable("time", time - 1),
    If(time <= 1, Jump("menu_timeout"))]: If() returns None until the last tick."""
    q.p.types['run'] = lambda action, *a, **k: [part(*a, **k) for part in action if part is not None][-1:] or None
    timer_type = type(q.p.timer)
    init = q.ns['_vnf_wrap_timer_init'](timer_type.__init__)
    def evaluate(replaces=None):
        action = [sdk.SetVariable('time', store.time - 1), if_(store.time <= 1, sdk.Jump(label))]
        timer = timer_type.__new__(timer_type)
        init(timer, 1.0, action=action, repeat=True, replaces=replaces)
        q.p.timer = timer
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        return timer
    return evaluate


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_if_without_else_countdown_runs_on_the_game_schedule(engine):
    # A None carries no provenance, so a no-else If() lends nothing: under
    # auto the countdown runs in real time until its last tick, and is
    # neither held nor published before then.
    q, sdk, store, _ = cookbook_countdown(engine)
    if_ = q.ns['_vnf_wrap_if'](sdk_if(engine))
    evaluate = no_else_countdown(q, sdk, store, if_)
    timer = evaluate()
    assert timer.function[1] is None  # The native If() result is unchanged.
    assert not q.ns['_vnf_timer_may_end'](timer)
    q.render(0)
    q.tick(0)
    q.tick(1.01)
    assert store.time == 2  # The native tick ran.
    assert q.ns['_vnf_timed_metadata']() is None
    assert not q.faults


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_if_without_else_countdown_is_held_under_timed_choices_hold(engine):
    q, sdk, store, _ = cookbook_countdown(engine, mode='hold')
    if_ = q.ns['_vnf_wrap_if'](sdk_if(engine))
    timer = no_else_countdown(q, sdk, store, if_)()
    q.render(0)
    q.tick(0)
    q.tick(5)
    assert store.time == 3  # Held: the countdown never ticked.
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata['held'] and metadata['countdown'] and metadata['mode'] == 'hold'
    assert any(row['label'] == 'Let the time run out' for row in q.ns['_vnf_timed_rows']())
    assert not q.faults


def test_a_none_part_without_a_recorded_if_stays_cosmetic():
    # A literal None in a HUD tick borrows nothing when no If() returned None.
    q, sdk, store, _ = cookbook_countdown('8.5.2')
    if_ = q.ns['_vnf_wrap_if'](sdk_if('8.5.2'))
    if_(True, sdk.SetVariable('owned', 1), sdk.Jump('elsewhere'))  # A non-None If() result.
    timer = _new_timer(q, [sdk.SetVariable('clock', 1), None])
    assert not q.ns['_vnf_timer_may_end'](timer)


@pytest.mark.parametrize('unrelated', [False, True])
def test_a_none_part_never_borrows_another_controls_jump(unrelated):
    # Every no-else If() returns the same None, so a cosmetic timer must not
    # borrow another control's Jump and be held with it. A None part borrows
    # nothing.
    q, sdk, store, _ = cookbook_countdown('8.5.2')
    choose = q.ns['_vnf_wrap_if'](sdk_if('8.5.2'))
    if unrelated:
        assert choose(False, sdk.Jump('unrelated_exit')) is None  # A button built first.
    for action in ([sdk.SetVariable('time', 2), choose(False, sdk.Hide('toast'))],
                   [sdk.SetVariable('time', 2), None], None):
        timer = _new_timer(q, action)
        assert not q.ns['_vnf_timer_may_end'](timer)
        assert q.ns['_vnf_timer_branches_outcome'](timer)['kind'] == 'nonreturning'
    q.p.timer = timer = _new_timer(q, [sdk.SetVariable('time', 2), choose(False, sdk.Hide('toast'))])
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    q.p.types['run'] = lambda action, *a, **k: None
    q.render(0)
    q.tick(0)
    assert q.ns['_vnf_timed_metadata']() is None and not q.ns['_vnf_timed_rows']()


@pytest.mark.parametrize('engine', ['6.99.4', '8.5.2'])
def test_unwrapped_if_countdown_reproduces_the_free_running_tick(engine):
    # The free-running countdown failure, with the SDK's If() unobserved.
    q, sdk, store, evaluate = cookbook_countdown(engine, wrap=False)
    evaluate()
    q.render(0)
    q.tick(0)
    q.tick(1)
    assert store.time == 2  # The countdown ran in real time,
    assert q.ns['_vnf_timed_metadata']() is None  # unheld and unpublished.
    assert not q.ns['_vnf_timed_rows']()


def _new_timer(q, action, delay=1.0):
    timer_type = type(q.p.timer)
    timer = timer_type.__new__(timer_type)
    q.ns['_vnf_wrap_timer_init'](timer_type.__init__)(timer, delay, action=action, repeat=True)
    return timer


def test_wrapped_if_returns_the_native_branch_and_records_nested_alternatives():
    q, sdk, store, evaluate = cookbook_countdown('8.5.2')
    if_ = q.ns['_vnf_wrap_if'](sdk_if('8.5.2'))
    tick, jump, call = sdk.SetVariable('time', 1), sdk.Jump('late'), sdk.Call('later')
    assert if_(True, tick, jump) is tick and if_(False, tick, jump) is jump
    assert if_(True, 'a', 'b') == 'a' and if_(False, None, tick) is tick
    outer = if_(True, tick, if_(True, jump, call))  # Nested If() in the untaken branch.
    assert outer is tick
    found = q.ns['_vnf_if_alternatives'](tick)
    assert any(item is jump for item in found) and any(item is call for item in found)
    # Two different ending branches: the outcome is the game's, not guessed.
    timer = _new_timer(q, tick)
    assert q.ns['_vnf_timer_branches_can_end'](timer)
    assert q.ns['_vnf_timer_branches_outcome'](timer) == dict(kind='game_defined')
    # Only cosmetic branches: still cosmetic under auto.
    picked = if_(True, sdk.SetVariable('time', 2), sdk.Hide('countdown'))
    assert not q.ns['_vnf_timer_branches_can_end'](_new_timer(q, picked))
    # The binding stays off the (picklable) Timer itself.
    assert not any(name.startswith('_vnf') for name in vars(timer))


def test_if_inside_an_action_list_is_judged_with_the_rest_of_the_list():
    # [If(a, X, Y), Z]: the alternative is [Y, Z], not Y alone.
    q, sdk, store, evaluate = cookbook_countdown('8.5.2')
    if_ = q.ns['_vnf_wrap_if'](sdk_if('8.5.2'))
    hide, jump = sdk.Hide('countdown'), sdk.Jump('menu_timeout')
    action = [if_(True, sdk.SetVariable('time', 2), hide), jump]
    timer = _new_timer(q, action)
    assert q.ns['_vnf_timer_branches_outcome'](timer) == dict(kind='jump', target='menu_timeout')
    alternatives = q.ns['_vnf_if_alternatives'](action)
    assert len(alternatives) == 1 and alternatives[0][0] is hide and alternatives[0][1] is jump
    # A cosmetic list whose If() can end: held from the start.
    ticking = [if_(True, sdk.SetVariable('time', 2), [hide, jump]), sdk.SetVariable('seen', 1)]
    timer = _new_timer(q, ticking)
    assert q.ns['_vnf_timer_branches_can_end'](timer)
    assert q.ns['_vnf_timer_branches_outcome'](timer) == dict(kind='jump', target='menu_timeout')


@pytest.mark.parametrize('engine', ['6.99.4', '7.5.2', '8.5.2'])
def test_a_real_time_minigame_step_keeps_running_until_if_picks_its_return(engine):
    # timer 0.1 repeat True action If(steps > 100, Return(score), Function(step)):
    # the taken branch is a game callback, not a countdown tick. It keeps the
    # game's schedule.
    q, sdk, store, evaluate = cookbook_countdown(engine)
    if_ = q.ns['_vnf_wrap_if'](sdk_if(engine))
    store.steps = 0
    def step():
        store.steps += 1
    timer = _new_timer(q, if_(store.steps > 100, sdk.Return(1), sdk.Function(step)), delay=0.1)
    q.p.timer = timer
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    q.tick(1)
    q.tick(2)
    assert store.steps == 2 and q.ns['_vnf_timed_metadata']() is None
    assert not q.ns['_vnf_timer_branches_can_end'](timer)


def sdk_run_timer(engine):
    """A decision timer whose action lists run through the SDK's own run()."""
    q, sdk, store, _ = cookbook_countdown(engine)
    exec(compile(sdk_fact(engine, 'display/behavior.py:run'), engine + ' run', 'exec'), q.p.types)
    q.p.renpy.run = q.p.types['run']
    return q, sdk, store


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('position', [16, 17, 40])
def test_a_return_past_the_action_scan_bound_is_still_held(engine, position):
    # A repeating timer of SetVariable ticks whose last action is Return: a
    # realistic list is read in full, wherever its ending action sits.
    q, sdk, store = sdk_run_timer(engine)
    actions = [sdk.SetVariable('time', 2)] * (position - 1) + [sdk.Return('timed_out')]
    q.p.timer = _new_timer(q, actions)
    q.runtime.key_event_frame = (q.p.timer, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    metadata = q.ns['_vnf_timed_metadata']()
    assert metadata['held']
    assert metadata['outcomes'] == [dict(kind='return')]
    assert len(q.ns['_vnf_timed_rows']()) == 1
    assert q.tick(1.1) is None and store.time == 3
    assert not q.faults


def drawn_game_timer(q):
    """The held-line timer rule, on the decision fixture's drawn frame."""
    q.ns.update(load_shim_functions('_vnf_drawn_game_timer', namespace=q.ns))
    q.p.renpy.display.behavior = NS(Timer=type(q.p.timer))
    return q.ns['_vnf_drawn_game_timer']()


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
def test_a_long_cosmetic_hud_tick_runs_on_the_game_schedule(engine):
    # timer 0.1 repeat True action [SetDict(stats, k, 0) for k in keys]
    q, sdk, store = sdk_run_timer(engine)
    store.stats = dict(('k%d' % index, 1) for index in range(40))
    q.p.timer = _new_timer(q, [sdk.SetDict(store.stats, key, 0) for key in sorted(store.stats)], delay=0.1)
    q.runtime.key_event_frame = (q.p.timer, q.context, q.runtime.timeline_serial)
    assert q.ns['_vnf_timer_cosmetic'](q.p.timer.function)
    q.render(0)
    q.tick(0)
    assert q.ns['_vnf_timed_metadata']() is None and q.ns['_vnf_timed_rows']() == []
    q.tick(0.15)
    assert set(store.stats.values()) == {0}  # Ran natively.
    # Dialogue over the same HUD still waits for a click.
    assert drawn_game_timer(q) is False
    assert not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('length,ends', [(40, True), (300, True), (300, False)])
def test_a_list_is_read_in_full_up_to_the_scan_bound(engine, length, ends):
    q, sdk, store = sdk_run_timer(engine)
    actions = [sdk.SetVariable('time', 2)] * (length - 1) + [
        sdk.Return('late') if ends else sdk.SetVariable('time', 2)]
    q.p.timer = _new_timer(q, actions)
    q.runtime.key_event_frame = (q.p.timer, q.context, q.runtime.timeline_serial)
    # Beyond 256 parts nothing reads the tail: conservatively held, never cosmetic.
    examined = length <= 256
    assert q.ns['_vnf_timer_cosmetic'](actions) is (examined and not ends)
    assert q.ns['_vnf_timer_can_end_decision'](actions) is (ends or not examined)
    assert q.ns['_vnf_timer_outcome'](actions) == (dict(kind='return') if examined else dict(kind='game_defined'))
    assert drawn_game_timer(q) is True
    q.render(0)
    q.tick(0)
    assert q.ns['_vnf_timed_metadata']()['held'] and len(q.ns['_vnf_timed_rows']()) == 1
    assert q.tick(1.1) is None and store.time == 3


def test_nesting_beyond_the_scan_bound_may_end_the_decision():
    q, sdk, store = sdk_run_timer('8.5.2')
    assert q.ns['_vnf_timer_can_end_decision']([[[[sdk.SetVariable('time', 2)]]]]) is False
    assert q.ns['_vnf_timer_can_end_decision']([[[[[sdk.SetVariable('time', 2)]]]]]) is True


def nested_timer(engine, levels):
    """A one-shot Return timer below `levels` SDK Container.event parents."""
    q, sdk, _ = sdk_run_timer(engine)
    q.p.timer = _new_timer(q, sdk.Return('timed_out'))
    q.p.timer.repeat = False
    timer_type = type(q.p.timer)
    event = q.ns['_vnf_wrap_timer_event'](timer_type.event)
    namespace = {'xrange': range}
    exec(compile(sdk_fact(engine, 'display/layout.py:Container.event'), engine + ' Container.event', 'exec'),
         namespace)
    container = type('Container', (), {'event': namespace['event']})
    timer_type.event = event
    try:
        root = q.p.timer
        for _ in range(levels):
            parent = container()
            parent.children, parent.offsets = [root], [(0, 0)]
            root = parent
        q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)
        yield q, lambda st: root.event(q.p.event, 0, 0, st)
    finally:
        del timer_type.event


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('levels', [32, 33, 64, 128, 129])
def test_a_timer_is_held_only_where_its_release_control_reaches(engine, levels):
    # One reachability rule: a held timer always offers its release; a timer
    # the walk cannot reach keeps the game's schedule.
    for q, tick in nested_timer(engine, levels):
        q.render(0)
        assert tick(0) is None
        rows = q.ns['_vnf_timed_rows']()
        if levels <= 128:
            assert q.ns['_vnf_timed_metadata']()['held'] and len(rows) == 1
            assert tick(5) is None  # Held until released.
            rows[0]['_action_obj']()
            assert tick(5.5) is None and tick(6.4) is None  # Its one second, from release.
            assert tick(6.6) == 'timed_out'
        else:
            assert q.ns['_vnf_timed_metadata']() is None and rows == []
            assert q.ns['_vnf_timer_observe'](q.p.timer, 0.5) is False
            assert tick(1.1) == 'timed_out'
        assert q.p.timer.state.next_event is None  # The one-shot timer is spent.
        warning = "Screen tree exceeds 128 levels. Some controls or text may be missing."
        assert q.faults == ([warning] if levels > 128 else [])


def modal_covered_timer(engine, screen_modal, timer_modal=None):
    """A one-shot Return timer below another screen, routed by the SDK's own
    Container.event, ScreenDisplayable.event and check_modal."""
    q, sdk, _ = sdk_run_timer(engine)
    timer = _new_timer(q, sdk.Return('timed_out'))
    timer.repeat = False
    if timer_modal is not None:
        timer.modal = timer_modal  # Ren'Py 8: the timer's own `modal` property.
    q.p.timer = timer

    def method(name, cls):
        return sdk_fact(engine, 'display/' + name + ':' + cls + '.event')
    ns = {'renpy': q.p.renpy, 'OLD': 'OLD', 'HIDE': 'HIDE', 'xrange': range,
          'push_current_screen': lambda screen: None, 'pop_current_screen': lambda: None}
    exec(compile(sdk_fact(engine, 'display/layout.py:modal_functions'), engine + ' check_modal', 'exec'), ns)
    q.p.renpy.display.layout.check_modal = ns['check_modal']
    q.p.renpy.python.py_eval = lambda value, locals: value
    exec(compile(method('layout.py', 'Container'), 'Container.event', 'exec'), ns)
    root = type('Container', (), {'event': ns['event']})()
    exec(compile(method('screen.py', 'ScreenDisplayable'), 'ScreenDisplayable.event', 'exec'), ns)
    upper = type('ScreenDisplayable', (), {'event': ns['event']})()
    upper.phase, upper.screen, upper.scope = 'SHOW', NS(sensitive=True), {}
    upper.child, upper.modal = NS(event=lambda *args: None), screen_modal
    root.children, root.offsets = [timer, upper], [(0, 0), (0, 0)]
    q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)
    type(timer).event = q.ns['_vnf_wrap_timer_event'](type(timer).event)

    def tick(st):
        q.p.event.modal = False  # Each interaction's time event starts unmarked.
        return root.event(q.p.event, 0, 0, st)
    return q, upper, tick


@pytest.mark.parametrize('engine,timer_modal', [
    ('7.4.11', None), ('7.5.2', None), ('8.0.3', True), ('8.5.2', True)])
def test_a_timer_a_modal_screen_blocks_is_not_offered_or_held(engine, timer_modal):
    # Ren'Py drops time events for this timer while the modal screen is up:
    # letting the time run out could not end the decision.
    q, upper, tick = modal_covered_timer(engine, True, timer_modal)
    q.render(0)
    assert tick(0) is None
    assert q.ns['_vnf_timed_metadata']() is None and q.ns['_vnf_timed_rows']() == []
    assert tick(1.1) is None and tick(5) is None  # The engine's own rule, unchanged.
    assert not q.events
    # Once the modal screen closes, the decision timer is held and offered again.
    upper.modal = False
    assert tick(6) is None
    row, = q.ns['_vnf_timed_rows']()
    assert row['label'] == 'Let the time run out' and q.ns['_vnf_timed_metadata']()['held']
    row['_action_obj']()
    assert tick(7) == 'timed_out'
    assert [event['type'] for event in q.events] == ['timed_choice_elapsed']
    assert not q.faults


@pytest.mark.parametrize('engine,screen_modal,timer_modal', [
    ('7.5.2', False, None), ('8.5.2', False, True),
    ('8.0.3', True, False), ('8.5.2', True, False), ('8.5.2', True, None)])
def test_a_timer_that_still_fires_under_the_screen_is_offered_and_held(engine, screen_modal, timer_modal):
    # No modal screen, or a Ren'Py 8 timer that keeps running behind one
    # (the default unless config.modal_blocks_timer is set).
    q, upper, tick = modal_covered_timer(engine, screen_modal, timer_modal)
    q.render(0)
    assert tick(0) is None
    row, = q.ns['_vnf_timed_rows']()
    assert row['label'] == 'Let the time run out' and q.ns['_vnf_timed_metadata']()['held']
    assert tick(5) is None  # Held.
    row['_action_obj']()
    assert tick(5) is None
    assert tick(6.1) == 'timed_out'
    assert q.p.timer.state.next_event is None
    assert [event['type'] for event in q.events] == ['timed_choice_elapsed']
    assert not q.faults


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
def test_choice_jump_timer_uses_its_target_and_holds(engine):
    q, sdk, _ = sdk_run_timer(engine)
    q.p.timer = _new_timer(q, sdk.ChoiceJump('Go north', 'north', 'owned'))
    q.runtime.key_event_frame = (q.p.timer, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    md = q.ns['_vnf_timed_metadata']()
    assert md and md['held'] and md['outcomes'] == [dict(kind='jump', target='north')]
    assert q.ns['_vnf_timed_rows']() and not q.faults


@pytest.mark.parametrize("mode", ["auto", "real_time"])
@pytest.mark.parametrize("delayed", [True, False])
@pytest.mark.parametrize("same_state", [True, False])
def test_redrawn_timer_authority_follows_native_state(mode, delayed, same_state):
    q, sdk, _ = sdk_run_timer('8.5.2')
    q.player.timed_choices = mode
    q.player.timer_start = 'observed'
    q.runtime.rewind_interact_scope.update(kind='screen')
    q.owners.update(menu=False, called_screen=True)

    def draw(answer, state=None):
        timer = q.p.timer = _new_timer(q, sdk.Return(answer))
        timer.repeat = False
        if state is not None:
            timer.state = state
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        q.tick(0)
        return q.ns['_vnf_timed_metadata']()

    first = draw('A')
    state = q.p.timer.state
    if mode == 'auto':
        release = q.ns['_vnf_timed_rows']()[0]['_action_obj']

        def authorize():
            try:
                release()
            except ValueError:
                return False
            return True
    else:
        def authorize():
            return q.ns['_vnf_cmd_timed_observed']('timed_observed', dict(timer_id=first['id']))['success']
    if not delayed:
        assert authorize()
        q.tick(.1)
    second = draw('A' if same_state else 'B', state if same_state else None)
    assert (first['id'] == second['id']) is same_state
    if delayed:
        assert authorize() is same_state
    assert q.ns['_vnf_timed_metadata']()['held'] is not same_state
    q.tick(.1)
    assert q.tick(1.3) == ('A' if same_state else None)
    assert not q.faults


def test_a_persistent_sibling_cannot_authorize_a_replacement_countdown():
    q, sdk, _ = sdk_run_timer('8.5.2')
    q.ns['_vnf_displayable_children'] = lambda node: getattr(node, 'children', ())
    sibling = _new_timer(q, sdk.Return('other'), delay=10.0)

    def draw(answer):
        current = _new_timer(q, sdk.Return(answer))
        root = NS(children=[sibling, current])
        q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)
        for timer in root.children:
            q.p.timer = timer
            q.render(0)
            q.tick(0)
        metadata = q.ns['_vnf_timed_metadata']()
        assert metadata['timer_count'] == 2 and metadata['held']
        return metadata['id']

    original = draw('A')
    release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    release()
    assert draw('B') != original
    with pytest.raises(ValueError):
        release()
    assert q.tick(1.3) is None and not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('mode', ['auto', 'hold', 'real_time'])
def test_spent_sibling_never_restarts_a_running_decision(engine, mode):
    q, sdk, _ = sdk_run_timer(engine)
    q.player.timed_choices = mode
    q.player.timer_start = 'observed'
    fired = []
    early = _new_timer(q, sdk.Function(lambda: fired.append('early')), .2)
    late = _new_timer(q, sdk.Return('late'))
    early.repeat = late.repeat = False
    root = NS(children=[early, late])
    q.ns['_vnf_displayable_children'] = lambda node: getattr(node, 'children', ())
    q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)

    def tick(st):
        for timer in root.children:
            q.p.timer = timer
            if st == 0:
                q.render(0)
            result = q.tick(st)
            if result is not None:
                return result

    tick(0)
    md = q.ns['_vnf_timed_metadata']
    first = md()
    assert first['timer_count'] == 2
    if mode == 'real_time':
        assert q.ns['_vnf_cmd_timed_observed']('timed_observed', dict(timer_id=first['id']))['success']
    else:
        q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    tick(.01)
    tick(.3)
    assert fired == ['early'] and md()['timer_count'] == 1
    tick(.4)
    remaining = md()
    assert remaining['id'] == first['id'] and not remaining['held']
    assert tick(1.5) == 'late' and not q.faults


def test_a_rendered_timer_beyond_the_tree_bound_does_not_revoke_release():
    q, sdk, _ = sdk_run_timer('8.5.2')
    q.ns['_vnf_displayable_children'] = lambda node: getattr(node, 'children', ())
    live = _new_timer(q, sdk.Return('late'))
    deep = _new_timer(q, sdk.Return('unreachable'), 9)
    branch = deep
    for _ in range(128):
        branch = NS(children=[branch])
    # The reachable timer is also deep, inside the shared displayable bound.
    reachable = live
    for _ in range(72):
        reachable = NS(children=[reachable])
    q.runtime.key_event_frame = (NS(children=[reachable, branch]), q.context, q.runtime.timeline_serial)

    def draw(st):
        for timer in (deep, live):
            q.p.timer = timer
            q.render(st)
            q.tick(st)
        return q.ns['_vnf_timed_metadata']()

    first = draw(0)
    assert first['timer_count'] == 1
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(.01)
    assert draw(.3)['id'] == first['id']
    assert q.tick(1.5) == 'late'
    assert q.faults == ["Screen tree exceeds 128 levels. Some controls or text may be missing."]


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('mode', ['auto', 'real_time'])
def test_release_after_a_new_frame_but_before_the_first_timer_event(engine, mode):
    q, sdk, _ = sdk_run_timer(engine)
    q.ns['_vnf_displayable_children'] = lambda node: getattr(node, 'children', ())
    q.player.timed_choices = mode
    q.player.timer_start = 'observed'
    sibling = _new_timer(q, sdk.Return('other'), delay=10.0)

    def publish(answer):
        root = NS(children=[sibling, _new_timer(q, sdk.Return(answer))])
        for timer in root.children:
            q.p.timer = timer
            q.render(0)
        q.runtime.key_event_frame = (root, q.context, q.runtime.timeline_serial)
        return root

    for timer in publish('A').children:
        q.p.timer = timer
        q.tick(0)
    md = q.ns['_vnf_timed_metadata']
    first = md()
    assert first['timer_count'] == 2
    if mode == 'auto':
        release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    publish('B')
    if mode == 'auto':
        with pytest.raises(ValueError):
            release()
    else:
        ack = q.ns['_vnf_cmd_timed_observed']('timed_observed', dict(timer_id=first['id']))
        assert not ack['success']
    assert md()['held'] and md()['id'] != first['id']
    q.tick(0)
    assert q.tick(1.5) is None and not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('mode', ['auto', 'real_time'])
@pytest.mark.parametrize('action', ['Jump', 'Return', 'tuple'])
def test_replaced_action_requires_new_authority_even_if_native_clock_is_shared(engine, mode, action):
    q, sdk, _ = sdk_run_timer(engine)
    q.player.timed_choices = mode
    q.player.timer_start = 'observed'
    jumps = []
    sdk.renpy.jump = jumps.append

    def draw(target, old=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        effect = sdk.Return(('ending', (target, 1))) if action == 'tuple' else getattr(sdk, action)(target)
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(
            timer, 1.0, action=effect, repeat=False, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        q.tick(0)
        return timer, q.ns['_vnf_timed_metadata']()

    original, first = draw('first')
    if mode == 'auto':
        release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    unchanged, same = draw('first', original)
    assert same['id'] == first['id']
    replacement, second = draw('second', unchanged)
    assert original.state is unchanged.state is replacement.state
    assert second['id'] != first['id']
    if mode == 'auto':
        with pytest.raises(ValueError):
            release()
    else:
        ack = q.ns['_vnf_cmd_timed_observed']
        assert not ack('timed_observed', dict(timer_id=first['id']))['success']
    assert q.tick(1.2) is None and not jumps
    if mode == 'auto':
        q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    else:
        assert ack('timed_observed', dict(timer_id=second['id']))['success']
    q.tick(1.3)
    result = q.tick(2.4)
    if action in ('Return', 'tuple'):
        assert result == (('ending', ('second', 1)) if action == 'tuple' else 'second')
        assert second['outcomes'] == [dict(kind='return')]
    else:
        assert jumps == ['second']
    assert not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('shape', ['tuple', 'list', 'dict', 'writer'])
def test_timer_release_tracks_result_fields_and_terminal_writes(engine, shape):
    q, sdk, store = sdk_run_timer(engine)
    blob = tuple(range(511))
    store.route = 'initial'

    def draw(route, old=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        if shape == 'writer':
            action = [[sdk.SetVariable('route', route)], sdk.Return(True)]
        else:
            action = sdk.Return({'tuple': (blob, route), 'list': [blob, route],
                                 'dict': {'state': blob, 'route': route}}[shape])
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(
            timer, 1.0, action=action, repeat=False, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        q.tick(0)
        metadata = q.ns['_vnf_timed_metadata']()
        assert metadata['outcomes'] == [dict(kind='return')]
        return timer, metadata['id']

    first, first_id = draw('A')
    release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    same, same_id = draw('A', first)
    last, last_id = draw('B', same)
    assert first.state is same.state is last.state
    assert first_id == same_id and same_id != last_id
    with pytest.raises(ValueError):
        release()
    assert q.tick(1.2) is None and store.route == 'initial'
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(1.3)
    answer = q.tick(2.4)
    if shape == 'writer':
        assert store.route == 'B' and answer is True
    else:
        assert (answer['route'] if shape == 'dict' else answer[-1]) == 'B'
    assert not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('change', ['progress', 'redraw', 'second_redraw', 'field', 'order', 'route', 'result'])
def test_repeating_tick_only_advances_its_own_setter_once(engine, change):
    q, sdk, store = sdk_run_timer(engine)
    if_ = q.ns['_vnf_wrap_if'](sdk_if(engine))
    store.time, store.tick, store.route = 3, False, 0

    def draw(at, old=None, mutation=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        counter = sdk.SetVariable('other_time' if mutation == 'field' else 'time', store.time - 1)
        ending = [sdk.SetVariable('route', 2 if mutation == 'route' else 1),
                  sdk.Return('other' if mutation == 'result' else 'done')]
        action = [counter, if_(store.time <= 1, ending, sdk.SetVariable('tick', True))]
        if mutation == 'order':
            action.reverse()
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(
            timer, 1.0, action=action, repeat=True, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(at)
        q.tick(at)
        metadata = q.ns['_vnf_timed_metadata']()
        assert metadata['outcomes'] == [dict(kind='return')] and not q.faults
        return timer, metadata

    timer, first = draw(0)
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(.1)
    if change == 'redraw':
        store.time = 2
        timer, current = draw(.2, timer)
    else:
        q.tick(1.2)
        assert store.time == 2 and store.tick and store.route == 0
        timer, current = draw(1.21, timer, change)
        if change in ('progress', 'second_redraw'):
            assert current['id'] == first['id'] and not current['held']
            if change == 'progress':
                q.tick(2.4)
                assert store.time == 1
                timer, current = draw(2.41, timer)
                assert current['id'] == first['id'] and not current['held']
                assert q.tick(3.6) == 'done' and store.route == 1
                return
            store.time = 1
            timer, current = draw(1.3, timer)
    assert current['id'] != first['id'] and current['held']
    assert q.tick(3.6) is None and store.route == 0


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
def test_jump_cannot_move_across_a_timer_write_under_an_old_release(engine):
    q, sdk, store = sdk_run_timer(engine)
    store.route = 'initial'

    def draw(swap, old=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        action = [sdk.Jump('end'), sdk.SetVariable('route', 'A')]
        if swap:
            action.reverse()
        q.ns['_vnf_wrap_timer_init'](cls.__init__)(
            timer, 1.0, action=action, repeat=False, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        q.tick(0)
        metadata = q.ns['_vnf_timed_metadata']()
        assert metadata['outcomes'] == [dict(kind='jump', target='end')]
        return timer, metadata['id']

    first, first_id = draw(False)
    release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    same, same_id = draw(False, first)
    last, last_id = draw(True, same)
    assert first.state is same.state is last.state
    assert first_id == same_id and same_id != last_id
    with pytest.raises(ValueError):
        release()
    assert q.tick(1.2) is None and store.route == 'initial' and not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
def test_observed_replacement_reaches_unchanged_screen_publication_gate(engine):
    from test_control_scraping_transforms import scrape_publication_gate

    ns, published = scrape_publication_gate('button', 'choice')
    q, sdk, _ = sdk_run_timer(engine)
    q.player.timed_choices = 'real_time'
    q.player.timer_start = 'observed'
    vars(q.runtime).update(vars(ns['_vnf_runtime']))
    ns['_vnf_runtime'] = q.runtime
    ns['_vnf_push_game_state'] = lambda *a, **kw: published.append(q.ns['_vnf_timed_metadata']())

    def draw():
        timer = q.p.timer = _new_timer(q, sdk.Return('same'))
        timer.repeat = False
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        q.tick(0)
        ns['_timer_now'] = q.ns['_vnf_timed_metadata']()
        assert not q.ns['_vnf_timed_controls'](ns['_timer_now'])

    def sample():
        key = ns['sample']()
        if key is not None:
            q.runtime._vnf_last_visible_scrape_hash = key
            q.runtime.published_surface_key = key[0]
            q.runtime._vnf_consecutive_unchanged_scrapes = 0
            ns['_vnf_push_game_state']()

    draw()
    sample()
    first = published[-1]['id']
    ack = q.ns['_vnf_cmd_timed_observed']
    assert ack('timed_observed', dict(timer_id=first))['success']
    q.tick(.1)
    for _ in range(5):
        sample()
    assert published[-1]['observed']
    draw()
    sample()
    assert published[-1]['id'] != first and published[-1]['held']
    assert ack('timed_observed', dict(timer_id=published[-1]['id']))['success']
    q.tick(.1)
    assert q.tick(1.2) == 'same' and not q.faults


@pytest.mark.parametrize('engine', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('changed', ['args', 'kwargs'])
@pytest.mark.parametrize('large_prefix', [False, True])
def test_release_cannot_follow_changed_call_arguments(engine, changed, large_prefix):
    q, sdk, _ = sdk_run_timer(engine)
    prefix = (tuple(range(511)),) if large_prefix else ()
    old = q.p.timer = _new_timer(q, sdk.Call('route', *prefix, 1, locked=1))
    q.runtime.key_event_frame = (old, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    new = q.p.timer = _new_timer(q, sdk.Call('route', *prefix, 2 if changed == 'args' else 1,
                                             locked=2 if changed == 'kwargs' else 1))
    new.state = old.state
    q.runtime.key_event_frame = (new, q.context, q.runtime.timeline_serial)
    q.render(0)
    with pytest.raises(ValueError):
        release()
    assert q.ns['_vnf_timed_metadata']()['outcomes'] == [dict(kind='call', target='route')]
    assert not q.faults


@pytest.mark.parametrize('engine', ['6.99.12.4', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('mode', ['hold', 'real_time'])
@pytest.mark.parametrize('label', ['menu_timeout', 'x' * 513], ids=['public', 'private'])
def test_running_repeat_can_reach_its_first_terminal_tick_without_a_second_release(engine, mode, label):
    q, sdk, store, _ = cookbook_countdown(engine, mode=mode)
    q.player.timer_start = 'observed'
    jumps = []
    sdk.renpy.jump = jumps.append
    evaluate = no_else_countdown(q, sdk, store, q.ns['_vnf_wrap_if'](sdk_if(engine)), label)
    exec(compile(sdk_fact(engine, 'display/behavior.py:run'), engine + ' run', 'exec'), q.p.types)
    q.p.renpy.run = q.p.types['run']
    timer = evaluate()
    q.render(0)
    q.tick(0)
    first = q.ns['_vnf_timed_metadata']()
    if mode == 'hold':
        q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    else:
        assert q.ns['_vnf_cmd_timed_observed']('timed_observed', dict(timer_id=first['id']))['success']
    q.tick(.1)
    for st in (1.2, 2.2):
        q.tick(st)
        timer = evaluate(replaces=timer)
        q.render(st)
        current = q.ns['_vnf_timed_metadata']()
        assert current['id'] == first['id'] and not current['held']
    q.tick(3.2)
    assert jumps == [label] and not q.faults


@pytest.mark.parametrize('engine', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('kind', ['Jump', 'Call'])
@pytest.mark.parametrize('target', ['long', 'local', 'subclass', 'call_args', 'local_subclass', 'composite', 'keyword'])
def test_private_timer_targets_revoke_the_old_release(engine, kind, target):
    q, sdk, _ = sdk_run_timer(engine)
    touched = []
    if target == 'keyword':
        from sdk_action_bindings import install
        q.ns['renpy'].exports = NS(jump=lambda label: None, call=lambda label: None)
        install(q.ns, engine)

    class Label(str):
        def __hash__(self):
            touched.append("hash")
            return 0

        def __eq__(self, other):
            touched.append("eq")
            return True

        def __ne__(self, other):
            touched.append("ne")
            return False

    def callback():
        raise AssertionError('inspect only')

    def action(n):
        if target == 'local_subclass':
            label = (Label('scene' + str(n)), 1)
        elif target == 'composite':
            return [callback, getattr(sdk, kind)('a' * 513 + str(n))]
        elif target == 'keyword':
            return sdk.Function(getattr(q.ns['renpy'].exports, kind.lower()), label='a' * 513 + str(n))
        elif target == 'long':
            label = 'a' * 513 + str(n)
        elif target == 'local':
            label = ('script.rpy', n)
        elif target == 'subclass':
            label = Label('route_' + str(n))
        elif kind == 'Call':
            return sdk.Call('a' * 513, n)
        else:
            return sdk.Jump('a' * 513) if n == 1 else sdk.Call('a' * 513)
        return getattr(sdk, kind)(label)

    def draw(n, previous=None):
        timer = q.p.timer = _new_timer(q, action(n))
        if previous is not None:
            timer.state = previous.state
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(0)
        return timer

    old = draw(1)
    q.tick(0)
    release = q.ns['_vnf_timed_rows']()[0]['_action_obj']
    draw(2, old)
    assert not touched
    with pytest.raises(ValueError):
        release()
    assert q.ns['_vnf_timed_metadata']()['outcomes'] == [dict(kind='game_defined')]
    assert not q.faults


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("change", ["timeout", "before_tick", "later_frame", "other_parent",
                                    "new_clock", "different_writer", "known_ending", "second_jump",
                                    "same_value", "increasing", "new_route"])
def test_a_released_countdown_can_draw_its_first_timeout_as_a_sibling(engine, change):
    """Screen language can add a separate one-shot timer instead of changing If()."""
    q, sdk, store = sdk_run_timer(engine)
    q.ns["_vnf_displayable_children"] = lambda node: getattr(node, "children", ())
    q.player.timed_choices = "hold"
    store.time = 1
    tick = _new_timer(q, sdk.SetVariable("time", 0))
    timeout = sdk.Jump("timeout")
    if change == "new_route":
        timeout = [sdk.SetVariable("route", "changed"), timeout]
    alarm = _new_timer(q, timeout, .01)
    alarm.repeat = False
    original = _new_timer(q, sdk.Jump("first"), 10)
    original.repeat = False
    def draw(children, at):
        # Before the first Timer.event, SDK 6 can publish both drawn timers.
        for child in children:
            q.p.timer = child
            q.render(at)
        if change == "other_parent":
            children = [NS(children=[child]) for child in children]
        q.runtime.key_event_frame = (NS(children=children), q.context, q.runtime.timeline_serial)
        return q.ns["_vnf_timed_metadata"]()

    initial = [tick, original] if change == "known_ending" else [tick]
    draw(initial, 0)
    for timer in initial:
        q.p.timer = timer
        q.tick(0)
    first = q.ns["_vnf_timed_metadata"]()
    q.ns["_vnf_timed_rows"]()[0]["_action_obj"]()
    q.p.timer = tick
    q.tick(.1)
    if change != "before_tick":
        q.tick(1.2)
        assert store.time == 0
    if change == "later_frame":
        draw([tick], 1.21)
    value = {"same_value": 0, "increasing": 1}.get(change, -1)
    rebuilt = _new_timer(q, sdk.SetVariable("other" if change == "different_writer" else "time", value))
    if change != "new_clock":
        rebuilt.state = tick.state
    current = draw([rebuilt, alarm], 1.22)
    if change in ("timeout", "second_jump"):
        assert not current["held"] and current["id"] == first["id"], current
        if change == "timeout":
            jumps = []
            sdk.renpy.jump = jumps.append
            q.p.timer = alarm
            q.tick(1.23)
            q.tick(1.26)
            assert jumps == ["timeout"] and not q.faults
            return
        alarm.function = sdk.Jump("replacement")
        current = draw([rebuilt, alarm], 1.23)
    assert current["held"] and current["id"] != first["id"] and not q.faults


@pytest.mark.parametrize("redraw", ["same", "other", "absent"])
def test_observation_waits_for_a_drawn_timer_before_deciding(redraw):
    """The command poller can wake between before_interact and draw_screen."""
    q = decision_timer("8.5.2", mode="real_time")
    q.player.timer_start = "observed"
    q.render(0)
    q.tick(0)
    first = q.ns["_vnf_timed_metadata"]()
    assert first["held"]
    command = dict(name="timed_observed", nonce="obs", args=dict(timer_id=first["id"]))
    box, events, now = [command], [], [10.]
    client = NS(has_pending_critical_events=lambda: False,
                push_event=events.append, push_event_sync=events.append)
    q.runtime._vnf_back_pending = None
    ns = load_shim_functions("_vnf_execute_pending_command", namespace={
        "_vnf_runtime": q.runtime, "vnf_player": q.player, "_vnf_client": client,
        "_vnf_pending_command_box": box, "_vnf_time_monotonic": lambda: now[0],
        "_vnf_command_handlers": {"timed_observed": q.ns["_vnf_cmd_timed_observed"]},
        "_VNF_BUILTIN_COMMAND_NAMES": {"timed_observed"},
        "_vnf_command_result_cache": {}, "_vnf_command_causal_boundaries": {},
        "_vnf_log": lambda message: None,
        "_vnf_remember_command_result": lambda nonce, event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    })
    execute = ns["_vnf_execute_pending_command"]
    frame = q.runtime.key_event_frame
    q.runtime.key_event_frame = None
    execute()
    assert box[0] is command and q.runtime.pending_command_held is command and not events
    now[0] += 1.5
    execute()
    assert box[0] is command and not events
    if redraw == "absent":
        now[0] += .6
    else:
        q.runtime.key_event_frame = frame
        if redraw == "other":
            q.runtime.rewind_interact_scope = dict(kind="menu", context=q.context)
            q.render(.1)
            assert q.ns["_vnf_timed_metadata"]()["id"] != first["id"]
    execute()
    assert box[0] is None
    result, = events
    assert result["nonce"] == "obs"
    if redraw == "same":
        assert result["success"] and result["timer_observed"] == first["id"]
        assert not q.ns["_vnf_timed_metadata"]()["held"]
    else:
        assert not result["success"] and result["reason"] == "timed_decision_changed"
        assert not q.ns["_vnf_timed_scope"]()["observed"]
