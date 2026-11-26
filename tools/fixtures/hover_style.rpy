# Owned synthetic fixture. No commercial game assets or dialogue.
# The observation pause shows its target in the game's native hover style
# without running hover code: a choice menu, text buttons with `hovered`
# actions that set a variable (one selected, one that keeps its screen), and an
# image button with idle/hover images. A periodic probe records every style
# prefix change and screenshots the first hover frame of each target.
init -10001 python:
    import os as hs_os
    import json as hs_json
    import time as hs_time
    import renpy as hs_engine
    hs_engine.safe_mode_checked = True
    config.save_directory = None
    hs_root = hs_os.environ['OWNED_DIFFERENTIAL_ROOT']
    with open(hs_root + '/marks.json', 'w') as hs_file:
        hs_json.dump({'cases': [{'case': 'style_hover', 'complete': False}]}, hs_file)

init python:
    hs_flag = False
    hs_count = 0
    hs_lantern = True
    hs_log = dict(hovered=[], transitions=[], screenshots=[], errors=[])
    hs_last = {}
    hs_shots = {}

    def hs_write():
        with open(hs_root + '/hover-style.json', 'w') as stream:
            hs_json.dump(hs_log, stream, indent=1)

    def hs_mark(name):
        # The act's click activation runs the target's hover code as a real
        # click would; the observation pause before it must not.
        runtime = __import__('sys').modules.get('_vnflight_runtime')
        hs_log['hovered'].append(dict(name=name, t=hs_time.time(),
            during_observation=bool(getattr(runtime, '_vnf_button_observation_target', None))))
        hs_write()

    def hs_label(widget):
        if widget is None:
            return None
        alt = getattr(widget.style, 'alt', None)
        if alt:
            return alt
        nodes, seen = [widget], 0
        while nodes and seen < 50:
            node = nodes.pop(0)
            seen += 1
            text = getattr(node, 'text', None)
            if isinstance(text, basestring) and text:
                return text
            if text is not None and not callable(text):
                try:
                    return u''.join(t for t in text if isinstance(t, basestring))
                except Exception:
                    pass
            try:
                children = list(node.visit() or ())
                children += [getattr(node, 'child', None)] + list(getattr(node, 'children', None) or ())
                nodes.extend(child for child in children if child is not None and child is not node)
            except Exception:
                pass
        return type(widget).__name__

    def hs_probe():
        try:
            focused = hs_label(renpy.display.focus.get_focused())
            now = hs_time.time()
            for entry in renpy.display.focus.focus_list:
                widget = entry.widget
                if not isinstance(widget, renpy.display.behavior.Button):
                    continue
                label = hs_label(widget)
                prefix = widget.style.prefix
                if hs_last.get(label) == prefix:
                    continue
                hs_last[label] = prefix
                hs_log['transitions'].append(dict(t=now, label=label, prefix=prefix,
                    kind=type(widget).__name__, focused=focused))
                if prefix.endswith('hover_') and label not in hs_shots:
                    hs_shots[label] = now + .4
            for label, due in list(hs_shots.items()):
                if due is not None and now >= due:
                    hs_shots[label] = None
                    path = hs_root + '/hover-' + label.replace(' ', '_') + '.png'
                    renpy.screenshot(path)
                    hs_log['screenshots'].append(dict(label=label, path=path,
                        prefix=hs_last.get(label)))
            hs_write()
        except Exception as error:
            hs_log['errors'].append(repr(error))
            hs_write()

    config.periodic_callbacks.append(hs_probe)

screen hs_buttons():
    add Solid('#203040')
    vbox:
        pos (120, 140)
        spacing 24
        textbutton 'Sword':
            hovered [SetVariable('hs_flag', True), Function(hs_mark, 'Sword')]
            unhovered Function(hs_mark, 'Sword-unhovered')
            action Return('sword')
        textbutton 'Count':
            hovered [SetVariable('hs_flag', True), Function(hs_mark, 'Count')]
            action SetVariable('hs_count', hs_count + 1)
        textbutton 'Lantern':
            selected hs_lantern
            hovered [SetVariable('hs_flag', True), Function(hs_mark, 'Lantern')]
            action SetVariable('hs_count', hs_count + 10)
        text 'Owned count [hs_count].'

screen hs_images():
    add Solid('#203040')
    imagebutton:
        pos (200, 200)
        idle Solid('#3a3a3a', xysize=(240, 90))
        hover Solid('#e04020', xysize=(240, 90))
        alt 'Gem'
        hovered [SetVariable('hs_flag', True), Function(hs_mark, 'Gem')]
        action Return('gem')
    text 'Owned pick the gem.' pos (200, 120)

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    scene expression Solid('#304050')
    "Owned hover style start."
    menu:
        "Owned choose a path."
        "Left path":
            "Owned went left."
        "Right path":
            "Owned went right."
    call screen hs_buttons
    "Owned picked [_return]."
    call screen hs_images
    "Owned hover done [hs_flag] [hs_count]."
    return
