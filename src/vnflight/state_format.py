"""State-snapshot data assembly and text/JSON rendering."""

from __future__ import annotations

from .presentation import (
    presentation_snapshot,
    copy_presentation,
    copy_visual_view,
    set_presentation,
    presentation_from_state,
    enrich_pending_auto_advancing,
)
from typing import Any
from .lifecycle import (
    classify_lifecycle,
    item_is_default_focus_chrome,
)
from .input_contract import public_input_record
from .action_surface import (
    selectable_row,
    surface_overlay_state,
    with_playback_navigation,
)
from .decision import (
    decision_interactions,
    choice_surface_matches_request,
)
from .render_text import (
    render_game_label,
    render_game_text,
)
from .format_primitives import (
    tool_ref,
    _control_operation_metadata,
    _interaction_is_story_choice_candidate,
    _button_category_value,
    _button_display_label,
)
from .interaction_format import (
    _anomaly_latch_is_current,
    _attach_anomaly_note,
    _live_choices_duplicate_pending,
    _normalize_interaction_disabled,
    _interaction_lookup,
)
from .surface_format import (
    _build_pending,
    _repeats_pending_choice,
    _pending_from_choice_interactions,
    _is_pending_input_prompt_echo,
    _attach_input_controls,
    _attach_playback_status,
    _json_button_summary,
    format_pending_text,
    _align_pending_button_indices,
    _declared_modal_overlay_tags,
    modal_overlay_panel_name,
    _hidden_menu_record,
    hidden_menu_note,
    _modal_overlay_context_texts,
    categorize_buttons,
    PresentedSurface,
    format_categorized_buttons,
    _quiet_button_categories,
    _inventory_display_names,
)

# ---------------------------------------------------------------------------
# State formatting
# ---------------------------------------------------------------------------

def prompt_screens(game_state: dict) -> list:
    """Screens whose own text is the current question: modal popups and the
    screens the interaction awaits (a called screen, or a shown screen whose
    Return buttons a ui.interact() waits on)."""
    tags = list(game_state.get("modal_screens") or [])
    for awaited in game_state.get("awaited_screens") or ():
        if awaited not in tags:
            tags.append(awaited)
    return tags


def run_info(raw: dict, lifecycle: dict | None = None, pending: dict | None = None) -> dict | None:
    """The game's read-only run information in one /state read, or None
    when there is no run to describe (the title screen, or before gameplay).

    Returns ``{"stats": dict or None, "inventory": list, dict or None,
    "info_blocks": dict}``: the adapter's stats with its private keys
    (``_summary``, ``_inventory_label``...), the inventory as the shim sent
    it, and the adapter's info block metadata. Precedence: stats from
    game_state (live) > the read's own stats > the pending request's
    snapshot > the newest transcript event; inventory from game_state >
    the read's own. The bridge deliberately freezes the terminal run
    snapshot while Ren'Py resets its store, but that snapshot is historical
    once the main menu is visible and must not be presented as live state.
    State, the act and wait footers and the info tool all read this.
    """
    if lifecycle is None:
        lifecycle = classify_lifecycle(raw)
    if (lifecycle.get("context") in ("main_menu", "menu")
            or raw.get("gameplay_seen") is False):
        return None
    game_state = raw.get("game_state") or {}
    stats = game_state.get("stats")
    if stats is None and 'stats' not in game_state:
        stats = raw.get("stats", (raw.get("config") or {}).get("stats"))
    if stats is None and 'stats' not in game_state and pending:
        stats = pending.get("stats")
    if stats is None and 'stats' not in game_state:
        for ev in reversed(raw.get("transcript", [])):
            ev_stats = ev.get("stats")
            if ev_stats and isinstance(ev_stats, dict):
                stats = ev_stats
                break
    inventory = game_state.get("inventory")
    if 'inventory' not in game_state:
        inventory = raw.get("inventory")
    blocks = game_state.get("info_blocks")
    return {"stats": stats if isinstance(stats, dict) else None,
            "inventory": inventory,
            "info_blocks": blocks if isinstance(blocks, dict) else {}}


