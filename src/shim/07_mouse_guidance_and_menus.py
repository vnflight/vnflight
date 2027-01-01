# -*- coding: utf-8 -*-
# --- User mouse activity tracker ---
# Detects whether the user is actively moving the mouse by
# comparing the current cursor position against the last
# shim-parked position.  Shim moves are teleports via
# set_mouse_pos; user moves are gradual MOUSEMOTION events
# that drift from the parked position.
class _VNFMouseTracker(_VNF_NATIVE_OBJECT_TYPE):
    DRIFT_THRESHOLD = 15  # pixels — ignore sub-pixel jitter

    def __init__(self):
        self.park_x = 0
        self.park_y = 0
        self.known = False

    def parked(self, x, y):
        """Record a shim-initiated cursor park (virtual coordinates)."""
        self.park_x = int(x)
        self.park_y = int(y)
        self.known = True

    @staticmethod
    def pointer():
        """The pointer in virtual coordinates, the space set_mouse_pos uses.

        Raw pygame positions are window pixels; in a scaled window
        (fullscreen, Steam Deck) a parked pointer would read as drifted.
        """
        draw = getattr(getattr(renpy, "display", None), "draw", None)
        return draw.get_mouse_pos() if draw is not None else None

    def sync(self):
        """Reset the drift baseline without moving the host pointer."""
        try:
            position = self.pointer()
            if position is not None:
                self.parked(*position)
        except Exception:
            pass

    def is_user_active(self):
        """True if the cursor has drifted from the park position."""
        if not vnf_player.move_host_pointer:
            return False
        try:
            recovering = (
                _vnf_exception.exception_flag
                or bool(getattr(renpy.game, "after_rollback", False))
            )
        except Exception:
            recovering = False
        if recovering:
            self.sync()
            return False
        if not self.known:
            # No park yet: the first observation is the baseline, not drift.
            self.sync()
            return False
        try:
            position = self.pointer()
            if position is None:
                return False
            mx, my = position
            dx = _vnf_bi_abs(mx - self.park_x)
            dy = _vnf_bi_abs(my - self.park_y)
            return (dx > self.DRIFT_THRESHOLD
                    or dy > self.DRIFT_THRESHOLD)
        except Exception:
            return False

_vnf_mouse = _VNFMouseTracker()

# Wrap set_mouse_pos so all shim cursor moves are recorded, and force
# a tiny NONZERO duration. Ren'Py's set_mouse_pos defaults duration=0,
# which builds a MouseMove whose perform() does
# `done = elapsed / self.duration`. That divides only when
# `elapsed < duration`, which with duration 0 needs a momentarily
# negative elapsed (clock skew / non-monotonic timer) — rare, but the
# shim parks the cursor thousands of times in a long run, so the race
# eventually hits and ZeroDivisionError crashes the game at the next
# interact (observed at Roadwarden's Old Bridge menu after ~8h). A
# sub-millisecond duration is an imperceptible teleport and makes the
# division by zero impossible.
_vnf_orig_set_mouse_pos = _vnf_save_original("set_mouse_pos", renpy.exports, "set_mouse_pos")
def _vnf_set_mouse_pos(x, y, *args, **kwargs):
    _vnf_mouse.parked(x, y)
    if not args and "duration" not in kwargs:
        kwargs["duration"] = 0.001
    return _vnf_orig_set_mouse_pos(x, y, *args, **kwargs)
_vnf_set_mouse_pos = _VNFPublicCallable(
    _vnf_set_mouse_pos, "renpy.exports.set_mouse_pos", _vnf_orig_set_mouse_pos)
if not _vnf_is_renpy6:
    renpy.exports.set_mouse_pos = _vnf_set_mouse_pos

def _vnf_move_mouse(x, y, *args, **kwargs):
    """Apply a vnflight-owned visual cursor move when presentation allows."""
    if not vnf_player.move_host_pointer:
        return None
    if _vnf_is_renpy6:
        _vnf_mouse.parked(x, y)
        if vnf_player.enabled and not args and "duration" not in kwargs:
            kwargs["duration"] = 0.001
        return _vnf_orig_set_mouse_pos(x, y, *args, **kwargs)
    return _vnf_set_mouse_pos(x, y, *args, **kwargs)

# Version of the supported Python API consumed by paired adapters.
_vnf_shim_api = 1

def _vnf_require_shim_api(required, adapter_name):
    """Let an adapter skip initialization without breaking the game."""
    valid = _vnf_bi_type(required) is _vnf_bi_type(0) and required >= 0
    enabled = bool(getattr(globals().get("vnf_player"), "enabled", False))
    if valid and required <= _vnf_shim_api and enabled:
        return True
    reason = ("invalid_requirement" if not valid else
              "shim_api_mismatch" if required > _vnf_shim_api else "shim_disabled")
    name = _vnf_text(adapter_name)[:200]
    requirement = required if valid else None
    row = _VNF_NATIVE_DICT_TYPE(adapter=name, required=requirement, available=_vnf_shim_api, reason=reason)
    failures = getattr(_vnf_runtime, "adapter_api_failures", None)
    if failures is None:
        failures = _VNF_NATIVE_DICT_TYPE()
        _vnf_runtime.adapter_api_failures = failures
    key = (name, requirement, reason)
    if key not in failures and len(failures) < 64:
        failures[key] = row
        _vnf_log(u"Adapter '{}' disabled: {} (requires shim API {}, available {}).".format(
            name, reason, requirement, _vnf_shim_api))
        # Disabled operation keeps inspect evidence only; it does not
        # create an anomaly file in a player's installation.
        if reason != "shim_disabled":
            try:
                _vnf_dump_log_ring("adapter_api_requirement")
            except Exception:
                pass
    return False

# The CLI commands and leading verbs that differ from their MCP wording.
# They mirror format_primitives._CLI_COMMAND_NAMES and
# format_primitives._CLI_VERBS; tests compare this wording with
# format.tool_ref so the two cannot drift.
_VNF_CLI_COMMAND_NAMES = {"input_text": "input", "recover_transport": "recover"}
_VNF_CLI_VERBS = {"Read": "Run", "read": "run", "Check": "Run", "check": "run"}

class _VNFGuidance(_vnf_bi_type(u"")):
    """MCP-worded guidance that carries its CLI wording as ``cli``."""

def _vnf_guidance(template, *args):
    """Word guidance that names host tools for both interfaces.

    The game process cannot know who reads it. ``<use act()>`` names a
    tool after its leading word and ``<rewind()>`` names it bare: MCP
    reads the call as written, the CLI its command as format.tool_ref
    words it ("use the CLI `act` command", "`rewind`"). Arguments are
    filled in afterwards, so game text is never reworded. A receipt
    sends the CLI wording beside its field (``error_cli``).
    """
    import re
    def cli(match):
        verb, name = match.group(2), match.group(3)
        command = u"`" + _VNF_CLI_COMMAND_NAMES.get(name, name) + u"`"
        if not verb:
            return command
        return _VNF_CLI_VERBS.get(verb, verb) + u" the CLI " + command + u" command"
    pattern = u"<((?:(\\w+) )?(\\w+)\\(\\))>"
    if _vnf_bi_type(template) is _vnf_bi_type(b""):
        template = _vnf_text(template)
    args = tuple(_vnf_text(arg) if _vnf_bi_type(arg) is _vnf_bi_type(b"") else arg for arg in args)
    text = _VNFGuidance(re.sub(pattern, lambda match: match.group(1), template).format(*args))
    text.cli = re.sub(pattern, cli, template).format(*args)
    return text

def _vnf_receipt(command, _owner=None, **fields):
    """Build the wire envelope without inventing optional fields or identity.

    Synchronous producers may omit nonce for the dispatcher to bind later.
    Deferred producers pass their captured owner, never the current command.
    Explicit None is preserved only when no owner supplies that identity.
    """
    error = fields.get("error")
    if getattr(error, "cli", None) is not None:
        # Plain text on the wire; the host keeps its reader's wording.
        fields["error"], fields["error_cli"] = _vnf_bi_type(u"")(error), error.cli
    if _owner is not None:
        for key in ("nonce", "instance_id", "reset_generation"):
            value = _owner.get(key)
            if value is None:
                continue
            if key in fields and fields[key] != value:
                raise ValueError("Receipt identity disagrees with its owner: " + key)
            fields[key] = value
    if fields.get("reason") in ("binding_changed", "binding_unproven"):
        fields.setdefault("binding_counts", _VNF_NATIVE_DICT_TYPE(_vnf_runtime.action_binding_counts))
    request = globals().get("_vnf_request")
    if (command == "act" and request is not None and fields.get("nonce")
            and fields.get("nonce") == getattr(request, "binding_nonce", None)
            and getattr(request, "binding_validation", None) is not None):
        fields.setdefault("binding_validation", request.binding_validation)
        fields.setdefault("binding_counts", _VNF_NATIVE_DICT_TYPE(_vnf_runtime.action_binding_counts))
    _note = globals().get("_vnf_diag_note_receipt")
    if _note is not None:
        try:
            _note(command, fields)
        except Exception:
            pass
    return dict(fields, type="command_result", command=command)

def _vnf_refusal(reason, error, **fields):
    """The one pre-execution refusal: nothing ran.

    Every refusal names its reason as a literal at the call site, so the
    host's reason table can be checked against it, and says that no game
    action executed, so the host reports a refusal rather than a failure.
    """
    return dict(fields, success=False, reason=reason, error=error,
                execution_applied=False)

# The dispatcher records the command it is running. A handler that
# leaves its receipt to a later publisher (native queue, back, a resync
# read) declares that here instead of the dispatcher guessing from the
# side registries, so a deferred result is never replaced by a no-result
# failure that the bridge would keep as the nonce's first terminal receipt.
_vnf_runtime.command_dispatch = None

def _vnf_owe_command_result(nonce):
    """Declare that this dispatch's receipt will be published later."""
    dispatch = getattr(_vnf_runtime, "command_dispatch", None)
    if dispatch is not None and dispatch["nonce"] == nonce:
        dispatch["owed"] = True

def _vnf_command_phase(phase):
    """Mark where the running handler is: "checking" or "executing".

    A handler that starts with "checking" gets the dispatcher's rule for
    an exception it raises: before "executing" nothing ran, so it is a
    precheck_failed refusal; after it the command may have applied.
    Queueing a native action is execution: the queued action runs later.
    """
    dispatch = getattr(_vnf_runtime, "command_dispatch", None)
    if dispatch is not None:
        dispatch["phase"] = phase

def _vnf_publish_command_result(nonce, event, deliver=None, retried=False):
    """The one receipt path: bind the nonce, update the replay cache, deliver.

    Handlers, periodic ticks and workers all publish here, so a nonce the
    bridge delivers again replays its receipt instead of executing twice.
    ``deliver`` replaces the ordered push. A ``retried`` publisher (back
    keeps its outbox item) caches only once the outbox accepted it.
    """
    if nonce is not None and event.get("nonce") is None:
        event["nonce"] = nonce
    if not retried:
        _vnf_remember_command_result(event.get("nonce"), event)
    if deliver is None:
        deliver = _vnf_client.push_event_sync
    item = deliver(event)
    if retried and item is not None:
        if _vnf_is_mapping(item) and _vnf_is_mapping(item.get("data")):
            # Replay the accepted wire payload (including encoding refusals),
            # never the caller's mutable draft or the item's source stamp.
            with _vnf_runtime.command_result_lock:
                accepted = dict((k, v) for k, v in item["data"].items()
                                if not _vnf_text(k).startswith("_"))
                _vnf_remember_command_result(event.get("nonce"), accepted)
        else:
            _vnf_remember_command_result(event.get("nonce"), event)
    return item

_vnf_runtime._vnf_native_action_queue = None
_vnf_runtime.native_command_pending = None

def _vnf_finish_native_command(success, error=None, **fields):
    pending = _vnf_runtime.native_command_pending
    if pending is None:
        return
    _vnf_runtime.native_command_pending = None
    if pending.get("kind") == "located_click":
        fields.setdefault("label", pending["label"])
        fields.setdefault("screen", pending["screen"])
        fields.setdefault("execution_pending", False)
        fields.setdefault("click_executed", False)
        fields.setdefault("execution_applied", fields["click_executed"])
        fields.setdefault("retry_safe", False)
        if not success:
            fields.setdefault("reason", "native_click_not_completed")
    completion = pending.get("adapter_completion")
    if completion is not None:
        completion._finish_step(pending, success, error, fields)
        return
    boundary = True
    if pending.get("kind") == "skip":
        observed = renpy.config.skipping is not None
        expected = pending.get("skip_target", observed)
        if success and observed != expected:
            # Skip from a game menu jumps to an engine label that applies
            # the mode after this control-flow receipt. Do not report off.
            fields["skipping_pending"] = True
            fields["skipping_observed"] = observed
        else:
            fields["skipping"] = observed
        boundary = success and expected
    event = _vnf_receipt(command=pending["name"], _owner=pending,
        nonce=pending["nonce"], success=success, error=error,
        causal_boundary=boundary, **fields)
    _vnf_publish_command_result(pending["nonce"], event)

def _vnf_cancel_unexecuted_native_actions(reason):
    """Retire queued work, never the action already causing the transition."""
    _vnf_runtime._vnf_native_action_queue = None
    # An executed click still waiting for its frame settles as unconfirmed.
    _vnf_abandon_click_render("timeline_superseded")
    _old_hover = getattr(_vnf_runtime, "target_hover_claim", None)
    if _old_hover is not None:
        _old_hover["released"] = True
    _vnf_runtime.target_hover_claim = None
    for suspended in getattr(_vnf_runtime, "suspended_target_hovers", ()):
        suspended["released"] = True
    _vnf_runtime.suspended_target_hovers = _VNF_NATIVE_LIST_TYPE()
    for entry in getattr(_vnf_runtime, "_vnf_native_menu_entries", ()):
        suspended = entry.pop("parent_hover", None)
        if suspended is not None:
            suspended["released"] = True
    click = _vnf_runtime._vnf_pending_click
    _vnf_runtime._vnf_pending_click = None
    _vnf_runtime._vnf_pending_click_action = None
    if click is not None:
        stage = click.get("_target_activation")
        if stage is not None:
            stage["released"] = True  # The timeline is being replaced.
    hovered = bool(((click or {}).get("_target_activation") or {}).get("hover_owned"))
    if click is not None and click.get("nonce"):
        error = "Queued action was cancelled by " + reason + "."
        if hovered:
            # Its hover ran the target's hover actions: not a clean refusal.
            event = _vnf_receipt(command="act", nonce=click["nonce"], success=False,
                execution_pending=False, reason="timeline_superseded", error=error,
                target_hovered=True, click_executed=False, execution_applied=True,
                mutation_may_have_applied=True,
                retry_safe=False)
        else:
            event = _vnf_receipt(command="act", nonce=click["nonce"], execution_pending=False,
                **_vnf_refusal(reason="timeline_superseded", error=error))
        if hovered and stage.get("external_urls"):
            event.update(_vnf_observed_external_result(stage["external_urls"], error=error,
                masked=_vnf_click_masked(click, stage)))
        _vnf_publish_command_result(click["nonce"], event, _vnf_client.push_event)
    pending = _vnf_runtime.native_command_pending
    if pending is not None and pending.get("phase") != "executing":
        error = "Queued command was cancelled by " + reason + "."
        if (pending.get("adapter_completion") is not None
                or (hovered and pending.get("kind") == "located_click")):
            observed = (_vnf_observed_external_result(stage["external_urls"], error=error,
                        masked=_vnf_click_masked(click, stage))
                        if hovered and stage.get("external_urls") else {})
            if hovered and pending.get("adapter_completion") is None:
                observed["mutation_may_have_applied"] = True
            _vnf_finish_native_command(False, observed.pop("error", error), reason="timeline_superseded",
                                       target_hovered=hovered, execution_applied=hovered, **observed)
        else:
            # Queued rewind, replay, advance, skip or click: nothing ran.
            _vnf_finish_native_command(**_vnf_refusal(reason="timeline_superseded", error=error))
    back = _vnf_runtime._vnf_back_pending
    if back is not None and back.get("phase") == "queued":
        _vnf_publish_back_result(False, "Queued back was cancelled by " + reason + ".",
                                 reason="timeline_superseded")

def _vnf_native_pending(*kinds):
    if (getattr(_vnf_runtime, "drag_operation", None) is not None
            or getattr(_vnf_runtime, "drag_render_pending", None) is not None
            or getattr(globals().get("_vnf_client"), "_disabled_drag_terminal", None) is not None):
        return True
    pending = dict(
        observation=getattr(_vnf_runtime, "_vnf_button_observation_target", None),
        queued=_vnf_runtime._vnf_native_action_queue,
        command=_vnf_runtime.native_command_pending,
        click=_vnf_runtime._vnf_pending_click,
        back=_vnf_runtime._vnf_back_pending)
    return _vnf_bi_any(pending[k] is not None for k in (kinds or pending))

def _vnf_cancel_button_observation(reason):
    target = getattr(_vnf_runtime, "_vnf_button_observation_target", None)
    _vnf_runtime._vnf_button_observation_target = None
    _vnf_runtime._vnf_button_observation_start = None
    _vnf_runtime._vnf_button_observation_focus_applied = False
    if target is not None:
        _vnf_unblock_mouse()
        nonce = target[5] if len(target) > 5 else None
        # The nonce lets the receipt carry the act's binding_validation.
        # Only a passive outline was shown: nothing ran.
        _vnf_publish_command_result(nonce,
            _vnf_receipt(command="act", nonce=nonce, execution_pending=False,
                **_vnf_refusal(reason="button_observation_cancelled",
                    error="Delayed button action cancelled by " + reason + ".")),
            _vnf_client.push_event)

def _vnf_rewind_without_force():
    # SDK 6.99.12's Rollback() forces menu rollback. Check the game's
    # current permissions at execution, as modern Rollback(force=False) does.
    return renpy.rollback(force=False)

def _vnf_queue_native_command(name, args, action, kind=None):
    if _vnf_native_pending():
        return _vnf_refusal(reason="action_in_flight",
            error="A native action is still pending; wait for its result.")
    pending = _VNF_NATIVE_DICT_TYPE(
        name=name, nonce=args.get("nonce"), action=action, kind=kind)
    if kind == "advance":
        say = _vnf_presented_say()
        pause = _vnf_current_pause() if say is None else None
        wait_scope = getattr(_vnf_runtime, "native_dismiss_scope", None)
        if say is None and pause is None and wait_scope is None:
            return _vnf_refusal(reason="nothing_to_advance",
                error="No native interaction owns this advance.")
        pending.update(advance_context=renpy.game.context(),
            advance_timeline=_vnf_runtime.timeline_serial,
            pause_owner=pause, wait_scope=wait_scope)
        if say is not None:
            pending.update(say_owner=say, say_shown_serial=say.get("shown_serial"))
    elif kind in ("rollback", "rollforward", "skip"):
        # Execution refuses another context or timeline (load, rollback,
        # restart). Unlike advance, a later say or menu in the same
        # context still passes, so the command re-checks its own state.
        pending.update(admitted_context=renpy.game.context(),
                       admitted_timeline=_vnf_runtime.timeline_serial)
        if kind == "skip":
            # The direction the agent asked for: start, or stop the skipping
            # it saw. The engine may stop skipping (a menu) before execution.
            pending["skip_target"] = (bool(getattr(renpy.context(), "_menu", False))
                                      or not bool(renpy.config.skipping))
    _vnf_command_phase("executing")
    _vnf_runtime.native_command_pending = pending
    _vnf_runtime._vnf_native_action_queue = action
    _vnf_owe_command_result(pending["nonce"])  # _vnf_finish_native_command publishes.
_vnf_runtime._vnf_back_pending = None
_vnf_runtime._vnf_request_snapshots = _VNF_NATIVE_DICT_TYPE()

def _vnf_capture_begin(owner):
    owner["capture"] = _VNF_NATIVE_DICT_TYPE(
        screen_content=dict(type="screen_content", texts=[], buttons=[], screens=[],
                            main_menu=bool(getattr(renpy.store, "main_menu", False))),
        game_state=None, full_screen=False)
    return True

def _vnf_capture_record(owner, event, texts=None):
    snapshot = owner.get("capture") if owner is not None else None
    if snapshot is None:
        return False
    kind = event.get("type")
    if texts is not None:
        # Full surface is independent of delta delivery and scrape preferences.
        snapshot["screen_content"] = dict(event, texts=list(texts))
        snapshot["full_screen"] = True
    elif kind in ("screen_content", "game_state"):
        if kind != "screen_content" or not snapshot["full_screen"]:
            snapshot[kind] = dict(event)
    return True

def _vnf_capture_invalidate(owner):
    if owner is not None:
        owner["capture"] = None

def _vnf_capture_finish(owner, readiness, publish):
    snapshot = owner.get("capture") if owner is not None else None
    if snapshot is None or snapshot["game_state"] is None:
        return
    # Consume this complete frame once, including a not-yet-ready frame.
    # The next rendered frame starts a fresh attempt. Receipt retention and
    # outbox acceptance remain the publisher's responsibility.
    _vnf_capture_invalidate(owner)
    ready = readiness(owner, snapshot)
    if ready is not None:
        publish(owner, snapshot, ready)

def _vnf_publish_back_result(success, error=None, snapshot=None, ready=None, reason="back_not_completed"):
    state = _vnf_runtime._vnf_back_pending
    if state is None:
        return
    event = state.get("final_event")
    if event is None:
        event = _vnf_receipt(command="back", _owner=state,
                     success=success, causal_boundary=True,
                     instance_id=state["instance_id"], reset_generation=state["reset_generation"])
        if success:
            event.update(presentation_ready=True, screen_content=snapshot["screen_content"],
                         game_state=snapshot["game_state"], pending_request=ready["pending_request"],
                         context=ready["context"])
        else:
            event.update(error=error or "Back was cancelled before presentation became ready.",
                         reason=reason, execution_applied=state.get("phase") == "executed")
            if state.get("phase") == "executing":
                # Hide/Return may already have run when the action raised
                # or the deadline fired mid-execution.
                event.pop("execution_applied", None)
                event.update(outcome_unconfirmed=True, retry_safe=False)
        state["final_event"] = event
    if not success and _vnf_runtime._vnf_native_action_queue is state["action"]:
        _vnf_runtime._vnf_native_action_queue = None
    # The outbox may refuse the item; the watchdog republishes the same
    # final event until it is accepted.
    item = _vnf_publish_command_result(state["nonce"], event,
        lambda event: _vnf_client.push_event(event, return_item=True),
        retried=True)
    if item is not None:
        _vnf_runtime._vnf_back_pending = None

def _vnf_back_target_screen(target, layer):
    """The back target on the layer it was found on."""
    if not target:
        return None
    if layer is None:
        return renpy.exports.get_screen(target)
    return renpy.exports.get_screen(target, layer=layer)

def _vnf_queue_back_action(action, cmd_args, target=None, generic_menu=False, layer=None):
    nonce = (cmd_args or {}).get("nonce")
    if not nonce:
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="nonce_required", error="Back requires an idempotency nonce.")))
        return
    pending = _vnf_runtime._vnf_back_pending
    if pending is not None:
        if pending["nonce"] != nonce:
            _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
                reason="action_in_flight", error="Another back command is still pending.")))
        else:
            _vnf_owe_command_result(nonce)  # The pending back publishes.
        return
    if _vnf_native_pending():
        _vnf_client.push_event(_vnf_receipt(command="back", nonce=nonce, **_vnf_refusal(
            reason="action_in_flight", error="A native action is still pending; wait for its result.")))
        return
    pending = _VNF_NATIVE_DICT_TYPE(
        nonce=nonce, instance_id=cmd_args.get("instance_id"),
        reset_generation=cmd_args.get("reset_generation"), action=action,
        target=target, layer=layer, generic_menu=generic_menu, context=renpy.game.context(),
        timeline=_vnf_runtime.timeline_serial,
        owner=_vnf_interaction_owner(),
        target_owner=_vnf_back_target_screen(target, layer),
        focus=getattr(renpy.display.focus, "focus_list", None),
        deadline=_vnf_clock() + 30.0, phase="queued")
    _vnf_command_phase("executing")
    _vnf_runtime._vnf_back_pending = pending
    _vnf_runtime._vnf_native_action_queue = action
    _vnf_owe_command_result(nonce)  # _vnf_publish_back_result publishes.

def _vnf_back_watchdog():
    state = _vnf_runtime._vnf_back_pending
    if state is None:
        return
    if state.get("final_event") is not None:
        _vnf_publish_back_result(False)
    elif (state["phase"] == "queued"
          and _vnf_runtime._vnf_native_action_queue is not state["action"]):
        _vnf_publish_back_result(False, "Queued back action was replaced before execution.",
                                 reason="replaced_before_execution")
    elif _vnf_clock() >= state["deadline"]:
        _vnf_publish_back_result(False, "Back did not reach a coherent successor frame before its deadline.")

_register_periodic(_vnf_back_watchdog, 0.2)

def _vnf_begin_back_capture():
    state = _vnf_runtime._vnf_back_pending
    if state is None or state["phase"] != "executed" or state.get("final_event") is not None:
        return False
    if getattr(renpy.display.focus, "focus_list", None) is state["focus"]:
        return False
    if _vnf_back_target_screen(state["target"], state["layer"]) is not None:
        return False
    if (state["generic_menu"] and renpy.game.context() is state["context"]
            and _vnf_is_generic_game_menu_showing(allow_main_menu=True, require_menu_tag=False)):
        return False
    if _vnf_deferred_choice[0] is not None:
        return False
    return _vnf_capture_begin(state)

def _vnf_back_capture_ready(state, snapshot):
    if _vnf_deferred_choice[0] is not None:
        return
    request_id = _vnf_request.request_id
    pending = _vnf_runtime._vnf_request_snapshots.get(request_id)
    if request_id is not None and pending is None:
        return
    live_choices = _vnf_bi_any(item.get("type") == "choice" and item.get("source") != "button"
                       and not item.get("caption")
                       for item in snapshot["game_state"].get("interactions", []))
    if live_choices and pending is None:
        return
    context = _vnf_detect_context(snapshot_only=True)
    if not context or context.get("context") == "unknown":
        return
    return dict(pending_request=dict(pending) if pending is not None else None,
                context=context)

