# -*- coding: utf-8 -*-
# -------------------------------------------------------------------------
# NVL auto-scroll state  → _vnf_scroll (instance of _VNFScrollState)
# -------------------------------------------------------------------------

def _vnf_find_nvl_viewport_adj():
    """Find the yadjustment of the NVL Viewport widget in the focus list."""
    try:
        for scr, widget in _vnf_choice_viewports():
            if scr is None:
                continue
            name = getattr(scr, "screen_name", None)
            if isinstance(name, tuple) and name:
                name = name[0]
            if name != "nvl":
                continue
            if _vnf_is_viewport(widget):
                adj = getattr(widget, "yadjustment", None)
                if adj is not None and getattr(adj, "range", 0) > 0:
                    return adj
    except Exception:
        pass
    return None

def _vnf_nvl_auto_scroll_tick():
    return _vnf_engine_entry(_vnf_nvl_auto_scroll_tick_checked)

def _vnf_nvl_auto_scroll_tick_checked():
    """Periodic tick for smooth NVL viewport scrolling.

    Called from the scrape timer.  Manages its own state via _vnf_scroll:
    - Detects when NVL viewport has scrollable content
    - Waits nvl_auto_scroll_delay before starting
    - Smoothly increments scroll position
    - Stops when bottom is reached or content changes
    """
    if not getattr(vnf_player, "enabled", True) or not vnf_player.nvl_auto_scroll:
        _vnf_release_choice_scroll()
        _vnf_scroll.reset()
        return

    adj = _vnf_find_nvl_viewport_adj()
    if adj is None:
        # Retire an existing observation's missing owner, so a later
        # highlight retry cannot silently acquire a replacement viewport.
        _vnf_choice_scroll_active(None)
        if (_vnf_request.scroll_claim is not None
                and _vnf_request.scroll_claim.get("suspended_until") is not None):
            return
        _vnf_release_choice_scroll()
        # No scrollable NVL viewport — reset state.
        _vnf_scroll.reset()
        return

    adj_range = getattr(adj, "range", 0)
    if adj_range <= 0:
        _vnf_scroll.reset()
        return

    if _vnf_choice_scroll_active(adj):
        _vnf_rebase_nvl_scroll(adj)
        return
    if (_vnf_request.scroll_claim is not None
            and _vnf_request.scroll_claim.get("suspended_until") is not None):
        return

    _now = _vnf_clock()
    cur_val = _vnf_bi_max(0, _vnf_bi_min(getattr(adj, "value", 0), adj_range))

    # Detect new scroll session (content changed or first time).
    _cur_hash = _vnf_bi_hash((adj_range, getattr(adj, "page", 0)))
    if (_cur_hash != _vnf_scroll.content_hash
            or _vnf_scroll.start_time is None
            or (getattr(_vnf_scroll, "last_value", None) is not None
                and cur_val != _vnf_scroll.last_value)):
        # New geometry or a viewer edit starts from the position actually
        # on screen. Never spend the delay traversing already-read pixels,
        # or catch up to an obsolete target after the viewer scrolls back.
        _vnf_scroll.content_hash = _cur_hash
        _vnf_scroll.start_time = _now
        _vnf_scroll.scroll_range = adj_range
        _vnf_scroll.adj = adj
        _vnf_scroll.done_time = None
        _vnf_scroll.start_value = cur_val
        _vnf_scroll.last_value = cur_val
        return  # start delay from now

    # restart_interaction() may rebuild the viewport and its Adjustment
    # without changing the content geometry. Keep the scroll session, but
    # follow the live object; otherwise the choice-resolution gate below
    # can watch an abandoned Adjustment forever.
    if adj is not _vnf_scroll.adj:
        _vnf_scroll.adj = adj
        if getattr(adj, "value", 0) < adj_range:
            _vnf_scroll.done_time = None

    # Already at bottom — record completion time.
    cur_val = getattr(adj, "value", 0)
    if cur_val >= adj_range:
        if _vnf_scroll.done_time is None:
            _vnf_scroll.done_time = _now
        return

    # Wait for initial delay.
    elapsed = _now - _vnf_scroll.start_time
    if elapsed < vnf_player.nvl_auto_scroll_delay:
        return

    # Calculate scroll speed (pixels per second).
    if vnf_player.nvl_auto_scroll_speed > 0:
        px_per_sec = vnf_player.nvl_auto_scroll_speed
    elif vnf_player.reading_cps > 0:
        # Estimate: viewport page holds ~N characters worth of text.
        # reading_cps chars/sec => page_height / reading_time_per_page
        # Rough heuristic: ~2 chars per vertical pixel of text.
        _page = getattr(adj, "page", 500)
        _chars_per_page = _page * 2.0
        _secs_per_page = _chars_per_page / float(vnf_player.reading_cps)
        px_per_sec = _page / _secs_per_page if _secs_per_page > 0 else 50
    else:
        px_per_sec = 50  # fallback

    # How far we should be by now.
    scroll_elapsed = elapsed - vnf_player.nvl_auto_scroll_delay
    target = _vnf_bi_min(getattr(_vnf_scroll, "start_value", 0.0)
                 + scroll_elapsed * px_per_sec, adj_range)

    if target > cur_val:
        adj.change(target)
        # Native changed callbacks may clamp or modify the result.
        _vnf_scroll.last_value = getattr(adj, "value", target)
        renpy.exports.restart_interaction()

def _vnf_nvl_scroll_in_progress():
    """Return True if NVL auto-scroll is active and hasn't settled.

    Includes a 2s grace period after reaching the bottom so the
    viewer can read the last lines before a choice fires.
    """
    if not getattr(vnf_player, "enabled", True) or not vnf_player.nvl_auto_scroll:
        return False
    if _vnf_scroll.start_time is None:
        return False
    adj = _vnf_scroll.adj
    live_adj = _vnf_find_nvl_viewport_adj()
    if _vnf_choice_scroll_active(live_adj):
        return False
    if (_vnf_request.scroll_claim is not None
            and _vnf_request.scroll_claim.get("suspended_until") is not None):
        return True
    if live_adj is not None and live_adj is not adj:
        _vnf_scroll.adj = live_adj
        adj = live_adj
        if getattr(adj, "value", 0) < getattr(adj, "range", 0):
            _vnf_scroll.done_time = None
    if adj is None:
        return False
    adj_range = getattr(adj, "range", 0)
    if adj_range <= 0:
        return False
    cur_val = getattr(adj, "value", 0)
    if cur_val < adj_range:
        return True
    # Scroll reached bottom — grace period.
    _now = _vnf_clock()
    if _vnf_scroll.done_time is None:
        _vnf_scroll.done_time = _now
    return (_now - _vnf_scroll.done_time) < 2.0

# Physical mouse policy belongs to the first claimant until the last
# claimant releases it. Keep these native objects out of rollback/save.
_vnf_runtime.mouse_event_claims = (
    getattr(_vnf_runtime, "mouse_event_claims", None) or _VNF_NATIVE_DICT_TYPE())

def _vnf_claim_mouse_events(owner, names):
    if not vnf_player.enabled:
        return
    if getattr(_vnf_runtime, "mouse_event_claims", None) is None:
        _vnf_runtime.mouse_event_claims = _VNF_NATIVE_DICT_TYPE()
    try:
        import pygame_sdl2 as pygame
    except Exception:
        return
    for name in names:
        try:
            event = getattr(pygame, name)
            claim = _vnf_runtime.mouse_event_claims.get(event)
            if claim is None:
                claim = _VNF_NATIVE_DICT_TYPE(
                    original=bool(pygame.event.get_blocked(event)),
                    owners=_VNF_NATIVE_DICT_TYPE())
                _vnf_runtime.mouse_event_claims[event] = claim
            claim["owners"][owner] = True
            pygame.event.set_blocked(event)
        except Exception:
            pass

def _vnf_release_mouse_claim(owner, all_owners=False):
    if all_owners or owner == getattr(_vnf_runtime, "choice_outline_owner", None):
        _vnf_runtime.choice_outline_widget = None
        _vnf_runtime.choice_outline_owner = None
    if not getattr(_vnf_runtime, "mouse_event_claims", None):
        return
    try:
        import pygame_sdl2 as pygame
    except Exception:
        return
    for event, claim in list(_vnf_runtime.mouse_event_claims.items()):
        if all_owners:
            claim["owners"].clear()
        else:
            claim["owners"].pop(owner, None)
        if claim["owners"]:
            continue
        try:
            if claim["original"]:
                pygame.event.set_blocked(event)
            else:
                pygame.event.set_allowed(event)
            del _vnf_runtime.mouse_event_claims[event]
        except Exception:
            pass  # Keep the original state so a later cleanup can retry.

def _vnf_block_mouse():
    """Claim click events for the ordinary external interaction owner."""
    _vnf_claim_mouse_events("external_request", ("MOUSEBUTTONDOWN", "MOUSEBUTTONUP"))

def _vnf_unblock_mouse():
    """Release ordinary observation, preserving auto-skip and host policy."""
    _vnf_release_mouse_claim("interaction")

# Re-init retires the previous shim's claims before acquiring new ones.
_vnf_release_mouse_claim(None, all_owners=True)

def _vnf_retry_mouse_cleanup():
    # Cleanup must continue after disable/retirement. None is never an
    # acquiring owner, so this retries only ownerless failed restorations
    # and cannot release an active observation or auto-skip claim.
    _vnf_release_mouse_claim(None)

_vnf_retry_mouse_cleanup = _vnf_observer_hook(_vnf_retry_mouse_cleanup, always=True)
_vnf_register_engine_callback("periodic_callbacks", _vnf_retry_mouse_cleanup)

def _vnf_ensure_choice_visible(focus_entry):
    """
    Post-highlight correction: if the focused widget is clipped at the
    viewport edge, nudge the scroll to make it fully visible.

    Converts the widget's screen-space coordinates to content-space
    using the viewport's screen origin (from the scrollbar Bar) and
    the current scroll offset, then checks against the adjustment's
    visible window [value, value+page].
    """
    try:
        fl = renpy.display.focus.focus_list
        if not fl:
            return

        # Find the scrollbar Bar on the choice/nvl screen to get
        # both the adjustment and the viewport's screen-space origin.
        adj = None
        vp_screen_top = 0
        for f in fl:
            if f.x is None:
                continue
            scr = getattr(f, "screen", None)
            if scr is None:
                continue
            name = getattr(scr, "screen_name", None)
            if isinstance(name, tuple) and name:
                name = name[0]
            if name not in ("choice", "nvl"):
                continue
            if _vnf_bi_type(f.widget).__name__ == "Bar":
                adj = getattr(f.widget, "adjustment", None)
                vp_screen_top = f.y
                vp_screen_h = f.h
                break

        if adj is None:
            return
        adj_range = getattr(adj, "range", 0)
        adj_page = getattr(adj, "page", 0)
        _vp_padding = vp_screen_h - adj_page if vp_screen_h > adj_page else 0
        if adj_range <= 0 or adj_page <= 0:
            return

        # The focus entry's h covers the clickable area but not bottom
        # spacing/padding that's visually part of the choice.  Use the
        # viewport padding plus a fraction of the widget height as margin
        # to account for inter-item spacing and visual overflow.
        margin = _vp_padding + _vnf_bi_max(40, int(focus_entry.h * 0.5))
        cur_val = getattr(adj, "value", 0)

        # Convert widget screen-space y to content-space y.
        widget_content_y = focus_entry.y - vp_screen_top + cur_val
        widget_content_bottom = widget_content_y + focus_entry.h

        # Visible content window: [cur_val, cur_val + adj_page]
        if widget_content_bottom > cur_val + adj_page - margin:
            # Widget bottom is clipped — scroll so it's fully visible.
            new_val = _vnf_bi_min(adj_range, widget_content_bottom - adj_page + margin)
            if new_val - cur_val > 1.0:
                _vnf_change_choice_scroll(adj, new_val)
                _vnf_request.choice_scrolled = True
                if vnf_player.debug:
                    _vnf_log(u"Highlight: Post-scroll down to {:.0f} (content_bottom={:.0f}, page={:.0f})".format(
                        new_val, widget_content_bottom, adj_page))
        elif widget_content_y < cur_val + margin:
            # Widget top is clipped — scroll up.
            new_val = _vnf_bi_max(0, widget_content_y - margin)
            if cur_val - new_val > 1.0:
                _vnf_change_choice_scroll(adj, new_val)
                _vnf_request.choice_scrolled = True
                if vnf_player.debug:
                    _vnf_log(u"Highlight: Post-scroll up to {:.0f} (content_y={:.0f})".format(
                        new_val, widget_content_y))
    except Exception:
        pass

_vnf_runtime.button_outline_displayable = None
_vnf_runtime.choice_outline_widget = None
_vnf_runtime.choice_outline_owner = None

_vnf_runtime.native_hover_widget = None

def _vnf_observation_widget():
    """The widget the current observation pause shows, or None."""
    target = _vnf_runtime._vnf_button_observation_target
    if target is None and getattr(_vnf_runtime, "choice_outline_widget", None) is not None:
        target = (_vnf_runtime.choice_outline_widget,)
    if not vnf_player.enabled or _vnf_client._closed or target is None:
        return None
    return target[0]

def _vnf_capture_style_prefix_methods():
    """The SDK's own set_style_prefix functions, by identity, before game init.

    Only functions defined on classes of renpy.* modules count; a game
    subclass or a later replacement of the method is a different object.
    """
    result = _VNF_NATIVE_DICT_TYPE()
    for name, module in _VNF_NATIVE_LIST_TYPE(_vnf_sys_mod.modules.items()):
        if module is None or not name.startswith("renpy."):
            continue
        try:
            values = _VNF_NATIVE_LIST_TYPE(_vnf_bi_vars(module).values())
        except Exception:
            continue
        for cls in values:
            try:
                if not isinstance(cls, _vnf_bi_type) or cls.__dict__.get("__module__") != name:
                    continue
                method = cls.__dict__.get("set_style_prefix")
                module_name = getattr(method, "__module__", None) or ""
                if method is not None and module_name.startswith("renpy"):
                    result[_vnf_bi_id(method)] = method
            except Exception:
                pass
    return result

_vnf_runtime.style_prefix_methods = _vnf_capture_style_prefix_methods()

