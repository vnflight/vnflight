"""Completed autoskip information survives the live menu, without new actions."""
import ast
import copy
import json
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_autoskip_handover import EngineSignal, pipeline
from test_shim_static import function_node, parse_shim_python
from test_visible_action_scrape import Button, ChoiceReturn, Container
from vnflight import cli, handlers, mcp
from vnflight.client import BridgeClient
from vnflight.format import build_state_data, build_wait_data, format_event, format_state_text, format_wait_text
from vnflight.handlers import strip_internal_result_fields


def menu_pipeline(rows, *, external=False):
    p = pipeline()
    ns = p.ns
    helpers = ast.Module(body=[function_node(parse_shim_python(), name) for name in
        ('_vnf_disabled_choice_is_rendered', '_vnf_unwrap_choice_value')], type_ignores=[])
    exec(compile(helpers, '<real disabled helpers>', 'exec'), ns)
    ns['vnf_player'].allow_user_override = not external
    ns['renpy'].exports.is_sensitive = lambda action: getattr(action, 'sensitive', True)
    items = []
    for i, (kind, label) in enumerate(rows):
        action = None
        if kind != 'caption':
            action = p.action if kind == 'enabled' else ChoiceReturn(i + 1)
            action.label, action.location = label, p.action.location
            action.sensitive = kind == 'enabled'
        items.append((label, action))

    def publish(widget_kind='action', empty=False):
        buttons = [] if empty else [
            Button(label, action if widget_kind == 'action' or action.sensitive else None,
                   sensitive=action.sensitive)
            for label, action in items if action is not None]
        screen = Container(*buttons)
        screen.modal = False
        p.screens['nvl'] = screen
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        ns['_vnf_walk_screen'](screen, data)
        for button in data['buttons']:
            button['screen'] = 'nvl'
        ns['_vnf_push_game_state'](data, [], [], inventory_stats=([], {}, p.env['now']))

    client = BridgeClient('http://127.0.0.1:1')
    def get(path, **kwargs):
        if path == '/transcript':
            return 200, {'transcript': p.bridge.get_transcript()}
        assert path == '/state'
        return 200, p.bridge.get_state()
    client._get = get
    return p, items, publish, client


def completed_menu(rows, *, external=False, widget_kind='action'):
    p, items, publish, client = menu_pipeline(rows, external=external)
    live = []
    def native(native_items):
        assert native_items is items
        publish(widget_kind)
        live.append(format_state_text(build_state_data(client.state()), fmt='json'))
        assert not any(e['type'] == 'auto_skipped' for e in p.events)
        p.env['now'] = p.ns['_vnf_autoskip'].resolve_after
        p.ns['_vnf_periodic_auto_resolve']()
        p.ns['_vnf_periodic_auto_resolve']()
        assert p.ends == [0]
        return 0
    assert p.ns['_vnf_make_menu_wrapper'](native)(items) == 0
    publish(empty=True)
    return p, client, live[0]


@pytest.mark.parametrize('external', [False, True])
@pytest.mark.parametrize('widget_kind', ['action', 'none'])
def test_real_completion_reaches_wait_transcript_and_cli_after_successor_frame(
        external, widget_kind, monkeypatch, capsys):
    rows = [('caption', 'Owned prompt'), ('disabled', 'Locked: needs key'),
            ('enabled', 'Continue'), ('disabled', 'Unavailable: ğş 日本語')]
    p, client, live = completed_menu(rows, external=external, widget_kind=widget_kind)
    expected = [label for kind, label in rows if kind == 'disabled']
    assert expected[0] in json.dumps(live)
    assert not client.state()['game_state'].get('interactions')
    transcript = client.transcript()
    skipped = [e for e in transcript if e['type'] == 'auto_skipped']
    assert len(skipped) == 1
    assert skipped[0]['disabled_choices'] == expected
    assert not any(e['type'] == 'choice_request' for e in p.events)
    before = copy.deepcopy(transcript)
    data = build_wait_data(transcript)
    public = strip_internal_result_fields(format_wait_text(data, fmt='json'))
    assert public['status']['auto_skipped'] == ['Continue']
    assert public['status']['auto_skipped_details'] == [
        dict(label='Continue', disabled_choices=expected)]
    assert not public.get('pending') and not public.get('buttons')
    for rendered in [format_wait_text(data), format_event(skipped[0], colour=False)]:
        text = json.dumps(rendered, ensure_ascii=False)
        assert all(label in text for label in expected)
    # The caption is never an alternative; without narrator_menu it reaches
    # the agent as the menu's narration, not inside the auto-skip status.
    assert 'Owned prompt' not in json.dumps(format_event(skipped[0], colour=False))
    assert 'Owned prompt' not in public['status']['auto_skipped_details'][0]['disabled_choices']
    assert 'Owned prompt' in json.dumps(format_wait_text(data).get('text'), ensure_ascii=False)
    assert transcript == before
    # The transport boundary supplies the real retained events to the public
    # wait handler; both MCP and CLI must preserve their informational detail.
    from test_handlers import MockClient, MockWaitResult
    waiting = MockClient()
    waiting._state = client.state()
    waiting._game_state = waiting._state['game_state']
    waiting._wait_result = MockWaitResult(events=transcript, screen=waiting._game_state)
    result = handlers.handle_tool(handlers.HandlerContext(waiting, output_format='json'),
                                  'wait', {'format': 'json', 'timeout': 0})
    result_before = copy.deepcopy(result)
    mcp_public = json.loads(mcp._mcp_result_text('wait', {'format': 'json'}, result, 'json'))
    assert cli._emit_cli_result(NS(json=True, quiet=False), result) == 0
    cli_public = json.loads(capsys.readouterr().out)
    for rendered in (mcp_public, cli_public):
        assert rendered['stat_changes']['auto_skipped_details'] == public['status']['auto_skipped_details']
        assert not rendered.get('pending') and not rendered.get('controls')
    assert result == result_before and transcript == before
    assert not any(call[0] == 'act' for call in waiting.calls)
    # Exercise the actual history command, including its public JSON projection.
    monkeypatch.setattr(cli, '_make_session', lambda *args: client)
    for as_json in (False, True):
        args = NS(json=as_json, all=True, first=None, last=None, verbose=False,
                  quiet=False, diag=False)
        assert cli.cmd_history(args, None) == 0
        output = capsys.readouterr().out
        assert all(label in output for label in expected)
        if as_json:
            event = next(e for e in json.loads(output)['events'] if e['type'] == 'auto_skipped')
            assert event['disabled_choices'] == expected
            assert not any(key.startswith('_') for key in event)
        else:
            assert output.count('[unavailable]') == 2
    assert transcript == before


