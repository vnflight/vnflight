"""Native screen key overrides cannot be bypassed by direct agent commands."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_shim_static import load_shim_functions


class Keymap:
    def __init__(self, key, action=None, capture=True):
        class NativeDict(dict):
            def iteritems(self):
                return iter(self.items())
        self.keymap, self.capture = NativeDict({key: action}), capture
        self.style = NS(activate_sound=None)


class NullAction:
    def __call__(self):
        return None


class Rollback:
    def __init__(self, **kwargs):
        self.args, self.kwargs = (), kwargs


class Skip:
    def __init__(self, fast=False, confirm=False):
        self.fast, self.confirm = fast, confirm


class RollForward:
    pass


class ShowIf:
    def __init__(self, child, condition):
        self.child, self.condition = child, condition


def scenario(*widgets, sensitive=True):
    ns = load_shim_functions("_vnf_screen_command_refusal", "_vnf_skip_refusal",
                            namespace={"renpy": NS(config=NS())})
    renpy = ns["renpy"]
    renpy.display.behavior.Keymap = Keymap
    renpy.config.keymap = {}
    renpy.config.skipping = None
    for cls in (NullAction, Rollback, RollForward, Skip):
        ns["_vnf_runtime"].action_binding_types[(False, id(cls))] = (cls, cls.__name__)
    root = NS(children=list(widgets))
    ns["_vnf_screen_input_snapshot"] = lambda: (
        [("screens", "minigame", root, root, sensitive, False)], {})
    return ns


ENGINE_EVENTS = json.loads((Path(__file__).parent /
    "fixtures/engine_command_keymaps.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("version", sorted(ENGINE_EVENTS))
@pytest.mark.parametrize("kind,key", [("rollback", "rollback"), ("skip", "toggle_skip"),
                                     ("rollforward", "rollforward")])
def test_native_captured_key_blocks_player_and_agent_without_running_action(version, kind, key):
    class IgnoreEvent(Exception):
        pass
    calls = []
    native = dict(
        renpy=NS(exports=NS(play=lambda _: None),
                 display=NS(core=NS(IgnoreEvent=IgnoreEvent))),
        map_event=lambda event, name: event == name,
        run=lambda action: calls.append("native") or action())
    exec(ENGINE_EVENTS[version]["event"], native)
    widget = Keymap(key, NullAction())
    with pytest.raises(IgnoreEvent):
        native["event"](widget, key, 0, 0, 0)
    assert calls == ["native"]
    ns = scenario(widget)
    result = ns["_vnf_screen_command_refusal"](kind)
    assert result["reason"] == "screen_blocks_" + kind
    assert calls == ["native"]


@pytest.mark.parametrize("kind,key,action", [
    ("rollback", "rollback", Rollback(force=False)),
    ("skip", "toggle_skip", Skip()),
    ("rollforward", "rollforward", RollForward()),
])
def test_unchanged_native_command_binding_is_allowed(kind, key, action):
    ns = scenario(Keymap(key, action))
    assert ns["_vnf_screen_command_refusal"](kind) is None


@pytest.mark.parametrize("action", [Skip(fast=True), Skip(confirm=True), lambda: None])
def test_agent_does_not_bypass_a_different_or_confirmed_skip_route(action):
    ns = scenario(Keymap("toggle_skip", action))
    assert ns["_vnf_screen_command_refusal"]("skip")["reason"] == "screen_blocks_skip"


@pytest.mark.parametrize("widget,sensitive", [
    (Keymap("rollback", NullAction(), capture=False), True),
    (Keymap("rollback", None, capture=False), True),
    (Keymap("inventory", NullAction()), True),
    (Keymap("K_PAGEUP", NullAction()), True),
    (Keymap("rollback", NullAction()), False),
    (ShowIf(Keymap("rollback", NullAction()), False), True),
])
def test_unrelated_inactive_or_non_capturing_keys_do_not_block_rewind(widget, sensitive):
    assert scenario(widget, sensitive=sensitive)["_vnf_screen_command_refusal"]("rollback") is None


def test_named_alias_and_changed_screen_are_checked_at_execution():
    ns = scenario(Keymap("game_back", NullAction()))
    ns["renpy"].config.keymap = {"game_back": ["rollback"]}
    assert ns["_vnf_screen_command_refusal"]("rollback")["reason"] == "screen_blocks_rollback"
    ns["renpy"].config.keymap["game_back"] = ["game_menu"]
    assert ns["_vnf_screen_command_refusal"]("rollback") is None


def test_cyclic_alias_or_failed_snapshot_refuses_instead_of_hanging_or_bypassing():
    ns = scenario(Keymap("cyclic", NullAction()))
    ns["renpy"].config.keymap = {"cyclic": ["cyclic"]}
    assert ns["_vnf_screen_command_refusal"]("rollback")["reason"] == "screen_command_unverified"
    def unavailable():
        raise OSError("snapshot unavailable")
    ns["_vnf_screen_input_snapshot"] = unavailable
    assert ns["_vnf_screen_command_refusal"]("rollback")["reason"] == "screen_command_unverified"


def test_branching_alias_expansion_has_a_total_work_bound():
    ns = scenario(Keymap("branch0", NullAction()))
    ns["renpy"].config.keymap = {"branch%d" % i: ["branch%d" % (i + 1)] * 2
                               for i in range(40)}
    assert ns["_vnf_screen_command_refusal"]("rollback")["reason"] == "screen_command_unverified"


def test_stopping_skip_is_possible_even_when_screen_blocks_starting_it():
    ns = scenario(Keymap("toggle_skip", NullAction()))
    native = NS(get_sensitive=lambda: True)
    assert ns["_vnf_skip_refusal"](native)["reason"] == "screen_blocks_skip"
    ns["renpy"].config.skipping = "slow"
    assert ns["_vnf_skip_refusal"](native) is None


@pytest.mark.parametrize('block_at', ['admission', 'execution', None])
def test_replay_respects_screen_capture_at_admission_and_before_running(block_at):
    from test_rewind_load_safety import rewind_pipeline
    ns, events, calls, cache, context = rewind_pipeline()
    load_shim_functions('_vnf_screen_command_refusal', namespace=ns)
    ns['renpy'].display.behavior.Keymap = Keymap
    ns['renpy'].config.keymap = {}
    ns['_vnf_runtime'].action_binding_types[(False, id(NullAction))] = (NullAction, 'NullAction')
    root = NS(children=[Keymap('rollforward', NullAction())])
    records = [('screens', 'owned_minigame', root, root, True, False)]
    current = [records if block_at == 'admission' else []]
    ns['_vnf_screen_input_snapshot'] = lambda: (current[0], {})

    ns['_vnf_cmd_replay']('replay', {'nonce': 'owned-forward'})
    if block_at == 'execution':
        current[0] = records
    ns['_vnf_execute_native_action_once']()

    assert len(calls) == int(block_at is None)
    assert ns['_vnf_runtime']._vnf_native_action_queue is None
    assert ns['_vnf_runtime'].native_command_pending is None
    receipt, = events
    assert receipt['success'] is (block_at is None)
    if block_at is not None:
        assert receipt['reason'] == 'screen_blocks_rollforward'


def test_large_screen_and_non_capturing_callbacks_never_bypass_unknown_effects():
    calls = []
    ns = scenario(Keymap('rollforward', lambda: calls.append('game-effect'), capture=False))
    assert ns['_vnf_screen_command_refusal']('rollforward')['reason'] == 'screen_blocks_rollforward'
    assert calls == []  # A direct replay cannot silently omit the game's callback.
    ns = scenario(*[NS(children=[]) for _ in range(4097)])
    assert ns['_vnf_screen_command_refusal']('rollforward')['reason'] == 'screen_command_unverified'


# ---- the first binding native dispatch reaches decides ---------------------------------

class MultiBox:
    """A native fixed layout: MultiBox.event offers the event to the last child first."""
    def __init__(self, children, order_reverse=False):
        self.children, self.first = list(children), False
        self.offsets, self.start_times = [(0, 0)] * len(self.children), [None] * len(self.children)
        self.style = NS(order_reverse=order_reverse)


def sdk_dispatch(version):
    """Keymap and MultiBox widgets that dispatch with the SDK's own event methods."""
    class IgnoreEvent(Exception):
        pass
    calls = []
    native = dict(
        renpy=NS(exports=NS(play=lambda _: None), display=NS(core=NS(IgnoreEvent=IgnoreEvent)),
                 game=NS(interface=NS(event_time=0))),
        map_event=lambda event, name: event == name, IgnoreLayers=LookupError,
        run=lambda action: "recorded answer" if isinstance(action, RollForward) else action())
    exec(ENGINE_EVENTS[version]["event"], native)
    keymap_event = native["event"]
    exec(sdk_fact(version, "display/layout.py:MultiBox.event"), native)

    class SdkKeymap(Keymap):
        event = keymap_event

    class SdkBox(MultiBox):
        event = native["event"]

    def dispatch(box):
        try:
            return box.event("rollforward", 0, 0, 0)
        except IgnoreEvent:
            return "captured"
    return NS(Keymap=SdkKeymap, MultiBox=SdkBox, dispatch=dispatch, calls=calls,
              events={"Keymap": keymap_event, "MultiBox": native["event"]})


