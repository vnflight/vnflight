"""Canonical pure-shim specification for key descriptor routing, input fault budgets, character typing, refusal constructor invariants, settings domains, wire encoding, and outbox republishing."""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace as NS
import pytest
from shim_spec_helpers import WAIT_SDK, modal_engine, wait_model
from shim_spec_helpers import SHIM, function_node, load_shim_functions, parse_shim_python


# ---- Key descriptor routing, input fault budgets, character typing, and refusal constructor invariants ----

class _SncKeyButton:
    def __init__(self, *children, keysym=None):
        self.children = list(children)
        self.offsets = [(0, 0)] * len(children)
        self.start_times = [None] * len(children)
        self.first = False
        self.layer_name = None
        self.layers = None
        self.style = NS(order_reverse=False, modal=False, key_events=False)
        self.action = None
        self.keymap = {}
        self.keysym, self.alternate_keysym = keysym, None
        self.longpress_start = None
        self.locked = False

    def event(self, *_args):
        raise AssertionError("prediction called event")


def _snc_sdk_keymap(p) -> None:
    p.renpy.config.keymap.update(
        dismiss=["mouseup_1", "K_RETURN", "K_SPACE", "K_KP_ENTER"],
        button_select=["mouseup_1", "K_RETURN", "K_KP_ENTER"],
        game_menu=["K_ESCAPE", "mouseup_3"],
        skip=["K_LCTRL", "K_RCTRL"],
        stop_skipping=[],
    )
    p.pg.K_LCTRL, p.pg.K_RCTRL = 0x400000E0, 0x400000E4
    p.runtime.key_route_prelude = p.runtime.key_route_prelude[:5] + (frozenset(p.renpy.config.keymap),)


@pytest.mark.parametrize("version", ("6.99.12", "7.5.2", "8.5.2"))
@pytest.mark.parametrize(
    "binding,code,unicode",
    [
        ("K_RETURN", 13, "\r"),
        ("K_SPACE", 32, " "),
        ("K_ESCAPE", 27, "\x1b"),
        ("K_KP_ENTER", 0x40000058, ""),
        ("K_F1", 0x4000003A, ""),
        ("K_UP", 0x40000052, ""),
        ("dismiss", 13, "\r"),
        ("game_menu", 27, "\x1b"),
    ],
)
def test_snc_named_keys_and_keymap_names_are_proven_key_controls(
    version: str, binding: str, code: int, unicode: str
) -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup(version)
    _snc_sdk_keymap(p)
    event = p.event(binding)
    assert vars(event) == dict(type=p.pg.KEYDOWN, key=code, unicode=unicode, mod=0, scancode=0, repeat=0)
    assert p.match(event, binding) is True
    key = p.key(binding)
    owner = p.frame(key)
    assert p.consumer(binding) == ((key, owner), None)


@pytest.mark.parametrize("name", ["skip", "stop_skipping"])
def test_snc_skip_keys_stay_engine_owned(name: str) -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup()
    _snc_sdk_keymap(p)
    p.renpy.config.keymap[name] = ["K_RETURN"]
    p.frame(p.key("K_RETURN"))
    assert p.consumer("K_RETURN") == (None, "engine_owned_key")
    p.frame(p.key("K_LCTRL"))
    assert p.consumer("K_LCTRL") == (None, "unsupported_key_syntax")


def test_snc_keymap_name_without_plain_key_stays_informational() -> None:
    from shim_spec_helpers import key_descriptor_setup

    p = key_descriptor_setup()
    p.renpy.config.keymap["dismiss"] = ["mouseup_1", "shift_K_RETURN", "pad_a_press"]
    p.frame(p.key("dismiss"))
    assert p.event("dismiss") is None
    assert p.consumer("dismiss") == (None, "unsupported_key_syntax")


@pytest.mark.parametrize("version", ("6.99.12", "7.5.2", "8.5.2"))
def test_snc_text_and_buttons_above_key_take_enter_only_as_engine_does(version: str) -> None:
    from shim_spec_helpers import KeyRouteText, key_descriptor_setup

    p = key_descriptor_setup(version)
    _snc_sdk_keymap(p)
    for cls, alias in ((KeyRouteText, "Text"), (_SncKeyButton, "Button")):
        p.runtime.key_route_types[id(cls)] = (cls, alias, p.ns["_vnf_key_function"](cls.event))
    focused = []
    p.renpy.display.focus.get_focused = lambda: focused[0] if focused else None
    key = p.key("K_RETURN")
    text = KeyRouteText()
    text.slow = False
    quick = _SncKeyButton(KeyRouteText())
    quick.children[0].slow = False
    owner = p.frame(key, text, quick)
    assert p.consumer("K_RETURN") == ((key, owner), None)
    text.slow = True
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    text.slow = False
    focused.append(quick)
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    focused.clear()
    quick.keysym = "K_RETURN"
    assert p.consumer("K_RETURN") == (None, "unknown_key_routing")
    assert p.consumer("K_SPACE") == (None, "key_not_effective")


def test_snc_advance_on_called_screen_without_usable_control_states_guidance() -> None:
    from shim_spec_helpers import advance_called_screen_refusal

    for rows in ([], [dict(screen="quick_menu", type="nav", disabled=False)], [dict(screen="door", disabled=True)]):
        refusal = advance_called_screen_refusal(rows)
        assert refusal["reason"] == "call_screen_active"
        assert refusal["error"] == (
            "A called screen is waiting with no control to use yet; "
            "<wait()> if it may go on by itself, or <use rewind()>."
        )
    refusal = advance_called_screen_refusal([dict(screen="door", disabled=False)])
    assert refusal["error"] == "A call_screen interaction is active; <use act()> on a visible control."


@pytest.mark.parametrize("synthetic", [False, True])
def test_snc_input_preparation_fault_budget_fails_attempt_without_leaking_text(synthetic: bool) -> None:
    from shim_spec_helpers import faulting_input_attempt

    delivery = dict(accepted=True, input_nonce="n-1", text="Secret", submitted=False)
    events, request, scope, runtime, cancelled, restarts, cleared = faulting_input_attempt(delivery, synthetic)
    resolved = [e for e in events if e["type"] == "input_resolved"]
    assert len(resolved) == 1 and resolved[0]["success"] is False
    assert resolved[0]["input_nonce"] == "n-1" and "Secret" not in repr(resolved[0])
    assert request.received_action is None and request.state == "polling"
    assert cancelled == ["input-1"] and restarts and cleared
    if synthetic:
        assert runtime._vnf_synthetic_input_req is None
    else:
        assert scope.request_id is None and scope.input_delivery == {}


@pytest.mark.parametrize("written", ["callback_in_flight", "submit_started", "submitted"])
def test_snc_input_preparation_fault_never_reports_written_text_as_unapplied(written: str) -> None:
    from shim_spec_helpers import faulting_input_attempt

    delivery = {"accepted": True, "input_nonce": "n-1", written: True}
    events, _request, scope, _runtime, cancelled, _restarts, _cleared = faulting_input_attempt(delivery)
    assert events == [] and cancelled == [] and scope.request_id == "input-1"


def _snc_native_typing(widget, text: str) -> tuple[str, list[str]]:
    for char in text:
        if widget.length and len(widget.content) + 1 > widget.length:
            continue
        widget.update_text(widget.content + char, True, check_size=True)
    return widget.content, widget.changes


def _snc_shim_typing(widget, ticks: list[str]) -> tuple[str, list[str]]:
    ns = load_shim_functions(
        "_vnf_show_input_text",
        "_vnf_constrain_input_text",
        namespace={
            "_vnf_find_input_widget": lambda: widget,
            "_vnf_synthetic_input_req": None,
            "_vnf_request": NS(input_delivery={"accepted": True}),
            "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS())),
        },
    )
    ns["_vnf_input_observation_current"] = lambda: True
    for text in ticks:
        assert ns["_vnf_show_input_text"](text) is True
    return widget.content, widget.changes


@pytest.mark.parametrize("progressive", [False, True])
def test_snc_width_limited_typing_matches_native_changed_calls(progressive: bool) -> None:
    from shim_spec_helpers import _WidthInput

    target = "Maximiliailia"
    native = _snc_native_typing(_WidthInput(45), target)
    ticks = ([target[:n] for n in range(1, len(target) + 1)] + [target] * 5) if progressive else [target] * 6
    assert _snc_shim_typing(_WidthInput(45), ticks) == native
    assert len(native[1]) < len(target) and "" not in native[1]


def test_snc_rejected_wide_glyph_does_not_consume_length() -> None:
    from shim_spec_helpers import _WidthInput

    native = _snc_native_typing(_WidthInput(40, length=5), "WAbcde")
    assert native[0] == "Abcde"
    assert _snc_shim_typing(_WidthInput(40, length=5), ["WAbcde"]) == native


def test_snc_typing_keeps_default_prefix_and_replaces_other_content() -> None:
    from shim_spec_helpers import _WidthInput

    assert _snc_shim_typing(_WidthInput(200, content="Ma"), ["Max"])[1] == ["Max"]
    assert _snc_shim_typing(_WidthInput(200, content="Old"), ["Ab"])[1] == ["Ab"]
    assert _snc_shim_typing(_WidthInput(20, content="Old"), ["AWb"])[1] == ["", "A", "Ab"]


@pytest.mark.parametrize("menu_changes", [False, True])
def test_snc_resync_reads_pending_off_game_thread(menu_changes: bool) -> None:
    import threading
    from shim_spec_helpers import install_shim_resync_fixture, legacy_poll_fixture

    ns, activate, _clock, _events, *_rest = legacy_poll_fixture()
    activate("old")
    ctx = install_shim_resync_fixture(ns)
    entered, release, reads = threading.Event(), threading.Event(), []

    def slow_get(_path):
        reads.append(threading.current_thread() is threading.main_thread())
        entered.set()
        release.wait(5)
        return {"pending": None}

    ns["_vnf_client"]._get = slow_get
    pushed = []
    ns["_vnf_client"].push_event = lambda event, *_a, **_k: pushed.append(event)
    ns["_vnf_cmd_resync"]("resync", {"nonce": "slow"})
    ns["_vnf_cmd_resync"]("resync", {"nonce": "slow-retry"})
    assert entered.wait(5) and reads == [False]
    assert not [e for e in pushed if e.get("command") == "resync"]
    ns["_vnf_finish_resync_read"]()
    if menu_changes:
        ns["_vnf_runtime"].timeline_serial += 1
    release.set()
    read = ns["_vnf_runtime"].resync_read
    assert read["done"].wait(5)
    ns["_vnf_finish_resync_read"]()
    receipts = [e for e in pushed if e.get("command") == "resync"]
    assert [e["nonce"] for e in receipts] == ["slow", "slow-retry"]
    if menu_changes:
        assert all(e["success"] is False and e["reason"] == "menu_changed" for e in receipts)
        assert ctx["req_id"] == "old"
    else:
        assert all(e["success"] is True and e["new_request_id"] == "new" for e in receipts)
    assert ns["_vnf_runtime"].resync_read is None


def _snc_load_with_stubs(*names: str, **stubs):
    ns = load_shim_functions(*names, namespace=dict(stubs))
    ns.update(stubs)
    return ns


def _snc_pending_choice_reporter(attempt=None):
    published = []
    request = NS(action_nonce="n1", choice_attempt=attempt)
    ns = _snc_load_with_stubs(
        "_vnf_report_pending_choice",
        _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_request=request,
        _vnf_runtime=NS(action_binding_counts={}),
        _vnf_finish_choice_attempt=lambda _attempt, _success, error, resolution=None: error,
        _vnf_receipt=lambda command, **fields: dict(fields, type="command_result", command=command),
        _vnf_publish_command_result=lambda _nonce, event, deliver=None: published.append(event),
        _vnf_client=NS(push_event=None),
    )
    return ns["_vnf_report_pending_choice"], published


@pytest.mark.parametrize("reason", ["menu_not_current", "choice_viewport_unavailable", "timeline_superseded"])
def test_snc_deferred_choice_refusal_marks_nothing_ran(reason: str) -> None:
    from vnflight.action_outcome import action_not_executed, action_verdict

    report, published = _snc_pending_choice_reporter()
    assert report(False, "Nothing was selected.", reason=reason, refused=True)
    (receipt,) = published
    assert receipt["reason"] == reason and receipt["execution_applied"] is False
    host_view = dict(receipt, delivery="sent", transaction_state="failed")
    assert action_not_executed(host_view)
    assert action_verdict(host_view).kind == "refused"


def test_snc_deferred_choice_failure_without_refusal_mode_is_unchanged() -> None:
    report, published = _snc_pending_choice_reporter()
    report(False, "The menu ended before the requested choice was selected.")
    assert "execution_applied" not in published[0]


@pytest.mark.parametrize(
    "attempt,details,reason",
    [
        (dict(setup_applied=True), None, "setup_applied_choice_unreachable"),
        (None, dict(execution_applied=True, outcome_unconfirmed=True), "control_unavailable"),
        (dict(setup=dict(writes=[("x", True, 1, 2)], restored_cleanly=False)), None, "control_unavailable"),
        (dict(setup=dict(writes=[("x", True, 1, 2)], state="pending")), None, "control_unavailable"),
    ],
)
def test_snc_deferred_choice_refusal_keeps_setup_that_ran(attempt, details, reason: str) -> None:
    report, published = _snc_pending_choice_reporter(attempt)
    report(False, "x", reason="control_unavailable", details=details, refused=True)
    (receipt,) = published
    assert receipt["reason"] == reason
    assert receipt.get("execution_applied") is not False


