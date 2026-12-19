import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st
from vnflight import cli
from vnflight.handlers import handle_command, HandlerContext
from vnflight.save_names import _save_slot_from_display_name


UNKNOWN = dict(success=False, acceptance_unknown=True, command_nonce='same-nonce',
               error='Not confirmed; retry with command_nonce.')


def args_for(command='replay', *values):
    return cli.build_parser().parse_args(['--bridge', 'http://127.0.0.1:7777',
        '--slot', '2', '--session-file', 'C:/owned credentials/session.json', 'cmd', command, *values])


def test_explicit_quotes_preserve_text_in_generic_arguments():
    assert cli._parse_cmd_args(['name="true"', "slot='12'", 'x="null"', 'overwrite=true']) == {
        'name': 'true', 'slot': '12', 'x': 'null', 'overwrite': True}


@pytest.mark.parametrize('raw', [[], ['name=Before Boss', 'overwrite=true'],
    ['name="true"', 'slot="12"'],
    ['name=O\'Brien $x `tick` $(throw 1); text'], ['slot=1-3'],
    ['name=Rowan\u2019s camp \u2018\u201a\u201b; $(throw 1)'],
    ['changes={"item":"A B","value":false}'],
    ['changes=' + json.dumps({'path': 'C:\\owned\\', 'quoted': 'a"b'})]])
