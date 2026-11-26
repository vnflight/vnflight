"""act resolves a label once, against what the reply showed.

Rows answer to their full id exactly and to their shown labels and printed
annotated forms partially; a partial target never reaches a row through its
internal id.
"""
import pytest

from test_presented_label_followups import context
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers


def _sent(state, ctx, target):
    result = handlers.handle_tool(ctx, 'act', dict(target=target, wait=False))
    command = state.consume_command()
    return result, (command or {}).get('args', {}).get('id')


def _close_button(running_bridge):
    state, ctx = context(running_bridge)
    state.push_event(dict(type='context', context='in_game'))
    rows = [dict(id='quest_log:Close', index=1, source='button', type='choice',
                 screen='quest_log', label='Close', display_label='Close',
                 action_names=['Return'], actions=['Return'])]
    state.push_event(dict(type='game_state', screen_buttons=rows, interactions=rows))
    handlers.handle_tool(ctx, 'state', {})
    return state, ctx


def test_partial_screen_id_does_not_select_the_only_button(running_bridge):
    state, ctx = _close_button(running_bridge)
    result, sent = _sent(state, ctx, 'quest')
    assert sent is None and result.get('reason') == 'target_not_visible', result


def test_full_screen_id_still_selects(running_bridge):
    state, ctx = _close_button(running_bridge)
    result, sent = _sent(state, ctx, 'quest_log:Close')
    assert sent == 'quest_log:Close', result


def _menu(running_bridge, labels, ids, annotations=None):
    state, ctx = context(running_bridge)
    state.push_event(dict(type='context', context='in_game'))
    items = [dict(label=label, annotation=note) if note else dict(label=label)
             for label, note in zip(labels, annotations or [None] * len(labels))]
    state.set_pending_request(dict(type='choice_request', id='m', choices=list(labels),
                                   full_items=items, timeline_serial=1))
    state.push_event(dict(type='game_state', choices=list(labels), screen_buttons=[], interactions=[
        dict(id=cid, index=i, choice_index=i, source='choice', type='choice', screen='choice',
             display_label=label) for i, (cid, label) in enumerate(zip(ids, labels), 1)]))
    seen = handlers.handle_tool(ctx, 'state', {})
    return state, ctx, seen


def test_partial_choice_id_does_not_select_a_choice(running_bridge):
    state, ctx, _ = _menu(running_bridge, ['Return to camp', 'Stay'], ['quest_log:Close', 'stay-id'])
    result, sent = _sent(state, ctx, 'quest')
    assert sent is None and not result.get('ok'), result


def test_printed_annotated_choice_selects(running_bridge):
    state, ctx, seen = _menu(running_bridge, ['Go left', 'Go right'], ['left', 'right'],
                             ['friendly', None])
    assert 'Go left  (friendly)' in str(seen), seen
    result, sent = _sent(state, ctx, 'Go left  (friendly)')
    assert sent == 'left', result


def test_ambiguous_label_still_refuses(running_bridge):
    state, ctx, _ = _menu(running_bridge, ['Take a rest', 'Yes, rest'], ['a', 'b'])
    result, sent = _sent(state, ctx, 'Rest')
    assert sent is None and result.get('reason') == 'ambiguous_target', result


def _sent_args(state, ctx, target):
    result = handlers.handle_tool(ctx, 'act', dict(target=target, wait=False))
    command = state.consume_command()
    return result, (command or {}).get('args') or {}


@pytest.mark.parametrize('target', ['2: Go right', '2. Go right', '2: go right'])
def test_copied_numbered_line_selects_its_row(running_bridge, target):
    state, ctx, seen = _menu(running_bridge, ['Go left', 'Go right'], ['c1', 'c2'])
    assert '2: Go right' in str(seen), seen
    result, sent = _sent(state, ctx, target)
    assert sent == 'c2', result


@pytest.mark.parametrize('target', ['2: Go', '1: Go right'])
def test_numbered_line_matches_only_whole_and_as_printed(running_bridge, target):
    """A part of a numbered line, or a number beside another row's label,
    is no printed line; neither is any row's label, so it refuses."""
    state, ctx, _ = _menu(running_bridge, ['Go left', 'Go right'], ['c1', 'c2'])
    result, sent = _sent(state, ctx, target)
    assert sent is None and result.get('reason') == 'target_not_visible', result