def _vnf_publish_back_capture(state, snapshot, ready):
    _vnf_publish_back_result(True, snapshot=snapshot, ready=ready)

def _vnf_finish_back_capture():
    _vnf_capture_finish(_vnf_runtime._vnf_back_pending,
                        _vnf_back_capture_ready, _vnf_publish_back_capture)

_vnf_runtime._vnf_native_menu_entries = _VNF_NATIVE_LIST_TYPE()
# True while the scrape sees Ren'Py's own exception screen. Read by
# _vnf_error_screen_action_pump.
_vnf_error_screen_visible = _VNF_NATIVE_LIST_TYPE([False])
# Pending click: set by the shim act command when the normal command
# queue can't execute (e.g. Show overlay blocking interaction).
# The scraper picks it up on the next cycle and executes directly.
# Format: {"label": str, "screen": str} or None.
_vnf_runtime._vnf_pending_click = None
_vnf_runtime._vnf_pending_click_action = None

# Timestamp of the last shim-initiated action (button action, choice,
# auto-skip, auto-advance).  Used to detect user interactions:
# if significant game state changes without a recent shim action,
# we infer the user clicked something.
_vnf_runtime._vnf_last_shim_action_time = None

def _vnf_queue_native_click(action, label, screen, **identity):
    """Publish a located click or synchronously reject without mutation.

    Child clicks may omit act nonces, but all producers must capture the
    native locator. The executor cannot safely infer it after publication.
    """
    if identity.get("native_locator") is None:
        raise ValueError("Native click was not queued: native_locator is required.")
    if _vnf_native_pending("click", "queued"):
        raise ValueError("Native click was not queued: another native action is still pending.")
    pending = _VNF_NATIVE_DICT_TYPE(label=label, screen=screen, **identity)
    if pending.get("interaction_owner") is None:
        pending["interaction_owner"] = _vnf_context_token()
    _vnf_command_phase("executing")
    _vnf_runtime._vnf_native_action_queue = action
    _vnf_runtime._vnf_pending_click_action = action
    _vnf_runtime._vnf_pending_click = pending

def _vnf_queue_command_click(command, args, action, label, screen, native_locator):
    """Complete a non-act command only after its located child click runs.

    The originating command already owns a nonce and deferred-result path.
    It must not borrow an act transaction or declare scheduling as success.
    """
    nonce = args.get("nonce")
    if not command or command == "act" or not nonce:
        raise ValueError("Command click requires a non-act command and its nonce.")
    if _vnf_native_pending():
        raise ValueError("Command click was not queued: another native action is still pending.")
    owner = _VNF_NATIVE_DICT_TYPE(name=command, nonce=nonce, action=action,
        kind="located_click", label=label, screen=screen)
    _vnf_queue_native_click(action, label, screen, native_locator=native_locator)
    _vnf_runtime.native_command_pending = owner
    _vnf_owe_command_result(nonce)  # _vnf_finish_native_command publishes.
    return dict(success=True, execution_pending=True, handled=True,
                queued_as="button", label=label, screen=screen)

def _vnf_navigation_nonce(interaction, nonce):
    if (interaction.get("type") == "nav"
            and not interaction.get("wait_after_action")
            and not interaction.get("story_entry")):
        return nonce
    return None

def _vnf_begin_native_menu_entry(act, nonce, choice=False):
    """Track a running native action that may enter a child game menu."""
    try:
        candidate = act[0] if isinstance(act, (list, _VNF_NATIVE_LIST_TYPE, tuple)) and len(act) == 1 else act
        origin = renpy.game.context()
        if not choice and getattr(renpy.context(), "_menu", False):
            return None
        is_show_menu = _vnf_bi_type(candidate) is getattr(renpy.store, "ShowMenu", None)
        if not nonce and not is_show_menu:
            return None
        target = None
        if is_show_menu:
            target = candidate.screen or renpy.store._game_menu_screen
        parent_hover = getattr(_vnf_runtime, "target_hover_claim", None)
        suspend_hover = is_show_menu and parent_hover is not None and _vnf_click_scope_current(parent_hover)
        entry = _VNF_NATIVE_DICT_TYPE(nonce=nonce, origin=origin, target=target, completion="pending",
            depth=len(renpy.game.contexts), timeline=_vnf_runtime.timeline_serial)
        _vnf_runtime._vnf_native_menu_entries.append(entry)
        if suspend_hover:
            # ShowMenu runs a child context synchronously. Its scrapes and
            # hovers must not retire or overwrite the surviving parent's.
            entry["parent_hover"] = parent_hover
            _vnf_runtime.target_hover_claim = None
        return entry
    except Exception:
        return None

def _vnf_finish_native_menu_entry(entry, preserve_error=False):
    """Release a suspended hover only after returning to its original scope."""
    _vnf_runtime._vnf_native_menu_entries.remove(entry)
    parent_hover = entry.pop("parent_hover", None)
    if parent_hover is None:
        return
    # Load/rollback or shutdown may unwind the menu into a different story.
    # The stricter activation guard also checks the client and enable token.
    if not _vnf_target_activation_current(parent_hover):
        parent_hover["released"] = True
        return
    _vnf_release_target_hover(parent_hover, preserve_error=preserve_error)

def _vnf_complete_click(entry, receipt):
    """Entry permits child actions; only native unwind finishes the owner.

    A rendered child is provisional success. A later failure must correct
    that receipt, once, without reporting a second successful execution.
    Cleanup and native exceptions run independently of receipt publication.
    """
    if entry is not None:
        state = entry["completion"]
        if state in ("completed", "failed"):
            return
        if receipt.get("success") is False:
            entry["completion"] = "failed"
        elif receipt.get("navigation_entered"):
            if state != "pending":
                return
            entry["completion"] = "entered"
        else:
            entry["completion"] = "completed"
            if state == "entered":
                return  # Entry already reported success; no duplicate.
    _vnf_publish_command_result(receipt.get("nonce"), receipt, _vnf_client.push_event)

def _vnf_observe_native_menu_entry():
    """A rendered child menu proves entry while ShowMenu is still running."""
    if not vnf_player.enabled or not _vnf_focus_snapshot_is_current():
        return
    for entry in list(_vnf_runtime._vnf_native_menu_entries):
        if entry["completion"] != "pending" or not entry["nonce"]:
            continue
        try:
            if (renpy.game.context() is entry["origin"]
                    or entry["timeline"] != _vnf_runtime.timeline_serial
                    or len(renpy.game.contexts) <= entry["depth"]
                    or not _vnf_bi_any(context is entry["origin"] for context in renpy.game.contexts)):
                continue
            if renpy.exports.get_screen("_exception") is not None:
                _vnf_complete_click(entry, _vnf_receipt(command="act",
                    nonce=entry["nonce"], success=False, execution_pending=False,
                    reason="native_exception", error="The native screen raised an exception before entry completed."))
                continue
            target = entry["target"]
            if target is not None and not getattr(renpy.context(), "_menu", False):
                continue
            if target is not None and (renpy.exports.get_screen(target) is None
                    and not _vnf_bi_any(tag == "menu" for tag, _screen in _vnf_get_showing_screens())):
                continue
        except Exception:
            continue
        result = _vnf_receipt(command="act",
            nonce=entry["nonce"], success=True, execution_pending=False,
            navigation_entered=True)
        if target is not None:
            result["screen"] = target
        for key in ("binding_validation", "binding_counts"):
            if key in entry:
                result[key] = entry[key]
        _vnf_complete_click(entry, result)

_register_periodic(_vnf_observe_native_menu_entry, 0)

def _vnf_target_focus_entry(widget, screen_owner):
    """Native rendered geometry only; the outline's older frame is not proof."""
    try:
        if not _vnf_focus_snapshot_is_current():
            return None
        snapshot = _vnf_screen_input_snapshot()
        if screen_owner is None:
            if _vnf_bi_any(row[5] for row in snapshot[0]):
                return None
        else:
            owners = [row for row in snapshot[0] if row[3] is screen_owner]
            if (len(owners) != 1
                    or _vnf_screen_root_blocker(owners[0][2], snapshot) is not None):
                return None
        matches = [f for f in renpy.display.focus.focus_list
            if f.widget is widget and hasattr(f, "screen") and f.screen is screen_owner]
        if len(matches) != 1:
            return None
        focus = matches[0]
        values = (focus.x, focus.y, focus.w, focus.h)
        numbers = (_vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0))
        if not _vnf_bi_all(_vnf_bi_type(v) in numbers and v == v and _vnf_bi_abs(v) < 1e12 for v in values):
            return None
        if (focus.w <= 0 or focus.h <= 0 or focus.x + focus.w <= 0 or focus.y + focus.h <= 0
                or focus.x >= renpy.config.screen_width or focus.y >= renpy.config.screen_height):
            return None
        return focus
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return None

def _vnf_prepare_focus_actions(action, widget, screen_owner):
    """Preflight a whole SDK action list before any of its effects."""
    work = [(action, ())]
    present = _VNF_NATIVE_DICT_TYPE()
    uncertain, found, needs_geometry, cyclic = False, False, False, False
    while work:
        item, ancestors = work.pop()
        if _vnf_is_sequence(item):
            if _vnf_bi_id(item) in ancestors:
                cyclic = True
                continue
            lineage = ancestors + (_vnf_bi_id(item),)
            work.extend((child, lineage) for child in _vnf_bi_reversed(item))
            continue
        if item is None:
            continue
        kind = _vnf_binding_type_name(_vnf_bi_type(item))
        if kind not in ("CaptureFocus", "ToggleFocus"):
            uncertain = True  # An earlier arbitrary action may change storage.
            present.clear()
            continue
        found = True
        name = item.name
        if _vnf_bi_type(name) not in (_vnf_bi_type(b""), _vnf_bi_type(u"")):
            return None, "target_focus_unavailable"
        if kind == "CaptureFocus":
            needs_geometry = True
            present[name] = True
        else:
            exists = present.get(name)
            if exists is None and not uncertain:
                exists = renpy.display.focus.get_focus_rect(name) is not None
            needs_geometry = needs_geometry or exists is not True
            present[name] = not exists if exists is not None else None
    if not found:
        return None, None
    if cyclic:
        return None, "target_focus_unavailable"
    if needs_geometry and _vnf_target_focus_entry(widget, screen_owner) is None:
        return None, "target_focus_unavailable"
    return _VNF_NATIVE_DICT_TYPE(widget=widget, owner=screen_owner,
        context=renpy.game.context(), error=None), None

def _vnf_run_focus_actions(action, plan):
    """Keep SDK list order/results; focus context surrounds only exact SDK children."""
    run = getattr(renpy, "run", None) or renpy.display.behavior.run
    if _vnf_is_sequence(action):
        rv = None
        for child in action:
            value = _vnf_run_focus_actions(child, plan)
            if plan["error"] is not None:
                break
            if value is not None:
                rv = value
        return rv
    kind = _vnf_binding_type_name(_vnf_bi_type(action))
    if (kind not in ("CaptureFocus", "ToggleFocus")
            or (kind == "ToggleFocus" and renpy.display.focus.get_focus_rect(action.name) is not None)):
        return run(action)
    focus = _vnf_target_focus_entry(plan["widget"], plan["owner"])
    context = plan["context"]
    if focus is None or renpy.game.context() is not context:
        plan["error"] = "target_focus_unavailable"
        return None
    focus_api = renpy.display.focus
    scene = context.scene_lists
    previous, argument = scene.focused, focus_api.argument
    try:
        # Exact CaptureFocus/ToggleFocus only reads these two native fields.
        # set_focused/change_focus would also run tooltip/TTS/user callbacks.
        scene.focused, focus_api.argument = focus.widget, focus.arg
        return run(action)
    finally:
        scene.focused, focus_api.argument = previous, argument

class _VNFExternalLinkReturned(Exception):
    """An agent requested a URL; the operator has not enabled opening it."""
    def __init__(self, urls, uncertain=False):
        self.result = _VNF_NATIVE_DICT_TYPE(external_link_returned=True, urls=_VNF_NATIVE_LIST_TYPE(urls), opened=False)
        if uncertain:
            self.result.update(outcome_unconfirmed=True,
                error="The external URL was not opened. Earlier action effects may have run.")
        else:
            self.result.update(execution_applied=False, click_executed=False,
                resolved_as="button", interaction_type="nav", wait_after_action=False,
                story_entry=False)
        Exception.__init__(self, "External URL returned without opening.")

def _vnf_browser_is_opener(callback):
    import webbrowser
    return callback is not None and _vnf_bi_any(callback is opener or callback is getattr(opener, "_vnf_original", None)
               for opener in (webbrowser.open, webbrowser.open_new, webbrowser.open_new_tab,
                   getattr(renpy, "open_url", None),
                   getattr(getattr(renpy, "exports", None), "open_url", None),
                   getattr(globals().get("_vnf_sys_mod"), "_vnf_patch_originals", {}).get("open_url")))

def _vnf_external_action_urls(action):
    """Preflight the whole native list, before hover or any sibling effects."""
    pending, seen, urls = [action], set(), []
    while pending:
        part = pending.pop()
        if _vnf_is_sequence(part):
            if _vnf_bi_id(part) in seen:
                continue
            seen.add(_vnf_bi_id(part))
            pending.extend(_vnf_bi_reversed(part))
        else:
            kind = _vnf_binding_type_name(_vnf_bi_type(part))
            if kind == "OpenURL":
                value = getattr(part, "url", None)
            elif kind == "Function" and _vnf_browser_is_opener(part.callable):
                value = part.args[0] if part.args else part.kwargs.get("url")
            else:
                continue
            if not isinstance(value, basestring):
                raise ValueError("The native external URL is not text")
            urls.append(_vnf_text(value))
    return urls

def _vnf_guard_external_url(url):
    # Disabling the shim can itself release an owned hover. Its cleanup
    # is still agent code even after the enabled flag has been cleared.
    if (getattr(_vnf_runtime, "agent_action_depth", 0)
            and getattr(_vnf_runtime, "agent_action_scope", None)
                is getattr(_vnf_runtime, "native_dismiss_scope", None)
            and getattr(vnf_player, "external_links", "return") != "open"):
        url = _vnf_text(url)
        observed = getattr(_vnf_runtime, "agent_action_urls", None)
        if observed is not None and url not in observed:
            observed.append(url)
        raise _VNFExternalLinkReturned([url], uncertain=True)

def _vnf_observed_external_result(urls, result=None, error=None, masked=False):
    result = (_VNFExternalLinkReturned(urls, uncertain=True).result if urls
              else _VNF_NATIVE_DICT_TYPE(result) if result is not None else None)
    if result is not None and masked:
        result["urls"] = ["[masked]"]
    if result is not None and error and "[masked]" in result["urls"]:
        # The game's exception may quote the same URL or submitted
        # text, including when a prior private hover was released.
        error = "The action on the masked form did not complete."
    if result is not None and error and error != result.get("error"):
        result["error"] = error + " " + result.get("error", "")
    return result

def _vnf_open_url_wrapper(url, *args, **kwargs):
    _vnf_guard_external_url(url)
    return _vnf_sys_mod._vnf_patch_originals["open_url"](url, *args, **kwargs)

def _vnf_wrap_browser_opener(original):
    def guarded(url, *args, **kwargs):
        _vnf_guard_external_url(url)
        return original(url, *args, **kwargs)
    return guarded

def _vnf_wrap_open_url_action(action_type):
    # 6.99's native action calls webbrowser directly. Guard the action as
    # well as the newer export, including calls made inside game Functions.
    original = action_type.__call__
    original = getattr(original, "_vnf_original", original)
    def _vnf_open_url_action(action, *args, **kwargs):
        _vnf_guard_external_url(action.url)
        return original(action, *args, **kwargs)
    _vnf_open_url_action._vnf_original = original
    return _vnf_open_url_action

def _vnf_install_external_url_guards():
    if callable(getattr(renpy.exports, "open_url", None)):
        original = _vnf_save_original("open_url", renpy.exports, "open_url")
        public = _VNFPublicCallable(_vnf_open_url_wrapper, "renpy.open_url", original, guard_agent=True)
        renpy.open_url = renpy.exports.open_url = public
    action_type = getattr(renpy.store, "OpenURL", None)
    if action_type is not None:
        action_type.__call__ = _vnf_wrap_open_url_action(action_type)
    import webbrowser
    for name in ("open", "open_new", "open_new_tab"):
        original = _vnf_save_original("webbrowser." + name, webbrowser, name)
        wrapper = _VNFPublicCallable(_vnf_wrap_browser_opener(original),
            "__import__('webbrowser')." + name, original, guard_agent=True)
        setattr(webbrowser, name, wrapper)

_vnf_install_external_url_guards()
_vnf_runtime.agent_action_depth = 0
_vnf_runtime.agent_action_urls = None
_vnf_runtime.agent_action_scope = None

def _vnf_agent_callback(callback, external_urls):
    """Scope the installed URL guards without changing SDK calling conventions."""
    previous_depth = getattr(_vnf_runtime, "agent_action_depth", 0)
    previous_urls = getattr(_vnf_runtime, "agent_action_urls", None)
    previous_scope = getattr(_vnf_runtime, "agent_action_scope", None)
    scope = getattr(_vnf_runtime, "native_dismiss_scope", None)
    observed = (external_urls if external_urls is not None else
                previous_urls if previous_scope is scope else None)
    local_observation = observed is None
    if local_observation:
        observed = _VNF_NATIVE_LIST_TYPE()
    _vnf_runtime.agent_action_depth = previous_depth + 1
    _vnf_runtime.agent_action_urls = observed
    # A synchronous child interaction suspends this callback. Its later
    # human events have native authority; child agent actions scope anew.
    _vnf_runtime.agent_action_scope = scope
    try:
        result = callback()
        if local_observation and observed:
            raise _VNFExternalLinkReturned(observed, uncertain=True)
        return result
    finally:
        _vnf_runtime.agent_action_depth = previous_depth
        _vnf_runtime.agent_action_urls = previous_urls
        _vnf_runtime.agent_action_scope = previous_scope

def _vnf_run_agent_action(action, focus_plan=None, activate_widget=None, external_urls=None):
    """Scope URL authority to agent execution, including opaque callbacks."""
    def run():
        urls = _vnf_external_action_urls(action)
        if urls and getattr(vnf_player, "external_links", "return") != "open":
            raise _VNFExternalLinkReturned(urls)
        # Button.event and Keymap.event play this immediately before the
        # selected action. Hover/unhover and input callbacks are not clicks.
        if (activate_widget is not None and (
                isinstance(activate_widget, getattr(getattr(renpy.display, "behavior", None), "Button", ()))
                or _vnf_input_type(activate_widget) == "Keymap")):
            renpy.exports.play(activate_widget.style.activate_sound)
        if focus_plan is not None:
            return _vnf_run_focus_actions(action, focus_plan)
        return (getattr(renpy, "run", None) or renpy.display.behavior.run)(action)
    try:
        return _vnf_agent_callback(run, external_urls)
    finally:
        if not getattr(_vnf_runtime, "agent_action_depth", 0):
            _vnf_note_prompt_action()

def _vnf_run_button_action(action, screen_owner, focus_plan=None, activate_widget=None, external_urls=None):
    """Match ScreenDisplayable.event's scope without changing focus."""
    screen_api = renpy.display.screen
    previous = screen_api._current_screen
    screen_api.push_current_screen(screen_owner)
    pending_error = False
    try:
        return _vnf_run_agent_action(action, focus_plan, activate_widget, external_urls)
    except BaseException:
        pending_error = True
        raise
    finally:
        try:
            screen_api.pop_current_screen()
        except BaseException:
            if not pending_error:
                raise
        finally:
            # SDK6.99.12 pop_current_screen omits its global declaration.
            # Restore this exact module field, even on native control flow;
            # never replace an already-propagating action error with pop's.
            screen_api._current_screen = previous

# Shift+R re-runs init while a game's global Button.event patch can
# still be installed. Keep the engine identity from the first init.
if getattr(_vnf_runtime, "native_button_event", None) is None:
    _vnf_runtime.native_button_event = _vnf_key_function(renpy.display.behavior.Button.event)

def _vnf_button_event_overridden(widget):
    """A game Button subclass (or instance) that handles clicks in its own event()."""
    native = getattr(_vnf_runtime, "native_button_event", None)
    if native is None or not isinstance(widget, getattr(getattr(renpy.display, "behavior", None), "Button", ())):
        return False
    fields = _vnf_binding_instance_dict(widget)
    return ((fields is not None and "event" in fields)
            or not _vnf_key_same_function(_vnf_key_class_attr(_vnf_bi_type(widget), "event"), native))

def _vnf_click_root_target(widget, screen_owner):
    """The drawn event root and the widget's unique rendered focus rectangle."""
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if (frame is None or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial):
        return None
    focus = _vnf_target_focus_entry(widget, screen_owner)
    return None if focus is None else (frame[0], focus)

def _vnf_root_event(root, event, x, y):
    """One synthetic event through the drawn root: (taken, value).

    Taken means a displayable consumed the event (IgnoreEvent, as a
    Button raises after running an action that returned None) or answered
    it with a value. A plain None return reached nothing that took it.
    """
    try:
        rv = root.event(event, x, y, 0)
    except renpy.display.core.IgnoreEvent:
        return True, None
    return rv is not None, rv

def _vnf_click_through_root(widget, target, button=1):
    """Deliver a player's click to a game Button subclass.

    The widget's own event() decides (confirm on a second click, cooldown,
    hit test). Mouse down and up go through the drawn event root at the
    centre of the widget's focus rectangle, so containers give it native
    local coordinates and shown time. Native focus is on the widget, as
    mouse_handler leaves it; the class plays its own activate sound.
    Alternate clicks go only to the verified widget. A sibling shortcut
    or the game menu would otherwise receive a declined right click.
    Returns (down_taken, up_taken, value). Mouse down is normally
    consumed as a no-op (button_ignore), but a widget may act on the
    press, so a taken down is kept as evidence. The value is the
    interaction's result (None when the click ended nothing).
    """
    root, focus = target
    context = renpy.game.context()
    pg = renpy.display.behavior.pygame
    point = (int(focus.x + focus.w / 2.0), int(focus.y + focus.h / 2.0))
    receiver, x, y = root, point[0], point[1]
    if button == 3:
        # Button inherits Window's last rendered local dimensions. Keep
        # event.pos in screen coordinates, like a native pointer event.
        width, height = getattr(widget, "window_size", (focus.w, focus.h))
        receiver, x, y = widget, int(width / 2.0), int(height / 2.0)
    scene, focus_api = context.scene_lists, renpy.display.focus
    previous, argument = scene.focused, focus_api.argument
    try:
        scene.focused, focus_api.argument = widget, focus.arg
        down, rv = _vnf_root_event(receiver, pg.event.Event(
            pg.MOUSEBUTTONDOWN, button=button, pos=point, mod=0), x, y)
        up = False
        if rv is None:  # A value from the press itself ends the click.
            up, rv = _vnf_root_event(receiver, pg.event.Event(
                pg.MOUSEBUTTONUP, button=button, pos=point, mod=0), x, y)
    finally:
        if renpy.game.context() is context and scene.focused is widget:
            scene.focused, focus_api.argument = previous, argument
    return down, up, rv

def _vnf_target_activation_current(stage):
    context = stage["context"]
    return (vnf_player.enabled and _vnf_client is stage["client"]
        and not _vnf_client._closed
        and _vnf_runtime.poll_enabled_token is stage["enabled_token"]
        and renpy.game.context() is context
        and getattr(context, "current", None) == stage["node"]
        and _vnf_runtime.command_poll_epoch is stage["epoch"]
        and _vnf_runtime.timeline_serial == stage["timeline"])

def _vnf_click_scope(owner, nonce=None):
    context = renpy.game.context()
    contexts = list(getattr(renpy.game, "contexts", None) or ())
    return _VNF_NATIVE_DICT_TYPE(context=context, node=getattr(context, "current", None),
        parent_context=(contexts[-2] if len(contexts) > 1 and contexts[-1] is context else None),
        epoch=_vnf_runtime.command_poll_epoch, timeline=_vnf_runtime.timeline_serial,
        enabled_token=_vnf_runtime.poll_enabled_token, client=_vnf_client, owner=owner,
        focus=renpy.display.focus.focus_list, nonce=nonce)

def _vnf_click_scope_current(stage):
    if (renpy.game.context() is not stage["context"]
            or getattr(stage["context"], "current", None) != stage["node"]
            or _vnf_runtime.command_poll_epoch is not stage["epoch"]
            or _vnf_runtime.timeline_serial != stage["timeline"]):
        return False
    try:
        records, _reachable = _vnf_screen_input_snapshot()
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False  # No safe owner proof, never run a stale callback.
    return _vnf_bi_any(row[3] is stage["owner"] for row in records)

def _vnf_click_masked(click=None, stage=None, roots=()):
    """Remember privacy observed at either end of a click or hover.

    A callback can mask the form, and a later frame can remove it.
    A retained hover may outlive the click that established privacy.
    """
    if click is None and stage is None:
        return False
    if not ((click and click.get("masked_form")) or (stage and stage.get("masked_form"))):
        if not roots:
            if stage is not None:
                roots = (stage.get("owner"), stage.get("widget"))
            elif click.get("native_locator") is not None:
                locator = click["native_locator"]
                roots = (locator[1], locator[3])
        if not _vnf_masked_form(roots, bounded=True):
            return False
    if click is not None:
        click["masked_form"] = True
    if stage is not None:
        stage["masked_form"] = True
    return True