def build_state_data(raw: dict) -> dict:
    """Build structured state data from raw bridge /state response.

    Data priority: game_state (live, post-transform) > pending_request
    (snapshot from menu creation) > screen (cached screen_content) >
    transcript (historical).
    """
    if raw.get("reservation_ended"):
        return {"status": "ended", "_effective_status": "ended", "stream_closed": True,
                "reservation_ended": True, "process": raw.get("process") or "unconfirmed",
                "controls": []}
    if raw.get("status") == "ended":
        # The game process is exiting or gone: whatever surface is cached
        # (archival may still be pending) is not a live control.
        return {"status": "ended", "_effective_status": "ended", "stream_closed": True,
                "process": raw.get("process") or "unconfirmed", "controls": []}
    raw = with_playback_navigation(raw)
    status = raw.get("status", "unknown")
    lifecycle = classify_lifecycle(raw)
    data: dict[str, Any] = {
        "status": status,
        "_effective_status": lifecycle["effective_status"],
        "_lifecycle": lifecycle,
    }
    value = presentation_from_state(raw)
    set_presentation(data, snapshot=value.get("snapshot"), decision=value.get("decision"),
                     visual_view=value.get("visual_view"))
    # Dispatch evidence uses the same current-request rule as the client, even
    # before the first screen scrape. Keep it separate from layout-only rows.
    data["_decision_interactions"] = _normalize_interaction_disabled(decision_interactions(raw))
    # The bridge latches the last anomaly on /state and /status. Keep it on
    # the state data so renderers (and JSON consumers) can see a crashed game
    # without diffing the event stream — but only while it is still current
    # (unresolved: no story progress since). A resolved latch is kept under
    # _stale_anomaly for diagnostics and never presented as happening now.
    sticky_anomaly = raw.get("anomaly")
    if isinstance(sticky_anomaly, dict) and sticky_anomaly:
        if _anomaly_latch_is_current(sticky_anomaly):
            data["anomalies"] = [sticky_anomaly]
        else:
            data["_stale_anomaly"] = sticky_anomaly

    game_state = raw.get("game_state") or {}
    if game_state.get("ended_choice_request_id") and not raw.get("pending_request"):
        data["_ended_choice_request_id"] = game_state["ended_choice_request_id"]
    if "modal_screens" in game_state or "awaited_screens" in game_state:
        data["_live_prompt_screens"] = prompt_screens(game_state)
    modal_texts = game_state.get("modal_texts_by_screen") or {}
    current_modal_owned = [(tag, text) for tag in data.get("_live_prompt_screens", [])
                           for text in modal_texts.get(tag, [])]
    if current_modal_owned:
        data["_screen_texts"] = [text for _, text in current_modal_owned]
        # One entry per Text widget: the owning screen decides echoes.
        data["_screen_text_owners"] = [tag for tag, _ in current_modal_owned]
    if "input_controls" in game_state:
        data["input_controls"] = list(game_state.get("input_controls") or [])
    if isinstance(game_state.get("operator_policy"), dict):
        data["operator_policy"] = dict(game_state["operator_policy"])
    if isinstance(game_state.get("playback_status"), dict):
        data["playback_status"] = dict(game_state["playback_status"])
    if isinstance(game_state.get("timed_choice"), dict):
        data["timed_choice"] = dict(game_state["timed_choice"])
    if (not raw.get("pending_request") and game_state.get("_auto_advancing") is True
            and not game_state.get("_auto_advancing_request_id")):
        # A sole option the shim takes after its reading delay publishes no
        # request: only this flag says the controls on screen are not the
        # decision (Roadwarden's navigation bar under human pacing).
        data["_sole_option_auto_advancing"] = True
    from .act_settle import text_follows_marker
    text_follows = text_follows_marker(game_state)
    if text_follows is not None:
        # An adapter-declared surface whose text comes a moment later: the
        # act settle reads on for it (act_settle.TEXT_FOLLOWS_MAX_SECONDS).
        data["_text_follows"] = text_follows
    screen = raw.get("screen")
    button_screen = None if lifecycle.get("stale_menu_overlay") else screen
    if isinstance(screen, dict) and isinstance(screen.get("screens"), list):
        data["_visible_screens"] = list(screen["screens"])
    # A click can settle directly on a state read, without a nested wait.
    # Require the drawn title, not a page in the main-menu context.
    if (button_screen and button_screen.get("title_showing") is True
            and not button_screen.get("modal_screens") and not raw.get("pending_request")
            and not (raw.get("context") or {}).get("save_permission")):
        data["_title_controls"] = button_screen.get("buttons")
    pending = raw.get("pending_request")
    if pending:
        pending = public_input_record(pending)
    if lifecycle.get("stale_main_menu_pending"):
        pending = None
    live_interactions_provided = False
    canonical_live_interactions_provided = False
    live_interactions = None
    # A title scrape can precede its canonical frame. Do not mix its
    # buttons with the old scene's identities or availability flags.
    screen_seq = (button_screen or {}).get("_seq")
    frame_seq = game_state.get("_seq")
    newer_title = (lifecycle.get("screen_main_menu_boundary") and button_screen
                   and type(screen_seq) is int and (type(frame_seq) is not int or screen_seq > frame_seq))
    if "interactions" in game_state and not newer_title:
        live_interactions_provided = True
        canonical_live_interactions_provided = True
        live_interactions = game_state["interactions"]
    elif isinstance(button_screen, dict) and "interactions" in button_screen:
        live_interactions_provided = True
        live_interactions = button_screen.get("interactions") or []

    run = run_info(raw, lifecycle, pending)
    stats = run["stats"] if run else None
    if stats:
        summary = stats.get("_summary")
        if summary:
            data["_stats_summary"] = summary
        if stats.get("_suppress_brief"):
            data["_suppress_brief_stats"] = True
        inv_label = stats.get("_inventory_label")
        data["stats"] = {
            k: v for k, v in stats.items()
            if not str(k).startswith("_") and v is not None
        }
        if inv_label:
            data["_inventory_label"] = inv_label
    inv = run["inventory"] if run else None
    if inv:
        if isinstance(inv, list):
            data["inventory"] = _inventory_display_names(inv, with_quantity=True)
        elif isinstance(inv, dict):
            data["inventory"] = inv

    config = raw.get("config")
    if config:
        data["config"] = config

    # Pending: game_state is the canonical source for choice labels
    # and order (the shim's scraper runs the augmenter pipeline every
    # tick, so synthesized items and live sensitivity both flow
    # through).  Fall back to pending when game_state is empty.
    if pending:
        ptype = pending.get("type", "")
        if ptype in ("choice_request", "choices"):
            enriched = dict(pending)
            enriched["button_categories"] = (
                game_state.get("button_categories")
                or (button_screen or {}).get("button_categories")
                or pending.get("button_categories"))
            owns_choices = choice_surface_matches_request(pending, game_state)
            use_live_choice_rows = owns_choices and not _live_choices_duplicate_pending(
                pending,
                game_state,
            )
            if use_live_choice_rows and "choices" in game_state:
                enriched["choices"] = game_state["choices"]
            if use_live_choice_rows and "full_items" in game_state:
                enriched["full_items"] = game_state["full_items"]
            if not owns_choices:
                enriched["interactions"] = decision_interactions(raw)
            elif live_interactions_provided:
                enriched["interactions"] = live_interactions
                has_live_choice_interactions = any(
                    isinstance(interaction, dict)
                    and (
                        interaction.get("source") == "choice"
                        or interaction.get("type") == "choice"
                    )
                    for interaction in (live_interactions or [])
                )
                has_pending_choice_interactions = any(
                    isinstance(interaction, dict)
                    and (
                        interaction.get("source") == "choice"
                        or interaction.get("type") == "choice"
                    )
                    for interaction in (pending.get("interactions") or [])
                )
                if (
                    (canonical_live_interactions_provided or pending.get("interactions"))
                    and not live_interactions
                    and not has_pending_choice_interactions
                    and "choices" not in game_state
                    and "full_items" not in game_state
                ):
                    enriched["choices"] = []
                    enriched["full_items"] = []
                elif (
                    canonical_live_interactions_provided
                    and live_interactions
                    and not has_live_choice_interactions
                    and not has_pending_choice_interactions
                    and "choices" not in game_state
                    and "full_items" not in game_state
                ):
                    enriched["choices"] = []
                    enriched["full_items"] = []
            elif game_state.get("promoted_buttons"):
                enriched["promoted_buttons"] = game_state["promoted_buttons"]
            enriched = enrich_pending_auto_advancing(enriched, raw)
            data["pending"] = _build_pending(enriched)
        elif ptype == "input_request":
            data["pending"] = _build_pending(pending)
            if lifecycle.get("context") == "game_menu":
                data["pending"]["covered"] = True
        data["_pending_raw"] = pending

    # Screen buttons: game_state (post-transform, no ChoiceReturn) >
    # pending.screen_buttons (initial push) > screen.buttons (raw). At an
    # explicit main-menu boundary the separate screen read is newer than the
    # lagging game_state/context pair, so it becomes authoritative.
    button_interactions = [
        it for it in live_interactions or []
        if (it.get("source") == "button"
            or (it.get("source") != "choice" and it.get("type") != "choice"))
    ]
    interaction_lookup = _interaction_lookup(button_interactions)
    if lifecycle.get("screen_main_menu_boundary") and button_screen:
        btn_source = [
            b for b in button_screen.get("buttons", [])
            if "ChoiceReturn" not in b.get("actions", [])
        ]
    elif "screen_buttons" in game_state:
        btn_source = game_state["screen_buttons"]
    elif pending and pending.get("screen_buttons"):
        btn_source = pending["screen_buttons"]
    else:
        raw_btns = button_screen.get("buttons", []) if button_screen else []
        # Filter ChoiceReturn from raw screen (those are shown as choices).
        btn_source = [b for b in raw_btns
                      if "ChoiceReturn" not in b.get("actions", [])]
    def projected_buttons(source):
        # Both ordinary and modal screens use the same availability evidence.
        # Raw indices include disabled widgets, so match by id or unique label.
        buttons = []
        for btn in source or ():
            if item_is_default_focus_chrome(btn) or btn.get("hidden"):
                continue
            label = _button_display_label(btn)
            if not label:
                continue
            if btn.get("id") is not None:
                by_id = [it for it in button_interactions if it.get("id") == btn["id"]]
                interaction = by_id[0] if len(by_id) == 1 else None
            else:
                interaction = interaction_lookup.get((btn.get("screen", ""), label))
            if interaction and interaction.get("hidden"):
                continue
            entry: dict[str, Any] = {"label": label}
            entry.update(_control_operation_metadata(interaction, btn))
            identity = btn.get("id") or (interaction or {}).get("id")
            if identity:
                entry["id"] = identity
            if btn.get("screen"):
                entry["screen"] = btn["screen"]
            if not selectable_row(btn) or (interaction and not selectable_row(interaction)):
                entry["disabled"] = True
            annotation = btn.get("annotation") or (interaction or {}).get("annotation")
            if annotation:
                entry["annotation"] = annotation
            idx = btn.get("index")
            if idx is None and interaction:
                idx = interaction.get("index")
            if idx is not None:
                entry["index"] = idx
            cat = _button_category_value(btn, interaction)
            if cat:
                entry["_category"] = cat
            buttons.append(entry)
        return buttons

    buttons = projected_buttons(btn_source)
    if buttons:
        data["buttons"] = buttons

    # Store interactions for downstream consumers (CLI, MCP).
    if live_interactions_provided:
        data["_interactions"] = _normalize_interaction_disabled(
            live_interactions or [])

    # Capture game-registered button categories from canonical state first,
    # falling back to screen_content for older shim snapshots.
    if game_state.get("button_categories"):
        data["_button_categories"] = game_state["button_categories"]
    elif button_screen and button_screen.get("button_categories"):
        data["_button_categories"] = button_screen["button_categories"]
    elif pending and pending.get("button_categories"):
        data["_button_categories"] = pending["button_categories"]

    # Main-menu pages (About, Help, etc.) have no story-event counterpart.
    # Render their current text without treating gameplay HUD text as narration.
    # Rule D2: the shim publishes this text for the whole main-menu context
    # (before_main_menu, scenes called from the title), not only the title.
    if button_screen and button_screen.get("main_menu") is True:
        if button_screen.get("texts"):
            data["_screen_texts"] = button_screen["texts"]
            data.pop("_screen_text_owners", None)

    # Coverage belongs to the canonical scrape even when screen text scraping
    # is off. Keep covered input ownership, but withdraw covered choice rows.
    overlay, coverage_source = surface_overlay_state(game_state, screen, pending)
    overlay = bool(overlay or lifecycle.get("suspended_game_menu_pending"))
    if overlay:
        ptype = pending.get("type", "") if pending else ""
        # A declared-modal overlay is a full-screen panel: the player sees it
        # INSTEAD of the scene. Record what it covers before the covered menu
        # is dropped, so the response can say so instead of silently
        # presenting a surface with one decision quietly missing.
        modal_tags = _declared_modal_overlay_tags(screen, game_state, pending)
        if lifecycle.get("suspended_game_menu_pending"):
            # Ren'Py's child menu suspends its parent's request; it does not
            # resolve it. Keep bridge ownership intact but expose only the
            # current native menu's controls, just like a covering modal.
            modal_tags = modal_tags or [
                (raw.get("context") or {}).get("current_screen") or "game_menu"]
        if modal_tags:
            data["_modal_overlay_screens"] = modal_tags
            # The agent-facing name of the panel, recorded whether or not it
            # covers a numbered menu.  A refusal aimed at a control on the
            # surface UNDERNEATH has no _hidden_menu to read the name from.
            data["_modal_overlay_panel"] = modal_overlay_panel_name(
                modal_tags, screen)
        # Suppress stale pending choices when an overlay is on top.
        if ptype in ("choice_request", "choices") or lifecycle.get("suspended_game_menu_pending"):
            if modal_tags:
                hidden = _hidden_menu_record(
                    modal_tags, data.get("pending"), pending, screen,
                )
                if hidden:
                    data["_hidden_menu"] = hidden
            data.pop("pending", None)
            data.pop("_pending_raw", None)
        data["_overlay_active"] = True
        # Coverage and panel identity are different facts. The canonical
        # actionable packet need not carry panel instance generations.
        identity_source = screen or coverage_source
        identity_tags = sorted({
            str(tag) for tag in (
                list(identity_source.get("modal_screens") or [])
                + list(identity_source.get("overlay_screens") or [])
            ) if str(tag)
        })
        # The open panel's display name, modal or not, for refusals:
        # only names the game gave its screens, never raw tags, and only the
        # active (non-passive) overlays.
        active_tags = (screen or {}).get("active_overlays")
        if not isinstance(active_tags, list):
            active_tags = identity_tags
        screen_names = (screen or {}).get("screen_names")
        panel_names = list(dict.fromkeys(
            str(screen_names[tag]) for tag in active_tags
            if isinstance(screen_names, dict) and screen_names.get(tag)))
        if panel_names:
            data["_overlay_panel"] = " + ".join(panel_names)
        if identity_tags:
            generations = identity_source.get("overlay_generations") or {}
            data["_overlay_snapshot_identity"] = (
                tuple(identity_tags),
                tuple(sorted(
                    (tag, str(generations[tag]))
                    for tag in identity_tags if tag in generations
                )),
            )
        # Show live screen buttons (post-transform from game_state).
        ov_btn_source = (
            game_state["screen_buttons"] if "screen_buttons" in game_state
            else (screen.get("buttons", []) if screen else []))
        ov_btn_source = [b for b in ov_btn_source or []
                         if not b.get("hidden") and "ChoiceReturn" not in b.get("actions", [])
                         and ("screen_buttons" in game_state or not identity_tags
                              or b.get('screen') in identity_tags)]
        ov_btn_source = list(ov_btn_source)
        for btn in game_state.get("promoted_buttons") or []:
            if (not btn.get("hidden") and btn.get("screen") in identity_tags
                    and not any(b.get("id") == btn.get("id") for b in ov_btn_source if b.get("id"))):
                ov_btn_source.append(btn)
        if not ov_btn_source:
            # A custom modal Return screen may publish interactions without
            # a separate button list. Keep only controls owned by that modal;
            # underlying story choices remain hidden.
            # A menu may itself use a modal screen. Its fresh canonical choice
            # rows already passed the shim's native ownership check; their
            # rendered button copies were deliberately removed from screen_buttons.
            # An older game_state cannot override a newer covering screen.
            screen_seq, state_seq = (screen or {}).get('_seq'), game_state.get('_seq')
            fresh_owned_menu = (
                "screen_buttons" in game_state and canonical_live_interactions_provided
                and type(screen_seq) is int and type(state_seq) is int
                and state_seq > screen_seq
                and not data.get('_hidden_menu') and not modal_tags
                and pending and pending.get('id') == game_state.get('choice_request_id'))
            ov_btn_source = [dict(it, label=it.get("display_label"), category="actions")
                             for it in (live_interactions or [])
                             if not it.get("hidden") and (
                                 (it.get("screen") in identity_tags and it.get("type") == "choice")
                                 or (fresh_owned_menu and it.get("source") == "choice"))]
        data.pop("buttons", None)
        overlay_buttons = projected_buttons(ov_btn_source)
        if overlay_buttons:
            data["buttons"] = overlay_buttons
        # Include text owned by the active modal as context (e.g. a confirm
        # prompt or shop resources).  Registered passive overlays may remain
        # visible behind a modal choice screen.  Their cumulative scrollback
        # is delivered chronologically from drainable screen_content events;
        # copying it here as modal context renders the same block a second
        # time and moves it after later narration.
        if screen:
            ov_texts = _modal_overlay_context_texts(screen)
            if ov_texts:
                data["_screen_texts"] = ov_texts
                data.pop("_screen_text_owners", None)

    if not data.get("pending") and not data.get("_overlay_active"):
        live_pending = _pending_from_choice_interactions(
            live_interactions or [])
        if live_pending:
            live_choices = [row for row in live_interactions or []
                            if _interaction_is_story_choice_candidate(row)
                            and not row.get("caption") and not row.get("disabled")]
            if len(live_choices) == 1 and live_choices[0].get("_auto_advancing") is True:
                live_pending["_auto_advancing"] = True
            live_pending["button_categories"] = data.get("_button_categories")
            # Read from screen buttons, not published by a menu: the screen's
            # other buttons are still live beside it (PresentedSurface).
            live_pending["_screen_choices"] = True
            if canonical_live_interactions_provided:
                # Which publication these rows came from: binding them later
                # needs the same publication, not merely the same labels.
                for key, name in (("_seq", "_rows_seq"), ("choice_request_id", "_rows_request_id")):
                    if game_state.get(key) is not None:
                        live_pending[name] = game_state[key]
            data["pending"] = _build_pending(live_pending)
            data["_pending_raw"] = live_pending

    # Drop screen buttons that duplicate a pending choice. A `call screen`
    # choice screen (plain Return() buttons) records each option as both a
    # choice-category screen button AND — once a pending choice block is
    # built or synthesized above — a pending choice, so without this the
    # same option renders twice (choices 1-N, then phantom buttons N+1..)
    # and act(N) ranges inflate. Runs after both pending paths so it covers
    # the synthesized case too. Skipped under overlay (pending is popped).
    _pending_block = data.get("pending")
    if (isinstance(_pending_block, dict)
            and _pending_block.get("type") == "choice"
            and data.get("buttons")):
        # Drop only buttons that are choice DUPLICATES: in the "choices"
        # category (call-screen Return() buttons the shim tags that way;
        # raw-screen ChoiceReturn buttons are already filtered upstream). A
        # coincidental same-label button in another category (topics/nav/
        # info) is a real action and is kept, so numbered_button_count /
        # act(N) range stay correct.
        _choices = _pending_block.get("choices") or []
        if _choices:
            _deduped = [b for b in data["buttons"] if not _repeats_pending_choice(b, _choices)]
            if len(_deduped) != len(data["buttons"]):
                if _deduped:
                    data["buttons"] = _deduped
                else:
                    data.pop("buttons", None)

    _align_pending_button_indices(data)
    return data


