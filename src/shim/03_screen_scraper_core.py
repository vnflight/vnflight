# -*- coding: utf-8 -*-
# =========================================================================
# Periodic-callback based action polling
# =========================================================================
#
# Instead of adding a custom displayable via renpy.ui.add() (which has
# timing issues — the displayable may not be part of the interaction's
# tree), we poll the bridge from config.periodic_callbacks.  This fires
# ~20 times/sec during ANY interaction, reliably.
#
# When a pending action is found we call renpy.end_interaction(value)
# which immediately resolves the current interaction with that value.
#
# State is managed via these module-level variables:

# =========================================================================
# Screen Scraper Helper
# =========================================================================

# Unicode smart-quote → ASCII mappings for fuzzy label matching.
_VNF_QUOTE_MAP = {
    0x2018: u"'",   # '
    0x2019: u"'",   # '
    0x201A: u"'",   # ‚
    0x201C: u'"',   # "
    0x201D: u'"',   # "
    0x201E: u'"',   # „
    0x00AB: u'"',   # «
    0x00BB: u'"',   # »
    0x2013: u"-",   # –
    0x2014: u"-",   # —
}

def _vnf_normalize_quotes(s):
    """Replace Unicode smart quotes/dashes with ASCII equivalents
    and collapse whitespace (newlines, tabs, multiple spaces) to
    single spaces so multi-line button labels match."""
    if _vnf_bi_type(s) is _vnf_bi_type(b""):
        s = _vnf_text(s)
    for cp, repl in _VNF_QUOTE_MAP.items():
        c = unichr(cp) if str is bytes else _vnf_bi_chr(cp)
        if c in s:
            s = s.replace(c, repl)
    # Collapse any whitespace run (including \n, \t) to single space.
    return " ".join(s.split())

def _vnf_substitute(s):
    """Resolve Ren'Py [variable] references in *s* using renpy.store.

    Returns the resolved string.  On error (missing variable, etc.)
    returns the original string unchanged so scraping never breaks."""
    if "[" not in s:
        return s
    try:
        # Not forced: with config.new_substitutions = False the engine
        # draws "[var]" literally, and so must we.
        resolved, _ = renpy.substitutions.substitute(s, force=False,
                                                     translate=False)
        return resolved
    except Exception:
        return s

def _vnf_is_displayable(d, kind):
    """SDK inheritance, never a game class's spelling, selects a widget."""
    if kind == "Text":
        module = getattr(getattr(renpy, "text", None), "text", None)
    elif kind == "Window":
        module = getattr(renpy.display, "layout", None)
    elif kind == "Transform":
        module = getattr(renpy.display, "transform", getattr(renpy.display, "motion", None))
    else:
        module = getattr(renpy.display, "behavior", None)
    native = getattr(module, kind, None)
    return native is not None and isinstance(d, native)

def _vnf_displayable_children(d, include_hidden=False):
    """One child sequence, respecting the engine's ShowIf event gate."""
    if d is None:
        return ()
    if (not include_hidden and d.__class__.__name__ == "ShowIf"
            and not getattr(d, "condition", False)):
        # show_child may remain true during a hide animation, but Ren'Py
        # already excludes this subtree from events and focus.
        return ()
    if _vnf_is_sequence(d):
        return d
    transition_type = getattr(getattr(getattr(renpy, "display", None), "transition", None), "Transition", None)
    if transition_type is not None and isinstance(d, transition_type):
        # Transition.event delegates to new_widget, including timer events.
        # old_widget is only a visual snapshot, never an actionable subtree.
        child = getattr(d, "new_widget", None)
        return (child,) if child is not None else ()
    if _vnf_is_displayable(d, "Window"):
        # Window.render records the child it drew (current_child), including
        # a style.child replacement or ImageButton's selected state; its
        # .children can still hold concealed source widgets. That cache is
        # refreshed only on render, so a widget not drawn since its child
        # changed (an off-screen vpgrid cell reused with new content) keeps
        # the old child. Trust it only while it still equals what
        # get_child() would return now; never call game get_child hooks.
        style = getattr(d, "style", None)
        current = getattr(d, "current_child", None)
        if _vnf_is_displayable(d, "ImageButton"):
            raw = (getattr(style, "child", None) or
                   getattr(d, "state_children", {}).get(getattr(style, "prefix", None)))
            drawn = getattr(d, "imagebutton_child", None)
            if drawn is not None and getattr(d, "imagebutton_raw_child", None) is raw:
                child = current if current is drawn else drawn
            else:
                # 6.99 has no rendered-child cache; a changed state is
                # duplicated only on the next render. Read the raw child.
                child = raw
        else:
            expected = getattr(style, "child", None) or getattr(d, "child", None)
            child = current if current is not None and current is expected else expected
        return (child,) if child is not None else ()
    children = getattr(d, "children", None)
    if children:
        return children
    child = getattr(d, "child", None)
    return (child,) if child is not None else ()

def _vnf_displayable_source_location(d):
    """SL assigns a composite's declaration location to its native main."""
    location = getattr(d, "_location", None)
    if location is not None:
        return location
    main = getattr(d, "_main", None)
    parts = getattr(d, "_composite_parts", ())
    if (main is None or main is d or not _vnf_is_sequence(parts)
            or not _vnf_bi_any(part is main for part in parts)
            or not _vnf_bi_any(child is main for child in _vnf_displayable_children(d))):
        return None
    location = getattr(main, "_location", None)
    return (_vnf_bi_type(d), _vnf_bi_type(main), location) if location is not None else None

def _vnf_capture_sdk_action_types():
    """Init follows common SDK definitions; later game aliases add no trust."""
    result = _VNF_NATIVE_DICT_TYPE()
    for namespace, names in (
            (getattr(renpy, "store", None), ("Function", "Return", "Jump", "Call",
                "Show", "ShowMenu", "Hide", "SetField", "SetVariable", "SetDict",
                "SetScreenVariable", "SetLocalVariable", "NullAction", "Play", "Stop", "Queue",
                "CaptureFocus", "ToggleFocus", "Confirm", "Start", "FileLoad", "OpenURL", "Rollback", "Skip",
                "ToggleField", "ToggleVariable", "ToggleDict", "ToggleScreenVariable",
                "ToggleLocalVariable", "_m1__errorhandling__ErrorQuit")),
            (getattr(renpy, "ui", None), ("ChoiceReturn", "ChoiceJump"))):
        for name in names:
            cls = getattr(namespace, name, None)
            if isinstance(cls, _vnf_bi_type):
                result[(False, _vnf_bi_id(cls))] = (cls, name)
    # Keep the exact SDK/native classes captured at init. A game's alias or
    # subclass does not acquire a contract merely by sharing a class name.
    import functools as binding_functools
    import sys as binding_sys
    result[(False, _vnf_bi_id(binding_functools.partial))] = (binding_functools.partial, "Partial")
    curry = binding_sys.modules.get("renpy.curry")
    for name in ("Partial", "Curry"):
        cls = getattr(curry, name, None)
        if isinstance(cls, _vnf_bi_type):
            result[(False, _vnf_bi_id(cls))] = (cls, name)
    result[("ui_returns",)] = getattr(getattr(renpy, "ui", None), "_returns", None)
    # Exact SDK display and audio actions a timer may fire without ending
    # anything: a popup, a screen toggle, a transition, a mixer setting
    # (ShowTransient returns a Show). Timers only; buttons keep their facts.
    result[("timer_display",)] = _VNF_NATIVE_LIST_TYPE(
        cls for cls in (getattr(getattr(renpy, "store", None), name, None) for name in (
            "Notify", "ToggleScreen", "With", "SetMixer", "SetMute", "ToggleMute", "PauseAudio"))
        if isinstance(cls, _vnf_bi_type))
    # Exact SDK actions that name a picture button and need no binding
    # contract of their own (_vnf_standard_action_name).
    result[("naming",)] = _VNF_NATIVE_LIST_TYPE(
        (cls, name) for cls, name in (
            (getattr(getattr(renpy, "store", None), name, None), name)
            for name in ("Quit", "HideInterface"))
        if isinstance(cls, _vnf_bi_type))
    # Curried control flow a timer can end a decision with (ui.jumps,
    # renpy.jump/renpy.call in Function or renpy.partial).
    result[("control_flow",)] = _VNF_NATIVE_LIST_TYPE(
        (function, kind) for function, kind in (
            (getattr(getattr(renpy, "ui", None), "_jumps", None), "jump"),
            (getattr(getattr(renpy, "exports", None), "jump", None), "jump"),
            (getattr(getattr(renpy, "exports", None), "call", None), "call"))
        if function is not None)
    for namespace in (getattr(renpy, "python", None), getattr(renpy, "revertable", None)):
        for name, kind in (("RevertableList", "list"), ("RevertableDict", "dict")):
            cls = getattr(namespace, name, None)
            if isinstance(cls, _vnf_bi_type):
                result[(True, _vnf_bi_id(cls))] = (cls, kind)
    equality = getattr(getattr(renpy, "store", None), "DictEquality", None)
    if isinstance(equality, _vnf_bi_type):
        # Python 2's native type descriptor requires bytes even under
        # unicode_literals; type.__name__ has the native name type on both.
        result[("dict_equality",)] = _vnf_bi_type.__getattribute__(equality, _vnf_bi_type(_vnf_bi_type.__name__)("__dict__")).get("__eq__")
    return result

def _vnf_capture_sdk_recovery_functions():
    """Trust only these exact SDK entry points captured before game init."""
    result = _VNF_NATIVE_DICT_TYPE()
    error = getattr(getattr(renpy, "display", None), "error", None)
    for namespace, name in ((error, "rollback_action"),
                            (getattr(renpy, "exports", None), "utter_restart")):
        function = getattr(namespace, name, None)
        if _vnf_bi_type(function) is _vnf_types.FunctionType:
            code = getattr(function, "__code__", getattr(function, "func_code", None))
            result[_vnf_bi_id(function)] = (function, code)
    return result

_vnf_runtime.action_binding_types = _vnf_capture_sdk_action_types()

def _vnf_capture_input_types():
    """Capture SDK storage layouts before game init; subclasses add no trust."""
    result = {}
    for namespace, names in (
            (renpy.display.behavior, ("Bar", "Adjustment", "Keymap")),
            (getattr(renpy.display, "dragdrop", None), ("Drag",)),
            (getattr(renpy.display, "viewport", None) or getattr(renpy.display, "layout", None),
                ("Viewport", "VPGrid")),
            (renpy.store, ("VariableInputValue", "FieldInputValue", "DictInputValue",
                "LocalVariableInputValue", "ScreenVariableInputValue",
                "FieldValue", "VariableValue", "ScreenVariableValue",
                "LocalVariableValue", "DictValue", "StaticValue", "AnimatedValue",
                "MixerValue", "_CharacterVolumeValue", "XScrollValue", "YScrollValue"))):
        for name in names:
            cls = getattr(namespace, name, None)
            if isinstance(cls, _vnf_bi_type):
                result[_vnf_bi_id(cls)] = (cls, name)
    return result

_vnf_runtime.input_discovery_types = _vnf_capture_input_types()

def _vnf_input_type(value):
    entry = getattr(_vnf_runtime, "input_discovery_types", {}).get(_vnf_bi_id(_vnf_bi_type(value)))
    return entry[1] if entry is not None and entry[0] is _vnf_bi_type(value) else None

def _vnf_input_scalar(value):
    # Exact types only: no game conversion, property, equality or repr hooks.
    if _vnf_bi_any(_vnf_bi_type(value) is cls for cls in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__))):
        return _vnf_text(value)[:160]
    if _vnf_bi_any(_vnf_bi_type(value) is cls for cls in (_vnf_bi_type(0), _vnf_bi_type(2 ** 80), _vnf_bi_type(0.0))):
        return value if -1e300 < value < 1e300 else None
    if _vnf_bi_type(value) is _vnf_bi_type(True):
        return value
    return None

def _vnf_discover_input_widget(widget, data, path):
    """Observe rendered SDK storage only. Never ask a provider for a value."""
    def _vnf_mark_scroll_bar(row):
        row["destination"] = "scroll"
        row["label"] = "Scroll bar"

    kind = _vnf_input_type(widget)
    if kind in ("Viewport", "VPGrid"):
        # A viewport's own scrollbar drives its adjustment with no value
        # provider, like a numeric status meter; only the shared
        # adjustment tells them apart. Either may be walked first (the
        # Echoes log panel's scrollbar once printed as a "bar value").
        fields = _vnf_binding_instance_dict(widget)
        if fields is None:
            return
        scrolled = data.setdefault("_viewport_adjustments", [])
        for name in ("xadjustment", "yadjustment"):
            adjustment = fields.get(name)
            if _vnf_input_type(adjustment) == "Adjustment":
                scrolled.append(_vnf_bi_id(adjustment))
        for row in data.get("_input_controls", ()):
            if row.get("_adjustment_id") in scrolled:
                _vnf_mark_scroll_bar(row)
        return
    if kind not in ("Bar", "Keymap", "Drag"):
        # Never auto-click past a creator's event handler. Inspect class
        # storage only, without invoking descriptors or testing a game
        # object's truth. Native layout.event just dispatches to children.
        if data.get("_other_interactive"):
            return
        cls = _vnf_bi_type(widget)
        if (data.get("_tag") in ("quick_menu", "hud")
                and cls is getattr(renpy.display.behavior, "MouseArea", None)):
            # Only inert chrome is safe to ignore. Entering or leaving
            # a MouseArea can itself return a choice.
            fields = _vnf_binding_instance_dict(widget)
            if fields is not None and _vnf_bi_all(fields.get(name) is None
                    for name in ("event", "clicked", "action", "alternate", "hovered", "unhovered")):
                return
        name_type = _vnf_bi_type(_vnf_bi_type.__name__)
        for base in _vnf_bi_type.__getattribute__(cls, name_type("__mro__")):
            raw = _vnf_bi_type.__getattribute__(base, name_type("__dict__"))
            known = getattr(_vnf_runtime, "input_discovery_types", {}).get(_vnf_bi_id(base))
            if (known and known[0] is base and known[1] in ("Bar", "Drag", "Keymap")):
                data["_other_interactive"] = True
                return
            if "event" in raw:
                module = raw.get("__module__")
                if not (isinstance(module, basestring) and module.startswith("renpy.")):
                    data["_other_interactive"] = True
                    return
                break
        if not (_vnf_is_action_widget(widget) or _vnf_is_displayable(widget, "Input")):
            fields = _vnf_binding_instance_dict(widget) or {}
            focus = fields.get("focusable", _vnf_key_class_attr(cls, "focusable"))
            if (focus is not None and focus is not False) or _vnf_is_displayable(widget, "MouseArea"):
                data["_other_interactive"] = True
        return
    fields = _vnf_binding_instance_dict(widget)
    if fields is None:
        return
    rows = data.setdefault("_input_controls", [])
    base = {"operations": [], "availability": "discovery_only", "_path": path,
            "_player_usable": True}
    if kind == "Keymap":
        mapping = fields.get("keymap")
        if _vnf_bi_type(mapping) is not _VNF_NATIVE_DICT_TYPE:
            return
        keys = [_vnf_input_scalar(key) for key in mapping]
        for key in _vnf_bi_sorted(key for key in keys if isinstance(key, basestring)):
            row = dict(base, kind="key", label="Key " + key, key=key,
                       routing="unverified")
            rows.append(row)
    elif kind == "Drag":
        name = _vnf_input_scalar(fields.get("drag_name"))
        row = dict(base, kind="drag", label=name if isinstance(name, basestring) else "Drag control")
        if not isinstance(name, basestring):
            row["_unnamed"] = True  # Named later from its own or nearby text.
        for field in ("draggable", "droppable"):
            value = fields.get(field)
            if _vnf_bi_type(value) is _vnf_bi_type(True):
                row[field] = value
        row["_player_usable"] = (fields.get("draggable") is not False
                                 or fields.get("clicked") is not None)
        rows.append(row)
    else:
        provider = fields.get("value")
        provider_kind = _vnf_input_type(provider)
        category = "unknown"
        if provider_kind in ("ScreenVariableValue", "LocalVariableValue"):
            category = "gameplay"
        elif provider_kind in ("MixerValue", "_CharacterVolumeValue"):
            category = "volume"
        elif provider_kind in ("XScrollValue", "YScrollValue"):
            category = "scroll"
        elif provider_kind in ("StaticValue", "AnimatedValue"):
            category = "display"
        elif provider_kind == "FieldValue":
            raw = _vnf_binding_instance_dict(provider) or {}
            owner = raw.get("object")
            # Other owners remain unknown: aliases and dotted fields must
            # not acquire write authority from their display names.
            if owner is getattr(renpy.store, "_preferences", None) and owner is not None:
                category = "preference"
            elif owner is getattr(renpy.store, "persistent", None) and owner is not None:
                category = "persistent"
        # A bar draws no text of its own: its name comes from the author's
        # alt or from the layout around it (_vnf_apply_layout_names).
        row = dict(base, kind="bar", label="Bar", destination=category,
                   units="adjustment_position", _unnamed=True)
        source = _VNF_NATIVE_DICT_TYPE(type=provider_kind) if provider_kind else None
        raw = _vnf_binding_instance_dict(provider) if provider_kind else None
        for name in ("field", "variable", "key"):
            value = _vnf_input_scalar((raw or {}).get(name))
            if value is not None and not isinstance(value, bool):
                source[name] = value
        if provider_kind == "FieldValue" and raw is not None:
            owner = raw.get("object")
            for public, candidate in (("preferences", "_preferences"), ("persistent", "persistent")):
                if owner is not None and owner is getattr(renpy.store, candidate, None):
                    source["owner"] = public
            if owner is not None and owner is renpy.store:
                source["owner"] = "store"
        row["_value_source"] = source
        adjustment = fields.get("adjustment")
        if _vnf_input_type(adjustment) == "Adjustment":
            raw = _vnf_binding_instance_dict(adjustment) or {}
            row["_player_usable"] = raw.get("adjustable") is not False
            for public, private in (("value", "_value"), ("range", "_range"), ("step", "_step")):
                value = _vnf_input_scalar(raw.get(private))
                if _vnf_bi_type(value) in (_vnf_bi_type(0), _vnf_bi_type(2 ** 80), _vnf_bi_type(0.0)):
                    row[public] = value
        if category == "display" or fields.get("focusable") is False:
            row["_player_usable"] = False
        if provider is None and _vnf_input_type(adjustment) == "Adjustment":
            row["_adjustment_id"] = _vnf_bi_id(adjustment)
            if row["_adjustment_id"] in data.get("_viewport_adjustments", ()):
                _vnf_mark_scroll_bar(row)
        rows.append(row)


