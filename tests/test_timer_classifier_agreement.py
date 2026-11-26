"""One timer classifier for the held line and the timed decision.

The cookbook countdown on a say line is not a line waiting for a click.
Repeated draws of an identical If() cannot evict the current timer's
ending branch from the If() history.
The cases come from comparing the two classifiers.
"""
import pytest

from test_held_line_evidence import LINE, _shim
from test_timed_choices import _new_timer, cookbook_countdown, sdk_if


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
def test_line_does_not_require_click_during_a_free_running_countdown(engine):
    q, _, store, evaluate = cookbook_countdown(engine)
    q.runtime.rewind_interact_scope["kind"] = "say"
    q.owners["menu"] = False
    timer = evaluate()
    observe, _ = _shim(dict(LINE, shown=True, segment_waits=True), root=timer)
    observe["renpy"].display.behavior.Timer = type(timer)
    # Join the owned line and SDK timer fixtures: both inspectors see the same
    # timer, action classifier and branch table; no decision scope holds it.
    for name in ("_vnf_timer_outcome", "_vnf_timer_branches_outcome", "_vnf_timer_branches",
                 "_vnf_timer_cosmetic", "_vnf_timer_branches_can_end", "_vnf_timer_alternatives",
                 "_vnf_timer_may_end", "_vnf_timer_part_outcome"):
        observe[name] = q.ns[name]
    observe["_vnf_displayable_children"] = lambda node: ()
    assert q.ns["_vnf_timer_branches_outcome"](timer)["kind"] == "jump"
    awaits_click = observe["_vnf_line_awaits_click"]()
    q.render(0)
    q.tick(0)
    q.tick(1)
    assert store.time == 2  # Native time advances with zero player input.
    assert awaits_click is False


@pytest.mark.parametrize("prior_draws", [0, 16, 40])
def test_prior_duplicate_branches_cannot_displace_current_timer_exit(prior_draws):
    q, sdk, _, _ = cookbook_countdown("8.5.2")
    tick = sdk.SetVariable("time", 1)
    cosmetic = sdk.Hide("owned")
    ending = sdk.Jump("owned_end")
    choose = q.ns["_vnf_wrap_if"](lambda condition, yes, no: yes if condition else no)
    for _ in range(prior_draws):
        choose(True, tick, cosmetic)
    timer = _new_timer(q, choose(True, tick, ending))
    q.p.timer = timer
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    q.tick(1)
    assert q.ns["_vnf_timed_metadata"]() is not None  # The agent receives the timed decision.
    assert q.ns["_vnf_timer_branches_can_end"](timer)


def test_redrawn_cosmetic_alternatives_do_not_evict_the_current_exit():
    # Screen language builds new action objects per evaluation: distinct
    # cosmetic pairs, newest first, still leave the current Jump inside the bound.
    q, sdk, _, _ = cookbook_countdown("8.5.2")
    tick = sdk.SetVariable("time", 1)
    choose = q.ns["_vnf_wrap_if"](lambda condition, yes, no: yes if condition else no)
    for index in range(40):
        choose(True, tick, sdk.Hide("owned%d" % index))
    ending = sdk.Jump("owned_end")
    choose(True, tick, ending)
    assert any(item is ending for item in q.ns["_vnf_if_alternatives"](tick))
    assert q.ns["_vnf_timer_branches_can_end"](_new_timer(q, tick))


def test_if_wrapper_takes_its_name_from_the_sdk_function():
    # Python 2 (6.99/7.x): an .rpy string literal is unicode and a function's
    # __name__ refuses it, which stopped the 6.99.12 boot (seen in a native run).
    import ast
    from test_shim_static import parse_shim_python
    function = next(node for node in ast.walk(parse_shim_python())
                    if isinstance(node, ast.FunctionDef) and node.name == "_vnf_wrap_if")
    assert not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                   and any(isinstance(t, ast.Attribute) and t.attr == "__name__" for t in node.targets)
                   for node in ast.walk(function))


# An action list
# whose first If() part has a long redraw history keeps the second part's Jump.
@pytest.mark.parametrize("prior_draws", [0, 16])
def test_timer_keeps_current_ending_from_second_list_element(prior_draws):
    q, sdk, _, _ = cookbook_countdown("8.5.2")
    choose = q.ns["_vnf_wrap_if"](sdk_if("8.5.2"))
    cosmetic = sdk.Hide("owned_panel")
    tick = sdk.SetVariable("time", 1)
    end = sdk.Jump("owned_end")
    for _ in range(prior_draws):
        choose(True, cosmetic, sdk.Hide("owned_other"))
    timer = _new_timer(q, [
        choose(True, cosmetic, sdk.Hide("owned_other")),
        choose(True, tick, end),
    ])
    q.p.timer = timer
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    q.render(0)
    q.tick(0)
    assert q.ns["_vnf_timed_metadata"]() is not None

