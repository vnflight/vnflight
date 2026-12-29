"""A pending interaction must still refer to the originally offered effect."""

from types import SimpleNamespace

import pytest

from test_native_input_submission import scenario
from test_rewind_load_safety import rewind_pipeline
from test_timed_choices import _new_timer, sdk_if, sdk_run_timer


@pytest.mark.parametrize("engine", ["6.99.12.4", "7.5.2", "8.5.2"])
@pytest.mark.parametrize("mode", ["auto", "real_time"])
def test_taken_countdown_writes_bind_before_release_and_progress_afterwards(engine, mode):
    q, sdk, store = sdk_run_timer(engine)
    q.player.timed_choices, q.player.timer_start = mode, "observed"
    if_ = q.ns["_vnf_wrap_if"](sdk_if(engine))
    store.route, store.time = "initial", 2

    def draw(at, route, old=None):
        cls = type(q.p.timer)
        timer = q.p.timer = cls.__new__(cls)
        action = if_(store.time > 0, [sdk.SetVariable("route", route),
                                     sdk.SetVariable("time", store.time - 1)], sdk.Return("done"))
        q.ns["_vnf_wrap_timer_init"](cls.__init__)(
            timer, 1.0, action=action, repeat=True, replaces=old)
        q.runtime.key_event_frame = (timer, q.context, q.runtime.timeline_serial)
        q.render(at)
        q.tick(at)
        metadata = q.ns["_vnf_timed_metadata"]()
        assert metadata["outcomes"] == [dict(kind="return")]
        return timer, metadata

    first, before = draw(0, "A")
    if mode == "auto":
        stale = q.ns["_vnf_timed_rows"]()[0]["_action_obj"]
    timer, current = draw(.01, "B", first)
    assert timer.state is first.state and before["id"] != current["id"]
    assert current["held"]
    if mode == "auto":
        with pytest.raises(ValueError):
            stale()
        q.ns["_vnf_timed_rows"]()[0]["_action_obj"]()
    else:
        ack = q.ns["_vnf_cmd_timed_observed"]
        assert not ack("timed_observed", dict(timer_id=before["id"]))["success"]
        assert ack("timed_observed", dict(timer_id=current["id"]))["success"]
    assert store.route == "initial"
    q.tick(.1)
    for at in (1.2, 2.2):
        q.tick(at)
        timer, progress = draw(at, "B", timer)
        assert progress["id"] == current["id"] and not progress["held"]
    assert q.tick(3.2) == "done" and store.route == "B" and not q.faults


def test_countdown_writer_changes_require_a_new_release():
    q, sdk, _ = sdk_run_timer("8.5.2")
    if_ = q.ns["_vnf_wrap_if"](sdk_if("8.5.2"))
    changed = q.ns["_vnf_timer_target_changed"]
    progress = q.ns["_vnf_timer_tick_progress"]

    def destination(number, ending=1):
        tick = sdk.Hide("toast") if number is None else sdk.SetVariable("counter", number)
        action = if_(True, tick, [sdk.SetVariable("route", ending), sdk.Return("done")])
        return q.ns["_vnf_timer_branches_outcome"](_new_timer(q, action), bind=True)

    first, next_number, removed = destination(1), destination(2), destination(None)
    assert changed(first, next_number)  # No numeric allowance before an actual tick.
    assert progress(first, next_number)
    for before, after in ((first, removed), (removed, first), (first, destination(2, ending=2))):
        assert changed(before, after)
        assert not progress(before, after)


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("change", ["dict", "key"])
def test_retained_input_value_cannot_redirect_remaining_edits(version, change):
    writes = []

    class Value:
        identity_fields = ("dict",)
        equality_fields = ("key",)

        def __init__(self):
            self.dict, self.key = {}, "first"

        def set_text(self, text):
            self.dict[self.key] = text
            writes.append((self.key, text))
            setattr(self, change, {} if change == "dict" else "second")

        def enter(self):
            pytest.fail("Enter ran on the replacement destination")

    def prepare(p):
        widget = p.widgets["owned"]
        widget.pixel_width = 3
        widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)
        widget.value = Value()
        widget.changed = widget.value.set_text

    def exercise(p):
        p.ns["_vnf_execute_observation"]()
        return "still open"

    p = scenario(version, kind="value", prepare=prepare, exercise=exercise)
    p.run()
    assert writes == [("first", "a")]
    receipt, = [e for e in p.client.events if e.get("input_nonce") == "once"]
    assert not receipt["success"] and "Enter was not pressed" in receipt["reason"]


