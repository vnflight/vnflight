"""A click delivers the very object the reader chose, told apart by identity.

Equal-looking game objects (two keys of one kind) are only unverified by
value, so the row that now names another one must be recognized without ever
running the game's own comparison."""
import collections
import functools
import itertools
import math
from collections import namedtuple
from types import SimpleNamespace

import pytest

from sdk_action_bindings import install
from shim_loader import exec_shim_nodes, shim_nodes
from shim_spec_helpers import Text
from test_input_discovery import Drag
from test_key_actions import Keymap, binding_publication
from test_modal_reachability import Button, Container, engine
from test_own_modal_choice_publication import install_scraper

VERSIONS = ("6.99.12", "7.5.2", "8.5.2")


class Key:
    compared = []

    def __init__(self):
        self.name = "Key"

    def __eq__(self, other):
        self.compared.append(other)
        return type(self) is type(other) and self.name == other.name


class Case:
    def __init__(self, version, kind):
        self.e = engine()
        self.sdk = install(self.e.ns, version)
        self.kind = kind
        self.delivered = []
        self.e.ns["renpy"].end_interaction = self.delivered.append
        self.seen, self.other = Key(), Key()

    def give(self, item):
        self.delivered.append(item)

    def action(self, item):
        if self.kind == "Function":
            return self.sdk.Function(self.give, item)
        return self.sdk.Return(item)

    def button(self, item):
        if self.kind == "alternate":
            button = Button("Pick", self.sdk.Return("primary"))
            button.alternate = self.sdk.Return(item)
        else:
            button = Button("Pick", self.action(item))
        button._location = ("owned-test.rpy", 10)
        return button

    def point(self, button, item):
        if self.kind == "alternate":
            button.alternate = self.sdk.Return(item)
        else:
            button.action = self.action(item)

    def queue(self):
        """Publish [seen, other, footer] and queue a click on the first row."""
        self.chosen, self.peer = self.button(self.seen), self.button(self.other)
        screen = self.e.add("panel")
        self.box = screen.child = Container(self.chosen, self.peer, Text("footer"))
        screen.children = [self.box]
        self.scrape = install_scraper(self.e)  # The full scrape: all rows share one snapshot.
        self.click_again("item")

    def click_again(self, nonce):
        self.scrape()
        wanted = "Pick (right click)" if self.kind == "alternate" else "Pick"
        iid = next(row["id"] for row in self.e.ns["_vnf_runtime"]._vnf_current_interactions
                   if row["display_label"] == wanted)
        self.e.ns["_vnf_cmd_act"]("act", dict(id=iid, nonce=nonce))
        assert not self.delivered
        Key.compared.clear()

    def finish(self, nonce):
        self.e.ns["_vnf_execute_native_action_once"]()
        receipt, = [event for event in self.e.p.events
                    if event.get("nonce") == nonce and event.get("execution_pending") is False]
        return receipt

    def run(self, *children):
        self.box.children = list(children)
        return self.finish("item")

@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["Return", "Function"])
@pytest.mark.parametrize("rebuilt", [False, True], ids=["retained", "rebuilt"])
@pytest.mark.parametrize("shifted", [False, True], ids=["in place", "shifted"])
def test_a_row_that_now_names_the_other_object_is_refused(version, kind, rebuilt, shifted):
    case = Case(version, kind)
    case.queue()
    row = case.button(case.seen) if rebuilt else case.chosen
    case.point(row, case.other)
    case.point(case.peer, case.seen)
    receipt = case.run(*([Text("tip"), row, case.peer] if shifted else [row, case.peer, Text("footer")]))
    assert receipt["success"] is False and receipt["reason"] == "binding_changed", receipt
    assert not case.delivered and not Key.compared


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["Return", "Function"])
@pytest.mark.parametrize("shifted", [False, True], ids=["in place", "shifted"])
def test_the_same_object_is_still_delivered(version, kind, shifted):
    case = Case(version, kind)
    case.queue()
    case.point(case.chosen, case.seen)  # A new action naming the same object.
    receipt = case.run(*([Text("tip"), case.chosen, case.peer] if shifted
                         else [case.chosen, case.peer, Text("footer")]))
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is case.seen


