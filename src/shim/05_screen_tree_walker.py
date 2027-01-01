# -*- coding: utf-8 -*-
# A native ui.saybehavior can own a non-story interaction without exposing
# a Button/action (document viewers are one example). Capture the SDK method,
# not a game class with the same name. Discovery never calls allow_dismiss.
_vnf_runtime.native_dismiss_type = renpy.display.behavior.SayBehavior
_vnf_runtime.native_dismiss_event = _vnf_key_function(renpy.display.behavior.SayBehavior.event)
_vnf_runtime.native_dismiss_focused = _vnf_key_function(renpy.display.behavior.SayBehavior.is_focused)
_vnf_runtime.native_dismiss_types = _VNF_NATIVE_DICT_TYPE(
    (_vnf_bi_id(cls), (cls, name, tuple((method, _vnf_key_function(getattr(cls, method)))
        for method in ("event", "is_focused"))))
    for name, cls in (("bar", renpy.display.behavior.Bar),
        ("viewport", (getattr(renpy.display, "viewport", None) or renpy.display.layout).Viewport),
        ("image", renpy.display.im.Composite)))
_vnf_runtime.native_dismiss_binding = None
_vnf_runtime.native_dismiss_scope = None

def _vnf_wrap_dismiss_interact(original):
    # Observe the native interaction boundary, including callers holding a
    # pre-shim ui.interact reference (and references restored by an old save).
    runtime = _vnf_runtime
    def before(state, interface, *args, **kwargs):
        if not vnf_player.enabled:
            return
        scope = _VNF_NATIVE_DICT_TYPE(context=renpy.game.context(),
            kind=renpy.exports.current_interact_type(),
            native_pause=kwargs.get("pause", args[3] if len(args) > 3 else None),
            transition=kwargs.get("trans_pause", args[2] if len(args) > 2 else False))
        state.update(scope=scope, previous=runtime.native_dismiss_scope)
        runtime.native_dismiss_scope = scope
    def cleanup(state):
        if not state:
            return
        scope = state["scope"]
        if runtime.native_dismiss_scope is scope:
            runtime.native_dismiss_scope = state["previous"]
        binding = runtime.native_dismiss_binding
        if binding is not None and binding[1][14][1] is scope:
            runtime.native_dismiss_binding = None
    return _vnf_wrap_engine_call(original, before=before, cleanup=cleanup, scoped=True)

_vnf_original_dismiss_interact = _vnf_save_original(
    "Interface.interact", renpy.display.core.Interface, "interact")
renpy.display.core.Interface.interact = _vnf_wrap_dismiss_interact(_vnf_original_dismiss_interact)

def _vnf_native_dismiss_passive(node, widget, events, depth, budget):
    """Extra native viewer siblings; never grant drag or callback authority."""
    record = _vnf_runtime.native_dismiss_types.get(_vnf_bi_id(_vnf_bi_type(node)))
    fields = _vnf_binding_instance_dict(node)
    if record is None or record[0] is not _vnf_bi_type(node) or fields is None:
        return False
    if _vnf_bi_any(name in fields or not _vnf_key_same_function(getattr(node, name), original)
           for name, original in record[2]):
        return False
    if record[1] in ("image", "bar"):
        # Composite's native event is inert. Bar.event returns immediately
        # when unfocused: the proven SayBehavior receives focus, no grab.
        return True
    if getattr(node, "edge_size", 0) or renpy.display.focus.get_grab() is not None:
        return False
    if getattr(node, "draggable", False):
        # Modern Viewport reads adjustment ranges before matching the drag
        # key. Prove these getters and their primitive backing values too.
        for name in ("xadjustment", "yadjustment"):
            adjustment = getattr(node, name, None)
            if not _vnf_slider_methods_native(adjustment): return False
            raw = _vnf_binding_instance_dict(adjustment)
            if not _vnf_slider_number(raw.get("_range", raw.get("range"))): return False
    keys = ("viewport_up", "viewport_down", "viewport_leftarrow", "viewport_rightarrow",
            "viewport_uparrow", "viewport_downarrow", "viewport_drag_start")
    if _vnf_bi_any(_vnf_key_match(event, key) for event in events for key in keys):
        return False
    children = _vnf_key_sequence(node.children)
    offsets = _vnf_key_sequence(node.offsets)
    if children is None or offsets is None or len(children) != len(offsets):
        return False
    return _vnf_bi_all(_vnf_drag_pointer_tree(child, widget, events, depth + 1, budget,
                _vnf_native_dismiss_passive) for child in children)

def _vnf_native_dismiss_route(widget, event):
    """Every other native consumer must pass this event without effects."""
    frame = _vnf_runtime.key_event_frame
    if (frame is None or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial or not _vnf_key_maps_native()):
        return False
    for namespace, name, original in _vnf_runtime.key_route_functions:
        value = getattr(namespace, name, None)
        if value is not None and (value is globals().get("_vnf_drag_controller") or _vnf_bi_any(
                value is hook for key, _, _, hook in getattr(_vnf_runtime, "drag_hooks", ())
                if key == "controller")):
            if not _vnf_drag_hooks_current(): return False
            value = _vnf_runtime.drag_originals["controller"]
        if not _vnf_key_same_function(value, original): return False
    prelude = _vnf_runtime.key_route_prelude
    if (renpy.display.emulator.emulator is not prelude[0]
            or getattr(renpy.display.interface, "touch", False)):
        return False
    local_names = ("button_ignore", "button_select", "dismiss", "dismiss_unfocused",
                   "bar_deactivate", "viewport_drag_end", "drag_deactivate")
    if _vnf_bi_any(name not in local_names and _vnf_key_match(event, name) for name in prelude[5]):
        return False
    # Native mouse dispatch changes focus before delivering the event.
    # Supplying focus directly is equivalent only if the old focus has no
    # unhover effects. In particular, a focused Bar may veto the click.
    focused = renpy.display.focus.get_focused()
    if focused is not None and focused is not widget:
        if not _vnf_drag_route_passive(focused, widget): return False
    if not _vnf_drag_pointer_tree(frame[0], widget, (event,), extra_passive=_vnf_native_dismiss_passive):
        return False
    # A reused consumer (or reused parent subtree) can receive different
    # local coordinates on each dispatch path. Require a single occurrence,
    # including hidden paths; inspect raw fields without invoking getters.
    pending, occurrences, budget = [frame[0]], 0, 2048
    while pending and budget:
        node = pending.pop()
        budget -= 1
        if node is widget:
            occurrences += 1
            if occurrences > 1: return False
            continue
        fields = _vnf_binding_instance_dict(node) or {}
        children = _vnf_key_sequence(fields.get("children"))
        if children is not None:
            # Native Container.child aliases its last children entry; it
            # is not a second event path.
            pending.extend(children)
        else:
            pending.extend(fields[name] for name in ("child", "target")
                           if fields.get(name) is not None)
    if pending or occurrences != 1: return False
    # A passive hidden subtree is not proof that it dispatches to our
    # consumer. Require an event path preserving screen coordinates: the
    # SDK consumer uses local x for rollback edges. Do not guess transform
    # matrices or invoke a consumer with different coordinates than a click.
    pending, seen = [frame[0]], set()
    while pending and len(seen) < 2048:
        node = pending.pop()
        if node is widget: return True
        if _vnf_bi_id(node) in seen: continue
        seen.add(_vnf_bi_id(node))
        kind = _vnf_key_route_type(node)
        if kind == "ScreenDisplayable":
            if node.phase not in (renpy.display.screen.OLD, renpy.display.screen.HIDE):
                pending.append(node.child)
        elif kind == "DynamicDisplayable":
            if node.child is not None: pending.append(node.child)
        elif kind in ("MultiBox", "Window", "Button"):
            children = _vnf_key_sequence(node.children)
            offsets = _vnf_key_sequence(node.offsets)
            if children is None or offsets is None or len(children) != len(offsets):
                continue
            pending.extend(child for child, offset in _vnf_bi_zip(children, offsets)
                           if _vnf_bi_type(offset) is tuple and offset == (0, 0))
    return False

def _vnf_native_dismiss_target():
    """Prove a native, non-story default-focus consumer and an outside point.

    This grants no arbitrary click or Return capability. Say, pause, input,
    choice and custom/callback consumers retain their existing executors.
    """
    scope = getattr(_vnf_runtime, "native_dismiss_scope", None)
    context = renpy.game.context()
    if (scope is None or scope["context"] is not context
            or scope["kind"] in ("say", "nvl", "menu", "input")
            or scope.get("native_pause") is not None
            or scope.get("transition")
            or _vnf_presented_say() is not None or _vnf_current_pause() is not None
            or _vnf_menu_is_current() or _vnf_request.request_id is not None
            or _vnf_title_showing()
            or renpy.config.skipping or _vnf_key_frame_pending()):
        return None
    focus = renpy.display.focus
    if focus.get_grab() is not None:
        return None
    default = getattr(focus, "global_focus", getattr(focus, "default_focus", None))
    widget = getattr(default, "widget", None)
    fields = _vnf_binding_instance_dict(widget)
    if (_vnf_bi_type(widget) is not _vnf_runtime.native_dismiss_type
            or fields is None or "event" in fields or "is_focused" in fields
            or not _vnf_key_same_function(widget.event, _vnf_runtime.native_dismiss_event)
            or not _vnf_key_same_function(widget.is_focused, _vnf_runtime.native_dismiss_focused)
            or getattr(widget, "allow_dismiss", None) is not None
            or getattr(widget, "text", None) is not None
            or getattr(widget, "text_tuple", None) is not None
            or getattr(widget, "afm_length", None) not in (None, 1)
            or _vnf_bi_type(widget.dismiss) not in (list, tuple, _VNF_NATIVE_LIST_TYPE)
            or list(widget.dismiss) != ["dismiss"]
            or not _vnf_bi_any(entry is default for entry in focus.focus_list)):
        return None
    pygame = renpy.display.behavior.pygame
    event = pygame.event.Event(pygame.MOUSEBUTTONUP, button=1, pos=(0, 0), mod=0)
    # Offer the row only where a player's click dismisses: the game's
    # dismiss keymap (engine's own check) may have dropped mouseup_1.
    if (not renpy.display.behavior.map_event(event, "dismiss")
            or not _vnf_native_dismiss_route(widget, event)):
        return None
    snapshot = _vnf_screen_input_snapshot()
    if _vnf_bi_any(row[5] for row in snapshot[0]):
        return None
    root = renpy.display.render.screen_render
    # Native hit testing can invoke game modal and focus-mask callbacks.
    # Inspect every participating render before making any synthetic query.
    pending, seen = [root], set()
    while pending:
        render = pending.pop()
        if _vnf_bi_id(render) in seen:
            continue
        seen.add(_vnf_bi_id(render))
        if len(seen) > 4096 or callable(getattr(render, "modal", None)):
            return None
        if _vnf_bi_any(callable(row[8]) for row in (getattr(render, "focuses", ()) or ())):
            return None
        pending.extend(child[0] for child in getattr(render, "children", ()) if child[3])
        pending.extend(getattr(render, "pass_focuses", ()) or ())
    width, height = renpy.config.screen_width, renpy.config.screen_height
    for px, py in ((.5, .1), (.5, .9), (.1, .5), (.9, .5), (.5, .5)):
        x, y = int(width * px), int(height * py)
        # A raw Modal sentinel is NOT empty space. The module wrapper loses
        # that distinction on older engines; use the render's own hit test.
        if root.focus_at_point(x, y, None) is not None:
            continue
        preferences = renpy.game.preferences
        # SDK6 selects by renpy.mobile, later SDKs by variant("mobile").
        # Exclude either configured rollback edge, including forced variants.
        sides = (getattr(preferences, "mobile_rollback_side", "disable"),
                 getattr(preferences, "desktop_rollback_side", "disable"))
        margin = getattr(renpy.config, "rollback_side_size", 0)
        if ("left" in sides and x < width * margin) or ("right" in sides and width - x < width * margin):
            continue
        return widget, scope, context, _vnf_runtime.timeline_serial, (x, y)
    return None

def _vnf_native_dismiss_current(locator):
    target = _vnf_native_dismiss_target()
    identity = locator[14]
    if (target is None or target[0] is not locator[3]
            or target[1] is not identity[1] or target[2] is not identity[2]
            or target[3] != identity[3]):
        return None
    return target

# Returned when the route is no longer current or no longer mapped: nothing
# ran, unlike the consumer's own veto (None).
_VNF_NATIVE_DISMISS_STALE = _VNF_NATIVE_OBJECT_TYPE()

def _vnf_run_native_dismiss(locator):
    target = _vnf_native_dismiss_current(locator)
    if target is None:
        return _VNF_NATIVE_DISMISS_STALE
    widget, scope, context, timeline, point = target
    behavior, focus = renpy.display.behavior, renpy.display.focus
    pygame = behavior.pygame
    event = pygame.event.Event(pygame.MOUSEBUTTONUP, button=1, pos=point, mod=0)
    if not behavior.map_event(event, "dismiss"):
        return _VNF_NATIVE_DISMISS_STALE
    scene = context.scene_lists
    previous, argument = scene.focused, focus.argument
    # Like the existing CaptureFocus executor, supply only the proven native
    # focus fields. Do not warp the desktop pointer or invoke unrelated hover
    # callbacks. The exact SDK consumer owns the return value and vetoes.
    try:
        scene.focused, focus.argument = widget, getattr(
            getattr(focus, "global_focus", getattr(focus, "default_focus", None)), "arg", None)
        try:
            return _vnf_pacing_kept(
                lambda: widget.event(event, point[0], point[1], 0.0))
        except renpy.display.core.IgnoreEvent:
            return None  # A game's veto is not successful dismissal.
    finally:
        if renpy.game.context() is context and scene.focused is widget:
            scene.focused, focus.argument = previous, argument

def _vnf_native_dismiss_rows():
    """One ordinary act row, with the same identity through every scrape."""
    try:
        target = _vnf_native_dismiss_target()
        if target is None:
            return []
        widget, scope, context, timeline, point = target
        cached = _vnf_runtime.native_dismiss_binding
        if cached is None or _vnf_native_dismiss_current(cached[1]) is None:
            label = u"Continue (click outside)"
            identity = ("native_dismiss", scope, context, timeline)
            def action():
                return _vnf_run_native_dismiss(locator)
            locator = ("_native_dismiss", widget, (), widget, label,
                ("NativeDismiss",), None, (), None, False, None,
                "_native_dismiss", (), ("native_dismiss", action), identity)
            cached = (action, locator)
            _vnf_runtime.native_dismiss_binding = cached
        action, locator = cached
        return [dict(label=locator[4], screen="_native_dismiss", actions=["NativeDismiss"],
            action_strs=["NativeDismiss"], _interaction_type="other", _wait_after_action=True,
            _displayable=widget, _action_obj=action, _native_locator=locator)]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return []  # An unproven native route is not an actionable control.

_vnf_runtime.hyperlink_bindings = _VNF_NATIVE_DICT_TYPE()
_vnf_runtime.hyperlink_layout_pending = None

def _vnf_capture_hyperlink_defaults():
    """Capture SDK contracts before game init replaces callbacks/handlers."""
    callback = getattr(renpy.store, "hyperlink_function", None)
    def code(function):
        return getattr(function, "__code__", getattr(function, "func_code", None))
    event_code = _vnf_key_function(renpy.text.text.Text.event)[1]
    return _VNF_NATIVE_DICT_TYPE(callback=callback, code=code(callback),
        handlers=_VNF_NATIVE_DICT_TYPE((name, (handler, code(handler))) for name, handler in
            getattr(renpy.config, "hyperlink_handlers", {}).items()),
        sound="activate_sound" in getattr(event_code, "co_names", ()))

_vnf_runtime.hyperlink_defaults = _vnf_capture_hyperlink_defaults()

def _vnf_hyperlink_labels(widget):
    """Read the engine's already substituted/custom-tag-processed tokens."""
    support = renpy.text.textsupport
    labels, hidden, active, ordinal = {}, [], None, 0
    for kind, value in widget.tokens or ():
        if kind == support.TAG:
            name = value.partition("=")[0]
            if name == "a":
                ordinal += 1  # Layout numbers every opening a tag.
                active = ordinal
                labels[active] = []
            elif name == "/a":
                active = None
            elif name in ("alt", "rt", "art"):
                hidden.append(name)
            elif hidden and name == "/" + hidden[-1]:
                hidden.pop()
            elif name in ("done", "_end"):
                break  # Predicted/hidden suffixes have no visible links.
            elif name == "p" and active is not None and not hidden:
                labels[active].append(u"\n")
        elif active is not None and not hidden:
            if kind == support.TEXT:
                labels[active].append(_vnf_text(value))
            elif kind == support.PARAGRAPH:
                labels[active].append(u"\n")
    return dict((key, u"".join(parts).strip()) for key, parts in labels.items())

def _vnf_hyperlink_kind(target, callback):
    defaults = getattr(_vnf_runtime, "hyperlink_defaults", {})
    code = getattr(callback, "__code__", getattr(callback, "func_code", None))
    if callback is not defaults.get("callback") or code is not defaults.get("code"):
        return "game", target
    handlers = getattr(renpy.config, "hyperlink_handlers", None)
    if handlers is None:
        # SDK6's default callback sends every colon target to webbrowser.
        return ("external" if ":" in target else "opens"), target
    resolved = target if ":" in target else renpy.config.hyperlink_protocol + ":" + target
    protocol = resolved.partition(":")[0]
    if protocol not in handlers:
        return "external", resolved
    handler = handlers[protocol]
    native = defaults.get("handlers", {}).get(protocol)
    if (native is None or handler is not native[0]
            or getattr(handler, "__code__", getattr(handler, "func_code", None)) is not native[1]):
        return "game", resolved
    if protocol in ("call_in_new_context", "show", "showmenu"):
        return "opens", resolved
    return ("story" if protocol in ("jump", "call") else "game"), resolved

def _vnf_hyperlink_probe_points(x, y, w, h):
    """Bounded interior and edge probes; only the native hit grants access.

    Fractional inset probes miss exposed strips narrower than ten percent.
    Also try half a pixel inside each edge, including each edge's midpoint.
    Arbitrary masked holes can still be conservatively undiscoverable.
    """
    for px, py in ((.5, .5), (.1, .1), (.9, .1), (.1, .9), (.9, .9)):
        yield x + w * px, y + h * py
    dx, dy = _vnf_bi_min(.5, w / 2.0), _vnf_bi_min(.5, h / 2.0)
    for sx, sy in ((dx, dy), (w - dx, dy), (dx, h - dy), (w - dx, h - dy),
                   (dx, h / 2.0), (w - dx, h / 2.0), (w / 2.0, dy), (w / 2.0, h - dy)):
        yield x + sx, y + sy

def _vnf_hyperlink_render_points(snapshot, render):
    """SDK6 candidates in native hit coordinates, never a hit verdict."""
    focuses = renpy.display.focus.focus_list
    indexes = getattr(snapshot, "indexes", {})
    cached = indexes.get("hyperlink_points")
    if cached is not None and cached[0] is render and cached[1] is focuses:
        return cached[2]
    points = {}
    render_type = renpy.display.render.Render
    text_type = renpy.text.text.Text

    def number(value):
        # Native absolute offsets are float subclasses on SDK6.
        return (isinstance(value, (_vnf_bi_type(0), _vnf_bi_type(2 ** 80), _vnf_bi_type(0.0)))
            and _vnf_slider_number(float(value)))

    def visit(node, owner, path, ancestors):
        if not isinstance(node, render_type):
            return
        if _vnf_bi_id(node) in ancestors or len(ancestors) > 256:
            raise ValueError("Invalid native hyperlink render tree")
        ancestors = ancestors + (_vnf_bi_id(node),)
        if node.focus_screen is not None:
            owner = node.focus_screen
        for widget, index, x, y, w, h, mx, my, mask in node.focuses or ():
            if (not isinstance(widget, text_type) or not isinstance(index, int)
                    or mx is not None or not _vnf_bi_all(number(n) for n in (x, y, w, h))
                    or _vnf_bi_min(w, h) <= 0):
                continue
            target = points.setdefault((_vnf_bi_id(widget), index, _vnf_bi_id(owner)), [])
            for sx, sy in _vnf_hyperlink_probe_points(x, y, w, h):
                # Own focuses are tested BEFORE node.forward. Only invert
                # the ancestors' child-input transforms, then add offsets.
                for reverse, xo, yo in _vnf_bi_reversed(path):
                    if reverse is not None:
                        sx, sy = reverse.transform(sx, sy)
                    sx, sy = sx + xo, sy + yo
                if number(sx) and number(sy):
                    target.append((int(sx), int(sy)))
        for child, xo, yo, focus, main in node.children:
            if not focus or not number(xo) or not number(yo):
                continue
            reverse = node.reverse if node.forward is not None else None
            if node.forward is not None and reverse is None:
                continue  # No proven inverse for this child path.
            visit(child, owner, path + ((reverse, xo, yo),), ancestors)
        for child in node.pass_focuses or ():
            # Native pass_focuses receives the same input coordinates.
            visit(child, owner, path, ancestors)

    visit(render, None, (), ())
    indexes["hyperlink_points"] = (render, focuses, points)
    return points

def _vnf_hyperlink_hit(widget, index, owner, snapshot):
    """The native root retains clipping, overlap and sub-focus authority."""
    hit_link, drawn = False, False
    render = renpy.display.render.screen_render
    for focus in renpy.display.focus.focus_list:
        if (focus.widget is not widget or focus.arg != index
                or getattr(focus, "screen", None) is not owner):
            continue
        rect = tuple(getattr(focus, name, None) for name in ("x", "y", "w", "h"))
        if not _vnf_bi_all(_vnf_slider_number(n) for n in rect) or _vnf_bi_min(rect[2:]) <= 0:
            continue
        drawn = True
        x, y, w, h = rect
        for sx, sy in _vnf_hyperlink_probe_points(x, y, w, h):
            hit = render.focus_at_point(int(sx), int(sy), None)
            if (_vnf_is_sequence(hit) and len(hit) >= 3 and hit[0] is widget
                    and hit[1] == index and hit[2] is owner):
                hit_link = True
                break
        if hit_link:
            break
    if not hit_link and drawn and _vnf_is_renpy6:
        # SDK6 Text stores already-unscaled focuses, but take_focuses
        # applies Text.reverse again. Derive candidates from the render,
        # preserving the root's clipping, modal and overlap authority.
        points = _vnf_hyperlink_render_points(snapshot, render)
        for x, y in points.get((_vnf_bi_id(widget), index, _vnf_bi_id(owner)), ()):
            hit = render.focus_at_point(x, y, None)
            if (_vnf_is_sequence(hit) and len(hit) >= 3 and hit[0] is widget
                    and hit[1] == index and hit[2] is owner):
                hit_link = True
                break
    return hit_link

def _vnf_hyperlink_layout_pending():
    pending = getattr(_vnf_runtime, "hyperlink_layout_pending", None)
    if pending is None:
        return False
    if (pending[0] is renpy.display.focus.focus_list
            and pending[1] is renpy.game.context()
            and pending[2] == _vnf_runtime.timeline_serial
            and pending[3] == getattr(pending[1], "current", None)):
        return True
    _vnf_runtime.hyperlink_layout_pending = None
    return False

def _vnf_prepare_hyperlink_layouts(snapshot=None, widget=None):
    """SDK6 can age layouts out while their native render remains drawn."""
    if not _vnf_is_renpy6:
        return True
    if not _vnf_focus_snapshot_is_current():
        return False
    missing = {}
    for focus in tuple(renpy.display.focus.focus_list):
        text, index, owner = focus.widget, focus.arg, getattr(focus, "screen", None)
        if ((widget is not None and text is not widget) or _vnf_bi_id(text) in missing
                or not isinstance(text, renpy.text.text.Text) or not isinstance(index, int)
                or getattr(text, "mask", None) is not None):
            continue
        try:
            if text.get_layout() is not None:
                continue
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            continue  # A broken game lookup is not native cache expiry.
        if snapshot is None:
            snapshot = _vnf_screen_input_snapshot()
        if owner is not None:
            row = _vnf_bi_next((row for row in snapshot[0] if row[3] is owner), None)
            if row is None or _vnf_screen_root_blocker(row[2], snapshot) is not None:
                continue
        elif _vnf_bi_any(row[5] for row in snapshot[0]):
            continue
        if _vnf_hyperlink_hit(text, index, owner, snapshot):
            missing[_vnf_bi_id(text)] = text
    if not missing:
        return True
    context = renpy.game.context()
    _vnf_runtime.hyperlink_layout_pending = (renpy.display.focus.focus_list,
        context, _vnf_runtime.timeline_serial, getattr(context, "current", None))
    _vnf_mark_focus_snapshot_stale()
    for text in missing.values():
        renpy.display.render.redraw(text, 0)
    return False

def _vnf_hyperlink_facts(widget, index, owner, snapshot, labels=None, reading=False):
    """Only the exact drawn link can grant authority, including its sub-focus."""
    if (not _vnf_focus_snapshot_is_current()
            or not isinstance(widget, renpy.text.text.Text)
            or getattr(widget, "mask", None) is not None):
        return None
    layout = widget.get_layout()
    target = getattr(layout, "hyperlink_targets", {}).get(index)
    if not isinstance(target, basestring):
        return None
    functions = widget.style.hyperlink_functions
    if len(functions) < 2 or not callable(functions[1]):
        return None
    label = (labels if labels is not None else _vnf_hyperlink_labels(widget)).get(index)
    if label is None:
        return None
    root, layer, tag = widget, None, "_hyperlinks"
    if owner is not None:
        row = _vnf_bi_next((row for row in snapshot[0] if row[3] is owner), None)
        if row is None or _vnf_screen_root_blocker(row[2], snapshot) is not None:
            return None
        layer, tag, root = row[:3]
    elif _vnf_bi_any(row[5] for row in snapshot[0]):
        return None
    if not _vnf_hyperlink_hit(widget, index, owner, snapshot):
        return None
    check = getattr(widget, "hyperlink_sensitive", None)
    sensitive = bool(check(target)) if callable(check) else bool(functions[3](target)) if len(functions) > 3 else True
    # A native click during slow text finishes revelation, not the link.
    if not reading:
        sensitive = sensitive and not (getattr(widget, "slow", False) and widget.style.slow_abortable)
    kind, resolved = _vnf_hyperlink_kind(target, functions[1])
    callback = functions[1]
    handler = None
    defaults = getattr(_vnf_runtime, "hyperlink_defaults", {})
    if callback is defaults.get("callback"):
        handler = getattr(renpy.config, "hyperlink_handlers", {}).get(resolved.partition(":")[0])
    dispatch = (callback, getattr(callback, "__code__", getattr(callback, "func_code", None)),
                handler, getattr(handler, "__code__", getattr(handler, "func_code", None)))
    return dict(target=target, label=label or u"[unlabelled link]", callback=functions[1],
        sensitive=sensitive, root=root, layer=layer, tag=tag, kind=kind, resolved=resolved,
        dispatch=dispatch, effect=(handler if handler is not None else callback))

def _vnf_hyperlink_current(locator, snapshot=None, require_sensitive=True):
    record = locator[14][1]
    if (renpy.game.context() is not record["context"]
            or getattr(record["context"], "current", None) != record["node"]
            or _vnf_runtime.timeline_serial != record["timeline"]):
        return None
    try:
        facts = _vnf_hyperlink_facts(locator[3], record["index"], record["owner"],
            snapshot if snapshot is not None else _vnf_screen_input_snapshot())
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None
    if (facts is None or facts["callback"] is not record["callback"]
            or facts["root"] is not locator[1] or facts["label"] != locator[4]
            or facts["target"] != record["target"] or facts["kind"] != record["kind"]
            or facts["resolved"] != record["resolved"]
            or _vnf_bi_any(before is not after for before, after in _vnf_bi_zip(record["dispatch"], facts["dispatch"]))
            or (require_sensitive and not facts["sensitive"])):
        return None
    return facts

def _vnf_hyperlink_assessment(locator, facts=None):
    record = locator[14][1]
    facts = facts if facts is not None else _vnf_hyperlink_current(locator, require_sensitive=False)
    if facts is None:
        return "changed"
    binding = record["effect_binding"]
    return "matched" if binding is None else _vnf_assess_action_binding(binding, facts["effect"])

