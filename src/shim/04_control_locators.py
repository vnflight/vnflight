# -*- coding: utf-8 -*-
# =========================================================================
# Control locators and input-control transforms
# =========================================================================
#
# Adapters see where a control lives through a private ``_locator``
# mapping: on buttons in screen transforms and on rows passed to input
# control transforms. It is never published, so cryptic or spoiling
# variable names stay out of the agent's text and JSON:
#   screen, layer  - the showing screen's tag and layer
#   path           - child indices from the screen root, the path the
#                    native button locator and control ids also use
#   widget_id      - the screen language ``id``, when the widget has one
#   style          - the widget's style name (``skill_bar``)
#   value_source   - bars only: the value provider's type and, where the
#                    engine stores them, its field/variable/key name and
#                    owner (store, persistent or preferences)

def _vnf_screen_widget_ids(root):
    """{id(widget): screen-language id} for one screen root."""
    result = {}
    widgets = getattr(root, "widgets", None)
    if _vnf_is_mapping(widgets):
        for key, widget in widgets.items():
            if isinstance(key, basestring):
                result[_vnf_bi_id(widget)] = _vnf_text(key)
    return result

def _vnf_style_name(widget):
    """A widget's named style: its own name, else the style it derives from."""
    style = getattr(widget, "style", None)
    for attribute in ("name", "parent"):
        name = getattr(style, attribute, None)
        if isinstance(name, basestring):
            return _vnf_text(name)
        if (isinstance(name, tuple) and name
                and _vnf_bi_all(isinstance(part, basestring) for part in name)):
            return u".".join(_vnf_text(part) for part in name)
    return None

def _vnf_control_locator(root, path, screen, layer, widget_ids=None, value_source=None):
    """The private ``_locator`` of the control at ``path`` under ``root``."""
    locator = _VNF_NATIVE_DICT_TYPE(screen=screen, layer=layer, path=_VNF_NATIVE_LIST_TYPE(path))
    widget = root
    try:
        for index in path:
            widget = _vnf_displayable_children(widget)[index]
    except (IndexError, TypeError):
        widget = None
    if widget is not None:
        ids = widget_ids if widget_ids is not None else _vnf_screen_widget_ids(root)
        if _vnf_bi_id(widget) in ids:
            locator["widget_id"] = ids[_vnf_bi_id(widget)]
        try:
            style = _vnf_style_name(widget)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            style = None
        if style:
            locator["style"] = style
    if value_source:
        locator["value_source"] = _VNF_NATIVE_DICT_TYPE(value_source)
    return locator

_vnf_input_control_transforms = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_input_control_transform(fn, priority=50):
    """Register a pass over one screen's input controls (bars, keys, drags).

    Args:
        fn: callable(rows) -> rows. Each row is a copy of a published
            input control (``id``, ``kind``, ``label``, ``value``,
            ``range``, ``destination``...) plus its private ``_locator``.
            Return the rows to keep: change ``label``, ``description``,
            ``tooltip`` or ``group_description``; set ``hidden`` to True
            or leave a row out to hide it.
        priority: int, lower runs first (default 50)
    """
    _vnf_validate_adapter_callback(fn, priority)
    _vnf_input_control_transforms[:] = _vnf_bi_sorted(
        _vnf_input_control_transforms + [(priority, fn)], key=lambda x: x[0])

def _vnf_apply_input_control_transforms(rows, root, owner):
    """Run adapter passes on [(raw row, id)]; returns the rows still shown."""
    if not _vnf_input_control_transforms or not rows:
        return rows
    try:
        widget_ids = _vnf_screen_widget_ids(root)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        widget_ids = {}  # The locator is an adapter aid; the controls stay.
    views = []
    for raw, control_id in rows:
        view = dict((key, value) for key, value in raw.items() if not _vnf_text(key).startswith("_"))
        view.update(id=control_id, screen=owner[1], layer=owner[0])
        try:
            view["_locator"] = _vnf_control_locator(root, raw["_path"], owner[1], owner[0],
                                                    widget_ids, raw.get("_value_source"))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            view["_locator"] = {}
        views.append(view)
    # Locators describe the native controls, not adapter output. Rebuild
    # their mutable parts for every pass, including after a row replacement.
    known = dict((view["id"], view["_locator"]) for view in views)
    def fresh_locator(control_id):
        locator = _VNF_NATIVE_DICT_TYPE(known[control_id])
        if "path" in locator:
            locator["path"] = _VNF_NATIVE_LIST_TYPE(locator["path"])
        if "value_source" in locator:
            locator["value_source"] = _VNF_NATIVE_DICT_TYPE(locator["value_source"])
        return locator

    for _prio, fn in _vnf_input_control_transforms:
        try:
            candidate = [dict(view, _locator=fresh_locator(view["id"])) for view in views]
            transformed = fn(candidate)
            if (not _vnf_is_list(transformed)
                    or not _vnf_bi_all(_vnf_is_mapping(view) and view.get("id") in known
                                       for view in transformed)):
                raise ValueError("Input control transforms return the given rows")
            for view in transformed:
                for field in ("label", "description", "tooltip", "group_description"):
                    if field in view and not (isinstance(view[field], basestring)
                                              and (view[field].strip() or field != "label")):
                        raise ValueError("Input control text must be a string")
                if "hidden" in view and not isinstance(view["hidden"], bool):
                    raise ValueError("hidden must be True or False")
            views = [dict(view) for view in transformed]
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("input_control_transform", fn, _vnf_bi_type(exc).__name__)
            _vnf_log(u"Input control transform error in {}: {}".format(
                getattr(fn, "__name__", _vnf_bi_type(fn).__name__), _vnf_tb_module.format_exc()))
    shown = dict((view["id"], view) for view in views if view.get("hidden") is not True)
    result = []
    for raw, control_id in rows:
        view = shown.get(control_id)
        if view is None:
            continue
        raw = dict(raw)
        for field in ("label", "description", "tooltip", "group_description"):
            text = view.get(field)
            if isinstance(text, basestring) and text.strip():
                raw[field] = _vnf_text(text).strip()
            elif field != "label":
                raw.pop(field, None)
        result.append((raw, control_id))
    return result