def _vnf_release_target_hover(stage, preserve_error=False, external_urls=None, click=None):
    """Undo only our own hover, once, in the still-live original scope."""
    if stage is None or stage.get("released") or not stage.get("hover_owned"):
        return
    stage["released"] = True
    cleanup_start = None
    try:
        if not _vnf_click_scope_current(stage):
            return  # Never invoke old callbacks in a restored/replaced story.
        widget = stage["widget"]
        focus_api = renpy.display.focus
        focused = getattr(focus_api, "get_focused", lambda: None)()
        focus_name = stage.get("focus_name")
        if (focused is widget or (focus_name is not None
                and getattr(focused, "full_focus_name", None) == focus_name
                and getattr(focus_api, "screen_of_focused", None) is stage["owner"])):
            return  # Native focus owns this widget, including an SDK rebuild.
        run_unhovered = renpy.display.behavior.run_unhovered
        def leave():
            run_unhovered(stage["hovered"])
            if not blocked:
                return renpy.display.behavior.run(stage["unhovered"])
        if external_urls is None:
            external_urls = stage.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE())
        cleanup_start = len(external_urls)
        _vnf_click_masked(stage=stage)
        urls = _vnf_external_action_urls(stage["unhovered"])
        blocked = urls and getattr(vnf_player, "external_links", "return") != "open"
        if blocked:
            external_urls.extend(urls)
        _vnf_run_button_action(leave, stage["owner"], external_urls=external_urls)
    except _VNFExternalLinkReturned:
        # The opener has already recorded the URL. Cleanup cannot replace
        # the original game result or leak our private signal to the SDK.
        return
    except BaseException:
        stage["cleanup_failed"] = True
        if not preserve_error:
            raise  # Native unfocus control flow belongs to the engine.
        # Cleanup must not replace a click's original exception.

        try:
            _vnf_log("Target hover cleanup failed; its ownership was retired.")
        except Exception:
            pass

    finally:
        # Release can run for another click. Transfer only safe evidence,
        # even if the unhover callback masked the field and then raised.
        if cleanup_start is not None and _vnf_click_masked(stage=stage):
            linked = len(external_urls) > cleanup_start
            if linked:
                external_urls[cleanup_start:] = ["[masked]"]
            # The same unhover callback can run again while the next
            # click settles. Protect its entire combined receipt.
            if click is not None and (linked or stage.get("cleanup_failed")):
                click["masked_form"] = True

def _vnf_retire_target_hover_claim():
    # Child interactions can be entered through actions, Esc, or arbitrary
    # native call_in_new_context. Parent cleanup must wait for its context,
    # without stealing the child's own hover or calling into a stale story.
    contexts = getattr(renpy.game, "contexts", ())
    current = renpy.game.context()
    suspended = getattr(_vnf_runtime, "suspended_target_hovers", None)
    if suspended is None:
        suspended = _vnf_runtime.suspended_target_hovers = _VNF_NATIVE_LIST_TYPE()
    def retained(stage):
        return (not stage.get("released") and vnf_player.enabled
            and stage["client"] is _vnf_client and not _vnf_client._closed
            and stage["enabled_token"] is _vnf_runtime.poll_enabled_token
            and stage["epoch"] is _vnf_runtime.command_poll_epoch
            and stage["timeline"] == _vnf_runtime.timeline_serial
            and _vnf_bi_any(context is stage["context"] for context in contexts)
            and getattr(stage["context"], "current", None) == stage["node"])
    for stage in list(suspended):
        if not retained(stage):
            suspended.remove(stage)
            stage["released"] = True
        elif stage["context"] is current:
            suspended.remove(stage)
            _vnf_release_target_hover(stage)
    stage = getattr(_vnf_runtime, "target_hover_claim", None)
    if stage is not None and not _vnf_click_scope_current(stage):
        _vnf_runtime.target_hover_claim = None
        if stage["context"] is not current and retained(stage):
            suspended.append(stage)
        else:
            stage["released"] = True

def _vnf_leave_target_hover_claim(preserve_error=False, external_urls=None, click=None):
    stage = getattr(_vnf_runtime, "target_hover_claim", None)
    _vnf_runtime.target_hover_claim = None
    _vnf_release_target_hover(stage, preserve_error=preserve_error,
                              external_urls=external_urls, click=click)

def _vnf_native_unfocus_claim(widget):
    """Native unfocus owns its callbacks; retire our matching claim once."""
    pending = getattr(_vnf_runtime, "_vnf_pending_click", None)
    for stage in (getattr(_vnf_runtime, "target_hover_claim", None),
                  pending.get("_target_activation") if pending else None):
        if stage is None or stage.get("released") or not stage.get("hover_owned"):
            continue
        if renpy.current_screen() is not stage["owner"]:
            continue
        same_widget = widget is stage["widget"]
        focus_name = stage.get("focus_name")
        if not same_widget and not (focus_name is not None
                and getattr(widget, "full_focus_name", None) == focus_name):
            continue
        if not _vnf_click_scope_current(stage):
            continue
        stage["released"] = True
        if getattr(_vnf_runtime, "target_hover_claim", None) is stage:
            _vnf_runtime.target_hover_claim = None

def _vnf_button_unfocus(widget, *args, **kwargs):
    # Preserve the native call exactly, including invalid argument errors.
    # Only its ordinary non-default path actually invokes unhover callbacks.
    if (getattr(globals().get("vnf_player"), "enabled", False)
            and len(args) <= 1 and not _vnf_bi_any(key != "default" for key in kwargs)
            and not (args and "default" in kwargs)
            and (args[0] if args else kwargs.get("default", False)) is False):
        _vnf_native_unfocus_claim(widget)
    return _vnf_original_button_unfocus(widget, *args, **kwargs)

_vnf_original_button_unfocus = _vnf_save_original(
    "button_unfocus", renpy.display.behavior.Button, "unfocus")
_vnf_unfocus_function = getattr(_vnf_original_button_unfocus, "im_func",
                               _vnf_original_button_unfocus)
if (_vnf_bi_type(_vnf_unfocus_function) is _vnf_types.FunctionType
        and getattr(_vnf_unfocus_function, "__module__", None) == "renpy.display.behavior"):
    _vnf_button_unfocus = _vnf_reload_delegate(_vnf_button_unfocus, _vnf_original_button_unfocus)
    _vnf_runtime.drag_button_unfocus_function = _vnf_key_function(_vnf_button_unfocus)
    renpy.display.behavior.Button.unfocus = _vnf_button_unfocus

def _vnf_fact_moves_story(fact):
    preferences = getattr(getattr(renpy, "store", None), "_preferences", None)
    if fact["native"] in ("SetField", "ToggleField") and preferences is not None:
        fields = _vnf_binding_instance_dict(fact["part"]) or {}
        field = fields.get("field")
        kind = _vnf_bi_type(field)
        # A game's text subclass is not compared: its __eq__ is game code.
        return (fields.get("object") is preferences and (kind is _vnf_bi_type(b"") or kind is _vnf_bi_type(u""))
                and field == "afm_enable")
    return fact["native"] == "Skip"

def _vnf_action_moves_story(action):
    """The SDK's own Skip, or the auto-forward preference: the click sets
    the story moving by itself, so leaving the clicked statement is its
    effect, not a lost render."""
    return _vnf_bi_any(_vnf_fact_moves_story(fact) for fact in _vnf_choice_action_facts(action))

def _vnf_action_is_playback_control(action):
    """Does the button do nothing but switch Skip or auto-forward?"""
    facts = _vnf_choice_action_facts(action)
    return bool(facts) and _vnf_bi_all(_vnf_fact_moves_story(fact) for fact in facts)

def _vnf_story_reads_on():
    """Is a line shown, or a pause or transition that ends by itself?

    On anything else the game waits, and "Read manually" can be the very
    answer it waits for, even while its other buttons are still disabled.
    """
    # "with" runs no ui.interact of its own: the type is still that of the
    # interaction before it, while the engine names the transition itself.
    if getattr(getattr(renpy.game, "interface", None), "trans_pause", None) is True:
        return True
    kind = renpy.exports.current_interact_type()
    return kind in ("say", "nvl") or (
        kind == "pause" and _vnf_pause_ends_by_itself(_vnf_current_pause()))

def _vnf_button_is_playback_control(button):
    """A drawn Skip or Auto button that does nothing else, beside the story."""
    action = button.get("_action_obj")
    return bool(action is not None and _vnf_action_is_playback_control(action)
        and not _vnf_button_event_overridden(button.get("_displayable"))
        and _vnf_story_reads_on())

def _vnf_story_motion_state():
    """(skipping, auto-forward): whether the engine moves the story by itself."""
    preferences = (getattr(getattr(renpy, "store", None), "_preferences", None)
                   or getattr(getattr(renpy, "game", None), "preferences", None))
    return (bool(getattr(getattr(renpy, "config", None), "skipping", None)),
            bool(getattr(preferences, "afm_enable", False)))

def _vnf_click_started_story_motion(stage):
    """The action of this click set the story moving.

    Skipping or auto-forward was off when the action began and is on when
    it returned: the engine moves on because of this click, as with a skip
    function a game defines itself, not only the SDK Skip. Story that a
    timer or another callback adds is not this, and stays an unobserved
    render.
    """
    before = stage.get("story_motion_before")
    if before is None:
        return False
    after = _vnf_story_motion_state()
    return (after[0] and not before[0]) or (after[1] and not before[1])

def _vnf_click_story_moved_on(stage):
    """The same story and session, only past the clicked statement.

    Skip() clicked in a game menu returns to the game first
    (_return_skipping): the parent context the click was made over, with
    the menu context gone, is the same story. A load, rollback or start
    replaces the contexts or the timeline, so it is still a lost render.
    """
    current = renpy.game.context()
    returned = (stage.get("parent_context") is not None and current is stage["parent_context"]
        and not _vnf_bi_any(context is stage["context"]
                            for context in getattr(renpy.game, "contexts", None) or ()))
    return (vnf_player.enabled and _vnf_client is stage["client"]
        and not _vnf_client._closed
        and _vnf_runtime.poll_enabled_token is stage["enabled_token"]
        and (current is stage["context"] or returned)
        and _vnf_runtime.command_poll_epoch is stage["epoch"]
        and _vnf_runtime.timeline_serial == stage["timeline"])

def _vnf_abandon_click_render(reason):
    stage = getattr(_vnf_runtime, "click_render_pending", None)
    if stage is None:
        return
    stage.setdefault("render_loss_reason", reason)
    # Disabled/retired shims perform no new HTTP work. The bridge bounds
    # this already-executed click's observation wait independently.
    if not vnf_player.enabled or stage["client"] is not _vnf_client or _vnf_client._closed:
        _vnf_runtime.click_render_pending = None
        return
    receipt = _vnf_receipt(command="act", nonce=stage["nonce"],
        success=False, execution_pending=False, click_executed=True,
        execution_applied=True, observation_unconfirmed=True, retry_safe=False,
        click_render_pending=False, reason="click_render_unconfirmed",
        observation_reason=stage["render_loss_reason"],
        error="The click ran, but its result was not observed directly. Do not repeat "
              "it; read the story that follows.")
    if stage.get("adjustment") is not None:
        receipt.update(stage["adjustment"])
        receipt["readback_status"] = "unavailable"
        receipt["readback_reason"] = stage["render_loss_reason"]
    # Retried each tick until the outbox takes it; cached once it does.
    if _vnf_publish_command_result(stage["nonce"], receipt,
            lambda event: _vnf_client.push_event(event, return_item=True),
            retried=True) is not None:
        _vnf_runtime.click_render_pending = None

def _vnf_click_render_ready():
    stage = getattr(_vnf_runtime, "click_render_pending", None)
    if stage is None:
        return None
    if stage.get("render_loss_reason"):
        _vnf_abandon_click_render(stage["render_loss_reason"])
        return None
    if (not _vnf_target_activation_current(stage)
            or not _vnf_click_scope_current(stage)):
        if not (stage.get("moves_story") and _vnf_click_story_moved_on(stage)):
            _vnf_abandon_click_render("click_scope_lost")
            return None
        # Skip/auto-forward ended the clicked statement: that is the
        # click's own outcome. The next frame of the same story confirms it.
    if (renpy.display.focus.focus_list is stage["focus"]
            or not _vnf_focus_snapshot_is_current()):
        return None
    return stage

