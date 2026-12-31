# -*- coding: utf-8 -*-
# =========================================================================
# Resync Command
# =========================================================================

def _vnf_publish_request(req_type, **kwargs):
    """Retire a rollback edge before any request reaches the bridge."""
    _vnf_engine_entry(_vnf_observe_rollback_resume)
    return _vnf_client.push_request(req_type, **kwargs)

class _VNFRequestScope(_VNF_NATIVE_OBJECT_TYPE):
    """A native interaction owns one logical request and one final event."""
    def __init__(self, kind, hold_rewind=True):
        self.kind = kind
        self.request_id = None
        self.logical_id = None
        self.finished = False
        self.publication_refused = False
        self.hold_rewind = hold_rewind
        try:
            self.poll_context = renpy.game.context()
            self.poll_location = self.poll_context.current
        except Exception:
            self.poll_context = self.poll_location = None

    def __enter__(self):
        return self

    def publish(self, **kwargs):
        if self.publication_refused:
            return None
        request_id = _vnf_publish_request(self.kind, **kwargs)
        if request_id is None:
            # None means local encoding refusal, not outbox congestion.
            # Retire an old reissue and stop retrying this native occurrence.
            self.publication_refused = True
            self.finish(dict(type="choice_withdrawn" if self.kind == "choice_request" else "input_resolved",
                success=False, reason="request_publication_refused"))
            if self.request_id is not None and _vnf_request.request_id == self.request_id:
                _vnf_clear_active_request("The interaction request could not be published.")
            self.request_id = None
            return None
        self.request_id = request_id
        self.logical_id = kwargs.get("logical_request_id") or self.request_id
        if self.hold_rewind and getattr(self, "rewind_hold", None) is None:
            self.rewind_hold = _vnf_claim_rewind_hold()
        return self.request_id

    def finish(self, event):
        if self.request_id is None or self.finished:
            return
        self.finished = True
        if event.get("success", True) and event.get("type") in ("choice_resolved", "input_resolved"):
            _vnf_release_rewind_hold(getattr(self, "rewind_hold", None))
        _vnf_client.cancel_request_retry(self.request_id)
        event = dict(event, request_id=self.request_id,
                     logical_request_id=self.logical_id, timestamp=_vnf_time.time())
        _vnf_client.push_event_sync(event)

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self.finish(dict(type="choice_withdrawn" if self.kind == "choice_request" else "input_resolved",
                             success=False, reason="Interaction ended without a resolution."))
        finally:
            try:
                # Rollback can replace the engine context before unwind.
                # Retire this scope's request without touching a newer owner.
                if _vnf_request.poll_scope is self:
                    _vnf_clear_active_request()
            finally:
                _vnf_abandon_rewind_hold(getattr(self, "rewind_hold", None))
        return False

def _vnf_menu_republication(kwargs):
    """Refresh a same-menu reissue from its already-filtered surface."""
    result = dict(kwargs)
    rows = getattr(_vnf_runtime, "_vnf_current_interactions", None)
    # Nested-menu callers restore the parent surface first.
    if rows is not None:
        result["interactions"] = [dict(row) for row in rows]
        result["screen_buttons"] = [
            dict(row, label=row.get("display_label", row.get("label", "")))
            for row in rows if row.get("source") != "choice"]
    return result

def _vnf_menu_request_scope(menu):
    """All reissues belong to the native menu's publication lifetime."""
    scope = menu.get("scope")
    if scope is None:
        scope = _VNFRequestScope("choice_request")
        scope.request_id = menu.get("req_id")
        scope.logical_id = menu.get("logical_request_id") or scope.request_id
        menu["scope"] = scope
    return scope

# Resync reads the bridge's /pending off the game thread. The
# read owns the menu record it started for; a later tick finishes it.
_vnf_runtime.resync_read = None

def _vnf_cmd_resync(cmd_name, cmd_args):
    """Re-push the current menu's choice_request to the bridge.

    Useful when the bridge's pending_request is stale or missing
    but the game still has an active choice screen.
    Only re-pushes if the bridge has no pending request (or a
    mismatched one).
    """
    _nonce = (cmd_args or {}).get("nonce") if cmd_args else None
    # Settle the one-shot rendered-choice filter first. It can replace the
    # request and schedule its own delayed activation; letting it run
    # after resync would replay the canonical setter during observation.
    if _vnf_pending_vis_check[0] is not None:
        _vnf_periodic_vis_check()
    ctx = _vnf_current_menu_context[0]
    if ctx is None or not _vnf_menu_is_current(ctx):
        refusal = _vnf_refusal(reason="no_active_menu", error="No active menu")
        if _nonce is None:
            return refusal  # A command's reply; the orphan repair ignores it.
        _vnf_publish_command_result(_nonce, _vnf_receipt(command="resync", **refusal), _vnf_client.push_event)
        return
    scope = _vnf_menu_request_scope(ctx)
    if scope.publication_refused:
        refusal = _vnf_refusal(reason="request_publication_refused",
            error="The interaction request could not be published. Re-enter this menu after repairing the adapter.")
        if _nonce is None:
            return refusal
        _vnf_publish_command_result(_nonce, _vnf_receipt(command="resync", **refusal), _vnf_client.push_event)
        return
    read = getattr(_vnf_runtime, "resync_read", None)
    if read is not None and read["ctx"] is ctx and read["req_id"] == ctx["req_id"]:
        # One read answers every resync of this menu while it runs.
        if _nonce not in read["nonces"]:
            read["nonces"].append(_nonce)
        _vnf_owe_command_result(_nonce)
        return
    if read is not None:
        _vnf_finish_resync_read(superseded=True)
    client = _vnf_client
    read = _VNF_NATIVE_DICT_TYPE(ctx=ctx, req_id=ctx["req_id"], client=client,
        timeline=_vnf_runtime.timeline_serial,
        nonces=_VNF_NATIVE_LIST_TYPE([_nonce]), done=_vnf_event())
    _vnf_runtime.resync_read = read
    def read_pending():
        try:
            read["pending"] = client._get("/pending")
        finally:
            read["done"].set()
    try:
        _vnf_thread(target=read_pending, name="vnflight-resync").start()
    except Exception:
        read["done"].set()  # No worker: finish as an unanswered read.
    # A local bridge usually answers at once; never hold the game longer.
    # A slower read is finished by the periodic tick, which owes this
    # nonce its receipt.
    read["done"].wait(0.05)
    _vnf_finish_resync_read()
    if _vnf_runtime.resync_read is read:
        _vnf_owe_command_result(_nonce)

def _vnf_finish_resync_read(superseded=False):
    """Finish a completed /pending read on the game thread (periodic)."""
    read = getattr(_vnf_runtime, "resync_read", None)
    if read is None or not (superseded or read["done"].is_set()):
        return
    _vnf_runtime.resync_read = None
    def push(**fields):
        for nonce in read["nonces"]:
            # An orphan repair has no command owner. A surrounding remote
            # resync must not stamp its own nonce on this older read.
            if nonce is None:
                continue
            _vnf_publish_command_result(nonce, _vnf_receipt(command="resync", **fields),
                                        _vnf_client.push_event)
    ctx = read["ctx"]
    if (superseded or read["client"] is not _vnf_client
            or read["timeline"] != _vnf_runtime.timeline_serial
            or _vnf_current_menu_context[0] is not ctx
            or ctx.get("req_id") != read["req_id"] or not _vnf_menu_is_current(ctx)):
        push(**_vnf_refusal(reason="menu_changed",
             error="The menu changed during resync. Read state again."))
        return
    scope = _vnf_menu_request_scope(ctx)
    if scope.publication_refused:
        push(**_vnf_refusal(reason="request_publication_refused",
            error="The interaction request could not be published. Re-enter this menu after repairing the adapter."))
        return
    pending = read.get("pending")
    if not _vnf_is_mapping(pending):
        # An unanswered read says nothing about the bridge's request;
        # reissuing would replace one the agent may already be using.
        push(**_vnf_refusal(reason="pending_request_unreadable",
            error="Resync did not run: the bridge's pending request could not be read. Try again."))
        return
    # Resync makes this menu actionable immediately. Retire the original
    # pacing activation before restoring local state: if that delayed
    # callback fires after an act has begun observing the same menu, the
    # canonical setter clears obs_start/obs_target and silently strands
    # the accepted choice until it is submitted again.
    _vnf_deferred_choice[0] = None
    # Check if the bridge already has a valid pending request.
    if pending:
        bridge_req = pending.get("pending")
        if bridge_req and bridge_req.get("id") == ctx["req_id"]:
            if _vnf_request.request_id == ctx["req_id"] and _vnf_request.value_map:
                if (vnf_player.enabled and _vnf_request.state == _VNFRequestState.POLLING
                        and not _vnf_request_poll_current(_vnf_runtime.request_poll_owner)
                        and _vnf_live_request_poll_scope() is not None):
                    _vnf_arm_request_poll(preserve_deadline=True)
                push(success=True, message="Already in sync")
                return
            _vnf_set_active_choice_request(
                ctx["req_id"], ctx["value_map"], choices=ctx["choices"],
                external_mode=not vnf_player.allow_user_override)
            push(success=True, message="Restored local choice state")
            return
    _resync_kwargs = _vnf_menu_republication(ctx["req_kwargs"])
    # A fresh request id normally denotes a different interaction, even
    # when the visible labels repeat. Mark this exceptional reissue so the
    # bridge can retain the original logical identity without weakening
    # stale-target cancellation for ordinary consecutive menus.
    _resync_kwargs["reissued_from_request_id"] = ctx["req_id"]
    _resync_kwargs["logical_request_id"] = (
        ctx.get("logical_request_id") or ctx["req_id"])
    _resync_kwargs["reissue_root_request_id"] = _resync_kwargs["logical_request_id"]
    _vnf_client.cancel_request_retry(ctx["req_id"])
    new_rid = scope.publish(**_resync_kwargs)
    if new_rid is None:
        push(**_vnf_refusal(reason="request_publication_refused",
            error="The interaction request could not be published. Re-enter this menu after repairing the adapter."))
        return
    _vnf_set_active_choice_request(
        new_rid, ctx["value_map"], choices=ctx["choices"],
        external_mode=not vnf_player.allow_user_override, scope=ctx.get("scope"))
    _vnf_log("Resync: re-pushed choice_request as %s (was %s)" % (new_rid, ctx["req_id"]))
    ctx["reissue_root_request_id"] = _resync_kwargs["logical_request_id"]
    _vnf_menu_adopt_request(ctx, new_rid, _resync_kwargs["logical_request_id"])
    push(success=True, new_request_id=new_rid)

_vnf_register_engine_callback("periodic_callbacks", _vnf_safe_periodic(_vnf_finish_resync_read))


def _vnf_cmd_progress(cmd_name, cmd_args):
    """Bridge command: progress — query game progress."""
    return _vnf_get_progress()


# =========================================================================
# Monkey-Patching Helpers
# =========================================================================

# We store originals so we can call through.
_vnf_original_display_menu = _vnf_save_original("display_menu", renpy.exports, "display_menu")
def _vnf_sdk_menu_callable(original, name, origins):
    # Games can replace either renderer before our early init. The actual
    # call-through target is separate from proof of SDK value semantics.
    try:
        code = getattr(original, "__code__", getattr(original, "func_code", None))
        filename = "/" + code.co_filename.replace("\\", "/")
        if (callable(original) and code.co_name == name
                and _vnf_bi_any(filename.endswith(origin) for origin in origins)):
            return original
    except Exception:
        pass
    return None
_vnf_sdk_display_menu = _vnf_sdk_menu_callable(_vnf_original_display_menu,
    "display_menu", ("/renpy/exports.py", "/renpy/exports/menuexports.py"))
def _vnf_capture_sdk_nvl_menu():
    # The SDK defines NVL at -1500, before a game's ordinary init.
    try:
        return _vnf_sdk_menu_callable(
            _vnf_save_original("sdk_nvl_menu", renpy.store, "nvl_menu"),
            "nvl_menu", ("/renpy/common/00nvl_mode.rpy",))
    except Exception:
        return None
_vnf_sdk_nvl_menu = _vnf_capture_sdk_nvl_menu()
def _vnf_dispatch_display_menu(*args, **kwargs):
    # Games may capture menu/display_menu during init, before the late
    # interception setup. Keep those SDK aliases on the same execution path.
    target = globals().get("_vnf_display_menu_wrapper")
    return (target or _vnf_original_display_menu)(*args, **kwargs)
_vnf_early_display_menu = _VNFPublicCallable(
    _vnf_dispatch_display_menu, "renpy.display_menu", _vnf_original_display_menu)
renpy.exports.display_menu = _vnf_early_display_menu
renpy.display_menu = _vnf_early_display_menu
if getattr(renpy.store, "menu", None) is _vnf_original_display_menu:
    renpy.store.menu = _vnf_early_display_menu
_vnf_original_input = None
_vnf_original_show = None
_vnf_original_hide = None
_vnf_original_scene = None

# Track what the mod has captured (used for dedup / context).
_vnf_runtime.last_say_text = None

# NVL lines can surface through both Ren'Py's character callback and the
# nvl_list fallback.  Track callback-owned occurrences so an immediate
# ``nvl hide`` / ``nvl clear`` can flush genuinely missed rows without
# publishing callback-captured rows a second time.
_vnf_nvl_callback_occurrences = _VNF_NATIVE_LIST_TYPE()
# A forced lifecycle-boundary drain can run before the character callback.
# Keep the inverse ownership briefly so that callback does not republish a
# row which the fallback path already delivered.
_vnf_nvl_prepublished_callbacks = _VNF_NATIVE_LIST_TYPE()

_vnf_runtime._vnf_restore = None
_vnf_runtime._vnf_restored_story_origin = None
_vnf_runtime._vnf_load_attempt = None

def _vnf_begin_load_attempt(nonce, slot):
    previous = getattr(_vnf_runtime, "_vnf_load_attempt", None)
    if previous is not None:
        _vnf_fail_load_attempt(previous, "load_superseded")
    attempt = _VNF_NATIVE_DICT_TYPE(nonce=nonce, slot=slot, log=None,
        calling=True, transferred=False, retired=False, restore=None,
        client=_vnf_client, remember=_vnf_remember_command_result)
    attempt["receipt"] = _vnf_receipt(command="load", slot=slot,
        success=True, execution_pending=True, presentation_ready=False)
    if nonce is not None:
        attempt["receipt"]["nonce"] = nonce
    _vnf_runtime._vnf_load_attempt = attempt
    # Prevent a nested interaction or leased-command replay from loading
    # twice. This is execution ownership, not proof that a save applied.
    attempt["remember"](nonce, attempt["receipt"])
    return attempt

def _vnf_finish_load_attempt(attempt, **fields):
    if attempt is None or attempt.get("retired"):
        return
    attempt["retired"] = True
    if getattr(_vnf_runtime, "_vnf_load_attempt", None) is attempt:
        _vnf_runtime._vnf_load_attempt = None
    event = dict(attempt["receipt"], execution_pending=False)
    event.update(fields)
    if not event.get("success"):
        if getattr(_vnf_runtime, "_vnf_restore", None) is attempt.get("restore"):
            _vnf_runtime._vnf_restore = None
            _vnf_runtime._vnf_restored_story_origin = None
    # A delivery failure cannot replace an SDK exception. Cache first so
    # the same nonce still recovers this exact terminal outcome.
    try:
        attempt["remember"](attempt["nonce"], event)
        attempt["client"].push_event_sync(event)
    except BaseException:
        pass

def _vnf_fail_load_attempt(attempt, reason="load_failed_label"):
    _vnf_finish_load_attempt(attempt, success=False, reason=reason,
        command_retired=True, outcome_unconfirmed=True,
        mutation_may_have_applied=True, pending=False, retry_safe=False,
        error="The requested save did not reach its restored frame. Game state may have changed; inspect the current state before continuing.")

def _vnf_wrap_load_unfreeze(original):
    def unfreeze(self, *args, **kwargs):
        attempt = getattr(_vnf_runtime, "_vnf_load_attempt", None)
        if attempt is not None and not attempt.get("retired"):
            # A before-load callback can enter the SDK load function
            # again before the outer log ever reaches unfreeze.
            nested = False
            code = attempt.get("load_code")
            if code is not None:
                import sys
                frame = sys._getframe(1)
                found = False
                while frame is not None:
                    if frame.f_code is code:
                        if found:
                            nested = True
                            break
                        found = True
                    frame = frame.f_back
                del frame
            if not nested and attempt.get("calling") and attempt.get("log") is None:
                attempt["log"] = self
            else:
                # A native load owns a new occurrence even if the previous
                # attempt never reached after_load (or uses the same log).
                _vnf_fail_load_attempt(attempt, "load_superseded")
        return original(self, *args, **kwargs)
    return _vnf_guard_hook(unfreeze, original)

