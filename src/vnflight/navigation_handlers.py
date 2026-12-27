"""Navigation, save/load, rewind-landing, input-text, screenshot, and tool-text handlers."""

from __future__ import annotations

from typing import Any
from .call_scope import cancellation_requested
from .action_outcome import refusal
from .render_text import (
    render_game_label, render_game_text,
)
from .delivery_ownership import _VISIBLE_STORY_EVENT_TYPES
from .save_names import _save_slot_from_display_name
from .action_outcome import _session_ended_text
from .action_surface import request_decision_id
from .shim_schema import transport_health
from .presentation import set_presentation
from .presented_table import (
    private_read, publish,
)
import functools
import inspect
import json
import re
import time
from typing import Any
from .act_settle import (
    act_story_handback_hint, note_wait_again, STORY_CAP_SECONDS, STORY_READ_SECONDS,
)
from .client import (
    _save_preflight_refusal, _command_observation_unavailable,
)
from .presentation import render_sections
from .format import (
    build_wait_data, tool_ref, format_wait_text, prompt_screens, format_state_text,
)
from .overlay_presentation import (
    _SCREEN_TEXT_BEFORE_STORY_KEY, _STORY_RENDER_SECTIONS_KEY, _render_story_section_plan,
    _reset_timeline_context, _story_render_sections,
)
from .settle import (
    _call_with_timeout, _has_actionable_rendered_state, _is_story_decision_button,
    poll_preserving_events, wait_reached_stop,
)
from .act_resolution import (
    _all_options_disabled_hint, _coerce_bool, _disabled_options_state,
)
from .wait_reconcile import (
    _ACTION_VERDICT_KEYS, _TITLE_WAIT_PREFIX, _apply_landing_status, _attach_landing_cursor,
    _build_decision_state_data, _clear_input_confirm_alarm_after_progress, _consumed_status,
    _drop_landing_hold, _landing_screen_gone, _late_input_confirmation,
    _rewind_outcome_message, _split_earlier_action, _state_landing_outcome,
    _with_input_guidance, build_rewind_landing_render, finalize_rewind_landing_reply,
    rewind_landing_unread_note, story_landed_note,
)