@pytest.mark.parametrize("version", ["7.5.2", "8.0.3", "8.5.2"])
@pytest.mark.parametrize("plain_last, order_reverse", [(True, False), (False, False), (True, True), (False, True)])
def test_replay_follows_the_native_dispatch_order_of_a_fixed_layout(version, plain_last, order_reverse):
    sdk = sdk_dispatch(version)
    plain = sdk.Keymap("rollforward", RollForward())
    block = sdk.Keymap("rollforward", lambda: sdk.calls.append("replacement"))
    box = sdk.MultiBox([block, plain] if plain_last else [plain, block], order_reverse=order_reverse)
    native_value = sdk.dispatch(box)
    ns = scenario()
    ns["_vnf_runtime"].key_dispatch_events = sdk.events
    ns["_vnf_screen_input_snapshot"] = lambda: ([("screens", "minigame", box, box, True, False)], {})
    result = ns["_vnf_screen_command_refusal"]("rollforward")
    # The last child is offered the event first, unless the layout reverses the order.
    reaches_plain_first = plain_last != order_reverse
    assert (native_value, sdk.calls) == (("recorded answer", []) if reaches_plain_first
                                         else ("captured", ["replacement"]))
    if plain_last and not order_reverse:
        assert result is None  # The replacement behind it never runs.
    else:
        # A replacement reached first refuses; a reversed layout is not
        # settled by this scan, so it stays refused too.
        assert result["reason"] == "screen_blocks_rollforward"


