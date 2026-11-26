"""Owned SDK fixture for the drawn-selection rule; root schedules native runs.

Run: python tools/probe_selection_native.py --engine-root <SDK root>
(any of 6.99.12, 7.4.11, 7.5.2, 8.0.3, 8.2.3, 8.5.2).
No game/ source is read. A private project shows engine-selected buttons
and checks what the shim reports against what a human sees: an undrawn
selected state (a button showing its own, shown screen; a Transform, ATL or
DynamicDisplayable background; an insensitive row; a hover-only variant
while idle) is not reported; a drawn label colour, offset, padding, image
child, [prefix_] image (also inside a Frame) or ATL `on selected_*` is.
Cases that once misreported (ATL inside a container where the engine passes
events, a shared `on` block, an action-less button, a text property on a
button style, a composite property, a Style.take of equal length). Local
engine evidence.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import zlib


SCRIPT = r'''
init -5 python:
    def _selection_dd(st, at):
        return Solid("#816271"), None

transform selection_pulse:
    alpha 1.0

transform selection_fallback:
    on idle:
        alpha 0.5
    on hover:
        alpha 0.8
    on selected_hover:
        alpha 1.0

transform selection_shared:
    on idle, selected_idle:
        alpha 0.3
    on hover, selected_hover:
        alpha 0.6

transform selection_atl:
    on idle:
        alpha 0.3
    on hover:
        alpha 0.6
    on selected_idle:
        alpha 1.0
    on selected_hover:
        alpha 1.0

init python:
    config.name = "Drawn selection acceptance"
    config.screen_width = 640
    config.screen_height = 480
    config.autosave_on_quit = False
    selection_mode = 1
    _selection_result = {}
    # What a human sees: True when the selected state is visibly drawn.
    _selection_drawn = {
        "own_screen": False, "plain_label": False, "drawn_label": True, "drawn_image": True,
        "prefix_plain": False, "prefix_variant": True, "frame_prefix": True, "frame_prefix_list": True,
        "sel_yoffset": True, "sel_padding": True, "deep_label": True, "transform_bg": False,
        "atl_bg": False, "dyn_bg": False, "insens_plain": False, "sel_hover_only": False,
        # A later style dict wins; an ATL on the button's own child
        # animates selection.
        "late_color": False, "late_sel_override": True, "child_atl": True,
        # A shared `on` block, selected_color on a button style its text
        # never reads, a composite padding.
        "shared_atl": False, "colbtn": False, "comp_padding": True,
        # 7.7/8.2+ containers pass role events to their children.
        "container_atl": hasattr(renpy.config, "containers_pass_transform_events"),
    }
    # Known limitation: a {color} tag overrides the label's selected_color.
    _selection_known = {"colortag": False}
    def _selection_require(condition, detail):
        # Native SDK Python can run optimized; assert would silently disappear.
        if not condition:
            raise AssertionError(detail)
    def _selection_children(node):
        try:
            return [child for child in (node.visit() or []) if child is not None]
        except Exception:
            return []
    def _selection_button(widget):
        stack = [widget]
        while stack:
            node = stack.pop()
            if getattr(node, "action", None) is not None:
                return node
            stack.extend(_selection_children(node))
        return None
    def _selection_check():
        import json
        for identifier in sorted(list(_selection_drawn) + list(_selection_known)):
            widget = _selection_button(renpy.get_widget("selection_panel", identifier))
            _selection_require(widget is not None, identifier)
            if callable(getattr(widget, "is_selected", None)):
                engine_selected = bool(widget.is_selected())
            else:
                engine_selected = bool(renpy.display.behavior.is_selected(widget.action))
            reported = _vnf_button_is_selected(widget)
            _selection_result[identifier] = dict(engine=engine_selected, reported=reported)
            _selection_require(engine_selected, (identifier, "fixture must be engine-selected"))
            if identifier in _selection_drawn:
                _selection_require(reported is _selection_drawn[identifier], (identifier, reported))
        # An action-less button is drawn insensitive_, unselected.
        headless = renpy.get_widget("selection_panel", "headless")
        _selection_require(headless is not None and getattr(headless, "action", 1) is None, "headless fixture")
        _selection_require(_vnf_button_is_selected(headless) is False, "headless reported selected")
        _selection_result["headless"] = dict(engine=False, reported=False)
        # A same-length Style.take is read again.
        taken = _selection_button(renpy.get_widget("selection_panel", "take_style"))
        _selection_require(_vnf_button_is_selected(taken) is False, "take before")
        style.selection_take_text.take(style.selection_take_source)
        style.rebuild()
        _selection_require(_vnf_button_is_selected(taken) is True, "take after")
        _selection_result["take_style"] = dict(engine=True, reported=True)
        # An `at` transform wraps its button, so only the screen walk sees it.
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        _vnf_walk_screen(renpy.get_screen("selection_panel"), data)
        rows = dict((row.get("label"), row.get("is_selected")) for row in data["buttons"])
        _selection_require(rows.get("Animated") is True, ("atl_event", rows.get("Animated")))
        _selection_require(rows.get("Plain") is False, ("walk plain", rows.get("Plain")))
        # The transform sees only its direct child: buttons inside a wrapped
        # container are not animated by it.
        _selection_require(rows.get("Contained") is False, ("atl_container", rows.get("Contained")))
        # ATL falls back selected_idle -> idle: a selected_hover-only
        # transform looks unselected while idle (S2).
        _selection_require(rows.get("Fallback") is False, ("atl_fallback", rows.get("Fallback")))
        _selection_result["atl_event"] = dict(engine=True, reported=rows.get("Animated"))
        _selection_result["engine"] = list(renpy.version_tuple)
        _selection_result["success"] = True
        with open(config.basedir + "/result.json", "w") as stream:
            json.dump(_selection_result, stream)
        renpy.quit()

style selection_plain_text:
    color "#816271"
    hover_color "#f6d6bd"
style selection_drawn_text:
    color "#816271"
    selected_color "#ffffff"
style selection_prefix_plain:
    xysize (20, 20)
    background "[prefix_]plain.png"
style selection_prefix_variant:
    xysize (20, 20)
    background "[prefix_]variant.png"
style selection_frame_prefix:
    xysize (20, 20)
    background Frame("[prefix_]variant.png", 1, 1)
style selection_frame_prefix_list:
    xysize (20, 20)
    background Frame(["[prefix_]variant.png"], 1, 1)
style selection_sel_yoffset:
    yoffset 0
    selected_yoffset -8
style selection_sel_padding:
    left_padding 0
    selected_left_padding 30
style selection_transform_bg:
    xysize (20, 20)
    background Transform(Solid("#816271"), alpha=1.0)
style selection_atl_bg:
    xysize (20, 20)
    background selection_pulse(child=Solid("#816271"))
style selection_dyn_bg:
    xysize (20, 20)
    background DynamicDisplayable(_selection_dd)
style selection_insens_text:
    color "#816271"
    insensitive_color "#444444"
    selected_idle_color "#ffffff"
style selection_hover_only_text:
    color "#816271"
    selected_hover_color "#ffffff"
style selection_late_text:
    idle_color "#888888"
    hover_color "#ffff00"
    selected_color "#ffffff"
style selection_late_text:
    color "#cccccc"
style selection_lso_text:
    color "#888888"
style selection_lso_text:
    selected_idle_color "#888888"
style selection_lso_text:
    selected_color "#ffffff"
style selection_colbtn:
    selected_color "#ffffff"
style selection_comp_parent:
    left_padding 20
style selection_comp is selection_comp_parent:
    padding (5, 5)
    selected_left_padding 20
style selection_take_text:
    color "#888888"
style selection_take_source:
    color "#888888"
    selected_color "#ffffff"

screen selection_panel():
    vbox:
        button id "own_screen" action [SetVariable("selection_mode", 1), Show("selection_panel")]:
            text "Own screen" style "selection_plain_text"
        button id "plain_label" action SetVariable("selection_mode", 1):
            text "Plain" style "selection_plain_text"
        button id "drawn_label" action SetVariable("selection_mode", 1):
            text "Drawn" style "selection_drawn_text"
        imagebutton id "drawn_image" idle Solid("#816271", xysize=(20, 20)) selected_idle Solid("#ffffff", xysize=(20, 20)) action SetVariable("selection_mode", 1)
        button id "prefix_plain" style "selection_prefix_plain" action SetVariable("selection_mode", 1)
        button id "prefix_variant" style "selection_prefix_variant" action SetVariable("selection_mode", 1)
        button id "frame_prefix" style "selection_frame_prefix" action SetVariable("selection_mode", 1)
        button id "frame_prefix_list" style "selection_frame_prefix_list" action SetVariable("selection_mode", 1)
        button id "atl_event" at selection_atl action SetVariable("selection_mode", 1):
            text "Animated" style "selection_plain_text"
        vbox at selection_atl:
            button id "atl_container" action SetVariable("selection_mode", 1):
                text "Contained" style "selection_plain_text"
        button id "sel_yoffset" style "selection_sel_yoffset" action SetVariable("selection_mode", 1):
            text "Raised" style "selection_plain_text"
        button id "sel_padding" style "selection_sel_padding" action SetVariable("selection_mode", 1):
            text "Indented" style "selection_plain_text"
        button id "deep_label" action SetVariable("selection_mode", 1):
            hbox:
                text "Deep" style "selection_drawn_text"
                for _i in range(40):
                    null width 1
        button id "transform_bg" style "selection_transform_bg" action SetVariable("selection_mode", 1)
        button id "atl_bg" style "selection_atl_bg" action SetVariable("selection_mode", 1)
        button id "dyn_bg" style "selection_dyn_bg" action SetVariable("selection_mode", 1)
        button id "colortag" action SetVariable("selection_mode", 1):
            text "{color=#123456}Tagged{/color}" style "selection_drawn_text"
        button id "insens_plain" action SetVariable("selection_mode", 1) sensitive False:
            text "Locked" style "selection_insens_text"
        button id "sel_hover_only" action SetVariable("selection_mode", 1):
            text "HoverOnly" style "selection_hover_only_text"
        button id "late_color" action SetVariable("selection_mode", 1):
            text "LateColor" style "selection_late_text"
        button id "late_sel_override" action SetVariable("selection_mode", 1):
            text "LateSel" style "selection_lso_text"
        button id "atl_fallback" at selection_fallback action SetVariable("selection_mode", 1):
            text "Fallback" style "selection_plain_text"
        button id "child_atl" action SetVariable("selection_mode", 1):
            add Solid("#816271", xysize=(20, 20)) at selection_atl
        button id "shared_atl" action SetVariable("selection_mode", 1):
            add Solid("#816271", xysize=(20, 20)) at selection_shared
        button id "container_atl" action SetVariable("selection_mode", 1):
            hbox:
                add Solid("#816271", xysize=(20, 20)) at selection_atl
                text "ContainerATL" style "selection_plain_text"
        button id "colbtn" style "selection_colbtn" action SetVariable("selection_mode", 1):
            text "ColBtn" style "selection_plain_text"
        button id "comp_padding" style "selection_comp" action SetVariable("selection_mode", 1):
            text "Composite" style "selection_plain_text"
        button id "headless" selected True:
            text "Headless" style "selection_drawn_text"
        button id "take_style" action SetVariable("selection_mode", 1):
            text "Taken" style "selection_take_text"
    timer .5 action Function(_selection_check)

label start:
    call screen selection_panel
    return
'''


def png(path, rgb):
    raw = b''.join(b'\x00' + bytes(rgb) * 4 for _ in range(4))
    chunk = lambda kind, data: (struct.pack('>I', len(data)) + kind + data
                                + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def interpreter(sdk):
    for folder in ('py3-windows-x86_64', 'py2-windows-x86_64', 'windows-x86_64', 'windows-i686'):
        candidate = sdk / 'lib' / folder / 'python.exe'
        if candidate.is_file():
            return [str(candidate)] + (['-EO'] if folder == 'windows-i686' else [])
    raise SystemExit('No SDK interpreter under ' + str(sdk / 'lib'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine-root', type=Path, required=True)
    parser.add_argument('--runs', type=Path, default=Path(tempfile.gettempdir()) / 'vnflight_selection')
    args = parser.parse_args()
    core = Path(__file__).resolve().parents[1]
    sdk = args.engine_root.resolve()
    run = args.runs.resolve() / (sdk.name + '_' + str(time.time_ns()))
    game = run / 'game'
    game.mkdir(parents=True)
    shutil.copyfile(core / 'vnflight.rpy', game / 'vnflight.rpy')
    (game / 'script.rpy').write_text(SCRIPT, encoding='utf-8')
    png(game / 'plain.png', (129, 98, 113))
    png(game / 'variant.png', (129, 98, 113))
    png(game / 'selected_variant.png', (255, 255, 255))
    command = interpreter(sdk) + [str(sdk / 'renpy.py'), str(run), '--savedir', str(run / 'saves')]
    env = {k: v for k, v in os.environ.items() if not k.startswith(('VNFLIGHT_', 'RENPY_'))}
    env.update(RENPY_SKIP_MAIN_MENU='1', RENPY_SKIP_SPLASHSCREEN='1',
               VNFLIGHT_ENABLED='0', VNFLIGHT_BRIDGE_URL='http://127.0.0.1:1')
    print('OWNED_RUN', run, flush=True)
    with (run / 'process.txt').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(command, cwd=run, env=env, stdout=log,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            child.wait(timeout=90)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    result_path = run / 'result.json'
    assert result_path.is_file(), ('no result; see traceback.txt', child.returncode, run)
    result = json.loads(result_path.read_text())
    assert result['success'], result
    result['shim_sha256'] = hashlib.sha256((game / 'vnflight.rpy').read_bytes()).hexdigest()
    (run / 'accepted.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