def _vnf_publish_input_controls(data, root, snapshot, key_scan=None):
    """Publish discovery metadata and append only proven key candidates."""
    if _vnf_screen_root_blocker(root, snapshot, require_sensitive=False) is not None:
        return []
    owner = _vnf_bi_next((record for record in snapshot[0] if record[2] is root), None)
    if owner is None:
        return []
    result = []
    ordinals = {}
    rows = []
    key_records = _VNF_NATIVE_DICT_TYPE()
    for raw in data.get("_input_controls", []):
        path = raw["_path"]
        ordinal = ordinals.get(path, 0)
        ordinals[path] = ordinal + 1
        rows.append((raw, "input:" + _vnf_json_module.dumps(
            [owner[0], owner[1], path, raw["kind"], ordinal], separators=(",", ":"))))
    # Adapters rename or hide rows before any native action row is built.
    for raw, control_id in _vnf_apply_input_control_transforms(rows, root, owner):
        row = dict((key, value) for key, value in raw.items() if not _vnf_text(key).startswith("_"))
        path = raw["_path"]
        row["screen"], row["layer"] = owner[1], owner[0]
        row["screen_sensitive"] = bool(owner[4])
        row["id"] = control_id
        row["read_only_reason"] = "input_not_implemented"
        if row["kind"] == "key":
            row["read_only_reason"] = "unknown_key_routing"
            consumer, error = (_vnf_key_consumer(row["key"]) if key_scan is None
                               else _vnf_key_consumer(row["key"], key_scan))
            widget = root
            try:
                for index in path:
                    widget = _vnf_displayable_children(widget)[index]
            except (IndexError, TypeError):
                widget = None
            if consumer is not None and consumer[0] is widget and consumer[1] is owner[3]:
                row["routing"] = "proven"
                # Each key of a multi-key Keymap has its own action.
                action = widget.keymap.get(row["key"])
                row["read_only_reason"] = "unsupported_key_action"
                if _vnf_key_action_supported(action):
                    row["read_only_reason"] = "insensitive_key_action"
                    if renpy.display.behavior.is_sensitive(action):
                        # The published label, an adapter's rename included,
                        # is what act matches.
                        label = _vnf_text(row.get("label") or u"").strip() or u"Key " + row["key"]
                        record = _vnf_capture_action_binding(action)
                        identity = _vnf_control_owner(("key", row["key"], owner[3], renpy.game.context(),
                                    _vnf_runtime.timeline_serial), record, key_records, control_id, widget)
                        locator = (owner[1], root, path, widget, label,
                            _vnf_button_action_shape(action), _vnf_displayable_source_location(widget),
                            (), None, False, owner[0], owner[1], (), record, identity)
                        _vnf_runtime.key_actions.append(_VNF_NATIVE_DICT_TYPE(
                            label=label, screen=owner[1], actions=_VNF_NATIVE_LIST_TYPE(("KeyBinding",)),
                            action_strs=_VNF_NATIVE_LIST_TYPE(("KeyBinding " + row["key"],)),
                            _category="keys", category="keys", _interaction_type="key",
                            _displayable=widget, _action_obj=action, _native_locator=locator))
                        row["operations"] = _VNF_NATIVE_LIST_TYPE(("act",))
                        row["availability"] = "operable"
                        row.pop("read_only_reason", None)
            elif error:
                row["read_only_reason"] = error
        elif row["kind"] == "drag":
            _vnf_drag_initialize()
            widget = root
            try:
                for index in path:
                    widget = _vnf_displayable_children(widget)[index]
                facts, reason = _vnf_drag_facts(widget, owner[3])
                if not owner[4]: reason = "insensitive_screen"
                if reason is None:
                    identity = ("drag", owner[3], renpy.game.context(), _vnf_runtime.timeline_serial, facts)
                    locator = (owner[1], root, path, widget, row["label"], ("Drag",),
                        _vnf_displayable_source_location(widget), (), None, False,
                        owner[0], owner[1], (), ("none",), identity)
                    _, reason = _vnf_drag_live(locator)
                if reason is None:
                    row.update(operations=list(facts["roles"]), availability="operable")
                    row.pop("read_only_reason", None)
                    _vnf_runtime.drag_actions.append(_VNF_NATIVE_DICT_TYPE(
                        id=row["id"], control_id=row["id"], label=row["label"], screen=owner[1],
                        actions=_VNF_NATIVE_LIST_TYPE(("Drag",)), action_strs=_VNF_NATIVE_LIST_TYPE(("Drag",)), _category="drags", category="drags",
                        _interaction_type="drag", operations=_VNF_NATIVE_LIST_TYPE(facts["roles"]),
                        _displayable=widget, _action_obj=None, _native_locator=locator))
                else:
                    row["read_only_reason"] = reason
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                row["read_only_reason"] = "drag_unavailable"
            try:
                # Independent of the drag/drop facts: a click is its own act.
                click = _vnf_drag_click_row(root, path, widget, owner, row, data)
                if click is not None:
                    for field in ("description", "tooltip", "group_description"):
                        if field in row:
                            click[field] = row[field]
                    _vnf_runtime.drag_actions.append(click)
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass  # An unproven click route is not an actionable control.
        elif row["kind"] == "bar":
            widget = root
            try:
                for index in path:
                    widget = _vnf_displayable_children(widget)[index]
                facts, reason = _vnf_slider_facts(widget, owner[3])
                # Preserve a specific native refusal (notably a field
                # owned by preferences), refine only unknown providers.
                if (reason == "unknown_value_owner"
                        and row.get("destination") in ("preference", "persistent", "volume")):
                    reason = "protected_destination"
                if not owner[4]:
                    reason = "insensitive_screen"
                if reason is None:
                    label = row["label"]
                    identity = ("bar", owner[3], renpy.game.context(),
                                _vnf_runtime.timeline_serial, facts)
                    locator = (owner[1], root, path, widget, label, ("Bar",),
                        _vnf_displayable_source_location(widget), (), None, False,
                        owner[0], owner[1], (), ("none",), identity)
                    row.update(operations=_VNF_NATIVE_LIST_TYPE(("adjust",)), availability="operable",
                        destination="gameplay", integer_range=facts["integer_range"],
                        value=facts["value"], range=facts["range"], step=facts["step"])
                    row.pop("read_only_reason", None)
                    action_row = _VNF_NATIVE_DICT_TYPE(label=label, screen=owner[1],
                        actions=_VNF_NATIVE_LIST_TYPE(("Bar",)), action_strs=_VNF_NATIVE_LIST_TYPE(("Bar",)),
                        _category="adjustments", category="adjustments", _interaction_type="bar",
                        _displayable=widget, _action_obj=None, _native_locator=locator,
                        control_id=row["id"], annotation=u"position {} / {} (step {})".format(
                            facts["value"], facts["range"], facts["step"]))
                    for field in ("operations", "units", "value", "range", "step", "integer_range", "description", "tooltip", "group_description"):
                        if field in row:
                            action_row[field] = row[field]
                    _vnf_runtime.slider_actions.append(action_row)
                else:
                    row["read_only_reason"] = reason
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                row["read_only_reason"] = "slider_unavailable"
        row["id"] = control_id
        result.append(row)
    return result

def _vnf_current_key_bindings(root):
    """The bindings of every screen key drawn under a root now."""
    found, pending = [], [(root, 0)]
    while pending:
        widget, depth = pending.pop()
        if widget is None or _vnf_screen_depth_exceeded(depth):
            continue
        if _vnf_key_route_type(widget) == "Keymap":
            found.extend(_vnf_capture_action_binding(action) for action in widget.keymap.values())
        pending.extend((child, depth + 1) for child in _vnf_displayable_children(widget))
    return found

def _vnf_live_key_action(locator, refusal, screen_owner, binding_assessment, live_widget):
    identity = locator[14]
    key, original_owner, context, timeline = identity[1:]
    reason = "key_route_changed"
    candidate = None
    if context is renpy.game.context() and timeline == _vnf_runtime.timeline_serial:
        consumer, route_error = _vnf_key_consumer(key)
        reason = route_error or reason
        if consumer is not None and consumer[1] is original_owner:
            widget = locator[1]
            try:
                for index in locator[2]:
                    widget = _vnf_displayable_children(widget)[index]
            except (IndexError, TypeError):
                widget = None
            if widget is consumer[0] and _vnf_key_route_type(widget) == "Keymap":
                action = widget.keymap.get(key)
                if (action is not None and _vnf_key_action_supported(action)
                        and renpy.display.behavior.is_sensitive(action)):
                    assessment = _vnf_assess_action_binding(locator[13], action)
                    if _vnf_shown_object_changed(locator, widget, _vnf_capture_action_binding(action),
                                                 lambda: _vnf_current_key_bindings(locator[1])):
                        assessment = "changed"
                    reason = _vnf_binding_policy_refusal(assessment)
                    if reason is None:
                        candidate = action
                        if screen_owner is not None: screen_owner.append(original_owner)
                        if live_widget is not None: live_widget.append(widget)
                        if binding_assessment is not None: binding_assessment.append(assessment)
    if candidate is None and refusal is not None:
        refusal.append(reason or "key_route_changed")
    return candidate

def _vnf_drag_click_row(root, path, widget, owner, row, data):
    """An act row for a native Drag's own clicked callback.

    Natively a click without movement runs `clicked`, also on a drag with
    no drag or drop role. The act clicks through the event root, so the
    engine's Drag.event decides, as for a player's click.
    """
    if (not owner[4] or _vnf_bi_type(widget) is not renpy.display.dragdrop.Drag
            or not _vnf_drag_methods_native(widget)):
        return None
    fields = _vnf_binding_instance_dict(widget) or {}
    clicked = fields.get("clicked")
    if clicked is None or _vnf_click_root_target(widget, owner[3]) is None:
        return None
    # A drag name identifies its drop route. Prefer visible text for
    # the click unless the adapter supplied a separate public label.
    label = row.get("label")
    if not label or label == (_vnf_input_scalar(fields.get("drag_name")) or "Drag control"):
        texts = data.get("texts") or ()
        for index, text_path in enumerate(data.get("_text_paths") or ()):
            if index < len(texts) and len(text_path) > len(path) and text_path[:len(path)] == path:
                label = texts[index]
                break
    label = label or u"Drag control"
    identity = ("drag_click", owner[3], renpy.game.context(), _vnf_runtime.timeline_serial, clicked)
    locator = (owner[1], root, path, widget, label, ("DragClick",),
        _vnf_displayable_source_location(widget), (), None, False, owner[0], owner[1], (),
        _vnf_capture_action_binding(clicked), identity)
    return _VNF_NATIVE_DICT_TYPE(label=label, screen=owner[1],
        actions=_VNF_NATIVE_LIST_TYPE(("DragClick",)), action_strs=_VNF_NATIVE_LIST_TYPE(("DragClick",)),
        _interaction_type="other", _wait_after_action=True,
        _displayable=widget, _action_obj=clicked, _native_locator=locator)

