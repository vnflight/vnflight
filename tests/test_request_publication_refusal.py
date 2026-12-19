"""Unencodable requests do not become owners or retry on every screen scrape."""
import ast
import copy
from types import SimpleNamespace as NS

import pytest

from test_legacy_transport_workers import fixture
from test_shim_static import shim_nodes
from test_transport_recovery import shim_client  # noqa: F401 - shared real client fixture
from vnflight.bridge import GameState


@pytest.fixture(autouse=True)
def _strict_wire_unicode(request):
    """A lone surrogate simulates an unencodable request here. Production repairs
    it to U+FFFD, so stub the repair to keep exercising the refusal path."""
    if "shim_client" in request.fixturenames:
        client = request.getfixturevalue("shim_client")
        namespace = type(client).__init__.__globals__
        assert "_vnf_repair_wire_surrogates" in namespace
        namespace["_vnf_repair_wire_surrogates"] = lambda text: text
    yield


@pytest.mark.parametrize('shape', ['captured', 'captured_list', 'custom_raw', 'legacy_raw'])
@pytest.mark.parametrize('hud_value', [0, 999])
def test_refused_menu_withdraws_both_action_projections_and_does_not_auto_resync(shim_client, shape, hud_value):
    from screen_snapshot_helpers import snapshot_pipeline, Container, Text, Button, Return
    from vnflight.format import build_state_data, format_state_text
    publication_fixture(shim_client)
    f = snapshot_pipeline()
    f.ns['vnf_player'].auto_skip_single_choice = False
    f.ns['_vnf_runtime']._vnf_orphan_resync_last = 0
    f.ns['_vnf_time'] = NS(time=lambda: f.p.env['now'], sleep=lambda _: None)
    shim_client._cfg = f.ns['vnf_player']
    producer = shim_client.push_request.__func__.__globals__
    producer.update(_vnf_runtime=f.ns['_vnf_runtime'], renpy=f.ns['renpy'])
    def queue(path, row, **kwargs):
        f.wire.append(copy.deepcopy(row))
        if path == '/request':
            f.p.bridge.set_pending_request(dict(row))
        else:
            f.p.bridge.push_event(dict(row))
    shim_client._queue_post = queue
    f.client.push_request = shim_client.push_request
    f.client._cfg = f.ns['vnf_player']
    f.client.cancel_request_retry = shim_client.cancel_request_retry
    f.client.push_event_sync = f.client.push_event
    f.client._get = lambda *a, **kw: {"pending": None}  # The bridge holds no request.
    def native(items):
        f.p.render()
        menu = f.ns['_vnf_current_menu_context'][0]
        if shape == 'custom_raw':
            f.p.screens['nvl'].children[0].action = Return(0)
            menu['frame']['called_screen'] = dict(screen='nvl', layer=None)
        elif shape == 'legacy_raw':
            observer = shim_nodes('_vnf_observe_legacy_menu')[0]
            exec(compile(ast.Module(body=[observer], type_ignores=[]), '<legacy observer>', 'exec'), f.ns)
            f.ns['_vnf_observe_legacy_menu'](items, location=f.p.contexts[-1].current)
            assert menu['frame']['legacy_rendered']
        elif shape == 'captured_list':
            f.p.screens['nvl'].children[0].action = [f.p.action, Return(None)]
        cycle = []
        cycle.append(cycle)
        menu['req_kwargs']['adapter_data'] = cycle
        f.ns['_vnf_pending_vis_check'][0] = None
        f.ns['_vnf_cmd_resync']('resync', {'nonce': 'refused-reissue'})
        assert menu['scope'].publication_refused and f.p.bridge.pending_request is None
        start = len(f.wire)
        for changing in (False, True):
            for n in range(5):
                f.p.env['now'] += 2.1
                f.p.screens['hud'] = Container(Text(str(n) if changing else 'Clock'),
                                               Button('Unrelated HUD', Return(hud_value)))
                f.ns['_vnf_scrape_visible_screens'](force=True)
                data = f.p.bridge.get_state()
                controls = format_state_text(build_state_data(data), fmt='json')['controls']
                assert [row['label'] for row in controls] == ['Unrelated HUD']
                assert data['game_state']['choices'] == []
                assert data['game_state']['choice_request_id'] is None
                assert data['game_state']['publication_refused'] is True
                assert not any(row.get('source') == 'choice' for row in data['game_state']['interactions'])
        assert not [row for row in f.wire[start:] if row.get('command') == 'resync']
        f.ns['_vnf_cmd_resync']('resync', {'nonce': 'explicit-retry'})
        reply = next(row for row in f.wire if row.get('nonce') == 'explicit-retry')
        assert not reply['success'] and reply['reason'] == 'request_publication_refused'
        return 0  # The player can still finish the native menu.
    try:
        assert f.p.run(native, raw=shape in ('custom_raw', 'legacy_raw')) == 0
        def successor(items):
            assert f.p.bridge.pending_request is not None
            assert not f.ns['_vnf_current_menu_context'][0]['scope'].publication_refused
            return 0
        assert f.p.run(successor) == 0
    finally:
        f.p.bridge._close_log()