def _vnf_capture_key_dispatch_events():
    """The SDK's own event methods of the key-dispatch widgets, by identity, before game init."""
    display = renpy.display
    result = _VNF_NATIVE_DICT_TYPE()
    for module, name in ((getattr(display, "layout", None), "MultiBox"),
                         (getattr(display, "behavior", None), "Keymap"),
                         (getattr(display, "screen", None), "ScreenDisplayable"),
                         (getattr(display, "transform", getattr(display, "motion", None)), "Transform")):
        cls = getattr(module, name, None)
        method = _vnf_bi_vars(cls).get("event") if isinstance(cls, _vnf_bi_type) else None
        if method is not None:
            result[name] = method
    return result

_vnf_runtime.key_dispatch_events = _vnf_capture_key_dispatch_events()

def _vnf_style_prefix_passive(widget):
    """Whether a prefix change on widget runs only SDK code.

    Every node the SDK propagation can reach (Container children, a
    Drag's child, a Model's textures) must dispatch set_style_prefix to a
    captured SDK function through ordinary attribute lookup. Read with
    raw descriptors only, so checking runs no game code either.
    """
    trusted = getattr(_vnf_runtime, "style_prefix_methods", None) or {}
    nodes, seen = [widget], 0
    while nodes:
        node = nodes.pop()
        seen += 1
        if seen > 256:
            return False
        cls = _vnf_bi_type(node)
        method = _vnf_key_class_attr(cls, "set_style_prefix")
        fields = _vnf_binding_instance_dict(node)
        if (fields is None or "set_style_prefix" in fields
                or trusted.get(_vnf_bi_id(method)) is not method
                or _vnf_key_class_attr(cls, "__getattribute__") is not _VNF_NATIVE_OBJECT_TYPE.__getattribute__
                or _vnf_key_class_attr(cls, "__getattr__") is not None):
            return False
        for key in ("child", "children", "textures"):
            value = fields.get(key)
            if value is None:
                continue
            if key == "child":
                nodes.append(value)
                continue
            if _vnf_bi_type(value) not in (_VNF_NATIVE_LIST_TYPE, _vnf_bi_type(())):
                return False  # Only the SDK's plain containers are walked.
            for item in value:
                if key == "textures":
                    texture = _vnf_binding_instance_dict(item)
                    if texture is None:
                        return False
                    item = texture.get("displayable")
                if item is not None:
                    nodes.append(item)
    return True

def _vnf_native_hover_role(widget):
    """A sensitive Button's role ("" or "selected_"), else None.

    Only a Button whose style prefix is its own idle or hover form, and
    whose prefix change runs only SDK code, can be shown hovered; anything
    else (other displayables, insensitive buttons, custom prefixes, game
    overrides) keeps the outline.
    """
    try:
        if widget is None or not isinstance(widget, renpy.display.behavior.Button):
            return None
        if not _vnf_style_prefix_passive(widget):
            return None
        fields = _vnf_binding_instance_dict(widget)
        role = fields.get("role") if "role" in fields else _vnf_key_class_attr(_vnf_bi_type(widget), "role")
        style = fields.get("style")
        if not isinstance(role, basestring) or style is None:
            return None
        if style.prefix in (role + "idle_", role + "hover_"):
            return role
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    return None

def _vnf_sync_native_hover(widget):
    """Show widget in its native hover style; restore the one shown before.

    Style only: set_style_prefix changes no focus and runs no hovered or
    unhovered action, hover sound or tooltip, and widget styles are not
    part of rollback or saves. Called every outline frame, because a new
    interaction's per_interact resets every button to its idle prefix.
    Returns True when the widget is shown hovered.
    """
    previous = getattr(_vnf_runtime, "native_hover_widget", None)
    if previous is not None and previous is not widget:
        _vnf_runtime.native_hover_widget = None
        try:
            role = _vnf_native_hover_role(previous)
            # Ren'Py keeps hover on the control that really has focus.
            if role is not None and renpy.display.focus.get_focused() is not previous:
                previous.set_style_prefix(role + "idle_", True)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass  # A retired widget's style is reset by its next interaction.
    role = _vnf_native_hover_role(widget)
    if role is None:
        return False
    try:
        widget.set_style_prefix(role + "hover_", True)
        _vnf_runtime.native_hover_widget = widget
        return True
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_keep_native_hover_after_restart():
    """Re-show the previewed target hovered once a restart reset it.

    A restarted interaction (e.g. a repeating screen timer) runs every
    button's per_interact, which resets the target to its idle prefix.
    The outline frame re-applies hover, but it renders after the screen
    layer, so one or two frames showed the target unhovered. Called
    after the engine's focus pass, before the first render; only a
    target this preview already shows hovered is touched.
    """
    widget = getattr(_vnf_runtime, "native_hover_widget", None)
    if widget is None or widget is not _vnf_observation_widget():
        return
    try:
        _vnf_sync_native_hover(widget)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass  # The next outline frame applies it as before.

def _vnf_selection_outline_wanted(widget, native_hover):
    mode = getattr(vnf_player, "selection_outline", "fallback")
    if mode in ("always", "off"):
        return mode == "always"
    if not native_hover:
        return True
    # A real hover on another control would make two controls look hovered.
    try:
        focused = renpy.display.focus.get_focused()
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        focused = None
    return focused is not None and focused is not widget

def _vnf_button_outline_geometry():
    """Read only the selected button's current rendered rectangle."""
    try:
        target = _vnf_runtime._vnf_button_observation_target
        if target is None and getattr(_vnf_runtime, "choice_outline_widget", None) is not None:
            target = (_vnf_runtime.choice_outline_widget,)
        if not vnf_player.enabled or _vnf_client._closed or target is None:
            return None
        # Rendering uses the last completed frame's exact widget geometry.
        # The click gate still requires its own fresh authority checks;
        # applying that pre-render freshness guard here starves the outline
        # when native interactions restart faster than the redraw interval.
        for focus in renpy.display.focus.focus_list:
            if focus.widget is not target[0] or focus.x is None:
                continue
            x, y = _vnf_bi_max(0, int(focus.x)), _vnf_bi_max(0, int(focus.y))
            right = _vnf_bi_min(renpy.config.screen_width, int(focus.x + focus.w))
            bottom = _vnf_bi_min(renpy.config.screen_height, int(focus.y + focus.h))
            if right > x and bottom > y:
                return (x, y, right - x, bottom - y)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass  # Transient focus geometry can only hide this visual aid.
    return None

def _vnf_button_outline_frame(st, at):
    """Passive feedback: built-in solids have no text, focus, or actions."""
    frame = renpy.display.layout.Fixed()
    try:
        widget = _vnf_observation_widget()
        native_hover = _vnf_sync_native_hover(widget)
        outline = widget is not None and _vnf_selection_outline_wanted(widget, native_hover)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        outline = True  # The native look is optional; the outline is not.
    rectangle = _vnf_button_outline_geometry() if outline else None
    if rectangle is not None:
        x, y, width, height = rectangle
        horizontal, vertical = _vnf_bi_min(2, height), _vnf_bi_min(2, width)
        for left, top, w, h in (
                (x, y, width, horizontal),
                (x, y + height - horizontal, width, horizontal),
                (x, y, vertical, height),
                (x + width - vertical, y, vertical, height)):
            frame.add(renpy.display.imagelike.Solid(
                "#ffd45aff", xpos=left, ypos=top, xsize=w, ysize=h))
    active = (vnf_player.enabled and not _vnf_client._closed
              and (_vnf_runtime._vnf_button_observation_target is not None
                   or getattr(_vnf_runtime, "choice_outline_widget", None) is not None))
    return frame, 0.05 if active else None

def _vnf_button_outline_overlay():
    if not vnf_player.enabled or _vnf_client._closed:
        return
    if _vnf_runtime.button_outline_displayable is None:
        _vnf_runtime.button_outline_displayable = renpy.display.layout.DynamicDisplayable(
            _vnf_button_outline_frame)
        # ui.add otherwise duplicates DynamicDisplayable. The retained
        # redraw handle must identify the object actually being rendered.
        unique = getattr(_vnf_runtime.button_outline_displayable, "_unique", None)
        if unique is not None:
            unique()
    renpy.ui.add(_vnf_runtime.button_outline_displayable)

# Overlay functions add directly to the transient overlay layer on 6/7/8;
# no show_screen call, screen definition, focus change or input handler.
_vnf_button_outline_overlay = _vnf_observer_hook(_vnf_button_outline_overlay)
_vnf_register_engine_callback("overlay_functions", _vnf_button_outline_overlay)

def _vnf_show_button_outline(displayable, label, screen_name=None):
    """Ordinary click observation must not run hovered/unhovered actions."""
    events = ("MOUSEMOTION",)
    if vnf_player.lock_input_during_observation:
        events += ("MOUSEBUTTONDOWN", "MOUSEBUTTONUP")
    _vnf_claim_mouse_events("interaction", events)
    outline = _vnf_runtime.button_outline_displayable
    if outline is not None:
        renpy.display.render.redraw(outline, 0)
    return _vnf_button_outline_geometry() is not None

def _vnf_apply_visual_highlight(focus_entry, label_text=None, mouse_owner="interaction"):
    """
    Show a focus-list widget (native hover style and/or outline, drawn by
    _vnf_button_outline_frame) without changing focus or running hover code.

    Sets ``_vnf_request.focus_applied`` to True on success.
    If *label_text* is provided, updates ``_vnf_request.choice_len``
    with its stripped length (for delay calculation).

    Returns True if highlight was applied.
    """
    try:
        if label_text is not None:
            _vnf_request.choice_len = len(label_text)

        _vnf_runtime.choice_outline_widget = focus_entry.widget
        _vnf_runtime.choice_outline_owner = mouse_owner
        outline = _vnf_runtime.button_outline_displayable
        if outline is not None:
            renpy.display.render.redraw(outline, 0)

        _mouse_events = ("MOUSEMOTION",)
        if vnf_player.lock_input_during_observation:
            _mouse_events += ("MOUSEBUTTONDOWN", "MOUSEBUTTONUP")
        _vnf_claim_mouse_events(mouse_owner, _mouse_events)

        _vnf_request.focus_applied = True
        return True
    except Exception:
        pass
    return False

def _vnf_highlight_button(displayable, label, screen_name=None):
    """Highlight only the widget execution resolved, never a similar label."""
    try:
        for focus in renpy.display.focus.focus_list:
            if focus.x is not None and focus.widget is displayable:
                return _vnf_apply_visual_highlight(focus, label)
    except Exception:
        pass
    return False

def _vnf_choice_return_value(value):
    """The value a menu returns for an item: one ChoiceReturn unwrapped.

    Ren'Py's display_menu unwraps a ChoiceReturn once and returns any
    other value unchanged. Unwrapping every ``.value`` attribute turned
    Enum members and similar objects into their payloads, so the game
    received the wrong value when the shim resolved the menu.
    """
    # Ren'Py 8 display_menu also unwraps renpy.ui.Choice one level. It
    # does not exist before 8.x; isinstance keeps a game's own class
    # that happens to be called Choice intact.
    for name in ("Choice", "ChoiceReturn"):
        try:
            choice_cls = getattr(renpy.ui, name, None)
            is_choice = isinstance(value, choice_cls)
        except Exception:
            # Any lookup failure (missing on older engines, a rebound
            # non-type, a module that raises) must not break the menu.
            is_choice = (name == "ChoiceReturn"
                         and _vnf_bi_type(value).__name__ == name)
        if is_choice and hasattr(value, "value"):
            return value.value
    return value

def _vnf_highlight_choice(target_idx, mouse_owner="interaction"):
    """Use the executor's row identity for focus; a clipped row may scroll."""
    try:
        menu = _vnf_current_menu_context[0] or _vnf_autoskip.resolve_menu
        if menu is None or not _vnf_menu_is_current(menu):
            return False
        plan = _vnf_plan_choice(menu, target_idx)
        if plan["verdict"] not in ("reachable", "clipped"):
            return False
        widget = plan.get("widget")
        focuses = [entry for entry in renpy.display.focus.focus_list
                   if entry.x is not None]
        focus = _vnf_bi_next((entry for entry in focuses if entry.widget is widget), None)
        if focus is not None:
            return _vnf_apply_visual_highlight(focus, plan.get("label"), mouse_owner)
        choices = [row for row in menu.get("choices", ()) if row.get("index") is not None]
        if _vnf_bi_any(row["index"] == target_idx for row in choices):
            _vnf_prescroll_to_choice(target_idx, len(choices), focuses)
    except Exception:
        pass  # Highlighting never changes the action's execution result.
    return False