def _vnf_wrap_load_failed(original):
    def load_failed(self, *args, **kwargs):
        attempt = getattr(_vnf_runtime, "_vnf_load_attempt", None)
        if attempt is not None and attempt.get("log") is self:
            # 7.x/8.0-8.3 arrive here inside renpy.load; 8.5 arrives later,
            # after UnfreezeException unwound the command callback. Retire
            # before the SDK calls the game's failure label, unchanged.
            # Without a label the SDK raises "Couldn't find a place to stop
            # rolling back" instead. A callable label is not called.
            has_label = bool(getattr(getattr(renpy, "config", None), "load_failed_label", None))
            _vnf_fail_load_attempt(attempt, "load_failed_label" if has_label
                                   else "load_resume_point_missing")
        active_error = None
        try:
            return original(self, *args, **kwargs)
        except BaseException as error:
            active_error = error
            raise
        finally:
            # The SDK restored the save's last log entry and jumps to the
            # failure label; it never runs the after-load callbacks. Reset
            # the timeline as an applied load does. Only the
            # label's RestartTopContext proves the store was replaced.
            restart = getattr(getattr(renpy, "game", None), "RestartTopContext", None)
            if (isinstance(restart, _vnf_bi_type) and isinstance(active_error, restart)
                    and getattr(getattr(renpy, "game", None), "log", None) is self):
                try:
                    _vnf_after_load_callback()
                except BaseException:
                    pass  # Never replace the engine's RestartTopContext.
    return _vnf_guard_hook(load_failed, original)

def _vnf_restore_for_loaded_log():
    attempt = getattr(_vnf_runtime, "_vnf_load_attempt", None)
    log = getattr(getattr(renpy, "game", None), "log", None)
    if (attempt is not None and not attempt.get("retired")
            and attempt.get("transferred") and attempt.get("log") is log
            and log is not None):
        restore = attempt.get("restore")
        if restore is None or restore is not _vnf_runtime._vnf_restore:
            restore = _vnf_new_restore(attempt["nonce"])
        _vnf_finish_load_attempt(attempt, success=True,
            restore_id=restore["restore_id"], presentation_ready=False)
        return restore
    if attempt is not None:
        _vnf_fail_load_attempt(attempt, "load_superseded")
    # Never infer command ownership from an unbegun restore alone.
    return _vnf_new_restore()

def _vnf_new_restore(command_nonce=None):
    state = _VNF_NATIVE_DICT_TYPE({
        "restore_id": _vnf_text(_vnf_uuid_module.uuid4()),
        "command_nonce": command_nonce, "begun": False,
        "ready": False, "pending_request": None,
    })
    _vnf_runtime._vnf_restore = state
    _vnf_runtime._vnf_restored_story_origin = None
    return state

def _vnf_restore_request(event):
    request_id = event.get("id")
    if request_id is not None:
        snapshots = _vnf_runtime._vnf_request_snapshots
        snapshots[request_id] = _VNF_NATIVE_DICT_TYPE(event)
        if len(snapshots) > 64:
            for old_id in list(snapshots):
                if old_id != request_id and old_id != _vnf_request.request_id:
                    del snapshots[old_id]
                    break
    state = _vnf_runtime._vnf_restore
    if state is not None and state.get("begun") and not state.get("ready"):
        state["pending_request"] = _VNF_NATIVE_DICT_TYPE(event)

def _vnf_restore_preamble():
    """Is the game's after_load label still running above the restore?

    The engine calls _after_load, which jumps to a game after_load label,
    above the restored statement: deeper than the depth recorded at the
    after-load callback. What that label says is new story, never the
    saved line. Its frame stays the first one the load presents, since
    input is blocked until a load presents one and the label may wait
    for a click.
    """
    origin = _vnf_runtime._vnf_restored_story_origin
    if origin is None:
        return False
    try:
        ctx = renpy.game.context()
        return ctx is origin[0] and len(ctx.return_stack) > origin[2]
    except Exception:
        return False

def _vnf_restore_event(event):
    back = _vnf_runtime._vnf_back_pending
    if back is not None and event.get("type") in ("game_started", "game_resumed", "left_to_title"):
        _vnf_publish_back_result(False, "Back was superseded by a game lifecycle change.",
                                 reason="timeline_superseded")
        back = _vnf_runtime._vnf_back_pending
    _vnf_capture_record(back, event)
    state = _vnf_runtime._vnf_restore
    etype = event.get("type")
    if _vnf_capture_record(state, event):
        if etype in ("screen_content", "game_state", "screen_text"):
            event = dict(event, restored_snapshot=True)
    origin = _vnf_runtime._vnf_restored_story_origin
    if origin is not None and etype in ("dialogue", "narration", "nvl"):
        try:
            ctx = renpy.game.context()
            depth = len(ctx.return_stack)
            if ctx is origin[0] and depth <= origin[2]:
                _vnf_runtime._vnf_restored_story_origin = None
                if depth == origin[2] and ctx.current == origin[1]:
                    event = dict(event, restored_snapshot=True)
        except Exception:
            # No proven checkpoint identity: preserve story conservatively.
            _vnf_runtime._vnf_restored_story_origin = None
    if etype in ("dialogue", "narration", "nvl") and _vnf_restore_preamble():
        # Delivered as story and never quoted as the landing line.
        return event
    if (etype in ("dialogue", "narration", "nvl") and state is not None and state.get("begun")
            and not state.get("ready") and not state.get("interacted")
            and not event.get("restored_snapshot")):
        # The loaded statements run again up to the interaction the save
        # was made at: everything they show before it (the saved line,
        # a line after a show, $ or pause that the engine resumes at) was
        # shown before the save. A row after that first interaction (a
        # timed pause the engine ends at once after a load) is new story.
        event = dict(event, restored_snapshot=True)
    if (etype in ("dialogue", "narration") and state is not None
            and state.get("begun") and not state.get("ready")):
        # The restored frame's line: the last row the loaded statements
        # show before that frame is ready. load_ready quotes it (see
        # below) only when it is the re-shown saved row, which no reader
        # delivers; a row the engine runs again as new story is
        # delivered as story, and the notice does not repeat it.
        shown = _vnf_readable_line(event.get("character") or event.get("who"),
                                   event.get("text") or event.get("what"))
        if shown is not None:
            state["shown"] = shown if event.get("restored_snapshot") else None
            state["fresh"] = not event.get("restored_snapshot")
    return event

def _vnf_note_restore_interaction():
    """The loaded game reached its first interaction: later rows are new story."""
    state = getattr(_vnf_runtime, "_vnf_restore", None)
    if state is not None and state.get("begun") and not state.get("ready"):
        state["interacted"] = True

def _vnf_begin_restore_capture():
    origin = _vnf_runtime._vnf_restored_story_origin
    if origin is not None:
        try:
            ctx = renpy.game.context()
            if ctx is not origin[0] or len(ctx.return_stack) <= origin[2]:
                _vnf_runtime._vnf_restored_story_origin = None
        except Exception:
            _vnf_runtime._vnf_restored_story_origin = None
    state = _vnf_runtime._vnf_restore
    if state is None or not state.get("begun") or state.get("ready"):
        return False
    return _vnf_capture_begin(state)

def _vnf_record_restore_screen(event, texts):
    back = _vnf_runtime._vnf_back_pending
    _vnf_capture_record(back, event, texts)
    state = _vnf_runtime._vnf_restore
    _vnf_capture_record(state, event, texts)

def _vnf_restore_capture_ready(state, snapshot):
    # Menus publish before their paced activation. The first rendered
    # frame can therefore have the right controls but no active request
    # yet. Certifying that frame with pending=None would erase the
    # published request permanently; capture again after activation.
    if _vnf_deferred_choice[0] is not None:
        return
    # A restored pause the engine ends after this one frame (its zero
    # delay after a load, see _vnf_pause_is_timed) is not the restored
    # surface: the line after it follows within milliseconds. Capture
    # the next frame instead of certifying one the game is leaving.
    if _vnf_pause_is_timed(_vnf_current_pause(), zero_delay_only=True):
        return
    pending = state.get("pending_request")
    active_id = _vnf_request.request_id
    captured_id = pending.get("id") if pending is not None else None
    if captured_id != active_id:
        live_choices = _vnf_bi_any(
            item.get("type") == "choice" and item.get("source") != "button"
            and not item.get("caption")
            for item in snapshot["game_state"].get("interactions", []))
        if active_id is not None or live_choices:
            # A replacement request or outgoing menu frame is still in
            # flight. Do not combine it with another request's identity.
            return
        # A cancelled request with no active or visible menu is obsolete.
        # A later custom screen/say frame can legitimately have no request.
        pending = None
    return dict(pending_request=pending)

def _vnf_publish_restore_capture(state, snapshot, ready):
    captions = (_vnf_layer_caption_snapshot() if vnf_player.scrape_screens
                or snapshot["screen_content"].get("main_menu") else [])
    if captions:
        # Restored captions belong to the complete surface, not new story.
        texts = list(snapshot["screen_content"].get("texts", ()))
        texts.extend(text for key, text in captions)
        game_state = dict(snapshot["game_state"])
        if game_state.get("snapshot_texts") is not None:
            game_state["snapshot_texts"] = list(game_state["snapshot_texts"]) + [text for key, text in captions]
        snapshot = dict(snapshot,
            screen_content=dict(snapshot["screen_content"], texts=texts), game_state=game_state)
    event = dict(type="load_ready", restore_id=state["restore_id"],
                 screen_content=snapshot["screen_content"], game_state=snapshot["game_state"],
                 pending_request=ready["pending_request"])
    shown = state.get("shown")
    request = ready["pending_request"]
    if shown is None and not state.get("fresh") and request is not None:
        # A menu whose prompt is a caption item, not a said line: its
        # caption is what the restored frame shows, as a rewind's
        # landing names it.
        shown = _vnf_readable_line(None, u" ".join(
            _vnf_stringify(item.get("label")) or u"" for item in (request.get("full_items") or ())
            if hasattr(item, "get") and item.get("is_caption")))
    if shown is not None:
        # Where the load landed, as a rewind's notice names it: readers
        # quote it in the load notice. The row itself stays a restored
        # snapshot (not new story) when it is the re-shown saved line.
        event["landed_after"] = _VNF_NATIVE_DICT_TYPE(who=shown.get("who"), what=shown["what"])
    if state.get("command_nonce") is not None:
        event["command_nonce"] = state["command_nonce"]
    # Nonblocking bounded critical enqueue. Keep its exact occurrence
    # on unknown acceptance; a full queue leaves readiness pending.
    item = _vnf_client._queue_post("/event", event, timeout=2.0, wait=False, return_item=True)
    if item is not None:
        state["ready"] = True
        _vnf_layer_caption_state().update(captions)

def _vnf_finish_restore_capture():
    _vnf_capture_finish(_vnf_runtime._vnf_restore,
                        _vnf_restore_capture_ready, _vnf_publish_restore_capture)

def _vnf_reload_save_pending():
    """Before 7.5, ``reload_script`` sets no session key: it saves
    ``_reload-1`` and restarts, and the engine's ``_load_reload_game``
    loads that save whenever it exists. Later engines load it only
    through ``session["_reload_slot"]``, so a leftover file means nothing.
    """
    version = tuple(getattr(renpy, "version_tuple", ()) or ())[:2]
    if not version or version >= (7, 5):
        return False
    try:
        return bool(renpy.can_load("_reload-1"))
    except Exception:
        return False

def _vnf_note_utter_restart_return():
    """Keep the previous cycle's title-return evidence across utter_restart.

    This runtime module survives ``renpy.utter_restart()``, the only way
    init runs again in one process, and the counters below are about to
    be re-zeroed. A development reload (shift+R, ``reload_script``)
    restores the same game through ``renpy.session`` markers (before
    7.5, the ``_reload-1`` save): it is not a return to the title.
    """
    _vnf_runtime.utter_restart_return = None
    if not getattr(_vnf_runtime, "_vnf_gameplay_seen", False):
        return  # First init, or the title was already showing.
    session = getattr(renpy, "session", None)
    if session is None:
        session = {}
    if _vnf_bi_any(key in session for key in (
            "_reload", "_reload_slot", "_reload_screen", "_main_menu_screen")):
        return
    if _vnf_reload_save_pending():
        return
    _vnf_runtime.utter_restart_return = (
        getattr(_vnf_runtime, "_vnf_story_observed", 0) or 0,
        bool(getattr(_vnf_runtime, "_vnf_agent_title_return", False)))

try:
    _vnf_note_utter_restart_return()
except Exception:
    _vnf_runtime.utter_restart_return = None

# Context tracking
_vnf_runtime._vnf_last_context = None
_vnf_runtime._vnf_last_title_context = None
_vnf_runtime._vnf_last_save_permission = None
_vnf_runtime._vnf_last_context_time = None
_vnf_runtime._vnf_gameplay_seen = False
_vnf_runtime._vnf_story_observed = 0
_vnf_runtime._vnf_agent_title_return = False

# Visible-screen scrape dedup — stores hash of last pushed content.
_vnf_runtime._vnf_last_visible_scrape_hash = None
_vnf_runtime._vnf_last_scraped_screens = _vnf_bi_frozenset()  # previous screen tags
# Previous scrape's (screen tag, text) pairs, for delta computation.
# The tag rides along so a repeat can be judged PER SOURCE SCREEN: the
# ordinary delta filter still compares text globally, but the modal
# transcript needs to know whether THIS screen showed the line before.
_vnf_last_scrape_text_pairs = _VNF_NATIVE_LIST_TYPE()
# Prompt screens (modal or awaited called) whose body this showing
# already put in the transcript; see _vnf_prompt_body_due_tags.
_vnf_prompt_bodies_shown = _VNF_NATIVE_LIST_TYPE()

# Synthetic input request — tracks a request created for a screen-based
# Input widget (as opposed to one created by renpy.input()).
_vnf_runtime._vnf_synthetic_input_req = None  # request ID, or None
_vnf_runtime.synthetic_input_publications = _VNF_NATIVE_LIST_TYPE()
_vnf_runtime.input_field_evidence = None  # what the active shown-input request was asked about
_vnf_runtime.input_unproven_declaration = None  # (field declaration, consecutive unproven re-finds)

def _vnf_retire_synthetic_input():
    """End the shown-input request together with the evidence it was asked about."""
    _vnf_runtime._vnf_synthetic_input_req = None
    _vnf_runtime.input_field_evidence = None
# The Input displayable behind the synthetic request, and the tag of a
# screen whose input was filled without closing it (its own confirm
# control ends it), so the scraper does not re-issue a request for it.
_vnf_screen_input_widget = _VNF_NATIVE_LIST_TYPE([None])
_vnf_screen_input_tag = _VNF_NATIVE_LIST_TYPE([None])
_vnf_screen_input_key = _VNF_NATIVE_LIST_TYPE([None])  # path, source location, and input destination
_vnf_screen_input_owner = _VNF_NATIVE_LIST_TYPE([None])  # screen instance owning this request
_vnf_screen_input_context = _VNF_NATIVE_LIST_TYPE([None])
_vnf_filled_input_screen = _VNF_NATIVE_LIST_TYPE([None])  # (layer, tag) -> (owner, field keys, private completed text)

def _vnf_input_field_key(path, widget):
    # Prefer the declaration and destination, not siblings' tree positions.
    # Opaque custom InputValues have no comparable destination: their type
    # and declaration are scoped by the screen-instance check below.
    value = getattr(widget, "value", None)
    target = None
    if value is not None:
        absent = _VNF_NATIVE_LIST_TYPE()
        declarations = _vnf_input_field_lists(value)
        identity, equality = declarations or ((), ())
        if declarations is None or identity or equality:
            owners = tuple((name, _vnf_stored_field(value, name, absent)) for name in identity)
            names = tuple((name, _vnf_stored_field(value, name, absent)) for name in equality)
            if declarations is None or _vnf_bi_any(item is absent for name, item in owners + names):
                target = (_vnf_bi_type(value), _vnf_bi_id(value))
            else:
                target = (_vnf_bi_type(value), tuple((name, _vnf_bi_id(item)) for name, item in owners), names)
        else:
            # Common custom values can still expose their destination.
            target = (_vnf_bi_type(value),
                tuple((name, _vnf_stored_field(value, name)) for name in
                      ("variable", "field", "key") if _vnf_stored_field(value, name, absent) is not absent),
                tuple((name, _vnf_bi_id(_vnf_stored_field(value, name))) for name in
                      ("object", "dict", "screen") if _vnf_stored_field(value, name, absent) is not absent))
    changed = getattr(widget, "changed", None) if value is None else None
    action = getattr(widget, "action", None)
    if value is None:
        changed = _vnf_input_callback_key(changed)
        action = _vnf_input_callback_key(action)
    return (getattr(widget, "_location", None) or path, target, changed, action, 0)