def publication_fixture(client, kind="choice"):
    ns, activate, clock, events, released, starts, critical, context = fixture(kind)
    cfg, runtime = ns["vnf_player"], ns["_vnf_runtime"]
    ns["renpy"].game.contexts = [context]
    ns["_vnf_client"] = client
    client._cfg, client.slot_id = cfg, 1
    queued, claims, holds = [], set(), []
    # Only transport is intercepted: the actual encoder and request producer run.
    client._queue_post = lambda path, row, **kwargs: queued.append((path, dict(row)))
    client._get = lambda *a, **kw: {"pending": None}
    client_ns = client.push_request.__func__.__globals__
    client_ns.update(_vnf_runtime=runtime, renpy=ns["renpy"], _vnf_log=lambda text: None,
                     _vnf_stamp_startup_event=lambda event: event,
                     _vnf_note_gameplay_event=lambda event: None,
                     _vnf_restore_request=lambda event: None)
    ns["_vnf_log"] = lambda text: None
    ns["_vnf_block_mouse"] = lambda: claims.add("external_request")
    ns["_vnf_release_mouse_claim"] = claims.discard
    ns["_vnf_unblock_mouse"] = lambda: claims.discard("observation")
    ns["_vnf_claim_rewind_hold"] = lambda: holds.append("claimed") or object()
    ns["_vnf_abandon_rewind_hold"] = lambda hold: None
    ns["_vnf_release_rewind_hold"] = lambda hold: None
    names = ("_vnf_cmd_resync", "_vnf_finish_resync_read", "_vnf_refresh_screen_inputs", "_vnf_input_wrapper",
             "_vnf_transform_input_prompt", "_vnf_resume_parent_menu", "_vnf_input_field_key",
             "_vnf_input_screen_still_filled", "_vnf_screen_input_eligible",
             "_vnf_periodic_vis_check", "_vnf_choice_action_parts")
    exec(compile(ast.Module(body=shim_nodes(*names), type_ignores=[]),
                 "<actual publication callers>", "exec"), ns)
    return NS(ns=ns, cfg=cfg, runtime=runtime, activate=activate, clock=clock,
              context=context, queued=queued, claims=claims, holds=holds, starts=starts,
              client=client, client_ns=client_ns)


def gaps(p):
    return [row for path, row in p.queued if row.get("type") == "delivery_gap"]


def replay(p, bridge):
    for path, row in p.queued:
        if path == "/request":
            bridge.set_pending_request(dict(row))
        elif path == "/event":
            bridge.push_event(dict(row))


