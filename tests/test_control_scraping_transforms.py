"""Regressions for losing controls and unsafe mod transform outcomes."""

import ast
import re
from types import SimpleNamespace as NS
import traceback

import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node


def test_equal_label_buttons_keep_distinct_displayable_identities():
    transform = load_shim_functions("_vnf_transform_drop_duplicate_buttons")[
        "_vnf_transform_drop_duplicate_buttons"]
    buttons = [dict(label="Buy", actions=["Function"], action_strs=[],
                    _displayable=object(), item=item)
               for item in ("sword", "shield", "potion")]
    # The same widget walked a second time should disappear, but another
    # widget with exactly the same text/action class is a distinct control.
    duplicate = dict(buttons[1])
    screens = [dict(buttons=buttons + [duplicate])]
    assert transform(screens)[0]["buttons"] == buttons


def test_buttons_without_private_widget_references_are_not_merged():
    transform = load_shim_functions("_vnf_transform_drop_duplicate_buttons")[
        "_vnf_transform_drop_duplicate_buttons"]
    buttons = [dict(label="Use", actions=["Function"]),
               dict(label="Use", actions=["Function"])]
    assert transform([dict(buttons=buttons)])[0]["buttons"] == buttons


@pytest.mark.parametrize("bad_result", [None, False, {}, "broken", [None]])
def test_bad_transform_return_keeps_frame_and_runs_following_transform(bad_result):
    logs, following_inputs = [], []
    frame = [dict(_tag="shop", buttons=[], texts=["Shop"])]

    def invalid(data):
        data[0]["texts"].append("Item")
        return bad_result

    def following(data):
        following_inputs.append(list(data[0]["texts"]))
        data[0]["texts"].append("Price")
        return data

    ns = load_shim_functions("_vnf_apply_screen_transforms", namespace={
        "_vnf_screen_transforms": [(1, invalid), (2, following)],
        "_VNF_CONTROL_EXCEPTIONS": (), "vnf_player": NS(debug=False),
        "_vnf_log": logs.append, "_vnf_tb_module": traceback,
    })
    result = ns["_vnf_apply_screen_transforms"](frame)
    assert result is not frame and result[0] is not frame[0]
    assert following_inputs == [["Shop"]]  # Rejected mutations do not escape.
    assert result == [dict(_tag="shop", buttons=[], texts=["Shop", "Price"],
                           choices=[], value_map={})]
    assert frame == [dict(_tag="shop", buttons=[], texts=["Shop"])]
    assert logs and "invalid" in logs[0]


def test_transform_native_control_flow_is_not_swallowed():
    class NativeJump(Exception):
        pass

    def jump(data):
        raise NativeJump()

    ns = load_shim_functions("_vnf_apply_screen_transforms", namespace={
        "_vnf_screen_transforms": [(1, jump)],
        "_VNF_CONTROL_EXCEPTIONS": (NativeJump,), "vnf_player": NS(debug=False),
        "_vnf_log": lambda message: None, "_vnf_tb_module": traceback,
    })
    with pytest.raises(NativeJump):
        ns["_vnf_apply_screen_transforms"]([])


def test_transform_exception_is_logged_without_debug_and_other_passes_continue():
    def broken(data):
        data[0]["texts"].append("Rejected mutation")
        raise ValueError("broken mod")

    logs, seen = [], []
    frame = [dict(_tag="map")]

    def next_pass(data):
        seen.append(data)
        return data

    ns = load_shim_functions("_vnf_apply_screen_transforms", namespace={
        "_vnf_screen_transforms": [(1, broken), (2, next_pass)],
        "_VNF_CONTROL_EXCEPTIONS": (), "vnf_player": NS(debug=False),
        "_vnf_log": logs.append, "_vnf_tb_module": traceback,
    })
    result = ns["_vnf_apply_screen_transforms"](frame)
    expected = [dict(_tag="map", texts=[], choices=[], buttons=[], value_map={})]
    assert result == expected and seen == [expected]
    assert result is not frame and seen[0] is not frame
    assert frame == [dict(_tag="map")]
    assert logs[0] == "Adapter screen_transform 'broken' failed: ValueError"
    assert len(logs) == 2 and "broken mod" in logs[1]


def test_every_inventory_capture_goes_through_the_guard():
    module = parse_shim_python()
    callers = []
    for function in module.body:
        if isinstance(function, ast.FunctionDef):
            for call in ast.walk(function):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "_vnf_get_inventory_stats"):
                    callers.append(function.name)
    assert callers == ["_vnf_capture_inventory_stats"]


