# -*- coding: utf-8 -*-
# -------------------------------------------------------------------------
# 7b. UI Inspect
# -------------------------------------------------------------------------

def _vnf_extract_widget_label(widget):
    """Extract text label from a button/hotspot widget's children."""
    try:
        if getattr(widget, "mask", None) is not None or _vnf_is_displayable(widget, "Input"):
            return None
        ch_list = getattr(widget, "children", [])
        ch_single = getattr(widget, "child", None)
        for src in [ch_list, [ch_single] if ch_single else []]:
            for ch in src:
                if (ch is None or getattr(ch, "mask", None) is not None
                        or _vnf_is_displayable(ch, "Input")):
                    continue
                t = getattr(ch, "text", None)
                if t is None:
                    continue
                try:
                    raw = "".join(_vnf_text(x) for x in t)
                except TypeError:
                    raw = _vnf_text(t) if t else None
                if raw:
                    try:
                        return _vnf_plain_text(raw, allow=set(), tokens=_vnf_rendered_text_tokens(ch))
                    except Exception:
                        return None
    except Exception:
        pass
    return None

def _vnf_mark_focus_snapshot_stale():
    back = _vnf_runtime._vnf_back_pending
    _vnf_capture_invalidate(back)
    # interact_callbacks run before the new frame is rendered. The engine
    # replaces focus_list in take_focuses after drawing, on 6.x through 8.x.
    # Keep the actual engine object on sys, outside rollback-managed store.
    _vnf_sys_mod._vnf_focus_snapshot_before_interact = getattr(
        renpy.display.focus, "focus_list", None)

def _vnf_focus_snapshot_is_current():
    current = getattr(renpy.display.focus, "focus_list", None)
    return (current is not None and current is not getattr(
        _vnf_sys_mod, "_vnf_focus_snapshot_before_interact", None))

# Invalidate before any scraper/command callback, including on interaction
# restarts. Replace our own callback on Shift+R rather than stacking copies.
_vnf_mark_focus_snapshot_stale = _vnf_observer_hook(_vnf_mark_focus_snapshot_stale)
renpy.config.interact_callbacks[:] = [
    _vnf_cb for _vnf_cb in renpy.config.interact_callbacks
    if getattr(_vnf_cb, "__name__", "") != "_vnf_mark_focus_snapshot_stale"
]
_vnf_register_engine_callback("interact_callbacks", _vnf_mark_focus_snapshot_stale, first=True)
_vnf_mark_focus_snapshot_stale()

def _vnf_get_focus_screen_name(f):
    """Extract screen tag name from a focus list entry."""
    scr = getattr(f, "screen", None)
    if scr is None:
        return None
    name = getattr(scr, "screen_name", None)
    if isinstance(name, tuple) and name:
        return name[0]
    if isinstance(name, str):
        return name
    return _vnf_text(name) if name else None

def _vnf_collect_inspect_data():
    """
    Collect a detailed snapshot of the current UI state:
    active screens, focus list with bounding boxes, viewport
    scroll state, mouse position, and scraped buttons.
    """
    result = {}
    result["adapter_api_failures"] = list(
        (getattr(_vnf_runtime, "adapter_api_failures", None) or {}).values())
    result["adapter_hook_failures"] = list(
        (getattr(_vnf_runtime, "adapter_hook_failures", None) or {}).values())
    result["observer_failures"] = [
        dict(name=entry.get("name"), count=entry.get("count"), last_error=entry.get("last_error"))
        for entry in (getattr(_vnf_runtime, "observer_failures", None) or {}).values()
        if _vnf_is_mapping(entry)]

    # Screen geometry.
    sw = getattr(renpy.config, "screen_width", 0)
    sh = getattr(renpy.config, "screen_height", 0)
    result["screen_width"] = sw
    result["screen_height"] = sh

    # Active screens.
    screens_info = []
    showing = []
    try:
        showing = _vnf_get_showing_screens(None)
        for tag, scr in showing:
            if tag.startswith("vnf_"):
                continue
            info = {
                "tag": tag,
                "modal": bool(getattr(scr, "modal", False)),
                "transient": bool(getattr(scr, "transient", False)),
            }
            # zorder: Ren'Py 8 stores it on the SceneList entry,
            # try the displayable first, fall back to 0.
            zo = getattr(scr, "zorder", None)
            if zo is None:
                zo = 0
            info["zorder"] = zo
            screens_info.append(info)
    except Exception:
        pass
    result["screens"] = screens_info

    # Focus list.
    focus_items = []
    viewports = []
    seen_viewports = set()
    try:
        fl = renpy.display.focus.focus_list
        private = _vnf_masked_form([scr for tag, scr in showing] +
            [getattr(f, "screen", None) for f in fl] + [f.widget for f in fl])
        current_focused = renpy.display.focus.get_focused()
        for f in fl:
            if f.x is None:
                continue
            scr_name = _vnf_get_focus_screen_name(f)
            widget_type = _vnf_bi_type(f.widget).__name__
            action = getattr(f.widget, "action", None)
            if action is None:
                action = getattr(f.widget, "clicked", None)

            # Scrollbar → viewport info.
            if widget_type == "Bar":
                adj = getattr(f.widget, "adjustment", None)
                if adj is not None and scr_name and scr_name not in seen_viewports:
                    seen_viewports.add(scr_name)
                    v_range = getattr(adj, "range", 0)
                    v_page = getattr(adj, "page", 0)
                    v_value = getattr(adj, "value", 0)
                    pct = 0.0
                    if v_range > 0:
                        pct = _vnf_bi_round(v_value / float(v_range) * 100.0, 1)
                    viewports.append({
                        "screen": scr_name,
                        "scroll_value": _vnf_bi_round(v_value, 1),
                        "scroll_range": _vnf_bi_round(v_range, 1),
                        "scroll_page": _vnf_bi_round(v_page, 1),
                        "scroll_percent": pct,
                    })
                continue  # Don't list scrollbars as clickable.

            # Determine action type name.
            if action is not None:
                if _vnf_is_sequence(action):
                    action_names = [_vnf_bi_type(a).__name__ for a in action]
                else:
                    action_names = [_vnf_bi_type(action).__name__]
            else:
                action_names = []
            action_type = ", ".join(action_names) if action_names else "None"

            label = _vnf_extract_widget_label(f.widget) or ""
            is_focused = (f.widget is current_focused)

            item = {
                "screen": scr_name or "",
                "widget_type": widget_type,
                "action_type": action_type,
                "label": label,
                "x": int(f.x), "y": int(f.y),
                "w": int(f.w), "h": int(f.h),
            }
            if is_focused:
                item["is_focused"] = True

            if action is not None:
                item["action_strs"] = _vnf_action_descriptions(action, private)

            # Image path for ImageButtons.
            if "ImageButton" in widget_type:
                for _img_attr in ("idle_image", "idle",
                                  "idle_child", "child"):
                    _img = getattr(f.widget, _img_attr, None)
                    if _img is not None:
                        # Walk through wrappers to find a filename.
                        _fname = getattr(_img, "filename", None)
                        if _fname is None:
                            _inner = getattr(_img, "child", None)
                            if _inner is not None:
                                _fname = getattr(_inner, "filename", None)
                        if _fname is None and not private:
                            _fname = _vnf_text(_img)
                        if _fname is not None:
                            item["image"] = _fname
                        break

            focus_items.append(item)
    except Exception:
        pass
    result["focus_list"] = focus_items
    result["viewports"] = viewports

    # Mouse state.
    mouse = {}
    try:
        mx, my = renpy.display.draw.get_mouse_pos()
        mouse["x"] = int(mx)
        mouse["y"] = int(my)
    except Exception:
        pass
    try:
        focused = renpy.display.focus.get_focused()
        if focused is not None:
            mouse["focused_label"] = _vnf_extract_widget_label(focused) or ""
            # Find screen of focused widget.
            for f in renpy.display.focus.focus_list:
                if f.widget is focused:
                    mouse["focused_screen"] = _vnf_get_focus_screen_name(f) or ""
                    break
    except Exception:
        pass
    result["mouse"] = mouse

    # Scraped buttons (for cross-reference).
    scraped = {"buttons": [], "screens": []}
    try:
        input_snapshot = _vnf_screen_input_snapshot()
        showing = _vnf_get_showing_screens(vnf_player.scrape_visible_list,
            input_snapshot=input_snapshot)
        per_screen, _complete = _vnf_walk_action_screens(showing, input_snapshot, locate=True)
        per_screen = _vnf_apply_screen_transforms(per_screen)
        _insp_modal_screens = [
            sd["_tag"] for sd in per_screen if sd.get("modal")]
        for scr_data in per_screen:
            scraped["screens"].append(scr_data["_tag"])
        buttons = [button for sd in per_screen for button in sd["buttons"]]
        # Apply action transforms (includes modal filter) so the
        # scraped list matches what the normal pipeline produces.
        if _vnf_action_transforms and buttons:
            actions, context = _vnf_build_action_list([], buttons, _insp_modal_screens)
            buttons = [a for a in _vnf_apply_action_transforms(actions, context)
                       if a["source"] == "button"]
        # Never include native locators, even without transforms or if
        # one of the transforms failed.
        scraped["buttons"] = [
            dict(label=a["label"], actions=a["actions"],
                 action_strs=a.get("action_strs", []),
                 screen=a.get("screen", ""),
                 is_selected=a.get("is_selected", False))
            for a in buttons]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    result["scraped"] = scraped

    _mod_cmds = _vnf_mod_command_names()
    if _mod_cmds:
        result["custom_commands"] = _mod_cmds

    return result

# -------------------------------------------------------------------------
# 7c. Visible Screen Scraping
# -------------------------------------------------------------------------
#
# Screens shown via `use` inside another screen (e.g. a random-quote
# frame inside `navigation` included by `main_menu`) are never called
# through `call_screen`, so the wrapper in section 4b never fires.
#
# This interact callback scrapes the displayable trees of currently
# visible screens and pushes a `screen_content` event whenever the
# content changes.  The LLM gets full awareness of what is on screen
# even for custom embedded UI elements.
# -------------------------------------------------------------------------

def _vnf_get_showing_screens(explicit_list=None, strict=False, input_snapshot=None):
    """Discover native screens across configured layers in input order.

    Explicit names and scrape exclusions limit observation only. The shared
    input snapshot always includes all screens when determining modal cuts.
    """
    try:
        records, reachable = (input_snapshot if input_snapshot is not None
                              else _vnf_screen_input_snapshot())
        wanted = None
        if explicit_list is not None:
            wanted = set()
            for name in explicit_list:
                scr = renpy.exports.get_screen(name)
                if scr is not None:
                    wanted.add(_vnf_bi_id(scr))
        return [(tag, root) for layer, tag, root, screen, sensitive, modal
                in _vnf_bi_reversed(records)
                if (wanted is None or _vnf_bi_id(root) in wanted or _vnf_bi_id(screen) in wanted)
                and (wanted is not None or tag not in _VNF_VISIBLE_SCRAPE_SKIP)]
    except Exception:
        if strict:
            raise
        if vnf_player.debug:
            _vnf_tb_module.print_exc()
        return []

_vnf_runtime._vnf_last_scrape_time = None
_vnf_runtime._vnf_consecutive_unchanged_scrapes = 0
_vnf_runtime._vnf_orphan_resync_last = None
# Set after resync fires; makes the next scraper tick skip the
# orphan check so Menu.execute for the incoming menu has a cycle
# to finalize before we re-evaluate. Cleared at the top of each
# scrape run.
_vnf_runtime._vnf_orphan_skip_next = False

def _vnf_signature_value(value):
    """Return a deterministic, JSON-ish value for change detection."""
    try:
        if _vnf_is_mapping(value):
            return tuple(_vnf_bi_sorted(
                (_vnf_text(k), _vnf_signature_value(v))
                for k, v in value.items()
            ))
        if _vnf_is_sequence(value):
            return tuple(_vnf_signature_value(v) for v in value)
    except Exception:
        pass
    return repr(value)

def _vnf_normalize_focus_label(label):
    """Compare display labels, never interpret them again as raw markup.

    Menu intake and widget extraction already converted tags and escapes.
    Literal braces/brackets in that output are part of the selected label.
    """
    label = label or u""
    try:
        if isinstance(label, bytes) and not isinstance(label, _vnf_bi_type(u"")):
            label = label.decode("utf-8", "replace")
        elif not isinstance(label, _vnf_bi_type(u"")):
            label = u"{}".format(label)
    except Exception:
        label = u"{}".format(label)
    label = label.strip()
    label = u" ".join(label.split())
    while label and label[0] in u"\u2022\u2023\u25e6\u2043":
        label = label[1:].strip()
    return label

def _vnf_menu_rendered_buttons(all_data, menu):
    """Only the active menu renderer supplies story-choice evidence.

    ADV choice is intentionally absent from public screen scraping. Read
    its widgets here without publishing its caption/controls a second time.
    NVL/custom menu renderers already occur in the ordinary scrape.
    """
    buttons = list(all_data.get("buttons", []))
    if not _vnf_bi_any(b.get("screen") == "choice" for b in buttons):
        try:
            screen = renpy.exports.get_screen("choice")
            if screen is not None:
                data = {"texts": [], "choices": [], "value_map": {}, "buttons": []}
                _vnf_walk_screen(screen, data)
                for button in data["buttons"]:
                    button["screen"] = "choice"
                buttons.extend(data["buttons"])
        except Exception:
            pass
    values = list(menu.get("value_map", {}).values())
    screens = set()
    for button in buttons:
        action = button.get("_action_obj")
        actions = _vnf_choice_action_parts(action)
        for action in actions:
            if (_vnf_bi_type(action).__name__ == "ChoiceReturn"
                    and getattr(action, "value", None) is not None
                    and _vnf_bi_any(_vnf_same_return_value(action.value, value) for value in values)):
                screens.add(button.get("screen", ""))
    # With no proven renderer, keep canonical disabled rows. An unrelated
    # HUD (including Return buttons) cannot establish that they disappeared.
    return [b for b in buttons if b.get("screen", "") in screens]

def _vnf_actable_scraped_choice_labels(buttons, fallback_choices=None):
    """Return rendered labels that may enter the enabled-choice merge.

    Disabled ChoiceReturn widgets are presence evidence for canonical
    disabled rows, never candidates for a new enabled row.
    """
    labels = [
        b.get("label", "") for b in (buttons or [])
        if ("ChoiceReturn" in b.get("actions", [])
            and not b.get("is_disabled"))
    ]
    return labels

def _vnf_unwrap_choice_value(value):
    """Unwrap to the depth the value map stores (see the helper)."""
    return _vnf_choice_return_value(value)

def _vnf_disabled_choice_is_rendered(choice, disabled_buttons):
    """Match a canonical disabled choice to its rendered widget.

    Labels cover ordinary and whitespace-only transforms. The private
    return value covers transforms that restyle or remove part of the
    caption, without letting that rendered label enter the enabled merge.
    """
    choice_key = _vnf_normalize_focus_label(choice.get("label", ""))
    has_value = ("_choice_value" in choice
                 and choice.get("_choice_value") is not None)
    choice_value = choice.get("_choice_value")
    for button in disabled_buttons or []:
        button_key = _vnf_normalize_focus_label(button.get("label", ""))
        if choice_key and choice_key == button_key:
            return True
        if not has_value:
            continue
        action_obj = button.get("_action_obj")
        actions = _vnf_choice_action_parts(action_obj)
        for action in actions:
            if (action is None
                    or _vnf_bi_type(action).__name__ != "ChoiceReturn"
                    or not hasattr(action, "value")):
                continue
            try:
                if _vnf_same_return_value(choice_value, _vnf_unwrap_choice_value(action)):
                    return True
            except Exception:
                pass
    return False


def _vnf_tag_autoskip_interaction(interactions, modal_screens):
    """Annotate only the rendered native action owned by this resolver.

    Do not run predicates/transforms to format a hint. Entry/ticks own that
    decision; this projection also respects the current scrape's blockers.
    """
    state = _vnf_autoskip
    try:
        if (not vnf_player.enabled or state.resolve_value is None
                or state.resolve_owner != _vnf_runtime.active_menu_serial
                or state.resolve_timeline != _vnf_runtime.timeline_serial
                or state.resolve_context is not renpy.game.context()
                or state.resolve_depth != len(renpy.game.contexts)):
            return False
        matches = []
        for row in interactions:
            if row.get("type") != "choice" or row.get("disabled") or row.get("caption"):
                continue
            ref = _vnf_runtime._vnf_interaction_raw_refs.get(row.get("id"))
            if not ref:
                continue
            action = ref[1]
            actions = _vnf_choice_action_parts(action)
            for action in actions:
                if _vnf_bi_type(action).__name__ != "ChoiceReturn":
                    continue
                exact = _vnf_bi_any(action is original for original in (state.resolve_actions or []))
                # Some legacy display_menu callers supply raw values;
                # the stock renderer constructs its action afterwards.
                located = (not state.resolve_actions and state.resolve_location is not None
                    and row.get("screen") in ("choice", "nvl", "nvl_choice", "_focus_list")
                    and getattr(action, "location", None) == state.resolve_location
                    and getattr(action, "value", None) == state.resolve_value
                    and _vnf_bi_any(getattr(action, "label", None) == c.get("_native_choice_label", c.get("label"))
                            for c in (state.resolve_choices or []) if not c.get("caption")))
                if exact or located:
                    matches.append(row)
                    break
        if len(matches) != 1:
            return False
        ready = bool(state.ready and not state.pause_reasons
                     and getattr(_vnf_runtime, "rewind_hold", None) is None
                     and not _vnf_has_modal_overlay(
                         strict=True, menu_input=state.resolve_native_input))
        matches[0]["_auto_advancing"] = ready
        return ready
    except Exception:
        return False

def _vnf_story_choice_coverage(modal_screens, overlay_active):
    """One ownership fact for both packets produced by a scrape."""
    if overlay_active:
        return True
    if not modal_screens:
        return False
    try:
        # A menu's own modal renderer does not cover that menu.
        return bool(_vnf_has_modal_overlay(strict=True, require_menu_owner=True))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return True