def _vnf_observation_ready():
    """
    Check whether the observation delay has elapsed, without executing
    the game's action inside the observer's exception boundary.

    For choices the delay is dynamic, based on the choice text length
    and whether scrolling was involved.
    For input the delay is proportional to text length:
    ``len(text) / typing_speed + post_typing_delay``.
    """
    if not vnf_player.enabled:
        _vnf_release_choice_scroll()
        return
    if _vnf_request.obs_start is None:
        _vnf_release_choice_scroll()
        return
    if _vnf_request.is_input and not _vnf_input_observation_current():
        # A pre-render scrape may still show the parent's request. Leave
        # it untouched until discovery retires it or its owner returns.
        return
    input_delivery = _vnf_request.input_delivery if _vnf_request.is_input else None
    input_request_id = _vnf_request.request_id if input_delivery is not None else None
    input_scope = getattr(_vnf_request, "poll_scope", None)
    if input_delivery is not None and (input_delivery.get("callback_in_flight")
            or input_delivery.get("submit_started") or input_delivery.get("outcome_reported")):
        return
    if input_delivery is not None and _vnf_input_blocked_by_modal():
        return
    if not _vnf_request.is_input and not _vnf_menu_is_current():
        _vnf_report_pending_choice(False,
            "The menu is not current. Nothing was selected; read state again.",
            reason="menu_not_current", refused=True)
        _vnf_suspend_foreign_menu()
        return
    if not _vnf_choice_scroll_guard():
        return
    if not _vnf_request.is_input:
        blocker = _vnf_autoskip_request_blocker()
        if blocker:
            _vnf_fail_pre_resolve(blocker[0], reason=blocker[1], refused=True)
            return

    _scroll_owner = getattr(_vnf_request, "scroll_owner", None)
    _obs_now = _vnf_clock()
    elapsed = _obs_now - _vnf_request.obs_start
    _deadline_reached = bool(
        _vnf_request.obs_deadline is not None
        and _obs_now >= _vnf_request.obs_deadline)

    try:
        # Switching to instant submission cannot bypass a stalled edit's
        # deadline. Let the input path below retire it before any write.
        if _vnf_request.external_mode and not (
                _deadline_reached and input_delivery and input_delivery.get("waiting_for_field")):
            return True

        if _vnf_request.is_input:
            target_text = _vnf_request.obs_target or ""
            typing_speed = _vnf_bi_max(vnf_player.typing_speed, 1.0)
            typing_duration = len(target_text) / typing_speed

            def show_prefix(text):
                # Expire a stalled edit before retrying it, even if the
                # field was re-enabled between ticks. A modal opened by
                # the edit keeps its own hold instead.
                if not (_deadline_reached and input_delivery.get("waiting_for_field")):
                    if _vnf_show_input_text(text):
                        input_delivery.pop("waiting_for_field", None)
                        return True
                    if (_vnf_request.input_delivery is not input_delivery
                            or input_delivery.get("outcome_reported")
                            or _vnf_input_blocked_by_modal()):
                        return False
                    if not _deadline_reached:
                        input_delivery["waiting_for_field"] = True
                        return False
                _vnf_retire_faulted_input(_vnf_partial_input_reason(
                    input_delivery, u"The field was unavailable at the input deadline.") or
                    u"The field was unavailable at the input deadline. Nothing was entered. "
                    u"Read state before answering again.")
                return False

            # Reveal characters one-by-one based on elapsed time.
            chars_to_show = _vnf_bi_min(int(elapsed * typing_speed), len(target_text))
            if not show_prefix(target_text[:chars_to_show]):
                return

            if (_deadline_reached
                    or elapsed >= typing_duration + vnf_player.post_typing_delay):
                # Ensure the full text is shown before submitting.
                if not show_prefix(target_text):
                    return
                return True
        else:
            # If focus wasn't applied on the first attempt (e.g. the
            # focus_list wasn't ready yet), retry once.  After that
            # just wait — no continuous restart_interaction spam.
            if not _vnf_request.focus_applied:
                _vnf_highlight_choice(_vnf_request.obs_target)

            # Correct scrolling after the passive outline's first draw.
            # Engine focus can still belong to an unrelated widget.
            if _vnf_request.focus_applied and not _vnf_request.scroll_correction:
                _vnf_request.scroll_correction = True
                _focused = _vnf_runtime.choice_outline_widget
                if _focused is not None:
                    # Use geometry for the outlined execution target.
                    for _fe in renpy.display.focus.focus_list:
                        if _fe.widget is _focused and _fe.x is not None:
                            _vnf_ensure_choice_visible(_fe)
                            # Observation stays passive: moving the pointer
                            # here would run the game's hover actions.
                            # Re-block mouse so user movement can't
                            # unfocus the highlight before commit.
                            _vnf_claim_mouse_events("interaction", ("MOUSEMOTION",))
                            break

            # Calculate dynamic delay based on scrolling and character count
            if _vnf_request.choice_scrolled:
                speed = vnf_player.choice_delay_speed_scroll
                offset = vnf_player.choice_delay_offset_scroll
            else:
                speed = vnf_player.choice_delay_speed_no_scroll
                offset = vnf_player.choice_delay_offset_no_scroll

            choice_delay = _vnf_request.choice_len * speed + offset

            _nvl_scrolling = _vnf_nvl_scroll_in_progress()
            if _deadline_reached or (
                    elapsed >= choice_delay and not _nvl_scrolling):
                if _deadline_reached and _nvl_scrolling:
                    _vnf_log(
                        "Observation deadline reached while NVL scroll "
                        "was still active; resolving the queued choice.")
                return True
            elif (_obs_now - _vnf_request.obs_last_progress >= 10.0):
                _vnf_request.obs_last_progress = _obs_now
                _vnf_client.push_event(dict(
                    type="observation_progress",
                    command="act",
                    elapsed=elapsed,
                    phase=("nvl_scroll" if _nvl_scrolling
                           else "choice_delay"),
                ))
    except _vnf_EndInteraction:
        if (input_delivery is not None and input_delivery.get("submitted")
                and "entered_text" in input_delivery and input_scope is None
                and _vnf_runtime._vnf_synthetic_input_req == input_request_id):
            _vnf_report_input_delivery(input_request_id, input_delivery, True)
            if _vnf_request.input_delivery is input_delivery:
                _vnf_retire_synthetic_input()
                _vnf_clear_active_request()
        if getattr(_vnf_request, "scroll_owner", None) is _scroll_owner:
            _vnf_release_choice_scroll()
        raise  # MUST propagate — this is how the interaction is resolved
    except _VNF_CONTROL_EXCEPTIONS:
        if getattr(_vnf_request, "scroll_owner", None) is _scroll_owner:
            _vnf_release_choice_scroll()
        raise  # Re-raise all Ren'Py control-flow exceptions
    except Exception as exc:
        if input_delivery is not None:
            private = input_delivery.get("masked") or input_delivery.get("private_callbacks")
            if private and globals().get("_vnf_exception") is not None:
                _vnf_exception.masked_callback = True
            _vnf_report_input_delivery(input_request_id, input_delivery, False,
                reason=None if private else _vnf_text(exc), scope=input_scope)
            raise
        return True

def _vnf_execute_observation():
    # Preparation observes the engine; execution invokes game code. Keep
    # native execution outside both the observer guard and its fallback.
    ready = (_vnf_observation_ready() if _vnf_request.is_input else
             _vnf_engine_entry(_vnf_observation_ready))
    if ready:
        return _vnf_finish_observation()

def _vnf_observation_tick():
    return _vnf_execute_observation()

def _vnf_execute_button_observation():
    """
    Periodic callback for button action observation delay.
    Mirrors ``_vnf_execute_observation`` for screen-button actions:
    highlights the button, waits for a delay, then fires the action.
    """

    if not vnf_player.enabled:
        return
    if _vnf_runtime._vnf_button_observation_start is None:
        _vnf_cancel_button_observation("observation timer unavailable")
        return

    elapsed = _vnf_clock() - _vnf_runtime._vnf_button_observation_start

    _target = _vnf_runtime._vnf_button_observation_target
    try:
        _disp, action_obj, btn_label, btn_screen = _target[:4]
        _navigation_nonce = _target[4] if len(_target) > 4 else None

        # Retry highlight if not applied on first attempt.
        if not _vnf_runtime._vnf_button_observation_focus_applied:
            if _vnf_show_button_outline(_disp, btn_label, btn_screen):
                _vnf_runtime._vnf_button_observation_focus_applied = True

        delay = _vnf_button_observation_delay(btn_label)

        if elapsed >= delay:
            _vnf_unblock_mouse()

            # Clear observation state.
            _vnf_runtime._vnf_button_observation_start = None
            _vnf_runtime._vnf_button_observation_target = None
            _vnf_runtime._vnf_button_observation_focus_applied = False

            _vnf_queue_native_click(action_obj, btn_label, btn_screen,
                navigation_nonce=_navigation_nonce,
                nonce=_target[5] if len(_target) > 5 else None,
                native_locator=_target[6] if len(_target) > 6 else None,
                interaction_owner=_target[7] if len(_target) > 7 else None,
                masked_form=len(_target) > 9 and _target[9],
                **({"records_choice": True} if len(_target) > 8 and _target[8] else {}))

            _obs_click_acts = action_obj if _vnf_is_sequence(action_obj) else [action_obj]
            _obs_click_null = _vnf_bi_all(
                a.__class__.__name__ == "NullAction" or a is None
                for a in _obs_click_acts
            )
            _obs_result_ev = _vnf_receipt(command="act",
                nonce=_target[5] if len(_target) > 5 else None,
                success=True, execution_pending=True,
                label=btn_label,
                screen=btn_screen,
                note="Action queued natively (after highlight).")
            if _obs_click_null:
                _obs_result_ev["no_effect"] = True
            _vnf_client.push_event(_obs_result_ev)

            # Trigger screen re-evaluation so the vnf_command_poller
            # screen sees the new queue value and fires the timer.
            renpy.restart_interaction()

    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        _vnf_unblock_mouse()
        _vnf_runtime._vnf_button_observation_start = None
        _vnf_runtime._vnf_button_observation_target = None
        _vnf_runtime._vnf_button_observation_focus_applied = False
        nonce = _target[5] if _target is not None and len(_target) > 5 else None
        pending = _vnf_runtime._vnf_pending_click
        if pending is not None and pending.get("nonce") == nonce:
            _vnf_cancel_unexecuted_native_actions("button observation failed")
        else:
            # The click was never queued; only the outline was shown.
            _vnf_publish_command_result(nonce, _vnf_receipt(command="act", nonce=nonce,
                execution_pending=False,
                **_vnf_refusal(reason="button_observation_failed", error=_vnf_text(error))),
                _vnf_client.push_event)

def _vnf_complete_pre_resolve_sequence():
    """
    Finish the pre_resolve sequence by feeding back into the
    normal choice observation pipeline.  This highlights the
    target dialogue choice and waits for the standard delay
    before resolving — giving the viewer time to read the text.

    For button-only sequences (no menu choice to resolve), the
    step already fired the action via renpy.run() — just reset.
    """
    if _vnf_preresolve.button_only:
        _vnf_preresolve.reset()
        return
    blocker = _vnf_autoskip_request_blocker()
    if blocker:
        _vnf_fail_pre_resolve(blocker[0], reason=blocker[1], refused=True)
        return

    target = _vnf_preresolve.final_target
    value_map = _vnf_preresolve.final_value_map

    # Consume setup only after all steps succeeded. A failed attempt keeps
    # the menu and its steps available for an explicit retry.
    _vnf_runtime._vnf_choice_pre_resolve_steps.pop(target, None)
    _vnf_preresolve.reset()

    # Re-enter the choice observation pipeline so the target
    # choice gets highlighted with the standard delay.
    _vnf_request.value_map = value_map
    _vnf_begin_observation(target, resume=True)
    _vnf_highlight_choice(target)
    _vnf_log(u"Pre-resolve done, entering choice observation for target {}".format(target))

def _vnf_collect_reachable_buttons():
    snapshot = _vnf_screen_input_snapshot()
    result = []
    for layer, tag, root, screen, sensitive, modal in snapshot[0]:
        if _vnf_screen_root_blocker(root, snapshot) is not None:
            continue
        buttons = []
        _vnf_collect_button_actions(root, buttons, tag)
        for row in buttons:
            locator = _vnf_button_locator(row[0], tag, root, input_snapshot=snapshot)
            if _vnf_button_is_sensitive(row[0], row[1]) and _vnf_locator_reachable(locator, snapshot):
                result.append(row)
    return result

def _vnf_match_step_button(step, found_buttons):
    """Adapters use unique native targets, never the first substring hit."""
    field = step.get("match_action_field")
    value = step.get("match_action_value")
    label = (step.get("label") or u"").lower().strip()
    if field is not None:
        def matches(action, depth=0):
            if depth > 16:
                return False
            if _vnf_is_sequence(action):
                return _vnf_bi_any(matches(child, depth + 1) for child in action)
            if getattr(action, "field", None) == field:
                return value is None or getattr(action, "value", None) == value
            inner = getattr(action, "action", None)
            return inner is not None and matches(inner, depth + 1)
        candidates = [row for row in found_buttons if matches(row[1])]
        return candidates[0] if len(candidates) == 1 else None
    if label:
        exact = [row for row in found_buttons if label == row[2].lower().strip()]
        candidates = exact or [row for row in found_buttons if label in row[2].lower()]
        return candidates[0] if len(candidates) == 1 else None
    return None

def _vnf_fail_pre_resolve(error, reason=None, refused=False):
    """Do not commit a choice whose setup failed; preserve retryable steps.

    ``refused`` callers name a literal refusal reason; the receipt says
    nothing ran unless a setup step was already delivered.
    """
    setup_pending = bool(_vnf_preresolve.steps)
    # A delivered setup click cannot be undone: a later step's failure
    # must not read as a clean refusal that invites a retry.
    choice_setup_ran = bool(
        (getattr(_vnf_request, "choice_attempt", None) or {}).get("setup_applied"))
    setup_ran = choice_setup_ran or (setup_pending and bool(getattr(_vnf_preresolve, "delivered", False)))
    _vnf_preresolve.reset()
    _vnf_request.obs_start = None
    _vnf_request.obs_target = None
    _vnf_request.received_action = None
    _vnf_request.focus_applied = False
    _vnf_request.scroll_correction = False
    _vnf_request.state = _VNFRequestState.POLLING
    _vnf_request.obs_deadline = None
    _vnf_engine_entry(_vnf_release_choice_scroll)
    _vnf_engine_entry(_vnf_unblock_mouse)
    prefix = "Choice setup failed: " if setup_pending else "Choice was not selected: "
    message = prefix + _vnf_text(error)
    details = None
    if setup_ran:
        # A choice attempt's report already says its setup may have run.
        if not choice_setup_ran:
            message = message.rstrip()
            if not message.endswith((".", "!", "?")):
                message += "."
            message += " Earlier setup steps already ran and may have changed the game; read state before retrying."
        details = _VNF_NATIVE_DICT_TYPE(execution_applied=True, outcome_unconfirmed=True,
            mutation_may_have_applied=True, retry_safe=False)
    try:
        _vnf_report_pending_choice(False, message, reason=reason, details=details, refused=refused)
    finally:
        _vnf_request.choice_attempt = _VNF_NATIVE_DICT_TYPE()

def _vnf_execute_pre_resolve_steps():
    execute = _vnf_engine_entry(_vnf_prepare_pre_resolve_steps)
    if execute is not None:
        return execute()

