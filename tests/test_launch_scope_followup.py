"""Launch identity and recovery regressions for in-place launch scope."""
import json
import time
import pytest

from test_shim_static import _launch_file_namespace, _write_launch_json, _set_launch_env
from test_launch_execution import installation, LaunchSession
from vnflight import launch_execution as execution
from vnflight.credentials import CredentialError


@pytest.mark.parametrize('file_id', ['another-launch', 'direct-launch', None])
def test_direct_launch_ignores_shared_file_entirely(tmp_path, monkeypatch, file_id):
    _set_launch_env(monkeypatch, 'http://127.0.0.1:7777', 'env-token', 'env-slot')
    monkeypatch.setenv('VNFLIGHT_LAUNCH_ID', 'direct-launch')
    monkeypatch.setenv('VNFLIGHT_STRICT_ACTION_BINDINGS', '1')
    path = _write_launch_json(tmp_path, dict(bridge_url='http://127.0.0.1:8888',
        shim_token='wrong-token', save_slot='wrong-slot', launch_id=file_id, written_at=time.time()))
    before = path.read_bytes()
    namespace, _ = _launch_file_namespace(tmp_path)
    def forbidden():
        pytest.fail('Direct launches must not read the shared launch file')
    namespace['_vnf_read_launch_file'] = forbidden
    cfg = namespace['VNFPlayerConfig']()
    assert (cfg._launch_id, cfg.bridge_url, cfg.shim_token, cfg.save_slot) == (
        'direct-launch', 'http://127.0.0.1:7777', 'env-token', 'env-slot')
    assert cfg.strict_action_bindings and cfg._launch_file is None
    assert path.read_bytes() == before


def test_old_private_copy_record_is_not_silently_discarded(installation, tmp_path):
    plan = installation('old')
    root = tmp_path/'old'
    root.mkdir()
    marker = root/'.vnflight-storage.json'
    marker.write_text(json.dumps(dict(container=str(root), storage_roots=dict(
        plan['storage_roots'], project=str(root/'old-copy')))))
    before = marker.read_bytes()
    with pytest.raises(CredentialError, match='layout changed'):
        execution.execute_plan(plan, LaunchSession(tmp_path/'session.json','one'), 'one',
                               lambda *_:pytest.fail('Old layout launched'))
    assert marker.read_bytes() == before
    assert not execution.list_claims()