def test_snc_cleanly_restored_setup_remains_refusal() -> None:
    attempt = dict(setup=dict(writes=[("x", True, 1, 2)], restored_cleanly=True))
    report, published = _snc_pending_choice_reporter(attempt)
    report(False, "x", reason="control_unavailable", refused=True)
    assert published[0]["execution_applied"] is False


def test_snc_fail_pre_resolve_passes_refusal_mode_only_when_no_step_ran() -> None:
    calls = []
    request = NS(choice_attempt={})
    for delivered, applied in ((False, None), (True, True)):
        preresolve = NS(steps=[{}], delivered=delivered, reset=lambda: None)
        ns = _snc_load_with_stubs(
            "_vnf_fail_pre_resolve",
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_preresolve=preresolve,
            _vnf_request=request,
            _VNFRequestState=NS(POLLING="polling"),
            _vnf_engine_entry=lambda _f: None,
            _vnf_release_choice_scroll=None,
            _vnf_unblock_mouse=None,
            _vnf_text=str,
            _vnf_report_pending_choice=lambda *_a, **k: calls.append(k),
        )
        ns["_vnf_fail_pre_resolve"]("viewport gone", reason="choice_viewport_unavailable", refused=True)
        assert calls[-1]["refused"] is True
        assert (calls[-1]["details"] or {}).get("execution_applied") is applied


_SNC_REFUSAL_MODES = ("_vnf_report_pending_choice", "_vnf_fail_pre_resolve", "report_execution")
_SNC_NOT_RECEIPTS = {"_vnf_count_binding_outcome"}
_SNC_REFUSAL_SOURCES = (
    "_vnf_rewind_refusal_reason",
    "_vnf_replay_refusal",
    "_vnf_skip_refusal",
    "_vnf_screen_command_refusal",
)


def _snc_story_event_type(node) -> bool:
    import ast as py_ast

    if isinstance(node, py_ast.IfExp):
        return _snc_story_event_type(node.body) and _snc_story_event_type(node.orelse)
    return isinstance(node, py_ast.Constant) and node.value != "command_result"


def test_snc_story_event_type_includes_conditional_literals() -> None:
    import ast as py_ast

    expr = py_ast.parse('f(type="choice_withdrawn" if a else "input_resolved")').body[0].value
    assert _snc_story_event_type(expr.keywords[0].value)
    mixed = py_ast.parse('f(type="choice_withdrawn" if a else "command_result")').body[0].value
    assert not _snc_story_event_type(mixed.keywords[0].value)


def test_snc_every_refused_reason_receipt_is_built_by_constructor() -> None:
    import ast as py_ast
    from shim_spec_helpers import shim_ast_owner, shim_ast_parents
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    tree = parse_shim_python()
    parents = shim_ast_parents(tree)
    offenders = []
    for node in py_ast.walk(tree):
        if not (isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Name)):
            continue
        name = node.func.id
        if name == "_vnf_refusal" or name in _SNC_NOT_RECEIPTS:
            continue
        values = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        reason = values.get("reason")
        if not (isinstance(reason, py_ast.Constant) and reason.value in refused_set):
            continue
        if _snc_story_event_type(values.get("type")):
            continue
        if name in _SNC_REFUSAL_MODES:
            mode = values.get("refused")
            if isinstance(mode, py_ast.Constant) and mode.value is True:
                continue
        if "execution_applied" in values:
            continue
        if name == "_vnf_receipt" and shim_ast_owner(node, parents) == "_vnf_cancel_unexecuted_native_actions":
            continue
        if name == "_vnf_publish_back_result":
            continue
        offenders.append((node.lineno, shim_ast_owner(node, parents), name, reason.value))
    assert offenders == []


def test_snc_no_hand_made_refusal_helpers_remain() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.FunctionDef) and node.name in ("refused", "blocked"):
            assert "execution_applied=False" in py_ast.unparse(node), node.lineno


def test_snc_refusal_modes_name_literal_reasons() -> None:
    import ast as py_ast
    from shim_spec_helpers import shim_ast_calls, shim_ast_parents
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    tree = parse_shim_python()
    parents = shim_ast_parents(tree)

    def _enclosing(node):
        while not isinstance(node, py_ast.FunctionDef):
            node = parents[node]
        return node

    for name in _SNC_REFUSAL_MODES:
        for call in shim_ast_calls(tree, name):
            values = {kw.arg: kw.value for kw in call.keywords if kw.arg}
            mode = values.get("refused")
            if isinstance(mode, py_ast.Constant) and mode.value is True:
                reason = values.get("reason")
                if isinstance(reason, py_ast.Subscript):
                    assert py_ast.unparse(reason) in ('refusal["reason"]', "refusal['reason']", "blocker[1]")
                    continue
                if isinstance(reason, py_ast.Name):
                    fn = _enclosing(call)
                    bound = [
                        n.value
                        for n in py_ast.walk(fn)
                        if isinstance(n, py_ast.Assign) and any(getattr(t, "id", None) == reason.id for t in n.targets)
                    ]
                    assert bound and all(
                        py_ast.unparse(val) == "refusal[0] if refusal else 'control_unavailable'" for val in bound
                    ), py_ast.unparse(call)
                    continue
                assert isinstance(reason, py_ast.Constant) and reason.value in refused_set, py_ast.dump(call)


@pytest.mark.parametrize("name", _SNC_REFUSAL_SOURCES)
def test_snc_rewind_replay_skip_refusal_sources_use_constructor(name: str) -> None:
    import ast as py_ast
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    fn = function_node(parse_shim_python(), name)
    forwarded = {
        target.id
        for node in py_ast.walk(fn)
        if isinstance(node, py_ast.Assign)
        for target in node.targets
        if isinstance(target, py_ast.Name)
        and any(
            isinstance(call, py_ast.Call)
            and isinstance(call.func, py_ast.Name)
            and call.func.id in _SNC_REFUSAL_SOURCES
            for call in py_ast.walk(node.value)
        )
    }
    reasons = []
    for node in py_ast.walk(fn):
        if not isinstance(node, py_ast.Return) or node.value is None:
            continue
        val = node.value
        if isinstance(val, py_ast.Constant) and val.value is None:
            continue
        if isinstance(val, py_ast.Name) and val.id in forwarded:
            continue
        assert isinstance(val, py_ast.Call) and isinstance(val.func, py_ast.Name), py_ast.unparse(node)
        if val.func.id in _SNC_REFUSAL_SOURCES:
            continue
        assert val.func.id == "_vnf_refusal", py_ast.unparse(node)
        reasons.extend(kw.value.value for kw in val.keywords if kw.arg == "reason")
    assert reasons and set(reasons) <= refused_set, set(reasons) - refused_set


def test_snc_no_refusal_tuple_with_table_reason_remains() -> None:
    import ast as py_ast
    from vnflight.shim_schema import reasons_in

    refused_set = reasons_in("refused")
    for node in py_ast.walk(parse_shim_python()):
        if (
            isinstance(node, py_ast.Return)
            and isinstance(node.value, py_ast.Tuple)
            and node.value.elts
            and isinstance(node.value.elts[0], py_ast.Constant)
        ):
            assert node.value.elts[0].value not in refused_set, py_ast.unparse(node)


def _snc_assert_refusal(result: dict[str, Any]) -> dict[str, Any]:
    from vnflight.shim_schema import reasons_in

    assert result["success"] is False and result["execution_applied"] is False
    assert result["reason"] in reasons_in("refused")
    return result


def test_snc_rewind_refusal_reaches_receipt_as_refusal() -> None:
    pushed = []
    ns = _snc_load_with_stubs(
        "_vnf_cmd_rewind",
        _vnf_client=NS(push_event=pushed.append),
        _vnf_receipt=lambda command, **fields: dict(fields, command=command),
        _vnf_rewind_refusal_reason=lambda: dict(
            success=False, reason="no_checkpoint_yet", error="No checkpoint.", execution_applied=False
        ),
    )
    ns["_vnf_cmd_rewind"]("rewind", {})
    assert _snc_assert_refusal(pushed[0])["reason"] == "no_checkpoint_yet"


def test_snc_skip_toggle_refusal_keeps_skip_fields() -> None:
    ns = _snc_load_with_stubs(
        "_vnf_cmd_skip_toggle",
        Skip=lambda: NS(get_sensitive=lambda: False),
        renpy=NS(config=NS(skipping=None, allow_skipping=False)),
        _vnf_skip_refusal=lambda _action: dict(
            success=False, reason="skipping_disabled_by_game", error="x", execution_applied=False
        ),
    )
    result = _snc_assert_refusal(ns["_vnf_cmd_skip_toggle"]("skip_toggle", {}))
    assert result["sensitive"] is False and result["skipping"] is False


def test_snc_adjust_refusals_say_nothing_ran() -> None:
    ns = load_shim_functions(
        "_vnf_cmd_adjust",
        namespace=dict(_vnf_native_pending=lambda *_kinds: True, _vnf_preresolve=NS(steps=None)),
    )
    ns["_vnf_native_pending"] = lambda *_kinds: True
    result = _snc_assert_refusal(ns["_vnf_cmd_adjust"]({"value": 3}))
    assert result["reason"] == "action_in_flight" and result["operation"] == "adjust"


def test_snc_advance_block_reason_says_nothing_ran() -> None:
    ns = load_shim_functions("_vnf_story_advance_block_reason", namespace=dict(vnf_player=NS(enabled=False)))
    assert _snc_assert_refusal(ns["_vnf_story_advance_block_reason"]())["reason"] == "vnflight_disabled"


def test_snc_timed_observed_refusal_says_nothing_ran() -> None:
    ns = _snc_load_with_stubs(
        "_vnf_cmd_timed_observed",
        _vnf_timed_scope=lambda: None,
        vnf_player=NS(timed_choices="auto", timer_start="shown"),
    )
    assert _snc_assert_refusal(ns["_vnf_cmd_timed_observed"]("timed_observed", {}))["reason"] == "timed_decision_changed"


@pytest.mark.parametrize(
    "args,reason",
    [
        ({"name": 5}, "invalid_save_arguments"),
        ({"name": None}, "invalid_save_arguments"),
        ({"slot": " "}, "invalid_save_arguments"),
    ],
)
def test_snc_save_argument_refusals_say_nothing_ran(args: dict[str, Any], reason: str) -> None:
    ns = load_shim_functions("_vnf_cmd_save")
    assert _snc_assert_refusal(ns["_vnf_cmd_save"]("save", args))["reason"] == reason


def test_snc_load_argument_refusal_says_nothing_ran() -> None:
    ns = load_shim_functions("_vnf_cmd_load")
    assert _snc_assert_refusal(ns["_vnf_cmd_load"]("load", {"slot": ""}))["reason"] == "invalid_load_arguments"


def test_snc_back_nothing_to_close_says_nothing_ran() -> None:
    pushed = []
    owner = dict(
        error_screen=False,
        confirmation_screen=False,
        overlay=None,
        modal=None,
        called_screen=None,
        game_menu=False,
        menu=False,
    )
    ns = _snc_load_with_stubs(
        "_vnf_cmd_back",
        _vnf_interaction_owner=lambda: owner,
        _vnf_client=NS(push_event=pushed.append),
        _vnf_receipt=lambda command, **fields: dict(fields, command=command),
    )
    ns["_vnf_cmd_back"]("back", {})
    result = _snc_assert_refusal(pushed[0])
    assert result["reason"] == "nothing_to_close" and result["nothing_to_close"] is True