def _vnf_input_screen_still_filled(tag, field_key=None, layer=None, widget=None):
    """A filled field does not hide other editable fields on its screen."""
    filled = (_vnf_filled_input_screen[0] or {}).get((layer, tag))
    if not filled:
        return False
    if field_key is not None and field_key not in filled[1]:
        return False
    if filled[0] is None:
        # The instance could not be found (6.99 looks only on the
        # "screens" layer): gate by tag as before.
        return True
    try:
        if renpy.exports.get_screen(tag, layer=layer) is not filled[0]:
            return False
    except Exception:
        return False
    if field_key is not None and widget is not None:
        fields = _vnf_binding_instance_dict(widget)
        if fields is not None and _vnf_bi_type(fields.get("content")) in (_vnf_bi_type(u""), _vnf_bi_type(b"")):
            index = filled[1].index(field_key)
            if fields["content"] != filled[2][index]:
                # A game validation action can clear/reuse this same field.
                # Only native cached text is compared; InputValue getters
                # are never invoked, and the private marker is not emitted.
                del filled[1][index]
                del filled[2][index]
                return False
    return True

def _vnf_screen_input_eligible(screen, called_owner, kind):
    """A shown form may own an idle interaction, never dialogue or a menu.

    Called screens retain their exact tag/layer authority. An inherited
    shown screen in a nested context belongs to its parent, even when the
    child retained the parent's layers.
    """
    if screen.get("modal"):
        return True
    if called_owner is not None:
        return (screen.get("_tag") == called_owner["screen"]
                and screen.get("_layer") == called_owner["layer"])
    if kind not in ("pause", "misc", "screen"):
        return False
    current = renpy.game.context()
    owner = renpy.exports.get_screen(screen.get("_tag"), layer=screen.get("_layer"))
    if owner is None:
        return False
    for context in renpy.game.contexts:
        if context is current:
            return True
        root = context.scene_lists.get_displayable_by_tag(screen.get("_layer"), screen.get("_tag"))
        if root is owner or (root is not None and
                _vnf_native_screen_displayable(root) is _vnf_native_screen_displayable(owner)):
            return False
    return False

def _vnf_refresh_screen_inputs(per_screen, snapshot_available=True, click_frame=None):
    """Bind one editable field; retain it until filled or it disappears.

    Unknown observations do not retire an occurrence. Parent contexts keep
    their refusal records while a child form owns the current interaction.
    InputValue-controlled fields become eligible when the game enables
    them. If several fields are editable, offer unfilled fields in tree
    order. A replaced/disabled field cannot inherit an accepted delivery.
    """
    # renpy.input owns its prompt separately. Its first request waits for
    # native Text substitution, even when ordinary screen scraping runs
    # before that draw or cannot identify the prompt uniquely.
    native_scope = getattr(_vnf_runtime, "native_input_scope", None)
    if native_scope is not None and renpy.game.context() is native_scope.poll_context:
        for screen in per_screen:
            screen.pop("_input_widgets", None)
            screen.pop("_input_widget", None)
        return True
    if not snapshot_available:
        for screen in per_screen:
            screen.pop("_input_widgets", None)
            screen.pop("_input_widget", None)
        return True  # Unknown is not evidence that an input disappeared.
    candidates = []
    has_input = False
    visible_screens = set()
    screen_keys = _VNF_NATIVE_DICT_TYPE()
    screen_rows = _VNF_NATIVE_DICT_TYPE()
    called_owner = _vnf_called_screen_owner(binding=True)
    for screen in per_screen:
        widgets = screen.pop("_input_widgets", [])
        screen.pop("_input_widget", None)
        if widgets:
            visible_screens.add((screen.get("_layer"), screen.get("_tag")))
        kind = (renpy.exports.current_interact_type()
                if not screen.get("modal") and called_owner is None else None)
        if not _vnf_screen_input_eligible(screen, called_owner, kind):
            continue  # A passive HUD field does not own story progression.
        has_input = has_input or bool(widgets)
        keys = []
        screen_keys[(screen.get("_layer"), screen.get("_tag"))] = keys
        rows = screen_rows[(screen.get("_layer"), screen.get("_tag"))] = []
        for path, widget in widgets:
            key = _vnf_input_field_key(path, widget)
            # Repeated instances from one declaration/destination need an
            # occurrence ordinal; unrelated hint widgets cannot shift it.
            ordinal = keys.count(key)
            keys.append(key)
            rows.append(widget)
            delivery = _vnf_request.input_delivery
            editable = getattr(widget, "editable", True)
            applied_disabled = (not editable and delivery.get("accepted")
                and delivery.get("applied_widget") is widget
                and not delivery.get("callback_in_flight")
                and _vnf_input_text_applied(widget, delivery, delivery.get("text", "")))
            if editable or applied_disabled:
                candidates.append((screen, key[:-1] + (ordinal,), widget))
    context = renpy.game.context()
    timeline = _vnf_runtime.timeline_serial
    try:
        occurrences = [(context, timeline, screen.get("_layer"), screen.get("_tag"), key,
            renpy.exports.get_screen(screen.get("_tag"), layer=screen.get("_layer")))
            for screen, key, widget in candidates]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return True  # A transient lookup cannot renew or retire a field.

    def same_occurrence(left, right):
        return (left[0] is right[0] and left[1:5] == right[1:5]
                and left[5] is right[5])

    scalar_types = (_vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(0), _vnf_bi_type(2 ** 64),
        _vnf_bi_type(0.0), _vnf_bi_type(True), _vnf_bi_type(None))

    unset = _VNF_NATIVE_OBJECT_TYPE()

    def value_fields(value):
        # Instance-dictionary and __slots__ fields from every class, read
        # through native descriptors only (never properties or getters).
        result = _VNF_NATIVE_DICT_TYPE(_vnf_binding_instance_dict(value) or {})
        # Python 2 type.__getattribute__ takes native str names only, and
        # its store code reads "" as unicode while a slot name may be bytes.
        native = _vnf_bi_type(_vnf_bi_type.__name__)
        text_types = (_vnf_bi_type(u""), _vnf_bi_type(b""))
        try:
            mro = _vnf_bi_type.__getattribute__(_vnf_bi_type(value), native("__mro__"))
            for cls in mro:
                names = _vnf_bi_type.__getattribute__(cls, native("__dict__"))
                slots = names.get("__slots__", ())
                if _vnf_bi_type(slots) in text_types:
                    slots = (slots,)
                elif _vnf_bi_type(slots) not in (_vnf_bi_type(()), _VNF_NATIVE_LIST_TYPE):
                    continue
                for slot in slots:
                    if _vnf_bi_type(slot) not in text_types or slot in ("__dict__", "__weakref__"):
                        continue
                    name = slot
                    if slot.startswith("__") and not slot.endswith("__"):
                        name = "_" + cls.__name__.lstrip("_") + slot
                    descriptor = names.get(name)
                    if _vnf_bi_type(descriptor) is not _vnf_types.MemberDescriptorType:
                        continue
                    try:
                        item = descriptor.__get__(value, _vnf_bi_type(value))
                    except AttributeError:
                        item = unset
                    result[u"slot " + _vnf_text(cls.__name__) + u"." + _vnf_text(name)] = item
        except Exception:
            return None
        return result

    def field_siblings(row):
        # Fields on the row's screen sharing its key, editable or not.
        return screen_keys.get((row[0].get("_layer"), row[0].get("_tag")), []).count(row[1][:-1] + (0,))

    def sibling_widgets(row):
        # The other widgets on the row's screen sharing its key.
        binding = (row[0].get("_layer"), row[0].get("_tag"))
        base = row[1][:-1] + (0,)
        return [widget for key, widget in _vnf_bi_zip(screen_keys.get(binding, []), screen_rows.get(binding, []))
                if key == base and widget is not row[2]]

    def destination_identity(widget):
        # A complete destination the SDK identifies: an InputValue's
        # identity fields (owning objects) with its equality fields (the
        # field, key or variable within them), or a custom value's owner
        # with its own name: object and field, dict and key, screen and
        # variable. A shared container or a name alone is incomplete.
        value = getattr(widget, "value", None)
        if value is None:
            return None
        absent = _VNF_NATIVE_LIST_TYPE()
        declarations = _vnf_input_field_lists(value)
        if declarations is None:
            return None
        identity, equality = declarations
        if not identity and _vnf_input_type(value) == "VariableInputValue":
            # In 7.x this exact SDK class writes globals()[variable].
            # In 8.x it uses the usual FieldInputValue owner below.
            name = _vnf_stored_field(value, "variable", None)
            if _vnf_bi_type(name) is _vnf_bi_type(u"") or _vnf_bi_type(name) is _vnf_bi_type(b""):
                return (_vnf_bi_type(value), (renpy.store,), (name,))
        if identity:
            owners = tuple(_vnf_stored_field(value, name, None) for name in identity)
            names = tuple(_vnf_stored_field(value, name, absent) for name in equality)
            if _vnf_bi_any(item is absent for item in names):
                return None
        else:
            pairs = [(owner, name) for owner, name in (("object", "field"), ("dict", "key"),
                                                       ("screen", "variable")) if _vnf_stored_field(value, owner, absent) is not absent]
            if not pairs or not _vnf_bi_all(_vnf_stored_field(value, name, absent) is not absent for owner, name in pairs):
                return None
            owners = tuple(_vnf_stored_field(value, owner) for owner, name in pairs)
            names = tuple(_vnf_stored_field(value, name) for owner, name in pairs)
            if not _vnf_bi_all(_vnf_bi_type(name) in scalar_types and name is not None for name in names):
                return None
        if not owners or not _vnf_bi_all(owner is not None for owner in owners):
            return None
        return (_vnf_bi_type(value), owners, names)

    def same_destination(left, right):
        return (left is not None and right is not None and left[0] is right[0]
                and len(left[1]) == len(right[1]) and len(left[2]) == len(right[2])
                and _vnf_bi_all(a is b for a, b in _vnf_bi_zip(left[1], right[1]))
                and _vnf_bi_all(_vnf_same_input_target(a, b) for a, b in _vnf_bi_zip(left[2], right[2])))

    def field_evidence(row):
        """What the question was asked about, captured when it is published.

        Sibling widgets are never this field. A sibling's InputValue is
        exclusive to it only when this field's widget does not show the
        same value (two views of one value are one field).
        """
        widget = row[2]
        value = getattr(widget, "value", None)
        widgets, values = [], []
        for other in sibling_widgets(row):
            widgets.append(other)
            shown = getattr(other, "value", None)
            if (shown is not None and shown is not value
                    and not _vnf_bi_any(shown is seen for seen in values)):
                values.append(shown)
        return _VNF_NATIVE_DICT_TYPE(
            # The widget and value the question was asked about.
            origin=(widget, value),
            request_id=_vnf_runtime._vnf_synthetic_input_req,
            widgets=_VNF_NATIVE_LIST_TYPE([widget]),
            values=_VNF_NATIVE_LIST_TYPE([value] if value is not None else []),
            sibling_widgets=_VNF_NATIVE_LIST_TYPE(widgets[:64]),
            sibling_values=_VNF_NATIVE_LIST_TYPE(values[:64]),
            repeated=field_siblings(row) > 1,
            destination=destination_identity(widget), widget=widget, value=value,
            changed=getattr(widget, "changed", None) if value is None else None)

    def note_siblings(row, evidence):
        # Rows from the field's declaration seen beside it at any redraw
        # are siblings for the rest of the request; once repeated, a
        # field stays repeated.
        later = field_evidence(row)
        evidence["repeated"] = evidence["repeated"] or later["repeated"]
        for name, own in (("sibling_widgets", "widgets"), ("sibling_values", "values")):
            for item in later[name]:
                # A widget or value already proven to be this field never turns sibling.
                if not _vnf_bi_any(item is seen for seen in evidence[name] + evidence[own]):
                    evidence[name].append(item)
            del evidence[name][:-64]

    def proven_field(row, evidence):
        """The one rule for handing an accepted answer to a re-found row.

        Names, paths, ordinals, callbacks and destinations only find the
        candidate. Vetoes come first: a widget ever seen as a sibling's,
        or a value ever seen as only a sibling's, is refused. A field that
        was repeated at any redraw of this request is delivered only to
        its original widget still showing its original value; anything
        else cancels the answer and the surviving row is asked again. A
        lone field can tolerate matching custom fields before typing.
        Continuing a partial edit needs the same callback, value or
        complete destination. Equal metadata is insufficient.
        """
        widget = row[2]
        value = getattr(widget, "value", None)
        if evidence is not None and evidence["request_id"] != _vnf_runtime._vnf_synthetic_input_req:
            evidence = None
        if evidence is None:
            prior = _vnf_screen_input_widget[0]
            if prior is not None and (widget is prior or (
                    value is not None and value is getattr(prior, "value", None))):
                return field_siblings(row) < 2 or widget is prior
            return value is None and row[1][1] is None and field_siblings(row) < 2
        note_siblings(row, evidence)
        if _vnf_bi_any(widget is other for other in evidence["sibling_widgets"]):
            return False
        if value is not None and _vnf_bi_any(value is other for other in evidence["sibling_values"]):
            return False
        if evidence["repeated"]:
            return widget is evidence["origin"][0] and value is evidence["origin"][1]
        # SL2 can replace the value *on a retained widget*. The widget
        # alone cannot prove a new value belongs to the same destination.
        prior_widget, prior_value = evidence["origin"]
        partial = _vnf_request.input_delivery.get("typed") is not None
        if value is None:
            if prior_value is not None or row[1][1] is not None:
                return False
            if not partial:
                return True
            changed = getattr(widget, "changed", None)
            return (_vnf_same_input_target(_vnf_input_callback_key(changed),
                                           _vnf_input_callback_key(evidence["changed"]))
                    and (changed is not None or widget is prior_widget))
        destination, prior_destination = destination_identity(widget), evidence["destination"]
        if destination is not None or prior_destination is not None:
            return same_destination(destination, prior_destination)
        if value is prior_value:
            return True
        if partial:
            return False
        if _vnf_bi_type(value) is not _vnf_bi_type(prior_value):
            return False
        current, prior = value_fields(value), value_fields(prior_value)
        if current is None or prior is None or _vnf_bi_sorted(current) != _vnf_bi_sorted(prior):
            return False
        return _vnf_bi_all(_vnf_same_input_target(item, prior[name]) for name, item in current.items())

    live_contexts = getattr(renpy.game, "contexts", [context])
    publications = _VNF_NATIVE_LIST_TYPE(row for row in (getattr(_vnf_runtime, "synthetic_input_publications", None) or [])
        if row[0][1] == timeline and _vnf_bi_any(row[0][0] is live for live in live_contexts)
        and (row[0][0] is not context or _vnf_bi_any(same_occurrence(row[0], seen) for seen in occurrences)))
    _vnf_runtime.synthetic_input_publications = publications
    for binding in list(_vnf_filled_input_screen[0] or {}):
        if binding not in visible_screens:
            del _vnf_filled_input_screen[0][binding]
    current = None
    if _vnf_runtime._vnf_synthetic_input_req is not None:
        evidence = getattr(_vnf_runtime, "input_field_evidence", None)
        if (not _vnf_request.input_delivery and evidence and evidence["request_id"] == _vnf_request.request_id
                and _vnf_request.request_id == _vnf_runtime._vnf_synthetic_input_req):
            # A polling restart must retain the original mask, nonce, layer
            # and any edits already observed by game callbacks.
            _vnf_request.input_delivery = evidence["delivery"]
        current = _vnf_bi_next((row for row in candidates
                        if row[0].get("_tag") == _vnf_screen_input_tag[0]
                        and row[0].get("_layer") == _vnf_request.input_delivery.get("screen_layer")
                        and row[1] == _vnf_screen_input_key[0]), None)
        try:
            if _vnf_screen_input_context[0] is not renpy.game.context():
                current = None
            elif (current is not None and _vnf_screen_input_owner[0] is not None
                    and occurrences[candidates.index(current)][5] is not _vnf_screen_input_owner[0]):
                current = None
        except Exception:
            current = None
        reason = "Input field is no longer editable."
        if current is not None and not proven_field(current, evidence):
            declaration = current[1][:-1]
            previous = getattr(_vnf_runtime, "input_unproven_declaration", None)
            count = previous[1] + 1 if previous is not None and previous[0] == declaration else 1
            _vnf_runtime.input_unproven_declaration = (declaration, count)
            if count > 1 and not _vnf_request.input_delivery.get("callback_ran"):
                reason = (u"This form rebuilds its fields on every redraw, so vnflight cannot "
                          u"confirm which field gets the text; nothing was written.")
            current = None  # The ordinal now names a different row.
        elif current is not None and evidence is not None:
            _vnf_runtime.input_unproven_declaration = None
            # Move the partial edit only across the exact handoff just
            # proven. The next typing tick still checks contents, mask,
            # ownership and request before offering another character.
            widget = current[2]
            value = getattr(widget, "value", None)
            delivery = _vnf_request.input_delivery
            if value is None and not evidence["repeated"]:
                # Authorize only the callbacks on this proven redraw. A
                # later replacement between discovery and typing still fails.
                delivery["redrawn_callbacks"] = (widget, getattr(widget, "changed", None),
                                                 getattr(widget, "action", None))
            typed = delivery.get("typed")
            if (typed is not None and typed[0] is evidence["widget"]
                    and typed[1] is evidence["value"] and not evidence["repeated"]
                    and evidence["request_id"] == _vnf_runtime._vnf_synthetic_input_req):
                delivery["typed"] = (widget, value, typed[2], typed[3])
            evidence["widget"], evidence["value"] = widget, value
            for name, item in (("widgets", widget), ("values", value)):
                if item is not None and not _vnf_bi_any(item is seen for seen in evidence[name]):
                    evidence[name].append(item)
                del evidence[name][:-64]
        if current is None:
            delivery = _vnf_request.input_delivery
            partial = _vnf_partial_input_reason(delivery, (
                u"The input field changed after Enter." if delivery.get("submit_started")
                else u"The input field changed while typing."))
            if partial is not None:
                # The original field's code already received text (or Enter
                # began, perhaps causing this redraw): the same account as a
                # typing tick gives, reported before the next field is
                # offered, since the bridge retires this request then.
                _vnf_report_input_delivery(_vnf_runtime._vnf_synthetic_input_req, delivery,
                                           False, reason=partial, masked_safe=True,
                                           enter_unconfirmed=bool(delivery.get("submit_started")))
            else:
                _vnf_client.push_event_sync(dict(type="input_resolved",
                    request_id=_vnf_runtime._vnf_synthetic_input_req,
                    input_nonce=delivery.get("input_nonce"),
                    masked=bool(delivery.get("masked")),
                    success=False, reason=reason,
                    timestamp=_vnf_time.time()))
            if _vnf_request.request_id == _vnf_runtime._vnf_synthetic_input_req:
                _vnf_clear_active_request()
            _vnf_retire_synthetic_input()
    if current is None:
        current = _vnf_bi_next((row for row in candidates if not
                        _vnf_input_screen_still_filled(row[0].get("_tag"), row[1], row[0].get("_layer"), row[2])), None)
    # A validator can leave the rejected text untouched. Once the clicked
    # form actually redraws, offer one correction pass over its editable
    # fields. Prefer any outstanding/unfilled field. A retried render
    # receipt must not start another pass after the correction was typed.
    if click_frame is not None and not click_frame.get("input_checked"):
        click_frame["input_checked"] = True
        if current is None and _vnf_request.request_id is None:
            for row, occurrence in _vnf_bi_zip(candidates, occurrences):
                owner = occurrence[5]
                if owner is None or owner is not click_frame["owner"]:
                    continue
                filled = (_vnf_filled_input_screen[0] or {}).get(occurrence[2:4])
                if filled and filled[0] is owner and row[1] in filled[1]:
                    index = filled[1].index(row[1])
                    del filled[1][index]
                    del filled[2][index]
                    if current is None:
                        current = row
    if current is not None:
        screen, path, widget = current
        occurrence = occurrences[candidates.index(current)]
        screen_owner = occurrence[5]
        publication = _vnf_bi_next((row for row in publications if same_occurrence(row[0], occurrence)), None)
        if publication is None:
            # A shown field's native interact call already owns pacing.
            publication = (occurrence, _VNFRequestScope("input_request", hold_rewind=False))
            publications.append(publication)
        if _vnf_runtime._vnf_synthetic_input_req is not None or _vnf_request.request_id is None:
            _vnf_screen_input_widget[0] = widget
            _vnf_screen_input_tag[0] = screen.get("_tag")
            _vnf_screen_input_key[0] = path
            _vnf_screen_input_context[0] = renpy.game.context()
            _vnf_screen_input_owner[0] = screen_owner
        if (_vnf_runtime._vnf_synthetic_input_req is not None
                and _vnf_request.request_id == _vnf_runtime._vnf_synthetic_input_req
                and not _vnf_request_poll_current(_vnf_runtime.request_poll_owner)):
            # Discovery just revalidated the same editable field and screen
            # instance. A disabled/timeline-retired acquisition can restart
            # here; an old delayed event still has its obsolete local token.
            _vnf_arm_request_poll()
        if _vnf_runtime._vnf_synthetic_input_req is None and _vnf_request.request_id is None:
            if publication[1].publication_refused:
                return has_input
            prompt = screen["texts"][0] if screen["texts"] else "Enter text"
            if len(candidates) > 1:
                prompt += u" (field {} of {})".format(candidates.index(current) + 1, len(candidates))
            prompt = _vnf_transform_input_prompt(prompt)
            # Freeze the same writable owners, setter and Enter action as
            # native input before publishing. The first edit can be much
            # later, even on a widget that never left the screen.
            contract = _VNF_NATIVE_DICT_TYPE(masked=False, privacy_owner=screen_owner)
            _vnf_input_callbacks_current(widget, contract)
            published_masked = _vnf_capture_input_privacy(contract, widget=widget, owner=screen_owner)
            contract["published_masked"] = published_masked
            request_id = publication[1].publish(
                prompt=prompt, masked=published_masked,
                default=("" if published_masked else
                         _vnf_text(getattr(widget, "content", ""))))
            if request_id is None:
                return has_input
            _vnf_runtime._vnf_synthetic_input_req = request_id
            # This request's own evidence, from the rows shown with it now.
            _vnf_runtime.input_field_evidence = field_evidence(current)
            _vnf_set_active_input_request(request_id)
            _vnf_request.input_delivery.update(contract)
            _vnf_runtime.input_field_evidence["delivery"] = _vnf_request.input_delivery
            _vnf_log(u"Synthetic input request {}: '{}'".format(request_id, prompt))
        if (_vnf_runtime._vnf_synthetic_input_req is not None
                and _vnf_request.request_id == _vnf_runtime._vnf_synthetic_input_req):
            delivery = _vnf_request.input_delivery
            delivery["screen"] = screen.get("_tag")
            delivery["screen_layer"] = screen.get("_layer")
            # A later scrape cannot redefine the contract already sent
            # to the bridge, or declassify an accepted masked answer.
            _vnf_capture_input_privacy(delivery, widget=widget, owner=screen_owner)
            if not delivery.get("callback_in_flight"):
                _vnf_input_mask_current(widget, delivery)
    return has_input