def test_advice_survives_actual_shell_and_preserves_cli_payload(tmp_path, monkeypatch, raw):
    script = tmp_path / 'owned argv recorder.py'
    script.write_text('import json,sys; print(json.dumps(sys.argv[1:]))')
    monkeypatch.setattr(sys, 'argv', [str(script)])
    args = args_for('save' if any(r.startswith('name=') for r in raw) else 'replay', *raw)
    values = cli._parse_cmd_args(raw, command=args.command_name)
    result = cli._cli_command_retry_guidance(args, NS(bridge_url=args.bridge, slot_prefix='/2',
        session_runtime=NS(path=args.session_file)),
                                            UNKNOWN, args.command_name, values, raw_args=raw)
    if os.name == 'nt':
        execution = ['powershell', '-NoProfile', '-NonInteractive', '-Command', result['retry_command']]
    else:
        execution = ['sh', '-c', result['retry_command']]
    proc = subprocess.run(execution, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    actual = json.loads(proc.stdout)
    parsed = cli.build_parser().parse_args(actual)
    assert parsed.bridge == args.bridge and parsed.target_slot == '2'
    assert parsed.session_file == str(Path(args.session_file).resolve())
    assert parsed.command_nonce == 'same-nonce'
    assert cli._parse_cmd_args(parsed.command_args, command=parsed.command_name) == values


@given(st.dictionaries(st.sampled_from(['slot', 'name', 'overwrite']),
                      st.one_of(st.none(), st.booleans(), st.integers(-5, 5),
                                st.text(alphabet='ab01 \'"$`;', max_size=20)), max_size=3))
@settings(max_examples=60, deadline=None)
def test_advice_never_offers_coerced_dedicated_payload(values):
    args = args_for()
    with patch.object(sys, 'argv', [cli.__file__]):
        result = cli._cli_command_retry_guidance(args, NS(session_runtime=NS(path=args.session_file)), UNKNOWN, 'save', values)
    tokens = [key + '=' + (value if isinstance(value, str) else json.dumps(value))
              for key, value in values.items()]
    representable = json.dumps(cli._parse_cmd_args(tokens, command='save'), sort_keys=True) == json.dumps(values, sort_keys=True)
    assert ('retry_command' in result) is representable
    assert result['acceptance_unknown'] and not result['success']


@pytest.mark.parametrize('slot,representable', [('3', True), ('null', True), (None, False), (3, False)])
def test_dedicated_slot_retry_requires_the_same_text_value(monkeypatch, slot, representable):
    monkeypatch.setattr(sys, 'argv', [cli.__file__])
    args = args_for('save')
    result = cli._cli_command_retry_guidance(args, NS(session_runtime=NS(path=args.session_file)),
        UNKNOWN, 'save', {'slot': slot})
    assert ('retry_command' in result) is representable


@pytest.mark.parametrize('exit_code', [0, 1, 37])
def test_retry_preserves_child_exit_status_with_explicit_shell_propagation(tmp_path, monkeypatch, exit_code):
    script = tmp_path / 'owned retry result.py'
    script.write_text('import sys; sys.exit({})'.format(exit_code))
    monkeypatch.setattr(sys, 'argv', [str(script)])
    args = args_for()
    result = cli._cli_command_retry_guidance(args,
        NS(session_runtime=NS(path=args.session_file)), UNKNOWN, 'replay', {})
    command = (['powershell', '-NoProfile', '-NonInteractive', '-Command',
                result['retry_command'] + '; exit $LASTEXITCODE']
               if os.name == 'nt' else ['sh', '-c', result['retry_command']])
    proc = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert proc.returncode == exit_code, proc.stderr


@pytest.mark.parametrize('result', [dict(success=True, command_nonce='known'),
    dict(success=False, command_nonce='refused'), dict(UNKNOWN, action_nonce='act'),
    dict(UNKNOWN, command_nonce=None)])
def test_no_retry_for_confirmed_refused_or_act_outcomes(result):
    assert cli._cli_command_retry_guidance(args_for(), NS(), result, 'save', {}) == result


def test_applied_load_pending_presentation_has_an_executable_resume(monkeypatch):
    monkeypatch.setattr(sys, 'argv', [cli.__file__])
    args = args_for('load')
    pending = dict(success=False, acceptance_unknown=False, command_nonce='load-once',
                   pending=True, presentation_ready=False, restore_id='restore-once')
    result = cli._cli_command_retry_guidance(args,
        NS(session_runtime=NS(path=args.session_file)), pending, 'load', {'slot': 'checkpoint'})
    assert 'cmd' in result['retry_command'] and 'load' in result['retry_command']
    assert '--command-nonce' in result['retry_command'] and 'load-once' in result['retry_command']
    assert result['restore_id'] == 'restore-once'


@pytest.mark.parametrize('command,values,expected', [
    ('save', {'name': 'Before Boss', 'overwrite': True},
     {'slot': _save_slot_from_display_name('Before Boss'), 'name': 'Before Boss', 'name_derived': True, 'overwrite': True}),
    ('load', {'slot': 'named-before-boss'}, {'slot': 'named-before-boss'}),
    ('replay', {}, {}), ('rewind', {}, {})])
def test_retry_goes_through_existing_parser_and_public_handler(command, values, expected, monkeypatch):
    calls = []
    ctx = HandlerContext(NS(command=lambda cmd_name, **kw: calls.append((cmd_name, kw)) or dict(UNKNOWN)))
    monkeypatch.setattr(cli, '_make_session', lambda *a: NS())
    monkeypatch.setattr(cli, '_cli_context', lambda *a: ctx)
    monkeypatch.setattr(cli, '_save_session', lambda *a: None)
    monkeypatch.setattr(cli, '_emit_cli_result', lambda *a, **kw: 1)
    monkeypatch.setattr(cli, 'handle_tool', lambda context, tool, params: handle_command(context, params))
    tokens = [key + '=' + (value if isinstance(value, str) else json.dumps(value))
              for key, value in values.items()]
    args = cli.build_parser().parse_args(['cmd', command, *tokens, '--command-nonce', 'same-nonce'])
    assert cli.cmd_cmd(args, None) == 1
    assert calls == [(command, dict(expected, _nonce='same-nonce'))]


def test_missing_runtime_withholds_retry_even_with_explicit_session_argument():
    result = cli._cli_command_retry_guidance(args_for(), NS(),
        dict(UNKNOWN, retry_command='stale unsafe advice', retry_shell='old'), 'replay', {})
    assert 'retry_command' not in result and 'retry_shell' not in result
    assert 'no bound session file' in result['retry_guidance']


def test_missing_entrypoint_withholds_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'argv', [str(tmp_path / 'removed.py')])
    result = cli._cli_command_retry_guidance(args_for(),
        NS(session_runtime=NS(path=tmp_path / 'session.json')), UNKNOWN, 'replay', {})
    assert 'retry_command' not in result
    assert 'entrypoint' in result['retry_guidance']