def test_snc_stale_polled_command_refusal_says_nothing_ran() -> None:
    published = []
    ns = _snc_load_with_stubs(
        "_vnf_reject_stale_polled_command",
        _vnf_runtime=NS(command_poll_epoch=object(), native_command_pending=None),
        _vnf_command_result_cache={},
        _vnf_receipt=lambda **fields: fields,
        _vnf_publish_command_result=lambda _nonce, event: published.append(event),
    )
    assert ns["_vnf_reject_stale_polled_command"](dict(name="act", nonce="n", _vnf_poll_epoch=object()))
    assert _snc_assert_refusal(published[0])["reason"] == "timeline_superseded"


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_snc_icon_label_uses_its_alt_text(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    plain = plain_text_shim(version)["_vnf_plain_text"]
    assert plain("{image=map_icon}{alt}Map{/alt}", allow=set()) == "Map"
    assert plain("{image=coin}{alt}coins{/alt} Buy bread", allow=set()) == "coins Buy bread"
    assert plain("{image=map_icon}{alt} {/alt}", allow=set()) == "<map_icon>"
    assert plain("{image=icon} Eileen", allow=set()) == "<icon> Eileen"
    assert plain("{{image=x}{alt}Map{/alt} y", allow=set()) == "{image=x} y"
    assert plain("Got {image=coin}{alt}coins{/alt}", allow=set(), dialogue=True) == "Got <coin>"


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
def test_snc_icon_name_plate_keeps_its_alt_speaker(version: str) -> None:
    from shim_spec_helpers import plain_text_shim

    ns = plain_text_shim(version, "_vnf_alt_speaker_name")
    assert ns["_vnf_plain_text"]("{image=side_eileen_icon.png}{alt}Eileen{/alt}", allow=set()) == "Eileen"
    assert ns["_vnf_alt_speaker_name"]("{image=side_eileen_icon.png}{alt}Eileen{/alt}") == "Eileen"


def _snc_wrapped_dispatch(handler_body):
    from shim_spec_helpers import shim_command_dispatcher

    sent = []
    ns, runtime, client = shim_command_dispatcher(lambda event: sent.append(("sync", dict(event))))
    ns["_VNF_BUILTIN_COMMAND_NAMES"] = frozenset(["probe"])
    client.push_event = lambda event, **kw: (sent.append(("push", dict(event), kw)), "item")[1]
    ns["_vnf_add_command_handler"](
        "probe", lambda _name, _args: handler_body(ns["_vnf_client"]), capability="remote", causal_boundary=True
    )
    return ns, runtime, sent


def test_snc_handler_push_binds_caches_and_delivers_ordered() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    def body(client):
        client.push_event(dict(type="command_result", command="probe", success=True))
        client.push_event(dict(type="story", text="x"))

    ns, runtime, sent = _snc_wrapped_dispatch(body)
    run_dispatched_shim_command(ns, runtime, "probe", "p1")
    (kind, receipt), (story_kind, story, _kw) = sent
    assert kind == "sync" and receipt["nonce"] == "p1" and receipt["causal_boundary"] is True
    assert runtime.command_result_cache["p1"]["success"] is True
    assert story_kind == "push" and "nonce" not in story
    assert len(sent) == 2


def test_snc_handler_push_with_return_item_keeps_outbox_item() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    items = []
    ns, runtime, sent = _snc_wrapped_dispatch(
        lambda client: items.append(
            client.push_event(dict(type="command_result", command="probe", success=True), return_item=True)
        )
    )
    run_dispatched_shim_command(ns, runtime, "probe", "p2")
    assert items == ["item"]
    ((kind, receipt, kw),) = sent
    assert kind == "push" and kw == {"return_item": True} and receipt["nonce"] == "p2"
    assert runtime.command_result_cache["p2"]["nonce"] == "p2"


def test_snc_handler_sync_push_takes_same_path() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_wrapped_dispatch(
        lambda client: client.push_event_sync(dict(type="command_result", command="probe", success=True))
    )
    run_dispatched_shim_command(ns, runtime, "probe", "p3")
    ((kind, receipt),) = sent
    assert kind == "sync" and receipt["nonce"] == "p3" and "p3" in runtime.command_result_cache


def test_snc_dispatcher_push_wrapper_is_one_function() -> None:
    import ast as py_ast

    source = py_ast.unparse(parse_shim_python())
    assert "_push_event_with_command_nonce" not in source
    assert "_push_event_sync_with_command_nonce" not in source


def test_snc_cancelled_button_observation_carries_binding_validation() -> None:
    published = []
    request = NS(binding_nonce="b1", binding_validation="matched")
    runtime = NS(
        _vnf_button_observation_target=(None,) * 5 + ("b1",),
        _vnf_button_observation_start=1.0,
        _vnf_button_observation_focus_applied=True,
        action_binding_counts={"matched_executions": 1},
    )
    ns = _snc_load_with_stubs(
        "_vnf_cancel_button_observation",
        "_vnf_receipt",
        _VNF_NATIVE_DICT_TYPE=dict,
        _vnf_runtime=runtime,
        _vnf_request=request,
        _vnf_unblock_mouse=lambda: None,
        _vnf_client=NS(push_event=None),
        _vnf_publish_command_result=lambda nonce, event, deliver=None: published.append((nonce, event)),
    )
    ns["_vnf_cancel_button_observation"]("test")
    ((nonce, receipt),) = published
    assert nonce == "b1" and receipt["nonce"] == "b1"
    assert receipt["binding_validation"] == "matched"
    assert receipt["reason"] == "button_observation_cancelled"


def test_snc_only_publication_helper_calls_push_request_transport() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    callers = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.FunctionDef) and node.name != "push_request":
            for call in py_ast.walk(node):
                if (
                    isinstance(call, py_ast.Call)
                    and isinstance(call.func, py_ast.Attribute)
                    and isinstance(call.func.value, py_ast.Name)
                    and call.func.value.id == "_vnf_client"
                    and call.func.attr == "push_request"
                ):
                    callers.append(node.name)
    assert callers == ["_vnf_publish_request"]


@pytest.mark.parametrize("mode", ["missing", "raises", "unknown"])
def test_snc_choice_setup_failure_keeps_menu_and_steps(mode: str) -> None:
    events, observed = [], []

    class _Pre:
        def reset(self):
            self.steps = []
            self.step_idx = 0
            self.step_start = None
            self.step_focus = False
            self.final_target = None
            self.final_value_map = None
            self.button_only = False

    pre = _Pre()
    pre.reset()
    step = {"type": "unknown" if mode == "unknown" else "click_button", "label": "Setup", "delay": 0}
    pre.steps = [dict(step)]
    pre.final_target = 2
    pre.final_value_map = {2: "choice"}
    request = NS(action_nonce="setup-act", request_id="menu", obs_start=1.0, obs_target=2)

    def _run_fail(_action):
        raise ValueError("Setup exploded")

    ns = load_shim_functions(
        "_vnf_execute_pre_resolve_steps",
        "_vnf_match_step_button",
        "_vnf_complete_pre_resolve_sequence",
        namespace={
            "vnf_player": NS(enabled=True, pre_resolve_step_delay=0),
            "_vnf_preresolve": pre,
            "_vnf_request": request,
            "_VNFRequestState": NS(POLLING="polling"),
            "_vnf_client": NS(push_event=events.append),
            "_vnf_get_showing_screens": lambda: [("choice", object())],
            "_vnf_collect_button_actions": lambda _scr, out, _name: out.extend(
                [] if mode == "missing" else [(None, object(), "Setup", "choice")]
            ),
            "_vnf_highlight_button": lambda *_a: True,
            "_vnf_unblock_mouse": lambda: None,
            "_vnf_begin_observation": observed.append,
            "renpy": NS(run=_run_fail),
        },
    )
    ns["_vnf_runtime"]._vnf_choice_pre_resolve_steps = {2: [step]}
    for _ in range(3):
        ns["_vnf_execute_pre_resolve_steps"]()
    assert not observed and request.request_id == "menu"
    assert ns["_vnf_runtime"]._vnf_choice_pre_resolve_steps == {2: [step]}
    assert len(events) == 1 and events[0]["success"] is False and events[0]["nonce"] == "setup-act"

# ---- Shim settings domains, runtime lifetimes, wire encoding, outbox republishing, and restart handover ----

@pytest.mark.parametrize("key", ["poll_interval", "command_poll_interval"])
@pytest.mark.parametrize("value", [-1, 0, "nan", "inf", "-inf", "nonsense", 61])
def test_snc_poll_settings_refuse_before_mutation(key: str, value: Any) -> None:
    player = NS(**{key: 0.25})
    ns = load_shim_functions("_vnf_set_config_key", namespace=dict(vnf_player=player))
    with pytest.raises((ValueError, TypeError)):
        ns["_vnf_set_config_key"](key, value)
    assert getattr(player, key) == 0.25
    setattr(player, key, value)
    assert ns["_vnf_poll_interval"](key) == 0.25


def test_snc_remote_disable_is_refused_but_local_setting_remains_supported() -> None:
    ns = load_shim_functions("_vnf_validate_setting")
    with pytest.raises(ValueError, match="local-only"):
        ns["_vnf_validate_setting"]("enabled", False)
    assert ns["_vnf_validate_setting"]("enabled", False, remote=False) is False


def test_snc_mod_setting_requires_declared_domain() -> None:
    ns = load_shim_functions(
        "_vnf_register_setting", "_vnf_set_config_key", namespace=dict(vnf_player=NS(mod_toggle=True))
    )
    with pytest.raises(KeyError):
        ns["_vnf_set_config_key"]("mod_toggle", False)
    ns["_vnf_register_setting"]("mod_toggle", "bool")
    assert ns["_vnf_set_config_key"]("mod_toggle", "false") == (True, False)
    with pytest.raises(ValueError):
        ns["_vnf_set_config_key"]("mod_toggle", "perhaps")
    assert ns["_vnf_register_setting"]("poll_interval", "float", 0, 100) is False


@pytest.mark.parametrize(
    "key,value,expected",
    [("reading_cps", 0, 0.0), ("screenshot_size", None, None), ("dialogue_advance_mode", "AFM", "afm")],
)
def test_snc_documented_setting_values_remain_valid(key: str, value: Any, expected: Any) -> None:
    ns = load_shim_functions("_vnf_validate_setting")
    assert ns["_vnf_validate_setting"](key, value) == expected


def test_snc_adapter_domains_and_defaults_are_registered_together() -> None:
    ns = load_shim_functions(
        "_vnf_register_setting", namespace=dict(vnf_player=NS(echoes_of_tomorrow_toggle=True))
    )
    ns["_vnf_register_setting"]("echoes_of_tomorrow_toggle", "bool", namespace="echoes_of_tomorrow")
    assert ns["_vnf_config_defaults"]["echoes_of_tomorrow_toggle"] is True
    assert ns["_vnf_register_setting"]("mod_rate", "float", "1", "10") is False
    assert ns["_vnf_register_setting"]("mod_mode", "enum", choices="yes") is False


def test_snc_invalid_profile_and_private_queries_do_not_mutate_or_leak() -> None:
    events = []
    player = NS(reading_cps=30.0, poll_interval=0.25, debug_logs="/private/path", private_new="secret")
    ns = load_shim_functions(
        "_vnf_cmd_set",
        "_vnf_set_config_key",
        namespace=dict(vnf_player=player, _vnf_log=lambda *_a: None, _vnf_client=NS(push_event=events.append)),
    )
    ns["_vnf_cmd_set"]("set", dict(changes={"reading_cps": 60, "poll_interval": -1}))
    assert player.reading_cps == 30 and player.poll_interval == 0.25
    assert events[-1]["success"] is False and events[-1]["applied"] == []
    for key in ("debug_logs", "private_new", "unknown"):
        ns["_vnf_cmd_set"]("set", dict(key=key))
        assert events[-1]["success"] is False and "value" not in events[-1]


def test_snc_timeline_reset_forgets_observations_but_keeps_receipt_owners() -> None:
    runtime = NS(
        _vnf_last_inventory=["Sword"],
        _vnf_last_stats={"gold": 30},
        _vnf_restore={"command_nonce": "load"},
        _vnf_back_pending={"nonce": "back"},
        command_result_cache={"done": {"success": True}},
        _vnf_synthetic_input_req="old",
    )
    calls = []
    ns = load_shim_functions(
        "_vnf_reset_timeline_state",
        namespace=dict(
            _vnf_runtime=runtime,
            _vnf_clear_active_request=lambda: calls.append("request"),
            _vnf_mouse=NS(sync=lambda: None),
            _vnf_commit_pending_menu_caption=lambda: None,
            _vnf_baseline_nvl_capture_state=lambda: None,
            _vnf_reset_overlay_instance_generations=lambda: None,
            _vnf_last_scrape_text_pairs=[],
            _vnf_prompt_bodies_shown=[],
        ),
    )
    ns["_vnf_screen_input_widget"][0] = object()
    ns["_vnf_autoskip"].resolve_value = 0
    ns["_vnf_reset_timeline_state"]("load")
    assert runtime._vnf_last_inventory is None and runtime._vnf_last_stats is None
    assert runtime._vnf_synthetic_input_req is None
    assert ns["_vnf_screen_input_widget"][0] is None and ns["_vnf_autoskip"].resolve_value is None
    assert runtime._vnf_restore == {"command_nonce": "load"}
    assert runtime._vnf_back_pending == {"nonce": "back"}
    assert runtime.command_result_cache == {"done": {"success": True}} and calls == ["request"]


def test_snc_all_runtime_writes_have_declared_lifetimes() -> None:
    import ast as py_ast
    from runtime_lifetime_guard import runtime_attribute_writes

    tree = parse_shim_python()
    attrs = runtime_attribute_writes(tree)
    rows = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()
    assert attrs == set(rows["runtime"])

    def init_nodes(node):
        if isinstance(node, (py_ast.FunctionDef, py_ast.ClassDef, py_ast.AsyncFunctionDef)):
            return
        yield node
        for child in py_ast.iter_child_nodes(node):
            yield from init_nodes(child)

    boxes = {
        n.targets[0].id
        for n in init_nodes(tree)
        if isinstance(n, py_ast.Assign)
        and len(n.targets) == 1
        and isinstance(n.targets[0], py_ast.Name)
        and isinstance(n.value, py_ast.List)
        and len(n.value.elts) == 1
    }
    assert boxes == set(), "Shim boxes must not use RenPy rollback-tracked lists"
    native_boxes = {
        py_ast.unparse(n.targets[0])
        for n in init_nodes(tree)
        if isinstance(n, py_ast.Assign)
        and isinstance(n.value, py_ast.Call)
        and isinstance(n.value.func, py_ast.Name)
        and n.value.func.id == "_VNF_NATIVE_LIST_TYPE"
        and n.value.args
        and isinstance(n.value.args[0], (py_ast.Tuple, py_ast.List))
        and len(n.value.args[0].elts) == 1
    }
    assert native_boxes == set(rows["native_boxes"]) | set(rows["boxes"])
    collections = {
        n.targets[0].id
        for n in tree.body
        if isinstance(n, py_ast.Assign)
        and isinstance(n.targets[0], py_ast.Name)
        and (
            isinstance(n.value, (py_ast.List, py_ast.Dict, py_ast.Set))
            or isinstance(n.value, py_ast.Call)
            and isinstance(n.value.func, py_ast.Name)
            and n.value.func.id in ("list", "dict", "set", "_VNF_NATIVE_LIST_TYPE", "_VNF_NATIVE_DICT_TYPE", "_VNF_NATIVE_SET_TYPE")
        )
    }
    assert collections - native_boxes == set(rows["collections"])