@pytest.mark.parametrize("layout", ["sdk", "custom event"])
def test_replay_runs_only_where_the_sdk_dispatch_reaches_the_plain_binding_first(layout):
    from test_rewind_load_safety import rewind_pipeline
    sdk = sdk_dispatch("8.5.2")

    class Panel(sdk.MultiBox):
        # The game's own panel offers keys to its first child first.
        def event(self, ev, x, y, st):
            return self.children[0].event(ev, x, y, st)
    children = [sdk.Keymap("rollforward", lambda: sdk.calls.append("game route") or "handled"),
                sdk.Keymap("rollforward", RollForward())]
    box = (sdk.MultiBox if layout == "sdk" else Panel)(children)
    native_value = sdk.dispatch(box)
    ns, events, replays, cache, context = rewind_pipeline()
    load_shim_functions("_vnf_screen_command_refusal", namespace=ns)
    ns["renpy"].display.behavior.Keymap = Keymap
    ns["renpy"].config.keymap = {}
    ns["_vnf_runtime"].action_binding_types[(False, id(RollForward))] = (RollForward, "RollForward")
    ns["_vnf_runtime"].key_dispatch_events = sdk.events
    ns["_vnf_screen_input_snapshot"] = lambda: ([("screens", "owned", box, box, True, False)], {})
    ns["_vnf_cmd_replay"]("replay", {"nonce": "owned-forward"})
    ns["_vnf_execute_native_action_once"]()
    receipt = events[-1]
    if layout == "sdk":
        assert (native_value, sdk.calls) == ("recorded answer", [])
        assert len(replays) == 1 and receipt["success"] is True
    else:
        # The game's handler takes the key: replay must not go around it.
        assert (native_value, sdk.calls) == ("handled", ["game route"])
        assert len(replays) == 0 and receipt["reason"] == "screen_blocks_rollforward"


def test_a_plain_binding_outside_a_known_layout_order_does_not_settle_the_screen():
    sdk = sdk_dispatch("8.5.2")
    container = NS(children=[sdk.Keymap("rollforward", lambda: None), sdk.Keymap("rollforward", RollForward())])
    ns = scenario(container)
    ns["_vnf_runtime"].key_dispatch_events = sdk.events
    assert ns["_vnf_screen_command_refusal"]("rollforward")["reason"] == "screen_blocks_rollforward"
