"""A menu whose labels are numbers ("5 / 3 / 1") stays fully selectable.

by="auto" (default) refuses a bare digit that is also another row's label;
by="number" reads only displayed numbers and by="label" only labels (never
a number or an id: choice ids are digit strings).
"""
import pytest

from test_presented_label_followups import context
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers


def menu(state, rid, labels):
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(type='choice_request', id=rid, choices=list(labels), timeline_serial=1))
    # The real shim: a choice id is the enabled display index as text.
    state.push_event(dict(type='game_state', choices=list(labels), screen_buttons=[],
        interactions=[dict(id=str(i), index=i, choice_index=i, source='choice', type='choice',
                           screen='', display_label=label) for i, label in enumerate(labels, 1)]))


def act(running_bridge, labels, target, by=None):
    state, ctx = context(running_bridge)
    menu(state, 'm', labels)
    handlers.handle_tool(ctx, 'state', {})
    params = {'target': target, 'wait': False}
    if by is not None:
        params['by'] = by
    result = handlers.handle_tool(ctx, 'act', params)
    command = state.consume_command()
    return result, (command or {}).get('args', {}).get('id') if command else None


@pytest.mark.parametrize('number', ['1', '2', '3'])
def test_by_number_selects_each_row_of_a_numeric_menu(running_bridge, number):
    result, sent = act(running_bridge, ['5', '3', '1'], number, by='number')
    assert sent == number, result


@pytest.mark.parametrize('label,row', [('5', '1'), ('3', '2'), ('1', '3')])
def test_by_label_selects_the_row_with_that_label_not_that_id(running_bridge, label, row):
    result, sent = act(running_bridge, ['5', '3', '1'], label, by='label')
    assert sent == row, result


def test_an_integer_target_resolves_as_its_digit_string(running_bridge):
    """act(target=1) over MCP means what act(target="1") and the CLI mean:
    the same ambiguity refusal naming both modes (one rule per frontend)."""
    result, sent = act(running_bridge, ['5', '3', '1'], 1)
    assert sent is None and result['reason'] == 'ambiguous_digit_target'
    assert '--by number' in result['error'] and '--by label' in result['error']


def test_auto_refusal_names_both_modes(running_bridge):
    result, sent = act(running_bridge, ['5', '3', '1'], '5')
    assert sent is None and result['reason'] == 'ambiguous_digit_target'
    assert '--by number' in result['error'] and '--by label' in result['error']


def test_by_number_rejects_a_label(running_bridge):
    result, sent = act(running_bridge, ['Go', 'Stay'], 'Go', by='number')
    assert sent is None and result['reason'] == 'invalid_target'


def test_invalid_mode_is_refused(running_bridge):
    result, sent = act(running_bridge, ['Go', 'Stay'], 'Go', by='index')
    assert sent is None and result['reason'] == 'invalid_argument'


def test_hash_labels_need_no_special_handling(running_bridge):
    """Labels such as "#1" are ordinary labels; nothing parses "#N" any more."""
    result, sent = act(running_bridge, ['#3', '#1', '#2'], '#1')
    assert sent == '2', result


def test_cli_passes_by_through_for_act_and_drag(monkeypatch):
    from vnflight import cli
    seen = []
    monkeypatch.setattr(cli, "_make_session", lambda *a: object())
    monkeypatch.setattr(cli, "_cli_context", lambda *a, **k: object())
    monkeypatch.setattr(cli, "handle_tool", lambda ctx, name, params: seen.append((name, dict(params))) or {"error": "stop"})
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    parser = cli.build_parser()
    cli.cmd_act(parser.parse_args(["--json", "act", "5", "--by", "label", "--no-wait"]), object())
    cli.cmd_drag(parser.parse_args(["--json", "drag", "1", "--to", "2", "--by", "number"]), object())
    assert [params.get("by") for _, params in seen] == ["label", "number"]


def run_acts(running_bridge, labels, calls):
    state, ctx = context(running_bridge)
    menu(state, 'm', labels)
    handlers.handle_tool(ctx, 'state', {})
    out = []
    for params in calls:
        result = handlers.handle_tool(ctx, 'act', dict(params, wait=False))
        command = state.consume_command()
        out.append((result, (command or {}).get('args', {}).get('id') if command else None))
    return state, ctx, out


