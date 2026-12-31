"""A stolen private port may be retried only after the owned child is reaped."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from vnflight import session_runtime
from vnflight.credentials import CredentialError
from vnflight.process_ownership import terminate_owned_process


def test_real_private_bridge_retries_a_port_taken_by_an_unrelated_listener(tmp_path, monkeypatch):
    posts, ports, children = [], [], []
    class OtherService(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            self.send_response(404); self.end_headers()
        def do_POST(self):
            posts.append(self.path)
            self.send_response(403); self.end_headers()
    other = ThreadingHTTPServer(('127.0.0.1', 0), OtherService)
    worker = threading.Thread(target=other.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setenv('VNFLIGHT_DATA_DIR', str(tmp_path / 'data'))
    original = session_runtime.start_session_bridge
    def start(url, *args, **kwargs):
        ports.append(url)
        return original(url, *args, **kwargs)
    monkeypatch.setattr(session_runtime, 'start_session_bridge', start)
    popen = session_runtime.subprocess.Popen
    def spawn(*args, **kwargs):
        # A retry cannot leave the first incarnation running.
        assert all(child.poll() is not None for child in children)
        child = popen(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(session_runtime.subprocess, 'Popen', spawn)
    runtime = record = None
    try:
        runtime, owner, process, record = session_runtime.create_private_runtime(other.server_port)
        assert len(ports) == 2 and ports[0] != ports[1]
        assert runtime.binding.bridge_url == ports[1]
        assert owner._request('GET', ports[1] + '/status')[0] == 200
        assert worker.is_alive() and not posts
    finally:
        if record is not None:
            assert terminate_owned_process(record)
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.wait(30)
        if runtime is not None:
            session_runtime.cleanup_private_runtime(runtime, record)
        other.shutdown(); other.server_close(); worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize('kind,verified,attempts', [
    ('collision', True, 3), ('collision', False, 1), ('permanent', True, 1)])
def test_retries_are_bounded_and_require_verified_teardown(tmp_path, monkeypatch, kind, verified, attempts):
    monkeypatch.setenv('VNFLIGHT_DATA_DIR', str(tmp_path / 'data'))
    starts = []
    error = (session_runtime._PrivateBridgeStartupRetry('owned startup failed')
             if kind == 'collision' else CredentialError('permanent failure'))
    error.cleanup_verified = verified
    def start(url, *args, **kwargs):
        starts.append(url)
        raise error
    monkeypatch.setattr(session_runtime, 'start_session_bridge', start)
    with pytest.raises(CredentialError) as raised:
        session_runtime.create_private_runtime(1)
    assert raised.value is error
    assert len(starts) == attempts
