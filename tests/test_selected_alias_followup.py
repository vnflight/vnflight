"""Engine selection through real emitters; alias ownership through real resolvers."""
import ast
from copy import deepcopy
import json
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import example, given, settings, strategies as st

from test_shim_static import function_node, load_shim_functions, parse_shim_python
import test_shim_static
from vnflight.format import _resolve_label_interaction
from vnflight.settle import screen_signature


ENGINES = json.loads((Path(__file__).parent / "fixtures/engine_button_selection.json").read_text())["engines"]
parse_shim_python = lru_cache(maxsize=1)(parse_shim_python)
function_node = lru_cache(maxsize=None)(function_node)


@pytest.fixture(autouse=True)
def cached_read_only_shim_ast(monkeypatch):
    # Generated cases execute fresh namespaces, but need not repeatedly parse
    # and search the same large shim. Neither helper rewrites the source AST.
    import shim_loader
    import shim_spec_helpers

    for target in (shim_loader, shim_spec_helpers, test_shim_static):
        monkeypatch.setattr(target, "parse_shim_python", parse_shim_python)
        monkeypatch.setattr(target, "function_node", function_node)


class Action:
    def __init__(self, value=False):
        self.value = value

    def get_selected(self):
        return self.value


class SelectedIf(Action):
    pass


class DerivedSelectedIf(SelectedIf):
    pass


class Text:
    def __init__(self, text):
        self.text = [text]


def engine_button(engine, action, selected=None):
    # Both methods are verbatim engine source, not a second implementation
    # of SelectedIf/list/override semantics in this test.
    namespace = {"renpy": NS(ui=NS(Action=Action), store=NS(SelectedIf=SelectedIf))}
    exec("\n".join(engine["action_source"]), namespace)
    button_namespace = dict(namespace)
    exec("\n".join(engine["button_source"]), button_namespace)
    method = button_namespace["is_selected"]
    button_namespace["is_selected"] = namespace["is_selected"]
    Button = type("Button", (), {
        "is_selected": method,
        "is_sensitive": lambda self: True,
    })
    button = Button()
    button.action, button.selected = action, selected
    button.children = [Text("About")]
    button.child = button.children[0]
    return button


def shim():
    quote_map = next(node.value for node in parse_shim_python().body
                     if isinstance(node, ast.Assign)
                     and any(isinstance(target, ast.Name) and target.id == "_VNF_QUOTE_MAP"
                             for target in node.targets))
    return load_shim_functions(
        "_vnf_walk_screen", "_vnf_button_subtree", "_vnf_button_label",
        "_vnf_build_action_list", "_vnf_build_interactions", "_vnf_categorize_action",
        "_vnf_fact_moves_story", "_vnf_action_is_playback_control", "_vnf_story_reads_on", "_vnf_button_is_playback_control",
        "_vnf_normalize_quotes", "_vnf_normalize_focus_label",
        "_vnf_resolve_act_interaction", "_vnf_cmd_act", "_vnf_act_candidate_desc",
        namespace={
            "vnf_player": NS(debug=False), "_vnf_substitute": lambda text: text,
            "_VNF_QUOTE_MAP": ast.literal_eval(quote_map),
            "_vnf_action_label_hint": lambda action: "",
            "_VNF_STANDARD_CHOICE_KEYS": frozenset({"label", "disabled", "caption", "index"}),
            "_vnf_alias_providers": [], "_vnf_pipeline_shared": {},
            "_VNF_SCREEN_CATEGORIES": {}, "_VNF_NAV_ACTIONS": frozenset({"ShowMenu"}),
            "_VNF_QUICK_FILE_ACTIONS": frozenset(), "_VNF_FILE_SLOT_SCREENS": frozenset(),
            "renpy": NS(store=NS(), text=NS(extras=NS(filter_text_tags=lambda text, **kw: text)),
                        exports=NS(is_sensitive=lambda action: True)),
        })


def emit_button(namespace, button, emitter):
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    if emitter == "tree":
        namespace["_vnf_walk_screen"](button, data)
    else:
        # Execute the actual complete fallback producer, including its row
        # construction. The rest of the screen scraper is unrelated here.
        scrape = function_node(parse_shim_python(), "_vnf_scrape_visible_screens")
        definitions = [node for node in scrape.body if isinstance(node, ast.FunctionDef)
                       and node.name in {"_vnf_get_button_label", "_vnf_needs_focus_button_fallback",
                                         "_vnf_focus_fallback_existing_widgets"}]
        decision = next(node for node in scrape.body if isinstance(node, ast.Assign)
                        and getattr(node.targets[0], "id", None) == "_focus_fallback_full")
        producer = next(node for node in scrape.body if isinstance(node, ast.If)
                        and "_focus_fallback_full" in ast.unparse(node.test))
        namespace.update(all_data=data, per_screen=[], _generic_game_menu_active=False, _input_snapshot=None,
                         _vnf_focus_snapshot_is_current=lambda: True,
                         _vnf_get_focus_screen_name=lambda focus: "menu",
                         _vnf_button_locator=lambda *args, **kwargs: None)
        method = getattr(button, "is_selected", None)
        engine_action_selection = getattr(method, "__globals__", {}).get("is_selected", lambda action: False)
        namespace["renpy"].display.focus = NS(focus_list=[NS(widget=button)])
        namespace["renpy"].display.behavior.is_selected = engine_action_selection
        exec(compile(ast.fix_missing_locations(ast.Module(
            body=definitions + [decision, producer], type_ignores=[])), "<focus-emitter>", "exec"), namespace)
    assert len(data["buttons"]) == 1
    return data["buttons"][0]