def _vnf_key_function(value):
    if _vnf_bi_type(value) is _vnf_types.MethodType:
        function = getattr(value, "__func__", getattr(value, "im_func", None))
    elif _vnf_bi_type(value) is _vnf_types.FunctionType:
        function = value
    else:
        return (None, None)
    return (function, getattr(function, "__code__", getattr(function, "func_code", None)))

def _vnf_key_same_function(value, original):
    current = _vnf_key_function(value)
    return (value is None and original == (None, None)) or (current[0] is not None
        and current[0] is original[0] and current[1] is original[1])

def _vnf_key_class_attr(cls, name, missing=None):
    # Inspect descriptors without binding them or running a metaclass hook.
    for base in _vnf_bi_type.__getattribute__(cls, _vnf_bi_type(_vnf_bi_type.__name__)("__mro__")):
        raw = _vnf_bi_type.__getattribute__(base, _vnf_bi_type(_vnf_bi_type.__name__)("__dict__"))
        if name in raw:
            return raw[name]
    return missing

def _vnf_key_sequence(value):
    if _vnf_bi_type(value) is getattr(_vnf_runtime, "keymap_list_type", None):
        return tuple(_VNF_NATIVE_LIST_TYPE.__iter__(value)) if _VNF_NATIVE_LIST_TYPE.__len__(value) <= 2048 else None
    kind = _vnf_binding_container_kind(value)
    if kind == "tuple":
        return value if len(value) <= 2048 else None
    if kind == "list" and _VNF_NATIVE_LIST_TYPE.__len__(value) <= 2048:
        return tuple(_VNF_NATIVE_LIST_TYPE.__iter__(value))
    return None

def _vnf_capture_key_route_types():
    result = _VNF_NATIVE_DICT_TYPE()
    for namespace, names in (
            (renpy.display.layout, ("MultiBox", "Window", "Null", "DynamicDisplayable")),
            (renpy.display.behavior, ("Keymap", "Button", "Timer")),
            (renpy.display.screen, ("ScreenDisplayable",)),
            (renpy.text.text, ("Text",)),
            (getattr(renpy.display, "transform", getattr(renpy.display, "motion", None)), ("Transform", "ATLTransform"))):
        for name in names:
            cls = getattr(namespace, name, None)
            if isinstance(cls, _vnf_bi_type):
                previous = (getattr(_vnf_runtime, "key_route_types", None) or {}).get(_vnf_bi_id(cls))
                # Timer.event is wrapped at late init. Reload must retain
                # its early native fingerprint, not adopt the old wrapper
                # (or an intervening game replacement) as native code.
                if name == "Timer" and previous is not None and previous[0] is cls:
                    result[_vnf_bi_id(cls)] = previous
                else:
                    result[_vnf_bi_id(cls)] = (cls, name, _vnf_key_function(getattr(cls, "event", None)))
    return result

_vnf_runtime.key_route_types = _vnf_capture_key_route_types()
_vnf_runtime.keymap_list_type = getattr(renpy.store, "_keymap_list", None)
_vnf_runtime.key_event_frame = None
_vnf_runtime.key_actions = None

def _vnf_key_event_prelude():
    """The native module whose event() filters each input event first.

    Ren'Py 6.99.4 has no renpy.display.controller: its event loop calls
    renpy.display.joystick.event, which passes key events through.
    """
    controller = getattr(renpy.display, "controller", None)
    return controller if controller is not None else getattr(renpy.display, "joystick", None)

def _vnf_key_controller_baseline():
    # Script reload may encounter our previous inert drag wrapper. Preserve
    # the native baseline; execution separately proves the current hook.
    return _vnf_sys_mod._vnf_patch_originals.get(
        "drag.controller", getattr(_vnf_key_event_prelude(), "event", None))

_vnf_runtime.key_route_prelude = (
    renpy.display.emulator.null_emulator, _vnf_key_controller_baseline(),
    renpy.display.focus.mouse_handler, renpy.display.behavior.skipping,
    _vnf_key_function(renpy.ui.Action.periodic), _vnf_bi_frozenset(renpy.config.keymap))

def _vnf_capture_key_periodic_types():
    """Sibling passivity is not permission to call the sibling's action.

    SDK Button.event runs Action.periodic even without focus. Ordinary
    quick-menu actions inherit its inert implementation. Capture their
    exact classes separately from the much narrower callable key actions.
    """
    result = _VNF_NATIVE_DICT_TYPE()
    candidates = [entry[0] for key, entry in _vnf_runtime.action_binding_types.items()
        if len(key) == 2 and key[0] is False]
    candidates.extend(getattr(renpy.store, name, None) for name in
        ("Rollback", "Skip", "FileSave", "FileTakeScreenshot", "Notify",
         "FilePage", "FilePageNext", "FilePagePrevious"))
    for cls in candidates:
        if not isinstance(cls, _vnf_bi_type):
            continue
        mro = _vnf_bi_type.__getattribute__(cls, _vnf_bi_type(_vnf_bi_type.__name__)("__mro__"))
        if (not _vnf_bi_any(base is renpy.ui.Action for base in mro)
                or _vnf_key_class_attr(cls, "__getattribute__") is not _VNF_NATIVE_OBJECT_TYPE.__getattribute__
                or _vnf_key_class_attr(cls, "__getattr__") is not None
                or not _vnf_key_same_function(_vnf_key_class_attr(cls, "periodic"),
                    _vnf_runtime.key_route_prelude[4])):
            continue
        result[_vnf_bi_id(cls)] = cls
    return result

_vnf_runtime.key_periodic_types = _vnf_capture_key_periodic_types()
_vnf_runtime.key_route_functions = _VNF_NATIVE_LIST_TYPE(
    (_vnf_namespace, _vnf_name, _vnf_key_function(
        _vnf_key_controller_baseline()
        if _vnf_namespace is _vnf_key_event_prelude() and _vnf_name == "event"
        else getattr(_vnf_namespace, _vnf_name, None)))
    for _vnf_namespace, _vnf_name in (
        (renpy.display.behavior, "map_event"), (renpy.display.behavior, "compile_event"),
        (renpy.display.behavior, "skipping"), (_vnf_key_event_prelude(), "event"),
        (renpy.display.focus, "mouse_handler"), (renpy.display.emulator, "null_emulator"),
        (renpy.display.layout.Container, "event")))
_vnf_runtime.key_action_contracts = _VNF_NATIVE_DICT_TYPE()
for _vnf_key_action_name in ("Return", "Jump", "Show", "Hide", "SetScreenVariable", "ToggleScreenVariable"):
    _vnf_key_action_class = getattr(renpy.store, _vnf_key_action_name, None)
    if isinstance(_vnf_key_action_class, _vnf_bi_type):
        _vnf_runtime.key_action_contracts[_vnf_bi_id(_vnf_key_action_class)] = (
            _vnf_key_action_class, tuple((_vnf_name, _vnf_key_function(getattr(_vnf_key_action_class, _vnf_name, None)))
                for _vnf_name in ("__call__", "get_sensitive", "value_to_set", "current_value")))
_vnf_runtime.key_matchers = _VNF_NATIVE_DICT_TYPE()

def _vnf_key_maps_native():
    """Reject callback-bearing mapping storage before native compilation."""
    for name in ("keymap", "default_keymap", "key_aliases"):
        mapping = getattr(renpy.config, name, {})
        if _vnf_binding_container_kind(mapping) != "dict" or _VNF_NATIVE_DICT_TYPE.__len__(mapping) > 512:
            return False
        for key, value in _VNF_NATIVE_DICT_TYPE.items(mapping):
            if _vnf_bi_type(key) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)):
                return False
            parts = _vnf_key_sequence(value)
            values = parts if parts is not None else (value,)
            if _vnf_bi_any(v is not None and _vnf_bi_type(v) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)) for v in values):
                return False
    return _vnf_bi_type(renpy.display.behavior.event_cache) is _VNF_NATIVE_DICT_TYPE

def _vnf_key_matcher(key):
    """Match without calling an untrusted or stale compiled cache callback.

    A stale alias cache makes this route informational until the game clears
    its cache; it must not authorize the newly configured physical route.
    """
    keys = _vnf_key_sequence(key)
    if keys is not None:
        matchers = tuple(_vnf_key_matcher(item) for item in keys)
        return lambda ev: _vnf_bi_any(matcher(ev) for matcher in matchers)
    if key is not None and _vnf_bi_type(key) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)):
        raise ValueError("Unknown key storage")
    behavior = renpy.display.behavior
    if not _vnf_key_expansion_bounded(key):
        raise ValueError("Unbounded key alias")
    expression = behavior.compile_event(key, True)
    if _vnf_bi_type(expression) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)) or len(expression) > 32768:
        raise ValueError("Unknown key matcher")
    cache = _vnf_runtime.key_matchers
    compiled = cache.get(expression)
    if compiled is None:
        compiled = eval("lambda ev: " + expression, behavior.__dict__)
        if len(cache) >= 256: cache.clear()
        cache[expression] = compiled
    native = behavior.event_cache.get(key)
    if native is not None:
        if _vnf_bi_type(native) is not _vnf_types.FunctionType:
            raise ValueError("Unknown cached key matcher")
        actual = _vnf_key_function(native)[1]
        expected = _vnf_key_function(compiled)[1]
        if (getattr(native, "__globals__", getattr(native, "func_globals", None)) is not behavior.__dict__
                or actual.co_argcount != 1 or (actual.co_flags & 4095) != (expected.co_flags & 4095)
                or getattr(native, "__defaults__", getattr(native, "func_defaults", None))
                or _vnf_bi_any(_vnf_bi_type(v) not in (_vnf_bi_type(None), bool, int, float, _vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)) for v in actual.co_consts)
                or actual.co_code != expected.co_code or actual.co_consts != expected.co_consts
                or actual.co_names != expected.co_names
                or getattr(native, "__closure__", getattr(native, "func_closure", None))):
            raise ValueError("Stale or unknown cached key matcher")
    return compiled

def _vnf_key_match(ev, key):
    return _vnf_key_matcher(key)(ev)

def _vnf_key_scan_matcher(scan, key):
    # Local to one synchronous publication pass; never an engine cache.
    scalar = key is None or _vnf_bi_type(key) in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__))
    if not scalar:
        parts = _vnf_key_sequence(key)
        if parts is None: raise ValueError("Unknown key storage")
        matchers = tuple(_vnf_key_scan_matcher(scan, part) for part in parts)
        return lambda ev: _vnf_bi_any(matcher(ev) for matcher in matchers)
    cache = scan["matchers"]
    if key not in cache:
        cache[key] = _vnf_key_matcher(key)
    return cache[key]

def _vnf_key_scan_match(scan, ev, key):
    return _vnf_key_scan_matcher(scan, key)(ev)

def _vnf_key_expansion_bounded(key, depth=0, budget=None):
    if budget is None:
        budget = [256]
    budget[0] -= 1
    if depth >= 16 or budget[0] < 0:
        return False
    parts = _vnf_key_sequence(key)
    if parts is not None:
        return _vnf_bi_all(_vnf_key_expansion_bounded(k, depth + 1, budget) for k in parts)
    if key is not None and (_vnf_bi_type(key) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)) or len(key) > 128):
        return False
    for name in ("keymap", "default_keymap"):
        mapping = getattr(renpy.config, name, {})
        if _VNF_NATIVE_DICT_TYPE.__contains__(mapping, key):
            return _vnf_key_expansion_bounded(_VNF_NATIVE_DICT_TYPE.__getitem__(mapping, key), depth + 1, budget)
    return True