def _vnf_prepare_action_surface(all_data, modal_screens, overlay_active=False):
    """Resolve and transform this scrape once, before either wire projection."""
    # Build choice list from active menu context (if any).
    # Skip when an overlay is active — choices are hidden behind it
    # and should not be resolvable via the shim act command.
    _connected = bool(_vnf_client and _vnf_client.slot_id)
    if _connected:
        _vnf_suspend_foreign_menu()
    _ctx = _vnf_current_menu_context[0]
    _choice_dicts = []
    _visibility_changed = False
    # Generic Ren'Py game menus are modal even when they were not
    # registered as vnflight overlays. Their controls own the actionable
    # surface; exposing the obscured request turns Return() into a phantom
    # story choice.
    _story_choices_masked = _vnf_story_choice_coverage(modal_screens, overlay_active)
    _had_choice_context = bool(
        _ctx and not _vnf_request.is_input and not _story_choices_masked)
    _publication_refused = bool(_ctx and getattr(_ctx.get("scope"), "publication_refused", False))
    if _had_choice_context and _connected and not _publication_refused:
        _visibility_changed = _vnf_update_menu_visibility(_ctx)
        _publication_refused = bool(getattr(_ctx.get("scope"), "publication_refused", False))
    if _had_choice_context and not _publication_refused:
        # The augmenter owns labels, ordering and promoted rows; the
        # rendered widget/choice plan supplies live action sensitivity.
        # value_map contains return data, never executable observations.
        _aug_choices = _ctx.get("choices", []) or []
        _menu_buttons = _vnf_menu_rendered_buttons(all_data, _ctx)

        # The scrape never adds rows or value_map keys: a drawn menu widget
        # without a key belongs to a row the published menu withheld
        # (engine- or transform-disabled, hidden, or filtered). ShowIf
        # restoration has its own path (_vnf_update_menu_visibility).

        # Live scraped ChoiceReturn labels — used to detect whether
        # each augmenter choice is currently rendered on screen.
        _scraped_labels = _vnf_actable_scraped_choice_labels(
            _menu_buttons)
        _disabled_buttons = [
            b for b in _menu_buttons
            if b.get("is_disabled") and b.get("label")
        ]

        for _c in _aug_choices:
            if not _vnf_is_mapping(_c):
                continue
            _c_copy = dict(_c)
            _lbl = _c_copy.get("label", "")
            _c_idx = _c_copy.get("index")
            # Return values are data, not actions. The engine's rendered
            # widget and the choice plan own sensitivity/visibility; a
            # scrape must not execute the menu's condition again either.
            _choice_dicts.append(_c_copy)

        # Drop engine-disabled items Ren'Py is no longer
        # rendering.  When Ren'Py re-filters a menu (e.g. vitality
        # restored after drinking a potion removes the "too
        # exhausted" hint item), the ChoiceReturn widget disappears
        # from _scraped_labels.  We drop those stale entries unless
        # explicitly tagged _keep_stale (used for class-gated hints
        # the mod wants preserved). Only rows the engine disabled
        # carry _choice_value; a row an adapter transform disabled
        # is still drawn clickable and stays listed as disabled.
        # DISABLED-INTERACTION CONTRACT (2026-08-18): a disabled item
        # that IS rendered must stay listed. Disabled widgets never
        # appear in _scraped_labels (that list is actable
        # ChoiceReturns), and a value-disabled menu item renders with
        # action None — so "rendered" for a disabled entry means a
        # scraped disabled button whose normalized label or private
        # ChoiceReturn identity matches.
        # Without this, Echoes' greyed one-shots (listed disabled by
        # the augmenter, drawn greyed by Ren'Py) were stale-dropped
        # from every game_state.
        if _scraped_labels or _disabled_buttons:
            _kept = []
            for _c in _choice_dicts:
                if (_c.get("disabled")
                        and not _c.get("caption")
                        and "_choice_value" in _c
                        and not _vnf_disabled_choice_is_rendered(
                            _c, _disabled_buttons)
                        and not _c.get("_keep_stale")):
                    continue
                _kept.append(_c)
            _choice_dicts = _kept

    _screen_buttons = all_data.get("buttons", [])
    if _publication_refused:
        # A permanently refused request still belongs to its native menu.
        # Hide that menu's widgets too, so they cannot reappear as generic
        # buttons. The shared owner walk preserves unrelated HUD Returns.
        _refused_widgets = set(_vnf_bi_id(row[2]) for row in _vnf_menu_pointer_targets(
            _vnf_screen_input_snapshot(), _ctx.get("native_input")))
        _screen_buttons = [row for row in _screen_buttons
                           if _vnf_bi_id(row.get("_displayable")) not in _refused_widgets]

    # Run combined transform pipeline (choices + buttons together).
    _at_actions = []
    _interactions = []
    _gs_buttons = []
    _gs_promoted = []
    _choice_ann_by_label = {}
    if _vnf_action_transforms:
        # The scrape's surface already holds the timer row (with hyperlinks,
        # only from an available snapshot). Failures propagate, as before.
        _at_actions = _vnf_menu_action_rows(
            _choice_dicts, _screen_buttons, modal_screens, _ctx, timed=False)[0]
        if _publication_refused:
            _at_actions = [row for row in _at_actions if row.get("source") != "choice"]
        _visible_choice_actions = [
            _ea for _ea in _at_actions
            if _ea.get("source") == "choice" and not _ea.get("hidden")
        ]
        _interactions = _vnf_build_interactions(_at_actions)
        # Collect annotations from choice-source actions so we can
        # propagate them to full_items below (attitudes, etc.).
        for _ea in _at_actions:
            if (_ea.get("source") == "choice"
                    and not _ea.get("hidden")
                    and _ea.get("annotation")):
                _choice_ann_by_label[_ea.get("label", "")] = _ea["annotation"]
        for _ea in _at_actions:
            if _ea.get("hidden") or _ea.get("source") == "choice":
                continue
            _eb = {
                "id": _ea.get("interaction_id"),
                "label": _ea.get("label", ""),
                "screen": _ea.get("screen", ""),
                "actions": _ea.get("actions", []),
                "is_selected": bool(_ea.get("is_selected")),
                "is_disabled": bool(_ea.get("disabled") or _ea.get("is_disabled")),
            }
            if _ea.get("index") is not None:
                _eb["index"] = _ea["index"]
            if _ea.get("action_strs"):
                _eb["action_strs"] = _ea["action_strs"]
            if _ea.get("annotation"):
                _eb["annotation"] = _ea["annotation"]
            if _ea.get("_suppress_pending_action"):
                _eb["_suppress_pending_action"] = True
            if _ea.get("playback_control") is True:
                _eb["playback_control"] = True
            if _ea.get("_category") is not None:
                _eb["_category"] = _ea["_category"]
                _eb["category"] = _ea["_category"]
            for _field in ("operations", "control_id", "units", "value", "range", "step", "integer_range", "description", "tooltip", "group_description"):
                if _field in _ea:
                    _eb[_field] = _ea[_field]
            if _ea.get("promoted"):
                _gs_promoted.append(_eb)
            else:
                _gs_buttons.append(_eb)
        _choice_dicts = [
            {
                "label": _ea.get("label", ""),
                "index": _ea.get("choice_value_index"),
                "disabled": bool(_ea.get("disabled")),
                "caption": bool(_ea.get("caption")),
                "annotation": _ea.get("annotation"),
                "description": _ea.get("description"),
                "tooltip": _ea.get("tooltip"),
                "group_description": _ea.get("group_description"),
            }
            for _ea in _visible_choice_actions
        ]
    else:
        if _choice_dicts or _screen_buttons:
            _at_actions, _at_ctx = _vnf_build_action_list(
                _choice_dicts, _screen_buttons, modal_screens)
            _interactions = _vnf_build_interactions(_at_actions)
        _gs_buttons = [
            {"label": b.get("label", ""), "screen": b.get("screen", ""),
             "actions": b.get("actions", []),
             "is_selected": bool(b.get("is_selected")),
             "is_disabled": b.get("is_disabled", False)}
            for b in _screen_buttons
        ]
        for _gb, _sb in _vnf_bi_zip(_gs_buttons, _screen_buttons):
            if _sb.get("index") is not None:
                _gb["index"] = _sb["index"]
            if _sb.get("action_strs"):
                _gb["action_strs"] = _sb["action_strs"]
            if _sb.get("annotation"):
                _gb["annotation"] = _sb["annotation"]
            if _vnf_button_is_playback_control(_sb):
                _gb["playback_control"] = True
            for _field in ("operations", "control_id", "units", "value", "range", "step", "integer_range", "description", "tooltip", "group_description"):
                if _field in _sb:
                    _gb[_field] = _sb[_field]
            _cat = _sb.get("_category") or _sb.get("category")
            if _cat is not None:
                _gb["_category"] = _cat
                _gb["category"] = _cat

    # Preserve canonical identities even for raw, untransformed image
    # buttons. Equal labels on one screen are distinct controls.
    # A transformed row already names its interaction; matching it by
    # label again could hand it a same-label sibling's id.
    _button_identity_by_id = {}
    _button_identity_rows = {}
    for _it in _interactions:
        if _it.get("source") in ("button", "input"):
            _button_identity_by_id[_it.get("id")] = _it
    _identity_claimed = set(_gb.get("id") for _gb in _gs_buttons + _gs_promoted
                            if _gb.get("id") in _button_identity_by_id)
    for _it in _interactions:
        if _it.get("source") in ("button", "input") and _it.get("id") not in _identity_claimed:
            _button_identity_rows.setdefault((_it.get("screen", ""), _it.get("display_label", "")), []).append(_it)
    for _gb in _gs_buttons + _gs_promoted:
        if _gb.get("id") in _identity_claimed:
            _gb["index"] = _button_identity_by_id[_gb["id"]].get("index")
            continue
        _matches = _button_identity_rows.get((_gb.get("screen", ""), _gb.get("label", "")), [])
        if _matches:
            _identity_row = _matches.pop(0)
            _gb["id"] = _identity_row["id"]
            _gb["index"] = _identity_row.get("index")

    return dict(context=_ctx, choices=_choice_dicts,
        visibility_changed=bool(_visibility_changed),
        publication_refused=_publication_refused,
        had_choice_context=_had_choice_context, choices_covered=_story_choices_masked,
        actions=_at_actions, interactions=_interactions, buttons=_gs_buttons,
        promoted=_gs_promoted, choice_annotations=_choice_ann_by_label)

def _vnf_surface_screen_buttons(surface):
    """Project without rebuilding actions or dropping adapter metadata."""
    interactions = dict((row["id"], row) for row in surface["interactions"])
    buttons = []
    for action in surface["actions"]:
        if action.get("source") != "button" or action.get("hidden"):
            continue
        row = dict(action)
        row["is_disabled"] = bool(action.get("disabled") or action.get("is_disabled"))
        interaction = interactions.get(action.get("interaction_id"))
        if interaction is not None:
            row["id"], row["index"] = interaction["id"], interaction.get("index")
        if action.get("_category") is not None:
            row["category"] = action["_category"]
        buttons.append(row)
    return buttons

def _vnf_push_game_state(all_data, per_screen, modal_screens,
                          overlay_active=False, inventory_stats=None, snapshot_texts=None,
                          action_surface=None, refinement=False, playback_status=None):
    """Publish the scrape's canonical actions and current observed metadata."""
    if not _vnf_client or not _vnf_client.slot_id:
        return
    if action_surface is None:
        action_surface = _vnf_prepare_action_surface(all_data, modal_screens, overlay_active)
    _ctx = action_surface["context"]
    _choice_dicts = action_surface["choices"]
    _had_choice_context = action_surface["had_choice_context"]
    _story_choices_masked = action_surface["choices_covered"]
    _interactions = action_surface["interactions"]
    _gs_buttons, _gs_promoted = action_surface["buttons"], action_surface["promoted"]
    _choice_ann_by_label = action_surface["choice_annotations"]

    # Build the game_state event.
    _gs = {"type": "game_state", "input_controls": all_data.get("input_controls", []),
           "see_visuals": bool(getattr(vnf_player, "see_visuals", False)),
           "visual_view": getattr(_vnf_runtime, "visual_view", None),
           "interaction_owner": _vnf_context_token(),
           "modal_screens": list(modal_screens),
           "choices_covered": bool(_story_choices_masked),
           "overlay_active": bool(_story_choices_masked)}
    # Settlement must see the title and its controls on the same frame.
    if all_data.get("title_showing"):
        _gs["title_showing"] = True
    # A popup's question is part of its current surface even when general
    # screen text scraping is off. Keep the screen owner so a closed popup
    # cannot lend its question to a later Yes/No decision. Every screen
    # the interaction awaits shows its question (see
    # _vnf_prompt_screen_tags), with the interaction's serial: a new
    # serial after a click is a fresh decision for the bridge even with
    # the same words and buttons.
    _prompt_tags = _vnf_prompt_screen_tags(per_screen, modal_screens)
    _gs["modal_texts_by_screen"] = dict(
        (row["_tag"], list(row.get("texts") or [])) for row in per_screen
        if row.get("_tag") in _prompt_tags)
    _transient = _vnf_engine_entry(_vnf_transient_text)
    if _transient is not None:
        # Text drawn outside any screen is part of the plain interaction
        # it waits on, as an awaited screen's question is.
        _prompt_tags = list(_prompt_tags) + ["_transient"]
        _gs["modal_texts_by_screen"]["_transient"] = list(_transient[1])
    if _prompt_tags:
        _gs["awaited_screens"] = list(_prompt_tags)
    _gs["interaction_serial"] = _vnf_current_interaction()
    _gs["operator_policy"] = {
        "strict_action_bindings": bool(getattr(vnf_player, "strict_action_bindings", False)),
        "external_links": getattr(vnf_player, "external_links", "return"),
    }
    if snapshot_texts is not None:
        _gs["snapshot_texts"] = list(snapshot_texts)
    _gs_mod_cmds = _vnf_mod_command_names()
    if _gs_mod_cmds:
        _gs["custom_commands"] = _gs_mod_cmds
    if _vnf_button_categories:
        _gs["button_categories"] = dict(_vnf_button_categories)
    if _vnf_info_blocks:
        _gs["info_blocks"] = dict(_vnf_info_blocks)
    _gs["interactions"] = _interactions
    if _choice_dicts or _had_choice_context:
        _gs["choices"] = [c["label"] for c in _choice_dicts
                          if not c.get("caption") and not c.get("disabled")]
        _gs_full = []
        for c in _choice_dicts:
            _fi = {
                "label": c["label"],
                "is_disabled": c.get("disabled", False),
                "is_caption": c.get("caption", False),
            }
            _ann = c.get("annotation") or _choice_ann_by_label.get(c.get("label", ""))
            if _ann:
                _fi["annotation"] = _ann
            for _field in ("description", "tooltip", "group_description"):
                if c.get(_field):
                    _fi[_field] = c[_field]
            _gs_full.append(_fi)
        _gs["full_items"] = _gs_full
    _gs["screen_buttons"] = _gs_buttons
    if _gs_promoted:
        _gs["promoted_buttons"] = _gs_promoted
    # Same additive presentation hint as screen_content. game_state is the
    # canonical actionable surface, so the act/settle projections see the
    # modal open and close as a real surface change.
    _gs_modal_overlays = _vnf_visible_modal_overlay_tags(
        per_screen, _vnf_modal_overlay_screens)
    if _gs_modal_overlays:
        _gs["modal_overlay_screens"] = _gs_modal_overlays
    _gs["_auto_advancing"] = action_surface.get("screen_option") or _vnf_tag_autoskip_interaction(
        _interactions, modal_screens if not overlay_active else ["overlay"])
    _gs["_auto_advancing_request_id"] = _ctx.get("req_id") if _ctx else None
    # An adapter-declared surface whose text comes a moment later: replies
    # wait up to this many seconds for it (_vnf_expect_text_after).
    _text_follows = _vnf_text_follows_seconds(_interactions, _gs["modal_texts_by_screen"])
    if _text_follows is not None:
        _gs["_text_follows"] = _text_follows
    # Bind this post-filter projection to its menu. Clients must use these
    # identities after a row disappears, not the first request's numbering.
    if action_surface.get("publication_refused"):
        _gs["publication_refused"] = True
    _gs["choice_request_id"] = (_ctx.get("req_id") if _ctx
        and not action_surface.get("publication_refused") else None)
    try:
        if inventory_stats is not None:
            _inv, _stats, _stats_ts = inventory_stats
        else:
            _inv, _stats = _vnf_capture_inventory_stats()
            _stats_ts = _vnf_time.time()
        # Call-screen and overlay interactions can mutate state without
        # publishing a story menu. Share the same delta baseline used by
        # choice requests so their first stable game_state owns the
        # change instead of leaking it into a later action.
        _vnf_publish_inventory_stats(_inv, _stats)
        if _stats is not None:
            _gs["stats"] = _stats
        if _inv is not None:
            _gs["inventory"] = _inv
        # Source sampling time, not bridge receipt order: event POSTs use
        # independent threads and may arrive out of order under load.
        if _stats is not None or _inv is not None:
            _gs["_stats_ts"] = _stats_ts
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass

    # A visibility re-publish owns the menu request for this tick. Keep
    # screen and inventory observations, but do not overwrite its state
    # with an interim game_state or consume a pending render receipt.
    if action_surface.get("visibility_changed"):
        return

    try:
        _gs["playback_config"] = dict(
            auto_advance=bool(getattr(vnf_player, "auto_advance", False)),
            auto_advance_delay=getattr(vnf_player, "auto_advance_delay", 0.3))
        _gs["playback_status"] = (playback_status if playback_status is not None
                                  else _vnf_playback_status())
        _gs["timed_choice"] = _vnf_timed_metadata()
        _click_frame = _vnf_click_render_ready()
        _drag_frame = _vnf_drag_render_ready()
        # A second scrape may refine annotations or native evidence without
        # changing the coarse content key. Publish only a real refinement;
        # sampling time alone is not new state. Forced observations and
        # completion receipts always retain their own source occurrence.
        signature_data = dict((key, value) for key, value in _gs.items() if key != "_stats_ts")
        if _vnf_is_mapping(signature_data.get("timed_choice")):
            signature_data["timed_choice"] = dict(signature_data["timed_choice"])
            signature_data["timed_choice"].pop("remaining", None)
            signature_data["timed_choice"].pop("running_until", None)
        signature = _vnf_signature_value(signature_data)
        if (refinement and _click_frame is None and _drag_frame is None
                and signature == getattr(_vnf_runtime, "last_game_state_signature", None)):
            return
        if _drag_frame is not None:
            _gs["drag_completed_nonce"] = _drag_frame["nonce"]
            _gs["drag_readback"] = _vnf_drag_readback(_drag_frame)
            _drag_payload = _vnf_json_module.loads(_vnf_json_module.dumps(
                _gs, ensure_ascii=True, default=_vnf_text))
            if _vnf_client.push_event(_drag_payload, return_item=True) is not None:
                _vnf_runtime.drag_render_pending = None
        elif _click_frame is not None:
            _gs["click_completed_nonce"] = _click_frame["nonce"]
            if _click_frame.get("adjustment") is not None:
                readback = dict(control_id=_click_frame["adjustment"]["control_id"],
                    readback_status="unavailable", readback_reason="slider_no_longer_available")
                live, owner, reason = _vnf_slider_live(_click_frame["adjustment_locator"])
                if reason is None:
                    observed = live.adjustment.value
                    if _vnf_slider_number(observed):
                        readback.update(readback_status="observed", observed_value=observed)
                        readback.pop("readback_reason", None)
                _gs["adjustment_readback"] = readback
            # A full critical queue must not consume this occurrence.
            # Until admission, keep the nonce but sample the current
            # rendered successor. Once admitted, the outbox owns its
            # immutable payload and transport retries.
            _click_payload = _vnf_json_module.loads(_vnf_json_module.dumps(
                _gs, ensure_ascii=True, default=_vnf_text))
            if _vnf_client.push_event(_click_payload, return_item=True) is not None:
                _vnf_runtime.click_render_pending = None
        else:
            _vnf_client.push_event(_gs)
        _vnf_runtime.last_game_state_signature = signature
        _vnf_runtime.published_interaction = _gs.get("interaction_serial")
        _vnf_runtime._vnf_last_snapshot_texts = (
            tuple(snapshot_texts) if snapshot_texts is not None else None)
        _vnf_finish_restore_capture()
        _vnf_finish_back_capture()
        if globals().get("_vnf_diag_note_decision") is not None:
            _vnf_diag_note_decision(_gs, _interactions)
        if vnf_player.debug:
            _vnf_log("Pushed game_state with %d interactions" % len(_interactions))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass

def _vnf_panel_text_tags(per_screen, modal_screens, overlay_tags,
                         passive_tags):
    """Screen tags whose text is a live snapshot, not a running log.

    A "panel" is a modal screen or a registered blocking overlay:
    an inventory/equipment/journal window whose body is redrawn from
    current state every time it is shown (item counts, conditional
    rows).  Passive overlays are excluded — those are the cumulative
    renderers (terminal scrollback, NVL-style logs) the delta filter
    exists for.
    """
    tags = set()
    for tag in (modal_screens or []):
        if tag:
            tags.add(tag)
    for scr_data in (per_screen or []):
        tag = scr_data.get("_tag")
        if not tag:
            continue
        if tag in overlay_tags and tag not in passive_tags:
            tags.add(tag)
    return tags

def _vnf_scrape_emit_texts(texts, sources, prev_texts, panel_tags):
    """Choose the texts a screen_content event carries.

    Ordinary screen text is delta filtered against the previous
    scrape so cumulative renderers (NVL history, terminal scrollback)
    don't snowball.  Text belonging to a panel screen is kept even
    when it repeats: a panel re-opened with the same tile labels must
    still report its CURRENT body, otherwise the agent reads whatever
    happens to be new on the screens underneath and treats the panel
    as empty.

    `sources` is the screen tag per text, parallel to `texts`; it may
    be shorter (older callers), in which case the missing entries are
    treated as non-panel text.
    """
    keep = []
    for i, text in enumerate(texts):
        source = sources[i] if i < len(sources) else None
        if text not in prev_texts:
            keep.append(text)
        elif source is not None and source in panel_tags:
            keep.append(text)
    if prev_texts and keep:
        return keep
    return list(texts)

def _vnf_scrape_text_pairs(texts, sources):
    """(screen tag, text) pairs for one scrape, kept for the next one.

    `sources` is the screen tag per text, parallel to `texts`; it may
    be shorter (older callers), and those entries pair with None.
    """
    pairs = []
    for i, text in enumerate(texts):
        source = sources[i] if i < len(sources) else None
        pairs.append((source, text))
    return pairs

def _vnf_action_ends_interaction(action, kinds=("returning", "transferring")):
    """Acting on this ends the current interaction: an exact SDK Return
    (a value the interaction returns) or an SDK Jump/Call/ui.jumps (it
    leaves it); `kinds` names which of the two count. Only the Returns
    are values (the walker's is_return)."""
    return action is not None and _vnf_bi_any(
        fact["kind"] in kinds for fact in _vnf_choice_action_facts(action))