def format_state_text(
    data: dict,
    verbose: bool = False,
    fmt: str = "text",
    *,
    include_details: bool = True,
    footer_only: bool = False,
    anomalies: str = "errors",
) -> dict:
    """Format structured state data, attaching any anomaly note.

    ``footer_only`` is the view an action result returns: screen text,
    controls and the summary footer, without state's own JSON status line
    or pacing guidance. No render lists stats, inventory or the bridge
    config; the info tool reads the game's information.
    """
    surface = PresentedSurface(data)
    projected = dict(data, pending=surface.pending, _button_categories=surface.categories)
    if data.get("_screen_texts") and surface.pending:
        projected["_screen_texts"] = [text for text in data["_screen_texts"]
                                      if not _is_pending_input_prompt_echo(text, surface.pending)]
    result = _attach_anomaly_note(
        _format_state_text_core(
            projected, verbose, fmt, include_details=include_details,
            footer_only=footer_only, surface=surface),
        data,
        anomalies,
    )
    # Every composed state carries its controls, an empty view too: the key
    # proves a completed state read (the MCP cancellation barrier needs it).
    result['controls'] = surface.controls_for(result)
    if isinstance(data.get("operator_policy"), dict):
        result["operator_policy"] = dict(data["operator_policy"])
    copy_visual_view(result, data)
    result = _attach_playback_status(result, data, fmt)
    if not footer_only and not result.get("pacing_guidance") and not data.get("pending"):
        from .action_surface import line_awaits_click, video_playing
        from .settle import _rendered_game_controls
        if line_awaits_click(data.get("playback_status")):
            # The game holds its line for a click: say so as wait() does,
            # not only "status: playing". An action's footer
            # view stays quiet (owner decision).
            result["pacing_guidance"] = "Auto-advance is off; call {} to continue.".format(
                tool_ref("advance"))
        elif (video_playing(data.get("playback_status"))
                and not _rendered_game_controls(dict(result, _data=data))):
            # As for wait(): behind the game's own controls it is scenery.
            result["pacing_guidance"] = "A video is playing; call {} to continue.".format(tool_ref("wait"))
    return _attach_input_controls(result, data)