def _vnf_key_event(key):
    """One unmodified KEYDOWN a player can press for `key`, no repeat.

    Covers ASCII letters, digits and semicolon, named keys such as
    K_RETURN, K_SPACE or K_ESCAPE, and keymap names such as `dismiss`
    through the first such key the game's keymap binds to them.
    Construct for matching only. Never inject the event into the game.
    Modifier, phase and repeat syntax remains informational: local matcher
    parity does not prove the corresponding whole-interface prelude.
    """
    pg = renpy.display.behavior.pygame
    if key is None or _vnf_bi_type(key) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)):
        return None
    if (_VNF_NATIVE_DICT_TYPE.__contains__(getattr(renpy.config, "keymap", {}), key)
            or _VNF_NATIVE_DICT_TYPE.__contains__(getattr(renpy.config, "default_keymap", {}), key)):
        # A keymap name: the first plain key it expands to, in keymap
        # order (dismiss: Enter). Mouse and pad entries are skipped.
        if not _vnf_key_maps_native() or not _vnf_key_expansion_bounded(key):
            return None
        pending, budget = [key], 256
        while pending and budget > 0:
            budget -= 1
            item = pending.pop(0)
            parts = _vnf_key_sequence(item)
            if parts is not None:
                pending[:0] = list(parts)
                continue
            for name in ("keymap", "default_keymap"):
                mapping = getattr(renpy.config, name, {})
                if _VNF_NATIVE_DICT_TYPE.__contains__(mapping, item):
                    pending.insert(0, _VNF_NATIVE_DICT_TYPE.__getitem__(mapping, item))
                    break
            else:
                event = _vnf_key_event(item)
                if event is not None:
                    return event
        return None
    if key in (";", "K_SEMICOLON"):
        character, keycode = ";", "K_SEMICOLON"
    elif (key.startswith("K_") and len(key) > 3 and key[2:].replace("_", "A").isalnum()
            and key[2:] == key[2:].upper() and key[2:] not in (
                "LSHIFT", "RSHIFT", "LCTRL", "RCTRL", "LALT", "RALT", "LGUI", "RGUI", "LMETA",
                "RMETA", "LSUPER", "RSUPER", "MODE", "CAPSLOCK", "NUMLOCK", "SCROLLOCK")):
        # A named key (K_RETURN, K_SPACE, K_ESCAPE, K_F1, K_UP, ...).
        # Modifier and lock keys stay informational, and so does other
        # punctuation (most of it needs Shift). SDL reports the key's
        # own character only for ASCII key codes (Enter is "\r").
        code = getattr(pg, key, None)
        if (_vnf_bi_type(code) is not _vnf_bi_type(0) or code < 0
                or (32 < code < 127 and not _vnf_bi_chr(code).isalnum())):
            return None
        return pg.event.Event(pg.KEYDOWN, key=code,
            unicode=_vnf_bi_chr(code) if code < 128 else "", mod=0, scancode=0, repeat=0)
    else:
        character = key[2:] if key.startswith("K_") else key
        if len(character) != 1 or character not in "abcdefghijklmnopqrstuvwxyz0123456789":
            return None
        keycode = "K_" + character
    return pg.event.Event(pg.KEYDOWN, key=getattr(pg, keycode),
        unicode=character, mod=0, scancode=0, repeat=0)

def _vnf_key_route_event_current(cls, item):
    current = _vnf_key_class_attr(cls, "event")
    if _vnf_key_same_function(current, item[2]):
        return True
    # Only the exact installed timer wrapper may stand in for native code,
    # and only while its captured native function and code are unchanged.
    if not (item[1] == "Timer" and len(item) == 5
            and _vnf_key_same_function(current, item[3])
            and _vnf_key_same_function(item[4], item[2])):
        return False
    closure = getattr(item[3][0], "__closure__", getattr(item[3][0], "func_closure", None))
    try:
        # Keep the exact delegate too: SDK Python 2 class lookups return an
        # unbound method, while the native fingerprint stores its im_func.
        return closure is not None and len(closure) == 1 and closure[0].cell_contents is item[4]
    except ValueError:  # A cleared closure cell is not a native delegate.
        return False

def _vnf_key_route_type(node):
    item = _vnf_runtime.key_route_types.get(_vnf_bi_id(_vnf_bi_type(node)))
    if (item is None or item[0] is not _vnf_bi_type(node)
            or not _vnf_key_route_event_current(_vnf_bi_type(node), item)):
        return None
    raw = _vnf_binding_instance_dict(node)
    if raw is not None and "event" in raw:
        return None
    return item[1]

def _vnf_key_periodic_passive(action, depth=0, budget=None):
    if budget is None:
        budget = [2048]
    budget[0] -= 1
    if budget[0] < 0:
        return False
    if action is None:
        return True
    if depth >= 16:
        return False
    parts = _vnf_key_sequence(action)
    if parts is not None:
        # Native run_periodic iterates normally. A later __iter__ override
        # on an SDK RevertableList must not acquire inert-sibling proof
        # merely because our bounded reader bypasses it with list.__iter__.
        native_iter = _vnf_bi_type(()).__iter__ if _vnf_bi_type(action) is _vnf_bi_type(()) else _VNF_NATIVE_LIST_TYPE.__iter__
        if _vnf_key_class_attr(_vnf_bi_type(action), "__iter__") is not native_iter:
            return False
        return _vnf_bi_all(_vnf_key_periodic_passive(a, depth + 1, budget) for a in parts)
    cls = _vnf_bi_type(action)
    if getattr(_vnf_runtime, "key_periodic_types", {}).get(_vnf_bi_id(cls)) is not cls:
        return False
    # Bypass game lookup hooks while checking the lookup that native
    # run_periodic would use. An instance override or altered class method
    # makes this sibling opaque; discovery never calls periodic.
    raw = _vnf_binding_instance_dict(action)
    return (raw is not None and "periodic" not in raw
        and _vnf_key_class_attr(cls, "__getattribute__") is _VNF_NATIVE_OBJECT_TYPE.__getattribute__
        and _vnf_key_class_attr(cls, "__getattr__") is None
        and _vnf_key_same_function(_vnf_key_class_attr(cls, "periodic"), _vnf_runtime.key_route_prelude[4]))

def _vnf_key_action_supported(action, depth=0, budget=None):
    # No new escape hatch for preferences, skip, rollback, files or opaque
    # callbacks. Expand only after native/protection acceptance per family.
    if budget is None:
        budget = [2048]
    budget[0] -= 1
    if depth >= 16 or budget[0] < 0:
        return False
    parts = _vnf_key_sequence(action)
    if parts is not None:
        return bool(parts) and _vnf_bi_all(_vnf_key_action_supported(a, depth + 1, budget) for a in parts)
    contract = _vnf_runtime.key_action_contracts.get(_vnf_bi_id(_vnf_bi_type(action)))
    if contract is None or contract[0] is not _vnf_bi_type(action):
        return False
    raw = _vnf_binding_instance_dict(action)
    return raw is not None and _vnf_bi_all(name not in raw
        and _vnf_key_same_function(_vnf_key_class_attr(_vnf_bi_type(action), name), original)
        for name, original in contract[1])

def _vnf_key_route_facts(node, owner=None, depth=0, budget=None, st=0):
    """Freeze bounded native dispatch facts once, in rendered event order."""
    try:
        return _vnf_key_route_facts_checked(node, owner, depth, budget, st)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        # An opaque later sibling must not blind an earlier winning key.
        return "unknown"

def _vnf_key_route_facts_checked(node, owner=None, depth=0, budget=None, st=0):
    if budget is None:
        budget = [2048]
    budget[0] -= 1
    if _vnf_screen_depth_exceeded(depth) or budget[0] < 0:
        return "unknown"
    kind = _vnf_key_route_type(node)
    if kind == "Keymap":
        mapping = node.keymap
        if _vnf_bi_type(mapping) is not _VNF_NATIVE_DICT_TYPE or len(mapping) != 1:
            return "unknown"
        key = _vnf_bi_next(_vnf_bi_iter(mapping))
        return ("key", key, node, owner, getattr(node, "capture", True) is True)
    if kind == "Null":
        return "pass"
    if kind == "DynamicDisplayable":
        return (_vnf_key_route_facts(node.child, owner, depth + 1, budget, st)
                if node.child is not None else "pass")
    if kind == "Timer":
        state = _vnf_binding_instance_dict(node.state)
        if not state or state.get("started") is not True:
            return "unknown"
        due = state.get("next_event")
        if due is None:
            return "pass"
        # Timer can run on a keyboard event too. Only an inactive/future
        # timer is passive at the native per-node shown-time timestamp.
        if _vnf_bi_type(due) in (_vnf_bi_type(0), _vnf_bi_type(0.0)) and st < due:
            return "pass"
        return "unknown"
    if kind == "Text":
        if (getattr(node, "slow_done", None) is not None
                or getattr(node, "displayable_offsets", ())):
            return "unknown"
        # Native Text takes dismiss only while slow text still types,
        # and button_select only while focused (a hyperlink).
        return ("text", getattr(node, "slow", None) is not False,
                renpy.display.focus.get_focused() is node)
    if kind == "ScreenDisplayable":
        api = renpy.display.screen
        if getattr(node, "phase", None) in (api.OLD, api.HIDE) or node.screen is None:
            return "pass"
        sensitive = getattr(node.screen, "sensitive", True)
        if sensitive is not True and sensitive is not False:
            if _vnf_bi_type(sensitive) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)):
                return "unknown"
            if sensitive.strip() not in ("True", "False"):
                return "unknown"
            sensitive = sensitive.strip() == "True"
        # An insensitive screen substitutes TIMEEVENT: arbitrary timers can
        # run, so it is not simply a transparent subtree or a static cut.
        if not sensitive:
            return "unknown"
        child = _vnf_key_route_facts(node.child, node, depth + 1, budget, st)
        modal = getattr(node, "modal", None)
        return ("screen", child, modal if _vnf_bi_type(modal) is _vnf_bi_type(True) else None)
    if kind == "Button":
        if getattr(node, "locked", False):
            return "pass"
        if (not _vnf_key_periodic_passive(node.action)
                or getattr(node, "longpress_start", None) is not None):
            return "unknown"
        mapping = getattr(node, "keymap", {})
        if _vnf_bi_type(mapping) is not _VNF_NATIVE_DICT_TYPE or len(mapping) > 128:
            return "unknown"
        # Native Button runs its keysyms always, but its keymap and the
        # button_* keys only while focused (a hovered button takes Enter).
        button_keys = (getattr(node, "keysym", None), getattr(node, "alternate_keysym", None))
        if renpy.display.focus.get_focused() is node:
            button_keys += tuple(list(mapping) + [
                "button_ignore", "button_select", "button_alternate", "button_alternate_ignore"])
        # Nested key dispatch depends on focus and engine family. We only
        # establish passivity of the child, never authorize a nested key.
    elif kind in ("Transform", "ATLTransform"):
        if getattr(node, "hide_request", False) or not getattr(node.state, "events", True):
            return "pass"
    elif kind not in ("MultiBox", "Window"):
        return "unknown"
    if kind in ("Window", "Button") and getattr(node.style, "modal", None) is not None and node.style.modal is not False:
        # Audited 7.4.11 applies modal Window cuts to keyboard events too;
        # Button delegates there when key_events is set.
        # Reject every non-false value on all SDKs; never run a predicate.
        return "unknown"
    children, offsets = _vnf_key_sequence(node.children), _vnf_key_sequence(node.offsets)
    if children is None or offsets is None or len(children) != len(offsets):
        return "unknown"
    times = (None,) * len(children)
    if kind == "MultiBox":
        times = _vnf_key_sequence(node.start_times)
        if (times is None or len(children) != len(times)
                or (getattr(node, "first", False)
                    and (node.layer_name or node.layers is not None))):
            return "unknown"
    ordered = list(_vnf_bi_zip(children, times))
    if kind != "MultiBox" or not node.style.order_reverse:
        ordered.reverse()
    child_facts = []
    for child, start in ordered:
        if start is not None and _vnf_bi_type(start) not in (_vnf_bi_type(0), _vnf_bi_type(0.0)):
            return "unknown"
        child_st = st if start is None else renpy.display.interface.event_time - start
        child_facts.append(_vnf_key_route_facts(child, owner, depth + 1, budget, child_st))
    return ("children", tuple(child_facts), bool(kind == "MultiBox" and node.layers),
            button_keys if kind == "Button" else None)

def _vnf_key_route_result(facts, ev, match):
    if _vnf_bi_type(facts) is not tuple:
        return facts
    kind = facts[0]
    if kind == "key":
        if not match(ev, facts[1]): return "pass"
        return (facts[2], facts[3]) if facts[4] and facts[3] is not None else "unknown"
    if kind == "text":
        return ("unknown" if (facts[1] and match(ev, "dismiss"))
                or (facts[2] and match(ev, "button_select")) else "pass")
    if kind == "screen":
        result = _vnf_key_route_result(facts[1], ev, match)
        if result != "pass": return result
        return "unknown" if facts[2] is None else "cut" if facts[2] else "pass"
    children, catches_cut, button_keys = facts[1:]
    if button_keys is not None and _vnf_bi_any(key is not None and match(ev, key) for key in button_keys):
        return "unknown"
    for child in children:
        result = _vnf_key_route_result(child, ev, match)
        if button_keys is not None and result != "pass": return "unknown"
        if result == "cut" and catches_cut: return "pass"
        if result != "pass": return result
    return "pass"

def _vnf_key_config_snapshot():
    if not _vnf_key_maps_native():
        return None
    result = []
    for name in ("keymap", "default_keymap", "key_aliases"):
        mapping = getattr(renpy.config, name, {})
        rows = []
        for key, value in _VNF_NATIVE_DICT_TYPE.items(mapping):
            parts = _vnf_key_sequence(value)
            rows.append((key, tuple(parts) if parts is not None else value))
        result.append(tuple(rows))
    # Compiled native cache functions are never called or overwritten.
    cached = []
    for key, value in renpy.display.behavior.event_cache.items():
        if key is not None and _vnf_bi_type(key) not in (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(_vnf_bi_type.__name__)):
            return None
        cached.append((key, _vnf_bi_id(value), _vnf_key_function(value)[1]))
    result.append(tuple(cached))
    return tuple(result)

def _vnf_key_scan_prepare(scan):
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    scan.update(frame=frame, matchers={}, results={})
    scan["config"] = _vnf_key_config_snapshot()
    if scan["config"] is None:
        return "unknown_key_configuration"
    prelude = _vnf_runtime.key_route_prelude
    controller = getattr(_vnf_key_event_prelude(), "event", None)
    if controller is None:
        return "unknown_key_prelude"
    if controller is globals().get("_vnf_drag_controller") or _vnf_bi_any(
            controller is hook for key, _, _, hook in getattr(_vnf_runtime, "drag_hooks", ())
            if key == "controller"):
        # Drag's persistent ingress wrapper is inert for keyboard events.
        # Substitute only its proved native original, never an arbitrary
        # wrapper or an altered installed/original function.
        if not _vnf_drag_hooks_current():
            return "unknown_key_prelude"
        controller = _vnf_runtime.drag_originals["controller"]
    if _vnf_bi_any(not _vnf_key_same_function(
            controller if namespace is _vnf_key_event_prelude() and name == "event"
            else getattr(namespace, name), original)
            for namespace, name, original in _vnf_runtime.key_route_functions):
        return "unknown_key_prelude"
    if (renpy.display.emulator.emulator is not prelude[0]
            or controller is not prelude[1]
            or renpy.display.focus.mouse_handler is not prelude[2]
            or renpy.display.behavior.skipping is not prelude[3]
            or getattr(renpy.display.interface, "touch", False)):
        return "unknown_key_prelude"
    # Engine keys acted on before any screen sees the event: skipping's
    # (native behavior.skipping, proven above). Every other engine key
    # (game menu, dismiss, rollback, ...) belongs to a displayable that
    # the rendered route below orders against the screen's binding.
    scan["engine_matchers"] = tuple(_vnf_key_scan_matcher(scan, key)
        for key in ("skip", "stop_skipping") if key in prelude[5])
    scan["facts"] = _vnf_key_route_facts(frame[0])
    return None

def _vnf_key_scan_current(scan):
    # Called once after publication, never once per key row. A getter or
    # action sensitivity probe that changed maps cannot leave cached proof.
    if not scan or scan.get("error"):
        return True
    return (getattr(_vnf_runtime, "key_event_frame", None) is scan["frame"]
        and vnf_player.enabled and scan["frame"][1] is renpy.game.context()
        and scan["frame"][2] == _vnf_runtime.timeline_serial
        and not getattr(renpy.display.interface, "restart_interaction", False)
        and _vnf_key_config_snapshot() == scan["config"])

def _vnf_key_consumer(key, scan=None):
    try:
        return (_vnf_key_consumer_checked(key) if scan is None
                else _vnf_key_consumer_checked(key, scan))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None, "unknown_key_routing"