def test_snc_reload_quit_does_not_end_reservation() -> None:
    events = []

    class _Restart(BaseException):
        pass

    client = NS(_closed=False, notify_game_ended=lambda **kw: events.append(kw))
    original = lambda: None
    ns = load_shim_functions(
        "_vnf_quit_callback",
        namespace=dict(
            _vnf_pref_shutdown=lambda: None,
            _vnf_sys_mod=NS(exc_info=lambda: (_Restart, _Restart(), None)),
            renpy=NS(game=NS(UtterRestartException=_Restart), savelocation=NS(init=object())),
            _vnf_client=client,
            vnf_player=NS(enabled=True),
            _vnf_request=NS(request_id="active"),
            _vnf_runtime=NS(_vnf_engine_save_location_init=original),
            _vnf_command_poll_gen=[object()],
        ),
    )
    ns["_vnf_quit_callback"]()
    assert not events and client._closed
    assert ns["renpy"].savelocation.init is original and ns["_vnf_request"].request_id is None


def test_snc_after_timeline_change_inventory_is_baseline_not_removal() -> None:
    events = []
    runtime = NS(_vnf_last_inventory=None, _vnf_last_stats=None)
    ns = load_shim_functions(
        "_vnf_publish_inventory_stats",
        "_vnf_inventory_delta",
        "_vnf_stats_delta",
        namespace=dict(
            _vnf_runtime=runtime,
            _vnf_client=NS(push_event=events.append),
            _vnf_time=NS(time=lambda: 1),
            vnf_player=NS(debug=False),
        ),
    )
    ns["_vnf_publish_inventory_stats"]([], {"gold": 3})
    assert events == [
        dict(type="inventory_update", inventory=[], baseline=True),
        dict(type="stats_update", stats={"gold": 3}, baseline=True, _ts=1),
    ]
    ns["_vnf_publish_inventory_stats"]([], {"gold": 3})
    assert len(events) == 2
    ns["_vnf_publish_inventory_stats"]([], {"gold": 4})
    assert events[-1]["changed"] == {"gold": 4} and not events[-1].get("baseline")


@pytest.mark.parametrize("worker_name", ["_vnf_poll_worker", "_vnf_command_poll_worker"])
def test_snc_reload_wakes_pollers_even_with_sixty_second_interval(worker_name: str) -> None:
    import threading

    sleeping, shutdown = threading.Event(), threading.Event()
    intervals, failures = [], []

    def _wait(seconds):
        intervals.append(seconds)
        sleeping.set()
        shutdown.wait(seconds)

    signal = NS(is_set=shutdown.is_set, wait=_wait)
    ns = load_shim_functions(
        worker_name,
        namespace=dict(
            _vnf_runtime=NS(poll_shutdown=signal, command_poll_epoch=object()),
            _vnf_request=NS(external_mode=False, request_id="menu"),
            _VNFRequestState=NS(POLLING="polling"),
            _vnf_client=NS(slot_id=1, _closed=False, _cfg=NS(bridge_url="http://127.0.0.1:9", shim_token="owned")),
            _vnf_command_poll_stop=False,
            _vnf_command_poll_gen=[object()],
            _vnf_pending_command_box=[None],
            vnf_player=NS(enabled=False, poll_interval=60.0, command_poll_interval=60.0),
        ),
    )

    def _run():
        try:
            ns[worker_name]()
        except BaseException as exc:
            failures.append(exc)
            sleeping.set()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    try:
        assert sleeping.wait(5)
    finally:
        shutdown.set()
        thread.join(5)
    assert not failures and intervals and not thread.is_alive()


def test_snc_suspended_context_stack_is_not_rollback_tracked() -> None:
    import ast as py_ast

    tree = parse_shim_python()
    initializer = next(
        n
        for n in tree.body
        if isinstance(n, py_ast.Assign)
        and any(
            isinstance(t, py_ast.Attribute)
            and isinstance(t.value, py_ast.Name)
            and t.value.id == "_vnf_runtime"
            and t.attr == "suspended_menus"
            for t in n.targets
        )
    )
    assert isinstance(initializer.value, py_ast.Call)
    assert isinstance(initializer.value.func, py_ast.Name) and initializer.value.func.id == "_VNF_NATIVE_LIST_TYPE"


def test_snc_runtime_global_containers_use_native_constructors() -> None:
    import ast as py_ast

    tree = parse_shim_python()

    def initializers(node):
        if isinstance(node, (py_ast.FunctionDef, py_ast.ClassDef, py_ast.AsyncFunctionDef)):
            return
        if isinstance(node, py_ast.Assign):
            yield node
        for child in py_ast.iter_child_nodes(node):
            yield from initializers(child)

    bad = []
    for node in initializers(tree):
        names = [t.id for t in node.targets if isinstance(t, py_ast.Name) and t.id.startswith("_vnf_")]
        if not names:
            continue
        val = node.value
        if isinstance(val, (py_ast.List, py_ast.Dict, py_ast.Set)) or (
            isinstance(val, py_ast.Call) and isinstance(val.func, py_ast.Name) and val.func.id in ("list", "dict", "set")
        ):
            bad.extend(names)
    assert not bad, "Runtime globals must not use store-tracked containers: " + repr(bad)
    story = load_shim_functions("_vnf_state_lifetimes")["_vnf_state_lifetimes"]()["story"]
    assert story == {"_vnf_label_history": (), "_vnf_visited_progress_nodes": ()}


@pytest.mark.parametrize("nested,refused", [(True, True), (False, False)])
def test_snc_start_refuses_context_called_from_title(nested: bool, refused: bool) -> None:
    receipts = []

    class _JumpOutException(Exception):
        pass

    class _Start(object):
        def __init__(self, label):
            self.label = label

        def __call__(self):
            raise _JumpOutException("start")

    renpy = NS(
        store=NS(Start=_Start, main_menu=True),
        exports=NS(has_label=lambda _label: True),
        context=lambda: NS(_main_menu=True),
        game=NS(
            JumpOutException=_JumpOutException,
            contexts=[NS(info=NS(_main_menu=False)), NS(info=NS(_main_menu=True))]
            + ([NS(info=NS(_main_menu=True))] if nested else []),
        ),
    )
    renpy.run = lambda action: action()
    ns = load_shim_functions(
        "_vnf_cmd_start",
        namespace=dict(
            renpy=renpy,
            vnf_player=NS(start_labels=("start",)),
            _vnf_flow_command_refusal=lambda *_a: None,
            _vnf_client=NS(
                reset_bridge=lambda **_k: receipts.append("reset"),
                push_event=receipts.append,
                push_event_sync=receipts.append,
            ),
            _vnf_receipt=lambda **kw: dict(type="command_result", **kw),
            _vnf_log=lambda *_a: None,
            _vnf_text=str,
        ),
    )
    try:
        ns["_vnf_cmd_start"]("start", {"nonce": "n1"})
    except Exception:
        pass
    reasons = [r.get("reason") for r in receipts if isinstance(r, dict)]
    assert ("title_context_nested" in reasons) == refused
    assert ("reset" in receipts) == (not refused)


@pytest.mark.parametrize(
    "value",
    [
        r"\ud800",
        r"\\ud800",
        r"\ud800\udc00",
        "\U0001f600",
        {"nested": ["\U0001f600", "stroke \u0111", r"\ud800"]},
        {"screen": [dict(id=i, label="Button %d" % i, flags=[1, 2, 3]) for i in range(1000)]},
    ],
)
def test_snc_wire_fast_path_preserves_native_json_bytes(value: Any) -> None:
    import json

    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    assert ns["_vnf_encode_wire"](value) == json.dumps(value, ensure_ascii=True, allow_nan=False).encode("utf-8")


@pytest.mark.parametrize("value", ["\ud800", "\udc00", "\ud800!\udc00", "\ud800\ud800", {"\ud800": "key"}, ["safe", "\udcff"]])
def test_snc_wire_fast_path_never_returns_invalid_unicode(value: Any) -> None:
    import json

    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    decoded = json.loads(ns["_vnf_encode_wire"](value))
    text = json.dumps(decoded, ensure_ascii=False)
    text.encode("utf-8")
    assert "\ufffd" in text


def test_snc_wire_refuses_invalid_utf8_bytes() -> None:
    ns = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")
    with pytest.raises((ValueError, UnicodeError)):
        ns["_vnf_encode_wire"](b"\xff")


def test_snc_wire_unicode_guard_matches_utf16_scalar_rule() -> None:
    import itertools
    import json

    encode = load_shim_functions("_vnf_encode_wire", "_vnf_text", "_vnf_stringify")["_vnf_encode_wire"]
    alphabet = ["a", "\\", '"', "\n", "\ud800", "\udc00", "\ud83d", "\ude00", "\U0001f600", r"\ud800"]
    for parts in itertools.product(alphabet, repeat=3):
        val = "".join(parts)
        expected = val.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        assert json.loads(encode({"text": val})) == {"text": expected}


@pytest.mark.parametrize("key", [float("nan"), float("inf"), -float("inf")])
def test_snc_nonfinite_keys_use_same_text_policy_as_values(key: float) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        event = client._prepare_event(dict(type="game_state", stats={key: key}))
        assert event["type"] == "game_state" and event["stats"] == {str(key): str(key)}


def test_snc_nonfinite_key_conversion_cannot_silently_overwrite_entry() -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        event = client._prepare_event(dict(type="game_state", stats={float("nan"): "first", "nan": "second"}))
        assert event["type"] == "delivery_gap" and event["reason"] == "unserializable_payload"


def test_snc_shim_configuration_repr_does_not_disclose_capability(tmp_path: Path) -> None:
    from shim_spec_helpers import _launch_file_namespace

    ns, _ = _launch_file_namespace(tmp_path)
    config = ns["VNFPlayerConfig"]()
    config.shim_token = "private-peer-capability"
    assert "private-peer-capability" not in repr(config) and "<private>" in repr(config)


@pytest.mark.parametrize("game_id", ["friendly-alias", "\u0111\u00e0l\u1ea1t-\u6771\u4eac"])
def test_snc_game_identity_handoff_round_trips_without_host_code_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, game_id: str
) -> None:
    from shim_spec_helpers import _launch_file_namespace
    from vnflight.credentials import build_child_env

    env = build_child_env(
        {}, kind="game", shim_token="peer", game_launch_id="launch", game_id=game_id, bridge_url="http://127.0.0.1:8385"
    )
    assert env["VNFLIGHT_GAME_ID"].isascii()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns["VNFPlayerConfig"]().game_id == game_id


@pytest.mark.parametrize("kind", ["tuple_key", "cycle"])
def test_snc_invalid_mod_receipt_becomes_failed_receipt_without_wedging_delivery(kind: str) -> None:
    import json
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    bad: Any = {(1, 2): "invalid"} if kind == "tuple_key" else []
    if kind == "cycle":
        bad.append(bad)
    with shim_outbox_client() as client:
        sent, remembered = [], []
        ns = client._prepare_event.__func__.__globals__
        ns["_vnf_remember_command_result"] = lambda _nonce, ev: remembered.append(dict(ev))

        def _post(path, data, timeout=2, **_kw):
            json.dumps(data, allow_nan=False)
            if path == "/event":
                sent.append(dict(data))
            return {"seq": len(sent)}

        client._post = _post
        client.push_event(dict(type="command_result", command="mod", nonce="same", success=True, value=bad))
        client.push_event(dict(type="narration", text="After the mod"))
        wait_shim_outbox(lambda: len(sent) == 2)
        assert sent[0]["reason"] == "unserializable_payload"
        assert sent[0]["nonce"] == "same" and sent[0]["success"] is False and sent[0]["execution_applied"] is True
        assert sent[1]["text"] == "After the mod" and remembered[0]["success"] is False
        assert not client.has_pending_critical_events()


@pytest.mark.parametrize("path", ["pending_choice", "button_observation"])
def test_snc_late_failure_replaces_cached_pending_receipt_through_real_producer(path: str) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        ns = load_shim_functions("_vnf_report_pending_choice", "_vnf_cancel_button_observation")
        cache = ns["_vnf_command_result_cache"]
        ns["_vnf_remember_command_result"](
            "n", dict(type="command_result", command="act", nonce="n", success=True, execution_pending=True)
        )
        client._prepare_event.__func__.__globals__["_vnf_remember_command_result"] = ns["_vnf_remember_command_result"]
        client._post = lambda *_a, **_kw: {"seq": 1}
        ns["_vnf_client"] = client
        ns["_vnf_unblock_mouse"] = lambda: None
        if path == "pending_choice":
            ns["_vnf_request"].action_nonce = "n"
            ns["_vnf_report_pending_choice"](False, "Gone", reason="menu_not_current")
        else:
            ns["_vnf_runtime"]._vnf_button_observation_target = (None, None, None, None, None, "n")
            ns["_vnf_cancel_button_observation"]("a changed screen")
        assert cache["n"]["execution_pending"] is False and cache["n"]["success"] is False