def state_status_line(data: dict) -> str:
    """The status line state shows: the game mod's one-line summary (e.g.
    "Day 3 | 12h before dusk | Scholar, HP 3/4 | Food: hungry"), as act and
    wait end with it; empty without one. The stats themselves are info's."""
    summary = data.get("_stats_summary")
    return render_game_label(summary) if summary else ""


_QUIET_GAME_STATUSES = frozenset({
    "waiting_for_input", "running", "idle", "playing", "menu", "setup", "screen_actions",
    "blocked_on_choice", "blocked_on_input",
})


def state_game_status(data: dict, verbose: bool) -> str | None:
    """The game's lifecycle value state text shows, or None.

    Brief text shows ``status: <value>`` only when it has no status line
    and nothing to act on. Full text shows it when there's no pending choice
    (redundant with CHOICE REQUIRED header) and no overlay active (redundant
    with overlay buttons), unless a routine value sits beside buttons.
    Still useful for advancing, left_to_title, or input_request.
    """
    status = data.get("_effective_status", data.get("status", "unknown"))
    if not verbose:
        if (state_status_line(data) or data.get("_stats_summary") or data.get("_suppress_brief_stats")
                or data.get("pending")
                or any(not b.get("disabled") for b in data.get("buttons") or [])):
            return None
        return status
    if data.get("pending") or data.get("_overlay_active", False):
        return None
    if status not in _QUIET_GAME_STATUSES or not data.get("buttons"):
        return status
    return None


