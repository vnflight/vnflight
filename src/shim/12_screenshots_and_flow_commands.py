# -*- coding: utf-8 -*-
# -------------------------------------------------------------------------
# 6. Screenshot Capture
# -------------------------------------------------------------------------

# Throttle state for screenshot pushes (shared across ALL callers so
# the interaction/scene-change paths are gated uniformly).
#   [0] = timestamp of the last PUSH (or dedup-skip that went quiet)
_vnf_screenshot_last_push = _VNF_NATIVE_LIST_TYPE([None])
#   [0] = md5 hexdigest of the last pushed frame's bytes
_vnf_screenshot_last_hash = _VNF_NATIVE_LIST_TYPE([None])

def _vnf_frame_dims(native, box):
    """Frame size: inside the screenshot_size box with the frame's own
    aspect ratio (None = full size), and never more pixels than one
    screenshot event can carry to the bridge. The box is a maximum: a
    box larger than the game window keeps the window's own size.

    An engine PNG (zlib level 0) is about 4 bytes a pixel; 22 MiB of
    them keep the base64 event inside the bridge's 32 MiB request bound
    with room for its other fields.
    """
    max_pixels = 22 * 1024 * 1024 // 4
    w, h = _vnf_bi_max(1, int(native[0])), _vnf_bi_max(1, int(native[1]))
    scale = 1.0
    if box is not None:
        scale = _vnf_bi_min(1.0, float(box[0]) / w, float(box[1]) / h)
    scale = _vnf_bi_min(scale, (float(max_pixels) / (w * h)) ** 0.5)
    return (_vnf_bi_max(1, int(_vnf_bi_round(w * scale))), _vnf_bi_max(1, int(_vnf_bi_round(h * scale))))

