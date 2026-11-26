"""The differential oracle must reject vacuous or contradictory passes."""
from copy import deepcopy
from pathlib import Path
import pytest
from tools.native_differential.oracle import semantic_marks, compare_runs, check_receipt, check_discovery_runs
from optional_tools import needs_tool


def _load_observation_executor(namespace):
    from native_input_submission_helpers import load_shim
    namespace.setdefault('_VNF_CONTROL_EXCEPTIONS', ())
    load_shim(['_vnf_engine_entry', '_vnf_observation_ready',
               '_vnf_execute_observation'], namespace)


def _input_driver_fixture(tmp_path):
    import json
    import textwrap
    from types import SimpleNamespace as NS

    class Input:
        def __init__(self, content='default-secret'):
            self.content = content
            self.caret_pos = len(content)
            self.editable = True
    class Transition:
        def __init__(self, new_widget, events=True, old_widget=None):
            self.new_widget = new_widget
            self.old_widget = old_widget
            self.events = events
            self.delay = .5
    def draw_screen(root_widget):
        pass
    def interact_core():
        pass
    state = NS(context=object(), screens={'input'}, focus=[], events=[], position=None,
               widget=Input(), sdl=NS(text_input=True), Transition=Transition)
    state.root = NS(visit=lambda: [state.widget])
    def focus(kind, x=200):
        action = type({'start': 'Start', 'prefs': 'ShowMenu', 'return': 'Return'}[kind], (), {})()
        if kind == 'prefs':
            action.screen = 'preferences'
        state.focus[:] = [NS(widget=NS(action=action), x=x, y=20, w=40, h=20)]
    def move(x, y):
        state.position = (x, y)
        state.events.append(('move', state.position))
    namespace = dict(
        config=NS(periodic_callbacks=[]),
        nd_profile=lambda frame, event, returned: None,
        nd_code=lambda method: method.__code__,
        renpy=NS(game=NS(context=lambda: state.context),
                 display=NS(focus=NS(focus_list=state.focus), behavior=NS(Input=Input),
                            core=NS(pygame=NS(key=state.sdl), Interface=NS(draw_screen=draw_screen, interact_core=interact_core)),
                            transition=NS(Transition=Transition)),
                 get_widget=lambda screen, name: state.widget if screen in state.screens else None,
                 get_screen=lambda name: object() if name in state.screens else None),
        nd_mouse=NS(move_mouse=move,
                    press_mouse=lambda _: state.events.append(('down', state.position)),
                    release_mouse=lambda _: state.events.append(('up', state.position))),
        nd_control_key=lambda symbol, up=False: state.events.append(('key', symbol, up)),
        nd_key=NS(down=lambda _, char: state.events.append(('text', char, False)),
                  up=lambda _, char: state.events.append(('text', char, True))),
        nd_probe_root=str(tmp_path), nd_json=json, nd_driver='native',
        nd_options={'case': 'input_covered_masked'}, nd_current={'complete': False})
    path = Path(__file__).resolve().parents[1] / 'tools/native_differential/input_fixture.rpy'
    source = path.read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1]
    exec(compile(textwrap.dedent(source), str(path), 'exec'), namespace)
    namespace['nd_input_parent'] = state.context
    namespace['nd_input_rendered_context'] = state.context
    namespace['nd_input_rendered_root'] = state.root
    return namespace, state, focus