def render_tool_result_text(result: dict) -> str:
    """Join rendered handler sections into the text agents expect.

    error and warning lead the output: a swallowed error renders as
    "(no new events)" and a dropped recovery warning tells the agent
    its act succeeded cleanly when it may not have executed at all —
    both are silent-failure modes.
    """
    sections = []
    if result.get("surface_current") is False:
        # Keep captured story and execution evidence, but do not present an
        # interrupted observation's old controls as another live decision.
        # JSON retains those historical rows with surface_current=False.
        # A status rendered from consumed stat/inventory deltas (a dict in
        # _data) is delivered once and kept; a live status line is not,
        # also after a promotion replaced that _data.
        consumed = _consumed_status(result)
        result = {key: value for key, value in result.items() if key not in {
            "pending", "buttons", "brief", "_footer", "stream_closed",
            "input_guidance", "screen_open", "pacing_guidance",
            "timer_guidance", "binding_guidance", "status",
        }}
        if consumed:
            result["status"] = consumed
        # What to do next depends on the server's tools and on what the
        # recovery still owes: the recovery notice above this says it.
        sections.append("Recovered observation; this is not the current screen.")
    transport = result.get("transport")
    if isinstance(transport, dict) and transport_health(transport)["visible"]:
        sections.append("Transport: " + transport_health(transport)["message"])
    err = result.get("error")
    # A refusal provably did not run: its reason reads as one plain line,
    # without the error glyph, the "Command failed" message, or the bare
    # transaction status (driver view, Nov 2 2026). JSON keeps all of them.
    refused = False
    if err:
        # Coerce non-string errors (dict/exception) rather than dropping
        # them into "(no new events)" — never swallow a failure.
        from .action_outcome import action_verdict
        kind = action_verdict(result).kind
        refused = kind == 'refused'
        prefix = ("Outcome unconfirmed: " if kind == 'unconfirmed'
                  else "" if refused else "✗ ERROR: ")
        sections.append(prefix + render_game_text(err))
    if err and not refused and result.get("message") and result["message"] != err:
        sections.append(render_game_text(result["message"]))
    command_nonce = result.get("command_nonce")
    if not (isinstance(command_nonce, str) and command_nonce) or result.get("action_nonce"):
        command_nonce = None
    if err and command_nonce and command_nonce not in render_game_text(err):
        from .action_outcome import action_recovery, action_verdict
        # A retired command's nonce has nothing more to say (recovery: state).
        if action_verdict(result).kind == 'unconfirmed' and action_recovery(result) == 'wait':
            # The recovery advice names the nonce; text must carry its value.
            sections.append("Recover using the same command_nonce={} on the same tool call.".format(
                json.dumps(command_nonce, ensure_ascii=False)))
            if isinstance(result.get("nonce_guidance"), str):
                sections.append(result["nonce_guidance"])
    warning = result.get("warning")
    # The story hand-back hint follows the story it hands back: above it,
    # agents read "No choice yet" below the story as "nothing happened".
    handback_note = (warning if isinstance(warning, str) and warning.startswith((
        "No choice yet", "Every listed option is disabled", "The action ran. Do not repeat it.",
        "The action ran; more story may still follow.", "The transaction is still settling.",
        "The action ran and the next choices are shown", *_TIMEOUT_WARNINGS,
        "The choice resolved, but its successor menu is still settling.",
        "The successor menu is visible, but the prior action is still settling.")) else None)
    title_hint = isinstance(warning, str) and warning.startswith(_TITLE_WAIT_PREFIX)
    if warning and handback_note is None and not title_hint:
        # A warning is guidance for a normal condition ("story is still
        # arriving"); the alarm glyph stays reserved for game errors.
        sections.append("Note: " + render_game_text(warning))
    after_progress = result.get("auto_confirm_after_progress") is True
    if result.get("auto_confirm_error") and after_progress:
        # The story moved past the input; what failed is the adapter's own
        # confirm step, which may still have had effects.
        receipt = result.get("auto_confirm_receipt") if isinstance(result.get("auto_confirm_receipt"), dict) else {}
        detail = receipt.get("error") or result.get("auto_confirm_reason")
        sections.append("Your input was taken and the story moved on, but the game adapter's "
                        "confirm step failed" + (": " + render_game_text(str(detail)) if detail else "")
                        + ". Do not repeat the input.")
    elif result.get("auto_confirm_error"):
        sections.append("Input was entered, but automatic confirmation failed: "
                        + render_game_text(result["auto_confirm_error"]) + " Read state before continuing.")
    late_confirmation = _late_input_confirmation(result)
    late_receipt = result.get("auto_confirm_late_receipt")
    if result.get("auto_confirm_unconfirmed") and after_progress and late_confirmation is None:
        if isinstance(late_receipt, dict) and late_receipt.get("success") is False:
            detail = late_receipt.get("error") or late_receipt.get("reason")
            sections.append("Your input was taken and the story moved on, but the game adapter's "
                            "confirm step failed" + (": " + render_game_text(str(detail)) if detail else "")
                            + ". Do not repeat the input.")
        else:
            sections.append("Your input was taken and the story moved on; the game adapter's confirm "
                            "step has not reported its result. Do not repeat the input.")
    elif late_confirmation is not None:
        # The confirmation hook of this same input succeeded late: the
        # input was submitted, and that is the whole headline.
        sections.append("Submitted.")
    elif result.get("auto_confirm_unconfirmed"):
        sections.append("Input was entered, but automatic confirmation is unconfirmed. "
                        "Read state before continuing; do not submit the input again.")
    if isinstance(result.get("binding_guidance"), str):
        sections.append(result["binding_guidance"])
    if isinstance(result.get("retry_note"), str):
        sections.append(result["retry_note"])
    transaction = result.get("transaction")
    transaction = transaction if isinstance(transaction, dict) else result
    from .presentation import split_sections_at_sequence
    before_receipt, after_receipt = split_sections_at_sequence(
        _story_render_sections(result), transaction.get("accepted_event_seq"))
    if before_receipt:
        sections.append(_render_story_section_plan(before_receipt))
    receipt_label = None
    if _receipt_renderable(result) and not result.get("_receipt_rendered_before"):
        label = transaction.get("resolved_label") or transaction.get("label")
        # A native index is a game value, not the number shown by the frontend.
        # Only this invocation's verified selector supplies a presented number.
        number = result.get("presented_number")
        if isinstance(label, str) and label:
            receipt_label = label
            sections.append("{} {}{}".format(
                "Selected" if transaction.get("resolved_as") == "choice" else "Clicked",
                str(number) + ": " if type(number) is int and number > 0 else "", render_game_label(label)))
    if isinstance(result.get("input_guidance"), str):
        sections.append(result["input_guidance"])
    ended_while_typing = result.get("ended_while_typing") and result.get("confirmed")
    if ended_while_typing:
        sections.append("The game ended the input during typing. Acceptance is unknown.")
    elif result.get("text_altered") is True and result.get("masked") and result.get("confirmed"):
        sections.append("The game accepted a different value from the hidden text you submitted.")
    accepted_value, typed = result.get("value"), result.get("submitted_text")
    if (not ended_while_typing and _input_resolved_by_agent(result)
            and isinstance(accepted_value, str) and isinstance(typed, str)
            and accepted_value != typed and result.get("masked") is not True):
        # The game's allow/exclude/length filters kept something else.
        sections.append("The game accepted: " + json.dumps(render_game_label(accepted_value), ensure_ascii=False))
    if result.get("screen_open"):
        sections.append(str(result.get("next_step") or
            "The text is entered, but the input screen is still open. "
            "Act on its confirm control to continue; do not type the text again."))
    if result.get("input_pending") and result.get("accepted"):
        sections.append(render_game_text(result.get("message") or
            "Input accepted; native completion is still pending. Use wait to observe it; do not submit different text."))
    if isinstance(result.get("delivery_note"), str):
        sections.append(result["delivery_note"])
    if late_confirmation is not None:
        from .format import _late_command_result_shown, _late_command_result_text
        others = [row for row in result.get("command_results") or ()
                  if isinstance(row, dict) and row is not late_confirmation
                  and _late_command_result_shown(row)]
        if others:
            sections.append("\n".join(_late_command_result_text(row) for row in others))
    elif isinstance(result.get("command_result_note"), str):
        sections.append(result["command_result_note"])
    if isinstance(result.get("control_notice"), str):
        sections.append(result["control_notice"])
    if result.get("external_link_returned"):
        sections.extend("External URL (not opened): " + render_game_label(url) for url in result.get("urls", ())
                        if isinstance(url, str))
    if result.get("timer_released"):
        sections.append("The countdown was released. Its timeout is a separate game event; wait to observe the outcome.")
    if result.get("binding_validation") == "unverified" and (
            err or result.get("success", result.get("ok")) is False):
        # Under the default policy most clicks are unverified; on a success
        # the line only taught agents to ignore it. A failure keeps it
        # as a clue. JSON always carries binding_validation.
        sections.append("Binding validation: unverified (compatibility policy).")
    if result.get("operation") == "drag":
        if result.get("gesture_completed") is True and result.get("release_delivered") is True:
            computed = result.get("computed_target_control_id")
            requested = result.get("target_control_id")
            if result.get("target_matched") is False:
                sections.append("Drag input completed, but the requested target was not reached: landed on {} instead of {}. Read state before another action.".format(
                    render_game_label(result.get("computed_target_label") or computed or "no drop target"),
                    render_game_label(result.get("target_label") or requested)))
            else:
                sections.append("Drag gesture completed; native target: {}. This does not assert game acceptance.".format(
                    render_game_label(computed or result.get("computed_target_status", "unavailable"))))
        elif result.get("execution_applied") is True or result.get("input_started") is True:
            sections.append("Drag input started; release delivered: {}. Read state before a new action; do not repeat this drag.".format(
                result.get("release_delivered") is True))
        elif (result.get("execution_applied") is False
              and (result.get("transaction_state") in {"failed", "rejected"}
                   or (result.get("transaction_state") is None and not result.get("action_nonce")
                       and result.get("success") is False))
              and result.get("input_started") is not True):
            sections.append("Drag refused before any effect; nothing was moved.")
        elif result.get("execution_applied") is False:
            sections.append("No drag input effect has been observed yet; the operation is still pending. Continue with wait.")
        else:
            sections.append("Drag requested; input delivery and completion are not yet confirmed. Continue with wait.")
        if result.get("readback_status") == "observed":
            sections.append("Observed final drag position: {} ({}).".format(
                result.get("final_position"), result.get("coordinate_space")))
        elif result.get("readback_reason") == "drag_snap_in_progress":
            sections.append("The game is moving the dragged item (for example back to its start); its "
                            "final position is not known yet. Read state before relying on where it ended.")
        if result.get("callback_observation_status") in {"truncated", "unavailable"}:
            sections.append("Drag callback observations: {}.".format(result["callback_observation_status"]))
    if result.get("operation") == "adjust":
        requested = result.get("requested_value")
        if result.get("readback_status") == "observed":
            sections.append("Adjustment: requested {}; applied {}; observed position {}.".format(
                requested, result.get("applied_value"), result.get("observed_value")))
        elif result.get("execution_applied"):
            sections.append("Adjustment applied at position {}; rebuilt readback is {}.".format(
                result.get("applied_value"), result.get("readback_status") or "unconfirmed"))
        elif not err and result.get("transaction_state") in {"accepted", "applied", "acceptance_unknown"}:
            sections.append("Adjustment requested at position {}; execution is not yet confirmed. Continue with wait.".format(requested))
    elif result.get('operation') != 'drag' and not err:
        from .action_outcome import action_verdict
        verdict = action_verdict(result)
        if verdict.kind == 'pending' and verdict.recovery == 'wait' and not result.get('input_pending'):
            if command_nonce:
                sections.append(
                    "Command accepted; execution is not yet confirmed. Check its "
                    "outcome using the same command_nonce={} on the same tool call.".format(
                        json.dumps(command_nonce, ensure_ascii=False)))
                if isinstance(result.get("nonce_guidance"), str):
                    sections.append(result["nonce_guidance"])
            else:
                nonce = result.get("action_nonce") or transaction.get("action_nonce")
                continuation = (tool_ref("wait", action_nonce=nonce, phrase=False)
                                if isinstance(nonce, str) and nonce else tool_ref("wait", phrase=False))
                if warning != _unconfirmed_submission_warning(nonce):
                    sections.append('Action accepted; execution is not yet confirmed. Continue with ' + continuation + '.')
    # The default operator policy is silent in text (driver view, Nov 2
    # 2026); JSON always carries it. Only a non-default choice the agent
    # must know about is named: strict bindings explain refusals, and
    # opening links has effects outside the game.
    policy = result.get("operator_policy")
    if isinstance(policy, dict) and policy.get("strict_action_bindings") is True:
        sections.append("Action binding policy: strict (unverified bindings refuse).")
    if isinstance(policy, dict) and policy.get("external_links") == "open":
        sections.append("External links: opening enabled by the operator.")
    # A crashed game is not story: it leads, like error/warning, because
    # every later section (buttons, stats) looks normal on the exception
    # screen and an agent cannot tell the difference from them alone.
    anomaly_note = result.get("anomaly_note")
    if anomaly_note:
        sections.append(
            "⚠ " + render_game_text(anomaly_note))
    render_sections = after_receipt
    pending_text = result.get("pending")
    pending_text = pending_text if isinstance(pending_text, str) else ""
    # Lines that only repeat the picked option or the menu's caption are shown
    # once (display only; VNFLIGHT_DEDUPE_ECHOES=0 turns this off).
    from .presentation import dedupe_echoed_lines
    from .format import pending_requires_choice
    at_choice = bool(pending_text) and pending_requires_choice(result.get("_pending_raw"))
    told = [section for section in (_story_render_sections(result) or ())
            if isinstance(section, dict) and str(section.get("text") or "").strip()]
    if told and (told[-1].get("panel_row") or told[-1].get("channel") == "screen_text"):
        # The last rows are a panel or list, not a caption told again: the
        # caption echo rule leaves them alone.
        at_choice = False
    if before_receipt or (result.get(_STORY_RENDER_SECTIONS_KEY) and render_sections):
        story_text = dedupe_echoed_lines(
            _render_story_section_plan(render_sections),
            selected_label=receipt_label, at_choice=at_choice) if render_sections else ""
        if story_text:
            sections.append(story_text)
        story_keys = ()
    else:
        story_keys = ("screen_text", "text") if result.get(
            _SCREEN_TEXT_BEFORE_STORY_KEY
        ) else ("text", "screen_text")
    for key in (
        *story_keys, "status", "_guidance", "rewind_history", "pending", "overlay_note", "buttons", "brief",
    ):
        if key == "_guidance":
            if title_hint:
                sections.append("Note: " + render_game_text(warning))
            # Pause and timer hints follow the action's result and the story,
            # beside the decision they describe.
            for name in ("pacing_guidance", "timer_guidance"):
                guidance = result.get(name)
                if isinstance(guidance, str):
                    sections.append("Note: " + guidance if guidance == act_story_handback_hint() else guidance)
            continue
        val = result.get(key)
        if key == "text" and isinstance(val, str):
            if result.get("reason") in ("reservation_pending", "unsupported_engine") and val == err:
                continue  # This is the same diagnostic as the error above.
            val = dedupe_echoed_lines(val, selected_label=receipt_label, at_choice=at_choice)
        if val and isinstance(val, str):
            # An admission acknowledgement is obsolete once the operation has
            # finished. Keep the final receipt and any uncertainty warning.
            if (key == "status" and val in {"accepted", "submitted"}
                    and transaction.get("transaction_state") in {"accepted", "settled", "failed", "rejected"}):
                continue
            if key == "status" and val == "ended" and result.get("stream_closed"):
                continue
            if key == "status" and refused and val in {"failed", "rejected", "refused"}:
                continue
            if (key == "status" and val == "resolved" and result.get("input_nonce")
                    and _input_resolved_by_agent(result)):
                # An input outcome's receipt reads as the input's own line.
                if ended_while_typing or "Submitted." in sections:
                    continue
                val = "Submitted."
            # ``(no new events)`` is a fallback sentinel, not an event. If
            # another surface contributes output, including a story render
            # plan or footer, never present the sentinel beside it. When it
            # is the only value, the empty section list below still returns
            # the same sentinel.
            if val.strip() == "(no new events)":
                continue
            if key == "status" and re.fullmatch(r"[a-z][a-z_]*", val):
                # A lifecycle or receipt word ("playing", "accepted") is a
                # fact about the game, never a bare line among the story.
                val = "status: " + val
            # Choice rendering includes categorized trailing actions inside
            # the pending block. A late state merge can also retain the same
            # formatted button block as a top-level section; render it once,
            # based on the complete presentation block rather than raw labels.
            if (
                key == "buttons"
                and val.strip()
                and val.strip() in pending_text
            ):
                continue
            sections.append(val)
    if handback_note is not None:
        sections.append("Note: " + render_game_text(handback_note))
    if isinstance(result.get("closure_note"), str):
        sections.append(result["closure_note"])
    if (result.get("stream_closed") and not result.get("closure_note") and result.get("status") != "ended"
            and result.get("reason") != "reservation_ended") and not any(
            row.get("type") in ("process_exiting", "process_gone", "reservation_ended")
            for row in result.get("lifecycle") or ()):
        # The closing row was delivered earlier; say why nothing follows.
        process = result.get("process") or (result.get("_data") or {}).get("process") or "unconfirmed"
        sections.append(_session_ended_text(process))
    if not sections and not err and result.get("success") is True:
        # A successful navigation command (rewind, replay, advance) carries no
        # story of its own; say what it did instead of "(no new events)".
        if isinstance(result.get("message"), str) and result["message"].strip():
            sections.append(render_game_text(result["message"]))
        if result.get("command") == "rewind":
            sections.append(rewind_landing_unread_note())
        elif result.get("command") in {"replay", "advance"}:
            sections.append(story_landed_note())
    footer = result.get("_footer")
    if footer and isinstance(footer, str):
        sections.append(footer)
    if sections:
        return "\n\n".join(sections)
    return "(no new events)"