@pytest.mark.parametrize("change", ["none", "depart", "replace", "nested", "timeline", "finished", "reissued"])
@pytest.mark.parametrize("when", ["before", "filter"])
def test_visibility_republish_only_uses_its_existing_live_scope(shim_client, change, when):
    p = publication_fixture(shim_client)
    scope, _ = p.activate("old")
    menu = p.ns["_vnf_current_menu_context"][0]
    choices = [dict(index=i + 1, label=label) for i, label in enumerate(["Left", "Hidden", "Right"])]
    menu.update(choices=choices, value_map={1: "l", 2: "h", 3: "r"},
                wrapper_req=["old"], req_kwargs=dict(choices=choices))
    pending = dict(menu)
    p.ns["_vnf_pending_vis_check"] = [pending]
    p.ns["_vnf_deferred_choice"] = [None]
    rows = [dict(id="c%d" % c["index"], display_label=c["label"],
                 source="choice", choice_index=c["index"], index=c["index"]) for c in choices]
    p.runtime._vnf_current_interactions = rows
    p.runtime._vnf_interaction_aliases = {}
    p.runtime._vnf_interaction_raw_refs = {}
    p.runtime._vnf_choice_pre_sets = {3: [("class", "r")]}
    p.runtime._vnf_choice_pre_resolve_steps = {3: ["reveal"]}
    class ChoiceReturn:
        def __init__(self, value): self.value = value
    p.ns["_vnf_get_showing_screens"] = lambda: [("choice", object())]
    p.ns["_vnf_collect_button_actions"] = lambda scr, out, name: out.extend([
        (None, ChoiceReturn("l"), "Left", "choice"),
        (None, ChoiceReturn("r"), "Right", "choice")])
    p.ns["_vnf_normalize_quotes"] = lambda text: text
    cancelled = []
    p.client.cancel_request_retry = cancelled.append
    p.ns["_vnf_set_active_choice_request"] = lambda *a, **kw: None
    def change_owner(*args):
        if change == "depart": p.ns["_vnf_current_menu_context"][0] = None
        if change == "replace":
            # A successor before the observer starts has its own request id;
            # replacement during the callback also invalidates the captured owner.
            p.ns["_vnf_current_menu_context"][0] = dict(menu, req_id="successor")
        if change == "nested": p.ns["renpy"].game.contexts.append(object())
        if change == "timeline": p.runtime.timeline_serial += 1
        if change == "finished": scope.finished = True
        if change == "reissued": menu["req_id"] = "successor"
        return True
    p.cfg.vis_check_filter = change_owner if when == "filter" else None
    if when == "before": change_owner()
    old_holds = len(p.holds)
    p.ns["_vnf_periodic_vis_check"]()
    publications = [row for path, row in p.queued if path == "/request"]
    assert len(publications) == (1 if change == "none" else 0)
    if change == "none":
        assert cancelled == ["old"]
        assert menu["scope"] is scope
        assert menu["value_map"] == {1: "l", 2: "r"}
        assert p.runtime._vnf_choice_pre_sets == {2: [("class", "r")]}
    else:
        assert not cancelled and len(p.holds) == old_holds
        assert pending["scope"] is scope
        assert p.runtime._vnf_current_interactions is rows
        assert p.runtime._vnf_choice_pre_sets == {3: [("class", "r")]}
        assert p.runtime._vnf_choice_pre_resolve_steps == {3: ["reveal"]}


@pytest.mark.parametrize("kind", ["choice_request", "input_request"])
def test_failed_scope_cannot_poll_or_claim_mouse_and_next_occurrence_works(shim_client, kind):
    p = publication_fixture(shim_client)
    scope = p.ns["_VNFRequestScope"](kind)
    for _ in range(5):
        assert scope.publish(choices=["A"], adapter_data="\ud800") is None
    if kind == "choice_request":
        p.ns["_vnf_set_active_choice_request"](None, {1: "a"}, external_mode=True, scope=scope)
    else:
        p.ns["_vnf_set_active_input_request"](None, scope=scope)
    assert len(gaps(p)) == 1
    assert p.runtime.request_poll_owner is None and p.claims == set() and not p.holds
    p.clock[0] += 100
    p.ns["_vnf_periodic_action_poll"]()
    assert p.runtime.request_poll_owner is None and not p.starts
    scope.finish(dict(type="choice_resolved", success=True))
    assert not any(row.get("type") == "choice_resolved" for _, row in p.queued)
    # Same Ren'Py context is not the lifetime: the next native occurrence can send.
    next_scope = p.ns["_VNFRequestScope"](kind)
    request_id = next_scope.publish(choices=["A"])
    assert request_id and p.queued[-1][0] == "/request"
    assert not next_scope.publication_refused