def _vnf_mark_screenshot(surface, marks):
    """Draw on a private copy only. A stale binding never labels a new widget."""
    try:
        rects = _vnf_focus_rectangles(last_draw=True)
        width, height = surface.get_size()
        sx = float(width) / renpy.config.screen_width
        sy = float(height) / renpy.config.screen_height
        image = surface.copy()
        badged = _VNF_NATIVE_DICT_TYPE()
        dark, light = (12, 24, 38, 255), (88, 247, 234, 255)
        for row in _vnf_runtime._vnf_current_interactions:
            key = row["id"]
            mark = marks["rows"].get(key)
            if (not mark or row.get("disabled") or row.get("binding_revision") != mark[0]
                    or not _vnf_act_decision_is_current(marks, row)):
                continue
            if row.get("source") == "choice":
                menu = _vnf_current_menu_context[0]
                if not menu or not _vnf_menu_is_current(menu):
                    continue
                widget = menu.get("pictured", {}).get(row["choice_index"])
            else:
                ref = _vnf_runtime._vnf_interaction_raw_refs.get(key)
                widget = ref[0] if ref else None
            rect = rects.get(_vnf_bi_id(widget))
            if not rect:
                continue
            x, y, right, bottom = rect
            x, y, right, bottom = int(x*sx), int(y*sy), int(right*sx), int(bottom*sy)
            for inset, color in enumerate((dark, light)):
                l, t, w, h = x+inset, y+inset, right-x-2*inset, bottom-y-2*inset
                if w > 0 and h > 0:
                    image.fill(color, (l, t, w, 1))
                    image.fill(color, (l, t+h-1, w, 1))
                    image.fill(color, (l, t, 1, h))
                    image.fill(color, (l+w-1, t, 1, h))
            # A tiny bitmap alphabet keeps this out of game styles, font
            # loading, text interpolation and the engine's render tree.
            letters = u"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ .-"
            glyphs = ("75557 26227 71747 71717 55711 74717 74757 71111 75757 75717 "
                      "25755 65656 34443 65556 74647 74644 34553 55755 72227 11152 "
                      "55655 44447 57755 57555 25552 65644 25573 65655 34216 72222 "
                      "55557 55552 55775 55255 55222 71247 00000 00002 00700").split()
            text = mark[1].upper()
            scale = _vnf_bi_max(2, height // 220)
            w, h = (4*len(text)+1)*scale, 7*scale
            if (w > width // 3 or _vnf_bi_any(c not in letters for c in text)):
                continue
            # Outside small targets, inside the corner on large ones.
            bx = _vnf_bi_max(0, _vnf_bi_min(x, width-w))
            by = y
            if right-x < 2*w or bottom-y < 3*h:
                if right+w <= width:
                    bx = right
                elif x >= w:
                    bx = x-w
                elif y >= h:
                    by = y-h
            if rect in badged:
                # Alternate clicks and full-screen image buttons can
                # share a rectangle. Pack further badges from the right.
                bx = _vnf_bi_max(0, badged[rect]-w)
                by = bottom-h if bottom-y >= 2*h else bottom
                badged[rect] = bx-scale
            else:
                badged[rect] = right
            by = _vnf_bi_max(0, _vnf_bi_min(by, height-h))
            image.fill(light, (bx, by, w, h))
            for i, char in enumerate(text):
                for j, bits in enumerate(glyphs[letters.index(char)]):
                    for col in (0, 1, 2):
                        if int(bits) & (4 >> col):
                            image.fill(dark, (bx+(4*i+1+col)*scale, by+(1+j)*scale, scale, scale))
        return image
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        _vnf_log(u"Screenshot marks unavailable: {}".format(_vnf_text(_vnf_tb_module.format_exc())))
        return surface

def _vnf_legacy_screenshot_bytes(size, marks=None):
    """Capture on the render thread without taking ownership of save thumbnails."""
    size = _vnf_validate_setting("screenshot_size", size)
    _iface = renpy.game.interface
    if not getattr(_iface, "started", False) or getattr(_iface, "surftree", None) is None:
        return None
    # Ren'Py 7.4.0 dropped draw.screenshot's fullscreen_video argument;
    # screenshot_to_bytes (the modern path) only arrived in 7.4.5.
    if _vnf_renpy_version >= (7, 4):
        _surface = renpy.display.draw.screenshot(_iface.surftree)
    else:
        _surface = renpy.display.draw.screenshot(_iface.surftree, _iface.fullscreen_video)
    _native = tuple(_surface.get_size())
    _dims = _vnf_frame_dims(_native, size)
    if _dims != _native:
        # R6's native scaler can corrupt software-renderer screenshots.
        # SDL scales the readback using its actual pixel format and pitch.
        # Keep this independent of the game's save-thumbnail buffers.
        import pygame_sdl2 as _ss_pygame
        _surface = _ss_pygame.transform.smoothscale(_surface, _dims)
    # Encode this one readback, full size included. The legacy encoder
    # mispacks 32-bit surfaces without alpha as RGB: give it explicit
    # RGBA, including an opaque alpha channel.
    import io as _ss_io
    _surface = _surface.convert_alpha()
    _buffer = _ss_io.BytesIO()
    try:
        if marks:
            _surface = _vnf_mark_screenshot(_surface, marks)
        renpy.display.module.save_png(_surface, _buffer, 0)
        return _buffer.getvalue()
    finally:
        _buffer.close()

def _vnf_frame_png(size, marks=None):
    """The last drawn frame as PNG bytes; the game's screenshot state is untouched.

    Interface.screenshot_to_bytes would also make this frame the engine's
    screenshot_surface (what FileCurrentScreenshot draws on save/load
    screens) and reset its clear_screenshot flag. This is the same
    readback, scale and encode without those writes.
    """
    if not hasattr(renpy.exports, "screenshot_to_bytes"):
        return _vnf_legacy_screenshot_bytes(size, marks) if marks else _vnf_legacy_screenshot_bytes(size)
    _iface = getattr(getattr(renpy, "game", None), "interface", None)
    # Before the first frame is drawn there is no surftree (seen on
    # Linux at boot): no frame, no capture, no traceback.
    if (_iface is None or not getattr(_iface, "started", False)
            or getattr(_iface, "surftree", None) is None):
        return None
    _surface = renpy.display.draw.screenshot(_iface.surftree)
    _native = tuple(_surface.get_size())
    _dims = _vnf_frame_dims(_native, size)
    if _dims != _native:
        _surface = renpy.display.scale.smoothscale(_surface, _dims)
    # Some software renderers still use XRGB with the newer API.
    # The encoder otherwise reads three bytes per four-byte pixel.
    if (hasattr(_surface, "get_masks") and _surface.get_bytesize() == 4
            and not _surface.get_masks()[3]):
        _surface = _surface.convert_alpha()
    import io as _ss_io
    _buffer = _ss_io.BytesIO()
    try:
        if marks:
            _surface = _vnf_mark_screenshot(_surface, marks)
        renpy.display.module.save_png(_surface, _buffer, 0)
        return _buffer.getvalue()
    finally:
        _buffer.close()

def _vnf_visual_input_masked():
    """A masked input prompt: visual history captures and redraws wait."""
    request = globals().get("_vnf_request")
    return bool(getattr(getattr(request, "poll_scope", None), "input_masked", False)
                or (getattr(request, "input_delivery", None) or {}).get("masked"))

def _vnf_capture_screenshot(size=None, hide_gui=False, force=False, capture_id=None, triggers=None, view=None, marks=None):
    """Capture a screenshot and push it to the bridge.

    `hide_gui` is accepted for API compatibility but is currently a
    best-effort feature — Ren'Py does not expose a clean public API
    to toggle layer visibility outside of an interaction, so we fall
    back to a normal (with-GUI) screenshot when the hide fails.

    Two throttle gates keep the bridge from being saturated by the
    ~20 captures/sec that auto-advance + restart_interaction churn can
    trigger.  Both are bypassed when *force* is True (the manual
    `screenshot` command):
      1. Min-interval: skip if the last push was < screenshot_min_interval
         seconds ago.
      2. Content dedup: skip if the captured bytes match the last pushed
         frame (but still refresh the timestamp so a static screen goes
         quiet instead of re-capturing every interval).
    """
    if not vnf_player.enabled:
        return
    if not force and not vnf_player.screenshot_enabled:
        return

    # Gate 1 -- min-interval.  Applied before the (expensive) capture.
    history = getattr(vnf_player, "see_visuals", False)
    # Only the after-draw path can attach context to this actual rendered
    # frame. An on-demand capture may still read an older back buffer.
    history = bool(history and triggers)
    if history and _vnf_visual_input_masked():
        return
    owner = _vnf_presented_say() if history else None
    visual_context = ((_vnf_runtime.timeline_serial,
                       owner["serial"] if owner is not None else None) if history else None)
    visual_change = history and _vnf_bi_any(
        t in ("scene_change", "presentation_change", "initial_view", "selected_view") for t in (triggers or ()))
    if not force and not visual_change:
        try:
            _min_interval = float(getattr(
                vnf_player, "screenshot_min_interval", 1.0))
        except (TypeError, ValueError):
            _min_interval = 1.0
        if _min_interval > 0:
            if (_vnf_screenshot_last_push[0] is not None
                    and _vnf_clock() - _vnf_screenshot_last_push[0] < _min_interval):
                return

    try:
        if size is None:
            size = vnf_player.screenshot_size

        if hide_gui:
            # NOTE: Ren'Py does not provide a public API to toggle
            # layer visibility or force a re-render outside of an
            # interaction.  screenshot_to_bytes() captures the
            # back-buffer from the last completed frame, so even if
            # we hid screens the old frame (with GUI) would still be
            # captured.  We therefore take a normal screenshot and
            # log a warning so callers know the limitation.
            if vnf_player.debug:
                print("[vnflight] hide_gui screenshot requested but "
                      "not supported — capturing with GUI visible.")

        raw_bytes = _vnf_frame_png(size, marks) if marks else _vnf_frame_png(size)

        if raw_bytes:
            # Gate 2 -- content dedup.  Skip an identical frame but keep
            # the timestamp fresh so a static screen stops re-capturing.
            _digest = None
            try:
                _digest = _vnf_hashlib.md5(raw_bytes).hexdigest()
            except Exception:
                _digest = None
            previous_hash = (getattr(_vnf_client, "_visual_last_hash", None)
                             if history else _vnf_screenshot_last_hash[0])
            previous_context = getattr(_vnf_client, "_visual_last_context", None)
            # A selected view's new anchor needs its own frame, even when
            # its pixels equal the previous frame.
            if (not force and _digest is not None and _digest == previous_hash
                    and (not history or (previous_context is not None
                         and visual_context[0] == previous_context[0]
                         and (view is None or view["anchor"] == getattr(
                             _vnf_client, "_visual_last_anchor", None))))):
                _vnf_screenshot_last_push[0] = _vnf_clock()
                return
            b64 = _vnf_base64_module.b64encode(raw_bytes).decode("ascii")
            # A later automatic frame must not satisfy a lost manual upload.
            event = dict(type="screenshot", image=b64, capture_id=capture_id)
            if force:
                # The outbox never evicts this frame for automatic ones.
                event["_explicit_capture"] = True
            if history:
                visual = _VNF_NATIVE_DICT_TYPE(
                    captured_at=_vnf_clock(), timeline_serial=_vnf_runtime.timeline_serial,
                    triggers=_VNF_NATIVE_LIST_TYPE(triggers or ("manual",)))
                if owner is not None:
                    visual["say_serial"] = owner["serial"]
                last_story = getattr(_vnf_runtime, "last_story", None)
                if (getattr(_vnf_client, "_visual_last_story_id", None)
                        and _vnf_client._visual_last_story_id == getattr(
                            _vnf_client, "_visual_title_story_id", None)
                        and not getattr(getattr(renpy, "store", None), "main_menu", False)):
                    # A new game has left the title before its first line.
                    _vnf_client._visual_last_story_id = None
                if getattr(_vnf_client, "_visual_last_story_id", None):
                    visual["after_story_id"] = _vnf_client._visual_last_story_id
                elif (last_story is not None and last_story[0] == _vnf_runtime.timeline_serial
                        and last_story[1].get("story_id")):
                    visual["after_story_id"] = last_story[1]["story_id"]
                else:
                    visual["before_story"] = True
                if view is not None:
                    visual.pop("after_story_id", None)
                    visual.pop("before_story", None)
                    # A selected panel can coexist with ADV dialogue. Its
                    # text coverage does not cover the dialogue underneath.
                    # Use the completed draw's identity, including when
                    # a closing hint runs after its Say has unwound.
                    if view.get("after_story_id"):
                        visual["after_story_id"] = view["after_story_id"]
                    visual["view_anchor"] = view["anchor"]
                    visual["view_occurrence"] = view["occurrence"]
                    visual["view_kind"] = view["kind"]
                    visual["view_stage"] = view["stage"]
                    if view.get("closing") is True:
                        visual["view_closing"] = True
                event["visual"] = visual
            _vnf_client.push_event(event)
            if history:
                _vnf_client._visual_last_context = visual_context
                _vnf_client._visual_last_hash = _digest
                _vnf_client._visual_last_anchor = view["anchor"] if view is not None else None
            _vnf_screenshot_last_push[0] = _vnf_clock()
            if _digest is not None:
                _vnf_screenshot_last_hash[0] = _digest
            return True
    except Exception:
        if vnf_player.debug:
            _vnf_tb_module.print_exc()

_vnf_runtime._vnf_screenshot_pending = None
_vnf_runtime._vnf_screenshot_capture_active = False

_vnf_runtime.visual_view = None
_vnf_runtime.visual_say = None
_vnf_runtime.visual_candidate = None
_vnf_runtime.visual_scene_wait = None
_vnf_runtime.visual_scene_followup = None

def _vnf_visual_motion_signature(roots):
    """Observe rendered SDK transform values, without running game callbacks.

    Text, focus and object identity are deliberately absent. This is a
    bounded fade/slide observation, not an animation recorder.
    """
    result, seen = [], set()
    pending = [(root, (tag,)) for tag, root in roots if root is not None]
    while pending and len(seen) < 512:
        node, path = pending.pop()
        identity = _vnf_bi_id(node)
        if identity in seen:
            continue
        seen.add(identity)
        if _vnf_is_displayable(node, "Transform"):
            state = getattr(node, "state", None)
            values = tuple(getattr(state, name, None) for name in (
                "alpha", "xpos", "ypos", "xoffset", "yoffset", "zoom", "xzoom", "yzoom", "rotate"))
            result.append((path, values))
        pending.extend((child, path + (i,)) for i, child in
                       enumerate(_vnf_displayable_children(node)))
    return tuple(result)

def _vnf_visual_live_screens():
    """Presentation screens in the engine's scene lists at this draw.

    Not the last scrape: an overlay shown between scrapes is drawn, and
    moving, before the scraper sees it. NVL is observed (presence and
    transforms, never its text); say and engine chrome are not.
    """
    roots = []
    sl = renpy.exports.scene_lists()
    layers = (list(getattr(renpy.config, "bottom_layers", ()))
              + list(renpy.config.layers) + list(renpy.config.top_layers))
    for layer in layers:
        for entry in list(sl.layers.get(layer, ())):
            tag, root = entry.tag, entry.displayable
            # An `on hide` transform keeps a hidden screen drawn as
            # hide$<tag> until it ends: its fade-out is still moving.
            hiding = bool(tag) and tag.startswith("hide$")
            name = tag[5:] if hiding else tag
            if (not name or "$" in name or name in _VNF_VISIBLE_SCRAPE_SKIP or name.startswith("_")
                    or (_vnf_visual_screens.get(name) or (None,))[0] == "none"):
                continue
            screen = _vnf_native_screen_displayable(root)
            phase = getattr(screen, "phase", None)
            if (screen is None or phase == getattr(renpy.display.screen, "OLD", -1)
                    or (phase == getattr(renpy.display.screen, "HIDE", -2) and not hiding)):
                continue
            roots.append((tag, root))
    return roots

def _vnf_visual_scene_signature():
    roots = _vnf_visual_live_screens()
    return (tuple(tag for tag, root in roots), _vnf_visual_motion_signature(roots))

def _vnf_visual_followup_after_draw():
    follow = getattr(_vnf_runtime, "visual_scene_followup", None)
    if follow is None:
        return False
    now = _vnf_clock()
    if follow["timeline"] != _vnf_runtime.timeline_serial:
        _vnf_runtime.visual_scene_followup = None
        return False
    expired = now - follow["started"] >= 8.0
    if expired and not follow["moved"]:
        # A still screen schedules no draws, so the window ends at the
        # next draw. A change first seen after it is not this scene's.
        _vnf_runtime.visual_scene_followup = None
        return False
    if not expired:
        signature = _vnf_visual_scene_signature()
        if signature != follow["signature"]:
            follow.update(signature=signature, changed=now, moved=True)
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    root = frame[0] if frame is not None else None
    if (follow["moved"] and (expired or (now - follow["changed"] >= .5
            and (root is None or not _vnf_slow_text_ids(root))))):
        if _vnf_capture_screenshot(triggers=["presentation_change"]):
            _vnf_runtime.visual_scene_followup = None
            return True
        # A newly present but still transparent overlay can have identical
        # pixels. Preserve the opportunity for its later fade, without
        # retrying the same pixels on every draw.
        follow["moved"] = False
    if expired:
        _vnf_runtime.visual_scene_followup = None
        return False
    if root is not None and follow["moved"]:
        # Only a change awaiting its quiet frame needs a scheduled draw;
        # a later fade draws by itself. A still screen stays idle.
        renpy.redraw(root, .15)
    return False

def _vnf_visual_capture_possible():
    """The after-draw capture's own gate: enabled, capture on, a known mode."""
    return bool(getattr(vnf_player, "enabled", True)
                and getattr(vnf_player, "screenshot_enabled", True)
                and getattr(vnf_player, "screenshot_on", "both") in ("interaction", "scene_change", "both"))

def _vnf_visual_observe_screens(per_screen):
    """One bounded candidate for the foremost selected visible view.

    Called by the scraper. Text changes refine its anchor/readiness without
    resetting the occurrence deadline or creating another candidate.
    """
    if not getattr(vnf_player, "see_visuals", False):
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        _vnf_runtime.visual_scene_followup = None
        return
    if not getattr(vnf_player, "visual_screens", True) or not _vnf_visual_capture_possible():
        # With capture off no picture of this view can ever be taken; an
        # announced anchor would make each reply wait for it.
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        return
    selected = None
    covered = False
    for row in per_screen:
        tag = row.get("_tag")
        policy = _vnf_visual_screens.get(tag)
        if policy is None and tag in _vnf_modal_overlay_screens:
            policy = ("panel", 1, None, None, None)
        if policy is not None and policy[0] != "none":
            selected = (row, policy)
            break
        if row.get("modal"):
            # An unselected covering modal must not be photographed as the
            # selected map or terminal underneath it.
            covered = True
            break
    if selected is None:
        previous = getattr(_vnf_runtime, "visual_candidate", None)
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        if (not covered and previous is not None and previous["sent"]
                and previous["key"][0] == _vnf_runtime.timeline_serial):
            _vnf_request_screenshot("presentation_change")
        return
    row, policy = selected
    try:
        revision = policy[3](row) if policy[3] is not None else None
        ready = policy[2](row) if policy[2] is not None else None
        sample_ready = policy[4](row) if policy[4] is not None else True
        if sample_ready is not True and sample_ready is not False:
            raise ValueError("Visual sample_ready must return a boolean")
        if revision is not None and (not isinstance(revision, basestring) or len(revision) > 128):
            raise ValueError("Visual revision must be a short string")
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        raise
    key = (_vnf_runtime.timeline_serial, row.get("_tag"), revision)
    now = _vnf_clock()
    candidate = getattr(_vnf_runtime, "visual_candidate", None)
    if candidate is None or candidate["key"] != key:
        candidate = _VNF_NATIVE_DICT_TYPE(key=key, occurrence=_vnf_uuid_module.uuid4().hex,
            started=now, changed=now, sent=0, stages=policy[1], kind=policy[0], signature=None,
            motion=None, motion_changed=now, motion_moved=False, observations=0,
            eligible_started=None)
        _vnf_runtime.visual_candidate = candidate
    # Only public scraped content participates. Do not serialize live widgets.
    signature = _vnf_signature_value([(r.get("texts"),
        [(b.get("label"), b.get("disabled")) for b in r.get("buttons", ())])
        for r in per_screen])
    if candidate["signature"] != signature:
        candidate.update(signature=signature, changed=now, observations=0)
        if "anchor" not in candidate or candidate["sent"] < candidate["stages"]:
            # The anchor is what the host waits to see pictured. Text
            # changes after the last picture are not recaptured, so they
            # do not mint an anchor nobody will photograph.
            candidate["anchor"] = _vnf_uuid_module.uuid4().hex
    candidate["observations"] += 1
    candidate["ready"] = ready is True if ready is not None else None
    candidate["populated"] = bool(policy[0] == "map" or ready is True
                                  or row.get("texts") or row.get("buttons"))
    # A view given up after failed captures publishes no anchor to wait for.
    _vnf_runtime.visual_view = (None if candidate.get("withdrawn") else _VNF_NATIVE_DICT_TYPE(
        anchor=candidate["anchor"], occurrence=candidate["occurrence"], kind=candidate["kind"],
        content_only=bool(policy[0] == "terminal" and not row.get("buttons"))))
    candidate["sample_ready"] = sample_ready
    eligible = candidate["populated"] and candidate["ready"] is not False and sample_ready
    if not eligible:
        candidate["eligible_started"] = None
    elif candidate["eligible_started"] is None:
        candidate["eligible_started"] = now
    if eligible and candidate["sent"] < candidate["stages"] and not _vnf_visual_input_masked():
        screen = renpy.get_screen(key[1])
        if screen is not None:
            # Schedule a render opportunity even for a static map. This does
            # not restart interaction, dismiss text, or alter game timers.
            renpy.redraw(screen, .15)

def _vnf_visual_drawn_story():
    """Find the published ADV widget in this completed draw, even after Say ends."""
    record = getattr(_vnf_runtime, "visual_say", None)
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if (not record or not frame or frame[0] is None
            or record[0] != _vnf_runtime.timeline_serial or frame[2] != record[0]
            or record[1] is not frame[1] or frame[1] is not renpy.game.context()):
        return None
    widget = record[2]
    if widget is None:
        return None
    pending, seen = [frame[0]], set()
    while pending and len(seen) < 512:
        node = pending.pop()
        if node is widget:
            return record[3]
        identity = _vnf_bi_id(node)
        if identity in seen:
            continue
        seen.add(identity)
        pending.extend(_vnf_displayable_children(node))
    return None

def _vnf_visual_selected_after_draw(interface):
    candidate = getattr(_vnf_runtime, "visual_candidate", None)
    if candidate is None:
        return False
    if candidate["key"][0] != _vnf_runtime.timeline_serial:
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        return False
    # Do not capture a successor screen using a stale scraper candidate.
    screen = renpy.get_screen(candidate["key"][1])
    if screen is None:
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
        return False
    if candidate.get("withdrawn"):
        return False
    # Retain provenance, not pixels, for an adapter's explicit closing
    # sample. After the ordinary budget is spent this does no redraw or
    # screenshot work. Only this exact completed surface can be sampled.
    drawn_view = _VNF_NATIVE_DICT_TYPE(_vnf_runtime.visual_view)
    story_id = _vnf_visual_drawn_story()
    if story_id:
        drawn_view["after_story_id"] = story_id
    if interface is not None and getattr(interface, "surftree", None) is not None:
        candidate["drawn"] = (interface.surftree, screen, drawn_view, candidate["signature"])
    if (candidate["sent"] >= candidate["stages"]
            or candidate["eligible_started"] is None):
        return False
    if _vnf_visual_input_masked():
        # No capture is possible; the scraper schedules a draw once unmasked.
        return False
    now = _vnf_clock()
    # Always schedule the next check: a static screen has no natural draw
    # after its fade/text has finished, and the scraper may be unchanged.
    renpy.redraw(screen, .15)
    motion = _vnf_visual_motion_signature(((candidate["key"][1], screen),))
    if candidate["motion"] is None:
        candidate["motion"] = motion
    elif candidate["motion"] != motion:
        candidate.update(motion=motion, motion_changed=now, motion_moved=True)
    slow = bool(_vnf_slow_text_ids(screen))
    terminal = candidate["kind"] == "terminal"
    quiet = now - candidate["changed"] >= (1.0 if terminal else .15)
    motion_quiet = now - candidate["motion_changed"] >= (.3 if candidate["motion_moved"] else .15)
    expired = now - candidate["eligible_started"] >= (10.0 if terminal else 2.0)
    ready = (candidate["ready"] is True or (candidate["ready"] is None
             and quiet and not slow and (not terminal or candidate["observations"] >= 2)))
    # Decorative loops (cursors, lights, map markers) need not stop for a
    # useful sample. Settling is preferred, not required at either bounded
    # sampling opportunity. Never label a moving fallback as settled.
    early = (candidate["stages"] == 2 and candidate["sent"] == 0
             and now - candidate["eligible_started"] >= 2.0)
    finish = (motion_quiet and ready) or expired
    if not (finish or early):
        return False
    stage = "settled" if ready and motion_quiet else "sample"
    view = _VNF_NATIVE_DICT_TYPE(drawn_view, stage=stage)
    pushed = _vnf_capture_screenshot(triggers=["selected_view"], view=view)
    if not pushed and view["anchor"] != getattr(_vnf_client, "_visual_last_anchor", None):
        # Only a pushed frame spends the budget: a published anchor
        # without one would hold the host. The redraw above retries a
        # few times; then the view is given up and its anchor withdrawn.
        candidate["failures"] = candidate.get("failures", 0) + 1
        if candidate["failures"] >= 3:
            candidate.update(sent=candidate["stages"], withdrawn=True)
            _vnf_runtime.visual_view = None
        return False
    candidate["last_capture_signature"] = candidate["signature"]
    candidate["sent"] = candidate["stages"] if finish else 1
    return True

def _vnf_finish_visual_view(screen):
    """Adapter hint before hiding or clearing a terminal: sample its last draw.

    At most one extra image per occurrence, and only after content changed
    since its normal sample. No redraw, pause, story drain, or game callback.
    A successor surface or timeline cannot be attributed to this terminal.
    """
    candidate = getattr(_vnf_runtime, "visual_candidate", None)
    interface = getattr(renpy.game, "interface", None)
    if (not getattr(vnf_player, "see_visuals", False) or not getattr(vnf_player, "visual_screens", True)
            or candidate is None
            or candidate["kind"] != "terminal"
            or candidate["key"][:2] != (_vnf_runtime.timeline_serial, screen)
            or candidate.get("closed") or candidate.get("ready") is False
            or not candidate.get("populated") or interface is None
            or getattr(interface, "trans_pause", False)
            or getattr(_vnf_runtime, "_vnf_screenshot_capture_active", False)):
        return False
    drawn = candidate.get("drawn")
    if (drawn is None or drawn[0] is not getattr(interface, "surftree", None)
            or drawn[1] is not renpy.get_screen(screen)
            or drawn[3] != candidate.get("signature")
            or drawn[3] == candidate.get("last_capture_signature")):
        return False
    candidate["closed"] = True
    _vnf_runtime._vnf_screenshot_capture_active = True
    try:
        # 'sample' deliberately does not assert whole-exchange completion.
        return bool(_vnf_capture_screenshot(triggers=["selected_view"],
            view=_VNF_NATIVE_DICT_TYPE(drawn[2], stage="sample", closing=True)))
    finally:
        _vnf_runtime._vnf_screenshot_capture_active = False

def _vnf_visual_scene_ready():
    """Do not illustrate a new scene with the first blank typewriter frame."""
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if frame is None or frame[0] is None:
        return True
    now = _vnf_clock()
    started = getattr(_vnf_runtime, "visual_scene_wait", None)
    if started is None:
        started = now
        _vnf_runtime.visual_scene_wait = started
    return not _vnf_slow_text_ids(frame[0]) or now - started >= 2.0

def _vnf_request_visual_capture():
    """Adapter hint: capture a meaningful presentation change after drawing.

    Call once for a changed custom presentation, not on every scrape/tick.
    The rendered game UI stays intact. This does not advance the game.
    """
    if getattr(vnf_player, "see_visuals", False) and getattr(vnf_player, "visual_scenes", True):
        _vnf_request_screenshot("presentation_change")

def _vnf_request_screenshot(trigger):
    mode = vnf_player.screenshot_on
    if (not vnf_player.enabled or not vnf_player.screenshot_enabled
            or mode not in ("interaction", "scene_change", "both")):
        _vnf_runtime._vnf_screenshot_pending = None
        return
    if trigger == "presentation_change" and not getattr(vnf_player, "see_visuals", False):
        return
    if trigger != "presentation_change" and mode not in (trigger, "both"):
        return
    pending = _VNF_NATIVE_DICT_TYPE(
        getattr(_vnf_runtime, "_vnf_screenshot_pending", None) or ())
    new_visual = trigger not in pending and not _vnf_bi_any(
        t in pending for t in ("scene_change", "presentation_change"))
    pending[trigger] = True
    _vnf_runtime._vnf_screenshot_pending = pending
    if trigger in ("scene_change", "presentation_change") and new_visual:
        _vnf_runtime.visual_scene_wait = None

def _vnf_visual_still_transition():
    """An SDK Pause displays the new scene without blending old pixels.

    Inspect the tree that was just drawn, not a future scene or the old
    widget reachable through Transition.visit(). Other transitions keep
    the existing suppression, including a fade inside a paused layer.
    """
    # Selected views retain their own readiness and sampling policy, even
    # before the next scraper pass has created their candidate.
    if getattr(_vnf_runtime, "visual_candidate", None) is not None:
        return False
    if getattr(vnf_player, "visual_screens", True):
        for tag, policy in _vnf_visual_screens.items():
            if policy[0] != "none" and renpy.get_screen(tag) is not None:
                return False
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    transition = getattr(renpy.display, "transition", None)
    native = getattr(transition, "NoTransition", None)
    base = getattr(transition, "Transition", None)
    if (native is None or base is None or frame is None or frame[0] is None
            or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial):
        return False
    pending, seen, found = [frame[0]], _VNF_NATIVE_SET_TYPE(), False
    while pending and len(seen) < 512:
        node = pending.pop()
        identity = _vnf_bi_id(node)
        if identity in seen:
            continue
        seen.add(identity)
        if isinstance(node, base):
            if _vnf_bi_type(node) is not native:
                return False
            found = True
            child = getattr(node, "new_widget", None)
            if child is None:
                return False
            pending.append(child)
        else:
            pending.extend(_vnf_displayable_children(node))
    return found and not pending

def _vnf_screenshot_after_draw(interface):
    pending = getattr(_vnf_runtime, "_vnf_screenshot_pending", None)
    if not pending and not (getattr(vnf_player, "see_visuals", False)
                            and (getattr(_vnf_runtime, "visual_candidate", None)
                                 or getattr(_vnf_runtime, "visual_scene_followup", None))):
        return
    mode = vnf_player.screenshot_on
    if (not vnf_player.enabled or not vnf_player.screenshot_enabled
            or mode not in ("interaction", "scene_change", "both")):
        _vnf_runtime._vnf_screenshot_pending = None
        _vnf_runtime.visual_scene_followup = None
        return
    if (pending and mode != "both" and mode not in pending and "presentation_change" not in pending):
        _vnf_runtime._vnf_screenshot_pending = None
        return
    if (interface is not renpy.game.interface
            or not getattr(interface, "started", False)
            or getattr(interface, "surftree", None) is None
            or getattr(_vnf_runtime, "_vnf_screenshot_capture_active", False)):
        return
    visuals = getattr(vnf_player, "see_visuals", False)
    scenes = visuals and getattr(vnf_player, "visual_scenes", True)
    screens = visuals and getattr(vnf_player, "visual_screens", True)
    if not screens:
        _vnf_runtime.visual_candidate = None
        _vnf_runtime.visual_view = None
    if not (scenes and screens):
        _vnf_runtime.visual_scene_followup = None
    if visuals and not getattr(interface, "trans_pause", False):
        _vnf_runtime._vnf_screenshot_capture_active = True
        try:
            selected = screens and _vnf_visual_selected_after_draw(interface)
        finally:
            _vnf_runtime._vnf_screenshot_capture_active = False
        if selected:
            _vnf_runtime.visual_scene_followup = None
            _vnf_runtime._vnf_screenshot_pending = None
            return
        candidate = getattr(_vnf_runtime, "visual_candidate", None)
        if candidate is not None:
            # Selected screens own their captures, including empty-shell
            # suppression. After their picture, ordinary refreshes of the
            # stream/latest screenshot continue, without agent history.
            _vnf_runtime._vnf_screenshot_pending = None
            _vnf_runtime.visual_scene_followup = None
            if pending and candidate["sent"] >= candidate["stages"]:
                _vnf_runtime._vnf_screenshot_capture_active = True
                try:
                    _vnf_capture_screenshot()
                finally:
                    _vnf_runtime._vnf_screenshot_capture_active = False
            return
        if scenes and pending and ("scene_change" in pending or "presentation_change" in pending):
            if not _vnf_visual_scene_ready():
                return
        if scenes and screens and (not pending or not _vnf_bi_any(t in pending for t in ("scene_change", "presentation_change"))) and _vnf_visual_followup_after_draw():
            _vnf_runtime._vnf_screenshot_pending = None
            return
    if not pending:
        return
    if (scenes
            and getattr(interface, "trans_pause", False)
            and not _vnf_visual_still_transition()):
        # A with-transition first draws the old scene. Keep the visual
        # request until a subsequent non-transition draw, while allowing
        # the ordinary stream snapshot to refresh during the transition.
        _vnf_runtime._vnf_screenshot_capture_active = True
        try:
            _vnf_capture_screenshot()
        finally:
            _vnf_runtime._vnf_screenshot_capture_active = False
        return
    # Consume before capture: a callback may request a newer frame. The
    # renderer screenshot path does not call Interface.draw_screen, but
    # guard custom callback reentry too. Never clear a newer request.
    _vnf_runtime._vnf_screenshot_pending = None
    masked = scenes and _vnf_visual_input_masked()
    if masked:
        # Like selected views, a scene request waits for the first
        # unmasked draw; the stream refreshes meanwhile.
        waiting = _VNF_NATIVE_DICT_TYPE((t, True) for t in pending
                                        if t in ("scene_change", "presentation_change"))
        if waiting:
            _vnf_runtime._vnf_screenshot_pending = waiting
            if len(waiting) == len(pending):
                return
    _vnf_runtime._vnf_screenshot_capture_active = True
    try:
        visual_triggers = _VNF_NATIVE_LIST_TYPE()
        if scenes and not masked:
            visual_triggers = _VNF_NATIVE_LIST_TYPE(t for t in pending
                if t in ("scene_change", "presentation_change"))
            previous = getattr(_vnf_client, "_visual_last_context", None)
            if previous is None or previous[0] != _vnf_runtime.timeline_serial:
                visual_triggers.append("initial_view")
        if visual_triggers:
            _vnf_capture_screenshot(triggers=_vnf_bi_sorted(visual_triggers))
            if screens:  # A settled overlay can follow the initial scene frame.
                now = _vnf_clock()
                _vnf_runtime.visual_scene_followup = _VNF_NATIVE_DICT_TYPE(
                    timeline=_vnf_runtime.timeline_serial, started=now, changed=now,
                    signature=_vnf_visual_scene_signature(), moved=False)
                _vnf_visual_followup_after_draw()
        else:
            # Keep the ordinary screenshot/stream refresh, but do not add
            # dialogue typing, focus churn or HUD counters to agent history.
            _vnf_capture_screenshot()
    finally:
        _vnf_runtime._vnf_screenshot_capture_active = False

def _vnf_wrap_screenshot_draw(original):
    def draw_screen(interface, *args, **kwargs):
        result = original(interface, *args, **kwargs)
        # All supported SDKs publish the newly rendered surftree before
        # returning here. A failed or skipped draw cannot satisfy intent.
        did_draw = args[2] if len(args) > 2 else kwargs.get("draw", False)
        # The interface can outlive the store during an engine restart.
        if did_draw and globals().get("vnf_player") is not None and "_vnf_drag_after_draw" in globals():
            if vnf_player.enabled and interface is renpy.display.interface:
                _vnf_runtime.key_event_frame = (args[0] if args else kwargs.get("root_widget"),
                    renpy.game.context(), _vnf_runtime.timeline_serial)
                _vnf_engine_entry(_vnf_input_after_draw)
                captions = getattr(_vnf_runtime, "layer_caption_states", None)
                if captions and _vnf_bi_any(None in row[2].values() for row in captions):
                    _vnf_engine_entry(_vnf_observe_layer_text, (), {}, "draw")
            _vnf_drag_after_draw()
            try:
                _vnf_screenshot_after_draw(interface)
            except Exception:
                if vnf_player.debug:
                    _vnf_tb_module.print_exc()
        return result
    return draw_screen

_vnf_original_draw_screen = _vnf_save_original(
    "Interface.draw_screen", renpy.display.core.Interface, "draw_screen")
renpy.display.core.Interface.draw_screen = _vnf_wrap_screenshot_draw(
    _vnf_original_draw_screen)

def _vnf_screenshot_interact_callback():
    _vnf_engine_entry(_vnf_drag_interact)
    _vnf_runtime.key_event_frame = None
    _vnf_request_screenshot("interaction")

_vnf_screenshot_interact_callback = _vnf_observer_hook(_vnf_screenshot_interact_callback)
if _vnf_screenshot_interact_callback not in renpy.config.interact_callbacks:
    _vnf_register_engine_callback("interact_callbacks", _vnf_screenshot_interact_callback)

# -------------------------------------------------------------------------
# 7. Context Detection -- main menu / game menu / in-game
# -------------------------------------------------------------------------


def _vnf_story_advance_block_reason():
    """
    Return one structured refusal if advance must not synthesize Return.

    This is deliberately conservative: `advance` is for plain story
    continuation only. Choices, input widgets, menus, and overlays must be
    handled by their explicit commands so the shim does not accidentally
    pick a menu value.
    """
    if not vnf_player.enabled:
        return _vnf_refusal(reason="vnflight_disabled", error=_vnf_guidance("VNFlight is disabled."))
    refusal = _vnf_flow_command_refusal("advance", {})
    if refusal is not None:
        return refusal

    owner = _vnf_interaction_owner()
    if owner["error_screen"]:
        return _vnf_refusal(reason="game_error_active",
            error=_vnf_guidance(u"A game error screen is active; <use act()> on a visible control."))
    if owner["main_menu"]:
        return _vnf_refusal(reason="main_menu_active",
            error=_vnf_guidance("Cannot advance while the main menu is active."))
    if owner["game_menu"] or owner["menu_screen"]:
        return _vnf_refusal(reason="game_menu_active",
            error=_vnf_guidance("Cannot advance while a game menu is active."))
    if owner["modal"]:
        # A modal popup over the line (a tip, a confirm box) is no game
        # menu: back() is not the way out, its own control is.
        return _vnf_refusal(reason="modal_active",
            error=_vnf_guidance(u"A modal screen is open; <use act()> on one of its controls."))
    if owner["request"] == "input":
        return _vnf_refusal(reason="input_active",
            error=_vnf_guidance(u"An input request is active; <use input_text()>."))
    if owner["request"] == "choice":
        return _vnf_refusal(reason="choice_active",
            error=_vnf_guidance(u"A choice request is active; <use act()>."))
    if owner["menu"]:
        return _vnf_refusal(reason="choice_active",
            error=_vnf_guidance(u"A choice/menu interaction is active; <use act()>."))
    if owner["held"]:
        return _vnf_refusal(reason="choice_active",
            error=_vnf_guidance(u"A held choice/menu request is active; <use act()>."))
    if owner["choice_screen"]:
        return _vnf_refusal(reason="choice_active",
            error=_vnf_guidance(u"A choice screen is active; <use act()>."))
    if owner["input_screen"]:
        return _vnf_refusal(reason="input_active",
            error=_vnf_guidance(u"An input screen is active; <use input_text()>."))
    if owner["called_screen"]:
        # Any control the agent is offered may end the call (a Return on
        # another screen, a held game timer); navigation chrome cannot
        # (menu pages, and the quick menu found through the focus list:
        # Back, Skip, Auto, Save...; _vnf_control_label_is_hidden_chrome),
        # and neither can a row it is not offered (information such as a
        # NullAction card title, hidden or promoted rows).
        # With none, the screen may still go on by itself (a game timer,
        # a control a tick enables) or only rewind leaves it.
        chrome = ("FileLoad", "FileSave", "FileTakeScreenshot", "QuickLoad", "QuickSave",
                  "Rollback", "RollForward", "ShowMenu", "Skip", "ToggleField", "HideInterface", "Help")
        if not _vnf_bi_any(
                not row.get("disabled") and not row.get("caption") and row.get("type") not in ("nav", "info")
                and not row.get("hidden") and not row.get("promoted")
                and not (row.get("screen") == "_focus_list" and row.get("action_names")
                         and _vnf_bi_all(name in chrome for name in row["action_names"]))
                for row in getattr(_vnf_runtime, "_vnf_current_interactions", None) or ()):
            return _vnf_refusal(reason="call_screen_active",
                error=_vnf_guidance(u"A called screen is waiting with no control to use yet; "
                                    u"<wait()> if it may go on by itself, or <use rewind()>."))
        return _vnf_refusal(reason="call_screen_active",
            error=_vnf_guidance(u"A call_screen interaction is active; <use act()> on a visible control."))
    if owner["overlay"]:
        return _vnf_refusal(reason="overlay_active",
            error=_vnf_guidance(u"An overlay screen is active; <use act()> <or back()>."))

    say = _vnf_presented_say()
    if say is not None and not say.get("advance", True):
        return _vnf_refusal(reason="dialogue_control_required",
            error=_vnf_guidance(u"This dialogue requires its own control to continue; <use act()> on a visible control."))
    if say is not None:
        # Character.display_say passes this callback to SayBehavior. A
        # manual advance must obey the same veto as a player dismissal.
        # Native AFM/skip have a different policy and do not use this path.
        allow_dismiss = getattr(renpy.config, "say_allow_dismiss", None)
        if allow_dismiss is not None and not allow_dismiss():
            return _vnf_refusal(reason="dialogue_dismiss_blocked",
                error=_vnf_guidance("The game is not allowing this dialogue to be dismissed yet."))
    if say is None:
        _in_pause = _vnf_current_pause() is not None
        try:
            _ctx = renpy.game.context()
            _in_splash = (
                getattr(_ctx, "label_name", None) == "splashscreen"
                or getattr(_ctx, "current", None) == "splashscreen")
        except Exception:
            _in_splash = False
        if not (_in_pause or _in_splash):
            return _vnf_refusal(reason="nothing_to_advance",
                error=_vnf_guidance("No dialogue or pause is ready to advance."))

    return None



def _vnf_startup_node(name):
    # Script.lookup may call the game's missing_label_callback. Observation
    # only reads the already loaded map and the engine's declared overrides.
    overrides = getattr(getattr(renpy, "config", None), "label_overrides", {})
    return renpy.game.script.namemap.get(overrides.get(name, name))

def _vnf_startup_node_names(label):
    """Owned syntax and translated blocks, never .next or jump destinations."""
    names, nodes, seen = set(), [], set()
    def collect(node):
        if node is not None and _vnf_bi_id(node) not in seen:
            seen.add(_vnf_bi_id(node))
            names.add(node.name)
            nodes.append(node)
    def walk(root):
        if root is None or _vnf_bi_id(root) in seen:
            return
        collect(root)
        try:
            root.get_children(collect)
        except TypeError:
            # Early SDK6 returns direct children, newer engines visit.
            pending = list(root.get_children())
            while pending:
                node = pending.pop()
                if _vnf_bi_id(node) in seen:
                    continue
                collect(node)
                pending.extend(node.get_children())
    walk(label)
    translator = getattr(renpy.game.script, "translator", None)
    translated = getattr(translator, "language_translates", {})
    language = getattr(getattr(renpy.game, "preferences", None), "language", None)
    if language is not None:
        # get_children includes the default block, but not the separate
        # native localized block selected by Translate.execute.
        for node in list(nodes):
            identifier = getattr(node, "identifier", None)
            if not isinstance(identifier, basestring):
                continue
            for key in (identifier, identifier.replace(".", "_")):
                walk(translated.get((key, language)))
                alternate = getattr(node, "alternate", None)
                if alternate:
                    # Alternate-key layout differs across supported SDKs.
                    walk(translated.get((key, alternate)))
                    walk(translated.get((alternate, language)))
    return names

def _vnf_in_engine_startup():
    """Current bootstrap/splash execution, not stale engine return sites."""
    try:
        ctx = renpy.game.context()
        current = ctx.current
    except Exception:
        return False
    try:
        filename = (current[0] if isinstance(current, tuple) and current
                    and isinstance(current[0], basestring) else _vnf_startup_node(current).filename)
        if filename.replace("\\", "/").endswith(("/common/00start.rpy", "/common/00gltest.rpy")):
            return True
    except Exception:
        pass
    try:
        # A real splash line (or a helper called from it) still cannot be
        # saved. A jump out of that label leaves _call_splashscreen_1 on
        # the return stack, but no longer executes any of these nodes.
        owned_nodes = _vnf_startup_node_names(_vnf_startup_node("splashscreen"))
        if current in owned_nodes:
            return True
        for name in getattr(ctx, "call_location_stack", ()):
            if name not in owned_nodes:
                continue
            call = _vnf_startup_node(name)
            target = getattr(call, "label", None)
            if getattr(call, "expression", False) or not isinstance(target, basestring):
                return True  # Never re-evaluate a dynamic game call.
            label = _vnf_startup_node(target)
            if label is None:
                # Native dispatch may already have used a game callback.
                # Retain startup protection without invoking it again.
                return True
            owned_nodes = _vnf_startup_node_names(label)
            if current in owned_nodes:
                return True
    except Exception:
        pass
    return False

def _vnf_in_replay():
    return bool(getattr(getattr(renpy, "store", None), "_in_replay", None))

def _vnf_in_game_menu_context():
    """The game menu's own context (``_enter_menu``) is not gameplay:
    its prompts and lines do not make a later return to the
    title an inferred ending."""
    try:
        return bool(getattr(renpy.context(), "_menu", False))
    except Exception:
        return False

def _vnf_stamp_startup_event(event):
    # Stamp before queueing: event hooks run after the outbox copies it.
    # Replay content stays visible, but cannot start/end a playthrough.
    if _vnf_in_replay():
        return dict(event, replay=True)
    if (event.get("type") in ("dialogue", "narration", "nvl", "choice_request", "input_request")
            and _vnf_in_engine_startup()):
        return dict(event, startup=True)
    return event

def _vnf_save_permission_prompt():
    """Recognize only the SDK's explicit save-trust questions; never answer."""
    gui = getattr(renpy.store, "gui", None)
    if gui is None:
        return None
    for name in ("confirm", "yesno_prompt"):
        screen = renpy.exports.get_screen(name)
        scope = getattr(screen, "scope", None)
        if scope is None:
            continue
        message = scope.get("message")
        if not isinstance(message, basestring):
            continue
        for field in ("UNKNOWN_TOKEN", "TRUST_TOKEN"):
            prompt = getattr(gui, field, None)
            if isinstance(prompt, basestring) and message == prompt:
                return field.lower()
    return None

def _vnf_detect_context(snapshot_only=False):
    """
    Detect the current game context and push a context event
    to the bridge when it changes.
    """
    pass

    if not vnf_player.enabled:
        return

    # Don't spam -- limit to once per 0.5s (but always run the
    # first detection so _vnf_runtime._vnf_last_context gets seeded).
    now = _vnf_clock()
    if not snapshot_only:
        if (_vnf_runtime._vnf_last_context is not None
                and _vnf_runtime._vnf_last_context_time is not None
                and now - _vnf_runtime._vnf_last_context_time < 0.5):
            return
        _vnf_runtime._vnf_last_context_time = now

    context = "unknown"
    context_info = {}
    if _vnf_in_replay():
        context_info["replay"] = True

    try:
        game_menu_screen = renpy.exports.get_screen("game_menu")
        save_screen = renpy.exports.get_screen("save")
        load_screen = renpy.exports.get_screen("load")
        prefs_screen = renpy.exports.get_screen("preferences")
        # About/Help are game-menu pages when opened as menus. On the
        # title (store.main_menu) that means they replaced the title
        # screen: the context's _menu flag is True on the title itself,
        # so it cannot tell an always-on "help" overlay beside the title
        # from an opened page. In game it means a menu context (ShowMenu),
        # so a gameplay hint screen named "help" is not a menu.
        _on_title = bool(getattr(renpy.store, "main_menu", False))
        if _on_title:
            _title_showing = renpy.exports.get_screen("main_menu") is not None
            if not _title_showing:
                # Custom titles may only carry the shared "menu" tag.
                _menu_tagged = renpy.exports.get_screen("menu")
                try:
                    _menu_tagged_name = _menu_tagged.screen_name[0] if _menu_tagged is not None else None
                except Exception:
                    _menu_tagged_name = None
                _title_showing = (_menu_tagged is not None
                                  and _menu_tagged_name not in ("about", "help")
                                  and not _vnf_bi_any(_menu_tagged is renpy.exports.get_screen(_page)
                                              for _page in ("about", "help")))
            _as_menu_page = not _title_showing
        else:
            try:
                _as_menu_page = bool(getattr(renpy.context(), "_menu", False))
            except Exception:
                _as_menu_page = False
        extra_menu = None
        if _as_menu_page:
            extra_menu = _vnf_bi_next((name for name in ("about", "help")
                               if renpy.exports.get_screen(name) is not None), None)
        # Custom title screens may use Ren'Py's shared "menu" tag
        # instead of the "main_menu" name. Corroborate the engine flag
        # with a rendered menu; neither a retained screen alone nor a
        # stale flag alone establishes the title screen.
        main_menu_screen = renpy.exports.get_screen("main_menu")
        if main_menu_screen is None:
            main_menu_screen = renpy.exports.get_screen("menu")
        _at_main_menu = getattr(renpy.store, "main_menu", False)
        if (main_menu_screen is not None and _at_main_menu
                and not (game_menu_screen or save_screen or load_screen or prefs_screen or extra_menu)):
            context = "main_menu"
            context_info["available_commands"] = ["start"]
            # Check if save slots exist for loading
            try:
                slots = renpy.loadsave.list_slots()
                if slots:
                    context_info["available_commands"].append("load")
                    context_info["save_slots"] = _vnf_bi_sorted(slots)[:20]  # Limit to 20
            except Exception:
                pass
            context_info["available_commands"].extend(["quit"])
        else:
            # Check if we're in a game menu context
            generic_menu = _vnf_is_generic_game_menu_showing()

            if (game_menu_screen or save_screen or load_screen
                    or prefs_screen or extra_menu or generic_menu):
                context = "game_menu"
                current_screen = "game_menu"
                if save_screen:
                    current_screen = "save"
                elif load_screen:
                    current_screen = "load"
                elif prefs_screen:
                    current_screen = "preferences"
                elif extra_menu:
                    current_screen = extra_menu
                elif generic_menu:
                    current_screen = "menu"
                context_info["current_screen"] = current_screen
                context_info["available_commands"] = ["return", "save", "load", "quit"]
            elif _at_main_menu:
                # before_main_menu or a context called from the title: no
                # title screen is drawn, but this is not gameplay, and a
                # finished run must not reopen. Start is not offered here.
                context = "main_menu"
                context_info["title_context"] = "nested"
                context_info["available_commands"] = ["quit"]
            else:
                context = "in_game"
                context_info["available_commands"] = ["save", "load", "quit"]
                try:
                    context_info["can_rollback"] = _vnf_rewind_refusal_reason() is None
                    if context_info["can_rollback"]:
                        context_info["available_commands"].append("rollback")
                except Exception:
                    context_info["can_rollback"] = False

                # Include save slot info (COMMENTED OUT FOR STP COMPATIBILITY)
                # try:
                #     slots = renpy.loadsave.list_slots()
                #     if slots:
                #         context_info["save_slots"] = sorted(slots)[:20]
                # except Exception:
                #     pass

                # Include inventory and stats for in-game context
                try:
                    inventory, stats = _vnf_capture_inventory_stats()
                    if inventory:
                        context_info["inventory"] = inventory
                    if stats:
                        context_info["stats"] = stats
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    pass

    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if vnf_player.debug:
            _vnf_tb_module.print_exc()

    permission = None
    try:
        permission = _vnf_save_permission_prompt()
        if permission:
            context_info.update(save_permission=permission,
                message="The game asks permission to load or trust a save from another device. Ask the operator to review the prompt; do not auto-confirm it.")
    except Exception:
        pass

    if snapshot_only:
        result = dict(type="context", context=context)
        result.update(context_info)
        return result

    title_context = context_info.get("title_context")
    if (context != _vnf_runtime._vnf_last_context
            or title_context != getattr(_vnf_runtime, "_vnf_last_title_context", None)
            or permission != getattr(_vnf_runtime, "_vnf_last_save_permission", None)):
        prev_context = _vnf_runtime._vnf_last_context
        prev_title_context = getattr(_vnf_runtime, "_vnf_last_title_context", None)
        _vnf_runtime._vnf_last_context = context
        _vnf_runtime._vnf_last_title_context = title_context
        _vnf_runtime._vnf_last_save_permission = permission
        ev = dict(type="context", context=context)
        ev.update(context_info)
        _vnf_client.push_event(ev)
        _vnf_log(u"Context changed: {} {}".format(context, context_info.get("available_commands", [])))

        # Before the first title even a bare bootstrap frame defaults to
        # in_game. Only a transition or real gameplay evidence (recorded
        # separately by _vnf_note_gameplay_event) establishes a return.
        if (context == "in_game" and prev_context is not None
                and not getattr(renpy.store, "main_menu", False)
                and not _vnf_in_engine_startup() and not _vnf_in_replay()):
            _vnf_runtime._vnf_gameplay_seen = True

        # Auto-enable auto-advance when entering gameplay for the
        # first time (main_menu -> in_game).
        if (
            context == "in_game"
            and prev_context == "main_menu"
            and vnf_player.auto_advance_on_start
            and not _vnf_runtime._vnf_auto_advance_active
        ):
            _vnf_enable_auto_advance()
            _vnf_log("Auto-advance auto-enabled on game start (auto_advance_on_start=True)")

        # Leaving gameplay for the main-menu context (rule D2) is the
        # left_to_title fact, whether before_main_menu, a custom title drawn
        # by neither screen, or the title screen itself is showing. Some
        # games pass through an intermediate menu context first, so track
        # whether gameplay was seen instead of the immediate previous one.
        if (context == "main_menu" and prev_context != "main_menu"
                and _vnf_runtime._vnf_gameplay_seen and not _vnf_in_replay()):
            _vnf_classify_title_return()
        elif context == "main_menu" and prev_context != "main_menu":
            # A title arrival with no gameplay to classify (e.g. leaving a
            # gallery replay by Main Menu) consumes its attribution.
            _vnf_runtime._vnf_agent_title_return = False

def _vnf_classify_title_return():
    """Publish left_to_title, preceded by an inferred ending when the
    heuristic holds: since the last load or title transition the shim
    observed a gameplay say line or choice, and the agent did not cause
    the return. The counters are the only state; nothing records which
    ending was seen (a later load and the same ending give a new event)."""
    agent = bool(getattr(_vnf_runtime, "_vnf_agent_title_return", False))
    observed = getattr(_vnf_runtime, "_vnf_story_observed", 0) or 0
    _vnf_runtime._vnf_gameplay_seen = False
    _vnf_runtime._vnf_story_observed = 0
    _vnf_runtime._vnf_agent_title_return = False
    if observed > 0 and not agent:
        _vnf_log("Left gameplay for the title after observed story — inferred ending")
        _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
            type="ending", basis="inferred",
            adapter_declared=bool(getattr(_vnf_runtime, "adapter_ending_events", False)),
            timestamp=_vnf_time_module.time()))
    event = _VNF_NATIVE_DICT_TYPE(type="left_to_title", timestamp=_vnf_time_module.time())
    if agent:
        event["caused_by"] = "agent"
    _vnf_client.push_event(event)