@pytest.mark.parametrize('target,expected', [
    ('Go!  (bold)', 'c1'), ('Go?  (ask)', 'c2'), ('Go! (bold)', 'c1'), ('Go', None)])
def test_annotations_stay_with_their_punctuated_labels(running_bridge, target, expected):
    state, ctx, _ = _menu(running_bridge, ['Go!', 'Go?'], ['c1', 'c2'], ['bold', 'ask'])
    result, sent = _sent(state, ctx, target)
    assert sent == expected, result
    if expected is None:
        assert result.get('reason') == 'ambiguous_target', result


@pytest.mark.parametrize('target', ['Go left  (friendly)', 'friendly', 'friendly: Go left'])
def test_request_only_menu_sends_the_matched_row(running_bridge, target):
    """Before the menu is scraped the shim matches its own rows, which lack
    the note: it receives the resolved row, not the typed text."""
    state, ctx = context(running_bridge)
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(type='choice_request', id='m', choices=['Go left', 'Go right'],
                                   full_items=[dict(label='Go left', annotation='friendly'),
                                               dict(label='Go right')], timeline_serial=1))
    handlers.handle_tool(ctx, 'state', {})
    result, args = _sent_args(state, ctx, target)
    assert args.get('id') == '1' and args.get('label', 'Go left') == 'Go left', (result, args)


def _digit_label_menu(running_bridge, scraped, note=None):
    """A menu printed as "1: First" and "2: 1": a label that reads as a number."""
    state, ctx = context(running_bridge)
    state.push_event(dict(type='context', context='in_game'))
    labels = ['First', '1']
    state.set_pending_request(dict(type='choice_request', id='m', choices=list(labels),
                                   full_items=[dict(label='First'), dict(label='1', annotation=note)
                                               if note else dict(label='1')], timeline_serial=1))
    if scraped:
        # The real shim: a choice id is the enabled display index as text.
        state.push_event(dict(type='game_state', choices=list(labels), screen_buttons=[], interactions=[
            dict(id=str(i), index=i, choice_index=i, source='choice', type='choice', screen='choice',
                 display_label=label) for i, label in enumerate(labels, 1)]))
    seen = handlers.handle_tool(ctx, 'state', {})
    return state, ctx, seen


@pytest.mark.parametrize('scraped', [False, True])
@pytest.mark.parametrize('params,expected', [
    ({'target': '2: 1'}, '2'), ({'target': '2. 1'}, '2'), ({'target': '1', 'by': 'number'}, '1'),
    ({'target': '1: First'}, '1'), ({'target': '1', 'by': 'label'}, '2'),
])
def test_resolved_row_is_sent_by_identity_not_relabelled(running_bridge, scraped, params, expected):
    state, ctx, seen = _digit_label_menu(running_bridge, scraped)
    assert '2: 1' in str(seen), seen
    result = handlers.handle_tool(ctx, 'act', dict(params, wait=False))
    command = state.consume_command()
    assert ((command or {}).get('args') or {}).get('id') == expected, result


@pytest.mark.parametrize('scraped', [False, True])
@pytest.mark.parametrize('target', ['2: 1  (second value)', '2. 1 (second value)', 'second value'])
def test_annotated_numbered_line_selects_its_row(running_bridge, scraped, target):
    state, ctx, seen = _digit_label_menu(running_bridge, scraped, note='second value')
    assert '2: 1  (second value)' in str(seen), seen
    result, args = _sent_args(state, ctx, target)
    assert args.get('id') == '2', result


@pytest.mark.parametrize('scraped', [False, True])
def test_bare_digit_that_is_also_a_label_still_refuses(running_bridge, scraped):
    state, ctx, _ = _digit_label_menu(running_bridge, scraped)
    result = handlers.handle_tool(ctx, 'act', dict(target='1', wait=False))
    assert state.consume_command() is None and result.get('reason') == 'ambiguous_digit_target', result