def handle_input_text(ctx: HandlerContext, params: dict) -> dict:
    """Type text for an input prompt."""
    invalid = _timeout_argument_error(params)
    if invalid is not None:
        return invalid
    text = params.get("text")
    if text is None:
        return refusal("invalid_arguments", "Missing 'text' parameter")
    # Omitting request_id is how a caller answers the current prompt; a
    # supplied but blank one is a retry that names no input, so it must
    # not fall through to whichever prompt is live now.
    request_id = params.get("request_id")
    request_id = str(request_id).strip() if request_id is not None else None
    if request_id == "":
        return refusal(
            "invalid_arguments",
            "request_id is blank. Omit request_id to answer the current prompt; "
            "pass it only to retry a pending input with the request_id that input returned.")
    do_wait = _coerce_bool(params.get("wait"), True)
    transport_deadline = params.get("_transport_deadline")
    end = _reply_deadline(params)
    if end is not None:
        transport_deadline = min(end, transport_deadline) if transport_deadline is not None else end
    withheld, seen_request_id = (_input_prompt_preflight(ctx, transport_deadline)
                                 if request_id is None else (False, None))
    if withheld:
        # The current prompt is the one state() shows; while its lead-up is
        # unread, state withholds it, so typing must not answer it either.
        return refusal("unread_story",
                       "Did not type: unread story comes first. Call {} before answering.".format(
                           tool_ref("wait")))
    hook_payload = {"text": text, "wait": do_wait}
    if isinstance(transport_deadline, (int, float)):
        hook_payload["_transport_deadline"] = transport_deadline
    if ctx.hooks.before_action:
        ctx.hooks.before_action("input_text", hook_payload)
    if (
        isinstance(transport_deadline, (int, float))
        and time.monotonic() >= transport_deadline
    ):
        return _transport_timeout_before_submission()
    input_method = ctx.client.input_text
    try:
        input_parameters = inspect.signature(input_method).parameters
        supports_deadline = "deadline" in input_parameters
    except (TypeError, ValueError):
        input_parameters = {}
        supports_deadline = True
    input_kwargs: dict[str, Any] = {}
    if supports_deadline and isinstance(transport_deadline, (int, float)):
        input_kwargs["deadline"] = transport_deadline
    if request_id:
        input_kwargs["request_id"] = request_id
    if request_id is None and "expected_request_id" in input_parameters:
        # An empty expectation allows an existing pinned continuation to be
        # observed, but cannot authorize a fresh submission after a failed read.
        input_kwargs["expected_request_id"] = seen_request_id or ""
    if "wait" in input_parameters:
        # Native confirmation is distinct from reading subsequent story.
        input_kwargs["wait"] = do_wait or params.get("_confirm_input") is True
    if "timeout" in input_parameters:
        input_kwargs["timeout"] = 5.0
    if "timeout" in input_parameters and params.get("timeout") is not None:
        input_kwargs["timeout"] = max(0.0, float(params["timeout"]))
    # Both submission and the adapter hook can prefetch the successor's
    # story and advance the cursor before the internal wait begins.
    capture = getattr(ctx.client, "screen_decision_boundary", None)
    boundary = capture() if do_wait and callable(capture) else None
    result = _with_input_guidance(input_method(text, **input_kwargs))
    native_confirmed = result.get("confirmed") is True and _result_succeeded(result)
    fresh_outcome = native_confirmed and not result.get("_input_outcome_replayed")
    if (fresh_outcome and _input_resolved_by_agent(result)
            and not result.get("masked") and not result.get("ended_while_typing")):
        with private_read(ctx.client):
            _run_after_input_text_hook(
                ctx, result, result.get("value", text), deadline=transport_deadline)
    if do_wait and fresh_outcome and "wait" not in result:
        wait_params: dict[str, Any] = {
            "format": params.get("format", ctx.output_format),
            "_min_wait": 5.0,
            "_after_input": True,
            "_answered_requests": (result.get("request_id"),),
            "timeout": STORY_CAP_SECONDS,
        }
        if params.get("timeout") is not None:
            wait_params["timeout"] = params["timeout"]
        if isinstance(transport_deadline, (int, float)):
            wait_params["_result_deadline"] = transport_deadline
        if boundary is not None:
            wait_params["_input_boundary"] = boundary
        wait_result = handle_wait(ctx, wait_params)
        idle_after_input = wait_result.pop("_input_idle", False)
        result["wait"] = wait_result
        _clear_input_confirm_alarm_after_progress(result, wait_result)
        _merge_newer_render(result, wait_result, keep_story=False)
        if (wait_result.get("_outage_reported")
                or wait_result.get("transaction_state") == "read_unavailable"
                or wait_result.get("reason") == "bridge_unavailable"):
            # The input already succeeded. Only the subsequent read failed.
            detail = ("The bridge denied access. Restore access first. "
                      if wait_result.get("reason") == "access_denied" else
                      "The bridge could not finish reading the story. ")
            note = "Input confirmed. Do not resend it. {}{} to continue reading.".format(
                detail, tool_ref("wait", verb="Call"))
            result["warning"] = " ".join(filter(None, (result.get("warning"), note)))
            result["_outage_reported"] = True
        elif not wait_result.get("_interrupted"):
            if (_input_resolved_by_agent(result)
                    and not result.get("auto_confirm_unconfirmed") and not result.get("auto_confirm_error")
                    and (idle_after_input or not wait_reached_stop(wait_result))
                    and not _consumed_delivery(wait_result)):
                # The empty follow-up replaced the prompt's status. Keep its
                # confirmed receipt even when the caller's read budget expired.
                if result.get("input_nonce"):
                    result["status"] = "resolved"
                if not result.get("warning") and not result.get("pacing_guidance"):
                    note_wait_again(result, act_story_handback_hint())
            _mark_story_only_act_result_continues(result)
            if wait_result.get("_ended_by"):
                result["_ended_by"] = wait_result["_ended_by"]
    return result


_INPUT_HOOK_TEXTS_KEPT = 16


def _remember_input_hook_text(ctx: HandlerContext, nonce: str, text: object) -> None:
    """Keep the typed text a confirmation hook ran for, so its late row can name it.

    Masked inputs never run the hook, so nothing secret is kept. A
    process-local CLI context forgets it, and the row stays generic.
    """
    kept = getattr(ctx, "_input_hook_texts", None)
    if not isinstance(kept, dict):
        return
    kept[nonce] = str(text)
    while len(kept) > _INPUT_HOOK_TEXTS_KEPT:
        kept.pop(next(iter(kept)))


def _name_input_hook_rows(ctx: HandlerContext, data: dict) -> None:
    kept = getattr(ctx, "_input_hook_texts", None) or {}
    for row in data.get("command_results") or ():
        if (isinstance(row, dict) and row.get("command") == "after_input_text"
                and row.get("nonce") in kept):
            row["_input_text"] = kept[row["nonce"]]