@pytest.mark.parametrize("target", ["field", "inherited", "class", "screen"])
@pytest.mark.parametrize("redirect", [True, False])
def test_retained_input_rechecks_the_destination_of_each_write(target, redirect):
    writes = []

    class StoreDict(dict):
        def items(self):
            pytest.fail("The binding check called a custom mapping method")

    class Store:
        def __init__(self):
            self.__dict__ = StoreDict()

    class Holder:
        __slots__ = ("hero",)

    class Shared:
        hero = SimpleNamespace()

    class Child(Shared):
        pass

    class Value:
        def __init__(self):
            if target != "screen":
                self.object, self.field = Store(), "party.hero.name"
                if target == "field":
                    self.object.party = Holder()
                    self.object.party.hero = SimpleNamespace()
                else:
                    self.object.party = Child() if target == "inherited" else Child
            else:
                self.screen, self.variable = SimpleNamespace(scope={}), "name"

        def set_text(self, text):
            # The SDK resolves the path or scope again on each edit.
            if target != "screen":
                owner = self.object.party.hero
                owner.name = text
                if redirect and target == "field":
                    self.object.party.hero = SimpleNamespace()
                elif redirect:
                    Shared.hero = SimpleNamespace()
            else:
                owner = self.screen.scope
                owner[self.variable] = text
                if redirect:
                    self.screen.scope = {}
            writes.append((owner, text))

        def enter(self):
            writes.append((None, "Enter"))

    def prepare(p):
        widget = p.widgets["owned"]
        widget.pixel_width = 3
        widget.size = lambda: (len(widget.rendered_text[1]) + len(widget.rendered_text[4]), 1)
        widget.value = Value()
        widget.changed = widget.value.set_text

    def exercise(p):
        p.ns["_vnf_execute_observation"]()
        return "still open"

    p = scenario("8.5.2", kind="value", prepare=prepare, exercise=exercise)
    p.run()
    receipt, = [e for e in p.client.events if e.get("input_nonce") == "once"]
    if redirect:
        assert [text for _, text in writes] == ["a"]
        assert not receipt["success"] and "Enter was not pressed" in receipt["reason"]
    else:
        assert [text for _, text in writes] == ["a", "ab", "abc", "Enter"]
        assert receipt["success"]


def test_input_fallback_requires_stored_destination_and_enter():
    check = scenario("8.5.2").ns["_vnf_input_callbacks_current"]

    class Value:
        __slots__ = ("owner", "name", "enter")
        identity_fields = ("owner",)
        equality_fields = ("name",)

        def __getattr__(self, attr):
            pytest.fail("A binding check invoked the fallback for " + attr)

    value = Value()
    value.owner, value.name = {}, "answer"
    widget = SimpleNamespace(value=value)
    delivery = {}
    assert check(widget, delivery)
    assert not check(widget, delivery)  # Enter is dynamic.
    value.enter = lambda: None
    delivery = {}
    assert check(widget, delivery)
    assert check(widget, delivery)
    del value.name
    assert not check(widget, delivery)


def test_hidden_input_destination_never_calls_a_getter_or_custom_equality():
    class Hidden:
        @property
        def hero(self):
            pytest.fail("Tried to resolve a property")

        def __getattr__(self, attr):
            pytest.fail("Tried a dynamic attribute lookup")

    class Unrelated:
        def __hash__(self):
            return hash("missing")

        def __eq__(self, other):
            pytest.fail("Compared a custom dictionary key")

    owner = Hidden()
    owner.__dict__[Unrelated()] = "unrelated"
    check = scenario("8.5.2").ns["_vnf_input_callbacks_current"]
    owner.visible = SimpleNamespace(name="visible")
    for root, path, verified in ((owner, "hero.name", False), (owner, "missing.name", False),
                                 (Hidden, "hero.name", False), (owner, "visible.name", True)):
        widget = SimpleNamespace(value=SimpleNamespace(object=root, field=path))
        delivery = {}
        # Publication records even an unknown destination. Typing requires
        # proof of the same owner without running a getter or key comparison.
        assert check(widget, delivery)
        assert check(widget, delivery) is verified


def test_replay_does_not_compare_an_unselected_custom_value():
    class Other:
        def __eq__(self, value):
            pytest.fail("replay compared an unselected game value")

    ns, events, calls, _, ctx = rewind_pipeline()
    ns["renpy"].exports.roll_forward_info = lambda: "leave"
    runtime = ns["_vnf_runtime"]
    runtime.active_menu_serial, runtime.timeline_serial = 7, 3
    runtime._vnf_choice_pre_sets, runtime._vnf_choice_pre_resolve_steps = {}, {}
    ns["_vnf_current_menu_context"] = [dict(
        native_input=(7, 3, ctx, 1, (), None),
        choices=[dict(index=1, label="Leave"), dict(index=2, label="Stay")],
        value_map={1: "leave", 2: Other()}, pre_sets={})]
    ns["_vnf_cmd_replay"]("replay", {"nonce": "forward"})
    ns["_vnf_execute_native_action_once"]()
    assert len(calls) == 1 and events[-1]["success"]