def _vnf_screen_awaits_return(row, kinds=("returning", "transferring")):
    """A screen offering a sensitive control that ends the current
    interaction (_vnf_action_ends_interaction with `kinds`): its buttons
    and every other operable control the scrape published for it (a key
    binding, a drag's click), as the interaction rows offer them."""
    if not kinds:
        return False
    if _vnf_bi_any((button.get("is_return") or _vnf_action_ends_interaction(button.get("_action_obj"), kinds))
                   and not button.get("is_disabled")
                   for button in row.get("buttons") or ()):
        return True
    tag = row.get("_tag")
    for kind in ("key_actions", "slider_actions", "drag_actions"):
        for control in getattr(_vnf_runtime, kind, None) or ():
            if control.get("screen") == tag and _vnf_action_ends_interaction(control.get("_action_obj"), kinds):
                return True
    return False

def _vnf_pause_awaited_kinds():
    """Which ending controls make a shown screen the current pause's
    question, by what else ends the pause (as a player sees it).

    A timed pause ends by itself: no shown screen. A click pause goes on
    with a click: only a screen whose control Returns a value to it, not
    one that only offers a jump or call (a HUD's map or bag). A pause
    nothing can click away ends only through the screen's controls: a
    Return, Jump or Call (a room or map loop). That is a hard or
    _dismiss_pause=False renpy.pause, and a direct
    ui.interact(type="pause"), whose type is only a label, unless the
    interaction shows a click dismiss of its own
    (_vnf_interaction_click_dismisses).
    """
    record = _vnf_current_pause()
    if record is not None and _vnf_pause_is_timed(record):
        return ()
    if record is not None and (record["hard"] or not record["dismiss_pause"]):
        return ("returning", "transferring")
    if record is None and not _vnf_interaction_click_dismisses():
        return ("returning", "transferring")
    return ("returning",)

def _vnf_interaction_click_dismisses():
    """The last drawn frame offers a player's input proven to end the
    interaction without a screen control, judged from structure and
    keymap data only (no game callback runs): the engine's own
    SayBehavior with no allow_dismiss (a game's veto raises IgnoreEvent)
    on a keymap name a player can trigger, or a screen's `dismiss`
    (DismissBehavior, 7.x and later) on such a name whose action Returns
    (an action returning None raises IgnoreEvent). A name with no input
    bound (_vnf_keysym_triggerable), a game subclass or anything else is
    unproven: the screen's own controls stay what the interaction waits
    on."""
    behavior = renpy.display.behavior
    say = getattr(behavior, "SayBehavior", None)
    dismiss = getattr(behavior, "DismissBehavior", None)
    for focus in getattr(renpy.display.focus, "focus_list", None) or ():
        widget = getattr(focus, "widget", None)
        kind = _vnf_bi_type(widget)
        if say is not None and kind is say:
            if (getattr(widget, "allow_dismiss", None) is None
                    and _vnf_bi_any(_vnf_keysym_triggerable(name)
                                    for name in _vnf_key_sequence(getattr(widget, "dismiss", None)) or ())):
                return True
        elif dismiss is not None and kind is dismiss:
            if (_vnf_keysym_triggerable(getattr(widget, "keysym", "dismiss"))
                    and _vnf_action_ends_interaction(getattr(widget, "action", None), ("returning",))):
                return True
    return False

def _vnf_keysym_triggerable(keysym):
    """A player's input can raise this keymap name, from config data as
    the engine resolves it: compile_event (keymap, then default_keymap,
    then key_aliases) yields an event test (an empty binding compiles to
    False), or a gamepad binding lists the name (the controller posts the
    names config.pad_bindings gives; a game's map_pad_event is not run,
    so it proves nothing). Mapping storage that could run game code on a
    lookup (_vnf_key_maps_native, an exact dict for pad_bindings) is not
    inspected: the name is unproven."""
    try:
        if not _vnf_key_maps_native() or not _vnf_key_expansion_bounded(keysym):
            return False
        expression = renpy.display.behavior.compile_event(keysym, True)
        if isinstance(expression, basestring) and "ev.type" in expression:
            return True
        pads = getattr(renpy.config, "pad_bindings", None)
        if (getattr(renpy.config, "map_pad_event", None) is None
                and _vnf_binding_container_kind(pads) == "dict"):
            for names in _VNF_NATIVE_DICT_TYPE.values(pads):
                if keysym in (_vnf_key_sequence(names) or ()):
                    return True
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    return False

def _vnf_prompt_screen_tags(per_screen, modal_screens):
    """Screens the current interaction awaits; their text is its question.

    The modal screens; the screen whose call is being awaited, modal or
    not; and, while a plain ui.interact() or a pause with no call is
    running, each shown screen whose sensitive controls end the
    interaction it waits on (a Return, or a Jump/Call: a map, hub or dial
    answered in a ui.interact or hard-pause loop; a `with` transition is
    not one). Which controls count under a pause is
    _vnf_pause_awaited_kinds (a timed pause awaits none). A pause waits
    on a screen only when no screen with its tag and name was shown when
    the context's last other interaction started
    (_vnf_earlier_screens): a HUD with a Return that sat through say
    lines or a choice, re-issued with `show screen` or not, and after a
    rollback or load onto the pause, is not what a `pause` waits on; a
    screen shown for a pause loop (with a transition or not) is.
    Passive HUD/show screens are excluded. Between two
    interactions (a scrape before a menu starts) the last interaction's
    type is stale, and no shown screen is awaited.
    """
    tags = list(modal_screens or [])
    try:
        called = _vnf_called_screen_owner()
        kind = renpy.exports.current_interact_type() if called is None else None
        plain = (kind in ("misc", "pause")
                 and renpy.game.context().interacting
                 and not getattr(getattr(renpy.game, "interface", None), "trans_pause", False))
        earlier, kinds = (), ("returning", "transferring")
        if plain and kind == "pause":
            earlier, kinds = _vnf_earlier_screens(), _vnf_pause_awaited_kinds()
    except Exception:
        called, plain, earlier, kinds = None, False, (), ()
    for row in per_screen or ():
        tag = row.get("_tag")
        if tag and tag not in tags and (
                tag == called or (plain and _vnf_screen_awaits_return(row, kinds)
                                  and not (earlier and _vnf_screen_name_entry(tag) in earlier))):
            tags.append(tag)
    return tags

def _vnf_note_interaction_start():
    """start_interact_callbacks: each interact() call is a new interaction.

    A Return ends it and the game's next interact() gets a new serial;
    restart_interaction (a page turn, a timer tick) keeps it. The serial
    belongs to its context, so a game-menu round trip comes back to the
    same interaction. When an interaction other than a pause or a `with`
    transition starts, the context's info records the (tag, screen name)
    of the screens shown: what a later pause does not wait on. Rollback
    and saves carry it with the context (rollback_copy shares the info);
    it holds only the context depth and names, never a displayable. A
    new context copies its parent's info, so the depth keeps a
    call_in_new_context child from reading its parent's record.
    """
    context, stack = _vnf_prompt_context()
    if context is None:
        return
    serial = getattr(_vnf_runtime, "interaction_serial", 0) + 1
    _vnf_runtime.interaction_serial = serial
    try:
        info = getattr(context, "info", None)
        if (info is not None and renpy.exports.current_interact_type() != "pause"
                and not getattr(getattr(renpy.game, "interface", None), "trans_pause", False)):
            shown = (len(stack), _vnf_shown_screen_names())
            if getattr(info, "_vnf_earlier_screens", None) != shown:
                info._vnf_earlier_screens = shown
    except Exception:
        pass
    kept = [entry for entry in getattr(_vnf_runtime, "context_interactions", None) or ()
            if entry[0] is not context and _vnf_bi_any(c is entry[0] for c in stack)]
    kept.append((context, serial))
    _vnf_runtime.context_interactions = _VNF_NATIVE_LIST_TYPE(kept)

def _vnf_screen_name_entry(tag):
    """(tag, screen name) of the screen shown under this tag."""
    name = getattr(renpy.exports.get_screen(tag), "screen_name", None)
    return (tag, tuple(name) if _vnf_is_sequence(name) else name)

def _vnf_shown_screen_names():
    """(tag, screen name) of every screen shown now."""
    entries = []
    layers = renpy.exports.scene_lists().layers
    for layer in list(layers):
        for entry in list(layers[layer]):
            tag = entry.tag
            if tag and "$" not in tag and renpy.exports.get_screen(tag) is not None:
                entries.append(_vnf_screen_name_entry(tag))
    return tuple(entries)

def _vnf_earlier_screens():
    """(tag, screen name) of the screens shown when the current context's
    own last interaction other than a pause or a `with` started, or ()
    (a record copied from a parent context is not its own)."""
    try:
        record = getattr(renpy.game.context().info, "_vnf_earlier_screens", None)
        if _vnf_is_sequence(record) and len(record) == 2 and record[0] == len(renpy.game.contexts):
            return tuple(record[1] or ())
    except Exception:
        pass
    return ()

def _vnf_interaction_entry():
    """(context, serial) of the current context's interaction, or
    (None, None)."""
    context = _vnf_prompt_context()[0]
    for entry in getattr(_vnf_runtime, "context_interactions", None) or ():
        if entry[0] is context:
            return entry
    return (None, None)

def _vnf_current_interaction():
    """Serial of the interaction the current context is in, or None."""
    return _vnf_interaction_entry()[1]

def _vnf_prompt_context():
    """(current context, live context stack), or (None, None)."""
    try:
        return renpy.game.context(), list(renpy.game.contexts)
    except Exception:
        return None, None

def _vnf_prompt_showing(tag):
    """Identity of an awaited screen's current showing, or None.

    A called screen's showing is its call: the owner binding recorded at
    call_screen entry is new per call, so `call screen q("a")` followed
    right away by `call screen q("b")` is two showings although no frame
    without the tag ever exists between them. A shown screen's showing is
    its screen object (a new show_screen makes a new one), so a clock or
    a timer that loops the interaction adds no row per tick.
    """
    try:
        if _vnf_called_screen_owner() == tag:
            return _vnf_called_screen_owner(binding=True)
        return renpy.exports.get_screen(tag)
    except Exception:
        return None

def _vnf_note_interact_core():
    """interact_callbacks (first): the interaction (re)starts. Its screens
    were prepared just before, so its frames show every action run before
    this point; a frame drawn earlier (a tick) may not."""
    core = getattr(_vnf_runtime, "interact_core", None) or (0, 0)
    _vnf_runtime.interact_core = (core[0] + 1, getattr(_vnf_runtime, "drag_frame_serial", 0))

def _vnf_note_prompt_action():
    """An agent action (act/adjust/drag/key) just ran on the game.

    An awaited screen's text that differs in a frame drawn after this
    action is what the agent did (a letter's next page).
    """
    serial, core, drawn = getattr(_vnf_runtime, "prompt_action", None) or (0, 0, 0)
    current = (getattr(_vnf_runtime, "interact_core", None) or (0, 0))[0]
    _vnf_runtime.prompt_action = (serial + 1, current, drawn)

def _vnf_prompt_drawn_action():
    """Serial of the last agent action whose result has drawn: a frame
    of an interaction (re)started after the action ran (a drag: after
    its release)."""
    try:
        serial, core, drawn = getattr(_vnf_runtime, "prompt_action", None) or (0, 0, 0)
        current, first_frame = getattr(_vnf_runtime, "interact_core", None) or (0, 0)
        if (drawn != serial and current > core
                and _vnf_runtime.drag_frame_serial > first_frame
                and getattr(_vnf_runtime, "drag_operation", None) is None):
            drawn = serial
            _vnf_runtime.prompt_action = (serial, core, drawn)
        return drawn
    except Exception:
        return 0

def _vnf_prompt_body_due_tags(prompt_tags, per_screen, shown, showing=None,
                              drawn=None, context=None, menu=None, fresh=None, told=None):
    """Record awaited showings; return the screens whose text is story now.

    The rule: an awaited screen's text is a story row at the first frame
    of each new showing (see _vnf_prompt_showing), and when it changed
    in a frame drawn after an agent action (a letter's next page, a dial
    the agent turned). Any other change (a clock, a countdown, a timer)
    is current surface text only; a scrape before the action drew only
    moves the reference. Identical text adds no row within a showing or
    when a call is re-entered with no other frame between (the caller's
    per-screen delta). A showing whose text was never story
    (`told` holds (tag, showing) of those that were, while they last),
    awaited now after frames that showed it without awaiting it (a say
    line, a `with` transition), is added to `fresh`: its whole text is
    the row, although those frames already held it.

    `shown` (mutated) holds [tag, showing, texts, drawn action, context]
    per showing, text or not. A showing recorded in an outer context stays
    while that context is on the stack (a game-menu round trip comes back
    to the same question); in the current context it ends when its screen
    is no longer awaited. Nothing is story while a game-menu or
    main-menu context is current (`menu`): History, Save, Load
    or a main-menu page is not the story; its showings are still
    recorded. `showing(tag)`, `drawn` (serial of the last agent action
    whose frame has drawn), `context` = (current context, stack) and
    `menu` default to the live engine state.
    """
    showing = showing or _vnf_prompt_showing
    drawn = _vnf_prompt_drawn_action() if drawn is None else drawn
    current, stack = context if context is not None else _vnf_prompt_context()
    awaited = set(prompt_tags or ())
    shown[:] = [entry for entry in shown
                if (entry[0] in awaited if entry[4] is current
                    else stack is None or _vnf_bi_any(c is entry[4] for c in stack))]
    if told is not None:
        told[:] = [entry for entry in told if showing(entry[0]) is entry[1]]
    due = set()
    for row in per_screen or ():
        tag = row.get("_tag")
        if tag not in awaited:
            continue
        texts = list(row.get("texts") or ())
        identity = showing(tag)
        entry = _vnf_bi_next((e for e in shown if e[0] == tag and e[4] is current), None)
        if entry is None or entry[1] is not identity:
            if entry is not None:
                shown.remove(entry)
            elif fresh is not None and not _vnf_bi_any(
                    e[0] == tag and e[1] is identity for e in told or ()):
                fresh.add(tag)
            shown.append([tag, identity, texts, drawn, current])
            if texts:
                due.add(tag)
        elif not texts:
            continue  # The last text stays the reference.
        else:
            if not entry[2] or (drawn != entry[3] and texts != entry[2]):
                due.add(tag)  # The first text, or the agent's result.
            entry[2:4] = [texts, drawn]
    if _vnf_in_game_menu_context() if menu is None else menu:
        return set()
    if told is not None:
        for tag in due:
            identity = showing(tag)
            if not _vnf_bi_any(e[0] == tag and e[1] is identity for e in told):
                told.append((tag, identity))
    return due

def _vnf_forget_prompt_showings():
    """The player saw no awaited screen here (an empty frame, a line
    without interaction): forget this context's showings; outer contexts
    keep theirs."""
    current, stack = _vnf_prompt_context()
    _vnf_prompt_bodies_shown[:] = [
        entry for entry in _vnf_prompt_bodies_shown
        if entry[4] is not current and stack is not None
        and _vnf_bi_any(c is entry[4] for c in stack)]

def _vnf_emit_prompt_story(per_screen, modal_screens, texts, sources, prev_pairs):
    """The story rule's rows (see _vnf_prompt_body_due_tags) for one scrape.

    `texts`/`sources` are the scrape's texts and their screen tags;
    `prev_pairs` the previous scrape's (tag, text) pairs (on a frame
    whose texts did not change, its own pairs: only a newly awaited
    screen's text is then a row).
    """
    prompt_tags = _vnf_prompt_screen_tags(per_screen, modal_screens)
    fresh = set()
    told = getattr(_vnf_runtime, "prompt_told", None)
    if told is None:
        told = _vnf_runtime.prompt_told = _VNF_NATIVE_LIST_TYPE()
    due = _vnf_prompt_body_due_tags(prompt_tags, per_screen, _vnf_prompt_bodies_shown,
                                    fresh=fresh, told=told)
    if not due:
        return
    delta = _vnf_modal_delta_texts(texts, sources, prev_pairs, due, full=fresh & due)
    if delta:
        # Name only the screens that said it: another awaited screen can
        # stay open after the one with this text has closed.
        said = [tag for tag in prompt_tags if tag in due and _vnf_modal_delta_texts(
            texts, sources, prev_pairs, (tag,), full=fresh & due)]
        _vnf_client.push_event(dict(type="screen_text", texts=delta, screens=said or list(prompt_tags)))

_vnf_register_engine_callback("start_interact_callbacks",
                              _vnf_observer_hook(_vnf_note_interaction_start))
_vnf_register_engine_callback("interact_callbacks",
                              _vnf_observer_hook(_vnf_note_interact_core), first=True)

def _vnf_modal_delta_texts(texts, sources, prev_pairs, modal_tags, full=()):
    """New modal-screen text, for the (transcript) screen_text event.

    Only genuinely new lines are surfaced — screen_text lands in the
    transcript, so repeating the panel body every scrape would
    duplicate it — and only lines the modal itself drew: attributing
    the map/HUD text underneath a popup to the popup made a panel
    read as if it had said something it never showed.

    "New" is judged PER SOURCE SCREEN, against the previous scrape's
    (tag, text) pairs.  A global text comparison silently dropped a
    line the modal is showing for the first time whenever the same
    string had appeared ANYWHERE before — a popup that repeats a HUD
    field ("STATION STATUS") lost that line entirely.  An unchanged
    modal re-scrape still dedups, because its own pair repeats.

    Lines with no attribution (older callers, shorter `sources`) keep
    the previous behaviour: treated as the modal's and compared
    against every text seen last scrape. A screen in `full` (a newly
    awaited showing) gives all its lines.
    """
    out = []
    prev_texts = set(p[1] for p in prev_pairs)
    for i, text in enumerate(texts):
        source = sources[i] if i < len(sources) else None
        if source is None:
            if text not in prev_texts:
                out.append(text)
            continue
        if source not in modal_tags:
            continue
        if (source, text) in prev_pairs and source not in full:
            continue
        out.append(text)
    return out

def _vnf_install_notify_counter():
    """Count renpy.notify calls that show a toast.

    A second identical notify while the first toast still showed was
    never reported (three purchases, two notifications on 8.5.2).
    Notify() actions and game code call renpy.notify; a call counts when
    the notify screen it leaves is a new showing (Ren'Py's own notify
    hides and re-shows it). A game notifier that suppresses the message
    leaves the old toast, and counts nothing.
    """
    if not callable(getattr(renpy.exports, "notify", None)):
        return
    original = _vnf_save_original("notify", renpy.exports, "notify")
    def showing():
        # The notify screen now drawn, or None: its identity is its showing.
        try:
            return renpy.exports.get_screen("notify")
        except Exception:
            return None
    def notify(*args, **kwargs):
        before = showing()
        try:
            return original(*args, **kwargs)
        finally:
            after = showing()
            if after is not None and after is not before:
                _vnf_runtime.notify_calls = getattr(_vnf_runtime, "notify_calls", 0) + 1
    renpy.notify = renpy.exports.notify = _VNFPublicCallable(notify, "renpy.notify", original)

def _vnf_observe_notification():
    """Retain the notification the player can see, not notify()'s raw input.

    A game may replace config.notify, change its message, or suppress it.
    Read the rendered notify screen through the same visible-text boundary
    as other screens, and publish once per screen instance/text change or
    shown renpy.notify call (_vnf_install_notify_counter).
    """
    screen = renpy.exports.get_screen("notify")
    if screen is None:
        _vnf_runtime.notification_observation = None
        return
    data = dict(texts=[], choices=[], value_map={})
    _vnf_walk_screen(screen, data)
    texts = tuple(data["texts"])
    calls = getattr(_vnf_runtime, "notify_calls", 0)
    previous = getattr(_vnf_runtime, "notification_observation", None)
    if (previous is not None and previous[0] is screen and previous[1] == texts
            and previous[2:3] == (calls,)):
        return
    if texts:
        _vnf_client.push_event(dict(type="notification", text=u"\n".join(texts)))
    _vnf_runtime.notification_observation = (screen, texts, calls)

_vnf_install_notify_counter()