def test_snc_game_chaining_label_dispatcher_runs_game_and_observers_once() -> None:
    config = NS(label_callback=None)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config), "vnf_player": NS(enabled=True)},
    )
    seen, game = [], []
    ns["_vnf_register_label_callback"](lambda *a: seen.append(a))
    original = config.label_callback
    config.label_callback = lambda *args: (original(*args), game.append(args))
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("chapter", False)
    assert seen == game == [("chapter", False)] and ns["_vnf_runtime"].label_dispatch_stack == ()


@pytest.mark.parametrize("inner_label", ["inner", "outer"])
def test_snc_game_label_callback_can_enter_nested_context(inner_label: str) -> None:
    contexts, seen, native = [object()], [], []
    config = NS(label_callback=None)
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config, game=NS(context=lambda: contexts[-1])), "vnf_player": NS(enabled=True)},
    )
    ns["_vnf_register_label_callback"](lambda label, _abnormal: seen.append((label, len(contexts))))
    original = config.label_callback

    def _chain(label, abnormal):
        native.append((label, len(contexts)))
        original(label, abnormal)
        if len(contexts) == 1:
            contexts.append(object())
            try:
                config.label_callback(inner_label, abnormal)
            finally:
                contexts.pop()

    config.label_callback = _chain
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("outer", False)
    assert native == seen == [("outer", 1), (inner_label, 2)]
    assert ns["_vnf_runtime"].label_dispatch_stack == ()


@pytest.mark.parametrize("value", [{"sword"}, object(), float("nan"), float("inf")])
@pytest.mark.parametrize("event_type", ["game_state", "command_result"])
def test_snc_textual_mod_values_keep_observation_and_success(value: Any, event_type: str) -> None:
    import json
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        original = dict(type=event_type, success=True, command="mod", nonce="receipt", extra=value)
        event = client._prepare_event(original)
        assert event["type"] == event_type and event["success"] is True and event["extra"] == str(value)
        json.dumps(event, allow_nan=False)
        ns = client._prepare_event.__func__.__globals__
        assert json.loads(ns["_vnf_encode_wire"](original))["extra"] == str(value)


@pytest.mark.parametrize("forward", ["default", "keyword"])
@pytest.mark.parametrize("abnormal", [False, True])
def test_snc_label_chain_normalizes_default_and_keyword_arguments(forward: str, abnormal: bool) -> None:
    config, seen = NS(label_callback=None), []
    ns = load_shim_functions(
        "_vnf_register_label_callback",
        "_vnf_reassert_label_callbacks",
        namespace={"renpy": NS(config=config), "vnf_player": NS(enabled=True)},
    )
    ns["_vnf_register_label_callback"](lambda name, ab: seen.append((name, ab)))
    old = config.label_callback
    config.label_callback = lambda name, abnormal=False: old(name) if forward == "default" else old(name, abnormal=abnormal)
    ns["_vnf_reassert_label_callbacks"]()
    config.label_callback("chapter", abnormal)
    assert seen == [("chapter", abnormal)]


@pytest.mark.parametrize(
    "evidence,expected",
    [
        ({"success": True}, True),
        ({"success": True, "execution_pending": True}, None),
        ({"success": True, "execution_pending": True, "execution_applied": False}, False),
        ({"success": False, "execution_applied": True}, True),
    ],
)
def test_snc_unencodable_receipt_preserves_execution_evidence(evidence: dict[str, Any], expected: Any) -> None:
    from shim_spec_helpers import shim_outbox_client

    with shim_outbox_client() as client:
        receipt = dict(type="command_result", command="mod", nonce="deferred", value={(1, 2): "invalid"}, **evidence)
        encoded = client._prepare_event(receipt)
        assert encoded["reason"] == "unserializable_payload" and encoded["execution_applied"] is expected
        assert encoded["success"] is False and encoded["nonce"] == "deferred"


def test_snc_nonfinite_custom_text_is_validated_before_preparation() -> None:
    import json
    from shim_spec_helpers import shim_outbox_client

    class _BadFloat(float):
        def __format__(self, _spec):
            return "\ud800"

    with shim_outbox_client() as client:
        text_ns = load_shim_functions("_vnf_text", "_vnf_stringify")
        ns = client._prepare_event.__func__.__globals__
        ns["_vnf_text"] = text_ns["_vnf_text"]
        event = client._prepare_event(
            dict(type="command_result", command="mod", nonce="n", success=True, value=_BadFloat("nan"))
        )
        assert event["success"] is True and "reason" not in event
        assert json.loads(ns["_vnf_encode_wire"](event))["value"] == "\ufffd"


def _snc_failing_builtin_dispatch(kinds: dict[str, str]):
    from shim_spec_helpers import shim_command_dispatcher

    sent = []
    ns, runtime, _client = shim_command_dispatcher(lambda event, **_kw: sent.append(dict(event)))
    ns["_VNF_BUILTIN_COMMANDS"] = dict(kinds)
    ns["_VNF_BUILTIN_COMMAND_NAMES"] = frozenset(kinds)
    ns["_vnf_guidance"] = lambda template, *args: template.format(*args)

    def _handler(_name, _args):
        raise ValueError("broken")

    for name in kinds:
        ns["_vnf_add_command_handler"](name, _handler, capability="remote", builtin=True)
    return ns, runtime, sent


@pytest.mark.parametrize("kind", ["read", "checks"])
def test_snc_builtin_exception_before_declared_change_did_not_run(kind: str) -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_failing_builtin_dispatch({"probe": kind})
    run_dispatched_shim_command(ns, runtime, "probe", "n1")
    (receipt,) = sent
    assert receipt["reason"] == "precheck_failed" and receipt["execution_applied"] is False


def test_snc_builtin_that_changes_without_declaring_may_have_applied() -> None:
    from shim_spec_helpers import run_dispatched_shim_command

    ns, runtime, sent = _snc_failing_builtin_dispatch({"probe": "changes"})
    run_dispatched_shim_command(ns, runtime, "probe", "n1")
    (receipt,) = sent
    assert receipt["reason"] == "command_failed"
    assert receipt["mutation_may_have_applied"] is True and receipt["retry_safe"] is False


def test_snc_every_builtin_registration_has_one_declared_kind() -> None:
    import ast as py_ast
    from shim_loader import _builtin_table

    table = _builtin_table()
    assert set(table.values()) == {"read", "checks", "changes"}
    registered = {
        node.args[0].value
        for node in py_ast.walk(parse_shim_python())
        if isinstance(node, py_ast.Call)
        and isinstance(node.func, py_ast.Name)
        and node.func.id == "_vnf_add_command_handler"
        and any(k.arg == "builtin" for k in node.keywords)
    }
    assert registered == set(table)
    for name in (
        "start",
        "auto_advance_on",
        "auto_advance_off",
        "fast_forward_on",
        "fast_forward_off",
        "inventory_modify",
        "stats_modify",
        "set",
        "resync",
    ):
        assert table[name] == "changes", name
    for name in ("act", "save", "load", "back", "advance", "rewind", "replay"):
        assert table[name] == "checks", name


def test_snc_builtin_names_reserved_at_init_minus_990_and_refuse_mod() -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import adapter_registration_fixture

    priority, found = None, {}
    for line in SHIM.read_text(encoding="utf-8").splitlines():
        header = re.match(r"^init (-?\d+) python:", line)
        if header:
            priority = int(header.group(1))
        for name in ("_VNF_BUILTIN_COMMANDS", "_VNF_BUILTIN_COMMAND_NAMES", "_vnf_reserved_commands"):
            if re.match(rf"\s+{name} = ", line):
                found.setdefault(name, []).append(priority)
    assert found == {name: [-990] for name in found} and len(found) == 3
    ns, logs = adapter_registration_fixture()
    ns["_vnf_reserved_commands"] = frozenset(["act"])
    core = lambda _name, _args: None
    assert ns["_vnf_add_command_handler"]("act", lambda _name, _args: None) is False
    assert "act" not in ns["_vnf_command_handlers"] and len(logs) == 1
    assert ns["_vnf_add_command_handler"]("act", core, builtin=True) is True and ns["_vnf_command_handlers"]["act"] is core


def test_snc_read_only_command_runs_beside_pending_back_and_others_wait() -> None:
    from shim_spec_helpers import run_dispatched_shim_command, shim_command_dispatcher

    sent = []
    ns, runtime, _client = shim_command_dispatcher(lambda event, **_kw: sent.append(dict(event)))
    kinds = {"saves": "read", "advance": "checks"}
    ns["_VNF_BUILTIN_COMMANDS"], ns["_VNF_BUILTIN_COMMAND_NAMES"] = kinds, frozenset(kinds)
    for name in kinds:
        ns["_vnf_add_command_handler"](name, lambda _n, _a: {"success": True}, capability="remote", builtin=True)
    runtime._vnf_back_pending = dict(nonce="back-1")
    run_dispatched_shim_command(ns, runtime, "saves", "r1")
    assert [e["nonce"] for e in sent] == ["r1"]
    assert ns["_vnf_buffer_polled_command"](dict(name="advance", nonce="a1", args={}), runtime.command_poll_epoch)
    ns["_vnf_execute_pending_command"]()
    assert [e["nonce"] for e in sent] == ["r1"] and ns["_vnf_pending_command_box"][0] is not None


def test_snc_cached_refusal_is_not_replaced_by_later_pending_receipt() -> None:
    import threading

    cache: dict[str, Any] = {}
    ns = load_shim_functions(
        "_vnf_remember_command_result",
        "_vnf_is_mapping",
        namespace=dict(
            _vnf_runtime=NS(command_result_lock=threading.RLock()),
            _vnf_command_result_cache=cache,
            _vnf_command_result_order=[],
            _VNF_NATIVE_DICT_TYPE=dict,
        ),
    )
    ns["_vnf_remember_command_result"](
        "n1", dict(type="command_result", nonce="n1", success=False, reason="stale_surface", execution_applied=False)
    )
    ns["_vnf_remember_command_result"](
        "n1", dict(type="command_result", nonce="n1", success=True, execution_pending=True)
    )
    assert cache["n1"]["reason"] == "stale_surface"


def test_snc_resync_with_unreadable_pending_refuses_and_leaves_request() -> None:
    from shim_spec_helpers import run_dispatched_shim_command, shim_resync_dispatch_namespace
    from vnflight.shim_schema import ACTION_REASON_CATEGORIES

    assert ACTION_REASON_CATEGORIES["pending_request_unreadable"] == "refused"
    pushed, published = [], []
    ns, runtime, _release = shim_resync_dispatch_namespace(lambda event, **_kw: pushed.append(dict(event)), False)
    ns["_vnf_client"]._get = lambda _path: None
    ns["_vnf_menu_request_scope"] = lambda _c: NS(
        publication_refused=False, publish=lambda **kw: published.append(kw) or "req-2"
    )
    ns["_vnf_deferred_choice"][0] = deferred = object()
    run_dispatched_shim_command(ns, runtime, "resync", "n1")
    (receipt,) = pushed
    assert receipt["reason"] == "pending_request_unreadable" and receipt["execution_applied"] is False
    assert published == [] and ns["_vnf_deferred_choice"][0] is deferred


def test_snc_turbo_apply_failure_reaches_caller() -> None:
    ns = load_shim_functions(
        "_vnf_set_config_key",
        namespace=dict(
            vnf_player=NS(turbo=False),
            _vnf_validate_setting=lambda _key, value, remote=True: value,
            _vnf_apply_turbo=lambda: (_ for _ in ()).throw(RuntimeError("preference write failed")),
            _vnf_restore_turbo=lambda: None,
            _vnf_runtime=NS(),
        ),
    )
    with pytest.raises(RuntimeError):
        ns["_vnf_set_config_key"]("turbo", True)


def test_snc_numbered_slots_pass_numbers_to_games_slot_naming() -> None:
    calls = []
    store = NS(_m1_00action_file__slotname=lambda name, page=None: calls.append((name, page)) or f"{page}-{name}")
    ns = load_shim_functions(
        "_vnf_page_one_slot",
        "_vnf_bare_number_slot",
        namespace=dict(renpy=NS(store=store), _vnf_text=lambda value, *_a: f"{value}"),
    )
    assert ns["_vnf_page_one_slot"]("03") == "1-3" and ns["_vnf_page_one_slot"]("02-05") == "2-5"
    assert calls == [(3, 1), (5, 2)]
    del store._m1_00action_file__slotname
    assert ns["_vnf_page_one_slot"]("007") == "1-7" and ns["_vnf_page_one_slot"]("chapter") == "1-chapter"


@pytest.mark.parametrize("game_hook", [False, True])
def test_snc_interrupted_load_after_before_load_code_is_unconfirmed(game_hook: bool) -> None:
    from shim_spec_helpers import load_pipeline

    ns, events, *_ = load_pipeline()

    class _Jump(Exception):
        pass

    ns["renpy"].exports.load = lambda _slot: (_ for _ in ()).throw(_Jump())
    ns["_VNF_CONTROL_EXCEPTIONS"] = (_Jump,)
    labels = {"_before_load"} | ({"before_load"} if game_hook else set())
    ns["renpy"].exports.has_label = labels.__contains__
    ns["renpy"].config.before_load_callbacks = []
    with pytest.raises(_Jump):
        ns["_vnf_cmd_load"]("load", dict(slot="checkpoint", nonce="load-1"))
    receipt = [ev for ev in events if ev.get("command") == "load"][-1]
    assert receipt["success"] is False and receipt["reason"] == "load_interrupted"
    assert bool(receipt.get("mutation_may_have_applied")) is game_hook
    assert bool(receipt.get("outcome_unconfirmed")) is game_hook


