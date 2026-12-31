"""A published right-click row executes only its own current native action."""
import ast
import json
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_modal_reachability import engine
from test_own_modal_choice_publication import install_scraper
from test_session_runtime import running_bridge  # noqa: F401
from credential_helpers import agent_environment, provision, shim_request
from vnflight import handlers
from vnflight.format import build_state_data, format_state_text
from vnflight.session_runtime import open_session


def scenario():
    e = engine()
    scrape = install_scraper(e)
    root = e.add("panel", label="Item")
    class Return:
        def __init__(self, value): self.value = value
        def __call__(self):
            e.calls.append(self.value)
            return self.value
    e.ns['_vnf_runtime'].action_binding_types[(False, id(Return))] = (Return, 'Return')
    root.child.alternate = Return("inspect")
    e.ns['renpy'].exports.play = lambda sound: e.calls.append(('sound', sound)) if sound else None
    e.ns['renpy'].end_interaction = e.p.ends.append
    def publish():
        scrape()
        return format_state_text(build_state_data(e.p.bridge.get_state()), fmt='json')['controls']
    return e, root, Return, publish


def alternate_row(publish):
    rows = publish()
    assert [row['label'] for row in rows] == ['Item', 'Item (right click)']
    return rows[1]


def test_alternate_is_a_separate_number_and_does_not_execute_primary():
    e, root, Return, publish = scenario()
    root.child.style.activate_sound = 'owned.ogg'
    row = alternate_row(publish)
    e.act(row['id'])
    assert e.calls == [('sound', 'owned.ogg'), 'inspect']
    assert e.p.ends == ['inspect']


def test_primary_click_is_unchanged():
    e, root, Return, publish = scenario()
    row = publish()[0]
    e.act(row['id'])
    assert e.calls == ['Item']


@pytest.mark.parametrize('change', ['remove', 'replace', 'mutate', 'covered', 'disabled', 'locked', 'screen_removed'])
def test_queued_alternate_refuses_a_changed_or_unreachable_target(change):
    e, root, Return, publish = scenario()
    row = alternate_row(publish)
    e.ns['_vnf_cmd_act']('act', dict(id=row['id'], nonce='alternate-stale'))
    if change == 'remove': root.child.alternate = None
    elif change == 'replace': root.child.alternate = Return('other')
    elif change == 'mutate': root.child.alternate.value = 'other'
    elif change == 'covered': e.add('cover', modal=True)
    elif change == 'disabled': root.child.sensitive = False
    elif change == 'locked': root.child.locked = True
    else: e.layers['screens'].clear()
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == [] and e.p.ends == []


@pytest.mark.parametrize('kind', ['disabled', 'locked', 'missing'])
def test_unavailable_alternate_does_not_look_selectable(kind):
    e, root, Return, publish = scenario()
    if kind == 'disabled': root.child.sensitive = False
    elif kind == 'locked': root.child.locked = True
    else: root.child.alternate = None
    assert not any(row['label'] == 'Item (right click)' for row in publish())


@pytest.mark.parametrize('value', [False, 0, 'inspect'])
def test_alternate_uses_native_return_values_and_primary_widget_sensitivity(value):
    e, root, Return, publish = scenario()
    root.child.alternate = Return(value)
    # Button.event runs the alternate without treating its sensitivity as
    # the primary widget's focusability. Match that native route.
    root.child.alternate.get_sensitive = lambda: False
    row = alternate_row(publish)
    e.act(row['id'])
    assert e.calls == [value] and e.p.ends == [value]


def test_repeat_scrape_preserves_binding_but_changed_alternate_revises_it():
    e, root, Return, publish = scenario()
    alternate_row(publish)
    def revision():
        rows = e.p.bridge.get_state()['game_state']['interactions']
        return next(row['binding_revision'] for row in rows
                    if row['display_label'] == 'Item (right click)')
    before = revision()
    alternate_row(publish)
    assert revision() == before
    root.child.alternate = Return('other')
    alternate_row(publish)
    assert revision() != before


@pytest.mark.parametrize('target', ['2', 'Item (right click)'])
@pytest.mark.parametrize('stale', [False, True])
def test_public_target_crosses_real_http_client_and_bridge_without_borrowing_primary(
        running_bridge, tmp_path, target, stale):
    peer = provision(running_bridge, 'owned-alternate')
    agent = open_session(environment=agent_environment(peer, tmp_path / 'agent', {})).client()
    state = running_bridge.slots.get(peer.credential.binding.slot_id)
    e, root, Return, _ = scenario()
    scrape = install_scraper(e)
    sequence = [0]
    def push(event, return_item=False):
        sequence[0] += 1
        wire = json.loads(json.dumps(event))
        wire.update(_shim_instance=peer.fixture_shim_instance, _source_lane='story',
                    _source_id=peer.fixture_shim_instance, _source_seq=sequence[0])
        code, reply = shim_request(peer, 'POST', peer.bridge_url + peer.slot_prefix + '/event', wire)
        assert code == 200, reply
        return wire if return_item else None
    e.ns['_vnf_client'].push_event = e.ns['_vnf_client'].push_event_sync = push
    e.ns['_vnf_client']._source_id = peer.fixture_shim_instance
    push(dict(type='context', context='in_game'))
    scrape()
    ctx = handlers.HandlerContext(agent)
    shown = handlers.handle_state(ctx, {'brief': False})
    assert 'Item (right click)' in handlers.render_tool_result_text(shown)
    result = handlers.handle_act(ctx, {'target': target, 'wait': False})
    assert result.get('ok'), result
    command = state.consume_command()
    assert command['args']['id'] == 'panel:Item (right click)'
    if stale:
        root.child.alternate.value = 'other'
    e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == ([] if stale else ['inspect'])
    assert e.p.ends == ([] if stale else ['inspect'])


