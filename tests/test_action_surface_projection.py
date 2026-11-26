"""One observed action pass feeds both packets and the actual resolver cache."""
import copy
import pytest

from screen_snapshot_helpers import snapshot_pipeline, Container, Button, Return


def test_non_idempotent_transform_and_original_alias_survive_one_scrape(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    calls = []
    def decorate(actions, context):
        calls.append(copy.deepcopy(context['choice_labels']))
        for action in actions:
            action['original_label'] = action['label']
            action['label'] = 'Decorated ' + action['label']
        return actions
    def alias(interactions):
        for row in interactions:
            row['aliases'].append(row['original_label'])
        return interactions
    f.ns['_vnf_action_transforms'].append((50, decorate))
    f.ns['_vnf_alias_providers'].append((50, alias))
    result = f.scrape('owned', button=True)
    screen = next(e for e in result['wire'] if e['type'] == 'screen_content')
    state = next(e for e in result['wire'] if e['type'] == 'game_state')
    assert len(calls) == 1
    assert screen['buttons'][0]['label'] == state['screen_buttons'][0]['label'] == 'Decorated Same'
    assert screen['buttons'][0]['original_label'] == 'Same'
    assert screen['interactions'] == state['interactions']
    row = state['interactions'][0]
    assert row['aliases'] == ['Same']
    assert row['id'] in f.ns['_vnf_runtime']._vnf_interaction_aliases['same']
    raw = f.ns['_vnf_runtime']._vnf_interaction_raw_refs[row['id']]
    assert raw[0] is f.p.screens['owned'].children[-1]
    assert raw[1] is raw[0].action
    f.ns['_vnf_scrape_visible_screens'](force=True)
    assert len(calls) == 2
    assert f.wire[-1]['interactions'][0]['display_label'] == 'Decorated Same'


def test_combined_context_is_used_by_screen_and_game_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    f.ns['vnf_player'].auto_skip_single_choice = False
    def request(kind, **values):
        event = dict(values, type=kind, id='owned-menu')
        f.p.bridge.set_pending_request(event)
        f.wire.append(event)
        return event['id']
    f.client.push_request = request
    f.client.cancel_request_retry = lambda request_id: None
    f.client._cfg = f.ns['vnf_player']
    f.client.push_event_sync = f.client.push_event
    contexts = []
    def hud_at_choices(actions, context):
        contexts.append(context['has_choices'])
        return [a for a in actions if a['screen'] != 'hud' or context['has_choices']]
    f.ns['_vnf_action_transforms'].append((50, hud_at_choices))
    f.p.screens['hud'] = Container(Button('Book', Return('book')))
    def native(items):
        f.p.render()  # The native choice is now present and its visibility known.
        contexts[:] = []
        mark = len(f.wire)
        f.ns['_vnf_scrape_visible_screens'](force=True)
        packets = f.wire[mark:]
        screen = next(e for e in packets if e['type'] == 'screen_content')
        state = next(e for e in packets if e['type'] == 'game_state')
        assert contexts == [True]
        assert 'Book' in [r['label'] for r in screen['buttons']]
        assert 'Book' in [r['display_label'] for r in state['interactions']]
        assert screen['interactions'] == [dict((k,v) for k,v in row.items() if k != 'choice_index')
                                          for row in state['interactions']]
        return 0
    f.p.run(native)


def test_a_transform_hiding_every_button_retires_both_surfaces(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    first = f.scrape('owned', button=True)
    assert first['screen_endpoint']['buttons']
    f.ns['_vnf_action_transforms'].append((50, lambda actions, context: []))
    mark = len(f.wire)
    f.ns['_vnf_scrape_visible_screens'](force=True)
    packets = f.wire[mark:]
    assert next(e for e in packets if e['type'] == 'screen_content')['buttons'] == []
    assert next(e for e in packets if e['type'] == 'game_state')['interactions'] == []
    assert f.reader.screen()['buttons'] == []
    assert f.ns['_vnf_runtime']._vnf_current_interactions == []


def _enable_snapshot_menu(f):
    f.ns['vnf_player'].auto_skip_single_choice = False
    def request(kind, **values):
        event = dict(values, type=kind, id='owned-menu')
        f.p.bridge.set_pending_request(event)
        f.wire.append(event)
        return event['id']
    f.client.push_request = request
    f.client.cancel_request_retry = lambda request_id: None
    f.client._cfg = f.ns['vnf_player']
    f.client.push_event_sync = f.client.push_event


def test_visibility_recheck_preserves_screen_and_inventory_observations(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    _enable_snapshot_menu(f)
    observed_inventory = []
    f.ns['_vnf_publish_inventory_stats'] = lambda *values: observed_inventory.append(values)
    f.ns['_vnf_capture_inventory_stats'] = lambda: (['Key'], {'Coins': 3})
    f.p.screens['hud'] = Container(Button('Book', Return('book')))

    def native(items):
        f.p.render()
        f.ns['_vnf_update_menu_visibility'] = lambda menu: True
        mark = len(f.wire)
        f.ns['_vnf_scrape_visible_screens'](force=True)
        packets = f.wire[mark:]
        assert any(e['type'] == 'screen_content' and
                   any(b['label'] == 'Book' for b in e['buttons']) for e in packets)
        assert not any(e['type'] == 'game_state' for e in packets)
        assert observed_inventory[-1] == (['Key'], {'Coins': 3})
        f.ns['_vnf_update_menu_visibility'] = lambda menu: False
        mark = len(f.wire)
        f.ns['_vnf_scrape_visible_screens'](force=True)
        assert any(e['type'] == 'game_state' for e in f.wire[mark:])
        return 0
    f.p.run(native)


@pytest.mark.parametrize('covered', [False, True])
@pytest.mark.parametrize('hidden_by_adapter', [False, True])
def test_orphan_resync_uses_published_rows(tmp_path, monkeypatch, covered, hidden_by_adapter):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    _enable_snapshot_menu(f)
    calls = []
    f.ns['_vnf_cmd_resync'] = lambda *args: calls.append(args)
    if hidden_by_adapter:
        f.ns['_vnf_action_transforms'].append((100, lambda actions, context: [
            a for a in actions if a['source'] != 'choice' and 'ChoiceReturn' not in a['actions']]))

    def native(items):
        f.p.render()
        if covered:
            popup = Container(Button('Close', Return(None)))
            popup.modal = True
            f.p.screens['popup'] = popup
        f.ns['_vnf_request'].request_id = None
        f.ns['_vnf_runtime']._vnf_orphan_resync_last = 0
        f.ns['_vnf_scrape_visible_screens'](force=True)
        assert bool(calls) == (not covered and not hidden_by_adapter)
        return 0
    f.p.run(native)


def test_unclaimed_scrape_does_not_suspend_or_republish_a_menu(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    _enable_snapshot_menu(f)
    calls = []
    f.ns['_vnf_suspend_foreign_menu'] = lambda: calls.append('suspend')
    f.ns['_vnf_update_menu_visibility'] = lambda menu: calls.append('visibility')
    def native(items):
        f.p.render()
        f.client.slot_id = None
        calls[:] = []
        f.ns['_vnf_scrape_visible_screens'](force=True)
        assert calls == []
        return 0
    f.p.run(native)