def test_snc_load_refuses_hidden_engine_slots_and_event_hooks_read_copy() -> None:
    from shim_spec_helpers import load_pipeline

    ns_ld, *_ = load_pipeline()
    ns_ld["_vnf_guidance"] = lambda template, *_args: template
    result = ns_ld["_vnf_cmd_load"]("load", dict(slot="_reload-1", nonce="load-1"))
    assert result["reason"] == "invalid_load_arguments" and result["execution_applied"] is False

    ns_hk = load_shim_functions(
        "_vnf_fire_event_hooks",
        namespace=dict(
            _VNF_NATIVE_DICT_TYPE=dict,
            _VNF_NATIVE_LIST_TYPE=list,
            _vnf_call_adapter_observer=lambda _kind, cb, *args: cb(*args),
        ),
    )
    ns_hk["_vnf_event_hooks"] = [lambda ev: (ev["rows"].append("injected"), ev["nested"].__setitem__("key", "changed"))]
    event = dict(type="game_state", rows=["a"], nested=dict(key="kept"))
    ns_hk["_vnf_fire_event_hooks"](event)
    assert event == dict(type="game_state", rows=["a"], nested=dict(key="kept"))


@pytest.mark.parametrize("kind", ["context", "stats_update", "inventory_update"])
def test_snc_failed_state_sample_is_republished(kind: str) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == kind and not failed:
                failed.append(row)
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type=kind, context="in_game"))
        client._queue_post("/event", dict(type="narration", text="after"))
        wait_shim_outbox(lambda: any(r.get("text") == "after" for r in received))
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == kind for r in received))
        resent = next(r for r in received if r["type"] == kind)
        assert resent["context"] == "in_game" and resent["_source_seq"] == failed[0]["_source_seq"]
        assert resent["late_delivery"] == "connection" and not client.take_snapshot_retry()


@pytest.mark.parametrize("kind", ["progress_change", "user_choice"])
def test_snc_failed_one_time_edge_retries_in_story_order(kind: str) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == kind and not failed:
                failed.append(row)
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type=kind, label="Left"))
        client._queue_post("/event", dict(type="narration", text="after"))
        wait_shim_outbox(lambda: any(r.get("text") == "after" for r in received))
        assert [r["type"] for r in received] == [kind, "narration"]
        assert received[0]["_source_seq"] == failed[0]["_source_seq"] and not client.take_snapshot_retry()


def test_snc_timeline_boundary_and_reset_drop_held_samples() -> None:
    from shim_loader import SHIM
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    body = SHIM.read_text(encoding="utf-8").split("    def _vnf_reset_timeline_state(reason):", 1)[1].split("\n    def ", 1)[0]
    assert "drop_republish()" in body

    with shim_outbox_client() as client:
        client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client._queue_post("/event", dict(type="context", context="old_timeline"))
        wait_shim_outbox(lambda: client._republish_events)
        client.drop_republish()
        sent = []
        client._post = lambda _path, row, timeout=2: sent.append(row) or {"ok": True}
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert not any(r.get("type") == "context" for r in sent)


def test_snc_newer_state_sample_supersedes_lost_one() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, first = [], threading.Event()

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row.get("context") == "old":
                first.set()
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type="context", context="old"))
        assert first.wait(2)
        client._queue_post("/event", dict(type="context", context="new"))
        wait_shim_outbox(lambda: any(r.get("context") == "new" for r in received))
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in received))
        assert [r["context"] for r in received if r["type"] == "context"] == ["new"]


def test_snc_full_outbox_keeps_dropped_context_for_republish() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, received = threading.Event(), threading.Event(), []
        client._outbox_limit = 1
        client._engine_thread = threading.current_thread()

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            entered.set()
            assert release.wait(5)
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        try:
            client._queue_post("/event", dict(type="game_state", page=1))
            assert entered.wait(1)
            client._queue_post("/event", dict(type="game_state", page=2))
            assert client._queue_post("/event", dict(type="context", context="in_game"), return_item=True) is None
        finally:
            release.set()
        wait_shim_outbox(lambda: len(received) == 2)
        client._outbox_limit = 64
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == "context" for r in received))


def _snc_late_failing_post(entered, release, sent):
    def _post(path, row, timeout=2):
        if path == "/transport":
            return {"ok": True}
        if row.get("sample") == "old" and not any(r.get("failed") for r in sent):
            entered.set()
            assert release.wait(5)
            sent.append(dict(row, failed=True))
            return {"_vnf_delivery_server_error": True, "status": 500}
        sent.append(dict(row))
        return {"ok": True}

    return _post


def test_snc_late_failure_before_timeline_boundary_is_not_resent() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, sent = threading.Event(), threading.Event(), []
        client._post = _snc_late_failing_post(entered, release, sent)
        try:
            client._queue_post("/event", dict(type="context", context="first", sample="old"))
            assert entered.wait(2)
            client.drop_republish()
            client._queue_post("/event", dict(type="game_resumed", reason="load", timeline_serial=2))
        finally:
            release.set()
        wait_shim_outbox(lambda: any(r.get("type") == "game_resumed" for r in sent))
        assert client._republish_events == []
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["context"] for r in sent if r["type"] == "context" and not r.get("failed")] == []


def test_snc_late_failure_never_replaces_newer_held_sample() -> None:
    import threading
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        entered, release, sent = threading.Event(), threading.Event(), []
        client._post = _snc_late_failing_post(entered, release, sent)
        client._engine_thread = threading.current_thread()
        try:
            client._queue_post("/event", dict(type="context", context="first", sample="old"))
            assert entered.wait(2)
            client._outbox_limit = 1
            client._queue_post("/event", dict(type="game_state", page=1))
            assert client._queue_post("/event", dict(type="context", context="second", sample="new"), return_item=True) is None
        finally:
            release.set()
        wait_shim_outbox(lambda: any(r.get("failed") for r in sent))
        wait_shim_outbox(lambda: any(r.get("type") == "game_state" for r in sent))
        client._outbox_limit = 64
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["context"] for r in sent if r["type"] == "context" and not r.get("failed")] == ["second"]


@pytest.mark.parametrize("newer_edge", [False, True])
def test_snc_overflow_progress_keeps_sample_freshness_after_story_drains(newer_edge: bool) -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        with client._outbox_condition:
            client._story_event_limit = client._outbox_limit = 1
            client._queue_post("/event", dict(type="narration", text="First"))
            client._queue_post("/event", dict(type="game_state", interactions=[]))
            client._queue_post("/event", dict(type="progress_change", to="old"))
            revision, epoch, held = client._republish_events[0]
        wait_shim_outbox(lambda: not client._outbox and not client._story_event_items)

        with client._outbox_condition:
            client._story_event_limit = 2
            if newer_edge:
                client._queue_post("/event", dict(type="progress_change", to="new"))
            assert client.take_snapshot_retry()
            item, = client._outbox
            if newer_edge:
                assert item["data"]["to"] == "new" and item["delivery_policy"] == "story"
            else:
                assert item["data"]["_source_seq"] == held["_source_seq"]
                assert item["delivery_policy"] == "observation"
                assert item["sample"] == (revision, epoch)


def test_snc_held_sample_is_not_resent_over_newer_one() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        sent = []
        client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client._queue_post("/event", dict(type="stats_update", value=1))
        wait_shim_outbox(lambda: client._republish_events)
        held = list(client._republish_events)
        client._post = lambda _path, row, timeout=2: sent.append(dict(row)) or {"ok": True}
        client._queue_post("/event", dict(type="stats_update", value=2))
        wait_shim_outbox(lambda: any(r.get("value") == 2 for r in sent))
        client._republish_events[:] = held
        client.take_snapshot_retry()
        client._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent))
        assert [r["value"] for r in sent if r["type"] == "stats_update"] == [2]


@pytest.mark.parametrize("change", ["timeline", "context"])
@pytest.mark.parametrize("kind", ["rollback", "rollforward", "skip"])
def test_snc_queued_history_command_refuses_after_interaction_changed(kind: str, change: str) -> None:
    events, ran = [], []
    ns = load_shim_functions(
        "_vnf_execute_native_action_once",
        "_vnf_queue_native_command",
        namespace={
            "vnf_player": NS(enabled=True),
            "_vnf_client": NS(push_event=events.append, push_event_sync=events.append),
            "_vnf_remember_command_result": lambda *_args: None,
        },
    )
    ns["renpy"].run = ran.append
    ns["renpy"].config = NS(skipping=None)
    ns["renpy"].context = lambda: NS(_menu=False)
    action = object()
    ns["_vnf_queue_native_command"]("rewind", {"nonce": "h1"}, action, kind=kind)
    assert ns["_vnf_runtime"]._vnf_native_action_queue is action
    if change == "timeline":
        ns["_vnf_runtime"].timeline_serial = (ns["_vnf_runtime"].timeline_serial or 0) + 1
    else:
        ns["renpy"].game.context = lambda _other=object(): _other
    ns["_vnf_execute_native_action_once"]()
    refusals = [ev for ev in events if ev.get("success") is False]
    assert len(refusals) == 1 and refusals[0]["reason"] == "interaction_not_current"
    assert refusals[0]["execution_applied"] is False and ran == [] and ns["_vnf_runtime"].native_command_pending is None


@pytest.mark.parametrize(
    "command,adapter",
    [("_vnf_cmd_inventory_modify", "_vnf_apply_inventory_changes"), ("_vnf_cmd_stats_modify", "_vnf_apply_stats_changes")],
)
def test_snc_writer_refusal_passes_through_and_failure_may_have_applied(command: str, adapter: str) -> None:
    events = []
    ns = load_shim_functions(
        command,
        "_vnf_receipt",
        "_vnf_refusal",
        namespace=dict(
            _vnf_log=lambda *_a: None,
            _vnf_runtime=NS(action_binding_counts={}),
            _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_client=NS(push_event=events.append),
        ),
    )
    ns[adapter] = lambda _changes: ns["_vnf_refusal"](reason="invalid_arguments", error="Unknown item.")
    ns[command]("x", {"changes": {"gold": 1}})
    assert events[-1]["reason"] == "invalid_arguments" and events[-1]["execution_applied"] is False
    assert events[-1]["message"] == "Unknown item." and "mutation_may_have_applied" not in events[-1]
    ns[adapter] = lambda _changes: {"success": False, "message": "half written"}
    ns[command]("x", {"changes": {"gold": 1}})
    assert events[-1]["reason"] == "command_failed" and events[-1]["mutation_may_have_applied"] is True
    default_res = load_shim_functions(adapter)[adapter]({"gold": 1})
    assert default_res["success"] is False and default_res["execution_applied"] is False and default_res["reason"] == "unsupported_operation"


def test_snc_lost_delta_is_resent_at_original_position_and_reset_epoch_drops_late_item() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as client:
        received, failed = [], []

        def _post(path, row, timeout=2):
            if path == "/transport":
                return {"ok": True}
            if row["type"] == "inventory_update" and not failed:
                failed.append(dict(row))
                return {"_vnf_delivery_server_error": True, "status": 500}
            received.append(dict(row))
            return {"ok": True}

        client._post = _post
        client._queue_post("/event", dict(type="inventory_update", inventory=["Ring"], changed=["Ring"], removed=[]))
        client._queue_post("/event", dict(type="narration", text="later line"))
        wait_shim_outbox(lambda: any(r.get("text") == "later line" for r in received))
        assert client.take_snapshot_retry() is True
        wait_shim_outbox(lambda: any(r["type"] == "inventory_update" for r in received))
        resent = next(r for r in received if r["type"] == "inventory_update")
        later = next(r for r in received if r.get("text") == "later line")
        assert resent["late_delivery"] == "connection"
        assert (resent["_source_id"], resent["_source_seq"]) == (failed[0]["_source_id"], failed[0]["_source_seq"])
        assert resent["_source_seq"] < later["_source_seq"]

    with shim_outbox_client() as client2:
        client2._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else {"_vnf_delivery_server_error": True, "status": 500}
        client2._queue_post("/event", dict(type="stats_update", stats={"Evidence": 1}, changed={"Evidence": 1}))
        wait_shim_outbox(lambda: client2._republish_events)
        assert client2._republish_events[0][2]["late_delivery"] == "connection"
        client2.drop_republish()
        sent2 = []
        client2._post = lambda _path, row, timeout=2: sent2.append(dict(row)) or {"ok": True}
        client2.take_snapshot_retry()
        client2._queue_post("/event", dict(type="narration", text="barrier"))
        wait_shim_outbox(lambda: any(r.get("text") == "barrier" for r in sent2))
        assert not any(r["type"] == "stats_update" for r in sent2)


def _snc_prepare_retired_outbox(client, texts):
    client._post = lambda path, _row, timeout=2: {"ok": True} if path == "/transport" else None
    client._closed = True
    with client._outbox_condition:
        client._outbox_condition.notify_all()
    client._outbox_worker_thread.join(2)
    client._closed = False
    client._engine_thread = None
    for item in texts:
        if isinstance(item, dict):
            row = dict(item)
            client._queue_post(row.pop("path", "/event"), row)
        else:
            client._queue_post("/event", dict(type="narration", text=item))
    client._closed = True
    return client