@given(st.lists(st.tuples(st.sampled_from(['caption', 'disabled']),
                         st.sampled_from(['Locked A', 'Locked B', 'ğ 日本語', 'Repeated'])),
                max_size=7), st.integers(min_value=0, max_value=7), st.booleans())
@settings(max_examples=20, deadline=None)
def test_generated_mixed_rows_preserve_information_order_and_one_enabled_binding(rows, pos, external):
    rows = list(rows)
    rows.insert(min(pos, len(rows)), ('enabled', 'Continue'))
    expected = [label for kind, label in rows if kind == 'disabled']
    p, client, _ = completed_menu(rows, external=external)
    event = next(e for e in client.transcript() if e['type'] == 'auto_skipped')
    assert event.get('disabled_choices', []) == expected
    assert ('disabled_choices' in event) == bool(expected)
    assert p.ends == [0]
    assert [e['type'] for e in p.events].count('auto_skipped') == 1
    assert not any(e['type'] == 'choice_request' for e in p.events)
    public = format_wait_text(build_wait_data([event]), fmt='json')
    assert not public.get('pending') and not public.get('buttons')
    assert public['status']['auto_skipped'] == ['Continue']
    assert public['status'].get('auto_skipped_details', []) == (
        [dict(label='Continue', disabled_choices=expected)] if expected else [])


@pytest.mark.parametrize('outcome', ['manual', 'ordinary', 'handover', 'exception', 'rollback', 'filtered'])
def test_disabled_information_cannot_bypass_completion_or_event_filter(outcome):
    p, items, publish, client = menu_pipeline([
        ('enabled', 'Continue'), ('disabled', 'Locked')])
    if outcome == 'filtered':
        p.ns['vnf_player'].auto_skip_event_filter = lambda label: False
    if outcome == 'ordinary':
        p.ns['vnf_player'].auto_skip_single_choice = False
    def native(_items):
        publish()
        if outcome == 'exception':
            raise RuntimeError('owned failure')
        if outcome == 'rollback':
            raise EngineSignal()
        if outcome == 'handover':
            p.env.update(now=12, modal=True)
            p.ns['_vnf_periodic_auto_resolve']()
            p.env['now'] = 13
            p.ns['_vnf_periodic_auto_resolve']()
            assert p.ns['_vnf_request'].request_id
            p.env['modal'] = False
        if outcome == 'filtered':
            p.env['now'] = 12
            p.ns['_vnf_periodic_auto_resolve']()
            assert p.ends == [0]
        return 0
    call = lambda: p.ns['_vnf_make_menu_wrapper'](native)(items)
    if outcome in ('exception', 'rollback'):
        with pytest.raises(RuntimeError if outcome == 'exception' else EngineSignal):
            call()
    else:
        assert call() == 0
    assert not any(e['type'] == 'auto_skipped' for e in client.transcript())
    assert not any('disabled_choices' in e for e in p.events)