# =========================================================================
# Instantiate globals
# =========================================================================

vnf_player = VNFPlayerConfig()

# Always-on ring of the last shim log lines (cheap; no I/O). Dumped into
# vnflight_anomalies.log when an exception/anomaly fires, so the golden
# path stays silent but the evidence exists when something went wrong.
_vnf_debug_log_path = _VNF_NATIVE_LIST_TYPE([None])
_vnf_anomaly_log_lock = _vnf_threading_module.RLock()

def _vnf_append_diagnostic_log(path, text):
    """Bound on-disk diagnostics to two 1 MiB files, including huge records."""
    try:
        limit = 1024 * 1024
        data = _vnf_text(text).encode("utf-8", "replace")
        if len(data) > limit:
            data = (u"[record truncated]\n" + data[-limit + 64:].decode(
                "utf-8", "replace")).encode("utf-8")
        with _vnf_anomaly_log_lock:
            size = _vnf_os_module.path.getsize(path) if _vnf_os_module.path.exists(path) else 0
            if size + len(data) > limit:
                # Cap a legacy unbounded log before retaining its tail.
                with _vnf_bi_open(path, "rb") as stream:
                    stream.seek(_vnf_bi_max(0, size - limit))
                    tail = stream.read(limit).decode("utf-8", "ignore").encode("utf-8")
                with _vnf_bi_open(path + ".1", "wb") as stream:
                    stream.write(tail)
                with _vnf_bi_open(path, "wb"):
                    pass
            with _vnf_bi_open(path, "ab") as stream:
                stream.write(data)
        return True
    except Exception:
        return False

def _vnf_append_anomaly_log(text):
    """One diagnostic folder for every shim log: debug_logs, else the install root."""
    try:
        _decode = renpy.exports.fsdecode
        _base = _decode(renpy.config.basedir)
        _dir = _vnf_os_module.path.abspath(_vnf_os_module.path.join(
            _base, _decode(getattr(globals().get("vnf_player"), "debug_logs", None) or _base)))
        if not _vnf_os_module.path.isdir(_dir):
            _vnf_os_module.makedirs(_dir)
    except Exception:
        _dir = renpy.config.basedir
    return _vnf_append_diagnostic_log(
        _vnf_os_module.path.join(_dir, "vnflight_anomalies.log"), text)

def _vnf_debug_log_file():
    """Reuse one bounded debug-log pair across launches in this directory."""
    if _vnf_debug_log_path[0] is not None:
        return _vnf_debug_log_path[0] or None
    try:
        _dir = getattr(vnf_player, "debug_logs", None) or renpy.config.basedir
        # Environment paths can be filesystem-encoded bytes on Python 2.
        # Decode before joining with the engine's Unicode base directory.
        _decode = renpy.exports.fsdecode
        _dir = _vnf_os_module.path.abspath(_vnf_os_module.path.join(
            _decode(renpy.config.basedir), _decode(_dir)))
        if not _vnf_os_module.path.isdir(_dir):
            _vnf_os_module.makedirs(_dir)
        _stamp = _vnf_time_module.strftime("%Y%m%d_%H%M%S")
        _launch = getattr(vnf_player, "_launch_id", None) or ""
        _path = _vnf_os_module.path.join(_dir, "vnflight_debug_current.log")
        _vnf_debug_log_path[0] = _path
        _vnf_append_diagnostic_log(_path, u"--- session %s %s ---\n" % (
            _stamp, _vnf_text(_launch)))
    except Exception:
        _vnf_debug_log_path[0] = ""
    return _vnf_debug_log_path[0] or None

def _vnf_dump_log_ring(reason):
    """Write the recent shim log lines next to the anomaly record."""
    try:
        _vnf_append_anomaly_log(
            u"--- last %d shim log lines (%s) ---\n" % (len(_vnf_log_ring), _vnf_text(reason))
            + u"\n".join(_vnf_text(line) for line in list(_vnf_log_ring))
            + u"\n--- end ---\n")
    except Exception:
        pass

# --- Diagnostic ring (driver view, Nov 2 2026) ---
# Compact structured facts, kept in memory whether or not debug logging
# is on: published decisions, command results, auto-skip hand-backs. A
# refused or unconfirmed action, or a hand-back, snapshots the ring to a
# bounded file from a worker thread. Nothing on the action path waits
# for, or depends on, that write; a failed write is dropped.
_VNF_DIAG_RING_ENTRIES = 300
_VNF_DIAG_RING_BYTES = 64 * 1024
_VNF_DIAG_LOG_LINES = 60
_VNF_DIAG_PENDING_LIMIT = 32
_vnf_diag_ring = _vnf_collections.deque()
_vnf_diag_state = _VNF_NATIVE_DICT_TYPE(bytes=0, seq=0, pending=None, writing=False, overflow=0)
_vnf_diag_lock = _vnf_threading_module.Lock()
_VNF_DIAG_ACTION_COMMANDS = _vnf_bi_frozenset(["act", "input", "input_text", "drag", "adjust"])

def _vnf_diag_short(value, limit=160):
    text = _vnf_text(value)
    return text if len(text) <= limit else text[:limit - 3] + u"..."

def _vnf_diag_record(kind, **fields):
    """Append one fact; the ring is bounded by entries and by bytes."""
    try:
        fields["kind"] = kind
        fields["t"] = _vnf_bi_round(_vnf_time_module.time(), 3)
        line = _vnf_json_module.dumps(fields, ensure_ascii=True, sort_keys=True, default=_vnf_text)
        with _vnf_diag_lock:
            _vnf_diag_ring.append(line)
            _vnf_diag_state["bytes"] += len(line)
            while _vnf_diag_ring and (len(_vnf_diag_ring) > _VNF_DIAG_RING_ENTRIES
                                      or _vnf_diag_state["bytes"] > _VNF_DIAG_RING_BYTES):
                _vnf_diag_state["bytes"] -= len(_vnf_diag_ring.popleft())
    except Exception:
        pass

def _vnf_diag_note_decision(game_state, interactions):
    labels = []
    for row in interactions or ():
        if _vnf_is_mapping(row) and len(labels) < 12:
            labels.append(_vnf_diag_short(row.get("display_label") or row.get("label") or u"", 50))
    _vnf_diag_record("decision", interactions=len(interactions or ()), labels=labels,
                     request_id=game_state.get("choice_request_id"),
                     timeline=game_state.get("timeline_serial"))

def _vnf_diag_note_receipt(command, fields):
    """Record a command result; an action that did not plainly succeed snapshots."""
    success = fields.get("success")
    uncertain = bool(fields.get("outcome_unconfirmed") or fields.get("acceptance_unknown"))
    _vnf_diag_record("result", command=command, nonce=fields.get("nonce"), success=success,
                     reason=fields.get("reason"), uncertain=uncertain,
                     label=_vnf_diag_short(fields.get("resolved_label") or fields.get("label") or u"", 80),
                     error=_vnf_diag_short(fields.get("error") or u""))
    if command in _VNF_DIAG_ACTION_COMMANDS and (success is False or uncertain):
        _vnf_diag_snapshot("refused" if success is False and not uncertain else "uncertain",
                           fields.get("nonce"))

def _vnf_diag_log_file(fallback=False):
    """Next to the debug log; the per-user save folder when that is not writable."""
    _decode = renpy.exports.fsdecode
    _base = _decode(renpy.config.basedir)
    if fallback:
        _dir = _decode(getattr(renpy.config, "savedir", None) or _base)
    else:
        _dir = _vnf_os_module.path.abspath(_vnf_os_module.path.join(
            _base, _decode(getattr(vnf_player, "debug_logs", None) or _base)))
    if not _vnf_os_module.path.isdir(_dir):
        _vnf_os_module.makedirs(_dir)
    return _vnf_os_module.path.join(_dir, "vnflight_refusals.log")

def _vnf_diag_snapshot(trigger, nonce=None):
    """Request a snapshot; one writer drains every request, bounded.

    At most one writer thread exists: requests made while it
    sleeps or writes join its pending list, which keeps the first
    _VNF_DIAG_PENDING_LIMIT triggers per snapshot and counts the rest.
    """
    try:
        with _vnf_diag_lock:
            _vnf_diag_state["seq"] += 1
            diag_id = "diag-%d-%d" % (int(_vnf_time_module.time()), _vnf_diag_state["seq"])
            pending = _vnf_diag_state["pending"]
            if pending is None:
                pending = _vnf_diag_state["pending"] = _VNF_NATIVE_LIST_TYPE()
            if len(pending) < _VNF_DIAG_PENDING_LIMIT:
                pending.append((diag_id, trigger, nonce))
            else:
                _vnf_diag_state["overflow"] += 1
            if _vnf_diag_state["writing"]:
                return diag_id
            _vnf_diag_state["writing"] = True
        try:
            worker = _vnf_thread(target=_vnf_diag_write_pending, name="vnflight-diag")
            worker.daemon = True
            worker.start()
        except Exception:
            with _vnf_diag_lock:
                _vnf_diag_state["writing"] = False
                _vnf_diag_state["pending"] = None
                _vnf_diag_state["overflow"] = 0
        return diag_id
    except Exception:
        return None

def _vnf_diag_write_pending(delay=0.5):
    """The single writer: snapshot, write, repeat until nothing is pending."""
    while True:
        try:
            _vnf_time_module.sleep(delay)  # one write for a burst of requests
        except Exception:
            pass
        with _vnf_diag_lock:
            triggers, _vnf_diag_state["pending"] = _vnf_diag_state["pending"], None
            overflow, _vnf_diag_state["overflow"] = _vnf_diag_state["overflow"], 0
            if not triggers:
                _vnf_diag_state["writing"] = False
                return
            rows = list(_vnf_diag_ring)
        try:
            lines = list(_vnf_log_ring)[-_VNF_DIAG_LOG_LINES:]
            text = (u"--- shim snapshot %s (later than its trigger; the screen may have moved) ---\n"
                    % _vnf_time_module.strftime("%Y-%m-%d %H:%M:%S")
                    + u"".join(u"trigger %s %s nonce=%s\n" % (_vnf_text(d), _vnf_text(t), _vnf_text(n))
                               for d, t, n in triggers)
                    + (u"(%d more triggers not listed)\n" % overflow if overflow else u"")
                    + u"--- diagnostic ring (%d facts) ---\n" % len(rows)
                    + u"\n".join(_vnf_text(row) for row in rows)
                    + u"\n--- last %d shim log lines ---\n" % len(lines)
                    + u"\n".join(_vnf_text(line) for line in lines)
                    + u"\n--- end ---\n")
            for fallback in (False, True):
                try:
                    if _vnf_append_diagnostic_log(_vnf_diag_log_file(fallback), text):
                        break
                except Exception:
                    pass
        except Exception:
            pass