def test_input_driver_waits_for_actual_transition_events_flag(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    transition = state.Transition(state.root, events=False)
    namespace['nd_input_rendered_root'] = transition
    transition.st = 10  # Nominal .5s delay elapsed; render has not enabled events.
    for _ in range(60):
        namespace['nd_input_tick']()
    assert state.events == []
    transition.events = True
    namespace['nd_input_tick']()
    assert state.events == [('key', 'BACKSPACE', False), ('key', 'BACKSPACE', True)]


def test_input_driver_uses_only_current_transition_event_branch(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    ready = namespace['nd_input_event_path_ready']
    old = state.Transition(state.widget, events=False)
    assert ready(state.Transition(state.root, old_widget=old), state.widget)
    assert not ready(state.Transition(None, old_widget=state.root), state.widget)
    blocked = state.Transition(state.widget, events=False)
    # A blocked alias is visited first and must not hide a valid alternate path.
    assert ready(type(state.root)(visit=lambda: [state.root, blocked]), state.widget)


def test_input_driver_rejects_stale_rendered_context_or_widget(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    namespace['nd_input_rendered_context'] = object()
    namespace['nd_input_tick']()
    assert state.events == []
    namespace['nd_input_rendered_context'] = state.context
    namespace['nd_input_rendered_root'] = type(state.root)(visit=lambda: [])
    namespace['nd_input_tick']()
    assert state.events == []


@pytest.mark.parametrize('failure', [None, 'draw', 'interact', 'body'])
def test_input_driver_render_scope_delegates_and_restores(tmp_path, failure):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    interface = namespace['renpy'].display.core.Interface
    calls = []
    result = object()
    class EngineControl(BaseException):
        pass
    def original_draw(owner, root_widget, *args, **kwargs):
        calls.append(('draw', owner, root_widget, args, kwargs))
        if failure == 'draw':
            assert namespace['nd_input_rendered_root'] is state.root
            raise EngineControl()
        return result
    def original_interact(owner, *args, **kwargs):
        calls.append(('interact', owner, args, kwargs))
        assert namespace['nd_input_rendered_root'] is None
        assert namespace['nd_input_rendered_context'] is None
        if failure == 'interact':
            raise EngineControl()
        return result
    interface.draw_screen = original_draw
    interface.interact_core = original_interact
    profile = namespace['nd_profile']
    owner, root = object(), object()
    try:
        with namespace['nd_input_render_scope']():
            assert namespace['nd_profile'] is profile
            assert interface.draw_screen(owner, root_widget=root, draw=True) is result
            assert namespace['nd_input_rendered_root'] is root
            assert namespace['nd_input_rendered_context'] is state.context
            assert interface.interact_core(owner, 'argument', token=result) is result
            if failure == 'body':
                raise EngineControl()
    except EngineControl:
        assert failure is not None
        assert namespace['nd_input_rendered_root'] is None
        assert namespace['nd_input_rendered_context'] is None
    else:
        assert failure is None
    assert interface.draw_screen is original_draw
    assert interface.interact_core is original_interact
    assert calls[0] == ('draw', owner, root, (), {'draw': True})
    assert len(calls) == (1 if failure == 'draw' else 2)
    if len(calls) == 2:
        assert calls[1] == ('interact', owner, ('argument',), {'token': result})


def test_input_driver_parent_draw_recovers_without_profiler(tmp_path, monkeypatch):
    import sys
    namespace, state, _ = _input_driver_fixture(tmp_path)
    interface = namespace['renpy'].display.core.Interface
    interface.draw_screen = lambda owner, root_widget: None
    interface.interact_core = lambda owner: None
    parent = state.context
    namespace['nd_input_native_phase'] = 2
    with namespace['nd_input_render_scope']():
        state.context = object()  # Preferences owns a distinct context.
        interface.interact_core(None)
        interface.draw_screen(None, state.root)
        monkeypatch.setattr(sys, 'getprofile', lambda: None)
        assert namespace['nd_input_ready']() is None
        state.context = parent
        interface.interact_core(None)
        assert namespace['nd_input_ready']() is None
        interface.draw_screen(None, state.root)
        assert namespace['nd_input_ready']() is state.widget
        namespace['nd_input_tick']()
    assert state.events == [('key', 'BACKSPACE', False), ('key', 'BACKSPACE', True)]


def test_input_driver_scope_does_not_replace_foreign_method_or_cli_methods(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    interface = namespace['renpy'].display.core.Interface
    draw, interact = interface.draw_screen, interface.interact_core
    namespace['nd_driver'] = 'cli'
    with namespace['nd_input_render_scope']():
        assert interface.draw_screen is draw and interface.interact_core is interact
    namespace['nd_driver'] = 'native'
    foreign = lambda *args: None
    with pytest.raises(AssertionError, match='were replaced'):
        with namespace['nd_input_render_scope']():
            interface.draw_screen = foreign
    assert interface.draw_screen is foreign
    assert interface.interact_core is interact
    assert namespace['nd_input_rendered_root'] is None
    assert namespace['nd_input_rendered_context'] is None


@pytest.mark.parametrize('reason', ['not_rendered', 'not_editable', 'child_context', 'no_field', 'wrong_type'])
def test_input_driver_waits_for_native_field_readiness(tmp_path, reason):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    if reason == 'not_rendered':
        state.sdl.text_input = False
    elif reason == 'not_editable':
        state.widget.editable = False
    elif reason == 'child_context':
        state.context = object()
    elif reason == 'no_field':
        state.screens.clear()
    else:
        state.widget = object()
    for _ in range(60):  # Longer than the old 15-periodic-callback guess.
        namespace['nd_input_tick']()
    assert state.events == []
    assert namespace['nd_input_key_index'] == 0


def test_input_driver_posts_once_until_native_edit_acknowledged(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    tick = namespace['nd_input_tick']
    tick()
    for _ in range(60):
        tick()
    assert state.events == [('key', 'BACKSPACE', False), ('key', 'BACKSPACE', True)]
    assert state.widget.content == 'default-secret'  # No fixture field writes.
    assert namespace['nd_input_key_index'] == 0
    state.widget.content = state.widget.content[:-1]
    state.widget.caret_pos -= 1
    tick()
    assert namespace['nd_input_key_index'] == 1
    assert len(state.events) == 2
    tick()
    assert len(state.events) == 4


def test_input_driver_native_ack_sequence_preserves_exact_events(tmp_path):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    tick = namespace['nd_input_tick']
    consumed = 0
    for _ in range(200):
        tick()
        events = state.events[consumed:]
        consumed = len(state.events)
        for kind, value, up in events:
            if up:
                continue
            if kind == 'text':
                state.widget.content += value
                state.widget.caret_pos += 1
            elif value == 'BACKSPACE':
                state.widget.content = state.widget.content[:-1]
                state.widget.caret_pos -= 1
            elif value == 'RETURN':
                expected = ('submitted-secret', 'next')[namespace['nd_input_completed']]
                assert state.widget.content == expected
                namespace['nd_input_completed'] += 1
                state.widget = type(state.widget)('')
        if namespace['nd_input_completed'] == 2:
            break
    assert namespace['nd_input_completed'] == 2
    assert state.events == ([('key', 'BACKSPACE', up) for _ in range(14) for up in (False, True)]
        + [('text', char, up) for char in 'submitted-secret' for up in (False, True)]
        + [('key', 'RETURN', up) for up in (False, True)]
        + [('text', char, up) for char in 'next' for up in (False, True)]
        + [('key', 'RETURN', up) for up in (False, True)])


@pytest.mark.parametrize('after_post', [False, True])
def test_input_driver_refuses_unexpected_caret_progress(tmp_path, after_post):
    namespace, state, _ = _input_driver_fixture(tmp_path)
    namespace['nd_input_native_phase'] = 2
    if after_post:
        namespace['nd_input_tick']()
    state.widget.caret_pos = 0
    before = list(state.events)
    with pytest.raises(AssertionError, match='length/caret'):
        namespace['nd_input_tick']()
    assert state.events == before


def test_input_driver_retries_unobserved_preferences_click(tmp_path):
    namespace, state, focus = _input_driver_fixture(tmp_path)
    focus('prefs')
    tick = namespace['nd_input_tick']
    # A posted native gesture need not be consumed. No fake action opens the
    # child here; the real driver must keep observing and retrying mouse input.
    for _ in range(30):
        tick()
    assert sum(kind == 'up' for kind, _ in state.events) >= 2
    assert namespace['nd_input_native_phase'] == 0
    assert namespace['nd_input_prefs_seen'] is False
    state.context = object()
    state.screens = {'preferences'}
    focus('return')
    tick()
    assert namespace['nd_input_native_phase'] == 1
    assert namespace['nd_input_prefs_seen'] is True


def test_input_driver_waits_for_parent_resume_after_return(tmp_path):
    namespace, state, focus = _input_driver_fixture(tmp_path)
    parent = state.context
    state.context = object()
    state.screens = {'preferences'}
    focus('return')
    tick = namespace['nd_input_tick']
    for _ in range(40):
        tick()
    assert sum(kind == 'up' for kind, _ in state.events) >= 2
    assert namespace['nd_input_native_phase'] == 1
    state.context = parent
    state.screens = {'input'}
    tick()
    assert namespace['nd_input_native_phase'] == 2


@pytest.mark.parametrize('partial_ticks,change_kind', [(1, True), (2, True), (2, False)])
def test_input_driver_never_finishes_old_gesture_at_new_target(tmp_path, partial_ticks, change_kind):
    namespace, state, focus = _input_driver_fixture(tmp_path)
    old_kind, new_kind = ('start', 'prefs') if change_kind else ('return', 'return')
    focus(old_kind, x=10)
    click = namespace['nd_input_click']
    for _ in range(partial_ticks):
        assert click(old_kind) is False
    state.context = object()
    focus(new_kind, x=200)
    assert click(new_kind) is False
    for _ in range(10):
        if click(new_kind):
            break
    else:
        pytest.fail('New target never received a complete pointer gesture')
    assert state.events[-3:] == [('move', (220, 30)), ('down', (220, 30)), ('up', (220, 30))]


@pytest.mark.parametrize('deferred_ticks', [1, 5])
def test_nvl_native_driver_waits_for_observed_key_activation(deferred_ticks):
    import textwrap
    from types import SimpleNamespace as NS

    events = []
    class ChoiceReturn:
        value = 5

    namespace = dict(
        renpy=NS(display=NS(focus=NS(get_focused=lambda: NS(action=NS(value=5))))),
        nd_control_key=lambda symbol, up=False, attempt=None: events.append((symbol, up)),
        nd_current={'case': 'nvl_absent_fresh', 'native_activations': []},
        nd_driver='cli', ChoiceReturn=ChoiceReturn, nd_write=lambda: None)
    namespace['renpy'].ui = NS(ChoiceReturn=ChoiceReturn)
    namespace['renpy'].display.focus.get_focused = lambda: NS(action=ChoiceReturn())
    path = Path(__file__).resolve().parents[1] / 'tools/native_differential/nvl_fixture.rpy'
    source = path.read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1].split('\nscreen ', 1)[0]
    exec(compile(textwrap.dedent(source), str(path), 'exec'), namespace)
    namespace.update(nd_nvl_click_phase=1, nd_nvl_settle_ticks=4)
    tick = namespace['nd_nvl_native_tick']
    tick()
    assert events == [('RETURN', False)]
    # The engine queues test input. Timer callbacks can run again before the
    # button consumes Enter, so posting key-up cannot complete the gesture.
    for _ in range(deferred_ticks):
        tick()
    assert events == [('RETURN', False)]
    assert namespace['nd_nvl_click_phase'] == 2
    namespace['nd_current']['native_activations'].append(dict(
        value=5, test_event=True, key=13, eventnames=None, controller=None,
        phase=namespace['nd_nvl_click_phase']))
    tick()
    tick()
    assert events == [('RETURN', False), ('RETURN', True)]
    assert namespace['nd_nvl_click_phase'] == 3


@pytest.mark.parametrize('loss', ['discarded_motion', 'invalidated_focus'])
@pytest.mark.parametrize('recover_focus', [False, True])
def test_nvl_native_driver_reacquires_focus_after_redraw(loss, recover_focus):
    import textwrap
    from types import SimpleNamespace as NS

    class Viewport:
        pass

    class ChoiceReturn:
        value = 5

    target = NS(action=ChoiceReturn())
    state = NS(position=None, focused=None, pending_motion=[], keys=[])

    def move(x, y):
        # SDK testmouse suppresses same-coordinate motion, even if a restart
        # discarded the event or subsequently changed native focus.
        position = (x, y)
        if position != state.position:
            state.pending_motion.append(position)
        state.position = position

    def reset():
        state.position = None

    focus_list = [NS(widget=Viewport()), NS(widget=target, x=100, y=100, w=700, h=100)]
    namespace = dict(
        renpy=NS(display=NS(viewport=NS(Viewport=Viewport),
                           focus=NS(focus_list=focus_list, get_focused=lambda: state.focused))),
        nd_mouse=NS(move_mouse=move, reset=reset),
        nd_control_key=lambda symbol, up=False, attempt=None: state.keys.append((symbol, up)),
        nd_current={'case': 'nvl_absent_fresh', 'native_activations': []},
        nd_driver='cli', ChoiceReturn=ChoiceReturn, nd_write=lambda: None)
    namespace['renpy'].ui = NS(ChoiceReturn=ChoiceReturn)
    path = Path(__file__).resolve().parents[1] / 'tools/native_differential/nvl_fixture.rpy'
    source = path.read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1].split('\nscreen ', 1)[0]
    exec(compile(textwrap.dedent(source), str(path), 'exec'), namespace)
    namespace['nd_nvl_phase'] = 'restored'
    tick = namespace['nd_nvl_native_tick']
    tick()
    assert state.pending_motion == [(450, 150)]
    state.pending_motion.clear()
    if loss == 'invalidated_focus':
        state.focused = target
        state.focused = NS(action=NS(value=6))
    # An observation callback cannot itself focus the target or deliver input.
    for _ in range(5):
        tick()
    assert state.keys == []
    tick()
    assert state.pending_motion == [(450, 150)]
    state.pending_motion.clear()
    state.focused = target if recover_focus else None
    for _ in range(5):
        tick()
    if not recover_focus:
        assert state.keys == []
        return
    assert state.keys == [('RETURN', False)]
    for _ in range(10):
        tick()
    assert state.keys == [('RETURN', False)]
    # Only the eventual engine action permits key release and completion.
    namespace['nd_current']['native_activations'].append(dict(
        value=5, test_event=True, key=13, phase=2))
    tick()
    tick()
    assert state.keys == [('RETURN', False), ('RETURN', True)]


def _nvl_dispatch_fixture():
    import textwrap
    from types import SimpleNamespace as NS

    class ChoiceReturn:
        value = 5

        def __call__(self):
            return self.value

    target = NS(action=ChoiceReturn())
    state = NS(keys=[], resets=0, writes=0, key_error=False)

    def key_handler(ev):
        if state.key_error:
            raise RuntimeError('engine dispatch fault')

    def reset():
        state.resets += 1

    def write():
        state.writes += 1

    namespace = dict(ChoiceReturn=ChoiceReturn, nd_driver='native',
        nd_current=dict(case='nvl_absent_fresh', native_activations=[]),
        nd_button_event_code=object(), nd_code=lambda method: method.__code__,
        nd_control_key=lambda symbol, up=False, attempt=None: state.keys.append((up, attempt)),
        nd_mouse=NS(reset=reset), nd_write=write,
        renpy=NS(ui=NS(ChoiceReturn=ChoiceReturn), display=NS(
            behavior=NS(run=lambda action: action()),
            focus=NS(get_focused=lambda: target, key_handler=key_handler))))
    path = Path(__file__).resolve().parents[1] / 'tools/native_differential/nvl_fixture.rpy'
    source = path.read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1].split('\nscreen ', 1)[0]
    # SDK6 can disable Python assertions. Safety limits must survive -O.
    exec(compile(textwrap.dedent(source), str(path), 'exec', optimize=2), namespace)

    def submit():
        namespace.update(nd_nvl_click_phase=1, nd_nvl_settle_ticks=4)
        namespace['nd_nvl_native_tick']()
        token = namespace['nd_nvl_input_attempt']['token']
        ev = NS(nd_attempt=token, test=True)
        frame = NS(f_code=namespace['nd_button_event_code'], f_locals=dict(self=target, ev=ev))
        return ev, frame

    return namespace, state, target, submit


@pytest.mark.parametrize('kind', ['compound', 'subclass', 'wrong_value'])
def test_nvl_recovery_requires_the_owned_bare_action(kind):
    namespace, state, target, submit = _nvl_dispatch_fixture()
    if kind == 'compound':
        target.action = [target.action]
        # Its value is intentionally unavailable: focus revalidation refuses
        # before the stricter submission check, and no key is posted.
        namespace['nd_mouse'].reset = lambda: None
        namespace.update(nd_nvl_click_phase=1, nd_nvl_settle_ticks=4)
        namespace['nd_nvl_native_tick']()
        assert state.keys == []
        return
    if kind == 'subclass':
        target.action = type('CustomReturn', (namespace['ChoiceReturn'],), {})()
        with pytest.raises(RuntimeError, match='owned bare ChoiceReturn'):
            submit()
    else:
        target.action.value = 4
        namespace.update(nd_nvl_click_phase=1, nd_nvl_settle_ticks=4)
        namespace['nd_nvl_native_tick']()
    assert state.keys == []


def test_nvl_witnessed_ignored_enter_reacquires_then_succeeds():
    namespace, state, target, submit = _nvl_dispatch_fixture()
    ev, frame = submit()
    profile = namespace['nd_nvl_input_profile']
    profile(frame, 'call', None)
    profile(frame, 'return', None)
    namespace['nd_nvl_native_tick']()
    assert state.resets == 0  # The rest of the event has not finished yet.
    namespace['nd_nvl_key_handler'](ev)
    namespace['nd_nvl_native_tick']()
    assert state.resets == 1
    assert namespace['nd_nvl_click_phase'] == 0
    assert [up for up, _ in state.keys] == [False, True]
    ev2, _ = submit()
    assert ev2.nd_attempt != ev.nd_attempt
    namespace['nd_current']['native_activations'].append(dict(value=5))
    namespace['nd_nvl_native_tick']()
    assert namespace['nd_nvl_click_phase'] == 3
    assert state.resets == 1
    assert len(namespace['nd_current']['native_input_submissions']) == 2
    assert [row['event'] for row in namespace['nd_current']['native_input_ledger']][:5] == [
        'submitted', 'button_dispatch', 'button_returned_none', 'dispatch_finished',
        'released_after_witnessed_nonexecution']


def test_nvl_three_witnessed_refusals_exhaust_without_fourth_key():
    namespace, state, _, submit = _nvl_dispatch_fixture()
    for count in range(3):
        ev, frame = submit()
        namespace['nd_nvl_input_profile'](frame, 'call', None)
        namespace['nd_nvl_input_profile'](frame, 'return', None)
        namespace['nd_nvl_key_handler'](ev)
        if count < 2:
            namespace['nd_nvl_native_tick']()
        else:
            with pytest.raises(RuntimeError, match='exhausted three'):
                namespace['nd_nvl_native_tick']()
    assert [up for up, _ in state.keys] == [False, True] * 3
    assert state.resets == 2


@pytest.mark.parametrize('missing', [
    'dispatch', 'button', 'return', 'token', 'test_tag', 'widget',
    'changed_action', 'action_called', 'chrome_action', 'exception', 'activation', 'wrong_activation'])
def test_nvl_enter_never_retries_an_unproven_outcome(missing):
    from types import SimpleNamespace as NS

    namespace, state, target, submit = _nvl_dispatch_fixture()
    ev, frame = submit()
    profile = namespace['nd_nvl_input_profile']
    if missing == 'token':
        ev.nd_attempt = 'foreign'
    if missing == 'test_tag':
        ev.test = False
    if missing == 'widget':
        frame.f_locals['self'] = NS(action=target.action)
    if missing != 'button':
        profile(frame, 'call', None)
    if missing != 'return':
        profile(frame, 'return', None)
    if missing == 'changed_action':
        target.action = namespace['ChoiceReturn']()
    if missing == 'action_called':
        action_frame = NS(f_code=namespace['ChoiceReturn'].__call__.__code__)
        profile(action_frame, 'call', None)
    if missing == 'chrome_action':
        caller = NS(f_locals=dict(ev=ev), f_back=None)
        action_frame = NS(f_code=namespace['renpy'].display.behavior.run.__code__,
            f_back=caller, f_locals=dict(action=lambda: None))
        profile(action_frame, 'call', None)
    if missing == 'exception':
        state.key_error = True
        with pytest.raises(RuntimeError, match='engine dispatch fault'):
            namespace['nd_nvl_key_handler'](ev)
    elif missing != 'dispatch':
        namespace['nd_nvl_key_handler'](ev)
    if missing in ('activation', 'wrong_activation'):
        namespace['nd_current']['native_activations'].append(dict(value=5 if missing == 'activation' else 4))
    for _ in range(30):
        namespace['nd_nvl_native_tick']()
    assert state.resets == 0
    assert len(namespace['nd_current']['native_input_submissions']) == 1
    assert len([up for up, _ in state.keys if not up]) == 1


def test_nvl_none_action_is_an_engine_noop_not_an_execution():
    from types import SimpleNamespace as NS
    namespace, state, _, submit = _nvl_dispatch_fixture()
    ev, frame = submit()
    profile = namespace['nd_nvl_input_profile']
    caller = NS(f_locals=dict(ev=ev), f_back=None)
    noop = NS(f_code=namespace['renpy'].display.behavior.run.__code__,
        f_back=caller, f_locals=dict(action=None))
    profile(noop, 'call', None)
    profile(frame, 'call', None)
    profile(frame, 'return', None)
    namespace['nd_nvl_key_handler'](ev)
    namespace['nd_nvl_native_tick']()
    assert state.resets == 1


@pytest.mark.parametrize('parameter', ['action', 'var'])
@pytest.mark.parametrize('kind', ['none', 'own_timer', 'other_timer'])
def test_nvl_tagged_event_distinguishes_sampler_from_real_actions(parameter, kind):
    from types import SimpleNamespace as NS
    namespace, state, _, submit = _nvl_dispatch_fixture()
    functions = {}
    exec('def run(%s):\n    pass\n' % parameter, functions)
    namespace['renpy'].display.behavior.run = functions['run']
    namespace['Function'] = lambda fn, **kw: NS(callable=fn, kwargs=kw)
    own = namespace['nd_nvl_get_sample_action']()
    assert namespace['nd_nvl_get_sample_action']() is own
    action = None if kind == 'none' else own if kind == 'own_timer' else NS(callable=lambda: None)
    ev, button_frame = submit()
    profile = namespace['nd_nvl_input_profile']
    caller = NS(f_locals=dict(ev=ev), f_back=None)
    frame = NS(f_code=functions['run'].__code__, f_locals={parameter: action}, f_back=caller)
    profile(frame, 'call', None)
    profile(button_frame, 'call', None)
    profile(button_frame, 'return', None)
    namespace['nd_nvl_key_handler'](ev)
    namespace['nd_nvl_native_tick']()
    assert state.resets == (0 if kind == 'other_timer' else 1)


@pytest.mark.parametrize('engine', ['6.99.4', '7.4.11', '8.5.2'])
@pytest.mark.parametrize('owned_sampler', [True, False])
def test_real_sdk_timer_on_tagged_key_only_exempts_owned_sampler(engine, owned_sampler):
    import sys
    from test_timed_choices import native_timer
    namespace, state, _, submit = _nvl_dispatch_fixture()
    ev, frame = submit()
    ev.type, ev.modal = 2, False  # A key event, deliberately not TIMEEVENT.
    samples = []
    sampler = lambda: samples.append('sample')
    namespace['nd_nvl_sample_timer_action'] = sampler if owned_sampler else object()
    def run(var):
        return var()
    namespace['renpy'].display.behavior.run = run
    timer = native_timer(engine, repeat=True, delay=.05)
    timer.types['run'] = run
    timer.renpy.run = run
    timer.timer.function = sampler
    timer.timer.event(ev, 0, 0, 0)
    previous = sys.getprofile()
    try:
        sys.setprofile(namespace['nd_nvl_input_profile'])
        timer.timer.event(ev, 0, 0, .06)
    finally:
        sys.setprofile(previous)
    assert samples == ['sample']
    namespace['nd_nvl_input_profile'](frame, 'call', None)
    namespace['nd_nvl_input_profile'](frame, 'return', None)
    namespace['nd_nvl_key_handler'](ev)
    namespace['nd_nvl_native_tick']()
    assert state.resets == int(owned_sampler)


@pytest.mark.parametrize('owned_adjustment', [True, False])
def test_nvl_stimulus_observes_native_scroll_before_next_timer(tmp_path, owned_adjustment):
    import ast
    import json
    import textwrap
    from types import SimpleNamespace as NS

    class Viewport:
        pass
    viewport = Viewport()
    viewport.yadjustment = NS(range=900, page=300, value=340)
    restarts = []
    namespace = dict(
        renpy=NS(display=NS(viewport=NS(Viewport=Viewport),
                           focus=NS(focus_list=[NS(widget=viewport)])),
                 restart_interaction=lambda: restarts.append(True)),
        nd_probe_root=str(tmp_path), nd_json=json, nd_write=lambda: None,
        nd_driver='cli', nd_current=dict(case='nvl_transform_rebuild', complete=False, events=[]),
        nd_adjustment_change_code=object(), nd_button_event_code=object(), nd_release_code=object())
    root = Path(__file__).resolve().parents[1] / 'tools/native_differential'
    source = (root / 'nvl_fixture.rpy').read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1].split('\nscreen ', 1)[0]
    exec(compile(textwrap.dedent(source), str(root / 'nvl_fixture.rpy'), 'exec'), namespace)
    source = (root / 'fixture.rpy').read_text(encoding='utf-8').split('init 999 python:\n', 1)[1].split('\nscreen ', 1)[0]
    function = next(node for node in ast.parse(textwrap.dedent(source)).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'nd_profile')
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(root / 'fixture.rpy'), 'exec'), namespace)
    owner = viewport.yadjustment if owned_adjustment else NS(range=900, page=300, value=340)
    frame = NS(f_code=namespace['nd_adjustment_change_code'], f_locals={'self': owner})
    namespace['nd_profile'](frame, 'return', None)
    # No timer has run: a fast act must not outrun the intended rebuild.
    assert namespace['nd_current']['events'] == ([['stimulus', 'nvl_transform_rebuild']] if owned_adjustment else [])
    assert restarts == ([True] if owned_adjustment else [])