def _vnf_transient_text():
    """(showing, texts) of what a plain ui.interact() or pause shows with
    ui.* outside any screen (`ui.text` + `ui.saybehavior()`, a question
    above `ui.textbutton` answers), or None.

    Those widgets are the untagged entries of the transient layer, which
    the screen snapshot skips. A say line, menu, input, called screen or
    `with` transition owns its interaction; overlay functions (HUDs) draw
    on the overlay layer. The first entry is the showing: the next
    interaction's ui.* calls make new ones.
    """
    if not getattr(renpy.game.context(), "interacting", False):
        return None
    if (_vnf_called_screen_owner() is not None
            or renpy.exports.current_interact_type() not in ("misc", "pause")
            or getattr(getattr(renpy.game, "interface", None), "trans_pause", False)):
        return None
    layers = renpy.game.context().scene_lists.layers
    entries = [entry for layer in (getattr(renpy.config, "transient_layers", None) or ("transient",))
               for entry in layers.get(layer, ()) if entry.tag is None]
    if not entries:
        return None
    data = dict(texts=[], choices=[], value_map={})
    for entry in entries:
        _vnf_walk_screen(entry.displayable, data)
    texts = [text for text in data["texts"] if text]
    return (entries[0].displayable, texts) if texts else None

def _vnf_observe_transient_text():
    """Story rows for _vnf_transient_text, under the prompt-screen rule
    (_vnf_prompt_body_due_tags): its text at the first frame of each
    showing, and what changed in a frame drawn after an agent action.

    A loop that calls ui.interact() again on a timer builds new widgets
    every tick. With no agent action and no other frame between, only its
    new lines are story; beside a line that stayed, one whose digits alone
    changed is a clock."""
    found = _vnf_transient_text()
    shown = getattr(_vnf_runtime, "transient_text_shown", None)
    if shown is None:
        shown = _vnf_runtime.transient_text_shown = _VNF_NATIVE_LIST_TYPE()
    tag = "_transient"  # A pseudo screen: no screen has this tag.
    identity, texts = found if found is not None else (None, [])
    previous = _vnf_bi_next((entry[2] for entry in shown
                             if entry[0] == tag and entry[1] is identity), ())
    drawn, context = _vnf_prompt_drawn_action(), _vnf_prompt_context()
    redrawn = _vnf_bi_next((entry[2] for entry in shown if entry[0] == tag and entry[1] is not identity
                            and entry[3] == drawn and entry[4] is context[0]), ())
    due = _vnf_prompt_body_due_tags([tag] if found else [], [dict(_tag=tag, texts=texts)],
                                    shown, showing=lambda _tag: identity, drawn=drawn, context=context)
    delta = [text for text in texts if text not in previous and text not in redrawn]
    if delta and _vnf_bi_any(text in redrawn for text in texts):
        import re
        clocks = [re.sub(u"[0-9]+", u"0", text) for text in redrawn]
        delta = [text for text in delta if re.sub(u"[0-9]+", u"0", text) not in clocks]
    if due and delta:
        _vnf_client.push_event(dict(type="screen_text", texts=delta, screens=[tag]))

def _vnf_single_screen_option(surface, screens, inputs):
    """One proven story exit on a screen the current interaction awaits.

    Count alternatives before checking availability. A disabled path is
    information for the reader, and a lone HUD action is never an answer.
    """
    if (not vnf_player.auto_skip_single_choice
            or _vnf_bi_any(screen.get("_other_interactive") for screen in screens)
            or _vnf_bi_any(r.get("kind") != "key" and r.get("_player_usable", True)
                and not (r.get("kind") == "bar"
                         and r.get("destination") in ("scroll", "preference", "volume"))
                for r in inputs or ())
            or _vnf_bi_any(getattr(widget, "editable", True) for screen in screens
                for path, widget in screen.get("_input_widgets", ()))
            or surface["had_choice_context"] or surface["publication_refused"]
            or surface["choices_covered"] or surface["visibility_changed"]
            or _vnf_runtime.rewind_hold is not None or _vnf_autoskip.pause_reasons
            or _vnf_autoskip.resolve_value is not None or _vnf_ending_edges_open):
        return
    rows = [r for r in surface["interactions"] if not r.get("caption")
            and (r.get("category") or r["type"]) not in ("nav", "navigation", "info")]
    if len(rows) != 1:
        return
    row = rows[0]
    if (row["source"] != "button" or row.get("disabled") or row.get("promoted")
            or row.get("type") in ("key", "drag", "slider", "timer", "hyperlink")
            or row["id"] in _vnf_runtime._vnf_decision_point_ids
            or row.get("binding_support") != "snapshot"
            or row.get("screen") not in _vnf_prompt_screen_tags(screens, ())):
        return
    raw = _vnf_runtime._vnf_interaction_raw_refs.get(row["id"])
    if (not raw or raw[5] or _vnf_button_event_overridden(raw[0])
            or _vnf_button_alternate(raw[0], raw[1]) is not None
            or not _vnf_action_ends_interaction(raw[1])
            or _vnf_external_action_urls(raw[1])):
        return
    # A transform may keep a manual control out of the numbered list.
    for button in surface["actions"]:
        if (button.get("hidden") or button.get("caption")
                or button.get("interaction_id") == row["id"]):
            continue
        # A disabled textbutton with action None is inferred as info.
        # Only an explicit classification makes it safe to ignore.
        if ((button.get("is_disabled") or button.get("disabled"))
                and not (button.get("_category") or button.get("category"))
                and _vnf_categorize_action(button) != "nav"):
            return
        if ((button.get("_category") or button.get("category") or _vnf_categorize_action(button))
                not in ("navigation", "nav", "info")):
            return
    if (_vnf_bi_any(value for key, value in _vnf_interaction_owner().items()
                    if key != "called_screen")
            or _vnf_drawn_game_timer() or _vnf_timed_metadata() is not None
            or _vnf_in_engine_startup() or _vnf_in_replay()
            or _vnf_is_autoskip_loop(row["display_label"])
            or not _vnf_auto_skip_predicate_allows(row["display_label"])):
        return
    return row

def _vnf_screen_option_tick(surface, screens, inputs, blocked, verify, snapshot=None):
    """Wait for a stable presentation, then use the normal located click.

    A pending click rechecks the entire projection, including any
    alternatives that became visible on hover. Never retry a failed click.
    """
    runtime = _vnf_runtime
    serial = _vnf_current_interaction()
    row = None
    if not blocked and serial is not None:
        row = _vnf_single_screen_option(surface, screens, inputs)
        # Window-level modals can cover all alternatives without a
        # modal screen tag. Their close button is not a sole exit.
        if row and snapshot is not None and _vnf_pointer_snapshot(snapshot)["cuts"]:
            row = None
    key = (runtime.timeline_serial, serial, row["id"], row["binding_revision"]) if row else None
    if verify is not None:
        return key == verify
    previous = getattr(runtime, "screen_option", None)
    if previous and previous[1] is None and previous[0][:2] == (runtime.timeline_serial, serial):
        pending = runtime._vnf_pending_click
        return bool(key and pending and pending.get("screen_option") == key)
    if not row or _vnf_native_pending() or _vnf_pending_command_box[0] is not None:
        runtime.screen_option = None
        return False
    now = _vnf_time_monotonic()
    if not previous or previous[0] != key:
        delay = _vnf_bi_max(2.0 if vnf_player.allow_user_override else 0.4,
                            vnf_player.post_action_delay)
        runtime.screen_option = (key, now + delay)
    elif now >= previous[1]:
        runtime.screen_option = (key, None)
        if _vnf_cmd_act_button(row, {}, screen_option=key) is not None:
            return False
        renpy.restart_interaction()  # Let the native poller see its new queue.
    row["_auto_advancing"] = True
    return True