def _run_after_input_text_hook(
    ctx: HandlerContext,
    result: dict,
    text: object,
    *,
    deadline: float | None = None,
) -> None:
    """Run a game-mod post-input hook when the shim advertises one."""
    if result.get("masked"):
        return  # Adapter command arguments are observable and may be logged.
    command_name = "after_input_text"
    remaining = deadline - time.monotonic() if deadline is not None else 3.0
    if remaining <= 0:
        return
    try:
        raw = _call_with_timeout(ctx.client.state, min(3.0, remaining)) or {}
    except Exception:
        raw = {}
    custom_commands = raw.get("custom_commands")
    if custom_commands is None:
        game_state = raw.get("game_state")
        if isinstance(game_state, dict):
            custom_commands = game_state.get("custom_commands")
    if (
        isinstance(custom_commands, list)
        and command_name not in custom_commands
    ):
        return
    stop_at = time.monotonic() + 5.0
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    hook_result: dict | None = None
    hook_attempt = 0

    def unconfirmed(receipt):
        return any(receipt.get(key) is True for key in (
            "pending", "execution_pending", "acceptance_unknown", "mutation_may_have_applied",
        )) or receipt.get("transaction_state") in {"accepted", "acceptance_unknown", "executing"}

    def input_progressed(state):
        pending = state.get("pending_request") or {}
        if (isinstance(pending, dict)
                and pending.get("type") == "choice_request") or state.get("status") == "ended":
            return True
        # A dialogue decision drawn as screen buttons (Roadwarden TOPICS) that
        # nothing modal covers: no confirm screen can still be coming (an
        # answer followed by narration kept the hook probing for 5 s).
        game_state = state.get("game_state")
        game_state = game_state if isinstance(game_state, dict) else state
        if game_state.get("modal_screens"):
            return False
        return any(isinstance(btn, dict) and not btn.get("is_disabled") and _is_story_decision_button(btn)
                   for btn in game_state.get("screen_buttons") or ())

    while time.monotonic() < stop_at:
        hook_nonce = ("input-hook-{}-{}".format(result["input_nonce"], hook_attempt)
                      if result.get("input_nonce") else None)
        if hook_nonce:
            _remember_input_hook_text(ctx, hook_nonce, text)
        try:
            candidate = _run_transport_bounded_command(
                ctx,
                command_name,
                {"_transport_deadline": stop_at},
                _fresh_nonce=hook_nonce,
                text=str(text),
            )
        except Exception as exc:
            candidate = {"success": False, "acceptance_unknown": True, "error": str(exc)}
        # A proved no-op remains the last result if a later readiness probe
        # was never submitted. An accepted/unknown probe must stay visible.
        if (isinstance(candidate, dict)
                and candidate.get("reason") == "transport_timeout_before_submission"
                and not unconfirmed(candidate)
                and hook_result and hook_result.get("success") is True
                and hook_result.get("auto_confirm_skipped") == "no_confirm_screen"):
            break
        hook_result = candidate
        if not isinstance(hook_result, dict):
            hook_result = {}
        if (unconfirmed(hook_result) or hook_result.get("success") is not True
                or hook_result.get("auto_confirm_skipped") != "no_confirm_screen"):
            break
        if input_progressed(raw):
            hook_result = dict(hook_result, auto_confirm_skipped="input_progressed")
            break
        # A native no-op receipt permits the next bounded readiness probe.
        hook_attempt += 1
        if not hasattr(ctx.client, "poll"):
            break
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            break
        try:
            poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
            remaining = stop_at - time.monotonic()
            if remaining > 0:
                raw = _call_with_timeout(ctx.client.state, min(0.2, remaining)) or {}
                if input_progressed(raw):
                    hook_result = dict(hook_result, auto_confirm_skipped="input_progressed")
                    break
        except Exception:
            break
    result["_after_input_text"] = hook_result
    if hook_result is None:
        return
    if unconfirmed(hook_result):
        result["auto_confirm_unconfirmed"] = True
        result["auto_confirm_message"] = (
            "Input confirmation has not been observed. Inspect the current state; "
            "do not repeat the input.")
        if hook_result.get("command_nonce"):
            result["auto_confirm_nonce"] = hook_result["command_nonce"]
        return
    if hook_result.get("click_executed") is True and hook_result.get("success") is True:
        # Paired API6 adapters defer this command until its own located click
        # completes. A scheduling acknowledgement is handled as unconfirmed.
        result["auto_confirmed"] = True
        result["auto_confirm_nonce"] = hook_result.get("nonce")
        _settle_after_input_text_hook_action(ctx, deadline=deadline)
        return
    skipped = hook_result.get("auto_confirm_skipped")
    if skipped and hook_result.get("success") is True:
        result["_auto_confirm_skipped"] = skipped
        result["auto_confirm_skipped"] = skipped
        return
    if not hook_result.get("success", hook_result.get("ok")):
        error = str(hook_result.get("error") or "")
        # A shim without this adapter command. Exact prose for older shims
        # that send no reason: "unknown command failure" is a failed handler.
        if (hook_result.get("reason") == "unknown_command"
                or (hook_result.get("reason") is None
                    and error.strip().lower() == "unknown command")):
            result.pop("_after_input_text", None)
            return
        # The hook finds no confirm control once the game has already taken
        # the input. If that input is no longer pending, nothing failed: the
        # story moved on (Roadwarden reported "failed ... do not repeat"
        # beside the next scene).
        try:
            remaining = (deadline - time.monotonic()) if deadline is not None else 1.0
            latest = (_call_with_timeout(ctx.client.state, min(1.0, remaining)) or {}) if remaining > 0 else {}
        except Exception:
            latest = {}
        pending = latest.get("pending_request") if isinstance(latest, dict) else None
        status = latest.get("status") if isinstance(latest, dict) else None
        input_gone = (isinstance(status, str) and status not in ("", "blocked_on_input", "unknown")
                      and not (isinstance(pending, dict)
                               and pending.get("type") in ("input", "input_request")))
        # Only a proven no-op qualifies: the hook found no confirm control and
        # queued nothing. Any other failure, or one with effects applied,
        # stays visible.
        noop = (hook_result.get("reason") == "confirmation_unavailable"
                and hook_result.get("execution_applied") is not True
                and not hook_result.get("click_executed"))
        if noop and (input_gone or (isinstance(latest, dict) and latest and input_progressed(latest))):
            result["_auto_confirm_skipped"] = "input_progressed"
            result["auto_confirm_skipped"] = "input_progressed"
            return
        result["_after_input_text_error"] = (
            error or "after_input_text hook failed"
        )
        result["auto_confirm_error"] = (
            "The input confirmation hook failed. Inspect the current state and "
            "use its visible confirm control if needed. Do not repeat the input.")
        if hook_result.get("reason"):
            result["auto_confirm_reason"] = hook_result["reason"]
        if "execution_applied" in hook_result:
            result["auto_confirm_execution_applied"] = hook_result["execution_applied"]
            result["auto_confirm_retry_safe"] = False


def _settle_after_input_text_hook_action(
    ctx: HandlerContext, *, deadline: float | None = None,
) -> None:
    """Give queued mod actions one interaction cycle before follow-up wait."""
    if not hasattr(ctx.client, "poll"):
        return
    stop_at = time.monotonic() + 1.2
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    while time.monotonic() < stop_at:
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            raw = _call_with_timeout(
                ctx.client.state, min(3.0, remaining)) or {}
        except Exception:
            raw = {}
        pending = raw.get("pending_request") or {}
        if pending.get("type") in ("choice_request", "choices", "input_request"):
            _preserve_late_post_input_events(ctx, deadline=deadline)
            return
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
        except Exception:
            return


def _preserve_late_post_input_events(
    ctx: HandlerContext, *, deadline: float | None = None,
) -> None:
    """Roadwarden can push input-answer narration after the next prompt.

    Native input confirmation can precede answer narration, so the next
    wait() must still see any answer narration that arrives just after the
    confirm action exposes a fresh choice_request.
    """
    story_types = {"narration", "dialogue", "auto_skipped"}
    prefetched = getattr(ctx.client, "_prefetched_events", []) or []
    if any(event.get("type") in story_types for event in prefetched):
        return
    stop_at = time.monotonic() + 1.0
    if deadline is not None:
        stop_at = min(stop_at, deadline)
    while time.monotonic() < stop_at:
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return
        try:
            events = poll_preserving_events(
                ctx.client,
                timeout=min(0.2, remaining),
            )
        except Exception:
            return
        if any(event.get("type") in story_types for event in events or []):
            return


def handle_screenshot(ctx: HandlerContext, params: dict) -> dict:
    """Take a screenshot of the current game screen."""
    timeout = 10.0
    for key in ("_result_deadline", "_transport_deadline"):
        deadline = params.get(key)
        if isinstance(deadline, (int, float)):
            timeout = min(timeout, max(0.0, deadline - time.monotonic()))
    if timeout <= 0:
        return refusal("screenshot_deadline_expired", "No screenshot: the call's time budget expired.")
    img = (_call_with_timeout(ctx.client.screenshot, timeout) if params.get("marks", True)
           else ctx.client.screenshot(timeout=timeout, marks=False))
    if not img:
        # Name the cause, as the CLI does: bridge down, paused
        # delivery, a busy reservation or a failed capture in the game.
        failure = getattr(ctx.client, "last_screenshot_failure", None)
        failure = failure if isinstance(failure, dict) else {}
        if failure.get("reason") == "bridge_unavailable":
            return _bridge_unavailable_reply()
        error = failure.get("error")
        reason = failure.get("reason") or "screenshot_unavailable"
        message = ("No screenshot: {}".format(error) if isinstance(error, str) and error
                   else "No screenshot available")
        if failure.get("sent"):
            # The capture was requested; only its frame is missing.
            return {"ok": False, "success": False, "reason": reason, "error": message}
        return refusal(reason, message)
    if ctx.hooks.format_screenshot:
        img = ctx.hooks.format_screenshot(img)
    return {"screenshot_base64": img}