# Launch-file handshake: report deferred notes now that the logger
# exists (the file is read during VNFPlayerConfig.__init__ above).
if _vnf_runtime._vnf_launch_file_note:
    _vnf_log(_vnf_runtime._vnf_launch_file_note)
elif getattr(vnf_player, "_launch_file", None) is not None:
    _vnf_log("Launch file applied: bridge_url=%s shim_token=%s save_slot=%s"
             % (vnf_player.bridge_url,
                "set" if vnf_player.shim_token else "none",
                vnf_player.save_slot or "none"))

# --- Save slot redirect ---
# Redirect Ren'Py's save directory when a save_slot is configured.
# This isolates agent saves from the player's real saves.
_vnf_runtime._vnf_original_savedir = None
_vnf_runtime.private_savedir = None  # The isolated launch's one save folder.
_vnf_runtime.private_location = None  # Its FileLocation (_vnf_private_save_backend).
_vnf_runtime._vnf_engine_save_location_init = getattr(
    renpy.savelocation.init, "_vnf_original_init", renpy.savelocation.init)

def _vnf_guard_private_save_backend(location):
    """An isolated store's own add keeps it private: a location the game adds later is left out at once."""
    if _vnf_bi_vars(location).get("_vnf_private_add"):
        return
    native_add = location.add
    namespace = globals()
    def add(entry):
        native_add(entry)
        isolate = namespace.get("_vnf_isolate_save_locations")
        if namespace.get("_vnf_runtime") is not None and isolate is not None:
            isolate()
    location.add = add
    location._vnf_private_add = True

def _vnf_install_private_save_guard():
    """Isolation where Ren'Py selects a save's locations, for every store instance.

    A MultiLocation writes, renames, deletes, lists and keeps persistent
    data through active_locations(); newest(), which picks the copy a load
    (and json, mtime, screenshot) reads, scans its locations itself; a
    FileLocation changes files in its own folder. While an isolated run is
    active (a private folder recorded), active_locations() keeps only the
    private folder, or gives the run's own private location when a store
    holds none (one the game installed itself); newest() chooses among
    those. Slot and persistent operations on a FileLocation elsewhere
    also run on the private location. This includes a game replacing
    the store and immediately loading or rotating a slot in a callback.
    Constructing a FileLocation elsewhere touches nothing there: the
    native writability test (create the folder, write and delete
    text.txt) is skipped.
    Outside an isolated run every method behaves
    natively. Installed with each isolated store; the native method stays
    on its wrapper, so a reload wraps the engine's own method again, not
    an earlier wrapper.
    """
    sl = renpy.savelocation
    namespace = globals()

    def private_entries(entries):
        # None outside an isolated run; else the private locations to use.
        runtime = namespace.get("_vnf_runtime")
        is_private = namespace.get("_vnf_private_location")
        if runtime is None or is_private is None or getattr(runtime, "private_savedir", None) is None:
            return None
        kept = [entry for entry in entries if is_private(entry)]
        own = getattr(runtime, "private_location", None)
        return kept or ([own] if own is not None else [])

    def wrap(owner, name, make):
        current = getattr(owner, name, None)
        if current is None:
            return
        native = getattr(current, "_vnf_native", current)
        wrapper = make(native)
        wrapper._vnf_native = native
        setattr(owner, name, wrapper)

    def guard_active(native):
        def active_locations(self):
            entries = native(self)
            private = private_entries(entries)
            return entries if private is None else private
        return active_locations

    def guard_newest(native):
        def newest(self, slotname):
            private = private_entries(list(getattr(self, "locations", ())))
            if private is None:
                return native(self, slotname)
            # The engine's own rule (every SDK), among the private locations.
            if not getattr(renpy.config, "save", True):
                return None
            mtime, chosen = -1, None
            for entry in private:
                if not getattr(entry, "active", True):
                    continue
                value = entry.mtime(slotname)
                if value is not None and value > mtime:
                    mtime, chosen = value, entry
            return chosen
        return newest

    def guard_file_operation(name):
        def make(native):
            def operation(self, *args, **kwargs):
                private = private_entries([self])
                if private is not None and not (private and private[0] is self):
                    if not private:
                        raise IOError("This isolated run has no private save folder")
                    return getattr(private[0], name)(*args, **kwargs)
                return native(self, *args, **kwargs)
            return operation
        return make

    def guard_init(native):
        def __init__(self, directory, *args, **kwargs):
            runtime = namespace.get("_vnf_runtime")
            is_private = namespace.get("_vnf_private_save_directory")
            if (runtime is None or is_private is None or getattr(runtime, "private_savedir", None) is None
                    or is_private(directory)):
                return native(self, directory, *args, **kwargs)
            # The native constructor of every SDK creates the folder, then
            # writes and deletes text.txt in it to test it is writable:
            # a player file of that name would go. Only its plain fields
            # are set here; slot operations of this location run on the
            # private folder, and active_locations leaves it out.
            self.directory = directory
            self.active = True
            self.mtimes = _VNF_NATIVE_DICT_TYPE()
            # A secondary store can use a filesystem-encoded path on
            # Python 2. Keep the native directory field exactly as passed.
            if isinstance(directory, bytes) and not isinstance(directory, _vnf_bi_type(u"")):
                directory = renpy.exports.fsdecode(directory)
            self.persistent = _vnf_os_module.path.join(directory, "persistent")
            # 8.5 starts from the engine persistent module value; earlier SDKs from 0.
            engine = getattr(renpy, "renpy", renpy)
            self.persistent_mtime = getattr(getattr(engine, "persistent", None), "persistent_mtime", 0)
            self.persistent_data = None
        return __init__

    wrap(getattr(sl, "FileLocation", None), "__init__", guard_init)
    wrap(getattr(sl, "MultiLocation", None), "active_locations", guard_active)
    wrap(getattr(sl, "MultiLocation", None), "newest", guard_newest)
    # A bare store bypasses MultiLocation.newest/active_locations.
    # scan also reads persistent data. Some SDKs omit list_files and path.
    for name in ("scan", "list", "list_files", "mtime", "path", "json", "screenshot", "load",
                 "save", "rename", "copy", "unlink", "load_persistent", "save_persistent", "unlink_persistent"):
        wrap(getattr(sl, "FileLocation", None), name, guard_file_operation(name))

def _vnf_private_save_backend():
    """An isolated launch's save store, built from the private folder recorded at launch.

    The engine's MultiLocation holding only that folder's FileLocation,
    guarded before Ren'Py or the game can use it. config.savedir is not
    consulted: a game that changes it does not move the run's saves.
    """
    sl = renpy.savelocation
    location = sl.MultiLocation()
    private = sl.FileLocation(_vnf_runtime.private_savedir)
    location.add(private)
    _vnf_runtime.private_location = private
    _vnf_guard_private_save_backend(location)
    _vnf_install_private_save_guard()
    location.scan()
    return location

def _vnf_init_save_location():
    # Engine init also runs after game init on R8. Keep the isolated
    # namespace exclusive on every rebuild, not just our explicit calls.
    if (_vnf_runtime._vnf_original_savedir is None
            or getattr(_vnf_runtime, "private_savedir", None) is None):
        return _vnf_runtime._vnf_engine_save_location_init()
    sl = renpy.savelocation
    sl.quit()
    # The private folder recorded at launch, guarded before any game
    # callback can add to it; never the game's current config.savedir.
    renpy.loadsave.location = _vnf_private_save_backend()
    clear_cache = getattr(renpy.loadsave, "clear_cache", None)
    if clear_cache is not None:
        clear_cache()
    sl.quit_scan_thread = False
    if not getattr(renpy, "emscripten", False):
        sl.scan_thread = sl.threading.Thread(target=sl.run_scan_thread)
        sl.scan_thread.start()

def _vnf_guard_save_location_init(callback, original):
    # R6 retains this engine-module hook across utter_restart and invokes
    # it before the next game init. Its old store globals are empty then.
    # Capture the native fallback; disabled active sessions must still use
    # the isolated save namespace, so this is not an enablement guard.
    namespace = globals()
    def init(*args, **kwargs):
        if namespace.get("_vnf_runtime") is None:
            return original(*args, **kwargs)
        return callback(*args, **kwargs)
    init._vnf_original_init = original
    return init

_vnf_init_save_location = _vnf_guard_save_location_init(
    _vnf_init_save_location, _vnf_runtime._vnf_engine_save_location_init)
_vnf_init_save_location = _VNFPublicCallable(_vnf_init_save_location, "renpy.savelocation.init")
renpy.savelocation.init = _vnf_init_save_location

def _vnf_rebuild_save_location():
    # R7 init starts a new scanner without stopping the old one. R8 also
    # quits inside init; a second quit on an already joined thread is safe.
    renpy.savelocation.quit()
    renpy.savelocation.init()
    clear_cache = getattr(renpy.loadsave, "clear_cache", None)
    if clear_cache is not None:
        clear_cache()
    loadsave_init = getattr(renpy.loadsave, "init", None)
    if loadsave_init is not None:
        loadsave_init()

def _vnf_escape_save_name(name):
    """Agent text becomes ``_save_name``, which native screens draw with
    ``text FileSaveName(slot)``: ``[..]`` is substituted and ``{..}`` parsed
    as tags, so raw ``[`` or ``{`` can raise on every Save/Load page render
    Doubling renders them literally."""
    return name.replace(u"[", u"[[").replace(u"{", u"{{")

def _vnf_unescape_save_name(name):
    """The name as a native Save/Load screen renders it."""
    if not hasattr(name, "replace"):
        return name
    return name.replace(u"[[", u"[").replace(u"{{", u"{")

def _vnf_quick_save_slot():
    """The slot the game's own QuickSave writes: FileSave(1, page="quick").

    Every SDK names it "quick-1"; 8.x lets a game rename file slots with
    config.file_slotname_callback(page, name), which QuickSave also uses.
    """
    callback = getattr(renpy.config, "file_slotname_callback", None)
    if callable(callback):
        return _vnf_text(callback("quick", "1"))
    return u"quick-1"

def _vnf_bare_number_slot(slot):
    """A slot given as a bare page-1 number, such as "3"."""
    return bool(slot) and not slot.strip(u"0123456789")

def _vnf_page_one_slot(slot):
    """The save file a short slot names, as the game's Save/Load page 1 does.

    A bare number is FileSave(number, page=1): the game's own slot naming
    (00action_file's __slotname, munged into the store; linear page
    size, file folder and 8.2+ file_slotname_callback). Numeric P-N names
    use page P and slot N. Other names with a dash (the engine's "auto-N"
    and "quick-N" too) are kept; other short names get "1-".
    """
    if slot.startswith("_vnf_dbg_"):
        return slot
    page, number = u"1", slot
    parts = slot.split(u"-")
    if len(parts) == 2 and _vnf_bare_number_slot(parts[0]) and _vnf_bare_number_slot(parts[1]):
        page, number = parts
    elif "-" in slot:
        return slot
    if _vnf_bare_number_slot(number):
        # FileSave(3) passes numbers: "03" names the same slot as "3".
        page, number = int(page), int(number)
        slotname = getattr(renpy.store, "_m1_00action_file__slotname", None)
        if callable(slotname):
            return _vnf_text(slotname(number, page=page))
        return u"{}-{}".format(page, number)
    return page + u"-" + number

def _vnf_quick_save_rotation():
    """QuickSave's own rotation: (prefix, count) for loadsave.cycle_saves.

    The game cycles config.quicksave_slots names before writing quick-1, so
    quick-2..quick-N keep the older saves. 8.5 cycles the slot-name
    callback's names (__slotname("", "quick")); earlier SDKs cycle the
    literal "quick-" names even when the callback renames the written slot.
    """
    callback = getattr(renpy.config, "file_slotname_callback", None)
    version = tuple(getattr(renpy, "version_tuple", None) or ())[:2]
    prefix = (_vnf_text(callback("quick", "")) if callable(callback) and version >= (8, 5)
              else u"quick-")
    count = getattr(renpy.config, "quicksave_slots", 10)
    if _vnf_bi_type(count) is not _vnf_bi_type(0):
        count = 10  # The engine's default when a game sets no usable count.
    return prefix, count

def _vnf_quick_save_reserved(slot, quick_slot, prefix):
    """True for a slot name reserved by the game's Quick Save callback.

    quick_slot and prefix come from the game's slot-name callback, which
    the caller runs once, inside its guard.
    """
    prefix = prefix.lower()
    lowered = slot.lower()
    return (lowered == quick_slot.lower()
            or (bool(prefix) and lowered.startswith(prefix) and lowered[len(prefix):].isdigit()))

def _vnf_quick_load_slot():
    """The slot a load without slot picks: the newest quick save, or None.

    Newest by save time among the quick-save names of this SDK (the
    written slot and the rotation's names), never an autosave. An empty
    rotation prefix (an 8.5 callback naming quick slots "1", "2", ...)
    keeps exactly the names cycle_saves writes, prefix + 1..count, so
    other bare-number slots are not taken for quick saves.
    """
    import re
    prefix, count = _vnf_quick_save_rotation()
    names = [re.escape(_vnf_quick_save_slot())]
    if prefix:
        names.append(re.escape(prefix) + u"[0-9]+")
    else:
        names.extend(_vnf_text(index) for index in range(1, count + 1))
    return renpy.loadsave.newest_slot(u"(?:" + u"|".join(names) + u")$")

def _vnf_active_save_locations(location):
    """The locations a save store writes now: a MultiLocation's active ones, or itself."""
    return (list(location.active_locations()) if hasattr(location, "active_locations")
            else [location])

def _vnf_private_saves():
    """True when this launch keeps a private save store (an isolated launch)."""
    return (_vnf_runtime._vnf_original_savedir is not None
            or _vnf_os_module.environ.get("VNFLIGHT_PRIVATE_SAVES") == "1")

def _vnf_save_root():
    """The folder vnflight's own save files (debug checkpoints) live under.

    An isolated launch's private folder recorded at launch: a game that
    changes config.savedir later does not move them out of it. Otherwise
    the game's config.savedir.
    """
    private = getattr(_vnf_runtime, "private_savedir", None)
    return private if private is not None else renpy.config.savedir

def _vnf_save_tag():
    """This launcher slot's save tag, or None in a game vnflight did not launch.

    A shared install's saves (the player's, other vnflight slots') sit
    beside this slot's. Every save this process writes records the tag in
    its metadata (_vnf_tag_save_json), isolated launches included: should
    one of their saves ever reach a shared folder, it shows as a vnflight
    slot's, never the player's. The tag comes from the launcher's slot
    (save_owner, or the isolated namespace), so it is the same after a
    relaunch, a crash or a restart of that slot. None for the player's own
    play. Ownership checks use _vnf_shared_save_tag.
    """
    if not getattr(vnf_player, "_launch_id", None):
        return None
    import hashlib
    # Neither identity may reuse the old, ambiguous "vnflight" digest.
    # The namespace validator excludes @ from all explicit slot names.
    owner = _vnf_text(getattr(vnf_player, "save_owner", u"") or getattr(vnf_player, "save_slot", u"")
                      or u"@default")
    if owner == u"vnflight":
        owner = u"@slot:vnflight"
    return _vnf_text(hashlib.sha256(owner.encode("utf-8")).hexdigest()[:32])

def _vnf_shared_save_tag():
    """The tag ownership checks compare saves with: None in an isolated launch, whose saves are all its own."""
    return None if _vnf_private_saves() else _vnf_save_tag()

def _vnf_private_location(entry):
    """True for the save location vnflight set up for an isolated launch.

    Identified by its path: the native file location of the private
    save directory vnflight redirected config.savedir to (a game that
    changes config.savedir later does not change which folder is ours).
    """
    file_type = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
    if file_type is None or not isinstance(entry, file_type):
        return False
    return _vnf_private_save_directory(getattr(entry, "directory", None))

def _vnf_private_save_directory(directory):
    """True for the isolated launch's private save folder, spelled as recorded.

    The absolute path, with "." and ".." resolved, must be the recorded
    one exactly. Any other spelling counts as outside, even one that is
    the same folder: case alone does not prove that (a case-sensitive
    folder on Windows, say), and an outside folder taken for the private
    one loses its files to the native writability test and a second
    rotation. The private folder taken for outside is harmless: its
    operations run on the private location, which stays the only one kept.
    """
    private = getattr(_vnf_runtime, "private_savedir", None)
    if directory is None or private is None:
        return False
    def normal(path):
        if isinstance(path, bytes) and not isinstance(path, _vnf_bi_type(u"")):
            path = renpy.exports.fsdecode(path)
        return _vnf_os_module.path.abspath(path)
    return normal(directory) == normal(private)