def _vnf_prepare_pre_resolve_steps():
    """
    Periodic callback that executes pre_resolve steps one at a time.
    Each step highlights a button, waits, then fires it.
    After all steps, resolves the menu via ``_vnf_complete_pre_resolve_sequence``.
    """
    if not vnf_player.enabled:
        return
    if getattr(_vnf_preresolve, "in_flight", False):
        return
    if not _vnf_preresolve.steps:
        return
    if not _vnf_preresolve.button_only:
        blocker = _vnf_autoskip_request_blocker()
        if blocker:
            _vnf_fail_pre_resolve(blocker[0], reason=blocker[1], refused=True)
            return

    menu = _vnf_current_menu_context[0]
    if menu is not None and menu.get("setup_error"):
        # not refused: the menu's setup raised partway.
        _vnf_fail_pre_resolve(menu["setup_error"], reason="native_setup_interrupted")
        return
    steps = _vnf_preresolve.steps
    idx = _vnf_preresolve.step_idx

    if (not _vnf_preresolve.button_only and _vnf_preresolve.final_target
            in _vnf_hidden_menu_indices(_vnf_current_menu_context[0])):
        _vnf_fail_pre_resolve("the selected choice is hidden", reason="choice_hidden", refused=True)
        return

    # All steps done — resolve.
    if idx >= len(steps):
        _vnf_complete_pre_resolve_sequence()
        return

    step = steps[idx]
    step_type = step.get("type", "")

    try:
        if step_type == "click_button":
            # First tick for this step: find and highlight button.
            if _vnf_preresolve.step_start is None:
                _vnf_preresolve.step_start = _vnf_clock()
                _vnf_preresolve.step_focus = False
                btn_label = step.get("label", "")
                _vnf_log(u"Pre-resolve step {}: click_button {!r}".format(idx, btn_label))

                # Find button on visible screens.
                found_buttons = _vnf_collect_reachable_buttons()

                target_btn = _vnf_match_step_button(step, found_buttons)

                if target_btn:
                    _disp, _act, _lbl, _scrn = target_btn
                    # Capture the selected binding before hover can change it.
                    step["_action"] = _act
                    step["_displayable"] = _disp
                    step["_screen"] = _scrn
                    step["_native_locator"] = _vnf_button_locator(_disp, _scrn)
                    _vnf_preresolve.step_focus = _vnf_highlight_button(
                        _disp, _lbl, _scrn)
                else:
                    _description = btn_label or u"{}={!r}".format(
                        step.get("match_action_field", "action"), step.get("match_action_value"))
                    _vnf_fail_pre_resolve(u"required button '{}' not found".format(_description),
                                          reason="control_unavailable", refused=True)
                    return

            # Wait for delay.
            elapsed = _vnf_clock() - _vnf_preresolve.step_start
            delay = step.get("delay", vnf_player.pre_resolve_step_delay)

            # Retry highlight if not applied.
            if not _vnf_preresolve.step_focus:
                found_buttons = _vnf_collect_reachable_buttons()
                retry_btn = _vnf_match_step_button(step, found_buttons)
                if retry_btn:
                    _vnf_preresolve.step_focus = _vnf_highlight_button(
                        retry_btn[0], retry_btn[2], retry_btn[3])
                    # Retrying focus is not a new selection. Keep the original
                    # action and binding evidence for execution validation.

            if elapsed >= delay:
                # Missing or failed setup is a refusal, never permission
                # to take a choice with stale game variables.
                action = step.get("_action")
                if action is None:
                    raise ValueError("Required setup button has no action")
                refusal = []
                step_screen_owner = _VNF_NATIVE_LIST_TYPE()
                step_binding = _VNF_NATIVE_LIST_TYPE()
                step_widget = _VNF_NATIVE_LIST_TYPE()
                action = _vnf_live_button_action(action, step.get("_screen"),
                                                 step.get("_native_locator"), refusal=refusal,
                                                 screen_owner=step_screen_owner, binding_assessment=step_binding,
                                                 live_widget=step_widget)
                if action is None:
                    reason = refusal[0] if refusal else "control_unavailable"
                    if not step.get("_binding_counted"):
                        _vnf_count_binding_outcome(reason=reason)
                        step["_binding_counted"] = True
                    # The live check refused it; only a passive outline
                    # was drawn. Earlier delivered steps keep their
                    # may-have-applied evidence in _vnf_fail_pre_resolve.
                    _vnf_fail_pre_resolve(
                        "The required setup action was not executed. Highlighting may have changed the screen. " +
                        ("Re-read state before another action; if this repeats, this control needs binding support."
                         if reason == "binding_unproven" else "Re-read state and choose again."), reason=reason,
                        refused=True)
                    return
                if _vnf_button_event_overridden(step_widget[-1] if step_widget else step.get("_displayable")):
                    # Its own event() may only arm a confirmation, and a
                    # taken click would not prove that the setup happened.
                    _vnf_fail_pre_resolve(
                        "The required setup button handles clicks itself, so it was not clicked and the choice "
                        "was not made. Click that button yourself, read state, then choose again.",
                        reason="control_unavailable", refused=True)
                    return
                _vnf_unblock_mouse()
                _vnf_request.focus_applied = False
                _vnf_request.scroll_correction = False
                if not step.get("_binding_counted"):
                    _vnf_count_binding_outcome(step_binding[-1])
                    step["_binding_counted"] = True
                nonce = getattr(_vnf_request, "action_nonce", None)
                if nonce:
                    prior = (_vnf_request.binding_validation
                             if getattr(_vnf_request, "binding_nonce", None) == nonce else None)
                    _vnf_request.binding_nonce = nonce
                    _vnf_request.binding_validation = ("unverified" if "unverified" in
                        (prior, step_binding[-1]) else "matched")
                if not _vnf_preresolve.button_only:
                    _vnf_request.choice_attempt["setup_applied"] = True
                _vnf_preresolve.delivered = True
                def execute():
                    _vnf_preresolve.in_flight = True
                    try:
                        result = _vnf_run_button_action(action, step_screen_owner[0])
                    except _VNFExternalLinkReturned as returned:
                        owned_setup = _vnf_preresolve.steps is steps
                        if owned_setup:
                            _vnf_preresolve.reset()
                        def url_returned():
                            uncertain = bool(returned.result.get("outcome_unconfirmed") or idx > 0)
                            message = "Setup returned an external URL without opening it; the requested choice was not executed."
                            if uncertain:
                                message += " Earlier setup effects may have run. Do not repeat the setup."
                                if menu is not None:
                                    menu["setup_error"] = message
                            details = _VNF_NATIVE_DICT_TYPE(returned.result)
                            details.update(success=False, error=message,
                                reason="setup_external_link_returned", execution_pending=False,
                                execution_applied=uncertain, outcome_unconfirmed=uncertain,
                                mutation_may_have_applied=uncertain, retry_safe=not uncertain)
                            if nonce:
                                if _vnf_request.action_nonce == nonce:
                                    _vnf_request.action_nonce = None
                                _vnf_publish_command_result(nonce, _vnf_receipt(command="act", nonce=nonce, **details),
                                    _vnf_client.push_event)
                        _vnf_engine_entry(url_returned)
                        if owned_setup:
                            # not refused: the setup control ran.
                            _vnf_engine_entry(_vnf_fail_pre_resolve,
                                "Setup returned an external URL; inspect state before retrying.",
                                reason="setup_external_link_returned")
                        return
                    except BaseException:
                        def interrupted():
                            message = "Native setup was interrupted; earlier effects may have run. Do not repeat the setup."
                            if menu is not None:
                                menu["setup_error"] = message
                            if _vnf_preresolve.steps is steps:
                                _vnf_preresolve.reset()
                            if nonce:
                                if _vnf_request.action_nonce == nonce:
                                    _vnf_request.action_nonce = None
                                _vnf_publish_command_result(nonce, _vnf_receipt(command="act", nonce=nonce,
                                    success=False, error=message, reason="native_setup_interrupted",
                                    execution_pending=False, execution_applied=True,
                                    outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False),
                                    _vnf_client.push_event)
                        _vnf_engine_entry(interrupted)
                        raise
                    def finished():
                        if _vnf_preresolve.steps is not steps:
                            return  # A nested interaction retired this sequence.
                        _vnf_preresolve.in_flight = False
                        if result is not None:
                            # not refused: the setup control ran.
                            _vnf_fail_pre_resolve(
                                "the setup control returned an interaction result; "
                                "remaining steps and the requested choice were not executed. Re-read state.",
                                reason="setup_returned")
                            return
                        _vnf_preresolve.step_idx = idx + 1
                        _vnf_preresolve.step_start = None
                        _vnf_preresolve.step_focus = False
                    _vnf_engine_entry(finished)
                return execute

        elif step_type == "wait":
            if _vnf_preresolve.step_start is None:
                _vnf_preresolve.step_start = _vnf_clock()
                _vnf_log(u"Pre-resolve step {}: wait {}s".format(
                    idx, step.get("duration", vnf_player.pre_resolve_step_delay)))

            elapsed = _vnf_clock() - _vnf_preresolve.step_start
            duration = step.get("duration", vnf_player.pre_resolve_step_delay)
            if elapsed >= duration:
                _vnf_preresolve.step_idx = idx + 1
                _vnf_preresolve.step_start = None
        else:
            raise ValueError("Unknown setup step: " + _vnf_text(step_type))

    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as e:
        _vnf_log(u"Pre-resolve step error: {}".format(_vnf_text(e)))
        # not refused: a step raised mid-sequence; what it did is unknown.
        _vnf_fail_pre_resolve(e, reason="choice_not_selected")

def _vnf_is_generic_game_menu_showing(allow_main_menu=False, require_menu_tag=True):
    """Whether Ren'Py's generic game-menu context owns input."""
    try:
        if getattr(renpy.store, "main_menu", False):
            if not allow_main_menu or renpy.exports.get_screen("main_menu") is not None:
                return False
        if not getattr(renpy.context(), "_menu", False):
            return False
        if (getattr(renpy.store, "main_menu", False) and not require_menu_tag
                and not _vnf_bi_any(_tag == "menu" for _tag, _scr in _vnf_get_showing_screens())):
            # _enter_menu() marks the whole main-menu context (and contexts
            # called from it) as a menu: before_main_menu's ui.interact()
            # is not a game menu unless a menu screen is actually drawn.
            return False
        # A call_screen can run from a label inside the game-menu
        # context. All bundled Ren'Py generations mark that interaction
        # as "screen"; the wrapper's own ui.interact() does not. Preserve
        # the nested caller's return contract instead of treating its
        # transient tag as generic Escape ownership.
        if renpy.exports.current_interact_type() == "screen":
            return False
        # A menu label may run story statements too. Only the wrapper's
        # own interaction can be closed by the untagged-menu fallback.
        if not require_menu_tag and renpy.exports.current_interact_type() != "misc":
            return False
        return not require_menu_tag or _vnf_bi_any(
            _tag == "menu"
            for _tag, _scr in _vnf_get_showing_screens()
        )
    except Exception:
        return False

def _vnf_has_modal_overlay(input_screen=None, strict=False, menu_input=None, require_menu_owner=False):
    """Return a current native modal owner across configured layers."""
    try:
        records, reachable = _vnf_screen_input_snapshot()
        # The native menu's own modal screen dispatches its children before
        # imposing a barrier. Prove the current ChoiceReturn owner by action
        # identity; a screen tag, caption or equal return value is not proof.
        if menu_input is None and input_screen is None:
            menu = _vnf_current_menu_context[0]
            menu_input = menu.get("native_input") if menu else None
        if menu_input is None and input_screen is None:
            menu_input = _vnf_autoskip.resolve_native_input
        if menu_input is not None:
            serial, timeline, context, depth, originals, binding = menu_input
            if (_vnf_runtime._vnf_menu_wrapper_active
                    and serial == _vnf_runtime.active_menu_serial
                    and timeline == _vnf_runtime.timeline_serial
                    and context is renpy.game.context()
                    and depth == len(renpy.game.contexts)):
                owners = set()
                bound_root = (renpy.exports.get_screen(binding["screen"], layer=binding["layer"])
                              if binding is not None else None)
                for layer, tag, root, screen, sensitive, modal in records:
                    scoped, unchanged = [], False
                    if (bound_root is not None and (root is bound_root or screen is bound_root)
                            and binding.get("entered")
                            and screen is not binding.get("previous_screen")):
                        # SDK display_menu constructs raw-value actions in
                        # this renderer's actual scope. Match every native
                        # row to its own entry, then use action identities.
                        scoped = [_vnf_menu_entry_action(screen, binding, ordinal, value)
                                  for ordinal, (label, value) in enumerate(binding.get("rows", binding["items"]))
                                  if label and value is not None]
                        drawn = [item for item in screen.scope.get("items", ()) if item[1] is not None]
                        if (len(scoped) != len(drawn) or _vnf_bi_any(action is None for action in scoped)
                                or len(set(_vnf_bi_id(action) for action in scoped)) != len(scoped)):
                            scoped = []
                        unchanged = bool(scoped) and len(drawn) == len(binding["items"]) and not _vnf_bi_any(
                            _vnf_bi_type(item[1]).__name__ != "ChoiceReturn"
                            or item[1].location != binding["location"] or item[1].label != label
                            or not _vnf_same_return_value(item[1].value, value)
                            for item, (label, value) in _vnf_bi_zip(drawn, binding["items"]))
                    buttons = []
                    _vnf_collect_button_actions(root, buttons, tag)
                    rendered_choice = False
                    for widget, action, label, button_tag in buttons:
                        actions = _vnf_choice_action_parts(action)
                        rendered_choice = rendered_choice or _vnf_bi_any(
                            _vnf_bi_type(a).__name__ == "ChoiceReturn" for a in actions)
                        if _vnf_bi_any(a is original for a in actions for original in tuple(originals) + tuple(scoped)):
                            owners.add(_vnf_bi_id(root))
                    if unchanged and not rendered_choice:
                        # The renderer's own scope holds this menu's exact
                        # item sequence. Screen conditions can hide every
                        # row (a game resetting a selector), leaving no
                        # button to carry the identity; the scope then
                        # proves which screen owns the menu. A rendered
                        # row must still carry the scope's own action.
                        owners.add(_vnf_bi_id(root))
                if owners and owners.issubset(reachable):
                    return None
        if require_menu_owner:
            return "<unproven menu owner>"
        screenless = bool(input_screen is not None and _vnf_request.is_input
            and getattr(_vnf_runtime, "_vnf_synthetic_input_req", None) is None
            and _vnf_request.input_delivery.get("screen") == input_screen
            and _vnf_request.input_delivery.get("screenless"))
        if input_screen is not None and not screenless:
            layer = (_vnf_request.input_delivery.get("screen_layer")
                if _vnf_request.is_input
                and _vnf_request.input_delivery.get("screen") == input_screen else None)
            input_root = (renpy.exports.get_screen(input_screen, layer=layer)
                if layer is not None else renpy.exports.get_screen(input_screen))
            if input_root is None and layer is not None:
                # show__layer may differ from the definition's default;
                # a tag alias also need not be a screen definition name.
                name = (tuple(input_screen) if _vnf_is_sequence(input_screen)
                        else (input_screen,))
                matches = [row[2] for row in records
                    if row[0] == layer
                    and getattr(row[3], "screen_name", None) == name]
                if len(matches) == 1:
                    input_root = matches[0]
            else:
                # get_screen returns the native ScreenDisplayable, while
                # the scene list may contain its outer Transform.
                input_root = _vnf_bi_next((row[2] for row in records
                    if row[2] is input_root or row[3] is input_root), input_root)
            if input_root is None:
                return "<input screen unavailable>"
            return _vnf_screen_root_blocker(input_root, (records, reachable),
                menu_blocks=_vnf_is_generic_game_menu_showing())
        for layer, tag, root, screen, sensitive, modal in _vnf_bi_reversed(records):
            if modal or (tag == "menu" and _vnf_is_generic_game_menu_showing()):
                return tag
    except Exception:
        if strict:
            raise
        return "<native discovery unavailable>"
    return None