def _vnf_key_consumer_checked(key, scan=None):
    """Resolve with facts owned by this scan; execution always starts fresh."""
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if (frame is None or not vnf_player.enabled
            or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial
            or getattr(renpy.display.interface, "restart_interaction", False)):
        return None, "key_frame_unavailable"
    ev = _vnf_key_event(key)
    if ev is None:
        return None, "unsupported_key_syntax"
    if scan is None:
        scan = {}
    if not scan:
        # Set the error first, so a failed preparation is never reused as
        # partially authoritative data for a later row.
        scan["error"] = "unknown_key_routing"
        scan["error"] = _vnf_key_scan_prepare(scan)
    if scan.get("error"):
        return None, scan["error"]
    if scan["frame"] is not frame:
        return None, "key_frame_unavailable"
    if key in scan["results"]:
        return scan["results"][key]
    match = lambda event, name: _vnf_key_scan_match(scan, event, name)
    if _vnf_bi_any(matcher(ev) for matcher in scan["engine_matchers"]):
        result = (None, "engine_owned_key")
    else:
        route = _vnf_key_route_result(scan["facts"], ev, match)
        result = ((route, None) if isinstance(route, tuple) else
                  (None, "unknown_key_routing" if route == "unknown" else "key_not_effective"))
    scan["results"][key] = result
    return result

def _vnf_key_frame_pending():
    # Test-only/noninteractive embeddings may not install the native guard.
    # In a live engine, never publish a transient removal between frames.
    if not getattr(_vnf_runtime, "key_route_types", None):
        return False
    frame = _vnf_runtime.key_event_frame
    return (frame is None or frame[1] is not renpy.game.context()
        or frame[2] != _vnf_runtime.timeline_serial
        or getattr(renpy.display.interface, "restart_interaction", False))

def _vnf_capture_slider_methods():
    result = _VNF_NATIVE_DICT_TYPE()
    for cls, name in _vnf_runtime.input_discovery_types.values():
        if name in ("Bar", "Adjustment", "FieldValue", "VariableValue", "ScreenVariableValue"):
            methods = []
            names = (("__init__", "event", "render", "per_interact") if name == "Bar" else
                ("change", "round_value", "end_animation", "get_range", "set_range",
                 "get_step", "set_step", "get_value", "set_value") if name == "Adjustment" else
                ("changed", "get_adjustment", "get_value", "set_value"))
            for field in names:
                value = getattr(cls, field, None)
                # Absence is part of the SDK contract too. In particular,
                # SDK6 has no round_value; an added hook is not native.
                methods.append((field, _vnf_key_function(value)))
            properties = tuple((field, getattr(cls, field, None))
                for field in ("range", "value", "step")) if name == "Adjustment" else ()
            code = _vnf_key_function(getattr(cls, "__init__", None))[1]
            released = (name == "Bar" and code is not None
                and "released" in code.co_varnames[:code.co_argcount])
            result[_vnf_bi_id(cls)] = (cls, tuple(methods), properties, released)
    return result

_vnf_runtime.slider_methods = _vnf_capture_slider_methods()
_vnf_runtime.slider_actions = None

def _vnf_slider_number(value):
    if not _vnf_bi_any(_vnf_bi_type(value) is cls for cls in (_vnf_bi_type(0), _vnf_bi_type(2 ** 80), _vnf_bi_type(0.0))):
        return False
    try:
        return -float("inf") < float(value) < float("inf")
    except (OverflowError, ValueError):
        return False

def _vnf_wire_number(value):
    """A number the bridge schema accepts: larger magnitudes are not published."""
    return _vnf_slider_number(value) and -1e300 < float(value) < 1e300

def _vnf_slider_has_released(widget):
    contract = _vnf_runtime.slider_methods.get(_vnf_bi_id(_vnf_bi_type(widget)))
    return bool(contract and contract[0] is _vnf_bi_type(widget) and contract[3])

def _vnf_slider_methods_native(value):
    contract = _vnf_runtime.slider_methods.get(_vnf_bi_id(_vnf_bi_type(value)))
    raw = _vnf_binding_instance_dict(value)
    return (contract is not None and contract[0] is _vnf_bi_type(value) and raw is not None
            and _vnf_bi_all(name not in raw and _vnf_key_same_function(getattr(_vnf_bi_type(value), name, None), original)
                    for name, original in contract[1])
            and _vnf_bi_all(getattr(_vnf_bi_type(value), name, None) is original for name, original in contract[2]))

def _vnf_slider_facts(widget, owner):
    """Only direct numeric game/screen fields confer write authority.

    Arbitrary object/dict aliases can refer into persistent data. They stay
    informational; display names never establish destination ownership.
    """
    if _vnf_input_type(widget) != "Bar" or not _vnf_slider_methods_native(widget):
        return None, "unsupported_bar"
    raw = _vnf_binding_instance_dict(widget)
    provider, adjustment = raw.get("value"), raw.get("adjustment")
    kind = _vnf_input_type(provider)
    if kind not in ("FieldValue", "VariableValue", "ScreenVariableValue"):
        return None, "unknown_value_owner"
    if (_vnf_input_type(adjustment) != "Adjustment"
            or not _vnf_slider_methods_native(provider) or not _vnf_slider_methods_native(adjustment)):
        return None, "unsupported_value_provider"
    fields = _vnf_binding_instance_dict(provider)
    if kind in ("FieldValue", "VariableValue"):
        destination, name = fields.get("object"), fields.get("field")
        if destination is not renpy.store:
            return None, "protected_or_unknown_destination"
        values = _vnf_bi_vars(renpy.store)
    else:
        destination, name = owner, fields.get("variable")
        values = getattr(owner, "scope", None)
    if (not isinstance(name, basestring) or not name or name.startswith("_")
            or not name.replace("_", "a").isalnum() or "." in name
            or values is None or not _vnf_slider_number(values.get(name))):
        return None, "unknown_value_owner"
    if (not raw.get("focusable") or raw.get("hidden")
            or not adjustment.adjustable):
        return None, "insensitive_bar"
    changed = adjustment.changed
    receiver = getattr(changed, "__self__", getattr(changed, "im_self", None))
    if (receiver is not provider
            or _vnf_key_function(changed) != _vnf_key_function(provider.changed)
            or getattr(adjustment, "raw_changed", None) is not None):
        return None, "unsupported_adjustment_callback"
    config = []
    for field, default in (("range", None), ("offset", 0), ("max_is_zero", False),
                           ("step", None), ("force_step", False)):
        value = getattr(provider, field, default)
        if field in ("max_is_zero", "force_step"):
            if _vnf_bi_type(value) is not _vnf_bi_type(True) and not (field == "force_step"
                    and _vnf_bi_type(value) in (_vnf_bi_type(u""), _vnf_bi_type(b"")) and value == "release"):
                return None, "unsupported_value_configuration"
        elif not _vnf_slider_number(value):
            return None, "unsupported_value_configuration"
        config.append(value)
    if (not _vnf_wire_number(adjustment.range) or adjustment.range <= 0
            or not _vnf_wire_number(adjustment.value) or not _vnf_wire_number(adjustment.step)
            or adjustment.step < 0 or adjustment.range != config[0]
            or adjustment.step != config[3]
            or getattr(adjustment, "force_step", False) != config[4]
            or (config[4] and adjustment.step <= 0)):
        return None, "unsupported_adjustment_range"
    callbacks = (getattr(provider, "action", None), getattr(widget, "released", None))
    if callbacks[1] is not None and not _vnf_slider_has_released(widget):
        return None, "unsupported_slider_callback"
    if _vnf_bi_any(action is not None and not _vnf_key_action_supported(action) for action in callbacks):
        return None, "unsupported_slider_callback"
    evidence = tuple(_vnf_capture_action_binding(action) for action in callbacks)
    if _vnf_bi_any(_vnf_assess_action_binding(record, action) != "matched"
           for record, action in _vnf_bi_zip(evidence, callbacks)):
        return None, "unproven_slider_callback"
    return _VNF_NATIVE_DICT_TYPE(destination=destination, name=name, kind=kind, config=tuple(config),
                callbacks=callbacks, evidence=evidence, widget=widget,
                value=adjustment.value, range=adjustment.range, step=adjustment.step,
                integer_range=_vnf_bi_type(adjustment.range) is not _vnf_bi_type(0.0)), None

def _vnf_slider_same(old, new):
    return (old["destination"] is new["destination"] and old["name"] == new["name"]
            and old["kind"] == new["kind"] and old["config"] == new["config"]
            and _vnf_bi_all(_vnf_assess_action_binding(record, action) == "matched"
                    for record, action in _vnf_bi_zip(old["evidence"], new["callbacks"])))

def _vnf_slider_release(widget, owner, requested, metadata):
    """Native single-release semantics; caller owns the current-screen scope."""
    adjustment = widget.adjustment
    if (not _vnf_slider_number(requested)
            or (_vnf_bi_type(adjustment.range) is not _vnf_bi_type(0.0) and int(requested) != requested)):
        raise ValueError("Integer-range sliders require a whole-number position.")
    value = _vnf_bi_min(_vnf_bi_max(requested, 0), adjustment.range)
    if _vnf_bi_type(adjustment.range) is not _vnf_bi_type(0.0):
        value = int(value)
    else:
        value = float(value)
    if hasattr(adjustment, "round_value"):
        # A forced step can round past the end (range 100, step 65:
        # 99 -> 130); Adjustment.change clamps it, so report what it keeps.
        value = _vnf_bi_min(_vnf_bi_max(adjustment.round_value(value, True), 0), adjustment.range)
    metadata["applied_value"] = value
    if value != adjustment.value:
        rv = adjustment.change(value)
        if rv is not None:
            return rv
    if _vnf_slider_has_released(widget):
        return renpy.display.behavior.run(getattr(widget, "released", None))
    return None

def _vnf_slider_live(locator):
    identity = locator[14]
    if (identity[2] is not renpy.game.context() or identity[3] != _vnf_runtime.timeline_serial):
        return None, None, "slider_scope_changed"
    try:
        snapshot = _vnf_screen_input_snapshot()
        if not _vnf_locator_reachable(locator, snapshot):
            return None, None, "control_unavailable"
        owner = _vnf_bi_next((record[3] for record in snapshot[0] if record[2] is locator[1]), None)
        if owner is not identity[1]:
            return None, None, "slider_scope_changed"
        widget = locator[1]
        for index in locator[2]:
            widget = _vnf_displayable_children(widget)[index]
        facts, reason = _vnf_slider_facts(widget, owner)
        if reason:
            return None, None, reason
        if not _vnf_slider_same(identity[4], facts):
            return None, None, "binding_changed"
        if not _vnf_focus_snapshot_is_current():
            return None, None, "slider_frame_unavailable"
        if not _vnf_pointer_target_reachable(widget, snapshot):
            return None, None, "control_unavailable"
        if renpy.display.focus.get_grab() is not None:
            return None, None, "pointer_in_use"
        return widget, owner, None
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None, None, "slider_unavailable"

# Drag authority is deliberately separate from button/action equivalence.
# A drag owns two exact native displayables, a rendered group and a bounded
# native event sequence. Unknown engines/children remain discovery-only.
_VNF_DRAG_ENGINE_SOURCES = {'6.99.12.4.2187': {'renpy/display/core.py': '956a5801a13d1c3b9049923a4c8b66b0a4530223f083d26496c529a97ffcc8ad', 'renpy/display/dragdrop.py': 'ea11c06bd4add381ecdbe162753e26de6c61e3aba13daa2a3635364d99ba9c39', 'renpy/display/layout.py': '8d3537f18acef4ae19760fd9b9da2419621231c2434aa07afb30f6fbf1d966b7', 'renpy/display/imagelike.py': '8de5f212ee736f1933d2742d9f16b2e20c470d7ec72981f57fef0e5570936b0e', 'renpy/text/text.py': 'da567de94546971d94b894b37946475f46ebaa92871020ec762251c0db558a20', 'renpy/display/focus.py': '5828ded1814f361544ae3ea63c4703b102eba414266ed65985fd627e7db9d96d', 'renpy/display/controller.py': 'b84b493cdbbd90f50a3a3f0f0010b601b76b78c778b909a53391ba1f21ca8c94', 'renpy/test/testmouse.py': '48fc5a621211b192a47b433e17995008e88b6a31301e1b313ab3e9bcd89b8550', 'renpy/display/image.py': '1e6294707d1e6acab2b5f3e87cff1fa1b4f28b2e593c4381e43a3fc1355538a7', 'renpy/display/im.py': 'c759e63ad3ff155ba330bfd30de386461ec2b9f559a013842c3a4957f9954bde'}, '7.5.2.22081402': {'renpy/display/core.py': '06293c3534b95029f37588812cbf32433ce6d02d3f4eea5943c7941f6f148a7a', 'renpy/display/dragdrop.py': '241cc413fd44322a9f5e5e9774a355d9dc89d02461d4321c98fda6eb1f8e4bbe', 'renpy/display/layout.py': '18d3c3b4c0289b10e258cd581d8d2262711d79562514342af481df82e1b1f503', 'renpy/display/imagelike.py': '44ee9020b7488f7ae1632a722f895d0c62f4809ffcbb289888476d9a969cc018', 'renpy/text/text.py': '6deb5dc508e872ef38dac34e285b980f7c3b06841be31244cbf461e9ed4a2184', 'renpy/display/focus.py': '92670bd2c3af1e166fb6cfdd4ac009a71896db6ae72a02dacf6134f20629f7f9', 'renpy/display/controller.py': '64570b2cd9338553d24795e75073a0065bf8794983ee2f5f77225649d01a7b68', 'renpy/test/testmouse.py': 'd7c7f93df5bac6a7eed5b5cc8091e89a5ade38ca4ba0a347a4db3936671fd948', 'renpy/display/image.py': 'fbadc2bc128f1ef3e0376e3a5e229096ab2dab7e94b179531a8e27f15d2e9d74', 'renpy/display/im.py': '9815b83c3cbb61167636335a6fb47373fe83da78f3f19bf2e51c487d1a344086'}, '8.5.2.26010301': {'renpy/display/core.py': '23746623c8623146824c5e26f93a500f91c400a74bcd532cabd3134f66df4e59', 'renpy/display/dragdrop.py': '51d65c2da01c63e988b4c90d2571ea86a29f7612dfea376c5532fe58de1dee6c', 'renpy/display/layout.py': 'c320ae7a02e115adcbd3590630a386f770c53bb311496f235d1e202cb62e3f7c', 'renpy/display/imagelike.py': 'c9d4c5b1f79420a894a5c6c2c6059934d8f8f996fca6ea47bd2e1dcd2ddbc818', 'renpy/text/text.py': '159c71d9d5c8308e30c6342ec521a88b498356c801056b0df7baed46529635f7', 'renpy/display/focus.py': '6a1b5b1cfca610b0d112e6578f7dc312be9758524c5fd463a780e53ab6803963', 'renpy/display/controller.py': 'c8367ca342af657328579678009211087f233200a5d9d1cc4f2d576ff3fca87d', 'renpy/test/testmouse.py': '483192b602e0d99de68c6a791e090e6c137ae0f51cbd642d6405aad4ec2a11b0', 'renpy/display/image.py': '6d89fd9ac884fcf22f205bffad7ab1c8bd817fedba42e2bda947cd912c05d8ea', 'renpy/display/im.py': '89a595ebefab43b73c92941cc8d1aa6d067f84f991f50d0889835e61decf7864'}}