def _vnf_run_hyperlink(locator):
    facts = _vnf_hyperlink_current(locator)
    if facts is None:
        raise ValueError("The hyperlink changed before execution; read state again")
    if _vnf_binding_policy_refusal(_vnf_hyperlink_assessment(locator, facts)):
        raise ValueError("The hyperlink callback binding is not proven")
    if facts["kind"] == "external" and getattr(vnf_player, "external_links", "return") != "open":
        raise _VNFExternalLinkReturned([facts["resolved"]])
    # Call the style callback, not config.hyperlink_handlers. Games can
    # replace this callback, and its control transfers belong to the engine.
    context, focus = renpy.game.context(), renpy.display.focus
    scene = context.scene_lists
    previous, argument = scene.focused, focus.argument
    try:
        scene.focused, focus.argument = locator[3], locator[14][1]["index"]
        if getattr(_vnf_runtime, "hyperlink_defaults", {}).get("sound"):
            renpy.exports.play(locator[3].style.activate_sound)
        return facts["callback"](facts["target"])
    finally:
        if renpy.game.context() is context and scene.focused is locator[3]:
            scene.focused, focus.argument = previous, argument
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        _vnf_runtime._vnf_last_snapshot_texts = None

def _vnf_hyperlink_binding(widget, index, owner, facts):
    context = renpy.game.context()
    record = _VNF_NATIVE_DICT_TYPE(index=index, owner=owner, context=context, node=getattr(context, "current", None),
        timeline=_vnf_runtime.timeline_serial, target=facts["target"], callback=facts["callback"],
        kind=facts["kind"], resolved=facts["resolved"], dispatch=facts["dispatch"],
        effect_binding=_vnf_capture_action_binding(facts["effect"]) if facts["kind"] == "game" else None,
        control_id="link:" + _vnf_uuid_module.uuid4().hex)
    def action():
        return _vnf_run_hyperlink(locator)
    locator = (facts["tag"], facts["root"], (), widget, facts["label"], ("Hyperlink",),
        None, (), None, False, facts["layer"], facts["tag"], (),
        ("hyperlink", action), ("hyperlink", record))
    return action, locator

def _vnf_hyperlink_rows(snapshot):
    """Links remain discoverable on say screens when ordinary scraping is off."""
    text_type = getattr(getattr(getattr(renpy, "text", None), "text", None), "Text", None)
    if text_type is None:
        return []
    previous = getattr(_vnf_runtime, "hyperlink_bindings", {})
    bindings, rows, labels = _VNF_NATIVE_DICT_TYPE(), [], {}
    external = _VNF_NATIVE_DICT_TYPE()
    for focus in tuple(renpy.display.focus.focus_list):
        widget, index, owner = focus.widget, focus.arg, getattr(focus, "screen", None)
        if not isinstance(widget, text_type) or not isinstance(index, int):
            continue
        key = (_vnf_bi_id(widget), index, _vnf_bi_id(owner))
        if key in bindings:
            continue  # A wrapped link can have several focus rectangles.
        try:
            if _vnf_bi_id(widget) not in labels:
                labels[_vnf_bi_id(widget)] = _vnf_hyperlink_labels(widget)
            facts = _vnf_hyperlink_facts(widget, index, owner, snapshot, labels[_vnf_bi_id(widget)])
            if facts is None:
                continue
            cached = previous.get(key)
            # A game can change its callback's destination in place (a
            # Partial keyword): that is a new control. The old ID keeps
            # refusing at act time, since it holds the old binding.
            if cached is None or _vnf_hyperlink_assessment(cached[1], _vnf_hyperlink_current(
                    cached[1], snapshot, False)) == "changed":
                cached = _vnf_hyperlink_binding(widget, index, owner, facts)
            bindings[key] = cached
            action, locator = cached
            if facts["kind"] == "external" and facts["sensitive"]:
                external[locator[14][1]["control_id"]] = facts["resolved"]
            descriptions = {"opens": "link: opens a popup or screen; returns here",
                "story": "link: changes the story", "game": "link: game-defined action",
                "external": "external link: " + facts["resolved"]}
            rows.append(dict(id=locator[14][1]["control_id"], label=facts["label"],
                screen=facts["tag"], actions=["Hyperlink"], action_strs=["Hyperlink"],
                annotation=descriptions[facts["kind"]], description=descriptions[facts["kind"]],
                disabled=not facts["sensitive"], _interaction_type="other",
                _wait_after_action=facts["kind"] != "external", _story_entry=facts["kind"] == "story",
                _displayable=widget, _action_obj=action, _native_locator=locator))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_log("Hyperlink discovery refused: " + _vnf_bi_type(exc).__name__)
    _vnf_runtime.hyperlink_bindings = bindings
    if external and getattr(vnf_player, "auto_advance", False):
        say = _vnf_presented_say()
        if say:
            # Suppress only the transient links already delivered in
            # this say. Never suppress HUD links or a mixed decision.
            widget = say.get("widget")
            if isinstance(widget, tuple) and len(widget) == 3:
                widget = renpy.display.screen.get_widget(*widget)
            if not _vnf_bi_any(row["_displayable"] is widget and row["_wait_after_action"]
                               and not row["disabled"] for row in rows):
                sent = _vnf_report_external_links(say, [external[row["id"]] for row in rows
                    if row["_displayable"] is widget and row["id"] in external])
                rows = [row for row in rows if row["_displayable"] is not widget
                        or external.get(row["id"]) not in sent]
    return rows

def _vnf_dialogue_links_waiting():
    """Return the pacing hold reason. Only offer a drawn decision."""
    owner = _vnf_presented_say()
    if owner is None:
        return False
    widget = owner.get("widget")
    if isinstance(widget, tuple) and len(widget) == 3:
        widget = renpy.display.screen.get_widget(*widget)
    if not isinstance(widget, renpy.text.text.Text):
        return False
    slow = getattr(widget, "slow", False)
    if not _vnf_focus_snapshot_is_current():
        return "dialogue_revealing" if _vnf_hyperlink_labels(widget) else False
    # A rebuilt Text can keep slow set even after drawing all links.
    # Release only once every processed link has a verified focus and
    # none is an in-game decision. This never enables a native click.
    unseen = _vnf_hyperlink_labels(widget) if slow else None
    if slow and not unseen:
        return False
    if not _vnf_prepare_hyperlink_layouts(widget=widget):
        return "dialogue_revealing"
    snapshot = None
    external = []
    for focus in renpy.display.focus.focus_list:
        if focus.widget is not widget:
            continue  # A permanent HUD link does not hold unrelated dialogue.
        if snapshot is None:
            snapshot = _vnf_screen_input_snapshot()
        facts = _vnf_hyperlink_facts(widget, focus.arg, getattr(focus, "screen", None),
            snapshot, reading=slow)
        if slow and facts is not None:
            unseen.pop(focus.arg, None)
        if facts is not None and facts["sensitive"]:
            if facts["kind"] != "external":
                return "dialogue_revealing" if slow else "dialogue_links"
            if facts["resolved"] not in external:
                external.append(facts["resolved"])
    if unseen:
        return "dialogue_revealing"
    # An automatic reader may never see this frame. Keep the resolved
    # destination with the story, once per drawn say, without firing it.
    if external and getattr(vnf_player, "auto_advance", False):
        _vnf_report_external_links(owner, external)
    return False

def _vnf_report_external_links(owner, external):
    # Both focus discovery and pacing can reach this before the other.
    # A manual reader still needs the actual control.
    if (not getattr(vnf_player, "enabled", False)
            or not getattr(_vnf_runtime, "_vnf_auto_advance_active", False)
            or getattr(_vnf_runtime, "rewind_hold", None) is not None
            or _vnf_native_afm_paused(True, _vnf_effective_dialogue_advance_mode())):
        return ()
    sent = owner.setdefault("reported_links", _VNF_NATIVE_LIST_TYPE())
    for url in external:
        if url not in sent and _vnf_publish_narration(u"[external link: " + url + u"]"):
            sent.append(url)
    return sent

_vnf_timer_descriptions = _VNF_NATIVE_DICT_TYPE()
_vnf_timer_exempt_screens = _VNF_NATIVE_DICT_TYPE()

@_vnf_adapter_registration
def _vnf_exempt_screen_timers(screen_tag, reason):
    """Declare one screen's timers cosmetic for timed decisions.

    Only for timers the adapter verified cannot end or change a decision
    (clocks, animations). They are never held, never published as a
    countdown and never offered a release control.
    """
    _vnf_validate_adapter_name(screen_tag)
    _vnf_validate_adapter_name(reason)
    if len(screen_tag) > 512 or len(reason) > 512:
        raise ValueError("Timer exemptions are limited to 512 characters")
    _vnf_timer_exempt_screens[screen_tag] = reason

# Text that follows its decision surface: a game that draws its controls
# in one interaction and their question a moment later. The longest hold
# an adapter may declare, in seconds; act and wait replies can come this
# much later on a declared surface, and nowhere else.
_VNF_TEXT_FOLLOWS_MAX_SECONDS = 5.0
_vnf_text_follows_rules = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_expect_text_after(target, seconds):
    """Hold act and wait replies on a surface whose text comes a moment later.

    target is a screen tag, matched against the screens of the published
    decision rows, or a predicate called with copies of those rows that
    returns True for the surface. seconds is the most a reply waits for
    the text, at most _VNF_TEXT_FOLLOWS_MAX_SECONDS.
    """
    import math as _follows_math
    if not callable(target):
        _vnf_validate_adapter_name(target)
        if len(target) > 512:
            raise ValueError("Screen tags are limited to 512 characters")
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or _follows_math.isnan(seconds) or seconds <= 0
            or seconds > _VNF_TEXT_FOLLOWS_MAX_SECONDS):
        raise ValueError("The text hold must be a number of seconds above 0 and at most 5")
    _vnf_text_follows_rules.append((target, float(seconds)))

def _vnf_text_follows_seconds(interactions, modal_texts):
    """How long a reply may wait for this surface's text; None when not declared.

    Only while the interaction shows no text of its own: no dialogue
    line, no text drawn outside screens and no awaited screen's text.
    """
    if not _vnf_text_follows_rules or not interactions:
        return None
    if _vnf_bi_any(texts for texts in modal_texts.values()):
        return None
    if _vnf_presented_say() is not None:
        return None
    screens = _VNF_NATIVE_SET_TYPE(row.get("screen") for row in interactions)
    hold = None
    for target, seconds in list(_vnf_text_follows_rules):
        if hold is not None and seconds <= hold:
            continue
        if not callable(target):
            matched = target in screens
        else:
            try:
                # Deep copies: a predicate cannot change a published
                # row, nested lists such as action_strs included.
                matched = target(__import__("copy").deepcopy(
                    [_VNF_NATIVE_DICT_TYPE(row) for row in interactions])) is True
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as exc:
                _vnf_note_adapter_failure("text_follows", target, _vnf_bi_type(exc).__name__)
                matched = False
        if matched:
            hold = seconds
    return hold

@_vnf_adapter_registration
def _vnf_set_timer_description(target, description):
    """Name a native Jump/Call timer target without executing game code."""
    _vnf_validate_adapter_name(target)
    _vnf_validate_adapter_name(description)
    if len(target) > 512 or len(description) > 512:
        raise ValueError("Timer descriptions are limited to 512 characters")
    _vnf_timer_descriptions[target] = description

def _vnf_timer_part_outcome(part, bind=False, writers=None):
    """What one captured SDK timer action does when it fires.

    The one timer classifier: the hold decision and the published outcome
    both read it. Exact SDK classes only (a class name never grants
    authority); never runs a callback to guess. A Jump/Call, Return, or
    a curried ui.jumps/ui.returns/renpy.jump/renpy.call (Curry up to 7.4,
    Partial from 7.5, Function) ends the decision. Hide/Show, the SDK
    display and audio actions (Notify, ToggleScreen, With, ...) and the
    known non-returning actions do not.
    """
    unknown = _VNF_NATIVE_DICT_TYPE(kind="game_defined")
    facts = _vnf_choice_action_facts(part)[0]
    display = getattr(_vnf_runtime, "action_binding_types", {}).get(("timer_display",), ())
    if facts["native"] in ("Hide", "Show") or _vnf_bi_any(
            _vnf_bi_type(part) is cls for cls in display):
        # The cookbook countdown [Hide("countdown"), Jump(...)] keeps
        # its Jump outcome.
        return _VNF_NATIVE_DICT_TYPE(kind="nonreturning")
    if facts["kind"] == "returning":
        result = _VNF_NATIVE_DICT_TYPE(kind="return")
        if bind:
            result["_payload"] = _vnf_capture_binding_value(facts["value"], "timer_return")
        return result
    if facts["kind"] == "nonreturning":
        if writers is not None and facts["native"] and facts["native"].startswith(("Set", "Toggle")):
            writers.append(part)
        return _VNF_NATIVE_DICT_TYPE(kind="nonreturning")
    kind, label = _vnf_control_flow_end(part, facts["native"])
    if kind is None:
        return unknown
    result = _VNF_NATIVE_DICT_TYPE(kind=kind)
    strings = (_vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b""))
    if label is None and facts["native"] in ("Curry", "Partial", "Function"):
        keywords = getattr(part, "keywords" if facts["native"] == "Partial" else "kwargs", None)
        if _vnf_binding_container_kind(keywords) == "dict":
            # Bypass custom mapping hooks and never hash an opaque key.
            for key, item in _VNF_NATIVE_DICT_TYPE.items(keywords):
                if _vnf_bi_any(_vnf_bi_type(key) is cls for cls in strings) and key == "label":
                    label = item
                    break
    plain = _vnf_bi_any(_vnf_bi_type(label) is cls for cls in strings)
    if bind:
        # Local labels can be (filename, line). Read only exact scalar
        # components by value. Opaque labels are bound by identity.
        local = (_vnf_bi_type(label) is _vnf_bi_type(()) and len(label) <= 512
                 and _vnf_bi_all(_vnf_bi_any(_vnf_bi_type(item) is cls
                     for cls in strings + (_vnf_bi_type(0), _vnf_bi_type(1 << 64))) for item in label))
        result["_payload"] = _vnf_capture_binding_value(label, "value" if plain or local else "identity")
    if bind and kind == "call":
        args = getattr(part, "args", ())
        kwargs = getattr(part, "keywords" if facts["native"] == "Partial" else "kwargs", None)
        # Bound nested values separately from the positional and keyword
        # headers. A large argument must not hide a later scalar.
        result["_payload"] = ("tuple", (
            result["_payload"], _vnf_capture_binding_value(args, "items"),
            _vnf_capture_binding_value(_VNF_NATIVE_DICT_TYPE() if kwargs is None else kwargs, "mapping")))
    if plain and isinstance(label, basestring) and label and len(label) <= 512:
        result["target"] = _vnf_text(label)
        description = globals().get("_vnf_timer_descriptions", {}).get(label)
        if description is not None:
            result["description"] = _vnf_text(description)
    return result

def _vnf_timer_terminal_outcome(terminal, bind):
    if len(terminal) == 1:
        return terminal[0]
    # An action list or alternate branches may have no single public
    # outcome. Keep each known destination private for release checks.
    result = _VNF_NATIVE_DICT_TYPE(kind="game_defined")
    if bind and _vnf_bi_any("_payload" in row for row in terminal):
        result["_payload"] = ("tuple", tuple(
            ("tuple", (_vnf_capture_binding_value(row["kind"]), row.get("_payload", ("unknown",))))
            for row in terminal))
    return result

def _vnf_timer_outcome(action, depth=0, bind=False, writers=None, tick=None):
    """Describe only captured SDK actions; never run a callback to guess."""
    unknown = _VNF_NATIVE_DICT_TYPE(kind="game_defined")
    if _vnf_is_sequence(action):
        if depth >= 4 or len(action) > 256:
            return unknown
        if bind and not depth and writers is None:
            writers = _VNF_NATIVE_LIST_TYPE()
        outcomes = [_vnf_timer_outcome(part, depth + 1, bind, writers) for part in action]
        terminal = [row for row in outcomes if row["kind"] != "nonreturning"]
        if not terminal:
            # [Hide("toast"), SetVariable(...)] ends nothing, like each part.
            return _VNF_NATIVE_DICT_TYPE(kind="nonreturning")
        result = _vnf_timer_terminal_outcome(terminal, bind)
        if not depth and writers and _vnf_bi_any(part is not None for part in writers):
            # The public ending omits side effects. Keep SDK writes in
            # the private identity of the complete terminal action list:
            # [SetVariable("route", ...), Return(True)] chooses a route
            # even though its return value never changes. A countdown's
            # pure tick above still has no terminal payload.
            base = result.get("_payload", ("unknown",))
            sequence = _vnf_capture_action_binding(writers)
            result["_payload"] = ("tuple", (base, ("action", sequence)))
            if sequence[0] == "sequence":
                # The wrapped If preserves the exact action objects outside
                # its branch. Only those writes also run on the chosen tick.
                common = None if tick is None else tuple(
                    i for i, part in enumerate(writers) if part is not None
                    and _vnf_bi_any(part is actual for actual in tick))
                result["_writes"] = (base, sequence[1], common)
        return result
    outcome = _vnf_timer_part_outcome(action, bind, writers)
    if writers is not None and outcome["kind"] != "nonreturning":
        # Retain each ending's position among the writers. Jump and
        # Call may prevent all following actions from running.
        writers.append(None)
    if not bind and outcome["kind"] in ("jump", "call") and "target" not in outcome:
        return unknown
    return outcome

def _vnf_timer_can_end_decision(action, depth=0):
    """Whether a timer's captured action can end the current decision.

    timed_choices=auto holds exactly what _vnf_timer_part_outcome names
    as ending it, anywhere in an action list (the cookbook countdown's
    [Hide(...), Jump(...)], ui.timer(10.0, ui.jumps("menu1_slow")),
    Function(renpy.jump, ...)). A repeating SetVariable tick says nothing
    about how a countdown ends and is not held; such games opt into
    timed_choices=hold.

    The scan keeps _vnf_timer_outcome's bounds (256 parts, 4 levels), so
    a realistic list (a HUD tick resetting many stats) is read in full.
    A list beyond them has parts nobody examined, and any of them may end
    the decision: it is held, never treated as a cosmetic tick.
    """
    if action is None:
        return False
    if _vnf_is_sequence(action):
        if depth >= 4 or len(action) > 256:
            return True
        return _vnf_bi_any(_vnf_timer_can_end_decision(part, depth + 1) for part in action)
    return _vnf_timer_part_outcome(action)["kind"] in ("jump", "call", "return")

_vnf_runtime.if_branches = None
_vnf_runtime.timer_if_alternatives = None

def _vnf_if_alternatives(action, depth=0):
    """Whole alternative actions If() could have given this action instead.

    If() returns the chosen branch itself, so a timer only ever holds the
    branch its last screen evaluation picked: the cookbook countdown
    If(time > 0, SetVariable(...), [Hide(...), Jump(...)]) is a SetVariable
    until its last tick. _vnf_wrap_if records each untaken branch by the
    identity of the returned object; this walk is transitive (an untaken
    branch that is itself an If() result) and substitutes inside lists, so
    [If(a, X, Y), Z] offers [Y, Z], not Y alone.

    Identity is the only link: an action object the game shares between
    an If() and another timer (a store-level singleton) lends that timer
    the If()'s untaken branch too. Results are kept alive in the ring
    (32 distinct entries) so an id cannot be reused while it is consulted.
    Newest first: the evaluation that built this timer's action comes
    before older ones, and in an action list every part's current one
    comes before any part's history, so the bound below never drops it.
    """
    ring = getattr(_vnf_runtime, "if_branches", None)
    if not ring or action is None or depth > 4:
        return ()
    found = []
    for result, other in _vnf_bi_reversed(ring):
        if result is action and not _vnf_bi_any(other is seen for seen in found):
            found.append(other)
            found.extend(_vnf_if_alternatives(other, depth + 1))
    if _vnf_is_sequence(action):
        # Round by round across the list's parts: every part's newest
        # (current) alternative before any part's older ones, so one
        # part's redraw history cannot fill the bound and hide another
        # part's current ending.
        parts = list(action[:256])
        per_part = [[parts[:index] + [alternative] + parts[index + 1:]
                     for alternative in _vnf_if_alternatives(part, depth + 1)]
                    for index, part in enumerate(parts)]
        rank = 0
        while len(found) < 16 and _vnf_bi_any(rank < len(rows) for rows in per_part):
            for rows in per_part:
                if rank < len(rows):
                    found.append(rows[rank])
            rank += 1
    return tuple(found[:16])

def _vnf_wrap_if(original):
    """Remember the untaken branch of If(); return the native result unchanged."""
    def wrapped(expression, true=None, false=None):
        result = original(expression, true, false)
        other = false if result is true and result is not false else true
        if (result is not None and other is not None and other is not result
                and not isinstance(result, basestring)
                and (callable(other) or _vnf_is_sequence(other))):
            try:
                ring = getattr(_vnf_runtime, "if_branches", None)
                if ring is None:
                    ring = _VNF_NATIVE_LIST_TYPE()
                    _vnf_runtime.if_branches = ring
                # A screen redraw re-evaluates the same If(): move that
                # pair to the newest place instead of letting its
                # repeats evict other timers' branches.
                ring[:] = [pair for pair in ring
                           if not (pair[0] is result and pair[1] is other)]
                ring.append((result, other))
                del ring[:-32]
            except Exception:
                pass  # Never change what If() returns.
        return result
    # The SDK's own native name: under Python 2 an .rpy string literal is
    # unicode, which a function's __name__ refuses (6.99/7.x boot error).
    wrapped.__name__ = getattr(original, "__name__", wrapped.__name__)
    return _VNFPublicCallable(wrapped, "If", original)

def _vnf_wrap_timer_init(original):
    """Bind a new Timer to the If() alternatives of its action.

    The binding lives in a runtime side table keyed by the TimerState, not
    on the Timer: a legacy ui.timer can be pickled into a save, and the
    untaken branch must not travel with it. It names the action it was
    computed for, so a replacing Timer with another action never inherits it.
    """
    def init(timer, *args, **kwargs):
        original(timer, *args, **kwargs)
        if getattr(globals().get("_vnf_runtime"), "if_branches", None):
            try:
                alternatives = _vnf_if_alternatives(timer.function)
                if alternatives:
                    table = getattr(_vnf_runtime, "timer_if_alternatives", None)
                    if table is None:
                        import weakref as _timer_weakref
                        table = _timer_weakref.WeakKeyDictionary()
                        _vnf_runtime.timer_if_alternatives = table
                    table[timer.state] = (timer.function, alternatives)
            except Exception:
                pass  # Never break a native Timer.
    return init

# At init -990, after the SDK's common If(): a game's own If() defined
# later replaces this one and stays unexamined.
if callable(getattr(renpy.store, "If", None)):
    renpy.store.If = _vnf_wrap_if(_vnf_save_original("If", renpy.store, "If"))

def _vnf_timer_alternatives(timer):
    table = getattr(_vnf_runtime, "timer_if_alternatives", None)
    entry = table.get(timer.state) if table is not None else None
    return entry[1] if entry is not None and entry[0] is timer.function else ()

def _vnf_timer_cosmetic(action):
    """Every part is a known non-returning SDK action (SetVariable, Hide, ...).

    A list longer than the 256 parts examined is not known to be cosmetic.
    """
    parts = _vnf_choice_action_parts(action)
    return bool(parts) and len(parts) <= 256 and _vnf_bi_all(
        _vnf_timer_part_outcome(part)["kind"] == "nonreturning" for part in parts)

def _vnf_timer_branches(timer):
    """The If() alternatives that count for this timer, else none.

    Only a taken branch that is itself cosmetic (the cookbook tick) is a
    countdown towards its alternative. A taken game callback (a real-time
    minigame step: If(steps > 100, Return(score), Function(step))) keeps
    the game's own schedule until If() actually picks the ending branch.
    """
    if not _vnf_timer_cosmetic(timer.function):
        return ()
    return _vnf_timer_alternatives(timer)

def _vnf_timer_branches_can_end(timer):
    """A cosmetic tick whose If() can reach an ending action ends the decision from the start."""
    return (_vnf_timer_can_end_decision(timer.function)
            or _vnf_bi_any(_vnf_timer_can_end_decision(branch) for branch in _vnf_timer_branches(timer)))

def _vnf_timer_target_changed(before, after):
    # Reuse the bounded SDK value comparator for Return values and
    # Call arguments. No game-defined equality or string conversion.
    if before["kind"] != after["kind"] or before.get("target") != after.get("target"):
        return True
    if _vnf_compare_action_binding_records(
            before.get("_tick_writes", ("none",)), after.get("_tick_writes", ("none",))) == "changed":
        return True
    if ("_payload" in before) != ("_payload" in after):
        return True
    if "_payload" in before:
        return _vnf_binding_value_assessment(before["_payload"], after["_payload"]) == "changed"
    return False

def _vnf_timer_branches_outcome(timer, bind=False):
    """The taken outcome, or for a cosmetic tick the one ending outcome of its alternatives."""
    tick = _VNF_NATIVE_LIST_TYPE() if bind else None
    outcome = _vnf_timer_outcome(timer.function, 0, bind, tick)
    branches = _vnf_timer_branches(timer)
    if not branches:
        return outcome
    terminal = []
    for row in (_vnf_timer_outcome(branch, 0, bind, tick=tick) for branch in branches):
        if (row["kind"] != "nonreturning"
                and _vnf_bi_all(_vnf_timer_target_changed(prior, row) for prior in terminal)):
            terminal.append(row)
    if not terminal:
        return outcome
    result = _vnf_timer_terminal_outcome(terminal, bind)
    # If(counting, [SetVariable("route", ...), decrement], Return(...))
    # runs the chosen branch's writers before reaching the advertised
    # ending. They are part of what the pending release authorizes too.
    # An empty sequence still identifies a cosmetic branch. Dropping
    # the last writer is different from reaching the actual ending.
    if tick is not None:
        result["_tick_writes"] = _vnf_capture_action_binding(tick)
    return result

def _vnf_timer_may_end(timer):
    """Whether this game timer may end what it is drawn over: the one rule
    for the timed-choice hold (timed_choices=auto) and the held line.

    A readable Jump/Call/Return, now or as the If() alternative of a
    cosmetic tick (the cookbook countdown), ends it. Otherwise a repeating
    timer is background polling (a music quantizer or HUD clock running
    Function(...)): it does not end the line, and the game still waits for
    a click. A one-shot timer with an unreadable game action may end it.
    Cost: a rare repeating Function that does end the line moves the story
    on by itself after the agent was told to advance; the next reply shows it.
    """
    if _vnf_timer_branches_can_end(timer):
        return True
    if getattr(timer, "repeat", False):
        return False
    return _vnf_timer_outcome(timer.function)["kind"] != "nonreturning"

_vnf_runtime.ending_functions = None

def _vnf_code_reads(code):
    """The dotted names compiled code reads: ["global", "renpy", "jump"]."""
    import dis as _code_dis
    steps = []
    if hasattr(_code_dis, "get_instructions"):
        steps = [(step.opname, step.argval) for step in _code_dis.get_instructions(code)]
    else:  # Python 2.7: one byte, or three with an argument.
        raw, at = bytearray(code.co_code), 0
        while at < len(raw):
            op, name = _code_dis.opname[raw[at]], None
            if raw[at] >= _code_dis.HAVE_ARGUMENT:
                index = raw[at + 1] | raw[at + 2] << 8
                names = (code.co_names if op in ("LOAD_GLOBAL", "LOAD_ATTR", "IMPORT_NAME", "IMPORT_FROM") else
                         code.co_varnames if op == "LOAD_FAST" else
                         code.co_cellvars + code.co_freevars if op == "LOAD_DEREF" else ())
                name = names[index] if index < len(names) else None
                at += 2
            at += 1
            steps.append((op, name))
    reads, path, imported = [], None, []
    for op, name in steps:
        if op in ("LOAD_ATTR", "LOAD_METHOD"):
            if path is not None:
                path.append(name)
        elif op == "LOAD_GLOBAL" or "LOAD_FAST" in op or op == "LOAD_DEREF":
            # Python 3.13 loads two locals in one step; the last is on top.
            path = ["global" if op == "LOAD_GLOBAL" else "local",
                    name[-1] if _vnf_bi_type(name) is tuple else name]
            reads.append(path)
        elif op == "IMPORT_NAME":
            imported.append(name.split(".")[0])
        elif op == "IMPORT_FROM":
            reads.append(["global", imported[-1], name])
        elif op not in ("CACHE", "EXTENDED_ARG"):
            path = None
    # A module the code imports itself is the same as a global one.
    return [["global"] + path[1:] if path[1] in imported else path for path in reads]