def _vnf_called_screen_owner(binding=False):
    """Exact call_screen owner, recorded at entry rather than from z-order."""
    owner = getattr(_vnf_runtime, "called_screen_owner", None)
    if (owner is not None and owner[0] is renpy.game.context()
            and renpy.exports.current_interact_type() == "screen"):
        return owner[1] if binding else owner[1]["screen"]
    return None

def _vnf_has_transient_custom_screen():
    """Return the called-screen owner, using the engine interaction type.

    Transience alone also describes say, bubble, multiple-dialogue and
    fixed CTC screens. Ren'Py 6 screen objects lack that attribute entirely.
    All supported engines report call_screen interactions as "screen".
    """
    try:
        if renpy.exports.current_interact_type() != "screen":
            return None
        owner = _vnf_called_screen_owner()
        if owner is not None:
            return owner
        if _vnf_is_generic_game_menu_showing():
            return None
        screens = _vnf_get_showing_screens()
        # Transience refines the diagnostic name only after ownership is
        # established by the engine. A called map may be a registered overlay.
        for tag, screen in screens:
            if getattr(screen, "transient", False):
                return tag
        for tag, screen in screens:
            if tag not in _vnf_overlay_screens:
                return tag
        return "screen"
    except Exception:
        return None

def _vnf_context_token():
    """Opaque live context generation; a restart in place keeps ownership."""
    context, depth = renpy.game.context(), len(renpy.game.contexts)
    old = getattr(_vnf_runtime, "decision_context", None)
    if old is None or old[0] is not context or old[1] != depth:
        serial = getattr(_vnf_runtime, "decision_context_serial", 0) + 1
        _vnf_runtime.decision_context_serial = serial
        _vnf_runtime.decision_context = (context, depth, serial)
    return "%s:%s" % (_vnf_runtime.timeline_serial, _vnf_runtime.decision_context[2])

def _vnf_menu_is_current(menu=None):
    """Native request ownership, independent of screen rebuild identity."""
    menu = _vnf_current_menu_context[0] if menu is None else menu
    if menu is None:
        return False
    owner = menu.get("native_input") or menu.get("autoskip_owner")
    if not owner:
        return False
    serial, timeline, context, depth = owner[:4]
    return (timeline == _vnf_runtime.timeline_serial
        and serial == _vnf_runtime.active_menu_serial
        and context is renpy.game.context()
        and depth == len(renpy.game.contexts))

def _vnf_suspend_foreign_menu():
    """Withdraw the parent decision while another context owns input."""
    menu = _vnf_current_menu_context[0]
    if menu is None or _vnf_menu_is_current(menu):
        return False
    owner = menu.get("native_input") or menu.get("autoskip_owner")
    if owner is not None and owner[1] == _vnf_runtime.timeline_serial:
        # The record keeps the setup it was published with.
        menu["choice_pre_sets"] = _vnf_runtime._vnf_choice_pre_sets
        menu["choice_pre_resolve_steps"] = _vnf_runtime._vnf_choice_pre_resolve_steps
        outer = _vnf_suspended_menu_state(True, owner[2], owner[0], menu)
        if not _vnf_bi_any(saved[0]["serial"] == owner[0] for saved in _vnf_runtime.suspended_menus):
            _vnf_runtime.suspended_menus.append((outer, owner[1]))
    menu.pop("interacting", None)  # Its next own interaction redraws it.
    _vnf_report_pending_choice(False,
        "The menu is not current. Nothing was selected; read state again.",
        reason="menu_not_current", refused=True)
    _vnf_client.push_event(dict(type="choice_withdrawn", request_id=menu["req_id"],
        reason="menu_not_current", success=False))
    _vnf_clear_active_request()
    _vnf_current_menu_context[0] = None
    _vnf_autoskip.clear_resolve()
    _vnf_deferred_choice[0] = None
    _vnf_pending_vis_check[0] = None
    _vnf_set_interaction_surface(_VNF_NATIVE_LIST_TYPE())
    _vnf_runtime._vnf_last_visible_scrape_hash = None
    return True

def _vnf_title_showing():
    """Rule D: the title is showing = store.main_menu plus a drawn title.

    store.main_menu alone is the main-menu context: before_main_menu and
    any context called from the title set it with no title screen drawn.
    Custom titles may carry only Ren'Py's shared "menu" tag.
    """
    if not getattr(renpy.store, "main_menu", False):
        return False
    return (renpy.exports.get_screen("main_menu") is not None
            or renpy.exports.get_screen("menu") is not None)

def _vnf_interaction_owner():
    """Capture live interaction ownership before any generic continuation.

    Keep overlapping owners: a Show panel can cover a called screen, and
    back may hide that panel without returning from its caller.
    """
    _vnf_suspend_foreign_menu()
    owner = _VNF_NATIVE_DICT_TYPE(
        main_menu=False, game_menu=False, menu_screen=False,
        modal=_vnf_has_modal_overlay(),
        called_screen=_vnf_has_transient_custom_screen(),
        overlay=None, overlay_layer=None, choice_screen=False, input_screen=False,
        error_screen=False, confirmation_screen=False,
        menu=_vnf_current_menu_context[0] is not None,
        held=bool(_vnf_autoskip.pause_reasons),
        request=None)
    if _vnf_request.request_id is not None:
        owner["request"] = "input" if _vnf_request.is_input else "choice"
    try:
        owner["main_menu"] = bool(_vnf_title_showing())
    except Exception:
        pass
    try:
        owner["game_menu"] = _vnf_is_generic_game_menu_showing(
            allow_main_menu=True, require_menu_tag=False)
        for tag, key in (("choice", "choice_screen"),
                         ("input", "input_screen"), ("text_input", "input_screen"),
                         ("_exception", "error_screen"),
                         ("confirm", "confirmation_screen"),
                         # Old-style prompts (6.99, or no confirm screen):
                         # Return() there means "yes" (quit, overwrite).
                         ("yesno_prompt", "confirmation_screen"),
                         ("game_menu", "menu_screen"), ("save", "menu_screen"),
                         ("load", "menu_screen"), ("preferences", "menu_screen")):
            if renpy.exports.get_screen(tag) is not None:
                owner[key] = True
        # Classic and imagemap Yes/No prompts call ui.interact with
        # mouse="gamemenu". They can leave other screens underneath.
        # An anonymous misc interaction alone never proves that Return
        # dismisses a screen. Recompute this veto at execution too.
        if owner["game_menu"]:
            scope = getattr(globals().get("_vnf_runtime"), "rewind_interact_scope", None) or {}
            if (scope.get("legacy_menu") or
                    (not owner["menu_screen"] and not _vnf_get_showing_screens())):
                owner["ambiguous_menu"] = not owner["confirmation_screen"]
                owner["confirmation_screen"] = True
        # Topmost first; back closes the top overlay (taking the last
        # match closed the bottom-most). A modal screen above
        # it blocks it, as for a player. Keep the layer:
        # Hide/get_screen without one use the definition's. The
        # called screen is never an overlay: its caller waits on it,
        # even when it is registered and drawn above a panel.
        for layer, tag, root, screen, sensitive, modal in _vnf_bi_reversed(
                _vnf_screen_input_snapshot()[0]):
            if (tag in _vnf_overlay_screens and tag not in _vnf_passive_overlay_screens
                    and tag != owner["called_screen"]):
                owner["overlay"], owner["overlay_layer"] = tag, layer
                break
            if modal:
                break
    except Exception:
        pass
    return owner

def _vnf_autoskip_request_blocker():
    """A handed-over choice retains strict native ownership/discovery.

    Transform/predicate holds prohibit automatic choice, not explicit act.
    Only native safety/ownership evidence gates the manual request here.
    Returns (message, reason) for a refusal; nothing has run.
    """
    menu = _vnf_current_menu_context[0]
    owner = menu.get("autoskip_owner") if menu else None
    if not owner:
        return None
    try:
        serial, timeline, context, depth = owner
        if (not vnf_player.enabled or serial != _vnf_runtime.active_menu_serial
                or timeline != _vnf_runtime.timeline_serial
                or context is not renpy.game.context()
                or depth != len(renpy.game.contexts)):
            return "The menu no longer owns the current interaction.", "menu_not_current"
        # Validate configured discovery as well as dynamic modal discovery.
        _vnf_get_showing_screens(vnf_player.scrape_visible_list, strict=True)
        modal = _vnf_has_modal_overlay(strict=True)
        if modal:
            return u"Modal screen '{}' is blocking. Dismiss it first.".format(modal), "custom_modal"
        if _vnf_hidden_menu_indices(menu):
            return "The selected choice is hidden.", "choice_hidden"
    except Exception:
        return "Native screen discovery is unavailable; the choice was not executed.", "precheck_failed"
    return None

def _vnf_finish_observation():
    """Contain shim preparation faults, but preserve game-action exceptions."""
    prepared = _vnf_engine_entry(_vnf_checked_observation_preparation)
    key = (getattr(_vnf_request, "request_id", None),
           getattr(_vnf_request, "action_nonce", None),
           getattr(_vnf_request, "obs_start", None))
    if prepared is None:
        prior, count = getattr(_vnf_request, "preparation_failures", (None, 0))
        count = count + 1 if prior == key else 1
        _vnf_request.preparation_failures = (key, count)
        if count == 3 and _vnf_request.is_input:
            _vnf_engine_entry(_vnf_retire_faulted_input)
        elif count == 3:
            # Retire authority before attempting cleanup: the broken data
            # may also make setup restoration fail. Receipt publication
            # must not depend on those same helpers succeeding.
            nonce = _vnf_request.action_nonce
            _vnf_request.action_nonce = None
            _vnf_request.obs_start = _vnf_request.obs_target = None
            _vnf_request.received_action = None
            _vnf_request.state = _VNFRequestState.POLLING
            attempt = getattr(_vnf_request, "choice_attempt", None)
            effects_possible = bool(_vnf_is_mapping(attempt) and (
                attempt.get("setup_applied") or attempt.get("setup")))
            message = "Repeated internal preparation failures; the choice was not executed. Read state before retrying."
            if effects_possible:
                message += " Earlier setup effects may have run; do not repeat the setup."
            _vnf_preresolve.reset()
            # not refused: repeated preparation faults; setup effects may have run.
            _vnf_engine_entry(_vnf_fail_pre_resolve, message,
                              reason="observation_preparation_failed")
            _vnf_request.choice_attempt = _VNF_NATIVE_DICT_TYPE()
            if nonce:
                _vnf_publish_command_result(nonce, _vnf_receipt(command="act", nonce=nonce,
                    success=False, error=message, reason="observation_preparation_failed",
                    execution_pending=False, execution_applied=effects_possible,
                    outcome_unconfirmed=effects_possible,
                    mutation_may_have_applied=effects_possible, retry_safe=not effects_possible),
                    _vnf_client.push_event)
        return
    _vnf_request.preparation_failures = (None, 0)
    execute = prepared[0]
    if execute is not None:
        return execute()

def _vnf_retire_faulted_input(reason=None):
    """Close an accepted input that preparation cannot reach.

    Text the game may already hold (a callback is running or submit
    began) is never reported as unapplied; its native path owns the
    outcome. An attempt fails without its text, and a continuing native
    prompt is offered again, as a stale privacy contract does. When an
    earlier tick already typed part of the text (the field shows it, and
    the game's changed callback may have run), the failure says so: the
    outcome is partial, not a clean non-application.
    """
    delivery = _vnf_request.input_delivery
    if _vnf_bi_any(delivery.get(key) for key in (
            "callback_in_flight", "submit_started", "submitted", "outcome_reported")):
        return
    partial = _vnf_bi_any(delivery.get(key) is not None for key in (
        "callback_ran", "typed", "applied_widget"))
    request_id = _vnf_request.request_id
    synthetic = (_vnf_runtime._vnf_synthetic_input_req is not None
                 and _vnf_runtime._vnf_synthetic_input_req == request_id)
    scope = None if synthetic else getattr(_vnf_request, "poll_scope", None)
    _vnf_request.received_action = None
    _vnf_request.obs_start = _vnf_request.obs_target = None
    _vnf_request.state = _VNFRequestState.POLLING
    _vnf_report_input_delivery(request_id, delivery, False, reason=reason or (
        "Repeated internal preparation failures after the text was at least partly typed: "
        "the field may show it, and the game may have reacted to it. It was not "
        "submitted. Read state before entering it again." if partial else
        "Repeated internal preparation failures; the input was not entered. "
        "Read state before retrying."), scope=scope, masked_safe=bool(reason))
    if scope is not None and getattr(scope, "request_id", None) == request_id:
        _vnf_reoffer_native_input(scope, delivery,
            getattr(scope, "input_default", None) or "")
    elif synthetic:
        _vnf_client.cancel_request_retry(request_id)
        _vnf_retire_synthetic_input()
        _vnf_clear_active_request()
        renpy.exports.restart_interaction()

def _vnf_checked_observation_preparation():
    # Distinguish an ordinary wait (None) from the guard containing a fault.
    return (_vnf_prepare_observation(),)

