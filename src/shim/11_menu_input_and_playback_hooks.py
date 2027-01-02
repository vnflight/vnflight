# -*- coding: utf-8 -*-
# -------------------------------------------------------------------------
# 3. Menu Interception -- hybrid mode with bridge polling
# -------------------------------------------------------------------------

_vnf_original_display_menu = _vnf_save_original("display_menu", renpy.exports, "display_menu")
# nvl_menu is a store function on the supported engines, not an export.
if hasattr(renpy.store, "nvl_menu"):
    _vnf_original_nvl_menu = _vnf_save_original("nvl_menu", renpy.store, "nvl_menu")
else:
    _vnf_original_nvl_menu = None

# Re-entrancy guard: prevents duplicate choice_request events when
# the NVL wrapper calls nvl_menu which internally calls display_menu,
# hitting the ADV wrapper a second time.
_vnf_runtime._vnf_menu_wrapper_active = False
_vnf_runtime.menu_context = None
_vnf_runtime.timeline_serial = 0
_vnf_runtime.menu_serial = 0
_vnf_runtime.active_menu_serial = None
# Context references must never enter Ren'Py's rollback log or saves.
_vnf_runtime.suspended_menus = _VNF_NATIVE_LIST_TYPE()
# Each running menu wrapper's record, by its serial.
_vnf_runtime.menu_records = _VNF_NATIVE_DICT_TYPE()

def _vnf_suspended_menu_state(wrapper_active, context, serial, menu):
    """What a nested menu displaces and its owner's resume restores.

    The menu record keeps its own request and choice setup; this holds
    the wrapper ownership and the live state shared with the child.
    """
    return _VNF_NATIVE_DICT_TYPE(
        wrapper_active=wrapper_active, context=context, serial=serial, menu=menu,
        autoskip=_VNF_NATIVE_DICT_TYPE(_vnf_autoskip.__dict__),
        shim_resolved=_vnf_shim_resolved_flag[0],
        surface=_vnf_interaction_surface_snapshot(),
        pipeline_shared=_vnf_runtime._vnf_pipeline_shared)

# Tracks the current active menu context so that the resync command
# can re-push the choice_request if the bridge loses it.
_vnf_current_menu_context = _VNF_NATIVE_LIST_TYPE([None])  # [dict or None]

def _vnf_menu_adopt_request(menu, req_id, logical_id=None):
    """Move one menu record to a newly published request id.

    Every holder moves together: the record's own ids, the wrapper's
    shared req holder (read by completion, user_choice and the exit hook)
    and the request scope. Resync, parent-menu resume and the visibility
    republish each updated a different subset. A reissue keeps its
    logical root.
    """
    logical_id = logical_id or req_id
    menu["req_id"] = req_id
    menu["logical_request_id"] = logical_id
    holder = menu.get("wrapper_req")
    if holder:
        holder[0] = req_id
    scope = menu.get("scope")
    if scope is not None:
        scope.request_id = req_id
        scope.logical_id = logical_id

_vnf_register_engine_callback("interact_callbacks", _vnf_observer_hook(_vnf_note_menu_interaction))

def _vnf_resume_parent_menu():
    """Only re-offer a suspended decision inside its owning context."""
    if not vnf_player.enabled or not _vnf_runtime._vnf_menu_wrapper_active:
        return
    _vnf_engine_entry(_vnf_observe_rollback_resume)
    context = renpy.game.context()
    for saved in list(_vnf_runtime.suspended_menus):
        outer, timeline = saved
        if timeline != _vnf_runtime.timeline_serial:
            _vnf_runtime.suspended_menus.remove(saved)
            continue
        if context is not outer["context"] or _vnf_runtime.active_menu_serial != outer["serial"]:
            continue
        _vnf_runtime.suspended_menus.remove(saved)
        _vnf_autoskip.__dict__.update(outer["autoskip"])
        _vnf_autoskip.highlighted = False  # Parent's mouse claim was suspended.
        _vnf_autoskip.blocked_since = None
        _vnf_autoskip.ready = False
        _vnf_autoskip.next_check = 0.0
        _vnf_shim_resolved_flag[0] = outer["shim_resolved"]
        _vnf_restore_interaction_surface(outer["surface"])
        _vnf_runtime._vnf_pipeline_shared = outer["pipeline_shared"]
        menu = outer["menu"]
        if menu is not None:
            # The suspended record kept its own setup (nested menus).
            _vnf_runtime._vnf_choice_pre_sets = menu.setdefault(
                "choice_pre_sets", _VNF_NATIVE_DICT_TYPE())
            _vnf_runtime._vnf_choice_pre_resolve_steps = menu.setdefault(
                "choice_pre_resolve_steps", _VNF_NATIVE_DICT_TYPE())
            menu.pop("reissue_root_request_id", None)
            menu.pop("logical_request_id", None)
            req_id = _vnf_menu_request_scope(menu).publish(**_vnf_menu_republication(menu["req_kwargs"]))
            if req_id is None:
                return
            _vnf_menu_adopt_request(menu, req_id)
            _vnf_current_menu_context[0] = menu
            _vnf_set_active_choice_request(req_id, menu["value_map"],
                choices=menu["choices"], external_mode=not vnf_player.allow_user_override)
        return

def _vnf_native_menu_uses_callback(original_fn, args, kwargs):
    """Only explicit SDK menu arguments invoke the callback at this layer.

    Script menus have already transformed their arguments upstream; the
    SDK's get_menu_args returns that result without invoking it again.
    """
    if (original_fn is not globals().get("_vnf_sdk_display_menu")
            or getattr(renpy.config, "menu_arguments_callback", None) is None):
        return False
    code = getattr(original_fn, "__code__", getattr(original_fn, "func_code", None))
    if code is None or "menu_arguments_callback" not in code.co_names:
        return False
    parameters = code.co_varnames[1:code.co_argcount]
    for name in ("_args", "_kwargs"):
        if name in parameters:
            position = parameters.index(name)
            if kwargs.get(name, args[position] if len(args) > position else None) is not None:
                return True
    return False

def _vnf_native_menu_screen_binding(original_fn, items, args, kwargs, resolved_arguments=None):
    """The SDK display_menu renderer contract, without re-running callbacks."""
    if original_fn is not globals().get("_vnf_sdk_display_menu"):
        return None
    try:
        if resolved_arguments is None and _vnf_native_menu_uses_callback(original_fn, args, kwargs):
            return None
        code = getattr(original_fn, "__code__", getattr(original_fn, "func_code", None))
        if code is None:
            return None
        parameters = code.co_varnames[1:code.co_argcount]
        def argument(name, default=None):
            position = parameters.index(name) if name in parameters else len(args)
            return kwargs.get(name, args[position] if len(args) > position else default)
        menu_args = argument("_args") if "_args" in parameters else None
        menu_kwargs = argument("_kwargs") if "_kwargs" in parameters else None
        if menu_args is None and menu_kwargs is None and "get_menu_args" in code.co_names:
            menu_kwargs = (getattr(renpy.exports, "menu_kwargs", None)
                if getattr(renpy.exports, "menu_args", None) is not None else None)
        if resolved_arguments is not None:
            menu_args, menu_kwargs = resolved_arguments
        menu_kwargs = menu_kwargs or {}
        screen = menu_kwargs.get("screen", argument("screen", "choice"))
        if not renpy.exports.has_screen(screen):
            return None  # display_menu takes the native ui.menu branch.
        kind = argument("type", "menu")
        modern_layer = "_layer" in parameters
        layer = menu_kwargs.get("_layer", argument("_layer")) if modern_layer else None
        if layer is None:
            layer = getattr(renpy.config,
                "nvl_choice_layer" if modern_layer and kind == "nvl" else "choice_layer", None)
        scope = _VNF_NATIVE_DICT_TYPE(argument("scope") or {})
        scope.update(menu_kwargs)  # Same precedence as SDK display_menu.
        binding = _vnf_screen_binding(screen, layer, scope.get("_tag"))
        binding.update(entered=False, previous_screen=None, location=renpy.game.context().current,
            items=tuple((label, _vnf_choice_return_value(value))
                        for label, value in items if label and value is not None),
            rows=tuple((label, None if value is None else _vnf_choice_return_value(value))
                       for label, value in items))
        return binding
    except Exception:
        return None

def _vnf_call_native_menu(original_fn, items, args, kwargs, menu_input, source_items=None):
    """Observe arguments only when the SDK invokes the game's callback.

    The callback still runs once, at the native point, with native errors.
    Its result supplies the renderer proof before show_screen constructs a
    new owner. Every consumer shares menu_input, including deferred skips.
    """
    callback = getattr(renpy.config, "menu_arguments_callback", None)
    if not _vnf_native_menu_uses_callback(original_fn, args, kwargs):
        return original_fn(items, *args, **kwargs)
    def record(resolved):
        if (menu_input[0] != _vnf_runtime.active_menu_serial
                or menu_input[1] != _vnf_runtime.timeline_serial
                or menu_input[2] is not renpy.game.context()
                or menu_input[3] != len(renpy.game.contexts)):
            return
        binding = _vnf_native_menu_screen_binding(original_fn, items, args, kwargs,
                                                 resolved_arguments=resolved)
        if binding is not None:
            if source_items is not None:
                binding["row_ordinals"] = _vnf_match_menu_rows(source_items, items)
            previous = renpy.exports.get_screen(binding["screen"], layer=binding["layer"])
            binding.update(previous_screen=_vnf_native_screen_displayable(previous), entered=True)
        menu_input[5] = binding
    def observed(*call_args, **call_kwargs):
        # The native renderer calls this once. Restore before game code so
        # neither nested menus nor the ensuing interaction inherit us.
        if renpy.config.menu_arguments_callback is observed:
            renpy.config.menu_arguments_callback = callback
        # Consume the returned pair exactly as the SDK does, including a
        # generator result. Never call game code inside the observer guard.
        resolved_args, resolved_kwargs = callback(*call_args, **call_kwargs)
        resolved = (resolved_args, resolved_kwargs)
        _vnf_engine_entry(record, resolved)
        return resolved
    renpy.config.menu_arguments_callback = observed
    try:
        return original_fn(items, *args, **kwargs)
    finally:
        if renpy.config.menu_arguments_callback is observed:
            renpy.config.menu_arguments_callback = callback

def _vnf_observe_legacy_menu(items, *args, **kwargs):
    """Record the engine's actual ui.menu branch, never infer it from a miss."""
    menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
    if not _vnf_menu_is_current(menu):
        return
    frame = menu.get("frame")
    if frame is None:
        return
    # ui.menu's six style arguments precede location on every supported SDK.
    location = kwargs.get("location", args[6] if len(args) > 6 else None)
    if location is None or location != frame["location"]:
        return
    def row_values(rows):
        return tuple((label, _vnf_choice_return_value(value)) for label, value in rows)
    if row_values(items) == row_values(frame["items"]):
        frame["legacy_rendered"] = True

def _vnf_wrap_legacy_menu(original):
    def rendered(items, *args, **kwargs):
        result = original(items, *args, **kwargs)
        _vnf_engine_entry(_vnf_observe_legacy_menu, items, *args, **kwargs)
        return result
    return _VNFPublicCallable(rendered, "renpy.ui.menu", original)

renpy.ui.menu = _vnf_wrap_legacy_menu(_vnf_save_original("ui.menu", renpy.ui, "menu"))

def _vnf_menu_label_forms(label):
    """A menu row's raw label as (reading, forms) for the rank-2 fallback.

    reading is the label as the shim reads it, _vnf_plain_text(label).
    forms also holds the label with the engine's tags removed, read as
    displayed: the native filter keeps escaped (doubled) braces and drops icons.
    A renderer may draw either form behind a prefix of punctuation and
    spaces ("> "). A shown label explains a form when it equals the form,
    or when it ends with the form and the prefix has no letters or digits
    ("<dice>" or "Let " make a different label). An empty form, from an
    icon-only row, explains a label that is a marker alone.

    That is the whole supported decoration envelope. A renderer outside
    it, such as a custom 6.99-style wrapper that rebuilds (label, value)
    tuples with new text, is a documented rank-2 limit, not a reason for
    another heuristic. A non-text label or malformed markup gives
    (None, ()): only object identity can prove such a row.
    """
    if not isinstance(label, basestring):
        return None, ()
    try:
        reading = _vnf_plain_text(label, allow=set())
    except Exception:
        reading = None
    try:
        stripped = _vnf_plain_text(renpy.text.extras.filter_text_tags(label, allow=set()), allow=set())
    except Exception:
        stripped = None
    return reading, tuple(form for form in (reading, stripped) if form is not None)

def _vnf_menu_label_explains(shown, form):
    """Whether a shown label is this form, perhaps behind a marker ("> ")."""
    return shown.endswith(form) and not _vnf_bi_any(
        ch.isalnum() for ch in shown[:len(shown) - len(form)])

def _vnf_match_menu_rows(sources, candidates):
    """Delegated row identity, strongest proof first, always one-to-one.

    Rank 0, same tuple object:     identity; labels are irrelevant.
    Rank 1, captured ChoiceReturn: action identity; relabelling is allowed.
    Rank 2, raw value:             equal value AND a raw label unique among
                                   candidates, which no other source row
                                   explains (see _vnf_menu_label_forms).
    Several matches/conflicts:     refuse; weaker proof cannot disambiguate.

    These labels are raw intake. Preserve interpolation/escape syntax:
    [word] and [[word] can display different text; do not evaluate them again.
    Plain-label uniqueness is independent of value: a renderer can renumber
    values while stripping the tags that distinguished two source labels.
    """
    source_raw = [_vnf_choice_return_value(row[1]) is row[1] for row in sources]
    candidate_raw = [_vnf_choice_return_value(row[1]) is row[1] for row in candidates]
    source_forms = candidate_labels = None
    result = {}
    for ordinal, source in enumerate(sources):
        label, value = source
        # Rank 0. Any candidate match ends this row's attempt: an
        # ambiguous stronger proof is never settled by a weaker one.
        matches = [i for i, row in enumerate(candidates) if row is source]
        if matches:
            if len(matches) == 1 and _vnf_bi_sum(1 for row in sources if row is source) == 1:
                result[ordinal] = matches[0]
            continue
        # Rank 1 is the only proof for a captured ChoiceReturn.
        if not source_raw[ordinal]:
            matches = [i for i, row in enumerate(candidates) if row[1] is value]
            if len(matches) == 1 and _vnf_bi_sum(1 for row in sources if row[1] is value) == 1:
                result[ordinal] = matches[0]
            continue
        # Rank 2. Label forms are read only once a row needs them, but
        # every source row, proven above or not, counts as a row that
        # could explain the shown label.
        if source_forms is None:
            source_forms = [_vnf_menu_label_forms(row[0]) for row in sources]
            candidate_labels = [_vnf_menu_label_forms(row[0])[0] for row in candidates]
        shown = source_forms[ordinal][0]
        if shown is None:
            continue
        matches = [i for i, candidate_label in enumerate(candidate_labels) if candidate_label == shown]
        explained = _vnf_bi_sum(1 for _reading, forms in source_forms if _vnf_bi_any(
            _vnf_menu_label_explains(shown, form) for form in forms))
        if len(matches) == 1 and explained == 1:
            target = matches[0]
            try:
                if candidate_raw[target] and _vnf_same_return_value(candidates[target][1], value):
                    result[ordinal] = target
            except Exception:
                pass  # A custom equality operation is not reliable evidence.
    targets = tuple(result.values())
    return dict((source, target) for source, target in result.items() if targets.count(target) == 1)

def _vnf_menu_opens_another(menu, items):
    """Whether a menu call inside a game's own menu function is a new decision.

    The function's own request stands for the one menu it delegates. A call
    after that one returned (a confirmation, the next page), or one that draws
    a row the request does not have ("More..."), is a menu of its own. A drawn
    row is the request's only when one source row has both its value and its
    label (see _vnf_menu_label_forms): pages and Yes/No reuse numbers, a
    confirmation can say Yes with the value of No, and "Go back" is not "Go".
    A row the renderer reworded ("1) North") is offered as it is drawn.
    """
    frame = menu.get("frame") or {}
    if frame.get("split") or frame.get("delegated_return") is not None:
        return True
    sources = frame.get("items", ())
    known = _vnf_match_menu_rows(sources, items).values()
    rows = None
    for position, (label, value) in enumerate(items):
        if not label or value is None or position in known:
            continue
        if rows is None:
            rows = [(form, _vnf_choice_return_value(row[1]))
                    for row in sources if row[1] is not None
                    for form in _vnf_menu_label_forms(row[0])[1]]
        shown = _vnf_menu_label_forms(label)[0]
        if shown is None:
            continue
        # The longest label names the row: "> ? Back" is "? Back", not "Back".
        own = [row for row in rows if _vnf_menu_label_explains(shown, row[0])]
        longest = _vnf_bi_max(len(form) for form, returns in own) if own else 0
        raw = _vnf_choice_return_value(value)
        if not _vnf_bi_any(len(form) == longest and _vnf_same_return_value(returns, raw)
                           for form, returns in own):
            return True
    return False

