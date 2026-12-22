"""In-process handler, CLI, and slot fakes for unit specifications (no sockets)."""
import argparse
import contextlib
import io
import urllib.parse

from transcript_fakes import Fake, ProbeClient


class SlotProbeClient(ProbeClient):
    """/transaction reads skip the slot-credential gate."""

    def _get(self, path, params=None, timeout=5.0):
        url = self._url(path)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return self._request("GET", url, timeout=timeout)


class FakeClient:
    """A handler-level client returning canned state and command results."""
    bridge_url = "http://127.0.0.1:59999"
    slot_prefix = "/s1"
    cursor = 0
    last_http_status = None
    last_http_error = None
    presented_decision = None
    last_shown_decision = None
    last_request_id = None
    last_choices = None
    last_actionable_snapshot = None

    def __init__(self, state=None, command_result=None, rewind_landing=None):
        self._state = state or {}
        self.state_error = None
        self._command_result = command_result
        self._rewind_landing = {"abandoned": True} if rewind_landing is None else rewind_landing
        self.commands = []
        self._prefetched_events = []
        self._active_action_nonces = set()

    def rewind_landing(self, nonce, *a, **k):
        result = self._rewind_landing
        return result(nonce) if callable(result) else (dict(result) if isinstance(result, dict) else result)

    def state(self, *a, **k):
        return self._state

    def is_up(self, *a, **k):
        return True

    def get_screen(self, *a, **k):
        return None

    def screenshot(self, *a, **k):
        return None

    def command(self, name, **kw):
        self.commands.append((name, kw))
        result = self._command_result
        return result(name, kw) if callable(result) else dict(result or {})

    def transcript(self, last=20):
        return []


def run_cli(monkeypatch, fn, client, **argv):
    from vnflight import cli
    args = argparse.Namespace(json=False, quiet=False, diag=False, verbose=False,
                              games_dir=None, no_stats=False)
    for key, value in argv.items():
        setattr(args, key, value)
    monkeypatch.setattr(cli, "_make_session", lambda args, client_state: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a, **k: None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(args, None)
    return rc, out.getvalue()
