"""Runtime paths behind normal-play findings: surfaces seen in ordinary play."""
import re
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight.action_surface import surface_overlay_state
from vnflight.client import actionable_state_snapshot
from vnflight.format import build_wait_data, format_wait_text


@pytest.mark.parametrize("result", [None, 0, "jump", "error"])
@pytest.mark.parametrize("published", [False, True])
def test_ast_menu_exit_owns_the_caption_even_without_a_display_menu(result, published):
    events, pending = [], [None]

    class Jump(Exception):
        pass

    ns = load_shim_functions(
        "_vnf_ast_menu_execute_hook", "_vnf_stage_menu_caption",
        "_vnf_attach_pending_menu_caption", "_vnf_commit_pending_menu_caption",
        "_vnf_flush_pending_menu_caption",
        namespace={"_vnf_pending_menu_caption": pending, "_vnf_raw_menu_items": [None],
                   "_vnf_client": NS(push_event=events.append),
                   "renpy": NS(config=NS(say_menu_text_filter=None)),
                   "_VNF_CONTROL_EXCEPTIONS": (Jump,)})

    def original(menu):
        ns["_vnf_stage_menu_caption"]({"type": "narration", "text": "Nothing left to ask."})
        if published:
            choices = [{"label": "Leave", "index": 1}]
            ns["_vnf_attach_pending_menu_caption"](choices)
            events.append({"type": "choice_request", "choices": choices})
            ns["_vnf_commit_pending_menu_caption"]()
        if result == "jump":
            raise Jump("game jump")
        if result == "error":
            raise ValueError("game error")
        return result

    ns["_vnf_orig_ast_menu_execute"] = original
    menu = NS(items=[("Nothing left to ask.", True, None), ("Ask", "False", [object()])])
    if result in ("jump", "error"):
        with pytest.raises(Jump if result == "jump" else ValueError):
            ns["_vnf_ast_menu_execute_hook"](menu)
    else:
        assert ns["_vnf_ast_menu_execute_hook"](menu) == result
    assert pending == [None]
    assert len(events) == 1
    if not published:
        assert events[0] == {"type": "narration", "text": "Nothing left to ask."}
    choices = [{"label": "Fight", "index": 1}, {"label": "Flee", "index": 2}]
    ns["_vnf_attach_pending_menu_caption"](choices)
    assert [row["label"] for row in choices] == ["Fight", "Flee"]


def text_namespace(events):
    translations = {"Go north": "Đi về phía bắc", "Ask [name]": "Hỏi [name]",
                    "Three years later…": "Ba năm sau…"}
    calls = []

    def translate(value):
        calls.append(value)
        return translations.get(value, value)

    def substitute(value, force=False, translate=False):
        assert not translate  # Translation happens once, before interpolation.
        return value.replace("[name]", "Đinh").replace("[[", "["), True

    class Text:
        def __init__(self, text):
            self.text = [substitute(translate(text), force=True)[0]]

    class Transform:
        def __init__(self, child): self.child = child

    class ImageReference:
        def __init__(self, name, target): self.name, self.target = name, target

    class ParameterizedText:
        pass

    shown = {}
    def show(name, **kwargs):
        parts = tuple(name.split(" ", 1)) if isinstance(name, str) else name
        import ast
        node = kwargs.get("what")
        if node is None:
            prefix = parts
            while prefix and prefix not in renpy.display.image.images:
                prefix = prefix[:-1]
            node = Text(ast.literal_eval(" ".join(parts[len(prefix):])))
            node = ImageReference(parts, node)
        # The engine bypasses ImageReference for an explicit displayable.
        shown[parts[0]] = Transform(node)

    context = NS(scene_lists=NS(get_displayable_by_tag=lambda layer, tag: shown.get(tag)))

    renpy = NS(translation=NS(translate_string=translate), exports=NS(),
        game=NS(context=lambda: context, contexts=[context]),
        display=NS(transform=NS(Transform=Transform), image=NS(ImageReference=ImageReference,
            images={(tag,): ParameterizedText() for tag in ('text', 'vtext')})),
        substitutions=NS(substitute=substitute),
        text=NS(text=NS(Text=Text), extras=NS(filter_text_tags=lambda text, **kw: re.sub(r"(?<!\{)\{(?!\{)[^}]+\}", "", text))))
    renpy.text.extras.ParameterizedText = ParameterizedText
    ns = load_shim_functions("_vnf_player_visible_text", "_vnf_substitute", "_clean_label",
        "_vnf_observe_visual", namespace={"renpy": renpy,
                                         "_vnf_client": NS(push_event=lambda event, **kw: events.append(event) or object()),
                                         "_vnf_log": lambda text: None,
                                         "vnf_player": NS(enabled=True),
                                         "_vnf_request_screenshot": lambda *a: None,
                                         "native_show": show,
                                         "native_hide": lambda name: shown.pop(name, None)})
    return ns, calls


@pytest.mark.parametrize("raw,display", [("Go north", "Đi về phía bắc"),
    ("Ask [name]", "Hỏi Đinh"), ("Use [[array]", "Use [array]"), ("Untranslated", "Untranslated")])
def test_raw_menu_labels_translate_without_requiring_a_substitution(raw, display):
    ns, calls = text_namespace([])
    assert ns["_clean_label"](raw) == display
    assert calls == [raw]


