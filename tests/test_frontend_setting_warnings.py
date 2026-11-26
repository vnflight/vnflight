"""Frontend decoration must preserve diagnostics and unmentioned settings."""
import json

import pytest

from vnflight import cli, mcp
from test_mcp_capabilities import _capture_tool_arguments, provisioned_mcp_runtime


@pytest.mark.parametrize('structured', [False, True])
def test_retired_action_preserves_warning_and_adds_guidance_once(structured, capsys):
    original = dict(warning='The screen snapshot was incomplete.',
        text='She wrote state() in her notebook.',
        transaction=dict(action_nonce='retired', transaction_state='acceptance_unknown',
                         pending=False, reason='outcome_unconfirmed'))
    once = cli._cli_result_guidance(original)
    assert cli._cli_result_guidance(once) == once
    assert once['warning'].count(original['warning']) == 1
    assert once['warning'].count('the CLI `state` command') == 1
    assert 'wait --action-nonce' not in once['warning']
    assert once['text'] == original['text']
    assert original['warning'] == 'The screen snapshot was incomplete.'
    args = cli.build_parser().parse_args((['--json'] if structured else []) + ['state'])
    assert cli._emit_cli_result(args, once) == 3
    output = capsys.readouterr().out
    body = json.loads(output)['warning'] if structured else output
    assert original['warning'] in body
    assert 'the CLI `state` command' in body


@pytest.mark.parametrize('format', ['json', 'quiet'])
@pytest.mark.parametrize('anomalies', ['off', 'all'])
def test_empty_set_format_reads_settings_without_reset(monkeypatch, format, anomalies):
    captured = _capture_tool_arguments(monkeypatch, mcp, 'set_format', {},
        before_calls=[('set_format', dict(format=format, anomalies=anomalies))],
        return_capture=True)
    envelope = captured['result']
    assert envelope.isError is False
    if format == 'quiet':
        # Every tool follows the format: quiet reads the settings as text.
        assert envelope.content[0].text.startswith(
            'Output format: quiet. Anomaly reporting: {}.'.format(anomalies))
    else:
        result = json.loads(envelope.content[0].text)
        assert result['format'] == format
        assert result['anomalies'] == anomalies
        assert result['ok'] is True
    assert 'name' not in captured  # Configuration queries never reach a game.