def _vnf_make_menu_wrapper(original_fn, is_nvl_menu=False, public_name=None):
    """
    Factory that creates a menu wrapper bound to a specific original
    menu function.  This is critical for NVL compatibility: the NVL
    menu wrapper must call _vnf_original_nvl_menu (which renders
    choices inside the NVL screen), NOT _vnf_original_display_menu
    (which uses the ADV choice screen).
    """
    # Preserve the engine/game call exactly, including omitted keywords.
    # Never retry after a TypeError: the interaction may already have run.
    def _wrapper(items, *args, **kwargs):
        """
        Intercepts menu display.

        Both hybrid and external-only modes call original_fn() so
        the full Ren'Py interaction cycle runs (periodic callbacks,
        screen scraping, pre-resolve steps, etc.).

        In hybrid mode:
          - User clicks can resolve the choice
          - Observation delays give the viewer time to see the choice

        In external-only mode (allow_user_override=False):
          - Mouse clicks are blocked; only the bridge can resolve
          - Observation delays are skipped (instant resolution)
          - Timeout falls back to unblocking mouse for user
        """

        interact = kwargs.get("interact",
            args[1] if public_name is None and not is_nvl_menu and len(args) > 1 else True)
        if not vnf_player.enabled or not interact:
            return original_fn(items, *args, **kwargs)

        # A rollback re-enters the menu before interact callbacks run.
        # Retire the old timeline before arming this restored decision.
        _vnf_engine_entry(_vnf_observe_rollback_resume)

        # Re-entrancy guard: if another wrapper is already handling
        # this menu call (e.g. NVL wrapper → nvl_menu → display_menu),
        # delegate directly to avoid a duplicate choice_request.
        try:
            context = renpy.game.context()
        except Exception:
            context = None
        _delegating = (_vnf_runtime.menu_records.get(_vnf_runtime.active_menu_serial)
            if (_vnf_runtime._vnf_menu_wrapper_active
                and getattr(_vnf_runtime, "menu_context", context) is context) else None)
        _split = _delegating is not None and _vnf_engine_entry(
            _vnf_menu_opens_another, _delegating, items) is True
        if _split:
            _vnf_engine_entry(_delegating["split"])
        elif (_vnf_runtime._vnf_menu_wrapper_active
                and getattr(_vnf_runtime, "menu_context", context) is context):
            menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
            native = menu.get("native_input") if menu else None
            binding = _vnf_native_menu_screen_binding(original_fn, items, args, kwargs)
            def delegated(result):
                if _delegating is not None:
                    # The rows drawn were the request's own, so this answers
                    # it now: the function may say a line before it returns.
                    _delegating["frame"]["delegated_return"] = (result,)
                    _vnf_engine_entry(_delegating["split"])
                return result
            if native is None:
                return delegated(original_fn(items, *args, **kwargs))
            # A custom menu can delegate to SDK display_menu. Record the
            # actual renderer even though the outer wrapper owns publishing.
            # The reverse also matters: SDK nvl_menu can delegate to a
            # game display_menu. Its rendered return protocol is custom.
            # SDK6 passes raw values, so there may be no captured actions.
            # Delegation can reorder or replace rows. A raw return value
            # alone does not identify a row when two choices share it.
            source_items = (menu.get("frame") or {}).get("items", ())
            if binding is not None:
                binding["row_ordinals"] = _vnf_match_menu_rows(source_items, items)
            observed = _VNF_NATIVE_LIST_TYPE(native[:5]) + [binding]
            observed[4] = tuple(value for label, value in items
                                if _vnf_bi_type(value).__name__ == 'ChoiceReturn')
            previous_auto = _vnf_autoskip.resolve_native_input
            frame = menu.get("frame") or {}
            previous_renderer = frame.get("sdk_renderer", False)
            frame["sdk_renderer"] = _vnf_bi_any(original_fn is fn for fn in (
                globals().get("_vnf_sdk_display_menu"), globals().get("_vnf_sdk_nvl_menu")))
            menu["native_input"] = observed
            if _vnf_autoskip.resolve_menu is menu:
                _vnf_autoskip.resolve_native_input = observed
            try:
                if binding is not None:
                    previous = renpy.exports.get_screen(binding["screen"], layer=binding["layer"])
                    binding["previous_screen"] = _vnf_native_screen_displayable(previous)
                    binding["entered"] = True
                return delegated(_vnf_call_native_menu(
                    original_fn, items, args, kwargs, observed, source_items))
            finally:
                frame["sdk_renderer"] = previous_renderer
                if menu.get("native_input") is observed:
                    menu["native_input"] = native
                if _vnf_autoskip.resolve_native_input is observed:
                    _vnf_autoskip.resolve_native_input = previous_auto

        outer = _vnf_suspended_menu_state(_vnf_runtime._vnf_menu_wrapper_active,
            getattr(_vnf_runtime, "menu_context", None),
            _vnf_runtime.active_menu_serial, _vnf_current_menu_context[0])
        timeline = _vnf_runtime.timeline_serial
        if outer["wrapper_active"] and not _split:
            # Preserve the parent before entering a different context. Its
            # next interaction, not the child's return, restores the owner.
            if not _vnf_bi_any(saved[0]["serial"] == outer["serial"]
                               for saved in _vnf_runtime.suspended_menus):
                _vnf_runtime.suspended_menus.append((outer, timeline))
            if outer["menu"] is not None:
                # Its next own interaction redraws it. The record
                # keeps its own setup; the child builds new dicts.
                outer["menu"].pop("interacting", None)
                outer["menu"]["choice_pre_sets"] = getattr(_vnf_runtime, "_vnf_choice_pre_sets", {})
                outer["menu"]["choice_pre_resolve_steps"] = getattr(
                    _vnf_runtime, "_vnf_choice_pre_resolve_steps", {})
            _vnf_clear_active_request("A nested menu replaced this decision.")
            _vnf_current_menu_context[0] = None
            _vnf_autoskip.clear_resolve()
            _vnf_deferred_choice[0] = None
            _vnf_pending_vis_check[0] = None
        _vnf_runtime._vnf_menu_wrapper_active = True
        _vnf_runtime.menu_context = context
        _vnf_runtime.menu_serial += 1
        _vnf_runtime.active_menu_serial = _vnf_runtime.menu_serial
        _vnf_shim_resolved_flag[0] = False
        _vnf_autoskip.resolved_flag = False
        serial = _vnf_runtime.active_menu_serial
        try:
            with _VNFRequestScope("choice_request") as request_scope:
                return _wrapper_inner(request_scope, items, *args, **kwargs)
        finally:
            _vnf_flush_pending_menu_caption()
            if _vnf_autoskip.resolve_owner in (None, serial):
                _vnf_autoskip.clear_resolve()
            if _vnf_runtime.active_menu_serial == serial:
                _vnf_current_menu_context[0] = None
                _vnf_runtime._vnf_menu_wrapper_active = outer["wrapper_active"]
                _vnf_runtime.menu_context = outer["context"]
                _vnf_runtime.active_menu_serial = outer["serial"]
            _vnf_runtime.menu_records.pop(serial, None)
            _vnf_runtime.suspended_menus[:] = [saved for saved in _vnf_runtime.suspended_menus
                if saved[0]["serial"] != serial and saved[1] == _vnf_runtime.timeline_serial]

    def _wrapper_inner(request_scope, items, *args, **kwargs):
        is_nvl = is_nvl_menu or kwargs.get("type") == "nvl" or kwargs.get("screen") == "nvl_choice"
        def _clean_label(lbl):
            """Use the same translated display text as the choice screen."""
            return _vnf_player_visible_text(lbl)

        # Extract inline image tags from raw choice labels before
        # Ren'Py strips them.  Used to distinguish dice from cost icons.
        import re as _re_label
        _image_tag_re = _re_label.compile(r'\{image=([^}]+)\}')
        def _clean_caption(lbl):
            """A caption the narrator speaks: what {done} cuts off is not shown."""
            return _vnf_player_visible_text(lbl, dialogue=True)

        # Build choice list and value map.
        choices = []
        value_map = {}
        _native_screen_binding = _vnf_native_menu_screen_binding(original_fn, items, args, kwargs)
        _renderer_source = ("native" if _vnf_bi_any(original_fn is fn for fn in (
            globals().get("_vnf_sdk_display_menu"), globals().get("_vnf_sdk_nvl_menu")))
            else "custom_menu")
        _display_labels = _VNF_NATIVE_LIST_TYPE()
        idx = 1  # Start at 1 for 1-based indexing (consistent with user-facing choice indices)
        for ordinal, (label, value) in enumerate(items):
            # Extract image tags from raw label before stripping.
            _img_tags = _image_tag_re.findall(
                _vnf_stringify(label) or "")

            if value is None or (not label and _native_screen_binding is not None):
                # Caption -- not a selectable choice.
                # SDK display_menu clears the action of an empty label on
                # its screen path. Legacy ui.menu can still draw a button,
                # and whitespace labels are legitimate unlabelled buttons.
                _c = {"index": None, "label": _clean_label(label), "caption": True, "disabled": False}
                _c["_native_choice_label"] = label
                _c["_native_choice_ordinal"] = ordinal
                if _img_tags:
                    _c["_image_tags"] = _img_tags
                choices.append(_c)
            else:
                # Only the engine's action sensitivity disables a choice.
                # A label's own wording ("... (disabled)") is game text;
                # an adapter marks such rows when its game means it.
                is_disabled = (isinstance(value, getattr(renpy.ui, "ChoiceReturn", ()))
                               and not _vnf_action_is_sensitive(value))

                # Extract the underlying value if wrapped in ChoiceReturn.
                raw_value = _vnf_choice_return_value(value)

                if is_disabled:
                    # Disabled choice -- include for context but not selectable.
                    _c = {"index": None, "label": _clean_label(label), "caption": False, "disabled": True}
                    # Keep the underlying return identity in the local
                    # menu context. It is never serialized or made
                    # selectable; the post-render scrape uses it only to
                    # recognize the same disabled row when a screen
                    # transform changes the text it draws.
                    _c["_choice_value"] = raw_value
                else:
                    _c = {"index": idx, "label": _clean_label(label), "caption": False, "disabled": False}
                    value_map[idx] = raw_value  # Map 1-based index -> the raw return value
                    idx += 1
                _c["_native_choice_label"] = label
                if _img_tags:
                    _c["_image_tags"] = _img_tags
                choices.append(_c)
            _display_labels.append((label, _c["label"]))
            _c["_native_choice_ordinal"] = ordinal
            _c["_choice_policy"] = dict(source=("native" if _vnf_bi_type(value).__name__ == "ChoiceReturn"
                else _renderer_source), selectable_by="widget")

        # With narrator_menu enabled, Ren'Py 6/7 narrate bare caption rows
        # before display_menu and omit them from ``items``; their character
        # callback also carries no ``what``. Recover those rows from the
        # Menu AST captured by our execute hook. Modern callback staging
        # remains the fallback for dynamically assembled menu prompts.
        _vnf_restore_raw_menu_captions(
            choices, _vnf_raw_menu_items[0], _clean_caption)

        # Reset shared pipeline state for this menu cycle.
        _vnf_runtime._vnf_pipeline_shared = _VNF_NATIVE_DICT_TYPE()

        # Run menu augmenter pipeline.  Augmenters can filter,
        # recover, or annotate choices using AST data.
        _aug_pre_sets = {}
        _aug_pre_resolve = {}
        if _vnf_raw_menu_items[0] is not None and _vnf_menu_augmenters:
            # Reading a label runs the game's own [expressions]: read only for
            # an adapter that uses them, and a listed row's label only once.
            _display_ast_items = _VNF_NATIVE_LIST_TYPE()
            try:
                for _ri in _vnf_raw_menu_items[0]:
                    _display_row = _VNF_NATIVE_DICT_TYPE(_ri)
                    _raw_label = _ri.get("label", "")
                    _shown = [text for label, text in _display_labels if label is _raw_label]
                    _display_row["label"] = _shown[0] if _shown else _clean_label(_raw_label)
                    _display_ast_items.append(_display_row)
            except Exception:
                _display_ast_items = None
            _aug_ctx = {
                "raw_ast_items": _vnf_raw_menu_items[0],
                "display_ast_items": _display_ast_items,
                "items": items,
                "choices": choices,
                "value_map": value_map,
                "next_idx": idx,
                "pre_sets": {},
                "pre_resolve_steps": {},
                "shared": _vnf_runtime._vnf_pipeline_shared,
            }
            _aug_ctx = _vnf_apply_menu_augmenters(_aug_ctx)
            choices = _aug_ctx["choices"]
            value_map = _aug_ctx["value_map"]
            idx = _aug_ctx["next_idx"]
            _aug_pre_sets = _aug_ctx.get("pre_sets", {})
            _aug_pre_resolve = _aug_ctx.get("pre_resolve_steps", {})
            _vnf_runtime._vnf_pipeline_shared = _aug_ctx["shared"]
        _vnf_raw_menu_items[0] = None

        # Only include enabled, non-caption choices in the selectable list.
        choice_labels = [c["label"] for c in choices if not c.get("caption") and not c.get("disabled")]

        def _compute_pacing_delay(choices):
            """Compute a non-blocking pacing delay (seconds) so a
            user observer has time to read on-screen text before
            the LLM can act.  Returns 0 when no delay is needed."""
            if not vnf_player.allow_user_override:
                return 0
            pacing = vnf_player.pacing
            if pacing == "off":
                return 0
            if pacing == "audio":
                # Audio pacing can't be computed as a fixed delay
                # (depends on playback state).  Fall back to
                # post_action_delay.
                return vnf_player.post_action_delay
            if pacing == "text":
                if vnf_player.reading_cps > 0:
                    text_len = _vnf_bi_sum(len(c["label"]) for c in choices if c.get("caption"))
                    # Include the current on-screen narration text
                    # so the viewer has time to read it before the
                    # choices become actionable.
                    _say_text = _vnf_runtime.last_say_text or getattr(renpy.store, "_last_say_what", None) or _vnf_runtime._vnf_auto_advance_last_what
                    if _say_text:
                        text_len += len(_vnf_text(_say_text))
                    return _vnf_bi_max(vnf_player.post_action_delay, text_len / float(vnf_player.reading_cps))
                else:
                    return vnf_player.auto_advance_delay
            return 0

        _menu_owner = _vnf_runtime.active_menu_serial
        _menu_timeline = _vnf_runtime.timeline_serial
        _menu_context = renpy.game.context()
        _menu_depth = len(renpy.game.contexts)
        _menu_input = _VNF_NATIVE_LIST_TYPE((_menu_owner, _menu_timeline, _menu_context, _menu_depth,
            tuple(value for label, value in items if _vnf_bi_type(value).__name__ == "ChoiceReturn"),
            _native_screen_binding))
        # Completion belongs to this invocation, including while a native
        # action opens a child menu. Child wrappers cannot reset this frame.
        _frame = _VNF_NATIVE_DICT_TYPE(resolved_by=None, index=None, items=tuple(items),
            location=getattr(_menu_context, "current", None), legacy_rendered=False, completion=None,
            sdk_renderer=_renderer_source == "native")
        _choice_menu = _VNF_NATIVE_DICT_TYPE(native_input=_menu_input,
            choices=_VNF_NATIVE_LIST_TYPE(choices), value_map=_VNF_NATIVE_DICT_TYPE(value_map),
            frame=_frame, pre_sets=_VNF_NATIVE_DICT_TYPE(
                (key, tuple(settings)) for key, settings in _aug_pre_sets.items()),
            layout="screen" if _menu_input[5] is not None else "custom")

        def _owns_menu(require_enabled=True):
            return ((not require_enabled or vnf_player.enabled)
                and _vnf_runtime.active_menu_serial == _menu_owner
                and _vnf_runtime.timeline_serial == _menu_timeline
                and renpy.game.context() is _menu_context
                and len(renpy.game.contexts) == _menu_depth)

        def _publish_menu(choices, value_map, choice_labels, _aug_pre_sets,
                          _aug_pre_resolve, late=False, strict=False):
            if not _owns_menu() or request_scope.publication_refused or _frame.get("split"):
                return None
            # Any menu that reaches this point (multi-choice, or loop
            # guard fallthrough) is NOT an auto-skip — clear the flag
            # so the next single-choice menu doesn't falsely detect a loop.
            _vnf_autoskip.just_skipped = False
            if (vnf_player.allow_user_override
                    and not _vnf_menu_offers_a_choice(choices, _choice_menu)):
                # Adapter transforms withhold every option (e.g. a hub
                # container behind its topic buttons). A request would
                # show nothing to pick and refuse back/advance, so the
                # native menu waits for the game's own controls.
                _vnf_log(u"Menu request would list no option; "
                         u"passing through to native menu")
                _frame["no_selectable_row"] = True
                _vnf_flush_pending_menu_caption()
                # The native menu still shows its value-None item
                # captions; no request carries them (as for auto-skip).
                # Sent now, while the agent uses the game's controls; a
                # late handover's native menu must not send them again.
                _frame.pop("autoskip_caption", None)
                _inline_caption = u"\n".join(_vnf_text(c.get("label")) for c in choices
                                             if c.get("caption") and c.get("label")
                                             and "_native_choice_ordinal" in c)
                if _inline_caption.strip():
                    _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
                        type="narration", text=_inline_caption, mode="adv", menu_caption=True))
                return None

            # The callback-captured narrator prompt now travels inside this
            # choice request. It is consumed once; an inline value=None
            # caption already supplied by Ren'Py wins unchanged.
            _vnf_attach_pending_menu_caption(choices)

            # Invoke pre-menu callback for game-specific cleanup.
            _pre_menu_cb = vnf_player.pre_menu_callback
            if _pre_menu_cb and not late:
                _vnf_call_adapter_observer("pre_menu", _pre_menu_cb, choice_labels, is_nvl)
            if not _owns_menu():
                return None

            # Run action transforms: merge choices with screen buttons,
            # let mods filter/annotate/promote, then push the result.
            _menu_screen_buttons = []
            _menu_modal_screens = []
            if _vnf_action_transforms:
                try:
                    # A screen that cannot be walked, or unavailable
                    # discovery, leaves its buttons out of the request.
                    _menu_per_screen = _vnf_walk_action_screens(
                        _vnf_get_showing_screens(vnf_player.scrape_visible_list))[0]
                    _menu_screen_buttons, _menu_modal_screens = _vnf_menu_screen_buttons(
                        _vnf_apply_screen_transforms(_menu_per_screen))
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    _menu_screen_buttons, _menu_modal_screens = [], []
                    _vnf_log("Action screen walk failed; menu continues "
                             "without screen buttons: " +
                             _vnf_text(_vnf_tb_module.format_exc()))

            _menu_choice_dicts = list(choices)  # preserve augmenter fields
            if not _owns_menu():
                return None
            _promoted_buttons = []
            # This record's own setup; a suspended parent keeps its dicts.
            _vnf_bind_menu_setup(_choice_menu)
            _choice_annotations = {}  # index -> annotation string
            _menu_interactions = []
            _filtered_buttons = _menu_screen_buttons
            if _vnf_action_transforms:
                # Guarded: this is the menu wrapper's hot path and the
                # outer _wrapper has no except — malformed mod transform
                # output must degrade to the no-transform path, never
                # crash the host menu.
                try:
                    # Publish the same proven timer control as the scrape;
                    # the request must not withdraw/remint its binding.
                    _at_actions = _vnf_menu_action_rows(
                        _menu_choice_dicts, _menu_screen_buttons, _menu_modal_screens, _choice_menu)[0]
                    # Separate back into choices, promoted buttons, and
                    # regular buttons.  Promoted buttons (marked by mods)
                    # get their own section so the client can display them
                    # prominently alongside choices.
                    _filtered_buttons = []
                    _visible_choices = []
                    _visible_value_map = {}
                    _visible_choice_labels = []
                    _remapped_aug_pre_sets = {}
                    _remapped_aug_pre_resolve = {}
                    _button_action_rows = []
                    for a in _at_actions:
                        if a.get("hidden"):
                            continue
                        if a["source"] == "choice":
                            is_enabled = not a.get("disabled") and not a.get("caption")
                            if not is_enabled:
                                a["choice_value_index"] = None
                            _choice_pos = len(_visible_choices) + 1
                            _old_vm_idx = a.get("choice_value_index")
                            if is_enabled and (_vnf_bi_type(_old_vm_idx) not in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))
                                    or _old_vm_idx not in value_map or value_map[_old_vm_idx] is None):
                                is_enabled = False
                                a.update(disabled=True, index=None, choice_value_index=None)
                            _vm_idx = len(_visible_value_map) + 1
                            _choice_copy = {
                                "index": None,
                                "label": a.get("label", ""),
                                "caption": bool(a.get("caption", False)),
                                "disabled": bool(a.get("disabled", False)),
                            }
                            for _ck in a:
                                if _ck not in (
                                        "label", "source", "screen",
                                        "actions", "action_strs", "index",
                                        "choice_value_index", "disabled",
                                        "caption", "modal", "hidden",
                                        "pre_set", "pre_resolve_steps"):
                                    _choice_copy[_ck] = a[_ck]
                            # Extract pre_set, annotation, id, and pre_resolve_steps from transforms.
                            if is_enabled:
                                _choice_copy["index"] = _vm_idx
                                a["choice_value_index"] = _vm_idx
                                _visible_value_map[_vm_idx] = value_map[_old_vm_idx]
                                if _old_vm_idx in _aug_pre_sets:
                                    _remapped_aug_pre_sets[_vm_idx] = list(
                                        _aug_pre_sets[_old_vm_idx])
                                if _old_vm_idx in _aug_pre_resolve:
                                    _remapped_aug_pre_resolve[_vm_idx] = list(
                                        _aug_pre_resolve[_old_vm_idx])
                                if a.get("pre_set"):
                                    _vnf_runtime._vnf_choice_pre_sets[_vm_idx] = _VNF_NATIVE_LIST_TYPE(a["pre_set"])
                                if a.get("pre_resolve_steps"):
                                    _vnf_runtime._vnf_choice_pre_resolve_steps[_vm_idx] = _VNF_NATIVE_LIST_TYPE(a["pre_resolve_steps"])
                                _visible_choice_labels.append(a.get("label", ""))
                                _vm_idx += 1
                            if a.get("annotation"):
                                _choice_annotations[_choice_pos] = a["annotation"]
                            _visible_choices.append(_choice_copy)
                            continue
                        _btn_dict = {
                            "label": a["label"],
                            "actions": a.get("actions", []),
                            "action_strs": a.get("action_strs", []),
                            "screen": a.get("screen", ""),
                        }
                        _button_action_rows.append((_btn_dict, a))
                        if a.get("annotation"):
                            _btn_dict["annotation"] = a["annotation"]
                        if a.get("_suppress_pending_action"):
                            _btn_dict["_suppress_pending_action"] = True
                        for _field in ("operations", "control_id", "units", "value",
                                       "range", "step", "integer_range", "description", "tooltip", "group_description"):
                            if _field in a:
                                _btn_dict[_field] = a[_field]
                        if a.get("promoted"):
                            _promoted_buttons.append(_btn_dict)
                        else:
                            _filtered_buttons.append(_btn_dict)
                    # Action transforms can hide source choices after the
                    # original menu value_map was built.  Rebuild the
                    # canonical pending choices from the transformed visible
                    # choice actions so act(number) follows the display.
                    # Build once, after validated value keys are remapped,
                    # and before the menu takes the transformed projection:
                    # a failed build keeps the whole untransformed menu.
                    _menu_interactions = _vnf_build_interactions(_at_actions)
                    for _btn_dict, _action in _button_action_rows:
                        _btn_dict["id"] = _action.get("interaction_id")
                    choices = _visible_choices
                    value_map = _visible_value_map
                    choice_labels = _visible_choice_labels
                    _aug_pre_sets = _remapped_aug_pre_sets
                    _aug_pre_resolve = _remapped_aug_pre_resolve
                except (_vnf_EndInteraction,) + _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    _menu_interactions = []
                    _filtered_buttons = _menu_screen_buttons
                    _promoted_buttons = []
                    _vnf_bind_menu_setup(_choice_menu)
                    _choice_annotations = {}
                    _vnf_log("Action transform pipeline failed; menu "
                             "continues without transforms: " +
                             _vnf_text(_vnf_tb_module.format_exc()))

            if not _owns_menu():
                return None
            # Merge pre_sets and pre_resolve_steps from augmenter pipeline.
            if _aug_pre_sets:
                _vnf_runtime._vnf_choice_pre_sets.update(_aug_pre_sets)
            if _aug_pre_resolve:
                _vnf_runtime._vnf_choice_pre_resolve_steps.update(_aug_pre_resolve)

            # Push request to bridge.
            if vnf_player.debug:
                _vnf_log("Sending %s choice request: choices=%s, full_items=%s" % (
                    "NVL" if is_nvl else "ADV",
                    _vnf_text(choice_labels),
                    _vnf_text([{"label": c["label"], "is_caption": c.get("caption", False), "is_disabled": c.get("disabled", False)} for c in choices])
                ))
            # Include inventory and stats for context
            inventory, stats = _vnf_capture_inventory_stats()

            _full_items = _VNF_NATIVE_LIST_TYPE()
            for _fi_pos, c in enumerate(choices):
                _fi = _VNF_NATIVE_DICT_TYPE(label=c["label"], is_caption=c.get("caption", False), is_disabled=c.get("disabled", False))
                # Action list uses 1-based sequential index across
                # all items (captions, disabled, enabled).
                _fi_ann = _choice_annotations.get(_fi_pos + 1)
                if _fi_ann:
                    _fi["annotation"] = _fi_ann
                for _field in ("description", "tooltip", "group_description"):
                    if c.get(_field):
                        _fi[_field] = c[_field]
                _full_items.append(_fi)

            # Carry the resolver's canonical identities into the request.
            # Numbering only the rows without adapter IDs can collide with
            # another row's positional ID before the first screen scrape.
            if _menu_interactions:
                _choices_for_event = _VNF_NATIVE_LIST_TYPE(
                    _vnf_wire_row({"id": row["id"], "label": row["display_label"]})
                    for row in _menu_interactions
                    if row.get("source") == "choice"
                    and not row.get("disabled") and not row.get("caption"))
            else:
                _choices_for_event = _VNF_NATIVE_LIST_TYPE(choice_labels)

            _req_kwargs = _VNF_NATIVE_DICT_TYPE(
                choices=_choices_for_event,
                # Also include captions and disabled items for context.
                full_items=_full_items,
                # Indicate whether this is an NVL or ADV menu.
                is_nvl=is_nvl,
            )
            if inventory is not None:
                _req_kwargs["inventory"] = inventory
            if stats is not None:
                _req_kwargs["stats"] = stats
            # Include filtered screen buttons so the client sees
            # relevant clickable elements alongside choices.
            if _filtered_buttons:
                _req_kwargs["screen_buttons"] = _filtered_buttons
            if _promoted_buttons:
                _req_kwargs["promoted_buttons"] = _promoted_buttons
            if _menu_interactions:
                _req_kwargs["interactions"] = _menu_interactions

            # NVL games can reach the next menu before the periodic NVL watcher
            # has emitted narration from the just-resolved choice. Flush now so
            # clients see story text before the next choice_request.
            if is_nvl:
                try:
                    _vnf_periodic_nvl_watch()
                except Exception:
                    pass

            # This is the authoritative successor-decision sample. Publish
            # its delta after any late NVL narration and before the request so
            # the mutation belongs to this action, never the next one.
            _vnf_publish_inventory_stats(inventory, stats)

            # Push immediately with pre-render data.  The scraper will
            # push a game_state event with post-transform enriched data
            # on the next tick (interactions, stats, screen_buttons).
            if not _owns_menu():
                return None
            req_id = request_scope.publish(**_req_kwargs)
            if req_id is None:
                _vnf_flush_pending_menu_caption()
                return None
            if not _owns_menu():
                request_scope.finish(dict(type="choice_withdrawn", success=False,
                    reason="Menu ownership changed during publication."))
                return None
            _vnf_commit_pending_menu_caption()
            _wrapper_req = _VNF_NATIVE_LIST_TYPE([req_id])  # mutable; vis check may update
            if vnf_player.debug:
                _vnf_log("Choice request sent with ID: %s" % req_id)

            _vnf_log(u"Choice request {}{}: {}".format(req_id, " [NVL]" if is_nvl else "", choice_labels))

            if _vnf_menu_hooks:
                _vnf_fire_menu_hooks("entry", {
                    "req_id": req_id,
                    "choice_count": len(choice_labels),
                    "choices": list(choice_labels),
                    "is_nvl": is_nvl,
                    "mode": "hybrid" if vnf_player.allow_user_override else "external",
                })
            if not _owns_menu():
                request_scope.finish(dict(type="choice_withdrawn", success=False,
                    reason="Menu ownership changed during entry hooks."))
                return None

            # Schedule post-render visibility check.
            # The periodic callback will scrape rendered ChoiceReturn
            # buttons and filter out choices not visible on screen.
            if vnf_player.filter_hidden_choices:
                _vnf_pending_vis_check[0] = _VNF_NATIVE_DICT_TYPE({
                    "wrapper_req": _wrapper_req,
                    "req_id": req_id,
                    "choices": _VNF_NATIVE_LIST_TYPE(choices),
                    "value_map": _VNF_NATIVE_DICT_TYPE(value_map),
                    "choice_labels": _VNF_NATIVE_LIST_TYPE(choice_labels),
                    "req_kwargs": _VNF_NATIVE_DICT_TYPE(_req_kwargs),
                })

            # Save menu context for resync recovery.
            # Auto-skip and explicit admission own one menu object. A late
            # handover must retain the renderer observed during delegation.
            _choice_menu.update({
                "req_kwargs": _VNF_NATIVE_DICT_TYPE(_req_kwargs),
                "value_map": _VNF_NATIVE_DICT_TYPE(value_map),
                "choices": _VNF_NATIVE_LIST_TYPE(choices),
                "req_id": req_id,
                "logical_request_id": req_id,
                "wrapper_req": _wrapper_req,
                "scope": request_scope,
                "frame": _frame,
                "layout": _choice_menu["layout"],
                "pre_sets": _VNF_NATIVE_DICT_TYPE(
                    (key, tuple(settings)) for key, settings in _vnf_runtime._vnf_choice_pre_sets.items()),
            })
            _vnf_current_menu_context[0] = _choice_menu
            if strict:
                _vnf_current_menu_context[0]["autoskip_owner"] = (
                    _menu_owner, _menu_timeline, _menu_context, _menu_depth)

            # Unified path: both hybrid and external-only go through
            # original_fn() so the interaction cycle runs (periodic
            # callbacks, screen scraping, pre-resolve steps, etc.).
            # External mode: no pacing delay, mouse blocked, observation
            # resolves immediately.
            _is_external = not vnf_player.allow_user_override
            _pacing_delay = 0 if late else _compute_pacing_delay(choices)

            if _pacing_delay > 0:
                def _deferred_activate():
                    _vnf_set_active_choice_request(req_id, value_map, choices=choices, scope=request_scope)
                _vnf_deferred_choice[0] = (_vnf_time_monotonic() + _pacing_delay, _deferred_activate)
            else:
                _vnf_set_active_choice_request(req_id, value_map, choices=choices,
                                               external_mode=_is_external, scope=request_scope)

            return _VNF_NATIVE_DICT_TYPE(choices=choices, value_map=value_map,
                wrapper_req=_wrapper_req, external=_is_external)

        _published = _VNF_NATIVE_LIST_TYPE([None])
        _scheduled_skip = _VNF_NATIVE_LIST_TYPE([None])

        def _report_menu_outcome(rv):
            # The menu already consumed the setup. Receipt delivery
            # (including callers without a nonce) cannot undo it.
            _vnf_finish_choice_attempt(_vnf_request.choice_attempt, False,
                                      resolution="resolved_elsewhere")
            try:
                _vnf_report_menu_outcome_for_pending_choice(_published[0]["value_map"], rv)
            except Exception as _report_exc:
                _vnf_request.action_nonce = None
                _vnf_log(u"Pending choice report failed: {0}".format(_vnf_text(_report_exc)))

        def _retire_published(reason=None):
            _vnf_client.cancel_request_retry(_published[0]["wrapper_req"][0])
            if _owns_menu(require_enabled=False):
                _vnf_deferred_choice[0] = None
                _vnf_pending_vis_check[0] = None
                _vnf_current_menu_context[0] = None
                if reason is None:
                    _vnf_clear_active_request()
                else:
                    _vnf_clear_active_request(reason)

        def _split_menu():
            """Close this game function's own request before it returns.

            Its delegated menu returned the answer, or it draws another menu
            instead. Every later menu is published by its own wrapper call.
            """
            if _frame.get("split"):
                return
            _frame["split"] = True
            returned = _frame.get("delegated_return")
            if _published[0] is not None:
                if returned is not None:
                    _report_menu_outcome(returned[0])
                _retire_published(None if returned is not None else
                                  "The game's menu function shows other choices.")
                published, _published[0] = _published[0], None
                if returned is not None:
                    _complete_menu(returned[0], published)
                else:
                    request_scope.finish(dict(type="choice_withdrawn", success=False,
                        reason="The game's menu function shows other choices."))
                    # The menu drawn instead is the restored interaction.
                    _vnf_abandon_rewind_hold(getattr(request_scope, "rewind_hold", None))
                    # Only the withdrawn request carried the narrated prompt.
                    prompt = u"\n".join(_vnf_text(c["label"]) for c in published["choices"]
                                        if c.get("caption") and c.get("label")
                                        and "_native_choice_ordinal" not in c)
                    if prompt:
                        _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
                            type="narration", text=prompt, mode="adv", menu_caption=True))
            else:
                caption = _frame.pop("autoskip_caption", None)
                if returned is not None:
                    _vnf_flush_pending_menu_caption()
                    if caption:
                        _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
                            type="narration", text=caption, mode="adv", menu_caption=True))
                    _note_unpublished_outcome(returned[0])
                _frame.pop("autoskip_armed", None)
                _frame["resolved_by"] = None
            _vnf_autoskip.clear_resolve()

        def _note_unpublished_outcome(rv):
            if _frame["resolved_by"] == "auto_skip":
                if _scheduled_skip[0] is not None:
                    _vnf_client.push_event(_scheduled_skip[0])
                # The shim's own pick of the only option is a choice made,
                # like a pick through a published request.
                note_choice = globals().get("_vnf_note_story_choice")
                if callable(note_choice):
                    note_choice()
            elif _frame.get("autoskip_armed") and _frame.get("resolved_by") is None:
                labels = [c["label"] for c in choices if c.get("index") in value_map
                          and _returned_value_matches(value_map[c["index"]], rv)]
                # A result matching no choice came from a timer, HUD or
                # game code, not a human pick.
                if labels:
                    note_choice = globals().get("_vnf_note_story_choice")
                    if callable(note_choice):
                        note_choice()
                    _vnf_client.push_event(dict(type="user_choice", label=(
                        labels[0] if len(labels) == 1 else _vnf_text(rv)),
                        resolved_by="user", timestamp=_vnf_time.time()))
                _vnf_autoskip.last_label = None

        _choice_menu["split"] = _split_menu
        _vnf_runtime.menu_records[_menu_owner] = _choice_menu

        def _run_native_menu():
            try:
                # The SDK creates a new native screen in display_menu.
                # Pre-entry callbacks must not claim a retained equal menu;
                # compare the native screen, since its Transform can persist.
                _binding = _menu_input[5]
                if _binding is not None:
                    try:
                        _previous = renpy.exports.get_screen(_binding["screen"], layer=_binding["layer"])
                        _binding["previous_screen"] = _vnf_native_screen_displayable(_previous)
                        _binding["entered"] = True
                    except Exception:
                        _binding["entered"] = False
                rv = _vnf_call_native_menu(original_fn, items, args, kwargs, _menu_input)
                _frame["returned"] = True
            except _VNF_CONTROL_EXCEPTIONS as _menu_control:
                try:
                    _frame["left_by"] = _menu_control
                except Exception:
                    pass  # Bookkeeping must never replace the engine's exception.
                if _published[0] is not None and _owns_menu(require_enabled=False):
                    _vnf_finish_choice_attempt(_vnf_request.choice_attempt, False,
                                              resolution="resolved_elsewhere")
                    try:
                        # not refused: the menu ended under the act.
                        _vnf_report_pending_choice(False,
                            "The menu ended before the requested choice was selected.",
                            reason="menu_resolved_elsewhere", resolution="resolved_elsewhere")
                    except Exception as _report_exc:
                        _vnf_request.action_nonce = None
                        _vnf_log(u"Pending choice report failed: {0}".format(_vnf_text(_report_exc)))
                    _vnf_clear_active_request("The menu ended before the requested choice was selected.")
                # A Jump out of the menu ends this visit: the next visit's
                # spoken prompt is new, not a redisplay to suppress. This
                # must never replace the engine's control exception.
                try:
                    _vnf_last_dialogue_push[:] = [None, None, 0.0]
                except Exception:
                    pass
                raise _menu_control
            else:
                if _published[0] is not None and _owns_menu(require_enabled=False):
                    _report_menu_outcome(rv)
            finally:
                try:
                    _left_by = _frame.get("left_by")
                    _jump_types = tuple(_type for _type in (
                        getattr(renpy.game, "JumpException", None),
                        getattr(renpy.game, "JumpOutException", None),
                        getattr(renpy.game, "CallException", None)) if _type is not None)
                    # Only a proven normal return or a Jump/Call keeps the
                    # story the caption belongs to; load and rollback
                    # (8.5 raises them outside CONTROL_EXCEPTIONS) do not.
                    if _published[0] is None and (_frame.get("returned") or (
                            _jump_types and isinstance(_left_by, _jump_types))):
                        # The player saw an armed menu's captions when it ended
                        # normally or by a Jump; a load or rollback replaces the
                        # timeline they belong to. Without a published request
                        # nothing else carries them (rule B): the staged narrated
                        # prompt first, then value-None item captions.
                        _vnf_flush_pending_menu_caption()
                        _autoskip_caption = _frame.pop("autoskip_caption", None)
                        if _autoskip_caption:
                            _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
                                type="narration", text=_autoskip_caption, mode="adv", menu_caption=True))
                    elif _published[0] is None and _frame.get("autoskip_armed"):
                        # Load, rollback or reset: the timeline these captions belong
                        # to is gone; the outer flushes must not publish the prompt.
                        _vnf_commit_pending_menu_caption()
                except Exception:
                    pass  # Diagnostics never replace the engine's control exception.
                if _published[0] is not None:
                    _retire_published()
            if _published[0] is not None and _owns_menu(require_enabled=False):
                _complete_menu(rv, _published[0])
            elif _owns_menu(require_enabled=False):
                _note_unpublished_outcome(rv)
            _vnf_last_dialogue_push[:] = [None, None, 0.0]
            return rv

        # A returned value names a row by identity (or plain value);
        # never by running a game-defined equality on other rows.
        _returned_value_matches = _vnf_same_return_value

        def _complete_menu(rv, published):
            choices, value_map = published["choices"], published["value_map"]
            _wrapper_req, _is_external = published["wrapper_req"], published["external"]
            if (_choice_menu.get("req_id") == _wrapper_req[0]
                    and _choice_menu.get("value_map")):
                # The visibility filter and live re-filter renumber this
                # menu after publication; _frame["index"] counts in the
                # current numbering.
                choices = _choice_menu.get("choices") or choices
                value_map = _choice_menu["value_map"]
            completed = _frame.get("completion")
            if completed is None or not _returned_value_matches(completed["value"], rv):
                completed = None
                _frame.update(resolved_by=None, index=None)
            # Figure out who resolved this returning interaction.
            _was_auto_resolved = _frame["resolved_by"] == "auto_skip"
            _vnf_autoskip.resolved_flag = False
            _was_shim_resolved = _frame["resolved_by"] == "shim"
            _vnf_shim_resolved_flag[0] = False
            if _was_auto_resolved:
                resolved_by = "auto_skip"
            elif _was_shim_resolved:
                resolved_by = "external" if _is_external else "shim"
            else:
                resolved_by = "user"

            matched_labels = [c["label"] for c in choices
                              if c.get("index") in value_map
                              and (_frame["index"] is None or c["index"] == _frame["index"])
                              and _returned_value_matches(value_map[c["index"]], rv)]
            if resolved_by == "user" and not matched_labels:
                # No choice returns this value: a timer, HUD control or
                # game code ended the menu, not a human pick.
                resolved_by = "other"
            # Native display_menu may give distinct choices equal return
            # values. Never claim the first label was selected in that case.
            chosen_label = (completed["label"] if completed is not None
                and _returned_value_matches(completed["value"], rv) and completed.get("label") is not None else
                matched_labels[0] if len(matched_labels) == 1 else _vnf_text(rv))

            # The interaction, not subsequent narration, retires its request.
            _vnf_log(u"Choice resolved by {}: {}".format(resolved_by, chosen_label))
            request_scope.finish(dict(
                type="choice_resolved",
                request_id=_wrapper_req[0],
                label=chosen_label,
                resolved_by=resolved_by,
                choice_source=(completed or {}).get("source"),
                choice_resolver=(completed or {}).get("resolver"),
                timestamp=_vnf_time.time(),
                **({"ambiguous_labels": matched_labels} if len(matched_labels) > 1 else {})
            ))

            note_choice = globals().get("_vnf_note_story_choice")
            if matched_labels and callable(note_choice):
                # An option was picked when the returned value is an
                # option's, whoever activated it. A timer, HUD control or
                # game code ending the menu (agent click included) is not.
                note_choice()
            note_rewind_point = globals().get("_vnf_note_choice_rollback_point")
            if matched_labels and callable(note_rewind_point):
                # A rewind point: the rows this menu offered as selectable
                # (after adapters and the visibility filter), counted from
                # what was published, never by asking the game again.
                _vnf_engine_entry(note_rewind_point, _vnf_bi_sum(
                    1 for c in choices if c.get("index") in value_map and not c.get("disabled")))

            # Push a visible event when the user clicks a choice
            # in the game window, so the LLM/client can see it.
            if resolved_by == "user":
                _vnf_client.push_event(dict(
                    type="user_choice",
                    label=chosen_label,
                    req_id=_wrapper_req[0],
                    timestamp=_vnf_time.time(),
                ))

            if _vnf_menu_hooks:
                _vnf_fire_menu_hooks("exit", {
                    "req_id": _wrapper_req[0],
                    "resolved_by": resolved_by,
                    "chosen_label": chosen_label,
                    "is_nvl": is_nvl,
                })

            # post_action_delay is owned by the next observation's pacing
            # deadline. Sleeping here freezes the engine between menus.


        _strict_autoskip_request = False
        # Auto-skip single-option choices: if there's exactly one
        # selectable choice, resolve it immediately without pushing
        # a choice_request to the bridge.
        # Loop guard: if this exact label was auto-skipped on the
        # immediately preceding menu call (no other menu in between),
        # it's a runaway loop.  Legitimate hub returns always have
        # other menus (dialogue choices) between repetitions.
        if (vnf_player.auto_skip_single_choice and len(choice_labels) == 1 and len(value_map) == 1
                # Automatic resolution only returns the native value. A
                # choice needing adapter setup must use the normal request
                # and explicit-act path, which owns those steps.
                and not _vnf_bi_any(_aug_pre_sets.get(key) or _aug_pre_resolve.get(key)
                            for key in value_map)
                and not _vnf_bi_any(row.get("_choice_policy", {}).get("source") == "adapter_promoted"
                            for row in choices)
                and getattr(_vnf_runtime, "rewind_hold", None) is None):
            only_idx = list(value_map.keys())[0]
            only_value = value_map[only_idx]
            only_label = choice_labels[0]
            _is_loop = _vnf_is_autoskip_loop(only_label)
            # Check the predicate — mods can block auto-skip for
            # menus that act as containers (e.g. question hubs).
            _predicate_allows = _vnf_auto_skip_predicate_allows(only_label)
            _allow_skip = _predicate_allows
            # Transform-driven pause: screen transforms can append
            # reasons to _vnf_autoskip.pause_reasons to block
            # auto-skip for the current interaction.
            # Also run a fresh scrape+transform so pause reasons
            # from screens that just appeared (same interaction
            # cycle) are captured before the auto-skip decision.
            _strict_autoskip_request = bool(_allow_skip and not _is_loop)
            _entry_ready = _vnf_autoskip_ready(choices, value_map, _menu_input, _choice_menu) if _allow_skip else False
            if _allow_skip and not _entry_ready:
                _vnf_log(u"Auto-skip paused by transforms: {}".format(
                    ", ".join(_vnf_autoskip.pause_reasons)))
                _allow_skip = False

            if not _is_loop and _allow_skip and _owns_menu():
                _vnf_log(u"Auto-skipping single choice: {}".format(only_label))
                # Value-None caption rows drawn as menu items (no
                # narrator_menu, or a Python display_menu) were never
                # said; the manual path carries them in the request.
                # Rows restored from a narrated `menu:` have no item
                # ordinal. Published when the menu ends without a
                # request; a manual fallback request is their owner.
                _caption_text = u"\n".join(_vnf_text(c.get("label")) for c in choices
                                           if c.get("caption") and c.get("label")
                                           and "_native_choice_ordinal" in c)
                _frame["autoskip_caption"] = _caption_text or None
                # Compute pacing delay up front so we can include it
                # in the auto_skipped event for clients.
                if vnf_player.allow_user_override:
                    _skip_delay = _vnf_bi_max(vnf_player.post_action_delay, 2.0)
                    if vnf_player.pacing == "text" and vnf_player.reading_cps > 0:
                        _narr_len = len(_vnf_runtime.last_say_text) if _vnf_runtime.last_say_text else 0
                        _narr_len += len(_caption_text)
                        if _narr_len == 0:
                            _nvl = getattr(renpy.store, "nvl_list", None) or []
                            if _nvl and _nvl[-1] and len(_nvl[-1]) >= 2 and _nvl[-1][1]:
                                _narr_len = len(_vnf_text(_nvl[-1][1]))
                        _skip_delay = _vnf_bi_max(_skip_delay, _narr_len / float(vnf_player.reading_cps))
                else:
                    _skip_delay = vnf_player.post_action_delay
                # Check the event filter — mods can suppress
                # bookkeeping labels while keeping narrative ones.
                _frame["autoskip_armed"] = True
                _skip_filter = vnf_player.auto_skip_event_filter
                try:
                    # Mod-provided; must not crash the menu path.
                    _emit = _skip_filter(only_label) if _skip_filter else True
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception as exc:
                    _vnf_note_adapter_failure("auto_skip_event_filter", _skip_filter, _vnf_bi_type(exc).__name__)
                    _emit = True
                if _emit:
                    _as_ev = dict(
                        type="auto_skipped",
                        label=only_label,
                        delay=_skip_delay,
                    )
                    # Preserve unavailable alternatives after this menu's
                    # live frame is gone. These are information only; the
                    # existing confirmed completion owns their delivery.
                    _disabled_labels = _VNF_NATIVE_LIST_TYPE(
                        c["label"] for c in choices
                        if c.get("disabled") and not c.get("caption")
                        and c.get("label"))
                    if _disabled_labels:
                        _as_ev["disabled_choices"] = _disabled_labels
                    # Include current narrative text so clients can
                    # display it inline without needing history -v.
                    if _vnf_current_autoskip_text():
                        _as_ev["text"] = _vnf_current_autoskip_text()
                    _scheduled_skip[0] = _as_ev
                    if _vnf_menu_hooks:
                        _vnf_fire_menu_hooks("auto_skip", {
                            "label": only_label,
                            "delay": _skip_delay,
                            "pause_reasons": list(_vnf_autoskip.pause_reasons),
                        })
                    # Scrape visible screens so the LLM sees the
                    # current screen state alongside the skip.
                    try:
                        _vnf_scrape_visible_screens()
                    except _VNF_CONTROL_EXCEPTIONS:
                        raise
                    except Exception:
                        pass
                # Invoke mod cleanup callback (e.g. nvl_clear).
                _skip_cb = vnf_player.auto_skip_callback
                if _skip_cb:
                    _vnf_call_adapter_observer("auto_skip", _skip_cb, only_label)
                # Hooks can change the active menu or introduce a blocker.
                # Commit only the owner whose native call we are entering.
                if not _owns_menu():
                    return original_fn(items, *args, **kwargs)
                _ready_after_hooks = _vnf_autoskip_ready(choices, value_map, _menu_input, _choice_menu)
                if not _owns_menu():
                    return original_fn(items, *args, **kwargs)
                if not _ready_after_hooks:
                    _published[0] = _publish_menu(choices, value_map, choice_labels,
                        _aug_pre_sets, _aug_pre_resolve, late=True, strict=True)
                    return _run_native_menu()
                _vnf_autoskip.last_label = only_label
                _vnf_autoskip.last_text = _vnf_current_autoskip_text()
                _vnf_autoskip.just_skipped = True
                # Run the full menu interaction cycle so the game
                # engine maintains its state (NVL buffers,
                # checkpoints, etc.).  The periodic callback
                # auto-resolves after the pacing delay.
                # In external mode, delay is 0 (resolve on first tick).
                if not vnf_player.allow_user_override:
                    _skip_delay = 0
                _vnf_autoskip.resolve_after = _vnf_time_monotonic() + _skip_delay
                try:
                    _vnf_autoskip.resolve_depth = len(renpy.game.contexts)
                except Exception:
                    _vnf_autoskip.resolve_depth = None
                _vnf_autoskip.resolve_owner = _vnf_runtime.active_menu_serial
                _vnf_autoskip.resolve_context = _menu_context
                _vnf_autoskip.resolve_timeline = _menu_timeline
                _vnf_autoskip.blocked_since = None
                _vnf_autoskip.ready = True
                _vnf_autoskip.resolve_actions = _VNF_NATIVE_LIST_TYPE(
                    value for label, value in items if _vnf_bi_type(value).__name__ == "ChoiceReturn")
                _vnf_autoskip.resolve_location = getattr(_menu_context, "current", None)
                _vnf_autoskip.resolve_native_input = _menu_input
                _vnf_autoskip.resolve_menu = _choice_menu
                _vnf_autoskip.next_check = 0.0
                _vnf_autoskip.resolve_value = only_value
                _vnf_autoskip.highlighted = (not vnf_player.allow_user_override)
                _vnf_autoskip.resolve_choices = _VNF_NATIVE_LIST_TYPE(choices)
                _vnf_autoskip.resolve_value_map = _VNF_NATIVE_DICT_TYPE(value_map)
                def _handover():
                    if not _owns_menu() or _published[0] is not None:
                        return
                    _published[0] = _publish_menu(choices, value_map, choice_labels,
                        _aug_pre_sets, _aug_pre_resolve, late=True, strict=True)
                _vnf_autoskip.handover = _handover
                return _run_native_menu()
            else:
                if _is_loop:
                    _vnf_log("Auto-skip loop detected (consecutive repeat of '{}'), "
                             u"pushing as choice_request".format(only_label))
                elif not _allow_skip:
                    # Predicate-blocked menus are published like any other
                    # when the agent can see a row; the agent and, in hybrid
                    # mode, the player both resolve the request.
                    # Pause-reason-blocked menus are published too.
                    _blocked_by_pause = bool(_vnf_autoskip.pause_reasons)
                    if not _predicate_allows:
                        _vnf_log("Auto-skip blocked by predicate for '{}', "
                                 u"pushing as choice_request".format(only_label))
                    elif _blocked_by_pause:
                        _vnf_log("Auto-skip paused by transforms for '{}', "
                                 u"pushing as choice_request".format(only_label))
                    else:
                        _vnf_log("Auto-skip blocked for '{}', "
                                 u"pushing as choice_request".format(only_label))
                _vnf_autoskip.just_skipped = False

        _published[0] = _publish_menu(choices, value_map, choice_labels,
            _aug_pre_sets, _aug_pre_resolve, strict=_strict_autoskip_request)
        if _published[0] is None and _frame.pop("no_selectable_row", False) and _owns_menu():
            try:
                rv = original_fn(items, *args, **kwargs)
            finally:
                # As in _run_native_menu: the next visit's spoken prompt is new.
                _vnf_last_dialogue_push[:] = [None, None, 0.0]
            # A pick of its option is still a choice made (FR-31);
            # a HUD or game-code value is not.
            note_choice = globals().get("_vnf_note_story_choice")
            if callable(note_choice) and _vnf_bi_any(
                    _returned_value_matches(value, rv) for value in value_map.values()):
                note_choice()
            return rv
        return _run_native_menu()

    return _VNFPublicCallable(
        _wrapper, public_name or ("nvl_menu" if is_nvl_menu else "renpy.display_menu"), original_fn)