def _vnf_dismiss_key_event():
    """An input the game's keymap reads as dismiss, as a player sends it.

    Each keymap entry becomes the event its keysym describes: a key with
    its modifier flags (shift_K_RETURN), a mouse release at the screen
    centre, or the gamepad event the engine posts for a pad binding (pad
    keysyms themselves never match; the pad's bound event names do). An
    entry counts only when the engine's own map_event reads that event as
    dismiss. Prefer a key that is not also button_select (the SDK default
    K_SPACE), then a select key, a mouse release and a pad event; any
    event that also selects buttons is pressed without native focus.
    None when no entry yields such an event.
    """
    behavior = renpy.display.behavior
    pg = behavior.pygame
    # Keysym prefixes (compile_event's MODIFIERS) and the flags they need.
    modifiers = dict(shift=("KMOD_SHIFT",), ctrl=("KMOD_CTRL",), alt=("KMOD_ALT",),
                     meta=("KMOD_META",), caps=("KMOD_CAPS",), num=("KMOD_NUM",),
                     osctrl=("KMOD_CTRL", "KMOD_ALT"))
    plain = ("keydown", "keyup", "repeat", "noshift", "nocaps", "nonum",
             "any", "anyrepeat", "anymod")
    best = None
    for key in _vnf_key_sequence(renpy.config.keymap.get("dismiss", ())) or ():
        if not isinstance(key, basestring):
            continue
        parts, names = key.split("_"), []
        while len(parts) > 1 and (parts[0] in modifiers or parts[0] in plain):
            names.append(parts.pop(0))
        base = "_".join(parts)
        masks = [0]
        for name in names:
            if name in modifiers:
                options = [getattr(pg, flag, None) for flag in modifiers[name]]
                masks = [mask | flag for mask in masks for flag in options
                         if _vnf_bi_type(flag) is _vnf_bi_type(0)]
        candidates = []
        if parts[0] == "pad" and len(parts) > 1:
            pad = ("repeat_" if "repeat" in names else "") + base
            mapper = getattr(renpy.config, "map_pad_event", None)
            bound = mapper(pad) if mapper else getattr(renpy.config, "pad_bindings", {}).get(pad, ())
            candidates.append((3, pg.event.Event(renpy.display.core.EVENTNAME,
                eventnames=[pad] + list(bound or ()), controller=pad, up=False)))
        elif parts[0] == "mouseup" and len(parts) == 2 and parts[1].isdigit():
            point = (renpy.config.screen_width // 2, renpy.config.screen_height // 2)
            candidates.extend((2, pg.event.Event(pg.MOUSEBUTTONUP, button=int(parts[1]),
                                                 pos=point, mod=mask)) for mask in masks)
        elif base.startswith("K_") and _vnf_bi_type(getattr(pg, base, None)) is _vnf_bi_type(0):
            kind = pg.KEYUP if "keyup" in names else pg.KEYDOWN
            candidates.extend((0, pg.event.Event(kind, key=getattr(pg, base),
                unicode=u" " if base == "K_SPACE" else u"", mod=mask, scancode=0,
                repeat="repeat" in names)) for mask in masks)
        for rank, event in candidates:
            if not behavior.map_event(event, "dismiss"):
                continue
            if rank == 0 and behavior.map_event(event, "button_select"):
                rank = 1
            if best is None or rank < best[0]:
                best = (rank, event)
            break
    return None if best is None else best[1]

def _vnf_slow_text_ids(root):
    """Typing (slow) Text displayables under the event root, by identity."""
    text_type = renpy.text.text.Text
    found = set(_vnf_bi_id(text) for text in getattr(renpy.text.text, "slow_text", ())
                if getattr(text, "slow", False))
    pending, seen = [root], set()
    while pending and len(seen) < 4096:
        node = pending.pop()
        if node is None or _vnf_bi_id(node) in seen:
            continue
        seen.add(_vnf_bi_id(node))
        if isinstance(node, text_type):
            if getattr(node, "slow", False):
                found.add(_vnf_bi_id(node))
            continue
        fields = _vnf_binding_instance_dict(node) or {}
        children = _vnf_key_sequence(fields.get("children"))
        if children is not None:
            pending.extend(children)
        pending.extend(fields[name] for name in ("child", "target")
                       if fields.get(name) is not None)
    return found

def _vnf_deliver_advance(fallback, external_urls=None):
    """Press the game's dismiss key through the interaction's event root.

    The game's own keymap decides, as for a player's key press: a
    screen's capturing `key "dismiss"` binding takes the press (an enforced
    wait, or a reroute that jumps), and a press while text is still typing
    completes the text first. A press nothing takes reaches the story's own
    dismiss behavior, whose answer is the queued Return(True).

    Returns (outcome, value): "value" carries the interaction's result;
    "taken" means a game binding consumed every press; "no_frame" means no
    drawn frame of this interaction could receive the press; "unbound"
    means the game's dismiss keymap is empty, "unsupported" that none of
    its entries is an input the shim can send as a player would.
    """
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    if frame is None or frame[1] is not renpy.game.context() or frame[2] != _vnf_runtime.timeline_serial:
        if not getattr(_vnf_runtime, "key_route_types", None):
            # Non-interactive embeddings have no event root to deliver to.
            return "value", _vnf_run_agent_action(fallback, external_urls=external_urls)
        return "no_frame", None
    event = _vnf_dismiss_key_event()
    if event is None:
        # Never answer for the game: a binding the shim cannot send as
        # the player would (a joystick) may still be captured or rerouted.
        return ("unbound" if not _vnf_key_sequence(renpy.config.keymap.get("dismiss", ()))
                else "unsupported"), None
    root = frame[0]
    for _press in range(4):
        typing = _vnf_slow_text_ids(root)
        taken, rv = _vnf_run_agent_action(lambda: _vnf_dismiss_press(root, event),
                                          external_urls=external_urls)
        if rv is not None:
            return "value", rv
        if not taken:
            return "value", _vnf_run_agent_action(fallback, external_urls=external_urls)
        if not (typing - _vnf_slow_text_ids(root)):
            return "taken", None
        # The press completed typing text; press again.
    return "taken", None

def _vnf_pacing_kept(press):
    """Run one synthetic dismiss press, keeping the player's pacing.

    Natively SayBehavior spends a press on stopping skipping, or on
    turning auto-forward off when it stops after a click. The agent asks
    for the dismissal itself (advance, or the Continue control), so the
    press keeps both, and only a game binding can take it.
    """
    config, preferences = renpy.config, renpy.game.preferences
    skipping = getattr(config, "skipping", None)
    afm_held = bool(getattr(preferences, "using_afm_enable", False)
                    and getattr(preferences, "afm_enable", False)
                    and getattr(preferences, "afm_after_click", True) is False)
    try:
        if skipping:
            config.skipping = None
        if afm_held:
            preferences.afm_after_click = True
        return press()
    finally:
        if afm_held and preferences.afm_after_click is True:
            preferences.afm_after_click = False
        if skipping and config.skipping is None:
            config.skipping = skipping

def _vnf_dismiss_press(root, event):
    """One dismiss key press for advance, keeping the player's pacing.

    A key that is also button_select is pressed without native focus, so
    a button under the pointer never takes it. Keyboard events reach the
    root at the engine's (-1, -1) when the pointer does not own focus, a
    mouse release at its position, and st 0, as interact_core does.
    """
    unfocus = bool(renpy.display.behavior.map_event(event, "button_select"))
    if unfocus:
        scene, focus_api = renpy.game.context().scene_lists, renpy.display.focus
        focused, argument = scene.focused, focus_api.argument
    def press():
        if unfocus:
            scene.focused, focus_api.argument = None, None
        x, y = getattr(event, "pos", None) or (-1, -1)
        return _vnf_root_event(root, event, x, y)
    try:
        return _vnf_pacing_kept(press)
    finally:
        if unfocus and scene.focused is None:
            scene.focused, focus_api.argument = focused, argument

def _vnf_execute_native_action_once():
    if not vnf_player.enabled:
        return
    act = _vnf_runtime._vnf_native_action_queue
    queued_click = _vnf_runtime._vnf_pending_click
    command = _vnf_runtime.native_command_pending
    completion = (command or {}).get("adapter_completion")
    if (completion is not None and act is command["action"]
            and not completion.is_current()):
        # A cancelled adapter may still have a child waiting for a draw.
        # Retire only this owned queue entry, before hover or click can run.
        _vnf_runtime._vnf_native_action_queue = None
        if (queued_click or {}).get("adapter_completion") is completion:
            activation = queued_click.get("_target_activation")
            if activation is not None:
                activation["released"] = True
            _vnf_runtime._vnf_pending_click = None
            _vnf_runtime._vnf_pending_click_action = None
        _vnf_finish_native_command(False, "The adapter operation's interaction ended.",
            reason="adapter_scope_ended",
            target_hovered=bool(((queued_click or {}).get("_target_activation") or {}).get("hover_owned")))
        return
    queued_locator = (queued_click or {}).get("native_locator")
    hyperlink_frame_expired = False
    if (act is not None and queued_locator is not None and len(queued_locator) == 15
            and queued_locator[14] and queued_locator[14][0] == "hyperlink" and _vnf_is_renpy6
            and (not _vnf_focus_snapshot_is_current() or _vnf_key_frame_pending()
                 or not _vnf_prepare_hyperlink_layouts(widget=queued_locator[3]))):
        # Observation can restart the interaction after admission. Retain
        # the exact selected binding while native rendering repairs it.
        deadline = queued_click.setdefault("native_frame_deadline", _vnf_time_monotonic() + 2.0)
        if _vnf_time_monotonic() < deadline:
            return
        hyperlink_frame_expired = True
    if (act is not None and queued_locator is not None and len(queued_locator) == 15
            and queued_locator[14] and queued_locator[14][0] == "native_dismiss"
            and _vnf_key_frame_pending()):
        # Command polling may run before the first draw after a restart.
        # Keep the original owner/consumer while waiting, never reselect it.
        deadline = queued_click.setdefault("native_frame_deadline", _vnf_time_monotonic() + 2.0)
        if _vnf_time_monotonic() < deadline:
            return
    key_frame = getattr(_vnf_runtime, "key_event_frame", None)
    if (act is not None and command is not None and act is command["action"]
            and command.get("kind") == "advance" and getattr(_vnf_runtime, "key_route_types", None)
            and (key_frame is None or key_frame[1] is not renpy.game.context()
                 or key_frame[2] != _vnf_runtime.timeline_serial)):
        # Advance presses the dismiss key into a drawn frame of this
        # interaction. Before the first draw, keep the command queued.
        deadline = command.setdefault("frame_deadline", _vnf_time_monotonic() + 2.0)
        if _vnf_time_monotonic() < deadline:
            return
    activation = (queued_click.get("_target_activation") if queued_click is not None
                  and act is _vnf_runtime._vnf_pending_click_action else None)
    activation_error = "hyperlink_frame_timeout" if hyperlink_frame_expired else None
    if activation is not None:
        if not _vnf_target_activation_current(activation):
            activation_error = "target_activation_changed"
        elif _vnf_time_monotonic() >= activation["deadline"]:
            activation_error = "target_activation_frame_timeout"
        elif (renpy.display.focus.focus_list is activation["focus"]
                or not _vnf_focus_snapshot_is_current()):
            return  # Never run hover twice while waiting for a rendered frame.
    # CLEAR IMMEIDATELY BEFORE RUNNING to prevent endless loops on control-flow exceptions.
    _vnf_runtime._vnf_native_action_queue = None
    if act is not None:
        native_command = _vnf_runtime.native_command_pending
        rewind_hold = getattr(_vnf_runtime, "rewind_hold", None)
        if native_command is not None and native_command["action"] is not act:
            _vnf_finish_native_command(**_vnf_refusal(reason="replaced_before_execution",
                error="Queued command was replaced before execution."))
            native_command = None
        # The pre-checks call game code (config.say_allow_dismiss); a fault
        # there must still settle the queued command.
        try:
            if native_command is not None and native_command.get("kind") == "advance":
                refusal = _vnf_story_advance_block_reason()
                if refusal is not None:
                    _vnf_finish_native_command(**refusal)
                    return
                # The last failed check wins; nothing has run yet.
                changed = None
                say = native_command.get("say_owner")
                pause = native_command.get("pause_owner")
                wait_scope = native_command.get("wait_scope")
                if (native_command["advance_context"] is not renpy.game.context()
                        or native_command["advance_timeline"] != _vnf_runtime.timeline_serial
                        or (wait_scope is not None and
                            getattr(_vnf_runtime, "native_dismiss_scope", None) is not wait_scope)):
                    changed = _vnf_refusal(reason="advance_context_changed",
                        error="The native interaction changed before advance could run.")
                if pause is not None and (_vnf_current_pause() is not pause
                        or _vnf_presented_say() is not None):
                    changed = _vnf_refusal(reason="advance_pause_ended",
                        error="The pause ended before advance could run.")
                if say is not None and (_vnf_presented_say() is not say
                        or say.get("shown_serial") != native_command["say_shown_serial"]):
                    changed = _vnf_refusal(reason="advance_dialogue_changed",
                        error="The displayed dialogue changed before advance could run.")
                if changed is not None:
                    _vnf_finish_native_command(**changed)
                    return
            if (native_command is not None and "admitted_context" in native_command
                    and (native_command["admitted_context"] is not renpy.game.context()
                         or native_command["admitted_timeline"] != _vnf_runtime.timeline_serial)):
                _vnf_finish_native_command(**_vnf_refusal(reason="interaction_not_current",
                    error="The game moved to another interaction before this command could run."))
                return
            if native_command is not None and native_command.get("kind") == "rollback":
                refusal = _vnf_rewind_refusal_reason()
                if refusal is not None:
                    _vnf_finish_native_command(**refusal)
                    return
            if native_command is not None and native_command.get("kind") == "rollforward":
                refusal = _vnf_replay_refusal()
                if refusal is not None:
                    _vnf_finish_native_command(**refusal)
                    return
            if native_command is not None and native_command.get("kind") == "skip":
                if (not getattr(renpy.context(), "_menu", False)
                        and bool(renpy.config.skipping) == native_command["skip_target"]):
                    # Already in the requested state; Skip() would invert it.
                    _vnf_finish_native_command(True)
                    return
                if not native_command["skip_target"] and _vnf_skip_stuck_on(act):
                    # As the command path: a stop admitted on seen text
                    # still stops once skipping reached an unseen menu.
                    renpy.config.skipping = None
                    renpy.exports.restart_interaction()
                    _vnf_finish_native_command(True, stopped_skipping=True)
                    return
                refusal = _vnf_skip_refusal(act)
                if refusal is not None:
                    _vnf_finish_native_command(sensitive=False, **refusal)
                    return
        except BaseException as exc:
            # Any exception here, control flow included (Ren'Py 8 lists
            # KeyboardInterrupt there), means the command never ran.
            _vnf_finish_native_command(**_vnf_refusal(reason="precheck_failed",
                error=u"The command's pre-check failed: " + _vnf_text(
                    exc if isinstance(exc, Exception) else _vnf_bi_type(exc).__name__)))
            raise
        back_state = _vnf_runtime._vnf_back_pending
        is_back = back_state is not None and act is back_state["action"]
        if is_back:
            current = False
            try:
                owner = _vnf_interaction_owner()
                current = (back_state["context"] is renpy.game.context()
                    and back_state["timeline"] == _vnf_runtime.timeline_serial
                    and _vnf_bi_all(owner.get(key) == back_state["owner"].get(key) for key in (
                        "modal", "called_screen", "overlay", "overlay_layer", "game_menu",
                        "error_screen", "confirmation_screen"))
                    and _vnf_back_target_screen(back_state["target"], back_state["layer"])
                        is back_state["target_owner"])
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass  # Failed discovery cannot authorize Return/Hide.
            if not current:
                _vnf_publish_back_result(False, "The back target or context changed before execution.",
                                         reason="interaction_not_current")
                return
            back_state["phase"] = "executing"
        completed_click = _vnf_runtime._vnf_pending_click
        if (completed_click is not None
                and act is not _vnf_runtime._vnf_pending_click_action):
            if completed_click.get("nonce"):
                # A tick-time receipt: publish it so a redelivered nonce
                # replays it instead of executing the act.
                error = "Queued action was replaced before execution."
                if ((completed_click.get("_target_activation") or {}).get("hover_owned")):
                    event = _vnf_receipt(command="act", nonce=completed_click["nonce"],
                        success=False, execution_pending=False, error=error,
                        reason="replaced_before_execution", target_hovered=True, execution_applied=True,
                        click_executed=False, mutation_may_have_applied=True, retry_safe=False)
                else:
                    event = _vnf_receipt(command="act", nonce=completed_click["nonce"],
                        execution_pending=False,
                        **_vnf_refusal(reason="replaced_before_execution", error=error))
                replaced = completed_click.get("_target_activation") or {}
                observed = replaced.get("external_urls")
                if observed:
                    event.update(_vnf_observed_external_result(observed, error=error,
                        masked=_vnf_click_masked(completed_click, replaced)))
                _vnf_publish_command_result(completed_click["nonce"], event, _vnf_client.push_event)
            completed_click = None
        _vnf_runtime._vnf_pending_click_action = None
        completion_nonce = (completed_click or {}).get("nonce")
        click_binding = _VNF_NATIVE_LIST_TYPE()
        binding_dispatched = _VNF_NATIVE_LIST_TYPE([False])
        binding_reported = _VNF_NATIVE_LIST_TYPE([False])
        binding_counts = _VNF_NATIVE_LIST_TYPE([None])
        target_hovered = activation is not None
        click_executed = False
        click_render_pending = False
        execution_scope = None
        retain_hover = False
        menu_entry = None  # Hover is not click/navigation execution.
        execution_error = False
        external_result = None
        advance_outcome = None
        external_urls = (activation.get("external_urls") if activation is not None else None)
        if external_urls is None:
            external_urls = _VNF_NATIVE_LIST_TYPE()

        def report_execution(success, error=None, reason=None, refused=False):
            # refused: a literal refusal reason, nothing ran unless
            # target activation already hovered or clicked the control.
            if binding_reported[0]:
                return
            binding_reported[0] = True
            try:
                if activation is not None and not (success and retain_hover):
                    _vnf_release_target_hover(activation, preserve_error=execution_error,
                                              external_urls=external_urls)
                if not success and getattr(_vnf_runtime, "target_hover_claim", None) is not None:
                    _vnf_leave_target_hover_claim(preserve_error=execution_error, external_urls=external_urls)
            finally:
                publish_execution(success, error, reason, refused)

        def publish_execution(success, error, reason, refused):
            if external_result and (target_hovered or external_urls):
                # A clean preflight at this stage cannot undo an earlier
                # hover or cleanup. Preserve all URLs and partial effects.
                for url in external_result["urls"]:
                    if url not in external_urls:
                        external_urls.append(url)
            private = False
            if external_result or external_urls or retain_hover or reason == "native_exception":
                private = _vnf_click_masked(completed_click, activation)
            if reason == "native_exception":
                # Cleanup can still mask the form. Wait until it has
                # finished before deciding whether to format the error.
                if private:
                    _vnf_exception.masked_callback = True
                error = ("The action on the masked form did not complete."
                         if private else _vnf_text(error))
            link_result = _vnf_observed_external_result(external_urls, external_result, error,
                masked=private)
            if success and retain_hover and activation is not None:
                _vnf_runtime.target_hover_claim = activation
            assessment = click_binding[-1] if binding_dispatched[0] and click_binding else None
            counts = (binding_counts[0] if binding_counts[0] is not None
                      else _vnf_count_binding_outcome(reason=reason)
                      if reason in ("binding_changed", "binding_unproven") else None)
            if completed_click is not None and not click_executed and success and link_result is None:
                success = False
                reason = "target_hover_ended_interaction"
                error = "The target's hover action ended the interaction before its click ran."
            if (success and click_executed and execution_error and native_command is None
                    and not is_back
                    and completed_click is not None and completed_click.get("records_choice")):
                # The clicked row was one of a called screen's choices, or
                # an adapter-declared decision, when the act was accepted,
                # and it ended the interaction (a
                # returned value or a jump; an in-place update did not).
                # Also over an active menu (a chooser's Done over a hidden
                # menu): a menu pick it records itself names the same
                # statement, and recording is once per statement.
                record_rewind_point = globals().get("_vnf_record_choice_rollback_point")
                if record_rewind_point is not None:
                    _vnf_engine_entry(record_rewind_point)
            if (success and native_command is not None
                    and native_command.get("kind") in ("advance", "rollforward")):
                _vnf_release_rewind_hold(rewind_hold)
            if success and native_command is not None and native_command.get("kind") == "advance":
                _vnf_note_shim_advance(native_command["advance_context"], native_command["advance_timeline"])
            if not success and native_command is not None and native_command.get("kind") == "rollforward":
                _vnf_runtime.rollforward_resume_pending = False
            if native_command is not None:
                command_fields = dict(link_result or {})
                if native_command.get("kind") == "located_click":
                    command_fields = dict(dict(click_executed=click_executed,
                        execution_applied=click_executed or target_hovered, target_hovered=target_hovered), **command_fields)
                    if target_hovered and not click_executed and not success:
                        command_fields.update(mutation_may_have_applied=True, retry_safe=False)
                    if reason == "click_outcome_unconfirmed":
                        command_fields.update(mutation_may_have_applied=True, retry_safe=False,
                                              outcome_unconfirmed=True)
                    if reason is not None:
                        command_fields["reason"] = reason
                elif reason is not None:
                    command_fields["reason"] = reason
                if refused and not success and not (click_executed or target_hovered):
                    command_fields["execution_applied"] = False
                command_error = command_fields.pop("error", error)
                _vnf_finish_native_command(success, command_error, **command_fields)
            if is_back and _vnf_runtime._vnf_back_pending is back_state:
                if success:
                    back_state["phase"] = "executed"
                else:
                    _vnf_publish_back_result(False, error, reason=reason or "back_not_completed")
            if completed_click and completed_click.get("screen_option") is not None:
                _vnf_runtime._vnf_last_visible_scrape_hash = None
                if success and click_executed and not link_result:
                    label = completed_click["option_label"]
                    _vnf_autoskip.just_skipped = True
                    _vnf_autoskip.last_label = label
                    _vnf_autoskip.last_text = _vnf_current_autoskip_text()
                    _vnf_client.push_event(dict(type="auto_skipped", label=label, delay=0))
            if completion_nonce:
                receipt = _vnf_receipt(command="act",
                    nonce=completion_nonce, success=success, execution_pending=False,
                    error=error, reason=reason)
                if reason is None:
                    receipt.pop("reason", None)  # Keep the optional field absent on success.
                timer_locator = completed_click.get("native_locator")
                if (timer_locator is not None and len(timer_locator) == 15
                        and timer_locator[14] and timer_locator[14][0] == "timed_choice"
                        and timer_locator[14][1]["released"]):
                    receipt.update(timer_released=timer_locator[14][1]["id"],
                        message="The countdown is running. Wait for the game's timeout outcome.")
                if completed_click.get("adjustment") is not None:
                    receipt.update(completed_click["adjustment"])
                    receipt["execution_applied"] = click_executed
                    if not click_render_pending:
                        receipt["readback_status"] = "unavailable"
                        receipt["readback_reason"] = "interaction_ended" if success else "execution_failed"
                if refused and not success and not (click_executed or target_hovered):
                    receipt["execution_applied"] = False
                if reason == "click_outcome_unconfirmed":
                    receipt.update(execution_applied=True, mutation_may_have_applied=True,
                                   outcome_unconfirmed=True, retry_safe=False)
                if assessment is not None:
                    receipt["binding_validation"] = assessment
                if assessment is not None or reason in ("binding_changed", "binding_unproven"):
                    receipt["binding_counts"] = counts
                if click_render_pending:
                    receipt["click_render_pending"] = True
                if click_executed:
                    receipt["click_executed"] = True
                if target_hovered:
                    receipt["target_hovered"] = True
                    receipt["click_executed"] = click_executed
                    if not success and not click_executed:
                        # The target's hover actions ran, whatever the
                        # reason says: never a nothing-ran refusal.
                        receipt.update(mutation_may_have_applied=True, retry_safe=False)
                if link_result is not None:
                    receipt.update(link_result)
                _vnf_complete_click(menu_entry, receipt)
        # Clear pending_click too — native path succeeded, no need for fallback.
        _vnf_runtime._vnf_pending_click = None
        if activation_error == "hyperlink_frame_timeout":
            report_execution(False, "Target activation did not yield a current interaction frame; click not executed.",
                             reason="hyperlink_frame_timeout", refused=True)
            return
        if activation_error is not None:
            # not refused: target activation already ran the hover.
            report_execution(False, "Target activation did not yield a current interaction frame; click not executed.",
                             reason=activation_error)
            return
        click_screen_owner = _VNF_NATIVE_LIST_TYPE()
        click_widgets = _VNF_NATIVE_LIST_TYPE()
        if completed_click is not None:
            option = completed_click.get("screen_option")
            if option is not None and not _vnf_engine_entry(_vnf_scrape_visible_screens,
                                                           force=True, verify_option=option):
                report_execution(False, "The sole screen option changed before it could run.",
                                 reason="interaction_not_current", refused=True)
                return
            if completed_click.get("interaction_owner") != _vnf_context_token():
                report_execution(False, "The interaction changed before the click. Nothing was clicked; read state again.",
                                 reason="interaction_not_current", refused=True)
                return
            refusal = []
            act = _vnf_live_button_action(act, completed_click.get("screen"),
                                          completed_click.get("native_locator"), refusal=refusal,
                                          screen_owner=click_screen_owner, binding_assessment=click_binding,
                                          live_widget=click_widgets)
            if act is None:
                live_refusal = refusal[0] if refusal else "control_unavailable"
                report_execution(False,
                    u"The selected action was not executed: {}. Highlighting may have changed the screen. {}".format(
                        "its binding changed" if live_refusal == "binding_changed" else
                        "its binding could not be proven" if live_refusal == "binding_unproven" else
                        "the control changed or is no longer visible and sensitive",
                        "Re-read state before another action; if this repeats, this control needs binding support."
                        if live_refusal == "binding_unproven" else "Re-read state and choose again."),
                    reason=live_refusal, refused=True)  # A live check refused it; hover may have run.
                return
            if activation is not None and (not _vnf_target_activation_current(activation)
                    or click_screen_owner[0] is not activation["owner"]):
                # not refused: target activation already ran the hover.
                report_execution(False, "Target activation changed the native owner; click not executed.",
                                 reason="target_activation_changed")
                return
        if completed_click is not None:
            _vnf_click_masked(completed_click, activation, (click_screen_owner[0], click_widgets[0]))
            try:
                urls = _vnf_external_action_urls(act)
            except ValueError as exc:
                report_execution(False, _vnf_text(exc), reason="invalid_external_url", refused=True)
                return
            if urls and getattr(vnf_player, "external_links", "return") != "open":
                external_result = _VNFExternalLinkReturned(urls).result
                report_execution(True)
                return
            roll_forward = getattr(getattr(renpy, "store", None), "RollForward", None)
            if (isinstance(roll_forward, _vnf_bi_type) and _vnf_bi_any(
                    isinstance(part, roll_forward) for part in _vnf_choice_action_parts(act))):
                # The game's own Forward button replays as replay() does;
                # its menu check applies, not the key override.
                refusal = _vnf_replay_refusal(screen_override=False)
                if refusal is not None:
                    report_execution(False, refusal["error"], reason=refusal["reason"], refused=True)
                    return
        _vnf_runtime._vnf_last_shim_action_time = _vnf_clock()
        # Mark as shim-resolved so the menu wrapper (if triggered by
        # this action) doesn't tag it as a user click.
        _vnf_shim_resolved_flag[0] = True
        _click_menu = _vnf_current_menu_context[0]
        if native_command is not None and native_command.get("kind") in ("rollforward", "rollback"):
            # Intent belongs to the executing action, never an armed or
            # replaced queue entry. RollbackLog.begin clears the engine's
            # rolled_forward flag before our next interaction callback.
            _vnf_runtime.rollforward_resume_pending = native_command.get("kind") == "rollforward"
        if native_command is not None and native_command.get("kind") == "rollback":
            # The rollback that runs now hands its command (which names
            # the landing) to the landing.
            _vnf_runtime.rewind_nonce = native_command.get("nonce")
        try:
            if native_command is not None:
                native_command["phase"] = "executing"
            # renpy.run is not exported before 6.99.9; the behavior
            # module's run exists on every supported engine.
            if completed_click is not None:
                widget = click_widgets[0]
                if activation is not None:
                    activation["widget"] = widget  # Rebuilt native focus may now own it.
                key_click = (_vnf_input_type(widget) in ("Keymap", "Bar") or
                    (completed_click.get("native_locator") is not None
                     and len(completed_click["native_locator"]) == 15
                     and completed_click["native_locator"][14]
                     and completed_click["native_locator"][14][0] in ("hyperlink", "timed_choice", "drag_click")))
                drag_click = (completed_click.get("native_locator") is not None
                    and len(completed_click["native_locator"]) == 15
                    and completed_click["native_locator"][14]
                    and completed_click["native_locator"][14][0] == "drag_click")
                hovered = None if key_click else getattr(widget, "hovered", None)
                if activation is None and getattr(renpy.display.focus, "get_focused", lambda: None)() is widget:
                    hovered = None  # Native focus has already run this hover.
                if (hovered is not None and activation is None
                        and getattr(_vnf_runtime, "target_hover_claim", None) is not None):
                    _vnf_leave_target_hover_claim(external_urls=external_urls, click=completed_click)
                    # Unhover is game code: re-resolve every target fact,
                    # retaining the original locator's binding evidence.
                    _reasons = _VNF_NATIVE_LIST_TYPE()
                    click_screen_owner = _VNF_NATIVE_LIST_TYPE()
                    click_widgets = _VNF_NATIVE_LIST_TYPE()
                    act = _vnf_live_button_action(act, completed_click.get("screen"),
                        completed_click.get("native_locator"), refusal=_reasons,
                        screen_owner=click_screen_owner, binding_assessment=click_binding,
                        live_widget=click_widgets)
                    if act is None:
                        # not refused: leaving the previous hover ran the game's unhover.
                        report_execution(False, "The selected target changed while leaving the previous hover; click not executed.",
                            reason=_reasons[0] if _reasons else "control_unavailable")
                        return
                    widget = click_widgets[0]
                    hovered = getattr(widget, "hovered", None)
                    if getattr(renpy.display.focus, "get_focused", lambda: None)() is widget:
                        hovered = None
                hover_result = None
                focus_plan, focus_error = ((None, None) if key_click else _vnf_prepare_focus_actions(
                    [hovered, act] if activation is None else act, widget, click_screen_owner[0]))
                if focus_error is not None:
                    # not refused: it can follow the game's unhover of a previous claim.
                    report_execution(False, "The selected target has no unique current rendered focus rectangle; click not executed.",
                                     reason="target_focus_unavailable")
                    return
                if hovered is not None and activation is None:
                    urls = _vnf_external_action_urls(hovered)
                    if urls and getattr(vnf_player, "external_links", "return") != "open":
                        raise _VNFExternalLinkReturned(urls)
                    activation = _vnf_click_scope(click_screen_owner[0], completion_nonce)
                    activation.update(widget=widget, hovered=hovered, external_urls=external_urls,
                        masked_form=completed_click.get("masked_form"),
                        focus_name=getattr(widget, "full_focus_name", None),
                        unhovered=getattr(widget, "unhovered", None), hover_owned=False,
                        deadline=_vnf_time_monotonic() + 5.0)
                    # Intentional activation only. Viewer feedback remains
                    # passive; never focus/unfocus a widget or warp the mouse.
                    target_hovered = True
                    activation["hover_owned"] = True
                    hover_result = _vnf_run_button_action(hovered, click_screen_owner[0], focus_plan,
                                                        external_urls=external_urls)
                    _vnf_click_masked(completed_click, activation)
                    if focus_plan is not None and focus_plan["error"] is not None:
                        # not refused: the hover ran.
                        report_execution(False, "Focus geometry became unavailable during target activation; hover effects may have run, click not executed.",
                                         reason="target_focus_unavailable")
                        return
                    if (not _vnf_target_activation_current(activation)
                            or _vnf_runtime._vnf_native_action_queue is not None):
                        # not refused: the hover ran.
                        report_execution(False, "Target activation changed the native interaction; click not executed.",
                                         reason="target_activation_changed")
                        return
                    if hover_result is None:
                        # SDK setters only request a later screen rebuild.
                        # Keep original evidence through that rebuild; never
                        # turn the resulting action into a new selection.
                        metadata = _VNF_NATIVE_DICT_TYPE(completed_click)
                        label = metadata.pop("label", "")
                        screen = metadata.pop("screen", None)
                        metadata["_target_activation"] = activation
                        _vnf_queue_native_click(act, label, screen, **metadata)
                        if native_command is not None and native_command.get("kind") == "located_click":
                            # This is the same owned click revalidated after
                            # hover, not replacement by another producer.
                            native_command["action"] = act
                            native_command["phase"] = "queued"
                        renpy.restart_interaction()
                        return
                own_event = None
                alternate_event = False
                if hover_result is None and (drag_click or (not key_click and _vnf_button_event_overridden(widget))):
                    own_event = _vnf_click_root_target(widget, click_screen_owner[0])
                    if own_event is None:
                        # not refused: a hover or the game's unhover may have run first.
                        report_execution(False, "The selected control handles clicks itself and has no unique "
                                                "drawn position to click; click not executed.",
                                         reason="target_focus_unavailable")
                        return
                    locator = completed_click.get("native_locator")
                    if locator and len(locator) == 15 and locator[14] and locator[14][0] == "alternate":
                        # Only send a right click if the engine still maps it to
                        # the alternate, without an earlier primary activation.
                        try:
                            behavior = renpy.display.behavior
                            pg = behavior.pygame
                            press = pg.event.Event(pg.MOUSEBUTTONDOWN, button=3, pos=(0, 0), mod=0)
                            release = pg.event.Event(pg.MOUSEBUTTONUP, button=3, pos=(0, 0), mod=0)
                            # Button.event checks widget shortcuts and its local
                            # keymap before the standard alternate binding.
                            primary = getattr(widget, "keysym", None)
                            alternate = getattr(widget, "alternate_keysym", None)
                            local_keys = getattr(widget, "keymap", None) or {}
                            alternate_event = (behavior.map_event(press, "button_alternate_ignore")
                                and behavior.map_event(release, "button_alternate")
                                and not behavior.map_event(press, "button_select")
                                and not behavior.map_event(release, "button_select")
                                and not behavior.map_event(release, "button_ignore")
                                and not behavior.map_event(release, "button_alternate_ignore")
                                and not (primary is not None and (behavior.map_event(press, primary)
                                         or behavior.map_event(release, primary)))
                                and not (alternate is not None and behavior.map_event(press, alternate))
                                and not _vnf_bi_any(behavior.map_event(ev, key)
                                                    for key in local_keys for ev in (press, release)))
                        except Exception:
                            alternate_event = False
                        if not alternate_event:
                            # not refused: a hover may already have run.
                            report_execution(False, "Cannot verify the right-click mapping; click not executed.",
                                             reason="target_activation_changed")
                            return
                if hover_result is not None:
                    rv = hover_result  # Native hover ended the interaction.
                else:
                    execution_scope = _vnf_click_scope(click_screen_owner[0], completion_nonce)
                    if execution_scope is not None:
                        execution_scope["story_motion_before"] = _vnf_story_motion_state()
                    click_executed = True
                    menu_entry = _vnf_begin_native_menu_entry(act, completion_nonce)
                    binding_dispatched[0] = True
                    binding_counts[0] = _vnf_count_binding_outcome(click_binding[-1])
                    if menu_entry is not None:
                        menu_entry["binding_validation"] = click_binding[-1]
                        menu_entry["binding_counts"] = binding_counts[0]
                    if own_event is not None:
                        def dispatch_click():
                            if alternate_event:
                                return _vnf_click_through_root(widget, own_event, button=3)
                            return _vnf_click_through_root(widget, own_event)
                        down, up, rv = _vnf_run_button_action(dispatch_click, click_screen_owner[0],
                                                              external_urls=external_urls)
                        if rv is None and not up and not down:
                            # The widget's own event() declined the click
                            # (hit test, grab, its own rule): nothing ran.
                            click_executed = False
                            # not refused: the click reached the control's own handler.
                            report_execution(False, "The control did not take the click; nothing "
                                                    "happened. Read state before acting again.",
                                             reason="click_not_taken")
                            return
                        if rv is None and not up:
                            # It took the press but not the release: a
                            # no-op ignore or an action on press, unknown.
                            # not refused: the press was delivered.
                            report_execution(False, "The control took the press but not the release, "
                                                    "so the click's outcome is unknown: the game may "
                                                    "have acted on the press. Read state before acting "
                                                    "again; do not simply repeat this click.",
                                             reason="click_outcome_unconfirmed")
                            return
                    else:
                        rv = _vnf_run_button_action(act, click_screen_owner[0], focus_plan,
                                                    activate_widget=widget, external_urls=external_urls)
                    _click_locator = completed_click.get("native_locator")
                    if (_click_locator is not None and len(_click_locator) == 15 and _click_locator[14]
                            and _click_locator[14][0] == "native_dismiss"
                            and rv is _VNF_NATIVE_DISMISS_STALE):
                        # The route stopped being current or mapped before
                        # the consumer was called: nothing ran.
                        click_executed = False
                        report_execution(False, "The interaction changed before the click. Nothing was "
                                                "clicked; read state again.",
                                         reason="interaction_not_current", refused=True)
                        return
                    if (_click_locator is not None and len(_click_locator) == 15 and _click_locator[14]
                            and _click_locator[14][0] == "native_dismiss"
                            and rv is not True):
                        # not refused: the handler ran.
                        report_execution(False, "The native handler did not dismiss this interaction.",
                                         reason="dismissal_declined")
                        return
                    if focus_plan is not None and focus_plan["error"] is not None:
                        # not refused: the action sequence began.
                        report_execution(False, "Focus geometry became unavailable after the action sequence began; earlier actions may have run.",
                                         reason="target_focus_unavailable")
                        return
            elif native_command is not None and native_command.get("kind") == "advance":
                advance_outcome, rv = _vnf_deliver_advance(act, external_urls=external_urls)
            else:
                menu_entry = _vnf_begin_native_menu_entry(act, completion_nonce)
                rv = _vnf_run_agent_action(act, external_urls=external_urls)
        except _VNFExternalLinkReturned as returned:
            external_result = returned.result
            report_execution(True)
            return
        except renpy.game.JumpOutException as _joe:
            # Start()/ShowMenu() etc. raise JumpOutException to exit the
            # current context. call/invoke_in_new_context handles it,
            # including nested in-game menus. The root cannot do so.
            if getattr(renpy.store, "main_menu", False) or len(renpy.game.contexts) > 1:
                execution_error = True
                _vnf_leave_target_hover_claim(preserve_error=True, external_urls=external_urls)
                report_execution(True)
                raise  # The owning nested context handles the transfer.
            _label = ("[masked]" if _vnf_click_masked(completed_click, activation)
                      else _joe.args[0] if _joe.args else "?")
            _vnf_log(u"Suppressed JumpOutException({}) — not safe during gameplay".format(_label))
            if is_back:
                # not refused: the action ran and jumped.
                report_execution(False, "Back requires an unsafe context jump.",
                                 reason="context_jump_unsafe")
                return
            # not refused: the action ran and jumped.
            report_execution(False,
                u"Button requires context jump ({}); not safe during gameplay".format(_label),
                reason="context_jump_unsafe")
            return
        except (_vnf_EndInteraction,) + _VNF_CONTROL_EXCEPTIONS as exc:
            execution_error = True
            if _vnf_bi_type(exc).__name__ in ("JumpException", "CallException"):
                # These transfers have not replaced the native context yet.
                # Pair a prior staged hover while its owner is still live;
                # restored/replaced scopes remain guarded by the helper.
                _vnf_leave_target_hover_claim(preserve_error=True, external_urls=external_urls)
            if not _vnf_native_exit_ran(exc):
                # not refused: the action ran and was interrupted.
                report_execution(False, _vnf_native_exit_reason(
                    exc, "Native action was interrupted before confirmation."),
                    reason="native_action_interrupted")
            elif (is_back and not isinstance(exc, _vnf_EndInteraction)
                    and exc.__class__.__name__ != "JumpException"):
                # not refused: the action ran and was interrupted.
                report_execution(False, "Back was cancelled by native control flow.",
                                 reason="native_action_interrupted")
            else:
                report_execution(True)
            raise
        except _VNF_LOAD_SUCCESS_EXCEPTIONS:
            execution_error = True
            # R8 loads leave the interaction via a BaseException outside
            # CONTROL_EXCEPTIONS. Confirm before after-load changes epochs.
            report_execution(True)
            raise
        except Exception as exc:
            execution_error = True
            # not refused: the action raised after it ran.
            report_execution(False, exc, reason="native_exception")
            raise
        except BaseException as exc:
            execution_error = True
            # Ren'Py 8 leaves some of its own control flow out of
            # CONTROL_EXCEPTIONS: a successful rollback raises
            # RollbackException, a restart RestartContext/RestartTopContext,
            # a load UnfreezeException. Those mean the action ran. Match by
            # name: the classes move between modules across versions.
            if _vnf_native_exit_ran(exc):
                report_execution(True)
            else:
                # not refused: the action ran and was interrupted.
                report_execution(False, _vnf_native_exit_reason(
                    exc, "Native action was interrupted before confirmation."),
                    reason="native_action_interrupted")
            raise
        finally:
            if menu_entry is not None:
                _vnf_finish_native_menu_entry(menu_entry, preserve_error=execution_error)
        if advance_outcome == "taken":
            # not refused: the game took the click.
            report_execution(False, _vnf_guidance(
                u"The game took the click without continuing the story: one of its screens "
                u"handles this dismissal itself. Read the screen, then wait or <use act()> "
                u"on one of its controls."), reason="dismissal_taken_by_game")
            return
        if advance_outcome == "unbound":
            report_execution(False, "This game binds nothing to dismiss right now, so "
                                    "nothing can advance this line. Read the "
                                    "screen; it may continue by itself or offer a control.",
                             reason="dismiss_unbound", refused=True)
            return
        if advance_outcome == "unsupported":
            report_execution(False, "This game binds dismiss only to inputs advance cannot "
                                    "send the way a player would (such as a joystick), so "
                                    "nothing was pressed. Read the screen; it may continue "
                                    "by itself or offer a control.",
                             reason="dismiss_unsupported", refused=True)
            return
        if advance_outcome == "no_frame":
            report_execution(False, "The game did not draw this interaction in time; "
                                    "nothing advanced. Read state and try again.",
                             reason="advance_frame_unavailable", refused=True)
            return
        # Actions like Return resolve interactions by returning a
        # value.  When fired from a screen timer the value would be
        # silently discarded, so propagate it explicitly.
        if rv is None and native_command is not None and native_command.get("kind") == "rollforward":
            # History/context can change after admission. Native None means
            # no roll-forward occurred; keep the restored-interaction hold.
            report_execution(False, "The game declined the roll-forward: no "
                                    "checkpoint is available in this interaction. Nothing was replayed.",
                             reason="no_roll_forward", refused=True)
            return
        if rv is not None:
            _vnf_engine_entry(_vnf_record_menu_click, _click_menu, act, rv,
                              (completed_click or {}).get("label"))
            try:
                if getattr(_vnf_runtime, "target_hover_claim", None) is not None:
                    _vnf_leave_target_hover_claim(external_urls=external_urls, click=completed_click)
                renpy.end_interaction(rv)
            except (_vnf_EndInteraction,) + _VNF_CONTROL_EXCEPTIONS:
                execution_error = True
                report_execution(True)
                raise
            except Exception as exc:
                execution_error = True
                # not refused: the action raised after it ran.
                report_execution(False, exc, reason="native_exception")
                raise
            report_execution(True)
        elif (completed_click and completed_click.get("navigation_nonce")):
            # The initial act receipt precedes execution. Only a normal
            # return proves this synchronous navigation actually finished.
            already_completed = menu_entry is not None and menu_entry["completion"] != "pending"
            report_execution(True)
            if not already_completed:
                _vnf_client.push_event(dict(type="navigation_completed",
                    nonce=completed_click["navigation_nonce"]))
        elif native_command is not None and native_command.get("kind") == "rollback":
            _vnf_runtime.rewind_nonce = None
            # A rollback that happens always leaves by an exception
            # (RollbackException / RestartTopContext). Returning normally
            # means the engine declined: on 6.99/7.x can_rollback() only
            # checks the log's limit, and log.rollback() then prints
            # "Not rolling back" and returns.
            report_execution(False, "The game declined the rollback: there is no "
                                    "earlier checkpoint it can return to. Nothing was rolled back.",
                             reason="no_checkpoint_yet", refused=True)
        else:
            if (completed_click is not None and completion_nonce and click_executed and not external_urls
                    and not (menu_entry is not None and menu_entry["completion"] != "pending")):
                retain_hover = activation is not None and _vnf_click_scope_current(activation)
                stage = execution_scope
                if stage is not None and _vnf_click_scope_current(stage):
                    stage["focus"] = renpy.display.focus.focus_list
                    stage["moves_story"] = (_vnf_action_moves_story(act)
                                            or _vnf_click_started_story_motion(stage))
                    if completed_click.get("adjustment") is not None:
                        stage["adjustment"] = completed_click["adjustment"]
                        stage["adjustment_locator"] = completed_click["native_locator"]
                    _vnf_runtime.click_render_pending = stage
                    click_render_pending = True
            report_execution(True)
            if click_render_pending:
                renpy.restart_interaction()
# Observation delay lives on _vnf_request (instance of _VNFRequestState).
# Context identity belongs to the live interaction, not the saved timeline.

# State for button observation delay (Feature 2: click highlighting).
_vnf_runtime._vnf_button_observation_start = None
_vnf_runtime._vnf_button_observation_target = None   # (widget, action, label, screen, navigation_nonce, nonce, locator, context, records_choice, masked_form)
_vnf_runtime._vnf_button_observation_focus_applied = False

# State for pre_resolve step sequences (Feature 3).
# Dict: value_map_idx -> list of step dicts.
_vnf_runtime._vnf_choice_pre_resolve_steps = _VNF_NATIVE_DICT_TYPE()
# Pre-resolve execution state → _vnf_preresolve (instance of _VNFPreResolveState)

def _vnf_bind_menu_setup(menu, pre_sets=None, pre_resolve=None):
    """Give a menu record its own choice setup and make it the live one.

    The record owns pre_sets / pre_resolve_steps, so a suspended menu
    keeps its setup while a nested menu builds new dicts. The runtime
    names stay the current menu's binding, read by the resolver.
    """
    pre_sets = _VNF_NATIVE_DICT_TYPE() if pre_sets is None else pre_sets
    pre_resolve = _VNF_NATIVE_DICT_TYPE() if pre_resolve is None else pre_resolve
    if menu is not None:
        menu["choice_pre_sets"] = pre_sets
        menu["choice_pre_resolve_steps"] = pre_resolve
    _vnf_runtime._vnf_choice_pre_sets = pre_sets
    _vnf_runtime._vnf_choice_pre_resolve_steps = pre_resolve

# Monkey-patch Ren'Py's infinite-loop detector.
# In developer mode, check_infinite_loop() clamps il_time to now+60
# after every 1000 statements, and not_infinite_loop() can only reset
# during interact().  After a Jump from a shim action, the game can
# execute a long chain of non-interactive statements (conditionals,
# scene transitions) where periodic callbacks don't fire, and the
# 60s deadline can expire. Keep the engine's guard authoritative, and
# optionally add diagnostics for long non-interactive execution.
_vnf_cil_orig = _vnf_save_original("check_infinite_loop", renpy.execution, "check_infinite_loop")
_vnf_loop_check_count = _VNF_NATIVE_LIST_TYPE([0])       # statements since last interact
_vnf_loop_last_interact = _VNF_NATIVE_LIST_TYPE([None])  # elapsed time of last interact
_vnf_loop_warned = _VNF_NATIVE_LIST_TYPE([False])        # already warned for this spin

def _vnf_patched_check_infinite_loop():
    # When the shim is disabled, stay inert: delegate to Ren'Py's
    # own infinite-loop protection instead of suppressing it.
    try:
        _vnf_cil_enabled = bool(vnf_player.enabled)
    except Exception:
        _vnf_cil_enabled = False
    if not _vnf_cil_enabled:
        # Resolve the original from the sys registry at CALL time using
        # ONLY builtins. During Shift+R, Ren'Py wipes the store before
        # re-running init, but renpy.execution.check_infinite_loop still
        # points at this function — so every global lookup here (including
        # _vnf_cil_orig and _vnf_sys_mod) raises NameError. That NameError
        # surfaced during script load, left init_system_styles unset and
        # killed the process, which is why Shift+R "did nothing" with the
        # shim installed: the game died instead of reloading.
        try:
            _cil_reg = getattr(__import__("sys"), "_vnf_patch_originals", None)
            _cil_orig = _cil_reg.get("check_infinite_loop") if _cil_reg else None
        except Exception:
            _cil_orig = None
        if _cil_orig is not None:
            _cil_orig()
        return
    _vnf_cil_orig()
    # Guard: during Shift+R reload the patched function persists
    # but module-level state variables are wiped before re-init.
    try:
        _vnf_loop_check_count[0] += 1
    except (NameError, IndexError):
        return

    # If several batches (1000 statements each) have run since the
    # last interact callback, we're likely in a real non-interactive loop.
    if (_vnf_loop_check_count[0] % 1000 or _vnf_loop_check_count[0] < 5000
            or _vnf_loop_warned[0] or _vnf_loop_last_interact[0] is None):
        return
    now = _vnf_clock()
    if now - _vnf_loop_last_interact[0] >= 10.0:
        _vnf_loop_warned[0] = True
        elapsed = now - _vnf_loop_last_interact[0]
        # A log line must never raise into the statement the game is
        # running. Python 2 hands back source lines as raw bytes.
        try:
            try:
                ctx_current = renpy.game.context().current
            except Exception:
                ctx_current = "?"
            # Find the game script frame (game/*.rpy) in the call stack.
            import traceback as _tb
            game_frame = u""
            for f in _tb.format_stack():
                f = _vnf_text(f)
                if u"game/" in f and u".rpy" in f:
                    game_frame = f.strip()
            renpy.write_log(u"[vnflight] WARNING: possible infinite loop detected "
                            u"({} batches, {:.1f}s since last interact). "
                            u"Current node: {}. Location: {}".format(
                                _vnf_loop_check_count[0] // 1000, elapsed, _vnf_text(ctx_current), game_frame))
        except Exception:
            pass

def _vnf_reset_loop_counter():
    """Called from interact callbacks to reset the loop detector."""
    import time as _vnf_time
    _vnf_loop_check_count[0] = 0
    _vnf_loop_last_interact[0] = _vnf_clock()
    _vnf_loop_warned[0] = False

_vnf_reset_loop_counter = _vnf_observer_hook(_vnf_reset_loop_counter)
if not _vnf_is_renpy6:
    renpy.execution.check_infinite_loop = _vnf_patched_check_infinite_loop
# Register the reset as an interact callback so it fires on every interact().
if not _vnf_is_renpy6:
    _vnf_register_engine_callback("interact_callbacks", _vnf_reset_loop_counter)


# Diagnostic: log when full_restart is called so we can trace unexpected
# returns to main menu.
_vnf_orig_full_restart = _vnf_save_original("full_restart", renpy.exports, "full_restart")

def _vnf_main_menu_executing():
    """True when a MainMenu action instance is a caller of this restart."""
    main_menu = getattr(getattr(renpy, "store", None), "MainMenu", None)
    if not isinstance(main_menu, _vnf_bi_type):
        return False
    try:
        frame = _vnf_sys_mod._getframe(1)
    except Exception:
        return False
    depth = 0
    while frame is not None and depth < 32:
        if isinstance(frame.f_locals.get("self"), main_menu):
            return True
        frame = frame.f_back
        depth += 1
    return False

def _vnf_diag_full_restart(*args, **kwargs):
    previous_attribution = getattr(_vnf_runtime, "_vnf_agent_title_return", False)
    if (vnf_player.enabled and getattr(_vnf_runtime, "agent_action_depth", 0)
            and getattr(_vnf_runtime, "agent_action_scope", None)
                is getattr(_vnf_runtime, "native_dismiss_scope", None)
            and _vnf_main_menu_executing()):
        # The engine's MainMenu action, run by the agent's own act, is the
        # caller performing this restart: the coming title transition is
        # the agent leaving, never an ending. A game-owned final action
        # (even one listed before an unreachable MainMenu) is not this.
        _vnf_runtime._vnf_agent_title_return = True
    _vnf_engine_entry(_vnf_cancel_button_observation, "full restart")
    _vnf_engine_entry(_vnf_cancel_unexecuted_native_actions, "full restart")
    if vnf_player.enabled and getattr(vnf_player, "debug", False):
        import traceback as _tb_mod
        frames = "".join(_tb_mod.format_stack())
        label = args[1] if len(args) > 1 else kwargs.get("label", "_invoke_main_menu")
        target = args[2] if len(args) > 2 else kwargs.get("target", "_main_menu")
        renpy.write_log(u"[vnflight] DIAG: full_restart called. label={}, target={}. Stack:\n{}".format(
            label, target, frames))
    try:
        return _vnf_orig_full_restart(*args, **kwargs)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        # The restart failed normally (e.g. saving the quit slot): no
        # title transition follows, so its attribution must not linger.
        _vnf_runtime._vnf_agent_title_return = previous_attribution
        raise

_vnf_diag_full_restart = _VNFPublicCallable(_vnf_diag_full_restart, "renpy.full_restart", _vnf_orig_full_restart)
renpy.exports.full_restart = _vnf_diag_full_restart
renpy.full_restart = _vnf_diag_full_restart

# Game-state variable names to include in fallthrough diagnostics.
# Mods register their game's interesting variables via
# _vnf_set_diag_state_vars; the universal shim logs none by default.
_vnf_runtime._vnf_diag_state_vars = _VNF_NATIVE_LIST_TYPE()

def _vnf_set_diag_state_vars(names):
    _vnf_runtime._vnf_diag_state_vars = _VNF_NATIVE_LIST_TYPE(names or ())

# Diagnostic: log when the execution context returns normally
# (= script fell through / label exhausted with no return destination).
_vnf_orig_run_context = _vnf_save_original("run_context", renpy.execution, "run_context")

def _vnf_diag_run_context(top):
    if not (vnf_player.enabled and getattr(vnf_player, "debug", False)):
        return _vnf_orig_run_context(top)
    # Enable line logging so we can see the last statements before
    # fallthrough.  Debug-only: line_log accumulates an entry per
    # executed statement for the whole session, which is real
    # memory on multi-day runs — and a disabled shim must not
    # change engine behavior at all.
    _want_line_log = False
    try:
        _want_line_log = bool(vnf_player.enabled and vnf_player.debug)
    except Exception:
        pass
    _old_line_log = getattr(renpy.config, "line_log", False)
    if _want_line_log and hasattr(renpy.config, "line_log"):
        renpy.config.line_log = True
    try:
        rv = _vnf_orig_run_context(top)
        # If we get here, the script fell through without an exception.
        try:
            ctx = renpy.game.context()
            last_node = getattr(ctx, "current", "?")
            # Capture the last 2000 entries from the line log.
            # Capture the last 200 entries from the line log.
            line_log = getattr(ctx, "line_log", [])
            tail = line_log[-200:] if line_log else []
            log_entries = []
            for entry in tail:
                fn = getattr(entry, "filename", "?")
                ln = getattr(entry, "line", getattr(entry, "linenumber", "?"))
                node_type = _vnf_bi_type(getattr(entry, "node", None)).__name__
                abnormal = getattr(entry, "abnormal", False)
                log_entries.append(u"  {}:{} ({}{})".format(fn, ln, node_type, " abnormal" if abnormal else ""))
        except Exception as _diag_e:
            last_node = "?"
            log_entries = [u"(error capturing line log: {})".format(
                _vnf_text(_diag_e))]
        # Also capture key game state variables.  The list is
        # mod-provided (game-specific names don't belong in the
        # universal shim) — empty by default.
        _diag_vars = {}
        for _dv in _vnf_runtime._vnf_diag_state_vars:
            try:
                _diag_vars[_dv] = getattr(renpy.store, _dv, "<undef>")
            except Exception:
                _diag_vars[_dv] = "<error>"
        renpy.write_log("[vnflight] DIAG: run_context returned normally "
                        "(top={}, rv={}, last_node={}).\n"
                        "Game state: {}\n"
                        u"Last {} of {} statements:\n{}".format(
                            top, rv, last_node,
                            _diag_vars,
                            len(log_entries),
                            len(line_log) if line_log else 0,
                            "\n".join(log_entries)))
        return rv
    except Exception:
        raise
    finally:
        if hasattr(renpy.config, "line_log"):
            renpy.config.line_log = _old_line_log

if not _vnf_is_renpy6:
    renpy.execution.run_context = _vnf_reload_delegate(_vnf_diag_run_context, _vnf_orig_run_context)

def _vnf_poll_binding(client):
    return (client.slot_id, client._cfg.bridge_url,
            getattr(client._cfg, "shim_token", None))

def _vnf_poll_worker_current(worker):
    client = worker["client"]
    return (not worker["shutdown"].is_set()
        and not worker["retired"]
        and _vnf_runtime.poll_workers.get(worker["kind"]) is worker
        and globals().get("_vnf_client") is client
        and not getattr(client, "_closed", False)
        and _vnf_poll_binding(client) == worker["binding"])

def _vnf_close_poll_socket(worker):
    worker["wake"].set()
    with worker["lock"]:
        worker["retired"] = True
        connection = worker.get("socket")
        worker["socket"] = None
    if connection is not None:
        try:
            connection.shutdown(2)
        except Exception:
            pass
        try:
            connection.close()
        except Exception:
            pass

def _vnf_cancel_request_poll_io(worker, owner):
    # A successor keeps the process worker, but must not wait behind its
    # predecessor's negotiated network budget. Cancel only that exact I/O.
    with worker["lock"]:
        if worker.get("io_owner") is not owner:
            return
        worker["io_token"] = None
        worker["io_owner"] = None
        connection = worker.get("socket")
        worker["socket"] = None
    if connection is not None:
        try:
            connection.shutdown(2)
        except Exception:
            pass
        try:
            connection.close()
        except Exception:
            pass
    worker["wake"].set()

def _vnf_raw_poll_get(worker, path, params=None, request_owner=None):
    """Bounded acquisition only. No engine callback or live-client lookup."""
    import socket as poll_socket
    client, shutdown = worker["client"], worker["shutdown"]
    slot, bridge_url, token = worker["binding"]
    clock = _vnf_time_monotonic
    deadline = clock() + float(getattr(client, "command_poll_timeout", 2.0))
    url = _vnf_urlsplit(_vnf_native_str(bridge_url))
    scheme = url.scheme.lower()
    if slot is None:
        raise ValueError("Polling requires a registered slot")
    if scheme not in ("http", "https") or not _vnf_is_loopback_host((url.hostname or "").lower()):
        raise ValueError("The shim bridge must be a loopback HTTP endpoint")
    route = url.path.rstrip("/") + u"/{0}{1}".format(slot, path)
    if params:
        route += "?" + _vnf_urllib_parse.urlencode(params)
    # Native str on Python 2: a unicode host needs the idna codec, which
    # Ren'Py 6.99's stdlib lacks.
    route = _vnf_native_str(route)
    connection = None
    io_token = _VNF_NATIVE_OBJECT_TYPE()
    with worker["lock"]:
        if (shutdown.is_set() or worker["retired"]
                or (request_owner is not None
                    and not _vnf_request_poll_current(request_owner))):
            raise IOError("Polling owner changed")
        worker["io_token"] = io_token
        worker["io_owner"] = request_owner

    def remaining():
        if (shutdown.is_set() or worker["retired"]
                or worker.get("io_token") is not io_token):
            raise IOError("Polling stopped")
        budget = deadline - clock()
        if budget <= 0:
            raise poll_socket.timeout("Poll deadline expired")
        return budget

    def attach(sock):
        with worker["lock"]:
            stopped = (shutdown.is_set() or worker["retired"]
                       or worker.get("io_token") is not io_token)
            if not stopped:
                worker["socket"] = sock
        if stopped:
            sock.close()
            raise IOError("Polling stopped")

    try:
        # DNS is the platform resolver's boundary. Runtime acceptance uses
        # numeric loopback; no claim of interrupting a blocked DNS resolver.
        addresses = poll_socket.getaddrinfo(url.hostname,
            url.port or (443 if scheme == "https" else 80),
            0, poll_socket.SOCK_STREAM)
        last_error = None
        for family, kind, protocol, canonical, address in addresses:
            remaining()
            connection = poll_socket.socket(family, kind, protocol)
            attach(connection)  # Closeable before connect, not only recv.
            try:
                connection.settimeout(remaining())
                connection.connect(address)
                break
            except Exception as exc:
                last_error = exc
                with worker["lock"]:
                    if worker.get("socket") is connection:
                        worker["socket"] = None
                connection.close()
                connection = None
        if connection is None:
            raise last_error or IOError("No poll address")
        if scheme == "https":
            import ssl as poll_ssl
            connection.settimeout(remaining())
            connection = poll_ssl.create_default_context().wrap_socket(
                connection, server_hostname=url.hostname,
                do_handshake_on_connect=False)
            attach(connection)
            connection.settimeout(remaining())
            connection.do_handshake()
        headers = u"X-VNFlight-Shim-Protocol: {0}\r\n".format(_VNFLIGHT_SHIM_PROTOCOL_VERSION)
        if token:
            headers += u"X-VNFlight-Shim-Token: {0}\r\n".format(token)
        connection.settimeout(remaining())
        connection.sendall(u"GET {0} HTTP/1.0\r\nHost: {1}\r\n{2}\r\n".format(
            route, url.netloc, headers).encode("ascii"))
        chunks = _VNF_NATIVE_LIST_TYPE()
        while True:
            connection.settimeout(remaining())
            chunk = connection.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        remaining()
        response = b"".join(chunks)
        head, body = response.split(b"\r\n\r\n", 1)
        status = int(head.split(b"\r\n", 1)[0].split()[1])
        data = _vnf_json_module.loads(body.decode("utf-8")) if status == 200 and body else None
        return status, data
    finally:
        with worker["lock"]:
            if worker.get("socket") is connection:
                worker["socket"] = None
            if worker.get("io_token") is io_token:
                worker["io_token"] = None
                worker["io_owner"] = None
        if connection is not None:
            connection.close()

def _vnf_new_poll_worker(kind):
    worker = _VNF_NATIVE_DICT_TYPE(kind=kind, client=_vnf_client,
        binding=_vnf_poll_binding(_vnf_client), shutdown=_vnf_runtime.poll_shutdown,
        lock=_vnf_threading_module.RLock(), socket=None, thread=None,
        wake=_vnf_event(), retired=False)
    with _vnf_runtime.poll_lock:
        prior = _vnf_runtime.poll_workers.get(kind)
        _vnf_runtime.poll_workers[kind] = worker
    if prior is not None:
        _vnf_close_poll_socket(prior)
    return worker

def _vnf_start_poll_worker(kind):
    prior = _vnf_runtime.poll_workers.get(kind)
    if (prior is not None and _vnf_poll_worker_current(prior)
            and prior.get("thread") is not None and prior["thread"].is_alive()):
        return prior
    worker = _vnf_new_poll_worker(kind)
    target = _vnf_command_poll_worker if kind == "command" else _vnf_poll_worker
    thread = _vnf_thread(target=target, args=(worker,))
    thread.daemon = True
    worker["thread"] = thread
    thread.start()
    return worker

def _vnf_wait_poll_worker(worker, interval):
    # Activation wakes an idle process worker; shutdown still interrupts a
    # configured long cadence without waiting for another engine callback.
    deadline = _vnf_time_monotonic() + interval
    while not worker["shutdown"].is_set() and not worker["wake"].is_set():
        remaining = deadline - _vnf_time_monotonic()
        if remaining <= 0:
            break
        worker["shutdown"].wait(_vnf_bi_min(remaining, 0.1))
    worker["wake"].clear()

def _vnf_request_poll_current(owner):
    return (owner is not None and _vnf_runtime.request_poll_owner is owner
        and not owner["shutdown"].is_set()
        and owner["client"] is _vnf_client and not getattr(_vnf_client, "_closed", False)
        and owner["binding"] == _vnf_poll_binding(_vnf_client)
        and owner["token"] is getattr(_vnf_request, "poll_token", None)
        and owner["request_id"] == _vnf_request.request_id
        and owner["is_input"] == _vnf_request.is_input
        and owner["epoch"] is not None
        and owner["epoch"] is _vnf_runtime.command_poll_epoch
        and owner["timeline"] == _vnf_runtime.timeline_serial
        and owner["enabled_token"] is _vnf_runtime.poll_enabled_token)

def _vnf_retire_request_poll(clear_delivery=True, saved_poll=None):
    with _vnf_runtime.poll_lock:
        owner = _vnf_runtime.request_poll_owner
        if (saved_poll is not None and _vnf_request_poll_current(owner)
                and not owner["is_input"]):
            # Capture only a receipt already owned before retirement.
            # An in-flight GET is canceled normally and cannot fill this.
            action = owner["action"]
            queued = _vnf_request.received_action
            if (action is None and queued is not None
                    and queued.get("_vnf_request_token") is owner["token"]):
                action = queued
            if action is not None:
                saved_poll["mailbox"] = _VNF_NATIVE_DICT_TYPE(
                    action=_VNF_NATIVE_DICT_TYPE(action),
                    received_at=owner["received_at"], acquired=True)
                saved_poll["owner"] = owner
                _vnf_request.received_action = None
        _vnf_runtime.request_poll_owner = None
        _vnf_request.poll_token = _VNF_NATIVE_OBJECT_TYPE()
        _vnf_request.poll_deadline = 0.0
        _vnf_request.input_wakeup_after = 0.0
        if clear_delivery:
            _vnf_request.input_delivery = _VNF_NATIVE_DICT_TYPE()
    worker = _vnf_runtime.poll_workers.get("action")
    if worker is not None and owner is not None:
        _vnf_cancel_request_poll_io(worker, owner)

def _vnf_arm_request_poll(preserve_deadline=False, mailbox=None):
    # Called only by a main-thread activation or a validated native scope.
    with _vnf_runtime.poll_lock:
        _vnf_request.poll_token = _VNF_NATIVE_OBJECT_TYPE()
        if not preserve_deadline:
            _vnf_request.poll_timeout = float(vnf_player.action_timeout)
            _vnf_request.poll_deadline = (_vnf_time_monotonic() + _vnf_request.poll_timeout
                if _vnf_request.external_mode and not _vnf_request.poll_timed_out else 0.0)
            # A new poll token is not a new native request. Only activation
            # of a different scope may renew an already expired wait.
        _vnf_runtime.request_poll_owner = _VNF_NATIVE_DICT_TYPE(
            client=_vnf_client, binding=_vnf_poll_binding(_vnf_client),
            token=_vnf_request.poll_token, request_id=_vnf_request.request_id,
            is_input=_vnf_request.is_input, epoch=_vnf_runtime.command_poll_epoch,
            timeline=_vnf_runtime.timeline_serial,
            enabled_token=_vnf_runtime.poll_enabled_token,
            shutdown=_vnf_runtime.poll_shutdown,
            action=None, received_at=None, acquired=False)
        if mailbox is not None:
            _vnf_runtime.request_poll_owner.update(mailbox)
        _vnf_request.state = _VNFRequestState.POLLING
        scope = _vnf_request.poll_scope
        if _vnf_request.is_input and scope is not None:
            previous = getattr(scope, "input_delivery", None)
            if previous is not None:
                _vnf_request.input_delivery = previous
            scope.input_delivery = _vnf_request.input_delivery
        if _vnf_request.is_input and _vnf_request.input_delivery.get("accepted"):
            # Re-enable polling for the same request without reacquiring a
            # second answer or renewing the observation's original deadline.
            _vnf_runtime.request_poll_owner["acquired"] = True
            _vnf_request.poll_deadline = 0.0
            if _vnf_request.obs_start is not None:
                _vnf_request.state = _VNFRequestState.OBSERVING
    _vnf_start_poll_worker("action")["wake"].set()
    _vnf_reconcile_request_input_policy()

def _vnf_stop_request_acquisition():
    # Native cmd_act and raw /action delivery share this wait boundary.
    _vnf_request.poll_deadline = 0.0
    owner = getattr(_vnf_runtime, "request_poll_owner", None)
    if owner is not None:
        with _vnf_runtime.poll_lock:
            if _vnf_request_poll_current(owner):
                owner["acquired"] = True
                owner["action"] = None

def _vnf_reconcile_request_input_policy():
    """Change a live request's input policy without replacing its delivery."""
    owner = _vnf_runtime.request_poll_owner
    if (not vnf_player.enabled or not _vnf_request_poll_current(owner)
            or _vnf_live_request_poll_scope() is None):
        return
    with _vnf_runtime.poll_lock:
        if not _vnf_request_poll_current(owner):
            return
        was_external = _vnf_request.external_mode
        external = not vnf_player.allow_user_override
        _vnf_request.external_mode = external
        if not external:
            _vnf_request.poll_deadline = 0.0
        elif (not was_external and not _vnf_request.poll_timed_out and not owner["acquired"]
                and _vnf_request.obs_start is None):
            _vnf_request.poll_timeout = float(vnf_player.action_timeout)
            _vnf_request.poll_deadline = (_vnf_time_monotonic()
                                          + _vnf_request.poll_timeout)
    # The request owns only this claim. An accepted observation or drag
    # may still own its separate input block, which a mode switch must keep.
    _vnf_release_mouse_claim("external_request")
    if external and not _vnf_request.is_input:
        _vnf_block_mouse()

def _vnf_live_request_poll_scope():
    scope = getattr(_vnf_request, "poll_scope", None)
    if (scope is None or scope.finished
            or scope.request_id != _vnf_request.request_id):
        return None
    try:
        context = renpy.game.context()
        if context is not scope.poll_context or context.current is not scope.poll_location:
            return None
    except Exception:
        return None
    if not _vnf_request.is_input:
        menu = _vnf_current_menu_context[0]
        if menu is None or menu.get("scope") is not scope or menu.get("req_id") != scope.request_id:
            return None
    return scope

def _vnf_capture_request_poll_boundary():
    # The legacy rollback watcher can run after a new native wrapper has
    # entered. Preserve only that explicitly live invocation, not a node
    # name or a request id left over from a prior invocation of it.
    scope = _vnf_live_request_poll_scope()
    saved = None
    if scope is not None:
        saved = _VNF_NATIVE_DICT_TYPE(scope=scope, request_id=_vnf_request.request_id,
            deadline=_vnf_request.poll_deadline, timeout=_vnf_request.poll_timeout,
            timed_out=_vnf_request.poll_timed_out,
            menu_serial=_vnf_runtime.active_menu_serial)
    _vnf_retire_request_poll(saved_poll=saved)
    if saved is not None:
        saved["token"] = _vnf_request.poll_token
    return saved

def _vnf_rearm_request_poll_boundary(saved):
    if saved is None or not vnf_player.enabled:
        return
    scope = saved["scope"]
    if (scope.finished or scope.request_id != saved["request_id"]
            or _vnf_request.request_id != saved["request_id"]
            or _vnf_request.poll_token is not saved["token"]
            or _vnf_request.poll_scope is not scope
            or (not _vnf_request.is_input
                and _vnf_runtime.active_menu_serial != saved["menu_serial"])):
        return
    try:
        context = renpy.game.context()
        if context is not scope.poll_context or context.current is not scope.poll_location:
            return
    except Exception:
        return
    mailbox = saved.get("mailbox")
    if mailbox is not None:
        owner = saved["owner"]
        if (owner["client"] is not _vnf_client
                or owner["binding"] != _vnf_poll_binding(_vnf_client)
                or getattr(_vnf_client, "_closed", False)
                or owner["shutdown"] is not _vnf_runtime.poll_shutdown
                or owner["shutdown"].is_set()
                or owner["enabled_token"] is not _vnf_runtime.poll_enabled_token):
            return
    _vnf_request.poll_deadline = saved["deadline"]
    _vnf_request.poll_timeout = saved["timeout"]
    _vnf_request.poll_timed_out = saved["timed_out"]
    if (_vnf_request.is_input
            and scope is getattr(_vnf_runtime, "native_input_scope", None)):
        # The late rollback watcher proved this exact invocation is
        # still live. Its retained widget follows the new poll boundary.
        scope.input_timeline = _vnf_runtime.timeline_serial
    _vnf_arm_request_poll(preserve_deadline=True, mailbox=mailbox)

def _vnf_publish_polled_action(owner, action, received_at):
    with _vnf_runtime.poll_lock:
        if (not vnf_player.enabled or not _vnf_request_poll_current(owner)
                or owner["acquired"]):
            return False
        owner["action"] = action
        owner["received_at"] = received_at
        owner["acquired"] = True
        return True

def _vnf_poll_worker(worker=None):
    """Background thread to poll for actions without blocking the UI thread."""
    if worker is None:
        worker = _vnf_new_poll_worker("action")
    shutdown, client = worker["shutdown"], worker["client"]
    while _vnf_poll_worker_current(worker):
        owner = _vnf_runtime.request_poll_owner
        if (vnf_player.enabled and client.slot_id is not None and _vnf_request_poll_current(owner)
                and not owner["acquired"]):
            try:
                status, data = _vnf_raw_poll_get(worker, "/action",
                    {"request_id": owner["request_id"]}, request_owner=owner)
                received_at = _vnf_time_monotonic()
                if not _vnf_poll_worker_current(worker):
                    return
                if not _vnf_request_poll_current(owner):
                    continue
                if status in (403, 410):
                    client._retire_slot(status)
                    return
                if status == 200 and data and data.get("action") is not None:
                    _vnf_publish_polled_action(owner, data["action"], received_at)
            except Exception:
                if not _vnf_poll_worker_current(worker):
                    return
        _vnf_wait_poll_worker(worker, _vnf_poll_interval("poll_interval"))

def _vnf_observation_max_duration():
    """Keep every visual action delay inside the same observation budget."""
    try:
        return _vnf_bi_min(90.0, _vnf_bi_max(30.0, float(vnf_player.action_timeout)))
    except Exception:
        return 90.0

def _vnf_button_observation_delay(label):
    return _vnf_bi_min(_vnf_observation_max_duration(), _vnf_bi_max(0.0,
        len(label) * vnf_player.click_delay_speed + vnf_player.click_delay_offset))

def _vnf_begin_observation(target, resume=False):
    """Arm one bounded visual observation and return its maximum duration."""
    _vnf_release_choice_scroll()
    _vnf_request.scroll_owner = _VNF_NATIVE_OBJECT_TYPE()
    _vnf_request.scroll_yielded = False
    _vnf_request.scroll_failure = None
    _vnf_stop_request_acquisition()
    _started = _vnf_clock()
    _max_duration = _vnf_observation_max_duration()
    if not resume or not getattr(_vnf_request, "choice_attempt", None):
        _vnf_finish_choice_attempt(getattr(_vnf_request, "choice_attempt", None), False)
        _vnf_request.choice_attempt = _VNF_NATIVE_DICT_TYPE(
            setup_applied=False, deadline=_started + _max_duration,
            verdicts=_VNF_NATIVE_LIST_TYPE())
    elif resume:
        # Setup has its own waits. Give the final target a fresh bounded
        # observation without forgetting that setup already changed state.
        _vnf_request.choice_attempt["deadline"] = _started + _max_duration
    _vnf_request.obs_target = target
    _vnf_request.obs_start = _started
    _vnf_request.obs_deadline = _vnf_request.choice_attempt["deadline"]
    _vnf_request.obs_last_progress = _started
    _vnf_request.focus_applied = False
    _vnf_request.scroll_correction = False
    _vnf_request.state = _VNFRequestState.OBSERVING
    return _max_duration

def _vnf_collect_request_poll():
    """Main-thread timeout and delivery, independent of acquisition I/O."""
    owner = _vnf_runtime.request_poll_owner
    if not vnf_player.enabled or not _vnf_request_poll_current(owner):
        return
    if (_vnf_runtime._vnf_synthetic_input_req is not None
            and _vnf_screen_input_context[0] is not renpy.game.context()):
        return
    can_deliver = not owner["client"].has_pending_critical_events()
    timed_out = False
    with _vnf_runtime.poll_lock:
        if not _vnf_request_poll_current(owner):
            return
        deadline = _vnf_request.poll_deadline
        action = owner["action"]
        if action is not None:
            _vnf_request.poll_deadline = 0.0
        elif (deadline > 0 and _vnf_time_monotonic() >= deadline
                and not _vnf_request.poll_timed_out):
            _vnf_request.poll_deadline = 0.0
            _vnf_request.poll_timed_out = True
            timed_out = True
        if action is not None and can_deliver:
            owner["action"] = None
            _vnf_request.poll_deadline = 0.0
            action = _VNF_NATIVE_DICT_TYPE(action)
            action["_vnf_request_id"] = owner["request_id"]
            action["_vnf_request_token"] = owner["token"]
            _vnf_request.received_action = action
            _vnf_request.state = _VNFRequestState.RECEIVED
    if timed_out and _vnf_request_poll_current(owner):
        owner["client"].push_event(dict(type="external_timeout",
            request_id=owner["request_id"], timeout=_vnf_request.poll_timeout,
            message="Still waiting for an agent action. Human input remains disabled; "
                    "enable allow_user_override explicitly to hand control back."))

def _vnf_wake_legacy_input():
    """Retry a swallowed non-text event, never acceptance or native return."""
    if (not _vnf_is_renpy6 or not vnf_player.enabled
            or not _vnf_request.is_input or _vnf_request.request_id is None
            or not _vnf_request_poll_current(_vnf_runtime.request_poll_owner)
            or _vnf_client.has_pending_critical_events()):
        return
    delivery = _vnf_request.input_delivery
    if (not delivery.get("accepted") or not delivery.get("input_nonce")
            or delivery.get("submitted") or delivery.get("outcome_reported")):
        return
    # A covering screen may consume every event before Input.event sees
    # it. Report the hold here, then resume the same attempt when it clears.
    if _vnf_input_blocked_by_modal():
        return
    now = _vnf_time_monotonic()
    if now < _vnf_request.input_wakeup_after:
        return
    _vnf_request.input_wakeup_after = now + 0.2
    import pygame
    pygame.event.post(pygame.event.Event(pygame.KEYDOWN, key=0,
        mod=0, unicode=u"", scancode=0, repeat=0,
        _vnf_input_nonce=delivery["input_nonce"],
        _vnf_request_token=_vnf_request.poll_token))

def _vnf_periodic_action_poll():
    """
    Called ~20 times/sec from config.periodic_callbacks.
    If an action was received by the poll thread, start the
    observation phase (highlight delay for choices, proportional
    delay for input) instead of resolving immediately.

    Network acquisition never runs on this engine callback.
    """
    if not vnf_player.enabled:
        return
    if _vnf_request.request_id is None:
        return

    _vnf_collect_request_poll()
    if _vnf_is_renpy6 and _vnf_request.is_input:
        action = _vnf_request.received_action
        _vnf_request.received_action = None
        if (action is not None
                and action.get("_vnf_request_token") is _vnf_request.poll_token):
            _vnf_accept_input_action(action)
        _vnf_wake_legacy_input()
        return

    # Already in observation phase — nothing to do here.
    if _vnf_request.obs_start is not None:
        return

    action = _vnf_request.received_action
    if action is None:
        return

    # Consume action and start observation phase.
    _vnf_request.received_action = None
    if action.get("_vnf_request_id", _vnf_request.request_id) != _vnf_request.request_id:
        return
    if ("_vnf_request_token" in action
            and action["_vnf_request_token"] is not _vnf_request.poll_token):
        return
    if _vnf_request.is_input and not _vnf_accept_input_action(action):
        return
    if _vnf_request.external_mode:
        # External-only: skip observation delay entirely.
        # Set target and let _vnf_execute_observation resolve
        # on its next tick (delay will be 0).
        if _vnf_request.is_input:
            _target = action.get("text", "")
            _vnf_begin_observation(_target)
        else:
            _vnf_begin_observation(action.get("index", 1))
        _vnf_client.push_event(dict(
            type="observation_started",
            delay=0,
            max_duration=0,
        ))
        return
    if _vnf_request.is_input:
        _max_obs_duration = _vnf_begin_observation(
            action.get("text", ""))
        # Don't show text yet — the typing animation in
        # _vnf_execute_observation will reveal it char by char.
        _obs_delay = len(_vnf_request.obs_target) / _vnf_bi_max(vnf_player.typing_speed, 1.0) + vnf_player.post_typing_delay
    else:
        _max_obs_duration = _vnf_begin_observation(
            action.get("index", 1))
        # Move the mouse cursor to the target choice button and
        # set focus so it gets native hover styling.
        _vnf_highlight_choice(_vnf_request.obs_target)
        # Compute delay from scrolled state and choice text length
        # (set by _vnf_highlight_choice above).
        if _vnf_request.choice_scrolled:
            _obs_delay = _vnf_request.choice_len * vnf_player.choice_delay_speed_scroll + vnf_player.choice_delay_offset_scroll
        else:
            _obs_delay = _vnf_request.choice_len * vnf_player.choice_delay_speed_no_scroll + vnf_player.choice_delay_offset_no_scroll
    # Tell clients how long the observation will take so they
    # can extend their wait timeout accordingly.
    _vnf_client.push_event(dict(
        type="observation_started",
        delay=_obs_delay,
        max_duration=_max_obs_duration,
    ))

def _vnf_accept_input_action(action):
    """Claim one immutable delivery, including when a GET is retried."""
    delivery = _vnf_request.input_delivery
    if delivery.get("accepted"):
        return False
    _vnf_stop_request_acquisition()
    delivery.update(accepted=True, input_nonce=action.get("input_nonce"),
                    text=action.get("text", ""), submitted=False)
    return True

def _vnf_input_observation_current():
    """Both native and discovered input retain their original owner."""
    synthetic = _vnf_runtime._vnf_synthetic_input_req
    if synthetic is None:
        scope = getattr(_vnf_request, "poll_scope", None)
        if (not _vnf_request.is_input or scope is None
                or _vnf_request.request_id != getattr(scope, "request_id", None)
                or not _vnf_native_input_current(scope)
                or renpy.exports.current_interact_type() != "input"):
            return False
        if _vnf_request.input_delivery.get("screenless"):
            return getattr(scope, "bare_input_widget", None) is not None
        delivery = _vnf_request.input_delivery
        owner = getattr(scope, "input_screen_owner", None)
        return (owner is not None and owner is renpy.exports.get_screen(
            delivery.get("screen", "input"), layer=delivery.get("screen_layer")))
    # A retired poll has no authority to edit while it waits for the
    # next scrape to revalidate and restore its original delivery.
    if not (_vnf_request.input_delivery and _vnf_request.is_input and _vnf_request.request_id == synthetic
            and _vnf_screen_input_context[0] is renpy.game.context()):
        return False
    try:
        tag = _vnf_screen_input_tag[0]
        layer = _vnf_request.input_delivery.get("screen_layer")
        owner = renpy.exports.get_screen(tag, layer=layer)
        if owner is None or owner is not _vnf_screen_input_owner[0]:
            return False
        # A timed form can yield to say/menu in the same Context before
        # another scrape. Use discovery's policy again at execution time.
        return _vnf_screen_input_eligible(dict(_tag=tag, _layer=layer,
            modal=getattr(owner, "modal", False)),
            _vnf_called_screen_owner(binding=True),
            renpy.exports.current_interact_type())
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

def _vnf_find_input_widget():
    """Find only the field bound to this request's screen and layer."""
    if not _vnf_input_observation_current():
        return None
    if _vnf_runtime._vnf_synthetic_input_req is not None:
        widget = _vnf_screen_input_widget[0]
        # ScreenDisplayable survives update(), but its child tree does not.
        # Accepted text belongs to the original field, never its replacement.
        pending, seen = [_vnf_screen_input_owner[0]], set()
        while pending:
            node = pending.pop()
            if node is widget:
                return widget
            if node is None or _vnf_bi_id(node) in seen:
                continue
            seen.add(_vnf_bi_id(node))
            pending.extend(_vnf_displayable_children(node))
        return None
    scope = getattr(_vnf_request, "poll_scope", None)
    bare_widget = getattr(scope, "bare_input_widget", None)
    if bare_widget is not None:
        # Bare SDK6 Input is not registered in the native focus list.
        # Its constructor gave this exact interaction scope the widget;
        # another context/request must never inherit that authority.
        if (_vnf_request.is_input and not scope.finished
                and _vnf_request.request_id == scope.request_id
                and _vnf_request.input_delivery.get("screenless")
                and renpy.game.context() is scope.poll_context):
            return bare_widget
        return None
    widget = None
    input_screen = _vnf_request.input_delivery.get("screen", "input")
    input_layer = _vnf_request.input_delivery.get("screen_layer")
    try:
        widget = renpy.display.screen.get_displayable(input_screen, "input", layer=input_layer)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        widget = None
    if widget is None:
        try:
            # Ren'Py 6's get_displayable is our no-op compatibility stub.
            # Use its real lookup; a native Input need not be focusable.
            widget = renpy.display.screen.get_widget(input_screen, "input", layer=input_layer)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass
    return widget

def _vnf_input_callback(delivery, callback, *args, **kwargs):
    """Run game input code once, outside observer exception containment."""
    synthetic = _vnf_runtime._vnf_synthetic_input_req is not None
    scope = None if synthetic else getattr(_vnf_request, "poll_scope", None)
    owner = None if delivery.get("screenless") else (
        _vnf_screen_input_owner[0] if synthetic else getattr(scope, "input_screen_owner", None))
    widget = _vnf_find_input_widget()
    delivery.setdefault("published_masked", bool(delivery.get("masked")))
    screen_api = renpy.display.screen
    previous = screen_api._current_screen if owner is not None else None
    pushed = pending_error = False
    typing = not delivery.get("submit_started")
    _vnf_capture_input_privacy(delivery, scope, widget, owner, typing)
    delivery["callback_in_flight"] = True
    delivery["callback_ran"] = True  # Evidence that outlives this tick.
    try:
        if owner is not None:
            screen_api.push_current_screen(owner)
            pushed = True
        urls = delivery.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE())
        return _vnf_agent_callback(lambda: callback(*args, **kwargs), urls)
    except _vnf_EndInteraction as exc:
        pending_error = True
        # A changed callback can finish a shown screen on the final
        # allowed keystroke. Its return object is not the field value.
        if synthetic and widget is not None and not delivery.get("submit_started"):
            delivery["entered_text"] = widget.content
            delivery["ended_while_typing"] = True
        delivery["submitted"] = True
        delivery["submitted_value"] = exc.value
        raise
    except BaseException:
        pending_error = True
        raise
    finally:
        # Capture the original operation's widget even when game code
        # changes contexts, replaces the field, or ends the interaction.
        try:
            # A sibling may have appeared and disappeared between scans.
            # Withhold callback diagnostics on a large form, never the
            # public field itself. Always recheck the selected widget.
            if (typing and delivery.get("_large_input_form")
                    and (pending_error or delivery.get("external_urls"))):
                delivery["private_callbacks"] = True
            _vnf_capture_input_privacy(delivery, scope, widget, owner, typing)
        except BaseException:
            if not pending_error:
                raise
        finally:
            delivery["callback_in_flight"] = False
            if pushed:
                try:
                    screen_api.pop_current_screen()
                except BaseException:
                    if not pending_error:
                        raise
                finally:
                    # SDK6 pop omits its global declaration. Restore the
                    # captured outside screen even on native control flow.
                    screen_api._current_screen = previous

def _vnf_capture_input_privacy(delivery, scope=None, widget=None, owner=None, typing=False):
    """Observe cached native fields; privacy only increases per invocation."""
    masked = bool(delivery.get("masked") or getattr(scope, "input_masked", False))
    if owner is None:
        # A filter can remove a masked sibling and stop the edit before
        # update_text. Check the original form before entering the filter.
        owner = delivery.get("privacy_owner")
    try:
        widgets = [widget]
        if scope is not None:
            widgets.extend((getattr(scope, "input_privacy_widget", None),
                            getattr(scope, "bare_input_widget", None)))
            if owner is None:
                owner = getattr(scope, "input_screen_owner", None)
        fields = _vnf_binding_instance_dict(owner) if owner is not None else None
        cached = fields.get("widgets") if fields is not None else None
        if isinstance(cached, _VNF_NATIVE_DICT_TYPE):
            # Only renpy.input owns the conventional "input" id.
            if scope is not None:
                widgets.append(_VNF_NATIVE_DICT_TYPE.get(cached, "input"))
        # Scan a large form once, then again at submission instead of
        # twice per keystroke. A size hint is never evidence of privacy.
        if (owner is not None and not delivery.get("private_callbacks")
                and not (typing and delivery.get("_large_input_form"))):
            # Anonymous siblings live only in the display tree. Inspect
            # native storage without dispatching callbacks or properties.
            pending = _VNF_NATIVE_LIST_TYPE((owner,))
            if isinstance(cached, _VNF_NATIVE_DICT_TYPE):
                pending.extend(_VNF_NATIVE_DICT_TYPE.values(cached))
            seen = _VNF_NATIVE_SET_TYPE()
            while pending:
                sibling = pending.pop()
                if sibling is None or _vnf_bi_id(sibling) in seen:
                    continue
                seen.add(_vnf_bi_id(sibling))
                raw = _vnf_binding_instance_dict(sibling) or {}
                if (raw.get("mask") is not None and
                        (_vnf_is_displayable(sibling, "Input") or _vnf_is_displayable(sibling, "Text"))):
                    delivery["private_callbacks"] = True
                    break
                pending.append(raw.get("child"))
                children = raw.get("children")
                if isinstance(children, _VNF_NATIVE_LIST_TYPE):
                    pending.extend(_VNF_NATIVE_LIST_TYPE.__iter__(children))
                elif _vnf_bi_type(children) is _vnf_bi_type(()):
                    pending.extend(children)
            if len(seen) > 256:
                delivery["_large_input_form"] = True
        for candidate in widgets:
            if candidate is None:
                continue
            fields = _vnf_binding_instance_dict(candidate)
            if fields is None or fields.get("mask") is not None:
                masked = True
    except Exception:
        masked = True  # Observation failure cannot expose a native value.
    if masked:
        delivery["masked"] = True
        if scope is not None:
            scope.input_masked = True
            scope.input_default = ""
            current = getattr(scope, "input_delivery", None)
            if isinstance(current, _VNF_NATIVE_DICT_TYPE):
                current["masked"] = True
    return masked

def _vnf_input_binding_owned(widget):
    """Whether the shown-input request still owns this widget's binding.

    No side effects. A widget or InputValue seen as a sibling's never
    belongs to the request; a repeated field belongs to it only as its
    original widget showing its original value.
    """
    evidence = getattr(_vnf_runtime, "input_field_evidence", None)
    request_id = _vnf_runtime._vnf_synthetic_input_req
    if request_id is None or evidence is None or evidence.get("request_id") != request_id:
        return True
    value = getattr(widget, "value", None)
    if _vnf_bi_any(widget is other for other in evidence["sibling_widgets"]) or (
            value is not None and _vnf_bi_any(value is other for other in evidence["sibling_values"])):
        return False
    if evidence["repeated"]:
        return widget is evidence["origin"][0] and value is evidence["origin"][1]
    return True

def _vnf_note_input_write(delivery, widget, offered, before):
    """Record what one edit proves the original field received.

    ``offered`` is the content this edit handed the field's code and
    ``before`` what the field showed. The field visibly holding exactly
    ``offered``, still under the request's binding, proves it; content
    left at ``before`` is a refused edit and proves nothing new. Anything
    else (a rebound widget, a callback that rewrote or replaced the
    display) leaves the received text unproven from here on.
    """
    content = widget.content
    if not _vnf_input_binding_owned(widget):
        delivery["written_uncertain"] = True
    elif content == offered:
        delivery["written_text"] = content
    elif content != before:
        delivery["written_uncertain"] = True

def _vnf_partial_input_reason(delivery, lead):
    """The outcome once the original field's code received some text.

    Once Enter began, it says Enter was pressed and its result is not
    confirmed. Otherwise None when no game callback ran (nothing was
    written); the received text is quoted only when the edits prove it
    and it is not masked, else the note says typing started there.
    """
    if delivery.get("submit_started"):
        # Enter ran (or is running): never tell the agent it did not.
        # Value-free, so masked input keeps it; and true whether or not
        # the field accepted the typed characters.
        return u" ".join((lead, u"Enter was pressed, but the game's result could not be "
                          u"confirmed. Read state before answering again; do not resend "
                          u"the text unless the game asks for it again."))
    if not delivery.get("callback_ran"):
        return None
    tail = u"The rest was not typed and Enter was not pressed. Read state before answering again."
    written = delivery.get("written_text")
    if delivery.get("masked"):
        received = u"The original field received part of the masked text."
    elif delivery.get("written_uncertain") or written is None:
        received = u"Typing started in the original field."
    else:
        received = u"The original field received {!r}.".format(_vnf_text(written))
    return u" ".join((lead, received, tail))

def _vnf_input_binding_lost(delivery):
    """End a request whose field was switched to another row's binding.

    Before any text was typed, nothing was written and the request is
    cancelled so the field now shown is asked again. Once the original
    field's own code received text, the outcome is partial: it says what
    that field received, and the rest is neither typed nor submitted.
    """
    reason = _vnf_partial_input_reason(
        delivery, u"The game switched the input field to a different row while typing.")
    if reason is None:
        reason = (u"The input field was switched to a different row before any text was "
                  u"typed. Nothing was written; read state and answer the field shown now.")
    request_id = _vnf_request.request_id
    _vnf_report_input_delivery(request_id, delivery, False, reason=reason, masked_safe=True)
    if _vnf_runtime._vnf_synthetic_input_req is not None and _vnf_runtime._vnf_synthetic_input_req == request_id:
        _vnf_client.cancel_request_retry(request_id)
        _vnf_retire_synthetic_input()
        _vnf_clear_active_request()
        renpy.exports.restart_interaction()

def _vnf_input_widget_current(widget, delivery):
    return (_vnf_request.input_delivery is delivery
            and _vnf_input_observation_current()
            and widget is _vnf_find_input_widget()
            and _vnf_input_binding_owned(widget))

def _vnf_input_text_applied(widget, delivery, text):
    """Recognize this attempt's completed edit without editing again."""
    fields = _vnf_binding_instance_dict(widget)
    return (delivery.get("accepted") and delivery.get("applied_widget") is widget
            and delivery.get("applied_target") == text and fields is not None
            and _vnf_bi_type(fields.get("content")) in (_vnf_bi_type(u""), _vnf_bi_type(b""))
            and fields["content"] == delivery.get("applied_text")
            and _vnf_input_widget_current(widget, delivery))

def _vnf_reoffer_native_input(scope, delivery, default):
    """A continuing native invocation needs a new accepted attempt."""
    _vnf_client.cancel_request_retry(scope.request_id)
    _vnf_clear_active_request()
    scope.request_id = None
    scope.input_prompt_attempted = False
    scope.input_default = "" if delivery.get("masked") else default
    scope.input_delivery = _VNF_NATIVE_DICT_TYPE(
        (key, delivery[key]) for key in
        ("screen", "screen_name", "screenless", "screen_layer", "masked", "constraints")
        if key in delivery)
    renpy.exports.restart_interaction()

def _vnf_input_mask_current(widget, delivery, typing=True):
    """Recheck privacy and the rendered question on redraw, edit and Enter."""
    delivery.setdefault("published_masked", bool(delivery.get("masked")))
    synthetic = _vnf_runtime._vnf_synthetic_input_req is not None
    scope = None if synthetic else getattr(_vnf_request, "poll_scope", None)
    _vnf_capture_input_privacy(delivery, scope, widget, typing=typing)
    fields = _vnf_binding_instance_dict(widget)
    if fields is not None and (not delivery.get("masked") or delivery["published_masked"]):
        if (scope is not None and "verified_prompt" in delivery
                and _vnf_native_prompt_text(scope.input_screen_owner, scope.input_prompt)
                    != delivery["verified_prompt"]):
            # A different (or no longer provable) question needs a fresh
            # request. Never evaluate substitutions or run the adapter here.
            reason = _vnf_partial_input_reason(delivery, u"The input prompt changed.") or (
                u"The input prompt changed. Nothing was entered. Read state before answering again.")
            _vnf_report_input_delivery(_vnf_request.request_id, delivery, False,
                                       reason=reason, scope=scope, masked_safe=True)
            _vnf_reoffer_native_input(scope, delivery, "")
            return False
        return True
    # Masked -> unmasked never declassifies an accepted answer. The
    # opposite change must close the old nonce as a failure, not emit a
    # value-free success for a request the bridge accepted as unmasked.
    delivery["masked"] = True
    _vnf_report_input_delivery(_vnf_request.request_id, delivery, False, scope=scope)
    if scope is not None:
        _vnf_reoffer_native_input(scope, delivery, "")
    elif synthetic:
        _vnf_client.cancel_request_retry(_vnf_request.request_id)
        _vnf_retire_synthetic_input()
        _vnf_clear_active_request()
        renpy.exports.restart_interaction()
    return False

def _vnf_input_covering_modal():
    """The modal screen covering the input field being delivered, if any."""
    screen = (_vnf_screen_input_tag[0]
              if _vnf_runtime._vnf_synthetic_input_req is not None
              else _vnf_request.input_delivery.get("screen"))
    return (_vnf_has_modal_overlay(screen)
            if screen is not None else _vnf_has_modal_overlay())

def _vnf_input_blocked_by_modal():
    modal = _vnf_input_covering_modal()
    delivery = _vnf_request.input_delivery
    if modal:
        delivery.pop("waiting_for_field", None)
        if delivery.get("blocked_modal") != modal:
            delivery["blocked_modal"] = modal
            _vnf_client.push_event(dict(
                type="input_blocked", request_id=_vnf_request.request_id,
                input_nonce=delivery.get("input_nonce"), modal=modal,
                reason="Modal screen '%s' is blocking. Dismiss it first; the accepted input will resume." % modal))
    else:
        delivery.pop("blocked_modal", None)
    return modal

def _vnf_input_link_evidence(event, delivery):
    # Mask after the callback's final privacy observation. The URL can
    # contain an arbitrary transformation of the entered text.
    urls = delivery.get("external_urls")
    if urls:
        event.update(external_link_returned=True, opened=False,
                     urls=["[masked]"] if event.get("masked") or delivery.get("private_callbacks")
                     else _VNF_NATIVE_LIST_TYPE(urls))
        if not delivery.get("link_preflight"):
            event["outcome_unconfirmed"] = True

def _vnf_report_input_delivery(request_id, delivery, success, value=None,
                               reason=None, screen_open=False, scope=None, masked_safe=False,
                               enter_unconfirmed=False):
    """Report the captured attempt, even if game code replaced the request.

    ``masked_safe``: the reason quotes no entered text, so a masked
    attempt keeps it instead of the generic masked refusal.
    ``enter_unconfirmed``: Enter ran and its result is not known, which
    the receipt carries as ``outcome_unconfirmed`` (not a cancellation
    before submission).
    """
    if delivery.get("outcome_reported"):
        return
    _vnf_capture_input_privacy(delivery, scope)
    if delivery.get("masked") and not delivery.get("published_masked", True):
        success = False  # An old unmasked contract cannot confirm private output.
    event = dict(type="input_resolved", request_id=request_id,
        input_nonce=delivery.get("input_nonce"), success=success,
        timestamp=_vnf_time.time())
    if scope is not None:
        event["logical_request_id"] = scope.logical_id
    if success:
        value = delivery.get("entered_text", value)
        event.update(value=value, resolved_by="external")
        if delivery.get("ended_while_typing"):
            event["ended_while_typing"] = True
        if delivery.get("masked") and "text" in delivery and value != delivery["text"]:
            event["text_altered"] = True
        if screen_open:
            event.update(screen_open=True, next_step=(
                "The text is in the screen's input field, and the screen is "
                "still open. Act on its confirm control to continue."))
    else:
        if not (masked_safe and reason):
            if delivery.get("masked"):
                reason = "The masked input could not be submitted."
            elif delivery.get("private_callbacks"):
                reason = "The input could not be submitted."
        event["reason"] = reason or "Input interaction was abandoned."
        if enter_unconfirmed:
            event["outcome_unconfirmed"] = True
    if delivery.get("masked"):
        event["masked"] = True
        event.pop("value", None)
    _vnf_input_link_evidence(event, delivery)
    delivery["outcome_reported"] = True
    _vnf_client.push_event_sync(event)

def _vnf_input_characters(text):
    """Yield whole Unicode characters, including on narrow Python 2."""
    index = 0
    while index < len(text):
        char = text[index]
        index += 1
        if 0xD800 <= _vnf_bi_ord(char) <= 0xDBFF:
            if index < len(text) and 0xDC00 <= _vnf_bi_ord(text[index]) <= 0xDFFF:
                char += text[index]
                index += 1
            else:
                continue
        elif 0xDC00 <= _vnf_bi_ord(char) <= 0xDFFF:
            continue
        yield char

def _vnf_constrain_input_text(text, widget, apply_length=True):
    """Apply the game's own input limits exactly as the engine's keypress
    path does: ``allow`` and ``exclude`` (a string or a compiled regex)
    filter characters one by one, then ``length`` truncates. A typed
    character the game would reject is dropped the same way here.

    Typing into a live field passes ``apply_length=False``: the engine
    measures ``length`` against the field's content per keypress, after
    a too-wide glyph was refused, so the typing loop applies it.
    """
    if widget is None or text is None:
        return text
    def field(name):
        return widget.get(name) if _vnf_is_mapping(widget) else getattr(widget, name, None)
    allow, exclude = field("allow"), field("exclude")
    length = field("length") if apply_length else None
    multiline = bool(field("multiline"))
    kept = []
    size = 0
    for c in _vnf_input_characters(text):
        if _vnf_bi_ord(c[0]) < 32 and not (c == "\n" and multiline):
            continue
        if c == "\n":
            # input_next_line inserts it without allow/exclude or length
            # checks; typed text is then limited by the content so far.
            kept.append(c)
            size += 1
            continue
        if length and size + len(c) > length:
            size = length  # the engine cuts the chunk here; nothing later fits
            continue
        if allow:
            if hasattr(allow, "search"):
                if allow.search(c) is None:
                    continue
            elif c not in allow:
                continue
        if exclude:
            if hasattr(exclude, "search"):
                if exclude.search(c) is not None:
                    continue
            elif c in exclude:
                continue
        kept.append(c)
        size += len(c)
    return u"".join(kept)

def _vnf_same_input_target(left, right, depth=0):
    """Whether two InputValue fields point at the same place.

    A screen update rebuilds the value, so a field can be a new bound
    method or a new tuple naming the same objects. Builtin scalars
    compare by value, bound methods by their object and function,
    short tuples element-wise. A list, dict, set or any other
    mutable container is likely the destination itself, so it and
    anything else compare by identity. A game's own comparison or
    container code never runs.
    """
    kind = _vnf_bi_type(left)
    if left is right:
        return True
    if kind is not _vnf_bi_type(right):
        return False
    if _vnf_bi_any(kind is scalar for scalar in (
            _vnf_bi_type(u""), _vnf_bi_type(b""), _vnf_bi_type(0), _vnf_bi_type(2 ** 64),
            _vnf_bi_type(0.0), _vnf_bi_type(True), _vnf_bi_type(None))):
        return left == right
    if kind is _vnf_types.MethodType:
        return (getattr(left, "__self__", None) is getattr(right, "__self__", None)
                and getattr(left, "__func__", None) is getattr(right, "__func__", None))
    if kind is _vnf_types.BuiltinMethodType:
        return (getattr(left, "__self__", None) is getattr(right, "__self__", None)
                and getattr(left, "__name__", None) == getattr(right, "__name__", None))
    tuple_type = _vnf_bi_type(())
    if isinstance(left, tuple_type) and depth < 4:
        if kind is not tuple_type:
            # A row can rebuild a tuple subclass around the same sink.
            # Its elements alone cannot prove this because the sink may
            # live in attached instance storage. Require the same objects.
            old = _vnf_binding_instance_dict(left)
            new = _vnf_binding_instance_dict(right)
            if old is None or new is None or len(old) != len(new) or len(old) > 32:
                return False
            for fields in (old, new):
                if not _vnf_bi_all(_vnf_bi_type(k) is _vnf_bi_type(u"")
                                  or _vnf_bi_type(k) is _vnf_bi_type(b"") for k in fields):
                    return False
            if not _vnf_bi_all(k in new and old[k] is new[k] for k in old):
                return False
        size = tuple_type.__len__(left)
        return (size <= 32 and size == tuple_type.__len__(right)
                and _vnf_bi_all(_vnf_same_input_target(tuple_type.__getitem__(left, index),
                    tuple_type.__getitem__(right, index), depth + 1) for index in range(size)))
    return False

def _vnf_input_callback_key(callback):
    # A screen can recreate a lambda every interaction. The same code
    # can close over a different row. Require the same closure cells,
    # whose contents (e.g. a request ID) can change during delivery.
    # Default arguments can bind a row too, so keep those functions opaque.
    if (_vnf_bi_type(callback) is not _vnf_types.FunctionType or callback.__defaults__
            or getattr(callback, "__kwdefaults__", None)):
        return callback
    captured = tuple(_vnf_bi_id(cell) for cell in callback.__closure__ or ())
    return (_vnf_types.FunctionType, _vnf_bi_id(callback.__code__),
            _vnf_bi_id(callback.__globals__), captured)

def _vnf_input_callbacks_current(widget, delivery):
    """Bind the writer and Enter action through submission."""
    value = getattr(widget, "value", None)
    changed = getattr(widget, "changed", None)
    action = getattr(widget, "action", None)
    record = _vnf_capture_action_binding(action) if action is not None else None
    # A retained SDK InputValue can change both its Enter callback and
    # the destination of set_text. Read only instance storage and native
    # slots. Neither a getter nor a custom descriptor should run here.
    enter_class = enter_slot = destination = None
    if value is not None:
        cls = _vnf_bi_type(value)
        unreadable = _VNF_NATIVE_LIST_TYPE()
        absent = _VNF_NATIVE_LIST_TYPE()

        def stored(name, missing=None):
            item = _vnf_stored_field(value, name, absent)
            if item is not absent:
                return item
            # A property-backed destination exists, but cannot be
            # pinned by inspecting storage. Do not treat it as absent.
            if _vnf_key_class_attr(cls, name, absent) is not absent:
                unreadable.append(name)
            return missing

        if action is None:
            enter_class = _vnf_key_class_attr(cls, "enter")
            enter_slot = _vnf_stored_field(value, "enter")
            if (_vnf_bi_type(enter_class) is not _vnf_types.FunctionType
                    and _vnf_bi_type(enter_class) is not _vnf_types.MemberDescriptorType
                    and _vnf_key_class_attr(_vnf_bi_type(enter_class), "__get__", absent) is not absent):
                unreadable.append("enter")
        # Dict/LocalVariable, Field/Variable, ScreenVariable, and the
        # older VariableInputValue that writes globals()[variable].
        owner, field, screen = stored("object"), stored("field"), stored("screen")
        owners = _VNF_NATIVE_LIST_TYPE((stored("dict"), owner, screen))
        if screen is not None:
            owners.append(_vnf_stored_field(screen, "scope"))
        path = _vnf_dotted_owners(owner, field) if owner is not None and field is not None else ()
        unresolved = path is None
        if path:
            owners.extend(path)
        missing_key = _VNF_NATIVE_LIST_TYPE()
        key = stored("key", missing=missing_key)
        has_key = key is not missing_key  # None is itself a valid dictionary key.
        names = (key if has_key else None, field, stored("variable"), stored("returnable"))
        # A custom InputValue can declare the same destination evidence
        # as SDK values using different attribute names. Freeze the field
        # lists as well as their targets before accepting any edits.
        declarations = _vnf_input_field_lists(value)
        if declarations is None:
            unresolved = True
        for group, declared in _vnf_bi_zip(("identity_fields", "equality_fields"), declarations or ()):
            names += (declared,)
            for key in declared:
                item = stored(key, missing_key)
                if item is missing_key:
                    unresolved = True
                elif group == "identity_fields":
                    owners.append(item)
                else:
                    names += (item,)
        if _vnf_key_class_attr(cls, "__getattr__", absent) is not absent:
            # A fallback can supply a different destination or Enter on each
            # lookup. Require stored evidence without probing the fallback.
            pairs = ((owner is not None, field is not None),
                     (owners[0] is not None, has_key),
                     (screen is not None, names[2] is not None))
            if _vnf_bi_any(left != right for left, right in pairs):
                unresolved = True
            if not (_vnf_bi_any(left for left, right in pairs)
                    or (declarations and declarations[0] and declarations[1])):
                unresolved = True
            if (action is None and enter_slot is None and
                    (enter_class is None or _vnf_bi_type(enter_class) is _vnf_types.MemberDescriptorType)):
                unresolved = True
        unresolved = unresolved or bool(unreadable)
        destination = (owners, names, has_key, unresolved)
    prior = delivery.get("input_callbacks")
    if prior is None:
        delivery["input_callbacks"] = (value, changed, action, record, enter_class, enter_slot, destination)
        return True

    if _vnf_bi_type(value) is not _vnf_bi_type(prior[0]):
        return False
    if destination is not None:
        old_owners, old_names, had_key, was_unresolved = prior[6]
        if unresolved or was_unresolved or has_key != had_key:
            return False
        if value is not prior[0]:
            # A new value sharing its setter's implementation can write
            # elsewhere. A shown form may rebuild custom values, but only
            # the exact handoff proven by discovery owns this request.
            request_id = getattr(_vnf_runtime, "_vnf_synthetic_input_req", None)
            if request_id is not None:
                evidence = getattr(_vnf_runtime, "input_field_evidence", None)
                if (not evidence or evidence["request_id"] != request_id
                        or evidence["widget"] is not widget or evidence["value"] is not value):
                    return False
            else:
                kind = _vnf_input_type(value)
                if kind not in ("VariableInputValue", "FieldInputValue", "DictInputValue",
                                "LocalVariableInputValue", "ScreenVariableInputValue"):
                    return False
                if not ((owners[0] is not None and has_key)
                        or (owners[1] is not None and names[1] is not None)
                        or (owners[2] is not None and names[2] is not None)
                        or (names[2] is not None and kind == "VariableInputValue")):
                    return False
        if (len(old_owners) != len(owners) or not _vnf_bi_all(
                a is b for a, b in _vnf_bi_zip(old_owners, owners))):
            return False
        if len(old_names) != len(names) or not _vnf_bi_all(
                _vnf_same_input_target(a, b) for a, b in _vnf_bi_zip(old_names, names)):
            return False

    def same_callback(before, after, writer=False):
        if before is after:
            return True
        kind = _vnf_bi_type(before)
        if kind is not _vnf_bi_type(after):
            return False
        if kind is _vnf_types.FunctionType and value is None:
            redraw = delivery.get("redrawn_callbacks")
            return (redraw is not None and redraw[0] is widget
                    and redraw[1 if writer else 2] is after
                    and _vnf_input_callback_key(before) == _vnf_input_callback_key(after))
        if kind is _vnf_types.MethodType:
            # A proven InputValue rebuild can also rebuild its bound setter.
            return (before.__func__ is after.__func__
                    and (before.__self__ is after.__self__ or (
                        writer and prior[0] is not None and before.__self__ is prior[0]
                        and after.__self__ is value)))
        if kind is _vnf_types.BuiltinMethodType:
            return before.__self__ is after.__self__ and before.__name__ == after.__name__
        return False

    if (not same_callback(prior[1], changed, True)
            or prior[4] is not enter_class or not same_callback(prior[5], enter_slot, True)):
        return False
    if action is None or prior[2] is None:
        return action is prior[2]
    assessment = _vnf_compare_action_binding_records(prior[3], record)
    if assessment != "unverified":
        return assessment == "matched"

    def same_opaque(before, after):
        # A retained action list can replace one plain callback in
        # place. Compare its frozen members, not just the list owner.
        if before[0] != after[0]:
            return False
        if before[0] == "sequence":
            return (len(before[1]) == len(after[1]) and _vnf_bi_all(
                same_opaque(a, b) for a, b in _vnf_bi_zip(before[1], after[1])))
        return before[0] != "opaque" or same_callback(before[1], after[1])

    return same_callback(prior[2], action) and same_opaque(prior[3], record)

def _vnf_show_input_text(text):
    """
    Show *text* in the active Input widget, as typing would.

    The text is constrained by the widget's own allow/exclude/length,
    and is set through ``update_text`` without pre-assigning
    ``content``: update_text only calls the widget's ``changed``
    callback (which sets e.g. a VariableInputValue's variable) when the
    new text differs from the stored content.

    Returns True if the text was applied (or already matched).
    """
    widget = _vnf_find_input_widget()
    delivery = _vnf_request.input_delivery
    if widget is None or delivery.get("callback_in_flight"):
        return False
    # The field's length and character filters may run game code before
    # update_text. Bind link handling to the entire edit, including redraws.
    urls = delivery.setdefault("external_urls", _VNF_NATIVE_LIST_TYPE())
    try:
        return _vnf_agent_callback(lambda: _vnf_type_input_text(
            text, widget, delivery, getattr(_vnf_request, "obs_target", None)), urls)
    except _VNFExternalLinkReturned:
        if delivery.get("_large_input_form"):
            delivery["private_callbacks"] = True
        if _vnf_request.input_delivery is delivery:
            _vnf_retire_faulted_input(
                "Typing stopped at a blocked external link. The game may have received "
                "partial text. Enter was not pressed. Read state before answering again.")
        return False
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        # A filter may remove a masked sibling before raising. Large forms
        # skip the per-keystroke scan, so their diagnostics are untrusted.
        if delivery.get("_large_input_form"):
            delivery["private_callbacks"] = True
        raise

def _vnf_type_input_text(text, widget, delivery, target=None):
    # A progressive prefix on narrow Python 2 can end halfway through
    # a character. Do not mark the first half as an offered keystroke.
    if (text and 0xD800 <= _vnf_bi_ord(text[-1]) <= 0xDBFF
            and target and len(text) < len(target)
            and 0xDC00 <= _vnf_bi_ord(target[len(text)]) <= 0xDFFF):
        text = text[:-1]
    if not _vnf_input_mask_current(widget, delivery):
        return False

    value = getattr(widget, "value", None)

    def still_current():
        # Checked before every write: a field switched to another row's
        # binding ends the request instead of receiving more text.
        if _vnf_input_widget_current(widget, delivery):
            if (getattr(widget, "value", None) is value
                    and _vnf_input_callbacks_current(widget, delivery)):
                return True
            delivery["written_uncertain"] = True
            _vnf_retire_faulted_input(_vnf_partial_input_reason(
                delivery, u"The field changed during typing.") or
                u"The input field changed before typing. Nothing was entered. "
                u"Read state before answering again.")
            return False
        if (_vnf_request.input_delivery is delivery and not delivery.get("outcome_reported")
                and not _vnf_input_binding_owned(widget)):
            _vnf_input_binding_lost(delivery)
        return False

    def may_edit():
        # A changed callback can open another screen or change the same
        # widget's privacy/eligibility between synthetic key events.
        if not still_current() or not _vnf_input_mask_current(widget, delivery):
            return False
        if not getattr(widget, "editable", True):
            if delivery.get("callback_ran") and _vnf_request.obs_start is not None:
                _vnf_retire_faulted_input(_vnf_partial_input_reason(
                    delivery, u"The field stopped accepting edits."))
            return False
        return not _vnf_input_covering_modal()

    if not still_current():
        return False
    # A redraw may rebuild the widget during a modal pause. Carry
    # the raw key offset only with the same input owner and contents,
    # after the request, sibling and privacy checks above.
    typed = delivery.get("typed")
    if typed is not None:
        original, owner, offered, content = typed
        same_field = owner is value and (widget is original or owner is not None)
        if not (same_field and text.startswith(offered) and widget.content == content):
            if delivery.get("callback_ran"):
                _vnf_retire_faulted_input(_vnf_partial_input_reason(
                    delivery, u"The field or its contents changed during typing."))
                return False
            typed = None
    # A typing tick offers only a prefix. Never shorten a matching
    # default just to animate the rest of the answer back into it.
    if (typed is None and target and len(text) < len(target)
            and target.startswith(text) and getattr(widget, "content", None) == target):
        text = target
    if _vnf_input_text_applied(widget, delivery, text):
        return True
    if not getattr(widget, "editable", True):
        return may_edit() and _vnf_input_text_applied(widget, delivery, text)
    if getattr(widget, "content", None) == text:
        delivery.update(applied_widget=widget, applied_target=text, applied_text=text)
        return True  # already showing the right text
    if hasattr(widget, "update_text"):
        # Deliver text the way native TEXTINPUT events do:
        # one event appends a chunk, cut to the room ``length`` leaves in
        # the kept content, and the engine refuses the whole event when
        # the result is wider than pixel_width, without calling
        # ``changed``. A refused chunk is then typed one character per
        # event, so a wide glyph is dropped while later narrow ones still
        # fit. ``typed`` records what this attempt already offered: a
        # later tick (progressive typing) offers only new characters
        # instead of clearing and retyping accepted text that is no
        # longer a prefix of the target.
        if not may_edit():
            return False

        def update(offered, check_size=True):
            previous = widget.content
            size_checked = check_size and bool(getattr(widget, "pixel_width", None))
            # A game filter can cover or rebind the field. Check again
            # before moving the caret or calling the edit callback.
            if not may_edit():
                return None
            old_caret = widget.old_caret_pos = getattr(widget, "caret_pos", 0)
            widget.caret_pos = len(offered)
            _vnf_input_callback(delivery, widget.update_text, offered, widget.editable,
                                check_size=check_size)
            if not still_current():
                # Even the first edit replacing a default can rebuild the
                # widget, before a raw offset exists. Do not retry that
                # edit against a replacement on the next typing tick.
                if _vnf_request.input_delivery is delivery and not delivery.get("outcome_reported"):
                    delivery["written_uncertain"] = True
                    _vnf_retire_faulted_input(_vnf_partial_input_reason(
                        delivery, u"The field changed during typing."))
                return None
            _vnf_note_input_write(delivery, widget, offered, previous)
            # SDK Input.update_text rolls the caret back on width refusal,
            # before assigning content or calling changed. A validator can
            # restore the previous text itself. Do not replay that edit.
            if (size_checked and widget.content == previous and offered != previous
                    and widget.caret_pos == old_caret):
                if len(offered) == old_caret and getattr(widget, "changed", None) is not None:
                    # No caret movement distinguishes a width refusal from a
                    # validator restoring the default. Neither retype nor
                    # submit that default on the player's behalf.
                    _vnf_retire_faulted_input(
                        "The field kept its previous text. Enter was not pressed. "
                        "Read state and try a shorter answer if the game still asks.")
                    return None
                return False
            return True

        def type_event(chars):
            chars = _vnf_constrain_input_text(chars, widget, apply_length=False)
            length = getattr(widget, "length", None)
            previous = widget.content
            if length:
                # A newline is its own native event (input_next_line):
                # it is always inserted, and the text typed after it is
                # limited by the content including it. Stricter
                # than the engine on purpose: once a newline overflows
                # ``length``, native typing cuts with a negative slice
                # and still lets some later characters in; we drop them.
                kept = []
                room = length - len(previous)
                for char in _vnf_input_characters(chars):
                    if char != "\n":
                        if room < len(char):
                            room = 0  # the engine cuts the chunk here
                            continue
                    room -= len(char)
                    kept.append(char)
                chars = u"".join(kept)
            if not chars:
                return True
            candidate = previous + chars
            # Native input_next_line inserts a newline without the
            # pixel-width check; typed text keeps it.
            return update(candidate, check_size=chars != "\n")
        def initial_prefix():
            # Keep an existing default when it prefixes the filtered
            # answer. Consume just those raw keys, so later filters can
            # still change after a callback, even on a width refusal.
            if not widget.content:
                return u""
            offset = matched = 0
            for char in _vnf_input_characters(text):
                offset += len(char)
                if not _vnf_constrain_input_text(char, widget, apply_length=False):
                    continue
                if not widget.content.startswith(char, matched):
                    break
                matched += len(char)
                if matched == len(widget.content):
                    return text[:offset]
            return None

        offered = typed[2] if typed is not None else initial_prefix()
        if offered is None:
            # Replace other content: one event with the whole value, as
            # before; a refused one clears the field once and types.
            shown = _vnf_constrain_input_text(text, widget)
            replaced = update(shown)
            if replaced is None:
                return False
            if replaced:
                offered = text  # Accepted or already equal after filtering.
            else:
                if not may_edit():
                    return False
                if not update(u""):
                    return False
                offered = u""
        pending = text[len(offered):]
        # Text between newlines is one typing event (a refused one is
        # typed per character); each newline is its own event.
        runs = []
        for char in _vnf_input_characters(pending):
            if not runs or (getattr(widget, "multiline", False)
                            and (char == "\n" or runs[-1] == "\n")):
                runs.append(char)
            else:
                runs[-1] += char
        # Resume after a covering modal at the raw key offset, even
        # when changed transformed the previously accepted prefix.
        offset = len(offered)
        def remember(position):
            delivery["typed"] = (widget, value, text[:position], widget.content)
        remember(offset)
        for run in runs:
            if not may_edit():
                return False
            accepted = type_event(run)
            if accepted is None:
                return False
            if accepted or len(run) == 1:
                offset += len(run)
                remember(offset)
                continue
            for char in _vnf_input_characters(run):
                if not may_edit():
                    return False
                if type_event(char) is None:
                    return False
                offset += len(char)
                remember(offset)
    else:
        # No engine typing path: the whole value, within length.
        shown = _vnf_constrain_input_text(text, widget)
        if not may_edit():
            return False
        widget.old_caret_pos = getattr(widget, "caret_pos", 0)
        widget.caret_pos = len(shown)
        widget.content = shown
    if not still_current() or not _vnf_input_mask_current(widget, delivery):
        return False
    delivery.update(applied_widget=widget, applied_target=text, applied_text=widget.content)
    renpy.exports.restart_interaction()
    return True

def _vnf_6x_input_event(widget, event, x, y, st):
    """Resolve injected input inside the event loop, where EndInteraction works.

    A marked event never becomes an ordinary Return key: a delayed/retried
    delivery must not submit a replacement prompt or another widget.
    """
    nonce = getattr(event, "_vnf_input_nonce", None)
    if nonce is None:
        return _vnf_original_6x_input_event(widget, event, x, y, st)
    # A queued synthetic event can outlive disable. It is not a user key
    # and must neither finish the old request nor reach the engine handler.
    if not getattr(globals().get("vnf_player"), "enabled", False):
        raise renpy.display.core.IgnoreEvent()
    delivery = _vnf_request.input_delivery
    if (not _vnf_request.is_input or _vnf_request.request_id is None
            or delivery.get("input_nonce") != nonce
            or getattr(event, "_vnf_request_token", None) is not _vnf_request.poll_token
            or delivery.get("outcome_reported") or delivery.get("callback_in_flight")
            or delivery.get("submit_started")):
        raise renpy.display.core.IgnoreEvent()
    if widget is not _vnf_find_input_widget():
        return None  # let the active field see this non-text event
    _vnf_request.obs_target = delivery["text"]
    _vnf_finish_observation()
    raise renpy.display.core.IgnoreEvent()

if _vnf_is_renpy6:
    _vnf_original_6x_input_event = _vnf_save_original(
        "input_event", renpy.display.behavior.Input, "event")
    renpy.display.behavior.Input.event = _vnf_reload_delegate(
        _vnf_6x_input_event, _vnf_original_6x_input_event)

def _vnf_find_choice_scrollbar():
    """
    Find the scrollbar Bar widget in the choice screen's focus list.
    Returns its adjustment object, or None.
    """
    try:
        for f in renpy.display.focus.focus_list:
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
                if adj is not None:
                    return adj
    except Exception:
        pass
    # Mouse-wheel-only viewports need not contribute a focus entry.
    adjustments = []
    for screen, widget in _vnf_choice_viewports():
        adj = getattr(widget, "yadjustment", None)
        if adj is not None and getattr(adj, "range", 0) > 0 and not _vnf_bi_any(old is adj for old in adjustments):
            adjustments.append(adj)
    if len(adjustments) == 1:
        return adjustments[0]
    return None

def _vnf_choice_viewports():
    """Rendered owners cached only for this focus generation and tree roots."""
    focuses = renpy.display.focus.focus_list
    relevant = []
    for focus in focuses:
        screen = getattr(focus, "screen", None)
        name = getattr(screen, "screen_name", None)
        if isinstance(name, tuple) and name:
            name = name[0]
        if name in ("choice", "nvl") or _vnf_is_viewport(focus.widget):
            relevant.append(focus)
    screens = [getattr(f, "screen", None) for f in relevant]
    get_screen = getattr(renpy.exports, "get_screen", None)
    if get_screen is not None:
        for name in ("choice", "nvl"):
            screen = get_screen(name)
            if screen is not None and not _vnf_bi_any(old is screen for old in screens):
                screens.append(screen)
    # Ren'Py replaces the focus list on every render, even when its native
    # owners did not change. Key the rendered owners, not that list object.
    key = (getattr(_vnf_runtime, "timeline_serial", None),
        getattr(_vnf_runtime, "drag_interaction_serial", None), tuple(
        (_vnf_bi_id(getattr(f, "screen", None)), _vnf_bi_id(getattr(getattr(f, "screen", None), "child", None)),
         _vnf_bi_id(f.widget), _vnf_bi_id(getattr(f.widget, "adjustment", None)),
         _vnf_bi_id(getattr(f.widget, "yadjustment", None))) for f in relevant),
        tuple((_vnf_bi_id(screen), _vnf_bi_id(getattr(screen, "child", None))) for screen in screens))
    cached = getattr(_vnf_runtime, "choice_viewport_cache", None)
    if cached is not None and cached[0] == key:
        return list(cached[2])
    found = [(getattr(f, "screen", None), f.widget) for f in relevant
             if _vnf_is_viewport(f.widget)]
    layout = getattr(renpy.display, "layout", None)
    viewport_api = getattr(renpy.display, "viewport", None) or layout
    viewport_type = getattr(viewport_api, "Viewport", None)
    if viewport_type is None:
        return found
    containers = tuple(getattr(layout, name, None) for name in
                       ("Container", "MultiBox", "Grid", "Window", "Side"))
    container_ids = set(_vnf_bi_id(cls) for cls in containers if cls is not None)
    owners = {_vnf_bi_id(screen): (screen, []) for screen in screens if screen is not None}
    for focus in relevant:
        screen = getattr(focus, "screen", None)
        adjustment = getattr(focus.widget, "adjustment", None)
        if _vnf_bi_type(focus.widget).__name__ == "Bar" and adjustment is not None:
            owners.setdefault(_vnf_bi_id(screen), (screen, []))[1].append(adjustment)
    # One walk per rendered owner, regardless of scrollbar count. Native
    # trees are finite; cycle detection replaces the arbitrary 1,024 cutoff.
    for screen, adjustments in owners.values():
        stack, seen = [getattr(screen, "child", None)], set()
        while stack:
            node = stack.pop()
            if node is None or _vnf_bi_id(node) in seen:
                continue
            seen.add(_vnf_bi_id(node))
            if _vnf_is_viewport(node):
                if ((not adjustments or _vnf_bi_any(getattr(node, "yadjustment", None) is adj for adj in adjustments))
                        and not _vnf_bi_any(old is node for owner, old in found)):
                    found.append((screen, node))
            elif _vnf_bi_id(_vnf_bi_type(node)) in container_ids:
                stack.extend(getattr(node, "children", ()))
    # Retain the focus generation and roots, so recycled ids cannot hit.
    roots = tuple((screen, getattr(screen, "child", None)) for screen in screens)
    _vnf_runtime.choice_viewport_cache = (key, (focuses, roots), tuple(found))
    return found

def _vnf_rebase_nvl_scroll(adj):
    """Resume pacing from the position currently on screen, never catch up."""
    limit = getattr(adj, "range", 0)
    value = _vnf_bi_max(0, _vnf_bi_min(getattr(adj, "value", 0), limit))
    _vnf_scroll.content_hash = _vnf_bi_hash((limit, getattr(adj, "page", 0)))
    _vnf_scroll.start_time = _vnf_clock()
    _vnf_scroll.scroll_range = limit
    _vnf_scroll.adj = adj
    _vnf_scroll.done_time = None
    _vnf_scroll.start_value = value
    _vnf_scroll.last_value = value

def _vnf_choice_viewport_route(screen, widget):
    """A unique native SL route, scoped to this exact screen definition."""
    try:
        layout = renpy.display.layout
        containers = tuple(getattr(layout, name, None) for name in
                           ("Container", "MultiBox", "Grid", "Window", "Side"))
        transform_api = getattr(renpy.display, "transform",
                                getattr(renpy.display, "motion", None))
        transforms = tuple(getattr(transform_api, name, None) for name in ("Transform", "ATLTransform"))
        containers += transforms
        definition, root = screen.screen, screen.child
        if definition is None or not _vnf_is_viewport(widget):
            return None
        found, active, budget = [], set(), [4096]
        def source_key(node, depth=0):
            if _vnf_screen_depth_exceeded(depth):
                return None
            if _vnf_bi_any(_vnf_bi_type(node) is cls for cls in transforms):
                child = getattr(node, "child", None)
                if child is None or (not _vnf_is_viewport(child) and not _vnf_bi_any(_vnf_bi_type(child) is cls for cls in containers)):
                    return None
                child_source = source_key(child, depth + 1)
                return ("transform", _vnf_bi_id(_vnf_bi_type(node)), child_source) if child_source is not None else None
            source = _vnf_displayable_source_location(node)
            def location(value):
                return (_vnf_bi_type(value) is _vnf_bi_type(()) and len(value) == 2
                    and _vnf_bi_any(_vnf_bi_type(value[0]) is cls for cls in (_vnf_bi_type(b""), _vnf_bi_type(u"")))
                    and _vnf_bi_any(_vnf_bi_type(value[1]) is cls for cls in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))))
            if location(source):
                return source
            if (_vnf_bi_type(source) is _vnf_bi_type(()) and len(source) == 3
                    and _vnf_bi_any(source[0] is cls for cls in containers)
                    and source[1] is _vnf_bi_type(getattr(node, "_main", None))
                    and _vnf_is_viewport(getattr(node, "_main", None))
                    and location(source[2])):
                return (_vnf_bi_id(source[0]), _vnf_bi_id(source[1]), source[2])
            return None
        def walk(node, route):
            budget[0] -= 1
            if _vnf_screen_depth_exceeded(len(route)) or budget[0] < 0 or _vnf_bi_id(node) in active:
                return
            if node is widget:
                found.append(route)
                return
            if not _vnf_bi_any(_vnf_bi_type(node) is cls for cls in containers):
                return
            active.add(_vnf_bi_id(node))
            try:
                children = node.children
                if len(children) > budget[0]:
                    budget[0] = -1
                    return
                budget[0] -= len(children)
                rows, counts = [], {}
                for index, child in enumerate(children):
                    if not _vnf_is_viewport(child) and not _vnf_bi_any(_vnf_bi_type(child) is cls for cls in containers):
                        continue
                    source = source_key(child)
                    key = (_vnf_bi_id(_vnf_bi_type(child)), source)
                    counts[key] = counts.get(key, 0) + 1
                    rows.append((index, child, source, key))
                for index, child, source, key in rows:
                    if budget[0] < 0:
                        return
                    unique = source is not None and counts[key] == 1
                    walk(child, route + ((index, child, _vnf_bi_type(child), source, unique),))
            finally:
                active.remove(_vnf_bi_id(node))
        walk(root, ())
        if len(found) != 1 or budget[0] < 0:
            return None
        return (definition, root, _vnf_bi_type(root), source_key(root), found[0])
    except Exception:
        return None

