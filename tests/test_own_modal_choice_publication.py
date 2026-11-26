"""Actual menu wrapper/publisher through public state and act target resolution."""
import ast
import copy
import re
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_autoskip_handover import Button, ChoiceReturn
from test_modal_reachability import engine, SDK_MENU, sdk_node
from test_covered_menu_projection import context_for
from vnflight import handlers
from vnflight.client import BridgeClient
from vnflight.client import actionable_state_snapshot
from vnflight.format import build_state_data, format_state_text
from test_shim_static import function_node, parse_shim_python


def install_scraper(e):
    """Run the complete production scrape, preserving actual request transport."""
    ns = e.ns
    names = ('_vnf_scrape_visible_screens', '_vnf_panel_text_tags',
             '_vnf_scrape_emit_texts', '_vnf_scrape_text_pairs',
             '_vnf_modal_delta_texts', '_vnf_prompt_body_due_tags', '_vnf_emit_prompt_story', '_vnf_prompt_showing', '_vnf_prompt_drawn_action', '_vnf_prompt_context', '_vnf_forget_prompt_showings', '_vnf_current_interaction', '_vnf_screen_awaits_return',
             '_vnf_overlay_instance_generation')
    tree = parse_shim_python()
    exec(compile(ast.Module(body=[function_node(tree, name) for name in names],
         type_ignores=[]), '<actual scraper>', 'exec'), ns)
    ns.update(_vnf_focus_snapshot_is_current=lambda: True,
        _vnf_begin_restore_capture=lambda: False, _vnf_begin_back_capture=lambda: False,
        _vnf_record_restore_screen=lambda *a: None, _vnf_refresh_screen_inputs=lambda s, **kwargs: False,
        _vnf_is_generic_game_menu_showing=lambda: False, _vnf_menu_screens=set(),
        _vnf_exception=NS(consume_detected=lambda seen: False, screen_closed=False, error_notified=False),
        _vnf_error_screen_visible=[False], _vnf_screen_section_depths={},
        _vnf_overlay_screens=set(), _vnf_passive_overlay_screens=set(),
        _vnf_overlay_instance_state={}, _vnf_retained_overlay_screens=set(),
        _vnf_screen_display_names={}, _vnf_filled_input_screen=[None], _vnf_screen_input_widget=[None],
        _vnf_capture_inventory_stats=lambda: ([], {}), _vnf_last_scrape_text_pairs=[], _vnf_prompt_bodies_shown=[],
        _vnf_request_screenshot=lambda *a: None)
    ns['vnf_player'].__dict__.update(adaptive_scrape=False, auto_advance=False,
        auto_advance_delay=.3, scrape_screens=True, screenshot_enabled=False, screenshot_on='both')
    ns['renpy'].store.main_menu = False
    runtime = ns['_vnf_runtime']
    runtime._vnf_last_shim_action_time = None
    runtime._vnf_last_scrape_time = None
    runtime._vnf_last_visible_scrape_hash = None
    runtime._vnf_consecutive_unchanged_scrapes = 0
    runtime._vnf_last_scraped_screens = frozenset()
    runtime._vnf_synthetic_input_req = None
    runtime._vnf_orphan_skip_next = False
    runtime._vnf_overlay_active_instance_tags = frozenset()
    runtime._vnf_overlay_instance_serial = 0
    return lambda: ns['_vnf_scrape_visible_screens'](force=True)