def _vnf_isolate_save_locations():
    """An isolated launch reads and writes only the private save folder vnflight set up.

    A game can add save locations of its own (a store's cloud folder,
    say), change config.savedir and have Ren'Py rebuild its store, or
    replace the store, in its init or later. In an isolated launch the
    engine's store is put back to the private folder alone: other
    locations are left out and a missing private one is restored. The
    game's Save and Load screens, Quick Save, autosave and persistent
    data use that store as well as vnflight's tools. Runs whenever
    Ren'Py builds the store (_vnf_init_save_location), from the store's
    own add, at the end of init, before each vnflight save, load and
    listing, and periodically. Returns the locations it left out now.
    """
    private = getattr(_vnf_runtime, "private_savedir", None)
    if private is None:
        return []  # Not isolated: every location is kept (shared rules).
    location = getattr(renpy.loadsave, "location", None)
    entries = getattr(location, "locations", None)
    if not isinstance(entries, _VNF_NATIVE_LIST_TYPE):
        # The game replaced the engine's store: the private one comes back.
        removed = [location] if location is not None else []
        renpy.loadsave.location = _vnf_private_save_backend()
    else:
        _vnf_guard_private_save_backend(location)
        kept = [entry for entry in entries if _vnf_private_location(entry)]
        removed = [entry for entry in entries if not _vnf_private_location(entry)]
        if kept and not removed:
            return []
        if not kept:
            # Rebuilt elsewhere (a changed config.savedir): restore the private folder.
            kept = [getattr(_vnf_runtime, "private_location", None)
                    or renpy.savelocation.FileLocation(private)]
        entries[:] = kept
        location.scan()
    clear_cache = getattr(renpy.loadsave, "clear_cache", None)
    if callable(clear_cache):
        clear_cache()
    ignored = _VNF_NATIVE_LIST_TYPE(getattr(_vnf_runtime, "ignored_save_locations", None) or ())
    for entry in removed:
        name = _vnf_text(_vnf_bi_type(entry).__name__)
        directory = getattr(entry, "directory", None)
        if isinstance(directory, basestring) and directory:
            name += u" (" + _vnf_text(directory) + u")"
        if name not in ignored:
            ignored.append(name)
        _vnf_log(u"Isolated launch: left out the game's own save location " + name)
    _vnf_runtime.ignored_save_locations = ignored
    return removed

def _vnf_keep_saves_private():
    """Keep an isolated launch's saves private and tell the agent, once, what was left out."""
    _vnf_isolate_save_locations()
    ignored = getattr(_vnf_runtime, "ignored_save_locations", None) or []
    noted = getattr(_vnf_runtime, "ignored_save_locations_noted", None) or 0
    client = globals().get("_vnf_client")
    if noted >= len(ignored) or client is None or not getattr(client, "slot_id", None):
        return
    _vnf_runtime.ignored_save_locations_noted = len(ignored)
    for name in ignored[noted:]:
        client.push_event(_VNF_NATIVE_DICT_TYPE(type="narration", source="vnflight",
            text=u"[vnflight: this game's own save location {} is not used in this isolated run.]".format(name)))

def _vnf_tag_save_json(json):
    """config.save_json_callbacks: mark every save this process writes.

    Command saves, autosaves, the game's own Save screen and Quick Save
    all pass through the engine's save, so one hook tags them all.
    """
    try:
        tag = _vnf_save_tag()
        if tag is not None:
            json["_vnf_owner"] = tag
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        # Runs inside the game's own saves: an untagged save, never a failed one.
        _vnf_log(u"Save owner tag skipped: {}".format(_vnf_bi_type(exc).__name__))

def _vnf_slot_metadata(slot):
    """Read the selected file. The SDK's slot_json cache keys on mtime alone."""
    location = getattr(renpy.loadsave, "location", None)
    if location is None:
        return renpy.loadsave.slot_json(slot)
    newest = getattr(location, "newest", None)
    entry = newest(slot) if callable(newest) else location
    return entry.json(slot) if entry is not None else None

def _vnf_same_save_name(stored, requested):
    if not isinstance(stored, basestring) or not isinstance(requested, basestring):
        return False
    if stored == requested:
        return True
    try:
        import unicodedata
    except ImportError:
        return False  # SDK6 can omit normalization.
    return unicodedata.normalize("NFC", stored) == unicodedata.normalize("NFC", requested)

def _vnf_save_owner_kind(slot, tag):
    """Whose save is selected for loading."""
    try:
        metadata = _vnf_slot_metadata(slot)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        metadata = None
    return _vnf_save_metadata_owner(metadata, tag)

def _vnf_save_metadata_owner(metadata, tag):
    """Whose save one save file's metadata names; unreadable metadata is the player's."""
    owner = metadata.get("_vnf_owner") if isinstance(metadata, _VNF_NATIVE_DICT_TYPE) else None
    if not isinstance(owner, basestring) or not owner:
        return "player"
    return "own" if owner == tag else "slot"

def _vnf_location_copy(entry, slot, tag, loaded):
    """One save location's copy of slot, or None when it holds none.

    A dict: slot, owner (as _vnf_save_owner_kind), name (its save name)
    and loaded (entry is loaded, the location the engine loads slot
    from; other copies are hidden from the game's screens). Read through
    the engine's location API (json); a native location is asked about
    the file itself, as its rename and the writer are.
    """
    file_type = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
    if file_type is not None and isinstance(entry, file_type):
        if not _vnf_os.path.exists(entry.filename(slot)):
            return None
    elif entry.mtime(slot) is None:
        return None
    try:
        # slot_json caches by timestamp. A sync may preserve the time
        # while replacing an owned ZIP with someone else's save.
        metadata = entry.json(slot)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        metadata = None
    name = metadata.get("_save_name") if isinstance(metadata, _VNF_NATIVE_DICT_TYPE) else None
    return dict(slot=slot, owner=_vnf_save_metadata_owner(metadata, tag), loaded=entry is loaded,
                name=_vnf_unescape_save_name(name) if isinstance(name, basestring) else None)

def _vnf_save_copies(slot, tag, slots):
    """The copies of slot a write to it replaces, one per active save location.

    The engine loads only the newest copy (_vnf_save_owner_kind), but a
    save writes every active location, so an older copy elsewhere is
    replaced too, possibly the player's only one. slots is the store's
    listing, used when there is no location to look into. Each copy is
    a _vnf_location_copy.
    """
    location = getattr(renpy.loadsave, "location", None)
    if location is None:
        if slot not in slots:
            return []
        return [dict(slot=slot, owner=_vnf_save_owner_kind(slot, tag), name=None, loaded=True)]
    newest = getattr(location, "newest", None)
    loaded = newest(slot) if callable(newest) else location
    copies = [_vnf_location_copy(entry, slot, tag, loaded) for entry in _vnf_active_save_locations(location)]
    return [copy for copy in copies if copy is not None]

def _vnf_file_name_text(name):
    """A file name as text: a bytes name decoded, every byte kept distinct."""
    if isinstance(name, bytes) and not isinstance(name, _vnf_bi_type(u"")):
        import sys
        try:
            return name.decode(sys.getfilesystemencoding() or "utf-8")
        except (UnicodeError, LookupError):
            return name.decode("latin-1")
    return name

def _vnf_file_name_folds(name):
    """The forms two spellings of one file may share: NFKC and NFKD, each lower and upper case.

    Deliberately broad: whether a folder takes two spellings for one file
    depends on its filesystem (Windows, a Windows drive under Linux, a
    case-sensitive folder, Unicode case rules), which is not asked.
    NFKD also lets Python 2, whose case rules map one letter at a time,
    fold a dotted capital I as Python 3 does.
    """
    try:
        import unicodedata
        forms = [unicodedata.normalize(form, name) for form in ("NFKC", "NFKD")]
    except ImportError:
        forms = [name]  # Early SDK6 omits this extension: case alone is compared.
    return _VNF_NATIVE_SET_TYPE(fold for form in forms for fold in (form.lower(), form.upper()))

def _vnf_quick_save_ambiguity(entry, names, slots):
    """A quick save name one save location could take for another file: (spelling, other) or None.

    Every name the quick save touches (each rotation name and the final
    write) is compared, by the exact file name the location gives it,
    with the others and with each name already there: a native folder's
    own listing, or the store's slot listing for any other location.
    Two different spellings with a fold in common (_vnf_file_name_folds)
    may be one file or two, so the quick save cannot know what it moves;
    so may two slot names the location gives one file name.
    With none, each name is exactly the file of that spelling, on any
    filesystem.
    """
    file_type = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
    if entry is not None and file_type is not None and isinstance(entry, file_type):
        paths = [entry.filename(name) for name in names]
        planned = [_vnf_file_name_text(_vnf_os.path.basename(path)) for path in paths]
        existing = []
        for directory in set(_vnf_os.path.dirname(path) for path in paths):
            if _vnf_os.path.isdir(directory):
                existing.extend(_vnf_os.listdir(directory))
    else:
        planned = [_vnf_file_name_text(name) for name in names]
        existing = list(slots)
    spellings = planned + [_vnf_file_name_text(name) for name in existing]
    folds = [_vnf_file_name_folds(spelling) for spelling in spellings]
    for index, spelling in enumerate(planned):
        for other in range(len(spellings)):
            if spellings[other] != spelling and folds[other] & folds[index]:
                return spelling, spellings[other]
            if other < len(planned) and names[other] != names[index] and spellings[other] == spelling:
                # Two slot names one file (a lossy file name encoding, say).
                return names[index], names[other]
    return None

def _vnf_save_folder_ambiguity(names, location):
    """Why a save to names cannot be checked in this store, or None.

    The verified writer tells the native save locations apart by the
    paths of their files. Two different paths that differ only in letter
    case or Unicode form (_vnf_file_name_folds), as from two save folders
    Store and STORE, can be one file or two, so the writer could take one
    folder for the other. Checked before anything moves.
    """
    if location is None:
        return None
    paths = []
    for entry in _vnf_file_save_locations(location) or ():
        for name in names:
            path = _vnf_os.path.abspath(_vnf_file_name_text(entry.filename(name)))
            if path not in paths:
                paths.append(path)
    folds = [_vnf_file_name_folds(path) for path in paths]
    for index in range(len(paths)):
        for other in range(index + 1, len(paths)):
            if folds[index] & folds[other]:
                return (u"this game saves to '{}' and '{}', which differ only in letter case or Unicode "
                        u"form, so a filesystem can take them for one file or two and the save cannot be "
                        u"checked. Nothing was saved").format(paths[index], paths[other])
    return None

def _vnf_quick_save_plan(slot, rotation, tag, slots, approved=None):
    """The saves a quick save destroys, in execution order, in each active save location.

    The game's Quick Save first rotates: cycle_saves renames prefix N-1
    onto prefix N, down to 1, in each location on its own, and a rename
    whose source is missing there does nothing. Then it writes slot,
    which the game's slot-name callback may name after one of the
    rotated names, so the write can land on a save the rotation just
    moved there. A name a location could take for another spelling
    (_vnf_quick_save_ambiguity) raises before anything moves; otherwise
    every name is exactly its own file. Each location's files are
    followed through those steps, and the ownership check, the refusal
    and the receipt all use this one plan.
    Returns the lost copies (_vnf_location_copy, slot being where the
    save was before the quick save) with at (the name it is lost at) and
    write (lost to the final write, not the rotation).
    """
    prefix, kept = rotation
    names = [prefix + _vnf_text(index) for index in range(1, kept + 1)] if kept > 1 else []
    if slot not in names:
        names.append(slot)

    def check(entry):
        ambiguity = _vnf_quick_save_ambiguity(entry, names, slots)
        if ambiguity is not None:
            raise IOError(u"the quick save files '{}' and '{}' differ only in letter case or Unicode "
                          u"form, which a save folder can take for one file or two. Nothing was saved; "
                          u"save with a name instead".format(*ambiguity))

    location = getattr(renpy.loadsave, "location", None)
    stores = []
    if location is None:
        # No store to look into: the listing and the copies the engine loads.
        check(None)
        stores.append(_VNF_NATIVE_DICT_TYPE(
            (name, dict(slot=name, owner=_vnf_save_owner_kind(name, tag), name=None, loaded=True))
            for name in names if name in slots))
    else:
        newest = getattr(location, "newest", None)
        loaded = _VNF_NATIVE_DICT_TYPE((name, newest(name) if callable(newest) else location) for name in names)
        entries = _vnf_active_save_locations(location)
        if approved is not None:
            approved["locations"] = entries
        for entry in entries:
            check(entry)
        folders = _vnf_save_folder_ambiguity(names, location)
        if folders is not None:
            raise IOError(folders)
        for entry in entries:
            state = _VNF_NATIVE_DICT_TYPE()
            for name in names:
                version = _vnf_save_version(entry, name) if approved is not None else None
                if approved is not None and isinstance(entry, renpy.savelocation.FileLocation):
                    path = _vnf_save_destination(entry.filename(name))
                    approved["rotation"][path] = version
                copy = _vnf_location_copy(entry, name, tag, loaded[name])
                if copy is not None:
                    copy["version"] = version
                    state[name] = copy
            stores.append(state)
    lost = []
    for number, state in enumerate(stores):
        for index in range(kept - 1, 0, -1):
            source = prefix + _vnf_text(index)
            target = prefix + _vnf_text(index + 1)
            if source in state:
                if target in state:
                    lost.append(dict(state[target], at=target, write=False))
                state[target] = state.pop(source)
        if approved is not None and location is not None:
            _vnf_pin_save_version(approved, entries[number], slot, state.get(slot, {}).get("version"))
        if slot in state:
            lost.append(dict(state.pop(slot), at=slot, write=True))
    return lost

def _vnf_copies_owner(copies):
    """Whose saves the copies hold: player when any is the player's, else slot, else own."""
    owners = [copy["owner"] for copy in copies]
    for kind in ("player", "slot"):
        if kind in owners:
            return kind
    return "own"

def _vnf_hidden_other_copies(copies):
    """The copies that are not this slot's and that the game does not load (older copies)."""
    return [copy for copy in copies if copy["owner"] != "own" and not copy["loaded"]]

def _vnf_hidden_refused_copy(copies, owner):
    """The hidden copy a refusal for owner is about, or None when the game shows such a save."""
    matching = [copy for copy in copies if copy["owner"] == owner]
    if not matching or _vnf_bi_any(copy["loaded"] for copy in matching):
        return None
    return matching[0]

def _vnf_named_save_slots(slot, tag):
    """A name-derived save slot's two spellings in this store: (full, compact).

    Page 1 and one dash, as the engine names a short slot ("1-<name>"):
    games split the newest slot at "-" into page and slot, and a name
    with more dashes crashed one at its title screen. In a shared store
    both spellings start with this slot's "1-vnf<tag>_"; the compact one
    is used when the full path would be too long.
    """
    import hashlib
    # The host's name-derived slots hold no "_", so this stays one-to-one.
    prefix = u"1-vnf" + tag + u"_" if tag is not None else u"1-"
    full = prefix + slot.replace(u"-", u"_")
    return full, prefix + u"n" + hashlib.sha256(full.encode("utf-8")).hexdigest()[:32]

def _vnf_other_save_error(slot, owner, advice, advice_cli, copies=None):
    """Why a save in slot that is not this slot's was left alone, and what to pass.

    owner is _vnf_save_owner_kind's "player" or "slot"; advice is in MCP
    wording, advice_cli in the CLI's. copies (_vnf_save_copies): when
    only an older copy in another save folder is owner's, the error says
    so, as saves() marks that slot.
    """
    whose = u"the player's own save" if owner == "player" else u"another vnflight slot's save"
    hidden = _vnf_hidden_refused_copy(copies, owner) if copies is not None else None
    if hidden is not None:
        named = u' "{}"'.format(hidden["name"]) if hidden.get("name") else u""
        text = (u"Another save folder holds an older copy of save slot '{}', {}{}, which the game "
                u"does not show (it shows a newer copy). ").format(slot, whose, named)
    else:
        text = u"Save slot '{}' holds {}, not one of yours. ".format(slot, whose)
    error = _VNFGuidance(text + advice)
    error.cli = text + advice_cli
    return error

def _vnf_file_save_locations(location):
    """The active native FileLocations a save is written to and checked in, or None.

    A shared install's store can hold locations the game added itself (a
    cloud sync, say). The engine still saves to them; vnflight checks its
    own write in the native file locations and leaves the game's own
    locations to the game. An isolated launch's store must hold nothing
    but native file locations, so another location there refuses.
    None when no active location is a native FileLocation.
    """
    file_type = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
    entries = _vnf_active_save_locations(location)
    if file_type is None:
        return None
    native = [entry for entry in entries if isinstance(entry, file_type)]
    if not native or (len(native) != len(entries) and _vnf_private_saves()):
        return None
    return native

def _vnf_game_save_locations(location):
    """The active locations the game added beside the native file locations."""
    native = _vnf_file_save_locations(location) or ()
    return [entry for entry in _vnf_active_save_locations(location)
            if not _vnf_bi_any(entry is mine for mine in native)]