def _vnf_choice_viewport_route_matches(old, new):
    if old is None or new is None or old[0] is not new[0] or old[2] is not new[2]:
        return False
    # The SDK screen's implicit root container is rebuilt without a source
    # location. Its exact native type and owning screen definition suffice;
    # every declared descendant must keep its unique statement identity.
    if old[1] is not new[1] and old[3] != new[3]:
        return False
    if len(old[4]) != len(new[4]) or not old[4]:
        return False
    for before, after in _vnf_bi_zip(old[4], new[4]):
        if before[0] != after[0] or before[2] is not after[2]:
            return False
        if before[1] is not after[1] and not (
                before[4] and after[4] and before[3] == after[3]):
            return False
    return True

def _vnf_choice_scroll_live(claim):
    # Native IDs or unique native SL routes survive ordinary rebuilding.
    # They never escape the exact owning screen/request lifecycle.
    for screen, widget in _vnf_choice_viewports():
        if (screen is claim["screen"]
                and _vnf_is_viewport(widget)
                and (widget is claim["widget"] or (claim["widget_id"] is not None
                    and getattr(claim["screen"], "widgets", {}).get(
                        claim["widget_id"]) is widget)
                    or _vnf_choice_viewport_route_matches(claim.get("route"),
                        _vnf_choice_viewport_route(claim["screen"], widget)))):
            return getattr(widget, "yadjustment", None)
    return None