@pytest.mark.parametrize('case', ['nvl_transform_rebuild', 'nvl_absent_fresh'])
def test_nvl_late_observation_waits_for_actual_rebuild(tmp_path, case):
    import ast
    import json
    import textwrap
    from types import SimpleNamespace as NS

    class Viewport:
        def __init__(self):
            self.yadjustment = NS(range=900, page=300, value=900)

    viewport = Viewport()
    focus = [NS(widget=viewport)]
    finished = []
    player = NS(enabled=True)
    request = NS(obs_start=100., obs_deadline=190., obs_last_progress=100.,
                 is_input=False, external_mode=False, scroll_owner=None,
                 focus_applied=False, choice_scrolled=False, choice_len=10,
                 obs_target=5)
    namespace = dict(
        renpy=NS(display=NS(viewport=NS(Viewport=Viewport), focus=NS(focus_list=focus)),
                 restart_interaction=lambda: None, display_menu=lambda *a, **kw: 5),
        nd_probe_root=str(tmp_path), nd_json=json, nd_write=lambda: None,
        nd_driver='cli', nd_case=case, nd_current=dict(case=case, complete=False, events=[]),
        vnf_player=player, _vnf_request=request, _vnf_time=NS(time=lambda: 101.), _vnf_clock=lambda: 101.,
        _vnf_menu_is_current=lambda: True, _vnf_choice_scroll_guard=lambda: True,
        _vnf_autoskip_request_blocker=lambda: None, _vnf_nvl_scroll_in_progress=lambda: False,
        _vnf_finish_observation=lambda: finished.append(True))
    root = Path(__file__).resolve().parents[1]
    fixture = root / 'tools/native_differential/nvl_fixture.rpy'
    source = fixture.read_text(encoding='utf-8').split('init 1000 python:\n', 1)[1].split('\nscreen ', 1)[0]
    exec(compile(textwrap.dedent(source), str(fixture), 'exec'), namespace)
    # Execute the actual menu setup, including its pacing values. The old
    # fixture set .8 here, so this late callback finished on its first scroll.
    source = (root / 'tools/native_differential/fixture.rpy').read_text(encoding='utf-8')
    setup = source.split("            elif nd_case.startswith('nvl_'):\n", 1)[1].split('            elif ', 1)[0]
    exec(compile(textwrap.dedent(setup), '<nvl menu setup>', 'exec'), namespace)
    _load_observation_executor(namespace)

    def highlight(_):
        viewport.yadjustment.value = 340
        namespace['nd_nvl_sample']()
        request.choice_scrolled = True
    namespace['_vnf_highlight_choice'] = highlight
    tick = namespace['_vnf_execute_observation']
    tick()
    assert finished == []
    assert namespace['nd_nvl_phase'] == 'changed'
    # A requested redraw alone is not evidence. Even another late callback
    # with the old render must wait for the real rebuilt viewport.
    tick()
    assert finished == []
    if case == 'nvl_absent_fresh':
        focus[:] = []
        namespace['nd_nvl_sample']()
        assert finished == []
        assert namespace['nd_nvl_phase'] == 'changed'
        namespace['nd_nvl_sample']()
        assert namespace['nd_nvl_phase'] == 'returning'
    focus[:] = [NS(widget=Viewport())]
    namespace['nd_nvl_sample']()
    tick()
    assert finished == [True]
    assert namespace['nd_nvl_evidence'][-1]['event'] == 'rebuilt'
    assert namespace['nd_nvl_evidence'][-1]['fresh_adjustment'] is True