@pytest.mark.parametrize("version", VERSIONS)
def test_a_screen_that_builds_fresh_objects_on_each_redraw_stays_clickable(version):
    case = Case(version, "Return")
    case.queue()
    fresh = Key()
    receipt = case.run(case.button(fresh), case.button(Key()), Text("footer"))
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is fresh


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("rebuilt", [False, True], ids=["retained", "rebuilt"])
def test_a_right_click_action_follows_the_same_rule(version, rebuilt):
    case = Case(version, "alternate")
    case.queue()
    row = case.button(case.seen) if rebuilt else case.chosen
    case.point(row, case.other)
    case.point(case.peer, case.seen)
    receipt = case.run(row, case.peer, Text("footer"))
    assert receipt["success"] is False and not case.delivered and not Key.compared, receipt
    case = Case(version, "alternate")
    case.queue()
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is case.seen

@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["Return", "Function"])
@pytest.mark.parametrize("order", ["same", "swapped"])
def test_objects_in_a_dictionary_are_compared_by_their_key(version, kind, order):
    case = Case(version, kind)
    take, leave = case.seen, case.other
    case.seen, case.other = dict(take=take, leave=leave), None
    case.queue()
    now = [("leave", leave), ("take", take)] if order == "same" else [("leave", take), ("take", leave)]
    case.point(case.chosen, dict(now))
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is (order == "same"), receipt
    assert [item["take"] is take for item in case.delivered] == ([True] if order == "same" else [])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["Return", "Function"])
def test_an_object_seen_in_another_row_is_not_a_fresh_one(version, kind):
    case = Case(version, kind)
    case.queue()
    receipt = case.run(case.button(case.other), case.button(Key()), Text("footer"))
    assert receipt["success"] is False and receipt["reason"] == "binding_changed", receipt
    assert not case.delivered and not Key.compared


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("rebuilt", [False, True], ids=["retained", "rebuilt"])
def test_reading_the_swapped_rows_again_makes_them_clickable(version, rebuilt):
    # The refusal must not outlive a new look at the screen.
    case = Case(version, "Return")
    case.queue()
    row = case.button(case.seen) if rebuilt else case.chosen
    case.point(row, case.other)
    case.point(case.peer, case.seen)
    assert case.run(row, case.peer, Text("footer"))["success"] is False
    case.click_again("again")
    receipt = case.finish("again")
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is case.other


@pytest.mark.parametrize("version", VERSIONS)
def test_fresh_objects_stay_clickable_after_many_redraws(version):
    case = Case(version, "Return")
    case.queue()
    for _ in range(3):
        shown = [case.button(Key()), case.button(Key())]
        case.box.children = shown + [Text("footer")]
        case.scrape()
    receipt = case.finish("item")
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is shown[0].action.value
    # Swapping what the latest redraw showed is still a different choice.
    case = Case(version, "Return")
    case.queue()
    shown = [case.button(Key()), case.button(Key())]
    case.box.children = shown + [Text("footer")]
    case.scrape()
    receipt = case.run(case.button(shown[1].action.value), case.button(shown[0].action.value), Text("footer"))
    assert receipt["success"] is False and not case.delivered, receipt