# Create the ADV menu wrapper bound to _vnf_original_display_menu.
_vnf_display_menu_wrapper = _vnf_make_menu_wrapper(_vnf_original_display_menu, is_nvl_menu=False)
_vnf_call_owners_seen = _VNF_NATIVE_SET_TYPE()
for _vnf_call_owner, _vnf_call_name in ((renpy, "renpy.call_screen"), (renpy.exports, "renpy.exports.call_screen")):
    if _vnf_bi_id(_vnf_call_owner) in _vnf_call_owners_seen:
        continue
    _vnf_call_owners_seen.add(_vnf_bi_id(_vnf_call_owner))
    _vnf_call_owner.call_screen = _vnf_wrap_menu_call_screen(
        _vnf_save_original(_vnf_call_name, _vnf_call_owner, "call_screen"), _vnf_call_name)

def _vnf_install_display_menu_wrappers(owners):
    """Patch display_menu everywhere it might be referenced.

    A game that replaced the renderer during its own init keeps it: wrap
    whatever is current at this late init, so a disabled shim also falls
    back to the game's renderer, not the SDK's.
    """
    wrappers = _VNF_NATIVE_DICT_TYPE()
    for owner in owners:
        current = getattr(owner, "display_menu", None)
        if _vnf_bi_any(current is wrapper for wrapper in wrappers.values()):
            continue  # The store's renpy can be renpy.exports itself.
        if (current is None or current is _vnf_original_display_menu
                or current is _vnf_early_display_menu
                or isinstance(current, _VNFPublicCallable)):
            owner.display_menu = _vnf_display_menu_wrapper
            continue
        if _vnf_bi_id(current) not in wrappers:
            wrappers[_vnf_bi_id(current)] = _vnf_make_menu_wrapper(
                current, public_name="renpy.display_menu")
        owner.display_menu = wrappers[_vnf_bi_id(current)]