def _scroll_fixture_observer(tmp_path):
    import ast
    import json
    import textwrap
    from types import SimpleNamespace as NS

    class Adjustment:
        def change(self, value):
            self.value = value

    adjustment = Adjustment()
    adjustment.value = 0
    row = dict(max=0, last=0, samples=80, phase=1, focus_count=7,
               claim_seen=False, claim_samples=0, claim_lost_while_pending=False)
    screens = {'nvl': NS(widgets={'cvp': NS(yadjustment=adjustment)})}
    state = NS(profile=None)
    namespace = dict(
        sc_root=str(tmp_path), sc_json=json, sc_phase=1, sc_obs={'nvl': row},
        sc_profile_active=False, sc_previous_profile=None,
        sc_adjustment_change_code=Adjustment.change.__code__,
        sc_sys=NS(getprofile=lambda: state.profile,
                  setprofile=lambda value: setattr(state, 'profile', value)),
        _vnf_request=NS(obs_start=100., is_input=False),
        _owned_engine=NS(display=NS(
            screen=NS(get_screen=lambda name: screens.get(name)),
            behavior=NS(Adjustment=Adjustment))))
    path = Path(__file__).resolve().parents[1] / 'tools/fixtures/nvl_scroll.rpy'
    source = path.read_text(encoding='utf-8').split('init -10001 python:\n', 1)[1].split('\ninit 500:', 1)[0]
    functions = [node for node in ast.parse(textwrap.dedent(source)).body
                 if isinstance(node, ast.FunctionDef)]
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), namespace)
    frame = NS(f_code=Adjustment.change.__code__, f_locals={'self': adjustment})
    return namespace, frame, adjustment, row, screens, state


def test_scroll_fixture_records_native_write_between_timer_samples(tmp_path):
    import json

    namespace, frame, adjustment, row, _, _ = _scroll_fixture_observer(tmp_path)
    before = dict(row)
    adjustment.change(602)
    namespace['sc_profile'](frame, 'return', None)
    assert row == dict(before, max=602)
    assert json.loads((tmp_path / 'scroll_obs.json').read_text())['nvl'] == row
    # A transient write followed by a reset must still fail the external
    # zero-scroll oracle; no timer or VPGrid claim sample was invented.
    adjustment.change(0)
    namespace['sc_profile'](frame, 'return', None)
    assert row == dict(before, max=602)


@pytest.mark.parametrize('mismatch', [
    'adjustment', 'phase', 'no_row', 'no_screen', 'input', 'inactive', 'code', 'event'])
def test_scroll_fixture_ignores_unrelated_changes(tmp_path, mismatch):
    from types import SimpleNamespace as NS

    namespace, frame, adjustment, row, screens, _ = _scroll_fixture_observer(tmp_path)
    event = 'return'
    if mismatch == 'adjustment':
        frame.f_locals['self'] = NS(value=602)
    elif mismatch == 'phase':
        namespace['sc_phase'] = 2
    elif mismatch == 'no_row':
        namespace['sc_obs'].clear()
    elif mismatch == 'no_screen':
        screens.clear()
    elif mismatch == 'input':
        namespace['_vnf_request'].is_input = True
    elif mismatch == 'inactive':
        namespace['_vnf_request'].obs_start = None
    elif mismatch == 'code':
        frame.f_code = object()
    elif mismatch == 'event':
        event = 'call'
    before = dict(row)
    adjustment.change(602)
    namespace['sc_profile'](frame, event, None)
    assert row == before
    assert not (tmp_path / 'scroll_obs.json').exists()


def test_scroll_fixture_profiler_has_owned_lifetime(tmp_path):
    namespace, _, _, _, _, state = _scroll_fixture_observer(tmp_path)
    namespace['sc_start_observer']()
    assert state.profile is namespace['sc_profile']
    namespace['sc_stop_observer']()
    assert state.profile is None and namespace['sc_profile_active'] is False
    foreign = object()
    state.profile = foreign
    with pytest.raises(AssertionError, match='another profiler'):
        namespace['sc_start_observer']()
    namespace['sc_stop_observer']()
    assert state.profile is foreign


@pytest.mark.parametrize('first_tick_delay', [.1, 1.3])
@pytest.mark.parametrize('retain_claim', [False, True])
def test_vpgrid_fixture_waits_for_observed_claim(tmp_path, first_tick_delay, retain_claim):
    import ast
    import json
    import textwrap
    from types import SimpleNamespace as NS

    root = Path(__file__).resolve().parents[1]
    fixture = (root / 'tools/fixtures/nvl_scroll.rpy').read_text(encoding='utf-8')
    setup = fixture.split('label start:\n    python:\n', 1)[1].split('\n    if sc_grid:', 1)[0]
    functions = ast.parse(textwrap.dedent(fixture.split('init -10001 python:\n', 1)[1].split('\ninit 500:', 1)[0]))
    clock, finished = [100. + first_tick_delay], []
    adjustment, target = NS(value=391., range=431.), object()
    viewport = NS(yadjustment=adjustment)
    row = dict(max=391., last=391., range=431., samples=29, phase=1,
               claim_seen=False, claim_samples=0, claim_lost_while_pending=False)
    request = NS(obs_start=100., obs_deadline=190., obs_last_progress=100.,
        is_input=False, external_mode=False, obs_target=13, scroll_owner=object(),
        focus_applied=False, scroll_correction=False, choice_scrolled=False,
        choice_len=10, scroll_claim=None)
    player = NS(enabled=True)
    namespace = dict(vnf_player=player, sc_grid=True, sc_phase=1, sc_grid_primed=True,
        sc_obs={'nvl': row}, sc_root=str(tmp_path), sc_json=json,
        sc_start_observer=lambda: None, _vnf_request=request,
        _owned_engine=NS(display=NS(focus=NS(focus_list=[NS(widget=target)]))),
        renpy=NS(get_widget=lambda name, key: viewport if key == 'cvp' else target),
        _vnf_time=NS(time=lambda: clock[0]), _vnf_clock=lambda: clock[0], _vnf_menu_is_current=lambda: True,
        _vnf_choice_scroll_guard=lambda: True, _vnf_autoskip_request_blocker=lambda: None,
        _vnf_nvl_scroll_in_progress=lambda: False,
        _vnf_EndInteraction=type('EndInteraction', (Exception,), {}), _VNF_CONTROL_EXCEPTIONS=())

    def highlight(_):
        adjustment.value = 427.
        request.scroll_claim = {'adj': adjustment} if retain_claim else None
        request.choice_scrolled = request.focus_applied = request.scroll_correction = True

    def finish():
        finished.append(clock[0])
        request.scroll_claim = None
        request.obs_start = None

    namespace.update(_vnf_highlight_choice=highlight, _vnf_finish_observation=finish,
                     _vnf_release_choice_scroll=lambda: None)
    exec(compile(textwrap.dedent(setup), '<actual scroll fixture setup>', 'exec'), namespace)
    _load_observation_executor(namespace)
    exec(compile(ast.Module(body=[node for node in functions.body if isinstance(node, ast.FunctionDef)
        and node.name in ('sc_rec', 'sc_write_obs')], type_ignores=[]), '<actual scroll sampler>', 'exec'), namespace)
    tick, sample = namespace['_vnf_execute_observation'], namespace['sc_rec']
    tick()
    assert finished == []  # The old .8 s fixture finishes immediately at +1.3 s.
    sample('nvl')
    tick()
    assert finished == []
    sample('nvl')
    clock[0] += 1.
    tick()
    assert finished == ([clock[0]] if retain_claim else [])
    assert row['claim_samples'] == (2 if retain_claim else 0)
    assert player.choice_delay_offset_scroll == (0 if retain_claim else 91)
    assert 'error' not in namespace['sc_obs']


def test_owned_fixture_safe_mode_flag_reaches_engine_not_script_api(monkeypatch):
    """Ren'Py scripts start with renpy.exports, not the engine module, as renpy."""
    import ast
    import sys
    import textwrap
    from types import ModuleType, SimpleNamespace

    root = Path(__file__).resolve().parents[1]
    paths = [root / 'tools/native_differential/fixture.rpy',
             root / 'tools/probe_dialog_return_native.py',
             *[path for path in [root / 'tools/verify_launch_containment.py'] if path.exists()],
             *sorted((root / 'tools/fixtures').glob('*.rpy'))]
    checked = []
    for path in paths:
        source = path.read_text(encoding='utf-8')
        if 'safe_mode_checked = True' not in source:
            continue
        lines = source.splitlines()
        stop = next(i for i, line in enumerate(lines) if 'safe_mode_checked = True' in line)
        start = max(i for i, line in enumerate(lines[:stop]) if line.startswith('init ') and line.endswith('python:'))
        statements = ast.parse(textwrap.dedent('\n'.join(lines[start + 1:stop + 1]))).body
        engine = ModuleType('renpy')
        engine.safe_mode_checked = False
        script_api = SimpleNamespace()
        namespace = {'renpy': script_api}
        monkeypatch.setitem(sys.modules, 'renpy', engine)
        # Execute the fixture's real import and flag write, keeping unrelated
        # file I/O and game setup out of this namespace-resolution check.
        selected = [node for node in statements if
                    isinstance(node, ast.Import) and any(alias.name == 'renpy' for alias in node.names)]
        selected.append(statements[-1])
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), 'exec'), namespace)
        assert engine.safe_mode_checked is True, str(path)
        assert not hasattr(script_api, 'safe_mode_checked'), str(path)
        checked.append(path)
    assert root / 'tools/native_differential/fixture.rpy' in checked
    containment = root / 'tools/verify_launch_containment.py'
    assert containment in checked or not containment.exists()


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('initial', [None, '{"count":'])
def test_fixture_snapshot_waits_only_for_complete_json(tmp_path, monkeypatch, asynchronous, initial):
    import asyncio
    from tools.native_differential import observations
    path = tmp_path / 'snapshot.json'
    if initial is not None:
        path.write_text(initial)
    sleeps = []
    def finish(_):
        sleeps.append(True)
        # Bad semantic evidence must reach the oracle unchanged, not be polled
        # until its value becomes a passing count.
        path.write_text('{"count": 0}')
    async def finish_async(delay):
        finish(delay)
    monkeypatch.setattr(observations.time, 'sleep', finish)
    monkeypatch.setattr(observations.asyncio, 'sleep', finish_async)
    result = (asyncio.run(observations.read_complete_async(path)) if asynchronous
              else observations.read_complete(path))
    assert result == {'count': 0} and len(sleeps) == 1
    path.write_text('null')
    result = (asyncio.run(observations.read_complete_async(path)) if asynchronous
              else observations.read_complete(path))
    assert result is None and len(sleeps) == 1  # Valid JSON, invalid fixture: do not conceal it.
    with pytest.raises(TimeoutError, match='No complete fixture JSON'):
        if asynchronous:
            asyncio.run(observations.read_complete_async(path, timeout=0))
        else:
            observations.read_complete(path, timeout=0)


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('case', ['hover_escape', 'hover_compound'])
def test_hover_driver_waits_for_publication_without_repeating_actions(tmp_path, monkeypatch, case):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools import run_native_differential as runner
    monkeypatch.setattr(runner, 'read_observation', lambda _: {'returned': True, 'unhovered': 1})
    calls, finish_polls = [], []
    async def call(name, args):
        calls.append((name, args))
        if name == 'state':
            labels = ['Sword']
            prior_actions = [a['target'] for n, a in calls if n == 'act']
            if ('Open nested menu' if case == 'hover_compound' else 'Sword') in prior_actions:
                finish_polls.append(True)
                if len(finish_polls) >= 3:
                    labels.append('Finish hover probe')
            # Named navigation is public but deliberately not numbered.
            return {'controls': [{'label': label} for label in labels],
                    'buttons': {'navigation': ['Open nested menu']}}
        assert name == 'act'
        if args['target'] == 'Finish hover probe':
            assert len(finish_polls) >= 3
        return dict(success=True, transaction_state='settled', click_executed=True,
                    action_nonce=args['action_nonce'])
    run = SimpleNamespace(driver='mcp', case=case, project=tmp_path,
                          record={'receipts': []})
    asyncio.run(runner.Run.exercise_hover(run, call))
    expected = ['Sword'] + (['Open nested menu'] if case == 'hover_compound' else []) + ['Finish hover probe']
    assert [args['target'] for name, args in calls if name == 'act'] == expected
    assert len(run.record['receipts'][0]['steps']) == len(expected)
    # An unavailable public surface is still a hard failure, not an oracle skip.
    with pytest.raises(TimeoutError, match='was not published'):
        asyncio.run(runner.wait_for_control(call, 'Absent', timeout=0))