def handle_back_all(ctx: HandlerContext, params: dict) -> dict:
    """Close overlay/menu screens until the world screen is back.

    A bounded loop over the shim's ``back`` with ``overlays_only`` set, so
    the shim refuses (``nothing_to_close``) instead of sending a bare
    Return() into a say interaction once nothing dismissable is showing.
    A called screen, a modal the shim cannot safely close, or a live choice
    is a clean batch boundary; its individual back refusal is retained as
    guidance. Unexpected refusals and uncertain execution fail the batch.
    Reverses navigation only: it never runs a forward action.
    """
    if ctx.hooks.before_action:
        ctx.hooks.before_action("back_all", dict(params or {}))
    step_params = dict(params or {})
    step_params.pop("command_nonce", None)
    closed = 0
    stopped_by = "max_steps"
    refusal: dict | None = None
    boundary: dict | None = None
    deadlines = [params[key] for key in ("_result_deadline", "_transport_deadline")
                 if isinstance(params.get(key), (int, float))]
    deadline = min(deadlines) if deadlines else None
    if deadline is not None:
        # _run_transport_bounded_command reads _transport_deadline only.
        step_params["_transport_deadline"] = deadline

    def _remaining() -> float | None:
        return None if deadline is None else deadline - time.monotonic()

    for _ in range(_BACK_ALL_MAX_STEPS):
        remaining = _remaining()
        if remaining is not None and remaining <= 0:
            stopped_by = "deadline"
            break
        result = _run_transport_bounded_command(
            ctx, "back", step_params, overlays_only=True)
        outcome = _classify_back_all_step(result)
        if outcome != "closed":
            stopped_by = outcome
            if outcome in ("outcome_unconfirmed", "refusal", "failure"):
                refusal = result
            else:
                boundary = result
            break
        closed += 1
        if _BACK_ALL_SETTLE_S:
            remaining = _remaining()
            time.sleep(_BACK_ALL_SETTLE_S if remaining is None
                       else max(0.0, min(_BACK_ALL_SETTLE_S, remaining)))
    remaining = _remaining()
    if remaining is not None and remaining <= 0:
        # No fresh state read past the deadline: report what was done.
        out = {"ok": True, "success": True}
        deadline_note = (
            "back_all ran out of its time budget; the current screen was "
            "not re-read. Call {} to see where you are.".format(tool_ref("state")))
    else:
        state_params = {"brief": True}
        if deadline is not None:
            state_params["_result_deadline"] = deadline
        out = handle_state(ctx, state_params)
        deadline_note = None
        if out.get("error"):
            # The closes happened; only the follow-up read failed.
            followup = dict(out)
            deadline_note = ("back_all closed what it could, but the follow-up state "
                             "read failed: {}. Call {} to see where you are.".format(
                                 str(out["error"]).rstrip(". "), tool_ref("state")))
            out = {"state_read_failure": followup}
    # Without a refusal the loop ended where it should (nothing left to
    # close, or a bound); the state read alone carries no success flag.
    out["ok"] = True
    out["success"] = True
    out["closed"] = closed
    out["stopped_by"] = stopped_by
    summary = "back_all: closed {} screen{}.".format(
        closed, "" if closed == 1 else "s")
    from .action_outcome import action_verdict
    step_kind = action_verdict(refusal).kind if refusal is not None else None
    batch = (None if refusal is None or stopped_by == "outcome_unconfirmed"
             else _BACK_ALL_VERDICT[(closed > 0, step_kind)])
    if refusal is not None:
        # A fresh state read cannot prove what the last command did: keep
        # its complete receipt.
        out["stopped_command"] = dict(refusal)
        stop_line = _BACK_ALL_STOP_LINE.get(step_kind, "Stopped")
    if batch == "partial":
        # Screens closed before the step stopped: partial progress, not
        # "nothing ran". The step's evidence stays in its receipt.
        out["partial"] = True
        summary += " {}: {}".format(stop_line, render_game_label(
            str(refusal.get("error") or refusal.get("reason") or "back did not close")))
    elif batch is not None:
        # Nothing closed: the batch reads as its step's verdict.
        out["success"] = False
        out["ok"] = False
        out["reason"] = refusal.get("reason")
        if batch == "refused":
            out["execution_applied"] = False
        out["error"] = str(refusal.get("error") or "back refused")
        summary += " {}.".format(stop_line)
    elif refusal is not None:
        out["success"] = False
        out["ok"] = False
        # The recovery fields public clients use for an unconfirmed step.
        for key in ("reason", "confirmed", "accepted", "applied",
                    "acceptance_unknown", "outcome_unknown", "outcome_unconfirmed",
                    "mutation_may_have_applied", "retry_safe", "transaction_state",
                    "command_nonce", "nonce", "execution_pending", "execution_started",
                    "execution_applied"):
            if key in refusal:
                out[key] = refusal[key]
        # The step's generic retry advice does not apply to this batch:
        # back_all does not accept a nonce for resuming the whole climb.
        # Keep the original advice only in its exact stopped receipt.
        out["error"] = (
            "The last close command executed; its completion is unconfirmed."
            if refusal.get("execution_applied") else
            "The last close may have executed; its outcome is unconfirmed.")
        summary += " The last close is unconfirmed and is not included in this count."
        nonce = refusal.get("command_nonce") or refusal.get("nonce")
        if nonce:
            out["command_nonce"] = nonce
            out["nonce_kind"] = "command"
            out["error"] += " Last back step command nonce: {}.".format(nonce)
        out["error"] += " Inspect state; rerunning back_all would submit new close commands."
    elif boundary is not None:
        # The individual back correctly refused to choose a story branch.
        # Retain that receipt and guidance without failing the safe climb.
        out["stopped_command"] = dict(boundary)
        if stopped_by != "nothing_to_close":
            # The refusal can quote game-authored names; the hint shares the
            # summary's one row in both MCP and CLI output.
            out["hint"] = render_game_label(
                boundary.get("error") or "Use the visible control to continue.")
            summary += " " + out["hint"]
    elif stopped_by == "max_steps":
        out["warning"] = (
            "back_all reached its {}-step limit. Inspect the current state "
            "before deciding whether another screen needs closing.".format(_BACK_ALL_MAX_STEPS))
    if deadline_note and batch not in ("refused", "failed"):
        # Nothing closed and the step refused or failed: the batch is that
        # step's verdict, not partial progress whose screen went unread.
        out["warning"] = (out["warning"] + "\n" if out.get("warning") else "") + deadline_note
        out["partial"] = True
    previous_text = out.get("text")
    out["text"] = summary if not previous_text else (
        summary + "\n\n" + str(previous_text))
    if ctx.hooks.after_command:
        out = ctx.hooks.after_command("back_all", out)
    return out


def _handle_story_navigation_command(
    ctx: HandlerContext,
    params: dict,
    *,
    tool_name: str,
    command_name: str,
) -> dict:
    """Run one normal story navigation command through the shim."""
    unread = 0
    held_line = False
    deadline = _reply_deadline(params or {})
    budget_left = not isinstance(deadline, (int, float)) or deadline - time.monotonic() > 1.0
    if (command_name in ("rewind", "replay", "advance") and not (params or {}).get("command_nonce")
            and budget_left):
        # One rollback steps back one checkpoint from the game's real
        # position, not from the last line the agent read. Advance likewise
        # dismisses the line showing now, which may be one the agent has not
        # received yet.
        if command_name == "advance":
            from .lifecycle import held_for_advance, line_held_for_click
            raw = _navigation_state(ctx)
            held_line = bool(raw and (held_for_advance(raw) or line_held_for_click(raw)))
            unread = _undelivered_story_count(ctx, raw)
        else:
            unread = _undelivered_story_count(ctx)
    if ctx.hooks.before_action:
        ctx.hooks.before_action(tool_name, dict(params or {}))
    extra = {}
    if command_name == "rewind" and (params or {}).get("to"):
        extra["to"] = params["to"]
        if "count" in params:
            extra["count"] = params["count"]
    result = _run_transport_bounded_command(ctx, command_name, params, **extra)
    if (held_line and not (params or {}).get("_screen_deferred") and isinstance(result, dict)
            and result.get("success") is True
            and not result.get("pending") and not result.get("execution_pending")
            and not result.get("outcome_unconfirmed")):
        budget = STORY_READ_SECONDS if deadline is None else deadline - time.monotonic()
        if budget > 0 and not cancellation_requested():
            waited = handle_wait(ctx, dict(timeout=budget, _result_deadline=deadline, _min_wait=.3,
                                           format=(params or {}).get("format", ctx.output_format)))
            waited = _split_earlier_action(result, waited)
            result["wait"] = waited
            _merge_newer_render(result, waited, keep_story=False)
    if unread and isinstance(result, dict) and result.get("success") is True:
        if command_name == "rewind" or "wait" not in result:
            result["unread_story"] = True
        if command_name == "rewind" or "wait" in result:
            # The follow-up read owns any remaining unread flag. Preserve
            # its guidance as well as the earlier position of the reader.
            note = ("{} story line(s) were waiting to be delivered when you "
                    "called {}; it moved from the game's current position, which was past what you "
                    "had received.".format(unread, tool_name))
            result["warning"] = " ".join(filter(None, (note, result.get("warning"))))
        else:
            result.setdefault("warning", "{} story line(s) were waiting to be delivered when you called {}; "
                "it moved from the game's current position, which is past what you have received. Call "
                "{} to read them and see where it landed.".format(unread, tool_name, tool_ref("wait")))
    result = _recover_advance_menu_race(
        ctx, result, params, command_name=command_name)
    if command_name == "rewind":
        result = _read_rewind_landing(ctx, result, params)
        if unread and isinstance(result, dict) and result.get("success") is True:
            # The landing read's render clears the flag; the game was still
            # ahead of the reader when the rewind was asked.
            result["unread_story"] = True
    if (
        isinstance(result, dict)
        and result.get("nonce")
        and not result.get("action_nonce")
    ):
        result.setdefault("command_nonce", result["nonce"])
        result.setdefault("nonce_kind", "command")
        result.setdefault(
            "nonce_guidance",
            "This command nonce can only recover the same {} call; it is not an "
            "act transaction nonce and must not be passed to "
            "{}.".format(tool_name, tool_ref("wait", action_nonce=...)),
        )
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command(command_name, result)
    return result


REWIND_LANDING_TIMEOUT = 5.0