@pytest.mark.parametrize('entry_mode', ['source_module', 'single_file'])
@pytest.mark.parametrize('selection', ['default', 'environment', 'explicit_relative'])
def test_real_entrypoint_pins_old_session_and_refuses_new_bridge_without_post(
        entry_mode, selection, tmp_path, monkeypatch):
    """Run actual CLI parsing/session admission against an owned status server.

    No command endpoint is implemented: a changed bridge must be refused first.
    The original session was already resolved; defaults/environment can change
    before the pasted command runs from another cwd.
    """
    from vnflight.credentials import CredentialBinding, new_session
    from vnflight.session_runtime import SessionRuntime
    requests = []
    class Status(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            requests.append(('GET', self.path))
            body = json.dumps(dict(credential_model=1, bridge_launch_id='replacement-bridge')).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            requests.append(('POST', self.path))
            self.send_error(500, 'No POST is allowed in this test')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Status)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        url = 'http://127.0.0.1:' + str(server.server_port)
        session_file = tmp_path / 'original session.json'
        document = new_session(CredentialBinding(url, 'original-bridge'))
        session_file.write_text(json.dumps(document))
        runtime = SessionRuntime(session_file, document, 'operator', NS(), tmp_path)
        original_cwd = tmp_path / 'original cwd'
        paste_cwd = tmp_path / 'different cwd'
        original_cwd.mkdir()
        paste_cwd.mkdir()
        monkeypatch.chdir(original_cwd)
        entry = (Path(cli.__file__).resolve() if entry_mode == 'source_module'
                 else Path(__file__).resolve().parents[1] / 'dist/vnflight.py')
        monkeypatch.setattr(sys, 'argv', [str(entry)])
        args = cli.build_parser().parse_args(['--bridge', url, '--slot', '2', 'cmd', 'replay'])
        if selection == 'explicit_relative':
            args.session_file = '../original session.json'
        elif selection == 'environment':
            monkeypatch.setenv('VNFLIGHT_SESSION_ENVELOPE', str(session_file))
        # A relative role-file path must remain absolute after changing cwd.
        args.slot_token_file = 'capability.json'
        result = cli._cli_command_retry_guidance(args,
            NS(bridge_url=url, slot_prefix='/2', session_runtime=runtime), UNKNOWN, 'replay', {})
        assert str(session_file.resolve()) in result['retry_command']
        assert str((original_cwd / 'capability.json').resolve()) in result['retry_command']
        environment = {k: v for k, v in os.environ.items()
                       if not k.startswith('VNFLIGHT_') and k != 'PYTHONPATH'}
        environment['VNFLIGHT_DATA_DIR'] = str(tmp_path / 'private data')
        # The resolved path must win even over a changed ambient envelope.
        environment['VNFLIGHT_SESSION_ENVELOPE'] = str(tmp_path / 'wrong ambient.json')
        if os.name == 'nt':
            command = ['powershell', '-NoProfile', '-NonInteractive', '-Command',
                       result['retry_command'] + '; exit $LASTEXITCODE']
        else:
            command = ['sh', '-c', result['retry_command']]
        proc = subprocess.run(command, cwd=paste_cwd, env=environment,
                              capture_output=True, text=True, timeout=20)
        output = proc.stdout + proc.stderr
        assert 'Bridge instance changed' in output, output
        assert 'ImportError' not in output
        assert proc.returncode != 0, output
        assert requests and all(method == 'GET' for method, _ in requests)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell session contract')