def _vnf_scrape_visible_screens(force=False, verify_option=None):
    """Walk visible screens and push a screen_content event if new.

    Uses adaptive rate: scrapes every tick after recent actions,
    backs off when idle and content hasn't changed.
    """

    if not vnf_player.enabled:
        return

    retry_snapshot = getattr(_vnf_client, "take_snapshot_retry", None)
    if retry_snapshot is not None and retry_snapshot():
        # A local dedup hash describes a capture, not delivery proof.
        # Queue refusal and failed HTTP delivery must re-arm even an idle,
        # unchanged scene. Keep text-occurrence ledgers: their story lane
        # already owns those rows (or an explicit gap).
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        _vnf_runtime.last_game_state_signature = None
        force = True

    # A pre-render tree and the previous frame's focus list describe two
    # different moments. Publish neither an incomplete button surface nor
    # stale focus controls; the post-render timer captures them together.
    if not _vnf_focus_snapshot_is_current() or _vnf_key_frame_pending():
        return

    if not _vnf_prepare_hyperlink_layouts():
        return  # No partial surface or bindings while the native draw is pending.

    # Short-lived toasts must still be read while the heavier screen scrape
    # backs off. Notification errors cannot discard the rest of the frame.
    _vnf_engine_entry(_vnf_observe_notification)
    _vnf_engine_entry(_vnf_observe_transient_text)
    _vnf_retire_target_hover_claim()
    click_frame = _vnf_click_render_ready()
    if click_frame is not None:
        force = True
    if getattr(_vnf_runtime, "drag_render_pending", None) is not None:
        # As for clicks: a stable scrape hash must not suppress the push
        # that confirms (or times out) a drag render.
        force = True

    if _vnf_begin_restore_capture() or _vnf_begin_back_capture():
        force = True
        _vnf_runtime._vnf_last_visible_scrape_hash = None

    # Adaptive rate: skip scrapes when idle (opt-in).
    _now = _vnf_clock()
    if vnf_player.adaptive_scrape and not force:
        _since_action = _now - _vnf_runtime._vnf_last_shim_action_time if _vnf_runtime._vnf_last_shim_action_time is not None else 0
        _since_scrape = _now - _vnf_runtime._vnf_last_scrape_time if _vnf_runtime._vnf_last_scrape_time is not None else 999

        # If user mouse is active, don't back off — they might be
        # hovering over UI elements that change screen state.
        _user_active = _vnf_mouse.is_user_active() if hasattr(_vnf_mouse, "is_user_active") else False
        if _since_action > 2.0 and _vnf_runtime._vnf_consecutive_unchanged_scrapes > 3 and not _user_active:
            # Idle: back off.  Allow one scrape every scrape_screens_delay
            # (default 0.5s, turbo 0.1s) scaled up by consecutive misses.
            _backoff = _vnf_bi_min(
                vnf_player.scrape_screens_delay * (1 + _vnf_runtime._vnf_consecutive_unchanged_scrapes * 0.5),
                3.0)
            if _since_scrape < _backoff:
                return

    _vnf_runtime._vnf_last_scrape_time = _now

    # Share one native ordering observation with widget locators. Unknown
    # discovery must not become an empty, apparently complete text snapshot.
    _snapshot_available = True
    try:
        _input_snapshot = _vnf_screen_input_snapshot()
        showing = _vnf_get_showing_screens(
            vnf_player.scrape_visible_list, strict=True,
            input_snapshot=_input_snapshot)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        _snapshot_available = False
        _input_snapshot = None
        showing = []

    # Detect Ren'Py error/exception screen.
    # The exception screen runs in a separate context, so check both
    # visible screens AND the _vnf_exception_detected flag set by
    # the exception handler hook.
    _error_screens = {"_error_handling", "_exception"}
    _showing_tags = set(t for t, s in showing)
    _has_error = _vnf_exception.consume_detected(
        bool(_error_screens.intersection(_showing_tags)))
    if _vnf_exception.screen_closed:
        # Ignore may resume a screen-only interaction without a say/menu
        # event. Report the observed departure, not merely the click.
        _vnf_client.push_event(dict(type="exception_screen_closed"))
    if _has_error:
        if not _vnf_exception.error_notified:
            _vnf_exception.error_notified = True
            _vnf_fire_anomaly({
                "type": "renpy_exception",
                "message": "Ren'Py exception detected. The game may need Ignore/Reload.",
            })
            _vnf_log("ANOMALY: Ren'Py exception detected")
    # Remember for the error-screen action pump (periodic), which runs
    # queued native actions while the overlay timer is suppressed.
    _vnf_error_screen_visible[0] = bool(_has_error)
    # Clear transform-driven auto-skip pause for this scrape cycle.
    _vnf_autoskip.pause_reasons[:] = []

    per_screen = []
    _input_controls = []
    _key_scan = {}  # A synchronous scrape owns all routing facts/cache.
    _vnf_runtime.key_actions = _VNF_NATIVE_LIST_TYPE()
    _vnf_runtime.slider_actions = _VNF_NATIVE_LIST_TYPE()
    _vnf_runtime.drag_actions = _VNF_NATIVE_LIST_TYPE()
    _current_overlay_instance_tags = set(
        tag for tag, _scr in showing if tag in _vnf_overlay_screens)

    def _vnf_scrape_screen_facts(tag, scr, scr_data):
        # The scrape alone publishes overlay instances and input controls.
        scr_data["_screen_instance"] = (_vnf_overlay_instance_generation(tag, scr)
                                        if tag in _vnf_overlay_screens else None)
        _input_controls.extend(_vnf_publish_input_controls(scr_data, scr, _input_snapshot, _key_scan))

    if showing:
        # A screen that cannot be walked makes this snapshot incomplete.
        per_screen, _walked_all = _vnf_walk_action_screens(
            showing, _input_snapshot, discover_inputs=True, locate=True,
            decorate=_vnf_scrape_screen_facts)
        _snapshot_available = _snapshot_available and _walked_all

    try:
        _key_scan_valid = _vnf_key_scan_current(_key_scan)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        _key_scan_valid = False
    if not _key_scan_valid:
        _vnf_runtime.key_actions = _VNF_NATIVE_LIST_TYPE()
        for row in _input_controls:
            if row.get("kind") == "key":
                row.update(operations=[], availability="discovery_only", routing="unverified",
                           read_only_reason="key_configuration_changed")
    _key_scan = None  # Never retain mutable engine objects across scrapes.

    _vnf_runtime._vnf_overlay_active_instance_tags = _vnf_bi_frozenset(_current_overlay_instance_tags)

    # Run the transform pipeline on per-screen data (before merging).
    per_screen = _vnf_apply_screen_transforms(per_screen)
    _vnf_engine_entry(_vnf_visual_observe_screens, per_screen)

    # -----------------------------------------------------------
    # Synthetic input_request for screen-based Input widgets.
    # Games may use `call screen` with an Input widget instead of
    # renpy.input().  Detect this and push an input_request so
    # the agent can use input_text().
    # -----------------------------------------------------------
    _has_screen_input = _vnf_refresh_screen_inputs(per_screen, snapshot_available=_snapshot_available,
                                                   click_frame=click_frame)
    # If the Input screen went away but we still have a pending
    # synthetic request, cancel it (e.g. user dismissed the screen).
    # On 6.x, the tree walker may miss Input widgets that aren't on the
    # screens layer — check focus_list as fallback before cancelling.
    if (not _has_screen_input and _vnf_is_renpy6
            and _vnf_runtime._vnf_synthetic_input_req is not None):
        try:
            for _fi in renpy.display.focus.focus_list:
                _fw = getattr(_fi, "widget", None)
                if _fw is not None and _vnf_bi_type(_fw).__name__ == "Input":
                    _has_screen_input = True
                    break
        except Exception:
            pass
    if not _has_screen_input:
        _vnf_filled_input_screen[0] = None
        if _vnf_runtime._vnf_synthetic_input_req is None:
            _vnf_screen_input_widget[0] = None
    if (not _has_screen_input
            and _vnf_runtime._vnf_synthetic_input_req is not None
            and _vnf_request.request_id == _vnf_runtime._vnf_synthetic_input_req):
        _vnf_client.push_event_sync(dict(type="input_resolved",
            request_id=_vnf_runtime._vnf_synthetic_input_req,
            input_nonce=_vnf_request.input_delivery.get("input_nonce"),
            success=False, reason="Input screen was dismissed without a confirmed return.",
            timestamp=_vnf_time.time()))
        _vnf_clear_active_request()
        _vnf_retire_synthetic_input()
        _vnf_log("Synthetic input request cancelled (screen dismissed)")

    # Merge surviving screens into flat structure for the event.
    all_data = {"texts": [], "choices": [], "value_map": {}, "buttons": [],
                "input_controls": _input_controls}
    _text_sources = []  # parallel to all_data["texts"]: screen tag per text
    categorized_texts = {}  # category -> [text, ...]
    scraped_screens = []
    modal_screens = []
    _overlay_active = False
    _active_overlays = []

    # Determine if we should suppress menu/navigation screen buttons.
    # Show them at main menu and game menu; hide during gameplay.
    _suppress_menu_buttons = False
    _at_mm = getattr(renpy.store, "main_menu", False)
    try:
        _title_flag = _vnf_title_showing()  # rule D1; main_menu stays D2
        all_data["title_showing"] = bool(_title_flag)
    except Exception:
        _title_flag = bool(_at_mm)
    _showing_tags = set(t for t, s in showing)
    _generic_game_menu_active = bool(
        _vnf_is_generic_game_menu_showing())
    if _vnf_menu_screens:
        if not _at_mm:
            _in_game_menu = bool(_showing_tags.intersection(
                {"game_menu", "save", "load", "preferences"}))
            # Ren'Py 7 games such as Roadwarden expose Preferences and
            # History through a generic ``menu`` wrapper. It is still the
            # active game menu: suppressing its buttons leaves a visible
            # modal that agents can only escape with Back.
            if _generic_game_menu_active:
                _in_game_menu = True
            _suppress_menu_buttons = not _in_game_menu

    for scr_data in per_screen:
        _tag = scr_data["_tag"]
        scraped_screens.append(_tag)
        # Standard Ren'Py game menus are exposed through the generic
        # ``menu`` tag. Its wrapper can report modal=False even though it
        # owns input (live Preferences/Return reproduction, Aug 2026).
        _implicit_game_menu = (
            _tag == "menu"
            and not getattr(renpy.store, "main_menu", False)
        )
        if scr_data.get("modal") or _implicit_game_menu:
            modal_screens.append(_tag)
        if (_tag in _vnf_overlay_screens
                and _tag not in _vnf_passive_overlay_screens):
            # Only treat as active overlay when the screen actually
            # has visible content — buttons, choices, or texts.
            # Ren'Py sometimes leaves stale screens in the layer
            # after the scene moves on (e.g. Roadwarden's 'selling'
            # persists after a shop closes).  A stale shell
            # shouldn't mask a live menu underneath.
            # Modal screens count even without content: they block
            # input by design, so the menu underneath shouldn't be
            # resolvable.
            _has_content = bool(
                scr_data.get("buttons")
                or scr_data.get("choices")
                or scr_data.get("texts"))
            if _has_content or scr_data.get("modal"):
                _overlay_active = True
                _active_overlays.append(_tag)
        _tc = scr_data.get("_text_category")
        if _tc and scr_data["texts"]:
            categorized_texts.setdefault(_tc, []).extend(scr_data["texts"])
        else:
            for _t in scr_data["texts"]:
                _text_sources.append(scr_data["_tag"])
            all_data["texts"].extend(scr_data["texts"])
        all_data["choices"].extend(scr_data["choices"])
        offset = len(all_data["value_map"])
        for k, v in scr_data["value_map"].items():
            all_data["value_map"][k + offset] = v
        if _suppress_menu_buttons and _tag in _vnf_menu_screens:
            # A called screen may borrow the menu tag even in the splash
            # interaction. Only its own layer is the caller's decision.
            called = _vnf_called_screen_owner(binding=True)
            if not (_tag == "menu" and called and called["screen"] == _tag
                    and called["layer"] == scr_data.get("_layer")):
                continue
        all_data["buttons"].extend(
            b for b in scr_data["buttons"]
            if not b.get("_hidden"))

    # Supplement with focus_list buttons when the screen layer has none.
    # This catches renpy.ui-built screens and image-map style widgets
    # (e.g. LLtQ's weekend map) that do not appear as active screens.
    def _vnf_needs_focus_button_fallback(buttons, generic_menu_active=False):
        """Use focused controls when an opaque generic menu owns input."""
        if generic_menu_active:
            # A partly walkable menu can still have focus-only controls.
            # Merge them below by widget identity instead of treating one
            # scraped menu button as proof that the tree is complete.
            return True
        if not buttons:
            return True
        return False

    def _vnf_is_generic_menu_focus_screen(screen_name):
        """Return whether focus provenance belongs to a game menu."""
        # Missing provenance is deliberately rejected. Generic Ren'Py 7
        # wrappers may report modal=False, so the focus list can still
        # contain underlying quick-menu/HUD widgets.
        return screen_name in {
            "menu", "game_menu", "navigation", "preferences",
            "save", "load", "history", "archive",
        }

    def _vnf_focus_fallback_existing_widgets(buttons):
        """A label or adapter tag cannot establish native widget identity."""
        widgets = set()
        for button in buttons:
            if not _vnf_is_mapping(button):
                continue
            widget = button.get("_displayable")
            locator = button.get("_native_locator")
            if widget is None and _vnf_is_sequence(locator) and len(locator) >= 4:
                widget = locator[3]
            if widget is not None:
                widgets.add(_vnf_bi_id(widget))
        return widgets

    _focus_fallback_full = _vnf_needs_focus_button_fallback(
        all_data["buttons"], _generic_game_menu_active)
    # Label-code renpy.imagemap/ui.imagemap/ui.interact widgets live untagged
    # on the transient layer, which the screen snapshot skips. Merge such
    # screen-less focus widgets even when a HUD screen has buttons; otherwise
    # one HUD button hides every hotspot.
    if _focus_fallback_full or getattr(getattr(renpy.display, "focus", None), "focus_list", None):
        # A native Drag's click is its own act row, never a
        # focus-list row that would run `clicked` outside Drag.event.
        _existing_widgets = _vnf_focus_fallback_existing_widgets(
            # A suppressed or adapter-hidden control already has an owner.
            # Focus fallback must not undo those exclusions.
            list(all_data["buttons"]) + [b for sd in per_screen for b in sd["buttons"]
                if b.get("_hidden") or (_suppress_menu_buttons and sd["_tag"] in _vnf_menu_screens)]
            + list(getattr(_vnf_runtime, "drag_actions", None) or ()))
        _private_focus = None
        try:
            for _f in (renpy.display.focus.focus_list
                       if _vnf_focus_snapshot_is_current() else ()):
                _w = getattr(_f, "widget", None)
                if _w is None or _vnf_bi_id(_w) in _existing_widgets:
                    continue
                if _vnf_input_type(_w) == "Bar":
                    # A bar is never a button; input discovery reports it.
                    # Slay the Princess listed "viewport vertical scrollbar" under
                    # OTHER beside the scraped choices it scrolls.
                    continue
                if not _focus_fallback_full and getattr(_f, "screen", None) is not None:
                    continue
                _focus_screen = _vnf_get_focus_screen_name(_f)
                if (_generic_game_menu_active
                        and not _vnf_is_generic_menu_focus_screen(
                            _focus_screen)):
                    continue
                _act = getattr(_w, "action", None)
                if _act is None:
                    _act = getattr(_w, "clicked", None)
                _focus_selected = _vnf_button_is_selected(_w)
                _label_provenance = {}
                if _private_focus is None:
                    _fl = renpy.display.focus.focus_list
                    _private_focus = (_vnf_bi_any(sd.get("_masked_form") for sd in per_screen)
                        or _vnf_masked_form([getattr(f, "screen", None) for f in _fl]
                                            + [getattr(f, "widget", None) for f in _fl]))
                _label = _vnf_button_label(_w, _act, _vnf_bi_type(_w).__name__,
                                           provenance=_label_provenance, private=_private_focus)
                _label = _vnf_normalize_focus_label(_label)
                if not _label and _act is None:
                    continue
                if not _label and _focus_screen == "quick_menu":
                    # An image-only quick-menu button (auto-forward, skip,
                    # history...) is chrome like the tree-walked quick menu
                    # and cannot be named. Its row came and went with focus
                    # and native AFM toggles, so numbered acts on the story
                    # menu refused as "decision changed".
                    continue
                _existing_widgets.add(_vnf_bi_id(_w))
                _act_names, _act_strs = [], []
                if _act is not None:
                    _act_names = [_vnf_bi_type(a).__name__ for a in _vnf_choice_action_parts(_act)]
                    _act_strs = _vnf_action_descriptions(_act, _private_focus, focus=True)
                _focus_button = {
                    "label": _label or "[unlabelled]",
                    "_label_source": _label_provenance["_label_source"],
                    "is_disabled": not _vnf_button_is_sensitive(_w, _act),
                    "is_selected": _focus_selected,
                    "actions": _act_names or ["none"],
                    "action_strs": _act_strs,
                    # A Ren'Py 7 generic game-menu wrapper can be opaque
                    # to the tree walker while its focused controls remain
                    # usable. Attribute that fallback to the modal owner so
                    # the modal action filter keeps it.
                    "screen": (
                        "menu" if _generic_game_menu_active
                        else "_focus_list"
                    ),
                    "index": len(all_data["buttons"]) + 1,
                    "_displayable": _w,
                    "_action_obj": _act,
                    "_native_locator": _vnf_button_locator(_w, _focus_screen or "_focus_list", input_snapshot=_input_snapshot),
                }
                if _private_focus:
                    _focus_button["_masked_form"] = True
                else:
                    _focus_button.update(_vnf_author_text(_w, _act, _label))
                if (set(_act_names).intersection({"ChoiceReturn", "Return"})
                        or (_focus_button["label"] != "[unlabelled]" and _focus_button["label"].startswith("[")
                            and _focus_button["label"].endswith("]"))):
                    _focus_button["_category"] = "choices"
                    _focus_button["category"] = "choices"
                all_data["buttons"].append(_focus_button)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass

    # Alternate actions keep a separate binding while sharing the ordinary
    # button's native route. Append once, after all ordinary/focus discovery.
    all_data["buttons"].extend(_vnf_alternate_rows(all_data["buttons"]))

    # Key controls append after the entire existing button/choice surface.
    # Their authority comes from the native route, never from transforms.
    all_data["buttons"].extend(_vnf_runtime.key_actions)
    all_data["buttons"].extend(_vnf_runtime.slider_actions)
    all_data["buttons"].extend(_vnf_runtime.drag_actions)
    all_data["buttons"].extend(_vnf_native_dismiss_rows())
    # A new observed countdown needs a new acknowledgment even on
    # an identical screen without a release button. Ignore clock ticks.
    _timer_now = None
    if _snapshot_available:
        all_data["buttons"].extend(_vnf_hyperlink_rows(_input_snapshot))
        _timer_now = _vnf_timed_metadata(idle=True)
        if (_timer_now is not None and not _timer_now["released"]
                and (_timer_now["mode"] in ("auto", "hold")
                     or _timer_now["start"] == "observed" and not _timer_now["observed"])):
            # A menu is a decision whatever it draws. Read the rows only:
            # building the surface here would register it as current.
            _vnf_timed_idle(_vnf_timed_scope(),
                None if _vnf_current_menu_context[0] or all_data["choices"]
                else _vnf_menu_action_rows([], all_data["buttons"], modal_screens, timed=False)[0],
                per_screen)
            _timer_now = _vnf_timed_metadata()
        all_data["buttons"].extend(_vnf_timed_controls(_timer_now))
    _timer_id = _timer_now and _timer_now["id"]

    # This independent channel describes observed post-transform ordinary
    # texts only. It does not change event deltas or control provenance.
    _snapshot_texts = (list(all_data["texts"])
                       if _snapshot_available and (vnf_player.scrape_screens or _at_mm)
                       else None)
    _snapshot_signature = (tuple(_snapshot_texts)
                           if _snapshot_texts is not None else None)
    _snapshot_changed = (_snapshot_signature != getattr(
        _vnf_runtime, "_vnf_last_snapshot_texts", None))
    # One playback observation per scrape: its signature and its packet.
    _playback_now = _vnf_playback_status()
    _playback_sig = (bool(vnf_player.auto_advance), vnf_player.auto_advance_delay,
                     tuple(_vnf_bi_sorted(_playback_now.items())))
    _input_sig = _vnf_json_module.dumps(all_data.get("input_controls", []), sort_keys=True)
    # see_visuals rides every game_state: switching it must publish one,
    # or the bridge reports the old setting until the screen changes.
    _visual_sig = (_vnf_signature_value(getattr(_vnf_runtime, "visual_view", None)),
                   bool(getattr(vnf_player, "see_visuals", False)))
    _all_empty = not all_data["texts"] and not all_data["choices"] and not all_data["buttons"]
    if _all_empty:
        # A proven empty frame: text shown after it is new to the
        # player, a popup shown again with the same words included.
        # The non-interact say path clears it the same way.
        if _snapshot_available:
            _vnf_last_scrape_text_pairs[:] = []
            _vnf_forget_prompt_showings()
        # Dedup like the normal path: without this, transitions /
        # movies / screenless pauses re-push a full game_state on
        # every poller tick (~5/s) and the unchanged-counter backoff
        # never engages.
        # Both scrape paths separate visible content from pacing/input
        # metadata. A pacing-only update is never a new screen event.
        _empty_hash = (("__empty__", bool(_overlay_active),
                        tuple(_vnf_bi_sorted(modal_screens or [])), bool(_snapshot_available)),
                       (_playback_sig, _input_sig, _visual_sig, _timer_id))
        if (_vnf_runtime._vnf_last_visible_scrape_hash == _empty_hash
                and not force and not _snapshot_changed):
            _vnf_runtime._vnf_consecutive_unchanged_scrapes += 1
            return
        # Still push game_state once to clear stale screen_buttons
        # (e.g. main menu buttons lingering after game start), and
        # clear the canonical interaction cache so a stale act
        # can't click a button that's no longer on screen.
        _vnf_build_interactions([], set_global=True)
        # /screen owns a separate cache. An explicit empty observation
        # retires its controls too, including when text scraping is off.
        _previous_hash = _vnf_runtime._vnf_last_visible_scrape_hash
        _same_empty_content = (isinstance(_previous_hash, tuple)
            and len(_previous_hash) == 2 and _previous_hash[0] == _empty_hash[0])
        if _snapshot_available and (force or not _same_empty_content):
            _empty_screen = dict(type="screen_content", texts=[], buttons=[],
                choices=[], interactions=[], screens=list(scraped_screens),
                main_menu=bool(_at_mm), title_showing=bool(_title_flag),
                modal_screens=list(modal_screens),
                overlay_active=bool(_overlay_active),
                overlay_retained_screens=_vnf_bi_sorted(_vnf_retained_overlay_screens),
                choices_covered=_vnf_story_choice_coverage(modal_screens, _overlay_active))
            _vnf_record_restore_screen(_empty_screen, [])
            _vnf_client.push_event(_empty_screen)
        _vnf_push_game_state(all_data, per_screen, modal_screens,
                             overlay_active=_overlay_active, snapshot_texts=_snapshot_texts, playback_status=_playback_now)
        _vnf_runtime._vnf_last_visible_scrape_hash = _empty_hash
        _vnf_runtime._vnf_consecutive_unchanged_scrapes = 0
        return

    # One combined action pass owns both screen_content and game_state.
    # Keep all_data raw for native evidence; never feed transformed
    # labels and metadata back through the action pipeline.
    _action_surface = _vnf_prepare_action_surface(all_data, modal_screens, _overlay_active)
    _scrape_interactions = _action_surface["interactions"]
    option_tick = globals().get("_vnf_screen_option_tick")
    if option_tick is not None:
        advancing = _vnf_engine_entry(option_tick, _action_surface, per_screen,
            (r for s in per_screen for r in s.get("_input_controls", ())),
            bool(_at_mm or _title_flag or modal_screens
                or _overlay_active or not _snapshot_available or _timer_now), verify_option, _input_snapshot)
        if verify_option is not None:
            return advancing is True
        _action_surface["screen_option"] = bool(advancing)
    _surface_buttons = _vnf_surface_screen_buttons(_action_surface)

    # Deduplicate: only push when content actually changes.
    # Include action names in the hash so that button-state changes
    # (e.g. NullAction → real action when a save slot appears) are
    # detected even when labels stay the same. Selection-only changes
    # (Preferences toggles) must also reach the bridge's settle witness.
    btn_sigs = tuple(
        (b.get("label", ""), tuple(b.get("actions", [])),
         bool(b.get("is_selected")), bool(b.get("is_disabled") or b.get("disabled")),
         # The same button can be rebound from the preference to game state.
         b.get("playback_control") is True)
        for b in _surface_buttons
    )
    _scrape_inventory_stats = None
    _inventory_sig = ()
    _stats_sig = ()
    try:
        _scrape_inv, _scrape_stats = _vnf_capture_inventory_stats()
        _scrape_inventory_stats = (
            _scrape_inv, _scrape_stats, _vnf_time.time())
        _inventory_sig = _vnf_signature_value(_scrape_inv)
        _stats_sig = _vnf_signature_value(_scrape_stats)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    content_key = (
        _vnf_context_token(),
        (_vnf_current_menu_context[0] or {}).get("req_id"),
        tuple((row.get("id"), row.get("display_label"), row.get("type"),
               bool(row.get("disabled")), row.get("source"), row.get("choice_index"))
              for row in _scrape_interactions),
        tuple(all_data["texts"]),
        tuple(_vnf_bi_sorted((category, tuple(texts)) for category, texts in categorized_texts.items())),
        tuple(all_data["choices"]),
        btn_sigs,
        _inventory_sig,
        _stats_sig,
        _vnf_autoskip.resolve_value is not None,
        _vnf_autoskip.ready,
        _vnf_autoskip.resolve_owner,
        _vnf_autoskip.resolve_timeline,
        bool(_action_surface.get("screen_option")),
        bool(_at_mm),
        bool(_snapshot_available),
        # Which screens show, which owns input: equal words and controls
        # on another screen are a new surface.
        tuple(scraped_screens),
        tuple(_vnf_bi_sorted(modal_screens or ())),
        bool(_overlay_active),
        bool(_title_flag),
    )
    # Pacing changes publish current metadata, not a new screen text event.
    # Keep both parts in the dedup key so unchanged pacing also backs off.
    content_hash = (_vnf_bi_hash(content_key), (_playback_sig, _input_sig, _visual_sig, _timer_id))
    _new_bindings = _VNF_NATIVE_DICT_TYPE((row["id"], row.get("binding_revision"))
        for row in _scrape_interactions if row.get("source") in ("button", "input"))
    _old_bindings = getattr(_vnf_runtime, "last_scan_bindings", None)
    _vnf_runtime.last_scan_bindings = _new_bindings
    # The shortcuts below publish game_state alone: only for content
    # whose screen_content was published, so the two never disagree. A
    # scrape cut short after it noted its content publishes it again.
    if content_hash[0] != getattr(_vnf_runtime, "published_surface_key", None):
        _vnf_runtime._vnf_last_visible_scrape_hash = None
    if content_hash == _vnf_runtime._vnf_last_visible_scrape_hash:
        _vnf_runtime._vnf_consecutive_unchanged_scrapes += 1
        # Same words: no story row, except the question of a
        # screen awaited now that was not awaited before (`show screen
        # door with dissolve`, then a pause loop). This still records
        # the awaited showings, and a new interaction (a screen of the
        # same words and buttons answered and awaited again) is a fresh
        # decision game_state must publish.
        _vnf_emit_prompt_story(per_screen, modal_screens, all_data["texts"], _text_sources,
                               set(_vnf_last_scrape_text_pairs))
        _new_showing = (_vnf_current_interaction()
                        != getattr(_vnf_runtime, "published_interaction", None))
        # Build the first stable projection to catch metadata refinements,
        # but don't send another identical full state.
        if (_vnf_runtime._vnf_consecutive_unchanged_scrapes == 1 or _new_showing
                or force or _snapshot_changed or _old_bindings != _new_bindings):
            _vnf_push_game_state(all_data, per_screen, modal_screens,
                                 overlay_active=_overlay_active,
                                 inventory_stats=_scrape_inventory_stats,
                                 snapshot_texts=_snapshot_texts, playback_status=_playback_now, action_surface=_action_surface,
                                 refinement=not (force or _snapshot_changed or _old_bindings != _new_bindings))
        return
    _vnf_runtime._vnf_consecutive_unchanged_scrapes = 0
    _previous_hash = _vnf_runtime._vnf_last_visible_scrape_hash
    _vnf_runtime._vnf_last_visible_scrape_hash = content_hash
    if (isinstance(_previous_hash, tuple) and len(_previous_hash) == 2
            and _previous_hash[0] == content_hash[0]):
        _vnf_emit_prompt_story(per_screen, modal_screens, all_data["texts"], _text_sources,
                               set(_vnf_last_scrape_text_pairs))
        _vnf_push_game_state(all_data, per_screen, modal_screens,
                             overlay_active=_overlay_active,
                             inventory_stats=_scrape_inventory_stats,
                             snapshot_texts=_snapshot_texts, playback_status=_playback_now, action_surface=_action_surface)
        return

    # Delta text: emit only texts not already in the previous scrape.
    # This prevents NVL-style cumulative text from snowballing — each
    # event contains only the NEW lines, not the full history.
    # Panel screens (modals + registered blocking overlays) are exempt:
    # their body is a snapshot of live state, so a panel re-opened with
    # the same tile labels must still report its CURRENT body instead of
    # collapsing to whatever is new on the screens underneath.
    _panel_tags = _vnf_panel_text_tags(
        per_screen, modal_screens,
        _vnf_overlay_screens, _vnf_passive_overlay_screens)
    _prev_pairs = set(_vnf_last_scrape_text_pairs)
    _prev_texts_set = set(p[1] for p in _vnf_last_scrape_text_pairs)
    # Use delta if we have previous data and the delta is non-empty;
    # otherwise fall back to full texts (e.g. first scrape or scene change).
    _emit_texts = _vnf_scrape_emit_texts(
        all_data["texts"], _text_sources, _prev_texts_set, _panel_tags)
    _vnf_last_scrape_text_pairs[:] = _vnf_scrape_text_pairs(
        all_data["texts"], _text_sources)

    # Detect user-initiated screen changes.
    # Builtin sets: on Ren'Py 6.99 a store set (sets.Set) takes no
    # operator with a frozenset, and the difference below raised.
    _cur_screens = _vnf_bi_frozenset(scraped_screens)
    _prev_screens = _vnf_runtime._vnf_last_scraped_screens
    _screens_changed = (_cur_screens != _prev_screens
                        and _prev_screens)
    _vnf_runtime._vnf_last_scraped_screens = _vnf_bi_frozenset(_cur_screens)

    _shim_age = (_vnf_clock() - _vnf_runtime._vnf_last_shim_action_time
                 if _vnf_runtime._vnf_last_shim_action_time is not None else 0.0)
    _user_screen_change = (
        _screens_changed
        and _shim_age > 1.0
        and _vnf_runtime._vnf_last_shim_action_time is not None
        and _vnf_mouse.is_user_active())

    ev = dict(
        type="screen_content",
        visual_view=getattr(_vnf_runtime, "visual_view", None),
        texts=_emit_texts,
        buttons=[],
        interactions=[],
        screens=scraped_screens,
        main_menu=bool(_at_mm), title_showing=bool(_title_flag),
        choices_covered=_vnf_story_choice_coverage(modal_screens, _overlay_active),
        modal_screens=list(modal_screens),
    )
    if all_data["choices"]:
        ev["choices"] = all_data["choices"]
    if _surface_buttons:
        # Strip private keys: _displayable/_action_obj are live
        # Ren'Py objects — json falls back to str() on them from
        # the async push thread, shipping repr junk to the bridge.
        ev["buttons"] = [
            {k: v for k, v in b.items() if not k.startswith("_")}
            for b in _surface_buttons
        ]
    if _scrape_interactions:
        ev["interactions"] = [
            {k: v for k, v in itr.items()
             if k not in ("choice_index",)}
            for itr in _scrape_interactions
        ]
    if modal_screens:
        ev["modal_screens"] = modal_screens
        ev["text_sources"] = _text_sources
        # Include friendly names for modal screens if registered.
        if _vnf_screen_display_names:
            _sdn = {}
            for _ms in modal_screens:
                _dn = _vnf_screen_display_names.get(_ms)
                if _dn:
                    _sdn[_ms] = _dn
            if _sdn:
                ev["screen_names"] = _sdn
    # Include full registered-overlay text even for passive overlays. The
    # text channel and the input-blocking flag are deliberately independent.
    _ov_texts = []
    _ov_texts_by_screen = {}
    _ov_screens = []
    _ov_generations = {}
    # Retention is a registration contract, not a visibility property.
    # Keep hidden registered contributors explicit so a rollback can
    # preserve their delivered-row ownership until they reopen.
    _ov_retained = _vnf_bi_sorted(_vnf_retained_overlay_screens)
    for _osd in per_screen:
        if _osd["_tag"] in _vnf_overlay_screens:
            _ov_tag = _osd["_tag"]
            _osd_texts = _osd.get("texts", [])
            _ov_screens.append(_ov_tag)
            _ov_texts_by_screen[_ov_tag] = list(_osd_texts)
            if _osd_texts:
                _ov_texts.extend(_osd_texts)
            if _osd.get("_overlay_generation") is not None:
                _ov_generations[_ov_tag] = _vnf_text(
                    _osd["_overlay_generation"])
            elif (_ov_tag not in _vnf_retained_overlay_screens
                    and _osd.get("_screen_instance") is not None):
                _ov_generations[_ov_tag] = "instance:" + _vnf_text(
                    _osd["_screen_instance"])
    if _ov_screens:
        ev["overlay_texts"] = _ov_texts
        ev["overlay_texts_by_screen"] = _ov_texts_by_screen
        # Consumers use this stable contributor list to distinguish panel
        # replacement from unrelated screen churn (notify, choice, HUD).
        ev["overlay_screens"] = _ov_screens
        if _ov_generations:
            ev["overlay_generations"] = _ov_generations
        # Additive presentation hint: which of the visible contributors
        # own the whole surface. Absent means "layer the rows over the
        # scene", which is what every unmodified mod still gets.
        _ov_modal = _vnf_visible_modal_overlay_tags(
            per_screen, _vnf_modal_overlay_screens)
        if _ov_modal:
            ev["modal_overlay_screens"] = _ov_modal
    if _ov_retained:
        ev["overlay_retained_screens"] = _ov_retained
    if _overlay_active:
        ev["overlay_active"] = True
        ev["active_overlays"] = _active_overlays
    if categorized_texts:
        ev["categorized_texts"] = categorized_texts
    if _user_screen_change:
        _added = _cur_screens - _prev_screens
        _removed = _prev_screens - _cur_screens
        ev["user_initiated"] = True
        if _added:
            ev["screens_added"] = _vnf_bi_sorted(_added)
        if _removed:
            ev["screens_removed"] = _vnf_bi_sorted(_removed)
        _vnf_log(u"User screen change: +{} -{}".format(
            list(_added) if _added else "[]",
            list(_removed) if _removed else "[]"))

    # Include button category registry so the formatter knows how
    # to render game-specific categories.
    if _vnf_button_categories:
        ev["button_categories"] = dict(_vnf_button_categories)

    _vnf_record_restore_screen(ev, all_data["texts"])

    # When scrape_screens is enabled, push full screen_content (texts + buttons).
    # Main-menu pages have no live story callback to supply their text.
    # Keep their text visible even when gameplay screen scraping is disabled.
    if vnf_player.scrape_screens or ev.get("main_menu", False):
        _vnf_client.push_event(ev)
    elif _snapshot_available or ev.get("buttons"):
        _vnf_client.push_event(dict(
            type="screen_content",
            texts=[],
            buttons=ev.get("buttons", []),
            screens=ev.get("screens", []),
            main_menu=ev.get("main_menu", False),
            _buttons_only=True,
            choices_covered=ev["choices_covered"],
            modal_screens=ev["modal_screens"],
        ))

    # Modal screen text: push new text from modal screens (dialog,
    # confirm, etc.) and from the awaited called screen as a transcript
    # event so wait() can surface it. screen_content is stateful
    # (overwrite, not in transcript), so without this the message text
    # of call_screen popups is invisible.
    # Once per showing: a self-changing prompt body is surface text.
    _vnf_emit_prompt_story(per_screen, modal_screens, all_data["texts"], _text_sources, _prev_pairs)
    _vnf_runtime.published_surface_key = content_hash[0]  # screen_content is out.

    # Push game_state with post-transform interactions, stats, inventory.
    _vnf_push_game_state(all_data, per_screen, modal_screens,
                         overlay_active=_overlay_active,
                         inventory_stats=_scrape_inventory_stats,
                         snapshot_texts=_snapshot_texts, playback_status=_playback_now, action_surface=_action_surface)

    # --- Orphan choice detection ---
    # If the scraper sees ChoiceReturn buttons but the shim has no
    # active request, the bridge lost the pending_request (desync).
    # Auto-resync by re-pushing the menu context.  The anomaly is
    # only surfaced when resync raises — transient orphans at
    # screen transitions (old choice resolved, new one about to be
    # pushed) self-heal and shouldn't alarm the dashboard.
    if _vnf_runtime._vnf_orphan_skip_next:
        # Previous tick fired resync; skip this one so Menu.execute
        # for the incoming menu has a chance to finalize the new
        # request_id before we re-evaluate.
        _vnf_runtime._vnf_orphan_skip_next = False
    else:
        _has_choice_btns = (not _action_surface["choices_covered"] and _vnf_bi_any(
            not a.get("hidden") and not a.get("caption") and
            (a.get("source") == "choice" or "ChoiceReturn" in a.get("actions", []))
            for a in _action_surface["actions"]))
        if (_has_choice_btns
                and not _action_surface.get("publication_refused")
                and _vnf_request.request_id is None
                and _vnf_deferred_choice[0] is None
                and _vnf_current_menu_context[0] is not None):
            _orphan_now = _vnf_clock()
            if (_vnf_runtime._vnf_orphan_resync_last is None
                    or _orphan_now - _vnf_runtime._vnf_orphan_resync_last > 2.0):
                _vnf_runtime._vnf_orphan_resync_last = _orphan_now
                _vnf_runtime._vnf_orphan_skip_next = True
                _vnf_log("Orphan choice detected — auto-resync")
                try:
                    _vnf_cmd_resync("resync", None)
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception as _oe:
                    _vnf_log("Auto-resync failed: %s" % (
                        _vnf_text(_oe),))
                    _vnf_fire_anomaly({
                        "type": "orphaned_choice_screen",
                        "message": u"auto-resync failed: {}".format(
                            _vnf_text(_oe))})

    if vnf_player.debug:
        _vnf_log(u"Visible screen scrape: {} texts, {} choices, {} buttons from {}".format(
            len(all_data["texts"]), len(all_data["choices"]),
            len(all_data["buttons"]), scraped_screens))