def _run_parts(action, *args, **kwargs):
    """The SDK run(): an action list runs each part, None parts are skipped."""
    if isinstance(action, (list, tuple)):
        result = None
        for part in action:
            value = _run_parts(part, *args, **kwargs)
            if value is not None:
                result = value
        return result
    return action(*args, **kwargs) if action is not None else None


def _line_and_menu(engine, build, repeat=True):
    """The same SDK timer, with the real classifier, on a say line and on a menu
    under timed_choices=auto: (line_awaits_click, held, may_end)."""
    q, sdk, store, _ = cookbook_countdown(engine)
    q.p.types['run'] = _run_parts
    sdk.renpy.hide_screen = getattr(sdk.renpy, 'hide_screen', lambda *args, **kwargs: None)
    store.clock = 0
    timer = _new_timer(q, build(sdk))
    timer.repeat = repeat
    q.p.timer = timer
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    observe, _ = _shim(dict(LINE, shown=True, segment_waits=True), root=timer)
    observe["renpy"].display.behavior.Timer = type(timer)
    observe["_vnf_timer_may_end"] = q.ns["_vnf_timer_may_end"]  # The real classifier.
    observe["_vnf_displayable_children"] = lambda node: ()
    awaits_click = observe["_vnf_line_awaits_click"]()
    q.render(0)
    q.tick(0)
    q.tick(1.01)
    metadata = q.ns["_vnf_timed_metadata"]()
    return awaits_click, bool(metadata and metadata["held"]), q.ns["_vnf_timer_may_end"](timer)


def _poll():
    pass  # Echoes' _eot_hub_music_poll: derives music state, never ends anything.


CASES = {
    # name: (action, repeat, ends): ends = may end the line, held on a menu.
    "repeating Function poll": (lambda sdk: sdk.Function(_poll), True, False),
    "repeating [SetVariable, Function]": (
        lambda sdk: [sdk.SetVariable("clock", 1), sdk.Function(_poll)], True, False),
    "one-shot Function": (lambda sdk: sdk.Function(_poll), False, True),
    "[SetVariable, SetVariable]": (
        lambda sdk: [sdk.SetVariable("clock", 1), sdk.SetVariable("tick", True)], True, False),
    "[Hide, SetVariable]": (lambda sdk: [sdk.Hide("toast"), sdk.SetVariable("shown", False)], False, False),
    "[Hide, Jump]": (lambda sdk: [sdk.Hide("countdown"), sdk.Jump("late")], True, True),
    "one-shot Return": (lambda sdk: sdk.Return("late"), False, True),
}


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_held_line_and_timed_hold_read_one_timer_rule(engine, case):
    # A music quantizer's repeating Function and a HUD list of harmless
    # actions must not make every line read as ending by itself, and the hold
    # rule must read the same timers the same way.
    build, repeat, ends = CASES[case]
    awaits_click, held, may_end = _line_and_menu(engine, build, repeat)
    assert may_end is ends
    assert awaits_click is (not ends)
    assert held is ends


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("fallback", ["time_out", "refresh_clock", "hide", "jump"])
def test_a_repeating_tick_ends_the_line_only_by_a_readable_if_fallback(engine, fallback):
    # timer 1.0 repeat True action If(time > 0, SetVariable("time", time - 1), X)
    # A game Function fallback is unreadable: a countdown's time_out and a HUD
    # clock's refresh_clock look the same, so the repeating tick is background
    # polling and the line still waits for a click (a known limitation for the
    # countdown). A readable Jump fallback ends the line and is held on a menu.
    def time_out():
        raise AssertionError("never run to classify")
    def refresh_clock():
        store.time = 3
    q, sdk, store, _ = cookbook_countdown(engine)
    choose = q.ns["_vnf_wrap_if"](sdk_if(engine))
    other = dict(time_out=lambda: sdk.Function(time_out), refresh_clock=lambda: sdk.Function(refresh_clock),
                 hide=lambda: sdk.Hide("countdown"), jump=lambda: sdk.Jump("late"))[fallback]()
    ends = fallback == "jump"
    timer = _new_timer(q, choose(True, sdk.SetVariable("time", 2), other))
    q.p.timer = timer
    q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
    observe, _ = _shim(dict(LINE, shown=True, segment_waits=True), root=timer)
    observe["renpy"].display.behavior.Timer = type(timer)
    observe["_vnf_timer_may_end"] = q.ns["_vnf_timer_may_end"]  # The real classifier.
    observe["_vnf_displayable_children"] = lambda node: ()
    assert q.ns["_vnf_timer_may_end"](timer) is ends
    assert observe["_vnf_line_awaits_click"]() is (not ends)
    q.p.types["run"] = _run_parts
    q.render(0)
    q.tick(0)
    q.tick(1.01)
    metadata = q.ns["_vnf_timed_metadata"]()
    assert bool(metadata and metadata["held"]) is ends  # The same rule holds it on a menu.
    if ends:
        assert metadata["outcomes"] == [dict(kind="jump", target="late")] and store.time == 3
    else:
        assert store.time == 2  # The tick ran on the game's schedule.