def _vnf_publish_utter_restart_return():
    """Classify the previous cycle's return after this cycle's bridge reset.

    Published before the reset, the rows would be discarded with the
    previous cycle's transcript.
    """
    noted = getattr(_vnf_runtime, "utter_restart_return", None)
    _vnf_runtime.utter_restart_return = None
    if noted is None:
        return
    _vnf_runtime._vnf_story_observed, _vnf_runtime._vnf_agent_title_return = noted
    _vnf_classify_title_return()

def _vnf_note_gameplay_event(event):
    # A whole short playthrough can fall between context timer samples.
    # Actual story/request evidence must still make its return terminal.
    # start_callbacks are deliberately excluded: they also run on restart.
    if event.get("type") not in (
            "dialogue", "narration", "nvl", "choice_request", "input_request"):
        return
    if getattr(renpy.store, "main_menu", False) or _vnf_in_replay() or event.get("replay") is True:
        return
    if _vnf_in_game_menu_context():
        return
    if event.get("startup") is True or _vnf_in_engine_startup():
        return
    _vnf_runtime._vnf_gameplay_seen = True
    settle = globals().get("_vnf_settle_unknown_progress_baseline")
    if callable(settle):
        settle()
    if event.get("restored_snapshot"):
        return  # the redisplayed saved line: not observed since the load
    if (event.get("type") not in ("choice_request", "input_request")
            and event.get("source") != "adapter"):
        # Ending heuristic evidence: an observed say line (not an adapter
        # notice). A choice counts when it is made (_vnf_note_story_choice),
        # not when shown: a load redisplays the saved menu.
        _vnf_runtime._vnf_story_observed = (getattr(_vnf_runtime, "_vnf_story_observed", 0) or 0) + 1
        # Ending checks read the store, so only on the engine thread.
        sample = globals().get("_vnf_sample_ending_checks")
        if (callable(sample) and _vnf_threading_module.current_thread()
                is getattr(_vnf_client, "_engine_thread", None)):
            sample()
    if _vnf_runtime._vnf_last_context == "main_menu":
        # A first say/request can precede the next context sample. Apply
        # the start policy before invalidating that observed transition.
        if vnf_player.auto_advance_on_start and not _vnf_runtime._vnf_auto_advance_active:
            _vnf_enable_auto_advance()
        _vnf_runtime._vnf_last_context = None
        _vnf_runtime._vnf_last_context_time = None