@pytest.mark.parametrize('scrape_text', [False, True])
def test_menu_is_withdrawn_between_covering_screen_and_canonical_packet(scrape_text):
    e = engine()
    scrape = install_scraper(e)
    e.ns['vnf_player'].scrape_screens = scrape_text
    actions = [ChoiceReturn(i) for i in (10, 20)]
    for action, label in zip(actions, ('First', 'Second')):
        action.label, action.location = label, e.p.contexts[-1].current
    def labels():
        return [row['label'] for row in format_state_text(build_state_data(e.p.bridge.get_state()), fmt='json')['controls']]
    def native(items):
        root = e.add('owned_choice', modal=True)
        root.children = [Button(label, action) for label, action in items]
        root.child = root.children[-1]
        scrape()
        assert labels() == ['First', 'Second']
        observations = []
        original = e.ns['_vnf_client'].push_event
        def publish(event):
            result = original(event)
            if event['type'] == 'screen_content':
                observations.append(labels())
                assert not set(labels()) & {'First', 'Second'}
                assert actionable_state_snapshot(e.p.bridge.get_state())['request_type'] is None
            return result
        e.ns['_vnf_client'].push_event = publish
        e.add('foreign', layer='overlay', modal=True, label='Foreign')
        scrape()
        covered_screen = copy.deepcopy(e.p.bridge.get_state()['screen'])
        e.layers['overlay'].clear()
        scrape()
        assert len(observations) == 2
        assert labels() == ['First', 'Second']
        raw = e.p.bridge.get_state()
        raw['screen'] = covered_screen
        public = format_state_text(build_state_data(raw), fmt='json')
        assert [row['label'] for row in public['controls']] == ['First', 'Second']
        return 0
    e.ns['_vnf_make_menu_wrapper'](native)(list(zip(('First', 'Second'), actions)))


@pytest.mark.parametrize('modal', [False, True])
def test_registered_panel_keeps_its_occurrence_identity_through_settle(modal):
    from test_visible_action_scrape import Text
    from vnflight.handlers import _merge_newer_render, render_tool_result_text
    e = engine()
    scrape = install_scraper(e)
    e.ns['_vnf_overlay_screens'] = {'panel'}
    def panel(text):
        root = e.add('panel', modal=modal, label='Close')
        caption = Text(text)
        root.children.append(caption)
        root.child = caption
        scrape()
        data = build_state_data(e.p.bridge.get_state())
        return dict(screen_text='\n'.join(data.get('_screen_texts', [])), _data=data)
    first = panel('STATION LOG\nEntry A')
    output = copy.deepcopy(first)
    for _ in range(3):
        _merge_newer_render(output, copy.deepcopy(first), keep_story=True)
    assert render_tool_result_text(output).count('Entry A') == 1
    e.layers['screens'].clear()
    scrape()
    second = panel('STATION LOG\nEntry B')
    assert first['_data']['_overlay_snapshot_identity'] != second['_data']['_overlay_snapshot_identity']
    _merge_newer_render(output, second, keep_story=True)
    rendered = render_tool_result_text(output)
    assert rendered.count('Entry A') == rendered.count('Entry B') == 1


def test_covering_choices_does_not_reclassify_passive_story_text_as_a_blocking_panel():
    from test_visible_action_scrape import Text
    from vnflight.handlers import _rendered_transcript_entries
    e = engine()
    scrape = install_scraper(e)
    e.ns['_vnf_overlay_screens'] = {'terminal'}
    e.ns['_vnf_passive_overlay_screens'] = {'terminal'}
    terminal = e.add('terminal')
    before = Text('Before modal')
    terminal.children, terminal.child = [before], before
    scrape()
    arrived = Text('Arrived under modal')
    terminal.children.append(arrived)
    terminal.child = arrived
    e.add('foreign', layer='overlay', modal=True, label='Close')
    scrape()
    snapshot = e.p.bridge.get_state()
    assert snapshot['screen']['choices_covered'] is True
    assert not snapshot['screen'].get('overlay_active')
    e.layers['screens'].clear()
    e.layers['overlay'].clear()
    scrape()
    # A poll may arrive only after both screens close. The passive line must
    # still exist in the bridge's durable story stream, exactly once.
    transcript = e.p.bridge.get_state()['transcript']
    assert sum(row.get('passive_overlay_delta', []).count('Arrived under modal') for row in transcript) == 1
    public = _rendered_transcript_entries(transcript)
    assert 'Arrived under modal' in str(public)