@pytest.mark.parametrize('target', ['2', '2: 3'])
def test_by_label_never_falls_back_to_a_choice_id(running_bridge, target):
    """'2' is no row's label on 5/3/1; by=label must not mean 'row numbered 2'."""
    _, _, [(result, sent)] = run_acts(running_bridge, ['5', '3', '1'], [{'target': target, 'by': 'label'}])
    assert sent is None and not result.get('ok'), result


def test_by_label_on_a_changed_menu_is_not_an_id_match(running_bridge):
    state, ctx = context(running_bridge)
    menu(state, 'm1', ['2', '4', '6'])
    handlers.handle_tool(ctx, 'state', {})
    state.push_event(dict(type='choice_resolved', request_id='m1'))
    menu(state, 'm2', ['5', '3', '1'])
    result = handlers.handle_tool(ctx, 'act', {'target': '2', 'by': 'label', 'wait': False})
    assert state.consume_command() is None and not result.get('ok'), result


def test_changing_by_under_one_nonce_is_refused_not_deduplicated(running_bridge):
    _, _, out = run_acts(running_bridge, ['5', '3', '1'], [
        {'target': '1', 'by': 'number', 'action_nonce': 'n-by-1'},
        {'target': '1', 'by': 'label', 'action_nonce': 'n-by-1'},
    ])
    (first, first_sent), (second, second_sent) = out
    assert first_sent == '1'
    assert not second.get('deduplicated') and not second.get('ok') and second_sent is None, second


def test_by_label_receipt_does_not_claim_the_typed_digit_as_a_number(running_bridge):
    _, _, [(result, sent)] = run_acts(running_bridge, ['5', '1.', '3'], [{'target': '1', 'by': 'label'}])
    assert sent == '2' and 'presented_number' not in result, result


def menu_request_only(state, rid, labels, with_empty_game_state=False):
    """A menu known only from its choice request (no game_state interactions yet)."""
    state.push_event(dict(type='context', context='in_game'))
    state.set_pending_request(dict(type='choice_request', id=rid, choices=list(labels), timeline_serial=1))
    if with_empty_game_state:
        state.push_event(dict(type='game_state', choices=list(labels), screen_buttons=[], interactions=[]))


@pytest.mark.parametrize('empty_game_state', [False, True])
@pytest.mark.parametrize('label,row', [('5', '1'), ('3', '2'), ('1', '3')])
def test_by_label_on_a_request_only_menu_submits_the_matched_row(running_bridge, empty_game_state, label, row):
    state, ctx = context(running_bridge)
    menu_request_only(state, 'm', ['5', '3', '1'], empty_game_state)
    handlers.handle_tool(ctx, 'state', {})
    result = handlers.handle_tool(ctx, 'act', {'target': label, 'by': 'label', 'wait': False})
    command = state.consume_command()
    assert command is not None and command['args'].get('id') == row, result


@pytest.mark.parametrize("fmt", ["text", "json", "quiet", "debug"])
@pytest.mark.parametrize("by", ["auto", "number", "label"])
@pytest.mark.parametrize("tab", ["1", "1\u200b", "\u200e1", "[1]", "1."])
def test_compact_digit_tabs_are_labels_only_when_displayed(fmt, by, tab):
    from test_handlers import MockClient, _scraped_button_state

    def button(label, category):
        return dict(id="shop:" + label, label=label, screen="shop", _category=category, actions=["SetField"])

    client = MockClient()
    buttons = [button(tab, "navigation"), button("2", "navigation"),
               button("Buy", "other"), button("Leave", "other")]
    client._state = _scraped_button_state(dict(status="running", game_state=dict(screen_buttons=buttons)))
    client._game_state = client._state["game_state"]
    client._act_result = dict(ok=True, success=True, execution_applied=True)
    ctx = handlers.HandlerContext(client=client, output_format=fmt)
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", dict(target="1", by=by, wait=False))
    submissions = [value for name, value in client.calls if name == "act"]
    if by == "auto" and fmt != "quiet":
        assert submissions == [] and result.get("reason") == "ambiguous_digit_target"
        assert len(result["ambiguous_controls"]) == 2
    else:
        assert submissions == ["shop:" + tab if by == "label" else "shop:Buy"]