@needs_tool('run_native_differential.py')
def test_partial_fixture_write_is_retried_without_fabricating_callback_evidence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools import run_native_differential as runner
    path = tmp_path / 'hover.json'
    path.write_text('{"unhovered":')
    assert runner.read_observation(path) is None
    monkeypatch.setattr(runner.time, 'sleep', lambda _: path.write_text('{"unhovered": 0}'))
    # Zero is retained for the oracle to reject; waiting only repairs a partial
    # JSON read, never waits for a desired callback count.
    assert runner.wait_for(lambda: runner.read_observation(path), timeout=1) == {'unhovered': 0}


def key_runs():
    marks = dict(version='8.5.2.26010301', shim_present=False, profile_restored=True,
        cases=[dict(case='key_precedence', events=[['key', 'top_last']], complete=True, returned='top_last', quick_menu_present=True)])
    runs = {'native': dict(marks=marks, template_source_sha256={}, cleanup={'owned_process_cleanup_verified': True})}
    for driver in ('cli', 'mcp'):
        observed = deepcopy(marks)
        observed['shim_present'] = True
        runs[driver] = dict(marks=observed, quick_menu_seen=True, template_source_sha256={},
            cleanup={'owned_process_cleanup_verified': True},
            receipts=[dict(case='key_precedence', nonce=driver, controls={}, body=dict(
                action_nonce=driver, transaction_state='settled', success=True, binding_validation='matched'))])
    return runs


def test_input_oracle_requires_real_menus_native_completion_and_private_publication():
    runs = key_runs()
    for driver, run in runs.items():
        run['marks']['cases'] = [dict(case='input_covered_masked', complete=True,
            returned='input_done', events=[['password', True], ['next', True]],
            main_menu_seen=True, preferences_seen=True, input_completions=2, quick_menu_present=True, mask_supported=True)]
        if driver != 'native':
            run['receipts'] = [dict(case='input_covered_masked', nonce=None, controls={},
                body=dict(success=True, confirmed=True))]
            run['input_public'] = dict(covered={'pending': {'covered': True}},
                accepted=dict(accepted=True, input_pending=True, confirmed=False, success=False),
                resumed={'pending': {'prompt': 'Owned next name?'}}, masked_responses_checked=8, public_responses_checked=8)
    assert compare_runs(runs, 'input_covered_masked')['passed']
    for defect in ('no_menu', 'wrong_input', 'duplicate_input', 'false_success', 'old_prompt', 'leak'):
        bad = deepcopy(runs)
        row = bad['cli']['marks']['cases'][0]
        public = bad['cli']['input_public']
        if defect == 'no_menu': row['main_menu_seen'] = False
        elif defect == 'wrong_input': row['events'][0][1] = False
        elif defect == 'duplicate_input': row['input_completions'] = 3
        elif defect == 'false_success': public['accepted']['confirmed'] = True
        elif defect == 'old_prompt': public['resumed']['pending']['prompt'] = 'Owned password?'
        else: public['covered']['pending']['default'] = 'default-secret'
        with pytest.raises(AssertionError):
            compare_runs(bad, 'input_covered_masked')


def test_disabled_oracle_requires_inert_native_play_and_preserved_player_state():
    native = deepcopy(key_runs()['native'])
    native.update(receipts=[], network_attempts=[], launch_unchanged=True,
                  private_save_written=True, private_persistent_written=True)
    native['marks']['driver'] = 'native'
    row = native['marks']['cases'][0]
    row.update(case='disabled_containment', shim_enabled=False, save_directory_preserved=True,
               saved=True, pointer_clean=True, preferences=dict(text_cps=0, afm_time=15,
                    afm_enable=False, skip_unseen=False, transitions=2))
    disabled = deepcopy(native)
    disabled['marks'].update(shim_present=True, driver='disabled')
    runs = dict(native=native, disabled=disabled)
    assert compare_runs(runs, 'disabled_containment')['drivers'] == 2
    for defect in ('missing_shim', 'enabled', 'network', 'launch_claim', 'save_redirect',
                   'no_save', 'preference', 'wrong_key', 'receipt', 'no_cleanup'):
        bad = deepcopy(runs)
        run = bad['disabled']
        row = run['marks']['cases'][0]
        if defect == 'missing_shim': run['marks']['shim_present'] = False
        elif defect == 'enabled': row['shim_enabled'] = True
        elif defect == 'network': run['network_attempts'] = ['connection']
        elif defect == 'launch_claim': run['launch_unchanged'] = False
        elif defect == 'save_redirect': row['save_directory_preserved'] = False
        elif defect == 'no_save': run['private_save_written'] = False
        elif defect == 'preference': row['preferences']['text_cps'] = 100
        elif defect == 'wrong_key': row['returned'] = 'low'
        elif defect == 'receipt': run['receipts'] = [{'success': True}]
        else: run['cleanup']['owned_process_cleanup_verified'] = False
        with pytest.raises(AssertionError): compare_runs(bad, 'disabled_containment')


@pytest.mark.parametrize('case,reason', [
    ('binding_retarget', 'binding_changed'),
    ('preference_refusal', 'unsupported_operation'),
])
def test_policy_oracle_requires_refusal_without_effect_and_successful_fresh_act(case, reason):
    runs = key_runs()
    for driver, run in runs.items():
        run['marks']['cases'][0].update(case=case,
            returned='used_Herb' if case == 'binding_retarget' else 'preference_done',
            events=[['rebound', 'Herb'], ['used', 'Herb']] if case == 'binding_retarget' else [['preference_unchanged', True]])
        if driver == 'native': continue
        run['receipts'][0].update(case=case)
        run['receipts'][0]['body']['click_executed'] = True
        run['guard_public'] = dict(
            before=dict(item='Potion', rendered_item='Potion', used=[], preference_now=0),
            changed=dict(item='Herb', rendered_item='Herb'),
            after_refusal=dict(used=[], preference_now=0),
            refused=dict(success=False, execution_applied=False, reason=reason), requested=5,
            bar=dict(operations=[], read_only_reason='protected_preference'))
    assert compare_runs(runs, case)['passed']
    if case == 'binding_retarget':
        for stale_reason in ('stale_numbered_surface', 'admission_revoked_before_dispatch',
                             'timeline_superseded', 'stale_interaction'):
            bad = deepcopy(runs)
            bad['cli']['guard_public']['refused']['reason'] = stale_reason
            with pytest.raises(AssertionError):
                compare_runs(bad, case)
    for defect in ('false_refusal', 'wrong_reason', 'applied', 'fresh_refused', 'fresh_unsettled', 'no_evidence', 'side_effect'):
        bad = deepcopy(runs)
        run = bad['cli']
        if defect == 'false_refusal': run['guard_public']['refused']['success'] = True
        elif defect == 'wrong_reason': run['guard_public']['refused']['reason'] = 'transport_unavailable'
        elif defect == 'applied': run['guard_public']['refused']['execution_applied'] = True
        elif defect == 'fresh_refused': run['receipts'][0]['body']['success'] = False
        elif defect == 'fresh_unsettled': run['receipts'][0]['body']['transaction_state'] = 'applied'
        elif defect == 'no_evidence':
            if case == 'binding_retarget': run['guard_public']['before']['rendered_item'] = 'Herb'
            else: run['guard_public']['bar']['operations'] = ['adjust']
        elif case == 'binding_retarget': run['guard_public']['after_refusal']['used'] = ['Herb']
        else: run['guard_public']['after_refusal']['preference_now'] = 5
        with pytest.raises(AssertionError): compare_runs(bad, case)


