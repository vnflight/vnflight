"""Wording-only contracts for covered disabled menus and nullable speakers."""
import ast
import copy
from types import SimpleNamespace as NS

import pytest

from test_autoskip_handover import pipeline, Container, Button, ChoiceReturn
from test_handlers import MockClient, MockWaitResult
from test_shim_static import function_node, parse_shim_python
from vnflight.format import (build_state_data, build_wait_data, format_event,
                             format_wait_text, hidden_menu_note, _hidden_menu_record)
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.shim_schema import shim_payload_error


@pytest.mark.parametrize('colour', [False, True])
def test_nullable_dialogue_speaker_matches_wait_without_mutating_event(colour):
    event = dict(type='dialogue', character=None, text='Owned line.')
    original = copy.deepcopy(event)
    assert shim_payload_error(event) is None
    assert '[Narrator] Owned line.' in format_event(event, colour=colour)
    assert '[Narrator] Owned line.' in format_wait_text(build_wait_data([event]))['text']
    assert event == original


@pytest.mark.parametrize('items,count,disabled_count', [
    ([], None, 0),
    ([dict(label='Caption', is_caption=True)], None, 0),
    ([dict(label='Caption', is_caption=True, is_disabled=True)], None, 0),
    ([dict(label='Locked', is_disabled=True)], 0, 1),
    ([dict(label='Locked', disabled=True), dict(label='Other', disabled=True)], 0, 2),
    ([dict(label='Caption', caption=True), dict(label='Locked', disabled=True),
      dict(label='Continue')], 1, 0),
])
def test_hidden_menu_counts_only_selectable_rows(items, count, disabled_count):
    pending = dict(type='choice', choices=items)
    original = copy.deepcopy(pending)
    hidden = _hidden_menu_record(['panel'], pending, None, None)
    assert pending == original
    if count is None:
        assert hidden is None
        return
    assert hidden['count'] == count
    assert hidden.get('disabled_count', 0) == disabled_count
    note = hidden_menu_note({'_hidden_menu': hidden})
    if count == 0:
        assert hidden['labels'] == []
        assert note == 'Underlying menu hidden behind panel: no selectable choices'
        assert 'close the panel to act' not in note
    else:
        assert hidden['labels'] == ['Continue']
        assert note == 'Underlying menu hidden behind panel: 1 choice (close the panel to act)'


def install_complete_scraper(p):
    """Use the real wrapper's fixture with complete screen-content publication."""
    ns = p.ns
    names = ('_vnf_scrape_visible_screens', '_vnf_panel_text_tags',
             '_vnf_scrape_emit_texts', '_vnf_scrape_text_pairs',
             '_vnf_modal_delta_texts', '_vnf_prompt_body_due_tags', '_vnf_emit_prompt_story', '_vnf_prompt_showing', '_vnf_prompt_drawn_action', '_vnf_prompt_context', '_vnf_forget_prompt_showings', '_vnf_current_interaction', '_vnf_screen_awaits_return',
             '_vnf_overlay_instance_generation')
    parsed = parse_shim_python()
    exec(compile(ast.Module(body=[function_node(parsed, name) for name in names],
         type_ignores=[]), '<complete owned scraper>', 'exec'), ns)
    ns.update(_vnf_event_hooks=[], _vnf_focus_snapshot_is_current=lambda: True,
        _vnf_begin_restore_capture=lambda: False, _vnf_begin_back_capture=lambda: False,
        _vnf_record_restore_screen=lambda *a: None, _vnf_refresh_screen_inputs=lambda screens, **kwargs: False,
        _vnf_is_generic_game_menu_showing=lambda: False, _vnf_menu_screens=set(),
        _vnf_exception=NS(consume_detected=lambda seen: False, screen_closed=False, error_notified=False),
        _vnf_error_screen_visible=[False], _vnf_screen_section_depths={},
        _vnf_overlay_screens=set(), _vnf_passive_overlay_screens=set(),
        _vnf_overlay_instance_state={}, _vnf_retained_overlay_screens=set(),
        _vnf_screen_display_names={}, _vnf_filled_input_screen=[None],
        _vnf_screen_input_widget=[None], _vnf_capture_inventory_stats=lambda: ([], {}),
        _vnf_last_scrape_text_pairs=[], _vnf_prompt_bodies_shown=[],
        _vnf_visual_observe_screens=lambda per_screen: None)  # Visual capture is off here.
    for name, value in dict(adaptive_scrape=False, auto_advance=False,
        auto_advance_delay=.3, scrape_screens=True, screenshot_enabled=False).items():
        setattr(ns['vnf_player'], name, value)
    ns['renpy'].display.focus.focus_list = []
    ns['renpy'].store.main_menu = False
    for name, value in dict(_vnf_last_shim_action_time=None, _vnf_last_scrape_time=None,
        _vnf_last_visible_scrape_hash=None, _vnf_consecutive_unchanged_scrapes=0,
        _vnf_last_scraped_screens=frozenset(), _vnf_synthetic_input_req=None,
        _vnf_orphan_skip_next=False, _vnf_overlay_active_instance_tags=frozenset(),
        _vnf_overlay_instance_serial=0).items():
        setattr(ns['_vnf_runtime'], name, value)


@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('quiet', [False, True])
def test_actual_covered_menu_public_wait_preserves_panel_bindings(mixed, quiet):
    p = pipeline()
    p.ns['vnf_player'].auto_skip_single_choice = False
    p.ns['_vnf_modal_overlay_screens'].add('owned_modal')
    SetField = type('SetField', (), {})

    def native(items):
        panel = Container(Button('Close', SetField()), Button('Read page', SetField()))
        panel.modal = True
        p.screens['owned_modal'] = panel
        install_complete_scraper(p)
        p.ns['_vnf_scrape_visible_screens'](force=True)
        raw = p.bridge.get_state()
        built = build_state_data(raw)
        assert built['_hidden_menu']['count'] == int(mixed)
        assert 'pending' not in built
        client = MockClient()
        client._state, client._game_state = raw, raw.get('game_state')
        client._pending, client._screen = raw.get('pending_request'), raw.get('screen')
        client.cursor = raw.get('event_counter', 0)
        client._wait_result = MockWaitResult(
            events=[dict(type='narration', text='Owned story.', _seq=1)],
            pending=client._pending, screen=client._screen)
        output = handle_tool(HandlerContext(client), 'wait', {'timeout': .1, 'quiet': quiet})
        expected = ('1 choice (close the panel to act)' if mixed else 'no selectable choices')
        assert output['overlay_note'] == 'Underlying menu hidden behind owned_modal: ' + expected
        assert [(c['number'], c['label'], c['id'])
                for c in client.presented_decision['controls']] == [
                    (1, 'Close', 'owned_modal:Close'),
                    (2, 'Read page', 'owned_modal:Read page')]
        assert 'pending' not in output
        assert '1: Close' in output['buttons'] and '2: Read page' in output['buttons']
        assert not any(name in ('act', 'act_transaction', 'input_text') for name, _ in client.calls)
        return 0

    tired = ChoiceReturn(0)
    tired.get_sensitive = lambda: False  # The engine disables it.
    p.ns['renpy'].exports.is_sensitive = lambda action: getattr(action, 'get_sensitive', lambda: True)()
    items = [('Too tired (disabled)', tired)]
    if mixed:
        items.append(('Continue', ChoiceReturn(1)))
    p.ns['_vnf_make_menu_wrapper'](native)(items)