def _vnf_visible_scrape_interact_callback():
    """Interact callback — scrape visible screens for text content."""
    try:
        # This callback is registered before the rollback observer below.
        # Observe here too so game_resumed reaches the bridge before the
        # first restored screen snapshot can look like fresh output.
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        _vnf_resume_parent_menu()
        _vnf_scrape_visible_screens()
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if vnf_player.debug:
            _vnf_tb_module.print_exc()

_vnf_visible_scrape_interact_callback = _vnf_observer_hook(_vnf_visible_scrape_interact_callback)
if not _vnf_is_renpy6:
    if _vnf_visible_scrape_interact_callback not in renpy.config.interact_callbacks:
        _vnf_register_engine_callback("interact_callbacks", _vnf_visible_scrape_interact_callback)

# -------------------------------------------------------------------------
# 9. Game Lifecycle -- start / end detection
# -------------------------------------------------------------------------

def _vnf_quit_callback():
    """Ren'Py calls this for both process exit and utter restart."""
    _vnf_pref_shutdown()
    exception = _vnf_sys_mod.exc_info()[1]
    restarting = exception is not None and isinstance(exception, renpy.game.UtterRestartException)
    if vnf_player.enabled and not restarting:
        _vnf_finish_quit(True, "process_exiting")
        _vnf_client.quitting = True
        _vnf_log("Game quit detected.")
        _vnf_client.notify_process_exiting("quit")
    _vnf_runtime.poll_shutdown.set()
    for worker in list(_vnf_runtime.poll_workers.values()):
        _vnf_close_poll_socket(worker)
    _vnf_retire_request_poll()
    if restarting:
        # Close workers before Ren'Py clears their store globals. The
        # replacement init reclaims the same reservation with the same PID.
        _vnf_runtime.poll_shutdown.set()
        _vnf_command_poll_gen[0] = None
        _vnf_request.request_id = None
        _vnf_client._closed = True
        for condition_name in ("_outbox_condition", "_screenshot_outbox_condition"):
            condition = getattr(_vnf_client, condition_name, None)
            if condition is not None:
                with condition:
                    getattr(condition, "notify_all", condition.notifyAll)()
        for worker in (_vnf_runtime.poll_workers.get("command", {}).get("thread"),
                       _vnf_runtime.poll_workers.get("action", {}).get("thread"),
                       getattr(_vnf_client, "_outbox_worker_thread", None),
                       getattr(_vnf_client, "_screenshot_worker_thread", None)):
            if worker is not None and worker is not _vnf_threading.current_thread():
                worker.join(4.0)
        # This engine hook runs BEFORE the next init -990 block.
        renpy.savelocation.init = _vnf_runtime._vnf_engine_save_location_init

_vnf_quit_callback = _vnf_observer_hook(_vnf_quit_callback, always=True)
if hasattr(renpy.config, "quit_callbacks"):
    _vnf_register_engine_callback("quit_callbacks", _vnf_quit_callback)
else:
    # Ren'Py 6 has no quit callback. Its main() finally shuts down save
    # locations after QuitException has escaped game execution. Ordinary
    # save-location reconfiguration must not announce a process exit.
    _vnf_original_save_location_quit = _vnf_save_original(
        "savelocation.quit", renpy.savelocation, "quit")
    def _vnf_save_location_quit_wrapper(*args, **kwargs):
        result = _vnf_original_save_location_quit(*args, **kwargs)
        if isinstance(_vnf_sys_mod.exc_info()[1], renpy.game.QuitException):
            _vnf_quit_callback()
        return result
    renpy.savelocation.quit = _VNFPublicCallable(_vnf_save_location_quit_wrapper,
        "renpy.savelocation.quit", _vnf_original_save_location_quit)

# After-load state sync: when a save is loaded, the bridge is reset
# but the game resumes mid-interaction.  Push a screen scrape so the
# client sees the current state (buttons, text) immediately.
def _vnf_state_lifetimes():
    """Mutable owners: operation state is released by its receipt owner,
    interaction state by its call frame, process state never by a load.
    Only timeline observations have unconditional fresh defaults here.
    """
    return {
        "story": {"_vnf_label_history": (), "_vnf_visited_progress_nodes": ()},
        "runtime": {
            "_vnf_active_choices": ("interaction", None),
            "_vnf_auto_advance_active": ("process", None),
            "rewind_hold": ("timeline", None),
            "menu_rollback_points": ("process", None),
            "rewind_nonce": ("operation", None),
            # Published rows and noted interactions by rollback entry
            # outlive rollbacks and loads; a new game clears them. The panel
            # baseline is per timeline.
            "story_marks": ("process", None),
            "story_interactions": ("process", None),
            "story_loaded_unknown": ("process", None),
            "story_mark_panel": ("timeline", None),
            "pause_panels": ("timeline", None),
            "story_mark_screen_step": ("timeline", None),
            "rollback_log_snapshot": ("process", None),
            "fast_skipped_rows": ("timeline", None),
            "_vnf_screenshot_pending": ("timeline", None),
            "_vnf_screenshot_capture_active": ("operation", None),
            "mouse_event_claims": ("process", None),
            "layout_names_failed": ("process", None),
            "screen_depth_warned": ("process", False),
            "_vnf_auto_advance_last_what": ("timeline", None),
            "_vnf_auto_advance_say_time": ("timeline", None),
            "_vnf_back_pending": ("operation", None),
            "_vnf_button_observation_focus_applied": ("operation", None),
            "_vnf_button_observation_start": ("operation", None),
            "_vnf_button_observation_target": ("operation", None),
            "button_outline_displayable": ("process", None),
            "choice_outline_widget": ("timeline", None),
            "choice_outline_owner": ("timeline", None),
            "native_hover_widget": ("timeline", None),
            "style_prefix_methods": ("process", None),
            "key_dispatch_events": ("process", None),
            "_vnf_choice_pre_resolve_steps": ("interaction", None),
            "_vnf_choice_pre_sets": ("interaction", None),
            "_vnf_command_signal_time": ("process", None),
            "_vnf_consecutive_unchanged_scrapes": ("timeline", 0),
            "_vnf_current_interactions": ("interaction", None),
            "_vnf_diag_state_vars": ("process", None),
            "_vnf_engine_save_location_init": ("process", None),
            "_vnf_gameplay_seen": ("process", None),
            "_vnf_story_observed": ("process", None),
            "_vnf_agent_title_return": ("process", None),
            "utter_restart_return": ("process", None),
            "resync_read": ("operation", None),
            "command_dispatch": ("operation", None),
            "adapter_ending_events": ("process", None),
            "pause_scopes": ("interaction", _VNF_NATIVE_LIST_TYPE),
            "_vnf_interaction_aliases": ("interaction", None),
            "_vnf_interaction_raw_refs": ("interaction", None),
            "_vnf_decision_point_ids": ("interaction", None),
            "_vnf_last_context": ("timeline", None),
            "_vnf_last_title_context": ("timeline", None),
            "_vnf_last_save_permission": ("timeline", None),
            "_vnf_last_context_time": ("timeline", None),
            "_vnf_last_inventory": ("timeline", None),
            "_vnf_last_scrape_time": ("timeline", None),
            "_vnf_last_scraped_screens": ("timeline", None),
            "_vnf_last_shim_action_time": ("process", None),
            "_vnf_last_stats": ("timeline", None),
            "_vnf_last_visible_scrape_hash": ("timeline", None),
            "published_surface_key": ("timeline", None),
            "_vnf_last_snapshot_texts": ("timeline", None),
            "_vnf_launch_file_note": ("process", None),
            "_vnf_load_attempt": ("operation", None),
            "_vnf_menu_wrapper_active": ("interaction", None),
            "_vnf_native_action_queue": ("operation", None),
            "_vnf_native_menu_entries": ("operation", None),
            "_vnf_old_max_default": ("process", None),
            "_vnf_original_savedir": ("process", None),
            "ignored_save_locations": ("process", None),
            "private_savedir": ("process", None),
            "private_location": ("process", None),
            "ignored_save_locations_noted": ("process", None),
            "_vnf_orphan_resync_last": ("process", None),
            "_vnf_orphan_skip_next": ("process", None),
            "_vnf_overlay_active_instance_tags": ("process", None),
            "_vnf_overlay_instance_serial": ("process", None),
            "screen_option": ("interaction", None),
            "_vnf_pending_click": ("operation", None),
            "_vnf_pending_click_action": ("operation", None),
            "_vnf_pipeline_shared": ("process", None),
            "_vnf_progress_interpreter": ("process", None),
            "_vnf_request_snapshots": ("operation", None),
            "_vnf_restore": ("operation", None),
            "_vnf_restored_story_origin": ("operation", None),
            "_vnf_synthetic_input_req": ("timeline", None),
            "synthetic_input_publications": ("timeline", None),
            "input_field_evidence": ("timeline", None),
            "input_unproven_declaration": ("timeline", None),
            "active_menu_serial": ("interaction", None),
            "choice_viewport_cache": ("interaction", None),
            "adapter_settings": ("process", None),
            "adapter_api_failures": ("process", None),
            "adapter_hook_failures": ("process", None),
            "shim_launch_credential": ("process", None),
            "action_binding_types": ("process", None),
            "agent_action_depth": ("operation", 0),
            "agent_action_urls": ("operation", None),
            "agent_action_scope": ("operation", None),
            "prompt_action": ("process", None),
            "prompt_told": ("timeline", None),
            "interaction_serial": ("process", None),
            "interact_core": ("process", None),
            "context_interactions": ("process", None),
            "published_interaction": ("timeline", None),
            "hyperlink_defaults": ("process", None),
            "input_discovery_types": ("process", None),
            "key_route_types": ("process", None),
            "key_route_prelude": ("process", None),
            "key_periodic_types": ("process", None),
            "key_route_functions": ("process", None),
            "key_action_contracts": ("process", None),
            "slider_methods": ("process", None),
            "drag_methods": ("process", None),
            "drag_function_type": ("process", None),
            "drag_function_call": ("process", None),
            "drag_button_unfocus_function": ("process", None),
            "drag_default_joined": ("process", None),
            "drag_default_joined_function": ("process", None),
            "drag_actions": ("interaction", None),
            "drag_operation": ("operation", None),
            "drag_render_pending": ("operation", None),
            "drag_frame_serial": ("process", None),
            "drag_backend_ready": ("process", None),
            "drag_initialized": ("process", None),
            "drag_initialization_failure": ("process", None),
            "drag_ledger": ("operation", None),
            "drag_deferred_cleanup": ("operation", None),
            "drag_originals": ("process", None),
            "drag_hooks": ("process", None),
            "drag_pygame": ("process", None),
            "drag_mouse": ("process", None),
            "drag_sdk8": ("process", None),
            "drag_sdk6": ("process", None),
            "drag_core_code": ("process", None),
            "drag_event_type": ("process", None),
            "drag_pointer_types": ("process", None),
            "drag_interaction_serial": ("process", None),
            "drag_containment_failure": ("process", None),
            "drag_original_fingerprints": ("process", None),
            "drag_hook_fingerprints": ("process", None),
            "drag_core_fingerprint": ("process", None),
            "key_matchers": ("process", None),
            "keymap_list_type": ("process", None),
            "key_event_frame": ("interaction", None),
            "key_actions": ("interaction", None),
            "native_dismiss_type": ("process", None),
            "native_dismiss_event": ("process", None),
            "native_button_event": ("process", None),
            "native_dismiss_focused": ("process", None),
            "native_dismiss_types": ("process", None),
            "native_dismiss_binding": ("interaction", None),
            "hyperlink_bindings": ("interaction", None),
            "hyperlink_layout_pending": ("interaction", None),
            "timer_clocks": ("timeline", None),
            "timer_blocked": ("timeline", None),
            "timer_exemptions": ("timeline", None),
            "timed_tree": ("interaction", None),
            # If() branch observations bound to timers of this timeline.
            "if_branches": ("timeline", None),
            "timer_if_alternatives": ("timeline", None),
            "ending_functions": ("timeline", None),
            "native_dismiss_scope": ("operation", None),
            "slider_actions": ("interaction", None),
            "action_binding_recovery_functions": ("process", None),
            "bare_input_function": ("process", None),
            "bare_input_code": ("process", None),
            "bare_input_wrapper_code": ("process", None),
            "native_input_scope": ("operation", None),
            "action_binding_serial": ("process", None),
            "action_binding_rows": ("timeline", None),
            "action_binding_counts": ("process", None),
            "command_result_cache": ("process", None),
            "command_result_lock": ("process", None),
            "selection_style_cache": ("process", None),
            "observer_failures": ("process", None),
            "command_result_order": ("process", None),
            "display_say_payload": ("interaction", None),
            "character_text": ("timeline", None),
            "say_owner": ("interaction", None),
            "last_say_text": ("timeline", None),
            "say_serial": ("process", None),
            "say_scripted": ("timeline", True),
            "rollback_serial": ("process", 0),
            "rollback_observed_serial": ("process", 0),
            "extend_scope": ("timeline", None),
            "nvl_display": ("timeline", None),
            "nvl_row_says": ("timeline", None),
            "last_story": ("timeline", None),
            "visual_view": ("timeline", None),
            "visual_say": ("timeline", None),
            "visual_candidate": ("timeline", None),
            "visual_scene_wait": ("timeline", None),
            "visual_scene_followup": ("timeline", None),
            "drawing_empty_window": ("interaction", None),
            "visual_hook_stack": ("interaction", None),
            "layer_caption_states": ("timeline", None),
            "notification_observation": ("timeline", None),
            "notify_calls": ("timeline", 0),
            "transient_text_shown": ("timeline", None),
            "label_callbacks": ("process", None),
            "engine_callbacks": ("process", None),
            "label_dispatch_stack": ("process", ()),
            "decision_context": ("interaction", None),
            "called_screen_owner": ("operation", None),
            "decision_context_serial": ("process", 0),
            "quit_nonce": ("process", None),
            "quit_started": ("process", False),
            "last_scan_bindings": ("interaction", None),
            "menu_serial": ("process", None),
            "menu_context": ("interaction", None),
            "ast_menu_scope": ("timeline", None),
            "suspended_menus": ("interaction", None),
            "menu_records": ("interaction", None),
            "poll_shutdown": ("process", None),
            "poll_lock": ("process", None),
            "poll_workers": ("process", None),
            "poll_enabled_token": ("process", None),
            "request_poll_owner": ("operation", None),
            "timeline_serial": ("process", None),
            "native_command_pending": ("operation", None),
            "click_render_pending": ("operation", None),
            "last_game_state_signature": ("timeline", None),
            "target_hover_claim": ("operation", None),
            "suspended_target_hovers": ("operation", None),
            "command_poll_epoch": ("process", None),
            "after_load_synced_log": ("process", None),
            "owned_launch_id": ("process", None),
            "preference_claims": ("process", None),
            "preference_stamps": ("process", None),
            "progress_graph": ("process", None),
            "rollforward_resume_pending": ("operation", None),
            "rewind_interact_scope": ("operation", None),
            "pending_command_held": ("operation", None),
        },
        "boxes": {
            "_vnf_6x_ic_poll": ("process", None),
            "_vnf_6x_last_poll": ("process", 0.0),
            "_vnf_6x_scrape_last": ("process", None),
            "_vnf_6x_ctx_last": ("process", None),
            "_vnf_afm_cleared": ("process", False),
            "_vnf_action_metadata_log_after": ("process", 0.0),
            "_vnf_afm_intentionally_off": ("process", False),
            "_vnf_command_poll_gen": ("process", None),
            "_vnf_command_signaled": ("process", False),
            "_vnf_current_menu_context": ("timeline", None),
            "_vnf_debug_log_path": ("process", None),
            "_vnf_deferred_choice": ("timeline", None),
            "_vnf_error_screen_visible": ("process", False),
            "_vnf_fast_forward_saved_box": ("process", None),
            "_vnf_filled_input_screen": ("timeline", None),
            "_vnf_loop_check_count": ("process", 0),
            "_vnf_loop_last_interact": ("process", None),
            "_vnf_loop_warned": ("process", False),
            "_vnf_nvl_watch_first_fp": ("interaction", None),
            "_vnf_nvl_watch_last_len": ("interaction", 0),
            "_vnf_pending_vis_check": ("timeline", None),
            "_vnf_poller_timer_tick": ("process", None),
            "_vnf_raw_menu_items": ("interaction", None),
            "_vnf_rollback_resume_seen": ("process", False),
            "_vnf_screen_input_key": ("timeline", None),
            "_vnf_screen_input_owner": ("timeline", None),
            "_vnf_screen_input_context": ("timeline", None),
            "_vnf_screen_input_tag": ("timeline", None),
            "_vnf_screen_input_widget": ("timeline", None),
            "_vnf_screenshot_last_hash": ("process", None),
            "_vnf_screenshot_last_push": ("process", None),
            "_vnf_shim_resolved_flag": ("timeline", False),
            "_vnf_turbo_pause_patch": ("process", None),
        },
        # Native boxes retained by the command/capture owners. Their own
        # completion and NVL baselining paths reset them; never bulk-clear
        # a queued command or an in-progress capture during a timeline reset.
        "native_boxes": {
            "_vnf_pending_command_box": ("operation", None),
            "_vnf_sys_mod._vnf_pending_menu_caption": ("interaction", None),
            "_vnf_sys_mod._vnf_nvl_added_since_watch": ("interaction", 0),
            "_vnf_sys_mod._vnf_nvl_tracker_page_fp": ("interaction", None),
            "_vnf_sys_mod._vnf_nvl_done_tracker_depth": ("interaction", 0),
            "_vnf_sys_mod._vnf_nvl_add_merge_suppressed": ("interaction", 0),
            "_vnf_sys_mod._vnf_nvl_capture_reset_epoch": ("process", 0),
            "_vnf_sys_mod._vnf_rollback_pending": ("operation", False),
        },
        "collections": {
            "_vnf_call_owners_seen": "process",
            "_vnf_shim_advance_contexts": "timeline",
            "_vnf_say_owners_seen": "process",
            "_VNF_DRAG_ENGINE_SOURCES": "process",
            "_vnf_config_defaults": "process",
            "_vnf_last_scrape_text_pairs": "timeline",
            "_vnf_prompt_bodies_shown": "timeline",
            "_vnf_progress_checkers": "process",
            "_VNF_QUOTE_MAP": "process",
            "_vnf_screen_transforms": "process",
            "_vnf_input_control_transforms": "process",
            "_vnf_menu_augmenters": "process",
            "_vnf_action_transforms": "process",
            "_vnf_screen_display_names": "process",
            "_vnf_timer_descriptions": "process",
            "_vnf_timer_exempt_screens": "process",
            "_vnf_text_follows_rules": "process",
            "_vnf_overlay_screens": "process",
            "_vnf_passive_overlay_screens": "process",
            "_vnf_retained_overlay_screens": "process",
            "_vnf_modal_overlay_screens": "process",
            "_vnf_visual_screens": "process",
            "_vnf_overlay_instance_state": "overlay-owner",
            "_vnf_menu_screens": "process",
            "_vnf_button_categories": "process",
            "_vnf_info_blocks": "process",
            "_vnf_screen_section_depths": "process",
            "_vnf_alias_providers": "process",
            "_VNF_SCREEN_CATEGORIES": "process",
            "_VNF_CLI_COMMAND_NAMES": "process",
            "_VNF_CLI_VERBS": "process",
            "_vnf_diag_state": "process",
            "_vnf_anomaly_callbacks": "process",
            "_vnf_event_hooks": "process",
            "_vnf_menu_hooks": "process",
            "_vnf_command_handlers": "process",
            "_VNF_BUILTIN_COMMANDS": "process",
            "_vnf_command_causal_boundaries": "process",
            "_vnf_command_capabilities": "process",
            "_vnf_nvl_callback_occurrences": "capture-owner",
            "_vnf_nvl_prepublished_callbacks": "capture-owner",
            "_vnf_last_dialogue_push": "dialogue-owner",
            # Owned by the progress baseline helpers (start, load and
            # rollback outside a replay), never by the generic reset.
            "_vnf_progress_emitted": "progress-owner",
            "_vnf_progress_unknown": "progress-owner",
            "_vnf_ending_edges_open": "progress-owner",
            "_vnf_progress_label_reach": "progress-owner",
            "_VNF_VISIBLE_SCRAPE_SKIP": "process",
            "_vnf_flow_rules": "process",
        },
        "owners": {
            "_vnf_request": "interaction",
            "_vnf_autoskip": "interaction",
            "_vnf_preresolve": "operation",
            "_vnf_mouse": "process",
            "_vnf_scroll": "interaction",
            "_vnf_exception": "process",
        },
    }

