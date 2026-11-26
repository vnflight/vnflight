"""Identical stable projections are quiet; evidence-bearing observations survive."""
import pytest

from screen_snapshot_helpers import snapshot_pipeline, Container, Text, Button, Return


def fixture():
    f = snapshot_pipeline()
    screen = Container(Text('Owned text'), Button('Continue', Return('next')))
    screen.modal = False
    f.p.screens['owned'] = screen
    return f


def scrape(f, force=False):
    start = len(f.wire)
    f.ns['_vnf_scrape_visible_screens'](force=force)
    return [row for row in f.wire[start:] if row['type'] == 'game_state']


def test_first_stable_projection_does_not_resend_large_unchanged_state():
    f = fixture()
    try:
        f.p.screens['owned'].children.extend(Button('Row %d' % i, Return(i)) for i in range(40))
        assert len(scrape(f)) == 1
        for _ in range(5):
            f.p.env['now'] += .5  # A fresh inventory sample timestamp isn't a change.
            assert scrape(f) == []
        assert len(scrape(f, force=True)) == 1
    finally:
        f.p.bridge._close_log()


def test_metadata_refinement_not_in_coarse_key_is_still_published():
    f = fixture()
    try:
        assert len(scrape(f)) == 1
        f.ns['_vnf_button_categories']['owned'] = 'journal'
        rows = scrape(f)
        assert len(rows) == 1 and rows[0]['button_categories']['owned'] == 'journal'
        assert scrape(f) == []
    finally:
        f.p.bridge._close_log()


@pytest.mark.parametrize('kind', ['click', 'drag'])
def test_completion_receipt_survives_identical_refinement(kind):
    f = fixture()
    try:
        assert len(scrape(f)) == 1
        runtime = f.ns['_vnf_runtime']
        setattr(runtime, kind + '_render_pending', dict(nonce='owned-completion'))
        f.ns['_vnf_' + kind + '_render_ready'] = lambda: getattr(runtime, kind + '_render_pending')
        f.ns['_vnf_drag_readback'] = lambda frame: dict(source_control_id='input:owned-source',
            target_control_id='input:owned-target', readback_status='unavailable',
            readback_reason='widget_closed')
        original = f.client.push_event
        def push(event, return_item=False):
            original(event)
            return object() if return_item else None
        f.client.push_event = push
        rows = scrape(f)
        assert len(rows) == 1 and rows[0][kind + '_completed_nonce'] == 'owned-completion'
        assert getattr(runtime, kind + '_render_pending') is None
        assert scrape(f) == []
    finally:
        f.p.bridge._close_log()


@pytest.mark.parametrize('kind', ['restore', 'back'])
def test_capture_forces_a_new_occurrence_even_when_state_is_identical(kind):
    f = fixture()
    try:
        assert len(scrape(f)) == 1
        completed = []
        f.ns['_vnf_begin_' + kind + '_capture'] = lambda: True
        f.ns['_vnf_finish_' + kind + '_capture'] = lambda: completed.append(kind)
        assert len(scrape(f)) == 1
        assert completed == [kind]
    finally:
        f.p.bridge._close_log()