def test_ordinary_completion_shapes_and_text_are_unchanged():
    p, client, _ = completed_menu([('caption', 'Prompt'), ('enabled', 'Continue')])
    event = next(e for e in client.transcript() if e['type'] == 'auto_skipped')
    assert 'disabled_choices' not in event
    assert format_event(event, colour=False) == (
        '[only option, taken automatically] Continue\n  Owned narration.')
    status = build_wait_data([event])['status']
    assert status == {'auto_skipped': ['Continue']}
    # The note is story-ordered text now, not a trailing status line.
    rendered = format_wait_text(build_wait_data([event]))
    assert rendered['text'] == '(only option, taken automatically: Continue)' and 'status' not in rendered


@pytest.mark.parametrize('invalid', [None, 'Locked', {}, [None, 3, {}, '', 'Locked']])
def test_optional_information_shape_is_defensive_and_nonmutating(invalid):
    event = dict(type='auto_skipped', label='Continue', disabled_choices=invalid)
    before = copy.deepcopy(event)
    expected = ['Locked'] if isinstance(invalid, list) else []
    text = format_event(event, colour=False)
    assert text.count('[unavailable]') == len(expected)
    status = build_wait_data([event])['status']
    assert status.get('auto_skipped_details', []) == (
        [dict(label='Continue', disabled_choices=expected)] if expected else [])
    assert event == before


def test_single_choice_autoskip_publishes_menu_caption_without_narrator_menu():
    caption = 'The bridge collapses behind you. There is no way back.'
    p, client, _live = completed_menu([('caption', caption), ('enabled', 'Continue')])
    narration = [e for e in client.transcript() if e['type'] == 'narration']
    assert [e['text'] for e in narration] == [caption]
    rendered = format_wait_text(build_wait_data(client.transcript()))
    assert rendered['text'].splitlines() == [caption, '(only option, taken automatically: Continue)']
    assert 'status' not in rendered


def test_python_display_menu_caption_is_published_even_with_narrator_menu(monkeypatch):
    # renpy.display_menu keeps value-None rows as items whatever narrator_menu says.
    import test_autoskip_disabled_information as module
    from test_autoskip_handover import pipeline as base_pipeline

    def narrated_pipeline():
        p = base_pipeline()
        p.ns['renpy'].config.narrator_menu = True
        return p
    monkeypatch.setattr(module, 'pipeline', narrated_pipeline)
    caption = 'The bridge collapses behind you.'
    p, client, _live = module.completed_menu([('caption', caption), ('enabled', 'Continue')])
    assert [e['text'] for e in client.transcript() if e['type'] == 'narration'] == [caption]


def test_caption_is_not_narrated_when_the_skip_falls_back_to_a_manual_menu():
    caption = 'The bridge collapses behind you.'
    p, items, publish, client = menu_pipeline([('caption', caption), ('enabled', 'Continue')])

    def native(native_items):
        publish()
        p.env['modal'] = True  # a modal blocks the skip past its deadline
        p.env['now'] = p.ns['_vnf_autoskip'].resolve_after
        p.ns['_vnf_periodic_auto_resolve']()
        p.env['now'] += 1.5
        p.ns['_vnf_periodic_auto_resolve']()
        p.env['modal'] = False
        publish()
        return 0
    p.ns['_vnf_make_menu_wrapper'](native)(items)
    assert not [e for e in p.events if e['type'] == 'narration']
    requests = [e for e in p.events if e['type'] == 'choice_request']
    assert requests and caption in json.dumps(requests[0])


class TimerJump(EngineSignal):
    pass


class LoadRestart(EngineSignal):
    pass


class TimerCall(EngineSignal):
    pass


class Unfreeze(BaseException):
    """8.5 raises load/rollback exceptions outside CONTROL_EXCEPTIONS."""


@pytest.mark.parametrize('signal, narrated', [(TimerJump, True), (TimerCall, True),
                                              (LoadRestart, False), (Unfreeze, False)])
def test_armed_menu_caption_follows_a_jump_but_not_a_load(signal, narrated):
    caption = 'The bridge collapses behind you. RUN!'
    p, items, publish, client = menu_pipeline([('caption', caption), ('enabled', 'Run')])
    game = getattr(p.ns['renpy'], 'game', None)
    if game is None:
        p.ns['renpy'].game = game = NS()
    game.JumpException = TimerJump
    game.CallException = TimerCall

    def native(native_items):
        publish()
        raise signal("during the pacing delay")  # a timer Jump, or a load/rollback
    with pytest.raises(signal):
        p.ns['_vnf_make_menu_wrapper'](native)(items)
    narration = [e['text'] for e in p.events if e['type'] == 'narration']
    assert narration == ([caption] if narrated else [])


def test_caption_is_narrated_once_when_a_human_picks_during_the_delay():
    # Rule B: no published request, the menu returned normally -> one narration.
    caption = 'The bridge collapses behind you. RUN!'
    p, items, publish, client = menu_pipeline([('caption', caption), ('enabled', 'Run')])

    def native(native_items):
        publish()
        return 0  # the player clicked before the skip committed
    p.ns['_vnf_make_menu_wrapper'](native)(items)
    assert [e['text'] for e in p.events if e['type'] == 'narration'] == [caption]
    assert not [e for e in p.events if e['type'] == 'choice_request']