def _release_rewind_hold(ctx: HandlerContext, deadline: float | None = None, *,
                         hold: int | None = None) -> bool:
    """A caller's wait, or an act that ran, after a rewind resumes the game's pacing.

    The landing holds auto-advance, auto-forward and single-choice auto-skip
    so a rewind reads, and repeats, from where it landed. The rewind's own
    landing read keeps the hold; the agent's next wait or applied act lets
    them run again if they were on. Only the hold this call saw is released
    (a newer rewind's stays), and only before ``deadline``. ``hold`` names
    the one serial the caller may release (an act's: the hold it was
    admitted on); another hold is left alone. True once it was released.
    """
    def held_serial(until: float):
        # The bridge's cached state, not a game round trip: a CLI call is a
        # new process without the last poll's view. A private read: it
        # delivers nothing to the caller.
        remaining = until - time.monotonic()
        if remaining <= 0 or cancellation_requested():
            return None
        with private_read(ctx.client):
            raw = _call_with_timeout(ctx.client.state, remaining)
        status = ((raw.get("game_state") or {}).get("playback_status")
                  if isinstance(raw, dict) else None)
        if not isinstance(status, dict) or status.get("pause_reason") != "held_for_advance":
            return None
        return status.get("rewind_hold")

    if deadline is None:
        deadline = time.monotonic() + 2.0
    try:
        serial = held_serial(deadline)
        if serial is None or (hold is not None and serial != hold):
            return False  # Not held, a hold without a name, or another rewind's hold.
        released = _run_transport_bounded_command(
            ctx, "release_rewind_hold", {"_transport_deadline": deadline}, hold=serial)
        if not (isinstance(released, dict) and released.get("released")):
            return False  # Still held: advance() continues, and the reply says so.
        # The wait must not return on the held sample published before the
        # release: give the next published state a moment to show it.
        until = min(deadline, time.monotonic() + 1.5)
        while held_serial(until) == serial:
            time.sleep(min(0.05, max(0.0, until - time.monotonic())))
        return True
    except Exception:
        return False


def _reply_deadline(params: dict) -> float | None:
    """The earliest of the caller's result and response deadlines, or None."""
    deadlines = [(params or {}).get(key) for key in ("_result_deadline", "_response_deadline")]
    deadlines = [value for value in deadlines if isinstance(value, (int, float))]
    return min(deadlines) if deadlines else None


def _read_rewind_landing(ctx: HandlerContext, result: dict, params: dict) -> dict:
    """An applied rewind's reply shows where it landed.

    The bridge keeps each rewind's landing on its command, as the game showed
    it: the rolled-back notice, the page up to the frame held for that rewind,
    and that frame's hold. Every reply about this rewind is rendered from that
    record, never from what the game shows now, so the same nonce always
    describes the same landing. The original reply waits for it within its
    budget and delivers its rows; a read back by command_nonce delivers
    nothing. Without a record (not kept in time, evicted, or abandoned: the
    hold was released or another rollback came first) the receipt stands and
    its reply points to state().
    """
    from .action_outcome import action_outcome
    if not isinstance(result, dict) or action_outcome(result) != "applied":
        return result
    nonce = result.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return result
    deadline = _reply_deadline(params)
    if (params or {}).get("command_nonce"):
        until = time.monotonic() + 2.0
        if deadline is not None:
            until = min(until, deadline - 0.5)
        landing = _kept_rewind_landing(ctx, nonce, until)
        if landing is None or landing.get("abandoned"):
            return result
        return _render_rewind_landing(ctx, result, nonce, landing, params, original=False)
    timeout = REWIND_LANDING_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic() - 0.5)
    if timeout <= 0:
        return result
    until = time.monotonic() + timeout
    while True:
        landing = _kept_rewind_landing(ctx, nonce, until)
        if landing is not None:
            if landing.get("abandoned"):
                return result
            return _deliver_rewind_landing(ctx, result, nonce, landing, params)
        if time.monotonic() >= until or cancellation_requested():
            return result
        time.sleep(min(0.05, max(0.0, until - time.monotonic())))


def _deliver_rewind_landing(ctx: HandlerContext, result: dict, nonce: str, landing: dict,
                            params: dict) -> dict:
    """The original reply: one wait delivers, from the reader's position.

    The wait delivers in stream order whatever the reader has not read
    (story from before the rewind, the rolled-back notice, the landing, its
    status rows, a later screen under the same hold) and binds the controls
    it may offer. It reads on until it has delivered the stream through the
    landing's frame (a rolled-back notice read early is not the landing),
    within the caller's deadline. It does not release the hold. What the
    rewind did (its hold, whether it came back, its cursor) is the kept
    landing's.
    """
    from .action_outcome import action_outcome
    # What the rewind did is known now; the read below adds what it can.
    _state_landing_outcome(result, landing)
    outcome_guidance = result.get("pacing_guidance")
    # The read gets its own budget: waiting for the kept landing (a slow or
    # loaded game) must not leave it too little time to deliver the landing.
    read_until = time.monotonic() + REWIND_LANDING_TIMEOUT
    deadline = _reply_deadline(params)
    if deadline is not None:
        read_until = min(read_until, deadline - 0.5)
    if read_until <= time.monotonic():
        return result  # What the rewind did stands; state() shows the screen.
    wait_params = {"timeout": read_until - time.monotonic(), "_result_deadline": read_until}
    if type(landing.get("frame_seq")) is int:
        wait_params["_deliver_through"] = landing["frame_seq"]
    if "format" in params:
        wait_params["format"] = params["format"]
    # Every row the read hands over, so none is lost if the reply cannot
    # use the read: they go back to the next wait().
    consumed = []
    hook = ctx.hooks.on_event

    def on_events(batch):
        consumed.extend(event for event in batch if isinstance(event, dict))
        return hook(batch) if hook else None

    wait_params["_on_events"] = on_events
    try:
        waited = handle_wait(ctx, wait_params)
    except Exception:
        from .client import preserve_prefetched_events
        preserve_prefetched_events(ctx.client, consumed)
        return result
    if not isinstance(waited, dict):
        from .client import preserve_prefetched_events
        preserve_prefetched_events(ctx.client, consumed)
        return result
    # An earlier act's verdict the read drained is that act's, told on its
    # own line; it does not decide what the rewind's read delivered.
    waited = _split_earlier_action(result, waited)
    ended = False
    if action_outcome(waited) in ("refused", "unconfirmed", "failed"):
        ended = "reservation_ended" in (waited.get("reason"), (waited.get("transaction") or {}).get("reason"))
        if ended:
            # The game is gone: what the rewind did is history, not a hold.
            _drop_landing_hold(result, landing)
            if isinstance(waited.get("error"), str):
                result.setdefault("warning", waited["error"])
            if not (consumed or waited.get("_delivered_output")):
                return result
        elif not (consumed or waited.get("_delivered_output")):
            return result  # Nothing read: what the rewind did stands; state() shows the screen.
        # The read failed after it consumed story (an outage): what it read
        # is delivered, and the landing is not claimed as shown.
        waited = {key: value for key, value in waited.items() if key not in _ACTION_VERDICT_KEYS}
        waited["_delivered_through"] = False
    result["wait"] = waited
    _merge_newer_render(result, waited, keep_story=False)
    if ended or _landing_screen_gone(waited, landing):
        # The read reached a closure or the title: its rows say so, and no
        # hold is left to describe.
        for rendered in (result, waited):
            _drop_landing_hold(rendered, landing)
    elif waited.get("_delivered_through") is False:
        # The read stopped (deadline, outage) before the landing: what it
        # delivered stands (it may end before the rolled-back notice, so it
        # is not where the game is), with what the rewind did and state()
        # for the screen. wait() would release the hold.
        kept = landing.get("status") if isinstance(landing.get("status"), dict) else {}
        stopped = ("The game rolled back; this reply stopped before showing where it landed. "
                   "Call {} for the current screen.".format(tool_ref("state")))
        if kept.get("rewind_returned") is True:
            stopped = "This rewind came back to where it started. " + stopped
        for rendered in (result, waited):
            rendered.pop("unread_story", None)
            rendered["playback_status"] = dict(kept)
            rendered["pacing_guidance"] = stopped
    else:
        _apply_landing_status(result, landing, nonce, outcome_guidance)
    _attach_landing_cursor(result, landing)
    return result


def _kept_rewind_landing(ctx: HandlerContext, nonce: str, until: float) -> dict | None:
    """The bridge's record of this rewind's landing, or its abandoned mark
    (a private receipt read)."""
    remaining = until - time.monotonic()
    read = getattr(ctx.client, "rewind_landing", None)
    if remaining <= 0 or read is None:
        return None
    try:
        with private_read(ctx.client):
            landing = _call_with_timeout(functools.partial(read, nonce), remaining)
    except Exception:
        return None
    if isinstance(landing, dict) and landing.get("abandoned") is True:
        return landing  # No landing will be kept for this rewind.
    if not (isinstance(landing, dict) and isinstance(landing.get("rows"), list) and landing["rows"]
            and isinstance(landing["rows"][0], dict)):
        return None
    return landing


def _render_rewind_landing(ctx: HandlerContext, result: dict, nonce: str, landing: dict, params: dict,
                           *, original: bool = False) -> dict:
    """A rewind read back by its nonce: the kept landing, delivering nothing."""
    from .result_json import handler_format
    rendered = build_rewind_landing_render(
        landing, fmt=handler_format(params.get("format", ctx.output_format))
    )
    result["wait"] = rendered
    _merge_newer_render(result, rendered, keep_story=False)
    return finalize_rewind_landing_reply(result, landing)


def _navigation_state(ctx):
    if type(getattr(ctx.client, "cursor", None)) is int:
        try:
            with private_read(ctx.client):
                return ctx.client.state() or {}
        except Exception:
            pass
    return {}


def _undelivered_story_count(ctx: HandlerContext, state=None) -> int:
    """Story rows waiting for delivery (held, or retained past delivery).

    Navigation tools move the game and wait() delivers story, so this is
    simply the shared delivery rule applied to story rows. Rows poll()
    drops (restored snapshots) are never delivered and never count.
    """
    if type(getattr(ctx.client, "cursor", None)) is not int:
        return 0  # Legacy clients without stream coordinates.
    if state is None:
        state = _navigation_state(ctx)
    rows = {}
    for row in ((state or {}).get("transcript") if isinstance(state, dict) else None) or ():
        if isinstance(row, dict) and type(row.get("_seq")) is int:
            rows[row["_seq"]] = row
    for event in getattr(ctx.client, "_prefetched_events", None) or ():
        if isinstance(event, dict) and type(event.get("_seq")) is int:
            rows.setdefault(event["_seq"], event)
    generation = state.get("reset_generation") if isinstance(state, dict) else None
    return sum(1 for row in rows.values()
               if row.get("type") in _VISIBLE_STORY_EVENT_TYPES and not row.get("restored_snapshot")
               and not _story_row_delivered(ctx, row, generation))


