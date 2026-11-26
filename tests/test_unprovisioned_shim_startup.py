"""Hand-started always-on games have no authority to register with a bridge."""
import json
import os
from types import SimpleNamespace

import pytest

from test_shim_static import load_shim_functions, SHIM_PROTOCOL_VERSION


@pytest.mark.parametrize('token', [None, ''])
@pytest.mark.parametrize('disable_on_failure', [False, True])
@pytest.mark.parametrize('launch_file', [None, {'launch_id': 'broken-launch'}])
def test_unprovisioned_assignment_never_opens_a_connection(
    token, disable_on_failure, launch_file,
):
    requests, records, messages = [], [], []

    def request(*args, **kwargs):
        requests.append((args, kwargs))
        raise OSError('must not contact a bridge without a credential')

    cfg = SimpleNamespace(enabled=True, shim_token=token, _launch_file=launch_file)
    client = SimpleNamespace(
        _cfg=cfg, slot_id=None, game_id='hand-started',
        _admin_url=lambda path: 'http://127.0.0.1:8385' + path,
        _auth_headers=lambda: {},
    )
    ns = load_shim_functions('assign_slot', namespace={
        '_VNF_HAS_URLLIB': True,
        '_VNFLIGHT_SHIM_PROTOCOL_VERSION': SHIM_PROTOCOL_VERSION,
        '_vnf_os_module': os,
        '_vnf_json_module': json,
        '_vnf_urllib_request': SimpleNamespace(Request=request),
        '_vnf_log': messages.append,
        '_vnf_record_launch_registration': lambda *a, **kw: records.append((a, kw)),
    })
    assert ns['assign_slot'](client, disable_on_failure=disable_on_failure) is False
    assert requests == []
    assert client.slot_id is None
    assert cfg.enabled is (not disable_on_failure)
    assert any('credential' in message.lower() for message in messages)
    if launch_file:
        assert len(records) == 1
        assert records[0][0] == (launch_file, 'failed')
    else:
        assert records == []