@pytest.mark.parametrize("version", VERSIONS)
def test_a_failing_game_comparison_does_not_stop_the_screen_from_being_read(version, monkeypatch):
    def broken(self, other):
        raise ValueError("no comparison")
    case = Case(version, "Return")
    case.queue()
    monkeypatch.setattr(Key, "__eq__", broken)
    case.box.children = [case.button(Key()), case.button(Key()), Text("footer")]
    case.scrape()
    assert case.finish("item")["success"] is False and not case.delivered
    case.click_again("again")
    assert case.finish("again")["success"] is True and len(case.delivered) == 1


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("now", ["same", "other", "rebuilt"])
def test_a_screen_key_follows_the_same_rule(version, now):
    p = binding_publication(version)
    ns, seen, other = p.ns, Key(), Key()
    row = p.row(seen)
    keymap, cls = p.widget, type(row["_action_obj"])
    keymap.style = SimpleNamespace(activate_sound=None)
    keymap.keymap = {"i": row["_action_obj"]}
    p.owner.children = [keymap]
    function = ns["_vnf_key_function"]
    ns["_vnf_runtime"].key_route_types = {id(Keymap): (Keymap, "Keymap", function(Keymap.event))}
    ns["_vnf_runtime"].input_discovery_types = {id(Keymap): (Keymap, "Keymap")}
    ns["_vnf_runtime"].key_action_contracts = {id(cls): (cls, tuple(
        (name, function(getattr(cls, name, None)))
        for name in ("__call__", "get_sensitive", "value_to_set", "current_value")))}
    ns["_vnf_key_consumer"] = lambda key: ((p.owner.children[0], p.owner), None)
    ns["renpy"].display.behavior.is_sensitive = lambda action: True
    if now == "rebuilt":  # What a redraw does when the keys trade their items.
        fresh = Keymap.__new__(Keymap)
        fresh.__dict__.update(keymap.__dict__)
        fresh.keymap = {"i": cls(other), "j": cls(seen)}
        p.owner.children = [fresh]
    else:
        keymap.keymap["i"] = cls(seen if now == "same" else other)
    refusal = []
    live = ns["_vnf_live_key_action"](row["_native_locator"], refusal, [], [], [])
    assert (live is keymap.keymap["i"] and not refusal) if now == "same" else (
        live is None and refusal == ["binding_changed"])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("now", ["same", "other"])
def test_a_drag_click_follows_the_same_rule(version, now):
    e = engine()
    ns, sdk, seen, other = e.ns, install(e.ns, version), Key(), Key()
    owner, widget = e.add("drag"), Drag("pick")
    widget.clicked = sdk.Return(seen)
    owner.child, owner.children = widget, [widget]
    ns["renpy"].display.dragdrop = SimpleNamespace(Drag=Drag)
    exec_shim_nodes(shim_nodes("_vnf_drag_click_row", "_vnf_live_drag_click"), ns)
    ns["_vnf_drag_methods_native"] = lambda w: True
    ns["_vnf_pointer_target_reachable"] = lambda *args: True
    ns["_vnf_click_root_target"] = lambda *args: widget
    screen = ns["_vnf_screen_input_snapshot"]()[0][0]
    row = ns["_vnf_drag_click_row"](owner, (0,), widget, screen, dict(label="Pick"), {})
    widget.clicked.value = seen if now == "same" else other
    refusal = []
    live = ns["_vnf_live_drag_click"](row["_native_locator"], refusal, [], [], [])
    assert (live is widget.clicked and not refusal) if now == "same" else (
        live is None and refusal == ["binding_changed"])

class Party:
    """A large first argument: reading it spends the whole capture budget."""
    def __init__(self):
        self.log = [[n] * 5 for n in range(150)]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("shape", ["argument", "later action", "default", "closure", "callable", "own action"])
def test_every_way_to_name_an_object_is_compared(version, shape):
    case, party = Case(version, "Function"), Party()
    give = lambda *args: case.delivered.append(args[-1])
    class Use:
        def __init__(self, item):
            self.item = item
        def __call__(self):
            give(self.item)
    uses = {id(item): Use(item) for item in (case.seen, case.other)}
    def action(item):
        if shape == "argument":
            return case.sdk.Function(give, party, item)
        if shape == "default":
            return case.sdk.Function(lambda item=item: give(item))
        if shape == "closure":
            return case.sdk.Function(lambda: give(item))
        if shape == "callable":
            return case.sdk.Function(uses[id(item)])
        if shape == "own action":
            return uses[id(item)]
        return [case.sdk.Function(give, party), case.sdk.Return(item)]
    case.action = action
    case.queue()
    case.point(case.chosen, case.other)
    case.point(case.peer, case.seen)
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is False and receipt["reason"] == "binding_changed", receipt
    assert not case.delivered