def _vnf_bare_quick_load_target():
    """What a load without slot loads: (slot, quick save slot, None) or (None, None, refusal).

    Like the game's Quick Load: the newest quick save, never a later
    autosave or named save. A game without quick saves has none, as bare
    save refuses. saves() marks the same slot.
    """
    if not getattr(renpy.config, "has_quicksave", True):
        return None, None, _vnf_refusal(reason="invalid_load_arguments", error=_vnf_guidance(
            u"This game has quick saves turned off; pass slot. <saves()> lists the saves."))
    try:
        slot = _vnf_quick_load_slot()
        written = _vnf_quick_save_slot()
    except _VNF_CONTROL_EXCEPTIONS:
        raise  # The game's slot-name callback transferred control.
    except Exception as error:
        return None, None, _vnf_refusal(reason="existing_saves_unverifiable",
            error=u"Could not check the quick saves: {}".format(_vnf_text(error)))
    if not slot:
        return None, None, _vnf_refusal(reason="save_slot_not_found",
            error=_vnf_guidance(u"No quick saves yet. Pass slot; <saves()> lists them."))
    return slot, written, None

def _vnf_save_backend_refusal():
    """The checks that refuse a save before any game code or file runs.

    The refusal names the check that failed (backend_check), in the
    receipt and the log, so a refusal seen in a live run can be traced.
    """
    location = getattr(renpy.loadsave, "location", None)
    disk_lock = getattr(getattr(renpy, "savelocation", None), "disk_lock", None)
    check = ("no_save_store" if location is None else "no_disk_lock" if disk_lock is None
             else "store_cannot_save" if not callable(getattr(location, "save", None))
             else "no_native_location" if _vnf_file_save_locations(location) is None else None)
    if check is not None:
        _vnf_log(u"Save refused: the save backend failed its {} check".format(check))
        try:
            # Only picks the wording: the refusal itself must not fail.
            file_type = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
            entries = _vnf_active_save_locations(location) if location is not None else []
            game_added = bool(file_type is not None and _vnf_private_saves()
                and _vnf_bi_any(isinstance(entry, file_type) for entry in entries)
                and not _vnf_bi_all(isinstance(entry, file_type) for entry in entries))
        except Exception:
            game_added = False
        if game_added:
            # A store build's own location (a cloud sync, say) beside the
            # private files: the agent only saw "cannot verify" before.
            return _vnf_refusal(reason="save_backend_unverifiable", mutation_may_have_applied=False,
                backend_check=check, error=_vnf_guidance(u"This game adds a save location of its own, which a "
                    u"save-isolated launch cannot verify. Nothing was saved. Use <saves()> "
                    u"to see which saves are available."))
        return _vnf_refusal(reason="save_backend_unverifiable", mutation_may_have_applied=False,
            backend_check=check, error="This save backend cannot verify a completed write. Nothing was saved.")
    return None

def _vnf_quick_save_files(location, entries, prefix, kept):
    """Each active save location's quick save files, and the copy each slot loads.

    A file is (size, mtime), which a rename keeps. Returns (rows, loaded):
    rows[n][i] is location n's prefix + (i + 1), None when absent;
    loaded[i] is (n, file) for the copy the engine loads from that slot
    (the newest, for a MultiLocation), or None.
    """
    import errno
    rows = []
    for entry in entries:
        row = []
        for index in range(1, kept + 1):
            try:
                info = _vnf_os.stat(entry.filename(prefix + _vnf_text(index)))
            except OSError as error:
                if getattr(error, "errno", None) not in (errno.ENOENT, errno.ENOTDIR):
                    raise
                row.append(None)
            else:
                row.append((info.st_size, info.st_mtime))
        rows.append(row)
    location.scan()
    newest = getattr(location, "newest", None)
    loaded = []
    for index in range(kept):
        chosen = newest(prefix + _vnf_text(index + 1)) if callable(newest) else location
        found = None
        for number, entry in enumerate(entries):
            if entry is chosen and rows[number][index] is not None:
                found = (number, rows[number][index])
        loaded.append(found)
    return rows, loaded

def _vnf_quick_save_rotate(prefix, kept, approved=None):
    """The game's Quick Save rotation, checked in each active save location.

    loadsave.cycle_saves renames prefix N-1 onto prefix N, down to 1, in
    each location on its own; a location without the source skips that
    rename. Some SDKs return normally after a refused rename has deleted
    the file, so a normal return is not proof. Two questions stay
    separate: what happened to the files in each location, and which
    copy the engine loads from each quick slot now. Returns a dict:
      moved: some location had an older quick save to move;
      native_error: the rotation's exception text, or None;
      verified: every location holds exactly the expected files;
      failed_locations: the number of locations that did not;
      locations: the number of active locations;
      missing: slots whose earlier save is in no quick slot of any location now;
      available: (slot, slot now loading it) for each slot the failure
        touched whose pre-rotation copy (the one the engine loaded from
        it, same location and file) the engine still loads;
      unconfirmed: (slot, next slot) where the next slot now loads a
        different copy of that slot's earlier save from another location;
      dropped: the copy the oldest slot loaded is gone from its location
        (never claimed when another quick save there had the same size
        and time, so the files cannot be told apart);
      recovery_files: temporary rename files left behind.
    An exception from this function means the rotation did not run.
    """
    location = renpy.loadsave.location
    entries = _vnf_file_save_locations(location)
    result = dict(moved=False, native_error=None, verified=True, failed_locations=0,
                  locations=len(entries), missing=[], available=[], unconfirmed=[],
                  dropped=False, recovery_files=[])
    if kept < 2:
        # The engine's rotation has no step: nothing moves and nothing to check.
        try:
            _vnf_engine_cycle_saves()(prefix, kept)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as error:
            result["native_error"] = _vnf_text(error)
        return result
    before, loaded = _vnf_quick_save_files(location, entries, prefix, kept)
    expected = []
    for row in before:
        row = list(row)
        for index in range(kept - 1, 0, -1):
            if row[index - 1] is not None:
                row[index], row[index - 1] = row[index - 1], None
        expected.append(row)
    result.update(moved=_vnf_bi_any(entry is not None for row in before for entry in row[:-1]),
                  verified=False)
    try:
        if approved is None:
            _vnf_engine_cycle_saves()(prefix, kept)
        else:
            _vnf_shared_cycle(prefix, kept, approved, result["recovery_files"])
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        result["native_error"] = _vnf_text(error)
    try:
        after, now_loaded = _vnf_quick_save_files(location, entries, prefix, kept)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        after = None  # Nothing is claimed about files that cannot be read back.
        result["native_error"] = result["native_error"] or _vnf_text(error)
    if after is not None:
        failed = [number for number in range(len(entries)) if after[number] != expected[number]]
        result["verified"] = not failed
        result["failed_locations"] = len(failed)
        oldest = loaded[kept - 1]
        if oldest is not None:
            number, entry = oldest
            result["dropped"] = (before[number].count(entry) == 1
                                 and entry not in after[number])
        for index in range(kept):
            slot = prefix + _vnf_text(index + 1)
            kept_files = [(number, row[index]) for number, row in enumerate(before)
                          if row[index] is not None and row[index] in expected[number]]
            if kept_files and not _vnf_bi_any(entry in row for _number, entry in kept_files
                                              for row in after):
                result["missing"].append(slot)
            touched = _vnf_bi_any(after[number][place] != expected[number][place]
                                  for number in failed for place in (index, index + 1)
                                  if place < kept)
            if not touched or loaded[index] is None:
                continue
            # Recovery is the copy the engine loaded from this slot before
            # the rotation: same location, a file no other quick save
            # there could be taken for.
            source = loaded[index]
            if before[source[0]].count(source[1]) == 1:
                found = [place for place in (index + 1, index)
                         if place < kept and now_loaded[place] == source]
                if found:
                    result["available"].append((slot, prefix + _vnf_text(found[0] + 1)))
                    continue
            now = now_loaded[index + 1] if index + 1 < kept else None
            if now is not None and now != source and before[now[0]][index] == now[1]:
                result["unconfirmed"].append((slot, prefix + _vnf_text(index + 2)))
    if result["native_error"] is not None or not result["verified"]:
        # 7.x+ renames through a hidden "<save>.tmp" (7.4) or
        # "<save>.<time>.tmp" (7.5+) that the engine's save scan never
        # lists: name any one left behind.
        suffixes = [".tmp"]
        if getattr(renpy.savelocation, "tmp", None) not in (None, ".tmp"):
            suffixes.append(renpy.savelocation.tmp)
        for entry in entries:
            for index in range(1, kept + 1):
                for suffix in suffixes:
                    path = entry.filename(prefix + _vnf_text(index)) + suffix
                    if _vnf_os.path.exists(path):
                        result["recovery_files"].append(path)
    return result

def _vnf_engine_cycle_saves():
    """The rotation the game's own QuickSave runs, or None.

    Every SDK's QuickSave calls renpy.renpy.loadsave.cycle_saves: the
    engine's loadsave module, reached through the real package, since
    the store's renpy.loadsave need not be that module (a game can put
    its own object there). The store's name is the fallback.
    """
    for module in (getattr(getattr(renpy, "renpy", None), "loadsave", None),
                   getattr(renpy, "loadsave", None)):
        rotate = getattr(module, "cycle_saves", None)
        if callable(rotate):
            return rotate
    return None

def _vnf_quick_save_backend_refusal():
    """The backend checks a quick save needs: a save's, and the engine's rotation."""
    refusal = _vnf_save_backend_refusal()
    if refusal is None and _vnf_engine_cycle_saves() is None:
        # Only the quick save needs the engine's rotation: a named save still works.
        engine = getattr(getattr(renpy, "renpy", None), "loadsave", None) or getattr(renpy, "loadsave", None)
        if hasattr(engine, "cycle_saves"):
            # The engine has the rotation and the game set it to something
            # else (None, say). Only the standard rotation is known to be
            # off: the game can still offer a quick save of its own.
            _vnf_log(u"Quick save refused: the game disabled the engine's cycle_saves")
            error = (u"This game has disabled standard quick-save rotation. Nothing was saved. "
                     u"Use a named save instead.")
            check = "quick_save_disabled_by_game"
        else:
            _vnf_log(u"Quick save refused: the engine's cycle_saves is unavailable")
            error = _vnf_guidance(u"This game's quick save rotation is unavailable to vnflight, so a quick "
                u"save cannot be made safely. Nothing was saved. A save with a name still works: "
                u"<use save()> with a name.")
            check = "no_quick_save_rotation"
        refusal = _vnf_refusal(reason="save_backend_unverifiable", mutation_may_have_applied=False,
            backend_check=check, error=error)
    return refusal

def _vnf_quick_save_write(slot, name, slots, rotation, approved=None):
    """The game's Quick Save as one operation: pre-checks, rotation, write.

    Returns (failure or None, receipt fields). Every check that refuses
    before game code runs before the rotation, so a refused quick save
    never moves an older one. Once one has moved, a failed write is not
    "nothing ran". rotation is _vnf_quick_save_rotation(), worked out by
    the caller's guard: a slot-name callback that raises refuses there.
    The rotation fields come from _vnf_quick_save_rotate, which checks the
    files: a rotation that did not move every save as expected stops
    before the new save is written.
    """
    prefix, kept = rotation
    refusal = _vnf_quick_save_backend_refusal()
    if refusal is not None:
        return refusal, {}
    # The game's next Quick Save moves this save only when its slot is one
    # of the rotated names (not with a pre-8.5 slot-name callback).
    moves = kept > 1 and slot == prefix + u"1"
    fields = dict(quick_save=True, quick_save_slots=kept,
                  next_quick_slot=prefix + u"2" if moves else None)
    oldest = prefix + _vnf_text(kept)
    dropped = None
    if kept > 1 and oldest in slots:
        # The name of the save the oldest slot loads now, possibly a player's own.
        try:
            dropped = _vnf_unescape_save_name((_vnf_slot_metadata(oldest) or {}).get("_save_name"))
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            dropped = None
    try:
        moved = _vnf_quick_save_rotate(prefix, kept, approved)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        return _vnf_refusal(reason="quick_save_rotation_refused",
            mutation_may_have_applied=False, native_error=_vnf_text(error),
            error=u"The quick save was not written: the quick save slots could not be checked. Nothing was saved. Native error: {}".format(
                _vnf_text(error))), fields
    if moved["dropped"]:
        # Only when the file the oldest slot loaded is gone: a copy that
        # merely stopped being the one loaded is not named as deleted.
        fields.update(dropped_slot=oldest,
                      dropped_name=dropped if isinstance(dropped, basestring) else None)
    rotated = moved["moved"]
    opaque_rotation = kept > 1 and approved is not None and bool(approved["added"])
    if moved["native_error"] is not None and not rotated and moved["verified"] and not opaque_rotation:
        # No older quick save existed to move, so nothing changed.
        return _vnf_refusal(reason="quick_save_rotation_refused",
            mutation_may_have_applied=False, native_error=moved["native_error"],
            error=u"The quick save was not written: preparing the quick save slots failed. Nothing was saved. Native error: {}".format(
                moved["native_error"])), fields
    if moved["native_error"] is not None or not moved["verified"]:
        # Stop before the game's save code: some quick saves may have
        # moved, or (a rename that failed inside the engine) been deleted.
        failed = dict(fields)
        if moved["recovery_files"]:
            failed["recovery_files"] = moved["recovery_files"]
        if moved["missing"]:
            failed["missing_quick_slots"] = moved["missing"]
        if moved["available"]:
            failed["available_quick_saves"] = dict(moved["available"])
        if moved["unconfirmed"]:
            failed["unconfirmed_quick_saves"] = dict(moved["unconfirmed"])
        if moved["native_error"] is not None:
            failed["native_error"] = moved["native_error"]
            what = u"moving the older quick saves down one slot failed, so some of them may have moved."
        elif moved["locations"] > 1:
            what = u"{} of the {} save locations did not rotate as expected.".format(
                u"one" if moved["failed_locations"] == 1 else _vnf_text(moved["failed_locations"]),
                moved["locations"])
        else:
            what = u"the older quick saves did not all reach their new slots."
        for earlier, now in moved["available"]:
            what += (u" The save from {} is still available in {}.".format(earlier, now) if earlier != now
                     else u" The save in {} is still available there.".format(now))
        for earlier, now in moved["unconfirmed"]:
            what += (u" {} now loads a save from another save location, possibly an older one."
                     u" Recovery of the previous {} could not be confirmed.".format(now, earlier))
        if moved["missing"]:
            what += u" The save that was in {} is no longer in any quick slot.".format(
                u", ".join(moved["missing"]))
        return dict(failed, success=False, reason="quick_save_rotation_failed",
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            command_retired=True, pending=False, execution_pending=False, retry_safe=False,
            error=u"The quick save was not written: {} The game's save code did not run. Check saves before saving again.{}".format(
                what, u" Native error: " + moved["native_error"] if moved["native_error"] is not None else u"")), fields
    try:
        failure = _vnf_verified_save(slot, name, True, backend_checked=True, approved=approved)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        failure = dict(success=False, reason="save_write_unconfirmed",
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            command_retired=True, pending=False, execution_pending=False, retry_safe=False,
            native_error=_vnf_text(error),
            error=u"Native save failed; one or more locations may already contain this save or a temporary file. Inspect the slot and choose a new slot if needed; do not blindly repeat or overwrite. Native error: {}".format(_vnf_text(error)))
    if failure is None or (not rotated and not opaque_rotation):
        return failure, fields
    if not rotated:
        # Only game-managed copies could have moved. A write refusal
        # cannot establish that the preceding rotation did nothing.
        result = _VNF_NATIVE_DICT_TYPE(failure)
        result.update(success=False, reason="save_write_unconfirmed",
            write_failure_reason=failure.get("reason"),
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            command_retired=True, pending=False, execution_pending=False, retry_safe=False,
            error=u"The game may have rotated quick saves in its own location before the write failed. "
                  u"Check saves before saving again. " + (failure.get("error") or u""))
        return result, fields
    game_code = failure.get("mutation_may_have_applied") is True
    result = dict((key, failure[key]) for key in ("recovery_files", "unresolved_locations")
                  if key in failure)
    result.update(fields, success=False, reason="quick_save_rotated_unsaved",
        write_failure_reason=failure.get("reason"), quick_saves_rotated=True,
        outcome_unconfirmed=True, mutation_may_have_applied=True,
        command_retired=True, pending=False, execution_pending=False, retry_safe=False,
        error=u"The older quick saves were moved down one slot, but the new quick save was not written{}. Check saves before saving again. {}".format(
            u"; the game's own save code already ran and may have changed game state" if game_code else u"",
            failure.get("native_error") or failure.get("error", u"")))
    return result, fields