@pytest.mark.parametrize("result", [None, ([], []), ({}, {}), ([], {}, 1)])
def test_invalid_inventory_override_cannot_break_the_menu(result):
    logs = []
    ns = load_shim_functions("_vnf_capture_inventory_stats", namespace={
        "_vnf_get_inventory_stats": lambda: result,
        "_VNF_CONTROL_EXCEPTIONS": (), "_vnf_log": logs.append,
        "_vnf_tb_module": traceback,
    })
    assert ns["_vnf_capture_inventory_stats"]() == (None, None)
    assert len(logs) == 2 and logs[0].startswith("Adapter inventory_stats ")
    assert "Inventory/stats hook failed" in logs[1]


def test_inventory_override_errors_are_isolated_but_native_jumps_propagate():
    class NativeJump(Exception):
        pass

    error = [ValueError("broken mod")]

    def hook():
        raise error[0]

    logs = []
    ns = load_shim_functions("_vnf_capture_inventory_stats", namespace={
        "_vnf_get_inventory_stats": hook,
        "_VNF_CONTROL_EXCEPTIONS": (NativeJump,), "_vnf_log": logs.append,
        "_vnf_tb_module": traceback,
    })
    assert ns["_vnf_capture_inventory_stats"]() == (None, None)
    assert logs[0] == "Adapter inventory_stats 'hook' failed: ValueError"
    assert len(logs) == 2 and "broken mod" in logs[1]
    error[0] = NativeJump()
    with pytest.raises(NativeJump):
        ns["_vnf_capture_inventory_stats"]()


def scrape_publication_gate(source, kind):
    # Execute the actual scraper gate, including its unchanged-frame return.
    # Pretend the display tree has been sampled; network publication is recorded.
    fn = function_node(parse_shim_python(), "_vnf_scrape_visible_screens")
    assignments = {node.targets[0].id: node for node in ast.walk(fn)
                   if isinstance(node, ast.Assign) and len(node.targets) == 1
                   and isinstance(node.targets[0], ast.Name)}
    gate = next(node for node in fn.body if isinstance(node, ast.If)
                and ast.unparse(node.test) == "content_hash == _vnf_runtime._vnf_last_visible_scrape_hash")
    body = [assignments[key] for key in (
        "_snapshot_texts", "_snapshot_signature", "_snapshot_changed", "_surface_buttons",
        "btn_sigs", "_input_sig", "_timer_id", "content_key", "content_hash")]
    # Include the scan-to-scan evidence assignments immediately before the gate.
    body += fn.body[fn.body.index(assignments["content_hash"]) + 1:fn.body.index(gate) + 1]
    body += [ast.Return(value=ast.Name(id="content_hash", ctx=ast.Load()))]
    wrapper = ast.FunctionDef(name="sample", args=ast.arguments(posonlyargs=[], args=[],
                             kwonlyargs=[], kw_defaults=[], defaults=[]),
                             body=body, decorator_list=[])
    published = []
    ns = dict(_vnf_context_token=lambda: 'owned-context', _vnf_current_menu_context=[None],
        _VNF_NATIVE_DICT_TYPE=dict, all_data={"texts": [], "choices": [], "buttons": [dict(
        label="Confirm", source="button", actions=["Return"], is_disabled=True)]},
        categorized_texts={"credits": ["Ada"]}, _inventory_sig=(), _stats_sig=(),
        _playback_sig=(), _playback_now={}, _visual_sig=None, _timer_now=None, _vnf_json_module=__import__('json'), _at_mm=False, _vnf_autoskip=NS(resolve_value=None,
            ready=False, resolve_owner=None, resolve_timeline=None),
        _vnf_runtime=NS(_vnf_last_visible_scrape_hash=None, _vnf_consecutive_unchanged_scrapes=0,
                        _vnf_last_snapshot_texts=(), _vnf_current_interactions=[dict(
                            id='confirm', source=source, type=kind, binding_revision=1)]),
        _scrape_interactions=[dict(id='confirm', source=source, type=kind, binding_revision=1)],
        _snapshot_available=True, vnf_player=NS(scrape_screens=True),
        force=False, per_screen=[], modal_screens=[], _overlay_active=False,
        scraped_screens=["owned"], _title_flag=False,
        _scrape_inventory_stats=None,
        _vnf_push_game_state=lambda *a, **kw: published.append(True),
        # No prompt screen here, so no new showing is due.
        _vnf_prompt_screen_tags=lambda *a, **kw: [],
        _vnf_prompt_body_due_tags=lambda *a, **kw: [], _vnf_prompt_bodies_shown=[],
        _vnf_emit_prompt_story=lambda *a, **kw: None, _vnf_current_interaction=lambda: None,
        _text_sources=[], _vnf_last_scrape_text_pairs=[])
    # The gate now reads the canonical action projection, prepared once earlier
    # in the same scrape. Execute its real button projection for every sample,
    # so sensitivity changes are read from the current surface, not a frozen copy.
    ns["_action_surface"] = dict(actions=ns["all_data"]["buttons"],
                                 interactions=ns["_scrape_interactions"])
    ns["_vnf_surface_screen_buttons"] = load_shim_functions(
        "_vnf_surface_screen_buttons")["_vnf_surface_screen_buttons"]
    exec(compile(ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[])),
                 "<actual-scraper-gate>", "exec"), ns)
    return ns, published