def _vnf_prepare_observation():
    """Check shim observation state before handing off to game execution."""
    if _vnf_request.is_input and not _vnf_input_observation_current():
        return
    if _vnf_request.is_input and _vnf_bi_any(_vnf_request.input_delivery.get(key)
            for key in ("callback_in_flight", "submit_started", "outcome_reported")):
        return
    if not _vnf_request.is_input and not _vnf_menu_is_current():
        _vnf_report_pending_choice(False,
            "The menu is not current. Nothing was selected; read state again.",
            reason="menu_not_current", refused=True)
        _vnf_suspend_foreign_menu()
        return
    if not _vnf_choice_scroll_guard():
        return

    _choice_nonce = getattr(_vnf_request, "action_nonce", None)
    choice_attempt = None if _vnf_request.is_input else _vnf_request.choice_attempt
    choice_execution = _VNF_NATIVE_DICT_TYPE()
    def report_guarded(callback, *args):
        # Separate frame: Python 2 restores the outer exception when this
        # returns, even if reporting fails. Bare raise keeps game frames.
        try:
            callback(*args)
        except BaseException:
            pass
    def report_choice(success, error=None):
        if choice_execution.get("reported"):
            return
        choice_execution["reported"] = True
        error = _vnf_finish_choice_attempt(choice_attempt,
            success and not choice_execution.get("external_link"), error)
        link_result = _vnf_observed_external_result(choice_execution.get("external_urls"),
            choice_execution.get("external_link"), error)
        if _choice_nonce:
            if _vnf_request.action_nonce == _choice_nonce:
                _vnf_request.action_nonce = None
            receipt = _vnf_receipt(command="act", nonce=_choice_nonce,
                success=success, error=error, execution_pending=False)
            if choice_execution.get("started"):
                receipt.update(execution_applied=True, click_executed=True, retry_safe=False)
                if not success:
                    receipt.update(outcome_unconfirmed=True, mutation_may_have_applied=True,
                                   reason="native_choice_interrupted")
            elif not success:
                receipt["reason"] = "choice_not_selected"  # A failure always names its reason.
            if link_result is not None:
                receipt.update(link_result)
            _vnf_complete_click(choice_execution.get('entry'), receipt)

    if (not _vnf_request.is_input and _vnf_request.obs_target
            in _vnf_hidden_menu_indices(_vnf_current_menu_context[0])):
        _vnf_fail_pre_resolve("the selected choice is hidden", reason="choice_hidden", refused=True)
        return
    # Preflight before any setup mutations, then again when setup returns
    # through this function. Clipping is allowed; a stale draw is awaited.
    if (not _vnf_request.is_input and _vnf_request.value_map
            and _vnf_request.obs_target in _vnf_request.value_map):
        verdict = _vnf_menu_pointer_verdict(_vnf_request.value_map[_vnf_request.obs_target],
                                            index=_vnf_request.obs_target)
        attempt = getattr(_vnf_request, "choice_attempt", None)
        if attempt:
            history = attempt["verdicts"]
            if not history or history[-1] != verdict:
                history.append(verdict)
                del history[:-8]
        if verdict == "reveal":
            try:
                _vnf_reveal_menu_choice(_vnf_plan_choice(
                    _vnf_current_menu_context[0], _vnf_request.obs_target))
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as error:
                _vnf_fail_pre_resolve(error, reason="control_unavailable", refused=True)
            return
        if attempt and attempt.get("reveal_action") is not None and verdict in ("reachable", "clipped"):
            revealed = _vnf_plan_choice(_vnf_current_menu_context[0], _vnf_request.obs_target)
            if (revealed.get("native_action") is not attempt["reveal_action"]
                    or revealed.get("frame") is not attempt["reveal_frame"]
                    or revealed.get("pre_sets") != attempt["reveal_settings"]
                    or _vnf_bi_any(getattr(renpy.store, field, None) != value
                           for field, value in attempt["reveal_settings"])):
                _vnf_fail_pre_resolve("The revealed choice changed before execution.",
                                     reason="control_unavailable", refused=True)
                return
        if verdict == "stale":
            deadline = _vnf_request.obs_deadline
            if deadline is None:
                deadline = _vnf_request.obs_deadline = _vnf_clock() + 30.0
            if _vnf_clock() < deadline:
                return  # Keep the scroll claim until a draw or the deadline.
        if verdict not in ("reachable", "clipped"):
            message = ("Dismiss the covering popup before selecting this choice."
                       if verdict == "covered" else
                       "Native control discovery is unavailable; the choice was not selected."
                       if verdict in ("unavailable", "disabled", "ambiguous") else
                       "The menu did not draw the selected control before the act deadline.")
            if verdict in ("unavailable", "disabled", "ambiguous"):
                try:
                    refusal_plan = _vnf_plan_choice(_vnf_current_menu_context[0], _vnf_request.obs_target)
                    message = refusal_plan["error"] or message
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    pass  # Failed discovery must still finish the refusal.
            _vnf_fail_pre_resolve(message,
                                 reason="control_unavailable", refused=True)
            return
    _vnf_release_choice_scroll()
    _vnf_request.state = _VNFRequestState.RESOLVING
    blocker = None if _vnf_request.is_input else _vnf_autoskip_request_blocker()
    if blocker:
        _vnf_fail_pre_resolve(blocker[0], reason=blocker[1], refused=True)
        return
    # Refuse to resolve if a modal overlay screen is blocking.
    # The overlay must be dismissed before choices
    # can be submitted — otherwise the game enters a bad state.
    if _vnf_request.is_input:
        if _vnf_input_blocked_by_modal():
            return
        modal = None
    else:
        modal = _vnf_has_modal_overlay()
    if modal:
        _vnf_log(u"Blocked choice: modal screen '{}' is active".format(modal))
        _vnf_request.obs_start = None
        _vnf_request.obs_target = None
        _vnf_request.obs_deadline = None
        _vnf_request.obs_last_progress = 0.0
        _vnf_unblock_mouse()
        _vnf_report_pending_choice(False,
            u"Modal screen '{}' is blocking. Dismiss it first.".format(modal),
            reason="custom_modal", refused=True)
        return

    target = _vnf_request.obs_target
    is_input = _vnf_request.is_input
    value_map = _vnf_request.value_map

    # Check for pre_resolve steps before resolving.
    if (not is_input and vnf_player.pre_resolve_enabled
            and _vnf_runtime._vnf_choice_pre_resolve_steps
            and target in _vnf_runtime._vnf_choice_pre_resolve_steps):
        _vnf_preresolve.steps = _VNF_NATIVE_LIST_TYPE([_VNF_NATIVE_DICT_TYPE(step) for step in _vnf_runtime._vnf_choice_pre_resolve_steps[target]])
        _vnf_preresolve.step_idx = 0
        _vnf_preresolve.step_start = None
        _vnf_preresolve.step_focus = False
        _vnf_preresolve.final_target = target
        _vnf_preresolve.final_value_map = value_map

        # Clear observation state but keep mouse blocked.
        _vnf_request.obs_start = None
        _vnf_request.obs_target = None
        _vnf_log(u"Starting pre_resolve sequence ({} steps) for target {}".format(
            len(_vnf_preresolve.steps), target))
        return

    # Park cursor at screen centre BEFORE unblocking mouse events.
    # After resolution the screen redraws and the old button
    # position may land on hover-sensitive elements (e.g.
    # Roadwarden's characterstatus tooltip).  Centre is the
    # safest neutral spot and causes minimal parallax shift.
    try:
        _vnf_move_mouse(
            renpy.config.screen_width // 2,
            renpy.config.screen_height // 2,
        )
    except Exception:
        pass

    _vnf_unblock_mouse()

    # Clear observation state.
    _vnf_request.obs_start = None
    _vnf_request.obs_target = None
    _vnf_request.obs_deadline = None
    _vnf_request.obs_last_progress = 0.0

    _vnf_runtime._vnf_last_shim_action_time = _vnf_clock()
    _vnf_shim_resolved_flag[0] = True
    # Clear synthetic input tracking so the scraper doesn't
    # try to cancel an already-resolved request.
    synthetic_input = is_input and _vnf_runtime._vnf_synthetic_input_req is not None
    input_delivery = _vnf_request.input_delivery
    input_request_id = _vnf_request.request_id
    input_scope = getattr(_vnf_request, "poll_scope", None) if not synthetic_input else None

    def execute(target=target):
        def report_synthetic_input(success, reason=None, screen_open=False, masked_safe=False,
                                   enter_unconfirmed=False):
            if not is_input or (success and not synthetic_input and not screen_open):
                return
            _vnf_report_input_delivery(input_request_id, input_delivery, success,
                value=target, reason=reason, screen_open=screen_open, scope=input_scope,
                masked_safe=masked_safe, enter_unconfirmed=enter_unconfirmed)
            if (synthetic_input and _vnf_request.input_delivery is input_delivery
                    and _vnf_runtime._vnf_synthetic_input_req == input_request_id):
                _vnf_retire_synthetic_input()
                _vnf_clear_active_request()

        def fail_and_reoffer(reason, masked_safe=False):
            # The native renpy.input is still waiting for text. Without a
            # fresh attempt the request was gone while the game blocked.
            report_synthetic_input(False, reason, masked_safe=masked_safe)
            if not synthetic_input and input_scope is not None:
                _vnf_reoffer_native_input(input_scope, input_delivery,
                    getattr(input_scope, "input_default", None) or "")
        try:
            if is_input:
                # A screen's own Input: type the text through the widget, so
                # its ``changed`` callback (e.g. a VariableInputValue) runs,
                # then press Enter the way the engine does. Only a returned
                # value ends the interaction; otherwise the screen stays open
                # for its own confirm control.
                # vnflight's own lookup and text shaping: a fault there is
                # a failed delivery, not the game's error screen.
                # Game callbacks below still propagate.
                try:
                    widget = _vnf_find_input_widget()
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception as helper_error:
                    _vnf_log(u"Input delivery failed inside vnflight: {}".format(_vnf_text(helper_error)))
                    input_delivery["submitted"] = False
                    fail_and_reoffer(u"vnflight could not prepare the input: " + _vnf_text(helper_error))
                    return
                if widget is None:
                    fail_and_reoffer("The screen's editable input field is no longer available")
                    return
                if not _vnf_input_mask_current(widget, input_delivery):
                    return
                if not _vnf_show_input_text(target):
                    if input_delivery.get("outcome_reported"):
                        return  # A binding or privacy change already retired the attempt.
                    partial = _vnf_partial_input_reason(input_delivery, u"Input stopped.")
                    fail_and_reoffer(partial or "Could not type into the screen's input field",
                                     masked_safe=bool(partial))
                    return
                if not _vnf_input_widget_current(widget, input_delivery):
                    if not _vnf_input_binding_owned(widget):
                        _vnf_input_binding_lost(input_delivery)  # Enter is never pressed.
                    return
                target = widget.content
                input_delivery["entered_text"] = target
                # Typing ran the field's changed callback, which may have
                # opened a modal over it. Enter is the same check as before
                # typing: never submit a covered field.
                covering = _vnf_input_covering_modal()
                if covering:
                    input_delivery["submitted"] = False
                    if covering.startswith("<"):
                        # Discovery placeholders ("<input screen unavailable>")
                        # name no screen: never call them a modal.
                        fail_and_reoffer(u"The text was typed, but the field could no longer "
                            u"be confirmed as the active control, so Enter was not pressed "
                            u"and nothing was submitted. Read state, then send the input again.")
                    else:
                        fail_and_reoffer(u"The text was typed, but modal screen '{}' opened over "
                            u"the field and covers it, so Enter was not pressed and nothing "
                            u"was submitted. Dismiss it, then send the input again.".format(covering))
                    return
                # An unchanged default never invoked the edit callback.
                # Scan the form before Enter can expose a sibling's value
                # in a blocked URL, even on a large form skipped while typing.
                if not _vnf_input_mask_current(widget, input_delivery, typing=False):
                    return
                if not _vnf_input_callbacks_current(widget, input_delivery):
                    fail_and_reoffer(u"The field changed during typing. Enter was not pressed. "
                                     u"Read state before answering again.", masked_safe=True)
                    return
                # Game lookups can change the question without rebinding
                # the field. Only count Enter once those lookups are done.
                def begin_submit():
                    if not _vnf_input_mask_current(widget, input_delivery, typing=False):
                        return False
                    if (not _vnf_input_widget_current(widget, input_delivery)
                            or not _vnf_input_callbacks_current(widget, input_delivery)
                            or not getattr(widget, "editable", True)
                            or widget.content != target or _vnf_input_covering_modal()):
                        fail_and_reoffer("The input field changed or was covered before Enter. "
                            "Read state before answering again.", masked_safe=True)
                        return False
                    input_delivery["submit_started"] = True
                    return True

                def submit_field():
                    # SDK Enter ignores a disabled field, including one disabled
                    # by changed above. Otherwise run action, then value.enter,
                    # then bare text only when no changed callback owns the field.
                    if not getattr(widget, "editable", True):
                        entered = None  # SDK Enter ignores a field disabled by changed.
                    elif getattr(widget, "action", None) is not None:
                        action = widget.action
                        if getattr(vnf_player, "external_links", "return") != "open":
                            urls = _vnf_external_action_urls(action)
                            if urls:
                                observed = input_delivery.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE())
                                input_delivery["link_preflight"] = not observed
                                observed.extend(urls)
                                fail_and_reoffer("The text was typed. The Enter action list contained "
                                    "an external link and did not run. Read state before answering again.",
                                    masked_safe=True)
                                return False, None
                        if not begin_submit():
                            return False, None
                        entered = _vnf_input_callback(input_delivery, renpy.display.behavior.run, action)
                    else:
                        value = getattr(widget, "value", None)
                        use_value = bool(value)
                        enter = value.enter if use_value else None
                        has_changed = not use_value and bool(getattr(widget, "changed", None))
                        # Truth tests and descriptors can replace the
                        # destination. Never follow a second lookup.
                        if value is not getattr(widget, "value", None):
                            fail_and_reoffer("The input field changed before Enter. "
                                "Read state before answering again.", masked_safe=True)
                            return False, None
                        if not begin_submit():
                            return False, None
                        if use_value:
                            entered = _vnf_input_callback(input_delivery, enter)
                        elif has_changed:
                            entered = None
                        else:
                            entered = target
                    return True, entered

                # Block reentrant delivery during truth tests and descriptor
                # access, before the actual submit callback starts.
                input_delivery["callback_in_flight"] = True
                try:
                    submitted, entered = _vnf_agent_callback(submit_field,
                        input_delivery.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE()))
                finally:
                    input_delivery["callback_in_flight"] = False
                if not submitted:
                    return
                input_delivery["submitted"] = True
                input_delivery["submitted_value"] = entered
                if not _vnf_input_widget_current(widget, input_delivery):
                    # Enter's own code switched or replaced the field: it
                    # ran, and its result is not confirmed here.
                    report_synthetic_input(False, _vnf_partial_input_reason(
                        input_delivery, u"The input field changed after Enter."),
                        masked_safe=True, enter_unconfirmed=True)
                    # A native Enter callback can rebuild the field and keep
                    # interacting. Only a fresh draw may bind the next answer.
                    if (entered is None and input_scope is not None
                            and _vnf_request.input_delivery is input_delivery
                            and getattr(_vnf_request, "poll_scope", None) is input_scope
                            and _vnf_input_observation_current()
                            and _vnf_find_input_widget() is not widget):
                        _vnf_reoffer_native_input(input_scope, input_delivery, "")
                    return
                if entered is None:
                    if not synthetic_input:
                        report_synthetic_input(True, screen_open=True)
                        # The native invocation stays alive. A later draw
                        # offers a fresh attempt; a retried old GET cannot
                        # mutate its answer or invoke this submit callback.
                        _vnf_reoffer_native_input(input_scope, input_delivery, target)
                        return
                    try:
                        _filled_scr = _vnf_screen_input_owner[0]
                    except Exception:
                        _filled_scr = None
                    _filled_screens = _vnf_filled_input_screen[0]
                    if _filled_screens is None:
                        _filled_screens = _VNF_NATIVE_DICT_TYPE()
                        _vnf_filled_input_screen[0] = _filled_screens
                    _filled_binding = (_vnf_request.input_delivery.get("screen_layer"), _vnf_screen_input_tag[0])
                    _filled_before = _filled_screens.get(_filled_binding)
                    _filled_keys = _VNF_NATIVE_LIST_TYPE()
                    _filled_texts = _VNF_NATIVE_LIST_TYPE()
                    if _filled_before and _filled_before[0] is _filled_scr:
                        _filled_keys = _VNF_NATIVE_LIST_TYPE(_filled_before[1])
                        _filled_texts = _VNF_NATIVE_LIST_TYPE(_filled_before[2])
                    if _vnf_screen_input_key[0] not in _filled_keys:
                        _filled_keys.append(_vnf_screen_input_key[0])
                        _filled_texts.append(target)
                    else:
                        _filled_texts[_filled_keys.index(_vnf_screen_input_key[0])] = target
                    _filled_screens[_filled_binding] = (_filled_scr, _filled_keys, _filled_texts)
                    report_synthetic_input(True, screen_open=True)
                    renpy.exports.restart_interaction()
                else:
                    renpy.exports.end_interaction(entered)
                    report_synthetic_input(True)
            else:
                if value_map and target in value_map and value_map[target] is None:
                    # end_interaction(None) is a no-op in Ren'Py: the menu
                    # would stay open while the act reported success.
                    _vnf_report_pending_choice(False, _vnf_guidance(
                        u"Choice {} has no value the game can return; the menu "
                        u"was left open. <Check state()> and act again.", target),
                        reason="choice_unmapped", refused=True)
                    return
                if value_map and target in value_map:
                    raw_value = value_map[target]
                    # Setup belongs to a validated selection, never to a
                    # refused index or a choice whose return value is None.
                    plan = _vnf_prepare_menu_choice(raw_value, index=target)
                    _vnf_run_menu_choice(raw_value, _choice_nonce, choice_execution, plan=plan)
                else:
                    # Guard: index out of range — fail loudly and leave
                    # the menu open.  Resolving the nearest valid index
                    # (the old behavior) silently committed a choice
                    # the agent never made, and the story can't be
                    # un-advanced.  The request stays active, so the
                    # agent sees the error + anomaly and can act again;
                    # if the menu changed underneath, the scraper's
                    # orphan resync re-issues a fresh choice_request.
                    _valid_keys = _vnf_bi_sorted((value_map or {}).keys())
                    _vnf_log(u"INDEX GUARD: target {} not in value_map {}".format(target, _valid_keys))
                    _vnf_fire_anomaly(dict(
                        kind="menu_index_out_of_range",
                        requested_index=target,
                        valid_indices=_valid_keys,
                        mode="hybrid"))
                    _vnf_report_pending_choice(False, _vnf_guidance(
                        u"Choice index {} is out of range "
                        u"(valid: {}). Menu left open — "
                        u"<check state()> and act again.", target, _valid_keys),
                        reason="choice_unmapped", refused=True)
                    return
            report_choice(True)
        except _VNFExternalLinkReturned as returned:
            if is_input:
                fail_and_reoffer("The text was typed. Enter stopped at a blocked external link. "
                    "Earlier effects may have run. Read state before answering again.", masked_safe=True)
                return
            choice_execution["external_link"] = returned.result
            report_choice(True)
        except _vnf_EndInteraction as exc:
            report_guarded(report_synthetic_input, True)
            report_guarded(report_choice, True)
            raise
        except _VNF_CONTROL_EXCEPTIONS as exc:
            if not _vnf_native_exit_ran(exc):
                _reason = _vnf_native_exit_reason(
                    exc, "Native choice was interrupted before confirmation.")
                report_guarded(report_synthetic_input, False, _reason)
                report_guarded(report_choice, False, _reason)
                raise
            if (is_input and input_delivery.get("submit_started")
                    and _vnf_bi_type(exc).__name__ in ("JumpException", "CallException")):
                # The game's own submit path (an Input action Jump,
                # value.enter, changed) took the text and moved on.
                input_delivery["submitted"] = True
                report_guarded(report_synthetic_input, True)
            else:
                report_guarded(report_synthetic_input, False)
            report_guarded(report_choice, True)
            raise
        except Exception as exc:
            if is_input:
                input_delivery["submitted"] = False
                private = input_delivery.get("masked") or input_delivery.get("private_callbacks")
                if private and globals().get("_vnf_exception") is not None:
                    _vnf_exception.masked_callback = True
                report_guarded(report_synthetic_input, False, None if private else _vnf_text(exc))
                raise
            if choice_execution.get("started"):
                report_guarded(report_choice, False, _vnf_text(exc))
                if choice_execution.get("native_error"):
                    raise
                return  # A post-call validation refusal is not a game exception.
            report_choice(False, _vnf_text(exc))
        except BaseException as exc:
            report_guarded(report_synthetic_input, False)
            applied = choice_execution.get("started") and _vnf_native_exit_ran(exc)
            report_guarded(report_choice, bool(applied), None if applied else
                _vnf_native_exit_reason(exc, "Native choice was interrupted before confirmation."))
            raise
    return execute