@pytest.mark.parametrize("version", VERSIONS)
def test_a_closure_may_hold_a_new_object_on_the_same_button(version):
    # A callback closes over its controller, which a game may replace at will.
    case = Case(version, "Function")
    state = [None]
    def action(item):
        view = object()
        def use():
            state[0] = view
            case.delivered.append(item)
        def redraw():
            nonlocal view
            view = object()
        case.redraw = redraw
        return case.sdk.Function(use)
    case.action = action
    case.queue()
    case.redraw()
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is True and case.delivered == [case.seen], receipt


@pytest.mark.parametrize("version", VERSIONS)
def test_an_argument_that_outgrows_the_budget_does_not_refuse_its_own_row(version):
    case, party = Case(version, "Function"), Party()
    party.log = party.log[:60]
    case.action = lambda item: case.sdk.Function(lambda *args: case.delivered.append(args[-1]), party, item)
    case.queue()
    party.log.extend([n] * 5 for n in range(90))
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is True, receipt
    assert len(case.delivered) == 1 and case.delivered[0] is case.seen


@pytest.mark.parametrize("version", VERSIONS)
def test_a_right_click_knows_the_objects_of_the_other_rows(version):
    case = Case(version, "alternate")
    case.queue()
    receipt = case.run(case.button(case.other), case.button(Key()), Text("footer"))
    assert receipt["success"] is False and receipt["reason"] == "binding_changed", receipt
    assert not case.delivered


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("wrapper", ["callable", "named tuple"])
@pytest.mark.parametrize("swapped", [False, True])
def test_a_new_wrapper_around_the_same_object_is_not_a_change(version, wrapper, swapped):
    case = Case(version, "Function")
    Pair = namedtuple("Pair", "item")
    class Give:  # Stateless, and new on every redraw.
        def __call__(self, item):
            case.delivered.append(item)
    def action(item):
        if wrapper == "callable":
            return case.sdk.Function(Give(), item)
        return case.sdk.Function(lambda pair: case.delivered.append(pair.item), Pair(item))
    case.action = action
    case.queue()
    case.point(case.chosen, case.other if swapped else case.seen)
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is not swapped, receipt
    assert [item is case.seen for item in case.delivered] == ([] if swapped else [True])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("holder", ["fields", "slots", "builtin method"])
@pytest.mark.parametrize("swapped", [False, True])
def test_a_callable_that_holds_the_object_names_it(version, holder, swapped):
    """Function(Take(item)): both rows' callables are rebuilt on a redraw."""
    case = Case(version, "Function")
    class Take:
        if holder == "slots":
            __slots__ = ("item",)
        def __init__(self, item):
            self.item = item
        def __call__(self):
            case.delivered.append(self.item)
    kept, lists = {}, {id(case.seen): [], id(case.other): []}
    def action(item):
        if holder == "builtin method":
            return case.sdk.Function(lists[id(item)].append, 1)  # New on every read.
        if holder == "slots":  # Its contents cannot be read: only the same one is known.
            return case.sdk.Function(kept.setdefault(id(item), Take(item)))
        return case.sdk.Function(Take(item))
    case.action = action
    case.queue()
    if swapped:
        case.point(case.chosen, case.other)
        case.point(case.peer, case.seen)
    else:
        case.point(case.chosen, case.seen)
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is not swapped, receipt
    if holder == "builtin method":
        assert lists == {id(case.seen): [] if swapped else [1], id(case.other): []}
    else:
        assert [item is case.seen for item in case.delivered] == ([] if swapped else [True])


def first():
    CALLED.append("first")


def second():
    CALLED.append("second")


class Actor:
    def one(self):
        CALLED.append("one")

    def two(self):
        CALLED.append("two")


CALLED = []


def wrapped(name):
    """Ren'Py wraps list.append and list.remove in one function body."""
    def run(self):
        CALLED.append(name)
    return run


class Wrapped:
    one, two = wrapped("one"), wrapped("two")


def run_it(function, *args):
    function(*args)