_vnf_install_display_menu_wrappers((renpy.exports, renpy))

# One NVL holder preserves the engine's `menu == nvl_menu` mode check.
_vnf_nvl_menu_wrapper = None
if _vnf_original_nvl_menu is not None:
    _vnf_nvl_menu_wrapper = _vnf_make_menu_wrapper(_vnf_original_nvl_menu, is_nvl_menu=True)

_vnf_store_menu_orig = getattr(renpy.store, "menu", None)
if _vnf_store_menu_orig is not None:
    if _vnf_store_menu_orig == _vnf_original_nvl_menu:
        renpy.store.menu = _vnf_nvl_menu_wrapper
    elif (_vnf_store_menu_orig is _vnf_original_display_menu
            or _vnf_store_menu_orig is _vnf_early_display_menu):
        renpy.store.menu = _vnf_display_menu_wrapper
    else:
        renpy.store.menu = _vnf_make_menu_wrapper(_vnf_store_menu_orig, public_name="menu")
else:
    renpy.store.menu = _vnf_display_menu_wrapper

if _vnf_nvl_menu_wrapper is not None:
    renpy.store.nvl_menu = _vnf_nvl_menu_wrapper
    if hasattr(renpy.exports, "nvl_menu"):
        renpy.exports.nvl_menu = _vnf_nvl_menu_wrapper
    if hasattr(renpy, "nvl_menu"):
        renpy.nvl_menu = _vnf_nvl_menu_wrapper

# -------------------------------------------------------------------------
# 3b. NVL Event Hooks -- capture nvl clear / nvl show / nvl hide
# -------------------------------------------------------------------------
#
# These NVL lifecycle events are important for external clients to
# understand page breaks and mode transitions.  Without them, an LLM
# reading the transcript has no idea when the NVL page was cleared or
# when the game switched between NVL and ADV presentation.

# Hook nvl_clear (called by "nvl clear" statement).
def _vnf_observe_nvl_boundary(kind):
    if not vnf_player.enabled:
        return
    if kind in ("clear", "hide"):
        # Independent observer failures must not retain the old page's
        # local occurrence state after native clear/hide succeeds. Control
        # exceptions still propagate through each boundary immediately.
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        _vnf_engine_entry(_vnf_flush_nvl_entries, "pre-" + kind, True)
    if kind == "clear":
        _vnf_engine_entry(_vnf_reset_nvl_capture_state)
    elif kind == "hide":
        _vnf_nvl_callback_occurrences[:] = []
    _vnf_engine_entry(_vnf_client.push_event, dict(type="nvl_" + kind))
    _vnf_log("nvl " + kind)

_vnf_original_nvl_clear = (_vnf_save_original("nvl_clear", renpy.store, "nvl_clear")
    if getattr(renpy.store, "nvl_clear", None) is not None else None)
if _vnf_original_nvl_clear is not None:
    def _vnf_nvl_clear_wrapper(*args, **kwargs):
        _vnf_engine_entry(_vnf_observe_nvl_boundary, "clear")
        return _vnf_original_nvl_clear(*args, **kwargs)
    _vnf_nvl_clear_wrapper = _VNFPublicCallable(_vnf_nvl_clear_wrapper, "nvl_clear", _vnf_original_nvl_clear)
    renpy.store.nvl_clear = _vnf_nvl_clear_wrapper

# Hook nvl_show (called by "nvl show" statement).
_vnf_original_nvl_show = (_vnf_save_original("nvl_show", renpy.store, "nvl_show")
    if getattr(renpy.store, "nvl_show", None) is not None else None)
if _vnf_original_nvl_show is not None:
    def _vnf_nvl_show_wrapper(*args, **kwargs):
        _vnf_engine_entry(_vnf_observe_nvl_boundary, "show")
        return _vnf_original_nvl_show(*args, **kwargs)
    _vnf_nvl_show_wrapper = _VNFPublicCallable(_vnf_nvl_show_wrapper, "nvl_show", _vnf_original_nvl_show)
    renpy.store.nvl_show = _vnf_nvl_show_wrapper

# Hook nvl_hide (called by "nvl hide" statement).
_vnf_original_nvl_hide = (_vnf_save_original("nvl_hide", renpy.store, "nvl_hide")
    if getattr(renpy.store, "nvl_hide", None) is not None else None)
if _vnf_original_nvl_hide is not None:
    def _vnf_nvl_hide_wrapper(*args, **kwargs):
        _vnf_engine_entry(_vnf_observe_nvl_boundary, "hide")
        return _vnf_original_nvl_hide(*args, **kwargs)
    _vnf_nvl_hide_wrapper = _VNFPublicCallable(_vnf_nvl_hide_wrapper, "nvl_hide", _vnf_original_nvl_hide)
    renpy.store.nvl_hide = _vnf_nvl_hide_wrapper

# -------------------------------------------------------------------------
# 4. Input Interception
# -------------------------------------------------------------------------

_vnf_original_input = _vnf_save_original("input", renpy.exports, "input")

def _vnf_transform_input_prompt(prompt, default="", screen="input"):
    transform = getattr(vnf_player, "input_prompt_transform", None)
    if not transform:
        return prompt
    try:
        import inspect as _input_inspect
        call_args = (prompt, default, screen)
        try:
            signature = getattr(_input_inspect, "signature", None)
            if signature is not None:
                signature(transform).bind(*call_args)
            elif (_input_inspect.isfunction(transform)
                  or _input_inspect.ismethod(transform)):
                _input_inspect.getcallargs(transform, *call_args)
        except TypeError:
            call_args = (prompt,)
        except (ValueError, AttributeError):
            pass  # Opaque callables get the current contract, once.
        result = transform(*call_args)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        _vnf_note_adapter_failure("input_prompt", transform, _vnf_bi_type(exc).__name__)
        _vnf_log("input_prompt_transform error: %s" % _vnf_text(
            exc, "unknown prompt transform failure"))
        return prompt
    if result is None:
        return prompt
    return _vnf_stringify(result)

def _vnf_native_input_current(scope):
    """An unpublished prompt belongs to this exact native invocation."""
    return (vnf_player.enabled
            and scope is getattr(_vnf_runtime, "native_input_scope", None)
            and not scope.finished
            and scope.input_timeline == _vnf_runtime.timeline_serial
            and scope.poll_context is renpy.game.context()
            and scope.poll_location is scope.poll_context.current)

def _vnf_retire_before_native_input(previous_scope):
    """An unpublished input cannot leave an older request actionable."""
    _vnf_suspend_foreign_menu()
    request_id = _vnf_request.request_id
    if request_id is None:
        return
    was_input = _vnf_request.is_input
    delivery = _vnf_request.input_delivery if was_input else {}
    event = dict(type="input_resolved" if was_input else "choice_withdrawn",
        request_id=request_id, success=False, reason="A native text input took over the interaction.")
    if was_input and delivery.get("input_nonce"):
        event["input_nonce"] = delivery["input_nonce"]
    if was_input and delivery.get("masked"):
        event["masked"] = True
    # Invalidate local delivery even if the transport refuses the event.
    try:
        _vnf_client.push_event_sync(event)
    finally:
        _vnf_clear_active_request()
        if getattr(_vnf_runtime, "_vnf_synthetic_input_req", None) == request_id:
            _vnf_retire_synthetic_input()
        if previous_scope is not None and previous_scope.request_id == request_id:
            # A parent native input can resume after a nested one. It must
            # publish a newly observed request, never reuse the delivery
            # that was just withdrawn for the child interaction.
            previous_scope.request_id = None
            previous_scope.input_prompt_attempted = False
            previous_scope.input_delivery = _VNF_NATIVE_DICT_TYPE(
                (key, value) for key, value in previous_scope.input_delivery.items()
                if key in ("screen", "screen_name", "screenless", "screen_layer", "masked", "constraints"))

def _vnf_native_prompt_text(root, prompt):
    """Read one materialized Text by its original parameter, passively.

    No translation/substitution, tree callbacks, or custom properties are
    evaluated here. An ambiguous or opaque prompt needs the marked raw
    fallback; it cannot prevent publication of an otherwise owned input.
    """
    strings = (_vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b""))
    if not _vnf_bi_any(_vnf_bi_type(prompt) is cls for cls in strings):
        return None
    list_types = tuple(cls for cls in (_VNF_NATIVE_LIST_TYPE,
        getattr(getattr(renpy, "revertable", None), "RevertableList", None),
        getattr(getattr(renpy, "python", None), "RevertableList", None)) if cls is not None)
    layout = renpy.display.layout
    viewport = getattr(renpy.display, "viewport", None) or layout
    transform = getattr(renpy.display, "transform", getattr(renpy.display, "motion", None))
    containers = tuple(cls for cls in (
        renpy.display.screen.ScreenDisplayable,
        getattr(layout, "Container", None), getattr(layout, "MultiBox", None),
        getattr(layout, "Window", None), getattr(layout, "Grid", None),
        getattr(layout, "Side", None), getattr(viewport, "Viewport", None),
        getattr(viewport, "VPGrid", None),
        getattr(renpy.display.behavior, "Button", None),
        getattr(renpy.display.behavior, "ImageButton", None),
        getattr(transform, "Transform", None), getattr(transform, "ATLTransform", None),
    ) if cls is not None)
    image = getattr(renpy.display, "image", None)
    imagelike = getattr(renpy.display, "imagelike", None)
    im = getattr(renpy.display, "im", None)
    leaves = tuple(cls for cls in (
        getattr(layout, "Null", None), getattr(renpy.display.behavior, "Input", None),
        getattr(renpy.display.behavior, "Keymap", None),
        getattr(renpy.display.behavior, "MouseArea", None),
        getattr(renpy.display.behavior, "Timer", None),
        getattr(renpy.display.behavior, "RollForward", None),
        getattr(renpy.display.behavior, "OnEvent", None),
        getattr(im, "Image", None), getattr(imagelike, "Solid", None),
    ) if cls is not None)
    pending, seen, matches = [(root, 0)], set(), []
    while pending:
        node, depth = pending.pop()
        if node is None:
            continue
        if _vnf_bi_id(node) in seen or depth > 32 or len(seen) >= 256:
            return None
        seen.add(_vnf_bi_id(node))
        fields = _vnf_binding_instance_dict(node)
        if fields is None:
            return None
        if _vnf_bi_type(node) is renpy.text.text.Text:
            source = fields.get("text_parameter")
            # Text wraps a lone string in a native list; a list literal
            # in screen code (text [prompt]) is the store's Revertable one.
            if (_vnf_bi_type(source) in list_types
                    and _VNF_NATIVE_LIST_TYPE.__len__(source) == 1):
                source = _VNF_NATIVE_LIST_TYPE.__getitem__(source, 0)
            if (_vnf_bi_any(_vnf_bi_type(source) is cls for cls in strings) and source == prompt
                    and fields.get("tokenized") is not True and fields.get("mask") is None):
                text = fields.get("text")
                if _vnf_bi_type(text) is not _VNF_NATIVE_LIST_TYPE or not _vnf_bi_all(
                        _vnf_bi_any(_vnf_bi_type(part) is cls for cls in strings) for part in text):
                    return None
                matches.append(_vnf_plain_text(u"".join(_vnf_text(part) for part in text), allow=set(),
                                              tokens=_vnf_rendered_text_tokens(node)))
                if len(matches) > 1:
                    return None
            continue
        if _vnf_bi_type(node) is getattr(image, "ImageReference", None):
            # render() has already resolved this target. Never call
            # find_target() or ignore text concealed by an image name.
            target = fields.get("target")
            if target is None:
                return None
            pending.append((target, depth + 1))
            continue
        if not _vnf_bi_any(_vnf_bi_type(node) is cls for cls in containers):
            if _vnf_bi_any(_vnf_bi_type(node) is cls for cls in leaves):
                continue
            return None  # Opaque rendering may conceal another prompt.
        if (_vnf_bi_type(node) is getattr(renpy.display.behavior, "ImageButton", None)
                and fields.get("current_child") is None):
            # Older SDKs do not retain the selected image child. Choosing
            # from state_children would re-evaluate native style/getters.
            return None
        children = fields.get("children")
        if "current_child" in fields:
            children = (fields["current_child"],)
        elif children is not None:
            if _vnf_bi_type(children) is not _VNF_NATIVE_LIST_TYPE:
                return None
        else:
            children = (fields.get("child"),)
        pending.extend((child, depth + 1) for child in children)
    return matches[0] if len(matches) == 1 else None

def _vnf_input_after_draw():
    scope = getattr(_vnf_runtime, "native_input_scope", None)
    if (scope is None or not _vnf_native_input_current(scope)
            or renpy.exports.current_interact_type() != "input"):
        return
    delivery = scope.input_delivery
    root = getattr(scope, "bare_prompt_widget", None)
    widget = getattr(scope, "bare_input_widget", None)
    if not delivery.get("screenless"):
        layer = delivery.get("screen_layer")
        root = (renpy.exports.get_screen(delivery["screen"], layer=layer)
                if layer is not None else renpy.exports.get_screen(delivery["screen"]))
        if root is None and delivery.get("screen_name"):
            tag = delivery["screen_name"].split()[0]
            root = (renpy.exports.get_screen(tag, layer=layer)
                    if layer is not None else renpy.exports.get_screen(tag))
            if root is not None:
                delivery["screen"] = tag
        fields = _vnf_binding_instance_dict(root)
        native_scope = fields.get("scope") if fields is not None else None
        name = fields.get("screen_name") if fields is not None else None
        expected = delivery.get("screen_name", delivery["screen"])
        # With unicode_literals the SDK 6/7 screen or layer may still
        # be an exact native str. On Python 3 both classes are str.
        strings = (_vnf_bi_type(u""), _vnf_bi_type(_vnf_bi_type.__name__))
        if (_vnf_bi_type(root) is not renpy.display.screen.ScreenDisplayable
                or root is scope.input_previous_screen
                or _vnf_bi_type(name) is not tuple or not name
                or not _vnf_bi_any(_vnf_bi_type(expected) is cls for cls in strings)
                or not _vnf_bi_all(_vnf_bi_any(_vnf_bi_type(part) is cls for cls in strings)
                                   for part in name)
                or name != tuple(expected.split())
                or (layer is not None and (not _vnf_bi_any(_vnf_bi_type(layer) is cls for cls in strings)
                    or not _vnf_bi_any(_vnf_bi_type(fields.get("layer")) is cls for cls in strings)
                    or fields.get("layer") != layer))
                or not isinstance(native_scope, _VNF_NATIVE_DICT_TYPE)
                or _VNF_NATIVE_DICT_TYPE.get(native_scope, "prompt") is not scope.input_prompt):
            return
        widgets = fields.get("widgets")
        widget = (_VNF_NATIVE_DICT_TYPE.get(widgets, "input")
                  if isinstance(widgets, _VNF_NATIVE_DICT_TYPE) else None)
    widget_fields = _vnf_binding_instance_dict(widget)
    if (_vnf_bi_type(widget) is not getattr(renpy.display.behavior, "Input", None)
            or widget_fields is None):
        return
    # Screen properties may override renpy.input(mask=...). Read the
    # materialized native field before adapters, publication, or typing.
    # The call's explicit masking remains private even if the screen
    # removes its visual mask. No custom property is evaluated here.
    scope.input_privacy_widget = widget
    _vnf_capture_input_privacy(delivery, scope, widget, root, scope.request_id is not None)
    if scope.request_id is not None:
        if (not delivery.get("callback_in_flight")
                and _vnf_request.request_id == scope.request_id
                and _vnf_request.input_delivery is delivery
                and getattr(_vnf_request, "poll_scope", None) is scope
                and root is getattr(scope, "input_screen_owner", None)):
            _vnf_input_mask_current(widget, delivery)
        return
    if scope.publication_refused or getattr(scope, "input_prompt_attempted", False):
        return
    scope.input_screen_owner = root
    # The same ScreenDisplayable can replace the field before the
    # first edit. Freeze its writer and Enter target with the prompt.
    _vnf_input_callbacks_current(widget, delivery)
    prompt = _vnf_native_prompt_text(root, scope.input_prompt)
    prompt_unverified = prompt is None
    if not prompt_unverified:
        # Pin the rendered question before adapter transformation. A
        # retained native screen can redraw a different substitution.
        delivery["verified_prompt"] = prompt
    if prompt_unverified:
        # One completed draw is the bounded observation window. The
        # native field is already owned above, even when its screen hides,
        # duplicates, interpolates or wraps the prompt. Never evaluate the
        # raw argument again, or stringify a game-owned object.
        raw = scope.input_prompt
        try:
            prompt = (_vnf_plain_text(_vnf_text(raw), allow=set(), transforms=False)
                if _vnf_bi_any(_vnf_bi_type(raw) is cls for cls in (_vnf_bi_type(""), _vnf_bi_type(u""), _vnf_bi_type(b""))) else "")
        except Exception:
            # A hidden raw prompt need not be valid Ren'Py markup. Its
            # sanitizer cannot prevent an otherwise owned native input.
            prompt = ""
    # A failed adapter/encoding publication gets one attempt for this
    # invocation; native input keeps running and receives its exact args.
    scope.input_prompt_attempted = True
    if not delivery.get("masked"):
        # Roll-forward and a custom screen can replace the call's default.
        # Publish the owned widget's native cached content after its first
        # draw, never an InputValue getter or masked text.
        content = widget_fields.get("content")
        if _vnf_bi_type(content) in (_vnf_bi_type(u""), _vnf_bi_type(b"")):
            scope.input_default = _vnf_text(content)
    prompt = _vnf_transform_input_prompt(prompt, scope.input_default,
        delivery.get("screen_name") or delivery["screen"])
    if not _vnf_native_input_current(scope):
        return
    _vnf_capture_input_privacy(delivery, scope, widget)
    delivery["published_masked"] = bool(delivery.get("masked"))
    fields = dict(prompt=prompt, default=scope.input_default, masked=delivery["masked"])
    if prompt_unverified:
        fields["prompt_unverified"] = True
    if scope.logical_id is not None:
        fields["logical_request_id"] = scope.logical_id
    req_id = scope.publish(**fields)
    if req_id is None:
        return
    scope.input_screen_owner = root
    if not delivery.get("screenless"):
        delivery["screen_layer"] = root.layer
    _vnf_set_active_input_request(req_id, scope=scope)
    _vnf_request.input_delivery.update(delivery)
    scope.input_delivery = _vnf_request.input_delivery
    _vnf_log(u"Input request {}: '{}'".format(req_id, prompt))

def _vnf_call_native_input(scope, args, kwargs):
    """Capture only the SDK bare renderer's exact constructor results."""
    if not (scope.input_delivery.get("screenless")
            and _vnf_original_input is getattr(_vnf_runtime, "bare_input_function", None)
            and getattr(_vnf_original_input, "__code__", None) is
                getattr(_vnf_runtime, "bare_input_code", None)):
        return _vnf_original_input(*args, **kwargs)
    ui = getattr(renpy, "ui", None)
    ui_input = getattr(ui, "input", None)
    ui_text = getattr(ui, "text", None)
    native_input = getattr(getattr(renpy.display, "behavior", None), "Input", None)
    native_text = getattr(getattr(getattr(renpy, "text", None), "text", None), "Text", None)
    if (native_input is None or _vnf_bi_type(ui_input) is not getattr(ui, "Wrapper", None)
            or getattr(ui_input, "function", None) is not native_input
            or scope.poll_context is None):
        return _vnf_original_input(*args, **kwargs)
    def capture(*native_args, **native_kwargs):
        try:
            # SDK input -> the exact ui.Wrapper -> this constructor hook.
            # A game mode callback can create another Input first; it is
            # not the field owned by the engine's input routine.
            native_caller = (_vnf_sys_mod._getframe(2).f_code is
                             _vnf_runtime.bare_input_code and
                             _vnf_sys_mod._getframe(1).f_code is
                             _vnf_runtime.bare_input_wrapper_code)
        except Exception:
            native_caller = False
        # Restore before construction, so this is one SDK creation, not
        # an enduring hook into inputs a game might show later.
        if native_caller and ui_input.function is capture:
            ui_input.function = native_input
        widget = native_input(*native_args, **native_kwargs)
        if native_caller and _vnf_native_input_current(scope):
            scope.bare_input_widget = widget
        return widget
    def capture_prompt(*native_args, **native_kwargs):
        try:
            native_caller = (_vnf_sys_mod._getframe(2).f_code is _vnf_runtime.bare_input_code
                and _vnf_sys_mod._getframe(1).f_code is _vnf_runtime.bare_input_wrapper_code)
        except Exception:
            native_caller = False
        if native_caller and ui_text.function is capture_prompt:
            ui_text.function = native_text
        widget = native_text(*native_args, **native_kwargs)
        if native_caller and _vnf_native_input_current(scope):
            scope.bare_prompt_widget = widget
        return widget
    ui_input.function = capture
    capture_text = (native_text is not None and _vnf_bi_type(ui_text) is getattr(ui, "Wrapper", None)
                    and getattr(ui_text, "function", None) is native_text)
    if capture_text:
        ui_text.function = capture_prompt
    try:
        return _vnf_original_input(*args, **kwargs)
    finally:
        if ui_input.function is capture:
            ui_input.function = native_input
        if capture_text and ui_text.function is capture_prompt:
            ui_text.function = native_text