def _vnf_code_class(value):
    """The class whose methods an object, or a class itself, calls."""
    kind = _vnf_bi_type(value)
    if issubclass(kind, _vnf_bi_type) or kind is getattr(_vnf_types, "ClassType", None):
        return value
    # Python 2: the instances of every old-style class share one type.
    return value.__class__ if kind is getattr(_vnf_types, "InstanceType", None) else kind

def _vnf_code_class_attr(cls, name):
    """One attribute as its class stores it, for old-style classes too."""
    pending = [cls]
    while pending:
        base = pending.pop(0)
        if _vnf_bi_type(base) is not getattr(_vnf_types, "ClassType", None):
            found = _vnf_key_class_attr(base, name)
            if found is not None:
                return found
        elif name in base.__dict__:
            return base.__dict__[name]
        else:
            pending[:0] = base.__bases__
    return None

def _vnf_function_may_end(function):
    """Whether a game function's own code names a way to end the interaction.

    Reads its compiled code; nothing is run and no game object is asked for an
    attribute. The functions it calls by name, on its own object or on a
    global one, are followed, up to 64 in all. Timers ask on every event, so
    each answer is kept with its function.
    """
    owner = None
    if _vnf_bi_type(function) is _vnf_types.MethodType:
        owner, function = function.__self__, function.__func__
        owner = None if owner is None else _vnf_code_class(owner)
    if _vnf_bi_type(function) is not _vnf_types.FunctionType:
        return False
    known = getattr(_vnf_runtime, "ending_functions", None)
    if known is None or len(known) >= 256:
        known = _vnf_runtime.ending_functions = _VNF_NATIVE_DICT_TYPE()
    key = (_vnf_bi_id(function), _vnf_bi_id(owner))
    if key in known:
        return known[key][2]
    ending = ("jump", "jump_out_of_context", "call", "call_in_new_context", "end_interaction",
              "full_restart", "jumps", "returns", "Jump", "Call", "Return",
              "JumpException", "CallException")
    seen, ends = [(function, owner)], False
    for current, cls in seen:  # Grows while it is read.
        reads, codes = [], [current.__code__]
        while codes:
            code = codes.pop()
            reads.extend(_vnf_code_reads(code))
            codes.extend(item for item in code.co_consts if _vnf_bi_type(item) is _vnf_types.CodeType)
        runs = ["global", "renpy", "run"] in reads
        if _vnf_bi_any(path[0] == "global" and (
                path[1] in ("renpy", "ui") and path[-1] in ending
                or runs and len(path) == 2 and path[1] in ("Jump", "Call", "Return")) for path in reads):
            ends = True
            break
        receiver = current.__code__.co_varnames[:1] if current.__code__.co_argcount else ()
        for path in reads:
            helper = helper_cls = None
            if path[0] == "global":
                helper = _VNF_NATIVE_DICT_TYPE.get(current.__globals__, path[1])
                if len(path) == 3:
                    helper_cls = _vnf_code_class(helper)
                elif len(path) == 2 and _vnf_bi_type(helper) is _vnf_types.MethodType:
                    helper_cls, helper = _vnf_code_class(helper.__self__), helper.__func__
                    if (len(seen) < 64 and _vnf_bi_type(helper) is _vnf_types.FunctionType
                            and not _vnf_bi_any(helper is other and helper_cls is known_cls for other, known_cls in seen)):
                        seen.append((helper, helper_cls))
                    continue
            elif cls is not None and len(path) == 3 and path[1:2] == list(receiver):
                helper_cls = cls
            if helper_cls is not None:
                helper = _vnf_code_class_attr(helper_cls, path[2])
                if _vnf_bi_type(helper) in (staticmethod, classmethod):
                    helper = helper.__func__
            elif len(path) != 2:
                continue
            if (len(seen) < 64 and _vnf_bi_type(helper) is _vnf_types.FunctionType
                    and not _vnf_bi_any(helper is other and helper_cls is known_cls for other, known_cls in seen)):
                seen.append((helper, helper_cls))
    known[key] = (function, owner, ends)
    return ends

def _vnf_timer_holds_decision(timer):
    """Whether timed_choices=auto pauses this timer during a decision.

    Besides the timers that may end a line, this holds a repeating
    Function(...) countdown that can jump away from the screen, now or as
    the other branch of its If(): a puzzle whose clock the game keeps in
    its own code. A dialogue line keeps
    waiting for its click under one, so the held-line rule does not use this.
    """
    if _vnf_timer_may_end(timer):
        return True
    return _vnf_bi_any(_vnf_function_may_end((_vnf_binding_instance_dict(part) or {}).get("callable", part))
                       for action in (timer.function,) + tuple(_vnf_timer_branches(timer))
                       for part in _vnf_choice_action_parts(action)[:256])

def _vnf_timer_clock(state, delay, st, held, clock):
    """Pause a native TimerState, then return its remaining native delay.

    Keep the hold outside saves. A spent timer stays spent; an engine or
    game write to next_event replaces our clock instead of being undone.
    Running timers that were never held are left entirely to the SDK.
    """
    remaining = clock.get("remaining")
    if remaining is not None and state.next_event != clock.get("next"):
        clock.clear()
        remaining = None
    if remaining is None:
        if not held:
            return False
        if state.started:
            if state.next_event is None:
                return False
            remaining = _vnf_bi_max(0.0, state.next_event - st)
        else:
            remaining = delay
            state.started = True
    state.next_event = st + remaining
    if held:
        clock.update(remaining=remaining, next=state.next_event)
    else:
        clock.clear()
    return held

_vnf_runtime.timer_clocks = None

def _vnf_timed_scope():
    scope = getattr(_vnf_runtime, "rewind_interact_scope", None)
    if (not getattr(vnf_player, "enabled", False) or scope is None
            or scope["context"] is not renpy.game.context()):
        return None
    # The owner query snapshots every screen; timers reach here on every
    # event and render, so ask it only when the scope kind cannot answer.
    if scope["kind"] not in ("menu", "screen", "input"):
        owner = _vnf_interaction_owner()
        if not (owner["menu"] or owner["called_screen"] or owner["input_screen"]
                or owner["request"] in ("choice", "input") or owner["confirmation_screen"]):
            return None
    timed = scope.get("timed")
    if timed is None or timed["timeline"] != _vnf_runtime.timeline_serial:
        timed = _VNF_NATIVE_DICT_TYPE(id=_vnf_uuid_module.uuid4().hex,
            timeline=_vnf_runtime.timeline_serial, context=scope["context"],
            rows=_VNF_NATIVE_DICT_TYPE(), released=False, observed=False,
            finished=False, binding=None)
        scope["timed"] = timed
    return timed

def _vnf_timed_held(timed):
    return (timed is not None and not timed["released"] and not timed.get("idle")
            and (getattr(vnf_player, "timed_choices", "auto") in ("auto", "hold")
                 or (getattr(vnf_player, "timer_start", "shown") == "observed"
                     and not timed["observed"])))

def _vnf_internal_timer(timer):
    # Only our exact callbacks are exempt. A game Function is still a
    # game timer, including repeating countdowns that merely write state.
    callback = getattr(timer.function, "callable", None)
    if callback is not None and _vnf_bi_any(callback is globals().get(name) for name in (
            "_vnf_execute_pending_command", "_vnf_retry_pending_command",
            "_vnf_execute_native_action_once", "_vnf_poller_scrape_tick",
            "_vnf_nvl_auto_scroll_tick")):
        return True
    return _vnf_exempt_timer(timer)

_vnf_runtime.timer_exemptions = None

def _vnf_exempt_timer(timer):
    """A timer drawn inside a screen whose timers the adapter declared cosmetic."""
    tags = globals().get("_vnf_timer_exempt_screens")
    if not tags:
        return False
    import weakref as _timer_weakref
    cache = getattr(_vnf_runtime, "timer_exemptions", None)
    if cache is None:
        cache = _timer_weakref.WeakKeyDictionary()
        _vnf_runtime.timer_exemptions = cache
    try:
        # The declared screens on every layer, not only their default one:
        # the top and bottom layers receive events too.
        roots, root_ids = [], []
        layers = ([None] + list(getattr(renpy.config, "bottom_layers", None) or ())
                  + list(getattr(renpy.config, "layers", None) or ())
                  + list(getattr(renpy.config, "top_layers", None) or ()))
        for tag in tags:
            for layer in layers:
                try:
                    root = renpy.exports.get_screen(tag, layer)
                except Exception:
                    continue  # 6.99.4: "Unknown layer None."
                if root is not None and _vnf_bi_id(root) not in root_ids:
                    roots.append(root)
                    root_ids.append(_vnf_bi_id(root))
        # Membership follows screen rebuilds (a shown screen keeps its
        # identity while its children change), so an answer holds only
        # for the frame it was computed in; this runs in every timer event.
        frame = getattr(getattr(renpy.display, "interface", None), "frame_time", None)
        key = (tuple(root_ids), frame)
        known = cache.get(timer.state)
        if frame is not None and known is not None and known[0] == key:
            return known[1]
        target, found = _vnf_bi_id(timer), False
        pending, seen = [(root, 0) for root in roots], set()
        while pending and not found:
            node, depth = pending.pop()
            if node is None or _vnf_screen_depth_exceeded(depth) or _vnf_bi_id(node) in seen:
                continue
            if _vnf_bi_id(node) == target:
                found = True
                break
            seen.add(_vnf_bi_id(node))
            pending.extend((child, depth + 1) for child in _vnf_displayable_children(node))
        if frame is not None:
            cache[timer.state] = (key, found)
        return found
    except Exception:
        # Runs inside the native Timer.event wrapper: never break a timer.
        return False

_vnf_runtime.timed_tree = None

def _vnf_timed_tree(timed):
    """Ids on this decision's drawn event tree, or None before it is drawn.

    The one reachability rule for game timers: a timer is held only while
    this walk reaches it, and only timers it reaches are published with
    their release control. A timer below its depth bound keeps its native
    clock instead of being held with no way to let it run out. TimerState
    survives screen rebuilds, including a hidden ShowIf; the root includes
    legacy ui timers as well as screen-language ones. One walk per drawn
    frame: timer events ask on every event.
    """
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if (frame is None or frame[1] is not timed["context"]
            or frame[2] != timed["timeline"]):
        return None
    cached = getattr(_vnf_runtime, "timed_tree", None)
    if cached is not None and cached[0] is frame:
        return cached[1]
    # A released tick can reveal a separate timeout timer on the next
    # draw only. The parent ids distinguish siblings from other screens.
    timed["drawn_tick"] = timed.pop("pending_tick", None)
    active, pending = _VNF_NATIVE_DICT_TYPE(), [(frame[0], 0, None)]
    while pending:
        node, depth, parent = pending.pop()
        key = _vnf_bi_id(node)
        if node is None or key in active or _vnf_screen_depth_exceeded(depth):
            continue
        active[key] = parent
        pending.extend((child, depth + 1, key) for child in _vnf_displayable_children(node))
    _vnf_runtime.timed_tree = (frame, active)
    return active

_vnf_runtime.timer_blocked = None

def _vnf_timer_event_blocked(timer, ev):
    """Whether Ren'Py drops this time event for this timer; None when it says nothing.

    A modal screen above a timer marks the time events that pass it.
    Ren'Py 7 timers ignore every marked time event; Ren'Py 8 timers only
    when their own `modal` property is set. Ren'Py 6 marks nothing.
    """
    if getattr(ev, "type", None) != renpy.display.core.TIMEEVENT:
        return None
    return bool(getattr(ev, "modal", False) and getattr(timer, "modal", True))

def _vnf_timer_writer_parts(record):
    """Split a numeric tick value from the fixed binding of its SDK writer."""
    if record[0] != "sdk":
        return record, None
    for index, (name, item) in enumerate(record[3]):
        if name == "value" and item[0] == "value" and _vnf_bi_any(
                item[1] is cls for cls in (_vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0))):
            # Preserve the type and every other field, including the owner.
            fields = record[3][:index] + ((name, ("value", item[1], 0)),) + record[3][index + 1:]
            return record[:3] + (fields,) + record[4:], item[2]
    return record, None

def _vnf_timer_tick_progress(before, after):
    """One executed cosmetic tick may advance its own numeric setters."""
    if before is None or before["kind"] != after["kind"] or before.get("target") != after.get("target"):
        return False
    # [SetVariable("time", time - 1), Function(check)]: the whole list ran,
    # and only the game's own code knows which tick is the last.
    game = before["kind"] == "game_defined"
    whole = game and "_tick_writes" not in before and "_writes" in before
    if not whole and ("_tick_writes" not in before
                      or before["kind"] not in ("jump", "call", "return", "game_defined")):
        return False
    if whole and "_tick_writes" in after:
        return False  # Another kind of countdown took its place.
    def same(old, new):
        result = _vnf_binding_value_assessment(old, new)
        return result == "matched" or game and result == "unverified"

    # On the last tick the ending itself becomes the chosen branch.
    # While counting, keep the same writers in the same order.
    if "_tick_writes" in after:
        old_tick, new_tick = before["_tick_writes"], after["_tick_writes"]
        if (old_tick[0] != "sequence" or new_tick[0] != "sequence"
                or len(old_tick[1]) != len(new_tick[1])):
            return False
        for left, right in _vnf_bi_zip(old_tick[1], new_tick[1]):
            if _vnf_compare_action_binding_records(
                    _vnf_timer_writer_parts(left)[0], _vnf_timer_writer_parts(right)[0]) != "matched":
                return False
    if "_writes" not in before and "_writes" not in after:
        return same(before.get("_payload", ("unknown",)), after.get("_payload", ("unknown",)))
    if "_writes" not in before or "_writes" not in after:
        return False
    old_end, old, common = before["_writes"]
    new_end, new, projected = after["_writes"]
    if whole:
        common = tuple(index for index, _part in enumerate(old))
    if (len(old) != len(new) or common is None
            or (projected is not None and projected != common)
            or not same(old_end, new_end)):
        return False
    for index, (left, right) in enumerate(_vnf_bi_zip(old, new)):
        if index in common:
            left, right = _vnf_timer_writer_parts(left)[0], _vnf_timer_writer_parts(right)[0]
        if _vnf_compare_action_binding_records(left, right) != "matched":
            return False
    return True

def _vnf_countdown_sibling(timed, state, destination):
    """A separate one-shot timeout first drawn by a released numeric tick."""
    tick = timed.get("drawn_tick")
    published = timed["published"]
    if (not tick or len(published) != 1 or "_writes" in destination
            or destination["kind"] not in ("jump", "call", "return")):
        return False
    key, writer, value = tick
    prior = published.get(key)
    row = timed["rows"].get(key)
    ending = timed["rows"].get(_vnf_bi_id(state))
    if (prior is None or prior[1]["kind"] != "nonreturning"
            or row is None or not row["repeat"] or row["destination"]["kind"] != "nonreturning"
            or ending is None or ending["state"]() is not state):
        return False
    clock, timer, alarm = prior[0](), row["timer"](), ending["timer"]()
    if (clock is None or timer is None or alarm is None or timer.state is not clock
            or prior[2].get("ran") != (timed["id"], clock.next_event)):
        return False
    parents = _vnf_runtime.timed_tree[1]
    parent = parents.get(_vnf_bi_id(timer))
    if parent is None or parent != parents.get(_vnf_bi_id(alarm)):
        return False
    current, number = _vnf_timer_writer_parts(_vnf_capture_action_binding(timer.function))
    if (number is None or not number < value
            or _vnf_compare_action_binding_records(writer, current) != "matched"):
        return False
    # Bind the ending immediately. A different target or another timer
    # cannot spend the same tick, even before the next metadata read.
    published[_vnf_bi_id(state)] = (ending["state"], destination, ending["clock"])
    timed.pop("drawn_tick", None)
    return True

def _vnf_check_timer_identity(timed, state, destination, repeat):
    # A screen can replace a decision inside one ui.interact. A
    # redraw using the same TimerState retains its native clock.
    published = timed.get("published")
    if published is None or (state.started and state.next_event is None):
        return  # A spent one-shot still receives events.
    previous = published.get(_vnf_bi_id(state))
    if previous is None and not repeat and _vnf_countdown_sibling(timed, state, destination):
        return
    # Native replacements may keep the clock but change the action.
    if previous is not None and previous[0]() is state:
        if not _vnf_timer_target_changed(previous[1], destination):
            return
        # A repeating If without an else can expose its first ending
        # only after the released tick runs. Bind that ending now.
        # A redraw alone or a change of an already known ending cannot
        # borrow this authorization.
        if repeat and previous[2].get("ran") == (timed["id"], state.next_event):
            executed = previous[2].pop("tick", None)
            if ((previous[1]["kind"] == "nonreturning"
                    and destination["kind"] in ("jump", "call", "return", "game_defined"))
                    or (executed is not None and not _vnf_timer_target_changed(previous[1], executed)
                        and _vnf_timer_tick_progress(executed, destination))):
                previous[2].pop("ran", None)
                published[_vnf_bi_id(state)] = (previous[0], destination, previous[2])
                return
    # The new decision may offer something to pick: held until that is read.
    timed.update(id=_vnf_uuid_module.uuid4().hex, observed=False, idle=None,
                 released=False, finished=False, binding=None, published=None)

def _vnf_timer_observe(timer, st, rendering=False, blocked=None):
    if _vnf_internal_timer(timer):
        return False
    import weakref as _timer_weakref
    # The latest time event decides whether this timer can fire at all; a
    # render or another event keeps that answer.
    blocked_states = getattr(_vnf_runtime, "timer_blocked", None)
    if blocked and blocked_states is None:
        blocked_states = _vnf_runtime.timer_blocked = _timer_weakref.WeakKeyDictionary()
    if blocked_states is not None:
        if blocked:
            blocked_states[timer.state] = True
        elif blocked is False:
            blocked_states.pop(timer.state, None)
        blocked = timer.state in blocked_states
    clocks = getattr(_vnf_runtime, "timer_clocks", None)
    if clocks is None:
        clocks = _timer_weakref.WeakKeyDictionary()
        _vnf_runtime.timer_clocks = clocks
    clock = clocks.get(timer.state)
    if clock is None:
        clock = _VNF_NATIVE_DICT_TYPE()
        clocks[timer.state] = clock
    # Auto mode leaves timers that cannot end the decision (clocks,
    # animations, repeating music ticks and game polls) to the game: never
    # held, never published as a countdown, and never worth a scope query.
    timed = (None if getattr(vnf_player, "timed_choices", "auto") == "auto"
             and not _vnf_timer_holds_decision(timer) else _vnf_timed_scope())
    # A render can precede its frame. Authorize only timers on the
    # drawn tree, here before their event or below at publication.
    tree = _vnf_timed_tree(timed) if timed is not None else None
    hold = _vnf_timed_held(timed)
    if timed is not None:
        if tree is not None and _vnf_bi_id(timer) not in tree:
            if rendering:
                # A render comes before its frame is published: a timer
                # the previous frame did not reach may be newly drawn.
                # It keeps its hold or its native clock; its next event,
                # on the new frame, decides.
                hold = hold and clock.get("remaining") is not None
            else:
                timed, hold = None, False  # Unreachable: no release control, never held.
        if blocked and timed is not None:
            # A modal screen keeps time events from this timer: letting
            # the time run out cannot end the decision, so it is neither
            # offered nor held, and its native clock runs as in the game.
            timed["rows"].pop(_vnf_bi_id(timer.state), None)
            timed, hold = None, False
    if (timed is not None and timed.get("idle") and tree is not None and _vnf_bi_id(timer) in tree
            and _vnf_bi_id(timer.state) not in timed["idle"]):
        # Another screen's timer: held until the next scrape reads what it offers.
        timed["idle"] = None
        hold = _vnf_timed_held(timed)
    outcome = None
    if timed is not None:
        try:
            outcome = _vnf_timer_branches_outcome(timer, True)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            outcome = _VNF_NATIVE_DICT_TYPE(kind="game_defined")
        destination = outcome
        if outcome["kind"] in ("jump", "call") and "target" not in outcome:
            # The clock still knows a terminal tick. No private target
            # or unverifiable destination is sent to the reader.
            outcome = _VNF_NATIVE_DICT_TYPE(kind="game_defined")
        elif "_payload" in outcome or "_tick_writes" in outcome:
            # The adapter's public description never contains action arguments.
            outcome = _VNF_NATIVE_DICT_TYPE(outcome)
            outcome.pop("_payload", None)
            outcome.pop("_tick_writes", None)
            outcome.pop("_writes", None)
        if tree is not None and _vnf_bi_id(timer) in tree:
            _vnf_check_timer_identity(timed, timer.state, destination, timer.repeat)
            hold = _vnf_timed_held(timed)
    held = _vnf_timer_clock(timer.state, timer.delay, st, hold, clock)
    # On SDK 6 a redraw can publish the frame before the first
    # Timer.event initializes next_event. Include a replacement in
    # the reachability check even during that short interval.
    if timed is not None and (timer.state.next_event is not None or
            (rendering and not timer.state.started and timed.get("published") is not None)):
        import time as _timer_time
        # A running timer gets its next event only when due: `at` lets
        # the published remaining time keep counting down until then.
        timed["rows"][_vnf_bi_id(timer.state)] = _VNF_NATIVE_DICT_TYPE(
            state=_timer_weakref.ref(timer.state), timer=_timer_weakref.ref(timer), clock=clock,
            delay=timer.delay, repeat=bool(timer.repeat), st=st,
            outcome=outcome, destination=destination, at=_timer_time.time(), held=held,
            remaining=(_vnf_bi_max(0.0, timer.state.next_event - st)
                       if timer.state.next_event is not None else timer.delay))
    if held:
        # A held game timer must not starve native event delivery or our
        # command timer. Poll at a bounded rate while preserving its delay.
        renpy.game.interface.timeout(.1)
    return held

def _vnf_timed_idle(timed, actions, screens):
    """Let a held timer run while there is nothing else to pick.

    A pause between scenes is not a decision: with the release as its only
    answer, the agent would confirm every such pause by hand. Controls we
    cannot read, disabled answers (they may become available) and text
    inputs all count as something to pick. The mark is taken back as soon
    as one appears, and the timer is held again with the time it has left.
    """
    def can_pick(row):
        if row.get("hidden") or row.get("caption") or row.get("screen") == "_timed_choice":
            return False
        if row.get("_action_obj") is None or row.get("actions") == ["KeyBinding"]:
            # A greyed-out answer, an adapter's own row or a screen's key:
            # only a stated category makes one safe to ignore.
            return (row.get("_category") or row.get("category")) not in ("nav", "navigation", "info")
        return _vnf_button_is_decision_control(dict(row, is_disabled=False))
    idle = actions is not None and not (
        _vnf_bi_any(screen.get("_other_interactive") or _vnf_competing_input(screen)
                    for screen in screens)
        or _vnf_bi_any(can_pick(row) for row in actions))
    # The mark covers the timers read with these rows, by their TimerState.
    idle = set(timed["rows"]) if idle else None
    if idle != (timed.get("idle") or None):
        timed["idle"] = idle
        renpy.game.interface.timeout(0)

def _vnf_timed_metadata(idle=False):
    timed = _vnf_timed_scope()
    if timed is None or (timed.get("idle") and not idle):
        return None
    # Publish only timers on the drawn event tree; keep their held clocks
    # separately so a later native reappearance preserves remaining time.
    active = _vnf_timed_tree(timed)
    if active is None:
        return None
    rows = timed["rows"]
    for key, row in list(rows.items()):
        state, timer = row["state"](), row["timer"]()
        if (state is None or (state.started and state.next_event is None)
                or timer is None or _vnf_bi_id(timer) not in active):
            rows.pop(key, None)
        else:
            _vnf_check_timer_identity(timed, state, row["destination"], row["repeat"])
    if not rows:
        return None
    timed["published"] = _VNF_NATIVE_DICT_TYPE(
        (key, (row["state"], row["destination"], row["clock"])) for key, row in rows.items())
    countdown = _vnf_bi_any(row["repeat"] for row in rows.values())
    outcomes = []
    for row in rows.values():
        if row["outcome"] not in outcomes and len(outcomes) < 8:
            outcomes.append(row["outcome"])
    held = _vnf_timed_held(timed)
    metadata = dict(id=timed["id"], mode=getattr(vnf_player, "timed_choices", "auto"),
        start=getattr(vnf_player, "timer_start", "shown"), observed=timed["observed"],
        held=held, released=timed["released"],
        countdown=countdown, timer_count=len(rows), outcomes=outcomes, remaining=None)
    if len(rows) == 1 and not countdown:
        row = _vnf_bi_next(_vnf_bi_iter(rows.values()))
        remaining = row["remaining"]
        if not held:
            # Released or real-time: the native clock runs on, and its
            # next event comes only when due. Publish the time left now
            # and the wall-clock deadline the host renders from, since a
            # state read can reuse this sample after the time has moved on.
            import time as _timer_time
            deadline = row.get("at", 0.0) + remaining
            remaining = _vnf_bi_max(0.0, deadline - _timer_time.time())
            metadata["running_until"] = _vnf_bi_round(deadline, 3)
        metadata["remaining"] = _vnf_bi_round(remaining, 1)
    return metadata

def _vnf_timer_finished(timed):
    if timed is None or timed["finished"]:
        return
    timed["finished"] = True
    if timed.get("idle"):
        return  # Nothing was asked: a pause between scenes ended.
    # In real_time an accepted answer can still be in vnflight's own
    # highlight/pacing delay when the timer fires. That answer
    # arrived; saying none did would be untrue.
    request = globals().get("_vnf_request")
    pending = globals().get("_vnf_native_pending")
    answer_pending = bool(not timed["released"] and (
        getattr(request, "obs_start", None) is not None
        or getattr(request, "received_action", None) is not None
        or (pending is not None and pending("observation", "queued", "click"))))
    _vnf_client.push_event(dict(type="timed_choice_elapsed", timer_id=timed["id"],
        released=timed["released"], answer_pending=answer_pending,
        text=("The game timer ran out after you released it." if timed["released"] else
              "The game timer ran out after your answer arrived, before it was applied."
              if answer_pending else "The game timer ran out before an answer arrived.")))

def _vnf_wrap_timer_event(original):
    def event(timer, ev, x, y, st):
        if globals().get("_vnf_runtime") is None:
            return original(timer, ev, x, y, st)
        if _vnf_engine_entry(_vnf_timer_observe, timer, st, False,
                             _vnf_timer_event_blocked(timer, ev)):
            return None
        starting = not timer.state.started
        due = (not _vnf_internal_timer(timer) and timer.state.started
               and timer.state.next_event is not None and st >= timer.state.next_event)
        # Only a due game timer uses the scope; our pollers never ask.
        timed = _vnf_engine_entry(_vnf_timed_scope) if due else None
        # A screen-language countdown can draw a separate one-shot Jump
        # after its last setter runs. Freeze that setter before execution.
        tick = None
        if (timed is not None and timer.repeat and (timed["released"] or timed["observed"])
                and _vnf_bi_id(timer.state) in (timed.get("published") or {})
                and _vnf_binding_type_name(_vnf_bi_type(timer.function)) in (
                    "SetField", "SetVariable", "SetDict", "SetLocalVariable", "SetScreenVariable")):
            writer, value = _vnf_timer_writer_parts(_vnf_capture_action_binding(timer.function))
            if value is not None:
                tick = (_vnf_bi_id(timer.state), writer, value)
        urls = []
        masked = False
        try:
            if due and timed is not None and timed["released"]:
                # A timer can close its own form before returning a URL.
                frame = getattr(_vnf_runtime, "key_event_frame", None)
                masked = _vnf_masked_form((frame[0],) if frame else (), bounded=True)
                # Release is agent intent even though native time runs out
                # after the act receipt. Let the SDK schedule/consume the
                # timer and scope URL guards to this native callback only.
                result = _vnf_run_agent_action(
                    lambda: original(timer, ev, x, y, st), external_urls=urls)
            else:
                result = original(timer, ev, x, y, st)
        except _VNFExternalLinkReturned as exc:
            for url in exc.result["urls"]:
                if url not in urls:
                    urls.append(url)
            result = None
        except BaseException as exc:
            if due and _vnf_native_exit_ran(exc):
                _vnf_engine_entry(_vnf_timer_finished, timed)
            raise
        finally:
            if urls:
                if masked or _vnf_visual_input_masked():
                    urls = ["[masked]"]
                _vnf_client.push_event(dict(type="notification", source="released_timer",
                    timer_id=timed["id"] if timed is not None else None, external_link_returned=True, urls=urls,
                    opened=False, outcome_unconfirmed=True,
                    text="The released game timer requested an external URL; it was not opened: "
                        + ", ".join(urls) + ". Earlier timer action effects may have run."))
        if starting and timer.state.started:
            # Before 8.x only this native event starts a timer, after the
            # observation above: record its countdown now, not at its next
            # event (gate run g: auto-skip took a timed menu's sole option).
            _vnf_engine_entry(_vnf_timer_observe, timer, st)
        if (due and timed is not None and timer.repeat and timer.state.next_event is not None
                and timer.state.next_event > st and (timed["released"] or timed["observed"])):
            row = timed["rows"].get(_vnf_bi_id(timer.state))
            if row is not None and row["state"]() is timer.state:
                row["clock"]["ran"] = (timed["id"], timer.state.next_event)
                row["clock"]["tick"] = row["destination"]
                if tick is not None and row["destination"]["kind"] == "nonreturning":
                    timed["pending_tick"] = tick
        if due and result is not None:
            _vnf_engine_entry(_vnf_timer_finished, timed)
        return result
    return event