@pytest.mark.parametrize('version', ['6.99.4', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2'])
def test_sdk_right_click_runs_alternate_not_primary(version):
    method = ast.parse(sdk_fact(version, 'display/behavior.py:Button.event')).body[0]
    class Window:
        def event(self, *args): return None
    class NativeDict(dict):
        def iteritems(self): return iter(self.items())
    class Button(Window):
        locked = False
        keysym = alternate_keysym = None
        keymap = NativeDict()
        style = NS(activate_sound=None, key_events=False)
        def is_focused(self): return True
    calls = []
    def primary():
        calls.append('primary')
        return 'primary'
    def alternate():
        calls.append('alternate')
        return 'alternate'
    widget = Button()
    widget.action = widget.clicked = primary
    widget.alternate = alternate
    renpy = NS(display=NS(touch=False, core=NS(IgnoreEvent=type('IgnoreEvent', (Exception,), {}))),
               exports=NS(play=lambda sound: None))
    native = dict(Button=Button, renpy=renpy, pygame=NS(KEYDOWN=1, KEYUP=2),
                  KEY_EVENTS=(1, 2), run=lambda action: action(), run_periodic=lambda *a: None,
                  map_event=lambda event, key: key == 'button_alternate')
    exec(compile(ast.Module(body=[method], type_ignores=[]), 'SDK ' + version, 'exec'), native)
    assert native['event'](widget, NS(type=3), 0, 0, 0) == 'alternate'
    assert calls == ['alternate']


@pytest.mark.parametrize("conflict", [None, "global", "keysym", "keymap", "press", "declined", "sibling"])
def test_forwarding_button_uses_the_verified_alternate_mapping(conflict):
    e, root, Return, publish = scenario()
    ns = e.ns
    r = ns["renpy"]
    r.game.context().scene_lists = NS(focused=None)
    r.display.focus.argument = None
    r.display.core = NS(IgnoreEvent=type("IgnoreEvent", (Exception,), {}))
    r.display.behavior.pygame = NS(MOUSEBUTTONDOWN=5, MOUSEBUTTONUP=6,
        event=NS(Event=lambda kind, **kw: NS(type=kind, **kw)))
    def mapped(ev, key):
        if key == "button_select":
            return ev.type == 6 and (ev.button == 1 or conflict == "global")
        if key == "mouseup_3":
            return ev.type == 6 and ev.button == 3
        if key == "mousedown_3":
            return ev.type == 5 and ev.button == 3
        return ev.button == 3 and key == {5: "button_alternate_ignore", 6: "button_alternate"}[ev.type]
    r.display.behavior.map_event = mapped
    events = []
    class ForwardingButton(type(root.child)):
        def event(self, ev, x, y, st):
            events.append((ev.type, ev.button))
            if conflict == "declined":
                return None
            if (mapped(ev, self.keysym) or mapped(ev, "button_select")
                    or any(mapped(ev, key) for key in self.keymap)):
                return self.action()
            if mapped(ev, "button_alternate"):
                return self.alternate()
    root.child.__class__ = ForwardingButton
    root.child.action = Return("primary")
    root.child.keysym = "mouseup_3" if conflict == "keysym" else None
    root.child.keymap = {"mouseup_3": root.child.action} if conflict == "keymap" else {}
    root.child.alternate_keysym = "mousedown_3" if conflict == "press" else None
    ns["_vnf_button_event_overridden"] = lambda w: True
    def root_event(ev, x, y, st):
        if conflict == "sibling" and mapped(ev, "mouseup_3"):
            return Return("sibling")()
        result = root.child.event(ev, x, y, st)
        if result is None and mapped(ev, "mouseup_3"):
            return Return("game_menu")()
        return result

    ns["_vnf_click_root_target"] = lambda w, owner: (NS(event=root_event), NS(x=10, y=30, w=50, h=50, arg=None))
    e.act(alternate_row(publish)["id"])
    delivered = conflict in (None, "declined", "sibling")
    assert events == ([(5, 3), (6, 3)] if delivered else [])
    taken = conflict in (None, "sibling")
    assert e.calls == (["inspect"] if taken else [])
    assert e.p.events[-1]["success"] is taken
    if conflict == "declined":
        assert e.p.events[-1]["reason"] == "click_not_taken"