def _vnf_input_wrapper(*args, **kwargs):
    """Observe input without changing the engine's calling convention."""
    if not vnf_player.enabled:
        return _vnf_original_input(*args, **kwargs)
    # These positions are stable across supported input signatures. They
    # describe the bridge request only; the engine receives the exact call.
    prompt = args[0] if args else kwargs.get("prompt", "")
    input_default = args[1] if len(args) > 1 else kwargs.get("default", "")
    screen = args[7] if len(args) > 7 else kwargs.get("screen", "input")
    masked = (args[8] if len(args) > 8 else kwargs.get("mask")) is not None
    public_default = "" if masked else input_default

    # Rollback re-enters input before the interact callbacks. Publish the
    # restored request only after game_resumed has retired the old one.
    _vnf_engine_entry(_vnf_observe_rollback_resume)

    # A fixed rollback reuses the engine's recorded answer. It is not a
    # fresh editable request, even if the engine displays its input screen.
    _fixed_rollback = getattr(getattr(renpy, "exports", None), "in_fixed_rollback", None)
    if callable(_fixed_rollback) and _fixed_rollback():
        return _vnf_original_input(*args, **kwargs)

    with _VNFRequestScope("input_request") as request_scope:
        # Let the engine construct its screen before publication. Keep
        # this outside save tracking and do not arm input polling until a
        # completed draw proves the native screen and field ownership.
        previous_scope = getattr(_vnf_runtime, "native_input_scope", None)
        _vnf_runtime.native_input_scope = request_scope
        request_scope.input_prompt = prompt
        request_scope.input_default = public_default
        request_scope.input_masked = masked
        request_scope.input_timeline = _vnf_runtime.timeline_serial
        request_scope.input_previous_screen = None
        delivery = _VNF_NATIVE_DICT_TYPE()
        request_scope.input_delivery = delivery
        delivery["screen"] = screen
        delivery["masked"] = masked
        delivery["constraints"] = _VNF_NATIVE_DICT_TYPE((name, args[position] if len(args) > position
            else kwargs.get(name, default)) for position, name, default in
            ((2, "allow", None), (3, "exclude", "{}"), (4, "length", None),
             (10, "multiline", False)))
        if kwargs.get("show__layer") is not None:
            delivery["screen_layer"] = kwargs["show__layer"]
        outcome = dict(type="input_resolved",
                       success=False, reason="Input interaction was abandoned.")
        try:
            _vnf_engine_entry(_vnf_retire_before_native_input, previous_scope)
            # The default input can use bare ui.input without a Screen
            # definition. A missing *shown* named screen is different.
            try:
                if screen == "input" and not renpy.exports.has_screen(screen):
                    delivery["screenless"] = True
                else:
                    layer = delivery.get("screen_layer")
                    request_scope.input_previous_screen = (renpy.exports.get_screen(screen, layer=layer)
                        if layer is not None else renpy.exports.get_screen(screen))
                    # SDK screen definitions use a tuple of words, but
                    # their default tag is just the first word.
                    if (_vnf_bi_any(_vnf_bi_type(screen) is cls for cls in
                                    (_vnf_bi_type(u""), _vnf_bi_type(b"")))
                            and len(screen.split()) > 1):
                        tag = screen.split()[0]
                        if request_scope.input_previous_screen is None:
                            request_scope.input_previous_screen = (renpy.exports.get_screen(tag, layer=layer)
                                if layer is not None else renpy.exports.get_screen(tag))
                        delivery["screen_name"] = screen
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass  # Unknown renderer remains a named, fail-closed owner.
            try:
                rv = _vnf_call_native_input(request_scope, args, kwargs)
                delivery = request_scope.input_delivery
                try:
                    _str_type = basestring
                except NameError:
                    _str_type = str
                if not isinstance(rv, _str_type):
                    # A custom input screen can return a cancellation sentinel
                    # or another game-owned object. Preserve it for the game;
                    # it is not confirmation that the requested text was used.
                    outcome.update(success=False, reason="cancelled", resolved_by="user")
                    if rv is None or isinstance(rv, (bool, int)):
                        outcome["value"] = rv
                else:
                    outcome.update(success=True, value=rv,
                        resolved_by=("external" if delivery.get("submitted")
                                     and rv == delivery.get("submitted_value") else "user"))
                    outcome.pop("reason", None)
            except _VNF_CONTROL_EXCEPTIONS as _ce:
                # A native Enter callback can leave the interaction without
                # returning a string. Only the executor can attest to submit.
                delivery = request_scope.input_delivery
                if (delivery.get("submitted") and delivery.get("submit_started")
                        and _vnf_bi_type(_ce).__name__ in ("JumpException", "CallException")):
                    # No string comes back through renpy.input. The bridge
                    # requires the actual entered text for a public success.
                    outcome.update(success=True, resolved_by="external",
                                   value=delivery["entered_text"])
                    outcome.pop("reason", None)
                raise
        finally:
            delivery = request_scope.input_delivery
            _vnf_capture_input_privacy(delivery, request_scope)
            if getattr(_vnf_runtime, "native_input_scope", None) is request_scope:
                _vnf_runtime.native_input_scope = previous_scope
            req_id = request_scope.request_id
            delivery = request_scope.input_delivery
            if masked or delivery.get("masked"):
                outcome["masked"] = True
                if (outcome.get("resolved_by") == "external" and "text" in delivery
                        and delivery.get("entered_text", outcome.get("value")) != delivery["text"]):
                    outcome["text_altered"] = True
                outcome.pop("value", None)
                if not delivery.get("published_masked", True):
                    outcome.update(success=False, reason="Input privacy changed before completion.")
            if delivery.get("input_nonce"):
                outcome["input_nonce"] = delivery["input_nonce"]
            outcome["timestamp"] = _vnf_time.time()
            if not delivery.get("outcome_reported"):
                _vnf_input_link_evidence(outcome, delivery)
                request_scope.finish(outcome)
            if delivery.get("outcome_reported"):
                _vnf_client.cancel_request_retry(req_id)
                request_scope.finished = True
            if (req_id is not None and _vnf_request.request_id == req_id
                    and getattr(_vnf_request, "poll_scope", request_scope) is request_scope):
                _vnf_clear_active_request()

        # A game-owned cancellation result need not support text conversion.
        _vnf_log(u"Input resolved [masked]" if masked or delivery.get("masked") else u"Input resolved")
        return rv

_vnf_input_wrapper = _VNFPublicCallable(_vnf_input_wrapper, "renpy.input", _vnf_original_input)
renpy.input = _vnf_input_wrapper
renpy.exports.input = _vnf_input_wrapper

# -------------------------------------------------------------------------
# 4b. Custom Screen Interception (call screen)
# -------------------------------------------------------------------------



# -------------------------------------------------------------------------
# 5. Auto-Advance for Say Interactions
# -------------------------------------------------------------------------
#
# Auto-advance uses periodic_callbacks to detect say interactions
# and dismiss them after a delay.  This is safe because:
#   - We only dismiss when main_menu is False (not at the main menu)
#   - We only dismiss when there is no active choice/input request
#   - A live display_say scope and its show_done callback own each say
# -------------------------------------------------------------------------

_vnf_runtime._vnf_auto_advance_active = False
_vnf_runtime.rewind_hold = None

def _vnf_claim_rewind_hold():
    hold = getattr(_vnf_runtime, "rewind_hold", None)
    if (hold is not None and not hold["claimed"]
            and hold["context"] is renpy.game.context()):
        hold["claimed"] = True
        return hold
    return None

def _vnf_rewind_hold_serial(hold):
    """Which rewind made this hold: its rollback's serial, or None."""
    return hold.get("serial") if isinstance(hold, _VNF_NATIVE_DICT_TYPE) else None

def _vnf_release_rewind_hold(hold, wake=False):
    # An old scope unwinding after another rewind cannot release its hold.
    if hold is not None and getattr(_vnf_runtime, "rewind_hold", None) is hold:
        _vnf_runtime.rewind_hold = None
        _vnf_pref_sync_auto_advance(wake=wake)

def _vnf_abandon_rewind_hold(hold, runtime=None):
    # A Jump can end the restored scope without resolving it. Keep pacing
    # held, but let its next interaction own the eventual dismissal. An
    # older scope must never unclaim a newer rewind's hold while unwinding.
    if runtime is None:
        runtime = _vnf_runtime
    if hold is not None and getattr(runtime, "rewind_hold", None) is hold:
        hold["claimed"] = False

def _vnf_claim_interact_rewind_hold():
    scope = getattr(_vnf_runtime, "rewind_interact_scope", None)
    if (scope is not None and scope["hold"] is None
            and scope["context"] is renpy.game.context()
            and scope["kind"] in ("screen", "pause")):
        scope["hold"] = _vnf_claim_rewind_hold()

def _vnf_wrap_interact_rewind_hold(original):
    """A restored screen/pause owns its hold until the interaction returns."""
    # SDK6 load clears store globals before unwinding this native call.
    # Cleanup belongs to the captured process runtime, never restored store
    # aliases, and must not replace the engine's control-flow exception.
    runtime = _vnf_runtime
    abandon_hold = _vnf_abandon_rewind_hold
    def before(state, *args, **kwargs):
        _vnf_engine_entry(_vnf_reassert_engine_callbacks)
        kind = kwargs.get("type", args[0] if args else "misc")
        menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
        if menu is not None and _vnf_menu_is_current(menu):
            frame = menu.get("frame")
            if frame is not None:
                frame.update(resolved_by=None, index=None, completion=None)
        previous = getattr(runtime, "rewind_interact_scope", None)
        scope = _VNF_NATIVE_DICT_TYPE(kind=kind, context=renpy.game.context(), hold=None,
                                      legacy_menu=kwargs.get("mouse") == "gamemenu")
        state.update(scope=scope, previous=previous)
        record = _vnf_current_pause() if kind == "pause" else None
        if record is not None and record.get("paced_delay") is None and "pause" in kwargs:
            record["resolved_delay"] = kwargs["pause"]
            record["engine_delay"] = kwargs["pause"]
            record["engine_delay_prior_frame"] = getattr(runtime, "key_event_frame", None)
        runtime.rewind_interact_scope = scope
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        _vnf_engine_entry(_vnf_claim_interact_rewind_hold)
        # An interaction the game can stop at (a line, menu, prompt,
        # screen or pause): transitions run without ui.interact.
        _vnf_engine_entry(_vnf_count_entry_interaction, scope["context"], record)
        _vnf_engine_entry(_vnf_note_restore_interaction)
    def after(state, result):
        if state:
            _vnf_release_rewind_hold(state["scope"]["hold"])
    def cleanup(state):
        if not state:
            return
        scope, previous = state["scope"], state["previous"]
        try:
            # A Jump is abandonment, not a completed Return/dismissal.
            abandon_hold(scope["hold"], runtime)
        finally:
            if getattr(runtime, "rewind_interact_scope", None) is scope:
                runtime.rewind_interact_scope = previous
    def execute(*args, **kwargs):
        kind = kwargs.get("type", args[0] if args else "misc")
        record = _vnf_current_pause() if kind == "pause" else None
        paced = record is not None and record.get("paced_delay") is not None
        if paced:
            # Keep delay=None at the pause API. The engine then owns the
            # original checkpoint, hard rollback stop and AFM semantics.
            # A checkpoint=True keyword alone creates only a soft stop on
            # newer engines once delay has been replaced with our cap.
            timer_kwargs = _VNF_NATIVE_DICT_TYPE()
            if "pause_modal" in kwargs:
                timer_kwargs["modal"] = kwargs["pause_modal"]
            # The artificial timer alone owns this result. Never rewrite
            # False returned by a game action, skip or fixed rollback.
            record["building_paced"] = True
            try:
                record["paced_behavior"] = renpy.ui.pausebehavior(record["paced_delay"],
                    record["source"] != "fast_forward", **timer_kwargs)
            finally:
                record.pop("building_paced", None)
        return original(*args, **kwargs)
    interact = _vnf_wrap_engine_call(execute, before, after, cleanup, scoped=True)
    return _VNFPublicCallable(interact, "renpy.ui.interact", original)

_vnf_original_ui_interact = _vnf_save_original("ui.interact", renpy.ui, "interact")
renpy.ui.interact = _vnf_wrap_interact_rewind_hold(_vnf_original_ui_interact)

_VNF_SDK_STATEMENTS_FILE = "renpy/common/000statements.rpy"

def _vnf_sdk_pause_function(function, name):
    """Is this the SDK's own pause statement function, from its common file?

    Every supported engine compiles its common statements with this
    relative file name; a game's own registration names its game file.
    Only a plain function is read, so no game object runs code here.
    """
    if _vnf_bi_type(function) is not _vnf_types.FunctionType:
        return False
    filename = (function.__code__.co_filename or "").replace("\\", "/")
    return function.__name__ == name and filename == _VNF_SDK_STATEMENTS_FILE

def _vnf_wrap_pause_statement(original):
    """The SDK's pause statement: one with a delay is a timed pause.

    6.99, and 7.x/8.x with config.pause_with_transition, run it as
    with Pause(delay), a transition that never enters ui.interact. After a
    load the engine ends that pause at once, as it ends renpy.pause(delay)
    at once, so the rows after it are new story, not the saved screen.
    The statement registry is engine state that no save holds, and the
    public renpy functions stay the native ones a save may name. Only
    the SDK's own parser and executor are wrapped (see the installer).
    """
    def execute(parsed, *args, **kwargs):
        try:
            # The SDK parser's mapping; get never inserts a key.
            timed = bool(parsed.get("delay"))
        except Exception:
            timed = False
        if timed:
            _vnf_engine_entry(_vnf_note_restore_interaction)
        return original(parsed, *args, **kwargs)
    return execute

def _vnf_install_pause_statement_hook():
    try:
        entry = renpy.statements.registry.get(("pause",))
    except Exception:
        return
    if not entry or entry.get("execute") is None:
        return
    registry = _vnf_sys_mod._vnf_patch_originals
    saved = registry.get("statement.pause.execute")
    current = entry["execute"]
    if saved is not None and current is saved[1]:
        current = saved[0]  # A shim reload: wrap the SDK function once.
    if not (_vnf_sdk_pause_function(entry.get("parse"), "parse_pause")
            and _vnf_sdk_pause_function(current, "execute_pause")):
        # A game registered its own pause statement: leave it alone. If it
        # replaced only the parser, our wrapper must not stay on its
        # objects: restore the SDK executor it wraps.
        if entry["execute"] is not current:
            entry["execute"] = current
        return
    wrapper = _vnf_wrap_pause_statement(current)
    registry["statement.pause.execute"] = (current, wrapper)
    entry["execute"] = wrapper

_vnf_install_pause_statement_hook()
_vnf_timer_type = renpy.display.behavior.Timer
_vnf_timer_event = _vnf_save_original("Timer.event", _vnf_timer_type, "event")
_vnf_timer_render = _vnf_save_original("Timer.render", _vnf_timer_type, "render")
_vnf_wrapped_timer_event = _vnf_wrap_timer_event(_vnf_timer_event)
_vnf_timer_route = _vnf_runtime.key_route_types.get(_vnf_bi_id(_vnf_timer_type))
if _vnf_timer_route is not None and _vnf_timer_route[0] is _vnf_timer_type:
    _vnf_timer_proof = ((_vnf_key_function(_vnf_wrapped_timer_event), _vnf_timer_event)
        if _vnf_key_same_function(_vnf_timer_event, _vnf_timer_route[2])
        and _vnf_key_route_event_current(_vnf_timer_type, _vnf_timer_route) else ())
    _vnf_runtime.key_route_types[_vnf_bi_id(_vnf_timer_type)] = _vnf_timer_route[:3] + _vnf_timer_proof
_vnf_timer_type.event = _vnf_wrapped_timer_event
_vnf_timer_type.render = _vnf_wrap_timer_render(_vnf_timer_render)
_vnf_timer_type.__init__ = _vnf_wrap_timer_init(
    _vnf_save_original("Timer.__init__", _vnf_timer_type, "__init__"))
_vnf_runtime._vnf_auto_advance_say_time = None   # when the current say line appeared
_vnf_runtime._vnf_auto_advance_last_what = None  # to detect new say lines
_vnf_shim_advance_contexts = _VNF_NATIVE_LIST_TYPE()

def _vnf_note_shim_advance(context=None, timeline=None):
    """Retain one completed advance per live native context, not per second."""
    if context is None:
        context = renpy.game.context()
    if timeline is None:
        timeline = _vnf_runtime.timeline_serial
    live = renpy.game.contexts
    _vnf_shim_advance_contexts[:] = [row for row in _vnf_shim_advance_contexts
        if row[0] is not context and row[1] == _vnf_runtime.timeline_serial
        and _vnf_bi_any(row[0] is current for current in live)]
    if timeline == _vnf_runtime.timeline_serial and _vnf_bi_any(context is current for current in live):
        _vnf_shim_advance_contexts.append((context, timeline))

def _vnf_take_shim_advance():
    context = renpy.game.context()
    for index, row in enumerate(_vnf_shim_advance_contexts):
        if row[0] is context:
            del _vnf_shim_advance_contexts[index]
            return row[1] == _vnf_runtime.timeline_serial
    return False

# Auto-skip/resolve state → _vnf_autoskip (instance of _VNFAutoSkipState)
# _vnf_shim_resolved_flag is separate — not part of auto-skip lifecycle.
_vnf_shim_resolved_flag = _VNF_NATIVE_LIST_TYPE([False])  # set True when shim command handler resolves a choice

def _vnf_decide_auto_resolve():
    """If an auto-resolve value is pending, end the current
    interaction after any pacing delay has elapsed so the menu
    is visible on screen before being dismissed.  Highlights the
    choice shortly before resolving for visual feedback."""
    if not vnf_player.enabled:
        _vnf_autoskip.clear_resolve()
        return
    if _vnf_autoskip.resolve_value is not None:
        if (getattr(_vnf_autoskip, "resolve_owner", None) is None
                or _vnf_autoskip.resolve_owner != _vnf_runtime.active_menu_serial
                or _vnf_autoskip.resolve_timeline != _vnf_runtime.timeline_serial):
            _vnf_autoskip.clear_resolve()
            return
        # A game menu (History, Save, ...) opened during the delay runs in
        # a new context on top of the story menu. Ending "the current
        # interaction" then would close that menu instead; hold the
        # resolve until the story menu is current again.
        _depth = getattr(_vnf_autoskip, "resolve_depth", None)
        if _depth is not None:
            try:
                if (len(renpy.game.contexts) != _depth
                        or renpy.game.context() is not _vnf_autoskip.resolve_context):
                    _vnf_release_mouse_claim(("autoskip", _vnf_autoskip.resolve_owner))
                    _vnf_autoskip.highlighted = False
                    _vnf_autoskip.ready = False
                    _vnf_autoskip.blocked_since = None
                    _vnf_autoskip.next_check = 0.0
                    return
            except Exception:
                pass
        # Same-context overlays can appear during pacing without changing
        # the menu owner or depth. Refresh transform holds and check the
        # live native modal before highlighting or ending the interaction.
        _owner = _vnf_autoskip.resolve_owner
        _now = _vnf_time_monotonic()
        # Coalesce expensive tree/transform walks while pacing or held.
        # No cached result can reach highlight, handover or dispatch.
        _deadline = _vnf_autoskip.resolve_after
        _highlight_due = (_deadline > 0 and not _vnf_autoskip.highlighted
            and _now >= _deadline - vnf_player.choice_highlight_delay)
        if (vnf_player.auto_skip_single_choice and _now < _vnf_autoskip.next_check
                and not (_vnf_autoskip.ready and (_highlight_due or _now >= _deadline))):
            return
        _ready = vnf_player.auto_skip_single_choice and _vnf_autoskip_ready(_vnf_autoskip.resolve_choices,
            _vnf_autoskip.resolve_value_map or {1: _vnf_autoskip.resolve_value},
            menu=getattr(_vnf_autoskip, "resolve_menu", None))
        # Transforms can run game callbacks. Do not dispatch a stale menu
        # after that boundary, or clear a newer menu armed by a callback.
        if _vnf_autoskip.resolve_owner != _owner:
            _vnf_release_mouse_claim(("autoskip", _owner))
            return
        if (not vnf_player.enabled
                or _owner != _vnf_runtime.active_menu_serial
                or _vnf_autoskip.resolve_timeline != _vnf_runtime.timeline_serial):
            _vnf_autoskip.clear_resolve()
            return
        try:
            _same_context = (len(renpy.game.contexts) == _depth
                and renpy.game.context() is _vnf_autoskip.resolve_context)
        except Exception:
            _same_context = False
        # A runtime opt-out during pacing hands this menu back immediately.
        # Re-read after the transforms, which may change the setting too.
        _disabled = not vnf_player.auto_skip_single_choice
        _vnf_autoskip.ready = bool(_ready and _same_context and not _disabled)
        _vnf_autoskip.next_check = _now + _vnf_bi_max(0.0, vnf_player.scrape_screens_delay)
        if not _same_context:
            _vnf_autoskip.blocked_since = None
        if not _vnf_autoskip.ready:
            _vnf_release_mouse_claim(("autoskip", _owner))
            _vnf_autoskip.highlighted = False
            if _same_context:
                _now = _vnf_time_monotonic()
                if _vnf_autoskip.blocked_since is None:
                    _vnf_autoskip.blocked_since = _now
                if _disabled or (_now >= _vnf_autoskip.resolve_after
                        and _now - _vnf_autoskip.blocked_since >= 1.0
                        and _vnf_autoskip.handover is not None):
                    _handover = _vnf_autoskip.handover
                    # Retire this operation before publication callbacks.
                    # A nested/new owner can never reuse its timer/callback.
                    _vnf_autoskip.clear_resolve()
                    if _handover is not None:
                        _handover()
            return
        _vnf_autoskip.blocked_since = None
        _deadline = _vnf_autoskip.resolve_after
        if _deadline > 0:
            _now = _vnf_time_monotonic()
            # Highlight the choice shortly before resolving.
            if not _vnf_autoskip.highlighted:
                _hl_at = _deadline - vnf_player.choice_highlight_delay
                if _now >= _hl_at:
                    _vnf_autoskip.highlighted = True
                    pass
                    _vnf_runtime._vnf_active_choices = _vnf_autoskip.resolve_choices
                    _vnf_highlight_choice(1, mouse_owner=("autoskip", _vnf_autoskip.resolve_owner))
            if _now < _deadline:
                return  # wait for pacing deadline
        _val = _vnf_autoskip.resolve_value
        _handover = _vnf_autoskip.handover
        def _return_to_agent():
            _vnf_autoskip.resolved_flag = False
            if _handover is not None:
                _handover()
        try:
            menu = _vnf_autoskip.resolve_menu or dict(native_input=_vnf_autoskip.resolve_native_input,
                value_map=_vnf_autoskip.resolve_value_map or {1: _val}, choices=_vnf_autoskip.resolve_choices or ())
            index = _vnf_bi_next(key for key, value in menu["value_map"].items() if _vnf_same_return_value(value, _val))
            _plan = _vnf_plan_choice(menu, index)
            if not vnf_player.auto_skip_single_choice:
                raise ValueError("Auto-skip disabled during choice validation")
            if _plan["error"]:
                raise ValueError(_plan["error"])
            # Exactly one native return proves the sole option completes
            # this menu with its own value. Its siblings run once with it,
            # as on an explicit act: game callbacks and unknown parts
            # follow the same binding policy as the agent's own pick of
            # the only option (owner, Nov 2 2026), so only strict
            # bindings hand them back.
            _kinds = _vnf_choice_action_kinds(_plan["action"])
            if _plan["action"] is not None and _kinds.count("returning") != 1:
                raise ValueError("Auto-skip needs exactly one native return (action parts: {})".format(
                    ", ".join(_kinds) or "none"))
            if (_plan["action"] is not None and getattr(vnf_player, "strict_action_bindings", False)
                    and _vnf_bi_any(kind not in ("returning", "nonreturning") for kind in _kinds)):
                raise ValueError("Custom choice actions require an explicit act under strict bindings "
                                 "(action parts: {})".format(", ".join(_kinds)))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as _exc:
            _vnf_autoskip.clear_resolve()
            _vnf_log(u"Auto-skip handed back to agent: {}".format(_vnf_text(_exc)))
            if globals().get("_vnf_diag_record") is not None:
                _vnf_diag_record("autoskip_handback", reason=_vnf_diag_short(_exc))
                _vnf_diag_snapshot("autoskip_handback")
            _return_to_agent()
            return
        _vnf_autoskip.clear_resolve()
        # Reset observation state so the next menu's before_interact
        # correctly defocuses the default-focused first button.
        _vnf_request.focus_applied = False
        _vnf_request.scroll_correction = False
        # Park cursor at screen centre so it doesn't land on
        # hover-sensitive elements on the next screen.
        try:
            _vnf_move_mouse(
                renpy.config.screen_width // 2,
                renpy.config.screen_height // 2,
            )
        except Exception:
            pass
        _vnf_runtime._vnf_last_shim_action_time = _vnf_clock()
        _vnf_autoskip.resolved_flag = True
        return _val, _plan, _return_to_agent