_vnf_runtime._vnf_old_max_default = None
_vnf_runtime._vnf_active_choices = None

# Suppress the engine's default-focus selection before it runs. Mouse
# hover and explicit shim highlights still use normal focus handling.
_vnf_original_before_interact = _vnf_save_original("before_interact", renpy.display.focus, "before_interact")

def _vnf_patched_before_interact(roots):
    try:
        return _vnf_suppressing_before_interact(roots)
    finally:
        # After the focus pass, before the restarted screen renders.
        _vnf_keep_native_hover_after_restart()

def _vnf_suppressing_before_interact(roots):
    _vnf_runtime.key_event_frame = None
    if vnf_player.enabled and vnf_player.suppress_default_focus:
        _iface = renpy.display.interface

        # On a fresh interaction, clear lingering focus so the
        # focus-persistence logic (match by full_focus_name) does
        # not carry the previously-clicked button's highlight into
        # the new screen.  This runs before the screen is drawn, so
        # mouse-hover focus will re-apply naturally on the next
        # event-loop tick based on actual cursor position.
        if getattr(_iface, "start_interact", False):
            try:
                renpy.display.focus.set_focused(None, None, None)
            except Exception:
                pass

        if not hasattr(renpy.display.focus, "old_max_default"):
            # 7.4 chooses defaults solely on start_interact; it has no
            # event-sensitive max-default logic. Limit this override to
            # the native focus pass and restore it even on a game error.
            _saved_start = _iface.start_interact
            _iface.start_interact = False
            try:
                return _vnf_original_before_interact(roots)
            finally:
                _iface.start_interact = _saved_start

        # Prevent default-focus by making should_max_default False.
        #
        # Ren'Py 8.5+: input_event_time > mouse_event_time + 0.1
        # Older / Ren'Py 7: last_event is None or type not in MOUSE_TYPES
        #
        # Detect version by checking for input_event_time.
        _has_iet = hasattr(_iface, "input_event_time")
        if _has_iet:
            _saved_met = _iface.mouse_event_time
            _iface.mouse_event_time = _iface.input_event_time
        else:
            _saved_le = getattr(_iface, "last_event", None)
            try:
                import pygame_sdl2 as pygame
                class _FakeMouse(_VNF_NATIVE_OBJECT_TYPE):
                    type = pygame.MOUSEMOTION
                _iface.last_event = _FakeMouse()
            except Exception:
                pass
        try:
            return _vnf_original_before_interact(roots)
        finally:
            if _has_iet:
                _iface.mouse_event_time = _saved_met
            else:
                _iface.last_event = _saved_le
    return _vnf_original_before_interact(roots)

def _vnf_renpy6_before_interact(roots):
    try:
        return _vnf_original_before_interact(roots)
    finally:
        _vnf_keep_native_hover_after_restart()

if not _vnf_is_renpy6:
    renpy.display.focus.before_interact = _vnf_reload_delegate(
        _vnf_patched_before_interact, _vnf_original_before_interact)
else:
    # Ren'Py 6 keeps its own default focus; only the preview is kept.
    renpy.display.focus.before_interact = _vnf_reload_delegate(
        _vnf_renpy6_before_interact, _vnf_original_before_interact)

# Pending command found by the background poll thread, awaiting
# execution in the screen event path.  A one-element list mutated in
# place, NOT a store variable that gets rebound: Ren'Py cleans the
# store between init and _start and on every full restart, reverting
# every store variable changed since init.  A command the thread had
# fetched during the game-load gap silently vanished that way (the
# launch-time default profile on Roadwarden, Sep 7 2026).
_vnf_pending_command_box = _VNF_NATIVE_LIST_TYPE([None])
# The boxed command _vnf_execute_pending_command returned without running.
_vnf_runtime.pending_command_held = None
_vnf_runtime.command_poll_epoch = _VNF_NATIVE_OBJECT_TYPE()

def _vnf_buffer_polled_command(command, epoch, mailbox=None):
    if mailbox is None:
        mailbox = _vnf_pending_command_box
    if mailbox[0] is not None:
        return False
    # Local token captured before blocking I/O, never trusted from wire.
    if _vnf_is_mapping(command):
        command = _VNF_NATIVE_DICT_TYPE(command)
        command["_vnf_poll_epoch"] = epoch
    mailbox[0] = command
    return True

def _vnf_reject_stale_polled_command(command):
    if not _vnf_is_mapping(command) or "_vnf_poll_epoch" not in command:
        return False
    epoch = getattr(_vnf_runtime, "command_poll_epoch", None)
    if epoch is not None and command["_vnf_poll_epoch"] is epoch:
        return False
    nonce = command.get("nonce")
    cached = _vnf_command_result_cache.get(nonce) if nonce is not None else None
    if cached is not None:
        _vnf_client.push_event_sync(dict(cached))
        return True
    # A command this shim still holds under the nonce publishes its own
    # result; it may already have run, so never answer "not applied".
    inflight = _vnf_runtime.native_command_pending
    back = getattr(_vnf_runtime, "_vnf_back_pending", None)
    read = getattr(_vnf_runtime, "resync_read", None)
    if nonce is not None and ((inflight is not None and inflight.get("nonce") == nonce)
            or (back is not None and back.get("nonce") == nonce)
            or (read is not None and nonce in read["nonces"])):
        return True
    fields = dict(command=command.get("name", ""), nonce=nonce, execution_pending=False,
        **_vnf_refusal(reason="timeline_superseded",
            error="Command was fetched before the timeline changed; read state before retrying."))
    if command.get("name") == "back":
        fields.update(instance_id=command.get("instance_id"),
                      reset_generation=command.get("reset_generation"))
    _vnf_publish_command_result(nonce, _vnf_receipt(**fields))
    return True
# Transactional command-result cache. The bridge leases an act until its
# nonce-matched result arrives, so a lost GET/POST or bridge restart may
# deliver the same nonce again. Replaying the result is safe; executing the
# Ren'Py action twice is not.
_vnf_runtime.command_result_cache = getattr(
    _vnf_runtime, "command_result_cache", _VNF_NATIVE_DICT_TYPE())
_vnf_runtime.command_result_order = getattr(
    _vnf_runtime, "command_result_order", _VNF_NATIVE_LIST_TYPE())
_vnf_runtime.command_result_lock = getattr(
    _vnf_runtime, "command_result_lock", _vnf_threading_module.RLock())
_vnf_command_result_cache = _vnf_runtime.command_result_cache
_vnf_command_result_order = _vnf_runtime.command_result_order

class _VNFDeferredCommand(_VNF_NATIVE_OBJECT_TYPE):
    """One nonce owner for an adapter operation completed on later frames."""
    def __init__(self, command, args, expected_duration=45.0, scoped=False):
        self.command = command
        self.nonce = args.get("nonce")
        self.finished = False
        self._scope = None
        self._step = None
        self._effects = False
        self.step_result = None
        if scoped:
            context = renpy.game.context()
            self._scope = _VNF_NATIVE_DICT_TYPE(context=context,
                node=getattr(context, "current", None), token=_vnf_context_token(),
                epoch=_vnf_runtime.command_poll_epoch,
                enabled_token=_vnf_runtime.poll_enabled_token, client=_vnf_client)
        self._send(success=True, execution_pending=True, status="started",
                   expected_duration=_vnf_bi_min(300.0, _vnf_bi_max(0.0, float(expected_duration))))

    def is_current(self):
        scope = self._scope
        if scope is None or self.finished:
            return False
        return (vnf_player.enabled and scope["client"] is _vnf_client
            and not getattr(_vnf_client, "_closed", False)
            and scope["context"] is renpy.game.context()
            and scope["node"] == getattr(scope["context"], "current", None)
            and scope["token"] == _vnf_context_token()
            and scope["epoch"] is _vnf_runtime.command_poll_epoch
            and scope["enabled_token"] is _vnf_runtime.poll_enabled_token)

    def queue_click(self, action, label, screen, native_locator):
        if not self.is_current() or self._step is not None:
            raise ValueError("Adapter click requires a current scoped operation with no pending step.")
        if action is None or native_locator is None:
            raise ValueError("Adapter click requires a native action and its captured locator.")
        _vnf_queue_command_click(self.command, {"nonce": self.nonce},
                                 action, label, screen, native_locator)
        self._step = _vnf_runtime.native_command_pending
        self._step["adapter_completion"] = self
        _vnf_runtime._vnf_pending_click["adapter_completion"] = self
        self.step_result = None

    def _finish_step(self, owner, success, error, fields):
        if self._step is not owner:
            return
        self._step = None
        self._effects = bool(self._effects or fields.get("execution_applied")
                             or fields.get("target_hovered"))
        self.step_result = _VNF_NATIVE_DICT_TYPE(fields, success=success, error=error)

    def _send(self, **fields):
        client = self._scope["client"] if self._scope is not None else _vnf_client
        fields.pop("command", None)
        fields.pop("nonce", None)
        fields["causal_boundary"] = _vnf_command_causal_boundaries.get(self.command, False)
        event = _vnf_receipt(command=self.command, nonce=self.nonce, **fields)
        if client is _vnf_client:
            _vnf_publish_command_result(self.nonce, event)
        else:
            client.push_event_sync(event)  # A retired session's cache is not ours.

    def finish(self, **fields):
        if self.finished:
            return
        if self._scope is not None:
            pending = _vnf_runtime._vnf_pending_click
            activation = ((pending or {}).get("_target_activation")
                          if (pending or {}).get("adapter_completion") is self else None)
            applied = bool(self._effects or
                (self._step is not None and self._step.get("phase") == "executing")
                or (activation is not None and activation.get("hover_owned")))
            fields.setdefault("execution_applied", applied)
            fields.setdefault("retry_safe", not applied)
        self.finished = True
        fields["execution_pending"] = False
        self._send(**fields)

