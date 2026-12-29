"""Label-code imagemaps and ui menus stay actionable next to a HUD button.

renpy.imagemap / ui.imagemap / ui.interact widgets are untagged on the transient
layer, so the screen snapshot skips them; only the focus list exposes them.
They were merged only when no scraped screen had a button, so one HUD button
hid every hotspot. Runs the real _vnf_scrape_visible_screens on an engine model
of 8.5.2 ui.py/scenelists.py (same shape on 6.99 and 7.x).
"""
import io, sys, textwrap, types

from test_shim_static import SHIM as _SHIM_PATH
SHIM = str(_SHIM_PATH)
LINES = io.open(SHIM, encoding="utf-8").read().split("\n")


def load(ns, name):
    head = "    def %s(" % name
    s = [i for i, l in enumerate(LINES) if l.startswith(head)]
    assert len(s) == 1, name
    s = s[0]
    e = s + 1
    while e < len(LINES) and (not LINES[e].strip() or LINES[e].startswith("        ")):
        e += 1
    code = compile("\n" * s + textwrap.dedent("\n".join(LINES[s:e])), SHIM, "exec")
    exec(code, ns)


class NS(object):
    def __init__(self, **kw):
        self.__dict__.update(kw)


# ---- faithful engine model -------------------------------------------------
class Displayable(object):
    _location = None
    focusable = True


class Container(Displayable):
    def __init__(self, *children):
        self.children = list(children)


class Fixed(Container):
    pass


class Window(Displayable):
    current_child = None

    def __init__(self, child):
        self.child = child
        self.style = NS(child=None, alt=None, group_alt=None)


class Button(Window):
    def __init__(self, child, clicked):
        Window.__init__(self, child)
        self.action = clicked
        self.clicked = clicked


class ImageButton(Button):
    def __init__(self, idle, clicked):
        Button.__init__(self, None, clicked)
        self.state_children = {"idle_": idle}
        self.style.prefix = "idle_"


class Text(Displayable):
    def __init__(self, s):
        self.text = [s]
        self.start = None


class Input(Text):
    pass


class Image(Displayable):
    def __init__(self, fn):
        self.filename = fn


class Transform(Container):
    pass


class ScreenDisplayable(Displayable):
    def __init__(self, tag, layer, child):
        self.tag, self.layer, self.child = tag, layer, child
        self.screen = NS()          # SL screen object; no 'sensitive' attr
        self.modal = False
        self.phase = 1
        self.scope = {}


class ChoiceReturn(object):
    def __init__(self, label, value):
        self.label, self.value = label, value


class Show(object):
    def __init__(self, screen):
        self.screen = screen


class Bar(Displayable):
    # A viewport scrollbar: focusable, with Ren'Py's own alt text.
    alt = "viewport vertical scrollbar"


class Entry(object):
    def __init__(self, tag, d):
        self.tag, self.displayable = tag, d


renpy = types.ModuleType("renpy")
renpy.display = NS(
    layout=NS(Window=Window, Fixed=Fixed),
    behavior=NS(Button=Button, ImageButton=ImageButton, Input=Input, DismissBehavior=None),
    transform=NS(Transform=Transform),
    screen=NS(ScreenDisplayable=ScreenDisplayable, OLD=0, HIDE=2),
    transition=NS(Transition=None),
    focus=NS(focus_list=[]),
)
renpy.text = NS(text=NS(Text=Text, Input=Input))
renpy.store = NS(main_menu=False)
renpy.config = NS(layers=["master", "transient", "screens", "overlay"], top_layers=[])
renpy.python = NS(py_eval=lambda *a, **k: True)


def build(with_hud, scrollbar=False):
    # renpy.imagemap("map.png", "map_hover.png", [(..,"library"), (..,"park")])
    spots = [ImageButton(Image("crop"), ChoiceReturn(v, v)) for v in ("library", "park")]
    ui_root = Fixed(Image("map.png"), *spots)
    layers = {"master": [], "transient": [Entry(None, ui_root)], "screens": [], "overlay": []}
    focus = [NS(widget=b, screen=None) for b in spots]
    if scrollbar:
        focus.append(NS(widget=Bar(), screen=None))
    if with_hud:
        hud_btn = Button(Text("Phone"), Show("phone"))
        hud = ScreenDisplayable("hud", "screens", Fixed(hud_btn))
        layers["screens"].append(Entry("hud", hud))
        focus.append(NS(widget=hud_btn, screen=hud))
    renpy.exports = NS(scene_lists=lambda: NS(layers=layers),
                       get_screen=lambda n: None)
    renpy.display.focus.focus_list = focus


# ---- shim namespace --------------------------------------------------------
captured = {}


class Stop(Exception):
    pass


def capture(buttons):
    captured["buttons"] = [(b["label"], b["screen"]) for b in buttons]
    raise Stop()