def _vnf_periodic_auto_resolve():
    decision = _vnf_engine_entry(_vnf_decide_auto_resolve)
    if decision is None:
        return
    value, plan, handover = decision
    completion = _VNF_NATIVE_DICT_TYPE()
    try:
        _vnf_run_menu_choice(value, plan=plan, unresolved=handover, completion=completion)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except _VNFExternalLinkReturned:
        # An opaque callback hit the URL guard after execution began. The
        # timer is already retired. Warn before showing the manual choice,
        # without publishing a possibly private URL or replaying effects.
        _vnf_engine_entry(_vnf_client.push_event, dict(type="notification",
            text="Automatic choice stopped at a blocked external link. "
                 "Earlier actions may have run. Check the game before choosing again."))
        _vnf_engine_entry(handover)
    except Exception as error:
        # A game exception must reach Ren'Py once. Do not hand a partly
        # executed action back as a fresh, safe choice.
        if completion.get("native_error"):
            raise
        # Preparation/refusal before game execution can still hand over.
        _vnf_log(u"Auto-skip action failed: {}".format(_vnf_text(error)))
        _vnf_engine_entry(handover)

# Observation is guarded separately from native execution and completion.
_vnf_register_engine_callback("periodic_callbacks", _vnf_install_hook(_vnf_periodic_auto_resolve, kind="executor"))

# Deferred choice request: delays pushing the choice_request
# to the bridge so the user viewer can read on-screen text
# before the LLM can act.  The menu renders immediately via
# original_fn; the periodic callback pushes the request once
# the pacing deadline has elapsed.
_vnf_deferred_choice = _VNF_NATIVE_LIST_TYPE([None])  # None or (deadline, push_fn)

def _vnf_periodic_deferred_push():
    """Push a deferred choice request once pacing has elapsed."""
    if not vnf_player.enabled:
        return
    _vnf_suspend_foreign_menu()
    _vnf_resume_parent_menu()
    _dc = _vnf_deferred_choice[0]
    if _dc is not None:
        _deadline, _push_fn = _dc
        if _vnf_time_monotonic() >= _deadline:
            _vnf_deferred_choice[0] = None
            _push_fn()

_vnf_register_engine_callback("periodic_callbacks", _vnf_safe_periodic(_vnf_periodic_deferred_push))

# Raw AST menu items captured before condition evaluation.
# Set by the Menu.execute hook; consumed by the menu augmenter
# pipeline so mods can filter/recover toggle-dependent items.
_vnf_raw_menu_items = _VNF_NATIVE_LIST_TYPE([None])
_vnf_runtime.ast_menu_scope = None

try:
    _vnf_orig_ast_menu_execute = _vnf_save_original("Menu.execute", renpy.ast.Menu, "execute")

    def _vnf_ast_menu_execute_hook(self):
        parent_scope = _vnf_runtime.ast_menu_scope
        parent_raw = _vnf_raw_menu_items[0]
        parent_caption = _vnf_pending_menu_caption[0] if parent_scope is not None else None
        timeline = _vnf_runtime.timeline_serial
        scope = object()
        _vnf_runtime.ast_menu_scope = scope
        observed_filter = None
        original_filter = None
        if parent_scope is not None:
            _vnf_pending_menu_caption[0] = None
        try:
            raw = []
            for i in range(len(self.items)):
                item = self.items[i]
                label = item[0]
                condition = item[1]
                has_block = (len(item) > 2
                             and item[2] is not None
                             and len(item[2]) > 0)
                is_caption = (len(item) <= 2 or item[2] is None)
                ri = {
                    "label": label,
                    "condition": condition,  # string or True
                    "ast_index": i,
                    "has_block": has_block,
                    "is_caption": is_caption,
                }
                # Capture item_arguments kwargs (may contain
                # the real condition for (condition="...") syntax).
                if (not is_caption
                        and getattr(self, "item_arguments", None)
                        and i < len(self.item_arguments)
                        and self.item_arguments[i] is not None):
                    try:
                        # Only inspect literal metadata. Ren'Py owns
                        # evaluation; invoking evaluate here ran game
                        # expressions (and their side effects) twice.
                        import ast as _ia_ast
                        _ia_kwargs = {}
                        for _ia_name, _ia_expr in self.item_arguments[i].arguments:
                            if _ia_name:
                                try:
                                    _ia_kwargs[_ia_name] = _ia_ast.literal_eval(_ia_expr)
                                except (ValueError, SyntaxError):
                                    pass
                        if _ia_kwargs:
                            ri["item_kwargs"] = dict(_ia_kwargs)
                    except Exception:
                        pass
                raw.append(ri)
            _vnf_raw_menu_items[0] = _VNF_NATIVE_LIST_TYPE(raw)
        except Exception:
            _vnf_raw_menu_items[0] = None
        # Menu.execute owns the game's text filter. Observe its returned
        # labels instead of invoking game code a second time for metadata.
        # Each AST row is visited once in source order by the engine.
        if _vnf_raw_menu_items[0] is not None:
            original_filter = getattr(renpy.config, "say_menu_text_filter", None)
            if original_filter:
                next_row = _VNF_NATIVE_LIST_TYPE([0])
                filter_depth = _VNF_NATIVE_LIST_TYPE([0])
                capture_valid = _VNF_NATIVE_LIST_TYPE([True])
                source_labels = [row["label"] for row in raw]
                # Until every native row was observed, the native menu and
                # staged caption are authoritative. A replaced filter or a
                # shortened item list must not leave invented raw rows.
                _vnf_raw_menu_items[0] = None
                def record_filtered_label(label, result):
                    if _vnf_runtime.ast_menu_scope is not scope:
                        return
                    index = next_row[0]
                    if (renpy.config.say_menu_text_filter is not observed_filter
                            or index >= len(raw) or label is not source_labels[index]):
                        capture_valid[0] = False
                    if not capture_valid[0]:
                        _vnf_raw_menu_items[0] = None
                        return
                    raw[index]["label"] = result
                    next_row[0] = index + 1
                    if next_row[0] == len(raw):
                        _vnf_raw_menu_items[0] = _VNF_NATIVE_LIST_TYPE(raw)
                def observed_filter(label):
                    filter_depth[0] += 1
                    try:
                        result = original_filter(label)
                    finally:
                        filter_depth[0] -= 1
                    # Recursive callbacks contribute to the outer native
                    # result, not an additional AST row. Observe separately
                    # so a shim error cannot replace the game's semantics.
                    if filter_depth[0] == 0:
                        _vnf_engine_entry(record_filtered_label, label, result)
                    return result
                renpy.config.say_menu_text_filter = observed_filter
        try:
            return _vnf_orig_ast_menu_execute(self)
        finally:
            if (observed_filter is not None and
                    renpy.config.say_menu_text_filter is observed_filter):
                renpy.config.say_menu_text_filter = original_filter
            # A menu whose every condition is false never reaches the
            # wrapper that consumes these; don't let its captions and
            # AST indices leak into the next Python menu.
            _vnf_engine_entry(_vnf_flush_pending_menu_caption)
            _vnf_raw_menu_items[0] = None
            _vnf_runtime.ast_menu_scope = None
            if timeline == _vnf_runtime.timeline_serial:
                _vnf_runtime.ast_menu_scope = parent_scope
            if parent_scope is not None and timeline == _vnf_runtime.timeline_serial:
                _vnf_raw_menu_items[0] = parent_raw
                _vnf_pending_menu_caption[0] = parent_caption

    # Keep this a function: Menu.execute needs normal method binding.
    _vnf_ast_menu_execute_hook = _vnf_guard_hook(
        _vnf_ast_menu_execute_hook, _vnf_orig_ast_menu_execute)
    renpy.ast.Menu.execute = _vnf_ast_menu_execute_hook
except Exception:
    pass

# Post-render choice visibility check: after the menu renders,
# cross-reference the pushed choices against actually-rendered
# ChoiceReturn buttons.  If some choices are hidden by the screen
# (e.g. class-gated), resolve the original request and push a
# filtered replacement.
_vnf_pending_vis_check = _VNF_NATIVE_LIST_TYPE([None])

def _vnf_periodic_vis_check():
    if not vnf_player.enabled:
        return
    _vnf_engine_entry(_vnf_observe_rollback_resume)
    pending = _vnf_pending_vis_check[0]
    if pending is None:
        return
    _vnf_pending_vis_check[0] = None  # one-shot

    try:
        # A visibility observation belongs to the native invocation that
        # published it. Game hooks below may leave or replace that owner.
        owner = _vnf_current_menu_context[0]
        scope = owner.get("scope") if owner is not None else None
        def still_current():
            return (owner is not None and scope is not None
                and owner is _vnf_current_menu_context[0]
                and owner.get("req_id") == pending.get("req_id")
                and owner.get("scope") is scope
                and not scope.finished and not scope.publication_refused
                and _vnf_menu_is_current(owner))
        if not still_current():
            return
        # 1. Scrape rendered buttons (ChoiceReturn + all others).
        rendered_labels = set()
        rendered_values = []
        all_scraped_btns = []
        showing = _vnf_get_showing_screens()
        for sname, scr in showing:
            btns = []
            try:
                _vnf_collect_button_actions(scr, btns, sname)
            except Exception:
                continue
            all_scraped_btns.extend(btns)
            for _vd, _va, _vl, _vs in btns:
                _va_list = _vnf_choice_action_parts(_va)
                for _va_item in _va_list:
                    if _va_item.__class__.__name__ == "ChoiceReturn":
                        rendered_values.append(getattr(_va_item, "value", None))
                        rendered_labels.add(
                            _vnf_normalize_quotes(_vl).strip())
                        break

        _positive_only = pending.get("positive_only", False)
        _positive_hidden = _vnf_hidden_menu_indices(pending) if _positive_only else set()
        if not rendered_labels and not _positive_hidden and not pending.get("visibility_restore"):
            return  # can't verify (no ChoiceReturn buttons)

        # 2. Cross-reference choices against rendered buttons.
        original_choices = pending["choices"]
        hidden = []
        hidden_indices = set(_positive_hidden)
        hidden_indices.update(pending.get("unrendered", ()))
        for c in original_choices:
            if c.get("caption") or c.get("disabled"):
                continue
            if _positive_only:
                if c.get("index") in hidden_indices:
                    hidden.append(c["label"])
                continue
            # Captions can be translated, replaced, or drawn as images.
            # Only the native return value identifies a menu choice.
            _value = pending["value_map"].get(c.get("index"))
            _found = _vnf_bi_any(_vnf_same_return_value(value, _value) for value in rendered_values)
            if not _found:
                hidden.append(c["label"])
                hidden_indices.add(c["index"])

        if (not _positive_only and hidden_indices
                and not _vnf_bi_any(c.get("index") not in hidden_indices
                    for c in original_choices if not c.get("caption") and not c.get("disabled"))):
            # A custom renderer we cannot relate to this menu is not proof
            # that its entire decision disappeared. ShowIf evidence still
            # handles genuinely hidden choices, including an empty menu.
            return

        if not hidden and not pending.get("visibility_restore"):
            return  # all visible, no filtering needed

        # 2b. Consult vis_check_filter hook before filtering.
        #     Mods can return False to skip (e.g. when a state
        #     toggle like a class action is on screen).
        if not _positive_only and vnf_player.vis_check_filter is not None:
            try:
                if not vnf_player.vis_check_filter(
                        pending, rendered_labels, hidden,
                        all_scraped_btns):
                    _vnf_log(
                        "Vis check: filter skipped by hook"
                        " (%d hidden choices kept)" % len(hidden))
                    return
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                if vnf_player.debug:
                    _vnf_log("Vis check filter hook error: "
                             + _vnf_text(_vnf_tb_module.format_exc()))

        # 3. Build filtered data (re-indexed from 1).
        new_choices = []
        new_value_map = {}
        new_labels = []
        _reindexed = {}
        _ni = 1
        _ovm = pending["value_map"]
        _prior_rows = pending["req_kwargs"].get(
            "interactions", _vnf_runtime._vnf_current_interactions)
        _prior_ids = dict((r.get("choice_index", r.get("index")), r.get("id"))
                          for r in _prior_rows if r.get("source") == "choice")
        for c in original_choices:
            if c.get("caption") or c.get("disabled"):
                new_choices.append(c)
                continue
            if c.get("index") in hidden_indices:
                continue
            _cc = dict(c)
            _old_idx = c["index"]
            _cc["index"] = _ni
            if _prior_ids.get(_old_idx) is not None:
                # Wire identity survives renumbering; subsequent scrapes
                # must not rebuild it from the new display position.
                _cc.setdefault("id", _prior_ids[_old_idx])
            _reindexed[_old_idx] = _ni
            new_choices.append(_cc)
            new_value_map[_ni] = _ovm.get(_old_idx)
            new_labels.append(c["label"])
            _ni += 1

        # The first periodic pass can run before the reversible ShowIf
        # projection. Preserve the original bindings before renumbering,
        # without reviving other choices the renderer omitted entirely.
        if not _positive_only:
            reversible = hidden_indices.intersection(_vnf_hidden_menu_indices(pending))
            if not still_current():
                return
            if reversible:
                original = _VNF_NATIVE_DICT_TYPE(pending["req_kwargs"])
                original["interactions"] = _VNF_NATIVE_LIST_TYPE(_prior_rows)
                owner["visibility_source"] = _VNF_NATIVE_DICT_TYPE(
                    choices=original_choices, value_map=_ovm, req_kwargs=original,
                    pre_sets=_VNF_NATIVE_DICT_TYPE(_vnf_runtime._vnf_choice_pre_sets),
                    pre_resolve=_VNF_NATIVE_DICT_TYPE(_vnf_runtime._vnf_choice_pre_resolve_steps),
                    unrendered=hidden_indices.difference(reversible))
                owner["visibility_hidden"] = tuple(_vnf_bi_sorted(reversible))

        # Keep setup attached to the same choice through renumbering.
        if not still_current():
            return
        _vnf_bind_menu_setup(owner, _VNF_NATIVE_DICT_TYPE(
            (_reindexed[idx], value) for idx, value in _vnf_runtime._vnf_choice_pre_sets.items()
            if idx in _reindexed), _VNF_NATIVE_DICT_TYPE(
            (_reindexed[idx], value) for idx, value in _vnf_runtime._vnf_choice_pre_resolve_steps.items()
            if idx in _reindexed))

        # 4. Push filtered replacement.
        # Don't call resolve_request (it's async and can race
        # with push_request, clearing the NEW request).
        # set_pending_request in the bridge replaces the old one.
        _old_rid = pending["req_id"]

        _new_kw = _vnf_menu_republication(pending["req_kwargs"])
        # Visibility restoration indexes the retained original choices,
        # not the last filtered/renumbered surface. Keep their identities
        # even after every row was hidden; refresh only non-choice controls
        # from the live surface so stale pre-draw extras cannot return.
        _new_kw["interactions"] = [dict(row) for row in _prior_rows
                                  if row.get("source") == "choice"] + [
            dict(row) for row in _new_kw.get("interactions", [])
            if row.get("source") != "choice"]
        _new_kw["choices"] = [dict(id=c["id"], label=c["label"]) if c.get("id") is not None else c["label"]
                              for c in new_choices if not c.get("caption") and not c.get("disabled")]
        _new_kw["full_items"] = [dict(label=c["label"],
            is_caption=bool(c.get("caption")), is_disabled=bool(c.get("disabled")),
            **dict((key, c[key]) for key in ("annotation", "description", "tooltip", "group_description")
                   if c.get(key))) for c in new_choices]
        # Other controls keep display positions from the surface they were
        # scraped on, which may have had a different choice count. Number
        # them after the choices, as the interaction builder does.
        def _story_row(item):
            return (item.get("source") == "choice" or
                    (item.get("type") == "choice" and item.get("source") != "button"))
        _control_indices = {}
        for _field in ("interactions", "screen_buttons", "promoted_buttons"):
            _kept = []
            for _item in _new_kw.get(_field, []):
                _item = dict(_item)
                _prior = _item.get("choice_index", _item.get("index"))
                if _story_row(_item):
                    if _prior in hidden_indices:
                        continue
                    if _prior in _reindexed:
                        _item["choice_index"] = _reindexed[_prior]
                        _item["index"] = _reindexed[_prior]
                elif _item.get("index") is not None and _field != "interactions":
                    _item["index"] = _control_indices.get(_item.get("id"), _item["index"])
                _kept.append(_item)
            if _field == "interactions":
                _next = 1 + _vnf_bi_max([0] + [_item["index"] for _item in _kept
                                       if _story_row(_item) and _item.get("index") is not None])
                for _item in _kept:
                    if not _story_row(_item) and _item.get("index") is not None:
                        _item["index"] = _next
                        _control_indices[_item.get("id")] = _next
                        _next += 1
            _new_kw[_field] = _kept
        _vnf_client.cancel_request_retry(_old_rid)
        _new_rid = scope.publish(**_new_kw)
        if _new_rid is None:
            _vnf_deferred_choice[0] = None
            return
        # 5. Update wrapper's req_id reference.
        pending["wrapper_req"][0] = _new_rid
        _menu_ctx = _vnf_current_menu_context[0]
        if (_menu_ctx is not None
                and _menu_ctx.get("req_id") == _old_rid):
            _vnf_menu_adopt_request(_menu_ctx, _new_rid)
            _menu_ctx.pop("reissue_root_request_id", None)
            _menu_ctx["req_kwargs"] = _VNF_NATIVE_DICT_TYPE(_new_kw)
            _menu_ctx["value_map"] = _VNF_NATIVE_DICT_TYPE(new_value_map)
            _menu_ctx["choices"] = _VNF_NATIVE_LIST_TYPE(new_choices)
            # Setup belongs to the same projection as the selected value,
            # including action transforms and hide/restore renumbering.
            _menu_ctx["pre_sets"] = _VNF_NATIVE_DICT_TYPE(
                (key, tuple(settings)) for key, settings in _vnf_runtime._vnf_choice_pre_sets.items())

        # Resolver indexes must change with the published replacement.
        _vnf_retain_interaction_surface(_VNF_NATIVE_LIST_TYPE(_new_kw["interactions"]))
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        # 6. Update deferred activation or active request.
        _dc = _vnf_deferred_choice[0]
        if _dc is not None:
            _vc_deadline = _dc[0]
            def _vc_deferred():
                _vnf_set_active_choice_request(
                    _new_rid, new_value_map, choices=new_choices)
            _vnf_deferred_choice[0] = (_vc_deadline, _vc_deferred)
        elif _vnf_request.request_id == _old_rid:
            # Re-arm through the canonical setter: mutating
            # request_id in place makes the old poll worker exit
            # (its loop guard) with nobody polling the new request
            # on 7.x/8.x — the agent's act would sit on the bridge
            # undelivered. The setter also starts a fresh worker.
            _vnf_set_active_choice_request(
                _new_rid, new_value_map, choices=new_choices,
                external_mode=_vnf_request.external_mode)

        _vnf_log("Vis check: filtered %d -> %d choices (hidden: %s)" % (
            len(_ovm), len(new_value_map), hidden))
        _vnf_client.push_event(dict(
            type="choices_filtered",
            old_req_id=_old_rid,
            new_req_id=_new_rid,
            hidden=hidden,
            visible=new_labels,
        ))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if vnf_player.debug:
            _vnf_log("Vis check error: " + _vnf_text(_vnf_tb_module.format_exc()))

_vnf_register_engine_callback("periodic_callbacks", _vnf_safe_periodic(_vnf_periodic_vis_check))

def _vnf_compute_afm_time():
    """Derive Ren'Py's afm_time from vnf_player.reading_cps so the
    native AFM rate matches the configured reading speed. Ren'Py's
    AFM delay formula is `afm_time * (afm_bonus + nchars)
    / afm_characters`. Use the game's configured character scale
    (250 by default): afm_time = afm_characters / reading_cps.

    Returns 1 as the floor (the fastest AFM setting). Earlier
    commits hardcoded afm_time=1 in hybrid mode which made native
    AFM ~15x faster than its sane default and defeated the
    "wait at reading speed" intent.
    """
    cps = getattr(vnf_player, "reading_cps", 40) or 40
    if cps <= 0:
        return 1
    return _vnf_bi_max(1, int(_vnf_bi_round(float(getattr(renpy.config, "afm_characters", 250)) / cps)))

def _vnf_enable_auto_advance(explicit=False):
    # Load/start reconciliation is not a new user choice. Only an explicit
    # setting or command takes ownership from fast-forward.
    if explicit and _vnf_fast_forward_saved_box[0] is not None:
        _vnf_fast_forward_saved_box[0]["engaged_auto_advance"] = False
    if not vnf_player.enabled:
        return
    _vnf_runtime.rewind_hold = None
    _vnf_runtime._vnf_auto_advance_active = True
    vnf_player.auto_advance = True
    _vnf_afm_intentionally_off[0] = False
    _vnf_pref_sync_auto_advance(explicit=explicit)
    _vnf_log("Auto-advance enabled")

def _vnf_disable_auto_advance(explicit=False):
    if explicit and _vnf_fast_forward_saved_box[0] is not None:
        _vnf_fast_forward_saved_box[0]["engaged_auto_advance"] = False
    _vnf_runtime._vnf_auto_advance_active = False
    vnf_player.auto_advance = False
    _vnf_afm_intentionally_off[0] = True
    _vnf_pref_release("auto_advance")
    _vnf_log("Auto-advance disabled; player AFM restored when unclaimed")

# Claims are process-local; originals also live in persistent so a killed
# process can recover on the next startup, including a non-agent startup.
_vnf_runtime.preference_claims = _VNF_NATIVE_DICT_TYPE()
# When each claim was last set deliberately, and when the player last edited
# each preference, on one clock: the latest deliberate setting wins.
_vnf_runtime.preference_stamps = None