@pytest.mark.parametrize("mode", ["resync", "visibility"])
@pytest.mark.parametrize("external", [False, True])
def test_failed_reissue_withdraws_old_bridge_owner_without_false_success(shim_client, mode, external):
    p = publication_fixture(shim_client)
    p.cfg.allow_user_override = not external
    choices = [dict(index=i + 1, label=label) for i, label in enumerate(["Left", "Hidden", "Right"])]
    source = []
    kwargs = dict(choices=choices, adapter_data=source)
    assert p.client.push_request("choice_request", req_id="old", **kwargs) == "old"
    bridge = GameState()
    replay(p, bridge)
    p.queued.clear()
    source.append(source)  # Adapter mutates retained kwargs after original serialization.
    scope, owner = p.activate("old")
    ctx = p.ns["_vnf_current_menu_context"][0]
    ctx.update(value_map={1: "left", 2: "hidden", 3: "right"}, choices=choices,
               wrapper_req=["old"], req_kwargs=kwargs)
    p.ns["_vnf_pending_vis_check"] = [None]
    p.ns["_vnf_deferred_choice"] = [None]
    if mode == "resync":
        p.client._get = lambda *args, **kw: {"pending": None}  # The bridge answers without the old request.
        p.ns["_vnf_cmd_resync"]("resync", {"nonce": "retry"})
        result = next(row for _, row in p.queued if row.get("nonce") == "retry")
        assert result["success"] is False and result["reason"] == "request_publication_refused"
        # Even a late /pending read must not revive the now-refused scope.
        p.client._get = lambda *a, **kw: {"pending": {"id": "old"}}
        p.ns["_vnf_cmd_resync"]("resync", {"nonce": "retry-again"})
        assert next(row for _, row in p.queued if row.get("nonce") == "retry-again")["success"] is False
    else:
        class ChoiceReturn:
            def __init__(self, value): self.value = value
        p.cfg.vis_check_filter = None
        p.ns["_vnf_get_showing_screens"] = lambda: [("choice", object())]
        p.ns["_vnf_collect_button_actions"] = lambda scr, out, name: out.extend([
            (None, ChoiceReturn("left"), "Left", "choice"),
            (None, ChoiceReturn("right"), "Right", "choice")])
        p.ns["_vnf_normalize_quotes"] = lambda text: text
        p.runtime._vnf_current_interactions = [dict(id="c%d" % row["index"],
            display_label=row["label"], source="choice", choice_index=row["index"], index=row["index"])
            for row in choices]
        p.runtime._vnf_choice_pre_sets = {}
        p.runtime._vnf_choice_pre_resolve_steps = {}
        p.ns["_vnf_pending_vis_check"][0] = dict(ctx, choice_labels=["Left", "Hidden", "Right"])
        p.ns["_vnf_periodic_vis_check"]()
        assert not any(row.get("type") == "choices_filtered" for _, row in p.queued)
    replay(p, bridge)
    assert bridge.pending_request is None
    assert p.runtime.request_poll_owner is None and p.ns["_vnf_request"].request_id is None
    assert p.claims == set() and len(gaps(p)) == 1
    # A stale delayed activation and a late withdrawal cannot steal a new owner.
    p.ns["_vnf_set_active_choice_request"]("old", {1: "left"}, external_mode=True, scope=scope)
    assert p.runtime.request_poll_owner is None
    bridge.set_pending_request(dict(type="choice_request", id="successor", choices=["Next"]))
    withdrawal = next(row for _, row in p.queued if row.get("type") == "choice_withdrawn")
    bridge.push_event(withdrawal)
    assert bridge.pending_request["id"] == "successor"


@pytest.mark.parametrize("renew", ["hide", "screen", "timeline", "load", "rollback", "start"])
def test_synthetic_field_refusal_is_latched_until_its_occurrence_changes(shim_client, renew):
    p = publication_fixture(shim_client, "input")
    owner = [object()]
    p.ns["renpy"].exports.get_screen = lambda *a, **kw: owner[0]
    p.cfg.input_prompt_transform = lambda *args: "\ud800"
    p.ns["_vnf_called_screen_owner"] = lambda **kw: None
    class Input(object):
        # SDK widgets have a native instance dictionary. SimpleNamespace's
        # member descriptor is deliberately untrusted by the privacy guard.
        def __init__(self):
            self.content, self.editable, self.mask = "", True, None
    def discover():
        # Rebuilt widget, same declaration/screen occurrence.
        widget = Input()
        assert p.ns["_vnf_binding_instance_dict"](widget) is widget.__dict__
        return p.ns["_vnf_refresh_screen_inputs"]([dict(_tag="form", _layer="screens", modal=True,
            texts=["Name?"], _input_widgets=[((0,), widget)])])
    for _ in range(8):
        assert discover()
    assert len(gaps(p)) == 1 and not p.holds
    assert p.runtime._vnf_synthetic_input_req is None and p.runtime.request_poll_owner is None
    p.cfg.input_prompt_transform = lambda *args: "Name?"
    discover()
    assert p.runtime._vnf_synthetic_input_req is None
    if renew == "hide":
        p.ns["_vnf_refresh_screen_inputs"]([])
    elif renew == "screen":
        owner[0] = object()
    elif renew == "timeline":
        p.runtime.timeline_serial += 1
    else:
        old = p.runtime.synthetic_input_publications
        p.ns["_vnf_reset_timeline_state"](renew)
        assert p.runtime.synthetic_input_publications is None
        assert len(old) == 1  # Reset discards ownership, without mutating old records.
    assert discover()
    assert p.runtime._vnf_synthetic_input_req is not None and not p.holds
    requests = [row for path, row in p.queued if path == "/request"]
    assert len(requests) == 1 and requests[0]["prompt"] == "Name?"
    assert requests[0]["masked"] is False and len(gaps(p)) == 1