def _vnf_wrap_timer_render(original):
    def render(timer, width, height, st, at):
        result = original(timer, width, height, st, at)
        if globals().get("_vnf_runtime") is not None:
            _vnf_engine_entry(_vnf_timer_observe, timer, st, rendering=True)
        return result
    return render

def _vnf_timed_current(locator):
    timed = _vnf_timed_scope()
    if (timed is not None and locator[14][1] is timed
            and _vnf_timed_metadata() is not None and _vnf_timed_held(timed)
            and timed["binding"] is not None and timed["binding"][1] is locator):
        return timed
    return None

def _vnf_release_timer(locator):
    timed = _vnf_timed_current(locator)
    if timed is None:
        raise ValueError("The timed decision is no longer current")
    timed["released"] = True
    _vnf_runtime._vnf_last_visible_scrape_hash = None
    _vnf_runtime.last_game_state_signature = None
    renpy.game.interface.timeout(0)

def _vnf_timed_rows():
    return _vnf_timed_controls(_vnf_timed_metadata())

def _vnf_timed_controls(metadata):
    if metadata is None or not metadata["held"] or metadata["mode"] not in ("auto", "hold"):
        return []
    timed = _vnf_timed_scope()
    if timed["binding"] is None:
        label = u"Let the time run out"
        def action():
            return _vnf_release_timer(locator)
        locator = ("_timed_choice", timed, (), timed, label, ("ReleaseTimer",),
            None, (), None, False, None, "_timed_choice", (),
            ("timed_choice", action), ("timed_choice", timed))
        timed["binding"] = (action, locator)
    action, locator = timed["binding"]
    return [dict(label=locator[4], screen="_timed_choice", actions=["ReleaseTimer"],
        action_strs=["ReleaseTimer"], annotation="resume the game's paused timer",
        _interaction_type="other", _wait_after_action=True,
        _displayable=timed, _action_obj=action, _native_locator=locator)]

def _vnf_cmd_timed_observed(cmd_name, cmd_args):
    """A delivered response starts only its own, still-current countdown."""
    timed = _vnf_timed_scope()
    if (timed is None or timed["finished"] or not _vnf_is_mapping(cmd_args)
            or _vnf_timed_metadata() is None or cmd_args.get("timer_id") != timed["id"]
            or getattr(vnf_player, "timed_choices", "auto") != "real_time"
            or getattr(vnf_player, "timer_start", "shown") != "observed"):
        return _vnf_refusal(reason="timed_decision_changed",
            error="The timed decision changed before its countdown started.")
    if not timed["observed"]:
        # The first delivery grants the full delay. Replayed deliveries
        # never restart it, and native reschedules still supersede us.
        for row in timed["rows"].values():
            state, clock = row["state"](), row["clock"]
            if (state is not None and state.next_event is not None
                    and state.next_event == clock.get("next")):
                clock["remaining"] = row["delay"]
        timed["observed"] = True
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        _vnf_runtime.last_game_state_signature = None
        renpy.game.interface.timeout(0)
    return dict(success=True, timer_observed=timed["id"])

def _vnf_screen_depth_exceeded(depth):
    # Screen language nests several displayables per layout. Allow room
    # for the caption below a deeply nested button, but keep a backstop
    # for dynamically generated trees that never reach a leaf.
    if depth <= 128:
        return False
    if not getattr(_vnf_runtime, "screen_depth_warned", False):
        _vnf_runtime.screen_depth_warned = True
        _vnf_log("Screen tree exceeds 128 levels. Some controls or text may be missing.")
    return True

def _vnf_screen_locator_index(snapshot, root):
    """One tree/peer pass per root, shared by every locator in this scrape."""
    indexes = getattr(snapshot, "indexes", None)
    if indexes is None or root is None:
        return None
    if _vnf_bi_id(root) in indexes:
        return indexes[_vnf_bi_id(root)]
    owner = _vnf_bi_next((row[3] for row in snapshot[0] if row[2] is root), None)
    observed = _VNF_NATIVE_DICT_TYPE()
    private = _vnf_masked_form((root,), observed)
    index = dict(paths={}, routes={}, peers={}, facts={}, widget_ids={})
    for key, widget in getattr(root, "widgets", {}).items():
        index["widget_ids"].setdefault(_vnf_bi_id(widget), key)
    def visit(node, path=(), counts=(), sources=(), ancestors=()):
        if node is None or _vnf_bi_id(node) in ancestors or _vnf_screen_depth_exceeded(len(path)):
            return
        ancestors += (_vnf_bi_id(node),)
        index["paths"].setdefault(_vnf_bi_id(node), path)
        index["routes"][path] = (counts, sources)
        kind = _vnf_bi_type(node).__name__
        if _vnf_is_action_widget(node):
            action = getattr(node, "action", None)
            if action is None:
                action = getattr(node, "clicked", None)
            if action:
                label, shape, location = _vnf_button_facts(node, action, private, ancestors=ancestors[:-1])
                index["facts"][_vnf_bi_id(node)] = (label, shape, location)
                key = _vnf_locator_peer_key(location, shape, label)
                index["peers"][key] = index["peers"].get(key, 0) + 1
        children = observed.get(_vnf_bi_id(node))
        if children is None:
            children = _vnf_displayable_children(node)
        locations = [_vnf_displayable_source_location(child) for child in children]
        keys = [_vnf_locator_peer_key(source, _vnf_bi_type(child).__name__, u"")
                for child, source in _vnf_bi_zip(children, locations)]
        frequencies = {}
        for key in keys:
            frequencies[key] = frequencies.get(key, 0) + 1
        parent = (node if node is owner and len(children) == 1
                  and children[0] is getattr(node, "child", None) else None)
        passed = {}
        for n, (child, source, key) in enumerate(_vnf_bi_zip(children, locations, keys)):
            row = (passed.get(key, 0), frequencies[key])
            passed[key] = row[0] + 1
            visit(child, path + (n,), counts + (len(children),),
                  sources + ((child, _vnf_bi_type(child), source, parent, row),), ancestors)
    visit(root)
    indexes[_vnf_bi_id(root)] = index
    return index

def _vnf_is_viewport(node, exact=False):
    """VPGrid is a Viewport too, even when its offscreen cells lack renders."""
    api = getattr(renpy.display, "viewport", None) or getattr(renpy.display, "layout", None)
    cls = getattr(api, "Viewport", None)
    return cls is not None and (_vnf_bi_type(node) is cls if exact else isinstance(node, cls))

def _vnf_pointer_snapshot(snapshot):
    """Read the native render's focus order once, including clipped focuses.

    take_focuses omits viewport-clipped rows and removes earlier focuses at
    modal cuts. The render graph retains both facts. We only read its order;
    native take_focuses/focus_at_point still own transforms and geometry.
    """
    cached = getattr(snapshot, "pointer", None)
    if cached is not None:
        return cached
    render = renpy.display.render
    root = render.screen_render
    facts = _VNF_NATIVE_DICT_TYPE(root=root, positions=_VNF_NATIVE_DICT_TYPE(),
        cuts=_VNF_NATIVE_LIST_TYPE(), cut_bounds=_VNF_NATIVE_DICT_TYPE(),
        bounds=None, cut_nodes=_VNF_NATIVE_DICT_TYPE(), viewports=_VNF_NATIVE_DICT_TYPE(),
        visible=_VNF_NATIVE_DICT_TYPE(), geometry=None)
    order = [0]
    def blocks_events(node):
        return (_vnf_is_displayable(node, "Transform") and
                (getattr(node, "hide_request", False)
                 or not getattr(getattr(node, "state", None), "events", True)))
    def visit(node, ancestors=(), events=True):
        if node is None or not hasattr(node, "focuses"):
            return
        if _vnf_bi_id(node) in ancestors or len(ancestors) > 256:
            raise RuntimeError("Invalid native focus graph")
        ancestors = ancestors + (_vnf_bi_id(node),)
        owners = getattr(node, "render_of", ()) or ()
        events = events and not _vnf_bi_any(blocks_events(owner) for owner in owners)
        order[0] += 1
        modal = getattr(node, "modal", False)
        if modal:
            facts["cuts"].append(order[0])
            facts["cut_nodes"][_vnf_bi_id(node)] = order[0]
        order[0] += 1
        # Transform.event cuts routing to its descendants, but native
        # take_focuses/focus_at_point still apply their modal geometry.
        if events:
            for widget in owners:
                facts["positions"][_vnf_bi_id(widget)] = order[0]
            for focus in node.focuses or ():
                facts["positions"][_vnf_bi_id(focus[0])] = order[0]
        for child in node.children:
            if child[3]:
                visit(child[0], ancestors, events)
        for child in getattr(node, "pass_focuses", ()) or ():
            visit(child, ancestors, events)
    visit(root)
    # subsurface may prune the offscreen Render itself. A retained native
    # viewport supplies the target's order in that case; an unrelated new
    # widget outside a viewport still waits for its first draw.
    def clipped_order(node, position=None, viewport=None, ancestors=()):
        if (node is None or _vnf_bi_id(node) in ancestors
                or _vnf_screen_depth_exceeded(len(ancestors)) or blocks_events(node)):
            return
        position = facts["positions"].get(_vnf_bi_id(node), position)
        if _vnf_is_viewport(node):
            viewport = node
        if viewport is not None and position is not None:
            facts["positions"].setdefault(_vnf_bi_id(node), position)
            facts["viewports"][_vnf_bi_id(node)] = viewport
        for child in _vnf_displayable_children(node):
            clipped_order(child, position, viewport, ancestors + (_vnf_bi_id(node),))
    for record in snapshot[0]:
        clipped_order(record[2])
    for focus in renpy.display.focus.focus_list:
        facts["visible"].setdefault(_vnf_bi_id(focus.widget), []).append(focus)
    if hasattr(snapshot, "indexes"):
        snapshot.pointer = facts
    return facts

def _vnf_pointer_target_verdict(widget, snapshot):
    """reachable | covered | clipped | stale, shared by discovery and act.

    Clipping alone does not remove a bound native action's authority. This
    preserves direct acts on offscreen rows (including external pacing).
    Only a modal cut above that action requires a native point check.
    """
    if _vnf_input_type(widget) in ("Keymap", "Drag"):
        return "reachable"  # These inputs have separate native proofs.
    if not _vnf_focus_snapshot_is_current():
        return "stale"
    facts = _vnf_pointer_snapshot(snapshot)
    position = facts["positions"].get(_vnf_bi_id(widget))
    if position is None:
        return "stale"
    cuts = [n for n in facts["cuts"] if n > position]
    if not cuts:
        return "reachable" if _vnf_bi_id(widget) in facts["visible"] else "clipped"
    if facts["geometry"] is None:
        # Older engines clear every rectangle at a modal Window, newer
        # engines remove enclosed rectangles. Preserve both here without
        # changing the real focus list or native hit testing.
        class _Geometry(_VNF_NATIVE_LIST_TYPE):
            def __setitem__(self, key, value):
                if not isinstance(key, _vnf_bi_slice):
                    _VNF_NATIVE_LIST_TYPE.__setitem__(self, key, value)
            def __setslice__(self, start, stop, value):
                pass
        geometry = _Geometry()
        renpy.display.render.take_focuses(geometry)
        facts["geometry"] = _VNF_NATIVE_DICT_TYPE()
        for focus in geometry:
            facts["geometry"].setdefault(_vnf_bi_id(focus.widget), []).append(focus)
    for focus in facts["geometry"].get(_vnf_bi_id(widget), ()):
        rect = tuple(getattr(focus, name, None) for name in ("x", "y", "w", "h"))
        if not _vnf_bi_all(_vnf_slider_number(value) for value in rect) or _vnf_bi_min(rect[2:]) <= 0:
            continue
        x, y, w, h = rect
        # A miss outside the virtual screen says nothing about a modal
        # covering the on-screen portion of this focus.
        right = _vnf_bi_min(renpy.config.screen_width, x + w)
        bottom = _vnf_bi_min(renpy.config.screen_height, y + h)
        x, y = _vnf_bi_max(0, x), _vnf_bi_max(0, y)
        if right <= x or bottom <= y:
            continue
        w, h = right - x, bottom - y
        for px, py in ((.5, .5), (.1, .1), (.9, .1), (.1, .9), (.9, .9)):
            # The module wrapper turns both transparent space and Modal
            # into None. Keep the native sentinel so focus masks do not
            # turn transparent sample points into false modal refusals.
            hit = facts["root"].focus_at_point(int(x + w * px), int(y + h * py), None)
            if hit is None:
                return "reachable"
            if _vnf_is_sequence(hit) and hit:
                hit_position = facts["positions"].get(_vnf_bi_id(hit[0]))
                if hit[0] is widget or (hit_position is not None and hit_position < cuts[0]):
                    return "reachable"
    # A pruned offscreen row has no focus rectangle to sample. It is still
    # clipped when every cut is a provably disjoint native Window. Unknown
    # geometry or an arbitrary modal callback cannot grant this exception.
    viewport = facts["viewports"].get(_vnf_bi_id(widget))
    if viewport is not None and not facts["geometry"].get(_vnf_bi_id(widget)):
        if facts["bounds"] is None:
            facts["bounds"] = _VNF_NATIVE_DICT_TYPE()
            window_type = getattr(getattr(renpy.display, "layout", None), "Window", None)
            def native_bounds(node, offset=(0, 0), depth=0):
                if node is None or not hasattr(node, "focuses") or depth > 256:
                    return
                if getattr(node, "forward", None) is not None or getattr(node, "reverse", None) is not None:
                    return  # Only translation-only native geometry is proven.
                size = (getattr(node, "width", None), getattr(node, "height", None))
                if _vnf_bi_all(_vnf_slider_number(v) for v in size) and _vnf_bi_min(size) > 0:
                    rect = offset + size
                    owners = getattr(node, "render_of", ()) or ()
                    for owner in owners:
                        facts["bounds"][_vnf_bi_id(owner)] = rect
                    cut = facts["cut_nodes"].get(_vnf_bi_id(node))
                    if cut is not None and _vnf_bi_any(_vnf_bi_type(owner) is window_type and
                            getattr(getattr(owner, "style", None), "modal", None) is True for owner in owners):
                        facts["cut_bounds"][cut] = rect
                for child in node.children:
                    if child[3]:
                        native_bounds(child[0], (offset[0] + child[1], offset[1] + child[2]), depth + 1)
                # pass_focuses can carry nonlocal geometry; leave it unproven.
            native_bounds(facts["root"])
        viewport_rect = facts["bounds"].get(_vnf_bi_id(viewport))
        if viewport_rect is None:
            return "covered"
        x, y, w, h = viewport_rect
        def disjoint(cut):
            rect = facts["cut_bounds"].get(cut)
            if rect is None:
                return False
            cx, cy, cw, ch = rect
            return x + w <= cx or cx + cw <= x or y + h <= cy or cy + ch <= y
        if _vnf_bi_all(disjoint(cut) for cut in cuts):
            return "clipped"
    return "covered"

def _vnf_pointer_target_reachable(widget, snapshot):
    return _vnf_pointer_target_verdict(widget, snapshot) in ("reachable", "clipped")

def _vnf_action_is_sensitive(action):
    behavior = getattr(getattr(renpy, "display", None), "behavior", None)
    check = getattr(behavior, "is_sensitive", None)
    if check is None:
        check = getattr(renpy.exports, "is_sensitive", None)
    return bool(check(action)) if check is not None else False

def _vnf_button_is_sensitive(widget, action):
    """The one sensitivity rule, as Button.per_interact derives it.

    A button without an action is sensitive only with a clicked callback
    (Button.is_sensitive() would say True: is_sensitive(None)). Otherwise
    use the native widget override, or the legacy rendered click state.
    """
    try:
        if getattr(widget, "action", action) is None:
            return getattr(widget, "clicked", None) is not None
        check = getattr(widget, "is_sensitive", None)
        if check is not None:
            return bool(check())
        return (getattr(widget, "clicked", action) is not None
                and _vnf_action_is_sensitive(action))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_menu_pointer_targets(snapshot, menu_input=None):
    """One menu-owner walk per scan, including custom and legacy returns."""
    menu = globals().get("_vnf_current_menu_context", [None])[0] or _vnf_autoskip.resolve_menu
    native = menu_input if menu_input is not None else (menu.get("native_input") if menu else None)
    binding = native[5] if native and len(native) == 6 else None
    custom_binding = ((menu.get("frame") or {}).get("called_screen")
                      if menu and menu.get("native_input") is native else None)
    cached = (getattr(snapshot, "menu_targets", None)
              if getattr(snapshot, "menu_input", None) is native
              and getattr(snapshot, "menu_binding", None) is binding
              and getattr(snapshot, "menu_called_screen", None) is custom_binding else None)
    if cached is None:
        buttons = []
        originals = native[4] if native and len(native) == 6 else ()
        effective_binding = binding or custom_binding
        bound = (renpy.exports.get_screen(effective_binding["screen"], layer=effective_binding["layer"])
                 if effective_binding is not None else None)
        owned_widgets = _VNF_NATIVE_SET_TYPE()
        for layer, tag, root, screen, sensitive, modal in snapshot[0]:
            rows = []
            _vnf_collect_button_actions(root, rows, tag)
            buttons.extend((widget, action, label, screen) for widget, action, label, _tag in rows)
            if bound is not None and (root is bound or screen is bound):
                owned_widgets.update(_vnf_bi_id(row[0]) for row in rows)
        for focus in renpy.display.focus.focus_list:
            widget = focus.widget
            buttons.append((widget, getattr(widget, "action", None)
                or getattr(widget, "clicked", None), None, getattr(focus, "screen", None)))
        cached = []
        seen = _VNF_NATIVE_SET_TYPE()
        for widget, action, label, owner in buttons:
            if _vnf_bi_id(widget) in seen:
                continue
            seen.add(_vnf_bi_id(widget))
            actions = _vnf_choice_action_parts(action)
            if ((originals or effective_binding is not None) and _vnf_bi_id(widget) not in owned_widgets
                    and not _vnf_bi_any(item is original for item in actions for original in originals)):
                continue  # An unrelated Return(value) cannot unblock a menu.
            if native and not originals and effective_binding is None:
                frame = menu.get("frame") or {}
                if (not frame.get("legacy_rendered") or not _vnf_bi_any(
                        _vnf_bi_type(part).__name__ == "ChoiceReturn"
                        and getattr(part, "location", None) == frame.get("location")
                        for part in actions)):
                    continue  # Observed ui.menu owns its ChoiceReturns, never HUD Returns.
            returning = [part for part in _vnf_choice_action_facts(action) if part["kind"] == "returning"]
            # Native run() returns the last non-None result. Several
            # returns cannot prove which logical row this button owns.
            if len(returning) == 1:
                cached.append((returning[0]["value"],
                               _vnf_pointer_target_verdict(widget, snapshot), widget, action, owner))
            elif len(returning) > 1:
                cached.extend((part["value"], "ambiguous", widget, action, owner) for part in returning)
        if hasattr(snapshot, "indexes"):
            snapshot.menu_targets = cached
            snapshot.menu_input = native
            snapshot.menu_binding = binding
            snapshot.menu_called_screen = custom_binding
    return cached

def _vnf_choice_action_parts(action):
    if _vnf_is_sequence(action):
        return [part for item in action for part in _vnf_choice_action_parts(item)]
    return [action]

def _vnf_control_flow_end(part, name):
    """(kind, label) when this exact SDK part leaves the interaction by a
    jump or call, else (None, None): a Jump/Call, or a Curry/Partial/
    Function over the captured ui.jumps, renpy.jump or renpy.call.

    The one control-flow rule: the choice facts ("transferring") and the
    timer outcome both read it. `name` is the part's exact SDK class name.
    """
    if name == "ChoiceJump":
        # The SDK stores the button caption in label, the jump in value.
        return "jump", part.value
    if name in ("Jump", "Call"):
        return name.lower(), getattr(part, "label", None)
    if name in ("Curry", "Partial", "Function"):
        function = getattr(part, "callable", getattr(part, "func", None))
        types = getattr(_vnf_runtime, "action_binding_types", {})
        for end, end_kind in types.get(("control_flow",), ()):
            if function is not None and function is end:
                args = getattr(part, "args", ())
                return end_kind, (args[0] if _vnf_is_sequence(args) and args else None)
    return None, None

def _vnf_choice_action_facts(action):
    """Classify exact SDK parts once; a class name never grants authority.

    Known non-returning actions may write game state or play audio. They
    are not inert: execution must retain the entire native action list.
    """
    facts = []
    types = getattr(_vnf_runtime, "action_binding_types", {})
    for part in _vnf_choice_action_parts(action):
        native = types.get((False, _vnf_bi_id(_vnf_bi_type(part))))
        name = native[1] if native is not None and native[0] is _vnf_bi_type(part) else None
        fact = dict(part=part, native=name, kind="unknown", value=None)
        if name in ("ChoiceReturn", "Return"):
            fact.update(kind="returning", value=part.value)
        elif (name in ("Curry", "Partial")
                and getattr(part, "callable", getattr(part, "func", None)) is types.get(("ui_returns",))
                and types.get(("ui_returns",)) is not None
                and len(getattr(part, "args", ())) == 1
                and not getattr(part, "kwargs", getattr(part, "keywords", None))):
            fact.update(kind="returning", value=getattr(part, "args", ())[0])
        elif _vnf_control_flow_end(part, name)[0] is not None:
            # Jump/Call, ui.jumps, Function/renpy.partial(renpy.jump, ...):
            # leaves the interaction without a value. It ends it for what
            # the interaction awaits, never a Return value or choice.
            fact["kind"] = "transferring"
        elif name in ("Curry", "Partial"):
            fact["kind"] = "callback"
        elif part is None or name in ("Play", "Stop", "Queue", "NullAction",
                "SetField", "SetVariable", "SetDict", "SetScreenVariable", "SetLocalVariable",
                "ToggleField", "ToggleVariable", "ToggleDict", "ToggleScreenVariable", "ToggleLocalVariable"):
            fact["kind"] = "nonreturning"
        elif name == "Function" or callable(part):
            fact["kind"] = "callback"
        facts.append(fact)
    return facts

def _vnf_choice_action_kinds(action):
    return [part["kind"] for part in _vnf_choice_action_facts(action)]
def _vnf_promote_choice(row, pre_sets, reason, reveal=False):
    """Explicitly authorize an adapter-validated native choice.

    Return a copy; the augmenter still owns its published index/value map.
    No setup runs here. Execution retains native ownership and modal checks
    but runs the rendered native action list, whose choice sensitivity was
    frozen when the engine constructed this menu, after the declared setup.
    """
    if row.get("caption") or not isinstance(reason, basestring) or not reason.strip():
        raise ValueError("Choice promotion requires a selectable row and a reason")
    settings = tuple(tuple(item) for item in pre_sets)
    if not settings or _vnf_bi_any(len(item) != 2 or not isinstance(item[0], basestring)
                           or not item[0] for item in settings):
        raise ValueError("Choice promotion requires named setup values")
    promoted = dict(row)
    promoted["disabled"] = False
    promoted["_choice_policy"] = dict(source="adapter_promoted", selectable_by="adapter",
        pre_sets=settings, reason=reason, reveal=bool(reveal),
        overrides_disabled=bool(row.get("disabled")))
    return promoted

def _vnf_resolve_promoted_choice(plan, facts):
    if plan["source"] != "adapter_promoted":
        return False
    rows, original = facts["rows"], facts["original"]
    rendered_action = None
    if len(rows) > 1:
        plan["verdict"] = "ambiguous"
        plan["error"] = "Promoted choice has multiple native controls"
        return True
    if rows:
        _, verdict, widget, action, owner = rows[0]
        rendered_action = action
        if not plan.get("overrides_disabled") and not _vnf_button_is_sensitive(widget, action):
            plan.update(verdict="disabled", error="The native choice control is disabled")
            return True
        if original is None:
            parts = [part["part"] for part in _vnf_choice_action_facts(action)
                     if part["native"] == "ChoiceReturn" and _vnf_same_return_value(part["value"], plan["value"])]
            original = parts[0] if len(parts) == 1 else None
        plan.update(widget=widget, owner=owner, verdict=verdict)
    native = getattr(_vnf_runtime, "action_binding_types", {}).get((False, _vnf_bi_id(_vnf_bi_type(original))))
    if native is None or native[0] is not _vnf_bi_type(original) or native[1] != "ChoiceReturn":
        plan.update(verdict="unavailable", error="Promoted choice has no owned native return action")
        return True
    if not _vnf_same_return_value(original.value, plan["value"]):
        plan.update(verdict="unavailable", error="The promoted choice's native return value changed")
        return True
    plan["native_action"] = original
    # ChoiceReturn's separate fixed-rollback restriction is not a class
    # condition. It applies before setup as well as before execution.
    if (renpy.exports.in_fixed_rollback()
            and (original.block_all or not original.get_selected())):
        plan.update(verdict="disabled", error="Fixed rollback prevents this choice")
        return True
    if not rows:
        # Screen-level item conditions can omit even sensitive actions.
        # An explicit adapter grant may reveal the owned row, but never
        # execute a captured return in place of its unobserved action list.
        if (plan.get("reveal") and plan["pre_sets"] and facts["binding"] is not None
                and not _vnf_has_modal_overlay(menu_input=facts["native"], require_menu_owner=True)):
            binding = facts["binding"]
            bound = renpy.exports.get_screen(binding["screen"], layer=binding["layer"])
            pointer = _vnf_pointer_snapshot(facts["snapshot"])
            position = pointer["positions"].get(_vnf_bi_id(bound))
            # The owned screen's modal cut precedes its children. Lower
            # cuts cannot cover them either. With no target geometry yet,
            # any later cut (including a child popup) prevents setup.
            if position is not None and not _vnf_bi_any(cut > position for cut in pointer["cuts"]):
                plan.update(kind="reveal", verdict="reveal")
                return True
        plan.update(verdict="unavailable", error="The promoted choice's rendered action is unavailable")
        return True
    parts = _vnf_choice_action_facts(rendered_action)
    returns = [part for part in parts if part["kind"] == "returning"]
    if (len(returns) != 1 or returns[0]["part"] is not original
            or _vnf_bi_any(part["kind"] not in ("returning", "nonreturning") for part in parts)):
        plan.update(verdict="unavailable", error="Promoted choice has an unsupported native action wrapper")
        return True
    plan.update(kind="widget", action=rendered_action)
    return True

def _vnf_resolve_widget_choice(plan, facts):
    rows = facts["rows"]
    if not rows:
        return False
    if len(rows) > 1:
        plan["verdict"] = "ambiguous"
        plan["error"] = "Choice has multiple native controls; inspect the current menu"
        return True
    _, verdict, widget, action, owner = rows[0]
    plan.update(kind="widget", widget=widget, action=action, owner=owner, verdict=verdict)
    if not _vnf_button_is_sensitive(widget, action):
        plan.update(verdict="disabled", error=("Adapter setup for a disabled choice requires _vnf_promote_choice"
                    if plan["pre_sets"] else "The native choice control is disabled"))
    return True