def _vnf_pref_stamps():
    stamps = getattr(_vnf_runtime, "preference_stamps", None)
    if stamps is None:
        stamps = _VNF_NATIVE_DICT_TYPE(clock=0, claims=_VNF_NATIVE_DICT_TYPE(),
                                       player=_VNF_NATIVE_DICT_TYPE())
        _vnf_runtime.preference_stamps = stamps
    return stamps

def _vnf_pref_tick():
    stamps = _vnf_pref_stamps()
    stamps["clock"] += 1
    return stamps["clock"]

def _vnf_pref_player_changed(name):
    """Preserve an external edit before a sync or release can overwrite it."""
    persistent = renpy.game.persistent
    applied = getattr(persistent, "_vnf_applied_prefs", None) or {}
    if name not in applied:
        return False
    live = getattr(renpy.game.preferences, name)
    marker = applied[name]
    if not getattr(vnf_player, "allow_user_override", True):
        applied = dict(applied)
        applied[name] = dict(marker, player_override=False, allow_user_override=False)
        persistent._vnf_applied_prefs = applied
        return False
    if live != marker["value"] or marker["player_override"]:
        if live != marker["value"]:
            # A new edit: it is now the latest deliberate setting.
            _vnf_pref_stamps()["player"][name] = _vnf_pref_tick()
        stash = dict(getattr(persistent, "_vnf_stashed_prefs", None) or {})
        stash[name] = live
        persistent._vnf_stashed_prefs = stash
        applied = dict(applied)
        applied[name] = dict(value=live, player_override=True, allow_user_override=True)
        persistent._vnf_applied_prefs = applied
        return True
    return False

def _vnf_pref_apply(name, value):
    # Persist the last shim value alongside its original. Recovery can then
    # distinguish an untouched claim from a later player edit.
    persistent = renpy.game.persistent
    applied = dict(getattr(persistent, "_vnf_applied_prefs", None) or {})
    applied[name] = dict(value=value, player_override=False,
                         allow_user_override=bool(getattr(vnf_player, "allow_user_override", True)))
    persistent._vnf_applied_prefs = applied
    setattr(renpy.game.preferences, name, value)

def _vnf_pref_settle(name):
    """Apply what the ledger gives this preference now.

    The highest-priority claim wins, unless the player edited the
    preference after that claim was set: then the player's edit (kept as
    the restoration value) wins. So a temporary claim (rewind hold,
    fast-forward, turbo) placed over an edit gives it back when it ends,
    in any order, and a deliberate setting made after the edit, the
    agent's or a newer feature's, stays. External mode never adopts edits.
    """
    claims = _vnf_runtime.preference_claims[name]
    winner = _vnf_bi_max(claims, key=lambda key: (claims[key][0], key))
    stamps = _vnf_pref_stamps()
    player = stamps["player"].get(name)
    stash = getattr(renpy.game.persistent, "_vnf_stashed_prefs", None) or {}
    if (player is not None and name in stash and getattr(vnf_player, "allow_user_override", True)
            and player > stamps["claims"].get(name, {}).get(winner, 0)):
        setattr(renpy.game.preferences, name, stash[name])
        persistent = renpy.game.persistent
        applied = dict(getattr(persistent, "_vnf_applied_prefs", None) or {})
        applied[name] = dict(value=stash[name], player_override=True, allow_user_override=True)
        persistent._vnf_applied_prefs = applied
    else:
        _vnf_pref_apply(name, claims[winner][1])

def _vnf_pref_claim(owner, name, value, priority, reassert=False):
    """Claim a preference. reassert: an explicit setting, deliberate even
    when its value is unchanged. Periodic/load reconciliation never
    reasserts, and an unchanged claim keeps its stamp."""
    prefs = renpy.game.preferences
    if not hasattr(prefs, name):
        return
    player_changed = _vnf_pref_player_changed(name)
    _vnf_stash_pref(name, getattr(prefs, name))
    # Never mutate a preference if its recovery value could not be saved.
    stash = getattr(renpy.game.persistent, "_vnf_stashed_prefs", None) or {}
    if name not in stash:
        raise RuntimeError("Cannot preserve player preference: " + name)
    claims = _vnf_runtime.preference_claims.setdefault(name, _VNF_NATIVE_DICT_TYPE())
    changed_claim = claims.get(owner) != (priority, value)
    claims[owner] = (priority, value)
    stamps = _vnf_pref_stamps()["claims"].setdefault(name, _VNF_NATIVE_DICT_TYPE())
    if reassert or changed_claim or owner not in stamps:
        stamps[owner] = _vnf_pref_tick()
    # A routine refresh leaves a live player edit alone.
    if reassert or changed_claim or not player_changed:
        _vnf_pref_settle(name)

def _vnf_pref_release(owner, preference=None):
    stamps = _vnf_pref_stamps()
    for name, claims in list(_vnf_runtime.preference_claims.items()):
        if owner not in claims or (preference is not None and name != preference):
            continue
        player_changed = _vnf_pref_player_changed(name)
        claims.pop(owner)
        stamps["claims"].get(name, {}).pop(owner, None)
        if claims:
            # Settle even over a live edit: the stamps already order it
            # against an agent setting made after it.
            _vnf_pref_settle(name)
        else:
            stash = getattr(renpy.game.persistent, "_vnf_stashed_prefs", None) or {}
            if name in stash:
                setattr(renpy.game.preferences, name, stash[name])
                _vnf_unstash_pref(name)
            _vnf_runtime.preference_claims.pop(name, None)
            stamps["claims"].pop(name, None)
            stamps["player"].pop(name, None)

def _vnf_pref_restore_all():
    for name in list(_vnf_runtime.preference_claims):
        _vnf_pref_player_changed(name)
    _vnf_reconcile_stashed_prefs()
    _vnf_runtime.preference_claims.clear()
    _vnf_runtime.preference_stamps = None

def _vnf_pref_suspend():
    claims = [(owner, name, value, priority)
              for name, owners in _vnf_runtime.preference_claims.items()
              for owner, (priority, value) in owners.items()]
    _vnf_pref_restore_all()
    return claims

def _vnf_pref_resume(claims):
    # Each namespace owns its own originals; never carry a source
    # namespace's recovery values into the destination's persistent data.
    _vnf_reconcile_stashed_prefs()
    for owner, name, value, priority in claims:
        _vnf_pref_claim(owner, name, value, priority)

def _vnf_pref_restore_value(original, current, marker):
    if (marker is None or not marker.get("allow_user_override", True)
            or (not marker.get("player_override") and current == marker.get("value"))):
        return original
    return current

def _vnf_pref_persistent_snapshot(value):
    """Serialize player preferences without ever swapping live engine state."""
    if value is not renpy.game.persistent:
        return value
    stash = getattr(value, "_vnf_stashed_prefs", None) or {}
    if not stash:
        return value
    # Persistent.__getattr__ on Python 2 returns None for missing copy
    # protocol methods. Allocate the native classes directly, preserving
    # their pickle format without calling that protocol or mutating live data.
    snapshot = _VNF_NATIVE_OBJECT_TYPE.__new__(_vnf_bi_type(value))
    snapshot.__dict__.update(value.__dict__)
    preferences = _VNF_NATIVE_OBJECT_TYPE.__new__(_vnf_bi_type(value._preferences))
    preferences.__dict__.update(value._preferences.__dict__)
    snapshot._preferences = preferences
    applied = getattr(value, "_vnf_applied_prefs", None) or {}
    for name, original in list(stash.items()):
        marker = applied.get(name)
        current = getattr(value._preferences, name)
        setattr(preferences, name, _vnf_pref_restore_value(original, current, marker))
    snapshot._vnf_stashed_prefs = None
    snapshot._vnf_applied_prefs = None
    return snapshot

_vnf_persistent_dumps = _vnf_save_original("persistent.dumps", renpy.persistent, "dumps")
def _vnf_persistent_dumps_wrapper(value, *args, **kwargs):
    return _vnf_persistent_dumps(_vnf_pref_persistent_snapshot(value), *args, **kwargs)
renpy.persistent.dumps = _VNFPublicCallable(_vnf_persistent_dumps_wrapper,
    "renpy.persistent.dumps", _vnf_persistent_dumps)

def _vnf_pref_shutdown():
    try:
        had_stash = bool(getattr(renpy.game.persistent, "_vnf_stashed_prefs", None))
        _vnf_pref_restore_all()
        # Ren'Py's quit callbacks run AFTER its ordinary persistent save.
        # Write the restored values, not just an in-memory restoration.
        if had_stash:
            renpy.persistent.update(True)
    except Exception as exc:
        _vnf_log("Preference shutdown recovery failed: " + _vnf_text(exc))

def _vnf_pref_sync_auto_advance(explicit=False, wake=False):
    """Reconcile auto-forward with the agent's pacing and a rewind hold.

    wake: auto-forward that turns on here restarts the idle interaction
    (an explicit resume, or a released rewind hold).
    """
    prefs = getattr(renpy.game, "preferences", None)
    # Plays, not just enabled: a slider-only game keeps afm_enable on at speed 0.
    was_enabled = bool(_vnf_native_afm_plays()) if (explicit or wake) else False
    # A rewind landing holds auto-forward the player turned on too; its
    # release gives the player's own setting back.
    if (vnf_player.enabled and prefs is not None
            and getattr(_vnf_runtime, "rewind_hold", None) is not None):
        _vnf_pref_claim("rewind_hold", "afm_enable", False, 40)
    else:
        _vnf_pref_release("rewind_hold")
    if not vnf_player.enabled or not vnf_player.auto_advance:
        _vnf_pref_release("auto_advance")
        mode = None
    else:
        mode = _vnf_effective_dialogue_advance_mode()
        # A rewind hold's own claim outranks this one: the claim stays the
        # same across the hold, so its release changes nothing the player set.
        _vnf_pref_claim("auto_advance", "afm_enable", mode == "afm", 20, reassert=explicit)
        if mode == "afm":
            # A resume keeps the player's own speed, except 0: a slider-
            # only game stores auto-forward off as afm_time 0.
            _vnf_pref_claim("auto_advance", "afm_time", _vnf_compute_afm_time(), 20,
                            reassert=explicit and not getattr(prefs, "afm_time", 1))
        else:
            _vnf_pref_release("auto_advance", "afm_time")
    if (((explicit and mode == "afm") or wake) and not was_enabled
            and _vnf_native_afm_plays()):
        # An idle line has no AFM timeout while AFM is off. Periodic command
        # polling does not dispatch a SayBehavior event (Ren'Py 6 runs
        # commands without restarting the interaction); wake that same
        # interaction so the engine schedules it, without dismissing it.
        renpy.restart_interaction()

def _vnf_pref_sync_fast_forward():
    if (vnf_player.enabled and vnf_player.fast_forward
            and _vnf_effective_dialogue_advance_mode() == "afm"):
        _vnf_pref_claim("fast_forward", "afm_time", 1, 30)
    else:
        _vnf_pref_release("fast_forward", "afm_time")

def _vnf_native_afm_plays():
    """Does the player's native auto-forward actually play lines?

    SayBehavior schedules auto-forward only with afm_enable AND a nonzero
    afm_time (6.99.12 through 8.5); slider-only preferences keep
    afm_enable True with the slider at 0. None when there are no
    preferences to read.
    """
    prefs = getattr(getattr(renpy, "game", None), "preferences", None)
    enabled = getattr(prefs, "afm_enable", None)
    if enabled is None:
        return None
    return bool(enabled) and bool(getattr(prefs, "afm_time", 0))

def _vnf_native_afm_paused(requested, mode):
    native = getattr(getattr(getattr(renpy, "game", None), "preferences", None), "afm_enable", None)
    native = bool(native) if native is not None else None
    claims = getattr(_vnf_runtime, "preference_claims", {}).get("afm_enable", {})
    claim = claims.get("auto_advance")
    return bool(getattr(vnf_player, "enabled", False) and requested
        and getattr(_vnf_runtime, "_vnf_auto_advance_active", False)
        and mode == "afm" and (native is False or (native and getattr(getattr(
            getattr(renpy, "game", None), "preferences", None), "afm_time", None) == 0))
        and getattr(_vnf_runtime, "rewind_hold", None) is None
        and claim is not None and claim[1] is True)

def _vnf_video_playing():
    """Is a playing video all there is to follow?

    Nothing else changes while a cutscene plays, so without this the host
    sees an idle game. A video behind a line or a menu is only scenery. A
    called screen can be a video player of its own; the host knows whether
    that screen also has something to read or click.
    """
    try:
        kind = renpy.exports.current_interact_type()
        if kind in ("say", "nvl", "menu", "input"):
            return False
        if kind == "screen":
            # The title and the game menu's pages are called screens too.
            if getattr(renpy.store, "main_menu", False) or getattr(renpy.context(), "_menu", False):
                return False
            return bool(renpy.display.video.playing())
        return bool(renpy.audio.music.get_playing("movie"))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_playback_status():
    """Observe requested pacing and native AFM without taking ownership.

    native_afm_enabled means native auto-forward plays (afm_enable with a
    nonzero afm_time). A player who turned either off while vnflight
    claims auto-forward pauses it (native_afm_disabled).
    """
    requested = bool(getattr(vnf_player, "auto_advance", False))
    mode = _vnf_effective_dialogue_advance_mode() if requested else None
    plays = _vnf_native_afm_plays()
    paused = _vnf_native_afm_paused(requested, mode)
    pause = _vnf_current_pause()
    hold = getattr(_vnf_runtime, "rewind_hold", None)
    rewind_held = hold is not None
    # Decided when the rollback ran (_vnf_rollback_came_back); reported
    # while the hold stands, where the game still waits.
    returned = isinstance(hold, _VNF_NATIVE_DICT_TYPE) and bool(hold.get("returned"))
    fixed = getattr(getattr(renpy, "exports", None), "in_fixed_rollback", None)
    fixed_rollback = rewind_held and callable(fixed) and bool(_vnf_engine_entry(fixed))
    # line_awaits_click: positive evidence for the hosts' held-line rule
    # (see _vnf_line_awaits_click); pacing alone cannot tell a line that
    # waits from a {nw} segment, a pause or a menu frame.
    awaits = globals().get("_vnf_line_awaits_click")
    status = dict(auto_advance_requested=requested, mode=mode,
        native_afm_enabled=plays,
        line_awaits_click=bool(awaits is not None and awaits()),
        pause_reason=("fixed_rollback" if fixed_rollback
            else "held_for_advance" if rewind_held
            else ("decision_unverified" if pause.get("decision_present") is None
                else "decision_controls") if getattr(vnf_player, "enabled", False)
                and pause is not None and pause.get("held_for_decision")
                and not _vnf_pause_is_timed(pause)
            else "native_afm_disabled" if paused
            else (_vnf_engine_entry(_vnf_dialogue_links_waiting) or None)
                if getattr(vnf_player, "enabled", False) else None))
    if returned:
        status["rewind_returned"] = True
    if _vnf_video_playing():
        status["video_playing"] = True
    transient = globals().get("_vnf_has_transient_custom_screen")
    if rewind_held and transient is not None and _vnf_engine_entry(transient) is not None:
        # A called screen waits for one of its controls: advance() cannot
        # dismiss it.
        status["called_screen"] = True
    serial = hold.get("serial") if isinstance(hold, _VNF_NATIVE_DICT_TYPE) else None
    if serial is not None:
        # Names this hold, so a release can name the one it saw.
        status["rewind_hold"] = serial
    if isinstance(hold, _VNF_NATIVE_DICT_TYPE) and hold.get("nonce") is not None:
        # The rewind command this hold belongs to.
        status["rewind_nonce"] = hold["nonce"]
    if serial is not None:
        # The player's own auto-forward, held with it: a release resumes it.
        claims_afm = getattr(_vnf_runtime, "preference_claims", {}).get("afm_enable", {})
        stash = getattr(getattr(getattr(renpy, "game", None), "persistent", None),
                        "_vnf_stashed_prefs", None) or {}
        if ("rewind_hold" in claims_afm and not requested and stash.get("afm_enable")
                and getattr(getattr(renpy.game, "preferences", None), "afm_time", 0)):
            status["auto_forward_held"] = True
    return status

def _vnf_afm_pause_protected():
    """The agent's native-AFM pacing must not end a pause the shim keeps.

    From 6.99.12 a bare pause gets ``saybehavior(afm=" ")``; its AFM
    timeout ignores the dismiss mapping, so claimed AFM would end hard and
    ``_dismiss_pause=False`` pauses, and pauses showing decision controls,
    which the shim itself never dismisses. The engine consults this
    callback only once the AFM delay has passed.
    """
    if not vnf_player.auto_advance or vnf_player.fast_forward:
        return False  # The player's own AFM keeps native behaviour.
    record = _vnf_current_pause()
    if record is None:
        return False
    if _vnf_pause_dismiss_reason("automatic", record["hard"],
            _vnf_pause_is_timed(record) or record.get("predict"),
            record["dismiss_pause"] and getattr(renpy.store, "_dismiss_pause", True)) is not None:
        return True
    if record.get("held_for_decision"):
        return True
    # Same rule as the paced timer and periodic hold; unknown also holds.
    check = globals().get("_vnf_pause_has_decision")
    return check is not None and _vnf_engine_entry(check) is not False

def _vnf_wrap_hyperlink_afm(original):
    def _vnf_hyperlink_afm():
        # The game's callback and its errors remain outside our observer.
        allowed = original() if original is not None else True
        if not allowed:
            return allowed
        if vnf_player.enabled and _vnf_engine_entry(_vnf_dialogue_links_waiting):
            return False
        protected = globals().get("_vnf_afm_pause_protected")
        if vnf_player.enabled and protected is not None and _vnf_engine_entry(protected):
            return False
        return allowed
    return _vnf_hyperlink_afm

_vnf_afm_original = _vnf_save_original("config_afm_callback", renpy.config, "afm_callback")
renpy.config.afm_callback = _VNFPublicCallable(_vnf_wrap_hyperlink_afm(_vnf_afm_original),
    "renpy.config.afm_callback", _vnf_afm_original)

# --- Preference stashing (2026-08-18, live-reported fade loss) ---
# Turbo and fast-forward mutate renpy.game.preferences, and Ren'Py
# PERSISTS preferences: a session killed mid-turbo leaves
# transitions=0 / text_cps=0 in the player's persistent data, and
# every later USER session plays fade-less with instant text ("did I
# lose the fade ins/outs due to some settings?" — yes). The in-memory
# save/restore pairs cannot survive a kill, so the pre-mutation value
# is ALSO stashed in persistent data and reconciled at init. First
# writer wins per key (turbo and fast-forward compose); a clean
# restore unstashes exactly the keys it wrote back.
def _vnf_stash_pref(name, value):
    try:
        _p = renpy.game.persistent
        _stash = getattr(_p, "_vnf_stashed_prefs", None) or {}
        if name not in _stash:
            _stash = dict(_stash)
            _stash[name] = value
            _p._vnf_stashed_prefs = _stash
    except Exception:
        pass

def _vnf_unstash_pref(name):
    try:
        _p = renpy.game.persistent
        _stash = getattr(_p, "_vnf_stashed_prefs", None)
        if _stash and name in _stash:
            _stash = dict(_stash)
            _stash.pop(name)
            _p._vnf_stashed_prefs = _stash or None
        _applied = dict(getattr(_p, "_vnf_applied_prefs", None) or {})
        _applied.pop(name, None)
        _p._vnf_applied_prefs = _applied or None
    except Exception:
        pass

def _vnf_reconcile_stashed_prefs():
    """Init-time: a surviving stash means a previous session died with
    mutated preferences — put the player's values back. Runs whether or
    not the shim is enabled this session: the damage belongs to a PAST
    session and this one may be a user's.

    Recovery requires an actual stash. There is no safe value-based
    migration: transitions=0 and text_cps=0 are both legitimate player
    settings, so their combination is not proof that turbo wrote them."""
    try:
        _p = renpy.game.persistent
        _prefs = renpy.game.preferences
        _stash = getattr(_p, "_vnf_stashed_prefs", None)
        if _stash:
            failed = {}
            applied = dict(getattr(_p, "_vnf_applied_prefs", None) or {})
            for _name, _value in dict(_stash).items():
                try:
                    # Legacy backups have no last-applied value: restore
                    # those as before. New backups preserve player edits.
                    marker = applied.get(_name)
                    setattr(_prefs, _name, _vnf_pref_restore_value(
                        _value, getattr(_prefs, _name), marker))
                except Exception:
                    failed[_name] = _value
            _vnf_log("Restored {} preference(s) orphaned by a killed "
                     u"session: {}".format(len(_stash), _vnf_bi_sorted(_stash)))
            _p._vnf_stashed_prefs = failed or None
            _p._vnf_applied_prefs = dict((k, v) for k, v in applied.items()
                                       if k in failed) or None
    except Exception:
        pass

# Reconcile at define time (init 999): preferences and persistent are
# both loaded here, and any of THIS session's turbo/fast-forward
# applications happen later (profile-on-life), so the ordering is
# right — orphaned mutations from a killed session are undone before
# anything new is applied, for user and agent sessions alike.
_vnf_reconcile_stashed_prefs()

# --- Fast-forward state ---
# Boxed (mutated in place), like _vnf_pending_command_box: Ren'Py
# cleans the store on every full restart (ending -> main menu,
# MainMenu), rebinding bare names to their init values.  These are
# the in-session restore targets for preferences the profile
# overwrote; a bare rebind reverted to None after a full restart and
# turning the profile off then restored nothing (Sep 7 2026).
_vnf_fast_forward_saved_box = _VNF_NATIVE_LIST_TYPE([None])  # saved settings before fast-forward

def _vnf_enable_fast_forward():
    # Only non-persistent pacing configuration is saved here. Preferences
    # belong exclusively to the shared ledger, regardless of enable order.
    if _vnf_fast_forward_saved_box[0] is None:
        _vnf_fast_forward_saved_box[0] = _VNF_NATIVE_DICT_TYPE({
            "auto_advance_delay": vnf_player.auto_advance_delay,
            "post_action_delay": vnf_player.post_action_delay,
            "engaged_auto_advance": False,
        })
        vnf_player.auto_advance_delay = 0
        vnf_player.post_action_delay = 0
    _vnf_pref_claim("fast_forward", "text_cps", 0, 30)
    vnf_player.fast_forward = True
    _vnf_pref_sync_fast_forward()
    if not _vnf_runtime._vnf_auto_advance_active:
        _owned = not vnf_player.auto_advance
        _vnf_enable_auto_advance()
        _vnf_fast_forward_saved_box[0]["engaged_auto_advance"] = (
            _owned and vnf_player.auto_advance)
    _vnf_log("Fast-forward enabled")

def _vnf_disable_fast_forward():
    saved = _vnf_fast_forward_saved_box[0]
    if saved is not None:
        for name in ("auto_advance_delay", "post_action_delay"):
            if name in saved and getattr(vnf_player, name) == 0:
                setattr(vnf_player, name, saved[name])
        _vnf_fast_forward_saved_box[0] = None
        if saved.get("engaged_auto_advance"):
            _vnf_disable_auto_advance()
    _vnf_pref_release("fast_forward")
    vnf_player.fast_forward = False
    _vnf_log("Fast-forward disabled")

