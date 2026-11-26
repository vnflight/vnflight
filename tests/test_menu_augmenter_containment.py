"""A menu adapter either publishes a coherent edit or leaves its input intact."""
import copy
import traceback
from types import SimpleNamespace

import pytest

from test_shim_static import load_shim_functions


def pipeline(*functions):
    logs = []
    ns = load_shim_functions("_vnf_is_mapping", "_vnf_is_list", "_vnf_is_sequence",
        "_vnf_apply_menu_augmenters", namespace=dict(
            _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_SET_TYPE=set,
            _vnf_menu_augmenters=list(enumerate(functions)), _VNF_CONTROL_EXCEPTIONS=(),
            _vnf_text=str, _vnf_log=logs.append, _vnf_tb_module=traceback,
            basestring=str, vnf_player=SimpleNamespace(debug=False)))
    return ns["_vnf_apply_menu_augmenters"], logs


def context():
    return dict(raw_ast_items=[dict(label="Ask", ast_index=0)], display_ast_items=[],
        items=[("Ask", "ask"), ("Leave", "leave")],
        choices=[dict(label="Ask", index=1), dict(label="Leave", index=2)],
        value_map={1: "ask", 2: "leave"}, next_idx=3,
        pre_sets={}, pre_resolve_steps={}, shared={"tags": {"before"}})


@pytest.mark.parametrize("fault", ["list", "missing", "label", "duplicate", "unmapped",
                                  "next", "presets", "steps", "raise", "none"])
def test_bad_output_and_partial_edits_cannot_corrupt_the_prior_menu(fault):
    original = context()
    before = copy.deepcopy(original)
    def broken(ctx):
        ctx["choices"][0]["label"] = "Wrong label"
        ctx["pre_sets"][1] = [("attitude", "force")]
        ctx["shared"]["tags"].add("broken")
        if fault == "list":
            return ctx["choices"]
        if fault == "missing":
            del ctx["next_idx"]
        elif fault == "label":
            del ctx["choices"][0]["label"]
        elif fault == "duplicate":
            ctx["choices"][1]["index"] = 1
        elif fault == "unmapped":
            ctx["choices"][0]["index"] = 4
        elif fault == "next":
            ctx["next_idx"] = 1
        elif fault == "presets":
            ctx["pre_sets"][1] = ["not a pair"]
        elif fault == "steps":
            ctx["pre_resolve_steps"][1] = [None]
        elif fault == "raise":
            raise ValueError("owned adapter failure")
        elif fault == "none":
            return None
        return ctx
    apply, logs = pipeline(broken)
    result = apply(original)
    assert original == before
    if fault == "none":
        # None commits observer facts only; row/setup edits still need an
        # explicitly returned, valid menu context.
        before["shared"]["tags"].add("broken")
    assert result == before
    assert bool(logs) == (fault != "none")


def test_successful_edit_keeps_native_values_and_survives_a_later_fault():
    original = context()
    action = object()
    original["items"][0] = ("Ask", action)
    original["value_map"][1] = action
    def good(ctx):
        ctx["choices"][0]["label"] = "Ask politely"
        ctx["shared"]["tags"].add("good")
        ctx["pre_sets"][1] = [("attitude", "polite")]
        return ctx
    def broken(ctx):
        ctx["pre_sets"][1][0] = ("attitude", "force")
        ctx["shared"]["tags"].add("bad")
        ctx["choices"][0]["_choice_policy"]["selectable_by"] = "adapter"
        raise RuntimeError("owned failure")
    original["choices"][0]["_choice_policy"] = dict(selectable_by="widget")
    apply, logs = pipeline(good, broken)
    result = apply(original)
    assert result["choices"][0]["label"] == "Ask politely"
    assert result["choices"][0]["_choice_policy"] == dict(selectable_by="widget")
    assert result["shared"]["tags"] == {"before", "good"}
    assert result["pre_sets"] == {1: [("attitude", "polite")]}
    assert result["value_map"][1] is action and result["items"][0] is original["items"][0]
    assert original["choices"][0]["label"] == "Ask" and original["pre_sets"] == {}
    assert logs


def test_engine_control_transfer_propagates_without_committing_partial_edits():
    class Transfer(Exception):
        pass
    def jump(ctx):
        ctx["pre_sets"][1] = [("attitude", "force")]
        raise Transfer()
    apply, _ = pipeline(jump)
    apply.__globals__["_VNF_CONTROL_EXCEPTIONS"] = (Transfer,)
    original = context()
    with pytest.raises(Transfer):
        apply(original)
    assert original["pre_sets"] == {}