def _recover_advance_menu_race(
    ctx: HandlerContext,
    result: dict,
    params: dict,
    *,
    command_name: str,
) -> dict:
    """Attach the choice that became active while advance was queued."""
    if command_name != "advance" or not isinstance(result, dict):
        return result
    error = str(result.get("error") or "")
    if (result.get("success") is not False
            or result.get("reason") != "choice_active"):
        # Only a choice that became active is that refusal's cause. A game
        # menu or a modal panel covers any request beneath it: attaching that
        # request rendered numbers that are not on screen.
        return result

    # The command-result poll and its final authoritative /state lookup both
    # cache the pending request they observed.  Prefer that exact snapshot:
    # the command may have consumed the entire caller deadline, but rendering
    # already-observed state costs no I/O and closes the race that caused the
    # refusal in the first place.
    cached_pending = None
    fresh_pending = getattr(ctx.client, "_fresh_cached_pending", None)
    if callable(fresh_pending):
        try:
            cached_pending = fresh_pending()
        except Exception:
            cached_pending = None
    current = None
    # A cached request proves what exists, not that its preceding story reached
    # the caller. Only reuse it after the stream passed its position, with no
    # earlier story still held in prefetch. Otherwise use the normal state path.
    cursor = getattr(ctx.client, "cursor", None)
    if isinstance(cached_pending, dict) and type(cursor) is int:
        sequence = cached_pending.get("_seq")
        if (type(sequence) is not int or not 0 < sequence <= cursor
                or not _decision_prefix_delivered(ctx, {"pending_request": cached_pending})):
            cached_pending = None
    if isinstance(cached_pending, dict):
        raw = {
            "status": "waiting_for_input",
            "pending_request": cached_pending,
        }
        data = _build_decision_state_data(raw)
        cached = getattr(ctx.client, "last_presentation", {})
        if (isinstance(cached, dict) and isinstance(cached.get("decision"), dict)
                and cached["decision"].get("request_id") == request_decision_id(cached_pending)):
            set_presentation(data, snapshot=cached.get("snapshot"), decision=cached["decision"])
        if ctx.hooks.after_state:
            data = ctx.hooks.after_state(data)
        current = format_state_text(
            data,
            verbose=True,
            fmt=params.get("format", ctx.output_format),
            anomalies=ctx.anomaly_visibility,
            footer_only=True,
        )
        current["_data"] = data
        if not _has_actionable_rendered_state(current):
            # A request alone cannot show the other controls a menu of only
            # disabled options leaves; read the whole state.
            current = None

    deadline = params.get("_transport_deadline")
    if not isinstance(deadline, (int, float)):
        deadline = params.get("_result_deadline")
    if not isinstance(deadline, (int, float)):
        deadline = time.monotonic() + 2.0
    if current is None and time.monotonic() >= float(deadline):
        result["pacing_guidance"] = "Call {} to read the story and receive the current menu in order.".format(
            tool_ref("wait"))
        return result

    if current is None:
        state_params = {
            "brief": False,
            "_result_deadline": float(deadline),
        }
        if "format" in params:
            state_params["format"] = params["format"]
        try:
            current = handle_state(ctx, state_params)
        except Exception:
            return result
    if current.get("unread_story"):
        result["unread_story"] = True
        result["pacing_guidance"] = current["pacing_guidance"]
        return result
    if not current.get("pending"):
        return result

    # The refusal remains a refusal: advance did not mutate the game. Expose
    # only the live decision that caused it so the next numeric act is bound to
    # the authoritative request rather than forcing a separate state() call.
    _merge_newer_render(result, current, keep_story=False)
    publish(ctx, result, kind="read")
    disabled_only = _disabled_options_state(current) if result.get("reason") == "choice_active" else None
    if disabled_only:
        # "Use act()" alone sent the agent back to the greyed-out options.
        error = "Nothing advances here. " + _all_options_disabled_hint(disabled_only)
    result["error"] = error
    result["ok"] = False
    result["success"] = False
    result["_advance_menu_race_exposed"] = True
    return result


def _transport_timeout_before_submission() -> dict:
    from .action_outcome import transport_timeout_before_submission
    return transport_timeout_before_submission()


def _command_nonce_argument_error(params: dict) -> dict | None:
    if 'command_nonce' in params and (not isinstance(params['command_nonce'], str)
                                      or not params['command_nonce'].strip()):
        return refusal('invalid_command_nonce',
                       'command_nonce must be a nonempty string when supplied; omit it for a new command.',
                       accepted=False, submission_attempted=False)
    return None


def _run_transport_bounded_command(
    ctx: HandlerContext, command_name: str, params: dict, **args: Any,
) -> dict:
    invalid = _command_nonce_argument_error(params)
    if invalid is not None:
        return invalid
    deadline = params.get("_transport_deadline")
    command_nonce = params.get("command_nonce")
    if isinstance(deadline, (int, float)) and time.monotonic() >= deadline:
        result = _transport_timeout_before_submission()
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    command = ctx.client.command
    try:
        supports_deadline = any(
            parameter.name == "_deadline"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in inspect.signature(command).parameters.values()
        )
    except (TypeError, ValueError):
        supports_deadline = True
    command_args = dict(args)
    if command_nonce:
        command_args["_nonce"] = command_nonce
    if supports_deadline and isinstance(deadline, (int, float)):
        return command(
            command_name,
            _deadline=deadline,
            **command_args,
        )
    if isinstance(deadline, (int, float)):
        result = {
            **_transport_timeout_before_submission(),
            "error": "Did not mutate the game - bounded command unsupported.",
        }
        if command_nonce and command_name != 'save':
            return _command_observation_unavailable(result, command_nonce)
        return _save_preflight_refusal(result, command_nonce) if command_name == "save" else result
    return command(command_name, **command_args)


def handle_advance(ctx: HandlerContext, params: dict) -> dict:
    """Advance one dialogue interaction without enabling auto-forward."""
    return _handle_story_navigation_command(
        ctx,
        params,
        tool_name="advance",
        command_name="advance",
    )


def handle_rewind(ctx: HandlerContext, params: dict) -> dict:
    """Move one normal Ren'Py rollback/checkpoint backward, or to the last choice."""
    to = (params or {}).get("to")
    if to not in (None, "choice"):
        return refusal("invalid_arguments", 'The to argument of rewind accepts only "choice".')
    counted = "count" in (params or {})
    count = params["count"] if counted else 1
    if type(count) is not int or count < 1 or (counted and to != "choice"):
        return refusal("invalid_arguments",
                       'count is a whole number of choices, 1 or more, used with to="choice".')
    result = _handle_story_navigation_command(
        ctx,
        params,
        tool_name="rewind",
        command_name="rewind",
    )
    from .action_outcome import action_outcome
    from .format import _TEXT_INTERFACE
    reachable = result.get("reachable") if isinstance(result, dict) else None
    if (isinstance(result, dict) and result.get("reason") == "fewer_earlier_choices"
            and type(reachable) is int and reachable > 0):
        # In the caller's own syntax: the CLI takes the count after --to-choice.
        retry = (tool_ref("rewind", to="choice", count=reachable) if _TEXT_INTERFACE[0] == "mcp"
                 else "the CLI `rewind --to-choice {}` command".format(reachable))
        result["error"] = "{} Use {} to go back to the earliest of them.".format(
            str(result.get("error") or "").rstrip(), retry)
    if isinstance(result, dict) and action_outcome(result) == "applied":
        message = _rewind_outcome_message(result, params, to, count)
        if message:
            result.setdefault("message", message)
    return result


def handle_replay(ctx: HandlerContext, params: dict) -> dict:
    """Roll forward after a prior story rollback."""
    return _handle_story_navigation_command(
        ctx,
        params,
        tool_name="replay",
        command_name="replay",
    )


def handle_save(ctx: HandlerContext, params: dict) -> dict:
    """Save the game."""
    refused = _validate_slot_command_arguments(params, 'save')
    if refused is not None:
        return refused
    if 'name' in params and not isinstance(params['name'], str):
        return _slot_argument_refusal("save", "Save name must be text. Nothing was saved.")
    if isinstance(params.get('name'), str) and not params['name'].strip():
        # A blank name is not a bare (quick) save, which rotates quick saves.
        return _slot_argument_refusal(
            "save", "Save name must not be blank; omit name for a quick save. Nothing was saved.")
    overwrite = params.get("overwrite")
    if "overwrite" in params and not isinstance(overwrite, bool):
        return _slot_argument_refusal("save", "overwrite must be a boolean. Nothing was saved.")
    kwargs = {"overwrite": overwrite} if overwrite is not None else {}
    if "other" in params and not isinstance(params["other"], bool):
        return _slot_argument_refusal("save", "other must be a boolean. Nothing was saved.")
    if params.get("other") is True:
        # Shared saves: replacing the player's or another vnflight slot's, by choice.
        kwargs["other"] = True
    slot = params.get("slot")
    display_name = params.get("name")
    if (params.get("other") is False and params.get("command_nonce")
            and not slot and not display_name and overwrite is None):
        # A nonce alone can resend a lost save, including its overwrite permission.
        kwargs["other"] = False
    if isinstance(slot, str) and slot.startswith("_") and not slot.startswith("_vnf_dbg_"):
        # Engine-internal slots ("_reload-N") start with "_" and saves never
        # lists them: an agent save there would be hidden or clobber one.
        return _slot_argument_refusal(
            "save", "Save slots starting with '_' are reserved for the engine. "
                    "Choose another slot or use name. Nothing was saved.")
    if slot or display_name:
        # A name without a slot is a named save — honor it instead of
        # silently dropping the name and falling through to the default slot.
        if not slot and display_name:
            slot = _save_slot_from_display_name(str(display_name))
            kwargs["name_derived"] = True
        if slot:
            kwargs["slot"] = str(slot)
        if display_name:
            kwargs["name"] = display_name
        result = _run_transport_bounded_command(
            ctx, "save", params, **kwargs)
        if kwargs.get("name_derived") and isinstance(result, dict):
            # The slot came from the name, so load(name=...) finds it (F-2).
            result["_load_name"] = display_name
    else:
        result = _run_transport_bounded_command(ctx, "save", params, **kwargs)
    if result.get("reason") == "transport_timeout_before_submission":
        return result
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command("save", result)
    return result