def _vnf_reset_timeline_state(reason):
    if getattr(_vnf_runtime, "quit_nonce", None) is not None:
        _vnf_finish_quit(False, "quit_cancelled")
    # Literal reasons, so the host's reason table can check each one.
    _vnf_drag_retire("drag_load" if reason == "load" else "drag_rollback" if reason == "rollback"
                     else "drag_start", retained=False)
    _vnf_runtime.drag_deferred_cleanup[:] = []
    # Finish/cancel through the existing receipt owners before forgetting
    # observations. Never bulk-reset Back/Load or queued native commands.
    _vnf_cancel_button_observation(reason)
    if reason == "load" or getattr(_vnf_runtime, "_vnf_synthetic_input_req", None):
        _vnf_clear_active_request()
    _vnf_autoskip.clear_resolve()
    _vnf_autoskip.resolved_flag = False
    drop_republish = getattr(globals().get("_vnf_client"), "drop_republish", None)
    if drop_republish is not None:
        drop_republish()  # Never resend a held sample into the new timeline.
    if reason in ("load", "rollback"):
        # Loads and rollbacks abandon the narration read before them. New
        # scene captures must not be anchored to that old story id. Keep
        # the anchor across title/start boundaries, where ending narration
        # still needs it.
        visual_client = globals().get("_vnf_client")
        if visual_client is not None:
            visual_client._visual_last_story_id = None
    if reason == "load":
        # A load keeps the record of published rows and noted
        # interactions: only rows filed under entries of the log in play
        # are ever quoted or counted, so rows of an abandoned branch stay
        # out, while a save that shares entries with this process (made
        # before a rewind or a later load) still finds its own rows. Of
        # the loaded entries this process did not see interact, it is
        # unknown whether they showed an interaction (see
        # _vnf_rollback_landing and _vnf_rollback_came_back).
        counts = getattr(_vnf_runtime, "story_interactions", None) or {}
        try:
            log = renpy.game.log
            present = [_vnf_story_entry_key(entry) for entry in list(log.log) + [log.current]]
            unknown = _VNF_NATIVE_LIST_TYPE(key for key in present if not counts.get(key))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            unknown = None
        _vnf_runtime.story_loaded_unknown = unknown
    elif reason == "start":
        # The kept line belongs to the previous run: the title may follow
        # it, a new game's frames may not (see _vnf_capture_screenshot).
        visual_client = globals().get("_vnf_client")
        if visual_client is not None:
            visual_client._visual_title_story_id = getattr(visual_client, "_visual_last_story_id", None)
        # A new story: no row of the last one lies before its first step.
        _vnf_runtime.story_marks = None
        _vnf_runtime.story_interactions = None
        _vnf_runtime.story_loaded_unknown = None
    _vnf_runtime.pause_panels = None
    _vnf_runtime.timeline_serial += 1
    # Equal dialogue after a timeline boundary is a new occurrence, not
    # the prior menu's redisplay. Keep this native cache's fixed shape.
    _vnf_last_dialogue_push[:] = [None, None, 0.0]
    rows = _vnf_state_lifetimes()
    for name, (scope, default) in rows["runtime"].items():
        if scope == "timeline":
            setattr(_vnf_runtime, name, default)
    for name, (scope, default) in rows["boxes"].items():
        if scope == "timeline":
            globals()[name][0] = default
    for name, scope in rows["collections"].items():
        if scope == "timeline":
            collection = globals()[name]
            if isinstance(collection, _VNF_NATIVE_SET_TYPE):
                collection.clear()
            else:
                collection[:] = []
    if reason in ("load", "rollback"):
        # The panel shown next is the restored one (_vnf_note_story_mark).
        _vnf_runtime.story_mark_panel = "restored"

def _vnf_after_load_callback():
    if not vnf_player.enabled:
        return
    # One sync per loaded log: the transfer watchdog may already have
    # finished this load when a slow game after_load label returns.
    _loaded_log = getattr(getattr(renpy, "game", None), "log", None)
    if _loaded_log is not None and getattr(_vnf_runtime, "after_load_synced_log", None) is _loaded_log:
        return
    _vnf_runtime.after_load_synced_log = _loaded_log
    _vnf_runtime.command_poll_epoch = None
    try:
        # A fault in these resets must not skip the load's terminal
        # receipt below; it used to leave the load pending forever.
        try:
            _vnf_cancel_unexecuted_native_actions("load")
            _vnf_reset_timeline_state("load")
            _vnf_mouse.sync()
            _vnf_commit_pending_menu_caption()
            _vnf_baseline_nvl_capture_state()
            _vnf_reset_overlay_instance_generations()
            if hasattr(vnf_player, "auto_advance"):
                if vnf_player.auto_advance:
                    _vnf_enable_auto_advance()
                else:
                    _vnf_disable_auto_advance()
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as _reset_error:
            _vnf_log(u"After-load reset failed: {}".format(_vnf_text(_reset_error)))
        _vnf_log("After-load sync: scraping visible screens")
        # Native UI loads do not pass through _vnf_cmd_load and therefore do
        # not reset the bridge. Explicitly retire any terminal latch and stale
        # state from the abandoned timeline while preserving its transcript.
        _restore = _vnf_restore_for_loaded_log()
        _restore["begun"] = True
        try:
            _ctx = renpy.game.context()
            _stack = _ctx.return_stack
            if _stack:
                _vnf_runtime._vnf_restored_story_origin = (_ctx, _stack[-1], len(_stack) - 1)
        except Exception:
            _vnf_runtime._vnf_restored_story_origin = None
        _resume = dict(type="game_resumed", reason="load", timestamp=_vnf_time.time(),
                       restore_id=_restore["restore_id"])
        if _restore.get("command_nonce") is not None:
            _resume["command_nonce"] = _restore["command_nonce"]
        _vnf_client.push_event_sync(_resume)
        # The bridge discarded the prior timeline's context, even when the
        # restored scene is also in_game. Republish on the next rendered frame.
        _vnf_runtime._vnf_gameplay_seen = True
        # A load starts a new baseline for the ending heuristic.
        _vnf_runtime._vnf_story_observed = 0
        _vnf_runtime._vnf_agent_title_return = False
        # The loaded statement re-executes with renpy.game.after_rollback set
        # (unfreeze rolls back onto the restored checkpoint), so the story
        # entry observers would otherwise report a second, spurious rollback
        # resume on top of this load resume. The first post-load interaction
        # clears the flag and re-arms the edge for genuine rollbacks.
        _vnf_rollback_resume_seen[0] = True
        _vnf_runtime.rollback_observed_serial = getattr(_vnf_runtime, 'rollback_serial', 0)
        try:
            if _vnf_is_renpy6 and bool(_vnf_sys_mod._vnf_rollback_pending[0]):
                _vnf_sys_mod._vnf_rollback_pending[0] = False
        except Exception:
            pass
        # Clear scrape hash so the scrape isn't deduped against
        # whatever was on screen before the load.
        # Push inventory/stats so the client has full context.
        _vnf_publish_resume_progress()
        # Scrape screens on the next interact (can't scrape immediately
        # because the display tree may not be built yet after load).
        # We rely on the interact callback already registered.

    finally:
        _vnf_runtime.command_poll_epoch = _VNF_NATIVE_OBJECT_TYPE()

_vnf_after_load_callback = _vnf_observer_hook(_vnf_after_load_callback)

def _vnf_in_engine_after_load():
    """Whether any context is still executing the engine's _after_load label.

    Its callbacks run inside that label; one of them may hold an
    interaction (in a called context or not) for as long as it likes.
    """
    try:
        label = renpy.game.script.lookup("_after_load")
        names = _VNF_NATIVE_LIST_TYPE(node.name for node in label.block)
        return _vnf_bi_any(getattr(context, "current", None) in names
                           for context in renpy.game.contexts)
    except Exception:
        return False

def _vnf_load_transfer_watchdog():
    """Finish a load the engine applied whose after-load hook never ran.

    The engine runs config.after_load_callbacks in one block, so an
    earlier game callback that raises skips ours, and the load's receipt
    stayed pending with no deadline.
    """
    attempt = getattr(_vnf_runtime, "_vnf_load_attempt", None)
    if (attempt is None or attempt.get("retired") or not attempt.get("transferred")
            or attempt.get("transferred_at") is None):
        return
    log = getattr(getattr(renpy, "game", None), "log", None)
    if log is None or attempt.get("log") is not log:
        return
    if _vnf_clock() - attempt["transferred_at"] < 5.0:
        return
    if _vnf_in_engine_after_load():
        return  # A game callback before ours may still be showing a prompt.
    _vnf_log("Load applied without the after-load hook; finishing it")
    _vnf_after_load_callback()

_register_periodic(_vnf_load_transfer_watchdog, 0.5)
# An isolated launch: the class-level guard keeps every save private at
# once; this tidies the store a game added to and tells the agent once.
_register_periodic(_vnf_keep_saves_private, 1.0)
# Every save this process writes carries this slot's tag in a shared
# save store: registered after the game's own init, kept like the others.
_vnf_register_engine_callback("save_json_callbacks", _vnf_tag_save_json)
if hasattr(renpy.config, "after_load_callbacks"):
    _vnf_register_engine_callback("after_load_callbacks", _vnf_after_load_callback)
else:
    # 6.99.4 has no callback list, but enters the engine-owned _after_load
    # label after every UI or remote load. Chain the existing label hook.
    def _vnf_legacy_after_load(label, *args, **kwargs):
        if label == "_after_load":
            _vnf_after_load_callback()
    _vnf_register_label_callback(_vnf_legacy_after_load)

# Ren'Py 6 clears game.after_rollback before periodic callbacks begin.
# Count native rollback requests, then let the first watcher tick baseline
# the restored NVL page. The log hook also covers public functions cached
# by game actions before this init block installs the public wrapper.
if (not hasattr(_vnf_sys_mod, "_vnf_rollback_pending")
        or _vnf_bi_type(_vnf_sys_mod._vnf_rollback_pending)
        is not _VNF_NATIVE_LIST_TYPE):
    # A list literal in store code is a RevertableList. Keeping that on
    # sys does not help: rollback still reverts its mutation before the
    # periodic watcher can observe it. Copy from a tuple into the native
    # JSON-list type captured before Ren'Py shadows ``list``.
    _vnf_sys_mod._vnf_rollback_pending = _VNF_NATIVE_LIST_TYPE((False,))
_vnf_rollback_pending = _vnf_sys_mod._vnf_rollback_pending
_vnf_original_rollback = _vnf_save_original(
    "rollback", renpy.exports, "rollback")
_vnf_previous_rollback_wrapper = getattr(
    _vnf_sys_mod, "_vnf_rollback_wrapper", None)

def _vnf_record_rollback_restart(exc, before, snapshot=None):
    if getattr(_vnf_runtime, "rollback_serial", 0) == before:
        # 8.4+ requests rollback before rollback_core sets after_rollback.
        # Use the engine class, never the name of an arbitrary game error.
        _rollback_module = _vnf_sys_mod.modules.get("renpy.rollback")
        _rollback_exception = getattr(_rollback_module, "RollbackException", None)
        _rollback_requested = (
            isinstance(_rollback_exception, _vnf_bi_type)
            and isinstance(exc, _rollback_exception))
        _restart = _vnf_bi_any(isinstance(cls, _vnf_bi_type) and isinstance(exc, cls)
                       for cls in (getattr(renpy.game, 'RestartContext', None),
                                   getattr(renpy.game, 'RestartTopContext', None)))
        # These engine restart exceptions leave a completed native rollback
        # even when abnormal=False suppresses the after_rollback flag.
        if _rollback_requested or _restart:
            _vnf_runtime.rollback_serial = getattr(_vnf_runtime, "rollback_serial", 0) + 1
            # The log as it stood before, for this rollback's landing.
            _vnf_runtime.rollback_log_snapshot = (_vnf_runtime.rollback_serial, snapshot)
            # A real rollback supersedes any earlier forward intent.
            _vnf_runtime.rollforward_resume_pending = False
            if (_vnf_is_renpy6
                    and bool(getattr(renpy.game, "after_rollback", False))):
                _vnf_sys_mod._vnf_rollback_pending[0] = True

def _vnf_wrap_log_rollback(original):
    def rollback(self, *args, **kwargs):
        # This position is shared by all supported SDKs. Loading an old
        # log can invoke rollback(on_load=True); it is a load boundary.
        on_load = kwargs.get("on_load", args[4] if len(args) > 4 else False)
        before = getattr(_vnf_runtime, "rollback_serial", 0)
        snapshot = None if on_load else _vnf_rollback_log_snapshot(self)
        try:
            return original(self, *args, **kwargs)
        except BaseException as exc:
            if not on_load:
                _vnf_record_rollback_restart(exc, before, snapshot)
            raise
    # Keep a real descriptor and the native method name for SDK method
    # pickling. During disabled play/reload, call the original directly.
    return _vnf_guard_hook(rollback, original)

_vnf_rollback_log_type = getattr(getattr(renpy, "python", None), "RollbackLog", None)
if _vnf_rollback_log_type is not None:
    _vnf_rollback_log_type.rollback = _vnf_wrap_log_rollback(_vnf_save_original(
        "RollbackLog.rollback", _vnf_rollback_log_type, "rollback"))
    for _vnf_load_method, _vnf_load_wrapper in (
            ("unfreeze", _vnf_wrap_load_unfreeze),
            ("load_failed", _vnf_wrap_load_failed)):
        if callable(getattr(_vnf_rollback_log_type, _vnf_load_method, None)):
            setattr(_vnf_rollback_log_type, _vnf_load_method,
                _vnf_load_wrapper(_vnf_save_original(
                    "RollbackLog." + _vnf_load_method,
                    _vnf_rollback_log_type, _vnf_load_method)))

def _vnf_rollback_wrapper(*args, **kwargs):
    before = getattr(_vnf_runtime, "rollback_serial", 0)
    try:
        return _vnf_original_rollback(*args, **kwargs)
    except BaseException as exc:
        # A native log hook may already have counted this same unwind.
        _vnf_record_rollback_restart(exc, before)
        raise

_vnf_rollback_wrapper._vnf_owned_rollback_wrapper = True
_vnf_rollback_wrapper = _VNFPublicCallable(_vnf_rollback_wrapper, "renpy.rollback", _vnf_original_rollback)
_vnf_sys_mod._vnf_rollback_wrapper = _vnf_rollback_wrapper

