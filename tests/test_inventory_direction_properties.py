"""Direction comes from quantities, not whether a whole row was replaced."""
from functools import lru_cache

from hypothesis import given, settings, strategies as st
import pytest

from vnflight.format import build_wait_data, format_wait_text, format_event
from test_shim_static import load_shim_functions


@lru_cache(maxsize=1)
def shim_delta():
    return load_shim_functions('_vnf_inventory_delta')['_vnf_inventory_delta']


def event(previous, current):
    changed, removed = shim_delta()(previous, current)
    return dict(type='inventory_update', inventory=current, changed=changed, removed=removed)


def snapshot(count):
    return [dict(name='Arrow', quantity=count)] if count else []


@settings(max_examples=75, deadline=None)
@given(before=st.integers(0, 30), after=st.integers(0, 30))
def test_real_shim_delta_has_same_direction_in_wait_and_transcript(before, after):
    ev = event(snapshot(before), snapshot(after))
    wait = format_wait_text(build_wait_data([ev])).get('status')
    transcript = format_event(ev, colour=False, verbose=False)
    if before == after:
        assert wait is None and transcript is None
        return
    assert wait and transcript
    expected = '{:+g}'.format(after - before)
    assert expected in wait and expected in transcript
    assert ('removed' in wait) == (after == 0)
    assert ('removed' in transcript) == (after == 0)
    if after > 1:
        assert 'x{}'.format(after) in wait and 'x{}'.format(after) in transcript


@settings(max_examples=60, deadline=None)
@given(counts=st.lists(st.integers(0, 10), min_size=2, max_size=8))
def test_wait_batch_reports_net_direction_and_last_count(counts):
    events = [event(snapshot(a), snapshot(b)) for a, b in zip(counts, counts[1:])]
    output = format_wait_text(build_wait_data(events)).get('status', '')
    delta = counts[-1] - counts[0]
    if delta:
        assert '{:+g}'.format(delta) in output
        assert ('removed' in output) == (counts[-1] == 0)
    if counts[-1] > 1 and output:
        assert 'x{}'.format(counts[-1]) in output
    assert output.count('Arrow') <= 1


@settings(max_examples=50, deadline=None)
@given(before=st.lists(st.integers(1, 6), max_size=4),
       after=st.lists(st.integers(1, 6), max_size=4))
def test_duplicate_names_report_aggregate_quantity_without_pairing_by_position(before, after):
    rows = lambda counts: [dict(name='Arrow', quantity=q) for q in counts]
    output = format_wait_text(build_wait_data([event(rows(before), rows(after))])).get('status', '')
    delta = sum(after) - sum(before)
    if delta:
        assert '{:+g}'.format(delta) in output
        assert ('removed' in output) == (sum(after) == 0)
    if output and sum(after) > 1:
        assert 'x{}'.format(sum(after)) in output


def test_legacy_quantity_snapshot_then_remove_does_not_keep_stale_held_row():
    events = [dict(type='inventory_update', inventory=snapshot(5)), event(snapshot(5), [])]
    result = format_wait_text(build_wait_data(events))['status']
    assert result == '[inventory updated] Arrow (removed, -5)'


def test_zero_quantity_row_is_a_loss_and_metadata_change_is_not_an_acquisition():
    zero = event(snapshot(1), [dict(name='Arrow', quantity=0)])
    assert 'removed, -1' in format_wait_text(build_wait_data([zero]))['status']
    meta = event([dict(name='Arrow', quantity=2, annotation='old')],
                 [dict(name='Arrow', quantity=2, annotation='new')])
    result = format_wait_text(build_wait_data([meta]))['status']
    assert result == '[inventory updated] Arrow x2 (updated)'


def test_delta_without_full_snapshot_does_not_claim_the_item_is_exhausted():
    ev = dict(type='inventory_update', changed=snapshot(4), removed=snapshot(5))
    assert format_wait_text(build_wait_data([ev]))['status'] == '[inventory updated] Arrow (-1)'
    assert format_event(ev, colour=False) == '[inventory] Arrow (-1)'


def test_fractional_quantity_remains_visible():
    ev = event(snapshot(1), snapshot(0.5))
    assert format_event(ev, colour=False) == '[inventory] Arrow x0.5 (-0.5)'


@pytest.mark.parametrize('items', [['Key'], [{'name':'Key'}]])
def test_named_occurrence_without_quantity_and_remove_to_empty_are_supported(items):
    ev = event(items, [])
    assert format_event(ev, colour=False) == '[inventory] Key (removed, -1)'