def _vnf_resolve_captured_choice(plan, facts):
    if facts["binding"] is not None or not (plan["frame"] or {}).get("sdk_renderer"):
        return False
    actions = [action for action in facts["originals"]
               if (facts["original"] is None or action is facts["original"])
               and _vnf_same_return_value(getattr(action, "value", None), plan["value"])]
    if not actions:
        return False
    if len(actions) > 1:
        plan["verdict"] = "ambiguous"
        plan["error"] = "Choice has multiple captured actions; inspect the current menu"
        return True
    plan.update(kind="captured_action", action=actions[0])
    if not _vnf_action_is_sensitive(actions[0]):
        plan.update(verdict="disabled", error="The native choice control is disabled")
    else:
        plan["verdict"] = "covered" if _vnf_pointer_snapshot(facts["snapshot"])["cuts"] else "clipped"
    return True

def _vnf_resolve_legacy_choice(plan, facts):
    frame = plan["frame"] or {}
    if facts["binding"] is not None or not (frame.get("sdk_renderer") and frame.get("legacy_rendered")):
        return False
    plan.update(kind="legacy_value",
        verdict="covered" if _vnf_pointer_snapshot(facts["snapshot"])["cuts"] else "clipped")
    return True

def _vnf_label_words(value):
    return u" ".join(_vnf_text(value).split())

def _vnf_text_names_label(shown, label):
    """Whether *shown* has *label* in it as whole words ("1) Talk" has "Talk")."""
    import re
    return bool(label) and label in shown and re.search(
        u"(?<!\\w)" + re.escape(label) + u"(?!\\w)", shown, re.U) is not None

def _vnf_label_named_by(shown, own, others):
    """Which choice a control's text names: "own", "other", "both" or None.

    A renderer may decorate its text or change its case; case counts only
    between two choices that nothing else tells apart ("May" and "may"). A
    shorter label inside this one ("Talk" in "Talk to Ada") is no competing
    name. "both": the text has this label and, apart from it, another one.
    """
    import re
    own, shown = _vnf_label_words(own), _vnf_label_words(shown)
    if own and shown == own:
        return "own"
    others = [other for other in (_vnf_label_words(other) for other in others) if other and other != own]
    cased = _vnf_bi_any(other.lower() == own.lower() for other in others)

    def _fold(value, label):
        # Only a label that differs from ours by case is read with its case.
        return value if cased and label.lower() == own.lower() else value.lower()

    def _named(value, label):
        return _vnf_text_names_label(_fold(value, label), _fold(label, label))

    # A list marker is a number or one letter. "1) 2" is likely the choice
    # "2", but where "1" is a choice too, the text alone does not prove it.
    marker = re.match(u"\\W?(\\d{1,3}|\\w)[.):\\]]\\s*", shown, re.U)
    def _listed(other):
        # With or without its signs: "$5", "#1" and "[A]" are choices as well.
        # The whole number counts: "10)" does not name the choice "1".
        bare = re.sub(u"\\W+", u"", other, flags=re.U).lower()
        return bare == marker.group(1).lower() if bare else other in marker.group(0)

    listed = bool(marker) and _vnf_bi_any(_listed(other) for other in others)
    for value in (shown, shown[marker.end():] if marker else shown):
        if own and _fold(value, own) == _fold(own, own):
            return "both" if listed and value != shown else "own"
        if _vnf_bi_any(_fold(value, other) == _fold(other, other) for other in others):
            return "other"
    rivals = [other for other in others if _named(shown, other) and not _named(own, other)]
    if not _named(shown, own):
        return "other" if rivals else None
    if _vnf_bi_any(_vnf_text_names_label(other.lower(), own.lower()) for other in rivals):
        return "other"  # "Talk to Ada" is not "Talk".
    return "both" if rivals else "own"

def _vnf_menu_entry_action(screen, binding, ordinal, value, original=None):
    """The return action that a menu screen's own item list holds for one row.

    A screen may sort, filter or rebuild that list in place, so a position
    never names the row. In order of strength: the menu's own action object;
    the label, place and value the engine built its action from; an entry or
    action that names this row; the only entry with a value no other row
    has, if its text names no other row either. None when nothing proves the row: another row's action
    may return the same value and still do something else first.
    """
    rows = binding.get("rows", binding.get("items", ()))
    if not 0 <= ordinal < len(rows):
        return None
    own = rows[ordinal][0]
    location = binding.get("location")
    # Equal rows: only an untouched list still tells them apart.
    twins = _vnf_bi_any(other != ordinal and row[0] == own and _vnf_same_return_value(row[1], value)
                        for other, row in enumerate(rows))
    captions, found_parts = [], []
    for position, entry in enumerate(getattr(screen, "scope", {}).get("items", ())):
        sequence = _vnf_is_sequence(entry)
        caption = entry[0] if sequence and len(entry) else getattr(entry, "caption", None)
        if not isinstance(caption, basestring):
            caption = None
        action = getattr(entry, "action", None)
        if action is None and sequence and len(entry) >= 2:
            action = entry[1]
        captions.append(caption)
        for part in _vnf_choice_action_parts(action):
            sdk_choice = _vnf_bi_type(part).__name__ == "ChoiceReturn"
            if sdk_choice:
                returned = getattr(part, "value", None)
            elif part is None:
                continue
            else:
                fact = _vnf_choice_action_facts(part)
                if not fact or fact[0]["kind"] != "returning":
                    continue
                returned = fact[0]["value"]
            if part is not original and not _vnf_same_return_value(returned, value):
                continue  # Cheap, and it leaves few rows to read.
            label = getattr(part, "label", None) if sdk_choice else None
            place = getattr(part, "location", None) if sdk_choice else None
            found_parts.append((position, caption, part, sdk_choice, label, place))
    unmoved = captions == [row[0] for row in rows]
    if twins and original is None and not unmoved:
        return None
    others = [row[0] for row in rows if row[0] != own and row[0] and row[1] is not None]
    strong, named, valued = [], [], []
    for position, caption, part, sdk_choice, label, place in found_parts:
        by_caption = None if caption is None else _vnf_label_named_by(caption, own, others)
        if by_caption == "other":
            continue  # Its text says that it is another row.
        if part is original:
            return part
        if place is not None and place != location:
            continue  # Another menu's action.
        by_label = _vnf_label_named_by(label, own, others) if isinstance(label, basestring) else None
        if by_label == "other":
            continue  # Another row's action.
        if sdk_choice and label == own and place is not None:
            strong.append((position, part))
        elif "own" in (by_caption, by_label):
            named.append((position, part))
        elif "both" not in (by_caption, by_label):
            valued.append((position, part))
    if _vnf_bi_any(other != ordinal and _vnf_same_return_value(row[1], value) for other, row in enumerate(rows)):
        valued = []
    for found in (strong, named, valued):
        if not found:
            continue
        placed = [part for position, part in found if position == ordinal]
        if len(found) > 1 and len(placed) == 1 and twins and unmoved:
            return placed[0]
        return found[0][1] if len(found) == 1 else None
    return None

def _vnf_plan_choice(menu, index, snapshot=None):
    """Resolve one selected row without changing game state.

    Discovery, explicit acts and auto-skip use this same plan. The native
    row identity, not its return value, selects among duplicate values.
    """
    menu = menu or {}
    plan = dict(index=index, value=menu.get("value_map", {}).get(index),
        widget=None, action=None, owner=None, frame=menu.get("frame"),
        pre_sets=tuple(menu.get("pre_sets", {}).get(index, ())),
        kind=None, verdict="unavailable", error="The native choice control is unavailable")
    if index not in menu.get("value_map", {}) or plan["value"] is None:
        return plan
    if not _vnf_focus_snapshot_is_current():
        plan["verdict"] = "stale"
        return plan
    native = menu.get("native_input")
    binding = native[5] if native and len(native) == 6 else None
    selected = _vnf_bi_next((row for row in menu.get("choices", ()) if row.get("index") == index), {})
    policy = selected.get("_choice_policy") or dict(source="native", selectable_by="widget")
    plan.update(source=policy["source"], label=selected.get("label"),
                ordinal=selected.get("_native_choice_ordinal"), resolver=None)
    if policy["source"] == "adapter_promoted":
        if policy.get("selectable_by") != "adapter" or not policy.get("reason"):
            plan["error"] = "Choice promotion has no adapter authority"
            return plan
        # The declaration travels with its row through hide/reorder. Other
        # transform setup may be added, but cannot replace this authority.
        fields = set(field for field, value in policy["pre_sets"])
        plan["pre_sets"] = tuple(item for item in plan["pre_sets"] if item[0] not in fields) + tuple(policy["pre_sets"])
        plan["promotion_reason"] = policy["reason"]
        plan["reveal"] = policy.get("reveal", False)
        plan["overrides_disabled"] = policy.get("overrides_disabled", False)
    original = None
    # display_menu exposes its exact per-row actions in the screen scope.
    # This also distinguishes equal captions/values, without tree order.
    ordinal = selected.get("_native_choice_ordinal")
    items = (plan["frame"] or {}).get("items", ())
    if ordinal is not None and 0 <= ordinal < len(items):
        candidate = items[ordinal][1]
        if _vnf_bi_type(candidate).__name__ == "ChoiceReturn":
            original = candidate
    if binding is not None and ordinal is not None:
        if "row_ordinals" in binding:
            ordinal = binding["row_ordinals"].get(ordinal)
            if ordinal is None:
                plan["error"] = "The delegated menu changed or duplicated this choice"
                return plan
        screen = renpy.exports.get_screen(binding["screen"], layer=binding["layer"])
        original = _vnf_menu_entry_action(screen, binding, ordinal, plan["value"], original)
    snapshot = snapshot if snapshot is not None else _vnf_screen_input_snapshot()
    targets = _vnf_menu_pointer_targets(snapshot, native)
    rows = [row for row in targets
            if (original is None or _vnf_bi_any(part is original for part in _vnf_choice_action_parts(row[3])))
            and _vnf_same_return_value(row[0], plan["value"])]
    if rows:
        # Whatever a control does, text that names another choice rules it
        # out: a reader would click it for that one.
        others = [choice.get("label") for choice in menu.get("choices") or ()
                  if choice is not selected and not choice.get("caption")
                  and choice.get("label") != selected.get("label")]
        own_labels = [label for label in (selected.get("label"), selected.get("_native_choice_label")) if label]

        def _shows_another(row):
            shown = _vnf_button_label(row[2], row[3], _vnf_bi_type(row[2]).__name__)
            return bool(shown and own_labels) and not _vnf_bi_any(
                _vnf_label_named_by(shown, label, others) != "other" for label in own_labels)

        agreeing = [row for row in rows if not _shows_another(row)]
        if not agreeing:
            plan["error"] = ("The game's own menu renderer gives no proof which control selects this choice"
                             if policy["source"] == "custom_menu"
                             else "The control for this choice shows another choice's text")
            return plan
        rows = agreeing
    if (original is None and policy["source"] == "custom_menu"
          and _vnf_bi_type(plan["value"]) in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))):
        # Ren'Py 6.99 menu items are plain AST positions, so a game's own
        # renderer gives no object identity. An equal position alone is
        # not proof: a renderer returning button positions binds the wrong
        # row once a caption or false condition shifts them.
        # Require the control to also show this row's own label. Authored
        # non-integer values name their choice and still bind by value.
        # A renderer may decorate its text ("1) Talk"); accept a control
        # that shows this label as whole words and no other choice's label.
        own = _vnf_label_words(selected.get("label"))
        rivals = [_vnf_label_words(choice.get("label")) for choice in menu.get("choices") or ()
                  if choice is not selected and not choice.get("caption")]
        case_rivals = [rival for rival in rivals if rival.lower() == own.lower()]
        def _shows(row, label):
            names = [choice.get("label") for choice in menu.get("choices") or ()
                     if _vnf_label_words(choice.get("label")) != label]
            return _vnf_label_named_by(
                _vnf_button_label(row[2], row[3], _vnf_bi_type(row[2]).__name__), label, names) == "own"

        # Two choices with the same text: no control can show which it is.
        # Nor can it when another control was drawn with this text too, or
        # when a renderer may have changed the case that told two apart.
        rows = [row for row in rows if own and own not in rivals and _shows(row, own)]
        if rows:
            peers = [row for row in targets if not _vnf_same_return_value(row[0], plan["value"])]
            if (_vnf_bi_any(_shows(row, own) for row in peers)
                    or _vnf_bi_any(not _vnf_bi_any(_shows(row, rival) for row in peers) for rival in case_rivals)):
                rows = []
        if not rows:
            plan["error"] = ("The game's own menu renderer gives no proof which control "
                             "selects this choice")
    elif (original is None and policy["source"] != "custom_menu"
          and selected.get("_native_choice_label") is not None):
        label = selected["_native_choice_label"]
        location = (plan["frame"] or {}).get("location")
        rows = [row for row in rows if _vnf_bi_any(_vnf_bi_type(part).__name__ == "ChoiceReturn"
            and getattr(part, "label", None) == label
            and location is not None and getattr(part, "location", None) == location
            for part in _vnf_choice_action_parts(row[3]))]
        if len(rows) == 1 and _vnf_bi_any(choice is not selected and choice.get("_native_choice_label") == label
                and _vnf_same_return_value(menu["value_map"].get(choice.get("index")), plan["value"])
                for choice in menu.get("choices") or ()):
            rows = []  # One control is left for two equal choices.
    facts = dict(rows=rows, original=original, binding=binding, snapshot=snapshot, native=native,
                 originals=native[4] if native and len(native) == 6 else ())
    # Ordered resolvers: an explicit adapter grant cannot accidentally fall
    # through to ordinary widget sensitivity, and unknown custom renderers
    # never acquire a scalar fallback merely because a scan found nothing.
    for name, resolve in (("adapter_promoted", _vnf_resolve_promoted_choice),
                          ("native_widget", _vnf_resolve_widget_choice),
                          ("captured_action", _vnf_resolve_captured_choice),
                          ("observed_ui_menu", _vnf_resolve_legacy_choice)):
        if resolve(plan, facts):
            plan["resolver"] = name
            break
    if plan["verdict"] in ("reachable", "clipped", "reveal"):
        plan["error"] = None
    return plan

def _vnf_choice_setup_apply(attempt, settings):
    """Own only our declared writes, once, until the native choice completes."""
    settings = tuple(settings)
    scalar_types = (_vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64),
                    _vnf_bi_type(0.0), _vnf_bi_type(b""), _vnf_bi_type(u""))
    fields = _VNF_NATIVE_LIST_TYPE()
    for field, value in settings:
        if not isinstance(field, basestring) or not field or field in fields:
            raise ValueError("Choice setup requires distinct named fields")
        if not _vnf_bi_any(_vnf_bi_type(value) is cls for cls in scalar_types):
            raise ValueError("Choice setup requires immutable scalar values")
        fields.append(field)
    setup = attempt.get("setup")
    if setup is not None:
        if setup["settings"] != settings or setup["state"] != "pending":
            raise ValueError("The choice setup changed before execution")
        return setup
    if not settings:
        return None  # Ordinary choices have no store writes to own.
    # Ren'Py 6/7 restores the store before unwinding a successful Load.
    # Equality of a field alone cannot prove that it is still our write.
    # Keep engine identities outside rollback-managed containers, and let
    # ordinary nested contexts retain the parent attempt's authority.
    setup = _VNF_NATIVE_DICT_TYPE(settings=settings, store=renpy.store,
                 log=getattr(renpy.game, "log", None), root=renpy.game.contexts[0],
                 context=renpy.game.context(), timeline=_vnf_runtime.timeline_serial,
                 writes=_VNF_NATIVE_LIST_TYPE(), state="pending", executing=False, report=None)
    attempt["setup"] = setup
    # Record before each write: a partial apply can always be aborted.
    for field, value in settings:
        exists = hasattr(setup["store"], field)
        previous = getattr(setup["store"], field, None)
        setup["writes"].append((field, exists, previous, value))
        setattr(setup["store"], field, value)
    return setup

def _vnf_finish_choice_attempt(attempt, success, error=None, executor=False, resolution=None):
    """Finish setup from the interaction's outcome, separately from its receipt.

    executed: our native executor completed, so commit.
    refused: the menu is unresolved, so restore still-owned writes and redraw.
    resolved_elsewhere: another input/transfer ended the menu, so keep setup.

    A nested interaction may retire the request while its native action is
    on the stack. That executor retains ownership of its local attempt.
    Arbitrary setup-button actions are reported, never claimed reversible.
    """
    setup = (attempt or {}).get("setup")
    if setup is not None and setup["executing"] and not executor:
        return error
    if setup is not None and setup["state"] == "pending":
        resolution = resolution or ("executed" if success else "refused")
        setup["state"] = {"executed": "committed", "refused": "aborted",
                          "resolved_elsewhere": "kept"}[resolution]
        if resolution == "resolved_elsewhere":
            setup["report"] = u"Choice setup kept after another input ended the menu ({})".format(
                u", ".join(field for field, existed, previous, written in setup["writes"]))
        elif resolution == "refused":
            restored, unchanged, changed, unowned, failed = [], [], [], [], []
            owns_store = (setup["store"] is renpy.store
                and setup["log"] is getattr(renpy.game, "log", None)
                and setup["timeline"] == _vnf_runtime.timeline_serial
                and bool(renpy.game.contexts) and setup["root"] is renpy.game.contexts[0]
                and _vnf_bi_any(context is setup["context"] for context in renpy.game.contexts))
            for field, existed, previous, written in _vnf_bi_reversed(setup["writes"]):
                if not owns_store:
                    unowned.append(field)
                    continue
                try:
                    current = getattr(setup["store"], field)
                    same_type = (_vnf_bi_type(current) is _vnf_bi_type(written)
                        or isinstance(current, basestring) and isinstance(written, basestring))
                    if current is written or (same_type and current == written):
                        if existed and (current is previous or
                                (_vnf_bi_type(current) is _vnf_bi_type(previous) and current == previous)):
                            unchanged.append(field)
                            continue
                        if existed:
                            setattr(setup["store"], field, previous)
                        else:
                            delattr(setup["store"], field)
                        restored.append(field)
                    else:
                        changed.append(field)
                except AttributeError:
                    changed.append(field)
                except Exception:
                    failed.append(field)
            notes = []
            for fields, label in ((restored, "Choice setup restored"),
                                  (unchanged, "Choice setup was already present"),
                                  (changed, "Kept later game changes"),
                                  (unowned, "Kept setup across changed game state"),
                                  (failed, "Could not restore choice setup")):
                if fields:
                    notes.append(u"{} ({})".format(label, u", ".join(fields)))
            setup["report"] = u"; ".join(notes)
            # A refusal may say nothing ran only when no write survived.
            setup["restored_cleanly"] = not (changed or unowned or failed)
            if restored:
                _vnf_mark_focus_snapshot_stale()
                if (renpy.game.context() is setup["context"]
                        and getattr(_vnf_request, "choice_attempt", None) is attempt):
                    try:
                        renpy.restart_interaction()
                    except Exception:
                        _vnf_log("Choice setup restored; redraw request failed")
    if not success:
        notes = []
        if setup is not None and setup.get("report"):
            notes.append(setup["report"])
        if (attempt or {}).get("setup_applied"):
            notes.append("Earlier setup-button actions may have run")
        if notes:
            prefixed = u"{}. {}".format(u"; ".join(notes), _vnf_text(error or "Choice was not selected."))
            if getattr(error, "cli", None) is not None:
                prefixed = _VNFGuidance(prefixed)
                prefixed.cli = u"{}. {}".format(u"; ".join(notes), error.cli)
            return prefixed
    return error

def _vnf_reveal_menu_choice(plan):
    """Stage one declared reveal; a later draw must prove the native list."""
    if plan.get("error") or plan.get("kind") != "reveal":
        raise ValueError("The choice no longer permits reveal setup")
    attempt = _vnf_request.choice_attempt
    if attempt.get("reveal_action") is not None:
        _vnf_fail_pre_resolve("The declared setup did not reveal the native choice.",
                             reason="control_unavailable", refused=True)
        return
    attempt.update(reveal_action=plan["native_action"], reveal_frame=plan["frame"],
                   reveal_settings=plan["pre_sets"])
    # A missing redraw cannot hold the accepted act for the full pacing
    # budget. This deadline is shared by the ordinary observation loop.
    deadline = _vnf_clock() + 5.0
    _vnf_request.obs_deadline = (deadline if _vnf_request.obs_deadline is None
        else _vnf_bi_min(_vnf_request.obs_deadline, deadline))
    _vnf_choice_setup_apply(attempt, plan["pre_sets"])
    _vnf_mark_focus_snapshot_stale()
    renpy.restart_interaction()

def _vnf_prepare_menu_choice(value, menu_input=None, index=None):
    menu = _vnf_current_menu_context[0]
    if menu_input is not None or menu is None:
        menu = dict(native_input=menu_input, value_map={1: value})
    if index is None:
        indices = [key for key, target in menu["value_map"].items() if _vnf_same_return_value(target, value)]
        if len(indices) != 1:
            raise ValueError("Select a choice by its row, not an ambiguous return value")
        index = indices[0]
    if index not in menu["value_map"] or not _vnf_same_return_value(menu["value_map"][index], value):
        raise ValueError("The selected choice changed; read the menu again")
    plan = _vnf_plan_choice(menu, index)
    if plan["error"]:
        raise ValueError(plan["error"])
    return plan

def _vnf_run_menu_choice(value, nonce=None, completion=None, plan=None, unresolved=None):
    """Execute a validated native row after any declared reveal stage."""
    plan = plan if plan is not None else _vnf_prepare_menu_choice(value)
    if plan.get("error") or plan.get("kind") == "reveal":
        raise ValueError(plan.get("error") or "The native choice must be revealed and checked before execution")
    widget, action, owner = plan["widget"], plan["action"], plan["owner"]
    own_event = None
    if widget is not None and _vnf_button_event_overridden(widget):
        # A custom event may only arm a confirmation. Never auto-click it
        # or bypass it by directly running the underlying ChoiceReturn.
        if unresolved is not None:
            unresolved()
            return
        own_event = _vnf_click_root_target(widget, owner)
        if own_event is None:
            raise ValueError("The native choice has no unique drawn position to click")
    links = _vnf_external_action_urls(action)
    if links and getattr(vnf_player, "external_links", "return") != "open":
        if unresolved is not None:
            unresolved()
            return
        raise _VNFExternalLinkReturned(links)
    attempt = {} if unresolved is not None else _vnf_request.choice_attempt
    frame, entry, setup = plan.get("frame"), None, None
    succeeded, native_started, native_returned = False, False, False
    pending_error = False
    external_urls = completion.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE()) if completion is not None else None
    try:
        focus_plan, focus_error = (_vnf_prepare_focus_actions(action, widget, owner)
                                  if widget is not None else (None, None))
        if focus_error is not None:
            raise ValueError("The native choice's target focus is unavailable")
        setup = _vnf_choice_setup_apply(attempt, plan["pre_sets"])
        if plan.get("source") == "adapter_promoted":
            _vnf_log(u"Adapter-promoted choice: {} ({})".format(plan.get("label"), plan.get("promotion_reason")))
        _vnf_record_menu_completion(plan, "auto_skip" if unresolved is not None else "shim")
        entry = _vnf_begin_native_menu_entry(action, nonce, choice=True) if widget is not None else None
        if completion is not None:
            completion['entry'] = entry
        if nonce and _vnf_request.action_nonce == nonce:
            _vnf_request.action_nonce = None
        if setup is not None:
            setup["executing"] = True
        native_started = True
        if completion is not None:
            completion["started"] = True
        if widget is not None:
            if own_event is not None:
                down, up, result = _vnf_run_button_action(
                    lambda: _vnf_click_through_root(widget, own_event), owner, external_urls=external_urls)
            else:
                result = _vnf_run_button_action(action, owner, focus_plan=focus_plan,
                    activate_widget=widget, external_urls=external_urls)
            native_returned = True
            if focus_plan is not None and focus_plan["error"] is not None:
                raise ValueError("The native choice's target focus changed; earlier actions may have run")
        elif action is not None:
            result = _vnf_run_agent_action(action, external_urls=external_urls)
            native_returned = True
        else:
            # The observed ui.menu row's own ChoiceReturn records the
            # pick in persistent._chosen; returning its value directly
            # must record it the same way.
            _frame_items = (frame or {}).get("items", ())
            _ordinal = plan.get("ordinal")
            _location = (frame or {}).get("location")
            _persistent = getattr(renpy.game, "persistent", None)
            if (plan.get("kind") == "legacy_value" and _persistent is not None and _location
                    and _ordinal is not None and 0 <= _ordinal < len(_frame_items)):
                if getattr(_persistent, "_chosen", None) is None:
                    _persistent._chosen = _VNF_NATIVE_DICT_TYPE()
                _persistent._chosen[(_location, _frame_items[_ordinal][0])] = True
            result = value
            native_returned = True
        succeeded = result is not None
    except (_vnf_EndInteraction,) + _VNF_CONTROL_EXCEPTIONS as exc:
        pending_error = True
        # The native action transferred control, unless it was interrupted.
        succeeded = native_started and _vnf_native_exit_ran(exc)
        if frame is not None and not succeeded:
            frame.update(resolved_by=None, index=None, completion=None)
        raise
    except BaseException as exc:
        pending_error = True
        if completion is not None and native_started and not native_returned:
            completion["native_error"] = True
        succeeded = native_started and _vnf_native_exit_ran(exc)
        if frame is not None and not succeeded:
            frame.update(resolved_by=None, index=None, completion=None)
        raise
    finally:
        if setup is not None:
            setup["executing"] = False
        _vnf_finish_choice_attempt(attempt, succeeded, executor=True)
        if entry is not None:
            _vnf_finish_native_menu_entry(entry, preserve_error=pending_error)
    if result is None:
        if frame is not None:
            frame.update(resolved_by=None, index=None, completion=None)
        if unresolved is not None:
            unresolved()
            return
        detail = ("; earlier actions may have run" if _vnf_bi_any(kind != "returning"
                  for kind in _vnf_choice_action_kinds(action)) else "")
        raise ValueError("Choice action did not finish the interaction" + detail)
    # A nested interaction in an action may have retired the preliminary
    # completion. Only the returning executor owns this final interaction.
    _vnf_record_menu_completion(plan, "auto_skip" if unresolved is not None else "shim")
    renpy.exports.end_interaction(result)

def _vnf_record_menu_completion(plan, resolved_by="shim"):
    frame = plan.get("frame")
    if frame is not None:
        frame.update(resolved_by=resolved_by, index=plan.get("index"),
            completion=dict(value=plan["value"], label=plan.get("label"),
                ordinal=plan.get("ordinal"), resolver=plan.get("resolver"),
                source=plan.get("source")))

def _vnf_record_menu_click(menu, action, value, label=None):
    """Attribute only an executed return in the menu's current context."""
    if menu is None or not _vnf_menu_is_current(menu):
        return
    matches = []
    for index, candidate in menu["value_map"].items():
        if _vnf_same_return_value(candidate, value):
            plan = _vnf_plan_choice(menu, index)
            if plan.get("action") is action:
                matches.append(plan)
    plan = matches[0] if len(matches) == 1 else dict(frame=menu.get("frame"), value=value,
        label=label, resolver="executed_click", source="screen_control")
    _vnf_record_menu_completion(plan)

def _vnf_screen_binding(name, layer=None, tag=None):
    """Resolve the same tag and layer as the SDK's show_screen."""
    name = name[0] if isinstance(name, tuple) else name.split()[0]
    definition = renpy.display.screen.get_screen_variant(name)
    if definition is None:
        raise ValueError("Unknown choice screen")
    return _VNF_NATIVE_DICT_TYPE(
        screen=definition.tag if tag is None else tag,
        layer=getattr(definition, "layer", "screens") if layer is None else layer)