def _vnf_release_choice_scroll(claim=None):
    current = getattr(_vnf_request, "scroll_claim", None)
    if current is None or (claim is not None and current is not claim):
        return
    _vnf_request.scroll_claim = None
    # Do not reset pacing for an unrelated viewport. A rebuilt adjustment
    # is followed only through this claim's native viewport identity.
    adj = _vnf_choice_scroll_live(current)
    if adj is not None and _vnf_find_nvl_viewport_adj() is adj:
        _vnf_rebase_nvl_scroll(adj)

def _vnf_choice_scroll_scope_current(claim):
    return not (_vnf_request.scroll_claim is not claim
            or not vnf_player.enabled or _vnf_request.is_input
            or _vnf_request.obs_start is None
            or getattr(_vnf_request, "scroll_owner", None) is not claim["owner"]
            or _vnf_request.poll_token is not claim["poll_token"]
            or _vnf_runtime.timeline_serial != claim["timeline"]
            or renpy.game.context() is not claim["context"])

def _vnf_choice_scroll_active(adj):
    claim = getattr(_vnf_request, "scroll_claim", None)
    if claim is None:
        return False
    if not _vnf_choice_scroll_scope_current(claim):
        _vnf_release_choice_scroll(claim)
        return False
    try:
        live = _vnf_choice_scroll_live(claim)
        suspended = claim.get("suspended_until")
        if live is None or suspended is not None:
            snapshot = _vnf_screen_input_snapshot()
            # Native screen sensitivity can evaluate game expressions.
            # Discovery must not resume a token across that boundary.
            if not _vnf_choice_scroll_scope_current(claim):
                if _vnf_request.scroll_claim is claim:
                    _vnf_request.scroll_claim = None
                return False
            owners = [row for row in snapshot[0] if row[3] is claim["screen"]]
            if (len(owners) != 1 or claim.get("definition") is None
                    or getattr(claim["screen"], "screen", None) is not claim["definition"]
                    or _vnf_screen_root_blocker(owners[0][2], snapshot) is not None):
                _vnf_choice_scroll_failed(claim)
                return False
            now = _vnf_time_monotonic()
            if suspended is None:
                suspended = now + .65
                deadline = _vnf_request.obs_deadline
                if deadline is not None:
                    suspended = _vnf_bi_min(suspended, deadline)
                claim["suspended_until"] = suspended
            if now >= suspended:
                _vnf_choice_scroll_failed(claim)
                return False
            if live is None or not _vnf_focus_snapshot_is_current():
                return False  # Retain this token; no writes or resolution.
            if (getattr(live, "range", None), getattr(live, "page", None)) != claim["geometry"]:
                _vnf_choice_scroll_failed(claim)
                return False
            if getattr(live, "value", None) != claim["last_value"]:
                if live is claim["adj"]:
                    _vnf_choice_scroll_failed(claim)
                    return False  # A retained adjustment was edited, not reset by rebuilding.
                # A fresh adjustment on the same proven viewport starts at
                # yinitial. Restore our position only after an observed gap;
                # ordinary visible edits still yield to the player below.
                claim["writing"] = True
                try:
                    live.change(claim["last_value"])
                finally:
                    claim["writing"] = False
                if not _vnf_choice_scroll_scope_current(claim):
                    return False
                if (_vnf_choice_scroll_live(claim) is not live
                        or getattr(live, "value", None) != claim["last_value"]):
                    _vnf_choice_scroll_failed(claim)
                    return False
            claim["adj"] = live
            claim.pop("suspended_until", None)
    except _VNF_CONTROL_EXCEPTIONS:
        if _vnf_request.scroll_claim is claim:
            _vnf_request.scroll_claim = None
        raise
    except Exception:
        _vnf_choice_scroll_failed(claim)
        return False
    if not claim["writing"] and getattr(live, "value", 0) != claim["last_value"]:
        _vnf_request.scroll_yielded = True
        # A later viewer edit is not our scroll. Restore normal reading
        # pacing instead of waiving its delay with a stale act claim.
        _vnf_release_choice_scroll(claim)
        return False
    return live is adj