def _vnf_live_drag_click(locator, refusal, screen_owner, binding_assessment, live_widget):
    identity = locator[14]
    owner, context, timeline, clicked = identity[1:]
    reason = "interaction_not_current"
    if context is renpy.game.context() and timeline == _vnf_runtime.timeline_serial:
        reason = "control_unavailable"
        snapshot = _vnf_screen_input_snapshot()
        row = _vnf_bi_next((row for row in snapshot[0] if row[3] is owner and row[2] is locator[1]), None)
        widget = locator[1]
        try:
            for index in locator[2]:
                widget = _vnf_displayable_children(widget)[index]
        except (IndexError, TypeError):
            widget = None
        if (row is not None and row[4] and widget is locator[3]
                and (_vnf_binding_instance_dict(widget) or {}).get("clicked") is clicked
                and _vnf_drag_methods_native(widget)
                and _vnf_pointer_target_reachable(widget, snapshot)):
            assessment = _vnf_assess_action_binding(locator[13], clicked)
            if _vnf_shown_object_changed(locator, widget, _vnf_capture_action_binding(clicked)):
                assessment = "changed"
            reason = _vnf_binding_policy_refusal(assessment)
            if reason is None:
                if screen_owner is not None: screen_owner.append(owner)
                if live_widget is not None: live_widget.append(widget)
                if binding_assessment is not None: binding_assessment.append(assessment)
                return clicked
    if refusal is not None:
        refusal.append(reason)
    return None
_vnf_runtime.action_binding_recovery_functions = _vnf_capture_sdk_recovery_functions()
_vnf_runtime.action_binding_serial = 0
_vnf_runtime.action_binding_rows = None
_vnf_runtime.action_binding_counts = getattr(_vnf_runtime, "action_binding_counts", _VNF_NATIVE_DICT_TYPE(
    matched_executions=0, unverified_executions=0,
    binding_changed_refusals=0, binding_unproven_refusals=0))

def _vnf_binding_type_name(value_type, container=False):
    """Exact registered types, without invoking an unknown metaclass."""
    # The registry itself is indexed, not a cache of another mutable map.
    # Retaining the type prevents id reuse; checking it also rejects a
    # malformed entry. Replacements/mutations are visible on every lookup.
    entry = _VNF_NATIVE_DICT_TYPE.get(
        _vnf_runtime.action_binding_types, (container, _vnf_bi_id(value_type)))
    return entry[1] if entry is not None and entry[0] is value_type else None

def _vnf_action_binding_fields(action):
    """Explicit SDK contracts, never inferred custom-instance dictionaries."""
    name = _vnf_binding_type_name(_vnf_bi_type(action))
    if name in ("ChoiceReturn", "ChoiceJump"):
        return (("value", "value"), ("label", "value"), ("location", "value"),
                ("chosen", "identity"))
    if name is None:
        return None
    if name == "Function":
        return (("callable", "callable"), ("args", "identity_items"),
                ("kwargs", "identity_mapping")) + (
                    (("update_screens", "value"),) if hasattr(action, "update_screens") else ())
    if name in ("Partial", "Curry"):
        return ((("func" if name == "Partial" else "callable"), "callable"),
                ("args", "identity_items"),
                (("keywords", "optional_identity_mapping") if name == "Partial"
                 else ("kwargs", "identity_mapping")))
    if name == "Confirm":
        return (("prompt", "value"), ("yes", "action"), ("no", "action"),
                ("confirm_selected", "value"))
    if name == "Start":
        return (("label", "value"),)
    if name == "_m1__errorhandling__ErrorQuit":
        return ()
    if name == "FileLoad":
        return (("name", "value"), ("confirm", "value"), ("page", "value"),
                ("newest", "value")) + ((("slot", "value"),)
                if hasattr(action, "slot") else ())
    if name.startswith("Toggle") and name != "ToggleFocus":
        tail = (("true_value", "value"), ("false_value", "value"))
        if name in ("ToggleField", "ToggleVariable"):
            return (("object", "identity"), ("field", "value")) + tail + (
                (("kind", "value"),) if hasattr(action, "kind") else ())
        if name in ("ToggleDict", "ToggleLocalVariable"):
            return (("dict", "identity"), ("key", "value")) + tail
        if name == "ToggleScreenVariable":
            return (("name", "value"),) + tail
    if name == "Return":
        return (("value", "value"),)
    if name == "OpenURL":
        return (("url", "value"),)
    if name == "Jump":
        return (("label", "value"),)
    if name == "Call":
        return (("label", "value"), ("args", "items"), ("kwargs", "mapping"))
    if name in ("Show", "ShowMenu"):
        fields = (("screen", "value"), ("args", "items"), ("kwargs", "mapping"))
        return fields + ((("transition", "identity"),) if hasattr(action, "transition") else ())
    if name == "Hide":
        fields = (("screen", "value"), ("transition", "identity"))
        return fields + ((("_layer", "value"),) if hasattr(action, "_layer") else ())
    if name in ("SetField", "SetVariable"):
        # SDK6 SetField's equality omits field, though __call__ writes it.
        return (("object", "identity"), ("field", "value"), ("value", "value"))
    if name in ("SetDict", "SetLocalVariable"):
        return (("dict", "identity"), ("key", "value"), ("value", "value"))
    if name == "SetScreenVariable":
        return (("name", "value"), ("value", "value"))
    if name in ("CaptureFocus", "ToggleFocus"):
        return (("name", "value"),)
    if name == "NullAction":
        return ()
    return None

def _vnf_binding_container_kind(value):
    if _vnf_bi_type(value) is _vnf_bi_type(()):
        return "tuple"
    if _vnf_bi_type(value) is _VNF_NATIVE_LIST_TYPE:
        return "list"
    if _vnf_bi_type(value) is _VNF_NATIVE_DICT_TYPE:
        return "dict"
    return _vnf_binding_type_name(_vnf_bi_type(value), container=True)

def _vnf_binding_instance_dict(value):
    """Read only a native instance-dictionary descriptor, never properties."""
    try:
        for cls in _vnf_bi_type.__getattribute__(_vnf_bi_type(value), _vnf_bi_type(_vnf_bi_type.__name__)("__mro__")):
            fields = _vnf_bi_type.__getattribute__(cls, _vnf_bi_type(_vnf_bi_type.__name__)("__dict__"))
            if "__dict__" not in fields:
                continue
            descriptor = fields["__dict__"]
            if _vnf_bi_type(descriptor) is not _vnf_types.GetSetDescriptorType:
                return None
            result = descriptor.__get__(value, _vnf_bi_type(value))
            return result if _vnf_bi_type(result) is _VNF_NATIVE_DICT_TYPE else None
    except Exception:
        pass
    return None