def _vnf_wrap_menu_call_screen(original, public_name):
    """Observe the actual custom renderer, never guess its owner by value."""
    def before(*call_args, **kwargs):
        # Screen parameters may themselves be named state or name.
        state = call_args[0]
        name = call_args[1] if len(call_args) > 1 else kwargs.get("_screen_name")
        binding = _vnf_screen_binding(name, kwargs.get("_layer"), kwargs.get("_tag"))
        owner = (renpy.game.context(), binding)
        state.update(screen_owner=owner,
            previous_owner=getattr(_vnf_runtime, "called_screen_owner", None))
        _vnf_runtime.called_screen_owner = owner
        menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
        if menu is None or not _vnf_menu_is_current(menu):
            return
        frame = menu.get("frame")
        if frame is not None:
            state.update(frame=frame, binding=binding, previous=frame.get("called_screen"))
            frame["called_screen"] = binding
    def cleanup(state):
        if (state and getattr(_vnf_runtime, "called_screen_owner", None)
                is state.get("screen_owner")):
            _vnf_runtime.called_screen_owner = state["previous_owner"]
        if state and state.get("frame") and state["frame"].get("called_screen") is state["binding"]:
            state["frame"]["called_screen"] = state["previous"]
    wrapped = _vnf_wrap_engine_call(original, before=before, cleanup=cleanup, scoped=True)
    return _VNFPublicCallable(wrapped, public_name, original)

def _vnf_note_menu_interaction():
    """The current menu's own interaction began; later frames draw it.

    The flag lives on the menu's record, so a new menu starts without it
    and never inherits the previous frame.
    """
    menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
    if menu is not None and not menu.get("interacting") and _vnf_menu_is_current(menu):
        menu["interacting"] = True

def _vnf_menu_listing_map(menu):
    """The value map that plans a not-yet-activated menu's listed rows.

    Only the current menu's record qualifies, and only once its own
    interaction began; before that the focus snapshot shows the previous
    frame. The plan itself still requires a current snapshot.
    """
    if (menu is None or menu is not _vnf_current_menu_context[0]
            or not menu.get("interacting") or not _vnf_menu_is_current(menu)):
        return {}
    return menu.get("value_map") or {}

def _vnf_menu_pointer_verdict(value, snapshot=None, index=None):
    """Publish the same verdict that the selected row's executor uses."""
    try:
        menu = _vnf_current_menu_context[0] or dict(value_map={1: value})
        if index is None:
            indices = [key for key, target in menu["value_map"].items() if _vnf_same_return_value(target, value)]
            if len(indices) != 1:
                return "unavailable"
            index = indices[0]
        plan = _vnf_plan_choice(menu, index, snapshot)
        # Screenshots read the last completed frame, often mid-restart.
        # Retain only the visual target. Clicks always make a fresh plan.
        if plan.get("verdict") != "stale":
            menu.setdefault("pictured", _VNF_NATIVE_DICT_TYPE())[index] = plan.get("widget")
        return plan["verdict"]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return "unavailable"  # A failed walk is not a future draw to await.

def _vnf_screen_roots_above_modal(records, require_sensitive=True):
    """Native controls and informational rows share the same ordered cut."""
    reachable = set()
    for layer, tag, root, screen, sensitive, modal in _vnf_bi_reversed(records):
        if sensitive or not require_sensitive:
            reachable.add(_vnf_bi_id(root))
        # Screen sensitivity gates its children, not the modal focus cut.
        if modal:
            break
    return reachable

def _vnf_information_row_reachable(action, snapshot):
    """Screen-tag provenance grants display only, never native authority."""
    records, reachable = snapshot
    owners = [row[2] for row in records if row[1] == action.get("screen")]
    if len(owners) == 1:
        return _vnf_screen_root_blocker(owners[0], snapshot,
            require_sensitive=False) is None
    if owners:
        # Equal tags on different layers cannot identify this synthetic row.
        return False
    return not _vnf_bi_any(row[5] for row in records)

def _vnf_screen_root_blocker(root, snapshot, require_sensitive=True, menu_blocks=False):
    """Resolve one native owner against the snapshot's top-down cut."""
    for layer, tag, current, screen, sensitive, modal in _vnf_bi_reversed(snapshot[0]):
        if current is root:
            return None if sensitive or not require_sensitive else tag
        if modal or (menu_blocks and tag == "menu"):
            return tag
    return "<native screen unavailable>"

def _vnf_locator_reachable(locator, snapshot, require_sensitive=True):
    records, reachable = snapshot
    if locator is None:
        return False
    if len(locator) == 15 and locator[14] and locator[14][0] == "hyperlink":
        return _vnf_hyperlink_current(locator, snapshot, require_sensitive) is not None
    if len(locator) == 15 and locator[14] and locator[14][0] == "timed_choice":
        return _vnf_timed_current(locator) is not None
    if len(locator) == 15 and locator[14] and locator[14][0] == "native_dismiss":
        return _vnf_native_dismiss_current(locator) is not None
    root = locator[1]
    if root is None:
        # Opaque UI/focus controls have no screen owner. A modal cut
        # cannot establish which side they inhabit.
        return (not _vnf_bi_any(row[5] for row in records)
                and _vnf_pointer_target_reachable(locator[3], snapshot))
    if _vnf_screen_root_blocker(root, snapshot, require_sensitive) is not None:
        return False
    for layer, tag, current, screen, sensitive, modal in records:
        if current is root:
            if len(locator) >= 12 and (layer, tag) != locator[10:12]:
                return False
            widget = current
            try:
                for part in locator[2] or ():
                    widget = _vnf_displayable_children(widget)[part]
            except (IndexError, TypeError):
                return False
            return _vnf_pointer_target_reachable(widget, snapshot)
    return False

def _vnf_returns_same_object(record, shape, current):
    """Whether a lone native Return still returns the very object observed.

    A returned game object is only unverified by value, but its identity
    names the item. An action with other parts needs its whole binding."""
    return bool(record and record[0] == "sdk" and _vnf_bi_type(current) is record[2]
                and _vnf_binding_type_name(record[2]) in ("Return", "ChoiceReturn")
                and shape[1] is not None and current.value is shape[1])

def _vnf_same_source_rows(children, kind, source):
    """Indexes of the children one screen-language line drew."""
    if source is None:
        return []
    return [i for i, child in enumerate(children) if _vnf_bi_type(child) is kind
            and _vnf_displayable_source_location(child) == source]

def _vnf_button_locator(widget, screen_name, root=None, path=None, input_snapshot=None):
    """Private native identity, captured before adapters rename a row."""
    native_layer, native_tag = None, screen_name
    try:
        input_snapshot = (input_snapshot if input_snapshot is not None
                          else _vnf_screen_input_snapshot())
        records, reachable = input_snapshot
    except Exception:
        records = []
    def find(node, route=(), ancestors=()):
        if _vnf_bi_id(node) in ancestors or _vnf_screen_depth_exceeded(len(route)):
            return None
        if node is widget:
            return route
        for i, child in enumerate(_vnf_displayable_children(node)):
            found = find(child, route + (i,), ancestors + (_vnf_bi_id(node),))
            if found is not None:
                return found
        return None
    if root is None:
        for layer, tag, candidate, screen, sensitive, modal in records:
            index = _vnf_screen_locator_index(input_snapshot, candidate)
            found = index["paths"].get(_vnf_bi_id(widget)) if index is not None else find(candidate)
            if found is not None:
                root, path = candidate, found
                break
    index = _vnf_screen_locator_index(input_snapshot, root)
    if path is None:
        path = index["paths"].get(_vnf_bi_id(widget)) if index is not None else find(root)
    native_parent = None
    for layer, tag, candidate, screen, sensitive, modal in records:
        if candidate is root:
            native_layer, native_tag = layer, tag
            native_parent = screen
            break
    action = getattr(widget, "action", None)
    if action is None:
        action = getattr(widget, "clicked", None)
    counts = []
    route_sources = []
    ancestors = ()
    node = root
    indexed_route = index["routes"].get(tuple(path or ())) if index is not None else None
    for part in (() if indexed_route is not None else path or ()):
        children = _vnf_displayable_children(node)
        ancestors += (_vnf_bi_id(node),)
        counts.append(len(children))
        screen_parent = (node if node is native_parent and len(children) == 1
                         and children[0] is getattr(node, "child", None) else None)
        node = children[part]
        source = _vnf_displayable_source_location(node)
        peers = _vnf_same_source_rows(children, _vnf_bi_type(node), source)
        row = (_vnf_bi_sum(1 for i in peers if i < part), len(peers))
        route_sources.append((node, _vnf_bi_type(node), source, screen_parent, row))
    if indexed_route is not None:
        counts, route_sources = indexed_route
    widget_id = None
    for key, candidate in (() if index is not None else getattr(root, "widgets", {}).items()):
        if candidate is widget:
            widget_id = key
            break
    if index is not None:
        widget_id = index["widget_ids"].get(_vnf_bi_id(widget))
    facts = index["facts"].get(_vnf_bi_id(widget)) if index is not None else None
    label, shape, location = facts if facts is not None else _vnf_button_facts(
        widget, action, roots=(root, widget), ancestors=ancestors)
    if index is not None:
        ambiguous = index["peers"].get(_vnf_locator_peer_key(location, shape, label), 0) > 1
    else:
        peers = []
        if root is not None:
            _vnf_collect_button_actions(root, peers, screen_name)
        ambiguous = _vnf_bi_sum(1 for w, a, text, tag in peers
            if _vnf_displayable_source_location(w) == location
            and text == label and _vnf_same_facts(_vnf_button_action_shape(a), shape)) > 1
    focus_owner = ("focus_owner", False, None)
    if root is None:
        try:
            if _vnf_focus_snapshot_is_current():
                focuses = [f for f in renpy.display.focus.focus_list
                           if getattr(f, "widget", None) is widget]
                if (focuses and _vnf_bi_all(hasattr(f, "screen") for f in focuses)
                        and _vnf_bi_all(f.screen is focuses[0].screen for f in focuses)):
                    focus_owner = ("focus_owner", True, focuses[0].screen)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass
    record = _vnf_capture_action_binding(action)
    return (screen_name, root, path, widget,
            label, shape, location, tuple(counts), widget_id, ambiguous,
            native_layer, native_tag, tuple(route_sources), record,
            _vnf_control_owner(focus_owner, record, getattr(input_snapshot, "shown", None), _vnf_bi_id(widget), widget))

def _vnf_current_row_bindings(root, screen_name, alternates=False):
    """The bindings of every button a screen draws now."""
    rows = []
    if root is not None:
        _vnf_collect_button_actions(root, rows, screen_name)
    actions = [_vnf_button_alternate(w, a) if alternates else a for w, a, text, tag in rows]
    return [_vnf_capture_action_binding(a) for a in actions if a is not None]

def _vnf_button_alternate(widget, primary):
    """A pointer alternate belongs to a usable native button, not its action's sensitivity."""
    if (primary is None or not _vnf_is_displayable(widget, "Button")
            or getattr(widget, "locked", False)):
        return None
    alternate = getattr(widget, "alternate", None)
    if alternate is None or not _vnf_button_is_sensitive(widget, primary):
        return None
    return alternate

def _vnf_alternate_rows(buttons):
    """Expose a native button's right-click route without borrowing its left action.

    The parent locator keeps the ordinary widget/owner proof. The alternate
    has a separate captured action binding and a distinct presented label.
    Discovery neither runs the action nor changes hover/focus.
    """
    rows, seen, records = [], set(), _VNF_NATIVE_DICT_TYPE()
    for button in buttons:
        try:
            widget, parent = button.get("_displayable"), button.get("_native_locator")
            if (_vnf_bi_id(widget) in seen or button.get("is_disabled")
                    or parent is None or len(parent) != 15
                    or not parent[14] or parent[14][0] != "focus_owner"):
                continue
            primary = button.get("_action_obj")
            alternate = _vnf_button_alternate(widget, primary)
            if alternate is None:
                continue
            seen.add(_vnf_bi_id(widget))
            record = _vnf_capture_action_binding(alternate)
            locator = (parent[:5] + (_vnf_button_action_shape(alternate),) + parent[6:13]
                + (record, _vnf_control_owner(("alternate", parent, primary), record, records, _vnf_bi_id(widget), widget)))
            row = dict(label=u"{} (right click)".format(_vnf_text(button.get("label") or u"[unlabelled]")),
                screen=button.get("screen", ""),
                actions=[_vnf_bi_type(part).__name__ for part in _vnf_choice_action_parts(alternate)],
                is_return=False, is_disabled=False, is_selected=False,
                _displayable=widget, _action_obj=alternate, _native_locator=locator)
            for key in ("category", "_category"):
                if key in button:
                    row[key] = button[key]
            rows.append(row)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            continue  # A broken optional alternate cannot hide the primary control.
    return rows

def _vnf_live_alternate_action(screen_name, locator, refusal, screen_owner, binding_assessment, live_widget):
    try:
        parent, primary = locator[14][1:]
        owners, widgets, assessments = [], [], []
        current = _vnf_live_button_action(primary, screen_name, parent, refusal,
            owners, assessments, widgets)
        if current is None:
            return None
        widget = widgets[0]
        alternate = _vnf_button_alternate(widget, current)
        if alternate is None:
            return None
        assessment = _vnf_assess_action_binding(locator[13], alternate)
        error = _vnf_binding_policy_refusal(assessment)
        if (error or _vnf_shown_object_changed(locator, widget, _vnf_capture_action_binding(alternate),
                    lambda: _vnf_current_row_bindings(parent[1], parent[0], alternates=True))
                or not _vnf_same_facts(_vnf_button_action_shape(alternate), locator[5])):
            if refusal is not None:
                refusal.append(error or "binding_changed")
            return None
        if screen_owner is not None:
            screen_owner.append(owners[0])
        if live_widget is not None:
            live_widget.append(widget)
        if binding_assessment is not None:
            binding_assessment.append("unverified" if "unverified" in assessments else assessment)
        return alternate
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if refusal is not None:
            refusal.append("control_unavailable")
        return None

def _vnf_live_button_action(action, screen_name, locator=None, refusal=None, screen_owner=None, binding_assessment=None, live_widget=None):
    """Revalidate a queued click on the main thread, after its delay."""
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "alternate"):
        return _vnf_live_alternate_action(screen_name, locator, refusal,
            screen_owner, binding_assessment, live_widget)
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "timed_choice"):
        if locator[13][1] is not action or _vnf_timed_current(locator) is None:
            if refusal is not None: refusal.append("interaction_not_current")
            return None
        if screen_owner is not None: screen_owner.append(None)
        if live_widget is not None: live_widget.append(locator[3])
        if binding_assessment is not None: binding_assessment.append("matched")
        return action
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "hyperlink"):
        if locator[13][1] is not action or _vnf_hyperlink_current(locator) is None:
            if refusal is not None: refusal.append("interaction_not_current")
            return None
        assessment = _vnf_hyperlink_assessment(locator)
        reason = _vnf_binding_policy_refusal(assessment)
        if reason:
            if refusal is not None: refusal.append(reason)
            return None
        if screen_owner is not None: screen_owner.append(locator[14][1]["owner"])
        if live_widget is not None: live_widget.append(locator[3])
        if binding_assessment is not None: binding_assessment.append(assessment)
        return action
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "native_dismiss"):
        cached = _vnf_runtime.native_dismiss_binding
        if (cached is None or cached[0] is not action or cached[1] is not locator
                or _vnf_native_dismiss_current(locator) is None):
            if refusal is not None: refusal.append("interaction_not_current")
            return None
        if screen_owner is not None: screen_owner.append(None)
        if live_widget is not None: live_widget.append(locator[3])
        if binding_assessment is not None: binding_assessment.append("matched")
        return action
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "bar"):
        widget, owner, reason = _vnf_slider_live(locator)
        if reason:
            if refusal is not None: refusal.append(reason)
            return None
        if screen_owner is not None: screen_owner.append(owner)
        if live_widget is not None: live_widget.append(widget)
        if binding_assessment is not None: binding_assessment.append("matched")
        return action
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "key"):
        return _vnf_live_key_action(locator, refusal, screen_owner, binding_assessment, live_widget)
    if (locator is not None and len(locator) == 15 and locator[14]
            and locator[14][0] == "drag_click"):
        if locator[13] is None or action is not locator[14][4]:
            if refusal is not None: refusal.append("interaction_not_current")
            return None
        return _vnf_live_drag_click(locator, refusal, screen_owner, binding_assessment, live_widget)
    buttons = []
    try:
        snapshot = _vnf_screen_input_snapshot()
        if locator is not None:
            if not _vnf_locator_reachable(locator, snapshot):
                return None
            native_screen, original_root, path, original_widget, label, shape, location, counts, widget_id, was_ambiguous = locator[:10]
            current_root = _vnf_bi_next((row[2] for row in snapshot[0]
                if row[2] is original_root), None)
            ancestors = ()
            counts_changed = by_row = False
            if original_root is not None and path is not None:
                if current_root is not original_root:
                    return None
                widget = current_root
                route_sources = locator[12] if len(locator) > 12 else ()
                same_route = len(route_sources) == len(path)
                for depth, index in enumerate(path):
                    ancestors += (_vnf_bi_id(widget),)
                    children = _vnf_displayable_children(widget)
                    found = []
                    if len(route_sources) == len(path):
                        old_node, old_type, old_location, screen_parent, row = route_sources[depth]
                        found = [i for i, child in enumerate(children) if child is old_node]
                        if not found:
                            # A redraw may rebuild a loop's rows. Among as many
                            # rows, the same one stands at the same place.
                            rows = _vnf_same_source_rows(children, old_type, old_location)
                            if len(rows) == row[1]:
                                found = rows[row[0]:row[0] + 1]
                                by_row = by_row or row[1] > 1
                            elif old_location is not None and (row[1] > 1 or len(rows) > 1):
                                counts_changed = True
                    if len(children) != counts[depth]:
                        counts_changed = True
                    if found and index not in found:
                        # Something drawn before it moved it along, even if
                        # something after it went and the count is the same.
                        counts_changed = True
                        index = found[0]
                    if index >= len(children):
                        return None
                    parent = widget
                    widget = children[index]
                    if same_route:
                        # ScreenDisplayable.update creates a new source-less
                        # default_fixed. Only that same native screen's sole
                        # direct child has this engine-owned structural role.
                        screen_child = (screen_parent is not None and parent is screen_parent
                            and len(children) == 1 and widget is getattr(parent, "child", None))
                        same_route = (index in found
                            or screen_child and _vnf_bi_type(widget) is old_type)
                # Hover can add a tooltip sibling without replacing this
                # control. Count changes are harmless only when the native
                # cached widget, explicit same-root widget ID, or known SL
                # source/type at every rebuilt route segment survives. Source
                # locations do not identify loop iterations: the ambiguity
                # check below still rejects a rebuilt row unless its action
                # is proven the same, or it alone returns the same object.
                if (counts_changed and not same_route and widget is not original_widget
                        and (widget_id is None or
                            getattr(current_root, "widgets", {}).get(widget_id) is not widget)):
                    return None
            else:
                # Opaque ui/focus controls have no stable screen route.
                # Only the very widget observed may be used, never a label.
                if original_root is not None:
                    return None  # A named root without widget ancestry is not proof.
                if not _vnf_focus_snapshot_is_current():
                    return None
                if not _vnf_bi_any(getattr(f, "widget", None) is original_widget
                           for f in renpy.display.focus.focus_list):
                    return None
                widget = original_widget
            candidate = getattr(widget, "action", None)
            if candidate is None:
                candidate = getattr(widget, "clicked", None)
            if (candidate is None or not _vnf_button_is_sensitive(widget, candidate)
                    or _vnf_displayable_source_location(widget) != location):
                return None
            if len(locator) < 14:
                if refusal is not None:
                    refusal.append("binding_unproven")
                return None
            assessment = _vnf_assess_action_binding(locator[13], candidate)
            binding_error = _vnf_binding_policy_refusal(assessment)
            if binding_error:
                if refusal is not None:
                    refusal.append(binding_error)
                return None
            # Asked before the facts, whose comparison can run a game's __eq__.
            if assessment != "matched" and _vnf_shown_object_changed(
                    locator, widget, _vnf_capture_action_binding(candidate),
                    lambda: _vnf_current_row_bindings(current_root, native_screen)):
                if refusal is not None:
                    refusal.append("binding_changed")
                return None
            if by_row and counts_changed and not (assessment == "matched"
                    or _vnf_returns_same_object(locator[13], shape, candidate)):
                return None
            if not _vnf_same_facts(_vnf_button_facts(widget, candidate, roots=(current_root, widget), ancestors=ancestors),
                                   (label, shape, location)):
                return None
            if not _vnf_pointer_target_reachable(widget, snapshot):
                return None
            if widget_id is not None:
                if getattr(current_root, "widgets", {}).get(widget_id) is not widget:
                    return None
            elif widget is not original_widget and current_root is not None:
                # One SL for-loop location may produce several identical
                # labels. A rebuilt path cannot prove which row survived a
                # reorder. Accept only when every alternative is equivalent
                # to the observed action (including a shared action object).
                peers = []
                _vnf_collect_button_actions(current_root, peers, native_screen)
                ambiguous = [a for w, a, text, tag in peers
                    if _vnf_displayable_source_location(w) == location
                    and (_vnf_returns_same_object(locator[13], shape, a) if by_row and counts_changed
                         else _vnf_same_facts(_vnf_button_action_shape(a), shape))
                    and text == label]
                proven = by_row and (assessment == "matched" or len(ambiguous) == 1)
                if (was_ambiguous or len(ambiguous) > 1 or by_row) and counts_changed and not proven:
                    # A changed cardinality cannot preserve the selected
                    # visible occurrence by position alone. With stable
                    # structure, assess only the selected row, never its peers.
                    return None
            if screen_owner is not None:
                if current_root is not None:
                    owners = [row[3] for row in snapshot[0] if row[2] is current_root]
                    if len(owners) != 1 or owners[0] is None:
                        return None
                    screen_owner.append(owners[0])
                else:
                    focuses = [f for f in renpy.display.focus.focus_list
                               if getattr(f, "widget", None) is original_widget]
                    if not focuses or not _vnf_bi_all(hasattr(f, "screen") for f in focuses):
                        return None
                    owner = focuses[0].screen
                    if _vnf_bi_any(f.screen is not owner for f in focuses):
                        return None
                    captured = locator[-1] if len(locator) > 13 else None
                    if (not isinstance(captured, tuple) or len(captured) != 3
                            or captured[0] != "focus_owner" or captured[1] is not True
                            or captured[2] is not owner):
                        return None
                    if owner is not None:
                        # A screen-owned focus entry must belong to the
                        # same freshly observed native screen snapshot.
                        owners = [row for row in snapshot[0]
                                  if row[3] is owner or row[2] is owner]
                        if (len(owners) != 1 or owners[0][3] is None
                                or _vnf_screen_root_blocker(owners[0][2], snapshot) is not None):
                            return None
                        owner = owners[0][3]
                    screen_owner.append(owner)  # Explicit None is bare ui.
            if binding_assessment is not None:
                binding_assessment.append(assessment)
            if live_widget is not None:
                live_widget.append(widget)
            return candidate
        # Modern producers capture a locator before highlighting. A legacy
        # lookup has no historical SDK binding/list membership to validate;
        # retain only the explicitly bounded opaque-identity compatibility.
        if _vnf_is_sequence(action) or _vnf_action_binding_fields(action) is not None:
            if refusal is not None:
                refusal.append("binding_unproven")
            return None
        if screen_owner is not None:
            return None  # No captured locator can prove an execution scope.
        direct = renpy.exports.get_screen(screen_name) if screen_name != "_focus_list" else None
        if direct is not None and _vnf_bi_id(direct) in snapshot[1]:
            _vnf_collect_button_actions(direct, buttons, screen_name)
        for layer, tag, screen, native, sensitive, modal in snapshot[0]:
            if tag == screen_name and screen is not direct and _vnf_bi_id(screen) in snapshot[1]:
                _vnf_collect_button_actions(screen, buttons, tag)
        # UI-built controls and opaque game-menu wrappers use focus evidence.
        if (screen_name in ("_focus_list", "menu") and _vnf_focus_snapshot_is_current()
                and not _vnf_bi_any(row[5] for row in snapshot[0])):
            for focus in renpy.display.focus.focus_list:
                if (screen_name == "menu" and _vnf_get_focus_screen_name(focus)
                        not in ("menu", "game_menu", "navigation", "preferences",
                                "save", "load", "history", "archive")):
                    continue
                widget = getattr(focus, "widget", None)
                candidate = getattr(widget, "action", None)
                if candidate is None:
                    candidate = getattr(widget, "clicked", None)
                if candidate is not None:
                    buttons.append((widget, candidate, "", screen_name))
        identical = []
        seen = set()
        for widget, candidate, label, tag in buttons:
            if _vnf_bi_id(widget) in seen:
                continue
            seen.add(_vnf_bi_id(widget))
            if candidate is not action:
                continue
            if (not _vnf_button_is_sensitive(widget, candidate) or not _vnf_action_is_sensitive(candidate)
                    or not _vnf_pointer_target_reachable(widget, snapshot)):
                continue
            identical.append(candidate)
        if len(identical) == 1:
            return identical[0]
        return None
    except Exception:
        return None

def _vnf_hidden_menu_indices(menu):
    """Positive ShowIf evidence only; offscreen/absent rows remain valid.

    ChoiceReturn retains the original label and value. A return value alone
    cannot distinguish two choices that happen to return the same value.
    """
    if not menu:
        return set()
    hidden, visible = [], []
    def visit(displayable, blocked=False, ancestors=()):
        if (displayable is None or _vnf_bi_id(displayable) in ancestors
                or _vnf_screen_depth_exceeded(len(ancestors))):
            return
        blocked = blocked or (_vnf_bi_type(displayable).__name__ == "ShowIf"
                              and not getattr(displayable, "condition", False))
        action = getattr(displayable, "action", None)
        if action is None:
            action = getattr(displayable, "clicked", None)
        actions = _vnf_choice_action_parts(action)
        for item in actions:
            if _vnf_bi_type(item).__name__ == "ChoiceReturn":
                (hidden if blocked else visible).append((
                    getattr(item, "value", None),
                    _vnf_normalize_focus_label(_vnf_plain_text(
                        getattr(item, "label", "") or u"", allow=set()).replace(u"[[", u"["))))
        for child in _vnf_displayable_children(displayable, include_hidden=True):
            visit(child, blocked, ancestors + (_vnf_bi_id(displayable),))
    screens = list(_vnf_get_showing_screens())
    if not _vnf_bi_any(tag == "choice" for tag, screen in screens):
        screen = renpy.exports.get_screen("choice")
        if screen is not None:
            screens.append(("choice", screen))
    for tag, screen in screens:
        visit(screen)
    if not hidden:
        return set()
    result = set()
    values = menu.get("value_map", {})
    for row in menu.get("choices", []):
        index = row.get("index")
        if index not in values:
            continue
        value = values[index]
        label = row.get("label", "")
        if "_native_choice_label" in row:
            label = _vnf_plain_text(row["_native_choice_label"] or u"", allow=set()).replace(u"[[", u"[")
        label = _vnf_normalize_focus_label(label)
        def matches(evidence):
            return _vnf_bi_any(_vnf_same_return_value(v, value) and name == label
                       for v, name in evidence)
        if matches(hidden) and not matches(visible):
            result.add(index)
    return result

