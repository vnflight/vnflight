"""A provisioned agent may use only its own typed session envelope."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from session_fixtures import agent_sessions
from vnflight.credentials import CredentialError, new_session, update_session
from vnflight.session_runtime import open_session


def test_agent_cannot_override_its_provisioned_envelope(agent_sessions):
    a, b = agent_sessions
    with pytest.raises(CredentialError, match="provisioned"):
        open_session(session_file=b.runtime.path, environment=a.environment)
    assert a.runtime.client().credential.binding != b.runtime.client().credential.binding


def test_public_cli_cannot_stop_another_envelope(agent_sessions):
    a, b = agent_sessions
    env = dict(os.environ, **a.environment)
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1] / 'src')
    result = subprocess.run([sys.executable, '-m', 'vnflight.cli', '--session-file',
        str(b.runtime.path), '--json', 'stop', 'b'], env=env, capture_output=True,
        text=True, encoding='utf-8', timeout=20)
    assert result.returncode != 0 and 'provisioned envelope' in result.stdout + result.stderr
    identity, _ = b.runtime.selected()
    code, status = b.runtime.reservation_status(identity)
    assert code == 200 and status['state'] == 'claimed'


def test_explicit_agent_path_is_not_provisioning(agent_sessions):
    a, _ = agent_sessions
    environment = dict(a.environment)
    environment.pop('VNFLIGHT_SESSION_ENVELOPE')
    with pytest.raises(CredentialError, match="provision"):
        open_session(session_file=a.runtime.path, environment=environment)


def test_operator_document_cannot_be_presented_as_agent_envelope(agent_sessions, tmp_path):
    a, _ = agent_sessions
    path = tmp_path / 'operator' / 'session.json'
    update_session(path, lambda doc: None, initial=new_session(a.runtime.binding))
    environment = dict(a.environment, VNFLIGHT_SESSION_ENVELOPE=str(path))
    with pytest.raises(CredentialError, match="principal"):
        open_session(environment=environment)


def test_agent_accepts_same_provisioned_path_spelling(agent_sessions):
    a, _ = agent_sessions
    path = a.runtime.path.parent / '.' / a.runtime.path.name
    selected = open_session(session_file=path, environment=a.environment)
    assert selected.client().credential.binding == a.runtime.client().credential.binding


def test_runtime_rechecks_principal_after_document_replacement(agent_sessions):
    a, _ = agent_sessions
    document = json.loads(a.runtime.path.read_text(encoding='utf-8'))
    document['principal'] = 'operator'
    a.runtime.path.write_text(json.dumps(document), encoding='utf-8')
    with pytest.raises(CredentialError):
        a.runtime.client()


def test_mutation_cannot_relabel_session_principal(tmp_path):
    path = tmp_path / 'session.json'
    from vnflight.credentials import CredentialBinding, load_session
    update_session(path, lambda doc: None,
                   initial=new_session(CredentialBinding('http://127.0.0.1:8385', 'test')))
    before = path.read_bytes()
    with pytest.raises(CredentialError):
        update_session(path, lambda doc: doc.update(principal='agent'))
    assert path.read_bytes() == before
    assert load_session(path)['principal'] == 'operator'