def _vnf_capture_drag_methods():
    result = _VNF_NATIVE_DICT_TYPE()
    for cls in (renpy.display.dragdrop.Drag, renpy.display.dragdrop.DragGroup,
                renpy.display.layout.Window, renpy.display.layout.MultiBox, renpy.display.layout.LiveTile,
                renpy.display.imagelike.Solid, renpy.display.imagelike.Frame, renpy.text.text.Text,
                renpy.display.image.ImageReference, renpy.display.im.Image, renpy.display.im.Tile,
                renpy.display.behavior.Button):
        methods = _VNF_NATIVE_DICT_TYPE()
        for name in ("event", "render", "visit", "set_style_prefix", "get_placement",
                     "focus", "unfocus", "is_focused", "get_best_drop", "get_drop_at", "drag_group"):
            value = _vnf_key_class_attr(cls, name)
            patch_key = ("drag.Drag.event" if cls is renpy.display.dragdrop.Drag and name == "event"
                else "button_unfocus" if cls is renpy.display.behavior.Button and name == "unfocus"
                else "drag.DragGroup." + name if cls is renpy.display.dragdrop.DragGroup
                and name in ("get_best_drop", "get_drop_at") else None)
            saved = _vnf_sys_mod._vnf_patch_originals.get(patch_key) if patch_key else None
            if saved is not None:
                value = _vnf_key_function(saved)[0]
            if value is not None:
                methods[name] = (value, _vnf_key_function(value),
                    tuple(_vnf_key_function(getattr(value, field)) for field in ("fget", "fset")
                          if getattr(value, field, None) is not None)
                    if _vnf_bi_type(value) is property else ())
        result[_vnf_bi_id(cls)] = (cls, methods)
    return result

_vnf_runtime.drag_methods = _vnf_capture_drag_methods()
_vnf_runtime.drag_default_joined = renpy.display.dragdrop.default_drag_joined
_vnf_runtime.drag_default_joined_function = _vnf_key_function(_vnf_runtime.drag_default_joined)
_vnf_runtime.drag_function_type = getattr(renpy.store, "Function", None)
_vnf_runtime.drag_function_call = _vnf_key_function(getattr(_vnf_runtime.drag_function_type, "__call__", None))
_vnf_runtime.drag_actions = _VNF_NATIVE_LIST_TYPE()
_vnf_runtime.drag_operation = None
_vnf_runtime.drag_render_pending = None
_vnf_runtime.drag_frame_serial = 0
_vnf_runtime.drag_interaction_serial = 0
_vnf_runtime.drag_containment_failure = None
# Promotion is switched on only after the composed ingress implementation
# is installed and its exact engine contract has been checked.
_vnf_runtime.drag_backend_ready = False
_vnf_runtime.drag_initialized = False
_vnf_runtime.drag_initialization_failure = None
_vnf_runtime.drag_ledger = None
_vnf_runtime.drag_deferred_cleanup = _VNF_NATIVE_LIST_TYPE()

def _vnf_drag_methods_native(value):
    cls = _vnf_bi_type(value)
    record = _vnf_runtime.drag_methods.get(_vnf_bi_id(cls))
    if record is None or record[0] is not cls:
        return False
    raw = _vnf_binding_instance_dict(value)
    if raw is None:
        return False
    for name, original_record in record[1].items():
        original, original_function, property_functions = original_record
        current = _vnf_key_class_attr(cls, name)
        button_unfocus_wrapper = (cls is renpy.display.behavior.Button and name == "unfocus"
            and current is globals().get("_vnf_button_unfocus")
            and _vnf_key_same_function(current, getattr(_vnf_runtime, "drag_button_unfocus_function", (None, None)))
            and _vnf_key_same_function(globals().get("_vnf_original_button_unfocus"), original_function))
        owned_wrapper = button_unfocus_wrapper
        if current is not original and not owned_wrapper:
            # The installed object is the reload delegate. Match this
            # exact class, method, delegate and captured native function.
            for i, (key, target, attr, hook) in enumerate(getattr(_vnf_runtime, "drag_hooks", ())):
                if cls is target and name == attr:
                    owned_wrapper = (current is hook
                        and _vnf_key_same_function(hook, _vnf_runtime.drag_hook_fingerprints[i])
                        and _vnf_key_same_function(_vnf_runtime.drag_originals[key], original_function))
                    break
        if name in raw or (current is not original and not owned_wrapper):
            return False
        if not owned_wrapper and original_function[0] is not None and not _vnf_key_same_function(current, original_function):
            return False
        if property_functions:
            functions = tuple(_vnf_key_function(getattr(current, field)) for field in ("fget", "fset")
                if getattr(current, field, None) is not None)
            if len(functions) != len(property_functions) or _vnf_bi_any(
                    left[0] is not right[0] or left[1] is not right[1]
                    for left, right in _vnf_bi_zip(functions, property_functions)):
                return False
    return True

def _vnf_drag_single_child(fields):
    children = _vnf_key_sequence(fields.get("children"))
    return children is not None and len(children) == 1 and children[0] is fields.get("child")

def _vnf_drag_endpoint_child(fields):
    # Exact native Drag is a Displayable, not a Container, on all supported
    # SDKs. Its add/style-prefix methods visit only .child; no .children
    # list exists. Keep the Container agreement check on Window/Button.
    return fields.get("child") is not None and "children" not in fields

def _vnf_drag_nonmodal_style(style):
    # Audited SDK6 Window/Button dispatch has no modal style property.
    # A missing property on later engines is not proof of passivity.
    missing = None if getattr(_vnf_runtime, "drag_sdk6", False) is True else True
    modal = getattr(style, "modal", missing)
    return modal is None or modal is False

def _vnf_drag_passive(value, depth=0):
    """Recognize only audited event/style-prefix trees; never call a child."""
    if value is None:
        return True
    if depth > 4 or not _vnf_drag_methods_native(value):
        return False
    cls = _vnf_bi_type(value)
    raw = _vnf_binding_instance_dict(value)
    if cls is renpy.display.imagelike.Solid or cls is renpy.display.imagelike.Frame:
        # Exact Frame inherits Displayable.event/set_style_prefix: neither
        # dispatches to its render-only image child on the audited SDKs.
        return True
    if cls is renpy.text.text.Text:
        text = raw.get("text")
        if not _vnf_is_sequence(text) or len(text) > 32:
            return False
        for part in text:
            if not _vnf_bi_any(_vnf_bi_type(part) is kind for kind in (str, bytes, _vnf_bi_type(u""))) or "{" in part or "[" in part:
                return False
        return (not raw.get("slow") and raw.get("slow_done") is None
                and not raw.get("hyperlinks") and not raw.get("displayables"))
    if cls is not renpy.display.layout.Window:
        return False
    if not _vnf_drag_single_child(raw):
        return False
    if not _vnf_drag_nonmodal_style(value.style) or value.style.child is not None:
        return False
    # Window's style-prefix propagation visits its decorative displayables
    # too. Reject an otherwise plain text frame with an opaque decoration.
    for name in ("background", "foreground"):
        decoration = getattr(value.style, name, None)
        if decoration is not None and not _vnf_drag_passive(decoration, depth + 1):
            return False
    return _vnf_drag_passive(raw.get("child"), depth + 1)

def _vnf_drag_facts(widget, owner):
    """Capture native endpoint evidence without executing predicates/actions."""
    if not _vnf_runtime.drag_backend_ready:
        return None, (_vnf_runtime.drag_initialization_failure or "drag_engine_unproven")
    if _vnf_bi_type(widget) is not renpy.display.dragdrop.Drag or not _vnf_drag_methods_native(widget):
        return None, "unsupported_drag_widget"
    raw = _vnf_binding_instance_dict(widget)
    group = widget.drag_group
    if _vnf_bi_type(group) is not renpy.display.dragdrop.DragGroup or not _vnf_drag_methods_native(group):
        return None, "unsupported_drag_group"
    if getattr(group, "sensitive", True) is not True:
        return None, "insensitive_drag_group"
    children = _vnf_binding_instance_dict(group).get("children")
    if not _vnf_is_sequence(children) or not 1 <= len(children) <= 32:
        return None, "unsupported_drag_group"
    members = _VNF_NATIVE_LIST_TYPE()
    for child in children:
        if _vnf_bi_type(child) is not renpy.display.dragdrop.Drag or not _vnf_drag_methods_native(child):
            return None, "unsupported_drag_group_child"
        fields = _vnf_binding_instance_dict(child)
        focus_mask = child.style.focus_mask
        if (child.drag_group is not group
                or fields.get("drag_joined") is not _vnf_runtime.drag_default_joined
                or not _vnf_key_same_function(fields.get("drag_joined"), _vnf_runtime.drag_default_joined_function)
                or not _vnf_drag_endpoint_child(fields)
                or child.style.child is not None
                or (focus_mask is not None and focus_mask is not True)
                or not _vnf_drag_passive(fields.get("child"))):
            return None, "unsupported_drag_child"
        flags = ("draggable", "droppable") if _vnf_runtime.drag_sdk6 else ("draggable", "droppable", "mouse_drop")
        if _vnf_bi_any(_vnf_bi_type(fields.get(key)) is not bool for key in flags):
            return None, "unsupported_drag_configuration"
        if _vnf_runtime.drag_sdk6 and _vnf_bi_any(fields.get(key) is not None for key in
                ("mouse_drop", "dragging", "activated", "alternate", "drop_allowable")):
            return None, "unsupported_drag_configuration"
        handle = fields.get("drag_handle")
        if (_vnf_bi_type(handle) is not tuple or len(handle) != 4
                or not _vnf_bi_all(_vnf_slider_number(v) for v in handle)
                or handle != (0.0, 0.0, 1.0, 1.0)):
            return None, "unsupported_drag_handle"
        if (fields.get("drag_offscreen", False) is not False
                or _vnf_bi_type(fields.get("drag_raise")) is not bool
                or not _vnf_bi_any(_vnf_bi_type(fields.get("drag_name")) is kind for kind in (str, bytes, _vnf_bi_type(u"")))):
            return None, "unsupported_drag_configuration"
        geometry = tuple(fields.get(key) for key in ("x", "y", "w", "h"))
        if not _vnf_bi_all(_vnf_slider_number(v) for v in geometry) or geometry[2] <= 0 or geometry[3] <= 0:
            return None, "drag_geometry_unavailable"
        # Callback references are captured by identity, not invoked or
        # serialized. Rebuilt callback objects require a fresh publication.
        callbacks = tuple(fields.get(key) for key in
            ("dragging", "dragged", "dropped", "clicked", "hovered", "unhovered", "drop_allowable"))
        if fields.get("activated") is not None or fields.get("alternate") is not None:
            return None, "unsupported_drag_activation"
        members.append((child, geometry, callbacks, fields.get("draggable"),
                        fields.get("droppable"), False if _vnf_runtime.drag_sdk6 else fields.get("mouse_drop"),
                        fields.get("drag_name"), fields.get("drag_raise"), fields.get("drag_offscreen"),
                        focus_mask))
    if not _vnf_bi_any(record[0] is widget for record in members):
        return None, "drag_owner_unavailable"
    roles = _VNF_NATIVE_LIST_TYPE()
    if raw.get("draggable"): roles.append("drag_source")
    if raw.get("droppable"): roles.append("drop_target")
    if not roles:
        return None, "drag_has_no_role"
    minimum = _vnf_binding_instance_dict(group).get("min_overlap", 0)
    if not _vnf_slider_number(minimum):
        return None, "unsupported_drag_configuration"
    return _VNF_NATIVE_DICT_TYPE(widget=widget, group=group, owner=owner,
        members=tuple(members), roles=tuple(roles),
        min_overlap=minimum), None

def _vnf_drag_same(before, after, geometry=True):
    if _vnf_bi_any(before[key] is not after[key] for key in ("widget", "group", "owner")):
        return False
    if (before["roles"] != after["roles"] or before["min_overlap"] != after["min_overlap"]
            or len(before["members"]) != len(after["members"])):
        return False
    for left in before["members"]:
        right = _vnf_bi_next((entry for entry in after["members"] if entry[0] is left[0]), None)
        if right is None:
            return False
        if left[0] is not right[0] or left[3:] != right[3:]:
            return False
        if geometry and left[1] != right[1]:
            return False
        if _vnf_bi_any(a is not b for a, b in _vnf_bi_zip(left[2], right[2])):
            return False
    return True

def _vnf_drag_owner_scope_current(operation):
    return (operation["enabled_token"] is _vnf_runtime.poll_enabled_token
        and operation["context"] is renpy.game.context()
        and operation["timeline"] == _vnf_runtime.timeline_serial
        and operation["client"] is _vnf_client and not _vnf_client._closed)

def _vnf_drag_scope_current(operation):
    return vnf_player.enabled and _vnf_drag_owner_scope_current(operation)

def _vnf_drag_readback(operation):
    # A callback may retire the gesture from inside its own invocation.
    # Its observation has no return/exception yet, and the outbox runs on
    # another thread. Freeze only completed, bounded wire records; never
    # let a later callback return mutate an already queued receipt.
    callbacks = _VNF_NATIVE_LIST_TYPE()
    callback_status = operation["callback_status"]
    for observation in operation["callbacks"]:
        if observation.get("status") not in ("returned", "raised"):
            callback_status = "truncated"
            continue
        snapshot = _VNF_NATIVE_DICT_TYPE(observation)
        snapshot["source_control_ids"] = _VNF_NATIVE_LIST_TYPE(observation["source_control_ids"])
        if "return_value" in observation:
            snapshot["return_value"] = _VNF_NATIVE_DICT_TYPE(observation["return_value"])
        callbacks.append(snapshot)
    result = _VNF_NATIVE_DICT_TYPE(source_control_id=operation["source_control_id"],
        target_control_id=operation["target_control_id"], coordinate_space="draggroup_local",
        computed_target_status=operation.get("computed_target_status", "unavailable"),
        callback_observations=callbacks,
        callback_observation_status=callback_status, readback_status="unavailable")
    # Positions the bridge schema cannot carry are left out, not sent.
    if _vnf_bi_all(_vnf_wire_number(v) for v in operation["initial_position"]):
        result["initial_position"] = list(operation["initial_position"])
    if operation.get("computed_target_control_id") is not None:
        result["computed_target_control_id"] = operation["computed_target_control_id"]
    for key, widget in (("target_label", operation.get("target")),
                        ("computed_target_label", operation.get("computed_target"))):
        fields = _vnf_binding_instance_dict(widget)
        label = fields.get("drag_name") if fields is not None else None
        if _vnf_bi_any(_vnf_bi_type(label) is kind for kind in (str, bytes, _vnf_bi_type(u""))):
            result[key] = _vnf_text(label)[:512]
    facts, reason = (None, "drag_owner_unavailable")
    if _vnf_drag_scope_current(operation):
        try:
            facts, reason = _vnf_drag_live(operation["source_locator"], geometry=False, rendered=False)
        except Exception:
            pass
    if facts is not None and reason is None:
        source = operation["source"]
        position = (source.x, source.y)
        # A dragged/dropped callback may snap() the piece elsewhere (back
        # home). snap() only sets a target; x/y stay at the drop point
        # until the animation runs, so they are not a final position.
        target = (getattr(source, "target_x", None), getattr(source, "target_y", None))
        snapping = (bool(getattr(source, "snapping", False))
                    or getattr(source, "target_at_delay", None) not in (None, 0)
                    or (target[0] is not None and _vnf_slider_number(target[0])
                        and _vnf_slider_number(target[1]) and tuple(target) != position))
        if snapping:
            # The schema's readback statuses are observed/unavailable.
            result.update(readback_status="unavailable", readback_reason="drag_snap_in_progress")
        elif _vnf_bi_all(_vnf_wire_number(v) for v in position):
            result.update(readback_status="observed", final_position=list(position))
    if result["readback_status"] == "unavailable" and "readback_reason" not in result:
        result["readback_reason"] = "drag_owner_unavailable"
    return result

def _vnf_drag_progress(operation, phase):
    operation["phase"] = phase
    receipt = _vnf_receipt(command="act", _owner=operation, operation="drag",
        interaction_type="drag", resolved_as="input", success=True, execution_pending=True,
        drag_phase=phase, source_control_id=operation["source_control_id"],
        target_control_id=operation["target_control_id"],
        input_started=operation["input_started"], press_delivered=operation["pressed"],
        movement_observed=operation["moved"], release_delivered=operation["released"], retry_safe=False)
    # Cached as pending; a terminal receipt is never replaced by it.
    _vnf_publish_command_result(operation["nonce"], receipt, operation["client"].push_event)