CALLABLES = {
    "builtin method": lambda items, _: (lambda: items.append, lambda: items.remove, (1,)),
    "builtin method of another list": lambda items, other: (lambda: items.append, lambda: other.append, (1,)),
    "slot method": lambda items, _: (lambda: items.__contains__, lambda: items.__delitem__, (0,)),
    "module function": lambda *_: (lambda: math.sin, lambda: math.cos, (1,)),
    "function": lambda *_: (lambda: first, lambda: second, ()),
    "method": lambda *_: (lambda actor=Actor(): actor.one, lambda actor=Actor(): actor.two, ()),
    "class": lambda *_: (lambda: Actor, lambda: Wrapped, ()),
    "method of a type": lambda items, _: (lambda: list.append, lambda: list.remove, (items, 1)),
}


PLACES = ("Function", "action", "partial", "argument", "after a long read")


@pytest.mark.parametrize("version", VERSIONS)
def test_another_callable_is_told_apart_wherever_an_action_holds_it(version):
    case, party = Case(version, "Function"), Party()
    ns, Function = case.e.ns, case.sdk.Function
    def changed(before, after, retained):
        record = ns["_vnf_capture_action_binding"](before)
        return (ns["_vnf_assess_action_binding"](record, after) == "changed"
                or ns["_vnf_names_another_object"](record, ns["_vnf_capture_action_binding"](after), retained))
    for name, place, retained in itertools.product(CALLABLES, PLACES, (True, False)):
        before, after, args = CALLABLES[name]([1], [1])
        build = {
            "Function": lambda f: Function(f, *args),
            "action": lambda f: f,
            "partial": lambda f: Function(functools.partial(f, *args)),
            "argument": lambda f: Function(run_it, f, *args),
            "after a long read": lambda f: [Function(run_it, party), Function(f, *args)],
        }[place]
        # An argument's new owner proves nothing on a rebuilt row.
        proven = retained or place != "argument" or name != "builtin method of another list"
        assert not changed(build(before()), build(before()), retained), (name, place, retained)
        assert changed(build(before()), build(after()), retained) is proven, (name, place, retained)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("now", ["same", "other name", "other list"])
def test_a_bare_builtin_action_is_told_apart_by_name_and_list(version, now):
    case, items, other = Case(version, "Function"), [1, 2], [1, 2]
    case.action = lambda item: items.pop if item is case.seen else case.sdk.Return("peer")
    case.queue()
    case.chosen.action = {"same": items.pop, "other name": items.clear, "other list": other.pop}[now]
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is (now == "same"), receipt
    assert (items, other) == ([1] if now == "same" else [1, 2], [1, 2])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("row", ["retained", "rebuilt"])
def test_methods_that_share_one_body_are_different(version, row):
    case, thing = Case(version, "Function"), Wrapped()
    CALLED.clear()
    case.action = lambda item: case.sdk.Function(run_it, thing.one if item is case.seen else thing.two)
    case.queue()
    chosen = case.button(case.other) if row == "rebuilt" else case.chosen
    case.point(chosen, case.other)
    receipt = case.run(chosen, case.peer, Text("footer"))
    assert receipt["success"] is False and not CALLED, receipt


@pytest.mark.parametrize("version", VERSIONS)
def test_an_argument_method_of_a_fresh_object_stays_clickable(version):
    case = Case(version, "Function")
    case.action = lambda item: case.sdk.Function(run_it, {1: 2}.get, 1)
    case.queue()
    receipt = case.run(case.button(None), case.button(None), Text("footer"))
    assert receipt["success"] is True, receipt


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("row", ["retained", "rebuilt"])
def test_two_rows_that_trade_builtin_methods_are_refused(version, row):
    case, items = Case(version, "Function"), [1]
    case.action = lambda item: case.sdk.Function(items.append if item is case.seen else items.remove, 1)
    case.queue()
    chosen, peer = (case.chosen, case.peer) if row == "retained" else (case.button(None), case.button(None))
    case.point(chosen, case.other)
    case.point(peer, case.seen)
    receipt = case.run(chosen, peer, Text("footer"))
    assert receipt["success"] is False and receipt["reason"] == "binding_changed" and items == [1], receipt