leaf = st.tuples(st.sampled_from(["Action", "SelectedIf", "DerivedSelectedIf", "Pretender"]),
                 st.one_of(st.none(), st.booleans()))
action_trees = st.recursive(leaf, lambda child: st.lists(child, min_size=0, max_size=4), max_leaves=10)


def make_action(spec):
    if isinstance(spec, list):
        return [make_action(item) for item in spec]
    name, value = spec
    if name == "Pretender":
        # Same class name is insufficient: the engine uses isinstance.
        return type("SelectedIf", (), {"get_selected": lambda self: value})()
    return {"Action": Action, "SelectedIf": SelectedIf, "DerivedSelectedIf": DerivedSelectedIf}[name](value)


@pytest.mark.parametrize("engine", ENGINES, ids=lambda entry: entry["version"])
@pytest.mark.parametrize("emitter", ["tree", "focus"])
@settings(max_examples=45, deadline=None)
@example(spec=[("Action", False), ("Action", True)], override=None)
@example(spec=[("Action", True), ("DerivedSelectedIf", False)], override=None)
@example(spec=[("SelectedIf", False), ("SelectedIf", True)], override=None)
@given(spec=action_trees, override=st.one_of(st.none(), st.booleans()))
def test_emitted_selection_matches_actual_engine_method(engine, emitter, spec, override):
    button = engine_button(engine, make_action(spec), override)
    expected = bool(button.is_selected())
    namespace = shim()
    row = emit_button(namespace, button, emitter)
    assert row["is_selected"] is expected
    actions, _ = namespace["_vnf_build_action_list"]([], [row], [])
    interactions = namespace["_vnf_build_interactions"](actions)
    assert interactions[0]["is_selected"] is expected
    # Ordinary selected toggles/actions stay available.
    assert interactions[0]["disabled"] is False
    original = screen_signature({"buttons": [row], "interactions": interactions})
    button.selected = not expected
    updated = emit_button(namespace, button, emitter)
    assert updated["is_selected"] is (not expected)
    assert screen_signature({"buttons": [updated], "interactions": interactions}) != original


@pytest.mark.parametrize("engine", ENGINES, ids=lambda entry: entry["version"])
@pytest.mark.parametrize("emitter", ["tree", "focus"])
@pytest.mark.parametrize("selected,action_selected", [(True, False), (False, True), (None, True), (None, False)])
def test_showmenu_admission_uses_action_selection_not_visual_override(engine, emitter, selected, action_selected):
    ShowMenu = type("ShowMenu", (Action,), {})
    button = engine_button(engine, ShowMenu(action_selected), selected)
    namespace = shim()
    row = emit_button(namespace, button, emitter)
    # Admission owns the locator captured by a complete screen publication.
    # The focused emitter fixture above deliberately omits native discovery.
    from test_visible_action_scrape import NativeScreen, native_screen_roots
    exec(compile(ast.Module(body=[function_node(parse_shim_python(), name) for name in
        ('_vnf_button_locator', '_vnf_collect_button_actions')], type_ignores=[]),
        '<native publication evidence>', 'exec'), namespace)
    root = NativeScreen(button)
    native_screen_roots(namespace, lambda: [('menu', root)])
    row['screen'] = 'menu'
    row['_native_locator'] = namespace['_vnf_button_locator'](button, 'menu')
    actions, _ = namespace["_vnf_build_action_list"]([], [row], [])
    interaction = namespace["_vnf_build_interactions"](actions)[0]
    expected = bool(button.is_selected())
    assert interaction["is_selected"] is expected
    assert interaction["disabled"] is action_selected
    assert interaction["index"] == (None if action_selected else 1)
    events, queued = [], []
    namespace["vnf_player"].observation_delay_clicks = False
    namespace["_vnf_client"] = NS(push_event=events.append)
    namespace["_vnf_queue_native_click"] = lambda action, *args, **kwargs: queued.append(action)
    namespace["_vnf_cmd_act"]("act", {"id": interaction["id"], "nonce": "showmenu"})
    assert len(events) == 1
    assert events[0]["success"] is (not action_selected)
    assert queued == ([] if action_selected else [button.action])