def _snc_spawn_successor_outbox(old, story_budget=None):
    namespace = type(old).__init__.__globals__
    cls = type(old)
    if story_budget is not None:
        policies = dict(cls.DELIVERY_POLICIES, story=dict(cls.DELIVERY_POLICIES["story"], budget=story_budget))
        cls = type("Budgeted", (cls,), {"DELIVERY_POLICIES": policies})
    namespace["_vnf_old_client"] = old
    config = NS(enabled=False)
    try:
        new = cls(config)
    finally:
        namespace.pop("_vnf_old_client", None)
    sent: list[dict[str, Any]] = []
    new.slot_id = old.slot_id
    new._delivery_retry_delay = 0.0
    new._delivery_status_interval = 0.01
    new._post = lambda path, row, timeout=2: ({"ok": True} if path == "/transport" else (sent.append(dict(row)) or {"ok": True}))
    config.enabled = True
    return new, sent


def _snc_close_outbox_client(new) -> None:
    new._closed = True
    for condition in (new._outbox_condition, new._screenshot_outbox_condition):
        with condition:
            condition.notify_all()
    new._outbox_worker_thread.join(2)
    new._screenshot_worker_thread.join(2)


def test_snc_restart_hands_unsent_story_to_new_runtime() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox
    from vnflight.bridge import GameState

    with shim_outbox_client() as base_client:
        old = _snc_prepare_retired_outbox(base_client, ["said before restart", "and this"])
        new, sent = _snc_spawn_successor_outbox(old)
        try:
            new._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent))
            story = [r for r in sent if r["type"] != "game_started"]
            assert [r["text"] for r in story] == ["said before restart", "and this"]
            assert sent[-1]["type"] == "game_started"
            assert all(
                r["late_delivery"] == "restart" and r["_source_id"] == old._source_id and r["_shim_instance"] == new._source_id
                for r in story
            )
            assert sent[-1]["_source_seq"] > max(r["_source_seq"] for r in story)
            assert not old._outbox and not old._story_event_items
        finally:
            _snc_close_outbox_client(new)
        gs = GameState()
        try:
            gs.push_event(dict(type="narration", text="earlier", _source_id=old._source_id, _source_seq=1))
            for row in story + [sent[-1]]:
                gs.push_event(row)
            assert not any(e.get("late_delivery") for e in gs.transcript)
        finally:
            gs._durability.close()
            gs._close_log()


def test_snc_restart_over_handover_budget_sends_one_gap_and_stops_at_undeliverable_boundary() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox
    from vnflight.format import build_wait_data, format_wait_text

    with shim_outbox_client() as base1:
        old1 = _snc_prepare_retired_outbox(base1, ["a", "b", "c"])
        new1, sent1 = _snc_spawn_successor_outbox(old1, story_budget=0)
        try:
            new1._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent1))
            rows1 = [r for r in sent1 if r["type"] != "game_started"]
            assert [r["type"] for r in rows1] == ["delivery_gap"]
            gap = sent1[0]
            assert (gap["reason"], gap["count"], gap["_source_id"]) == ("runtime_restart", 3, old1._source_id)
            assert "late_delivery" not in gap
        finally:
            _snc_close_outbox_client(new1)
        note = format_wait_text(build_wait_data([gap]))["delivery_note"]
        assert note == "[vnflight: transcript gap; 3 story line(s) unavailable because the game restarted before they were delivered.]"

    with shim_outbox_client() as base2:
        old2 = _snc_prepare_retired_outbox(
            base2, ["before the load", dict(type="game_resumed", reason="load", restore_id="r1"), "after one", "after two"]
        )
        new2, sent2 = _snc_spawn_successor_outbox(old2)
        try:
            new2._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent2))
            rows2 = [r for r in sent2 if r["type"] != "game_started"]
        finally:
            _snc_close_outbox_client(new2)
        assert [(r["type"], r.get("text"), r.get("count"), r.get("reason")) for r in rows2] == [
            ("narration", "before the load", None, None),
            ("delivery_gap", None, 2, "runtime_restart"),
        ]
        assert rows2[1]["_source_seq"] > rows2[0]["_source_seq"]


def test_snc_restart_adopts_story_gap_that_was_mid_send() -> None:
    from shim_spec_helpers import shim_outbox_client, wait_shim_outbox

    with shim_outbox_client() as old:
        attempts = []
        old._post = lambda path, row, timeout=2: {"ok": True} if path == "/transport" else (attempts.append(dict(row)) or None)
        old._engine_thread = None
        old._story_event_limit = 1
        old._queue_post("/event", dict(type="narration", text="first"))
        old._queue_post("/event", dict(type="narration", text="lost one"))
        old._post = lambda path, row, timeout=2: (
            {"ok": True}
            if path == "/transport"
            else (attempts.append(dict(row)) or ({"ok": True} if row.get("type") == "narration" else None))
        )
        wait_shim_outbox(lambda: any(r.get("type") == "delivery_gap" for r in attempts))
        old._queue_post("/event", dict(type="narration", text="after gap"))
        old._closed = True
        with old._outbox_condition:
            old._outbox_condition.notify_all()
        old._outbox_worker_thread.join(2)
        new, sent = _snc_spawn_successor_outbox(old)
        try:
            new._queue_post("/event", dict(type="game_started"))
            wait_shim_outbox(lambda: any(r["type"] == "game_started" for r in sent))
            rows = [r for r in sent if r["type"] != "game_started"]
        finally:
            _snc_close_outbox_client(new)
        gap = next(r for r in attempts if r.get("type") == "delivery_gap")
        assert [(r["type"], r.get("text"), r.get("reason")) for r in rows] == [
            ("delivery_gap", None, "queue_full"),
            ("narration", "after gap", None),
        ]
        assert rows[0]["_source_seq"] == gap["_source_seq"]
# ---------------------------------------------------------------------------
# Module-level state boxes, load-failed reasons, save-name markup escaping,
# adapter runtime API guard, and native skip command admission
# ---------------------------------------------------------------------------