def _vnf_choice_scroll_failed(claim):
    if _vnf_request.scroll_claim is not claim:
        return
    _vnf_request.scroll_failure = (claim["owner"], claim["poll_token"],
        claim["timeline"], claim["context"])
    _vnf_request.scroll_yielded = True
    try:
        _vnf_release_choice_scroll(claim)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        if _vnf_request.scroll_claim is claim:
            _vnf_request.scroll_claim = None

def _vnf_choice_scroll_guard():
    """No deadline, direct finish or exception fallback can commit while absent."""
    if _vnf_request.is_input:
        return True
    claim = getattr(_vnf_request, "scroll_claim", None)
    if claim is None and getattr(_vnf_request, "scroll_failure", None) is None:
        return True
    scope = (_vnf_request.scroll_owner, _vnf_request.poll_token,
        _vnf_runtime.timeline_serial, renpy.game.context())
    if claim is not None:
        try:
            _vnf_choice_scroll_active(_vnf_find_nvl_viewport_adj())
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            _vnf_choice_scroll_failed(claim)
    if (scope[0] is not _vnf_request.scroll_owner or scope[1] is not _vnf_request.poll_token
            or scope[2] != _vnf_runtime.timeline_serial or scope[3] is not renpy.game.context()
            or (claim is not None and (not vnf_player.enabled
                or _vnf_request.obs_start is None or _vnf_request.is_input))):
        return False  # Abort this callback, without refusing a successor.
    failure = getattr(_vnf_request, "scroll_failure", None)
    if failure is not None:
        _vnf_request.scroll_failure = None
        if (failure[0] is _vnf_request.scroll_owner and failure[1] is _vnf_request.poll_token
                and failure[2] == _vnf_runtime.timeline_serial and failure[3] is renpy.game.context()):
            _vnf_fail_pre_resolve(
                "The selected choice was not executed because its viewport became unavailable. Re-read state before retrying.",
                reason="choice_viewport_unavailable", refused=True)
            return False
    claim = getattr(_vnf_request, "scroll_claim", None)
    return claim is None or claim.get("suspended_until") is None