def _vnf_save_name_collision(slot, slots, location):
    """Ask the active filesystem which spellings denote the same save.

    NTFS, APFS and case-sensitive volumes have different Unicode rules.
    No probe writes or directory changes are needed to compare existing files.
    """
    # A store without native file locations is refused before writing.
    file_locations = _vnf_file_save_locations(location) or ()
    def filename(entry, name):
        try:
            return entry.filename(name)
        except UnicodeError:
            # R6/R7 FileLocation joins a Unicode directory to a filesystem-
            # encoded slot. A legacy non-ASCII filename then fails before
            # we can compare file identities. Decode both path components;
            # custom save locations retain their own filename contract.
            native = getattr(getattr(renpy, "savelocation", None), "FileLocation", None)
            if native is None or _vnf_bi_type(entry) is not native:
                raise
            decode = renpy.exports.fsdecode
            return _vnf_os.path.join(decode(entry.directory),
                decode(name) + decode(renpy.savegame_suffix))
    for existing in slots:
        if existing == slot:
            continue
        for entry in file_locations:
            first, second = filename(entry, slot), filename(entry, existing)
            if not _vnf_os.path.exists(first) or not _vnf_os.path.exists(second):
                continue
            samefile = getattr(_vnf_os.path, "samefile", None)
            if samefile is not None:
                same = samefile(first, second)
            else:
                # Python 2 on Windows lacks os.path.samefile. Compare the
                # volume/file index under read-only handles, not lower().
                import ctypes
                import msvcrt
                records = []
                for path in (first, second):
                    with _vnf_bi_open(path, "rb") as stream:
                        info = (ctypes.c_ulong * 13)()
                        if not ctypes.windll.kernel32.GetFileInformationByHandle(
                                ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno())), ctypes.byref(info)):
                            raise OSError("Save file identity unavailable")
                        records.append((info[7], info[11], info[12]))
                same = records[0] == records[1]
            if same:
                return _vnf_text(existing)
        if not file_locations:
            # An adapter-provided opaque store cannot prove distinct paths.
            try:
                import unicodedata
            except ImportError:
                unicodedata = None  # Early SDK6 omits this extension.
            def folded(value):
                value = _vnf_text(value)  # Python 2 stores may list byte names.
                if unicodedata is not None:
                    value = unicodedata.normalize("NFC", value)
                elif _vnf_bi_any(_vnf_bi_ord(char) > 127 for char in value):
                    raise ValueError("This opaque save store needs Unicode normalization support")
                return value.casefold() if hasattr(value, "casefold") else value.upper().lower()
            if folded(existing) == folded(slot):
                return _vnf_text(existing)  # Text for the refusal message.
    return None

def _vnf_save_path_fits(slot, location):
    """Budget the native Windows destinations, including SaveRecord's .new."""
    if _vnf_os.name != "nt":
        return True
    import os as _save_os
    import sys
    # A custom backend may use a different writer/path scheme; the save
    # refuses it as unverifiable before writing.
    for entry in _vnf_file_save_locations(location) or ():
        path = _save_os.path.abspath(entry.filename(slot))
        byte_length = len(path) + 4 if isinstance(path, bytes) else 0
        if not isinstance(path, _vnf_bi_type(u"")):
            decode = getattr(getattr(renpy, "exports", None), "fsdecode", None)
            path = decode(path) if callable(decode) else path.decode(sys.getfilesystemencoding() or "utf-8")
        if path.startswith(u"\\\\?\\"):
            continue  # Explicit extended paths do not use MAX_PATH.
        # MAX_PATH includes the terminating NUL. Count UTF-16 code units,
        # and the encoded path too when an older SDK uses byte filenames.
        stage = _save_os.path.join(_save_os.path.dirname(path), u".vxxxxxxxx.new")
        if _vnf_bi_max(len((path + u".new").encode("utf-16-le")) // 2,
               len(stage.encode("utf-16-le")) // 2, byte_length) >= 260:
            return False
    return True

def _vnf_validate_save_namespace(value):
    """Portable agent namespace; parity checked with credentials.py."""
    if (not isinstance(value, basestring) or not 0 < len(value) <= 128 or
            not _vnf_bi_all(_vnf_bi_ord(c) < 128 and (c.isalnum() or c in '_-') for c in value)):
        raise ValueError('Invalid save slot')
    value = value.lower()
    if (value in ('con', 'prn', 'aux', 'nul') or
            value in tuple(u'%s%d' % (prefix, i) for prefix in ('com', 'lpt') for i in range(1, 10))):
        raise ValueError('Save slot is a reserved device name')
    return value

def _vnf_apply_save_slot(slot_name):
    """Redirect config.savedir to a slot-specific subdirectory."""
    if not slot_name and _vnf_os_module.environ.get("VNFLIGHT_PRIVATE_SAVES") != "1":
        # Restore original if previously redirected.
        if _vnf_runtime._vnf_original_savedir is not None:
            renpy.config.savedir = _vnf_runtime._vnf_original_savedir
            _vnf_runtime._vnf_original_savedir = None
            _vnf_runtime.private_savedir = None
            _vnf_runtime.private_location = None
            _vnf_rebuild_save_location()
            _vnf_reload_persistent()
        return
    if not slot_name:
        # A copied project already has a unique --savedir. It still
        # needs the guarded store, without a second slot suffix.
        new_dir = _vnf_os_module.environ.get("RENPY_PATH_TO_SAVES")
        if not new_dir or not _vnf_os_module.path.isabs(new_dir):
            raise ValueError("Missing private save directory")
        if not isinstance(new_dir, _vnf_bi_type(u"")):
            new_dir = renpy.exports.fsdecode(new_dir)
    else:
        safe_name = _vnf_validate_save_namespace(slot_name)
        _base_dir = (_vnf_runtime._vnf_original_savedir
                     if _vnf_runtime._vnf_original_savedir is not None else renpy.config.savedir)
        if not isinstance(_base_dir, _vnf_bi_type(u"")):
            _base_dir = renpy.exports.fsdecode(_base_dir)
        new_dir = _vnf_os_module.path.join(_base_dir, "vnflight", safe_name)
        _parent = _vnf_os_module.path.dirname(new_dir)
        if _vnf_os_module.path.isdir(_parent):
            for _existing_name in _vnf_os_module.listdir(_parent):
                if (_existing_name.lower() == safe_name and _existing_name != safe_name):
                    raise ValueError(u"Save namespace spelling collides with existing namespace '{}' .".format(_existing_name))
    # No exist_ok: Py2 (Ren'Py 6/7) doesn't have it.
    if not _vnf_os_module.path.isdir(new_dir):
        _vnf_os_module.makedirs(new_dir)
    if _vnf_runtime._vnf_original_savedir is None:
        _vnf_runtime._vnf_original_savedir = renpy.config.savedir
    changed = renpy.config.savedir != new_dir
    renpy.config.savedir = new_dir
    # The one save folder an isolated launch keeps (_vnf_private_location).
    _vnf_runtime.private_savedir = new_dir
    # Ren'Py 7 creates FileLocation before init; changing savedir alone
    # leaves saves pointing at the player's directory. Runtime changes
    # on every engine also need the location and metadata rebuilt.
    _vnf_rebuild_save_location()
    if changed:
        _vnf_reload_persistent()
    _vnf_log("Save slot: '%s' -> %s" % (slot_name, new_dir))

def _vnf_reload_persistent():
    # Desktop startup loaded and merged the player's persistent before
    # init code. Changing only FileLocation leaves those fields in memory.
    preference_claims = None
    if "_vnf_pref_suspend" in globals():
        preference_claims = _vnf_pref_suspend()
    try:
        persistent = renpy.game.persistent
        # Engine containers created by early Python init are not AST defaults.
        # Retain their types, never the player's progress or preference values.
        declarations = list(_vnf_persistent_default_nodes())
        declarations.extend(getattr(getattr(renpy, "ast", None), "default_statements", ()))
        declared_names = set(node.varname for node in declarations
                             if getattr(node, "store", None) == "store.persistent")
        containers = [(name, _vnf_bi_type(value)) for name, value in persistent.__dict__.items()
                      if name.startswith("_") and name not in declared_names
                      # R6 store set derives from sets.Set, not native set.
                      and isinstance(value, (_VNF_NATIVE_DICT_TYPE, _VNF_NATIVE_SET_TYPE, set))]
        module = renpy.persistent
        module.backup.clear()
        module.persistent_mtime = 0
        loaded = module.init()
        # Keep init-bound objects stable. Rebinding store aliases at runtime
        # makes them rollback/save roots and clean_stores restores old aliases.
        persistent = renpy.game.persistent
        preferences = renpy.game.preferences
        preferences.__dict__.clear()
        preferences.__dict__.update(loaded._preferences.__dict__)
        loaded._preferences = preferences
        persistent.__dict__.clear()
        persistent.__dict__.update(loaded.__dict__)
        # These engine defaults run in ordinary Python at init -1500, before
        # the shim. They are not AST Default declarations. A fresh namespace
        # needs its own values for native Save/Load screen actions.
        for name, container_type in containers:
            if getattr(persistent, name, None) is None:
                setattr(persistent, name, container_type())
        for name, value in (("_file_folder", 0), ("_file_page", "1"),
                            ("_file_page_name", _VNF_NATIVE_DICT_TYPE())):
            if getattr(persistent, name, None) is None:
                setattr(persistent, name, value)
        module.update()
        # At startup the engine has not evaluated most game defines/defaults
        # yet; it executes those in their native init order. Defaults that
        # already ran (priority below the shim's) targeted the player's object
        # and Ren'Py 7 does not repeat them, so reapply just those.
        if renpy.game.context().init_phase:
            _vnf_reapply_early_persistent_defaults(persistent, -990)
            return
        # Persistent defaults ran earlier during init against the player's
        # object. Reapply only their declarations to the newly loaded object;
        # copying its old fields would leak progress across namespaces.
        ast_module = getattr(renpy, "ast", None)
        default_type = getattr(ast_module, "Default", None)
        script = getattr(renpy.game, "script", None)
        if default_type is not None and script is not None:
            declarations = list(_vnf_persistent_default_nodes())
            # R8 retains repeatable special-namespace defaults here even
            # when its optimized init tree no longer exposes them directly.
            declarations.extend(getattr(ast_module, "default_statements", ()))
            for node in declarations:
                if isinstance(node, default_type) and node.store == "store.persistent":
                    if getattr(persistent, node.varname, None) is None:
                        try:
                            value = renpy.python.py_eval_bytecode(node.code.bytecode)
                        except Exception as exc:
                            _vnf_log(u"Persistent default {0} skipped: {1}".format(
                                node.varname, _vnf_text(exc)))
                            continue
                        setattr(persistent, node.varname, value)
    finally:
        if preference_claims is not None:
            _vnf_pref_resume(preference_claims)

def _vnf_persistent_default_nodes(before=None):
    # R7 Init.get_init exposes the block's first node. The remaining
    # statements are its .next chain, ending at None. R8 exposes Init
    # nodes instead and reapplies special namespace defaults itself.
    ast_module = getattr(renpy, "ast", None)
    default_type = getattr(ast_module, "Default", None)
    init_type = getattr(ast_module, "Init", None)
    script = getattr(renpy.game, "script", None)
    if default_type is None or script is None:
        return
    seen = set()
    for priority, node in list(getattr(script, "initcode", ()) or ()):
        if before is not None and priority >= before:
            continue
        if init_type is not None and isinstance(node, init_type):
            block = getattr(node, "block", ())
            node = block[0] if block else None
        while node is not None and _vnf_bi_id(node) not in seen:
            seen.add(_vnf_bi_id(node))
            if isinstance(node, default_type) and node.store == "store.persistent":
                yield node
            node = getattr(node, "next", None)

def _vnf_reapply_early_persistent_defaults(persistent, before):
    """Restore prior Default declarations without running future init code."""
    for node in _vnf_persistent_default_nodes(before):
        if getattr(persistent, node.varname, None) is not None:
            continue
        try:
            setattr(persistent, node.varname,
                    renpy.python.py_eval_bytecode(node.code.bytecode))
        except Exception as exc:
            _vnf_log(u"Persistent default {0} skipped: {1}".format(
                node.varname, _vnf_text(exc)))

def _vnf_apply_initial_save_slot():
    if not vnf_player.enabled or (not vnf_player.save_slot and
            _vnf_os_module.environ.get("VNFLIGHT_PRIVATE_SAVES") != "1"):
        return
    try:
        _vnf_apply_save_slot(vnf_player.save_slot)
    except (ValueError, OSError) as exc:
        # savedir is selected by the engine, so the launcher cannot
        # reliably preflight it. Report through its existing handshake
        # and exit before registration or any player-save fallback.
        reason = "Save isolation failed: " + _vnf_text(exc)
        _vnf_record_launch_registration(
            getattr(vnf_player, "_launch_file", None), "failed", reason=reason)
        _vnf_log(reason)
        renpy.quit()

_vnf_apply_initial_save_slot()

def _vnf_cmd_set_save_slot(cmd_name, cmd_args):
    """Bridge command: set_save_slot — change save directory at runtime."""
    slot_name = ((cmd_args or {}).get("slot", "")
                 if _vnf_is_mapping(cmd_args) else _vnf_text(cmd_args or ""))
    slot_name = _vnf_validate_save_namespace(slot_name)
    _vnf_apply_save_slot(slot_name)
    vnf_player.save_slot = slot_name
    return {"success": True, "save_slot": slot_name,
            "savedir": renpy.config.savedir}


def _vnf_cmd_dump_tree(cmd_name, cmd_args):
    """Bridge command: dump_tree — print widget tree structure for a screen.

    Usage: command("dump_tree <screen_tag>")
    Prints indented tree with class names, depths, and text/button info
    to help pick the right section_depth value.
    """
    try:
        tag = cmd_args.get("screen", "")
    except AttributeError:
        tag = _vnf_text(cmd_args or "")
    if not tag:
        return _vnf_refusal(reason="invalid_arguments", error="Usage: dump_tree {screen: tag}")
    scr = renpy.get_screen(tag)
    if scr is None:
        return _vnf_refusal(reason="operation_unavailable", error=u"Screen '{}' not showing".format(tag))
    if _vnf_masked_form((scr,)):
        return _vnf_refusal(reason="operation_unavailable", error="Cannot inspect a masked form.")
    lines = []
    def _walk(d, depth=0):
        if d is None or depth > 20:
            return
        cn = d.__class__.__name__
        indent = "  " * depth
        extra = ""
        if "Text" in cn and getattr(d, "mask", None) is None:
            try:
                txt = "".join(_vnf_text(t) for t in getattr(d, "text", []))
                txt = _vnf_plain_text(txt, allow=set()).strip()
                if txt:
                    extra = u'  text={!r}'.format(txt[:60])
            except Exception:
                pass
        elif "Button" in cn or "Hotspot" in cn:
            _act = getattr(d, "action", None)
            if _act:
                _acts = _act if _vnf_is_sequence(_act) else [_act]
                extra = u"  actions=[{}]".format(
                    ", ".join(a.__class__.__name__ for a in _acts))
        children = _vnf_displayable_children(d)
        n_children = len(children)
        lines.append(u"{}{}: {}  children={}{}".format(
            indent, depth, cn, n_children, extra))
        if "Button" not in cn and "Hotspot" not in cn:
            for c in children:
                _walk(c, depth + 1)
    _walk(scr)
    tree_text = "\n".join(lines)
    _vnf_log(u"dump_tree {}:\n{}".format(tag, tree_text))
    return {"success": True, "screen": tag, "tree": tree_text}


# Debug-only: raise a deliberate exception inside the game's own
# interaction so the real exception screen appears, for testing the
# anomaly path end to end (shim -> bridge latch -> agent render ->
# Ignore/Rollback -> latch resolves on the next story line).  Queued as
# a native action: the screen timer runs it through renpy.run() with
# only control-flow exceptions caught, exactly like a crashing button.
# Its debug-only capability permits execution only when the game directory
# carries the local marker file.
_VNF_DEBUG_MARKER = "vnflight_debug.enabled"

def _vnf_cmd_debug_crash(cmd_name, cmd_args):
    pass
    _message = "vnflight debug_crash: deliberate exception for anomaly-path testing"
    try:
        _message = (cmd_args or {}).get("message", _message) or _message
    except Exception:
        pass
    def _vnf_debug_raise():
        raise RuntimeError(_message)
    _vnf_runtime._vnf_native_action_queue = _vnf_debug_raise
    try:
        renpy.restart_interaction()
    except Exception:
        pass
    return {"success": True, "message": "deliberate exception queued: " + _message}

try:
    _vnf_debug_enabled = _vnf_os_module.path.exists(
        _vnf_os_module.path.join(renpy.config.gamedir, _VNF_DEBUG_MARKER))
except Exception:
    _vnf_debug_enabled = False
if _vnf_debug_enabled:
    _vnf_log(u"debug commands enabled ({} present)".format(_VNF_DEBUG_MARKER))

# Registration is available at -989; the actual defaults snapshot belongs
# after adapter init, before any remote profile can be applied.
_vnf_config_defaults = _VNF_NATIVE_DICT_TYPE()
_vnf_client = VNFBridgeClient(vnf_player)
_vnf_sys_mod._vnf_live_client = _vnf_client