def exercise_public(e, target, cover):
    e.scrape()
    raw = e.p.bridge.get_state()
    rows = raw['game_state']['interactions']
    if not cover:
        assert [(row['id'], row['source']) for row in rows] == [('1', 'choice'), ('2', 'choice')]
        assert raw['game_state']['screen_buttons'] == []
    else:
        assert not any(row['source'] == 'choice' for row in rows)
    context = context_for(raw)
    rendered = handlers.handle_state(context, {'brief': False})
    text = handlers.render_tool_result_text(rendered)
    if not cover:
        assert re.findall(r'^\s*(\d+): (First|Second)$', text, re.M) == [('1', 'First'), ('2', 'Second')]
    client = BridgeClient('http://127.0.0.1:1')
    client._get = lambda path, **kwargs: (200, e.p.bridge.get_state())
    submitted = []
    def post(path, command, **kwargs):
        assert path == '/command'
        submitted.append(command)
        args = dict(command['args'], nonce=command['nonce'])
        e.ns['_vnf_cmd_act']('act', args)
        return 200, dict(ok=True, success=True, action_id=1, transaction_state='accepted', pending=True)
    client._post = post
    context.client.act_transaction = client.act_transaction
    result = handlers.handle_act(context, {'target': target, 'wait': False})
    if cover:
        assert 'First' not in text and 'Second' not in text
        if submitted:  # Labels can be forwarded; the live shim is authoritative.
            e.ns['_vnf_finish_observation']()
        assert e.observed == [] and e.p.ends == []
        return 20
    assert result.get('ok'), result
    assert len(submitted) == 1
    assert e.observed == [2]
    e.ns['_vnf_finish_observation']()
    assert e.p.ends == [20]
    return 20


@pytest.mark.parametrize('target', ['Second', '2'])
@pytest.mark.parametrize('cover', [False, True])
@pytest.mark.parametrize('scrape_text', [False, True])
def test_own_modal_menu_keeps_one_logical_identity_through_public_act(target, cover, scrape_text):
    e = engine()
    e.scrape = install_scraper(e)
    e.ns['vnf_player'].scrape_screens = scrape_text
    actions = [ChoiceReturn(i) for i in (10, 20)]
    for action, label in zip(actions, ('First', 'Second')):
        action.label, action.location = label, e.p.contexts[-1].current
    observed = e.observed = []
    def begin(index):
        observed.append(index)
        e.ns['_vnf_request'].obs_target = index
        return 0
    e.ns['_vnf_begin_observation'] = begin  # only pacing/clock IO; real completion follows
    def native(items):
        root = e.add('owned_choice', modal=True)
        root.children = [Button(label, action) for label, action in items]
        root.child = root.children[-1]
        if cover:
            e.add('foreign', layer='overlay', modal=True, label='Foreign')
        return exercise_public(e, target, cover)
    assert e.ns['_vnf_make_menu_wrapper'](native)(list(zip(('First', 'Second'), actions))) == 20


@pytest.mark.parametrize('version', SDK_MENU)
@pytest.mark.parametrize('target', ['Second', '2'])
@pytest.mark.parametrize('cover', [False, True])
def test_actual_sdk_raw_modal_menu_public_act(version, target, cover):
    e = engine()
    e.scrape = install_scraper(e)
    e.observed = []
    def begin(index):
        e.observed.append(index)
        e.ns['_vnf_request'].obs_target = index
        return 0
    e.ns['_vnf_begin_observation'] = begin
    r = e.ns['renpy']
    r.config.__dict__.update(choice_empty_window=False, auto_choice_delay=0,
        fix_rollback_without_choice=False, choice_screen_chosen=False,
        choice_layer='screens', nvl_choice_layer='screens', menu_showed_window=False,
        implicit_with_none=False, menu_arguments_callback=None)
    r.game.persistent = NS(_chosen={})
    r.exports.__dict__.update(mode=lambda mode: None, roll_forward_info=lambda: None,
        in_fixed_rollback=lambda: False, has_screen=lambda name: True,
        checkpoint=lambda value: None, log=lambda text: None, shown_window=lambda: None,
        menu_args=None, menu_kwargs={})
    sdk = dict(renpy=r, Action=object, choice_for_skipping=lambda: None,
        in_fixed_rollback=lambda: False, has_screen=lambda name: True,
        get_menu_args=lambda: ((), {}), log=lambda text: None, checkpoint=lambda value: None)
    nodes = [sdk_node(version, name) for name in ('ChoiceActionBase', 'ChoiceReturn', 'display_menu')]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<licensed SDK definitions>', 'exec'), sdk)
    # These are the actual SDK classes installed after pipeline construction.
    # Reflect init-time identity capture; matching the class name is not enough.
    choice_type = sdk['ChoiceReturn']
    e.ns['_vnf_runtime'].action_binding_types[(False, id(choice_type))] = (choice_type, 'ChoiceReturn')
    r.ui = NS(ChoiceReturn=sdk['ChoiceReturn'], Choice=type('Choice', (), {}))
    sdk['MenuEntry'] = type('MenuEntry', (tuple,), {})
    def show(screen, items, _layer=None, **kwargs):
        layer = _layer or 'screens'
        e.layers[layer][:] = [entry for entry in e.layers[layer] if entry.tag != screen]
        root = e.add(screen, layer=layer, modal=True)
        root.scope['items'] = items
        root.children = [Button(label, action) for label, action in items if action is not None]
        root.child = root.children[-1] if root.children else None
    sdk['show_screen'] = r.exports.show_screen = show
    def interact(**kwargs):
        assert e.ns['_vnf_has_modal_overlay'](strict=True) is None
        if cover:
            e.add('foreign', layer='overlay', modal=True, label='Foreign')
        return exercise_public(e, target, cover)
    r.ui.interact = interact
    e.ns['_vnf_original_display_menu'] = e.ns['_vnf_sdk_display_menu'] = sdk['display_menu']
    # Explicit renderer name is part of the actual SDK argument contract;
    # no tag exclusion or fabricated menu context is used in this trace.
    if version in ('6.99.12', '7.5.2'):
        args = dict(screen='owned_choice')
    else:
        args = dict(_kwargs={'screen': 'owned_choice'})
    assert e.ns['_vnf_make_menu_wrapper'](sdk['display_menu'])([('First', 10), ('Second', 20)], **args) == 20
    assert e.ns['_vnf_request'].request_id is None
    assert e.ns['_vnf_current_menu_context'][0] is None