def _vnf_drag_cleanup_widgets(operation):
    """Fresh retained-owner proof, with no global pointer/claim mutation."""
    facts, reason = _vnf_drag_live(operation["source_locator"], geometry=False, rendered=False)
    if facts is None or reason is not None:
        return "owner_gone" if reason in ("drag_owner_unavailable", "drag_group_unavailable") else "unconfirmed"
    source = operation["source"]
    last_drop = source.last_drop
    source.grab_x = source.grab_y = None
    source.drag_moved = False
    if not _vnf_runtime.drag_sdk6:
        source.click_time = None
    source.last_drop = None
    focused = renpy.display.focus.get_focused()
    if source is not focused:
        source.set_style_prefix("idle_", True)
    if last_drop is not None and _vnf_bi_any(member[0] is last_drop for member in facts["members"]):
        if last_drop is not focused:
            last_drop.set_style_prefix("idle_", True)
    return "retained"

def _vnf_drag_cleanup(operation, retained):
    """Release globals even when retained-widget proof or cleanup fails."""
    pg, mouse = _vnf_runtime.drag_pygame, _vnf_runtime.drag_mouse
    operation["active"] = False
    status = "not_needed" if operation.get("native_complete") else "owner_gone"
    try:
        grab = renpy.display.focus.get_grab()
        if grab is not None and grab is not operation["source"]:
            status = "foreign_preserved"
        else:
            if grab is operation["source"]:
                renpy.display.focus.set_grab(None)
            if retained and _vnf_drag_owner_scope_current(operation):
                status = _vnf_agent_callback(lambda: _vnf_drag_cleanup_widgets(operation),
                    operation.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE()))
    except Exception:
        status = "unconfirmed"
    finally:
        # Each release is independent: an event backend failure must not
        # strand another claim or leave the virtual pointer pressed.
        try:
            mouse.mouse_pos = operation["original_pointer"]
            mouse.mouse_buttons[:] = operation["original_buttons"]
        except Exception:
            status = "unconfirmed"
        try:
            pg.event.clear(_vnf_runtime.drag_event_type)
            interface = renpy.game.interface
            for field in ("pushed_event", "last_event"):
                if field == "last_event" and operation.get("released"):
                    continue  # Preserve the real release as native last_event.
                event = getattr(interface, field, None)
                if getattr(event, "_vnf_drag_token", None) is operation["token"]:
                    setattr(interface, field, None if field == "pushed_event" else pg.event.Event(pg.NOEVENT))
        except Exception:
            status = "unconfirmed"
        try:
            _vnf_release_mouse_claim(operation["claim_owner"])
        except Exception:
            status = "unconfirmed"
        try:
            if operation["event_was_blocked"]:
                pg.event.set_blocked(_vnf_runtime.drag_event_type)
            else:
                pg.event.set_allowed(_vnf_runtime.drag_event_type)
            if not operation["event_was_member"]:
                renpy.display.core.ALL_EVENTS.discard(_vnf_runtime.drag_event_type)
        except Exception:
            status = "unconfirmed"
    operation["cleanup_status"] = status
    return status

def _vnf_drag_interact():
    _vnf_runtime.choice_viewport_cache = None
    _vnf_runtime.drag_interaction_serial += 1
    operation = _vnf_runtime.drag_operation
    if operation is None:
        return
    same_context = operation["context"] is renpy.game.context()
    if not same_context:
        if (operation["timeline"] == _vnf_runtime.timeline_serial
                and _vnf_bi_any(context is operation["context"] for context in renpy.game.contexts)):
            _vnf_runtime.drag_deferred_cleanup.append(operation)
        _vnf_drag_finish(operation, "drag_context_changed", retained=False)
    # A same-context interaction restart is not a new owner. Native focus
    # retains the grab, and the next rendered frame re-proves the exact
    # widgets, bindings, geometry, timeline and grab before another phase.
    # Context changes above still retire immediately; no pointer is moved
    # and no pending native phase is replayed here.

def _vnf_drag_clean_returned_owners():
    remaining = _VNF_NATIVE_LIST_TYPE()
    for operation in _vnf_runtime.drag_deferred_cleanup:
        if operation["timeline"] != _vnf_runtime.timeline_serial:
            continue
        if operation["context"] is not renpy.game.context():
            if _vnf_bi_any(context is operation["context"] for context in renpy.game.contexts):
                remaining.append(operation)
            continue
        status = "unconfirmed"
        try:
            if renpy.display.focus.get_grab() is None:
                status = _vnf_agent_callback(lambda: _vnf_drag_cleanup_widgets(operation),
                    operation.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE()))
        except Exception:
            pass
        if status != "retained":
            # A parent can return before its rebuilt frame is available.
            # Never release an old global pointer claim over a newer one.
            until = operation.setdefault("cleanup_deadline", _vnf_time_monotonic() + 2.0)
            if _vnf_time_monotonic() < until:
                remaining.append(operation)
                renpy.display.render.redraw(operation["source"], 0.02)
            else:
                _vnf_log("Deferred drag widget cleanup remained unconfirmed after parent return.")
    _vnf_runtime.drag_deferred_cleanup = remaining

def _vnf_drag_finish(operation, reason=None, retained=True):
    if operation.get("terminal"):
        return
    operation["terminal"] = True
    completed = reason is None and operation["released"]
    operation["native_complete"] = completed
    # Native dragging invokes game callbacks after moving the widget, but
    # before our event wrapper can acknowledge that motion. A callback may
    # disable the shim or enter another context at this exact boundary.
    if operation.get("dispatching") and operation.get("pressed"):
        try:
            fields = _vnf_binding_instance_dict(operation["source"])
            position = (fields.get("x"), fields.get("y"))
            if _vnf_bi_all(_vnf_slider_number(value) for value in position):
                operation["moved"] = operation["moved"] or position != operation["initial_position"]
        except Exception:
            pass  # Missing final evidence must not strand global cleanup.
    # Read geometry before cleanup; cleanup preserves partial position.
    try:
        readback = _vnf_drag_readback(operation)
    except Exception:
        readback = dict(source_control_id=operation["source_control_id"],
            target_control_id=operation["target_control_id"], readback_status="unavailable",
            readback_reason="drag_readback_failed", computed_target_status="unavailable",
            callback_observations=[], callback_observation_status="unavailable")
    finally:
        cleanup = _vnf_drag_cleanup(operation, retained and not completed)
    applied = operation["input_started"]
    if reason is None and not completed:
        reason = "drag_release_not_taken"  # The grab outlived the release.
    receipt = _vnf_receipt(command="act", _owner=operation, operation="drag",
        interaction_type="drag", resolved_as="input", success=completed,
        execution_pending=False, outcome="completed" if completed else
            "observation_unconfirmed" if operation["released"] else "cancelled" if applied else "refused",
        drag_phase="completed" if completed else "cancelled",
        input_started=applied, press_delivered=operation["pressed"],
        movement_observed=operation["moved"], release_delivered=operation["released"],
        gesture_completed=completed, execution_applied=applied, retry_safe=not applied,
        cleanup_status=cleanup, drag_render_pending=completed)
    receipt.update(readback)
    if completed and readback.get("computed_target_status") in ("observed", "none"):
        receipt["target_matched"] = (readback.get("computed_target_control_id")
            == operation["target_control_id"])
    if reason is not None:
        # A callback jump follows a delivered release: the game acted, but
        # that does not prove the intended drop took effect.
        receipt.update(reason=reason, cancellation_reason=reason,
            error=("The drop was delivered and the game moved elsewhere; whether the intended drop "
                   "took effect is not confirmed. Read state before another action; do not retry blindly."
                   if reason == "drag_control_flow" and operation["released"] else
                   "The drag stopped after native input. Read state before another action; do not retry blindly."
                   if applied else "The drag was refused before native input. Read state again."))
    if operation.get("external_urls"):
        receipt.update(_vnf_observed_external_result(operation["external_urls"], error=receipt.get("error")))
    if completed:
        operation["render_floor"] = _vnf_runtime.drag_frame_serial
        operation["readback"] = readback
        _vnf_runtime.drag_render_pending = operation
    try:
        if reason == "drag_disabled" and not vnf_player.enabled:
            deliver = lambda event: operation["client"]._push_disabled_drag_terminal(event, operation)
        else:
            deliver = operation["client"].push_event
        _vnf_publish_command_result(operation["nonce"], receipt, deliver)
    finally:
        if _vnf_runtime.drag_operation is operation:
            _vnf_runtime.drag_operation = None
    _vnf_runtime._vnf_last_visible_scrape_hash = None

def _vnf_drag_retire(reason, retained=False):
    operation = _vnf_runtime.drag_operation
    if operation is not None:
        _vnf_drag_finish(operation, reason, retained)
    pending = _vnf_runtime.drag_render_pending
    if pending is None:
        return
    # A completed drag still waiting for its frame settles as unconfirmed.
    # Disabled/retired shims send nothing new, as for a pending click.
    pending.setdefault("render_loss_reason", "timeline_superseded" if not retained else reason)
    if (not vnf_player.enabled or pending["client"] is not _vnf_client
            or getattr(_vnf_client, "_closed", False)):
        _vnf_runtime.drag_render_pending = None
        return
    _vnf_drag_render_unconfirmed(pending)

def _vnf_drag_render_unconfirmed(operation):
    receipt = _vnf_receipt(command="act", _owner=operation, operation="drag",
        interaction_type="drag", resolved_as="input", success=False, execution_pending=False,
        outcome="observation_unconfirmed", drag_phase="completed", input_started=True,
        press_delivered=True, movement_observed=operation["moved"], release_delivered=True,
        gesture_completed=True, execution_applied=True, retry_safe=False, drag_render_pending=False,
        cleanup_status=operation["cleanup_status"], reason="drag_render_unconfirmed",
        error="The native drag completed but its next frame could not be confirmed. Do not repeat it blindly.")
    if operation.get("render_loss_reason"):
        receipt["observation_reason"] = operation["render_loss_reason"]
    receipt.update(_vnf_drag_readback(operation))
    # Replaces the cached render-pending success once the outbox
    # takes it, so a redelivered nonce replays this outcome.
    # Retried each tick until the outbox takes it.
    if _vnf_publish_command_result(operation["nonce"], receipt,
            lambda event: operation["client"].push_event(event, return_item=True),
            retried=True) is not None:
        _vnf_runtime.drag_render_pending = None

def _vnf_drag_render_ready():
    operation = _vnf_runtime.drag_render_pending
    if operation is None:
        return None
    if (not operation.get("render_loss_reason") and _vnf_drag_scope_current(operation)
            and _vnf_focus_snapshot_is_current()
            and _vnf_runtime.drag_frame_serial > operation["render_floor"]):
        return operation
    if (operation.get("render_loss_reason") or _vnf_time_monotonic() >= operation["deadline"]
            or not _vnf_drag_scope_current(operation)):
        _vnf_drag_render_unconfirmed(operation)
    return None

def _vnf_drag_tagged(event):
    return event is not None and getattr(event, "_vnf_drag_token", None) is not None

def _vnf_drag_event_current(event, operation):
    return (operation is not None and operation["active"] and _vnf_drag_scope_current(operation)
        and getattr(event, "_vnf_drag_token", None) is operation["token"]
        and operation["pending"] is not None
        and getattr(event, "_vnf_drag_sequence", None) == operation["pending"]["sequence"])

def _vnf_drag_decode(interface, event, consume):
    try:
        return _vnf_drag_decode_checked(interface, event, consume)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        _vnf_fail_drag_hook(error)
        # Retired synthetic input is consumed, real player input survives.
        return None if getattr(event, "_vnf_drag_token", None) is not None else event

def _vnf_fail_drag_hook(error):
    _vnf_log(u"Drag observer failed: {}".format(_vnf_text(error)))
    operation = _vnf_runtime.drag_operation
    if operation is None:
        return
    try:
        _vnf_engine_entry(_vnf_drag_finish, operation, "drag_observer_failed", retained=False)
    finally:
        if _vnf_runtime.drag_operation is operation:
            _vnf_engine_entry(_vnf_drag_cleanup, operation, False)
            _vnf_runtime.drag_operation = None

def _vnf_drag_decode_checked(interface, event, consume):
    if event is None:
        return None
    pg = _vnf_runtime.drag_pygame
    operation = _vnf_runtime.drag_operation
    envelope = event.type == _vnf_runtime.drag_event_type
    if envelope or _vnf_drag_tagged(event):
        if not _vnf_drag_event_current(event, operation):
            if interface.pushed_event is event: interface.pushed_event = None
            return None
        pending = operation["pending"]
        if consume and pending["consumed"]:
            return None
        if consume:
            if not _vnf_drag_grab_current(operation):
                _vnf_drag_finish(operation, _vnf_drag_grab_loss_reason(), retained=True)
                return None
            if pending["type"] == pg.MOUSEBUTTONDOWN and renpy.display.focus.get_focused() is not operation["source"]:
                _vnf_drag_finish(operation, "drag_source_focus_changed", retained=True)
                return None
            for locator in (operation["source_locator"], operation["target_locator"]):
                facts, reason = _vnf_drag_live(locator, geometry=not operation["pressed"])
                if reason is not None:
                    _vnf_drag_finish(operation, reason, retained=True)
                    return None
            if not _vnf_drag_geometry_current(operation):
                _vnf_drag_finish(operation, "drag_target_moved", retained=True)
                return None
        decoded = pending.get("decoded")
        if decoded is None:
            payload = _VNF_NATIVE_DICT_TYPE(pending["payload"])
            payload.update(_vnf_drag_token=operation["token"], _vnf_drag_sequence=pending["sequence"])
            decoded = pg.event.Event(pending["type"], **payload)
            pending["decoded"] = decoded
        if interface.pushed_event is event:
            interface.pushed_event = decoded
        if consume:
            pending["consumed"] = True
            operation["input_started"] = True
            mouse = _vnf_runtime.drag_mouse
            mouse.mouse_pos = tuple(pending["payload"]["pos"])
            if decoded.type == pg.MOUSEBUTTONDOWN: mouse.mouse_buttons[0] = 1
            if decoded.type == pg.MOUSEBUTTONUP: mouse.mouse_buttons[0] = 0
            interface.last_event = decoded
        return decoded
    if operation is not None and event.type in _vnf_runtime.drag_pointer_types:
        # This runs before testmouse substitutes coordinates, including a
        # foreign motion already queued when our mask claim was acquired.
        _vnf_drag_finish(operation, "player_pointer_takeover", retained=True)
    return event

def _vnf_drag_peek(interface, *args, **kwargs):
    return _vnf_drag_decode(interface, _vnf_runtime.drag_originals["peek"](interface, *args, **kwargs), False)

def _vnf_drag_read(interface, kind, args, kwargs):
    _vnf_runtime.drag_ledger = None
    event = _vnf_runtime.drag_originals[kind](interface, *args, **kwargs)
    event = _vnf_drag_decode(interface, event, True)
    if event is None:
        event = _vnf_runtime.drag_pygame.event.Event(_vnf_runtime.drag_pygame.NOEVENT)
    interface.last_event = event
    operation = _vnf_runtime.drag_operation
    if (_vnf_runtime.drag_sdk8 and operation is not None and _vnf_drag_tagged(event)
            and event.type == _vnf_runtime.drag_pygame.MOUSEMOTION):
        _vnf_runtime.drag_ledger = _VNF_NATIVE_DICT_TYPE(head=event, context=renpy.game.context(),
            token=operation["token"], timeline=operation["timeline"],
            interaction=_vnf_runtime.drag_interaction_serial,
            delta=tuple(event.rel), carry=(renpy.display.core.relx, renpy.display.core.rely),
            coalesced=False, corrected=False, survivor=None)
    return event

def _vnf_drag_poll(interface, *args, **kwargs):
    return _vnf_drag_read(interface, "poll", args, kwargs)