@pytest.mark.parametrize("version", VERSIONS)
def test_a_callable_is_told_apart_wherever_reading_stops(version):
    """A large earlier argument ends the reading at any point after it."""
    case, items, noop = Case(version, "Function"), [1], lambda *args, **kwargs: None
    ns, Function = case.e.ns, case.sdk.Function
    capture = ns["_vnf_capture_action_binding"]
    places = (
        lambda big, f: Function(noop, big, f),
        lambda big, f: Function(noop, a=big, z=f),
        lambda big, f: Function(functools.partial(noop, big, f)),
        lambda big, f: [Function(noop, big), Function(f)],
        lambda big, f: [Function(noop, big), f],
        lambda big, f: [Function(noop, big), Function(noop, f)],
        lambda big, f: [Function(noop, big), case.sdk.Return(f)],
    )
    for size in (0, *range(490, 513)):
        big = list(range(size))
        for number, build in enumerate(places):
            record = capture(build(big, items.append))
            for now, retained in itertools.product((items.append, items.remove, first), (True, False)):
                action = build(big, now)
                changed = (ns["_vnf_assess_action_binding"](record, action) == "changed"
                           or ns["_vnf_names_another_object"](record, capture(action), retained))
                assert changed is (now != items.append), (size, number, now, retained)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("now", ["same", "swapped"])
@pytest.mark.parametrize("row", ["retained", "rebuilt"])
def test_a_method_after_a_large_argument_runs_only_if_it_is_the_same(version, now, row):
    case, party, items = Case(version, "Function"), Party(), [1]
    call = lambda party, method: method(1)
    case.action = lambda item: case.sdk.Function(call, party, items.append if item is case.seen else items.remove)
    case.queue()
    item = case.seen if now == "same" else case.other
    chosen = case.button(item) if row == "rebuilt" else case.chosen
    case.point(chosen, item)
    receipt = case.run(chosen, case.peer, Text("footer"))
    assert receipt["success"] is (now == "same"), receipt
    assert items == ([1, 1] if now == "same" else [1])


@pytest.mark.parametrize("version", VERSIONS)
def test_a_function_name_never_runs_game_code(version):
    class Name(str):
        def __eq__(self, other):
            raise ValueError("game comparison")
        __ne__, __hash__ = __eq__, str.__hash__
    case = Case(version, "Function")
    def action(item):
        def use():
            case.delivered.append(item)
        use.__name__ = Name("use")
        return case.sdk.Function(use)
    case.action = action
    case.queue()
    case.point(case.chosen, case.seen)
    case.scrape()
    receipt = case.run(case.chosen, case.peer, Text("footer"))
    assert receipt["success"] is True and case.delivered == [case.seen], receipt


@pytest.mark.parametrize("version", VERSIONS)
def test_a_swap_inside_a_named_tuple_is_refused_wherever_reading_stops(version):
    """The game builds the pair anew on every redraw; what it holds decides."""
    case, noop, items = Case(version, "Function"), lambda *args, **kwargs: None, [1]
    ns, Function = case.e.ns, case.sdk.Function
    Pair = collections.namedtuple("Pair", "item count")
    capture, mine, other = ns["_vnf_capture_action_binding"], case.seen, case.other
    values = (
        (lambda: Pair(mine, 1), lambda: Pair(other, 1)),
        (lambda: Pair(1, mine), lambda: Pair(1, other)),
        (lambda: Pair(1, 1), lambda: Pair(2, 1)),
        (lambda: Pair(1, "one"), lambda: Pair(1, "two")),
        (lambda: Pair(items.append, 1), lambda: Pair(items.remove, 1)),
        (lambda: Pair(Pair(mine, 1), 1), lambda: Pair(Pair(other, 1), 1)),
    )
    def changed(before, action):
        return (ns["_vnf_assess_action_binding"](before, action) == "changed"
                or ns["_vnf_names_another_object"](before, capture(action), True))
    for size in (0, *range(490, 513)):
        party = Party()
        party.log = list(range(size))
        for number, (shown, swapped) in enumerate(values):
            for place in (lambda v: Function(noop, party, v), lambda v: Function(noop, party, z=v)):
                record = capture(place(shown()))
                assert changed(record, place(swapped())), (size, number)
                # Where reading stops just before a rebuilt pair, the same
                # one can be refused too; an ordinary action never is.
                assert size or not changed(record, place(shown())), number