def _vnf_defer_command(command, args, expected_duration=45.0, scoped=False):
    return _VNFDeferredCommand(command, args, expected_duration=expected_duration, scoped=scoped)

def _vnf_remember_command_result(nonce, event):
    if nonce is None or not _vnf_is_mapping(event):
        return
    if event.get("type") != "command_result":
        return
    try:
        with _vnf_runtime.command_result_lock:
            previous = _vnf_command_result_cache.get(nonce)
            # A terminal receipt (a refusal carries no execution_pending)
            # is never replaced by a later pending one for the same nonce.
            if (previous is not None and previous.get("execution_pending") is not True
                    and event.get("execution_pending") is True):
                return
            cached = _VNF_NATIVE_DICT_TYPE(event)
            _vnf_command_result_cache[nonce] = cached
            if nonce in _vnf_command_result_order:
                _vnf_command_result_order.remove(nonce)
            _vnf_command_result_order.append(nonce)
            while len(_vnf_command_result_order) > 64:
                old_nonce = _vnf_command_result_order.pop(0)
                _vnf_command_result_cache.pop(old_nonce, None)
    except Exception:
        pass
# Flag to signal the background command poll thread to stop.
_vnf_command_poll_stop = False
# Worker generation token + thread handle. Rotating the token
# retires any previous worker (bridge reset, Shift+R reload), so
# exactly one poller consumes bridge commands at a time — two
# concurrent pollers can each pop a different queued command and
# silently overwrite one with the other.
_vnf_command_poll_gen = _VNF_NATIVE_LIST_TYPE([None])

def _vnf_command_poll_worker(worker=None):
    """Acquire into one captured mailbox; only engine ticks dispatch it."""
    if worker is None:
        worker = _vnf_new_poll_worker("command")
    shutdown, client = worker["shutdown"], worker["client"]
    generation = _vnf_command_poll_gen
    token = generation[0]
    mailbox = _vnf_pending_command_box
    while (_vnf_poll_worker_current(worker) and not _vnf_command_poll_stop
            and _vnf_command_poll_gen is generation and generation[0] is token):
        epoch = _vnf_runtime.command_poll_epoch
        enabled_token = _vnf_runtime.poll_enabled_token
        if (vnf_player.enabled and epoch is not None and mailbox[0] is None
                and client.slot_id and not client.has_pending_critical_events()):
            try:
                status, data = _vnf_raw_poll_get(worker, "/command")
                if (not _vnf_poll_worker_current(worker)
                        or _vnf_command_poll_gen is not generation
                        or generation[0] is not token
                        or _vnf_pending_command_box is not mailbox):
                    return
                if (not vnf_player.enabled
                        or enabled_token is not _vnf_runtime.poll_enabled_token):
                    continue
                if status in (403, 410):
                    client._retire_slot(status)
                    return
                if status == 200 and data and data.get("command") is not None:
                    # A changed epoch is deliberately retained as an old
                    # stamp: the existing main-thread refusal emits the
                    # nonce receipt. It cannot execute on the new timeline.
                    _vnf_buffer_polled_command(data["command"], epoch, mailbox)
            except Exception:
                if not _vnf_poll_worker_current(worker):
                    return
        _vnf_wait_poll_worker(worker, _vnf_poll_interval("command_poll_interval"))

_vnf_runtime._vnf_command_signal_time = 0.0
# Module-level (NOT store.) so it isn't pickled into the host game's
# save files or reverted by rollback.
_vnf_command_signaled = _VNF_NATIVE_LIST_TYPE([False])

def _vnf_periodic_check_pending_command():
    """
    Periodic callback (~20 times/sec) that checks whether the
    background thread found a command.  If so, it calls
    restart_interaction() to trigger the screen timer that
    executes the command.  Retries every 0.5s if the command
    is still stuck (e.g. during overlay screens).
    """
    if not vnf_player.enabled:
        return
    if (_vnf_pending_command_box[0] is not None
            and _vnf_client is not None
            and not _vnf_client.has_pending_critical_events()):
        _now = _vnf_clock()
        if not _vnf_command_signaled[0] or _now - _vnf_runtime._vnf_command_signal_time > 0.5:
            _vnf_command_signaled[0] = True
            _vnf_runtime._vnf_command_signal_time = _now
            try:
                renpy.exports.restart_interaction()
            except Exception:
                pass



def _vnf_report_pending_choice(success, error=None, reason=None, resolution=None, details=None,
                               refused=False):
    """Settle the accepted choice act still waiting to execute.

    ``refused`` is the deferred form of _vnf_refusal: the caller
    names a literal reason and, unless setup already ran, the receipt says
    no game action executed, so the host reports a refusal, not a failure.
    """
    error = _vnf_finish_choice_attempt(getattr(_vnf_request, "choice_attempt", None), success, error,
                                     resolution=resolution)
    nonce = getattr(_vnf_request, "action_nonce", None)
    if not nonce:
        return False
    _vnf_request.action_nonce = None
    attempt = getattr(_vnf_request, "choice_attempt", None) or {}
    setup_applied = bool(attempt.get("setup_applied"))
    if not success and reason == "control_unavailable" and setup_applied:
        reason = "setup_applied_choice_unreachable"
    receipt = _vnf_receipt(command="act", nonce=nonce,
        success=success, error=error, execution_pending=False)
    if reason is None and not success:
        reason = "choice_not_selected"  # A failure always names its reason.
    if reason is not None:
        receipt["reason"] = reason
        if reason in ("binding_changed", "binding_unproven"):
            receipt["binding_counts"] = _VNF_NATIVE_DICT_TYPE(_vnf_runtime.action_binding_counts)
    setup = attempt.get("setup")
    if (refused and not success and not setup_applied
            and (setup is None or setup.get("restored_cleanly", not setup.get("writes")))):
        receipt["execution_applied"] = False
    if details:
        receipt.update(details)
    _vnf_publish_command_result(nonce, receipt, _vnf_client.push_event)
    return True

def _vnf_report_menu_outcome_for_pending_choice(value_map, rv):
    """A menu returned while an accepted choice act was still pending.

    The receipt was sent with execution_pending=True, so the act is
    settled here from what the menu actually returned: success only when
    it returned the agent's own target, otherwise an honest failure.
    """
    # The target is an index into the request's current map. The
    # hidden-choice filter renumbers choices and re-arms the request with
    # a new map, so the wrapper's original map can name another choice.
    target = _vnf_request.obs_target
    current_map = _vnf_request.value_map
    if target is None:
        target = _vnf_preresolve.final_target
        current_map = _vnf_preresolve.final_value_map or current_map
    if current_map is None:
        current_map = value_map
    matched = ambiguous = False
    try:
        if target is not None and current_map is not None and target in current_map:
            # Distinct choices may return equal values; the value then does
            # not prove which was picked (as _complete_menu).
            equal = [key for key in current_map if _vnf_same_return_value(current_map[key], rv)]
            matched = target in equal and len(equal) == 1
            ambiguous = target in equal and len(equal) > 1
    except Exception:
        matched = ambiguous = False
    if matched:
        _vnf_report_pending_choice(True, resolution="resolved_elsewhere")
    elif ambiguous:
        _vnf_shim_resolved_flag[0] = False
        # not refused: another input resolved the menu.
        _vnf_report_pending_choice(
            False, "The menu was resolved by another input. Several choices return the same value, "
            "so whether the requested choice was the one selected is unknown; check the story.",
            reason="menu_resolved_elsewhere", resolution="resolved_elsewhere")
    else:
        # The shim flag was raised at dispatch; this resolution was not ours.
        _vnf_shim_resolved_flag[0] = False
        # not refused: another input resolved the menu.
        _vnf_report_pending_choice(
            False, "The menu was resolved by another input before the requested choice was selected.",
            reason="menu_resolved_elsewhere", resolution="resolved_elsewhere")

def _vnf_clear_active_request(
        pending_reason="The choice request ended before the choice was selected."):
    """Clear the active polling request."""
    _vnf_release_choice_scroll()
    _vnf_retire_request_poll()
    try:
        # not refused: the request ended before selection, maybe through this act's setup.
        _vnf_report_pending_choice(False, pending_reason, reason="choice_not_selected")
    except Exception as exc:
        _vnf_request.action_nonce = None
        _vnf_log(u"Pending choice report failed: {0}".format(_vnf_text(exc)))
    _vnf_unblock_mouse()

    _vnf_client.cancel_request_retry(_vnf_request.request_id)
    _vnf_release_mouse_claim("external_request")

    if _vnf_runtime._vnf_old_max_default is not None:
        try:
            renpy.display.focus.old_max_default = _vnf_runtime._vnf_old_max_default
        except Exception:
            pass
        _vnf_runtime._vnf_old_max_default = None
        # Re-apply default focus now that the choice is done.
        try:
            renpy.exports.restart_interaction()
        except Exception:
            pass

    _vnf_request.reset()
    _vnf_runtime._vnf_old_max_default = None
    _vnf_runtime._vnf_active_choices = None

    # Clear pre_resolve state.
    _vnf_preresolve.reset()

def _vnf_set_active_choice_request(req_id, value_map, choices=None, external_mode=False, scope=None):
    """Activate polling for a choice request."""
    if req_id is None:
        return False

    if scope is None:
        menu = _vnf_current_menu_context[0]
        if menu is not None and menu.get("req_id") == req_id:
            scope = menu.get("scope")
    if scope is not None and getattr(scope, "publication_refused", False):
        return False
    if (_vnf_request.request_id == req_id and not _vnf_request.is_input
            and _vnf_request_poll_current(_vnf_runtime.request_poll_owner)
            and getattr(_vnf_request, "poll_scope", None) is scope):
        # A repeated activation of the same decision is not a new wait.
        _vnf_request.value_map = value_map
        _vnf_runtime._vnf_active_choices = choices
        _vnf_reconcile_request_input_policy()
        return

    _vnf_release_choice_scroll()
    _vnf_retire_request_poll()

    if _vnf_request.request_id != req_id:
        _vnf_client.cancel_request_retry(_vnf_request.request_id)

    if _vnf_runtime._vnf_old_max_default is None:
        _vnf_runtime._vnf_old_max_default = getattr(renpy.display.focus, "old_max_default", 0)
        # The monkey-patched before_interact handles suppression;
        # just record that we need to restore later.

    if getattr(_vnf_preresolve, "steps", None):
        # Setup steps still running for the replaced act would finish by
        # selecting it under the failure receipt sent here; cancel them
        # as the visibility path does.
        _vnf_fail_pre_resolve("Choice observation was replaced before the choice was selected.",
                              reason="replaced_before_execution", refused=True)
    else:
        _vnf_report_pending_choice(False, "Choice observation was replaced before the choice was selected.",
                                   reason="replaced_before_execution", refused=True)
    _vnf_request.choice_attempt = _VNF_NATIVE_DICT_TYPE()
    _vnf_request.obs_deadline = None

    if (_vnf_request.request_id != req_id or _vnf_request.is_input
            or _vnf_request.poll_scope is not scope):
        _vnf_request.poll_timed_out = False
    _vnf_request.external_mode = external_mode
    _vnf_request.request_id = req_id
    _vnf_request.value_map = value_map
    _vnf_runtime._vnf_active_choices = choices
    _vnf_request.is_input = False
    _vnf_request.received_action = None
    _vnf_request.obs_start = None
    _vnf_request.obs_target = None
    _vnf_request.focus_applied = False
    _vnf_request.scroll_correction = False
    _vnf_request.choice_scrolled = False
    _vnf_request.choice_len = 0
    _vnf_request.poll_scope = scope

    # In external mode, block mouse clicks so the user can't
    # race the bridge to resolve the choice.
    _vnf_release_mouse_claim("external_request")
    if external_mode:
        _vnf_block_mouse()

    _vnf_arm_request_poll()

def _vnf_set_active_input_request(req_id, scope=None):
    """Activate polling for an input request."""
    if req_id is None or (scope is not None and getattr(scope, "publication_refused", False)):
        return False
    # Suspend a parent choice before installing the nested input, otherwise
    # the next menu-ownership tick would clear the new input's poll state.
    _vnf_suspend_foreign_menu()
    if _vnf_request.request_id != req_id:
        _vnf_client.cancel_request_retry(_vnf_request.request_id)
        _vnf_request.input_delivery = _VNF_NATIVE_DICT_TYPE()
    elif (_vnf_request.is_input
            and _vnf_request_poll_current(_vnf_runtime.request_poll_owner)
            and getattr(_vnf_request, "poll_scope", None) is scope):
        # Resync must not restart an already claimed input delivery.
        _vnf_reconcile_request_input_policy()
        return
    _vnf_release_choice_scroll()
    _vnf_retire_request_poll()
    if (_vnf_request.request_id != req_id or not _vnf_request.is_input
            or _vnf_request.poll_scope is not scope):
        _vnf_request.poll_timed_out = False
    _vnf_request.external_mode = not vnf_player.allow_user_override
    _vnf_request.request_id = req_id
    _vnf_request.value_map = None
    _vnf_request.is_input = True
    _vnf_request.received_action = None
    _vnf_request.obs_start = None
    _vnf_request.obs_target = None
    _vnf_request.focus_applied = False
    _vnf_request.scroll_correction = False
    _vnf_request.choice_scrolled = False
    _vnf_request.choice_len = 0
    _vnf_request.poll_scope = scope

    _vnf_arm_request_poll()

