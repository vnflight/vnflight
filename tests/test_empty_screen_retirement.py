"""A vanished control is absent in both current-state endpoint families."""
import pytest
from copy import deepcopy

from screen_snapshot_helpers import snapshot_pipeline, Container, Text, Button, Return
from vnflight.lifecycle import classify_lifecycle


@pytest.mark.parametrize('scrape_text', [False, True])
@pytest.mark.parametrize('remaining_text', [False, True])
def test_last_button_retirement_reaches_current_screen_and_state(scrape_text, remaining_text):
    f = snapshot_pipeline()
    f.ns['vnf_player'].scrape_screens = scrape_text
    f.p.bridge.push_event({'type': 'context', 'context': 'in_game'})
    f.scrape('owned', text='Panel', button=True)
    assert f.reader.screen()['buttons']
    f.p.screens.clear()
    if remaining_text:
        screen = Container(Text('Panel'))
        screen.modal = False
        f.p.screens['owned'] = screen
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert not f.reader.screen().get('buttons')
    state = f.p.bridge.get_state()
    assert state['game_state']['screen_buttons'] == []
    assert not classify_lifecycle(state)['has_screen_actions']
    count = sum(event['type'] == 'screen_content' for event in f.wire)
    for _ in range(3):
        f.ns['_vnf_scrape_visible_screens'](force=False)
    assert sum(event['type'] == 'screen_content' for event in f.wire) == count


def test_empty_observation_updates_restore_capture_without_inventing_story():
    f = snapshot_pipeline()
    captured = []
    f.ns['_vnf_record_restore_screen'] = lambda event, texts: captured.append((event, texts))
    f.scrape('owned', text='Panel', button=True)
    f.scrape()
    assert captured[-1][0]['buttons'] == captured[-1][1] == []
    assert all(not row.get('text') for row in f.wire if row['type'] in ('dialogue', 'narration'))


def test_unknown_scan_is_not_a_confirmed_empty_screen_even_with_text_scraping_off():
    f = snapshot_pipeline()
    f.ns['vnf_player'].scrape_screens = False
    f.scrape('owned', text='Panel', button=True)
    f.p.env['unknown'] = True
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.reader.screen()['buttons']
    f.p.env['unknown'] = False
    f.p.screens.clear()
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.reader.screen()['buttons'] == []


def test_hiding_retained_log_does_not_replay_delivered_rows_when_it_reopens():
    f = snapshot_pipeline()
    f.ns['_vnf_retained_overlay_screens'].add('owned_log')
    f.scrape('owned_log', text='Previously delivered line', overlay=True)
    first = deepcopy(f.p.bridge.get_screen())
    assert first['passive_overlay_delta'] == ['Previously delivered line']
    f.scrape()
    f.scrape('owned_log', text='Previously delivered line', overlay=True)
    reopened = f.p.bridge.get_screen()
    assert reopened['passive_overlay_delta'] == []
    assert reopened['passive_overlay_row_seqs'] == first['passive_overlay_row_seqs']


def test_recovery_from_partial_scan_retires_buttons_even_when_text_is_unchanged():
    f = snapshot_pipeline()
    f.ns['vnf_player'].scrape_screens = False
    f.scrape('owned', text='Unchanged panel', button=True)
    visible, unavailable = Container(Text('Unchanged panel')), Container()
    visible.modal = unavailable.modal = False
    f.p.screens.clear()
    f.p.screens.update(owned=visible, unavailable=unavailable)
    walk = f.ns['_vnf_walk_screen']
    def transient_scan_error(widget, *args, **kwargs):
        if widget is unavailable:
            raise RuntimeError('Screen tree changed during observation')
        return walk(widget, *args, **kwargs)
    f.ns['_vnf_walk_screen'] = transient_scan_error
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.reader.screen()['buttons']
    f.p.screens.pop('unavailable')
    first = len(f.wire)
    for _ in range(4):
        f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.reader.screen()['buttons'] == []
    assert len([e for e in f.wire[first:] if e['type'] == 'screen_content']) == 1


@pytest.mark.parametrize('scrape_text', [False, True])
def test_empty_screen_retires_once_while_pacing_metadata_refreshes(scrape_text):
    f = snapshot_pipeline()
    f.ns['vnf_player'].scrape_screens = scrape_text
    f.scrape('owned', text='Panel', button=True)
    f.scrape()
    assert f.reader.screen()['buttons'] == []
    mark = len(f.wire)
    f.ns['vnf_player'].auto_advance_delay += 1
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert [event['type'] for event in f.wire[mark:]] == ['game_state']
    assert f.reader.screen()['buttons'] == []

    # An explicit restore capture still receives the observed empty screen.
    captured = []
    f.ns['_vnf_record_restore_screen'] = lambda event, texts: captured.append(event)
    f.ns['_vnf_scrape_visible_screens'](force=True)
    assert captured and captured[-1]['buttons'] == []

    # Unknown -> known is an observation change, even if both look empty.
    f.p.env['unknown'] = True
    f.ns['_vnf_scrape_visible_screens'](force=False)
    mark = len(f.wire)
    f.p.env['unknown'] = False
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert len([event for event in f.wire[mark:] if event['type'] == 'screen_content']) == 1