def _vnf_update_menu_visibility(menu):
    """Project ShowIf visibility from one retained source, in both directions."""
    if menu is not _vnf_current_menu_context[0] or not _vnf_menu_is_current(menu):
        return False
    source = menu.get("visibility_source")
    hidden = _vnf_hidden_menu_indices(source or menu)
    if menu is not _vnf_current_menu_context[0] or not _vnf_menu_is_current(menu):
        return False
    signature = tuple(_vnf_bi_sorted(hidden))
    if source is None:
        if not hidden:
            return False
        source = _VNF_NATIVE_DICT_TYPE(
            choices=_VNF_NATIVE_LIST_TYPE(_VNF_NATIVE_DICT_TYPE(row) for row in menu["choices"]),
            value_map=_VNF_NATIVE_DICT_TYPE(menu["value_map"]),
            req_kwargs=_VNF_NATIVE_DICT_TYPE(menu["req_kwargs"]),
            pre_sets=_VNF_NATIVE_DICT_TYPE(_vnf_runtime._vnf_choice_pre_sets),
            pre_resolve=_VNF_NATIVE_DICT_TYPE(_vnf_runtime._vnf_choice_pre_resolve_steps))
        source["req_kwargs"].setdefault("interactions",
            _VNF_NATIVE_LIST_TYPE(_vnf_runtime._vnf_current_interactions))
        menu["visibility_source"] = source
    elif signature == menu.get("visibility_hidden"):
        return False
    # A re-presentation cancels setup as well as the observation. Otherwise
    # its retained old value_map could resolve a newly hidden branch later.
    if (_vnf_preresolve.steps or getattr(_vnf_request, "action_nonce", None)):
        _vnf_fail_pre_resolve("menu visibility changed before resolution",
                              reason="menu_changed", refused=True)
    if menu is not _vnf_current_menu_context[0] or not _vnf_menu_is_current(menu):
        return False
    pending = _VNF_NATIVE_DICT_TYPE(source)
    pending.update(req_id=menu["req_id"], wrapper_req=menu["wrapper_req"],
                   positive_only=True, visibility_restore=True)
    _vnf_bind_menu_setup(menu, _VNF_NATIVE_DICT_TYPE(source["pre_sets"]),
                         _VNF_NATIVE_DICT_TYPE(source["pre_resolve"]))
    previous = menu["req_id"]
    _vnf_pending_vis_check[0] = pending
    _vnf_periodic_vis_check()
    if menu["req_id"] != previous:
        menu["visibility_hidden"] = signature
    return True

def _vnf_button_subtree(d, depth, discover_inputs=False, viewport_adjustments=None,
                        private=False, observed=None, ancestors=()):
    """Descend a button to collect its rendered text + inline tags.

    Checks both ``children`` and ``child``: on Ren'Py 6.x a Button's
    ``children`` is often empty while ``child`` holds the Text widget.
    Returns the walk-accumulator dict (texts + any _inline_image_tags
    gathered during text capture). ``viewport_adjustments`` is the
    parent's list, shared so a scrollbar and its viewport pair up across
    the button boundary.
    """
    _bd = {"texts": [], "choices": [], "value_map": {}, "buttons": [],
           "_discover_inputs": discover_inputs, "_masked_form": private, "_button_caption": True}
    if viewport_adjustments is not None:
        _bd["_viewport_adjustments"] = viewport_adjustments
    children = observed.get(_vnf_bi_id(d)) if observed else None
    if children is None:
        children = _vnf_displayable_children(d)
    for child_index, c in enumerate(children):
        _vnf_walk_screen(c, _bd, depth + 1, _path=(child_index,), _observed=observed,
                         _ancestors=ancestors + (_vnf_bi_id(d),))
    return _bd

def _vnf_button_idle_image(d):
    """Read the engine's ImageButton storage without evaluating actions."""
    states = getattr(d, "state_children", None)
    idle = states.get("idle_") if _vnf_is_mapping(states) else None
    if idle is None:
        idle = getattr(d, "idle_image", None)  # legacy/custom displayables
    return idle

def _vnf_author_text_string(value, label=""):
    """Author markup is raw input; [text] means this control's visible text."""
    if not isinstance(value, basestring) or not value.strip():
        return None
    value = renpy.substitutions.substitute(_vnf_text(value), scope={"text": label})[0]
    return _vnf_plain_text(value, allow=set(), transforms=False).strip() or None

def _vnf_holds_text_input(widget):
    """True unless the tree native speech reads provably holds no field text.

    Text._tts joins self.text and ignores mask (Input inherits it), so a
    button's speech would carry a typed password. Displayable._tts_common
    walks visit(), which for a Window includes style displayables and the
    original children behind a style.child replacement, so check exactly
    that tree (plus the drawn children). An exhausted budget, a depth
    limit or a traversal error proves nothing and suppresses speech.
    """
    input_type = getattr(renpy.display.behavior, "Input", None)
    text_type = getattr(getattr(getattr(renpy, "text", None), "text", None), "Text", None)
    pending, seen, visited = [(widget, 0)], 0, set()
    while pending:
        node, level = pending.pop()
        if _vnf_bi_id(node) in visited:
            continue
        visited.add(_vnf_bi_id(node))
        seen += 1
        if seen > 256:
            return True
        if (input_type is not None and isinstance(node, input_type)) or (
                text_type is not None and isinstance(node, text_type)
                and getattr(node, "mask", None) is not None):
            return True
        try:
            visit = getattr(node, "visit", None)
            children = list(visit() or ()) if callable(visit) else []
            children.extend(_vnf_displayable_children(node, include_hidden=True))
        except Exception:
            return True
        children = [child for child in children if child is not None]
        if children and level >= 16:
            return True
        pending.extend((child, level + 1) for child in children)
    return False

def _vnf_author_text(widget, action, label=""):
    """Observe native accessibility/tooltip text without running hover actions."""
    result = {}
    try:
        speech = getattr(widget, "_tts_all", None)
        description = None
        if callable(speech) and _vnf_holds_text_input(widget):
            speech = None  # never publish field text through speech
        if callable(speech):
            function = getattr(speech, "__func__", getattr(speech, "im_func", speech))
            native = getattr(getattr(renpy.display.behavior, "Button", None), "_tts_all", None)
            native = getattr(native, "__func__", getattr(native, "im_func", native))
            native_bar = getattr(getattr(renpy.display.behavior, "Bar", None), "_tts_all", None)
            native_bar = getattr(native_bar, "__func__", getattr(native_bar, "im_func", native_bar))
            arguments = ()
            if (function is native_bar and native_bar is not None
                    and callable(getattr(widget, "_tts_common", None))):
                # The SDK Bar wrapper adds the role word ("bar") to its
                # value's alt; 7.x/8.x join them as "Barbar". The row is
                # a slider already, and BarValue's default alt ("Bar")
                # says nothing: keep only an author's alt.
                speech = widget._tts_common
                function = getattr(speech, "__func__", getattr(speech, "im_func", speech))
                value = getattr(widget, "value", None)
                bar_alt = getattr(value, "alt", None) if value is not None else None
                default_alt = getattr(getattr(renpy.ui, "BarValue", None), "alt", None)
                arguments = (None if bar_alt == default_alt else bar_alt,)
            elif function is native and callable(getattr(widget, "_tts_common", None)):
                # The SDK Button wrapper adds translated selected-state
                # text. Keep that state in is_selected, not in the label
                # or its matching aliases. Custom speech stays untouched.
                speech = widget._tts_common
                function = getattr(speech, "__func__", getattr(speech, "im_func", speech))
                arguments = (renpy.display.behavior.alt(action),)
            code = getattr(function, "__code__", getattr(function, "func_code", None))
            # SDK6's method has no raw argument. Never retry a game method
            # after TypeError: that could invoke it twice.
            raw = code is not None and "raw" in code.co_varnames[:code.co_argcount]
            description = speech(*arguments, **{"raw": False}) if raw else speech(*arguments)
            if isinstance(description, basestring):
                description = _vnf_plain_text(description, allow=set(), transforms=False).strip()
            else:
                description = None
        if not description:
            style = getattr(widget, "style", None)
            alt = getattr(style, "alt", None) or getattr(widget, "alt", None)
            if not alt:
                describe = getattr(renpy.display.behavior, "alt", None)
                alt = describe(action) if callable(describe) else None
            description = _vnf_author_text_string(alt, label)
        # _tts_common separates child Text nodes with colons on newer
        # engines; that alone is not additional author information.
        if (description and " ".join(description.replace(":", " ").split())
                != " ".join(label.replace(":", " ").split())):
            result["description"] = description
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass  # Optional author metadata cannot hide an otherwise usable control.
    try:
        if (getattr(widget, "focusable", True) is False
                or (_vnf_is_displayable(widget, "Button")
                    and not _vnf_button_is_sensitive(widget, action))):
            return result
        tooltip = getattr(widget, "_get_tooltip", None)
        tooltip = tooltip() if callable(tooltip) else getattr(widget, "_tooltip", None)
        if not tooltip:
            tooltip_type = getattr(renpy.store, "_m1_00screen__TooltipAction", None)
            hovered = _vnf_choice_action_parts(getattr(widget, "hovered", None))
            values = [part.value for part in hovered
                      if tooltip_type is not None and _vnf_bi_type(part) is tooltip_type]
            tooltip = values[-1] if values else None
        tooltip = _vnf_author_text_string(tooltip, label)
        if tooltip and tooltip not in (label, result.get("description")):
            result["tooltip"] = tooltip
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    return result

def _vnf_author_group(widget):
    try:
        return _vnf_author_text_string(getattr(getattr(widget, "style", None), "group_alt", None))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None

def _vnf_button_label(d, action, cls_name, depth=0, subtree=None, provenance=None, private=False, ancestors=()):
    """Canonical button-label extraction.

    Shared by the scraper walker (_vnf_walk_screen, agent-facing
    labels) and the act executor's lookup (_vnf_collect_button_actions,
    which matches BY label).  They must agree or numeric/label acts
    silently fail to find the button. Prefer rendered or author text.
    With infer_control_labels=True only, fall back to the last meaningful
    action value, action hint, then ImageButton idle image. Otherwise an
    empty label gets a neutral placeholder at publication, never in the
    native locator. A name from the button's layout neighbours
    (_vnf_apply_layout_names) is likewise set once on the published row
    and precedes those guesses; act and the native locator keep this
    widget-local label, as for an adapter rename. Pass ``subtree`` to reuse an already-
    walked _vnf_button_subtree result (avoids a second descent).
    If provided, ``provenance`` receives the label source so filters
    and adapters can distinguish generated filenames from authored text.
    """
    if subtree is None:
        subtree = _vnf_button_subtree(d, depth or len(ancestors), private=private, ancestors=ancestors)
    texts = subtree["texts"]
    # u"".join with duck-typed conversion — str() on a unicode label
    # raises UnicodeEncodeError on plain-Py2 (Ren'Py 6.x) builds.
    _parts = []
    for t in texts:
        try:
            _parts.append(t if isinstance(t, _vnf_bi_type(u"")) else u"{}".format(t))
        except Exception:
            pass
    label = u" ".join(_parts).strip()
    source = "text" if label else "unlabelled"
    if not label and cls_name == "DismissBehavior":
        label, source = u"Dismiss popup", "dismiss"
    # Authored alt text and tooltips can interpolate store values
    # that are not on screen. Keep the actual rendered caption.
    private = private or subtree.get("_masked_form") or _vnf_visual_input_masked()
    if not label and not private:
        authored = _vnf_author_text(d, action)
        label = authored.get("description") or authored.get("tooltip") or ""
        if label:
            source = "author"
    if not label and not private:
        label = getattr(getattr(d, "style", None), "alt", None)
        if not label:
            label = getattr(d, "alt", None)  # custom displayables
        if label:
            label = _vnf_substitute(_vnf_text(label)).strip()
            source = "alt" if label else "unlabelled"
    infer = getattr(vnf_player, "infer_control_labels", False) is True
    if not label and infer and not private and action is not None:
        _acts = _vnf_choice_action_parts(action)
        for _a in _vnf_bi_reversed(_acts):
            try:
                _v = getattr(_a, "value", None)
                if _v is None or isinstance(_v, bool):
                    continue
                # Safe unicode conversion: on Py2 a non-ASCII byte
                # string raises in u"".format and str() raises on
                # non-ASCII unicode — decode bytes explicitly.
                if isinstance(_v, bytes):
                    _vu = _v.decode("utf-8", "replace")
                else:
                    _vu = u"{}".format(_v)
                if _vu in (u"True", u"False", u"None"):
                    continue
                _sub = _vnf_substitute(_vu).strip()
                _flat = u" / ".join(
                    _p.strip() for _p in _sub.split("\n") if _p.strip())
                if not _flat:
                    continue
                if " " in _flat or "/" in _flat:
                    label = _flat
                else:
                    label = u"[{}]".format(_flat)
                source = "action_value"
                break
            except Exception:
                continue
    if not label and infer and not private:
        label = _vnf_action_label_hint(action)
        source = "action_hint" if label else "unlabelled"
    if not label and infer and _vnf_is_displayable(d, "ImageButton"):
        idle = _vnf_button_idle_image(d)
        filename = getattr(idle, "filename", None)
        if filename is None:
            filename = getattr(getattr(idle, "child", None), "filename", None)
        if filename:
            label = u"[Image: {}]".format(filename)
            source = "image"
    if provenance is not None:
        provenance["_label_source"] = source
    return label or u""

def _vnf_collect_button_actions(d, result, screen_name, depth=0, include_hidden=False,
                                private=None, observed=None, _ancestors=()):
    """
    Walk a displayable tree and collect (displayable, action, label, screen)
    tuples for every button that has an action.  Used by the shim act
    command to find the actual action object to invoke.
    """
    if d is None or _vnf_bi_id(d) in _ancestors or _vnf_screen_depth_exceeded(depth):
        return
    if private is None:
        observed = _VNF_NATIVE_DICT_TYPE()
        private = _vnf_masked_form((d,), observed)

    if _vnf_is_action_widget(d):
        action = getattr(d, "action", None)
        # Ren'Py 6.x: Button may have clicked= without action=.
        if action is None:
            action = getattr(d, "clicked", None)
        # Canonical label — must match _vnf_walk_screen so the
        # executor finds the button the agent was shown.
        label = _vnf_button_facts(d, action, private, ancestors=_ancestors)[0]

        if action:
            # Store the raw action (list or single) for renpy.run().
            result.append((d, action, label, screen_name))

    # Peer identity uses the same visible tree as the index, including
    # nested controls. Hidden ShowIf branches cannot create phantom peers.
    children = observed.get(_vnf_bi_id(d)) if observed and not include_hidden else None
    if children is None:
        children = _vnf_displayable_children(d, include_hidden=include_hidden)
    for c in children:
        _vnf_collect_button_actions(c, result, screen_name, depth + 1, include_hidden,
                                    private, observed, _ancestors + (_vnf_bi_id(d),))

def _vnf_button_is_selected(widget, selection_atl=None):
    """The engine's selected state, when the game draws it.

    Ren'Py marks a button selected when any part of its action already
    holds its effect: Roadwarden's topic buttons (SetField setup + Jump)
    and its opening (ToggleScreen of its own screen). Neither draws it,
    so neither is reported; a drawn tab or toggle is. `selection_atl`:
    the `on` handler maps of an enclosing ATL transform (see the walker).
    The drawn state is checked, and the at-rest state as well, so a
    marker never depends on where the OS cursor rests.
    """
    try:
        selected, sensitive = _vnf_engine_role_state(widget)
        if not selected:
            return False
        drawn = _vnf_drawn_selected_prefix(widget, sensitive)
        looks = [drawn] if drawn in ("selected_idle_", "selected_insensitive_") else [drawn, "selected_idle_"]
        recipients = _vnf_selection_atl_maps(widget, drawn)
        for state in looks:
            base = state[len("selected_"):] or "idle_"
            if selection_atl and _vnf_atl_draws_selection(selection_atl, state, base):
                return True
            if recipients and _vnf_atl_draws_selection(recipients, state, base):
                return True
            if _vnf_selection_drawn(widget, state):
                return True
        return False
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        # Custom focus widgets need not implement Button's API.
        return False

def _vnf_engine_role_state(widget):
    """(selected, sensitive) exactly as Button.per_interact derives them.

    A button without an action draws role '' and is sensitive only with
    a clicked callback; 7.0-7.5 and 8.0 also reset an insensitive
    button's role to '' (7.6/8.1 added selected_insensitive_). A
    role_parameter overrides both.
    """
    action = getattr(widget, "action", None)
    behavior = getattr(getattr(renpy, "display", None), "behavior", None)
    if action is not None:
        check = getattr(widget, "is_selected", None)
        # SDK 6.99.4 has no Button.is_selected/is_sensitive methods.
        selected = bool(check()) if callable(check) else bool(behavior.is_selected(action))
        sensitive = _vnf_button_is_sensitive(widget, action)
        version = tuple(getattr(renpy, "version_tuple", ()) or ())[:2]
        if not sensitive and ((7, 0) <= version < (7, 6) or version == (8, 0)):
            selected = False
    else:
        selected = False
        sensitive = _vnf_button_is_sensitive(widget, action)
    role = getattr(widget, "role_parameter", None)
    if role is not None:  # Legacy ui.button(role=...).
        selected = isinstance(role, basestring) and role.startswith("selected_")
    return selected, sensitive

def _vnf_drawn_selected_prefix(widget, sensitive=True):
    """The selected_* prefix the engine draws for a selected button.

    The interact callback scrapes before per_interact refreshes
    style.prefix, so that prefix can be one interaction old:
    selection and sensitivity come from the live role state,
    only the hover/idle part from the prefix.
    """
    if not sensitive:
        return "selected_insensitive_"
    prefix = getattr(getattr(widget, "style", None), "prefix", None)
    state = prefix[len("selected_"):] if isinstance(prefix, basestring) and prefix.startswith("selected_") else prefix
    if state not in ("idle_", "hover_", "activate_"):
        state = "idle_"  # Insensitive default of a fresh widget, or unknown.
    return "selected_" + state

def _vnf_atl_handler_maps(displayable):
    """The `on` handler maps (event name -> block) of an ATL transform."""
    maps = _VNF_NATIVE_LIST_TYPE()
    atl = getattr(displayable, "atl", None) if displayable is not None else None
    if atl is None:
        return maps
    stack, seen = [atl], 0
    while stack and seen < 200:
        node = stack.pop()
        seen += 1
        handlers = getattr(node, "handlers", None)
        if _vnf_is_mapping(handlers):
            maps.append(handlers)
            stack.extend(handlers.values())
        statements = getattr(node, "statements", None)
        if _vnf_is_sequence(statements):
            stack.extend(statements)
        for attr in ("block", "blocks", "choices"):
            child = getattr(node, attr, None)
            if _vnf_is_sequence(child):
                stack.extend(c[-1] if _vnf_is_sequence(c) else c for c in child)
            elif child is not None:
                stack.append(child)
    return maps

def _vnf_selection_atl_maps(widget, drawn):
    """`on` handler maps of the transforms a button's role events reach.

    Button.focus/unfocus send them to its child; a Transform passes them
    to its child, and on 7.7/8.2+ a container to its children for the
    events in config.containers_pass_transform_events. A nested button
    has its own role.
    """
    maps = _VNF_NATIVE_LIST_TYPE()
    display = getattr(renpy, "display", None)
    button = getattr(getattr(display, "behavior", None), "Button", None)
    transform = getattr(getattr(display, "transform", None), "Transform", None)
    container = getattr(getattr(display, "layout", None), "Container", None)
    passed = getattr(getattr(renpy, "config", None), "containers_pass_transform_events", None) or ()
    nodes, seen = [getattr(widget, "child", None)], 0
    while nodes and seen < 32:
        node = nodes.pop(0)
        seen += 1
        if node is None or (button is not None and isinstance(node, button)):
            continue
        maps.extend(_vnf_atl_handler_maps(node))
        if transform is not None and isinstance(node, transform):
            nodes.append(getattr(node, "child", None))
        elif container is not None and isinstance(node, container) and drawn[:-1] in passed:
            nodes.extend(getattr(node, "children", None) or ())
    return maps

def _vnf_atl_draws_selection(maps, drawn, base):
    """Whether the drawn and base events run different `on` blocks.

    ATL falls back by stripping prefixes (selected_idle -> idle), so a
    transform that only handles selected_hover looks unselected while
    idle. `on idle, selected_idle:` shares one
    block.
    """
    def block(handlers, event):
        while event:
            if event in handlers:
                found = handlers[event]
                loc = getattr(found, "loc", None)
                return ("loc", loc) if loc is not None else ("id", _vnf_bi_id(found))
            event = event.partition("_")[2]
        return None
    return _vnf_bi_any(block(handlers, drawn[:-1]) != block(handlers, base[:-1]) for handlers in maps)

def _vnf_selection_drawn(widget, drawn="selected_idle_"):
    """Whether the selected look differs from the same state unselected.

    Decided from what the game declared, not from built style values
    (the engine copies displayables per prefix, so built values never
    compare equal): resolve each declared property for the drawn prefix
    and for that prefix without selected_, through the widget's style
    chain and Ren'Py's own prefix tables, and compare the declared raw
    values; a [prefix_] image (also inside a Frame or list) is resolved
    per prefix. ImageButton keeps its state images outside the style.
    Unknown or truncated evidence keeps the engine's answer.
    """
    try:
        base = drawn[len("selected_"):] or "idle_"
        nodes, seen, compared = [widget], 0, False
        while nodes:
            if seen >= 32:
                return True  # Truncated: keep the engine's answer.
            node = nodes.pop(0)
            seen += 1
            states = getattr(node, "state_children", None)
            if _vnf_is_mapping(states) and drawn in states and base in states:
                if _vnf_selection_values_differ(states[drawn], states[base], drawn, base):
                    return True
            style = getattr(node, "style", None)
            if style is not None:
                verdict = _vnf_style_selection_differs(style, drawn, base, node)
                if verdict is None:
                    return True  # Not an engine style: keep the engine's answer.
                if verdict:
                    return True
                compared = True
            nodes.extend(_vnf_displayable_children(node))
        # No engine style anywhere is no evidence either way.
        return not compared
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return True

def _vnf_style_selection_differs(style, drawn, base, node=None):
    """True/False from the declared chain; None when it cannot be read.

    Only properties the node draws count: text properties on Text,
    everything else elsewhere. A composite
    (padding) is compared per slot it sets (N1).
    """
    tables = getattr(getattr(renpy, "styledata", None), "stylesets", None)
    priority = getattr(tables, "prefix_priority", None)
    alts = getattr(tables, "prefix_alts", None)
    full_style = getattr(getattr(renpy, "style", None), "get_full_style", None)
    nonvisual = ("activate_sound", "hover_sound", "sound", "mouse", "focus_mask", "alt",
                 "keyboard_focus", "key_events", "group_alt", "hover_alt")
    readable = _vnf_is_mapping(priority) and _vnf_is_mapping(alts) and callable(full_style)
    if not readable or not _vnf_is_sequence(getattr(style, "properties", None)):
        return None
    sources = _VNF_NATIVE_DICT_TYPE(
        (state, [p for p in priority if state in (alts.get(p) or ())]) for state in (drawn, base))
    cache = getattr(_vnf_runtime, "selection_style_cache", None)
    if cache is None or len(cache) > 512:
        cache = _VNF_NATIVE_DICT_TYPE()
        _vnf_runtime.selection_style_cache = cache
    kinds = cache.get(("kinds",))
    if kinds is None:
        # slot -> declarable names setting it; text-only and position names.
        expansion = getattr(tables, "all_properties", None)
        slots = _VNF_NATIVE_DICT_TYPE()
        if _vnf_is_mapping(expansion):
            for name, targets in expansion.items():
                for slot in targets if _vnf_is_sequence(targets) else ():
                    slots.setdefault(slot, _VNF_NATIVE_SET_TYPE()).add(name)
        properties = getattr(getattr(renpy, "sl2", None), "slproperties", None)
        text_names = _VNF_NATIVE_SET_TYPE(getattr(properties, "text_property_names", None) or ())
        position_names = _VNF_NATIVE_SET_TYPE(getattr(properties, "position_property_names", None) or ())
        kinds = cache[("kinds",)] = (expansion, slots, text_names - position_names, position_names)
    expansion, slots, text_only, position_names = kinds
    text_class = getattr(getattr(getattr(renpy, "text", None), "text", None), "Text", None)
    is_text = text_class is not None and isinstance(node, text_class)
    def drawn_here(prop):
        if not text_only:
            return True  # No property tables: count everything.
        if is_text:
            return prop in text_only or prop in position_names
        return prop not in text_only
    # The style chain in the engine's own lookup order (StyleCore._get).
    chain, current, left = [], style, None
    while current is not None and len(chain) < 64:
        chain.append(current)
        name = getattr(current, "name", None)
        if left is None and isinstance(name, tuple) and len(name) > 1:
            left = full_style(name[:-1])
        parent = getattr(current, "parent", None)
        current = full_style(parent) if parent is not None else None
        if current is None:
            current, left = left, None
    if len(chain) >= 64:
        return None
    def resolve(state, slot):
        names = [name for name in slots.get(slot, (slot,)) if drawn_here(name)] or [slot]
        for link in chain:
            best = None
            for order, values in enumerate(link.properties or ()):
                for prefix in sources[state]:
                    for name in names:
                        key = prefix + name
                        if key in values:
                            # A later dict always wins; prefix priority only
                            # within a dict (engine build_style).
                            rank = (order, priority[prefix])
                            if best is None or rank >= best[0]:
                                best = (rank, name, values[key])
            if best is not None:
                return True, best[1], best[2]
        return False, None, None
    # Only a key under a prefix that applies to one state but not the
    # other, or a [prefix_] image, can make the two looks differ.
    differing = _VNF_NATIVE_SET_TYPE(sources[drawn]) ^ _VNF_NATIVE_SET_TYPE(sources[base])
    prefixes = _vnf_bi_sorted((p for p in priority if p), key=len, reverse=True)
    props = _VNF_NATIVE_SET_TYPE()
    for link in chain:
        # Named styles are the game's shared definitions (default,
        # button...): read each declaration once. The key holds every
        # property dict by identity and size, and the entry keeps them
        # alive, so take/clear/setattr/delattr all miss it.
        declared = tuple(link.properties or ())
        key_id = (_vnf_bi_id(link), drawn, is_text,
                  tuple((_vnf_bi_id(d), len(d)) for d in declared))
        named = getattr(link, "name", None) is not None
        entry = cache.get(key_id) if named else None
        link_props = entry[2] if entry is not None else None
        if link_props is None:
            link_props = _VNF_NATIVE_SET_TYPE()
            for values in declared:
                for key in values:
                    for prefix in prefixes:
                        if key.startswith(prefix):
                            prop, key_prefix = key[len(prefix):], prefix
                            break
                    else:
                        prop, key_prefix = key, ""
                    if prop in nonvisual or not drawn_here(prop):
                        continue
                    if key_prefix in differing or _vnf_prefix_image_name(values[key]) is not None:
                        targets = expansion.get(prop) if _vnf_is_mapping(expansion) else None
                        link_props.update(targets if _vnf_is_sequence(targets) and targets else (prop,))
            if named:
                cache[key_id] = (link, declared, link_props)
        props.update(link_props)
    for slot in props:
        found_drawn, name_drawn, value_drawn = resolve(drawn, slot)
        found_base, name_base, value_base = resolve(base, slot)
        if found_drawn != found_base:
            return True
        if found_drawn and (name_drawn != name_base
                            or _vnf_selection_values_differ(value_drawn, value_base, drawn, base)):
            return True
    return False

def _vnf_selection_values_differ(first, second, drawn, base):
    if _vnf_prefix_image_name(first) is not None or _vnf_prefix_image_name(second) is not None:
        return _vnf_prefix_resolution(first, drawn) != _vnf_prefix_resolution(second, base)
    if first is second:
        return False
    try:
        return not (first == second)
    except Exception:
        return True

def _vnf_prefix_image_name(value):
    """The [prefix_] image name declared by a value, a Frame or a list."""
    for _depth in range(4):
        if isinstance(value, basestring):
            return value if "[prefix_" in value else None
        if _vnf_is_sequence(value):
            names = [n for n in value if isinstance(n, basestring) and "[prefix_" in n]
            return tuple(value) if names else None
        name = getattr(value, "name", None)
        if name is not None and (isinstance(name, basestring) or _vnf_is_sequence(name)):
            value = name
            continue
        inner = getattr(value, "image", None)
        if inner is None:
            inner = getattr(value, "child", None)
        if inner is None:
            return None
        value = inner
    return None

def _vnf_prefix_resolution(value, prefix):
    """Which file a [prefix_] image draws under one prefix."""
    name = _vnf_prefix_image_name(value)
    if name is None:
        return ("value", _vnf_bi_id(value))
    resolve = getattr(getattr(renpy, "easy", None), "dynamic_image", None)
    if not callable(resolve):
        raise ValueError("no prefix search")  # Caller keeps the engine's answer.
    chosen = resolve(list(name) if isinstance(name, tuple) else name, None, prefix=prefix)
    target = getattr(chosen, "filename", None) or getattr(chosen, "name", None)
    return ("image", target if target is not None else _vnf_bi_id(chosen))

def _vnf_atl_reacts_to_selection(displayable):
    """An ATL transform with an `on selected_*` handler animates selection."""
    return _vnf_bi_any(isinstance(name, basestring) and name.startswith("selected_")
                       for handlers in _vnf_atl_handler_maps(displayable) for name in handlers)