ns = dict(
    renpy=renpy, basestring=str, unicode=str,
    _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_SET_TYPE=set,
    _VNF_NATIVE_OBJECT_TYPE=object, _VNF_CONTROL_EXCEPTIONS=(Stop,),
    _VNF_VISIBLE_SCRAPE_SKIP={"say", "choice", "ctc", "notify", "skip_indicator", "_", "quick_menu", "text_input"},
    vnf_player=NS(enabled=True, debug=False, adaptive_scrape=False, scrape_visible_list=None,
                  infer_control_labels=False, scrape_screens=True),
    _vnf_runtime=NS(),
    _vnf_client=NS(take_snapshot_retry=None, push_event=lambda e: None),
    _vnf_exception=NS(consume_detected=lambda b: b, screen_closed=False, error_notified=False),
    _vnf_autoskip=NS(pause_reasons=[]),
    _vnf_error_screen_visible=[False],
    _vnf_overlay_screens=set(), _vnf_passive_overlay_screens=set(),
    _vnf_screen_section_depths={}, _vnf_menu_screens={"navigation", "menu"},
    _vnf_is_renpy6=False,
    _vnf_focus_snapshot_is_current=lambda: True,
    _vnf_key_frame_pending=lambda: False,
    _vnf_prepare_hyperlink_layouts=lambda: True,
    _vnf_engine_entry=lambda f, *a: None,
    _vnf_retire_target_hover_claim=lambda: None,
    _vnf_click_render_ready=lambda: None,
    _vnf_begin_restore_capture=lambda: False,
    _vnf_begin_back_capture=lambda: False,
    _vnf_clock=lambda: 0.0,
    _vnf_fire_anomaly=lambda e: None, _vnf_log=lambda m: None,
    _vnf_publish_input_controls=lambda *a: [],
    _vnf_key_scan_current=lambda k: True,
    _vnf_refresh_screen_inputs=lambda *a, **k: False,
    _vnf_is_generic_game_menu_showing=lambda: False,
    _vnf_button_locator=lambda *a, **k: None,
    _vnf_button_is_sensitive=lambda w, a: True,
    _vnf_button_is_selected=lambda w, **kwargs: False,
    _vnf_author_text=lambda *a, **k: {},
    _vnf_author_group=lambda d: None,
    _vnf_discover_input_widget=lambda *a: None,
    _vnf_input_type=lambda v: "Bar" if type(v) is Bar else None,
    _vnf_get_focus_screen_name=lambda f: None,
    _vnf_normalize_focus_label=lambda s: s,
    _vnf_action_metadata_detail=lambda a, n: None,
    _vnf_substitute=lambda s: s, _vnf_rendered_text_tokens=lambda d: None,
    _vnf_plain_text=lambda s, **k: s, _vnf_text=lambda v, default=u"": u"%s" % (v,),
    _vnf_note_adapter_failure=lambda *a: None,
    _vnf_alternate_rows=capture, _vnf_observe_notification=None, _vnf_observe_transient_text=None, _vnf_transient_text=lambda: None, _vnf_mouse=None, _vnf_request=NS(request_id=None), _vnf_filled_input_screen=[None], _vnf_screen_input_widget=[None], _vnf_overlay_instance_generation=lambda *a: None, _vnf_time=None,
    _vnf_is_mapping=lambda v: isinstance(v, dict),
    _vnf_is_list=lambda v: isinstance(v, list),
)
ns["_vnf_is_sequence"] = lambda v: isinstance(v, (list, tuple))
import traceback as _tb
ns["_vnf_tb_module"] = _tb
for name in ("_vnf_scrape_visible_screens", "_vnf_called_screen_owner", "_vnf_screen_input_snapshot",
             "_vnf_native_screen_displayable", "_vnf_screen_roots_above_modal",
             "_vnf_get_showing_screens", "_vnf_walk_action_screens", "_vnf_walk_screen", "_vnf_displayable_children",
             "_vnf_is_displayable", "_vnf_screen_depth_exceeded", "_vnf_is_action_widget", "_vnf_button_subtree",
             "_vnf_visual_input_masked", "_vnf_masked_form", "_vnf_action_descriptions", "_vnf_describe_screen_buttons",
             "_vnf_button_label", "_vnf_button_idle_image", "_vnf_choice_action_parts", "_vnf_choice_action_facts", "_vnf_control_flow_end",
             "_vnf_apply_screen_transforms", "_vnf_copy_transform_data",
             "_vnf_transform_drop_internal_screens", "_vnf_transform_drop_null_unlabelled",
             "_vnf_transform_drop_duplicate_texts", "_vnf_transform_drop_duplicate_buttons"):
    load(ns, name)
ns["_vnf_screen_input_snapshot"].__globals__  # same ns
ns["_vnf_screen_transforms"] = [(5, ns["_vnf_transform_drop_internal_screens"]),
                                (10, ns["_vnf_transform_drop_null_unlabelled"]),
                                (20, ns["_vnf_transform_drop_duplicate_texts"]),
                                (25, ns["_vnf_transform_drop_duplicate_buttons"])]
ns.update(_vnf_bi_id=id, _vnf_bi_type=type, _vnf_bi_any=any)
ns["_vnf_visual_observe_screens"] = lambda per_screen: None  # Visual capture is off here.
ns["_vnf_runtime"].__dict__.update(action_binding_types={}, _vnf_last_shim_action_time=None, _vnf_last_scrape_time=None,
                                   _vnf_consecutive_unchanged_scrapes=0, _vnf_synthetic_input_req=None)



def scrape(with_hud, scrollbar=False):
    build(with_hud, scrollbar)
    captured.clear()
    try:
        ns["_vnf_scrape_visible_screens"](force=True)
    except Stop:
        pass
    return captured.get("buttons")


def test_hotspots_publish_without_a_hud():
    assert [screen for _label, screen in scrape(False)] == ["_focus_list", "_focus_list"]


def test_hotspots_still_publish_next_to_a_hud_button():
    buttons = scrape(True)
    assert ("Phone", "hud") in buttons
    assert [screen for _label, screen in buttons].count("_focus_list") == 2


def test_a_scrollbar_in_the_focus_list_is_not_a_button():
    # Slay the Princess listed "viewport vertical scrollbar" under OTHER beside the
    # choices it scrolls; input discovery reports bars.
    assert [screen for _label, screen in scrape(False, scrollbar=True)] == ["_focus_list", "_focus_list"]