@needs_tool('verify_binding_guard.py')
def test_paired_binding_fault_requires_the_first_acts_wrong_game_effect(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools.verify_binding_guard import verify_fault_record
    record = dict(cleanup=dict(owned_process_cleanup_verified=True),
        guard_public=dict(before=dict(item='Potion', rendered_item='Potion', used=[])),
        guard_evidence_final=dict(used=['Herb']),
        marks=dict(cases=[dict(complete=True, returned='used_Herb')]),
        error='AssertionError: changed binding executed')
    verify_fault_record(record)
    for defect in ('no_effect', 'fresh_act', 'no_cleanup', 'network_cleanup', 'startup_failure'):
        bad = deepcopy(record)
        if defect == 'no_effect': bad['guard_evidence_final']['used'] = []
        elif defect == 'fresh_act': bad['guard_public']['refusal_verified'] = True
        elif defect == 'no_cleanup': bad['cleanup']['owned_process_cleanup_verified'] = False
        elif defect == 'network_cleanup': bad['teardown_errors'] = [{'step': 'network_shutdown'}]
        else: bad['marks']['cases'][0]['complete'] = False
        with pytest.raises(AssertionError): verify_fault_record(bad)


def test_differential_requires_all_three_drivers_and_truthful_marks():
    assert compare_runs(key_runs(), 'key_precedence')['passed']
    for driver in ('native', 'cli', 'mcp'):
        runs = key_runs()
        del runs[driver]
        with pytest.raises(AssertionError): compare_runs(runs, 'key_precedence')


@pytest.mark.parametrize('mutation', ['wrong_key', 'duplicate_key', 'profile_not_restored', 'template_changed', 'shim_in_baseline', 'no_quick_menu', 'no_cleanup', 'refused', 'pending', 'wrong_nonce', 'missing_receipt'])
def test_corrupt_evidence_cannot_pass(mutation):
    runs = key_runs()
    if mutation == 'wrong_key': runs['cli']['marks']['cases'][0]['returned'] = 'low'
    elif mutation == 'duplicate_key': runs['cli']['marks']['cases'][0]['events'] *= 2
    elif mutation == 'profile_not_restored': runs['native']['marks']['profile_restored'] = False
    elif mutation == 'template_changed': runs['cli']['template_source_sha256'] = {'screens.rpy': 'changed'}
    elif mutation == 'shim_in_baseline': runs['native']['marks']['shim_present'] = True
    elif mutation == 'no_quick_menu': runs['native']['marks']['cases'][0]['quick_menu_present'] = False
    elif mutation == 'no_cleanup': runs['mcp']['cleanup']['owned_process_cleanup_verified'] = False
    elif mutation == 'missing_receipt': runs['mcp']['receipts'] = []
    else:
        receipt = runs['cli']['receipts'][0]['body']
        receipt.update({'refused': {'success': False}, 'pending': {'transaction_state': 'applied'},
                        'wrong_nonce': {'action_nonce': 'other'}}[mutation])
    with pytest.raises(AssertionError): compare_runs(runs, 'key_precedence')


@pytest.mark.parametrize('events', [[], [['changed', 64]], [['released', 64], ['changed', 64]],
    [['changed', 64], ['released', 64], ['released', 64]], [['changed', 65], ['released', 65]]])
def test_slider_noop_missing_reordered_duplicate_and_wrong_callbacks_fail(events):
    with pytest.raises(AssertionError):
        semantic_marks(dict(version='8.5.2', cases=[dict(case='slider_integer', events=events,
            complete=True, returned='slider_done')]), 'slider_integer')


def test_computed_target_mismatch_cannot_be_reported_as_requested_target():
    controls = {'Socket': {'control_id': 'requested'}, 'Other socket': {'control_id': 'other'}}
    receipt = dict(action_nonce='drag', transaction_state='settled', success=True,
        release_delivered=True, gesture_completed=True, target_matched=False,
        target_control_id='requested', computed_target_control_id='other',
        callback_observations=[dict(name='dragged', status='returned', return_value={'type':'none'}),
                               dict(name='dropped', status='returned', return_value={'type':'str','value':'drag_done'})])
    check_receipt('drag_other', receipt, 'drag', controls)
    for field, value in [('target_matched', True), ('computed_target_control_id', 'requested'),
                         ('release_delivered', False), ('gesture_completed', False)]:
        broken = dict(receipt, **{field: value})
        with pytest.raises(AssertionError): check_receipt('drag_other', broken, 'drag', controls)


@pytest.mark.parametrize('case', ['drag_other', 'drag_restart', 'drag_rebuild', 'drag_cancel', 'drag_disable'])
def test_declared_discovery_limit_is_checked_and_never_counted_as_a_pass(case):
    marks = dict(version='7.4.11', shim_present=False, profile_restored=True, cases=[dict(
        case=case, complete=True, returned='drag_done', position=[480,80], pointer_clean=True, quick_menu_present=True,
        events=[['dragged',['Gem'],'Other socket'], ['dropped',['Gem'],'Other socket']])])
    mark = marks['cases'][0]
    marks['driver'] = 'native'
    if case == 'drag_restart': mark['stimulus'] = case
    elif case == 'drag_disable':
        mark.update(returned='drag_disabled_done', events=[['dragged',['Gem'],'Other socket']])
    elif case in ('drag_rebuild', 'drag_cancel'):
        mark.update(stimulus=case, events=[], returned='drag_rebuilt' if case == 'drag_rebuild' else 'drag_cancelled')
    runs = {'native': dict(marks=marks, template_source_sha256={}, cleanup={'owned_process_cleanup_verified':True})}
    for driver in ('cli', 'mcp'):
        runs[driver] = dict(marks=dict(version='7.4.11', shim_present=True,
            cases=[dict(case=case, complete=False, events=[])]), receipts=[],
            discovery_refusal=dict(success=False, reason='unsupported_operation'),
            template_source_sha256={}, cleanup={'owned_process_cleanup_verified':True},
            discovery_controls=[dict(label=label, operations=[], read_only_reason='drag_engine_version_unproven')
                                for label in ('Gem','Socket','Other socket')])
    result = check_discovery_runs(runs, case, 'drag_engine_version_unproven')
    assert result['discovery_verified'] and 'passed' not in result and result['skipped']
    early = deepcopy(runs)
    early['cli']['discovery_refusal']['reason'] = 'numbered_surface_not_presented'
    with pytest.raises(AssertionError): check_discovery_runs(early, case, 'drag_engine_version_unproven')
    early['cli']['discovery_surface'] = []
    assert check_discovery_runs(early, case, 'drag_engine_version_unproven')['discovery_verified']
    early['cli']['discovery_surface'] = [{'number': 1, 'label': 'Gem'}]
    with pytest.raises(AssertionError): check_discovery_runs(early, case, 'drag_engine_version_unproven')
    early['cli']['discovery_refusal']['reason'] = 'drag_target_unavailable'
    with pytest.raises(AssertionError): check_discovery_runs(early, case, 'drag_engine_version_unproven')
    early['cli']['discovery_surface'] = [{'number': 1, 'label': 'Finish lifecycle probe'}]
    assert check_discovery_runs(early, case, 'drag_engine_version_unproven')['discovery_verified']
    for field in ('input_started', 'release_delivered'):
        bad = deepcopy(early)
        bad['cli']['discovery_refusal'][field] = True
        with pytest.raises(AssertionError): check_discovery_runs(bad, case, 'drag_engine_version_unproven')
    for mutation in ('operable', 'wrong_reason', 'mutated', 'not_refused', 'input_sent'):
        broken = deepcopy(runs)
        if mutation == 'operable': broken['cli']['discovery_controls'][0]['operations'] = ['drag_source']
        elif mutation == 'wrong_reason': broken['mcp']['discovery_controls'][0]['read_only_reason'] = 'unknown'
        elif mutation == 'not_refused': broken['cli']['discovery_refusal']['success'] = True
        elif mutation == 'input_sent': broken['cli']['discovery_refusal']['press_delivered'] = True
        else: broken['cli']['marks']['cases'][0]['events'] = [['dragged', ['Gem'], 'Socket']]
        with pytest.raises(AssertionError): check_discovery_runs(broken, case, 'drag_engine_version_unproven')


@pytest.mark.parametrize('case', ['drag_disable', 'drag_cancel', 'drag_rebuild'])
def test_lifecycle_receipt_requires_truthful_partial_delivery(case):
    receipt = dict(action_nonce='owned', transaction_state='failed', success=False,
        execution_applied=True, retry_safe=False, gesture_completed=False,
        release_delivered=case == 'drag_disable', cleanup_status='owner_gone',
        outcome='observation_unconfirmed' if case == 'drag_disable' else 'cancelled',
        reason='drag_disabled' if case == 'drag_disable' else 'drag_group_unavailable')
    check_receipt(case, receipt, 'owned', {})
    for key, value in [('release_delivered', case != 'drag_disable'), ('success', True),
                       ('reason', 'pointer_taken_over'), ('cleanup_status', 'unconfirmed')]:
        with pytest.raises(AssertionError):
            check_receipt(case, dict(receipt, **{key:value}), 'owned', {})


def test_restart_probe_must_actually_restart_not_just_complete_a_drag():
    row = dict(case='drag_restart', complete=True, returned='drag_done', position=[480,80],
        pointer_clean=True, events=[['dragged',['Gem'],'Other socket'], ['dropped',['Gem'],'Other socket']])
    with pytest.raises(KeyError): semantic_marks(dict(version='8.5.2', cases=[row]), 'drag_restart')
    row['stimulus'] = 'drag_restart'
    semantic_marks(dict(version='8.5.2', cases=[row]), 'drag_restart')


def test_successful_drag_must_release_its_pointer():
    row = dict(case='drag_other', complete=True, returned='drag_done', position=[480,80],
        pointer_clean=True, events=[['dragged',['Gem'],'Other socket'], ['dropped',['Gem'],'Other socket']])
    semantic_marks(dict(version='8.5.2', cases=[row]), 'drag_other')
    row['pointer_clean'] = False
    with pytest.raises(AssertionError): semantic_marks(dict(version='8.5.2', cases=[row]), 'drag_other')


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('case,tool,parse_refusal', [
    ('drag_rebuild', 'act', True), ('drag_cancel', 'act', False),
    ('drag_disable', 'drag', True), ('drag_other', 'drag', False)])
def test_cli_keeps_expected_lifecycle_refusals_for_oracle_validation(monkeypatch, tmp_path, case, tool, parse_refusal):
    import importlib.util
    import json
    from pathlib import Path
    from types import SimpleNamespace as NS
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_diff_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    body = dict(success=False, reason='admission_revoked_before_dispatch', execution_applied=False)
    run = driver.Run.__new__(driver.Run)
    run.process_ledger = NS(run=lambda *a, **k: NS(returncode=1, stdout=json.dumps(body), stderr=''))
    run.case, run.url, run.root, run.env, run.record = case, 'http://127.0.0.1:1', tmp_path, {}, {'calls':[]}
    if parse_refusal:
        assert run.cli(tool, '1') == body
    else:
        with pytest.raises(AssertionError): run.cli(tool, '1')


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('case,tool,accepted', [
    ('binding_retarget', 'act', True), ('binding_retarget', 'wait', True),
    ('binding_retarget', 'state', False), ('drag_rebuild', 'act', False)])
def test_cli_accepts_unconfirmed_binding_refusal_on_act_and_its_wait(monkeypatch, tmp_path, case, tool, accepted):
    """A hover-ran binding_changed receipt exits 3 (unconfirmed) on the act or
    on the follow-up wait for its nonce; nowhere else is exit 3 accepted."""
    import importlib.util
    import json
    from pathlib import Path
    from types import SimpleNamespace as NS
    from vnflight.action_outcome import action_exit_code
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_diff_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    body = dict(transaction=dict(transaction_state='failed', delivery='sent', success=False, reason='binding_changed',
                                 execution_applied=False, click_executed=False, mutation_may_have_applied=True,
                                 action_nonce='cli-stale-binding'))
    assert action_exit_code(body) == 3
    run = driver.Run.__new__(driver.Run)
    run.process_ledger = NS(run=lambda *a, **k: NS(returncode=3, stdout=json.dumps(body), stderr=''))
    run.case, run.url, run.root, run.env, run.record = case, 'http://127.0.0.1:1', tmp_path, {}, {'calls':[]}
    if accepted:
        assert run.cli(tool, '1') == body
    else:
        with pytest.raises(AssertionError): run.cli(tool, '1')


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('wait,timeout,expected', [
    (True, None, ['input', 'owned input', '--wait']),
    (False, None, ['input', 'owned input']),
    (True, 4, ['input', 'owned input', '--wait', '--timeout', '4']),
])
def test_cli_input_driver_preserves_confirmation_request(monkeypatch, wait, timeout, expected):
    import asyncio
    import importlib.util

    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_input_diff_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    run = driver.Run.__new__(driver.Run)
    calls = []
    run.cli = lambda *args: calls.append(list(args)) or {'accepted': True}

    async def exercise(call):
        await call('input_text', dict(text='owned input', wait=wait, timeout=timeout))

    run.exercise = exercise
    asyncio.run(run.cli_driver())
    assert calls == [expected]


@pytest.mark.parametrize('case', ['nvl_absent_fresh', 'nvl_transform_rebuild'])
def test_nvl_oracle_requires_stimulus_and_exact_selected_choice(case):
    row = dict(case=case, complete=True, returned=5, events=[['stimulus', case]])
    semantic_marks(dict(version='8.5.2', cases=[row]), case)
    for key, value in [('returned', 6), ('events', []), ('complete', False)]:
        with pytest.raises(AssertionError):
            semantic_marks(dict(version='8.5.2', cases=[dict(row, **{key:value})]), case)


@pytest.mark.parametrize('case', ['hover_compound', 'hover_nested', 'hover_escape'])
def test_hover_oracle_requires_paired_callbacks_and_actual_child_context(case):
    row = dict(case=case, complete=True, returned='hover_done', events=[
        ['hovered', 1], ['unhovered', 1], ['selected', 1], ['child_seen', True]])
    semantic_marks(dict(version='8.5.2', cases=[row]), case)
    for index in range(4):
        bad = deepcopy(row)
        bad['events'][index][1] = 0
        with pytest.raises(AssertionError):
            semantic_marks(dict(version='8.5.2', cases=[bad]), case)


def test_nvl_differential_rejects_fixture_that_reuses_adjustment_or_never_disappears():
    runs = key_runs()
    for driver, run in runs.items():
        row = run['marks']['cases'][0]
        row.update(case='nvl_absent_fresh', returned=5, events=[['stimulus','nvl_absent_fresh']])
        run['nvl_evidence'] = [dict(event='absent'), dict(event='rebuilt', fresh_adjustment=True)]
        if driver != 'native': run['receipts'][0]['case'] = 'nvl_absent_fresh'
    runs['native']['marks']['cases'][0]['native_activations'] = [dict(
        value=5, test_event=True, key=13, eventnames=None, controller=None, phase=2)]
    # Input-driver diagnostics are not game semantics shared with CLI/MCP.
    runs['native']['marks']['cases'][0].update(native_input_submissions=['owned:1'],
        native_input_ledger=[dict(event='submitted', attempt='owned:1')])
    assert compare_runs(runs, 'nvl_absent_fresh')['passed']
    for count in (0, 2):
        bad = deepcopy(runs)
        bad['native']['marks']['cases'][0]['native_activations'] *= count
        with pytest.raises(AssertionError): compare_runs(bad, 'nvl_absent_fresh')
    for defect in ('test_event', 'key', 'phase', 'controller'):
        bad = deepcopy(runs)
        bad['native']['marks']['cases'][0]['native_activations'][0][defect] = None if defect != 'controller' else 'pad_a_press'
        with pytest.raises(AssertionError): compare_runs(bad, 'nvl_absent_fresh')
    for driver in runs:
        for defect in ('shared_adjustment', 'no_absence'):
            bad = deepcopy(runs)
            if defect == 'shared_adjustment': bad[driver]['nvl_evidence'][1]['fresh_adjustment'] = False
            else: bad[driver]['nvl_evidence'].pop(0)
            with pytest.raises(AssertionError): compare_runs(bad, 'nvl_absent_fresh')


@pytest.mark.parametrize('version,native_unhovered', [
    ('6.99.12.4.2187', 0), ('7.4.11.2266', 0), ('7.5.2.22081402', 0),
    ('8.0.3.22090809', 0), ('8.2.3.24061702', 1), ('8.5.2.26010301', 1),
    ('6.99.12.4.2187', 1), ('7.4.11.2266', 1), ('7.5.2.22081402', 1),
    ('8.0.3.22090809', 1),
    ('7.4.11.unmeasured', 1),
])
def test_escape_native_focus_difference_never_waives_synthetic_cleanup(version, native_unhovered):
    runs = key_runs()
    for driver, run in runs.items():
        run['marks'].update(version=version, driver=driver)
        unhovered = native_unhovered if driver == 'native' else 1
        run['marks']['cases'][0].update(case='hover_escape', returned='hover_done', events=[
            ['hovered', 1], ['unhovered', unhovered], ['selected', 1], ['child_seen', True]])
        if driver != 'native':
            run['marks']['cases'][0]['timer_policy'] = dict(mode='real_time', start='shown')
            run['hover_before_finish'] = dict(unhovered=1)
            run['receipts'][0].update(case='hover_escape')
            run['receipts'][0]['body']['click_executed'] = True
    result = compare_runs(runs, 'hover_escape')
    assert bool(result.get('native_differences')) is (native_unhovered == 0)
    for driver in runs:
        bad = deepcopy(runs)
        bad[driver]['marks']['cases'][0]['events'][1][1] = 2
        with pytest.raises(AssertionError): compare_runs(bad, 'hover_escape')
    bad = deepcopy(runs)
    bad['cli']['marks']['cases'][0]['events'][1][1] = 0
    with pytest.raises(AssertionError): compare_runs(bad, 'hover_escape')
    if version.startswith(('8.2.3.', '8.5.2.')):
        bad = deepcopy(runs)
        bad['native']['marks']['cases'][0]['events'][1][1] = 0
        with pytest.raises(AssertionError): compare_runs(bad, 'hover_escape')


@pytest.mark.parametrize('driver', ['native', 'cli', 'mcp'])
@pytest.mark.parametrize('case', ['hover_compound', 'hover_nested', 'hover_escape'])
def test_hover_fixture_child_returns_without_an_agent_action(driver, case):
    import ast
    import textwrap
    from types import SimpleNamespace as NS

    root = Path(__file__).resolve().parents[1]
    fixture = root / 'tools/native_differential/fixture.rpy'
    source = fixture.read_text(encoding='utf-8').split('label start:\n', 1)[1]
    source = source.split('    python:\n', 1)[1].split('\n    call screen nd_complete', 1)[0]
    tree = ast.parse(textwrap.dedent(source))
    branch = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "nd_case.startswith('hover_')")
    # Start from both reasons a timer could be held. Run the actual fixture
    # branch and ask the real shim policy at the call-screen boundary.
    policy = NS(timed_choices='hold', timer_start='observed')
    namespace = dict(vnf_player=policy)
    shim = (root / 'vnflight.rpy').read_text(encoding='utf-8')
    held = shim.split('    def _vnf_timed_held(timed):\n', 1)[1].split('\n    def ', 1)[0]
    exec('def held(timed):\n' + textwrap.indent(textwrap.dedent(held), '    '), namespace)
    calls = []
    def call_screen(name):
        if driver != 'native':
            assert namespace['held'](dict(released=False, observed=False)) is False
        calls.append(name)
        return 'hover_done'
    namespace.update(nd_driver=driver, nd_case=case, nd_current={},
        nd_hovered=1, nd_unhovered=1, nd_selected=1, nd_hover_child_seen=True,
        renpy=NS(game=NS(context=lambda: object()), call_screen=call_screen))
    exec(compile(ast.Module(body=branch.body, type_ignores=[]), str(fixture), 'exec'), namespace)
    assert calls == ['nd_hover_parent_screen']
    if driver == 'native':
        assert vars(policy) == dict(timed_choices='hold', timer_start='observed')
        assert 'timer_policy' not in namespace['nd_current']
    else:
        assert namespace['nd_current']['timer_policy'] == dict(mode='real_time', start='shown')