_vnf_add_event_hook(_vnf_note_gameplay_event)

def _vnf_note_story_choice():
    """A picked menu option is story progress (ending heuristic evidence),
    kept across rollback and start callbacks like an observed line."""
    if (getattr(renpy.store, "main_menu", False) or _vnf_in_replay() or _vnf_in_engine_startup()
            or _vnf_in_game_menu_context()):
        return
    _vnf_runtime._vnf_story_observed = (getattr(_vnf_runtime, "_vnf_story_observed", 0) or 0) + 1

# -------------------------------------------------------------------------
# 8. Command Processing -- start/save/load/rollback/quit
# -------------------------------------------------------------------------

def _vnf_flow_command_refusal(name, args):
    for rule in _vnf_flow_rules.get(name, ()):
        if rule == "start_target":
            label = args.get("label", "start")
            if not isinstance(label, basestring) or not label:
                return _vnf_refusal(reason="invalid_start_label", error="Start label must be nonempty text.")
            allowed = getattr(vnf_player, "start_labels", ("start",))
            if isinstance(allowed, basestring):
                allowed = (allowed,)
            if not isinstance(allowed, (list, tuple, _VNF_NATIVE_LIST_TYPE)):
                allowed = ()
            if label != "start" and label not in allowed and not globals().get("_vnf_debug_enabled", False):
                return _vnf_refusal(reason="start_label_not_permitted",
                    error="That start label is not declared by the adapter. Arbitrary story jumps require operator debug mode.")
            try:
                found = renpy.exports.has_label(label)
            except Exception:
                found = False
            if not found:
                return _vnf_refusal(reason="start_label_unavailable", error="Start label is unavailable.")
        elif rule == "main_menu" and not getattr(getattr(renpy, "store", None), "main_menu", False):
            return _vnf_refusal(reason="not_at_main_menu", error="Start is available only from the main menu.")
        elif rule == "startup_save" and _vnf_in_engine_startup():
            return _vnf_refusal(reason="engine_startup", error="Saving is unavailable during engine startup or the splashscreen.")
        elif rule == "dismiss_pause" and _vnf_current_pause() is not None:
            pause = _vnf_current_pause()
            reason = _vnf_pause_dismiss_reason("manual", pause["hard"], _vnf_pause_is_timed(pause),
                pause["dismiss_pause"] and getattr(renpy.store, "_dismiss_pause", True))
            if reason == "hard_pause" and _vnf_pause_is_timed(pause):
                return _vnf_refusal(reason="hard_pause", error="The game is in a timed hard pause; wait for it to finish.")
            if reason == "hard_pause":
                # Untimed: only the game's screen controls end it.
                return _vnf_refusal(reason="hard_pause",
                    error="The game is in a hard pause that only its screen controls end; use one of them.")
            if reason == "pause_not_dismissable":
                return _vnf_refusal(reason="pause_not_dismissable", error="The game does not allow dismissing this pause.")
    return None

def _vnf_cmd_start(cmd_name, cmd_args):
    refusal = _vnf_flow_command_refusal(cmd_name, cmd_args)
    if refusal is not None:
        return refusal
    label = cmd_args.get("label", "start")
    at_main_menu = False
    try:
        at_main_menu = bool(getattr(renpy.store, "main_menu", False))
    except Exception:
        pass
    if not at_main_menu:
        _vnf_log("Ignoring 'start' command — not at main menu (race condition?)")
        _vnf_client.push_event(_vnf_receipt(command="start", **_vnf_refusal(
            reason="not_at_main_menu", error="Not at main menu (already started?)")))
        return
    try:
        # Every new context copies its parent's info (execution.py
        # Context.__init__), so _main_menu is True inside a context called
        # from the title too: nested means the PARENT is the title context.
        _contexts = renpy.game.contexts
        nested = len(_contexts) >= 2 and bool(
            getattr(getattr(_contexts[-2], "info", None), "_main_menu", False))
    except Exception:
        nested = False
    if nested:
        # A context called from the title (a prompt, an error screen, a
        # title extra) would turn Start's JumpOut into a jump inside the
        # main-menu context, running the whole story there.
        _vnf_client.push_event(_vnf_receipt(command="start", **_vnf_refusal(
            reason="title_context_nested",
            error="A screen or scene called from the title is still open; finish or close it first.")))
        return
    try:
        _has_label = renpy.exports.has_label(label)
    except Exception:
        _has_label = False
    if not _has_label:
        _vnf_client.push_event(_vnf_receipt(command="start", **_vnf_refusal(
            reason="start_label_unavailable",
            error=u"The game has no label named '{}'.".format(_vnf_text(label)))))
        return
    _vnf_log(u"Starting game via Start('{}')".format(label))
    # Capture receipt ownership before native code can replace a context.
    # A delivery failure must never replace the exception driving Ren'Py.
    nonce = cmd_args.get("nonce")
    remember = _vnf_remember_command_result
    publish = _vnf_client.push_event_sync
    reset_bridge = _vnf_client.reset_bridge
    receipt = _vnf_receipt
    def report_start(success, **fields):
        event = receipt(command="start", nonce=nonce, success=success,
                        label=label, execution_pending=False, **fields)
        if nonce is not None:
            remember(nonce, event)
        publish(event)
    try:
        (getattr(renpy, "run", None) or renpy.display.behavior.run)(renpy.store.Start(label))
    except BaseException as exc:
        # Only Start's actual jump proves the game started. Older SDK
        # control exits derive from Exception too; classify before the
        # ordinary-error policy instead of swallowing them there.
        started = isinstance(exc, renpy.game.JumpOutException)
        if started:
            # Reset only once Start's jump happened, like load: a reset
            # before it left a still-shown title with no transcript or
            # request when Start failed. Synchronous, before the jump
            # can interrupt periodic callbacks.
            try:
                reset_bridge(cause_nonce=nonce)
            except BaseException:
                pass  # Never replace the exception driving Ren'Py.
        fields = {} if started else dict(outcome_unconfirmed=True,
            mutation_may_have_applied=True, retry_safe=False,
            reason="native_start_interrupted",
            error=u"Start was interrupted: {}. Read state before retrying.".format(_vnf_text(exc)))
        if _vnf_native_control_transfer(exc) or not isinstance(exc, Exception):
            try:
                report_start(started, **fields)
            except BaseException:
                pass
            raise exc  # Explicit for Python 2 after a nested caught error.
        report_start(False, **fields)
        return
    _vnf_client.push_event_sync(_vnf_receipt(command="start", success=False,
                                     label=label, reason="start_not_completed",
                                     error="Start returned without starting the game."))

def _vnf_replace_save_file(source, destination):
    """Same-directory replacement; never unlink an existing save first."""
    import os
    if hasattr(os, "replace"):
        os.replace(source, destination)
    elif os.name != "nt":
        os.rename(source, destination)
    else:
        import ctypes
        decode = renpy.exports.fsdecode
        replace = ctypes.windll.kernel32.MoveFileExW
        replace.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
        replace.restype = ctypes.c_int
        if not replace(decode(source), decode(destination), 1):
            raise ctypes.WinError()

def _vnf_create_save_file(source, destination):
    """Move source to destination only while no file is there, in one step.

    A file another writer created first stays untouched and this raises.
    Windows renames never replace a file (Python 2 and 3); elsewhere a
    hard link claims the name. Returns False, with nothing moved, where
    the filesystem has no hard links: no other call there refuses to
    replace a file and also lands the finished archive in one step.
    """
    import os
    import errno
    if os.name == "nt":
        os.rename(source, destination)
        return True
    link = getattr(os, "link", None)
    if link is None:
        return False
    try:
        link(source, destination)
    except OSError as error:
        unsupported = [getattr(errno, name, None) for name in ("EPERM", "EOPNOTSUPP", "ENOTSUP", "ENOSYS")]
        if error.errno in unsupported and not os.path.lexists(destination):
            return False
        raise
    try:
        os.unlink(source)
    except OSError:
        pass  # The save landed; the caller removes leftover staging files.
    return True

def _vnf_save_destination(path):
    import os
    decode = getattr(getattr(renpy, "exports", None), "fsdecode", None)
    if callable(decode):
        path = decode(path)
    return os.path.abspath(path)