@pytest.mark.parametrize("control", [False, True])
def test_native_input_continues_once_without_fabricated_resolution(shim_client, control):
    p = publication_fixture(shim_client, "input")
    p.ns["renpy"].text = NS(extras=NS(filter_text_tags=lambda text, **kwargs: text))
    p.ns["renpy"].exports.in_fixed_rollback = lambda: False
    p.ns["renpy"].exports.has_screen = lambda name: True
    p.cfg.input_prompt_transform = lambda *args: "\ud800"
    class Jump(BaseException): pass
    p.ns["_VNF_CONTROL_EXCEPTIONS"] = (Jump,)
    calls = []
    def original(*args, **kwargs):
        calls.append((args, kwargs))
        draw(args[0])
        if control: raise Jump("native jump")
        return "Alex"
    p.ns["_vnf_original_input"] = original
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(p.ns)
    if control:
        with pytest.raises(Jump, match="native jump"):
            p.ns["_vnf_input_wrapper"]("Name?", default="Old")
    else:
        assert p.ns["_vnf_input_wrapper"]("Name?", default="Old") == "Alex"
    assert calls == [(("Name?",), {"default": "Old"})]
    assert len(gaps(p)) == 1 and p.runtime.request_poll_owner is None
    assert not any(row.get("type") == "input_resolved" for _, row in p.queued)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("control", [False, True])
def test_native_menu_and_late_handover_continue_without_none_owner(shim_client, late, control):
    from test_autoskip_handover import pipeline, EngineSignal
    wire = publication_fixture(shim_client)
    p = pipeline()
    p.ns["_vnf_client"] = wire.client
    wire.client._cfg = p.ns["vnf_player"]
    wire.client_ns.update(_vnf_runtime=p.ns["_vnf_runtime"], renpy=p.ns["renpy"])
    p.ns["vnf_player"].auto_skip_single_choice = late
    p.ns["_vnf_get_inventory_stats"] = lambda: ([{"name": "\ud800"}], {})
    calls = []
    def native(items):
        calls.append(items)
        if late:
            handover = p.ns["_vnf_autoskip"].handover
            for _ in range(5): handover()
        assert len(gaps(wire)) == 1
        assert p.ns["_vnf_request"].request_id is None
        assert p.ns["_vnf_runtime"].request_poll_owner is None
        if control: raise EngineSignal("native control")
        return 0
    if control:
        with pytest.raises(EngineSignal, match="native control"): p.run(native)
    else:
        assert p.run(native) == 0
    assert len(calls) == 1 and len(gaps(wire)) == 1
    assert not any(path == "/request" or row.get("type") in ("choice_resolved", "choice_withdrawn")
                   for path, row in wire.queued)


def test_valid_reissue_preserves_the_existing_rewind_hold(shim_client):
    p = publication_fixture(shim_client)
    scope = p.ns["_VNFRequestScope"]("choice_request")
    first = scope.publish(choices=["A"])
    held = scope.rewind_hold
    assert first and not scope.publication_refused  # queue returning None is normal asynchronous admission.
    second = scope.publish(choices=["A"], logical_request_id=first)
    assert second != first and scope.rewind_hold is held
    assert p.holds == ["claimed"] and not gaps(p)


def test_failed_parent_resume_does_not_install_an_unusable_request(shim_client):
    p = publication_fixture(shim_client)
    scope, _ = p.activate("old")
    menu = p.ns["_vnf_current_menu_context"][0]
    menu.update(req_kwargs=dict(choices=["A"], adapter_data="\ud800"), value_map={1: "a"},
                choices=["A"], wrapper_req=["old"])
    p.runtime._vnf_menu_wrapper_active = True
    outer = dict(wrapper_active=True, context=p.context, serial=p.runtime.active_menu_serial,
                 menu=menu, autoskip=dict(p.ns["_vnf_autoskip"].__dict__), shim_resolved=False,
                 pipeline_shared={}, surface=dict(interactions=[], aliases={}, raw_refs={},
                                                  decision_points={}, binding_rows=None))
    p.runtime.suspended_menus = [(outer, p.runtime.timeline_serial)]
    p.ns["_vnf_current_menu_context"][0] = None
    p.ns["_vnf_resume_parent_menu"]()
    assert len(gaps(p)) == 1 and scope.publication_refused
    assert p.runtime.request_poll_owner is None
    assert p.ns["_vnf_current_menu_context"][0] is None
    assert p.claims == set()