@pytest.mark.parametrize('defect', [None, {}, dict(mode='hold', start='shown'),
                                  dict(mode='real_time', start='observed')])
@pytest.mark.parametrize('driver', ['cli', 'mcp'])
def test_hover_oracle_rejects_unproven_native_timer_policy(defect, driver):
    runs = key_runs()
    for name, run in runs.items():
        run['marks']['cases'][0].update(case='hover_nested', returned='hover_done', events=[
            ['hovered', 1], ['unhovered', 1], ['selected', 1], ['child_seen', True]])
        if name != 'native':
            run['marks']['cases'][0]['timer_policy'] = dict(mode='real_time', start='shown')
            run['hover_before_finish'] = dict(unhovered=1)
            run['receipts'][0].update(case='hover_nested')
            run['receipts'][0]['body']['click_executed'] = True
    assert compare_runs(runs, 'hover_nested')['passed']
    runs[driver]['marks']['cases'][0]['timer_policy'] = defect
    with pytest.raises(AssertionError):
        compare_runs(runs, 'hover_nested')


@needs_tool('run_native_differential.py')
def test_cli_driver_waits_for_same_accepted_transaction(monkeypatch, tmp_path):
    import asyncio
    import importlib.util
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_nonce_diff_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    run = driver.Run.__new__(driver.Run)
    run.case, run.driver, run.project = 'key_precedence', 'cli', tmp_path
    run.engine = {'family': 6}
    run.record = {'quick_menu_seen': False, 'receipts': []}
    calls, completed = [], []
    nonce = 'cli-generated-occurrence'
    def cli(*args):
        calls.append(list(args))
        if args[0] == 'state':
            return {'controls': [{'label': 'Key K_g', 'number': 1}]}
        if args[0] == 'act':
            return {'transaction': {'action_nonce': nonce, 'transaction_state': 'accepted'}}
        if list(args) == ['wait', '--timeout', '15', '--action-nonce', nonce]:
            completed.append(True)
            return {'transaction': {'action_nonce': nonce, 'transaction_state': 'settled',
                'success': True, 'binding_validation': 'matched'}}
        # Ordinary wait is a surface read, not this action's receipt.
        return {'controls': [{'label': 'Differential complete', 'number': 1}], 'action_outcome': 'applied'}
    run.cli = cli
    monkeypatch.setattr(driver, 'complete', lambda *args: bool(completed))
    monkeypatch.setattr(driver, 'current_case', lambda *args: 'key_precedence')
    monkeypatch.setattr(driver, 'read_marks', lambda *args: {'cases': [{'case': 'key_precedence', 'complete': bool(completed)}]})
    asyncio.run(run.cli_driver())
    assert calls == [['state'], ['act', '1'], ['wait', '--timeout', '15', '--action-nonce', nonce]]
    assert run.record['receipts'][0]['nonce'] == nonce
    assert run.record['receipts'][0]['body']['transaction']['transaction_state'] == 'settled'


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('rows,accepted', [
    ([{'label': 'Finish hover probe', 'number': 3}], True),
    ([{'label': 'Finish hover probe', 'number': 3, 'disabled': True}], False),
    ([{'label': 'Finish hover probe', 'number': 3}, {'label': 'Finish hover probe', 'number': 4}], False),
    ([{'label': 'Other control', 'number': 3}], False),
])
@pytest.mark.parametrize('initial_ready', [False, True])
def test_wait_for_control_uses_delivered_wait_surface(monkeypatch, rows, accepted, initial_ready):
    import asyncio
    import importlib.util
    from types import SimpleNamespace
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_control_wait_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    now, calls = [0.0], []
    monkeypatch.setattr(driver, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    delivered = {'controls': rows}
    async def call(name, params):
        calls.append((name, params))
        if name == 'state':
            if initial_ready:
                now[0] = 9.0
                return delivered
            now[0] = 4.5
            return {'unread_story': True, 'controls': []}
        assert name == 'wait' and params == {'timeout': .5}
        now[0] = 9.0  # CLI startup/transport consumed the remaining outer budget.
        return delivered
    if accepted:
        assert asyncio.run(driver.wait_for_control(call, 'Finish hover probe', timeout=5)) is delivered
    else:
        with pytest.raises(TimeoutError, match='control was not published'):
            asyncio.run(driver.wait_for_control(call, 'Finish hover probe', timeout=5))
    assert [name for name, _ in calls] == (['state'] if initial_ready else ['state', 'wait'])


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('scenario', ['repeated_timeout', 'pending_only', 'expired',
                                      'wrong_wait_nonce', 'wrong_terminal_nonce', 'bad_terminal'])
def test_exercise_recovers_uncertain_drag_receipt_without_resubmission(monkeypatch, tmp_path, scenario):
    import asyncio
    import importlib.util
    from types import SimpleNamespace
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_uncertain_drag_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    run = driver.Run.__new__(driver.Run)
    run.case, run.driver, run.project = 'drag_cancel', 'mcp', tmp_path
    run.engine = {'family': 7}
    run.record = {'quick_menu_seen': False, 'receipts': []}
    now, done, calls = [0.0], [False], []
    monkeypatch.setattr(driver, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(driver, 'complete', lambda *args: done[0])
    monkeypatch.setattr(driver, 'current_case', lambda *args: 'drag_cancel')
    monkeypatch.setattr(driver, 'read_marks', lambda *args: {'cases': [{'case': 'drag_cancel', 'complete': done[0]}]})
    nonce = 'mcp-drag_cancel'
    pending = dict(action_nonce=nonce, transaction_state='acceptance_unknown', pending=True,
                   reason='transaction_read_timeout', successor_actionable=True)
    terminal = dict(action_nonce=nonce, transaction_state='failed', success=False,
                    execution_applied=True, retry_safe=False, release_delivered=False,
                    gesture_completed=False, reason='drag_owner_unavailable', cleanup_status='owner_gone')
    async def call(name, params):
        calls.append((name, dict(params)))
        if name == 'state':
            return {'controls': [dict(label=label, number=n, control_id=label)
                    for n, label in enumerate(('Gem', 'Socket', 'Other socket'), 1)]}
        if name == 'drag':
            assert params['action_nonce'] == nonce
            if scenario == 'wrong_terminal_nonce':
                return {'transaction': dict(terminal, action_nonce='different')}
            if scenario == 'bad_terminal':
                return {'transaction': dict(terminal, execution_applied=False)}
            if scenario == 'pending_only':
                return {'transaction': dict(action_nonce=nonce, pending=True)}
            return {'transaction': dict(pending)}
        assert name == 'wait' and params['action_nonce'] == nonce
        assert 0 < params['timeout'] <= min(15, 60-now[0])
        waits = sum(name == 'wait' for name, _ in calls)
        if scenario == 'expired':
            now[0] += 35  # Transport can outlast its requested timeout.
            return {'transaction': dict(pending)}
        now[0] += 1
        if scenario == 'wrong_wait_nonce':
            return {'transaction': dict(terminal, action_nonce='different')}
        if scenario == 'repeated_timeout' and waits == 1:
            return {'transaction': dict(pending)}
        done[0] = True
        return {'transaction': dict(terminal)}
    if scenario in ('repeated_timeout', 'pending_only'):
        asyncio.run(run.exercise(call))
        assert run.record['receipts'][0]['body']['transaction'] == terminal
    else:
        with pytest.raises(AssertionError):
            asyncio.run(run.exercise(call))
        assert run.record['receipts'] == []
    assert sum(name == 'drag' for name, _ in calls) == 1
    assert sum(name == 'wait' for name, _ in calls) == {
        'repeated_timeout': 2, 'pending_only': 1, 'expired': 2,
        'wrong_wait_nonce': 1, 'wrong_terminal_nonce': 0, 'bad_terminal': 0}[scenario]


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('scenario', ['already_clear', 'dead', 'delayed', 'unknown_then_dead',
    'unknown_timeout', 'alive_timeout', 'mismatch', 'changed', 'changed_after_dead',
    'read_error', 'first_stop_error', 'retry_does_not_clear',
    'late_dead', 'boundary_dead', 'late_identity_check'])
def test_stop_reconciliation_requires_exact_death_before_retry(monkeypatch, scenario):
    import importlib.util
    from types import SimpleNamespace
    from vnflight import process_ownership
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_stop_reconciliation_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    owned = dict(pid=123, created_at=1234.5, executable='owned.exe')
    replacement = dict(owned, created_at=5678.0)
    record = dict(status='claimed', process=dict(owned))
    now, stops, observations, selected_calls = [0.0], [], [], [0]
    events, evidence = [], {}
    def selected(identity):
        assert identity == 'original'
        selected_calls[0] += 1
        if scenario == 'changed' and selected_calls[0] == 2:
            record['process'] = replacement
        if scenario == 'changed_after_dead' and selected_calls[0] == 3:
            record['process'] = replacement
        if scenario == 'late_identity_check' and selected_calls[0] == 3:
            now[0] = 6.0
        return identity, record
    runtime = SimpleNamespace(selected=selected)
    def stop(runtime_arg, identity, *, warnings):
        assert runtime_arg is runtime and identity == 'original'
        stops.append(identity); events.append('stop')
        if scenario == 'first_stop_error':
            raise RuntimeError('Original stop refused')
        if len(stops) == 1 and scenario != 'already_clear':
            warnings.append('Reservation released; exact ownership record retained')
        elif scenario != 'retry_does_not_clear':
            record.pop('process', None); record['status'] = 'ended'
    def state(identity):
        assert identity == owned
        events.append('observe')
        observations.append(now[0])
        if scenario == 'read_error': raise OSError('Identity read failed')
        if scenario == 'mismatch': return 'mismatch'
        if scenario == 'late_dead': now[0] = 6.0
        if scenario == 'boundary_dead': now[0] = 5.0
        if scenario == 'unknown_timeout': return 'unknown'
        if scenario == 'alive_timeout': return 'alive'
        if scenario in ('delayed', 'unknown_then_dead') and len(observations) < 3:
            return 'unknown' if scenario == 'unknown_then_dead' else 'alive'
        return 'dead'
    monkeypatch.setattr(driver, 'stop_reservation', stop)
    monkeypatch.setattr(process_ownership, 'owned_process_state', state)
    monkeypatch.setattr(driver, 'time', SimpleNamespace(monotonic=lambda: now[0],
        time=lambda: 1000+now[0], sleep=lambda seconds: now.__setitem__(0, now[0]+seconds)))
    success = scenario in ('already_clear', 'dead', 'delayed', 'unknown_then_dead', 'boundary_dead')
    if success:
        driver.stop_with_exit_reconciliation(runtime, 'original', evidence)
        assert evidence['reconciled_before_bridge_stop_at'] == 1000+now[0]
        assert record == {'status': 'ended'}
    else:
        with pytest.raises((RuntimeError, TimeoutError, OSError)):
            driver.stop_with_exit_reconciliation(runtime, 'original', evidence)
        assert 'reconciled_before_bridge_stop_at' not in evidence
    retry_expected = scenario in ('dead', 'delayed', 'unknown_then_dead', 'retry_does_not_clear', 'boundary_dead')
    assert len(stops) == (2 if retry_expected else 1)
    if retry_expected:
        assert events[-2:] == ['observe', 'stop']
        assert 'confirmed_dead_before_retry_at' in evidence
    if scenario in ('unknown_timeout', 'alive_timeout'):
        assert now[0] == pytest.approx(5.0)
    if scenario not in ('first_stop_error', 'already_clear'):
        assert evidence['retained_process'] == owned
        assert evidence['warnings'] == ['Reservation released; exact ownership record retained']


@needs_tool('run_native_differential.py')
@pytest.mark.parametrize('exited', [True, False])
def test_teardown_reconciliation_precedes_job_cleanup_without_masking_failure(monkeypatch, tmp_path, exited):
    import importlib.util
    from types import SimpleNamespace
    from vnflight import process_ownership
    tools = Path(__file__).resolve().parents[1] / 'tools'
    monkeypatch.syspath_prepend(str(tools))
    spec = importlib.util.spec_from_file_location('owned_teardown_order_driver', tools/'run_native_differential.py')
    driver = importlib.util.module_from_spec(spec); spec.loader.exec_module(driver)
    owned = dict(pid=123, created_at=1234.5, executable='owned.exe')
    record = dict(status='claimed', process=owned)
    events, now, stopped = [], [0.0], [0]
    runtime = SimpleNamespace(selected=lambda identity: (identity, record),
        refresh=lambda: {'reservations': {'original': record}})
    def stop(runtime, identity, *, warnings):
        events.append('stop'); stopped[0] += 1
        if stopped[0] == 1: warnings.append('retained')
        else: record.pop('process'); record['status'] = 'ended'
    def observe(identity):
        assert 'job' not in events
        events.append('observe')
        return 'dead' if exited else 'unknown'
    def bridge(runtime):
        events.append('bridge')
        assert 'process' not in record, 'ownership still retained'
    def finish():
        events.append('job')
        return {'owned_process_cleanup_verified': True}
    run = driver.Run.__new__(driver.Run)
    run.driver, run.runtime, run.root, run.project = 'cli', runtime, tmp_path, tmp_path
    run.record, run.engine, run.network_probe = {}, {}, None
    run._record_processes = lambda: None
    run.final_marks = lambda: {}
    run.process_ledger = SimpleNamespace(session=lambda runtime: None, finish=finish)
    monkeypatch.setattr(driver, 'stop_reservation', stop)
    monkeypatch.setattr(driver, 'stop_session_bridge', bridge)
    monkeypatch.setattr(process_ownership, 'owned_process_state', observe)
    monkeypatch.setattr(driver, 'host_input_tick', lambda: 0)
    monkeypatch.setattr(driver, 'cleanup', lambda root: {'path_matches': []})
    monkeypatch.setattr(driver, 'record_renderer', lambda *args: None)
    monkeypatch.setattr(driver, 'time', SimpleNamespace(monotonic=lambda: now[0],
        time=lambda: 1000+now[0], sleep=lambda seconds: now.__setitem__(0, now[0]+seconds)))
    if exited:
        run.teardown()
        assert events == ['stop', 'observe', 'stop', 'bridge', 'job']
        assert 'reconciled_before_bridge_stop_at' in run.record['reservation_cleanup'][0]
    else:
        with pytest.raises(RuntimeError, match='Teardown failed'):
            run.teardown()
        assert stopped[0] == 1 and events[-2:] == ['bridge', 'job']
        assert run.record['cleanup']['owned_process_cleanup_verified'] is True
        assert any(row['step'] == 'stop_reservation:original' for row in run.record['teardown_errors'])
        assert 'reconciled_before_bridge_stop_at' not in run.record['reservation_cleanup'][0]


def test_owned_display_initialization_precedes_case_and_native_driver():
    import ast
    from types import SimpleNamespace as NS
    from test_shim_static import parse_rpy_python, function_node
    fixture = Path(__file__).resolve().parents[1] / 'tools/native_differential/fixture.rpy'
    source = fixture.read_text(encoding='utf-8')
    node = function_node(parse_rpy_python(fixture), 'nd_initialize_display')
    calls, draw = [], [None]
    config = NS(autosave_on_choice=True)
    def pause(delay, **kwargs):
        assert delay > 0 and kwargs == {'hard': True}
        calls.append('main interaction')
        draw[0] = 'sw'
    ns = {'config': config, 'nd_current': None, 'nd_sys': NS(getprofile=lambda: None),
          'renpy': NS(pause=pause, get_renderer_info=lambda: {'renderer': draw[0]})}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(fixture), 'exec'), ns)
    ns['nd_initialize_display']()
    assert calls == ['main interaction'] and config.autosave_on_choice is True
    assert ns['nd_current'] is None
    # The warm-up must run before fixtures, profiling, or synthesized input.
    body = source[source.index('label start:'):]
    initialize = body.index('nd_initialize_display()')
    assert initialize < body.index('nd_sys.setprofile') < body.index('nd_begin(nd_case)')
    assert initialize < body.index("renpy.show_screen('nd_native_driver')")
    ns['nd_current'] = {'case': 'already started'}
    with pytest.raises(AssertionError):
        ns['nd_initialize_display']()
    assert calls == ['main interaction']
