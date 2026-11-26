# Owned native input oracle: standard SDK main menu, preferences and input screen.
init 1000 python:
    nd_input_native_phase = 0
    nd_input_parent = None
    nd_input_menu_seen = False
    nd_input_prefs_seen = False
    nd_input_completed = 0
    nd_input_key_index = 0
    nd_input_click_phase = 0
    nd_input_click_kind = None
    nd_input_click_owner = None
    nd_input_click_wait = 0
    nd_input_child_ticks = 0
    nd_input_pending_edit = None
    nd_input_rendered_root = None
    nd_input_rendered_context = None
    class nd_input_render_scope(object):
        # Owned input fixture only. Readiness must survive an engine profiler
        # being disabled while a child interaction is open.
        def __enter__(self):
            self.active = nd_driver == 'native'
            if not self.active:
                return self
            interface = renpy.display.core.Interface
            self.draw = interface.__dict__['draw_screen']
            self.interact = interface.__dict__['interact_core']

            def draw(owner, root_widget, *args, **kwargs):
                global nd_input_rendered_root, nd_input_rendered_context
                result = self.draw(owner, root_widget, *args, **kwargs)
                nd_input_rendered_root = root_widget
                nd_input_rendered_context = renpy.game.context()
                return result

            def interact(owner, *args, **kwargs):
                global nd_input_rendered_root, nd_input_rendered_context
                nd_input_rendered_root = None
                nd_input_rendered_context = None
                return self.interact(owner, *args, **kwargs)

            self.draw_wrapper, self.interact_wrapper = draw, interact
            interface.draw_screen = draw
            interface.interact_core = interact
            return self

        def __exit__(self, kind, value, traceback):
            global nd_input_rendered_root, nd_input_rendered_context
            if not self.active:
                return False
            interface = renpy.display.core.Interface
            owns_draw = interface.__dict__.get('draw_screen') is self.draw_wrapper
            owns_interact = interface.__dict__.get('interact_core') is self.interact_wrapper
            if owns_draw:
                interface.draw_screen = self.draw
            if owns_interact:
                interface.interact_core = self.interact
            nd_input_rendered_root = None
            nd_input_rendered_context = None
            if kind is None and not (owns_draw and owns_interact):
                raise AssertionError('Owned native input render wrappers were replaced')
            return False

    def nd_input_click(kind):
        global nd_input_click_phase, nd_input_click_kind, nd_input_click_owner, nd_input_click_wait
        owner = renpy.game.context()
        if kind != nd_input_click_kind or owner is not nd_input_click_owner:
            # A queued release may open a new interaction before the next
            # periodic callback. Never finish an old gesture at a new target.
            pressed = nd_input_click_phase == 2
            nd_input_click_phase = 0
            nd_input_click_kind, nd_input_click_owner = kind, owner
            nd_input_click_wait = 0
            if pressed:
                nd_mouse.release_mouse(1)
                return False
        if nd_input_click_wait:
            nd_input_click_wait -= 1
            return False
        # Locate the engine's own rendered control, then use native mouse input.
        if nd_input_click_phase == 0:
            positions = set()
            for focus in renpy.display.focus.focus_list:
                action = getattr(focus.widget, 'action', None)
                name = type(action).__name__
                wanted = ((kind == 'start' and name == 'Start')
                    or (kind == 'prefs' and name == 'ShowMenu' and getattr(action, 'screen', None) == 'preferences')
                    or (kind == 'return' and name == 'Return'))
                if wanted and focus.x is not None and focus.w > 0 and focus.h > 0:
                    positions.add((focus.x, focus.y, focus.w, focus.h))
            # SDK6's input screen uses quick_menu in addition to the visible
            # quick_menu screen. Coincident focus rectangles still designate
            # one native pointer position; the engine decides its consumer.
            # Distinct positions stay ambiguous and are never guessed.
            if len(positions) != 1:
                return False
            x, y, width, height = next(iter(positions))
            nd_mouse.move_mouse(x + width / 2, y + height / 2)
        elif nd_input_click_phase == 1:
            nd_mouse.press_mouse(1)
        elif nd_input_click_phase == 2:
            nd_mouse.release_mouse(1)
        nd_input_click_phase += 1
        if nd_input_click_phase == 3:
            nd_input_click_phase = 0
            # Native testmouse posts events asynchronously. Give their effects
            # time to appear before repeating a gesture on the same surface.
            nd_input_click_wait = 3
            return True
        return False

    def nd_input_event_path_ready(root, target):
        # Follow the actual event branch. A transition's old_widget can still
        # render, but events go only to new_widget once its events flag is set.
        pending = [root]
        seen = set()
        while pending:
            node = pending.pop()
            if node is None or id(node) in seen:
                continue
            seen.add(id(node))
            if node is target:
                return True
            if isinstance(node, renpy.display.transition.Transition):
                if node.events:
                    pending.append(node.new_widget)
            else:
                pending.extend(node.visit() or ())
        return False

    def nd_input_ready():
        # Screen presence precedes native event readiness during menu return.
        # Read the rendered SDK field; never write or invoke its input handler.
        if (renpy.game.context() is not nd_input_parent
                or nd_input_rendered_context is not nd_input_parent):
            return None
        widget = renpy.get_widget('input', 'input')
        if (not isinstance(widget, renpy.display.behavior.Input)
                or not widget.editable
                or not renpy.display.core.pygame.key.text_input
                or not nd_input_event_path_ready(nd_input_rendered_root, widget)):
            return None
        return widget

    def nd_input_edit(widget, char=None):
        global nd_input_pending_edit
        current = (len(widget.content), widget.caret_pos)
        if nd_input_pending_edit is not None:
            before, after = nd_input_pending_edit
            if current == after:
                nd_input_pending_edit = None
                return True
            if current != before:
                raise AssertionError('Owned native input made unexpected length/caret progress')
            return False  # Posted once; wait for native consumption, never repost.
        expected = (len('default-secret') - nd_input_key_index
                    if char is None else nd_input_key_index)
        if current != (expected, expected):
            raise AssertionError('Owned native input has unexpected length/caret before edit')
        delta = -1 if char is None else 1
        nd_input_pending_edit = (current, (current[0] + delta, current[1] + delta))
        if char is None:
            nd_control_key('BACKSPACE')
            nd_control_key('BACKSPACE', up=True)
        else:
            nd_key.down(None, char)
            nd_key.up(None, char)
        return False

    def nd_input_tick():
        global nd_input_native_phase, nd_input_menu_seen, nd_input_prefs_seen, nd_input_key_index, nd_input_child_ticks
        if nd_options.get('case') != 'input_covered_masked':
            return
        with open(nd_probe_root + '/input-driver.json', 'w') as stream:
            nd_json.dump(dict(phase=nd_input_native_phase, click_phase=nd_input_click_phase,
                key_index=nd_input_key_index, completed=nd_input_completed,
                input_shown=renpy.get_screen('input') is not None,
                preferences_shown=renpy.get_screen('preferences') is not None,
                focus=[dict(action=type(getattr(f.widget, 'action', None)).__name__,
                    screen=getattr(getattr(f.widget, 'action', None), 'screen', None),
                    x=f.x, y=f.y, w=f.w, h=f.h) for f in renpy.display.focus.focus_list]), stream)
        if renpy.get_screen('main_menu') is not None:
            nd_input_menu_seen = True
            with open(nd_probe_root + '/input-main-menu.json', 'w') as stream:
                nd_json.dump(dict(main_menu_seen=True), stream)
            if nd_driver == 'native':
                nd_input_click('start')
            return
        if nd_current is None or nd_current['complete']:
            return
        in_child = nd_input_parent is not None and renpy.game.context() is not nd_input_parent
        if in_child and renpy.get_screen('preferences') is not None:
            nd_input_prefs_seen = True
        if nd_driver != 'native':
            return
        if nd_input_native_phase == 0:
            if in_child and renpy.get_screen('preferences') is not None:
                nd_input_native_phase = 1
            elif not in_child and renpy.get_screen('input') is not None:
                nd_input_click('prefs')
        elif nd_input_native_phase == 1:
            if not in_child and renpy.get_screen('input') is not None:
                nd_input_native_phase = 2
            elif in_child and renpy.get_screen('preferences') is not None:
                # Standard SDK menus have an opening transition. Wait for
                # rendered frames before sending Return's pointer gesture.
                nd_input_child_ticks += 1
                if nd_input_child_ticks >= 15:
                    nd_input_click('return')
        elif nd_input_native_phase == 2:
            if in_child or renpy.get_screen('input') is None:
                return
            widget = nd_input_ready()
            if widget is None:
                return
            # Clear the real field through its native key handler, not a store write.
            if nd_input_key_index < len('default-secret'):
                if nd_input_edit(widget):
                    nd_input_key_index += 1
            else:
                nd_input_key_index = 0
                nd_input_native_phase = 3
        elif nd_input_native_phase in (3, 5):
            if in_child or renpy.get_screen('input') is None:
                return
            widget = nd_input_ready()
            if widget is None:
                return
            value = 'submitted-secret' if nd_input_native_phase == 3 else 'next'
            if nd_input_key_index < len(value):
                char = value[nd_input_key_index]
                if nd_input_edit(widget, char):
                    nd_input_key_index += 1
            else:
                nd_control_key('RETURN')
                nd_control_key('RETURN', up=True)
                nd_input_native_phase += 1
                nd_input_key_index = 0
        elif nd_input_native_phase == 4 and nd_input_completed == 1:
            nd_input_native_phase = 5

    config.periodic_callbacks.append(nd_input_tick)