def _vnf_stored_field(owner, name, missing=None):
    """Inspect an input or action destination without running game getters."""
    absent = _VNF_NATIVE_LIST_TYPE()
    kind = _vnf_bi_type(owner)
    if kind is _vnf_bi_type:
        item = _vnf_key_class_attr(owner, name, missing)
        return item if _vnf_key_class_attr(_vnf_bi_type(item), "__get__") is None else missing
    descriptor = _vnf_key_class_attr(kind, name, absent)
    if _vnf_bi_type(descriptor) is _vnf_types.MemberDescriptorType:
        try:
            return descriptor.__get__(owner, kind)
        except AttributeError:
            return missing
    # A data descriptor wins over instance storage, but a normal method
    # (including InputValue.enter) can be replaced on just this instance.
    desc_type = _vnf_bi_type(descriptor)
    binds = descriptor is not absent and _vnf_key_class_attr(desc_type, "__get__") is not None
    if binds and (_vnf_key_class_attr(desc_type, "__set__") is not None
                  or _vnf_key_class_attr(desc_type, "__delete__") is not None):
        return missing
    # The SDK store may have a StoreDict subclass. Never trigger a
    # dictionary lookup on a colliding game key or bind a custom __dict__.
    storage = _vnf_key_class_attr(kind, "__dict__", absent)
    if (_vnf_bi_type(storage) is _vnf_types.MemberDescriptorType
            or _vnf_bi_type(storage) is _vnf_types.GetSetDescriptorType):
        items = getattr(_VNF_NATIVE_DICT_TYPE, "iteritems", _VNF_NATIVE_DICT_TYPE.items)
        try:
            pairs = items(storage.__get__(owner, kind))
        except (TypeError, AttributeError):
            return missing
        for key, item in pairs:
            if (_vnf_bi_type(key) is _vnf_bi_type(u"") or _vnf_bi_type(key) is _vnf_bi_type(b"")) and key == name:
                return item
    elif storage is not absent:
        return missing  # Custom __dict__ can hide an instance override.
    return descriptor if descriptor is not absent and not binds else missing

def _vnf_input_field_lists(value):
    """Read both field declarations without calling custom getters or iterators."""
    cls = _vnf_bi_type(value)
    absent = _VNF_NATIVE_LIST_TYPE()
    getter = _vnf_key_class_attr(cls, "__getattribute__")
    if _vnf_bi_type(getter) is not _vnf_bi_type(_vnf_bi_type.__getattribute__):
        return None
    storage = _vnf_key_class_attr(cls, "__dict__", absent)
    if (storage is not absent and _vnf_bi_type(storage) is not _vnf_types.GetSetDescriptorType
            and _vnf_bi_type(storage) is not _vnf_types.MemberDescriptorType):
        return None
    groups = _VNF_NATIVE_LIST_TYPE()
    for name in ("identity_fields", "equality_fields"):
        fields = _vnf_stored_field(value, name, absent)
        if fields is absent:
            if _vnf_key_class_attr(cls, name, absent) is not absent:
                return None
            fields = ()
        # Ren'Py can rewrite list literals to RevertableList.
        if issubclass(_vnf_bi_type(fields), _VNF_NATIVE_LIST_TYPE) and _VNF_NATIVE_LIST_TYPE.__len__(fields) <= 32:
            fields = tuple(_VNF_NATIVE_LIST_TYPE.__iter__(fields))
        if (_vnf_bi_type(fields) is not _vnf_bi_type(()) or len(fields) > 32
                or not _vnf_bi_all(_vnf_bi_type(key) is _vnf_bi_type(u"")
                                   or _vnf_bi_type(key) is _vnf_bi_type(b"") for key in fields)):
            return None
        groups.append(fields)
    return tuple(groups)

def _vnf_dotted_owners(owner, field):
    """Snapshot each intermediate owner, never the editable leaf."""
    if _vnf_bi_type(field) is _vnf_bi_type(u""):
        separator = u"."
    elif _vnf_bi_type(field) is _vnf_bi_type(b""):
        separator = b"."
    else:
        return None
    if len(field) > 1024 or field.count(separator) > 16:
        return None
    owners = _VNF_NATIVE_LIST_TYPE()
    for part in field.split(separator)[:-1]:
        getter = _vnf_key_class_attr(_vnf_bi_type(owner), "__getattribute__")
        if _vnf_bi_type(getter) is not _vnf_bi_type(_vnf_bi_type.__getattribute__):
            return None
        owner = _vnf_stored_field(owner, part)
        if owner is None:
            return None
        owners.append(owner)
    return tuple(owners)

def _vnf_binding_reduce(parts):
    return ("changed" if "changed" in parts else
            "unverified" if "unverified" in parts else "matched")

def _vnf_binding_uses_sdk_dict_equality(action):
    """Recognize the SDK's declared dictionary evidence without calling it."""
    expected = _vnf_runtime.action_binding_types.get(("dict_equality",))
    if expected is None:
        return False
    try:
        for cls in _vnf_bi_type.__getattribute__(_vnf_bi_type(action), _vnf_bi_type(_vnf_bi_type.__name__)("__mro__")):
            fields = _vnf_bi_type.__getattribute__(cls, _vnf_bi_type(_vnf_bi_type.__name__)("__dict__"))
            if "__eq__" in fields:
                return fields["__eq__"] is expected
    except Exception:
        pass
    return False

def _vnf_is_lasting_callable(kind):
    """A class, or a C type's own method (list.append): one object for good."""
    return (issubclass(kind, _vnf_bi_type) or kind is getattr(_vnf_types, "ClassType", None)
            or kind is _vnf_bi_type(_VNF_NATIVE_LIST_TYPE.append)
            or kind is _vnf_bi_type(_VNF_NATIVE_LIST_TYPE.__len__))

def _vnf_is_c_method(kind):
    """items.append or len; items.__len__ has a type of its own."""
    return kind is _vnf_types.BuiltinMethodType or kind is _vnf_bi_type([].__len__)

def _vnf_names_another_callable(before, after, target=True):
    """Whether two callables of one type are known to be different ones.

    items.append and a screen's lambda are new objects on every read, so a
    new object alone proves nothing: its name, code or function does. As the
    ``target`` of a click, a method of another object is another one too;
    as an argument its owner stays unproven. Reads no game attribute.
    """
    kind = _vnf_bi_type(before)
    if before is after or kind is not _vnf_bi_type(after):
        return False
    if kind is _vnf_types.FunctionType:
        if before.__code__ is not after.__code__:
            return True
        # A game can name a function with its own kind of text: never compare that.
        old, new = before.__name__, after.__name__
        plain = _vnf_bi_type(_vnf_bi_type.__name__)
        return _vnf_bi_type(old) is plain and _vnf_bi_type(new) is plain and old != new
    if kind is _vnf_types.MethodType:
        if target and before.__self__ is not after.__self__:
            return True
        # Wrapped methods share one code object, so compare the function.
        old, new = before.__func__, after.__func__
        return (old is not new if _vnf_bi_type(old) is _vnf_types.FunctionType
                else _vnf_names_another_callable(old, new, target))
    if _vnf_is_c_method(kind):
        old, new = before.__self__, after.__self__
        return (before.__name__ != after.__name__ or _vnf_bi_type(old) is not _vnf_bi_type(new)
                or (old is not new and (target or _vnf_bi_type(old) is _vnf_types.ModuleType)))
    return _vnf_is_lasting_callable(kind)

def _vnf_unread_binding_value(value, declared):
    """Evidence for a value the budget no longer reads: nothing is known of
    its contents, but an object at a declared place still names the target."""
    if declared and _vnf_binding_container_kind(value) is None:
        return ("unknown", value)
    return ("unknown",)

def _vnf_names_another_value(before, after):
    """Whether two records differ in what they name, when one was not read."""
    named = []
    for record in (before, after):
        if record[0] in ("object", "opaque_value", "value"):
            named.append(record[2])
        elif record[0] in ("unknown", "argument") and len(record) > 1:
            named.append(record[1])
    return (len(named) == 2 and not _vnf_bi_any(_vnf_binding_container_kind(v) for v in named)
            and (_vnf_bi_type(named[0]) is not _vnf_bi_type(named[1])
                 or _vnf_names_another_callable(named[0], named[1], target=False)))