def _slot_argument_refusal(command: str, error: str) -> dict:
    """A save/load argument the host refuses before anything is sent."""
    return refusal("invalid_save_arguments" if command == "save" else "invalid_load_arguments",
                   error, command=command, mutation_may_have_applied=False, retry_safe=True)


def _validate_slot_argument(params: dict, command: str) -> dict | None:
    if "slot" not in params or (isinstance(params["slot"], str) and params["slot"].strip()):
        return None
    return _slot_argument_refusal(
        command, "slot must be non-empty text; omit it to use the default. Nothing was "
                 + ("loaded" if command == "load" else "saved") + ".")


def _validate_load_arguments(params: Any, *, internal: bool = True) -> dict | None:
    refused = _validate_slot_command_arguments(params, 'load', internal=internal)
    if refused is not None:
        return refused
    if "name" in params:
        if "slot" in params:
            return _slot_argument_refusal("load", "Use either slot or name, not both. Nothing was loaded.")
        if not isinstance(params["name"], str) or not params["name"].strip():
            return _slot_argument_refusal("load", "Load name must be non-empty text. Nothing was loaded.")
    if "other" in params and not isinstance(params["other"], bool):
        return _slot_argument_refusal("load", "other must be a boolean. Nothing was loaded.")
    return None


def _validate_slot_command_arguments(params: Any, command: str, *, internal: bool = True) -> dict | None:
    # An unsupported selector must not silently become "load latest". The
    # frontend owns its underscore bookkeeping keys (deadlines, the reply
    # format); MCP drops any a caller sends, so none is a game-side argument.
    # A raw command's own args (internal=False) may carry none of them.
    allowed = {"slot", "name", "other", "command_nonce", "format"}
    if command == 'save':
        allowed.add('overwrite')
    unknown = (sorted(str(key) for key in params if key not in allowed
                      and not (internal and str(key).startswith("_")))
               if isinstance(params, dict) else None)
    if unknown == []:
        return _validate_slot_argument(params, command)
    detail = ("Unknown {} argument(s): {}.".format(command, ", ".join(unknown))
              if unknown is not None else command.title() + " arguments must be an object.")
    guidance = (" Nothing was loaded. Use slot returned by save or the name used to save it; "
                "omit both only to load the newest quick save." if command == 'load' else
                " Nothing was saved. Use slot for the physical save slot or name for a named save.")
    return _slot_argument_refusal(command, detail + guidance)


def handle_load(ctx: HandlerContext, params: dict) -> dict:
    """Load a saved game."""
    refused = _validate_load_arguments(params)
    if refused is not None:
        return refused
    slot = params.get("slot")
    named = {}
    if "name" in params:
        slot = _save_slot_from_display_name(params["name"])
        named = {"name_derived": True, "display_name": params["name"]}
    if params.get("other") is True:
        # Shared saves: the player's or another vnflight slot's, loaded by choice.
        named["other"] = True
    elif params.get("other") is False and params.get("command_nonce") and not slot:
        # A nonce can redeliver a lost submission. Keep an explicit refusal
        # of shared-save permission until the client rules out such a send.
        named["other"] = False
    if "slot" in params or "name" in params:
        result = _run_transport_bounded_command(
            ctx, "load", params, slot=slot, **named)
    else:
        result = _run_transport_bounded_command(ctx, "load", params, **named)
    # _result_succeeded counts an unknown acceptance as success; an
    # unconfirmed load must not reconcile as a completed timeline jump
    # A resumed nonce whose budget or
    # read failed is unknown too: the shared verdict decides.
    from .action_outcome import action_outcome
    unknown = action_outcome(result) in {"pending", "unconfirmed"}
    if not unknown and result.get("reason") == "transport_timeout_before_submission":
        return result
    if result.pop("_load_observed", False):
        return result
    if not unknown and _result_succeeded(result):
        restored_state = result.pop("_load_state", None)
        reconcile = getattr(ctx.client, "reconcile_after_load", None)
        if callable(reconcile):
            reconcile(result)
        _reconcile_applied_timeline_jump(ctx)
        if (isinstance(restored_state, dict) or result.get("left_before_ready")
                or result.get("left_after_ready")):
            # Rows collected between the authoritative begin and ready frame
            # belong before its decision. Deliver these occurrences once;
            # static screen context must not stand in for consuming them.
            # A load the game left before its first frame (a return to the
            # title) has no frame: its rows tell what the game did next.
            take_held = getattr(ctx.client, "_take_held_events", None)
            # Unread story the load dropped is reported here, as for a load
            # the game made itself: one notice, counted before the
            # held rows are taken (its read holds what follows the boundary).
            take_notice = getattr(ctx.client, "take_load_skip_notice", None)
            notice = take_notice() if callable(take_notice) else None
            fresh_events = take_held() if callable(take_held) else []
            if isinstance(notice, dict):
                fresh_events = [notice] + list(fresh_events)
            if fresh_events:
                fresh = format_wait_text(build_wait_data(fresh_events, None, False),
                                         fmt=params.get("format", ctx.output_format))
                _merge_newer_render(result, fresh, keep_story=True)
        if isinstance(restored_state, dict):
            # This is the exact atomic frame that proved readiness. Rendering
            # another state read could silently bind a later, unseen menu.
            data = _build_decision_state_data(restored_state)
            if ctx.hooks.after_state:
                data = ctx.hooks.after_state(data)
            # Historical screen text is not fresh story, but the current
            # modal's question is necessary to interpret its restored controls.
            gs = restored_state.get("game_state") or {}
            modal_texts = gs.get("modal_texts_by_screen") or {}
            owned = [(tag, text) for tag in prompt_screens(gs)
                     for text in modal_texts.get(tag, ())]
            prompts = [text for _, text in owned]
            if prompts:
                data["_screen_texts"] = prompts
                data["_screen_text_owners"] = [tag for tag, _ in owned]
            else:
                data.pop("_screen_texts", None)
            restored = format_state_text(data, verbose=True,
                                         fmt=params.get("format", ctx.output_format),
                                         anomalies=ctx.anomaly_visibility, footer_only=True)
            restored["_data"] = data
            _merge_newer_render(result, restored, keep_story=True)
            publish(ctx, result, kind="read")
            # As state and back do: a custom-screen decision this reply
            # shows lets the next wait confirm that same screen promptly.
            _remember_delivered_actionable_screen(ctx, result, restored_state.get("screen"))
    elif unknown:
        # The old menu/automatic transaction is no longer safe to act on, but
        # uncertainty is not permission to discard unread story. A later
        # authoritative generation change will retire that held output.
        _reset_timeline_context(ctx, clear_client_prefetch=False,
                                clear_client_action_delivery=False)
    if ctx.hooks.after_command:
        result = ctx.hooks.after_command("load", result)
    return result


def handle_auto_skip(ctx: HandlerContext, params: dict) -> dict:
    """Toggle auto-skip for single-choice menus."""
    enabled = params.get("enabled")
    if enabled is None and params.get("command_nonce"):
        # A recovery repeats the original call. Run as a read-only query, it
        # would report an unconfirmed change as nothing applied.
        return refusal("invalid_arguments", "Did not run: recover an unconfirmed auto_skip by repeating "
                       "the same call, with its enabled value and the same command_nonce.")
    if enabled is None:
        # Query mode is implemented by the shim's "set" command when value
        # is omitted; there is no generic "get" command.
        result = _run_readonly_command(
            ctx, "set", params, key="auto_skip_single_choice")
        mode = "query"
    else:
        result = _run_transport_bounded_command(
            ctx, "set", params, key="auto_skip_single_choice", value=enabled)
        mode = "update"

    # ``set`` is the shim transport primitive, not the public operation. Keep
    # it for diagnostics without making a read-only auto_skip() call look like
    # a mutation to agents and API consumers.
    if isinstance(result, dict):
        result = dict(result)
        result["transport_command"] = result.get("command", "set")
        result["command"] = "auto_skip"
        result["mode"] = mode
    return result

from .handlers import (
    HandlerContext, _BACK_ALL_MAX_STEPS, _BACK_ALL_SETTLE_S, _BACK_ALL_STOP_LINE,
    _BACK_ALL_VERDICT, _TIMEOUT_WARNINGS, _bridge_unavailable_reply, _classify_back_all_step,
    _consumed_delivery, _decision_prefix_delivered, _input_prompt_preflight,
    _input_resolved_by_agent, _mark_story_only_act_result_continues, _merge_newer_render,
    _receipt_renderable, _reconcile_applied_timeline_jump,
    _remember_delivered_actionable_screen, _result_succeeded, _story_row_delivered,
    _timeout_argument_error, _unconfirmed_submission_warning, handle_state, handle_wait,
)
from .lifecycle_handlers import _run_readonly_command