def test_missing_or_failing_custom_widget_selection_does_not_abort_emission():
    namespace = shim()
    # A custom button is an SDK Button subclass; a similarly named arbitrary
    # object correctly has no native clickable identity.
    text = Text("About")
    widget = type("CustomButton", (namespace["renpy"].display.behavior.Button,), {
        "action": Action(), "children": [text], "child": text})()
    for emitter in ("tree", "focus"):
        assert emit_button(namespace, widget, emitter)["is_selected"] is False
    def failing():
        raise ValueError("custom selected property failed")
    widget.is_selected = failing
    for emitter in ("tree", "focus"):
        assert emit_button(namespace, widget, emitter)["is_selected"] is False


@settings(max_examples=50, deadline=None)
@given(order=st.permutations([0, 1, 2, 3]), owners=st.sets(st.integers(0, 3)), duplicate=st.booleans())
def test_alias_candidate_model_is_order_independent_and_preserves_ids(order, owners, duplicate):
    namespace = shim()
    def aliases(interactions):
        for interaction in interactions:
            number = int(interaction["id"].split(":")[-1])
            if number in owners:
                interaction["aliases"] = ["Royal Demeanor"] * (2 if duplicate else 1)
        return interactions
    namespace["_vnf_alias_providers"] = [(1, aliases)]
    actions = [dict(source="button", label="Schedule %d" % i, id="schedule:%d" % i,
                    screen="schedule", actions=["SetVariable"], index=i+1) for i in order]
    rows = namespace["_vnf_build_interactions"](actions)
    resolve = namespace["_vnf_resolve_act_interaction"]
    matched, ambiguous = resolve({"label": "Royal Demeanor"})
    expected = {"schedule:%d" % i for i in owners}
    assert ({matched["id"]} if matched else {row["id"] for row in ambiguous or []}) == expected
    assert (matched is not None) == (len(expected) == 1)
    public = _resolve_label_interaction("Royal Demeanor", rows)
    assert public.matched == matched
    assert {row["id"] for row in public.ambiguous or []} == {row["id"] for row in ambiguous or []}
    for row in rows:
        assert resolve({"id": row["id"]}) == (row, None)
        assert resolve({"label": row["id"]}) == (row, None)
    assert resolve({"id": "missing", "label": "Royal Demeanor"}) == (None, None)
    assert resolve({"label": "Unknown alias"}) == (None, None)
    if len(owners) > 1:
        events = []
        namespace["_vnf_client"] = NS(push_event=events.append)
        namespace["_vnf_cmd_act"]("act", {"label": "Royal Demeanor"})
        assert len(events) == 1 and events[0]["success"] is False
        assert "matches more than one thing" in events[0]["error"]
        assert namespace["_vnf_native_action_queue"] is None


def test_alias_label_collision_refuses_but_exact_identity_keeps_priority():
    namespace = shim()
    def aliases(rows):
        rows[0]["aliases"] = ["Evening", "evening-id"]
        return rows
    namespace["_vnf_alias_providers"] = [(1, aliases)]
    rows = namespace["_vnf_build_interactions"]([
        dict(source="button", label="Morning", id="morning-id", actions=["SetVariable"]),
        dict(source="button", label="Evening", id="evening-id", actions=["SetVariable"]),
    ])
    resolve = namespace["_vnf_resolve_act_interaction"]
    assert resolve({"label": "  EVENING  "}) == (None, rows)
    assert resolve({"id": "evening-id"}) == (rows[1], None)
    assert resolve({"label": "evening-id"}) == (rows[1], None)
    assert _resolve_label_interaction("Evening", rows).ambiguous == rows
    # Malformed/old internal indexes must not turn string containment into
    # candidate ownership when the map now promises a sequence of exact IDs.
    namespace["_vnf_interaction_aliases"]["unknown"] = "prefix-morning-id"
    assert resolve({"label": "unknown"}) == (None, None)


def test_retained_alias_candidates_remain_native_under_revertable_literals():
    class RevertableList(list):
        pass

    class EngineListLiterals(ast.NodeTransformer):
        def visit_List(self, node):
            self.generic_visit(node)
            return ast.copy_location(ast.Call(
                func=ast.Name(id="RevertableList", ctx=ast.Load()),
                args=[ast.Tuple(elts=node.elts, ctx=ast.Load())], keywords=[]), node)

    namespace = shim()
    namespace["RevertableList"] = RevertableList
    # Model Ren'Py's literal conversion only in the real builder. The nested
    # retained values must be native; transient local lists may be revertable.
    builder = deepcopy(function_node(parse_shim_python(), "_vnf_build_interactions"))
    builder = EngineListLiterals().visit(builder)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[builder], type_ignores=[])),
                 "<renpy-list-literals>", "exec"), namespace)
    def aliases(rows):
        for row in rows:
            row["aliases"] = ["Shared"]
        return rows
    namespace["_vnf_alias_providers"] = [(1, aliases)]
    namespace["_vnf_build_interactions"]([
        dict(source="button", label="Morning", id="morning", actions=["SetVariable"]),
        dict(source="button", label="Evening", id="evening", actions=["SetVariable"]),
    ])
    index = namespace["_vnf_interaction_aliases"]
    assert type(index) is dict
    assert index["shared"] == ["morning", "evening"]
    assert all(type(candidates) is list for candidates in index.values())