def _vnf_capture_binding_value(value, mode="value", depth=0, active=None, budget=None, atomic=False):
    """Bounded native snapshots; no game equality, iteration or deepcopy hooks.

    Argument identity is separate from its frozen value: equal rebuilt
    Function arguments are unverified, while a value difference is changed.
    Plain object fields are negative evidence only, never proof of behavior.
    """
    # Native Python 2 partials use None for omitted keywords. Only the
    # registered Partial contract grants this optional-mapping mode.
    if mode == "optional_identity_mapping":
        mode = "identity_mapping"
        if value is None:
            value = _VNF_NATIVE_DICT_TYPE()
    if active is None:
        active = _VNF_NATIVE_SET_TYPE()
    if budget is None:
        budget = _VNF_NATIVE_LIST_TYPE((512, 512))
    budget[0] -= 1
    scalar_types = (_vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64),
                    _vnf_bi_type(0.0), _vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b""))
    # A large argument must not hide a later SDK target field/argument.
    # Preserve only constant-cost headers at those declared boundaries;
    # nested container payloads still share the recursive budget below.
    if mode == "identity":
        return ("identity", value)
    if atomic and mode in ("value", "argument") and _vnf_bi_any(_vnf_bi_type(value) is cls for cls in scalar_types):
        evidence = ("value", _vnf_bi_type(value), value)
        return ("argument", value, evidence) if mode == "argument" else evidence
    if mode == "action" and depth < 16:
        # SDK-owned nested actions (for example Confirm.yes) share the
        # action-header allowance, not an already spent payload allowance.
        return ("action", _vnf_capture_action_binding(value, depth + 1, budget))
    if mode == "callable" and depth < 16 and budget[0] < 0:
        return _vnf_capture_binding_header(value, mode, depth, budget)
    if depth >= 16 or (budget[0] < 0 and mode not in (
            "items", "identity_items", "mapping", "identity_mapping")):
        return _vnf_unread_binding_value(value, atomic and mode in ("value", "argument"))
    def capture(item, item_mode="value", atomic=False):
        return _vnf_capture_binding_value(item, item_mode, depth + 1, active, budget, atomic)
    if (mode == "callable" and _vnf_bi_type(value) is _vnf_types.MethodType
            and value.__self__ is not None and _vnf_bi_type(value.__func__) is _vnf_types.FunctionType):
        return ("method", value.__self__, value.__func__)
    if mode == "callable":
        if _vnf_bi_type(value) is _vnf_types.FunctionType:
            if _vnf_bi_id(value) in active:
                return ("unknown",)
            active.add(_vnf_bi_id(value))
            try:
                cells = _VNF_NATIVE_LIST_TYPE()
                for cell in value.__closure__ or ():
                    try:
                        cells.append(capture(cell.cell_contents, "closure"))
                    except ValueError:
                        cells.append(("unknown",))
                return ("function", value, value.__code__, capture(value.__defaults__),
                        tuple(cells), capture(getattr(value, "__kwdefaults__", None)))
            finally:
                active.remove(_vnf_bi_id(value))
        if _vnf_action_binding_fields(value) is not None:
            return ("action", _vnf_capture_action_binding(value, depth + 1, budget))
        if _vnf_bi_type(value) is getattr(_vnf_types, "InstanceType", None):
            # An old-style class: its instance dictionary has no descriptor.
            return ("opaque_callable", ("object", _vnf_bi_type(value), value, capture(value.__dict__, "mapping")))
        kind = _vnf_bi_type(value)
        if _vnf_is_c_method(kind) or _vnf_is_lasting_callable(kind) or kind is _vnf_types.MethodType:
            return ("opaque_callable", ("opaque_value", kind, value))
        return ("opaque_callable", capture(value, atomic=True))
    if mode == "argument":
        return ("argument", value, capture(value, atomic=True))
    if mode == "closure" and not _vnf_bi_any(_vnf_bi_type(value) is cls for cls in (
            _vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0), _vnf_bi_type(b""), _vnf_bi_type(u""))):
        # A callback often closes over its entire controller. Its logs,
        # focus state and other mutable internals are not the click target.
        # Cell replacement is evidence; retained environment mutation is
        # the same documented limit as reads from a function's globals.
        return ("closure_identity", value)
    if (mode not in ("items", "identity_items", "mapping", "identity_mapping")
            and _vnf_bi_any(_vnf_bi_type(value) is cls for cls in scalar_types)):
        return ("value", _vnf_bi_type(value), value)
    kind = _vnf_binding_container_kind(value)
    if kind is None:
        # A namedtuple/custom tuple has native immutable payload even when
        # its Python methods are opaque. Read storage without its hooks;
        # this supplies negative evidence only, never behavioral proof.
        try:
            ancestry = _vnf_bi_type.__getattribute__(_vnf_bi_type(value), _vnf_bi_type(_vnf_bi_type.__name__)("__mro__"))
            if _vnf_bi_any(cls is _vnf_bi_type(()) for cls in ancestry):
                kind = "tuple_subclass"
        except Exception:
            pass
    size = (tuple.__len__(value) if kind in ("tuple", "tuple_subclass") else
            _VNF_NATIVE_LIST_TYPE.__len__(value) if kind == "list" else
            _VNF_NATIVE_DICT_TYPE.__len__(value) if kind == "dict" else 0)
    if size > 512:
        return ("unknown",)
    if mode in ("items", "identity_items"):
        if kind not in ("tuple", "list"):
            raise ValueError("Action arguments are unavailable")
        item_mode = "argument" if mode == "identity_items" else "value"
        values = tuple.__iter__(value) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__iter__(value)
        return ("items", tuple(capture(v, item_mode, atomic=True) for v in values))
    if mode in ("mapping", "identity_mapping"):
        if kind != "dict":
            raise ValueError("Action keyword arguments are unavailable")
        keys = tuple(_VNF_NATIVE_DICT_TYPE.keys(value))
        if not _vnf_bi_all(_vnf_bi_type(k) is _vnf_bi_type(b"") or _vnf_bi_type(k) is _vnf_bi_type(u"") for k in keys):
            raise ValueError("Action keyword name is unavailable")
        item_mode = "argument" if mode == "identity_mapping" else "value"
        return ("mapping", tuple((k, capture(_VNF_NATIVE_DICT_TYPE.__getitem__(value, k), item_mode, atomic=True))
                                 for k in _vnf_bi_sorted(keys, key=lambda k: (_vnf_bi_type(k).__name__, k))))
    if _vnf_bi_id(value) in active:
        return ("unknown",)
    active.add(_vnf_bi_id(value))
    try:
        # A timer can Return((large_state, route)). Keep the direct
        # scalar fields of that result once, even if an earlier child
        # exhausted recursive inspection. Descendants share the budget.
        outer = mode == "timer_return"
        if kind == "tuple_subclass":
            # Its direct items name the target even where the budget ends.
            payload = tuple(capture(v, atomic=True) for v in tuple.__iter__(value))
            fields = _vnf_binding_instance_dict(value)
            return (kind, _vnf_bi_type(value), value, payload,
                    capture(fields, "mapping") if fields is not None else ("unknown",))
        if kind in ("tuple", "list"):
            values = tuple.__iter__(value) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__iter__(value)
            return (kind, tuple(capture(v, atomic=outer) for v in values))
        if kind == "dict":
            # Only scalar keys can be compared without calling game code.
            pairs = tuple(_VNF_NATIVE_DICT_TYPE.items(value))
            if not _vnf_bi_all(_vnf_bi_any(_vnf_bi_type(k) is cls for cls in scalar_types) for k, _ in pairs):
                return ("unknown",)
            return ("dict", tuple((capture(k, atomic=outer), capture(v, atomic=outer)) for k, v in pairs))
        fields = _vnf_binding_instance_dict(value)
        if fields is not None:
            return ("object", _vnf_bi_type(value), value, capture(fields, "mapping"))
        return ("opaque_value", _vnf_bi_type(value), value)
    finally:
        active.remove(_vnf_bi_id(value))