_vnf_action_metadata_log_after = _VNF_NATIVE_LIST_TYPE([0.0])

def _vnf_masked_form(roots, observed=None, bounded=False):
    """Check form privacy before inferring labels or describing focus rows.

    Focus entries can have no registered screen or omit the input itself.
    Check both the owners and the widgets, once per batch.
    """
    if _vnf_visual_input_masked():
        return True
    # A long flat list is ordinary for history and inventory. Bound
    # depth instead, like the visible walk, and visit shared nodes once.
    pending, seen = [(root, 0) for root in roots], set()
    try:
        while pending:
            node, depth = pending.pop()
            if node is None or _vnf_bi_id(node) in seen:
                continue
            seen.add(_vnf_bi_id(node))
            # Latency-sensitive click checks can decline a huge form.
            # Publication still examines the whole tree once for labels.
            if _vnf_screen_depth_exceeded(depth) or (bounded and len(seen) > 16384):
                return True
            if ((_vnf_is_displayable(node, "Text") or _vnf_is_displayable(node, "Input"))
                    and getattr(node, "mask", None) is not None):
                return True
            # Unreadable children may conceal a masked field. Keep
            # visible captions, but do not infer sibling descriptions.
            children = _vnf_displayable_children(node)
            if observed is not None:
                # Reuse this exact child sequence in the matching walk.
                # Reading .children twice can run game code twice.
                observed[_vnf_bi_id(node)] = children
            pending.extend((child, depth + 1) for child in children)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return True
    return False

def _vnf_action_descriptions(action, private, focus=False):
    """Keep SDK arguments in the private binding on masked forms."""
    result = []
    for part in _vnf_choice_action_parts(action):
        parts = [_vnf_bi_type(part).__name__]
        if not private:
            if focus:
                func = getattr(part, "func", None)
                args = getattr(part, "args", None)
                if getattr(func, "__name__", "") == "_returns" and args:
                    parts.append(u"value={}".format(args[0]))
            for attr in ("property", "field", "variable", "screen", "value", "label"):
                detail = _vnf_action_metadata_detail(part, attr)
                if detail is not None:
                    parts.append(detail)
        result.append(" ".join(parts))
    return result

def _vnf_describe_screen_buttons(screens):
    # Submit may precede the masked field or live on a sibling screen.
    # Keep the action objects intact for native validation and revisions.
    private = _vnf_bi_any(screen.get("_masked_form") for screen in screens)
    for screen in screens:
        for button in screen["buttons"]:
            action = button.get("_action_obj")
            if private:
                button["_masked_form"] = True
            if action is not None:
                button["action_strs"] = _vnf_action_descriptions(action, private)

def _vnf_action_metadata_detail(action, attribute):
    """Read optional descriptive metadata without discarding sibling UI."""
    try:
        value = getattr(action, attribute, None)
        if value is not None:
            return u"{}={}".format(attribute, value)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        # A persistently broken getter may be visited every frame. One
        # diagnostic per five seconds is enough; never format its value
        # or exception again while reporting the failure.
        now = _vnf_time_monotonic()
        if now >= _vnf_action_metadata_log_after[0]:
            _vnf_action_metadata_log_after[0] = now + 5.0
            _vnf_log(u"Skipping action metadata {}.{} ({})".format(
                _vnf_bi_type(action).__name__, attribute, _vnf_bi_type(exc).__name__))
    return None

# =========================================================================
# Layout-neighbour names
# =========================================================================
#
# A control without a name of its own (no text inside it, no author alt
# or tooltip) takes the name a player reads next to it, judged from the
# widget tree alone:
#
#   1. Walk up from the control. At each container, sort the children into
#      items: a label (short text and no control), an unnamed control
#      still looking for a name, a labelled group (text together with
#      controls, a paragraph, or a control already settled further down)
#      and decoration (images, named buttons, text with a digit, which
#      reads out a value and changes with it). Decoration is skipped.
#   2. A control alone with decoration moves up a level, never above the
#      walked screen. Otherwise it is decided at this container:
#      - Only boxes (hbox/vbox) and grids have a reading order; fixed and
#        other positional containers name nothing. A grid is read along
#        the control's row, or along its column when the row holds no
#        label.
#      - One unnamed control: a label directly before it names it, unless
#        a label also follows it (both sides: which one is unclear). A
#        control that already has a name sits between, not a label.
#      - Several unnamed controls: each must have its own label directly
#        before it (label, control, label, control...), else none is named.
#   3. Anything else is ambiguous and the control stays unnamed.
#
# Only bars and drags are named this way. Buttons never are: the text
# beside an icon is as often a heading (a panel's title over its close
# button) as the icon's name, and a wrong name is worse than none. An
# adapter names a game's icons.
#
# A label is one line of at most 60 characters without digits; of a label
# item's texts the one nearest the control is used. A name that two
# controls of the screen would share, or that another control already
# shows, names neither. The name is chosen once here and carried on the
# row: display, act and adjust all read that same label. Examples: hbox(text "Music",
# bar) and vbox(text "Music", bar) name the bar "Music"; a two-column
# grid of text/bar pairs names every bar; vbox(text "Skills", bar, bar)
# names neither bar; fixed(text "HP", bar) names nothing.

def _vnf_layout_text_kind(text):
    """'label', 'number' (a value readout, ignored) or 'prose'."""
    import re as _layout_re
    value = _vnf_text(text).strip()
    if not value or _layout_re.search(u"\\d", value, _layout_re.U):
        return "number"
    if u"\n" in value or len(value) > 60:
        return "prose"
    return "label"

def _vnf_layout_order(widget):
    """('box',), ('grid', cols, rows, transpose) or None (no reading order)."""
    layout = getattr(getattr(renpy, "display", None), "layout", None)
    grid, box = getattr(layout, "Grid", None), getattr(layout, "MultiBox", None)
    if isinstance(grid, _vnf_bi_type) and isinstance(widget, grid):
        fields = _vnf_binding_instance_dict(widget) or {}
        cols, rows = fields.get("cols"), fields.get("rows")
        if (_vnf_bi_type(cols) is _vnf_bi_type(0) and _vnf_bi_type(rows) is _vnf_bi_type(0)
                and cols > 0 and rows > 0):
            return ("grid", cols, rows, fields.get("transpose") is True)
        return None
    if isinstance(box, _vnf_bi_type) and isinstance(widget, box):
        fields = _vnf_binding_instance_dict(widget) or {}
        # MultiBox.render reads the style's box_layout before its own.
        mode = getattr(getattr(widget, "style", None), "box_layout", None) or fields.get("default_layout")
        if mode in ("horizontal", "vertical"):
            return ("box",)
    return None

def _vnf_layout_names(root, texts, controls):
    """Names for unnamed controls by the layout rule above.

    ``texts``: (path, text) pairs; ``controls``: (path, unnamed) pairs,
    paths being child-index tuples from ``root``. Returns {control
    index: name} for the unnamed controls the rule names.
    """
    entries = {}
    def add(path, entry):
        for size in range(len(path)):
            entries.setdefault(path[:size], []).append(entry)
    for path, text in texts:
        kind = _vnf_layout_text_kind(text)
        if kind != "number":
            add(tuple(path), (kind, tuple(path), _vnf_text(text).strip()))
    paths = []
    for index, (path, unnamed) in enumerate(controls):
        paths.append(tuple(path))
        add(tuple(path), ("unnamed" if unnamed else "control", tuple(path), index))
    widgets = {(): root}
    def widget_at(prefix):
        if prefix not in widgets:
            parent = widget_at(prefix[:-1])
            children = _vnf_displayable_children(parent) if parent is not None else ()
            widgets[prefix] = children[prefix[-1]] if prefix[-1] < len(children) else None
        return widgets[prefix]
    memo = {}
    def items(prefix):
        # {child index: ("U", control) | ("T", [labels]) | ("C", None)
        # named controls | ("G", None)}; decoration is left out.
        if prefix not in memo:
            groups = {}
            for entry in entries.get(prefix, ()):
                groups.setdefault(entry[1][len(prefix)], []).append(entry)
            found = {}
            for child, group in groups.items():
                kinds = set(entry[0] for entry in group)
                climbing = [entry[2] for entry in group
                            if entry[0] == "unnamed" and reaches(entry[2], prefix)]
                if climbing:
                    found[child] = ("U", climbing[0])
                elif kinds == set(["label"]):
                    found[child] = ("T", [entry[2] for entry in group])
                elif kinds == set(["control"]):
                    # Named controls only: no group of their own (a bar
                    # beside its Test button still reaches its label),
                    # but in a line a label before one is its own.
                    found[child] = ("C", None)
                elif kinds & set(["label", "prose", "unnamed"]):
                    found[child] = ("G", None)
            memo[prefix] = found
        return memo[prefix]
    def alone(index, prefix):
        own = paths[index][len(prefix)]
        found = items(prefix)
        return _vnf_bi_all(child == own or found[child][0] == "C" for child in found)
    def reaches(index, prefix):
        path = paths[index]
        for size in range(len(path) - 1, len(prefix), -1):
            if not alone(index, path[:size]):
                return False
        return True
    def name_at(index, prefix):
        found = items(prefix)
        own = paths[index][len(prefix)]
        order = _vnf_layout_order(widget_at(prefix))
        if order is None or found.get(own, (None,))[0] != "U":
            return None
        line = _vnf_bi_sorted(found)
        if order[0] == "grid":
            cols, rows, transpose = order[1:]
            def cell(child):
                return (child % rows, child // rows) if transpose else (child // cols, child % cols)
            line = _vnf_bi_sorted((c for c in found if cell(c)[0] == cell(own)[0]),
                                  key=lambda c: cell(c)[1])
            if not _vnf_bi_any(found[c][0] == "T" for c in line):
                line = _vnf_bi_sorted((c for c in found if cell(c)[1] == cell(own)[1]),
                                      key=lambda c: cell(c)[0])
        sequence = [found[child] for child in line]
        def label_before(position):
            if position > 0 and sequence[position - 1][0] == "T":
                return sequence[position - 1][1][-1]
            return None
        position = line.index(own)
        unnamed = [k for k, item in enumerate(sequence) if item[0] == "U"]
        if len(unnamed) == 1:
            after = position + 1 < len(sequence) and sequence[position + 1][0] == "T"
            return None if after else label_before(position)
        if _vnf_bi_all(label_before(k) for k in unnamed):
            return label_before(position)
        return None
    result = {}
    for index, (path, unnamed) in enumerate(controls):
        if not unnamed:
            continue
        for size in range(len(paths[index]) - 1, -1, -1):
            if not alone(index, paths[index][:size]):
                name = name_at(index, paths[index][:size])
                if name:
                    result[index] = name
                break
    return result

def _vnf_apply_layout_names(root, data):
    """Name a walked screen's bars and drags that lack a name."""
    texts = data.get("texts") or []
    text_paths = data.get("_text_paths") or []
    pairs = [(tuple(text_paths[i]), texts[i]) for i in range(_vnf_bi_min(len(texts), len(text_paths)))]
    controls, owners = [], []
    for row in data.get("_input_controls") or ():
        if row.get("kind") not in ("bar", "drag"):
            continue  # A key binding is not drawn anywhere.
        path = tuple(row["_path"])
        unnamed = bool(row.get("_unnamed")) and row.get("destination") != "scroll"
        if unnamed and row["kind"] == "bar" and row.get("description"):
            # The author's alt names the bar.
            row["label"] = row.pop("description")
            unnamed = False
        if unnamed and row["kind"] == "drag":
            inside = [text for text_path, text in pairs if text_path[:len(path)] == path
                      and len(text_path) > len(path) and _vnf_layout_text_kind(text) == "label"]
            if inside:
                row["label"], unnamed = _vnf_text(inside[0]).strip(), False
        controls.append((path, unnamed))
        owners.append(row)
    for button in data.get("buttons") or ():
        if button.get("_path") is not None:
            # Buttons are never named from their neighbours: text beside
            # an icon is as often a heading as its name. They still sit
            # between a label and a bar. Adapters name icons per game.
            controls.append((tuple(button["_path"]), False))
            owners.append(button)
    if not _vnf_bi_any(unnamed for path, unnamed in controls):
        return
    names = _vnf_layout_names(root, pairs, controls)
    taken = set(_vnf_text(owners[index].get("label") or u"").strip().lower()
                for index, (path, unnamed) in enumerate(controls) if not unnamed)
    counts = {}
    for name in names.values():
        counts[name.lower()] = counts.get(name.lower(), 0) + 1
    for index, name in names.items():
        if counts[name.lower()] == 1 and name.lower() not in taken:
            # Shared names would make act and adjust ambiguous.
            owners[index]["label"] = name

def _vnf_transform_hides_text(node):
    """Read native opacity without evaluating an animation or a custom matrix."""
    try:
        state = getattr(node, "state", None)
        alpha = getattr(state, "alpha", None)
        numbers = (_vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0))
        if _vnf_bi_type(alpha) in numbers and alpha <= 0:
            return True
        matrix = getattr(state, "matrixcolor", None)
        if matrix is not None and _vnf_bi_type(matrix) is getattr(renpy.store, "OpacityMatrix", None):
            opacity = matrix.value
            return _vnf_bi_type(opacity) in numbers and opacity == 0
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass  # Unknown opacity is not evidence that the text is hidden.
    return False

def _vnf_walk_screen(d, data, depth=0, _section_depth=None, _current_section=0, _path=(),
                     _group_description=None, _observed=None, _hidden_text=False, _ancestors=()):
    """
    Recursively walk a displayable tree to extract text and return-actions.
    Useful for custom dialogue boxes used in games like Roadwarden.

    `data` dict keys:
        texts            — all scraped text strings
        _text_sections   — parallel int list: section index per text
        _text_paths      — parallel tuple list: child-index path per text
        _text_ids        — parallel list: identity of the Text widget per text
        choices          — labels of buttons whose action is Return (resolve call_screen)
        value_map        — {1-based index: return value} for Return buttons
        buttons          — ALL buttons: [{"label": str, "actions": [str, ...]}]
                           Populated regardless of action type so the LLM knows
                           every clickable element on screen (SetField, Jump, etc.)
                           Each button gets _section: int and _path: tuple.

    Section tracking (optional):
        _section_depth   — tree depth at which children become section boundaries
        _current_section — inherited section index for all descendants
        _path            — tuple of child indices from root to current node
    """
    if d is None or _vnf_bi_id(d) in _ancestors or _vnf_screen_depth_exceeded(depth):
        return
    if depth == 0 and "_masked_form" not in data:
        # A description can read a field that follows its button.
        _observed = _VNF_NATIVE_DICT_TYPE()
        data["_masked_form"] = _vnf_masked_form((d,), _observed)
    if not data.get("_masked_form"):
        _group_description = _vnf_author_group(d) or _group_description
    if data.get("_discover_inputs"):
        _first_input = len(data.get("_input_controls", ()))
        _vnf_discover_input_widget(d, data, _path)
        for row in data.get("_input_controls", ())[_first_input:]:
            if not data.get("_masked_form"):
                row.update(_vnf_author_text(d, getattr(d, "action", None), row.get("label", "")))
            if _group_description:
                row["group_description"] = _group_description
    # Always use __class__.__name__; __name__ is for functions/modules,
    # not displayable instances.
    cls_name = d.__class__.__name__

    # Ensure the "buttons" and section/path buckets exist
    # (callers created before this change may omit them).
    if "buttons" not in data:
        data["buttons"] = []
    if "_text_sections" not in data:
        data["_text_sections"] = []
    if "_text_paths" not in data:
        data["_text_paths"] = []
    if "_text_ids" not in data:
        data["_text_ids"] = []

    if vnf_player.debug and depth < 4:
        _dbg = u"[LLM Scraper] {}{}".format("  " * depth, cls_name)
        print(_dbg)

    # 1. Text Capture: Collect displayable strings for context
    is_text = _vnf_is_displayable(d, "Text")
    is_input = _vnf_is_displayable(d, "Input")
    masked = (is_text or is_input) and getattr(d, "mask", None) is not None
    if masked:
        data["_masked_form"] = True
    if is_text and not is_input and not masked and not _hidden_text:
        try:
            txt_list = getattr(d, "text", None)
            _raw_text = txt_list is None
            if _raw_text:
                txt_list = getattr(d, "text_parameter", None)
            if isinstance(txt_list, (str, _vnf_bi_type(u""), bytes)):
                txt_list = [txt_list]
            if not txt_list:
                txt_list = []
            # Ren'Py's .text contains strings and inline Displayables.
            # A literal '<' is text, not evidence of an object repr.
            _parts = []
            for t in txt_list:
                try:
                    if isinstance(t, (str, _vnf_bi_type(u""), bytes)):
                        _parts.append(_vnf_text(t))
                except Exception:
                    pass
            s = u"".join(_parts)
            if not _raw_text and txt_list and getattr(d, "start", None) is not None:
                # Text.start controls fast/slow text; Text.end hides the
                # remaining layout only if the FIRST part has a tail.
                # Otherwise Text.update appends later parts visibly.
                _first, _end = txt_list[0], getattr(d, "end", None)
                if isinstance(_first, (str, _vnf_bi_type(u""), bytes)) and _first[_end:]:
                    s = _vnf_text(_first[:_end])
            # Extract inline image tags before stripping (e.g.
            # {image=cointest} on choice buttons).
            import re as _re_text
            _inline_imgs = _re_text.findall(r'\{image=([^}]+)\}', s)
            if _inline_imgs:
                data.setdefault("_inline_image_tags", []).extend(_inline_imgs)
            # Text.text already contains the engine's substitutions.
            # A second pass would reinterpret escaped literal brackets or
            # inserted values using the current global store. Only a raw
            # text_parameter fallback still needs substitution.
            clean_s = _vnf_plain_text(
                _vnf_substitute(s) if _raw_text else s, allow=set(),
                safe=bool(getattr(d, "safe", False)),
                tokens=_vnf_rendered_text_tokens(d)).strip()
            if clean_s:
                data["texts"].append(clean_s)
                data["_text_sections"].append(_current_section)
                data["_text_paths"].append(_path)
                data["_text_ids"].append(_vnf_bi_id(d))
                if vnf_player.debug:
                    print(u"[LLM Scraper]   text: {!r}  sec={} path={}".format(
                        clean_s[:80], _current_section, _path))
        except Exception:
            pass

    # 2. Button / Hotspot Capture: Identify interaction points
    elif _vnf_is_action_widget(d):
        action = getattr(d, "action", None)
        # Ren'Py 6.x: Button may have clicked= without action=.
        if action is None:
            action = getattr(d, "clicked", None)

        # Canonical label extraction (shared with the act executor's
        # _vnf_collect_button_actions so matching agrees): rendered
        # text → alt → synthesized action value → hint → image.
        # Reuse the subtree walk so inline image tags stay available.
        btn_data = _vnf_button_subtree(d, depth, data.get("_discover_inputs", False),
                                       data.setdefault("_viewport_adjustments", []),
                                       data.get("_masked_form", False), _observed, _ancestors)
        if btn_data.get("_other_interactive"):
            data["_other_interactive"] = True
        for row in btn_data.get("_input_controls", []):
            row["_path"] = _path + row["_path"]
            data.setdefault("_input_controls", []).append(row)
        # A viewport inside this button may own a bar walked earlier
        # outside it (otherwise one nested order stayed
        # "unknown"). Same marking as _vnf_discover_input_widget.
        for row in data.get("_input_controls", ()):
            if (row.get("_adjustment_id") is not None
                    and row["_adjustment_id"] in data["_viewport_adjustments"]):
                row["destination"] = "scroll"
                row["label"] = "Scroll bar"
        if btn_data.get("_has_input_widget"):
            data["_has_input_widget"] = True
            data.setdefault("_input_widgets", []).extend(
                (_path + path, widget)
                for path, widget in btn_data.get("_input_widgets", []))
        if btn_data.get("_masked_form"):
            data["_masked_form"] = True
        label_provenance = {}
        label = _vnf_button_label(d, action, cls_name, depth,
                                  subtree=btn_data, provenance=label_provenance,
                                  private=data.get("_masked_form", False))

        # Skip disabled / insensitive buttons — they are visible
        # but not interactive, so the agent should not see them as
        # clickable.  Use the widget's own is_sensitive() first
        # (checks explicit .sensitive attr), fall back to action check.
        _sensitive = _vnf_button_is_sensitive(d, action)
        _btn_disabled = not _sensitive
        if _btn_disabled and vnf_player.debug:
            print(u"[LLM Scraper]   insensitive button: {!r}".format(
                label if label else cls_name))

        action_names = []
        is_return = False
        _choice_index = None
        _return_seen = False

        if action:
            for fact in _vnf_choice_action_facts(action):
                a = fact["part"]
                action_names.append(a.__class__.__name__)
                if _return_seen:
                    # The engine runs every action in the list; list the
                    # later ones too. The first return names the choice;
                    # the engine returns the last return's value.
                    if fact["kind"] == "returning" and _choice_index is not None:
                        data["value_map"][_choice_index] = fact["value"]
                    continue
                # Detect Return actions that resolve a call_screen: the
                # canonical classifier (exact SDK Return/ChoiceReturn or
                # ui.returns), never a class name or str() substring.
                # Skip for disabled buttons — disabled choices are
                # tracked separately via menu context.
                if fact["kind"] == "returning":
                    if _btn_disabled:
                        # DISABLED-INTERACTION CONTRACT (2026-08-18):
                        # never actable, STILL LISTED. The old early
                        # `return` dropped the widget from the scrape
                        # entirely, so the augmenter's disabled entry
                        # looked un-rendered and the stale-drop ate
                        # it — Echoes' greyed one-shots were ABSENT
                        # for agents. Skip only the actable choice /
                        # value_map registration; fall through so the
                        # button record below keeps the widget
                        # visible with is_disabled True.
                        _return_seen = True
                        continue
                    _return_seen = is_return = True
                    idx = len(data["choices"]) + 1
                    _choice_index = idx
                    data["choices"].append(label or u"[Option {}]".format(idx))
                    data["value_map"][idx] = fact["value"]
                    if vnf_player.debug:
                        print(u"[LLM Scraper]   choice #{}: {!r}".format(idx, data["choices"][-1]))

        # Always record every labelled button so the LLM knows what
        # is on screen — even non-Return buttons like SetField,
        # SetVariable, Jump, Start, ShowMenu, etc.
        if label or action_names:
            _is_selected = _vnf_button_is_selected(
                d, selection_atl=data.get("_selection_atl_ids", {}).get(_vnf_bi_id(d)))

            # Add to buttons list unconditionally
            btn_info = {
                "label": label or "[unlabelled]",
                "_label_source": label_provenance["_label_source"],
                "actions": action_names or ["none"],
                "is_return": is_return,
                "is_disabled": _btn_disabled,
                "action_strs": [],
                "is_selected": _is_selected,
                "_displayable": d,
                "_action_obj": action,
                "_section": _current_section,
                "_path": _path,
            }
            if _choice_index is not None:
                btn_info["_choice_index"] = _choice_index
            if not data.get("_masked_form"):
                btn_info.update(_vnf_author_text(d, action, label))
            if _group_description:
                btn_info["group_description"] = _group_description
            # Check for inline images: both Image displayable
            # children and {image=...} text tags (e.g. dice icon
            # next to choice text in Roadwarden).
            _found_images = []
            def _check_images(w, _d=0):
                if w is None or _d > 8:
                    return
                _cn = w.__class__.__name__
                if "Image" in _cn and "Button" not in _cn:
                    _fn = getattr(w, "filename", None)
                    _found_images.append(_fn or "unknown")
                    return
                # Check for {image=...} text tags in Text displayables.
                if ("Text" in _cn and getattr(w, "mask", None) is None
                        and not _vnf_is_displayable(w, "Input")):
                    _raw = getattr(w, "text", None)
                    if _raw:
                        try:
                            _joined = "".join(_vnf_text(x) for x in _raw)
                            import re as _re_mod
                            for _m in _re_mod.finditer(r'\{image=([^}]+)\}', _joined):
                                _found_images.append(_m.group(1))
                            for _m in _re_mod.finditer(r'\{img=([^}]+)\}', _joined):
                                _found_images.append(_m.group(1))
                        except Exception:
                            pass
                for _ch in _vnf_displayable_children(w):
                    _check_images(_ch, _d + 1)
            _check_images(d)
            # Also check inline image tags found during Text
            # processing of button children.
            _inline = btn_data.get("_inline_image_tags", [])
            if _inline:
                _found_images.extend(_inline)
            if _found_images:
                btn_info["has_image"] = True
                btn_info["_image_tags"] = _found_images
            # Attach image path for ImageButtons so transforms
            # can use filenames (e.g. arrow direction).
            if _vnf_is_displayable(d, "ImageButton"):
                _idle_img = _vnf_button_idle_image(d)
                if _idle_img is not None:
                    _img_fn = getattr(_idle_img, "filename", None)
                    if _img_fn is None:
                        _img_inner = getattr(_idle_img, "child", None)
                        if _img_inner is not None:
                            _img_fn = getattr(
                                _img_inner, "filename", None)
                    if _img_fn is not None:
                        btn_info["_image"] = _img_fn
                        btn_info["has_image"] = True
            data["buttons"].append(btn_info)
            if vnf_player.debug:
                print(u"[LLM Scraper]   button: {!r}  actions={}".format(
                    btn_info["label"][:60], action_names))

        # A button inside this one ("Use" on an inventory row) is a control
        # of its own: the engine offers it the click first.
        for inner in btn_data["buttons"]:
            inner.update(_path=_path + inner["_path"], _section=_current_section)
            if _group_description:
                inner.setdefault("group_description", _group_description)
            if inner.get("_choice_index") is not None:
                _inner_index = inner["_choice_index"]
                inner["_choice_index"] = len(data["choices"]) + 1
                data["choices"].append(btn_data["choices"][_inner_index - 1])
                data["value_map"][inner["_choice_index"]] = btn_data["value_map"][_inner_index]
            data["buttons"].append(inner)

    # 2b. Input Widget Detection
    # Custom screens may use an Input widget directly (via `call screen`)
    # instead of `renpy.input()`.  Flag it so the scraper can create a
    # synthetic input_request.
    elif is_input:
        data["_has_input_widget"] = True
        data.setdefault("_input_widget", d)
        data.setdefault("_input_widgets", []).append((_path, d))

    # 3. Recursive container walking
    if not _vnf_is_action_widget(d):
        # An `at` transform wraps its button: tell the buttons below that
        # it animates selection (`on selected_idle`), which no style shows.
        # An ATL transform sees only its direct child's state events, so
        # mark just the buttons it wraps directly.
        _children = _observed.get(_vnf_bi_id(d)) if _observed else None
        if _children is None:
            _children = _vnf_displayable_children(d)
        if getattr(d, "atl", None) is not None and _vnf_atl_reacts_to_selection(d):
            _marked = data.setdefault("_selection_atl_ids", _VNF_NATIVE_DICT_TYPE())
            _names = _vnf_atl_handler_maps(d)
            for c in _children:
                if _vnf_is_action_widget(c):
                    _marked[_vnf_bi_id(c)] = _names
        # Transform alpha affects pixels, not event routing. Suppress only
        # narrative text, never controls or their labels. Read the current
        # state on each walk, including when a fade reuses the same tree.
        if (not _hidden_text and not data.get("_button_caption")
                and _vnf_is_displayable(d, "Transform")):
            _hidden_text = _vnf_transform_hides_text(d)
        for _ci, c in enumerate(_children):
            _section = (_ci if _section_depth is not None and depth == _section_depth
                        else _current_section)
            _vnf_walk_screen(c, data, depth + 1,
                             _section_depth, _section, _path + (_ci,), _group_description, _observed,
                             _hidden_text, _ancestors + (_vnf_bi_id(d),))
    if depth == 0:
        if not data.pop("_defer_descriptions", False):
            _vnf_describe_screen_buttons((data,))
        try:
            _vnf_apply_layout_names(d, data)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            # Optional names; the controls stay as observed. Said once,
            # or a naming bug would only show as unnamed controls.
            if not getattr(_vnf_runtime, "layout_names_failed", False):
                _vnf_runtime.layout_names_failed = True
                try:
                    _vnf_log(u"Layout names skipped: {}".format(_vnf_bi_type(exc).__name__))
                except Exception:
                    pass  # Logging must not cost the screen either.