def _vnf_drag_wait(interface, *args, **kwargs):
    return _vnf_drag_read(interface, "wait", args, kwargs)

def _vnf_drag_ledger_scope(frame, ledger):
    return (ledger is not None and _vnf_runtime.drag_sdk8
        and frame.f_code is _vnf_runtime.drag_core_code
        and frame.f_locals.get("self") is renpy.game.interface
        and ledger["context"] is renpy.game.context()
        and ledger["timeline"] == _vnf_runtime.timeline_serial
        and ledger["interaction"] == _vnf_runtime.drag_interaction_serial)

def _vnf_drag_containment_failed(reason):
    _vnf_runtime.drag_containment_failure = reason
    _vnf_runtime.drag_backend_ready = False
    _vnf_log("Drag containment contract failed: " + reason + "; drag controls are now read-only.")
    _vnf_drag_retire(reason, retained=True)

def _vnf_drag_get(*args, **kwargs):
    ledger = _vnf_runtime.drag_ledger
    caller = _vnf_sys_mod._getframe(2)  # past the reload delegate
    boundary = (_vnf_drag_ledger_scope(caller, ledger) and caller.f_lineno == 3149
        and args == (_vnf_runtime.drag_pygame.MOUSEMOTION,)
        and caller.f_locals.get("ev") is ledger["head"])
    events = _vnf_runtime.drag_originals["get"](*args, **kwargs)
    operation = _vnf_runtime.drag_operation
    if operation is not None and _vnf_bi_any(event.type in _vnf_runtime.drag_pointer_types
            and not _vnf_drag_tagged(event) for event in events):
        _vnf_drag_finish(operation, "player_pointer_takeover", retained=True)
    kept = []
    for event in events:
        if _vnf_drag_tagged(event) and not _vnf_drag_event_current(event, _vnf_runtime.drag_operation):
            continue
        kept.append(event)
    if boundary:
        ledger["coalesced"] = True
        ledger["survivor"] = kept[-1] if kept else ledger["head"]
        expected = tuple(ledger["carry"][i] + ledger["delta"][i] for i in (0, 1))
        if (renpy.display.core.relx, renpy.display.core.rely) != expected:
            # Exact source/method guard prevents this engine shape from
            # being admitted. Never guess an accumulator correction.
            _vnf_drag_containment_failed("drag_accumulator_unproven")
        elif not _vnf_drag_event_current(ledger["head"], _vnf_runtime.drag_operation):
            renpy.display.core.relx -= ledger["delta"][0]
            renpy.display.core.rely -= ledger["delta"][1]
            ledger["corrected"] = True
    return kept

def _vnf_drag_controller(event):
    ledger = _vnf_runtime.drag_ledger
    if _vnf_drag_tagged(event) and not _vnf_drag_event_current(event, _vnf_runtime.drag_operation):
        if _vnf_runtime.drag_sdk8 and event.type == _vnf_runtime.drag_pygame.MOUSEMOTION:
            proven = (_vnf_drag_ledger_scope(_vnf_sys_mod._getframe(2), ledger)
                and ledger["head"] is event and ledger["survivor"] is event
                and ledger["coalesced"] and ledger["corrected"]
                and tuple(event.rel) == ledger["carry"]
                and (renpy.display.core.relx, renpy.display.core.rely) == (0, 0))
            if proven:
                renpy.display.core.relx, renpy.display.core.rely = ledger["carry"]
            else:
                _vnf_drag_containment_failed("drag_foreign_carry_unproven")
        _vnf_runtime.drag_ledger = None
        return None
    _vnf_runtime.drag_ledger = None
    return _vnf_runtime.drag_originals["controller"](event)

def _vnf_drag_return_value(value):
    if value is None: return _VNF_NATIVE_DICT_TYPE(type="none")
    if _vnf_bi_type(value) is bool: return _VNF_NATIVE_DICT_TYPE(type="bool", value=value)
    if _vnf_bi_type(value) in (_vnf_bi_type(0), _vnf_bi_type(2 ** 80)) and _vnf_wire_number(value):
        return _VNF_NATIVE_DICT_TYPE(type="int", value=value)
    if _vnf_bi_type(value) is float and _vnf_wire_number(value): return _VNF_NATIVE_DICT_TYPE(type="float", value=value)
    if _vnf_bi_any(_vnf_bi_type(value) is cls for cls in (str, bytes, _vnf_bi_type(u""))):
        return _VNF_NATIVE_DICT_TYPE(type="str", value=_vnf_text(value)[:512])
    return _VNF_NATIVE_DICT_TYPE(type="opaque")

def _vnf_drag_observe_run(action, *args, **kwargs):
    operation = _vnf_runtime.drag_operation
    name = None
    if operation is not None and operation.get("dispatching"):
        release = operation["pending"]["type"] == _vnf_runtime.drag_pygame.MOUSEBUTTONUP
        candidates = (("dropped",) if args and args[0] is operation.get("computed_target")
                      else ("dragged",) if release and len(args) == 2 else ("dragging",))
        for candidate in candidates:
            if action is getattr(operation["source"] if candidate != "dropped" else
                    operation.get("computed_target"), candidate, None) and action is not None:
                name = candidate
                break
    record = None
    if name is not None:
        # Entering a native release callback proves delivery even if that
        # callback disables the shim before Drag.event returns. It does
        # not prove callback completion or a successful gesture.
        if release and name in ("dragged", "dropped"):
            operation["released"] = True
        if len(operation["callbacks"]) < 32:
            record = _VNF_NATIVE_DICT_TYPE(name=name,
                source_control_ids=_VNF_NATIVE_LIST_TYPE((operation["source_control_id"],)))
            target_id = operation.get("computed_target_control_id")
            if target_id is not None: record["target_control_id"] = target_id
            operation["callbacks"].append(record)
        else:
            operation["callback_status"] = "truncated"
    try:
        if (operation is not None and operation.get("dispatching")
                and operation.get("external_urls") is not None
                and operation["external_urls"] is getattr(_vnf_runtime, "agent_action_urls", None)
                and getattr(_vnf_runtime, "agent_action_scope", None)
                    is getattr(_vnf_runtime, "native_dismiss_scope", None)
                and getattr(vnf_player, "external_links", "return") != "open"):
            urls = _vnf_external_action_urls(action)
            if urls:
                operation["external_urls"].extend(urls)
                raise _VNFExternalLinkReturned(urls, uncertain=True)
        result = _vnf_runtime.drag_originals["run"](action, *args, **kwargs)
    except BaseException as error:
        if record is not None:
            record.update(status="raised", exception_type=_vnf_bi_type(error).__name__)
        raise
    else:
        if record is not None:
            record.update(status="returned", return_value=_vnf_drag_return_value(result))
        return result

def _vnf_drag_observe_drop(group, method, args, kwargs):
    result = _vnf_runtime.drag_originals[method](group, *args, **kwargs)
    operation = _vnf_runtime.drag_operation
    if operation is not None and operation.get("dispatching") and group is operation["group"]:
        operation["computed_target"] = result
        operation["computed_target_status"] = "none" if result is None else "unavailable"
        operation.pop("computed_target_control_id", None)
        for widget, control_id in operation["control_ids"]:
            if widget is result:
                operation["computed_target_status"] = "observed"
                operation["computed_target_control_id"] = control_id
                break
    return result

def _vnf_drag_get_best_drop(group, *args, **kwargs):
    return _vnf_drag_observe_drop(group, "get_best_drop", args, kwargs)

def _vnf_drag_get_drop_at(group, *args, **kwargs):
    return _vnf_drag_observe_drop(group, "get_drop_at", args, kwargs)

def _vnf_drag_native_event(widget, event, x, y, st):
    operation = _vnf_runtime.drag_operation
    owned = (operation is not None and widget is operation["source"]
             and _vnf_drag_event_current(event, operation))
    native = _vnf_runtime.drag_originals["drag_event"]
    if not owned:
        return native(widget, event, x, y, st)
    operation["dispatching"] = True
    urls = operation.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE())
    failed = True
    active_error = None
    try:
        result = _vnf_agent_callback(lambda: native(widget, event, x, y, st), urls)
        failed = False
        return result
    except _VNFExternalLinkReturned as error:
        active_error = error
        return None
    except BaseException as error:
        # Python 2 does not expose a propagating exception through
        # sys.exc_info() in finally. Keep this call's exception explicitly,
        # also avoiding an unrelated exception active in our caller.
        active_error = error
        raise
    finally:
        if isinstance(active_error, renpy.display.core.IgnoreEvent):
            failed = False
        operation["dispatching"] = False
        pg = _vnf_runtime.drag_pygame
        pending = operation["pending"]
        pending["acknowledged"] = True
        if event.type == pg.MOUSEBUTTONDOWN:
            operation["pressed"] = renpy.display.focus.get_grab() is widget
        elif event.type == pg.MOUSEMOTION and operation["pressed"]:
            operation["moved"] = operation["moved"] or (widget.x, widget.y) != operation["initial_position"]
        elif event.type == pg.MOUSEBUTTONUP:
            operation["released"] = renpy.display.focus.get_grab() is not widget
        if isinstance(active_error, _VNFExternalLinkReturned):
            _vnf_drag_finish(operation, "drag_external_link_returned", retained=True)
        elif event.type == pg.MOUSEBUTTONUP:
            reason = ("drag_control_flow" if _vnf_native_exit_ran(active_error)
                      else "drag_callback_exception") if failed else None
            _vnf_drag_finish(operation, reason,
                             retained=not failed)
        if failed and not operation["terminal"]:
            # IgnoreEvent is ordinary drag event consumption, not a
            # callback exception. A successful press/grab proves it.
            if not isinstance(active_error, renpy.display.core.IgnoreEvent):
                _vnf_drag_finish(operation, "drag_native_exception", retained=False)

def _vnf_drag_source_hash(source):
    import hashlib
    # Source pins describe Python text, independent of checkout newline
    # conversion. Other whitespace and every executable byte stay pinned.
    return hashlib.sha256(source.replace(b"\r\n", b"\n")).hexdigest()

def _vnf_reload_delegate(callback, original):
    """Keep native entry points callable on the SDK's parse-error screen."""
    def dispatch(*args, **kwargs):
        if globals().get("_vnf_runtime") is None:
            return original(*args, **kwargs)
        return callback(*args, **kwargs)
    return dispatch

def _vnf_drag_initialize():
    if _vnf_runtime.drag_initialized:
        return _vnf_runtime.drag_backend_ready
    _vnf_runtime.drag_initialized = True
    installed = []
    try:
        import renpy.test.testmouse as drag_mouse
        pg = renpy.display.behavior.pygame
        engine_package = _vnf_sys_mod.modules["renpy"]
        version = engine_package.version_only
        _vnf_runtime.drag_sdk6 = version == "6.99.12.4.2187"
        sources = _VNF_DRAG_ENGINE_SOURCES.get(version)
        if sources is None:
            _vnf_runtime.drag_initialization_failure = "drag_engine_version_unproven"
            return False
        # Store's `renpy` is the exports namespace on modern engines, whose
        # __file__ lives in renpy/exports rather than the package root.
        root = _vnf_os_module.path.dirname(engine_package.__file__)
        for path, digest in sources.items():
            with _vnf_bi_open(_vnf_os_module.path.join(root, path[6:]), "rb") as stream:
                if _vnf_drag_source_hash(stream.read()) != digest:
                    _vnf_runtime.drag_initialization_failure = "drag_engine_source_changed"
                    return False
        originals = _VNF_NATIVE_DICT_TYPE()
        bindings = (
            ("peek", renpy.display.core.Interface, "event_peek", _vnf_drag_peek),
            ("poll", renpy.display.core.Interface, "event_poll", _vnf_drag_poll),
            ("wait", renpy.display.core.Interface, "event_wait", _vnf_drag_wait),
            ("get", pg.event, "get", _vnf_drag_get),
            ("controller", renpy.display.controller, "event", _vnf_drag_controller),
            ("drag_event", renpy.display.dragdrop.Drag, "event", _vnf_drag_native_event),
            ("run", renpy.display.dragdrop, "run", _vnf_drag_observe_run),
            ("get_best_drop", renpy.display.dragdrop.DragGroup, "get_best_drop", _vnf_drag_get_best_drop),
            ("get_drop_at", renpy.display.dragdrop.DragGroup, "get_drop_at", _vnf_drag_get_drop_at))
        if _vnf_runtime.drag_sdk6:
            bindings = tuple(row for row in bindings if row[0] != "get_drop_at")
        for key, target, name, wrapper in bindings:
            registry_key = ("drag.Drag.event" if key == "drag_event" else
                "drag.DragGroup." + key if key in ("get_best_drop", "get_drop_at") else "drag." + key)
            originals[key] = _vnf_save_original(registry_key, target, name)
        # These patches can outlive the store on Shift+R. Keep the
        # original in a closure, independent of both store and ledger.
        bindings = tuple((key, target, name, _vnf_reload_delegate(wrapper, originals[key]))
                         for key, target, name, wrapper in bindings)
        _vnf_runtime.drag_originals = originals
        _vnf_runtime.drag_hooks = bindings
        _vnf_runtime.drag_original_fingerprints = _VNF_NATIVE_DICT_TYPE(
            (key, _vnf_key_function(value)) for key, value in originals.items())
        _vnf_runtime.drag_hook_fingerprints = tuple(_vnf_key_function(row[3]) for row in bindings)
        _vnf_runtime.drag_pygame = pg
        _vnf_runtime.drag_mouse = drag_mouse
        _vnf_runtime.drag_sdk8 = version == "8.5.2.26010301"
        _vnf_runtime.drag_core_fingerprint = _vnf_key_function(renpy.display.core.Interface.interact_core)
        _vnf_runtime.drag_core_code = _vnf_runtime.drag_core_fingerprint[1]
        _vnf_runtime.drag_event_type = pg.event.register("VNFLIGHT_PRIVATE_DRAG_V16")
        _vnf_runtime.drag_pointer_types = (pg.MOUSEMOTION, pg.MOUSEBUTTONDOWN, pg.MOUSEBUTTONUP)
        for key, target, name, wrapper in bindings:
            setattr(target, name, wrapper)
            installed.append((key, target, name, wrapper))
        _vnf_runtime.drag_backend_ready = True
        return True
    except Exception as error:
        _vnf_runtime.drag_initialization_failure = "drag_engine_initialization_failed"
        try:
            _vnf_sys_mod.stderr.write("vnflight drag initialization failed: %s: %s\n" %
                (_vnf_bi_type(error).__name__, _vnf_text(error)))
        except Exception:
            pass
        for key, target, name, wrapper in _vnf_bi_reversed(installed):
            try:
                if _vnf_key_same_function(getattr(target, name), _vnf_key_function(wrapper)):
                    original = _vnf_runtime.drag_originals[key]
                    if _vnf_bi_type(original) is _vnf_types.MethodType:
                        original = _vnf_key_function(original)[0]
                    setattr(target, name, original)
            except Exception:
                pass
        return False

def _vnf_drag_hooks_current():
    if not _vnf_runtime.drag_backend_ready or not _vnf_key_same_function(
            renpy.display.core.Interface.interact_core, _vnf_runtime.drag_core_fingerprint):
        return False
    for index, (key, target, name, wrapper) in enumerate(_vnf_runtime.drag_hooks):
        if not _vnf_key_same_function(getattr(target, name), _vnf_runtime.drag_hook_fingerprints[index]):
            return False
        original = _vnf_runtime.drag_original_fingerprints[key]
        if original[0] is not None and not _vnf_key_same_function(_vnf_runtime.drag_originals[key], original):
            return False
    return True