def _format_state_text_core(
    data: dict,
    verbose: bool = False,
    fmt: str = "text",
    *,
    include_details: bool = True,
    footer_only: bool = False,
    surface=None,
) -> dict:
    """Format structured state data for agents."""
    if data.get("reservation_ended"):
        return {"status": "ended", "stream_closed": True, "reservation_ended": True,
                "text": "Reservation ended. No live controls remain.", "controls": []}
    if data.get("stream_closed"):
        process = data.get("process") or "unconfirmed"
        return {"status": "ended", "stream_closed": True, "process": process,
                "text": "Game closed (process {}). No live controls remain.".format(process),
                "controls": []}
    if fmt == "json":
        # Return structured data directly.
        out = dict(data)
        effective_status = out.pop("_effective_status", None)
        out.pop("_suppress_brief_stats", None)
        # Game information is the info tool's; the status line stays.
        for key in ("stats", "inventory", "config"):
            out.pop(key, None)
        # Public JSON must retain screen context when internal keys are stripped.
        if out.get("_screen_texts"):
            out["screen_text"] = list(out["_screen_texts"])
        if effective_status is not None:
            raw_status = out.get("status")
            if raw_status != effective_status:
                out["_raw_status"] = raw_status
            out["status"] = effective_status
        btns = out.pop("buttons", None)
        if btns and surface is not None:
            # The same residual summary wait JSON gives: rows pending.actions
            # lists are not repeated, and each row reads as text shows it.
            if surface.buttons:
                out["buttons"] = _json_button_summary(surface.buttons)
                out["_buttons_categorized"] = surface.buttons
        elif btns:
            out["buttons"] = categorize_buttons(btns)
        if not verbose and not footer_only and state_status_line(data):
            # The line brief text shows; friendly JSON's status (result_json).
            out["_status_line"] = state_status_line(data)
        if state_game_status(data, verbose):
            # The lifecycle value text shows; friendly JSON's game_status.
            out["_game_status"] = state_game_status(data, verbose)
        return out
    if not verbose:
        brief_str = state_status_line(data)
        if state_game_status(data, verbose):
            brief_str = f"status: {state_game_status(data, verbose)}"
        out: dict[str, Any] = {}
        if include_details and data.get("_screen_texts"):
            out["screen_text"] = "\n".join(render_game_text(text) for text in data["_screen_texts"])
        if brief_str:
            out["brief"] = brief_str
        pending = data.get("pending")
        if pending:
            out["pending"] = format_pending_text(pending)
            if isinstance(data.get("_pending_raw"), dict):
                out["_pending_raw"] = data["_pending_raw"]
            if isinstance(presentation_snapshot(data), dict):
                copy_presentation(out, data)
        note = hidden_menu_note(data)
        if note:
            out["overlay_note"] = note
        buttons = data.get("buttons")
        if buttons and 'buttons' in surface.visible_sections():
            cats = _quiet_button_categories(surface.buttons, fmt)
            if cats:
                out["buttons"] = format_categorized_buttons(
                    cats, data.get("_button_categories"))
                out["_buttons_categorized"] = cats
        return out

    pending = data.get("pending")
    out: dict[str, Any] = {}
    if not footer_only and state_game_status(data, verbose):
        # An action's footer view (load, back, the advance recovery) shows
        # screen text, controls and the summary line, not the lifecycle value.
        out["status"] = state_game_status(data, verbose)
    # Overlay screen texts (post-transform context like shop resources).
    screen_texts = data.get("_screen_texts")
    if screen_texts:
        out["text"] = "\n".join(render_game_text(text) for text in screen_texts)
    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note
    if pending:
        out["pending"] = format_pending_text(pending)
        if isinstance(data.get("_pending_raw"), dict):
            out["_pending_raw"] = data["_pending_raw"]
        if isinstance(presentation_snapshot(data), dict):
            copy_presentation(out, data)
    buttons = data.get("buttons")
    extra_cats = data.get("_button_categories")
    if buttons:
        cats = _quiet_button_categories(surface.buttons, fmt)
        if cats:
            formatted = format_categorized_buttons(cats, extra_cats)
            if formatted:
                out["buttons"] = formatted
            out["_buttons_categorized"] = cats
    # The footer is the game mod's one-line summary, as act and wait end
    # with it. Stats, inventory and the bridge config are not repeated in
    # replies: the info tool reads the game's information.
    summary = data.get("_stats_summary")
    if summary:
        out["_footer"] = "  " + render_game_label(summary)
    return out