def _vnf_change_choice_scroll(adj, value):
    """Claim only an explicit act's shared viewport before its own write."""
    claim = None
    if (vnf_player.enabled and not _vnf_request.is_input
            and _vnf_request.obs_start is not None
            and getattr(_vnf_request, "scroll_owner", None) is not None):
        active = _vnf_choice_scroll_active(adj)
        if (_vnf_request.scroll_claim is not None
                and _vnf_request.scroll_claim.get("suspended_until") is not None):
            return False
        if getattr(_vnf_request, "scroll_yielded", False):
            return False
        if active:
            claim = _vnf_request.scroll_claim
        else:
            for screen, widget in _vnf_choice_viewports():
                name = getattr(screen, "screen_name", None)
                if isinstance(name, tuple) and name:
                    name = name[0]
                if (name == "nvl" and _vnf_is_viewport(widget)
                        and getattr(widget, "yadjustment", None) is adj):
                    _vnf_release_choice_scroll()
                    widget_id = _vnf_bi_next((key for key, item in
                        getattr(screen, "widgets", {}).items() if item is widget), None)
                    claim = _VNF_NATIVE_DICT_TYPE(
                        owner=_vnf_request.scroll_owner, poll_token=_vnf_request.poll_token,
                        timeline=_vnf_runtime.timeline_serial, context=renpy.game.context(),
                        screen=screen, widget=widget, widget_id=widget_id, adj=adj,
                        route=_vnf_choice_viewport_route(screen, widget),
                        definition=getattr(screen, "screen", None),
                        geometry=(getattr(adj, "range", None), getattr(adj, "page", None)),
                        writing=False, last_value=getattr(adj, "value", 0))
                    _vnf_request.scroll_claim = claim
                    break
    if claim is not None:
        claim["writing"] = True
    try:
        adj.change(value)
        if claim is not None:
            claim["last_value"] = getattr(adj, "value", value)
        return True
    except BaseException:
        if claim is not None:
            _vnf_release_choice_scroll(claim)
        raise
    finally:
        if claim is not None:
            claim["writing"] = False

def _vnf_choice_content_box(adj, target_idx):
    """Locate one native menu target in already-rendered content coordinates."""
    target = _vnf_request.value_map.get(target_idx)
    scalars = (_vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(1 << 64), _vnf_bi_type(0.0), _vnf_bi_type(b""), _vnf_bi_type(u""))
    if not _vnf_bi_any(_vnf_bi_type(target) is cls for cls in scalars):
        return None
    viewports = []
    for screen, widget in _vnf_choice_viewports():
        name = getattr(screen, "screen_name", None)
        if isinstance(name, tuple) and name:
            name = name[0]
        # This geometry walker needs the base Viewport's one rendered
        # child. VPGrid lays out cells lazily; never guess those offsets.
        if (name in ("choice", "nvl") and _vnf_is_viewport(widget, exact=True)
                and getattr(widget, "yadjustment", None) is adj
                and not _vnf_bi_any(old is widget for old in viewports)):
            viewports.append(widget)
    if len(viewports) != 1:
        return None
    viewport = viewports[0]
    buttons, matches = [], []
    _vnf_collect_button_actions(viewport.child, buttons, "nvl")
    for widget, action, label, tag in buttons:
        actions = action if _vnf_is_sequence(action) else (action,)
        returns = [part for part in actions if _vnf_binding_type_name(_vnf_bi_type(part)) in ("ChoiceReturn", "Return")]
        if len(returns) != 1:
            continue
        value = getattr(returns[0], "value", None)
        if (_vnf_bi_type(value) is _vnf_bi_type(target) and _vnf_same_return_value(value, target)
                and not _vnf_bi_any(old is widget for old in matches)):
            matches.append(widget)
    if len(matches) != 1:
        return None
    target_widget = matches[0]
    layout = renpy.display.layout
    containers = tuple(getattr(layout, name, None) for name in ("Container", "MultiBox", "Grid", "Window", "Side"))
    boxes, active, budget = [], set(), [4096]
    def walk(node, y, depth):
        budget[0] -= 1
        if _vnf_screen_depth_exceeded(depth) or budget[0] < 0 or _vnf_bi_id(node) in active:
            return
        if node is target_widget:
            height = getattr(node, "window_size", (0, 0))[1]
            if height > 0:
                boxes.append((y, height))
            return
        # Custom renderers and transforms need their own geometry contract.
        # Never trigger an extra render or estimate their placement.
        if not _vnf_bi_any(_vnf_bi_type(node) is cls for cls in containers):
            return
        children, offsets = node.children, node.offsets
        if len(children) != len(offsets):
            return  # The native container has not rendered its current children.
        if len(children) > budget[0]:
            budget[0] = -1
            return
        active.add(_vnf_bi_id(node))
        try:
            for child, offset in _vnf_bi_zip(children, offsets):
                if budget[0] < 0:
                    return
                if offset is not None:
                    walk(child, y + offset[1], depth + 1)
        finally:
            active.remove(_vnf_bi_id(node))
    walk(viewport.child, 0, 0)
    return boxes[0] if len(boxes) == 1 and budget[0] >= 0 else None

def _vnf_prescroll_to_choice(target_idx, total_choices, candidates):
    """
    Reveal the selected button using its native rendered content position.
    """
    try:
        adj = _vnf_find_choice_scrollbar()
        if adj is None:
            return False

        adj_range = getattr(adj, "range", 0)
        adj_page = getattr(adj, "page", 0)
        if adj_range <= 0:
            return False

        box = _vnf_choice_content_box(adj, target_idx)
        if box is None:
            return False
        y, height = box
        scroll_to = _vnf_bi_max(0, _vnf_bi_min(adj_range, y + height / 2.0 - adj_page / 2.0))

        # Prevent microscopic floating point jitters
        cur_val = getattr(adj, "value", 0)
        if _vnf_bi_abs(scroll_to - cur_val) < 1.0:
            pass
        else:
            if _vnf_change_choice_scroll(adj, scroll_to) is False:
                return False

        _vnf_request.choice_scrolled = True
        if vnf_player.debug:
            _vnf_log(u"Highlight: Pre-scrolled to native target {:.0f} for index {} of {} (range={})".format(
                scroll_to, target_idx, total_choices, adj_range))
        return True
    except Exception:
        return False  # still waiting — tell caller to retry later