def _vnf_drag_route_passive(node, group, depth=0, budget=None):
    if budget is None:
        budget = [2048]
    budget[0] -= 1
    if budget[0] < 0 or _vnf_screen_depth_exceeded(depth):
        return False
    if node is group:
        return True
    if _vnf_drag_passive(node):
        return True
    if (_vnf_bi_type(node) is renpy.display.behavior.Button and _vnf_key_route_type(node) == "Button"
            and _vnf_drag_methods_native(node)):
        raw = _vnf_binding_instance_dict(node)
        return (raw is not None and raw.get("keysym") is None
            and _vnf_drag_single_child(raw)
            and raw.get("alternate_keysym") is None and not raw.get("keymap")
            and raw.get("hovered") is None and raw.get("unhovered") is None
            and _vnf_drag_nonmodal_style(node.style) and node.style.child is None
            and _vnf_key_periodic_passive(raw.get("action"))
            and _vnf_drag_passive(raw.get("child")))
    if _vnf_bi_type(node) is not renpy.display.layout.MultiBox or not _vnf_drag_methods_native(node):
        return False
    children = _vnf_binding_instance_dict(node).get("children")
    return (children is not None and len(children) <= 64
        and _vnf_bi_all(_vnf_drag_route_passive(child, group, depth + 1, budget) for child in children))

def _vnf_drag_pointer_tree(node, group, events, depth=0, budget=None, extra_passive=None):
    """Conservative whole rendered-root proof, including underlays."""
    if budget is None: budget = [2048]
    budget[0] -= 1
    if _vnf_screen_depth_exceeded(depth) or budget[0] < 0: return False
    if node is group or _vnf_drag_passive(node): return True
    if extra_passive is not None and extra_passive(node, group, events, depth, budget): return True
    if _vnf_bi_type(node) is renpy.display.im.Image or _vnf_bi_type(node) is renpy.display.im.Tile:
        # ImageBase subclasses here inherit the native inert Displayable
        # event path. This is root-route proof, not drag-child authority.
        return _vnf_drag_methods_native(node)
    if _vnf_bi_type(node) is renpy.display.image.ImageReference:
        if not _vnf_drag_methods_native(node): return False
        target = _vnf_binding_instance_dict(node).get("target")
        # Resolving a missing image may run game code; inspect only the
        # exact target already resolved by the rendered native frame.
        return target is not None and _vnf_drag_pointer_tree(target, group, events, depth + 1, budget, extra_passive)
    if _vnf_bi_type(node) is renpy.display.layout.LiveTile:
        if not _vnf_drag_methods_native(node): return False
        fields = _vnf_binding_instance_dict(node)
        children = _vnf_key_sequence(fields.get("children"))
        offsets = _vnf_key_sequence(fields.get("offsets"))
        if children is None or offsets is None: return False
        # Native Tile.render does not install event offsets. Container.event
        # returns without dispatch when those offsets and children differ.
        if len(children) != len(offsets): return True
        return _vnf_bi_all(_vnf_drag_pointer_tree(child, group, events, depth + 1, budget, extra_passive)
                   for child in children)
    kind = _vnf_key_route_type(node)
    if kind == "Keymap":
        mapping = _vnf_binding_instance_dict(node).get("keymap")
        return (_vnf_bi_type(mapping) is _VNF_NATIVE_DICT_TYPE and len(mapping) <= 128
            and not _vnf_bi_any(_vnf_key_match(event, key) for key in mapping for event in events))
    if kind == "Null": return True
    if kind == "DynamicDisplayable":
        return node.child is None or _vnf_drag_pointer_tree(node.child, group, events, depth + 1, budget, extra_passive)
    if kind == "Button": return _vnf_drag_route_passive(node, group)
    if kind == "Timer":
        timer_fields = _vnf_binding_instance_dict(node)
        state = _vnf_binding_instance_dict(timer_fields.get("state"))
        if state is not None and state.get("started") is True and state.get("next_event") is None:
            return True  # Native Timer.event returns before invoking action.
        if (_vnf_bi_type(timer_fields.get("args")) is not tuple or len(timer_fields["args"])
                or _vnf_binding_container_kind(timer_fields.get("kwargs")) != "dict"
                or len(timer_fields["kwargs"])):
            return False
        action = timer_fields.get("function")
        if _vnf_bi_type(action) is not _vnf_runtime.drag_function_type: return False
        fields = _vnf_binding_instance_dict(action)
        callback = fields.get("callable")
        return ("__call__" not in fields
            and _vnf_key_same_function(_vnf_key_class_attr(_vnf_bi_type(action), "__call__"), _vnf_runtime.drag_function_call)
            and _vnf_bi_type(fields.get("args")) is tuple and not fields["args"]
            and _vnf_binding_container_kind(fields.get("kwargs")) == "dict" and not fields["kwargs"]
            and fields.get("update_screens", False) is False
            and _vnf_bi_any(callback is globals().get(name) for name in
                ("_vnf_poller_scrape_tick", "_vnf_nvl_auto_scroll_tick",
                 "_vnf_execute_native_action_once", "_vnf_retry_pending_command")))
    if kind == "ScreenDisplayable":
        if getattr(node, "phase", None) in (renpy.display.screen.OLD, renpy.display.screen.HIDE):
            return True
        modal = getattr(node, "modal", None)
        if modal is not None and _vnf_bi_type(modal) is not bool:
            return False
        sensitive = getattr(node.screen, "sensitive", True) if node.screen is not None else None
        if not (sensitive is True or (_vnf_bi_any(_vnf_bi_type(sensitive) is cls for cls in (str, bytes, _vnf_bi_type(u"")))
                                      and _vnf_text(sensitive).strip() == "True")):
            return False
        return _vnf_drag_pointer_tree(node.child, group, events, depth + 1, budget, extra_passive)
    if kind in ("Transform", "ATLTransform"):
        if getattr(node, "hide_request", False) or not getattr(node.state, "events", True): return True
    elif kind not in ("MultiBox", "Window"):
        return False
    if kind == "Window" and not _vnf_drag_nonmodal_style(node.style):
        return False
    children = _vnf_key_sequence(getattr(node, "children", None))
    return children is not None and _vnf_bi_all(_vnf_drag_pointer_tree(child, group, events, depth + 1, budget, extra_passive)
                                        for child in children)

def _vnf_drag_pointer_route(group):
    frame = _vnf_runtime.key_event_frame
    if (frame is None or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial or not _vnf_key_maps_native()):
        return False
    prelude = _vnf_runtime.key_route_prelude
    for namespace, name, original in _vnf_runtime.key_route_functions:
        value = (_vnf_runtime.drag_originals["controller"]
            if namespace is renpy.display.controller and name == "event" else getattr(namespace, name))
        if not _vnf_key_same_function(value, original): return False
    if (renpy.display.emulator.emulator is not prelude[0]
            or renpy.display.focus.mouse_handler is not prelude[2]
            or getattr(renpy.display.interface, "touch", False)):
        return False
    pg = _vnf_runtime.drag_pygame
    events = (pg.event.Event(pg.MOUSEMOTION, pos=(0, 0), rel=(0, 0), buttons=(0, 0, 0), mod=0, test=True),
              pg.event.Event(pg.MOUSEBUTTONDOWN, pos=(0, 0), button=1, mod=0, test=True),
              pg.event.Event(pg.MOUSEBUTTONUP, pos=(0, 0), button=1, mod=0, test=True))
    local_names = ("drag_activate", "drag_deactivate", "button_ignore", "button_select", "dismiss",
                   "bar_activate", "bar_deactivate", "viewport_drag_start", "viewport_drag_end")
    if not _vnf_key_match(events[1], "drag_activate") or not _vnf_key_match(events[2], "drag_deactivate"):
        return False
    for name in prelude[5]:
        if name not in local_names and _vnf_bi_any(_vnf_key_match(event, name) for event in events):
            return False
    focused = renpy.display.focus.get_focused()
    if focused is not None and focused is not group and not _vnf_bi_any(
            focused is child for child in _vnf_binding_instance_dict(group)["children"]):
        if not _vnf_drag_route_passive(focused, group): return False
    return _vnf_drag_pointer_tree(frame[0], group, events)

def _vnf_drag_grab_current(operation):
    grab = renpy.display.focus.get_grab()
    return grab is operation["source"] if operation["pressed"] else grab is None

def _vnf_drag_grab_loss_reason():
    # A missing grab is an engine release, not evidence of another pointer.
    return "drag_grab_lost" if renpy.display.focus.get_grab() is None else "pointer_taken_over"

def _vnf_drag_contains(root, target):
    pending = [root]
    seen = _VNF_NATIVE_DICT_TYPE()
    while pending and len(seen) < 256:
        node = pending.pop()
        if node is target: return True
        if _vnf_bi_id(node) in seen: continue
        seen[_vnf_bi_id(node)] = node
        pending.extend(_vnf_displayable_children(node))
    return False

def _vnf_drag_live(locator, geometry=True, rendered=True):
    identity = locator[14]
    original_owner, context, timeline, evidence = identity[1:]
    if (context is not renpy.game.context() or timeline != _vnf_runtime.timeline_serial
            or not _vnf_drag_hooks_current()):
        return None, "drag_scope_changed"
    snapshot = _vnf_screen_input_snapshot()
    owner = _vnf_bi_next((record for record in snapshot[0] if record[2] is locator[1]
                  and record[3] is original_owner), None)
    if owner is None or not owner[4] or (rendered and not _vnf_focus_snapshot_is_current()):
        return None, "drag_owner_unavailable"
    if not _vnf_locator_reachable(locator, snapshot):
        return None, "drag_screen_blocked"
    current = evidence["widget"]
    if geometry:
        current = locator[1]
        try:
            for index in locator[2]:
                current = _vnf_displayable_children(current)[index]
        except (IndexError, TypeError):
            return None, "drag_widget_changed"
    if current is not evidence["widget"]:
        return None, "drag_widget_changed"
    facts, reason = _vnf_drag_facts(current, original_owner)
    if reason is not None or not _vnf_drag_same(evidence, facts, geometry):
        return None, reason or "drag_endpoint_changed"
    if not _vnf_drag_contains(locator[1], facts["group"]):
        return None, "drag_group_unavailable"
    if not _vnf_bi_all(_vnf_drag_route_passive(child, facts["group"])
                for child in _vnf_displayable_children(locator[1])):
        return None, "drag_event_route_unproven"
    if rendered and not _vnf_drag_pointer_route(facts["group"]):
        return None, "drag_pointer_route_unproven"
    return facts, None

def _vnf_drag_geometry(source, target):
    candidates = [f for f in renpy.display.focus.focus_list if f.widget is source]
    if len(candidates) != 1:
        return None
    focus = candidates[0]
    numbers = (focus.x, focus.y, focus.w, focus.h, source.x, source.y, source.w, source.h,
               target.x, target.y, target.w, target.h)
    if not _vnf_bi_all(_vnf_slider_number(value) for value in numbers):
        return None
    if (focus.w, focus.h) != (source.w, source.h):
        return None  # Scaled/clipped source rectangles are outside this subset.
    origin = (focus.x - source.x, focus.y - source.y)
    start = (int(focus.x + focus.w / 2), int(focus.y + focus.h / 2))
    end = (int(origin[0] + target.x + target.w / 2), int(origin[1] + target.y + target.h / 2))
    hit = renpy.display.render.focus_at_point(*start)
    if hit is None or hit.widget is not source or start == end:
        return None
    if not (0 <= end[0] < renpy.config.screen_width and 0 <= end[1] < renpy.config.screen_height):
        return None
    return start, end

def _vnf_drag_geometry_current(operation):
    # The native motor owns source translation after press, never its size
    # or another participant's geometry. Recheck when posting AND consuming:
    # a timer may run after a frame queued the next envelope.
    for entry in operation["source_facts"]["members"]:
        member, expected = entry[:2]
        fields = _vnf_binding_instance_dict(member)
        if fields is None: return False
        current = tuple(fields.get(key) for key in ("x", "y", "w", "h"))
        if not _vnf_bi_all(_vnf_slider_number(value) for value in current): return False
        if member is operation["source"] and operation["pressed"]:
            if current[2:] != expected[2:]: return False
        elif current != expected:
            return False
    return True

def _vnf_drag_after_draw():
    try:
        return _vnf_drag_after_draw_checked()
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        _vnf_fail_drag_hook(error)

def _vnf_drag_after_draw_checked():
    _vnf_runtime.drag_frame_serial += 1
    if _vnf_runtime.drag_deferred_cleanup and vnf_player.enabled:
        _vnf_drag_clean_returned_owners()
    operation = _vnf_runtime.drag_operation
    if operation is None:
        return
    if not _vnf_drag_scope_current(operation):
        _vnf_drag_finish(operation, "drag_scope_changed", retained=False)
        return
    if _vnf_time_monotonic() >= operation["deadline"]:
        _vnf_drag_finish(operation, "drag_timeout", retained=True)
        return
    # A native event can be consumed without invalidating any render. Keep
    # the frame-paced owner awake without restarting the interaction.
    renpy.display.render.redraw(operation["source"], 0.02)
    for locator in (operation["source_locator"], operation["target_locator"]):
        facts, reason = _vnf_drag_live(locator, geometry=not operation["pressed"])
        if reason is not None:
            _vnf_drag_finish(operation, reason, retained=False)
            return
    if not _vnf_drag_grab_current(operation):
        _vnf_drag_finish(operation, _vnf_drag_grab_loss_reason(), retained=True)
        return
    if not _vnf_drag_geometry_current(operation):
        _vnf_drag_finish(operation, "drag_target_moved", retained=True)
        return
    if operation["phases"] is None:
        geometry = _vnf_drag_geometry(operation["source"], operation["target"])
        if geometry is None:
            _vnf_drag_finish(operation, "drag_geometry_unproven", retained=True)
            return
        start, end = geometry
        pg = _vnf_runtime.drag_pygame
        phases = _VNF_NATIVE_LIST_TYPE((
            (pg.MOUSEMOTION, _VNF_NATIVE_DICT_TYPE(pos=start, rel=(0, 0), buttons=(0, 0, 0), test=True, mod=0)),
            (pg.MOUSEBUTTONDOWN, _VNF_NATIVE_DICT_TYPE(pos=start, button=1, test=True, mod=0))))
        previous = start
        for step in range(1, 9):
            point = tuple(int(start[i] + (end[i] - start[i]) * step / 8.0) for i in (0, 1))
            phases.append((pg.MOUSEMOTION, _VNF_NATIVE_DICT_TYPE(pos=point,
                rel=tuple(point[i] - previous[i] for i in (0, 1)), buttons=(1, 0, 0), test=True, mod=0)))
            previous = point
        phases.append((pg.MOUSEBUTTONUP, _VNF_NATIVE_DICT_TYPE(pos=end, button=1, test=True, mod=0)))
        operation["phases"] = phases
    pending = operation["pending"]
    if pending is not None:
        if not pending["acknowledged"]:
            return
        if pending["type"] == _vnf_runtime.drag_pygame.MOUSEBUTTONDOWN and not operation["pressed"]:
            _vnf_drag_finish(operation, "drag_press_not_grabbed", retained=True)
            return
        operation["pending"] = None
        operation["phase_index"] += 1
    if operation["phase_index"] >= len(operation["phases"]):
        return
    kind, payload = operation["phases"][operation["phase_index"]]
    sequence = operation["phase_index"] + 1
    operation["pending"] = _VNF_NATIVE_DICT_TYPE(type=kind, payload=payload,
        sequence=sequence, consumed=False, acknowledged=False)
    event = _vnf_runtime.drag_pygame.event.Event(_vnf_runtime.drag_event_type,
        _vnf_drag_token=operation["token"], _vnf_drag_sequence=sequence)
    _vnf_runtime.drag_pygame.event.post(event)
    _vnf_drag_progress(operation, "prepared" if sequence == 1 else "pressed" if operation["pressed"]
                       and not operation["moved"] else "moved" if operation["moved"] else "prepared")

# Capture/install before game init can replace native ingress methods.
_vnf_drag_initialize()