def test_snc_every_registered_state_box_has_a_module_level_assignment() -> None:
    import ast

    source = SHIM.read_text(encoding="utf-8")
    block = source[source.index('"boxes": {') : source.index('"native_boxes"')]
    names = re.findall(r'"(_vnf_[A-Za-z0-9_]+)": \(', block)
    assert names
    module = parse_shim_python()
    assigned = {
        target.id
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert [name for name in names if name not in assigned] == []


@pytest.mark.parametrize(
    "label,reason",
    [("load_failure", "load_failed_label"), (None, "load_resume_point_missing")],
)
def test_snc_load_failed_reason_follows_configured_load_failed_label(
    label: str | None, reason: str
) -> None:
    failed: list[str] = []
    log = object()
    overrides = {
        "renpy": NS(config=NS(load_failed_label=label)),
        "_vnf_runtime": NS(_vnf_load_attempt={"log": log}),
        "_vnf_fail_load_attempt": lambda attempt, reason="load_failed_label": failed.append(reason),
        "_vnf_guard_hook": lambda hook, original: hook,
    }
    ns = load_shim_functions("_vnf_wrap_load_failed", namespace=dict(overrides))
    ns.update(overrides)
    wrapped = ns["_vnf_wrap_load_failed"](lambda self: "native")
    assert wrapped(log) == "native"
    assert failed == [reason]


@pytest.mark.parametrize(
    "name",
    [
        "Day 3 [before boss]",
        "Ch.2 {pre-fight}",
        "Gold {b",
        "[[already]] {{doubled}}",
        "LLM Player Save",
        "",
        "Đà Lạt [đêm] {i}",
    ],
)
def test_snc_escaped_save_name_neutralizes_live_markup_and_round_trips(name: str) -> None:
    helpers = load_shim_functions(
        "_vnf_escape_save_name", "_vnf_unescape_save_name", namespace={"basestring": str}
    )
    escaped = helpers["_vnf_escape_save_name"](name)
    assert re.sub(r"\[\[|\{\{", "", escaped).count("[") == 0
    assert re.sub(r"\[\[|\{\{", "", escaped).count("{") == 0
    assert helpers["_vnf_unescape_save_name"](escaped) == name


def test_snc_save_and_saves_commands_escape_writes_and_unescape_reads() -> None:
    import ast

    module = parse_shim_python()
    save_source = ast.unparse(function_node(module, "_vnf_cmd_save"))
    assert "_vnf_verified_save(slot, _vnf_escape_save_name(_vnf_text(name)), overwrite)" in save_source
    assert save_source.count("_vnf_escape_save_name(_vnf_text(name))") >= 2
    for fn_name in ("_vnf_cmd_save", "_vnf_cmd_saves"):
        fn_source = ast.unparse(function_node(module, fn_name))
        reads = re.findall(r"[^\n]*['\"]_save_name['\"][^\n]*", fn_source)
        assert reads, fn_name
        for line in reads:
            assert "_vnf_unescape_save_name(" in line, line


@pytest.mark.parametrize(
    "required,enabled,allowed,reason",
    [
        (9, True, True, None),
        (8, True, True, None),
        (10, True, False, "shim_api_mismatch"),
        (9, False, False, "shim_disabled"),
        (10, False, False, "shim_api_mismatch"),
        (True, True, False, "invalid_requirement"),
        ("9", True, False, "invalid_requirement"),
        (-1, True, False, "invalid_requirement"),
        (None, True, False, "invalid_requirement"),
    ],
)
def test_snc_adapter_shim_api_guard_is_boolean_and_retains_one_diagnostic(
    required: object, enabled: bool, allowed: bool, reason: str | None
) -> None:
    logs: list[str] = []
    dumps: list[str] = []
    ns = load_shim_functions(
        "_vnf_require_shim_api",
        "_vnf_collect_inspect_data",
        namespace={
            "_vnf_shim_api": 9,
            "vnf_player": NS(enabled=enabled),
            "_vnf_log": logs.append,
            "_vnf_dump_log_ring": dumps.append,
            "_vnf_mod_command_names": lambda: [],
        },
    )
    ns["renpy"].config = NS(screen_width=1280, screen_height=720)
    check = ns["_vnf_require_shim_api"]
    assert check(required, "Owned adapter") is allowed
    assert check(required, "Owned adapter") is allowed
    rows = ns["_vnf_collect_inspect_data"]()["adapter_api_failures"]
    if allowed:
        assert rows == [] and logs == dumps == []
    else:
        assert len(rows) == len(logs) == 1
        assert len(dumps) == (0 if reason == "shim_disabled" else 1)
        expected_req = required if type(required) is int and required >= 0 else None
        assert rows[0] == dict(
            adapter="Owned adapter", required=expected_req, available=9, reason=reason
        )


def test_snc_adapter_shim_api_guard_contains_log_io_errors_and_precedes_late_init() -> None:
    def failed_log(_reason: str) -> None:
        raise OSError("owned full disk")

    ns = load_shim_functions(
        "_vnf_require_shim_api",
        namespace={
            "_vnf_shim_api": 9,
            "vnf_player": NS(enabled=True),
            "_vnf_dump_log_ring": failed_log,
        },
    )
    assert ns["_vnf_require_shim_api"](10, "Owned adapter") is False
    assert len(ns["_vnf_runtime"].adapter_api_failures) == 1

    source = SHIM.read_text(encoding="utf-8")
    assert source.index("def _vnf_require_shim_api") < source.index("init 999 python:")
    assert function_node(parse_shim_python(), "_vnf_require_shim_api")


@pytest.mark.parametrize("sensitive", [False, True])
def test_snc_skip_toggle_honors_native_sensitivity_and_reports_pending_menu_mode(
    sensitive: bool,
) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    action = NS(get_sensitive=lambda: sensitive)
    ns = load_shim_functions(
        "_vnf_cmd_skip_toggle",
        "_vnf_skip_refusal",
        namespace={
            "renpy": NS(
                config=NS(skipping=None, allow_skipping=False, layers=[], top_layers=[]),
                exports=NS(scene_lists=lambda: NS(layers={})),
            ),
            "Skip": lambda: action,
            "_vnf_queue_native_command": lambda *args, **kw: calls.append((args, kw)),
        },
    )
    result = ns["_vnf_cmd_skip_toggle"]("skip_toggle", {"nonce": "skip"})
    if sensitive:
        assert calls == [(("skip_toggle", {"nonce": "skip"}, action), {"kind": "skip"})]
    else:
        assert calls == [] and result["reason"] == "skipping_disabled_by_game"
    assert ns["renpy"].config.skipping is None

    events: list[dict[str, object]] = []
    pending = dict(name="skip_toggle", kind="skip", skip_target=True, nonce=None)
    finish_ns = load_shim_functions(
        "_vnf_finish_native_command",
        namespace={
            "_vnf_runtime": NS(native_command_pending=pending),
            "renpy": NS(config=NS(skipping=None)),
            "_vnf_receipt": lambda **kw: kw,
            "_vnf_client": NS(push_event_sync=events.append),
        },
    )
    finish_ns["_vnf_finish_native_command"](True)
    assert events[0]["success"] is True and events[0]["skipping_pending"] is True
    assert "skipping" not in events[0] and events[0]["causal_boundary"] is True


@pytest.mark.parametrize(
    "allow,store_skip,main,seen,unseen,reason",
    [
        (False, True, False, False, False, "skipping_disabled_by_game"),
        (True, False, False, False, False, "skipping_disabled_by_game"),
        (True, True, True, False, False, "skipping_main_menu"),
        (True, True, False, False, False, "skip_unseen_text"),
        (True, True, False, True, False, "skipping_unavailable"),
    ],
)
def test_snc_skip_refusal_reports_the_failed_native_predicate(
    allow: bool, store_skip: bool, main: bool, seen: bool, unseen: bool, reason: str
) -> None:
    renpy = NS(
        config=NS(allow_skipping=allow),
        store=NS(_skipping=store_skip, main_menu=main, _preferences=NS(skip_unseen=unseen)),
        game=NS(context=lambda: NS(seen_current=lambda _: seen)),
    )
    ns = load_shim_functions("_vnf_skip_refusal", namespace={"renpy": renpy})
    assert ns["_vnf_skip_refusal"](NS(get_sensitive=lambda: False))["reason"] == reason


def test_snc_quick_save_rotation_failure_reports_unconfirmed_or_refused_by_slot_occupancy() -> None:
    from shim_spec_helpers import rotation_failure
    from vnflight import format as fmt_mod
    from vnflight import tool_text
    from vnflight.action_outcome import finalize_action_result
    from vnflight.shim_schema import reason_category

    prev = fmt_mod._TEXT_INTERFACE[0]
    fmt_mod.set_text_interface("mcp")
    try:
        calls, res = rotation_failure(["quick-1", "quick-2", "quick-3"])
        assert calls == ["cycle"] and res["reason"] == "quick_save_rotation_failed"
        assert reason_category(res["reason"]) == "unconfirmed"
        assert res["retry_safe"] is False and res["mutation_may_have_applied"] is True
        assert "write_failure_reason" not in res and "quick_saves_rotated" not in res
        assert "did not run" in res["error"] and "already ran" not in res["error"]
        assert "may have moved" in res["error"] and "denied" in res["error"]
        assert res["dropped_slot"] == "quick-3" and res["dropped_name"] == "Player checkpoint"
        fin = finalize_action_result(dict(res, slot="quick-1", type="command_result", command="save"))
        assert fin["action_outcome"] == "unconfirmed"
        txt = tool_text.render_tool_text("save", fin)
        assert 'The oldest quick save "Player checkpoint" in slot "quick-3" may have been replaced.' in txt
        assert "deleted" not in txt

        empty_calls, empty_res = rotation_failure([])
        assert empty_calls == ["cycle"] and empty_res["reason"] == "quick_save_rotation_refused"
        assert empty_res["mutation_may_have_applied"] is False and "may have moved" not in empty_res["error"]
        assert "dropped_slot" not in empty_res
    finally:
        fmt_mod.set_text_interface(prev)


@pytest.mark.parametrize("engine", ["6.99", "7.5", "8.5"])
def test_back_refusal_at_choice_names_rewind_and_differs_from_overlays_only(engine: str) -> None:
    from shim_spec_helpers import guard_matrix_scr, run_interaction_guard_scenario

    choice_scenario = dict(screens=[("choice", guard_matrix_scr(True))], itype="menu", request="choice", menu=True)
    back = run_interaction_guard_scenario("choice_request", choice_scenario, engine)["back"]
    assert back == (
        "refused: Did not go back: a choice is on screen, and going back here would "
        "answer it rather than undo anything. Answer it with act(), or use rewind() "
        "to return to earlier story."
    )
    back_all = run_interaction_guard_scenario(
        "choice_request",
        choice_scenario,
        engine,
        back_args={"nonce": "b1", "overlays_only": True},
    )["back"]
    assert "back" not in back_all.lower()
    assert back_all.startswith("refused: Stopped: a choice is on screen, and closing it here would answer it")


def _snc_cancel_native_actions(pending=None, click=None, back=None):
    published, backs = [], []
    runtime = NS(
        _vnf_native_action_queue=object(),
        click_render_pending=None,
        target_hover_claim=None,
        suspended_target_hovers=[],
        _vnf_native_menu_entries=[],
        _vnf_pending_click=click,
        _vnf_pending_click_action=None,
        native_command_pending=pending,
        _vnf_back_pending=back,
        action_binding_counts={},
        timeline_serial=1,
    )
    stubs = dict(
        _VNF_NATIVE_DICT_TYPE=dict,
        _VNF_NATIVE_LIST_TYPE=list,
        _vnf_runtime=runtime,
        _vnf_client=NS(push_event=None),
        renpy=NS(config=NS(skipping=None)),
        _vnf_publish_command_result=lambda nonce, event, deliver=None: published.append(event),
        _vnf_publish_back_result=lambda success, error=None, **kw: backs.append(dict(kw, error=error)),
        _vnf_command_causal_boundaries={},
    )
    ns = load_shim_functions(
        "_vnf_cancel_unexecuted_native_actions",
        "_vnf_finish_native_command",
        "_vnf_receipt",
        "_vnf_refusal",
        namespace=dict(stubs),
    )
    ns.update(stubs)
    ns["_vnf_cancel_unexecuted_native_actions"]("a rollback")
    return published, backs


@pytest.mark.parametrize("hovered", [False, True])
def test_cancelled_adapter_step_names_reason_and_hover(hovered: bool) -> None:
    steps = []
    completion = NS(_finish_step=lambda pending, success, error, fields: steps.append(fields))
    pending = dict(name="adapter", nonce="n1", kind="adapter", phase="queued", action=object(), adapter_completion=completion)
    click = dict(nonce=None, label="x", screen="s", _target_activation=dict(hover_owned=True)) if hovered else None
    _snc_cancel_native_actions(pending, click=click)
    assert steps == [dict(reason="timeline_superseded", target_hovered=hovered, execution_applied=hovered)]


def test_cancelled_queued_act_without_hover_is_refusal() -> None:
    from vnflight.action_outcome import action_verdict

    (receipt,), _ = _snc_cancel_native_actions(click=dict(nonce="a1", label="x", screen="s"))
    assert receipt["execution_applied"] is False
    assert action_verdict(dict(receipt, delivery="sent", transaction_state="failed")).kind == "refused"


def test_replaced_queued_act_is_published_refusal() -> None:
    import ast as py_ast

    node = next(
        n for n in py_ast.walk(parse_shim_python())
        if isinstance(n, py_ast.FunctionDef) and n.name == "_vnf_execute_native_action_once"
    )
    text = py_ast.unparse(node)
    assert "_vnf_refusal(reason='replaced_before_execution', error=error)" in text
    assert "_vnf_refusal(reason='replaced_before_execution', error='Queued command was replaced" in text


@pytest.mark.parametrize(
    "function,reason",
    [
        ("_vnf_cmd_load", "save_slot_not_found"),
        ("_vnf_cmd_load", "load_error"),
        ("_vnf_cmd_save", "existing_saves_unverifiable"),
        ("_vnf_save_backend_refusal", "save_backend_unverifiable"),
        ("_vnf_quick_save_backend_refusal", "save_backend_unverifiable"),
    ],
)
def test_load_and_save_refusals_use_refusal_constructor(function: str, reason: str) -> None:
    import ast as py_ast
    from vnflight.shim_schema import reason_category

    node = next(
        n for n in py_ast.walk(parse_shim_python())
        if isinstance(n, py_ast.FunctionDef) and n.name == function
    )
    built = {
        kw.value.value
        for call in py_ast.walk(node)
        if isinstance(call, py_ast.Call) and isinstance(call.func, py_ast.Name) and call.func.id == "_vnf_refusal"
        for kw in call.keywords
        if kw.arg == "reason" and isinstance(kw.value, py_ast.Constant)
    }
    assert reason in built and reason_category(reason) == "refused"


@pytest.mark.parametrize("version", WAIT_SDK)
def test_mouse_only_dismiss_follows_reroute_and_modifier_passes_returns_true(version: str) -> None:
    from shim_spec_helpers import advance_keyboard, advance_pause

    mouse_only = {"dismiss": ["mouseup_1"], "button_select": ["mouseup_1"]}
    p = wait_model(version)
    advance_keyboard(p, mouse_only)

    class Jump(Exception):
        pass

    p.ns["_VNF_CONTROL_EXCEPTIONS"] = p.ns["_VNF_CONTROL_EXCEPTIONS"] + (Jump,)

    class RerouteRoot:
        def event(self, ev, x, y, st):
            raise Jump("caught")

    with pytest.raises(Jump):
        advance_pause(p, RerouteRoot())
    assert [r["success"] for r in p.receipts] == [True]

    p2 = wait_model(version)
    advance_keyboard(p2, {"dismiss": ["shift_K_RETURN"], "button_select": ["mouseup_1"]})

    class Passes:
        def event(self, ev, x, y, st):
            return None

    assert advance_pause(p2, Passes()) is True


def test_click_through_root_answering_branch_and_declined_release_unconfirmed_fields() -> None:
    from shim_spec_helpers import Event, click_helpers

    ns, *_ = click_helpers()

    class IgnoreEvent(Exception):
        pass

    scene, focus_api = NS(focused=None), NS(argument=None)
    context = NS(scene_lists=scene)
    pg = NS(MOUSEBUTTONDOWN=5, MOUSEBUTTONUP=6, event=NS(Event=lambda kind, **f: Event(type=kind, **f)))
    ns["renpy"] = NS(
        game=NS(context=lambda: context),
        display=NS(behavior=NS(pygame=pg), focus=focus_api, core=NS(IgnoreEvent=IgnoreEvent)),
    )
    focus = NS(x=0, y=0, w=10, h=10, arg=None)

    class Answering:
        def event(self, ev, x, y, st):
            if ev.type == pg.MOUSEBUTTONDOWN:
                raise IgnoreEvent()
            return "value"

    assert ns["_vnf_click_through_root"](object(), (Answering(), focus)) == (True, True, "value")

    e = modal_engine()
    root = e.add("owned_shop", label="Sell")
    widget = root.child
    e.ns["renpy"].display.behavior = NS(Button=type(widget), pygame=None)
    e.ns["_vnf_button_event_overridden"] = lambda w: w is widget
    e.ns["_vnf_click_root_target"] = lambda w, owner: ("root", "focus")
    e.ns["_vnf_click_through_root"] = lambda w, target: (True, False, None)
    receipts: list[dict] = []
    push = e.ns["_vnf_client"].push_event

    def record(event, *args, **kwargs):
        receipts.append(event)
        return push(event, *args, **kwargs)

    e.ns["_vnf_client"].push_event = record
    e.publish()
    e.act("owned_shop:Sell")
    final = [r for r in receipts if r.get("nonce") == "owned-act" and "success" in r][-1]
    assert final["success"] is False and final["reason"] == "click_outcome_unconfirmed"
    assert final["execution_applied"] is True and final["mutation_may_have_applied"] is True
    assert final["retry_safe"] is False and "nothing happened" not in final["error"]


def test_fault_after_partial_typing_reports_partial_outcome_and_redacts_text() -> None:
    from shim_spec_helpers import _WidthInput, faulting_input_attempt

    widget = _WidthInput(200)
    delivery = {"accepted": True, "input_nonce": "n-1", "text": "Max", "submitted": False}
    ns = load_shim_functions(
        "_vnf_show_input_text",
        "_vnf_constrain_input_text",
        namespace={
            "_vnf_find_input_widget": lambda: widget,
            "_vnf_synthetic_input_req": None,
            "_vnf_request": NS(input_delivery=delivery),
            "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS())),
        },
    )
    ns["_vnf_input_observation_current"] = lambda: True
    assert ns["_vnf_show_input_text"]("Ma") is True
    assert widget.content == "Ma" and widget.changes == ["Ma"]
    events, _request, scope = faulting_input_attempt(delivery)[:3]
    resolved, = [e for e in events if e["type"] == "input_resolved"]
    assert resolved["success"] is False
    assert "not entered" not in resolved["reason"] and "partly typed" in resolved["reason"]
    assert "Max" not in repr(resolved) and "Ma" not in resolved["reason"]
    assert scope.request_id is None


def test_superseded_local_menu_repair_cannot_claim_remote_resync() -> None:
    from shim_spec_helpers import run_dispatched_shim_command, shim_resync_dispatch_namespace

    pushed = []
    ns, runtime, _ = shim_resync_dispatch_namespace(lambda event, **kw: pushed.append(dict(event)), False)
    reads = []
    ns['_vnf_thread'] = lambda target, **kw: NS(start=lambda: reads.append(target))
    ns['_vnf_event'] = lambda: NS(is_set=lambda: False, wait=lambda timeout: False, set=lambda: None)
    ns['_vnf_cmd_resync']('resync', None)
    first = runtime.resync_read
    assert first is not None
    ns['_vnf_current_menu_context'][0] = dict(first['ctx'], req_id='replacement')
    run_dispatched_shim_command(ns, runtime, 'resync', 'remote')
    assert not pushed and 'remote' not in ns['_vnf_command_result_cache']
    second = runtime.resync_read
    assert second is not first and len(reads) == 2
    ns['_vnf_client']._get = lambda path: {'pending': {'id': 'replacement'}}
    reads[1]()
    second['done'].is_set = lambda: True
    ns['_vnf_finish_resync_read']()
    receipt, = pushed
    assert receipt['nonce'] == 'remote' and receipt['success']
    reads[0]()
    ns['_vnf_finish_resync_read']()
    assert pushed == [receipt]
