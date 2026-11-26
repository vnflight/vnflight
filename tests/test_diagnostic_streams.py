"""Diagnostic output must not share the default structured-result stream."""
import io
import sys

import pytest

from vnflight import diagnostics


class FalseyStream(io.StringIO):
    def __bool__(self):
        return False


@pytest.mark.parametrize('destination', [
    'plain', 'default', 'none', 'stdout', 'stderr', 'custom', 'falsey_custom',
])
def test_diagnostic_worker_preserves_explicit_streams(destination, capsys):
    custom = FalseyStream() if destination == 'falsey_custom' else io.StringIO()
    streams = {'none': None, 'stdout': sys.stdout, 'stderr': sys.stderr,
               'custom': custom, 'falsey_custom': custom}
    message = 'Diagnostic alongside structured output'
    if destination == 'default':
        message = diagnostics.DiagnosticLine(message)
    elif destination != 'plain':
        message = diagnostics.DiagnosticLine(message, streams[destination])
    logger = diagnostics.DiagnosticLog()
    try:
        logger.log(message)
    finally:
        status = logger.close(timeout=2)
    assert not logger.thread.is_alive()
    assert status == {'pending': 0, 'dropped': 0}
    captured = capsys.readouterr()
    expected = str(message) + '\n'
    assert captured.out == (expected if destination == 'stdout' else '')
    assert captured.err == (expected if destination in {'plain', 'default', 'none', 'stderr'} else '')
    assert custom.getvalue() == (expected if destination in {'custom', 'falsey_custom'} else '')


def test_default_diagnostic_uses_stderr_at_write_time(monkeypatch):
    before, after, stdout = io.StringIO(), io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, 'stderr', before)
    monkeypatch.setattr(sys, 'stdout', stdout)
    logger = diagnostics.DiagnosticLog(start=False)
    logger.log(diagnostics.DiagnosticLine('Queued diagnostic'))
    monkeypatch.setattr(sys, 'stderr', after)
    logger.thread.start()
    status = logger.close(timeout=2)
    assert not logger.thread.is_alive()
    assert status == {'pending': 0, 'dropped': 0}
    assert before.getvalue() == stdout.getvalue() == ''
    assert after.getvalue() == 'Queued diagnostic\n'