def _vnf_capture_binding_header(value, mode, depth, budget):
    """Cheap declared evidence after payload exhaustion, never fresh proof."""
    if mode == "optional_identity_mapping":
        mode = "identity_mapping"
        if value is None:
            value = _VNF_NATIVE_DICT_TYPE()
    if mode == "action":
        return ("action", _vnf_capture_action_binding(value, depth + 1, budget))
    budget[1] -= 1
    if depth >= 16 or budget[1] < 0:
        return ("unknown",)
    scalar_types = (_vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64),
                    _vnf_bi_type(0.0), _vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b""))
    if mode == "identity":
        return ("identity", value)
    if mode in ("value", "argument"):
        evidence = (("value", _vnf_bi_type(value), value)
                    if _vnf_bi_any(_vnf_bi_type(value) is cls for cls in scalar_types)
                    else _vnf_unread_binding_value(value, True))
        return ("argument", value, evidence) if mode == "argument" else evidence
    if mode == "callable":
        if _vnf_bi_type(value) is _vnf_types.MethodType:
            if value.__self__ is not None and _vnf_bi_type(value.__func__) is _vnf_types.FunctionType:
                return ("method", value.__self__, value.__func__)
        if _vnf_bi_type(value) is _vnf_types.FunctionType:
            cells = value.__closure__ or ()
            if tuple.__len__(cells) > 512:
                return ("unknown",)
            return ("function", value, value.__code__, ("unknown",),
                    (("unknown",),) * tuple.__len__(cells), ("unknown",))
        if _vnf_action_binding_fields(value) is not None:
            return ("action", _vnf_capture_action_binding(value, depth + 1, budget))
        kind = _vnf_bi_type(value)
        if _vnf_is_c_method(kind) or _vnf_is_lasting_callable(kind):
            return ("opaque_callable", ("opaque_value", kind, value))
        return ("unknown",)
    kind = _vnf_binding_container_kind(value)
    if mode in ("items", "identity_items") and kind in ("tuple", "list"):
        size = tuple.__len__(value) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__len__(value)
        if size > 512:
            return ("unknown",)
        values = tuple.__iter__(value) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__iter__(value)
        item_mode = "argument" if mode == "identity_items" else "value"
        return ("items", tuple(_vnf_capture_binding_header(v, item_mode, depth + 1, budget) for v in values))
    if mode in ("mapping", "identity_mapping") and kind == "dict":
        if _VNF_NATIVE_DICT_TYPE.__len__(value) > 512:
            return ("unknown",)
        keys = tuple(_VNF_NATIVE_DICT_TYPE.keys(value))
        if not _vnf_bi_all(_vnf_bi_type(k) is _vnf_bi_type(b"") or _vnf_bi_type(k) is _vnf_bi_type(u"") for k in keys):
            return ("unknown",)
        item_mode = "argument" if mode == "identity_mapping" else "value"
        return ("mapping", tuple((k, _vnf_capture_binding_header(
            _VNF_NATIVE_DICT_TYPE.__getitem__(value, k), item_mode, depth + 1, budget))
            for k in _vnf_bi_sorted(keys, key=lambda k: (_vnf_bi_type(k).__name__, k))))
    return ("unknown",)

def _vnf_capture_action_binding(action, depth=0, budget=None):
    """Capture before hover; a retained action/list is not historical evidence."""
    if budget is None:
        budget = _VNF_NATIVE_LIST_TYPE((512, 512))
    elif len(budget) == 1:
        budget.append(512)
    budget[0] -= 1
    budget[1] -= 1
    if depth >= 16 or budget[1] < 0:
        return ("invalid",)
    kind = _vnf_binding_container_kind(action)
    if kind in ("tuple", "list"):
        size = tuple.__len__(action) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__len__(action)
        if size > 512:
            return ("invalid",)
        values = tuple.__iter__(action) if kind == "tuple" else _VNF_NATIVE_LIST_TYPE.__iter__(action)
        return ("sequence", tuple(_vnf_capture_action_binding(a, depth + 1, budget) for a in values))
    if action is None:
        return ("none",)
    try:
        recovery = _vnf_runtime.action_binding_recovery_functions.get(_vnf_bi_id(action))
        if recovery is not None and recovery[0] is action:
            code = getattr(action, "__code__", getattr(action, "func_code", None))
            return ("sdk_recovery_function", action, code,
                    _vnf_capture_binding_value(action, "callable", depth + 1, budget=budget),
                    code is recovery[1])
        fields = _vnf_action_binding_fields(action)
        if fields is None:
            if _vnf_binding_uses_sdk_dict_equality(action):
                data = _vnf_binding_instance_dict(action)
                if data is not None:
                    return ("dictionary_action", _vnf_bi_type(action),
                            _vnf_capture_binding_value(data, "mapping", depth + 1, budget=budget))
            # Opaque internals are never snapshotted. Policy may admit the
            # structurally selected action only as explicitly unverified.
            return ("opaque", action)
        # Sequence members retain cheap SDK target headers even when an
        # earlier action used up recursive payload inspection. Never reset
        # the payload budget per member or grant opaque values new proof.
        headers_only = budget[0] < 0
        # Older setters use literal setattr, even for names with dots.
        # The SDKs with a field kind traverse the path on every invocation.
        owners = ()
        if ("field", "value") in fields and hasattr(action, "kind"):
            owners = _vnf_dotted_owners(action.object, action.field)
        values = _VNF_NATIVE_LIST_TYPE()
        for name, mode in fields:
            value = getattr(action, name)
            if headers_only:
                evidence = _vnf_capture_binding_header(value, mode, depth + 1, budget)
            else:
                evidence = _vnf_capture_binding_value(value, mode, depth + 1,
                                                     budget=budget, atomic=True)
            values.append((name, evidence))
        if headers_only:
            return ("sdk", action, _vnf_bi_type(action), tuple(values), ("unknown",), owners)
        extras = _vnf_binding_instance_dict(action)
        ignored = ("hash",) if _vnf_binding_type_name(_vnf_bi_type(action)) == "Curry" else ()
        extras = (_VNF_NATIVE_DICT_TYPE((key, value) for key, value in _VNF_NATIVE_DICT_TYPE.items(extras)
                  if key not in tuple(name for name, mode in fields) + ignored) if extras is not None else {})
        return ("sdk", action, _vnf_bi_type(action), tuple(values),
                _vnf_capture_binding_value(extras, "mapping", depth + 1, budget=budget), owners)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return ("invalid",)

def _vnf_binding_scalar_key(evidence):
    """Hash only exact builtin scalar snapshots, preserving typed equality."""
    if evidence[0] != "value":
        return None
    value_type, value = evidence[1:]
    if (_vnf_bi_type(value) is not value_type or not _vnf_bi_any(value_type is cls for cls in (
            _vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0),
            _vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b"")))):
        return None
    # The comparator treats all native NaNs alike, including distinct keys
    # in one dict. Keep that ambiguity rather than relying on NaN hashing.
    if value_type is _vnf_bi_type(0.0) and value != value:
        return (_vnf_bi_id(value_type),)
    return (_vnf_bi_id(value_type), value)

def _vnf_binding_value_assessment(before, after, callable_field=False):
    """Compare captured evidence, with a known difference winning uncertainty."""
    tag = before[0]
    if tag == "unknown" or after[0] == "unknown":
        return "changed" if _vnf_names_another_value(before, after) else "unverified"
    if tag != after[0]:
        return "changed"
    if tag == "value":
        if (before[1] is _vnf_bi_type(0.0) and after[1] is _vnf_bi_type(0.0)
                and before[2] != before[2] and after[2] != after[2]):
            return "matched"
        return "matched" if before[1] is after[1] and before[2] == after[2] else "changed"
    if tag == "identity":
        if before[1] is after[1]:
            return "matched"
        return "unverified" if callable_field else "changed"
    if tag == "closure_identity":
        return "matched" if before[1] is after[1] else "unverified"
    if tag == "method":
        return "matched" if before[1] is after[1] and before[2] is after[2] else "changed"
    if tag == "argument":
        result = _vnf_binding_value_assessment(before[2], after[2])
        if result == "changed":
            return result
        return result if before[1] is after[1] else "unverified"
    if tag == "opaque_callable":
        old, new = before[1], after[1]
        if (old[0] in ("object", "opaque_value") and new[0] == old[0]
                and _vnf_names_another_callable(old[2], new[2])):
            return "changed"
        result = _vnf_binding_value_assessment(old, new)
        return "changed" if result == "changed" else "unverified"
    if tag == "function":
        if before[2] is not after[2] or _vnf_names_another_callable(before[1], after[1]):
            return "changed"
        if len(before[4]) != len(after[4]):
            return "changed"
        parts = [_vnf_binding_value_assessment(before[3], after[3]),
                 _vnf_binding_value_assessment(before[5], after[5])]
        parts.extend(_vnf_binding_value_assessment(a, b) for a, b in _vnf_bi_zip(before[4], after[4]))
        result = _vnf_binding_reduce(parts)
        if result == "changed":
            return result
        # The same code/defaults do not prove its globals or closure effects.
        return result if before[1] is after[1] else "unverified"
    if tag == "action":
        return _vnf_compare_action_binding_records(before[1], after[1])
    if tag == "tuple_subclass":
        if before[1] is not after[1]:
            return "changed"
        parts = [_vnf_binding_value_assessment(("tuple", before[3]), ("tuple", after[3]))]
        if before[2] is not after[2]:
            # Preserve existing negative dictionary evidence on rebuilt
            # objects; retained opaque hover/controller state stays opaque.
            parts.append(_vnf_binding_value_assessment(before[4], after[4]))
        return "changed" if _vnf_binding_reduce(parts) == "changed" else "unverified"
    if tag in ("object", "opaque_value"):
        if before[1] is not after[1]:
            return "changed"
        if before[2] is after[2]:
            # The same opaque argument/controller may update hover or game
            # state. Its private fields do not declare the action's target.
            # SDK fields and native containers have separate contracts below.
            return "unverified"
        if _vnf_names_another_callable(before[2], after[2], target=False):
            return "changed"
        if tag == "object" and _vnf_binding_value_assessment(before[3], after[3]) == "changed":
            return "changed"
        # Even a retained object can read data not in its instance dictionary.
        return "unverified"
    if tag in ("items", "tuple", "list", "mapping", "dict"):
        if len(before[1]) != len(after[1]):
            return "changed"
        if tag == "dict":
            parts = _VNF_NATIVE_LIST_TYPE()
            indexed, uncertain = _VNF_NATIVE_DICT_TYPE(), False
            for new_key, new in after[1]:
                token = _vnf_binding_scalar_key(new_key)
                if token is None:
                    uncertain = True
                else:
                    indexed.setdefault(token, _VNF_NATIVE_LIST_TYPE()).append(new)
            for key, value in before[1]:
                token = _vnf_binding_scalar_key(key)
                if token is None:
                    parts.append("unverified")
                    continue
                matches = indexed.get(token, ())
                if len(matches) > 1:
                    # Distinct NaN keys can coexist in a native dictionary.
                    parts.append("unverified")
                elif not matches:
                    if not uncertain:
                        return "changed"
                    parts.append("unverified")
                else:
                    parts.append(_vnf_binding_value_assessment(value, matches[0]))
        elif tag == "mapping":
            if _vnf_bi_any(_vnf_bi_type(a[0]) is not _vnf_bi_type(b[0]) or a[0] != b[0]
                   for a, b in _vnf_bi_zip(before[1], after[1])):
                return "changed"
            parts = [_vnf_binding_value_assessment(a[1], b[1])
                     for a, b in _vnf_bi_zip(before[1], after[1])]
        else:
            parts = [_vnf_binding_value_assessment(a, b)
                     for a, b in _vnf_bi_zip(before[1], after[1])]
        return _vnf_binding_reduce(parts)
    return "unverified"