def test_refused_parent_field_survives_nested_forms_and_dead_contexts_are_pruned(shim_client):
    p = publication_fixture(shim_client, "input")
    context, screen = [p.context], [object()]
    p.ns["renpy"].game.context = lambda: context[0]
    p.ns["renpy"].game.contexts = [p.context]
    p.ns["renpy"].exports.get_screen = lambda *a, **kw: screen[0]
    p.ns["_vnf_called_screen_owner"] = lambda **kw: None
    p.cfg.input_prompt_transform = lambda *args: "\ud800"
    def discover():
        return p.ns["_vnf_refresh_screen_inputs"]([dict(_tag="form", _layer="screens", modal=True,
            texts=["Name?"], _input_widgets=[((0,), NS(content="", editable=True, mask=None))])])
    discover()
    parent = p.runtime.synthetic_input_publications[0]
    parent_screen = screen[0]
    for _ in range(3):
        child = NS(current=object())
        p.ns["renpy"].game.contexts.append(child)
        context[0], screen[0] = child, object()
        discover()
        assert len(p.runtime.synthetic_input_publications) == 2
        p.ns["renpy"].game.contexts.pop()
        context[0], screen[0] = p.context, parent_screen
        discover()
        assert len(p.runtime.synthetic_input_publications) == 1
        assert p.runtime.synthetic_input_publications[0] is parent
    assert len(gaps(p)) == 4  # One parent and three distinct children.
    assert p.runtime.request_poll_owner is None


def test_unknown_owner_lookup_preserves_refusal_until_confirmed_hide(shim_client):
    p = publication_fixture(shim_client, "input")
    owner, unavailable = object(), [False]
    def lookup(*args, **kwargs):
        if unavailable[0]:
            raise RuntimeError("screen tree rebuilding")
        return owner
    p.ns["renpy"].exports.get_screen = lookup
    p.ns["_vnf_called_screen_owner"] = lambda **kw: None
    p.cfg.input_prompt_transform = lambda *args: "\ud800"
    for unknown in (False, True, False, True, False):
        unavailable[0] = unknown
        assert p.ns["_vnf_refresh_screen_inputs"]([dict(_tag="form", _layer="screens", modal=True,
            texts=["Name?"], _input_widgets=[((0,), NS(content="", editable=True, mask=None))])])
    assert len(gaps(p)) == 1
    assert p.ns["_vnf_refresh_screen_inputs"]([], snapshot_available=False)
    assert len(p.runtime.synthetic_input_publications) == 1
    assert not p.ns["_vnf_refresh_screen_inputs"]([])
    assert p.runtime.synthetic_input_publications == []


def test_actual_partial_scrape_cannot_renew_a_refused_field(shim_client):
    from screen_snapshot_helpers import snapshot_pipeline, Container
    wire, f = publication_fixture(shim_client, "input"), snapshot_pipeline()
    f.ns["_vnf_client"] = wire.client
    wire.client._cfg = f.ns["vnf_player"]
    wire.client_ns.update(_vnf_runtime=f.ns["_vnf_runtime"], renpy=f.ns["renpy"])
    names = ("_vnf_refresh_screen_inputs", "_vnf_input_field_key", "_vnf_input_screen_still_filled",
             "_vnf_screen_input_eligible", "_vnf_transform_input_prompt")
    exec(compile(ast.Module(body=shim_nodes(*names), type_ignores=[]),
                 "<actual field discovery>", "exec"), f.ns)
    f.ns["_vnf_called_screen_owner"] = lambda **kw: None
    f.ns["vnf_player"].input_prompt_transform = lambda *args: "\ud800"
    screen = Container()
    screen.modal = True
    f.p.screens["form"] = screen
    fail, walk = [False], f.ns["_vnf_walk_screen"]
    def collect(node, data, *args, **kwargs):
        if node is screen and fail[0]:
            raise RuntimeError("native tree rebuilding")
        result = walk(node, data, *args, **kwargs)
        if node is screen:
            data["_input_widgets"] = [((0,), NS(content="", editable=True, mask=None))]
        return result
    f.ns["_vnf_walk_screen"] = collect
    for failed in (False, True, False):
        fail[0] = failed
        f.ns["_vnf_scrape_visible_screens"](force=True)
        assert len(gaps(wire)) == 1
    assert f.p.screens["form"] is screen