@pytest.mark.parametrize('unwind', [False, True])
def test_publication_unknown_masks_but_native_control_flow_propagates(unwind):
    e = engine()
    class NativeUnwind(Exception):
        pass
    e.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeUnwind,)
    def native(items):
        root = e.add('owned_choice', modal=True)
        root.child.action = e.p.action
        def unknown(**kwargs):
            raise NativeUnwind() if unwind else RuntimeError('discovery unavailable')
        e.ns['_vnf_has_modal_overlay'] = unknown
        if unwind:
            with pytest.raises(NativeUnwind):
                e.publish()
        else:
            e.publish()
            assert not any(row['source'] == 'choice' for row in e.p.bridge.get_state()['game_state'].get('interactions', []))
        return 0
    e.ns['vnf_player'].auto_skip_single_choice = False
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)])


@settings(max_examples=20, deadline=None)
@given(st.lists(st.booleans(), min_size=1, max_size=6))
def test_cover_transition_recomputes_choice_ownership_without_new_request(covers):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    def native(items):
        root = e.add('owned_choice', modal=True)
        root.child.action = e.p.action
        request = e.ns['_vnf_request'].request_id
        for covered in covers:
            e.layers['overlay'].clear()
            if covered:
                e.add('foreign', layer='overlay', modal=True)
            e.publish()
            rows = e.p.bridge.get_state()['game_state']['interactions']
            assert [row['id'] for row in rows if row['source'] == 'choice'] == ([] if covered else ['1'])
            assert e.ns['_vnf_request'].request_id == request
            assert not e.p.ends
        return 0
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)])


@pytest.mark.parametrize('stale', [False, True])
def test_modal_projection_requires_positive_native_menu_owner(stale):
    e = engine()
    e.ns['vnf_player'].auto_skip_single_choice = False
    def native(items):
        if stale:
            root = e.add('owned_choice', modal=False)
            root.child.action = e.p.action
            e.ns['_vnf_runtime'].active_menu_serial += 1
        assert e.ns['_vnf_has_modal_overlay'](strict=True) is None
        e.ns['_vnf_push_game_state'](dict(texts=[], choices=[], value_map={}, buttons=[]),
            [], ['transformed_modal'], inventory_stats=([], {}, e.p.env['now']))
        assert not any(row['source'] == 'choice' for row in e.p.bridge.get_state()['game_state'].get('interactions', []))
        return 0
    e.ns['_vnf_make_menu_wrapper'](native)([('Continue', e.p.action)])