# --- Turbo mode ---
# Rendering claims override text-speed/fast-forward claims. Pause patch
# ownership is separate from the persistent preference ledger.
_VNF_TURBO_MAX_PAUSE = 0.2      # seconds; cap for scripted pause(delay)
_vnf_turbo_pause_patch = _VNF_NATIVE_LIST_TYPE([None]) # installed pause patch record, or None

def _vnf_install_turbo_pause_patch():
    """Wrap renpy.pause so positive delays are capped.

    Idempotent: the record in _vnf_turbo_pause_patch is the "already
    installed" flag, so turning turbo on twice does NOT stack wrappers
    (which would otherwise make the original unrecoverable).  The
    wrapper also re-checks vnf_player.turbo on every call, so even a
    wrapper that somehow outlives a restore is inert.
    """
    if _vnf_turbo_pause_patch[0] is not None:
        return False
    _orig_exports = getattr(renpy.exports, "pause", None)
    _orig_top = getattr(renpy, "pause", None)
    if _orig_exports is None:
        return False

    def _vnf_turbo_pause_wrapper(*args, **kwargs):
        delay = args[0] if args else kwargs.get("delay")
        try:
            if (getattr(vnf_player, "turbo", False)
                    and delay is not None
                    and delay > _VNF_TURBO_MAX_PAUSE):
                _vnf_log(u"Turbo: capping pause {} -> {}".format(
                    delay, _VNF_TURBO_MAX_PAUSE))
                if args:
                    args = (_VNF_TURBO_MAX_PAUSE,) + args[1:]
                else:
                    kwargs["delay"] = _VNF_TURBO_MAX_PAUSE
        except Exception:
            pass
        return _orig_exports(*args, **kwargs)

    _vnf_turbo_pause_wrapper = _VNFPublicCallable(_vnf_turbo_pause_wrapper, "renpy.pause", _orig_exports)
    _vnf_turbo_pause_patch[0] = _VNF_NATIVE_DICT_TYPE({
        "wrapper": _vnf_turbo_pause_wrapper,
        "exports": _orig_exports,
        "top": _orig_top,
    })
    renpy.exports.pause = _vnf_turbo_pause_wrapper
    renpy.pause = _vnf_turbo_pause_wrapper
    return True

def _vnf_remove_turbo_pause_patch():
    """Restore the pause function saved when the patch was installed.

    Only the names still pointing at OUR wrapper are restored: if some
    other layer patched on top of us, unwinding blindly would drop that
    layer.  In that case the wrapper stays in the chain, harmless
    because it no-ops while vnf_player.turbo is False.
    """
    _patch = _vnf_turbo_pause_patch[0]
    if _patch is None:
        return False
    if getattr(renpy.exports, "pause", None) is _patch["wrapper"]:
        renpy.exports.pause = _patch["exports"]
    if getattr(renpy, "pause", None) is _patch["wrapper"]:
        renpy.pause = _patch["top"]
    _vnf_turbo_pause_patch[0] = None
    return True

def _vnf_apply_turbo():
    _vnf_pref_claim("turbo", "text_cps", 0, 40)
    _vnf_pref_claim("turbo", "transitions", 0, 40)
    _vnf_install_turbo_pause_patch()

def _vnf_restore_turbo():
    _vnf_remove_turbo_pause_patch()
    _vnf_pref_release("turbo")

def _vnf_sync_turbo():
    if vnf_player.enabled and getattr(vnf_player, "turbo", False):
        _vnf_apply_turbo()
    else:
        _vnf_restore_turbo()

def _vnf_presented_say():
    """The live, drawn dialogue scope, independent of script Say history."""
    owner = getattr(_vnf_runtime, "say_owner", None)
    if owner is None or not owner.get("interactive") or not owner.get("shown"):
        return None
    try:
        current_type = renpy.exports.current_interact_type()
        declared_type = owner.get("interaction_type")
        type_matches = (current_type == declared_type if declared_type is not None
                        else current_type in ("say", "nvl"))
        if (owner["context"] is not renpy.game.context()
                or not type_matches
                or getattr(getattr(renpy.game, "interface", None), "trans_pause", False)):
            return None
    except Exception:
        return None
    return owner

def _vnf_periodic_auto_advance():
    """
    Called ~20 times/sec from config.periodic_callbacks.
    If auto-advance is on and a say line is showing, dismiss it
    after the configured delay.

    In external mode (allow_user_override=False), auto-advance
    fires unconditionally with zero delay and suppresses AFM so
    dialogue advances ASAP without waiting for voice audio.
    """

    if not vnf_player.enabled:
        return

    if not (vnf_player.auto_advance and _vnf_runtime._vnf_auto_advance_active):
        return

    if getattr(_vnf_runtime, "rewind_hold", None) is not None:
        return

    if _vnf_engine_entry(_vnf_dialogue_links_waiting):
        return

    if _vnf_bi_any(_vnf_interaction_owner().values()):
        return

    _dialogue_mode = _vnf_effective_dialogue_advance_mode()

    # In hybrid mode, native AFM handles text advancement — skip.
    if _dialogue_mode == "afm":
        return

    # ui.interact's type survives do_with transitions. A currently shown
    # display_say scope owns dialogue; the engine type only refines it.
    try:
        _itype = renpy.exports.current_interact_type()
    except Exception:
        return
    if getattr(getattr(renpy.game, "interface", None), "trans_pause", False):
        return
    _say_owner = _vnf_presented_say()
    _pause = _vnf_current_pause() if _itype == "pause" else None
    _owned_pause = _pause is not None
    if _owned_pause and _vnf_pause_dismiss_reason("automatic",
            _pause["hard"], _vnf_pause_is_timed(_pause) or _pause.get("predict"),
            _pause["dismiss_pause"] and getattr(renpy.store, "_dismiss_pause", True)):
        return
    if not _owned_pause and _say_owner is None:
        return
    if _say_owner is not None and not _say_owner.get("advance", True):
        return  # The game supplies another way to finish this dialogue.

    _vnf_pref_sync_auto_advance()

    current_what = "__pause__" if _owned_pause else _say_owner.get("pacing_text", _say_owner["text"])
    now = _vnf_clock()
    if _owned_pause:
        if current_what != _vnf_runtime._vnf_auto_advance_last_what:
            _vnf_runtime._vnf_auto_advance_last_what = current_what
            _vnf_runtime._vnf_auto_advance_say_time = now
            return
        _started = _vnf_runtime._vnf_auto_advance_say_time
        if _started is None:
            _vnf_runtime._vnf_auto_advance_say_time = now
            return
    else:
        _started = _say_owner["started"]
        _shown_serial = _say_owner["shown_serial"]

    if _started is None:
        return  # No presented line has established an elapsed-time origin.

    # Check if enough time has passed. External mode skips the
    # delay entirely for maximum speed. Hybrid scales by text
    # length using reading_cps so long narration gets reading
    # time, with a constant auto_advance_delay tail tacked on so
    # even after the viewer finishes reading there is a small
    # beat before the next line — keeps the cadence from feeling
    # twitchy and short lines from snapping past in 0.3s. Short
    # lines still float up to the auto_advance_delay floor when
    # the reading-time component is near zero.
    if _dialogue_mode == "external":
        _adv_delay = 0
    else:
        _text_len = len(current_what) if isinstance(current_what, (str, _vnf_bi_type(u""))) else 0
        _cps = vnf_player.reading_cps or 0
        _read_time = (_text_len / float(_cps)) if _cps > 0 else 0
        _text_cps = getattr(vnf_player, "text_cps", 0) or 0
        _reveal_time = (_text_len / float(_text_cps)) if _text_cps > 0 else 0
        _adv_delay = _vnf_bi_max(
            _read_time + vnf_player.auto_advance_delay,
            _reveal_time + vnf_player.post_reveal_hold,
        )
    if now - _started < _adv_delay:
        return


    # A custom modal can appear after the periodic screen scrape. Give
    # its transforms one final chance to pause automation before a stale
    # say-line timer dismisses the new interaction with True == 1.
    if _vnf_refresh_transform_pause_reasons():
        return
    # A pause showing usable decision controls is held for the agent, as
    # the paced pause timer does; an unknown result (a contained fault)
    # also holds.
    _decision_check = globals().get("_vnf_pause_has_decision")
    if (_owned_pause and _decision_check is not None
            and _vnf_engine_entry(_decision_check) is not False):
        return

    try:
        if (renpy.exports.current_interact_type() != _itype
                or getattr(getattr(renpy.game, "interface", None), "trans_pause", False)):
            return
        if not _owned_pause and (_vnf_presented_say() is not _say_owner
                or _say_owner["shown_serial"] != _shown_serial
                or not _say_owner.get("advance", True)):
            return
    except Exception:
        return

    # Dismiss the say interaction.
    _vnf_runtime._vnf_last_shim_action_time = _vnf_clock()
    try:
        renpy.exports.end_interaction(True)
    except _vnf_EndInteraction:
        _vnf_note_shim_advance()
        raise  # MUST propagate — this is how the interaction is resolved
    except _VNF_CONTROL_EXCEPTIONS as exc:
        if _vnf_native_exit_ran(exc):
            _vnf_note_shim_advance()
        raise  # Re-raise all Ren'Py control-flow exceptions
    except Exception:
        pass
    else:
        _vnf_note_shim_advance()

# Do NOT enable auto-advance during init — it would dismiss the
# splash screen and main menu.  The external client should send
# "auto_advance_on" when ready.
#
# We CANNOT disable AFM here in init because Ren'Py loads persisted
# preferences from disk AFTER all init blocks run.  A previous run
# that enabled AFM would overwrite our setting.  Instead, we use
# periodic_callbacks with a one-shot flag to clear AFM the first
# time a periodic tick fires (which is safely inside an interaction,
# after preferences are loaded, and does NOT trigger
# restart_interaction or otherwise disturb the current interaction).

_vnf_afm_cleared = _VNF_NATIVE_LIST_TYPE([False])
# Track whether AFM was intentionally disabled (e.g. by agent command).
_vnf_afm_intentionally_off = _VNF_NATIVE_LIST_TYPE([False])

def _vnf_periodic_ensure_afm():
    if not vnf_player.enabled:
        return
    _vnf_pref_sync_auto_advance()

_register_periodic(_vnf_periodic_ensure_afm, 2.0)

# If fast_forward is set in config at startup, apply it now.
if vnf_player.fast_forward:
    _vnf_enable_fast_forward()

# -------------------------------------------------------------------------
# 5b. Register periodic callbacks
# -------------------------------------------------------------------------

# action_poll and auto_advance do their own time bookkeeping and
# need every-tick wakeups for snappy action resolution — register
# unthrottled (interval 0).
_register_periodic(_vnf_periodic_action_poll, 0)
_register_periodic(_vnf_observation_tick, 0.05, kind="executor")
_register_periodic(_vnf_execute_button_observation, 0.05)

# The command poller's screen timers are the primary post-render
# observation path, but a screen being present does not mean its timers
# run.  Ren'Py 7 drops every modal TIMEEVENT for a timer that sits under
# a modal screen (Timer.event; 8.x does so only with
# config.modal_blocks_timer), and the engine's own `_exception` screen is
# modal at zorder 1090, above the poller's 999.  With the poller frozen
# under it nothing scraped the error screen on 7.5.2: the agent saw
# GAME ERROR with no Ignore/Rollback and act could not run
# (live_smoke echoes_of_tomorrow_r7, Sep 7).  The poller's own scrape
# tick stamps this; the periodic pump takes over once the stamp is stale.
_vnf_poller_timer_tick = _VNF_NATIVE_LIST_TYPE([None])
_VNF_POLLER_TIMER_STALE_S = 0.6

def _vnf_poller_scrape_tick():
    _vnf_poller_timer_tick[0] = _vnf_clock()
    _vnf_engine_entry(_vnf_scrape_visible_screens)

def _vnf_poller_timers_live():
    """True while the poller screen is present and its timers fire."""
    try:
        if renpy.exports.get_screen("vnf_command_poller") is None:
            return False
    except Exception:
        return True
    return (_vnf_poller_timer_tick[0] is not None
            and _vnf_clock() - _vnf_poller_timer_tick[0] < _VNF_POLLER_TIMER_STALE_S)

def _vnf_missing_poller_observation_pump():
    """Capture/dispatch after render when the poller's timers are not running.

    Covers a context that suppresses the overlay (no poller screen) and a
    present poller whose timers a modal screen above it has silenced.
    """
    if (not vnf_player.enabled or _vnf_is_renpy6
            or not _vnf_engine_entry(_vnf_focus_snapshot_is_current)):
        return
    if _vnf_poller_timers_live():
        return
    # act's preparation owns capture before dispatch, retaining its original
    # surface for validation. Do not overwrite that surface with a scrape
    # before the pending command has claimed it.
    if (_vnf_is_mapping(_vnf_pending_command_box[0])
            and _vnf_pending_command_box[0].get("name") in ("act", "timed_observed")):
        _vnf_execute_pending_command()
    else:
        _vnf_engine_entry(_vnf_scrape_visible_screens)
    if _vnf_runtime._vnf_native_action_queue is not None:
        # We are in the periodic event-loop path, where Return can safely
        # end the interaction. The executor clears the queue before running.
        _vnf_execute_native_action_once()

_register_periodic(_vnf_missing_poller_observation_pump, 0.2, kind="executor")

def _vnf_error_screen_action_pump():
    """Run a queued native action while the exception screen is up.

    Ren'Py shows its exception screen with suppress_overlay=True
    (renpy/display/error.py), so the command-poller overlay timer that
    normally runs queued native actions never fires there: an agent's
    Ignore/Rollback click was queued, reported as applied, and sat
    unexecuted while the game stayed on the error screen (seen for ten
    agents in one test run, then reproduced live).  Periodic callbacks run inside the
    interaction's event loop, where EndInteraction is caught, so the
    action's Return ends the error interaction as a real click would.
    (Interact callbacks run before that loop; raising there is
    swallowed -- the first attempt.)
    """
    if _vnf_error_screen_visible[0] and _vnf_runtime._vnf_native_action_queue is not None:
        _vnf_log("error screen: running queued native action from periodic pump")
        _vnf_execute_native_action_once()

_register_periodic(_vnf_error_screen_action_pump, 0.05, kind="executor")
_register_periodic(_vnf_execute_pre_resolve_steps, 0.05, kind="executor")
_register_periodic(_vnf_periodic_auto_advance, 0)

if not _vnf_is_renpy6:
    # Background command poll thread wakeup (not needed on 6.x —
    # periodic polling handles commands inline).
    _register_periodic(_vnf_periodic_check_pending_command, 0.1)

# Optional runtime tooltip diagnostics.
# Also patch change_focus to log calls.
# -------------------------------------------------------------------------
# 5c. Inventory/Stats Periodic Update
# -------------------------------------------------------------------------

# Delta baselines can contain game-owned objects. They are transport state,
# never save/rollback state, even while the shim is enabled.
_vnf_runtime._vnf_last_inventory = None
_vnf_runtime._vnf_last_stats = None


def _vnf_stats_delta(previous, current):
    """Return changed values and explicit removals between stat maps."""
    changed = {}
    removed = []
    if previous is not None:
        for k, v in current.items():
            if k not in previous or previous.get(k) != v:
                changed[k] = v
        for k in previous:
            if k not in current:
                changed[k] = None
                removed.append(k)
    else:
        changed = dict(current)
    return changed, removed


def _vnf_inventory_delta(previous, current):
    """Return changed and removed occurrences while preserving duplicates."""
    if previous is None:
        return list(current), []
    unmatched = list(previous)
    changed = []
    for item in current:
        try:
            index = unmatched.index(item)
        except ValueError:
            changed.append(item)
        else:
            del unmatched[index]
    return changed, unmatched


def _vnf_publish_inventory_stats(inventory, stats):
    """Advance the shared state baseline and emit each delta once."""

    inventory_changed = inventory is not None and inventory != _vnf_runtime._vnf_last_inventory
    stats_changed = stats is not None and stats != _vnf_runtime._vnf_last_stats

    if inventory_changed:
        baseline = _vnf_runtime._vnf_last_inventory is None
        changed, removed = _vnf_inventory_delta(
            _vnf_runtime._vnf_last_inventory, inventory)
        _vnf_runtime._vnf_last_inventory = inventory
        _vnf_client.push_event(dict(
            type="inventory_update",
            inventory=inventory,
            **({"baseline": True} if baseline else {"changed": changed, "removed": removed})
        ))
        if vnf_player.debug:
            _vnf_log(u"Inventory updated: {}".format(
                [i.get("name", "?") for i in inventory]))

    if stats_changed:
        baseline = _vnf_runtime._vnf_last_stats is None
        _vnf_runtime._vnf_consecutive_unchanged_scrapes = 0
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        previous = _vnf_runtime._vnf_last_stats
        changed, removed = _vnf_stats_delta(previous, stats)
        _vnf_runtime._vnf_last_stats = stats
        _vnf_client.push_event(dict(
            type="stats_update",
            stats=stats,
            _ts=_vnf_time.time(),
            **({"baseline": True} if baseline else {
                "changed": changed, "removed": removed,
                "previous": dict((key, previous[key]) for key in changed if key in previous)})
        ))
        if vnf_player.debug:
            _vnf_log(u"Stats changed: {}".format(changed))


def _vnf_periodic_inventory_update():
    """
    Push inventory/stats updates to bridge when they change.
    Runs from periodic_callbacks during interactions.
    """
    # Don't spam during active menu/input interactions
    if _vnf_request.request_id is not None:
        return

    try:
        inventory, stats = _vnf_capture_inventory_stats()
        _vnf_publish_inventory_stats(inventory, stats)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if vnf_player.debug:
            _vnf_log("Error in periodic inventory update: " + _vnf_text(_vnf_tb_module.format_exc()))

_register_periodic(_vnf_periodic_inventory_update, 2.0)  # Check every 2 seconds

# -------------------------------------------------------------------------
# 5b. Progress Node Monitoring
# -------------------------------------------------------------------------
# Periodically evaluate check-based progress nodes and emit
# progress_change events when new nodes become True.  Label-based
# nodes already emit via _vnf_on_label; this covers check lambdas.

_vnf_progress_emitted = _VNF_NATIVE_SET_TYPE()
# Check nodes whose current value is not known yet: the first successful
# observation establishes their baseline instead of announcing an edge.
_vnf_progress_unknown = _VNF_NATIVE_SET_TYPE()
# Terminal nodes whose ending edge is currently open (reached and not yet
# left or rearmed); a label entry and a check edge of one reach share it.
_vnf_ending_edges_open = _VNF_NATIVE_SET_TYPE()
# Check nodes entered by label whose check has not been seen True yet.
_vnf_progress_label_reach = _VNF_NATIVE_SET_TYPE()

def _vnf_baseline_progress_checks():
    """After a load or rollback: restored progress is a baseline, but no
    game check runs while the store is being restored. Every check node
    becomes unknown; its first successful observation (the first gameplay
    line, or a periodic sample) records its value without an edge. A node
    restored as the current label ending is already reached."""
    _vnf_defer_progress_baseline()
    edges = globals().get("_vnf_ending_edges_open")
    graph = globals().get("_vnf_progress_graph") or {}
    current = globals().get("_vnf_current_progress_node")
    if edges is not None and current in graph and graph[current].get("game_terminal"):
        edges.add(current)

def _vnf_settle_unknown_progress_baseline():
    """At the first gameplay observation after a start or restore, record
    the current value of every unknown check node as its baseline."""
    unknown = globals().get("_vnf_progress_unknown")
    graph = globals().get("_vnf_progress_graph") or {}
    if not unknown:
        return
    for name in list(unknown):
        check_fn = (graph.get(name) or {}).get("check")
        if not check_fn:
            unknown.discard(name)
            continue
        try:
            reached = bool(check_fn())
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            continue  # still unknown; the next successful sample decides
        unknown.discard(name)
        if reached:
            _vnf_progress_emitted.add(name)
            # An open ending edge means "already reached"; that holds only
            # when the restored position is inside this node. A flag that
            # was already true earlier (a route or persistent fact) must
            # not swallow the coming label entry.
            if (graph[name].get("game_terminal")
                    and globals().get("_vnf_current_progress_node") == name):
                _vnf_ending_edges_open.add(name)

def _vnf_defer_progress_baseline():
    """An engine start callback is ambiguous (new run or the automatic
    title restart): every check node's baseline is unknown until observed
    again in gameplay, so a predicate still true is not a new ending."""
    emitted = globals().get("_vnf_progress_emitted")
    unknown = globals().get("_vnf_progress_unknown")
    graph = globals().get("_vnf_progress_graph") or {}
    if emitted is None or unknown is None:
        return
    emitted.clear()
    unknown.clear()
    unknown.update(name for name, node in graph.items() if node.get("check"))
    edges = globals().get("_vnf_ending_edges_open")
    if edges is not None:
        edges.clear()
    label_reach = globals().get("_vnf_progress_label_reach")
    if label_reach is not None:
        label_reach.clear()

def _vnf_periodic_progress_check():
    _vnf_check_progress_nodes()

def _vnf_sample_ending_checks():
    """Sample check-based ending nodes at an observed story line too.

    A final card that sets the ending flag can pass to the title within
    one 5 s interval under skip or auto-advance; the title cleans the
    store before the next periodic sample, and with an adapter's ending
    declaration nothing is inferred either. The card's own lines are the
    last chance to see the flag, so each one samples the ending nodes.
    """
    _vnf_check_progress_nodes(terminal_only=True)

def _vnf_check_progress_nodes(terminal_only=False):
    if not _vnf_progress_graph or _vnf_in_replay():
        return
    if getattr(getattr(renpy, "store", None), "main_menu", False) or _vnf_in_engine_startup():
        # New edges are admitted only in gameplay, not at the title.
        return
    for name, node in _vnf_progress_graph.items():
        check_fn = node.get("check")
        if not check_fn or (terminal_only and not node.get("game_terminal")):
            continue
        try:
            reached = bool(check_fn())
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("progress_graph", check_fn, _vnf_bi_type(exc).__name__)
            continue
        if name in _vnf_progress_unknown:
            # First successful observation: the baseline, not an edge.
            _vnf_progress_unknown.discard(name)
            if reached:
                _vnf_progress_emitted.add(name)
                if node.get("game_terminal") and _vnf_current_progress_node == name:
                    _vnf_ending_edges_open.add(name)
            continue
        label_reach = globals().get("_vnf_progress_label_reach")
        if label_reach is not None and name in label_reach:
            if reached:
                # The label already announced this reach.
                label_reach.discard(name)
                _vnf_progress_emitted.add(name)
            continue  # False before the flag is set: not a rearm
        if not reached:
            # The set models the current true edge, not process-lifetime
            # history. A new game or pre-ending load rearms the node.
            _vnf_progress_emitted.discard(name)
            _vnf_ending_edges_open.discard(name)
            continue
        if name in _vnf_progress_emitted:
            continue
        _vnf_progress_emitted.add(name)
        _ev = {
            "type": "progress_change",
            "from": _vnf_current_progress_node,
            "to": name,
            "label": node.get("label", name),
            "terminal": node.get("terminal", False),
            "game_terminal": node.get("game_terminal", False),
            "timestamp": _vnf_time.time(),
        }
        _vnf_client.push_event(_ev)
        _vnf_publish_adapter_ending(name, via="check")
        _vnf_log(u"Progress: {} reached".format(name))

_register_periodic(_vnf_periodic_progress_check, 5.0)

