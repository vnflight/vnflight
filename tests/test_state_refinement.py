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


@pytest.mark.parametrize('pacing_change', [False, True])
def test_a_scrape_cut_short_after_noting_its_content_publishes_the_screen_again(pacing_change):
    # Ren'Py 6.99.12, the title after an ending: the scrape that first saw
    # the title's buttons noted its content and was cut short before its
    # screen_content. Later scrapes of the same content sent game_state
    # alone: state showed no controls while act resolved them.
    f = fixture()
    try:
        scrape(f)
        f.p.screens['owned'].children.append(Button('Load', Return('load')))
        def cut_short(*args):
            raise RuntimeError('cut short')
        f.ns['_vnf_record_restore_screen'] = cut_short
        with pytest.raises(RuntimeError):
            f.ns['_vnf_scrape_visible_screens'](force=False)
        f.ns['_vnf_record_restore_screen'] = lambda *args: None
        if pacing_change:
            f.ns['vnf_player'].auto_advance_delay = .5  # Same content, new pacing.
        scrape(f)
        shown = [row['label'] for row in f.p.bridge.get_screen()['buttons']]
        actionable = [row['display_label'] for row in f.p.bridge.get_state()['game_state']['interactions']]
        assert 'Load' in shown and shown == actionable, (shown, actionable)
    finally:
        f.p.bridge._close_log()


class _LegacyStoreSet(object):
    """Ren'Py 6.99's store set (sets.Set): no operators with a builtin set."""

    def __init__(self, items=()):
        self._items = set(items)

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)

    def __contains__(self, item):
        return item in self._items

    def __eq__(self, other):
        return isinstance(other, _LegacyStoreSet) and self._items == other._items

    def __ne__(self, other):
        return not self == other

    __hash__ = None

    def __sub__(self, other):
        return _LegacyStoreSet(self._items - other._items) if isinstance(other, _LegacyStoreSet) else NotImplemented

    __rsub__ = __and__ = __or__ = __xor__ = lambda self, other: NotImplemented

    def add(self, item):
        self._items.add(item)

    def intersection(self, other):
        return _LegacyStoreSet(self._items.intersection(other))


def test_a_screen_the_player_opened_is_published_with_a_legacy_store_set():
    # Ren'Py 6.99.12: a store set minus the previous screens (a frozenset)
    # raised TypeError when the player had the mouse over the game, after the
    # scrape noted its content and before its screen_content. The title after
    # an ending then showed no controls.
    from types import SimpleNamespace as NS
    f = fixture()
    try:
        scrape(f)
        menu = Container(Button('Start Game', Return('start')))
        menu.modal = False
        f.p.screens['menu'] = menu
        f.ns['_vnf_mouse'] = NS(is_user_active=lambda: True)
        f.ns['_vnf_runtime']._vnf_last_shim_action_time = f.ns['_vnf_clock']() - 5
        f.ns['set'] = _LegacyStoreSet
        scrape(f)
        screen = f.p.bridge.get_screen()
        assert 'Start Game' in [row['label'] for row in screen['buttons']], screen
        assert screen.get('screens_added') == ['menu']
    finally:
        f.p.bridge._close_log()


def test_equal_words_on_another_screen_publish_the_screen_that_shows():
    # Ren'Py 6.99.4: two screens with the same text (no controls), one modal.
    # From the second swap on, game_state followed the swap but
    # screen_content was suppressed: /screen kept the other screen's modal.
    f = fixture()
    try:
        def screen(modal):
            shown = Container(Text('Owned text'))
            shown.modal = modal
            return shown
        for swap in range(4):
            tag = 'popup' if swap % 2 else 'owned'
            f.p.screens.clear()
            f.p.screens[tag] = screen(modal=tag == 'popup')
            f.p.env['now'] += .5
            scrape(f, force=True)
            current = f.p.bridge.get_screen()
            assert current['screens'] == [tag], (swap, current)
            assert current['modal_screens'] == ([tag] if tag == 'popup' else []), (swap, current)
    finally:
        f.p.bridge._close_log()
