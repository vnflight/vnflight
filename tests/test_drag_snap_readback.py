"""A drag receipt never calls the drop point final while the game snaps the piece away."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight.shim_schema import drag_result_error


def readback(source):
    stand_ins = dict(
        _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_DICT_TYPE=dict, _vnf_text=str,
        _vnf_drag_scope_current=lambda operation: True,
        _vnf_drag_live=lambda locator, geometry=False, rendered=False: ({}, None),
        _vnf_binding_instance_dict=lambda widget: None)
    ns = load_shim_functions("_vnf_drag_readback", "_vnf_slider_number", namespace=dict(stand_ins))
    ns.update({key: value for key, value in stand_ins.items()})
    operation = dict(callback_status="complete", callbacks=[], source_control_id="input:gem",
                     target_control_id="input:slot", initial_position=[100, 100], source=source,
                     source_locator=object())
    return ns["_vnf_drag_readback"](operation)


@pytest.mark.parametrize("pending", [dict(target_at_delay=0.3), dict(snapping=True),
                                     dict(target_x=100, target_y=100)])
def test_snapping_piece_has_no_final_position(pending):
    source = NS(x=500, y=300, target_x=None, target_y=None, target_at_delay=0, snapping=False)
    vars(source).update(pending)
    result = readback(source)
    assert result["readback_status"] == "unavailable" and "final_position" not in result
    assert result["readback_reason"] == "drag_snap_in_progress"
    assert drag_result_error(result, readback=True) is None


def test_settled_piece_reports_its_final_position():
    result = readback(NS(x=500, y=300, target_x=500, target_y=300, target_at_delay=0, snapping=False))
    assert result["readback_status"] == "observed" and result["final_position"] == [500, 300]


def test_settled_snap_frame_clears_the_pending_reason(monkeypatch):
    """Release says 'snap in progress'; the next frame observes home: no stale reason remains."""
    from test_drag_bridge import scenario, readback as wire_readback
    from test_settlement_truth import fake_clock
    now = fake_clock(monkeypatch)
    p = scenario()
    p.admit()
    snap = wire_readback(readback_status='unavailable', readback_reason='drag_snap_in_progress')
    snap.pop('final_position')
    p.result('completed', **snap)
    now[0] += 2
    p.screen(drag_completed_nonce='one', drag_readback=wire_readback(final_position=[100, 100]))
    now[0] += 2
    record = p.game.get_action_transaction('one')
    assert record['readback_status'] == 'observed' and record['final_position'] == [100, 100]
    assert 'readback_reason' not in record


def test_result_copy_drops_fields_that_contradict_the_readback():
    from vnflight.handlers import _apply_transaction_to_output
    out = {"readback_status": "unavailable", "readback_reason": "drag_snap_in_progress"}
    _apply_transaction_to_output(out, {"action_nonce": "one", "readback_status": "observed",
                                       "final_position": [100, 100]})
    assert out["readback_status"] == "observed" and "readback_reason" not in out
    out = {"readback_status": "observed", "final_position": [500, 300]}
    _apply_transaction_to_output(out, {"action_nonce": "one", "readback_status": "unavailable",
                                       "readback_reason": "drag_owner_unavailable"})
    assert "final_position" not in out