@pytest.mark.parametrize("form", ["statement", "string_name", "python", "vtext"])
def test_layer_text_reaches_wait_as_a_distinct_story_occurrence(form):
    events = []
    ns, translated = text_namespace(events)
    if form in ("statement", "vtext"):
        args, kwargs = (("vtext" if form == "vtext" else "text", '"Three years later…"'),), {"what": None}
    elif form == "string_name":
        args, kwargs = ('text "Three years later…"',), {}
    else:
        display = ns["renpy"].text.text.Text("Three years later…")
        translated[:] = []
        args, kwargs = ("text",), {"what": display}
    ns["_vnf_call_visual"]("show", ns["native_show"], args, kwargs)
    ns["_vnf_call_visual"]("hide", ns["native_hide"], ("vtext" if form == "vtext" else "text",), {})
    ns["_vnf_call_visual"]("show", ns["native_show"], args, kwargs)
    captions = [event for event in events if event["type"] == "narration"]
    assert len(captions) == 2
    assert captions[0]["story_id"] != captions[1]["story_id"]
    assert all(event["text"] == "Ba năm sau…" and "extends" not in event for event in captions)
    assert translated == ([] if form == "python" else ["Three years later…"] * 2)
    data = build_wait_data(events)
    assert [row["text"] for row in data["story"]] == ["Ba năm sau…"] * 2
    assert format_wait_text(data)["text"].count("Ba năm sau…") == 2


def test_visual_observer_never_evaluates_nonliteral_game_expressions():
    events = []
    ns, translated = text_namespace(events)
    ns["_vnf_observe_visual"]("show", (("text", "game_function()"),), {})
    assert [event["type"] for event in events] == ["show"]
    assert translated == []


@pytest.mark.parametrize("substitute_enabled", [False, True])
def test_layer_text_observes_native_result_without_running_substitutions_again(substitute_enabled):
    events, reads, shown = [], [], []
    ns, translated = text_namespace(events)
    text_type = ns["renpy"].text.text.Text
    def original(*args, **kwargs):
        display = object.__new__(text_type)
        if substitute_enabled:
            reads.append(True)
        display.text = ["Count 1" if substitute_enabled else "Count [counter.value]"]
        shown[:] = [display]
    ns["renpy"].game.context().scene_lists.get_displayable_by_tag = lambda layer, tag: shown[0]
    # Any observation-time evaluation, including force=True, is forbidden.
    ns["renpy"].substitutions.substitute = lambda *a, **kw: pytest.fail("observer substituted text")
    ns["_vnf_call_visual"]("show", original, (("text", '"Count [counter.value]"'),), {})
    assert len(reads) == int(substitute_enabled)
    assert [e["text"] for e in events if e["type"] == "narration"] == shown[0].text
    assert translated == []


@pytest.mark.parametrize("child_caption", [None, "Child prompt"])
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("raw_consumed", [False, True])
def test_nested_hidden_menu_cannot_consume_or_resurrect_parent_caption(child_caption, reset, raw_consumed):
    events, pending, raw = [], [None], [None]
    ns = load_shim_functions("_vnf_ast_menu_execute_hook", "_vnf_stage_menu_caption",
        "_vnf_attach_pending_menu_caption", "_vnf_commit_pending_menu_caption",
        "_vnf_flush_pending_menu_caption", namespace={
            "_vnf_pending_menu_caption": pending, "_vnf_raw_menu_items": raw,
            "_vnf_client": NS(push_event=events.append),
            "renpy": NS(config=NS(say_menu_text_filter=None))})
    child = NS(items=[])
    def original(menu):
        if menu is child:
            assert pending == [None]
            if child_caption:
                ns["_vnf_stage_menu_caption"]({"type": "narration", "text": child_caption})
            if reset:
                ns["_vnf_runtime"].timeline_serial += 1
            return
        ns["_vnf_stage_menu_caption"]({"type": "narration", "text": "Parent prompt"})
        if raw_consumed:
            raw[0] = None  # display_menu consumed the AST rows before an adapter callback.
        parent_raw = raw[0]
        ns["_vnf_ast_menu_execute_hook"](child)
        assert raw[0] is (None if reset else parent_raw)
        choices = [{"label": "Parent choice", "index": 1}]
        ns["_vnf_attach_pending_menu_caption"](choices)
        assert [c["label"] for c in choices] == (["Parent choice"] if reset else ["Parent prompt", "Parent choice"])
        ns["_vnf_commit_pending_menu_caption"]()
    ns["_vnf_orig_ast_menu_execute"] = original
    ns["_vnf_ast_menu_execute_hook"](NS(items=[("Parent choice", True, [object()])]))
    assert [event["text"] for event in events] == ([child_caption] if child_caption else [])
    assert pending == [None] and raw == [None]


def test_legacy_text_overlay_is_visible_in_wait_story():
    data = build_wait_data([{"type": "text_overlay", "text": "Chapter two", "_seq": 1}])
    assert [row["text"] for row in data["story"]] == ["Chapter two"]


@pytest.mark.parametrize("covered", [False, True])
def test_canonical_coverage_overrides_partial_or_stale_screen_state(covered):
    gs = {"overlay_active": covered, "modal_screens": ["confirm"] if covered else [], "interactions": []}
    screen = {"overlay_active": not covered, "modal_screens": [] if covered else ["old_confirm"]}
    assert surface_overlay_state(gs, screen) == (covered, gs)
    pending = {"type": "choice_request", "choices": ["Left", "Right"]}
    state = {"game_state": gs, "screen": screen, "pending_request": pending}
    view = actionable_state_snapshot(state)
    assert view["request_type"] == (None if covered else "choice_request")