@pytest.mark.parametrize('source,kind', [('button', 'choice'), ('input', 'drag'), ('input', 'bar')])
def test_sensitivity_and_categorized_text_changes_reach_publication_gate(source, kind):
    ns, published = scrape_publication_gate(source, kind)
    initial = ns["sample"]()
    # The full publication (screen_content) of this content went out.
    ns["_vnf_runtime"]._vnf_last_visible_scrape_hash = initial
    ns["_vnf_runtime"].published_surface_key = initial[0]
    assert ns["sample"]() is None and published == [True]
    assert ns["sample"]() is None and published == [True]
    # Binding-only updates republish the selected-row evidence without changing
    # presentation identity. Once publication catches up, another stable scrape
    # must not publish again. The fixture stubs only the outbound publisher.
    ns['_scrape_interactions'][0]['binding_revision'] = 2
    assert ns['sample']() is None and published == [True, True]
    assert ns['_vnf_runtime']._vnf_last_visible_scrape_hash == initial
    ns['_vnf_runtime']._vnf_current_interactions = [dict(ns['_scrape_interactions'][0])]
    assert ns['sample']() is None and published == [True, True]
    ns["all_data"]["buttons"][0]["is_disabled"] = False
    enabled = ns["sample"]()
    assert enabled is not None and enabled != initial
    ns["_vnf_runtime"]._vnf_last_visible_scrape_hash = enabled
    ns["_vnf_runtime"].published_surface_key = enabled[0]
    ns["categorized_texts"]["credits"].append("Bert")
    assert ns["sample"]() not in (None, initial, enabled)


def _text_namespace():
    return dict(renpy=NS(text=NS(extras=NS(filter_text_tags=lambda text, **kw:
                    re.sub(r"\{[^}]*\}", "", text))),
                substitutions=NS(substitute=lambda text, **kw: (
                    text.replace("[item]", "{color=#fff}Sword{/color}"), True)),
                exports=NS(is_sensitive=lambda action: True)),
                vnf_player=NS(debug=False), basestring=str)


def test_substituted_tags_are_removed_from_dialogue_and_menu_labels():
    ns = load_shim_functions("_vnf_substitute", "_vnf_clean_event_text",
                             namespace=_text_namespace())
    assert ns["_vnf_clean_event_text"]("Buy [item]") == "Buy Sword"
    menu = function_node(parse_shim_python(), "_vnf_make_menu_wrapper")
    cleaner = next(node for node in ast.walk(menu)
                   if isinstance(node, ast.FunctionDef) and node.name == "_clean_label")
    exec(compile(ast.Module(body=[cleaner], type_ignores=[]), "<menu-label>", "exec"), ns)
    assert ns["_clean_label"]("Buy [item]") == "Buy Sword"


def test_literal_angle_brackets_survive_walk_and_executor_label_lookup():
    ns = load_shim_functions("_vnf_substitute", "_vnf_labelize_action_identifier",
        "_vnf_action_label_hint", "_vnf_button_subtree", "_vnf_button_label",
        "_vnf_walk_screen", "_vnf_collect_button_actions", namespace=_text_namespace())

    class Image:
        def __str__(self):
            return "Image"

    class Text:
        def __init__(self, text):
            self.text = [Image(), text]

    class FilePagePrevious:
        pass

    class Button:
        def __init__(self, text):
            self.children = [Text(text)]
            self.child = self.children[0]  # Native Window/Button's drawn child.
            self.action = FilePagePrevious()

        def is_sensitive(self):
            return True

    class Fixed:
        children = [Button("<"), Button(">"), Button("<< Back"),
                    Text("<3 Love, Mom"), Text("[item]")]

    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    tree = Fixed()
    ns["_vnf_walk_screen"](tree, data)
    # Text.text is the engine's rendered value. A literal escaped [item]
    # survives scraping even when the raw substitution scope contains item.
    assert data["texts"] == ["<3 Love, Mom", "[item]"]
    assert [b["label"] for b in data["buttons"]] == ["<", ">", "<< Back"]
    found = []
    ns["_vnf_collect_button_actions"](tree, found, "file_slots")
    assert [button[2] for button in found] == ["<", ">", "<< Back"]