def _vnf_patch_renpy6_rollback_keymaps():
    # Keymaps on later engines also capture the original function during
    # init. Every native entry must contribute to the same rollback count.
    try:
        _underlays = getattr(renpy.config, "underlay", ())
    except Exception:
        return
    for _underlay in _underlays:
        try:
            _keymap = getattr(_underlay, "keymap", None)
            if not _vnf_is_mapping(_keymap):
                continue
            _action = _keymap.get("rollback")
            if (_action is _vnf_original_rollback
                    or _action is _vnf_previous_rollback_wrapper
                    or bool(getattr(
                        _action, "_vnf_owned_rollback_wrapper", False))):
                _keymap["rollback"] = _vnf_rollback_wrapper
        except Exception:
            continue

renpy.exports.rollback = _vnf_rollback_wrapper
renpy.rollback = _vnf_rollback_wrapper
_vnf_patch_renpy6_rollback_keymaps()

def _vnf_wrap_roll_forward_core(original):
    """Record native key/button roll-forward only when the engine accepts it."""
    def roll_forward_core(*args, **kwargs):
        # None or an exception is not a completed roll-forward. The engine
        # returns its checkpoint value (including False/0) on success.
        _vnf_runtime.rollforward_resume_pending = False
        result = original(*args, **kwargs)
        if result is not None:
            _vnf_runtime.rollforward_resume_pending = True
        return result
    return _VNFPublicCallable(roll_forward_core, "renpy.roll_forward_core", original)

_vnf_original_roll_forward_core = _vnf_save_original(
    "roll_forward_core", renpy.exports, "roll_forward_core")
renpy.exports.roll_forward_core = _vnf_wrap_roll_forward_core(_vnf_original_roll_forward_core)
renpy.roll_forward_core = renpy.exports.roll_forward_core

# Rewind landings come from the shim's own record of what it published,
# not from the engine's dialogue history: that holds only say lines, so on
# a step that shows text drawn some other way (a terminal row, an overlay)
# its last entry is an older line. Each row the engine thread publishes is
# filed under the rollback log entry running when it was published.

def _vnf_story_entry_key(entry):
    """A rollback log entry's identity: its identifier (6.99.12+), else the entry."""
    identifier = getattr(entry, "identifier", None)
    return entry if identifier is None else identifier

def _vnf_readable_line(raw_who, raw_what):
    """A published row as {who, what}, or None when it has no text.

    Rows are published as plain text already; only whitespace is evened
    out and a long line shortened.
    """
    what = _vnf_stringify(raw_what) or u""
    what = u" ".join(what.split())
    if not what:
        return None
    if len(what) > 300:
        what = what[:297] + u"..."
    who = _vnf_stringify(raw_who) or u""
    who = u" ".join(who.split())
    return _VNF_NATIVE_DICT_TYPE(who=who or None, what=what)

def _vnf_note_story_mark(event, request=False):
    """File a published story row, or a decision (request), under the
    rollback log entry running now. The client calls it for what the
    engine thread publishes: only that thread runs story statements.
    The splashscreen and the title are not story.

    One row per thing a step shows: a row already filed under the step
    (a restored line or menu published again, a reissued request) is not
    filed again. A real repeat is a new statement, so a new entry.

    Passive overlay rows (a terminal scrollback) arrive as whole panels in
    screen_content; only the rows a panel gained are new. A shorter panel
    that is the start of the last one is a stale scrape, as the bridge
    reads it. After a load or rollback the first panel is the restored
    one: it is taken as the baseline, not as new rows. A screen's text
    (screen_text) counts at its step's first publication only: rollback
    restores that, not what a click changed on the screen later.
    """
    try:
        if (not renpy.game.context().rollback or getattr(renpy.store, "main_menu", False)
                or _vnf_in_engine_startup()):
            return  # A menu context, the title or the splash: no story step.
        entry = getattr(renpy.game.log, "current", None)
        if entry is None:
            return
        key = _vnf_story_entry_key(entry)
        kind = event.get("type")
        lines = []
        if request:
            # A menu's caption travels in its request, not as narration:
            # it is the row that step shows. Without one, a decision.
            caption = u" ".join(_vnf_stringify(item.get("label")) or u""
                                for item in (event.get("full_items") or ())
                                if hasattr(item, "get") and item.get("is_caption"))
            lines.append(_vnf_readable_line(None, caption))
        elif kind in ("dialogue", "narration"):
            lines.append(_vnf_readable_line(event.get("character") if kind == "dialogue" else None,
                                            event.get("text")))
            owner = getattr(_vnf_runtime, "say_owner", None)
            if (lines[0] is not None and owner is not None and owner.get("interactive")
                    and owner.get("context") is renpy.game.context()):
                # A line that waits for a click: the first one of a step
                # is what the step shows when a rollback restarts it.
                lines[0]["waits"] = True
        elif kind == "screen_text":
            lines.extend(_vnf_readable_line(None, text) for text in (event.get("texts") or ()))
        elif kind == "screen_content" and "overlay_texts" in event and not event.get("overlay_active"):
            panel = tuple(text for text in (_vnf_stringify(text) for text in event.get("overlay_texts") or ())
                          if text and text.strip())
            previous = getattr(_vnf_runtime, "story_mark_panel", None)
            if previous == "restored":
                # The first panel after a load or rollback is the
                # restored one: the baseline, not new rows.
                _vnf_runtime.story_mark_panel = panel
                return
            previous = previous or ()  # A panel the story opens: its rows are new.
            if len(panel) < len(previous) and previous[:len(panel)] == panel:
                return
            _vnf_runtime.story_mark_panel = panel
            if panel == previous:
                return
            overlap = _vnf_bi_min(len(previous), len(panel))
            while overlap and previous[len(previous) - overlap:] != panel[:overlap]:
                overlap -= 1
            lines.extend(_vnf_readable_line(None, text) for text in panel[overlap:])
        if request and lines[0] is not None:
            request = False  # The caption row stands for the decision.
        lines = [line for line in lines if line is not None or request]
        if not lines:
            return
        if kind == "screen_text":
            if getattr(_vnf_runtime, "story_mark_screen_step", None) == key:
                return
            _vnf_runtime.story_mark_screen_step = key
        marks = getattr(_vnf_runtime, "story_marks", None)
        if marks is None:
            marks = _vnf_runtime.story_marks = _VNF_NATIVE_LIST_TYPE()
        def shown(line):
            return None if line is None else (line.get("who"), line.get("what"))
        filed = [shown(line) for mark_key, line in marks if mark_key == key]
        for line in lines:
            if shown(line) not in filed:
                marks.append((key, line))
        if len(marks) > 1024:
            del marks[:len(marks) - 1024]  # Bounded; the oldest go first.
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass  # A landing without its row names nothing.

def _vnf_rollback_log_snapshot(log):
    """The log before a rollback, oldest first: (entry key, counted a checkpoint)."""
    try:
        return _VNF_NATIVE_LIST_TYPE(
            (_vnf_story_entry_key(entry),
             bool(getattr(entry, "hard_checkpoint", getattr(entry, "checkpoint", False))))
            for entry in list(log.log))
    except Exception:
        return None

def _vnf_story_shown_before():
    """Did this story publish a row or a decision before the step running now?

    Only rows filed under entries of the log in play count: the record
    also keeps rows of branches a load or rollback left.
    """
    try:
        log = renpy.game.log
        current = _vnf_story_entry_key(log.current)
        present = [_vnf_story_entry_key(entry) for entry in list(log.log)]
    except Exception:
        return False
    return _vnf_bi_any(key != current and key in present
                       for key, _line in (getattr(_vnf_runtime, "story_marks", None) or ()))

def _vnf_count_entry_interaction(context, pause=None):
    """Count each ui.interact call under the rollback log entry running it.

    Lines, menus, prompts, screens and pauses interact through
    ui.interact; a transition (a with statement, the window hiding
    before a screen) does not, and a rollback replays without it. Nor
    does a timed pause count: after a rollback it passes at once.

    Only where rollback runs (not in a game menu or at the title). A
    rollback restarts the game at the start of an entry it removed and
    runs on to the first interaction that waits: a checkpoint the game
    set with no interaction under it is no such place (see
    _vnf_rollback_landing), and the counts the removed entries held tell
    whether the game stops before the interaction it was rewound from
    (see _vnf_rollback_came_back).
    """
    try:
        if not getattr(context, "rollback", False) or getattr(renpy.store, "main_menu", False):
            return
        if pause is not None and _vnf_pause_is_timed(pause):
            return
        log = renpy.game.log
        key = _vnf_story_entry_key(log.current)
    except Exception:
        return
    counts = getattr(_vnf_runtime, "story_interactions", None)
    if counts is None:
        counts = _vnf_runtime.story_interactions = _VNF_NATIVE_DICT_TYPE()
    counts[key] = counts.get(key, 0) + 1
    if len(counts) > 512:
        try:
            present = [_vnf_story_entry_key(entry) for entry in list(log.log)] + [key]
        except Exception:
            return
        for old in list(counts):
            if old not in present:
                del counts[old]  # Bounded: entries the log no longer holds.

def _vnf_rollback_removed_keys():
    """The log entries the rollback being reported removed, oldest first, or None."""
    held = getattr(_vnf_runtime, "rollback_log_snapshot", None)
    if not held or held[0] != getattr(_vnf_runtime, "rollback_observed_serial", None) or held[1] is None:
        return None
    try:
        present = [_vnf_story_entry_key(entry) for entry in list(renpy.game.log.log)]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None
    keys = [key for key, _counted in held[1]]
    start = len(keys)
    while start and keys[start - 1] not in present:
        start -= 1
    return keys[start:]

def _vnf_rollback_came_back():
    """Did the rollback being reported come straight back where it started?

    The game restarts at the first entry the rollback removed and runs on
    until it stops for input; nothing in between stops it. So it comes
    back to the interaction it was rewound from exactly when that was the
    only interaction the removed entries held, under the entry the rewind
    left (a timed pause the rewind interrupted is none): a defeat page
    shown after the last checkpoint. Two prompts or lines of one statement, a hub
    screen called again with no line between passes, or any earlier
    interaction mean the game stops before it, one step back. An entry
    whose interactions are unknown (from a loaded save) claims nothing.
    """
    removed = _vnf_rollback_removed_keys()
    if not removed:
        return False
    unknown = getattr(_vnf_runtime, "story_loaded_unknown", None) or ()
    if _vnf_bi_any(key in unknown for key in removed):
        return False
    counts = getattr(_vnf_runtime, "story_interactions", None) or {}
    return counts.get(removed[-1], 0) == 1 and _vnf_bi_sum(counts.get(key, 0) for key in removed) == 1

def _vnf_rollback_landing():
    """Where the rollback being reported landed, from the published rows.

    One rule picks every row a landing quotes: the rollback hook kept the
    log as it stood before, and only rows filed under an entry of that log
    may be quoted, in the log's order (rows of one entry in the order they
    were published). Rows of an abandoned branch (published before a load
    of an earlier save) are under entries that log does not hold.

    The entries the rollback removed are the log's tail; the restored step
    runs from the first of them through the first that counted a
    checkpoint at an interaction. A checkpoint the game set with no
    interaction under it does not stop the restored story: timed pauses
    and transitions pass at once after a rollback, so it runs on to the
    next interaction that waits, at the latest the step the rewind left.
    The step shows what it showed at its first interaction: its first
    line that waited for a click (one statement can say several), else
    its last row (a menu's caption, a terminal row). A step
    that showed a decision (a menu, an input) but no row shows the last
    row before it in the log. A step with neither names nothing: its text
    may have been published late, under a later step, or never. Context
    either side: the row before the landing row in the log, and the row
    after it among the removed entries. A part the log cannot establish
    is left out. The removed entries leave the record; the rows of the
    restored step stay, filed under the entry running now.
    """
    # Rollbacks observed together are reported one by one; the snapshot
    # belongs to the last of them only.
    held = getattr(_vnf_runtime, "rollback_log_snapshot", None)
    if not held or held[0] != getattr(_vnf_runtime, "rollback_observed_serial", None):
        return None
    _vnf_runtime.rollback_log_snapshot = None
    marks = getattr(_vnf_runtime, "story_marks", None)
    if held[1] is None or marks is None:
        return None
    try:
        log = renpy.game.log
        present = [_vnf_story_entry_key(entry) for entry in list(log.log)]
        current = _vnf_story_entry_key(log.current)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None
    snapshot = held[1]
    keys = [key for key, _counted in snapshot]
    start = len(snapshot)
    while start and keys[start - 1] not in present:
        start -= 1
    interacted = getattr(_vnf_runtime, "story_interactions", None) or {}
    stop = start
    # The step ends at its first counted checkpoint at an interaction.
    # An entry a load brought in without a noted interaction may have
    # shown one in the run that saved it: it ends the step too.
    unknown = getattr(_vnf_runtime, "story_loaded_unknown", None) or ()
    while stop < len(snapshot) - 1 and not (
            snapshot[stop][1] and (interacted.get(keys[stop]) or keys[stop] in unknown)):
        stop += 1
    # (log position, publication order, row): None rows are decisions.
    quotable = _vnf_bi_sorted((keys.index(key), order, line)
                              for order, (key, line) in enumerate(marks) if key in keys)
    rows = [item for item in quotable if item[2] is not None]
    own = [item for item in rows if start <= item[0] <= stop]
    waits = [item for item in own if item[2].get("waits")]
    if own:
        at = waits[0] if waits else own[-1]
    elif _vnf_bi_any(start <= item[0] <= stop for item in quotable):
        earlier = [item for item in rows if item[0] < start]
        at = earlier[-1] if earlier else None
    else:
        at = None
    landing = None
    if at is not None:
        landing = _VNF_NATIVE_DICT_TYPE(who=at[2].get("who"), what=at[2]["what"])
        before = [item for item in rows if item[:2] < at[:2]]
        if before:
            landing["before"] = _VNF_NATIVE_DICT_TYPE(who=before[-1][2].get("who"), what=before[-1][2]["what"])
        after = [item for item in rows if item[:2] > at[:2] and item[0] >= start]
        if after:
            landing["after"] = _VNF_NATIVE_DICT_TYPE(who=after[0][2].get("who"), what=after[0][2]["what"])
    # The restored step's rows are filed under the entry running it too;
    # showing them again there adds no copy. The removed entries keep
    # theirs (and their noted interactions): no log in play holds them,
    # but a save made before this rewind does, and loading it quotes
    # them again.
    marks.extend((current, item[2]) for item in own)
    if len(marks) > 1024:
        del marks[:len(marks) - 1024]  # Bounded; the oldest go first.
    return landing

def _vnf_finish_rollback_resume():
    _poll_scope = _vnf_capture_request_poll_boundary()
    _vnf_runtime.command_poll_epoch = None
    try:
        _vnf_cancel_unexecuted_native_actions("rollback")
        _vnf_reset_timeline_state("rollback")
        # A player's own rollback has no command; an agent rewind's is used once.
        _nonce = getattr(_vnf_runtime, "rewind_nonce", None)
        _vnf_runtime.rewind_nonce = None
        _vnf_runtime.rewind_hold = _VNF_NATIVE_DICT_TYPE(
            context=renpy.game.context(), claimed=False, nonce=_nonce,
            returned=_nonce is not None and _vnf_rollback_came_back(),
            serial=getattr(_vnf_runtime, "rollback_observed_serial", 0))
        # On legacy engines the watcher can first see the rollback
        # inside ui.interact, after the owning wrapper has entered.
        _vnf_claim_interact_rewind_hold()
        _vnf_pref_sync_auto_advance()
        _vnf_mouse.sync()
        _vnf_commit_pending_menu_caption()
        _vnf_baseline_nvl_capture_state()
        _vnf_reset_overlay_instance_generations()
        _vnf_runtime._vnf_restore = None
        _vnf_runtime._vnf_restored_story_origin = None
        _resumed = dict(type="game_resumed", reason="rollback", timestamp=_vnf_time.time())
        if _nonce is not None:
            # The agent's rewind that landed here: the bridge keeps this
            # landing on that command, up to the frame held for it.
            _resumed["rewind_nonce"] = _nonce
        _landing = _vnf_rollback_landing()
        if _landing is not None:
            _resumed["landed_after"] = _landing
        _vnf_client.push_event_sync(_resumed)
        _vnf_publish_resume_progress()

    finally:
        _vnf_runtime.command_poll_epoch = _VNF_NATIVE_OBJECT_TYPE()
        _vnf_rearm_request_poll_boundary(_poll_scope)

# Native log rollback, public rollback and keymaps share one counter.
# after_rollback is not a boundary: display_say restores it on {nw} lines,
# and roll-forward can set it too. Observe accepted calls before arming the
# restored statement, without deriving another call from that engine flag.
_vnf_rollback_resume_seen = _VNF_NATIVE_LIST_TYPE([False])
def _vnf_observe_rollback_resume():
    if not vnf_player.enabled:
        return
    serial = getattr(_vnf_runtime, "rollback_serial", 0)
    observed = getattr(_vnf_runtime, "rollback_observed_serial", 0)
    if serial > observed:
        _vnf_rollback_resume_seen[0] = True
        _vnf_sys_mod._vnf_rollback_pending[0] = False
        _vnf_runtime.rollforward_resume_pending = False
        while getattr(_vnf_runtime, "rollback_observed_serial", 0) < serial:
            # Retire this attempt before any reporting/cleanup can fail.
            # A later observer must not reset the same timeline again.
            _vnf_runtime.rollback_observed_serial = getattr(
                _vnf_runtime, "rollback_observed_serial", 0) + 1
            _vnf_finish_rollback_resume()
        return
    if getattr(_vnf_runtime, "rollforward_resume_pending", False):
        _vnf_runtime.rollforward_resume_pending = False

def _vnf_rollback_resume_interact_callback():
    _vnf_engine_entry(_vnf_observe_rollback_resume)

_vnf_rollback_resume_interact_callback = _vnf_observer_hook(_vnf_rollback_resume_interact_callback)
if not _vnf_is_renpy6:
    if (_vnf_rollback_resume_interact_callback
            not in renpy.config.interact_callbacks):
        _vnf_register_engine_callback("interact_callbacks",
            _vnf_rollback_resume_interact_callback)

# Also register an atexit handler as a safety net.
def _vnf_atexit(_client=_vnf_client):
    # Old callbacks survive an utter restart, but their globals do not.
    if _client._closed:
        return
    _vnf_pref_shutdown()
    try:
        if vnf_player.enabled:
            _vnf_client.notify_process_exiting("process_exit")
    except Exception:
        pass

_vnf_atexit_module.register(_vnf_atexit)

# -------------------------------------------------------------------------
# 10. Notify bridge that the mod is loaded
# -------------------------------------------------------------------------

if vnf_player.enabled:
    # Request a slot from the bridge for this game instance.
    # Must happen before reset_bridge() so the reset targets our slot.
    _vnf_slot_assigned = _vnf_client.assign_slot(
        disable_on_failure=True,
        retry_window=(8.0 if vnf_player._launch_id else 0.0))

    if _vnf_slot_assigned:
        # Reset the bridge to clear any stale state (pending commands,
        # actions, transcript) from a previous game cycle.  Without this
        # the game can pick up old "start" or "auto_advance_on" commands
        # left over from a prior run and enter a restart loop.
        _vnf_client.reset_bridge(carry_story=(
            getattr(_vnf_runtime, "utter_restart_return", None) is not None))
        _vnf_clear_active_request()
        _vnf_pending_vis_check[0] = None
        _vnf_afm_cleared[0] = False
        _vnf_afm_intentionally_off[0] = False
        _vnf_last_scrape_text_pairs[:] = []
        _vnf_prompt_bodies_shown[:] = []
        _vnf_pending_command_box[0] = None

        _vnf_client.push_event_sync(dict(
            type="mod_loaded",
            pid=_vnf_os.getpid(),
            config=dict(
                auto_advance=vnf_player.auto_advance,
                auto_advance_delay=vnf_player.auto_advance_delay,
                allow_user_override=vnf_player.allow_user_override,
                screenshot_enabled=vnf_player.screenshot_enabled,
                see_visuals=vnf_player.see_visuals,
            ),
        ))
        _vnf_log("vnflight shim loaded (bridge reset). Bridge: " + vnf_player.bridge_url)
        _vnf_publish_utter_restart_return()

    # All supported engines acquire on a worker. Their existing engine
    # dispatch paths remain separate (R6 periodic, newer screen timers).
        _vnf_command_poll_stop = False
        _vnf_command_poll_gen[0] = _VNF_NATIVE_OBJECT_TYPE()
        _vnf_start_poll_worker("command")
        _vnf_log("Command poll background thread started.")

# -------------------------------------------------------------------------
# Done with hook installation!
# -------------------------------------------------------------------------