@pytest.mark.parametrize('exit_code', [0, 1, 37])
def test_powershell_retry_preserves_status_and_runs_next_input_command(tmp_path, monkeypatch, exit_code):
    # A stdin command stream models a persistent shell receiving another command
    # after the pasted retry, instead of hiding `exit` in a one-shot invocation.
    script = tmp_path / "owned retry's $ recorder.py"
    script.write_text('import json,sys; print(json.dumps(sys.argv[1:])); sys.exit({})'.format(exit_code))
    monkeypatch.setattr(sys, 'argv', [str(script)])
    raw = ['name=O\'Brien $x `tick` $(throw 1); text', 'changes={"quoted":"a\\\"b"}']
    args = args_for('replay', *raw)
    result = cli._cli_command_retry_guidance(args, NS(session_runtime=NS(path=args.session_file)),
        UNKNOWN, 'replay', cli._parse_cmd_args(raw), raw_args=raw)
    stream = ('$global:LASTEXITCODE = 99\n' + result['retry_command']
              + "\nWrite-Output ('CONTINUED=' + $LASTEXITCODE)\n")
    proc = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', '-'],
                          input=stream, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr  # EOF closes only our owned test shell.
    lines = proc.stdout.strip().splitlines()
    assert lines[-1] == 'CONTINUED=' + str(exit_code), proc.stdout + proc.stderr
    parsed = cli.build_parser().parse_args(json.loads(lines[0]))
    assert parsed.command_nonce == 'same-nonce'
    assert cli._parse_cmd_args(parsed.command_args) == cli._parse_cmd_args(raw)
    assert '$LASTEXITCODE' in result['retry_guidance']
    assert 'explicitly exit' in result['retry_guidance']


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell -File propagation contract')
@pytest.mark.parametrize('explicit_exit', [False, True])
@pytest.mark.parametrize('exit_code', [0, 1, 37])
def test_powershell_file_caller_owns_process_exit_propagation(tmp_path, monkeypatch, explicit_exit, exit_code):
    child = tmp_path / 'owned child result.py'
    child.write_text('import sys; sys.exit({})'.format(exit_code))
    monkeypatch.setattr(sys, 'argv', [str(child)])
    args = args_for()
    result = cli._cli_command_retry_guidance(args, NS(session_runtime=NS(path=args.session_file)),
                                            UNKNOWN, 'replay', {})
    script = tmp_path / 'owned caller.ps1'
    body = result['retry_command'] + "\nWrite-Output ('CONTINUED=' + $LASTEXITCODE)\n"
    if explicit_exit:
        body += 'exit $LASTEXITCODE\n'
    script.write_text(body)
    proc = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-File', str(script)],
                          capture_output=True, text=True, timeout=15)
    assert proc.stdout.strip() == 'CONTINUED=' + str(exit_code), proc.stderr
    # Merely preserving LASTEXITCODE does not determine powershell.exe -File's
    # process code. The script must explicitly propagate it when that is wanted.
    assert proc.returncode == (exit_code if explicit_exit else 0), proc.stderr


@pytest.mark.parametrize('command', ['save', 'load'])
@pytest.mark.parametrize('raw', ['2024', 'true', 'null', '1.5'])
def test_save_and_load_names_stay_text(monkeypatch, command, raw):
    assert cli._parse_cmd_args(['name=' + raw], command=command) == {'name': raw}
    # A dedicated load by that name gets the same-nonce retry command.
    monkeypatch.setattr(sys, 'argv', [cli.__file__])
    args = args_for(command)
    result = cli._cli_command_retry_guidance(args, NS(session_runtime=NS(path=args.session_file)),
        UNKNOWN, command, {'name': raw})
    assert 'retry_command' in result, result.get('retry_guidance')
