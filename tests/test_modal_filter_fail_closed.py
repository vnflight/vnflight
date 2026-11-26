"""A fault in the built-in modal filter withholds rows, never publishes them."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def runner(modal_filter, adapter_transform):
    failures = []
    stand_ins = {
        "_VNF_NATIVE_LIST_TYPE": list,
        "_VNF_CONTROL_EXCEPTIONS": (KeyboardInterrupt, SystemExit),
        "_vnf_copy_transform_data": lambda rows: [dict(row) for row in rows],
        "_vnf_valid_transform_rows": lambda rows: isinstance(rows, list),
        "_vnf_wire_row": dict,
        "_vnf_note_adapter_failure": lambda *args: failures.append(args[0]),
        "_vnf_log": lambda *args: None,
        "_vnf_text": str, "_vnf_tb_module": __import__("traceback"),
        "vnf_player": NS(debug=False),
        "_vnf_action_transform_modal_filter": modal_filter,
        "_vnf_action_transforms": [(10, modal_filter), (50, adapter_transform)],
    }
    ns = load_shim_functions("_vnf_apply_action_transforms", namespace=dict(stand_ins))
    ns.update(stand_ins)
    return ns["_vnf_apply_action_transforms"], failures


@pytest.mark.parametrize("fault", ["raises", "invalid"])
def test_modal_filter_fault_withholds_rows_and_is_not_an_adapter_failure(fault):
    def modal_filter(actions, context):
        if fault == "raises":
            raise ValueError("broken")
        return "not rows"
    apply, failures = runner(modal_filter, lambda actions, context: actions)
    rows = [dict(label="Under the modal", source="screen"), dict(label="Left", source="choice")]
    # Like the filter's own missing-snapshot fallback: only choice rows,
    # which the menu request still guards, survive.
    assert [row["label"] for row in apply(rows, {})] == ["Left"]
    assert failures == []


def test_adapter_transform_fault_still_keeps_previous_actions():
    def adapter(actions, context):
        raise ValueError("adapter bug")
    apply, failures = runner(lambda actions, context: actions, adapter)
    rows = [dict(label="Visible", source="screen")]
    assert [row["label"] for row in apply(rows, {})] == ["Visible"]
    assert failures == ["action_transform"]