def _vnf_save_digest(path):
    import os
    import hashlib
    if not os.path.lexists(path):
        return None
    if os.path.islink(path) or not os.path.isfile(path):
        raise IOError("Save destination is not a regular file")
    value = hashlib.sha256()
    with _vnf_bi_open(path, "rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            value.update(block)
    return value.hexdigest()

def _vnf_save_version(entry, slot):
    if isinstance(entry, renpy.savelocation.FileLocation):
        return _vnf_save_digest(_vnf_save_destination(entry.filename(slot)))
    return entry.mtime(slot)

def _vnf_pin_save_version(approved, entry, slot, version):
    if isinstance(entry, renpy.savelocation.FileLocation):
        approved["files"][_vnf_save_destination(entry.filename(slot))] = version
    else:
        approved["added"][_vnf_bi_id(entry)] = version

def _vnf_held_save_metadata(path):
    # A sync can briefly substitute a different file during slot_json
    # or entry.json. Read the actual displaced archive before deleting it.
    import json
    import zipfile
    with zipfile.ZipFile(path, "r") as archive:
        return json.loads(archive.read("json").decode("utf-8"))

def _vnf_claim_save_file(path, expected, recovery, tag=None):
    """Take only the authorized file. Restore it on failure without clobbering a sync."""
    import contextlib
    import os
    import tempfile

    @contextlib.contextmanager
    def claim():
        if expected is None:
            if os.path.lexists(path):
                raise IOError("A save appeared before publication")
            yield None
            return
        fd, held = tempfile.mkstemp(prefix=".v", dir=os.path.dirname(path))
        os.close(fd)
        try:
            if os.name != "nt":
                # Establish no-replace support before moving anything.
                probe = held + ".link"
                os.link(held, probe)
                os.unlink(probe)
            _vnf_replace_save_file(path, held)
        except BaseException:
            # A replacement interrupted after the move may already
            # have captured a save. Only discard an empty placeholder.
            if os.path.getsize(held):
                recovery.append(held)
            else:
                os.unlink(held)
            raise
        try:
            if _vnf_save_digest(held) != expected:
                raise IOError("Save was replaced before the write")
            if tag is not None and _vnf_save_metadata_owner(_vnf_held_save_metadata(held), tag) != "own":
                raise IOError("The save being replaced belongs to another owner")
            yield held
        except BaseException:
            if os.path.lexists(held):
                try:
                    if not _vnf_create_save_file(held, path):
                        recovery.append(held)
                except BaseException:
                    recovery.append(held)
                    raise
            raise
        else:
            # Publication (including quick rotation) has committed.
            # A locked staging file cannot turn it back into a failure.
            try:
                os.unlink(held)
            except OSError:
                pass
    return claim()

def _vnf_shared_cycle(prefix, kept, approved, recovery):
    """Use the SDK's rotation order, guarding its destructive file moves."""
    import threading
    owner = threading.current_thread().ident
    versions = approved["rotation"]
    location = renpy.loadsave.location
    active = getattr(location, "active_locations", None)
    authorized = approved["locations"]
    patched = _VNF_NATIVE_LIST_TYPE()
    absent = _VNF_NATIVE_OBJECT_TYPE()

    def checked_locations():
        if threading.current_thread().ident != owner:
            return active()
        current = _VNF_NATIVE_LIST_TYPE(active())
        if (len(current) != len(authorized)
                or _vnf_bi_any(entry is not authorized[i] for i, entry in enumerate(current))):
            raise IOError("The save locations changed before rotation")
        return current

    def guarded(entry, original):
        def rename(old, new):
            if threading.current_thread().ident != owner:
                return original(old, new)
            with renpy.savelocation.disk_lock:
                source = _vnf_save_destination(entry.filename(old))
                target = _vnf_save_destination(entry.filename(new))
                before = versions[source]
                if before is None:
                    if _vnf_save_digest(source) is not None:
                        raise IOError("A new quick save appeared before rotation")
                    return
                with _vnf_claim_save_file(source, before, recovery) as stage:
                    with _vnf_claim_save_file(target, versions[target], recovery, approved["tag"]):
                        if not _vnf_create_save_file(stage, target):
                            raise IOError("Quick save rotation needs safe creation")
                versions[source], versions[target] = None, before
                expose = getattr(getattr(renpy, "util", None), "expose_file", None)
                if callable(expose):
                    expose(target)
                sync = getattr(entry, "sync", None)
                if callable(sync):
                    sync()
                entry.scan()
        return rename

    def install(obj, key, replacement):
        previous = _vnf_bi_vars(obj).get(key, absent)
        setattr(obj, key, replacement)
        patched.append((obj, key, previous))

    try:
        if active is not None:
            install(location, "active_locations", checked_locations)
        for entry in authorized:
            if isinstance(entry, renpy.savelocation.FileLocation):
                install(entry, "rename", guarded(entry, entry.rename))
        _vnf_engine_cycle_saves()(prefix, kept)
    finally:
        for obj, key, previous in _vnf_bi_reversed(patched):
            if previous is absent:
                delattr(obj, key)
            else:
                setattr(obj, key, previous)

def _vnf_verified_save(slot, name, overwrite, backend_checked=False, approved=None):
    """Verify native serialization and protect prior files until all stores finish.

    Only this command's SaveRecord is redirected. Autosaves and other slots
    retain the engine's own writer. Native safe_rename can therefore lose an
    owned staging file, but cannot delete an existing player save.
    backend_checked: the caller already ran _vnf_save_backend_refusal.
    """
    import os
    import shutil
    import tempfile
    import threading
    import zipfile
    if not backend_checked:
        refusal = _vnf_save_backend_refusal()
        if refusal is not None:
            return refusal
    native_save = getattr(renpy.loadsave, "save", None)
    if not callable(native_save):
        # Checked before the call: once called, game code runs from its first step.
        return _vnf_refusal(reason="save_backend_unverifiable", mutation_may_have_applied=False,
            error="This save backend cannot verify a completed write. Nothing was saved.")
    location = renpy.loadsave.location
    disk_lock = renpy.savelocation.disk_lock
    owner = threading.current_thread().ident
    original_save = location.save
    absent = _VNF_NATIVE_OBJECT_TYPE()
    own_save = _vnf_bi_vars(location).get("save", absent)
    rows, temporary, retained = _VNF_NATIVE_LIST_TYPE(), _VNF_NATIVE_LIST_TYPE(), _VNF_NATIVE_LIST_TYPE()
    # Locations the game added: whether each held this slot before.
    game_rows = _VNF_NATIVE_LIST_TYPE()
    state = _VNF_NATIVE_DICT_TYPE(entered=False, locked=False, returned=False)

    def restore_attribute(obj, key, previous):
        if previous is absent:
            delattr(obj, key)
        else:
            setattr(obj, key, previous)

    filename = _vnf_save_destination
    digest = _vnf_save_digest

    def sibling(path):
        fd, created = tempfile.mkstemp(prefix=".v", dir=os.path.dirname(path))
        os.close(fd)
        temporary.append(created)
        return created

    def save_record(native_slot, record):
        if native_slot != slot or threading.current_thread().ident != owner:
            return original_save(native_slot, record)
        if state["entered"]:
            raise IOError("Native save entered the same slot writer twice")
        state["entered"] = True
        # Native serialization and callbacks have finished. Lock only now:
        # an earlier callback may itself wait for the autosave worker.
        disk_lock.acquire()
        state["locked"] = True
        entries = _vnf_file_save_locations(location)
        if entries is None:
            raise IOError("Unsupported non-file save location")
        # Compare the actual writers and each destination separately,
        # including absent copies in a slot that exists somewhere else.
        game_entries = _vnf_game_save_locations(location)
        state["game_locations"] = len(game_entries)
        for entry in game_entries:
            entry.scan()
            held = entry.mtime(slot)
            if held is not None and not overwrite:
                raise IOError("Save appeared before writing; overwrite was not authorized")
            game_rows.append(_VNF_NATIVE_DICT_TYPE(entry=entry, before=held, attempted=False))
        if approved is not None:
            files, added = approved["files"], approved["added"]
            if (_VNF_NATIVE_SET_TYPE(filename(entry.filename(slot)) for entry in entries)
                    != _VNF_NATIVE_SET_TYPE(files)
                    or _VNF_NATIVE_DICT_TYPE((_vnf_bi_id(row["entry"]), row["before"]) for row in game_rows)
                    != added):
                raise IOError("The save locations changed after authorization")
        for entry in entries:
            path = filename(entry.filename(slot))
            if _vnf_bi_any(os.path.normcase(row["path"]) == os.path.normcase(path) for row in rows):
                # Native locations may use different spellings of one file.
                # Preserve their callbacks, but own only one backup/commit.
                continue
            before = digest(path)
            if approved is not None and before != files[path]:
                raise IOError("Save changed after authorization; overwrite was not authorized")
            if before is not None and not overwrite:
                raise IOError("Save appeared before writing; overwrite was not authorized")
            row = _VNF_NATIVE_DICT_TYPE(path=path, before=before, backup=None, after=None, attempted=False)
            rows.append(row)
            if before is not None:
                row["backup"] = sibling(path)
                shutil.copyfile(path, row["backup"])
                if digest(row["backup"]) != before or digest(path) != before:
                    raise IOError("Save changed while its previous version was being preserved")
        native_writer = record.write_file
        own_writer = _vnf_bi_vars(record).get("write_file", absent)

        def write_file(destination):
            path = filename(destination)
            matches = [row for row in rows if os.path.normcase(row["path"]) == os.path.normcase(path)]
            if not matches and state.get("writing_added"):
                # A location the game added writes its own file: not ours to check.
                return native_writer(destination)
            if len(matches) != 1:
                raise IOError("Native writer selected an unexpected save destination")
            row = matches[0]
            if row["attempted"]:
                # This SaveRecord already committed the shared destination.
                # An intervening change must retain the rollback uncertainty.
                if digest(path) != row["after"]:
                    raise IOError("Save destination changed before repeated native write")
                return
            stage = sibling(path)
            if os.path.lexists(stage + ".new"):
                raise IOError("Native staging path is already occupied")
            temporary.append(stage + ".new")
            native_writer(stage)
            # A placeholder or an unchanged destination is not a save.
            # Read the new archive, including its CRCs and serialized log.
            with zipfile.ZipFile(stage, "r") as archive:
                if archive.testzip() is not None or archive.read("log") != record.log:
                    raise IOError("Native save archive did not verify")
            row["after"] = digest(stage)
            if digest(path) != row["before"]:
                raise IOError("Save destination changed before replacement")
            if row["before"] is None and (not overwrite or approved is not None):
                # Without overwrite permission the slot must still be
                # free when the file lands: a save another writer
                # completes after the check above is kept, not replaced.
                try:
                    created = _vnf_create_save_file(stage, path)
                except EnvironmentError:
                    if not os.path.lexists(path):
                        raise
                    rows.remove(row)  # Not ours: rollback leaves it alone.
                    raise IOError("Save appeared before writing; overwrite was not authorized")
                if not created:
                    state["no_replace_unavailable"] = True
                    raise IOError("This save folder cannot create a new save without risking replacing one")
                row["attempted"] = True
            elif approved is not None:
                with _vnf_claim_save_file(path, row["before"], retained, approved["tag"]):
                    if not _vnf_create_save_file(stage, path):
                        raise IOError("The save folder does not support safe creation")
                    row["attempted"] = True
            else:
                row["attempted"] = True
                _vnf_replace_save_file(stage, path)
            if digest(path) != row["after"]:
                raise IOError("Replaced save did not verify")
            # SDKs reuse the first completed archive at later locations.
            record.first_filename = path

        def guarded_locations():
            # MultiLocation's native save iterates active_locations once.
            # Guard each individual dispatch, without modifying opaque
            # (possibly slotted) game objects or concurrent callers.
            for entry in active():
                row = _vnf_bi_next((r for r in game_rows if r["entry"] is entry), None)
                if row is None:
                    if not _vnf_bi_any(entry is native for native in entries):
                        raise IOError("Unexpected save location")
                    yield entry
                    continue
                entry.scan()
                if row["attempted"] or entry.mtime(slot) != row["before"]:
                    raise IOError("The game's save location changed before writing")
                if approved is not None and row["before"] is not None and approved["tag"] is not None:
                    if _vnf_save_metadata_owner(entry.json(slot), approved["tag"]) != "own":
                        raise IOError("The game's save location changed owner")
                row["attempted"] = True
                state["writing_added"] = True
                try:
                    yield entry
                finally:
                    state["writing_added"] = False

        def for_save():
            if threading.current_thread().ident != owner or state.get("dispatched"):
                return active()
            state["dispatched"] = True
            return guarded_locations()

        record.write_file = write_file
        try:
            if not game_rows:
                return original_save(native_slot, record)
            active = location.active_locations
            previous = _vnf_bi_vars(location).get("active_locations", absent)
            location.active_locations = for_save
            try:
                return original_save(native_slot, record)
            finally:
                restore_attribute(location, "active_locations", previous)
        finally:
            restore_attribute(record, "write_file", own_writer)

    def rollback():
        unresolved = _VNF_NATIVE_LIST_TYPE()
        for row in _vnf_bi_reversed(rows):
            try:
                current = digest(row["path"])
                if current == row["before"]:
                    continue
                if not row["attempted"] or current != row["after"]:
                    raise IOError("Save changed outside this command; retaining its previous copy")
                if row["before"] is not None and digest(row["backup"]) != row["before"]:
                    raise IOError("Previous save backup did not verify")
                if approved is not None:
                    # Keep the original backup until the restore has
                    # verified. A sync may also race this last check.
                    with _vnf_claim_save_file(row["path"], row["after"], retained):
                        if row["backup"] is not None:
                            restore = sibling(row["path"])
                            shutil.copyfile(row["backup"], restore)
                            if digest(restore) != row["before"] or not _vnf_create_save_file(restore, row["path"]):
                                raise IOError("Could not safely restore the previous save")
                elif row["before"] is None:
                    os.unlink(row["path"])
                else:
                    _vnf_replace_save_file(row["backup"], row["path"])
                if digest(row["path"]) != row["before"]:
                    raise IOError("Restored save did not verify")
            except Exception:
                unresolved.append(row["path"])
                if row["backup"] is not None:
                    retained.append(row["backup"])
        for row in game_rows:
            # The opaque backend offers no compare-and-delete operation.
            # A changed timestamp cannot prove who owns the current copy.
            # Never unlink a player's sync, even after our save returned.
            try:
                entry = row["entry"]
                entry.scan()
                if not row["attempted"] and entry.mtime(slot) == row["before"]:
                    continue
            except Exception:
                pass
            unresolved.append(u"a save location the game added ({})".format(
                _vnf_text(_vnf_bi_type(row["entry"]).__name__)))
        return unresolved

    location.save = save_record
    try:
        native_save(slot, extra_info=name)
        state["returned"] = True
        if not rows or _vnf_bi_any(not row["attempted"] or digest(row["path"]) != row["after"] for row in rows):
            raise IOError("The native save returned without a verified archive at every location")
        if approved is not None and "committed" in approved:
            for row in rows:
                approved["committed"][row["path"]] = row["after"]
        return None
    except BaseException as error:
        unresolved = rollback()
        if state["entered"]:
            try:
                location.scan()
            except Exception:
                pass  # Receipt describes verified file effects, not cached metadata.
        if not isinstance(error, Exception) or isinstance(error, _VNF_CONTROL_EXCEPTIONS):
            raise error
        if unresolved or retained:
            return _VNF_NATIVE_DICT_TYPE(success=False, reason="save_write_unconfirmed",
                outcome_unconfirmed=True, mutation_may_have_applied=True,
                command_retired=True, pending=False, execution_pending=False, retry_safe=False,
                recovery_files=retained[:], unresolved_locations=unresolved,
                native_error=_vnf_text(error),
                error=u"Native save failed and a destination could not be restored. Inspect the slot and retained recovery files; do not blindly repeat or overwrite. {}".format(_vnf_text(error)))
        if state.get("no_replace_unavailable"):
            # Nothing was written; the slot only cannot be filled safely here.
            return _VNF_NATIVE_DICT_TYPE(success=False, reason="save_no_replace_unavailable",
                outcome_unconfirmed=True, mutation_may_have_applied=True,
                command_retired=True, pending=False, execution_pending=False, retry_safe=False,
                save_files_unchanged=True, native_error=_vnf_text(error),
                error=(u"Nothing was saved: this save folder cannot create a new save without possibly replacing one another program writes at the same moment. "
                       + (u"Save again with overwrite to allow that. " if approved is None else
                          u"Choose a save folder that supports safe creation. ")
                       + u"The game's own save code already ran and may have changed game state."))
        # The files are restored, but the engine's save runs game code from
        # its first step: persistent.update, pickling the game's objects
        # (their own reduce hooks) and save_json_callbacks, also when it
        # returned without reaching the slot writer. Their effects are not
        # rolled back, so a retry can repeat them.
        return _VNF_NATIVE_DICT_TYPE(success=False, reason="save_failed_after_game_code",
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            command_retired=True, pending=False, execution_pending=False, retry_safe=False,
            save_files_unchanged=True, native_error=_vnf_text(error),
            error=u"Nothing was saved and previous save files are unchanged, but the game's own save code already ran and may have changed game state. Check the game before saving again. {}".format(_vnf_text(error)))
    finally:
        try:
            restore_attribute(location, "save", own_save)
            for path in temporary:
                if path not in retained:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
        finally:
            if state["locked"]:
                disk_lock.release()

def _vnf_debug_paths(slot):
    """Use the same native filename for admission, archival and load staging."""
    import os
    save_root = _vnf_save_root()
    if isinstance(save_root, bytes) and not isinstance(save_root, _vnf_bi_type(u"")):
        save_root = renpy.exports.fsdecode(save_root)
    root = os.path.join(save_root, "vnflight", "_debug")
    location = getattr(renpy.loadsave, "location", None)
    native = _vnf_file_save_locations(location) if location is not None else None
    if native:
        destination = _vnf_save_destination(native[0].filename(slot))
        name = os.path.basename(destination)
    else:
        suffix = getattr(renpy, "savegame_suffix", None)
        if suffix is None:
            suffix = "-LT1.save" if os.path.exists(os.path.join(root, slot + "-LT1.save")) else ".save"
        name = slot + suffix
        destination = os.path.join(save_root, name)
    if not name or os.path.basename(name) != name or name in (".", ".."):
        raise IOError("Invalid debug checkpoint filename")
    return os.path.join(root, name), destination

def _vnf_copy_checkpoint(source, version, destination, before, recovery, tag=None):
    """Verify the staged bytes and publish only over the authorized version."""
    import os
    import shutil
    import tempfile
    fd, stage = tempfile.mkstemp(prefix=".v", dir=os.path.dirname(destination))
    os.close(fd)
    try:
        shutil.copyfile(source, stage)
        if _vnf_save_digest(stage) != version:
            raise IOError("Debug checkpoint changed while copying")
        with _vnf_claim_save_file(destination, before, recovery, tag):
            if not _vnf_create_save_file(stage, destination):
                raise IOError("Cannot safely publish the debug checkpoint")
    finally:
        try:
            os.unlink(stage)
        except OSError:
            pass  # Already moved, or temporarily locked after publication.

def _vnf_cmd_save(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    if "name" in cmd_args and not isinstance(cmd_args["name"], basestring):
        return _vnf_refusal(reason="invalid_save_arguments", error="Save name must be text.")
    if cmd_args.get("name") is not None and not cmd_args["name"].strip():
        return _vnf_refusal(reason="invalid_save_arguments",
            error="Save name must not be blank; omit name for a quick save.")
    if "slot" in cmd_args and (not isinstance(cmd_args["slot"], basestring) or not cmd_args["slot"].strip()):
        return _vnf_refusal(reason="invalid_save_arguments", error="Save slot must be non-empty text.")
    refusal = _vnf_flow_command_refusal(cmd_name, cmd_args)
    if refusal is not None:
        return refusal
    # Match native FileSave admission before entering the serializer.
    # A main-menu context is not a playable checkpoint.
    if getattr(renpy.store, "main_menu", False):
        return _vnf_refusal(reason="main_menu_active",
            error="Cannot save at the main menu. Start or load a game first.")
    if getattr(renpy.store, "_in_replay", None):
        return _vnf_refusal(reason="save_blocked_in_replay", error="Cannot save during a replay.")
    if not getattr(renpy.config, "save", True):
        return _vnf_refusal(reason="save_disabled", error="Saving is disabled by the game.")
    # A save with no slot and no name is the game's own Quick Save: one
    # engine slot, replaced each time like the player's quick save.
    _quick = "slot" not in cmd_args and cmd_args.get("name") is None
    if _quick and not getattr(renpy.config, "has_quicksave", True):
        # The game shows no quick saves; one written here would be hidden.
        return _vnf_refusal(reason="invalid_save_arguments",
            error="This game has quick saves turned off; pass slot or name.")
    slot = _vnf_text(cmd_args.get("slot", "1-1"))
    # In a shared save store a named save's slot starts with this slot's tag.
    _vnf_isolate_save_locations()
    _tag = _vnf_shared_save_tag()
    _compact = None
    if cmd_args.get("name_derived") is True:
        slot, _compact = _vnf_named_save_slots(slot, _tag)
    try:
        # The game's slot naming names the written and the quick slots;
        # nothing ran if it raises. Asked once: the write reuses the answers.
        _written = slot if _quick else _vnf_page_one_slot(slot)
        _quick_slot = _vnf_quick_save_slot()
        _quick_rotation = _vnf_quick_save_rotation()
        _reserved = _vnf_quick_save_reserved(_written, _quick_slot, _quick_rotation[0])
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as _names_e:
        return _vnf_refusal(reason="existing_saves_unverifiable",
            error=u"Could not check the game's save slot names: {}".format(_vnf_text(_names_e)))
    if _quick:
        slot = _quick_slot
    if not _quick and (slot.lower().startswith(("auto-", "quick-")) or _reserved):
        return _vnf_refusal(reason="invalid_save_arguments",
            error="Autosave and quicksave slots are reserved for the engine.")
    for _slot_name in (slot, _quick_slot if _quick else _written):
        if not _quick and (_slot_name.lower().startswith(("auto-", "quick-"))
                or (_slot_name.startswith("_") and not
                    (slot.startswith("_vnf_dbg_") and _slot_name == slot))):
            return _vnf_refusal(reason="invalid_save_arguments",
                error="This save slot is reserved for the engine. Choose another slot or use a name.")
        if (not _slot_name or _vnf_bi_any(c in _slot_name for c in '/\\:<>\"|?*')
                or _vnf_bi_any(_vnf_bi_ord(c) < 32 for c in _slot_name) or _slot_name.endswith((".", " "))
                or _slot_name in (".", "..")):
            return _vnf_refusal(reason="invalid_save_arguments", error="Save slot must be a plain filename.")
        if _vnf_sys_mod.version_info[0] < 3:
            try:
                _slot_name.encode("ascii")
            except UnicodeEncodeError:
                return _vnf_refusal(reason="unsupported_save_slot_encoding",
                    error="This engine requires an ASCII save slot. Use save with a name for a Unicode display name, or choose an ASCII slot.")
    _is_debug_save = slot.startswith("_vnf_dbg_")
    if not _quick:
        slot = _written
    if cmd_args.get("name") is not None:
        name = cmd_args.get("name")
    else:
        # The name the game's own FileSave and Quick Save store: save_name.
        name = _vnf_text(getattr(renpy.store, "save_name", u"") or u"")
    overwrite = cmd_args.get("overwrite", False)
    if overwrite is not True and overwrite is not False:
        return _vnf_refusal(reason="invalid_save_arguments", error="overwrite must be a boolean.")
    overwrite = overwrite or _quick
    _other = cmd_args.get("other", False)
    if _other is not True and _other is not False:
        return _vnf_refusal(reason="invalid_save_arguments", error="other must be a boolean.")
    # Every entry point, including numeric/default slots, requires explicit
    # permission to replace a save. A matching display name is not ownership.
    _original = None
    try:
        _location = getattr(renpy.loadsave, "location", None)
        if _location is not None:
            _location.scan()
        _slots = renpy.loadsave.list_slots()
        _collision = _vnf_save_name_collision(slot, _slots, _location)
        if _collision is not None:
            return _vnf_refusal(reason="save_case_collision",
                error=u"Save slot spelling collides with existing slot '{}' .".format(_collision))
        _using_compact = False
        if cmd_args.get("name_derived") is True and not _is_debug_save and slot not in _slots:
            _using_compact = _compact in _slots
            if _using_compact or not _vnf_save_path_fits(slot, _location):
                slot = _compact
            if slot == _compact:
                _collision = _vnf_save_name_collision(slot, _slots, _location)
                if _collision is not None:
                    return _vnf_refusal(reason="save_case_collision",
                        error=u"Save slot spelling collides with existing slot '{}' .".format(_collision))
        _exists = slot in _slots
        _approved = None
        # Even an untagged debug write must identify the exact bytes
        # it published before the archive step can remove those files.
        if (_tag is not None or _is_debug_save) and _location is not None:
            _approved = _VNF_NATIVE_DICT_TYPE(files=_VNF_NATIVE_DICT_TYPE(), added=_VNF_NATIVE_DICT_TYPE(),
                             rotation=_VNF_NATIVE_DICT_TYPE(),
                             tag=None if _other else _tag)
            if not _quick:
                # Pin before reading ownership. A later inventory can
                # veto a write, but cannot grant overwrite permission.
                for _entry in _vnf_active_save_locations(_location):
                    _version = _vnf_save_version(_entry, slot)
                    if not _exists and _version is not None:
                        raise IOError("An unlisted save appeared before authorization")
                    _vnf_pin_save_version(_approved, _entry, slot, _version)
        _debug_version = None
        if _is_debug_save:
            _archive, _primary = _vnf_debug_paths(slot)
            _debug_version = _vnf_save_digest(_archive)
            if _approved is not None:
                _approved["committed"] = _VNF_NATIVE_DICT_TYPE()
        if _exists:
            # Check the compact alias after pinning the versions to be replaced.
            _metadata = _vnf_slot_metadata(slot) or {}
            _original = _vnf_unescape_save_name(_metadata.get("_save_name"))
            if _using_compact and not _vnf_same_save_name(_original, name):
                return _vnf_refusal(slot=_compact, reason="save_alias_collision",
                    error="The compact save slot belongs to another display name. Choose another name or an explicit slot.")
        # Shared saves: replacing the player's or another vnflight slot's
        # save takes other=true besides overwrite=true. The write replaces
        # the slot's copy in every save location, not only the newest.
        _copies = (_vnf_save_copies(slot, _tag, _slots) if _exists and not _quick
                   and _tag is not None else [])
        if _debug_version is not None:
            _exists = True
            if _tag is not None:
                try:
                    _debug_metadata = _vnf_held_save_metadata(_archive)
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    _debug_metadata = None
                _copies.append(_VNF_NATIVE_DICT_TYPE(slot=slot, loaded=True,
                    owner=_vnf_save_metadata_owner(_debug_metadata, _tag)))
        _owner = _vnf_copies_owner(_copies)
        # Older copies other=true replaces that the game does not show.
        _replaced_copies = [(slot, _copy) for _copy in _vnf_hidden_other_copies(_copies)]
        _hidden = (dict(hidden_copy=True) if _owner != "own"
                   and _vnf_hidden_refused_copy(_copies, _owner) is not None else {})
        if _exists and not _quick:
            if not overwrite and _owner != "own":
                return _vnf_refusal(slot=slot, reason="save_exists", other_save=True,
                    save_owner=_owner, existing_name=_original, error=_vnf_other_save_error(slot, _owner,
                        u"Choose another slot or name, or pass overwrite=true and other=true to replace it.",
                        u"Choose another slot or name, or pass --overwrite and --other to replace it.",
                        copies=_copies), **_hidden)
            if not overwrite:
                return _vnf_refusal(slot=slot, reason="save_exists",
                    existing_name=_original,
                    error=u"Save slot '{}' already exists. Choose another slot or explicitly pass overwrite=true.".format(slot))
            if _owner != "own" and not _other:
                return _vnf_refusal(slot=slot, reason="save_not_own", other_save=True,
                    save_owner=_owner, existing_name=_original, error=_vnf_other_save_error(slot, _owner,
                        u"Pass other=true as well to replace it.", u"Pass --other as well to replace it.",
                        copies=_copies), **_hidden)
        if not _quick:
            # The quick save checks this in its plan, with its rotation names.
            _folders = _vnf_save_folder_ambiguity([slot], _location)
            if _folders is not None:
                return _vnf_refusal(slot=slot, reason="existing_saves_unverifiable",
                    error=u"Could not verify existing saves: " + _folders)
        if _quick:
            # The quick save's renames and final write, in execution order,
            # per save location: what it destroys, before anything moves.
            try:
                _quick_plan = _vnf_quick_save_plan(slot, _quick_rotation, _tag, _slots, _approved)
            except Exception:
                # A store the quick save cannot use at all says so, rather
                # than that its saves could not be read.
                _early = _vnf_quick_save_backend_refusal()
                if _early is not None:
                    return dict(_early, slot=slot)
                raise
        if _quick and _tag is not None:
            # Never the player's or another vnflight slot's save without
            # the explicit choice: not the oldest quick save the rotation
            # drops, nor one the final write lands on.
            _others = [_copy for _copy in _quick_plan if _copy["owner"] != "own"]
            if _others and not _other:
                _dropped = _others[0]["slot"]
                _dropped_copies = [_copy for _copy in _quick_plan if _copy["slot"] == _dropped]
                _dropped_owner = _vnf_copies_owner(_dropped_copies)
                return _vnf_refusal(slot=_dropped, reason="save_not_own", other_save=True,
                    save_owner=_dropped_owner, error=_vnf_other_save_error(_dropped, _dropped_owner,
                        u"A quick save now would delete it. Give the save a name instead, or pass other=true to let the quick save replace it.",
                        u"A quick save now would delete it. Save with a name instead, `save --name ...`, or pass --other to let the quick save replace it.",
                        copies=_dropped_copies),
                    **(dict(hidden_copy=True) if _vnf_hidden_refused_copy(_dropped_copies, _dropped_owner)
                       is not None else {}))
            # A game backend offers no conditional rename. Even an empty
            # listing cannot authorize it: a sync during an earlier native
            # move may insert a player's checkpoint at the destination.
            if (not _other and _quick_rotation[1] > 1 and _approved is not None
                    and _approved["added"]):
                return _vnf_refusal(slot=slot, reason="existing_saves_unverifiable",
                    error=u"The game added a save location where rotating quick saves could replace "
                          u"a synced save. Nothing was saved. Save with a name instead.")
            _replaced_copies.extend((_copy["slot"], _copy) for _copy in _others if not _copy["loaded"])
        if not _vnf_save_path_fits(slot, _location):
            return _vnf_refusal(slot=slot, reason="save_path_too_long",
                mutation_may_have_applied=False, retry_safe=True,
                error="A native save destination or its .new temporary path exceeds the Windows path budget. Choose a shorter slot or a shorter configured save directory. Nothing was saved.")
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as _collision_e:
        return _vnf_refusal(reason="existing_saves_unverifiable",
            error=u"Could not verify existing saves: {}".format(_vnf_text(_collision_e)))
    _vnf_log(u"Saving to slot '{}'{}".format(slot, " (debug)" if _is_debug_save else ""))
    _vnf_command_phase("executing")
    _quick_fields = {}
    try:
        if _quick:
            # Stored as the game's own Quick Save stores save_name: unescaped.
            _write_result, _quick_fields = _vnf_quick_save_write(slot, _vnf_text(name), _slots, _quick_rotation, _approved)
            # What the final write replaced, from the plan: a save the game
            # showed (possibly one the rotation had just moved onto slot).
            _shown = [_copy for _copy in _quick_plan if _copy["write"] and _copy["loaded"]]
            _exists = bool(_shown)
            _original = _shown[0]["name"] if _shown else None
        elif _approved is not None:
            _display = _vnf_text(name) if cmd_args.get("name") is None else _vnf_escape_save_name(_vnf_text(name))
            _write_result = _vnf_verified_save(slot, _display, overwrite, approved=_approved)
        elif cmd_args.get("name") is None:
            # The game's own save_name, stored as its FileSave stores it.
            _write_result = _vnf_verified_save(slot, _vnf_text(name), overwrite)
        else:
            _write_result = _vnf_verified_save(slot, _vnf_escape_save_name(_vnf_text(name)), overwrite)
        if _write_result is not None:
            return dict(_write_result, slot=slot)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as _save_e:
        # MultiLocation writes sequentially. An exception may follow a
        # durable primary save or leave a temporary file at a later location.
        # This command has finished; polling or resubmitting cannot fix it.
        return dict(success=False, slot=slot, reason="save_write_unconfirmed",
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            command_retired=True, pending=False, execution_pending=False, retry_safe=False,
            error=u"Native save failed; one or more locations may already contain this save or a temporary file. Inspect the slot and choose a new slot if needed; do not blindly repeat or overwrite. Native error: {}".format(_vnf_text(_save_e)))
    # Archive the verified write before retiring any native copy.
    if _is_debug_save:
        recovery = _VNF_NATIVE_LIST_TYPE()
        try:
            import os
            location = renpy.loadsave.location
            native = _vnf_file_save_locations(location) or ()
            paths = [_vnf_save_destination(entry.filename(slot)) for entry in native]
            if not paths or paths[0] != _primary or _vnf_debug_paths(slot) != (_archive, _primary):
                raise IOError("Debug save location changed")
            versions = _approved["committed"]
            if _VNF_NATIVE_SET_TYPE(paths) != _VNF_NATIVE_SET_TYPE(versions):
                raise IOError("Debug save destinations changed")
            debug_dir = os.path.dirname(_archive)
            if not _vnf_os.path.isdir(debug_dir):
                _vnf_os.makedirs(debug_dir)
            published = versions[_primary]
            _vnf_copy_checkpoint(_primary, published, _archive, _debug_version,
                                 recovery, None if _other else _tag)
            for path, version in versions.items():
                with _vnf_claim_save_file(path, version, recovery):
                    # If a sync already replaced the archive, restore
                    # the claimed native copy instead of discarding it.
                    if _vnf_save_digest(_archive) != published:
                        raise IOError("Debug archive changed during cleanup")
            location.scan()
            if _vnf_save_digest(_archive) != published:
                raise IOError("Debug archive changed before verification")
        except Exception as error:
            return dict(success=False, slot=slot, reason="debug_save_cleanup_failed",
                outcome_unconfirmed=True, mutation_may_have_applied=True, recovery_files=recovery,
                command_retired=True, pending=False, execution_pending=False, retry_safe=False,
                error=u"Debug save was written but archival or cleanup failed. Inspect the slot before another save: {}".format(_vnf_text(error)))
    try:
        # Locations the game added (a cloud sync, say) got the engine's
        # copy too; vnflight checked its write in its own file locations.
        _game_locations = len(_vnf_game_save_locations(renpy.loadsave.location))
    except Exception:
        _game_locations = 0
    if _game_locations > 0:
        _quick_fields["unchecked_game_locations"] = _game_locations
    if _replaced_copies:
        # With other=true: older copies in other save folders, not shown
        # by the game, that this save replaced (the shown one is
        # previous_name or dropped_slot).
        _quick_fields["replaced_copies"] = [dict(slot=_vnf_text(_copy_slot), owner=_copy["owner"],
                                                 name=_copy["name"])
                                            for _copy_slot, _copy in _replaced_copies]
    _vnf_client.push_event(_vnf_receipt(command=cmd_name, success=True,
        slot=slot, overwritten=_exists, previous_name=_original,
        **_quick_fields))

def _vnf_cmd_load(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    _load_attempt = None
    def _report_partial_failure(error):
        # Keep nested exception handling out of the native except frame:
        # Python 2's bare raise must retain both exception and traceback.
        try:
            _vnf_finish_load_attempt(_load_attempt, success=False,
                reason="load_state_changed", mutation_may_have_applied=True,
                outcome_unconfirmed=True, command_retired=True,
                pending=False, execution_pending=False, retry_safe=False,
                error="The load failed after replacing game state. Use the engine's error screen to recover; do not assume the previous state is intact. " + _vnf_text(error))
        except Exception:
            pass
    def _report_load_failure(error, reason=None):
        # The one classifier for a load that failed or was interrupted
        # before the engine replaced the game. Ren'Py 8.5 runs the game's
        # before_load label and config.before_load_callbacks before
        # unpickling, so a later failure leaves the log unchanged but not
        # the game; a retry would run that code again.
        try:
            hooks_ran = bool(renpy.exports.has_label("_before_load") and (
                renpy.exports.has_label("before_load")
                or getattr(renpy.config, "before_load_callbacks", None)))
        except Exception:
            hooks_ran = False
        if hooks_ran:
            _vnf_finish_load_attempt(_load_attempt, success=False, reason=reason or "load_state_changed",
                outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False,
                error=error + " (the game's before-load code may already have run)")
        elif reason is not None:
            _vnf_finish_load_attempt(_load_attempt, success=False, reason=reason, error=error)
        else:
            _vnf_finish_load_attempt(_load_attempt, **_vnf_refusal(reason="load_error",
                mutation_may_have_applied=False, error=error))
    if "slot" in cmd_args and (not isinstance(cmd_args["slot"], basestring) or not cmd_args["slot"].strip()):
        return _vnf_refusal(reason="invalid_load_arguments", error="Load slot must be non-empty text.")
    if getattr(renpy.store, "_in_replay", None):
        return _vnf_refusal(reason="load_blocked_in_replay",
                    error="Cannot load during a replay.")
    slot = _vnf_text(cmd_args.get("slot", ""))
    if _vnf_bi_any(c in slot for c in ("/", "\\", ":", "\x00")) or slot in (".", ".."):
        return _vnf_refusal(reason="invalid_load_arguments", error="Save slot must be a plain filename.")
    if slot.startswith("_") and not slot.startswith("_vnf_dbg_"):
        # As for save: "_" slots are the engine's own (saves() hides them).
        return _vnf_refusal(reason="invalid_load_arguments",
            error=_vnf_guidance(u"This save slot is reserved for the engine. <Use saves()> to list the save slots."))
    _created_debug_files = _VNF_NATIVE_LIST_TYPE()
    _scan_debug = None
    _cleanup_entry = _vnf_engine_entry
    _quick_written = None
    try:
        _is_debug_load = slot.startswith("_vnf_dbg_")
        if not slot:
            slot, _quick_written, _quick_refusal = _vnf_bare_quick_load_target()
            if _quick_refusal is not None:
                _vnf_client.push_event_sync(_vnf_receipt(command=cmd_name, **_quick_refusal))
                return
        _vnf_isolate_save_locations()
        if _is_debug_load:
            # A private store must be installed before staging, even if the
            # game moved config.savedir. Never replace a live slot.
            try:
                import os
                _src, _dst = _vnf_debug_paths(slot)
                _scan_debug = renpy.loadsave.location.scan
                _version = _vnf_save_digest(_src)
                if _version is not None and not os.path.lexists(_dst):
                    _vnf_copy_checkpoint(_src, _version, _dst, None, _VNF_NATIVE_LIST_TYPE())
                    _created_debug_files.append((_dst, _version))
                    _scan_debug()
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as error:
                return _vnf_refusal(reason="existing_saves_unverifiable", slot=slot,
                    error=u"Could not prepare the debug checkpoint for loading: {}".format(_vnf_text(error)))
        _vnf_log(u"Loading from slot '{}'{}".format(slot, " (debug)" if _is_debug_load else ""))
        try:
            _available_slots = renpy.loadsave.list_slots()
        except Exception:
            _available_slots = None
        _listed = _available_slots is not None
        _tag = _vnf_shared_save_tag()
        _named_slots = []
        if _listed and cmd_args.get("name_derived") is True:
            # A named save's slot starts with its vnflight slot's tag: this
            # slot's first, then the player's (no tag) and other slots'.
            import re
            _tags = [_tag] if _tag is not None else []
            _tags.append(None)
            if _tag is not None:
                _found_tags = _VNF_NATIVE_SET_TYPE()
                for _name in _available_slots:
                    _match = (re.match(u"1-vnf([0-9a-f]{32})_", _name)
                              if isinstance(_name, basestring) else None)
                    if _match:
                        _found_tags.add(_match.group(1))
                _found_tags.discard(_tag)
                _tags.extend(_vnf_bi_sorted(_found_tags))
            for _each in _tags:
                _named_slots.append(_vnf_named_save_slots(slot, _each))
            slot = _named_slots[0][0]
            for _full, _short in _named_slots:
                if _full in _available_slots or _short in _available_slots:
                    slot = _full
                    break
        _resolved_compact = False
        _exact = _listed and slot in _available_slots
        # A listed physical name never goes through the game's slot naming:
        # its callback need not accept a physical name as a logical one.
        _page_slot = (slot if _exact or _quick_written is not None
                      else _vnf_page_one_slot(slot))
        if _exact:
            pass  # Physical names from saves() and save receipts load as named.
        elif _listed and cmd_args.get("name_derived") is True:
            _compact = _VNF_NATIVE_DICT_TYPE(_named_slots)[slot]
            if _compact in _available_slots:
                _stored_name = _vnf_unescape_save_name(
                    (_vnf_slot_metadata(_compact) or {}).get("_save_name"))
                if _vnf_same_save_name(_stored_name, cmd_args.get("display_name")):
                    slot = _compact
                    _resolved_compact = True
        elif _vnf_bare_number_slot(slot) or (len(slot.split(u"-")) == 2
                and _vnf_bi_all(_vnf_bare_number_slot(part) for part in slot.split(u"-"))):
            # An unlisted number is the file save(slot=number) writes: what
            # the game's Load page 1 shows for it (named when missing).
            slot = _page_slot
        elif _listed and _page_slot in _available_slots:
            # The short page-one alias, only when the exact name does not exist.
            slot = _page_slot
        if _available_slots is not None and slot not in _available_slots:
            # Name the slot; a load with no saves at all says so plainly.
            _any_save = _vnf_bi_any(isinstance(_name, basestring) and not _name.startswith("_")
                                    for _name in _available_slots)
            _vnf_client.push_event_sync(_vnf_receipt(command=cmd_name, slot=slot,
                **_vnf_refusal(reason="save_slot_not_found", error=_vnf_guidance(
                    u"Save slot '{}' not found. <Use saves()> to list the save slots.", slot)
                    if _any_save else u"No saves yet.")))
            return
        _load_fn = (
            getattr(renpy.exports, "load", None)
            or getattr(renpy, "load", None)
            or getattr(getattr(renpy, "loadsave", None), "load", None)
        )
        if not callable(_load_fn):
            raise Exception("No Ren'Py load function is available")

        def _vnf_reset_after_load_transfer():
            # A public Ren'Py load normally raises a control-flow
            # exception. Reset only after that transfer: clearing the
            # request/bridge before the call made corrupt-save failures leave
            # the still-visible current scene disconnected from vnflight.
            _vnf_clear_active_request()
            _vnf_autoskip.reset()
            _vnf_deferred_choice[0] = None
            _vnf_pending_vis_check[0] = None
            _vnf_client.reset_bridge(keep_history=True)
            return _vnf_new_restore((cmd_args or {}).get("nonce"))

        def _observe_load_transfer(error):
            # Python 2 keeps exception state per frame. Handle optional
            # bookkeeping faults here so the caller's bare raise retains
            # the native exception and its complete original traceback.
            _load_attempt["calling"] = False
            _load_attempt["transferred"] = True
            try:
                _load_attempt["transferred_at"] = _vnf_clock()
            except BaseException:
                pass  # Optional bookkeeping must never replace the native exception.
            if _load_attempt.get("log") is None:
                loaded_log = getattr(error, "log", None)
                if loaded_log is None:
                    loaded_log = getattr(getattr(renpy, "game", None), "log", None)
                if loaded_log is not _log_before_load:
                    _load_attempt["log"] = loaded_log
            try:
                restore = _vnf_reset_after_load_transfer()
                _load_attempt["restore"] = restore
                _load_receipt["restore_id"] = restore["restore_id"]
            except BaseException:
                _load_receipt.update(reason="load_bookkeeping_failed", retry_safe=False,
                    warning="The engine began a load, but vnflight could not prepare its restored view. Read state before continuing; do not repeat the load.")
            try:
                _remember_load(_load_nonce, _load_receipt)
            except BaseException:
                pass
            try:
                _vnf_log(u"Load transfer started from slot '{}' ({})".format(
                    slot, _vnf_text(_vnf_bi_type(error).__name__)))
            except BaseException:
                pass

        # Metadata/callable preparation can invoke engine or adapter hooks.
        # Recheck at the actual load boundary, not only command admission.
        if getattr(renpy.store, "_in_replay", None):
            return _vnf_refusal(reason="load_blocked_in_replay",
                        error="Cannot load during a replay.")
        _log_before_load = getattr(getattr(renpy, "game", None), "log", None)
        _quick_notice = None
        if _quick_written is not None and slot != _quick_written:
            # A failed quick save can leave the newest quick slot empty. Read
            # now, next to the load, and said before it runs: it states the
            # target, not an outcome.
            try:
                _quick_missing = _quick_written not in renpy.loadsave.list_slots()
            except Exception:
                _quick_missing = False  # Say only what is known.
            if _quick_missing:
                _quick_notice = u"There is no quick save in '{}'; this load targets the older quick save '{}'.".format(
                    _quick_written, slot)
        _owner = "own"
        _check_owner = _tag is not None and cmd_args.get("other") is not True
        if _resolved_compact:
            # The selected file may have changed after resolving the
            # compact alias. Check both facts on the same final read.
            _metadata = _vnf_slot_metadata(slot) or {}
            _stored_name = _vnf_unescape_save_name(_metadata.get("_save_name"))
            if not _vnf_same_save_name(_stored_name, cmd_args.get("display_name")):
                _vnf_client.push_event_sync(_vnf_receipt(command=cmd_name, slot=slot,
                    **_vnf_refusal(reason="save_slot_not_found", error=_vnf_guidance(
                        u"The named save changed. <Use saves()> to list the save slots."))))
                return
            if _check_owner:
                _owner = _vnf_save_metadata_owner(_metadata, _tag)
        elif _check_owner:
            _owner = _vnf_save_owner_kind(slot, _tag)
        if _owner != "own":
            # Shared saves: loading the player's or another vnflight slot's is a choice.
            _vnf_client.push_event_sync(_vnf_receipt(command=cmd_name, slot=slot,
                **_vnf_refusal(reason="save_not_own", other_save=True, save_owner=_owner,
                    error=_vnf_other_save_error(slot, _owner, u"Pass other=true to load it anyway.",
                                                u"Pass --other to load it anyway."))))
            return
        # Older engines replace the store before raising RestartContext.
        # Capture the receipt and its delivery path before that boundary.
        _load_nonce = cmd_args.get("nonce")
        _vnf_command_phase("executing")
        _load_attempt = _vnf_begin_load_attempt(_load_nonce, slot)
        _load_receipt = _load_attempt["receipt"]
        if _quick_notice is not None:
            _load_receipt["warning"] = _quick_notice
        _remember_load = _vnf_remember_command_result
        _load_attempt["load_code"] = getattr(_load_fn, "__code__", None)
        restore_reader = None
        try:
            # The SDK reopens the slot after admission. Check the actual
            # log it read against metadata from the same archive before
            # returning it to the SDK for signature checks and decoding.
            store = getattr(renpy.loadsave, "location", None)
            native_read = getattr(store, "load", None)
            if native_read is not None and (_check_owner or _resolved_compact):
                previous = store.__dict__.get("load")
                def restore_reader():
                    if store.__dict__.get("load") is checked_read:
                        if previous is None:
                            del store.load
                        else:
                            store.load = previous
                def checked_read(name):
                    import json
                    import zipfile
                    restore_reader()  # Nested native loads keep their own policy.
                    if name != slot:
                        raise ValueError("The requested save slot changed.")
                    newest = getattr(store, "newest", None)
                    entry = newest(name) if callable(newest) else store
                    path = entry.filename(name)
                    data = native_read(name)
                    # Newer SDKs return (log, signatures), older ones just log.
                    log = data[0] if isinstance(data, _vnf_bi_type(())) else data
                    with zipfile.ZipFile(path, "r") as archive:
                        metadata = json.loads(archive.read("json").decode("utf-8"))
                        if (_check_owner and _vnf_save_metadata_owner(metadata, _tag) != "own"
                                or _resolved_compact and not _vnf_same_save_name(
                                    _vnf_unescape_save_name(metadata.get("_save_name")),
                                    cmd_args.get("display_name"))
                                or log != archive.read("log")):
                            raise ValueError("The selected save changed during load.")
                    return data
                store.load = checked_read
            _load_fn(slot)
        except BaseException as _load_e:
            if _vnf_is_load_success_exception(_load_e):
                # RestartTopContext can also mean load_failed_label, and
                # modern UnfreezeException precedes the actual unfreeze.
                # Only the matching after_load callback proves application.
                if _load_attempt.get("retired"):
                    raise
                _observe_load_transfer(_load_e)
                raise
            if isinstance(_load_e, _VNF_CONTROL_EXCEPTIONS):
                # Quit/Jump did not apply this load. Keep that known outcome
                # with its nonce while preserving the engine's control flow;
                # the game's before-load code may already have run.
                _report_load_failure("Load interrupted by " + _vnf_text(
                    _vnf_bi_type(_load_e).__name__) + ".", reason="load_interrupted")
                raise
            if not isinstance(_load_e, Exception):
                _vnf_log(u"Load raised {} (propagating)".format(
                    _vnf_text(_vnf_bi_type(_load_e).__name__)))
                raise _load_e  # KeyboardInterrupt, SystemExit, other engine control flow
            if getattr(getattr(renpy, "game", None), "log", None) is not _log_before_load:
                # Older unfreeze implementations replace the log and stores
                # before checking whether the saved script can be resumed.
                # Preserve the native error screen and never describe that
                # partial load as a clean refusal.
                _load_e._vnf_load_state_changed = True
                _report_partial_failure(_load_e)
                raise
            _report_load_failure(_vnf_text(_load_e))
        else:
            # All supported engines leave this call through control flow on
            # success. A normal return includes the save-token refusal path.
            _vnf_finish_load_attempt(_load_attempt, success=False, reason="load_declined",
                error="The engine declined to load the save.")
        finally:
            if restore_reader is not None:
                restore_reader()
    finally:
        if _load_attempt is not None:
            _load_attempt["calling"] = False
        # A sync may have replaced the staged checkpoint during the load.
        for path, version in _created_debug_files:
            recovery = _VNF_NATIVE_LIST_TYPE()
            try:
                if _vnf_save_digest(path) == version:
                    with _vnf_claim_save_file(path, version, recovery):
                        pass
            except Exception:
                _vnf_log(u"Could not retire staged checkpoint {}. Recovery files: {}".format(path, recovery))
        if _created_debug_files and _scan_debug is not None:
            _cleanup_entry(_scan_debug)


def _vnf_cmd_rollback(cmd_name, cmd_args):
    # Same as rewind: honour the game's rollback settings and report
    # success only once the engine actually rolled back. The old
    # rollback(force=True) bypassed a game's own rollback disable and
    # reported success before running.
    return _vnf_cmd_rewind(cmd_name, cmd_args)

def _vnf_cmd_advance(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    refusal = _vnf_flow_command_refusal(cmd_name, cmd_args)
    if refusal is not None:
        return refusal
    _block_reason = _vnf_story_advance_block_reason()
    if _block_reason:
        _vnf_client.push_event(_vnf_receipt(command=cmd_name, **_block_reason))
    else:
        return _vnf_queue_native_command(cmd_name, cmd_args, Return(True), kind="advance")

def _vnf_command_key_alias(key, names, seen=None, budget=None):
    """Recognize named engine routes, including game-defined aliases.

    A single physical key is not the whole command: blocking PageUp does
    not block mouse-wheel rollback. Only a binding of the semantic route
    (or an alias containing it) declares a command-wide screen override.
    """
    if seen is None:
        seen = set()
    if budget is None:
        budget = [256]
    budget[0] -= 1
    if len(seen) >= 64 or budget[0] < 0:
        raise ValueError("Cyclic or oversized key aliases")
    parts = _vnf_key_sequence(key)
    if parts is not None:
        return _vnf_bi_any(_vnf_command_key_alias(part, names, seen.copy(), budget) for part in parts)
    if not isinstance(key, basestring):
        return False
    if key in names:
        return True
    if key in seen:
        raise ValueError("Cyclic key alias")
    seen.add(key)
    for field in ("keymap", "default_keymap", "key_aliases"):
        mapping = getattr(renpy.config, field, {})
        if key in mapping:
            return _vnf_command_key_alias(mapping[key], names, seen, budget)
    return False

def _vnf_key_dispatch_known(node, children=None, wrapper=False):
    """Whether node dispatches a key with the SDK's own code, in a known order.

    With children None, node is a Keymap: True when its event is the
    SDK's Keymap.event (the first matching binding runs and, capturing,
    ends dispatch). Otherwise True when node offers the key to children
    last child first, as this scan visits them: the SDK's MultiBox.event
    without order_reverse, or the SDK's ScreenDisplayable/Transform event
    on one of the screen's single-child wrappers. Raw class and instance
    dictionaries are read, so a game subclass that overrides event, or an
    instance attribute, is never taken for the SDK's dispatch.
    """
    def sdk(name):
        method = (getattr(_vnf_runtime, "key_dispatch_events", None) or {}).get(name)
        fields = _vnf_binding_instance_dict(node)
        return (method is not None and fields is not None and "event" not in fields
                and _vnf_key_class_attr(_vnf_bi_type(node), "event") is method)
    try:
        if children is None:
            return sdk("Keymap")
        if wrapper and len(children) == 1 and (sdk("ScreenDisplayable") or sdk("Transform")):
            return True
        return sdk("MultiBox") and not getattr(getattr(node, "style", None), "order_reverse", True)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_screen_command_refusal(kind):
    """Do not bypass a screen's explicit override of a native command.

    Inspect visible native Keymap storage without executing its action.
    A plain native action for the same verb remains usable; callbacks and
    replacement actions must be used through the game's own controls.
    Native dispatch stops at the first capturing binding on the route:
    where every widget on the way dispatches with the SDK's own code in
    this scan's order (_vnf_key_dispatch_known), a plain binding found
    first settles that screen and later bindings in it are never reached.
    Anywhere else the scan goes on and a competing binding refuses.
    """
    try:
        names, expected = {
            "rollback": (("rollback",), "Rollback"),
            "rollforward": (("rollforward",), "RollForward"),
            "skip": (("toggle_skip",), "Skip"),
        }[kind]
        records, _ = _vnf_screen_input_snapshot()
        budget = 4096
        for _layer, tag, root, _screen, sensitive, _modal in _vnf_bi_reversed(records):
            if not sensitive:
                continue
            # The single-child wrappers from the root to the screen.
            chain, link = set(), root
            while link is not None and _vnf_bi_id(link) not in chain and len(chain) < 32:
                chain.add(_vnf_bi_id(link))
                link = None if link is _screen else getattr(link, "child", None)
            # (node, ordered): ordered while native dispatch reaches the
            # node in the same order as this scan.
            pending, visited, settled = [(root, True)], set(), False
            while pending:
                node, ordered = pending.pop()
                if _vnf_bi_id(node) in visited:
                    continue
                visited.add(_vnf_bi_id(node))
                budget -= 1
                if budget < 0:
                    raise ValueError("Screen command inspection exceeded its bound")
                if _vnf_is_displayable(node, "Keymap"):
                    for key, action in node.keymap.items():
                        if not _vnf_command_key_alias(key, names):
                            continue
                        native = _vnf_binding_type_name(_vnf_bi_type(action))
                        if (not getattr(node, "capture", True)
                                and (action is None or native == "NullAction")):
                            continue
                        plain = native == expected
                        if kind == "rollback":
                            plain = (plain and not getattr(action, "args", ())
                                and not (set(getattr(action, "kwargs", {})) - set(("force",))))
                        elif kind == "skip":
                            plain = (plain and not getattr(action, "fast", False)
                                and not getattr(action, "confirm", False))
                        if not plain:
                            error = (u"Screen '{}' handles this command itself. Use its visible "
                                     u"controls or leave the screen before trying again.".format(tag))
                            if kind == "rollback":
                                return _vnf_refusal(reason="screen_blocks_rollback", error=error)
                            if kind == "rollforward":
                                return _vnf_refusal(reason="screen_blocks_rollforward", error=error)
                            return _vnf_refusal(reason="screen_blocks_skip", error=error)
                        if ordered and getattr(node, "capture", True) and _vnf_key_dispatch_known(node):
                            # Native Keymap.event runs this binding and returns
                            # or captures: nothing later in this screen runs.
                            settled = True
                            break
                    if settled:
                        break
                children = _vnf_displayable_children(node)
                ordered = ordered and _vnf_key_dispatch_known(node, children, _vnf_bi_id(node) in chain)
                pending.extend((child, ordered) for child in children)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return _vnf_refusal(reason="screen_command_unverified", error=_vnf_guidance(
            u"The current screen's command permissions could not be checked. "
            u"<Read state()> and use the visible controls."))
    return None

def _vnf_game_allows_rewind():
    """The game's own rollback switch, for hints that offer rewind."""
    return bool(getattr(renpy.config, "rollback_enabled", True)
                and getattr(renpy.config, "hard_rollback_limit", None) != 0)

def _vnf_rewind_refusal_reason():
    """Use native non-forced rollback permissions on every supported engine.

    Older can_rollback implementations omit store/context (and sometimes
    config) gates. Check those explicitly, then leave checkpoint barriers
    to the engine's log. Repeat this immediately before queued execution.
    """
    try:
        if renpy.exports.get_screen("_exception") is not None:
            return _vnf_refusal(
                reason="exception_screen",
                error=_vnf_guidance(
                    u"The game is showing an exception screen. <Read state()> and "
                    u"<use act()> on a visible recovery control, such as Ignore or "
                    u"Rollback. The <rewind()> command cannot dismiss this screen."),
            )
    except Exception:
        pass
    # The game's own switches (rollback_enabled, a hard_rollback_limit of
    # 0) and a reach it zeroed get one text; engine names stay out of it.
    disabled = _vnf_guidance(
        u"Rewind is disabled by the game. <Use load()> on a save to go back, or continue.")
    if (not renpy.config.rollback_enabled
            or getattr(renpy.config, "hard_rollback_limit", None) == 0):
        return _vnf_refusal(reason="rollback_disabled_by_game", error=disabled)
    if getattr(renpy.store, "main_menu", False):
        # The title (or a screen called from it) runs no story.
        return _vnf_refusal(reason="main_menu_active", error=_vnf_guidance(
            u"Rewind is disabled at the main menu: there is nothing to rewind to. "
            u"Start the game, or <use load()> on a save."))

    if not bool(getattr(renpy.store, "_rollback", True)):
        return _vnf_refusal(
            reason="menu_blocks_rollback",
            error="The game currently blocks rollback. Repeating rewind will "
            "not bypass it. Continue using visible controls, or load "
            "an earlier save.",
        )
    if not bool(getattr(renpy.game.context(), "rollback", True)):
        return _vnf_refusal(
            reason="context_blocks_rollback",
            error="Rollback is blocked in the current context (a "
            "called screen or nested interaction) -- return to "
            "normal story flow and try rewind again.",
        )
    if not renpy.exports.can_rollback():
        # No reach: say only what the log shows, with no time implied.
        # The game blocked rollback (block_rollback keeps the entries,
        # zeroes the reach) when a completed checkpoint it cannot return
        # to still holds story the shim published. Completed checkpoints
        # alone prove nothing: a new game's log keeps entries from before
        # the engine's own start-of-story block. Otherwise the statement
        # showing now (logged before its checkpoint completes) has
        # nothing to return to; whether that is the story's first step or
        # a reach spent mid-story, the published rows tell: a row or a
        # decision before this step means the story went on before it.
        # An unreadable log gets a neutral line.
        log = getattr(renpy.game, "log", None)
        entries = getattr(log, "log", None)
        reach = getattr(log, "rollback_limit", None)
        if _vnf_bi_type(reach) is int and reach <= 0 and entries is not None:
            current = getattr(log, "current", None)
            blocked = [_vnf_story_entry_key(entry) for entry in entries
                       if entry is not current and (getattr(entry, "checkpoint", False)
                                                    or getattr(entry, "hard_checkpoint", False))]
            if blocked and _vnf_bi_any(key in blocked for key, _line
                                       in (getattr(_vnf_runtime, "story_marks", None) or ())):
                return _vnf_refusal(reason="rollback_disabled_by_game", error=disabled)
            message = u"Rewind is disabled: there is nothing to rewind to."
            if _vnf_story_shown_before():
                message = _vnf_guidance(message + u" <Use load()> on a save to go back, or continue.")
            return _vnf_refusal(reason="no_checkpoint_yet", error=message)
        return _vnf_refusal(reason="no_checkpoint_yet", error="No rollback is available here.")
    return _vnf_screen_command_refusal("rollback")

def _vnf_is_choice_row(row):
    """A published row the game offers as a choice. An explicit category
    decides (a Return-bound Close an adapter files under navigation is no
    choice); without one, a row the shim typed as a choice."""
    if row.get("source") == "choice":
        return True
    category = row.get("category")
    if category is not None:
        return category == "choices"
    return row.get("type") == "choice"

def _vnf_row_records_choice(row):
    """Does a click on this row make a decision rewind(to="choice") can
    return to? Either the row is one of at least two enabled choices the
    interaction offered, or an adapter declared it the decision
    (_decision_point: a chooser's confirm button after in-place picks).

    Read when the act is accepted, from the rows that interaction
    published: the click's own row decides, not a label matched later.
    """
    if not _vnf_is_mapping(row):
        return False
    if row.get("id") in (getattr(_vnf_runtime, "_vnf_decision_point_ids", None) or ()):
        return True
    if not _vnf_is_choice_row(row):
        return False
    count = 0
    # The interaction's choices, wherever its screens draw them.
    for other in (getattr(_vnf_runtime, "_vnf_current_interactions", None) or ()):
        if not (_vnf_is_mapping(other) and _vnf_is_choice_row(other)):
            continue
        if (other.get("disabled") is True or other.get("is_disabled") is True
                or other.get("sensitive") is False or other.get("enabled") is False):
            continue
        count += 1
    return count >= 2

def _vnf_note_choice_rollback_point(selectable):
    """Remember a decision just made, so rewind(to="choice") can return to it.

    Called while the decision's statement is still running: its rollback
    entry is the point Ren'Py's own history screen rolls back to
    (6.99.12+), and rolling back there shows the decision again. One rule
    for menus and called screens: the pick was one of at least two
    selectable choices the interaction presented (its callers count them).
    """
    if selectable >= 2:
        _vnf_record_choice_rollback_point()

def _vnf_record_choice_rollback_point():
    """Remember the decision the running statement just made."""
    try:
        if not renpy.game.context().rollback:
            return
        identifier = getattr(renpy.game.log.current, "identifier", None)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return
    if identifier is None:
        return
    points = getattr(_vnf_runtime, "menu_rollback_points", None)
    if points is None:
        points = _vnf_runtime.menu_rollback_points = _VNF_NATIVE_LIST_TYPE()
    if identifier in points:
        points.remove(identifier)
    points.append(identifier)
    # Kept while the engine may still reach them: a load can bring back a
    # log holding older choices. Past the bound, the oldest the current
    # log cannot reach go first (abandoned branches), then the oldest.
    overflow = len(points) - 4096
    if overflow > 0:
        lookup = getattr(renpy.exports, "get_identifier_checkpoints", None)
        if lookup is not None:
            for old in list(points[:-1]):
                if overflow <= 0:
                    break
                if not lookup(old):
                    points.remove(old)
                    overflow -= 1
        if overflow > 0:
            del points[:overflow]

def _vnf_last_choice_checkpoints(count=1):
    """The count'th earlier choice made that is still in reach, or a refusal."""
    lookup = getattr(renpy.exports, "get_identifier_checkpoints", None)
    if lookup is None:
        return None, _vnf_refusal(reason="rewind_to_choice_unsupported",
            error=_vnf_guidance(u"This engine version cannot rewind to a choice; "
            u"<use rewind()> to step back one line at a time."))
    current = getattr(getattr(renpy.game.log, "current", None), "identifier", None)
    # Ordered by the engine's own distance in the current log, nearest
    # first: after a load, the order choices were made in can differ.
    candidates = []
    # Newest first, so the stable sort breaks equal distances by recency.
    for identifier in _vnf_bi_reversed(list(getattr(_vnf_runtime, "menu_rollback_points", None) or ())):
        if identifier == current:
            continue  # The decision showing now: the one before it.
        steps = lookup(identifier)
        if steps:
            candidates.append((steps, identifier))
    candidates = _vnf_bi_sorted(candidates, key=lambda pair: pair[0])
    # Choices the engine reaches with the same rollback are one place to
    # return to (the newest names it): count distinct destinations.
    distinct, seen = [], set()
    for steps, identifier in candidates:
        if steps not in seen:
            seen.add(steps)
            distinct.append((steps, identifier))
    candidates = distinct
    reachable = len(candidates)
    if count <= reachable:
        return candidates[count - 1][1], None
    if reachable == 0:
        return None, _vnf_refusal(reason="no_earlier_choice", error=_vnf_choice_out_of_reach_error())
    return None, _vnf_refusal(reason="fewer_earlier_choices", reachable=reachable,
        error="Only {} remembered choice(s) are within the game's rollback reach.".format(reachable))

def _vnf_choice_out_of_reach_error():
    """Why no remembered choice is reachable, and what still helps.

    The engine's identifier lookup walks the log from its end and stops
    once the remaining rollback_limit is spent (a block_rollback fence,
    or the hard_rollback_limit). A remembered choice logged past that
    point is behind the game's limit: stepping back reaches only that
    many steps, never the choice. The lookup also omits an entry whose
    statement no longer resolves; a choice within reach that was still
    not found says nothing about the game's limit.
    """
    log = getattr(renpy.game, "log", None)
    points = _VNF_NATIVE_SET_TYPE(getattr(_vnf_runtime, "menu_rollback_points", None) or ())
    points.discard(getattr(getattr(log, "current", None), "identifier", None))  # Showing now.
    points.discard(None)
    reach = getattr(log, "rollback_limit", None)
    logged = beyond = False
    # A reach of 0 never gets here: rewind refuses first (can_rollback).
    remaining = reach if _vnf_bi_type(reach) is int and reach > 0 else None
    passed = False
    for entry in _vnf_bi_reversed(list(getattr(log, "log", None) or ())):
        if getattr(entry, "identifier", None) in points:
            logged = True
            beyond = beyond or passed
        if remaining is not None and getattr(entry, "checkpoint", False):
            remaining -= 1
            passed = passed or not remaining  # As the engine's lookup counts.
    if beyond:
        # No step count: the reach counts checkpoints, and a game can
        # land each of them back on the line showing now.
        return _vnf_guidance(u"The game does not allow rolling back as far as your earlier "
            u"choices. <Use load()> on a save to return further, or continue from here.")
    if logged:
        return _vnf_guidance(u"Your earlier choice can't be restored here; <use rewind()> to "
            u"step back or <load()> a save.")
    return _vnf_guidance(u"No remembered choice could be found within the game's rollback "
        u"reach; <use rewind()> to step back one line at a time, or <load()> a save.")

def _vnf_rewind_to_identifier(identifier):
    def _vnf_rewind_to_choice():
        # Counted at execution: the log may have moved since admission.
        checkpoints = renpy.exports.get_identifier_checkpoints(identifier)
        if checkpoints is not None:
            return renpy.rollback(force=False, checkpoints=checkpoints)
    return _vnf_rewind_to_choice

def _vnf_cmd_rewind(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    _refusal = _vnf_rewind_refusal_reason()
    to = cmd_args.get("to") if hasattr(cmd_args, "get") else None
    counted = hasattr(cmd_args, "get") and "count" in cmd_args
    count = cmd_args.get("count") if counted else 1
    target = None
    if _refusal is None and to is not None and to != "choice":
        _refusal = _vnf_refusal(reason="invalid_arguments",
            error='The to argument of rewind accepts only "choice".')
    elif _refusal is None and (_vnf_bi_type(count) is not int or count < 1
                               or (counted and to != "choice")):
        _refusal = _vnf_refusal(reason="invalid_arguments",
            error='count is a whole number of choices, 1 or more, used with to="choice".')
    elif _refusal is None and to == "choice":
        target, _refusal = _vnf_last_choice_checkpoints(count)
    if _refusal is not None:
        _vnf_client.push_event(_vnf_receipt(command=cmd_name, **_refusal))
    else:
        action = (_vnf_rewind_to_identifier(target) if target is not None
                  else _vnf_rewind_without_force if _vnf_is_renpy6 else Rollback(force=False))
        return _vnf_queue_native_command(cmd_name, cmd_args, action, kind="rollback")

def _vnf_replay_refusal(screen_override=True):
    """Refuse a roll-forward that a restored menu would not take.

    RollForward returns only the recorded value. The adapter's choice
    setup (pre_sets, pre_resolve steps) ran inside the menu interaction,
    so rewind reverted it and replay would not run it again. Native
    display_menu also drops a recorded value that is no longer one of its
    choices, while the RollForward action returns it anyway. Checked at
    admission and again before the queued roll-forward runs, and before
    an act on the game's own RollForward control (screen_override=False:
    that control is the game's own, not a bypass of its key binding).
    """
    refusal = _vnf_screen_command_refusal("rollforward") if screen_override else None
    if refusal is not None:
        return refusal
    menu = _vnf_current_menu_context[0]
    if menu is None or not _vnf_menu_is_current(menu):
        return None
    value = renpy.exports.roll_forward_info()
    if value is None:
        return None
    indices = [index for index, target in menu.get("value_map", {}).items()
               if _vnf_same_return_value(target, value)]
    if not indices:
        return _vnf_refusal(reason="replay_choice_unavailable", error=_vnf_guidance(
            u"The recorded answer is not one of this menu's current choices, "
            u"so <replay()> cannot follow it. <Use act()> on a visible choice."))
    setups = (menu.get("pre_sets"), menu.get("choice_pre_sets"), menu.get("choice_pre_resolve_steps"),
              getattr(_vnf_runtime, "_vnf_choice_pre_sets", None),
              getattr(_vnf_runtime, "_vnf_choice_pre_resolve_steps", None))
    for row in menu.get("choices") or ():
        if row.get("index") not in indices:
            continue
        policy = row.get("_choice_policy") or {}
        if policy.get("pre_sets") or _vnf_bi_any((setup or {}).get(row["index"]) for setup in setups):
            return _vnf_refusal(reason="replay_skips_choice_setup", error=_vnf_guidance(
                u"<replay()> would return only the recorded answer and skip the setup "
                u"this game runs when that choice is picked. <Use act()> on the "
                u"choice '{}' instead.", _vnf_text(row.get("label") or row["index"])))
    return None

def _vnf_cmd_replay(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    refusal = _vnf_replay_refusal()
    if refusal is not None:
        _vnf_client.push_event(_vnf_receipt(command=cmd_name, **refusal))
    elif renpy.exports.roll_forward_info() is None:
        _vnf_client.push_event(_vnf_receipt(command=cmd_name, **_vnf_refusal(
            reason="no_roll_forward", error="No roll-forward history is available.")))
    else:
        return _vnf_queue_native_command(cmd_name, cmd_args, RollForward(), kind="rollforward")

def _vnf_finish_quit(success, reason, error=None):
    nonce = getattr(_vnf_runtime, "quit_nonce", None)
    # The started flag lives with the nonce, so every finisher (including
    # a load or rollback that cancels the quit) reports what already ran.
    started = getattr(_vnf_runtime, "quit_started", False)
    _vnf_runtime.quit_nonce = None
    _vnf_runtime.quit_started = False
    if nonce is not None:
        fields = {"error": error} if error is not None else {}
        if started and not success:
            # The game's quit code ran (its quit label, or the engine's
            # quit with its save and label): it may have changed the game.
            fields.update(outcome_unconfirmed=True, mutation_may_have_applied=True,
                          retry_safe=False)
        _vnf_client.push_event_sync(_vnf_receipt(command="quit", nonce=nonce,
            success=success, execution_pending=False, reason=reason, **fields))

def _vnf_cmd_quit(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    if getattr(_vnf_runtime, "quit_nonce", None) is not None:
        return _vnf_refusal(reason="quit_in_progress",
            error="A quit request is already awaiting the game's response.")
    _vnf_log("Quitting game")
    _vnf_command_phase("executing")
    _vnf_runtime.quit_nonce = cmd_args.get("nonce")
    _vnf_runtime.quit_started = False
    _vnf_client.push_event_sync(_vnf_receipt(command="quit", success=True,
        execution_pending=True, reason="quit_requested"))
    # A game-defined quit label may run dialogue or refuse to exit.
    # Keep command polling alive until the engine's actual quit callback.
    try:
        if _vnf_is_renpy6 and renpy.has_label("quit"):
            # SDK6's native _quit label runs the game's hook; renpy.quit
            # itself only raises QuitException. Later engines do this.
            _vnf_runtime.quit_started = True
            renpy.call_in_new_context("quit")
        # SDK6 has no save keyword. Detect the native signature before
        # calling, so a game's TypeError is never mistaken for a retry.
        native = renpy.quit
        code = getattr(native, "__code__", getattr(native, "func_code", None))
        kwargs = {"save": True} if (code is not None and
            "save" in code.co_varnames[:code.co_argcount]) else {}
        _vnf_runtime.quit_started = True
        renpy.quit(**kwargs)
    except renpy.game.QuitException:
        raise  # Only native shutdown confirms process exit.
    except _VNF_CONTROL_EXCEPTIONS:
        _vnf_finish_quit(False, "quit_declined")
        raise
    except Exception as exc:
        # The final quit receipt is already sent. Do not re-raise into
        # the dispatcher, which would send another result for this nonce.
        _vnf_log(u"Quit failed: {}".format(_vnf_text(exc)))
        _vnf_finish_quit(False, "quit_failed", error=_vnf_text(exc))
        return
    else:
        _vnf_finish_quit(False, "quit_declined")

def _vnf_skip_stuck_on(action):
    """Skipping is on where Skip() cannot turn it off.

    Skip after choices keeps skipping into an unseen menu, where the
    native action is insensitive. Stopping never skips content, so a
    stop request turns skipping off directly.
    """
    return bool(renpy.config.skipping and not action.get_sensitive()
                and not getattr(renpy.context(), "_menu", False))

def _vnf_skip_refusal(action):
    if action.get_sensitive():
        if renpy.config.skipping:
            return None  # Stopping skip never bypasses the game's content.
        return _vnf_screen_command_refusal("skip")
    if not renpy.config.allow_skipping or not getattr(renpy.store, "_skipping", True):
        return _vnf_refusal(reason="skipping_disabled_by_game", error="The game currently disables skipping.")
    if getattr(renpy.store, "main_menu", False):
        return _vnf_refusal(reason="skipping_main_menu", error="Skipping is unavailable in the main menu.")
    if (not renpy.game.context().seen_current(True)
            and not renpy.store._preferences.skip_unseen):
        return _vnf_refusal(reason="skip_unseen_text",
            error="This text is unseen and the skip-unseen preference is off.")
    return _vnf_refusal(reason="skipping_unavailable", error="The native Skip action is currently unavailable.")

def _vnf_cmd_skip_toggle(cmd_name, cmd_args):
    # Normal native skipping honors allow_skipping, _skipping, main-menu
    # and seen-text rules. Fast skip deliberately bypasses timed pauses.
    _vnf_command_phase("checking")
    action = Skip()
    if _vnf_skip_stuck_on(action):
        _vnf_command_phase("executing")
        renpy.config.skipping = None
        renpy.exports.restart_interaction()
        return dict(success=True, skipping=False, stopped_skipping=True)
    refusal = _vnf_skip_refusal(action)
    if refusal is not None:
        return dict(refusal, sensitive=False, skipping=renpy.config.skipping is not None)
    return _vnf_queue_native_command(cmd_name, cmd_args, action, kind="skip")

def _vnf_cmd_auto_advance_on(cmd_name, cmd_args):
    _vnf_enable_auto_advance(explicit=True)
    _vnf_client.push_event(_vnf_receipt(command="auto_advance_on", success=True))

def _vnf_cmd_auto_advance_off(cmd_name, cmd_args):
    _vnf_disable_auto_advance(explicit=True)
    _vnf_client.push_event(_vnf_receipt(command="auto_advance_off", success=True))

def _vnf_cmd_release_rewind_hold(cmd_name, cmd_args):
    """Resume the game's pacing where a rewind landed.

    The landing holds auto-advance, native auto-forward and single-choice
    auto-skip so a rewind can be read and repeated; the agent's next wait
    lets them run again if they were on.
    """
    hold = getattr(_vnf_runtime, "rewind_hold", None)
    # Only the hold the caller saw: a later rewind's landing stays held.
    expected = cmd_args.get("hold") if hasattr(cmd_args, "get") else None
    # An integer serial only: True would equal hold 1.
    if hold is not None and (_vnf_bi_type(expected) is not int or _vnf_rewind_hold_serial(hold) != expected):
        hold = None
    # Ren'Py 6 runs this without restarting the interaction: wake it.
    _vnf_release_rewind_hold(hold, wake=True)
    _vnf_client.push_event(_vnf_receipt(command="release_rewind_hold", success=True,
                                        released=hold is not None))

def _vnf_cmd_fast_forward_on(cmd_name, cmd_args):
    _vnf_enable_fast_forward()
    _vnf_client.push_event(_vnf_receipt(command="fast_forward_on", success=True))

def _vnf_cmd_fast_forward_off(cmd_name, cmd_args):
    _vnf_disable_fast_forward()
    _vnf_client.push_event(_vnf_receipt(command="fast_forward_off", success=True))

def _vnf_act_candidate_desc(itr):
    """One human-readable candidate for an ambiguous-match refusal."""
    _label = _vnf_text(itr.get("display_label", "") or "")
    if len(_label) > 60:
        _label = _label[:57].rstrip() + "..."
    if itr.get("source") == "choice":
        return u"choice '{}'".format(_label)
    return u"button {}".format(_label)