def _vnf_compare_action_binding_records(before, after):
    if not before or not after or before[0] == "invalid" or after[0] == "invalid":
        return "unverified"
    if before[0] != after[0]:
        return "changed"
    if before[0] == "opaque":
        return ("changed" if _vnf_bi_type(before[1]) is not _vnf_bi_type(after[1])
                or _vnf_names_another_callable(before[1], after[1]) else "unverified")
    if before[0] == "sdk_recovery_function":
        if before[1] is not after[1] or before[2] is not after[2]:
            return "changed"
        result = _vnf_binding_value_assessment(before[3], after[3])
        if result == "changed":
            return result
        return result if before[4] and after[4] else "unverified"
    if before[0] == "dictionary_action":
        if before[1] is not after[1]:
            return "changed"
        result = _vnf_binding_value_assessment(before[2], after[2])
        # This class declares its comparison data, not all behavior of its
        # game-defined __call__. Equal dictionaries give no positive proof.
        return "changed" if result == "changed" else "unverified"
    if before[0] == "none":
        return "matched"
    if before[0] == "sequence":
        if len(before[1]) != len(after[1]):
            return "changed"
        return _vnf_binding_reduce([_vnf_compare_action_binding_records(a, b)
                                   for a, b in _vnf_bi_zip(before[1], after[1])])
    if before[2] is not after[2]:
        return "changed"
    if len(before[3]) != len(after[3]):
        return "unverified"
    parts = _VNF_NATIVE_LIST_TYPE()
    for (name, old), (new_name, new) in _vnf_bi_zip(before[3], after[3]):
        parts.append(_vnf_binding_value_assessment(old, new, name in ("callable", "func"))
                     if name == new_name else "unverified")
    if len(before) > 4 and len(after) > 4:
        parts.append(_vnf_binding_value_assessment(before[4], after[4]))
    if len(before) > 5 and len(after) > 5:
        old, new = before[5], after[5]
        if old is None or new is None:
            parts.append("unverified")
        elif len(old) != len(new) or _vnf_bi_any(a is not b for a, b in _vnf_bi_zip(old, new)):
            return "changed"
    return _vnf_binding_reduce(parts)

class _VNFControlOwner(_vnf_bi_type(())):
    """A locator's owner entry, with what the reader has been shown there.

    ``seen`` holds (binding, the bindings of every row shown with it, widget):
    first the original selection's, then the latest republished one."""

def _vnf_control_owner(entry, record, rows, key, widget):
    owner = _VNFControlOwner(entry)
    if rows is None:
        rows = _VNF_NATIVE_DICT_TYPE()
    rows[key] = record  # Shared by the rows of one scrape: complete once it ends.
    owner.seen = [(record, rows, widget)]
    return owner

def _vnf_binding_objects(record):
    """(objects by their place in one captured action, unread places, loose places).

    A loose place (a closure's variable, a game's own action or callable, a
    named tuple around the target) may hold a new object at any time: only
    one known from another row counts."""
    found, unread, loose, pending = _VNF_NATIVE_DICT_TYPE(), [], set(), [(record, ())]
    while pending:
        part, path = pending.pop()
        if _vnf_bi_type(part) is not tuple or not part:
            continue
        tag = part[0]
        if tag in ("object", "opaque_value") or tag == "unknown" and len(part) > 1:
            named = part[1 if tag == "unknown" else 2]
            found[path] = named  # Its own contents do not name the target.
            kind = _vnf_bi_type(named)
            if kind is _vnf_types.MethodType or _vnf_is_c_method(kind):
                loose.add(path)  # items.append is new on every read; items is not.
                found[path + ("self",)] = named.__self__
        elif tag == "tuple_subclass":
            found[path] = part[2]
            loose.add(path)
            pending.append((("tuple", part[3]), path + ("items",)))
        elif tag in ("opaque", "closure_identity"):
            found[path] = part[1]
            loose.add(path)
        elif tag == "unknown":
            unread.append(path)
        elif tag == "function":
            # lambda item=item: use(item), or use(item) with item in a closure
            pending.append((part[3], path + ("defaults",)))
            pending.extend((cell, path + ("closure", n)) for n, cell in enumerate(part[4]))
            pending.append((part[5], path + ("kwdefaults",)))
        elif tag == "opaque_callable":
            # Often new on every redraw: what it holds names the target.
            inner = part[1]
            pending.append((inner, path))
            if inner[0] in ("object", "unknown"):
                loose.add(path)
            if inner[0] == "object":
                pending.append((inner[3], path + ("fields",)))
        elif tag == "dictionary_action":
            pending.append((part[2], path))
        elif tag == "argument":
            pending.append((part[2], path))
        elif tag == "action":
            pending.append((part[1], path))
        elif tag == "sdk":
            pending.extend((value, path + (name,)) for name, value in part[3])
        elif tag in ("items", "tuple", "list", "sequence"):
            pending.extend((value, path + (n,)) for n, value in enumerate(part[1]))
        elif tag == "mapping":
            pending.extend((value, path + (name,)) for name, value in part[1])
        elif tag == "dict":
            pending.extend((value, path + (_vnf_binding_scalar_key(key),)) for key, value in part[1])
    return found, unread, loose

def _vnf_names_another_object(record, current, retained, before=(), now=()):
    """Whether an action now names a different game object than the one shown.

    Equal-looking objects are told apart by identity, never by a game's
    __eq__. A screen may build fresh objects on every redraw, so a new object
    alone proves nothing. It does when the very control shown now names
    another one, when it names one shown in another row (``before``), or when
    the object it named is now in another row (``now``).
    """
    (old, old_unread, loose), (new, new_unread, new_loose) = (
        _vnf_binding_objects(record), _vnf_binding_objects(current))
    def missing(found, other, unread):
        # A place one side could not read is no evidence of a change.
        return _VNF_NATIVE_DICT_TYPE((path, value) for path, value in found.items()
            if other.get(path) is not value
            and not _vnf_bi_any(path[:len(place)] == place for place in unread))
    gained, lost = missing(new, old, old_unread), missing(old, new, new_unread)
    if not gained and not lost:
        return False
    if retained and (set(gained) - new_loose or set(lost) - loose):
        return True
    gained, lost = gained.values(), lost.values()
    shown, present = list(old.values()), list(new.values())
    for row in before() if callable(before) else before:
        shown.extend(_vnf_binding_objects(row)[0].values())
    if _vnf_bi_any(value is known for value in gained for known in shown):
        return True
    for row in now() if callable(now) else now:
        present.extend(_vnf_binding_objects(row)[0].values())
    return _vnf_bi_any(value is known for value in lost for known in present)

def _vnf_shown_object_changed(locator, widget, current, now=()):
    """_vnf_names_another_object against everything this control was shown as."""
    seen = getattr(locator[14], "seen", None) or [(locator[13], {}, locator[3])]
    return _vnf_bi_any(_vnf_names_another_object(record, current, shown is widget, rows.values(), now)
                       for record, rows, shown in seen)

def _vnf_assess_action_binding(record, current):
    """No retained-object shortcut or arbitrary game equality at admission."""
    if not record or record[0] != "sdk":
        return _vnf_compare_action_binding_records(record, _vnf_capture_action_binding(current))
    if _vnf_bi_type(current) is not record[2]:
        return "changed"
    modes = _VNF_NATIVE_DICT_TYPE(_vnf_action_binding_fields(current) or ())
    fields = _VNF_NATIVE_LIST_TYPE()
    for name, before in record[3]:
        try:
            fields.append((name, _vnf_capture_binding_value(getattr(current, name), modes[name], atomic=True)))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            fields.append((name, ("unknown",)))
    fresh = _vnf_capture_action_binding(current)
    tail = fresh[4:] if fresh and fresh[0] == "sdk" else (("unknown",), None)
    return _vnf_compare_action_binding_records(record, ("sdk", current, _vnf_bi_type(current), tuple(fields)) + tail)

def _vnf_binding_policy_refusal(assessment):
    if assessment == "changed":
        return "binding_changed"
    if assessment == "unverified" and getattr(vnf_player, "strict_action_bindings", False):
        return "binding_unproven"
    return None

def _vnf_count_binding_outcome(assessment=None, reason=None):
    """Called only at final dispatch/refusal, never during observation."""
    key = (reason + "_refusals" if reason in ("binding_changed", "binding_unproven")
           else assessment + "_executions" if assessment in ("matched", "unverified") else None)
    if key is not None:
        _vnf_runtime.action_binding_counts[key] += 1
    return _VNF_NATIVE_DICT_TYPE(_vnf_runtime.action_binding_counts)

def _vnf_same_facts(before, after):
    """Compare routing facts. They can hold a game's Return value, whose own
    __eq__ may fail: that proves nothing, and must not stop a publication."""
    try:
        return bool(before == after)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_button_action_shape(action):
    """Stable routing facts, without comparing rebuilt Function/custom actions."""
    if _vnf_is_sequence(action):
        return tuple(_vnf_button_action_shape(a) for a in action)
    name = _vnf_bi_type(action).__name__
    # Return values are selection identities, unlike Function arguments,
    # which screens routinely recreate at each evaluation.
    return (name, getattr(action, "value", None)) if name in ("Return", "ChoiceReturn") else (name,)

def _vnf_native_screen_displayable(root):
    """Unwrap the engine's single-child screen transforms."""
    screen, seen = root, set()
    while screen is not None and not isinstance(screen, renpy.display.screen.ScreenDisplayable):
        if _vnf_bi_id(screen) in seen or len(seen) >= 32:
            raise RuntimeError("Native screen wrapper is unavailable")
        seen.add(_vnf_bi_id(screen))
        screen = getattr(screen, "child", None)
    return screen

def _vnf_screen_input_snapshot():
    """Current native screen order, independent of presentation/adapter tags.

    SceneList entries already carry the engine's zorder and insertion
    ordering. MultiBox dispatches them, and configured layers, in reverse.
    Do not reconstruct that order by sorting screen names or zorders.
    Unknown discovery is an error, never an empty permissive snapshot.
    """
    sl = renpy.exports.scene_lists()
    # SDK 8.2+ inserts bottom layers before the ordinary root. They are
    # rendered/event-bearing layers, unlike detached layers.
    layers = (list(getattr(renpy.config, "bottom_layers", ()))
              + list(renpy.config.layers) + list(renpy.config.top_layers))
    if len(layers) != len(set(layers)) or not hasattr(sl, "layers"):
        raise RuntimeError("Native screen ordering is unavailable")
    records = []
    for layer in layers:
        if layer not in sl.layers:
            raise RuntimeError("Native screen layer is unavailable")
        for entry in list(sl.layers[layer]):
            tag, root = entry.tag, entry.displayable
            if not tag or "$" in tag:
                continue
            # Native screens can be wrapped in a Transform. Follow only
            # the single-child wrapper chain, never arbitrary game trees.
            screen = _vnf_native_screen_displayable(root)
            if screen is None:
                continue
            if screen.layer != layer or screen.tag != tag:
                raise RuntimeError("Native screen identity changed")
            if getattr(screen, "phase", None) in (
                    getattr(renpy.display.screen, "OLD", -1),
                    getattr(renpy.display.screen, "HIDE", -2)):
                continue
            # Callable modal depends on the native event/point. Observe the
            # screen normally, but conservatively hold controls beneath it.
            # An incomplete modal fact is a local conservative cut, not
            # a reason to discard observation of every other screen.
            modal = bool(getattr(screen, "modal", True))
            sensitive = screen.screen is not None
            if hasattr(screen.screen, "sensitive"):
                sensitive = bool(renpy.python.py_eval(
                    screen.screen.sensitive, locals=screen.scope))
            records.append((layer, tag, root, screen, sensitive, modal))
    # Ephemeral: never retained in store, saves, or a published decision.
    # Keep the two-item interface for the key/scroll consumers.
    class ScreenSnapshot(_VNF_NATIVE_OBJECT_TYPE):
        def __init__(self, rows):
            self.rows = rows
        def __getitem__(self, index):
            return self.rows[index]
        def __iter__(self):
            return _vnf_bi_iter(self.rows)
        def __len__(self):
            return len(self.rows)
    snapshot = ScreenSnapshot((records, _vnf_screen_roots_above_modal(records)))
    snapshot.indexes = {}
    snapshot.shown = _VNF_NATIVE_DICT_TYPE()
    return snapshot

def _vnf_locator_peer_key(location, shape, label):
    """Hash native scalar facts only; opaque values group conservatively."""
    def atom(value, depth=0):
        if _vnf_bi_type(value) in (_vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(0.0), _vnf_bi_type(u""), _vnf_bi_type(b"")):
            return (_vnf_bi_type(value), value)
        if _vnf_bi_type(value) is tuple and depth < 32:
            return tuple(atom(item, depth + 1) for item in value)
        return (_vnf_bi_type(value),)
    return atom(location), atom(shape), label

def _vnf_button_facts(widget, action, private=False, roots=None, ancestors=()):
    """Raw native identity facts; presentation placeholders never enter a locator."""
    # For a one-off check try rendered text first. Only the fallback
    # to an author/inferred label requires inspecting the entire form.
    cls = _vnf_bi_type(widget).__name__
    # A private ImageButton may still supply a filename. It cannot
    # take precedence over a public author's alt text or tooltip.
    if roots is not None and _vnf_is_displayable(widget, "ImageButton"):
        private = private or _vnf_masked_form(roots)
        roots = None
    label = _vnf_button_label(widget, action, cls, private=private or roots is not None, ancestors=ancestors)
    if not label and roots is not None and not private and not _vnf_masked_form(roots):
        label = _vnf_button_label(widget, action, cls, ancestors=ancestors)
    return (label,
            _vnf_button_action_shape(action),
            _vnf_displayable_source_location(widget))

def _vnf_is_action_widget(widget):
    if _vnf_is_displayable(widget, "Button"):
        return True
    dismiss = getattr(getattr(renpy.display, "behavior", None), "DismissBehavior", None)
    return dismiss is not None and _vnf_bi_type(widget) is dismiss

