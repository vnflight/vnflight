# -*- coding: utf-8 -*-
# =========================================================================
# Shared Pipeline State
# =========================================================================
#
# A dict shared across menu augmenters, screen transforms, and action
# transforms within a single menu cycle.  Reset at the start of each
# menu presentation.  Augmenters write discoveries (e.g. which values
# are attitudes vs class actions), and downstream transforms read them.
#
# Accessible as ctx["shared"] in augmenters and context["shared"] in
# action transforms.

_vnf_runtime._vnf_pipeline_shared = _VNF_NATIVE_DICT_TYPE()

# =========================================================================
# Screen Data Transform Pipeline
# =========================================================================
#
# After _vnf_walk_screen extracts raw data from the displayable tree,
# a series of transform passes process the data before it is sent to
# the bridge.  Each pass is a function(data) -> data that receives
# and returns the same dict structure:
#   {"texts": [...], "choices": [...], "value_map": {...}, "buttons": [...]}
#
# Passes run in priority order (lower first).  Game-specific mods can
# register additional passes via _vnf_add_screen_transform().

_vnf_screen_transforms = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_screen_transform(fn, priority=50):
    """Register a screen-data transform pass.

    Args:
        fn: callable(data_dict) -> data_dict
        priority: int, lower runs first (default 50)
    """
    _vnf_validate_adapter_callback(fn, priority)
    _vnf_screen_transforms[:] = _vnf_bi_sorted(_vnf_screen_transforms + [(priority, fn)], key=lambda x: x[0])

def _vnf_apply_screen_transforms(per_screen):
    """Run all registered transforms on per-screen scraped data.

    Each transform receives and returns a list of per-screen dicts:
        [{"_tag": "nvl", "texts": [...], "choices": [...],
          "buttons": [...], "value_map": {...}}, ...]

    Transforms can drop entire screens, modify per-screen data,
    or perform cross-screen analysis.
    """
    for _prio, fn in _vnf_screen_transforms:
        try:
            # A rejected return must not leave a mutated preceding frame.
            # Copy public containers, retaining native objects and choice
            # values (which may themselves be game-owned lists or dicts).
            candidate = []
            for screen in per_screen:
                row = dict(screen)
                for key in ("texts", "choices"):
                    row[key] = list(screen.get(key, []))
                row["buttons"] = _vnf_copy_transform_data(screen.get("buttons", []))
                row["value_map"] = dict(screen.get("value_map", {}))
                candidate.append(row)
            transformed = fn(candidate)
            if (not _vnf_is_list(transformed)
                    or not _vnf_bi_all(_vnf_is_mapping(screen) for screen in transformed)):
                _vnf_log(u"Screen transform {} returned invalid data; keeping the previous frame".format(
                    getattr(fn, "__name__", _vnf_bi_type(fn).__name__)))
                continue
            normalized = []
            # A transform may rebuild each row from its public fields.
            # Preserve native interaction evidence on retained screens.
            interactive = _VNF_NATIVE_SET_TYPE(s.get("_tag") for s in per_screen
                if s.get("_other_interactive") and s.get("_tag") is not None)
            for screen in transformed:
                row = dict(screen)
                if row.get("_tag") in interactive:
                    row["_other_interactive"] = True
                for key in ("texts", "choices", "buttons"):
                    row.setdefault(key, [])
                row.setdefault("value_map", {})
                if (not isinstance(row.get("_tag"), basestring)
                        or not _vnf_bi_all(_vnf_is_list(row[key]) for key in ("texts", "choices", "buttons"))
                        or not _vnf_is_mapping(row["value_map"])
                        or not _vnf_bi_all(_vnf_is_mapping(button) for button in row["buttons"])
                        # Contents too: merging offsets value_map keys and
                        # dedup hashes texts on every scrape.
                        or not _vnf_bi_all(_vnf_bi_type(key) in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))
                                           for key in row["value_map"])
                        or not _vnf_bi_all(isinstance(text, basestring) for text in row["texts"])):
                    raise ValueError("Invalid screen transform containers")
                normalized.append(row)
            per_screen = normalized
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("screen_transform", fn, _vnf_bi_type(exc).__name__)
            _vnf_log(u"Screen transform error in {}: {}".format(
                getattr(fn, "__name__", _vnf_bi_type(fn).__name__),
                _vnf_tb_module.format_exc()))
    return per_screen

# --- Built-in transforms ---

def _vnf_transform_drop_internal_screens(per_screen):
    """Drop screens belonging to the LLM player shim itself."""
    return [s for s in per_screen if not s["_tag"].startswith("vnf_")]

def _vnf_transform_drop_null_unlabelled(per_screen):
    """Drop buttons whose only actions are NullAction/None and
    that have no meaningful label.  These are decorative widgets
    (e.g. status icons, empty hotspots) that an LLM cannot act on.
    A name taken from neighbouring text does not make one a control."""
    null_actions = {"NullAction", "None", "none"}
    for scr in per_screen:
        scr["buttons"] = [
            b for b in scr["buttons"]
            if not (
                _vnf_bi_all(a in null_actions for a in b.get("actions", []))
                and (b.get("label", "") in ("", "[unlabelled]")
                     or b.get("_label_source") == "image")
            )
        ]
    return per_screen

def _vnf_transform_drop_duplicate_texts(per_screen):
    """Drop repeated visits to the same Text widget within each screen.

    The walker can reach one widget through several paths, as with
    buttons. Equal texts drawn by different widgets are both shown: a
    stat column hbox(vbox("STR", "DEX"), vbox("5", "5")) is not one "5"
    Overlapping copies (a drop shadow in a Fixed) cannot be
    told from positioned siblings without layout, so they stay. Rows
    without aligned identities (another transform reshaped the texts)
    keep the former rule: consecutive equal values collapse.
    """
    for scr in per_screen:
        if not scr.get("texts"):
            continue
        texts = scr["texts"]
        text_sections = scr.get("_text_sections", [])
        text_paths = scr.get("_text_paths", [])
        text_ids = scr.get("_text_ids", [])
        by_identity = len(text_ids) == len(texts)
        keep_indices = []
        seen = set()
        for i, t in enumerate(texts):
            if by_identity:
                if text_ids[i] in seen:
                    continue
                seen.add(text_ids[i])
            elif keep_indices and t == texts[keep_indices[-1]]:
                continue
            keep_indices.append(i)
        scr["texts"] = [texts[i] for i in keep_indices]
        if len(text_sections) == len(texts):
            scr["_text_sections"] = [
                text_sections[i] for i in keep_indices]
        if len(text_paths) == len(texts):
            scr["_text_paths"] = [text_paths[i] for i in keep_indices]
        if by_identity:
            scr["_text_ids"] = [text_ids[i] for i in keep_indices]
    return per_screen

def _vnf_transform_drop_duplicate_buttons(per_screen):
    """Deduplicate repeated visits to the same widget within each screen.

    The displayable tree walker can find the same button through multiple
    paths (e.g. viewport wrapper AND inner vbox), producing duplicates.
    """
    for scr in per_screen:
        if not scr.get("buttons"):
            continue
        seen = set()
        deduped = []
        for btn in scr["buttons"]:
            widget = btn.get("_displayable")
            if widget is not None:
                identity = _vnf_bi_id(widget)
                if identity in seen:
                    continue
                seen.add(identity)
            # A mod-generated row without a widget carries no evidence
            # that it duplicates another control, even if labels match.
            deduped.append(btn)
        scr["buttons"] = deduped
    return per_screen

_vnf_add_screen_transform(_vnf_transform_drop_internal_screens, priority=5)
_vnf_add_screen_transform(_vnf_transform_drop_null_unlabelled, priority=10)
_vnf_add_screen_transform(_vnf_transform_drop_duplicate_texts, priority=20)
_vnf_add_screen_transform(_vnf_transform_drop_duplicate_buttons, priority=25)

# =========================================================================
# Menu Item Augmenter Pipeline
# =========================================================================
#
# After the menu wrapper builds the initial choices/value_map from
# Ren'Py's menu items, the augmenter pipeline can modify them before
# the action transform pipeline runs.  Augmenters receive a context
# dict with: raw_ast_items, display_ast_items, items, choices, value_map, next_idx,
# pre_sets, pre_resolve_steps. Return the modified ctx to commit row
# edits, or None to commit only shared observer state.
#
# Registered via _vnf_add_menu_augmenter(fn, priority).

_vnf_menu_augmenters = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_menu_augmenter(fn, priority=50):
    """Register a menu item augmenter at the given priority.

    Args:
        fn: callable(ctx_dict) -> ctx_dict or None
        priority: int, lower runs first (default 50)
    """
    _vnf_validate_adapter_callback(fn, priority)
    _vnf_menu_augmenters[:] = _vnf_bi_sorted(_vnf_menu_augmenters + [(priority, fn)], key=lambda x: x[0])

def _vnf_apply_menu_augmenters(ctx):
    """Commit each valid adapter edit without sharing mutable row containers."""
    def copy_data(value, key=None):
        # These values identify the engine's original actions/return values.
        # Copy their containing table, never the game objects themselves.
        if key == "items":
            return _VNF_NATIVE_LIST_TYPE(value)
        if key == "value_map":
            return _VNF_NATIVE_DICT_TYPE(value)
        if key == "_choice_value":
            return value
        if _vnf_is_mapping(value):
            return _VNF_NATIVE_DICT_TYPE(
                (name, copy_data(child, name)) for name, child in value.items())
        if _vnf_is_list(value):
            return _VNF_NATIVE_LIST_TYPE(copy_data(child) for child in value)
        if isinstance(value, _VNF_NATIVE_SET_TYPE):
            return _VNF_NATIVE_SET_TYPE(value)
        return value

    def valid(result):
        if not _vnf_is_mapping(result):
            return False
        rows, values = result.get("choices"), result.get("value_map")
        next_idx = result.get("next_idx")
        integer_types = (_vnf_bi_type(0), _vnf_bi_type(1 << 64))
        if (not _vnf_is_list(rows) or not _vnf_is_mapping(values)
                or _vnf_bi_type(next_idx) not in integer_types or next_idx < 1
                or _vnf_bi_any(_vnf_bi_type(key) not in integer_types or key < 1 or key >= next_idx
                       for key in values)):
            return False
        seen = _VNF_NATIVE_SET_TYPE()
        for row in rows:
            if not _vnf_is_mapping(row) or not isinstance(row.get("label"), basestring):
                return False
            if row.get("disabled") or row.get("caption"):
                continue
            index = row.get("index")
            if (_vnf_bi_type(index) not in integer_types or index not in values or index in seen):
                return False
            seen.add(index)
        for field in ("pre_sets", "pre_resolve_steps"):
            table = result.get(field)
            if not _vnf_is_mapping(table):
                return False
            for index, steps in table.items():
                if _vnf_bi_type(index) not in integer_types or index not in seen or not _vnf_is_sequence(steps):
                    return False
                for step in steps:
                    if field == "pre_sets":
                        if (not _vnf_is_sequence(step) or len(step) != 2
                                or not isinstance(step[0], basestring)):
                            return False
                    elif not _vnf_is_mapping(step):
                        return False
        return _vnf_is_mapping(result.get("shared"))

    for _prio, _fn in _vnf_menu_augmenters:
        try:
            candidate = copy_data(ctx)
            result = _fn(candidate)
            if result is None:
                # Observers may learn facts without changing the menu.
                # Their row edits still require a valid returned context.
                if _vnf_is_mapping(candidate.get("shared")):
                    ctx = dict(ctx, shared=copy_data(candidate["shared"]))
            else:
                if not valid(result):
                    _vnf_log("Menu augmenter returned invalid data; keeping previous choices")
                    continue
                ctx = result
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("menu_augmenter", _fn, _vnf_bi_type(exc).__name__)
            _vnf_log("Menu augmenter error: "
                     + _vnf_text(_vnf_tb_module.format_exc()))
    return ctx

# =========================================================================
# Action Transform Pipeline
# =========================================================================
#
# After choices (from _vnf_patched_menu) and screen buttons (from
# _vnf_scrape_visible_screens) are collected, the action transform
# pipeline processes the combined list.  Each transform can filter,
# annotate, promote buttons to choices, or reorder actions.
#
# Transforms are registered via _vnf_add_action_transform(fn, priority).

_vnf_action_transforms = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_action_transform(fn, priority=50):
    """Register an action transform.

    Args:
        fn: callable(actions, context) -> actions
            actions: list of action dicts with keys:
                label, source ("choice"|"button"), screen,
                actions (list of action type names),
                action_strs (list of action repr strings),
                index, disabled, caption, modal
            context: dict with keys:
                has_modal, modal_screens, has_choices,
                choice_labels
        priority: int, lower runs first (default 50)
    """
    _vnf_validate_adapter_callback(fn, priority)
    _vnf_action_transforms[:] = _vnf_bi_sorted(_vnf_action_transforms + [(priority, fn)], key=lambda x: x[0])

def _vnf_copy_transform_data(value):
    # Copy public row containers, never engine objects or private locators.
    # A provider which mutates its argument then returns None must not
    # corrupt the last valid presentation. Do not deepcopy Ren'Py objects.
    if _vnf_is_mapping(value):
        return _VNF_NATIVE_DICT_TYPE((key, child if _vnf_text(key).startswith("_")
            else _vnf_copy_transform_data(child)) for key, child in value.items())
    if _vnf_is_list(value):
        return _VNF_NATIVE_LIST_TYPE(_vnf_copy_transform_data(child) for child in value)
    return value

def _vnf_valid_transform_rows(rows, aliases=False):
    if not _vnf_is_list(rows):
        return False
    for row in rows:
        if not _vnf_is_mapping(row) or row.get("source") not in ("choice", "button", "input"):
            return False
        # Rows are built and published by their text label.
        if (not isinstance(row.get("label", u""), basestring)
                or not isinstance(row.get("display_label", u"") or u"", basestring)):
            return False
        if row.get("source") == "input" and (not aliases or row.get("type") != "drag"):
            return False
        if aliases and (row.get("id") is None or row.get("id") == ""
                        or row.get("display_label") is None):
            return False
        # The categorizer consumes actions before wire publication. Unlike
        # printable list fields, these are action class names, never objects.
        if "actions" in row and (not _vnf_is_sequence(row["actions"])
                or not _vnf_bi_all(isinstance(name, basestring) for name in row["actions"])):
            return False
        for name in ("aliases", "action_strs", "action_names"):
            if (row.get(name) is not None and not isinstance(row[name], basestring)
                    and not _vnf_is_sequence(row[name])):
                return False
        for key in ("action_strs", "action_names", "aliases"):
            value = row.get(key)
            if value is not None and not isinstance(value, basestring) and not _vnf_is_sequence(value):
                return False
    return True

def _vnf_apply_action_transforms(actions, context):
    """Run all registered action transforms."""
    # Capture existing row provenance before callbacks copy/reorder it.
    # Native row ordinals and adapter grants survive presentation edits.
    originals = dict((row.get("choice_value_index"), dict(row)) for row in actions
        if row.get("source") == "choice"
        and _vnf_bi_type(row.get("choice_value_index")) in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))
        and not row.get("disabled") and not row.get("caption"))
    for _prio, fn in _vnf_action_transforms:
        # A built-in safety filter (the modal cut) fails closed like its own
        # missing-snapshot fallback: only choice rows, which the menu request
        # still guards, survive. Its fault is the shim's, not an adapter's.
        safety = fn is globals().get("_vnf_action_transform_modal_filter")
        try:
            transformed = fn(_vnf_copy_transform_data(actions), context)
            if not _vnf_valid_transform_rows(transformed):
                _vnf_log(u"Action transform {} returned invalid rows; {}".format(
                    getattr(fn, "__name__", _vnf_bi_type(fn).__name__),
                    "keeping only choice rows" if safety else "keeping previous actions"))
                if safety:
                    actions = _VNF_NATIVE_LIST_TYPE(
                        row for row in actions if row.get("source") == "choice")
                continue
            actions = _VNF_NATIVE_LIST_TYPE(_vnf_wire_row(row) for row in transformed)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            if safety:
                _vnf_log(u"Modal filter failed; keeping only choice rows: {}".format(
                    _vnf_text(_vnf_tb_module.format_exc())))
                actions = _VNF_NATIVE_LIST_TYPE(
                    row for row in actions if row.get("source") == "choice")
                continue
            _vnf_note_adapter_failure("action_transform", fn, _vnf_bi_type(exc).__name__)
            if vnf_player.debug:
                _vnf_log(
                    u"Action transform error in {}: {}".format(
                        getattr(fn, "__name__", repr(fn)),
                        _vnf_tb_module.format_exc()))
            else:
                _vnf_log("Action transform failed; keeping previous actions")
    counts = {}
    for row in actions:
        key = row.get("choice_value_index")
        if (row.get("source") == "choice" and not row.get("hidden")
                and not row.get("disabled") and not row.get("caption")
                and _vnf_bi_type(key) in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))):
            counts[key] = counts.get(key, 0) + 1
    for row in actions:
        if row.get("source") != "choice" or row.get("disabled") or row.get("caption"):
            continue
        key = row.get("choice_value_index")
        original = originals.get(key) if _vnf_bi_type(key) in (_vnf_bi_type(0), _vnf_bi_type(1 << 64)) else None
        bound = original is not None and key > 0 and counts.get(key, 0) <= 1
        if bound and "_native_choice_ordinal" in original:
            bound = row.get("_native_choice_ordinal") == original["_native_choice_ordinal"]
        if bound and original.get("_choice_policy") is not None:
            bound = row.get("_choice_policy") is original["_choice_policy"]
        if not bound:
            row.update(disabled=True, index=None, choice_value_index=None)
    return actions

# --- Screen display names ---
# Mods register friendly names for screen tags.
# Used in modal headers: [restscreen] -> [Shelter]
_vnf_screen_display_names = _VNF_NATIVE_DICT_TYPE()

@_vnf_adapter_registration
def _vnf_set_screen_display_name(screen_tag, display_name):
    """Register a friendly display name for a screen tag."""
    _vnf_validate_adapter_name(screen_tag)
    _vnf_validate_adapter_name(display_name)
    _vnf_screen_display_names[screen_tag] = display_name

# --- Overlay screen registry ---
# Mods register screens whose text/buttons need overlay scraping. Blocking
# overlays cover the choice screen; passive overlays (for example a live
# terminal behind ADV dialogue) are scraped without suppressing input.
_vnf_overlay_screens = _VNF_NATIVE_SET_TYPE()
_vnf_passive_overlay_screens = _VNF_NATIVE_SET_TYPE()
_vnf_retained_overlay_screens = _VNF_NATIVE_SET_TYPE()
# Presentation contract, separate from the input-blocking flag: a modal
# overlay is a FULL-SCREEN panel the player sees INSTEAD of the scene, so
# the consumer must present the panel as the primary surface rather than
# layering its rows over the scene's story and menu. Blocking alone does
# not imply this (Roadwarden's journal sits beside its dialogue).
_vnf_modal_overlay_screens = _VNF_NATIVE_SET_TYPE()
_vnf_runtime._vnf_overlay_instance_serial = 0
_vnf_overlay_instance_state = _VNF_NATIVE_DICT_TYPE()
_vnf_runtime._vnf_overlay_active_instance_tags = _vnf_bi_frozenset()

def _vnf_overlay_instance_generation(screen_tag, screen_displayable):
    """Return a monotonic generation for an ordinary screen instance.

    A continuously visible screen may be rebuilt with a replacement
    ScreenDisplayable, so that alone does not start a generation. After a
    sampled absence, however, a different object is a real reopen. Keeping
    the previous object referenced also prevents Python from reusing its
    identity before the comparison.
    """
    previous = _vnf_overlay_instance_state.get(screen_tag)
    if previous is None:
        _vnf_runtime._vnf_overlay_instance_serial += 1
        generation = _vnf_runtime._vnf_overlay_instance_serial
    elif previous[0] is screen_displayable:
        generation = previous[1]
    elif screen_tag in _vnf_runtime._vnf_overlay_active_instance_tags:
        generation = previous[1]
    else:
        _vnf_runtime._vnf_overlay_instance_serial += 1
        generation = _vnf_runtime._vnf_overlay_instance_serial
    _vnf_overlay_instance_state[screen_tag] = (
        screen_displayable, generation)
    return _vnf_text(generation)

def _vnf_reset_overlay_instance_generations():
    """Retire screen identities from an abandoned story timeline."""
    _vnf_overlay_instance_state.clear()
    _vnf_runtime._vnf_overlay_active_instance_tags = _vnf_bi_frozenset()

_vnf_visual_screens = _VNF_NATIVE_DICT_TYPE()

@_vnf_adapter_registration
def _vnf_register_visual_screen(screen, kind="panel", stages=1, readiness=None, revision=None, sample_ready=None):
    """Select a runtime screen; callbacks take its scraped row, never game state.

    readiness returns None (unknown), False (empty/not ready), or True.
    revision returns a small page identity, not a per-character revision.
    sample_ready may defer ordinary samples without vetoing a closing image.
    Registration does not enable see_visuals. No callback runs during drawing.
    """
    if not isinstance(screen, basestring) or not screen or len(screen) > 128:
        raise ValueError("Invalid visual screen")
    if kind not in ("map", "terminal", "panel", "none") or stages not in (1, 2):
        raise ValueError("Invalid visual screen policy")
    if ((readiness is not None and not callable(readiness))
            or (revision is not None and not callable(revision))
            or (sample_ready is not None and not callable(sample_ready))):
        raise ValueError("Visual callbacks must be callable")
    _vnf_visual_screens[screen] = (kind, stages, readiness, revision, sample_ready)

@_vnf_adapter_registration
def _vnf_register_overlay_screen(
        screen_tag, blocking=True, retain_generation=False, modal=False):
    """Register a screen for overlay scraping and delivery semantics.

    ``retain_generation`` keeps the consumer's delivered-row ledger when
    the screen disappears. A mod-provided ``_overlay_generation`` value
    then starts a new ledger explicitly.

    ``modal`` declares the PRESENTATION contract: the panel replaces the
    scene for the player, so the consumer presents its rows and its own
    buttons as the whole surface and reports the covered menu as hidden
    instead of numbering it. A modal overlay is always blocking; passing
    ``modal=True, blocking=False`` is a contradiction and blocking wins.
    """
    _vnf_validate_adapter_name(screen_tag)
    if not _vnf_bi_all(isinstance(value, bool) for value in (blocking, retain_generation, modal)):
        raise ValueError("Overlay flags must be boolean")
    _vnf_overlay_screens.add(screen_tag)
    if blocking or modal:
        _vnf_passive_overlay_screens.discard(screen_tag)
    else:
        _vnf_passive_overlay_screens.add(screen_tag)
    if retain_generation:
        _vnf_retained_overlay_screens.add(screen_tag)
    else:
        _vnf_retained_overlay_screens.discard(screen_tag)
    if modal:
        _vnf_modal_overlay_screens.add(screen_tag)
    else:
        _vnf_modal_overlay_screens.discard(screen_tag)

@_vnf_adapter_registration
def _vnf_set_overlay_presentation(screen_tag, mode):
    """Set an overlay screen's presentation mode without re-registering.

    ``"modal"`` makes the panel the primary surface (and blocking);
    ``"layered"`` restores the default delta presentation, where the
    panel's rows are layered over the scene underneath. Unknown modes
    refuse rather than silently keeping the old contract.
    """
    _vnf_validate_adapter_name(screen_tag)
    if mode not in ("modal", "layered"):
        raise ValueError(
            "unknown overlay presentation mode: " + _vnf_text(mode))
    _vnf_overlay_screens.add(screen_tag)
    if mode == "modal":
        _vnf_passive_overlay_screens.discard(screen_tag)
        _vnf_modal_overlay_screens.add(screen_tag)
    else:
        _vnf_modal_overlay_screens.discard(screen_tag)

def _vnf_visible_modal_overlay_tags(per_screen, modal_tags):
    """Registered modal-presentation overlays currently on screen.

    Screen order, not registration order: the consumer renders the panel
    bodies in the order the layer stacked them, and a tag that is
    registered but not currently shown must not appear at all.
    """
    tags = []
    for scr_data in (per_screen or []):
        tag = scr_data.get("_tag")
        if not tag or tag not in modal_tags:
            continue
        if tag in tags:
            continue
        tags.append(tag)
    return tags

# --- Menu screen registry ---
# Screens whose buttons should be suppressed during gameplay
# (context == "in_game") but shown at main_menu / game_menu.
# Common defaults: "navigation", "menu" (StP-style unified menu).
_vnf_menu_screens = _VNF_NATIVE_SET_TYPE(("navigation", "menu"))

@_vnf_adapter_registration
def _vnf_register_menu_screen(screen_tag):
    """Register a screen tag as a menu/navigation screen."""
    _vnf_validate_adapter_name(screen_tag)
    _vnf_menu_screens.add(screen_tag)

# --- Button category registry ---
# Mods register display categories for button grouping.
# Each entry: name -> (header, compact).
# The formatter reads this from screen_content events to render
# category headers and choose compact vs numbered display.
# Default categories (choices, navigation, info, other) are
# built into the formatter; game mods add their own here.
_vnf_button_categories = _VNF_NATIVE_DICT_TYPE()

@_vnf_adapter_registration
def _vnf_register_button_category(name, header, compact=False, collapse="open"):
    """Register a button display category.

    Args:
        name: Category key (set on buttons via _category field).
        header: Display header (e.g. "WAIT FOR...").
        compact: If True, render as pipe-separated inline list
                 (not numbered, not clickable by index).
        collapse: How replies that show the screen (act, wait, state,
                  load, ...) may fold the section: "open" (shown; the
                  reader may close it), "closed" (starts closed; the
                  reader may open it) or "never" (always shown).
    """
    _vnf_validate_adapter_name(name)
    _vnf_validate_adapter_name(header)
    if collapse not in ("open", "closed", "never"):
        raise ValueError("collapse must be open, closed or never")
    entry = _VNF_NATIVE_DICT_TYPE({
        "header": _vnf_text(header),
        "compact": compact is True,
    })
    if collapse != "open":
        entry["collapse"] = _vnf_text(collapse)
    _vnf_button_categories[_vnf_text(name)] = entry

# --- Info block registry ---
# Adapters group their stats into named blocks for the info tool:
# metadata only. The values still come from _vnf_get_inventory_stats();
# the stats stay flat, so change notices are unchanged. Published in
# game_state as info_blocks. Built-in blocks (STATUS, STATS, INVENTORY)
# may be re-registered by name to set their header and collapse.
_vnf_info_blocks = _VNF_NATIVE_DICT_TYPE()
_VNF_BUILTIN_INFO_BLOCKS = ("STATUS", "STATS", "INVENTORY")

@_vnf_adapter_registration
def _vnf_register_info_block(name, header, parent=None, keys=None, labels=None, collapse="open"):
    """Register an info block: a named group of stats for the info tool.

    Args:
        name: Block key; another block's parent names it.
        header: Display header (e.g. "Skills"); info(node=...) matches it.
        parent: Name of the block this one sits in (e.g. "STATS"), or
                None for a top-level block.
        keys: Stat keys the block shows, in order. A key no block lists
              stays in STATS. A key starting with "_" changes no notice
              and is shown only in a block that lists it.
        labels: {stat key: display name} for this block's rows.
        collapse: "open" (shown in full) or "closed" (info() shows the
                  header and one summary line; info(node=...) shows it).
    """
    _vnf_validate_adapter_name(name)
    _vnf_validate_adapter_name(header)
    if parent is not None:
        _vnf_validate_adapter_name(parent)
    if collapse not in ("open", "closed"):
        raise ValueError("collapse must be open or closed")
    if name in _VNF_BUILTIN_INFO_BLOCKS and (parent is not None or keys is not None):
        raise ValueError("A built-in info block takes only header, labels and collapse")
    if parent is not None and _vnf_text(parent) == _vnf_text(name):
        raise ValueError("An info block cannot be its own parent")
    key_list = _VNF_NATIVE_LIST_TYPE()
    if keys is not None:
        if not _vnf_is_sequence(keys):
            raise ValueError("keys must be a list of stat keys")
        for key in keys:
            _vnf_validate_adapter_name(key)
            if _vnf_text(key) not in key_list:
                key_list.append(_vnf_text(key))
    label_map = _VNF_NATIVE_DICT_TYPE()
    if labels is not None:
        if not _vnf_is_mapping(labels):
            raise ValueError("labels must map stat keys to display names")
        for key, label in labels.items():
            _vnf_validate_adapter_name(key)
            _vnf_validate_adapter_name(label)
            label_map[_vnf_text(key)] = _vnf_text(label)
    def names(text):
        # The names the info tool matches a block by: its header, or the
        # header without a trailing parenthetical, folded.
        text = u" ".join(_vnf_text(text).split())
        short = text.split(u" (", 1)[0].strip() if text.endswith(u")") and u" (" in text else u""
        return _VNF_NATIVE_SET_TYPE(
            part.casefold() if hasattr(part, "casefold") else part.lower()
            for part in (text, short) if part)
    own = names(header)
    siblings = [(other, block["header"]) for other, block in _vnf_info_blocks.items()
                if block.get("parent") == (_vnf_text(parent) if parent is not None else None)]
    if parent is None:
        # Built-in blocks sit at the top level under their own name until
        # an adapter gives them a header.
        siblings.extend((other, other) for other in _VNF_BUILTIN_INFO_BLOCKS
                        if other not in _vnf_info_blocks)
    for other, other_header in siblings:
        if other != _vnf_text(name) and own & names(other_header):
            raise ValueError(u"Info block {} has the same displayed name as its sibling {}: "
                             u"give it a distinct header".format(_vnf_text(name), other))
    previous = _vnf_info_blocks.get(_vnf_text(name))
    entry = _VNF_NATIVE_DICT_TYPE({
        "header": _vnf_text(header),
        # Registration order: the published mapping is unordered on Python 2.
        "order": previous["order"] if previous else len(_vnf_info_blocks),
    })
    if parent is not None:
        entry["parent"] = _vnf_text(parent)
    if key_list:
        entry["keys"] = key_list
    if label_map:
        entry["labels"] = label_map
    if collapse != "open":
        entry["collapse"] = _vnf_text(collapse)
    _vnf_info_blocks[_vnf_text(name)] = entry

# --- Screen section depth registry ---
# Mods register a section_depth per screen tag.  When the walker
# reaches that depth, each child container starts a new section.
# Texts and buttons get a `_section` index so transforms can group
# by tree position instead of pattern-matching content.

_vnf_screen_section_depths = _VNF_NATIVE_DICT_TYPE()   # tag -> int

@_vnf_adapter_registration
def _vnf_set_screen_section_depth(screen_tag, depth):
    """Register section-splitting depth for a screen.

    At that depth in the widget tree, each child starts a new
    section (0-indexed).  All descendant texts/buttons inherit
    the section index.
    """
    _vnf_validate_adapter_name(screen_tag)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise ValueError("Screen section depth must be a nonnegative integer")
    _vnf_screen_section_depths[screen_tag] = depth

def _vnf_group_by_section(scr, depth=None):
    """Group a per-screen dict's texts and buttons by section.

    If depth is None, uses pre-computed _section indices.
    If depth is an int, groups by path[depth] child index instead
    (allows grouping at any tree depth without pre-registration).

    Returns {section_int: {"texts": [str, ...], "buttons": [dict, ...]}}.
    Handles missing data gracefully (all items -> section 0).
    """
    groups = {}
    texts = scr.get("texts", [])
    if depth is not None:
        text_paths = scr.get("_text_paths", [])
        for i, t in enumerate(texts):
            _p = text_paths[i] if i < len(text_paths) else ()
            sec = _p[depth] if len(_p) > depth else 0
            groups.setdefault(sec, {"texts": [], "buttons": []})["texts"].append(t)
        for btn in scr.get("buttons", []):
            _p = btn.get("_path", ())
            sec = _p[depth] if len(_p) > depth else 0
            groups.setdefault(sec, {"texts": [], "buttons": []})["buttons"].append(btn)
    else:
        text_sections = scr.get("_text_sections", [])
        for i, t in enumerate(texts):
            sec = text_sections[i] if i < len(text_sections) else 0
            groups.setdefault(sec, {"texts": [], "buttons": []})["texts"].append(t)
        for btn in scr.get("buttons", []):
            sec = btn.get("_section", 0)
            groups.setdefault(sec, {"texts": [], "buttons": []})["buttons"].append(btn)
    return groups

# --- Interaction list (canonical) ---
# A unified list of everything the player can do right now.
# Both display (screen_content / choice_request events) and
# resolution via the shim act command consumes this list.
# Built by _vnf_build_interactions() from action-transform output.

_vnf_runtime._vnf_current_interactions = _VNF_NATIVE_LIST_TYPE()   # latest canonical list
_vnf_runtime._vnf_interaction_aliases = _VNF_NATIVE_DICT_TYPE()    # alias_lower -> interaction ids
_vnf_runtime._vnf_interaction_raw_refs = _VNF_NATIVE_DICT_TYPE()   # id -> (widget, action, label, screen, locator, masked_form)
_vnf_runtime._vnf_decision_point_ids = _VNF_NATIVE_DICT_TYPE()   # interaction id -> True (adapter-declared decisions)

# The published interaction surface: the rows and the tables keyed by
# their ids. Only these helpers replace them, so the tables never
# describe rows other than the published ones.
def _vnf_set_interaction_surface(interactions, aliases=None, raw_refs=None, decision_points=None):
    _vnf_runtime._vnf_current_interactions = interactions
    _vnf_runtime._vnf_interaction_aliases = _VNF_NATIVE_DICT_TYPE(aliases or {})
    _vnf_runtime._vnf_interaction_raw_refs = _VNF_NATIVE_DICT_TYPE(raw_refs or {})
    _vnf_runtime._vnf_decision_point_ids = _VNF_NATIVE_DICT_TYPE(decision_points or {})

def _vnf_retain_interaction_surface(interactions):
    """Publish a filtered row list; the tables keep only its ids."""
    retained = _VNF_NATIVE_SET_TYPE(row.get("id") for row in interactions)
    aliases = _VNF_NATIVE_DICT_TYPE()
    for alias, ids in (getattr(_vnf_runtime, "_vnf_interaction_aliases", None) or {}).items():
        kept = _VNF_NATIVE_LIST_TYPE(iid for iid in ids if iid in retained)
        if kept:
            aliases[alias] = kept
    _vnf_set_interaction_surface(interactions, aliases,
        ((iid, ref) for iid, ref in (getattr(_vnf_runtime, "_vnf_interaction_raw_refs", None) or {}).items()
         if iid in retained),
        ((iid, True) for iid in (getattr(_vnf_runtime, "_vnf_decision_point_ids", None) or ())
         if iid in retained))

def _vnf_interaction_surface_snapshot():
    """What a nested menu displaces: rows, their tables and click bindings."""
    return _VNF_NATIVE_DICT_TYPE(
        interactions=getattr(_vnf_runtime, "_vnf_current_interactions", None) or _VNF_NATIVE_LIST_TYPE(),
        aliases=_VNF_NATIVE_DICT_TYPE(getattr(_vnf_runtime, "_vnf_interaction_aliases", None) or {}),
        raw_refs=_VNF_NATIVE_DICT_TYPE(getattr(_vnf_runtime, "_vnf_interaction_raw_refs", None) or {}),
        decision_points=_VNF_NATIVE_DICT_TYPE(getattr(_vnf_runtime, "_vnf_decision_point_ids", None) or {}),
        binding_rows=getattr(_vnf_runtime, "action_binding_rows", None))

def _vnf_restore_interaction_surface(snapshot):
    _vnf_set_interaction_surface(snapshot["interactions"], snapshot["aliases"],
                                 snapshot["raw_refs"], snapshot["decision_points"])
    rows = snapshot["binding_rows"]
    _vnf_runtime.action_binding_rows = _VNF_NATIVE_DICT_TYPE(rows) if rows is not None else None

# Alias providers: mods register fn(interactions) -> interactions
# to add game-specific aliases (e.g. Travel <-> Map).
_vnf_alias_providers = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_alias_provider(fn, priority=50):
    """Register an alias provider.

    fn(interactions) -> interactions.
    May append to interaction["aliases"], set ["id"], etc.
    priority: int, lower runs first.
    """
    _vnf_validate_adapter_callback(fn, priority)
    _vnf_alias_providers[:] = _vnf_bi_sorted(_vnf_alias_providers + [(priority, fn)], key=lambda x: x[0])

# Screen -> type mapping for categorization. Empty: a game's screen names
# belong in its adapter, not in every game's classifier.
_VNF_SCREEN_CATEGORIES = {}

_VNF_NAV_ACTIONS = _vnf_bi_frozenset({
    "ShowMenu", "QuickSave", "QuickLoad", "Save", "Load",
    "LoadMostRecent", "Quit", "OpenURL",
})
# Ren'Py's file actions on a quick menu ("Q.Load" = FileLoad) are
# navigation chrome too.  The same actions on the game's save/load
# screens are the slot buttons themselves and keep their category.
_VNF_QUICK_FILE_ACTIONS = _vnf_bi_frozenset({
    "FileLoad", "FileSave", "FileTakeScreenshot",
})
_VNF_FILE_SLOT_SCREENS = _vnf_bi_frozenset({"save", "load", "file_slots"})

def _vnf_categorize_action(a):
    """Assign a type to a unified action dict.

    Returns: "choice", "topic", "nav", "shop", "info", "other",
             or None to hide.
    """
    if a.get("_category") == "keys" and a.get("actions") == ["KeyBinding"]:
        return "key"
    if a.get("_interaction_type") is not None:
        return a["_interaction_type"]
    if a["source"] == "choice":
        return "choice"
    overridden = globals().get("_vnf_button_event_overridden")
    if (a.get("_displayable") is not None and overridden is not None
            and overridden(a["_displayable"])):
        # The game's own event() decides whether a click ends anything:
        # a first click may only arm a confirmation.
        return "other"
    screen = a.get("screen", "")
    action_names = set(a.get("actions", []))

    # Screen-based overrides.
    if screen in _VNF_SCREEN_CATEGORIES:
        return _VNF_SCREEN_CATEGORIES[screen]

    # Action-based heuristics.
    # Stock game-menu Return() resumes navigation; Return(value) remains
    # a real decision even if a game puts it on the same screen tag.
    if (screen == "menu" and action_names == set(["Return"])
            and a.get("action_strs") == ["Return"]):
        return "nav"
    # The walker's and the timer's rule: exact SDK returns or ui.returns.
    # Adapter rows without a native action keep their declared names.
    if (_vnf_bi_any(fact["kind"] == "returning" for fact in _vnf_choice_action_facts(a["_action_obj"]))
            if a.get("_action_obj") is not None
            else action_names.intersection({"ChoiceReturn", "Return"})):
        return "choice"
    if set(action_names).intersection(_VNF_NAV_ACTIONS):
        return "nav"
    if (set(action_names).intersection(_VNF_QUICK_FILE_ACTIONS)
            and screen not in _VNF_FILE_SLOT_SCREENS):
        return "nav"
    if screen in ("menu", "quick_menu"):
        return "nav"
    if "Jump" in action_names and screen == "nvl":
        return "topic"

    # NullAction = informational.
    if action_names and _vnf_bi_all(
        n in ("NullAction", "None", "none") for n in action_names
    ):
        return "info"

    return "other"

def _vnf_wire_row(row):
    """Normalize adapter-provided text fields before identity and publication."""
    result = _VNF_NATIVE_DICT_TYPE(row)
    for field in ("id", "label", "display_label", "screen", "source", "type",
                  "annotation", "category", "_category", "original_label",
                  "description", "tooltip", "group_description"):
        if field in result and result[field] is not None:
            result[field] = _vnf_text(result[field])
    if "screen" in result and result["screen"] is None:
        result["screen"] = ""
    for field in ("aliases", "action_strs", "action_names"):
        if field in result:
            values = result[field]
            if values is None:
                values = ()
            elif isinstance(values, basestring):
                values = (values,)
            result[field] = _VNF_NATIVE_LIST_TYPE(
                _vnf_text(value) for value in values)
    return result

def _vnf_bind_interaction_revisions(interactions, set_global):
    """Retire an observed binding without changing adapter/control IDs."""
    def support(record):
        if record[0] == "sequence":
            parts = [support(part) for part in record[1]]
            return (None if None in parts else "identity_only"
                    if "identity_only" in parts else "snapshot")
        if record[0] == "opaque":
            return "identity_only"
        return "snapshot" if record[0] in (
            "sdk", "none", "dictionary_action", "sdk_recovery_function") else None
    previous = _vnf_runtime.action_binding_rows or {}
    current = _VNF_NATIVE_DICT_TYPE()
    timeline = _vnf_runtime.timeline_serial
    for row in interactions:
        # Providers may copy prior rows, but cannot mint or retain authority.
        row.pop("binding_revision", None)
        row.pop("binding_support", None)
        ref = row.get("_raw_ref")
        locator = ref[4] if ref and len(ref) > 4 else None
        if row.get("source") not in ("button", "input") or locator is None or len(locator) < 14:
            continue
        binding_support = support(locator[13])
        if binding_support is not None:
            row["binding_support"] = binding_support
        old = previous.get(row["id"])
        slider = len(locator) == 15 and locator[14] and locator[14][0] == "bar"
        drag = len(locator) == 15 and locator[14] and locator[14][0] == "drag"
        hyperlink = len(locator) == 15 and locator[14] and locator[14][0] == "hyperlink"
        native_dismiss = len(locator) == 15 and locator[14] and locator[14][0] in ("native_dismiss", "timed_choice")
        if hyperlink:
            row["binding_support"] = ("snapshot" if locator[14][1]["effect_binding"] is None else "identity_only")
            assessment = (_vnf_hyperlink_assessment(old[2])
                if old is not None and old[2][13] is locator[13] else "changed")
        elif native_dismiss:
            row["binding_support"] = "snapshot"
            assessment = "matched" if old is not None and old[2][13] is locator[13] else "changed"
        elif drag:
            assessment = ("matched" if old is not None and len(old[2]) == 15
                and old[2][14][0] == "drag" and _vnf_drag_same(old[2][14][4], locator[14][4])
                else "changed")
        elif slider:
            assessment = ("matched" if old is not None and len(old[2]) == 15
                and old[2][14][0] == "bar" and _vnf_slider_same(old[2][14][4], locator[14][4])
                else "changed")
        else:
            assessment = _vnf_assess_action_binding(old[2][13], ref[1]) if old is not None else "changed"
            if assessment != "changed" and len(old[2]) == 15 and len(locator) == 15:
                # A row that now names another shown object is a new choice.
                # Carrying the old evidence would refuse it for good.
                shown = (getattr(locator[14], "seen", None) or [(locator[13], {}, locator[3])])[0]
                if _vnf_shown_object_changed(old[2], locator[3], locator[13], shown[1].values()):
                    assessment = "changed"
        same = (old is not None and old[1] == timeline
            and old[2][1] is locator[1] and old[2][10:12] == locator[10:12]
            and old[2][6] == locator[6]
            and old[2][2] == locator[2]
            and old[2][7] == locator[7]
            and assessment != "changed" and _vnf_same_facts(old[2][4:6], locator[4:6]))
        if same and locator[1] is None:
            # A screenless route still has an exact native focus owner.
            # Re-publication cannot silently move the same widget/action
            # into another screen's variable scope before admission.
            before, after = old[2][-1], locator[-1]
            if before and before[0] == "alternate":
                before = before[1][-1]
            if after and after[0] == "alternate":
                after = after[1][-1]
            same = (len(old[2]) >= 15 and len(locator) >= 15
                and isinstance(before, tuple) and isinstance(after, tuple)
                and len(before) == 3 and len(after) == 3
                and before[:2] == ("focus_owner", True)
                and after[:2] == ("focus_owner", True)
                and before[2] is after[2])
        if same:
            revision = old[0]
            if assessment == "unverified":
                # Carry the original selection's evidence through redraws.
                # Keeping only its revision while replacing its captured
                # binding would launder an unknown intermediate into proof.
                seen = getattr(old[2][14], "seen", None) if len(old[2]) == 15 else None
                if seen is not None and getattr(locator[14], "seen", None):
                    # A screen that builds fresh objects: also remember the latest.
                    seen[1:] = locator[14].seen[:1]
                locator = old[2]
                row["_raw_ref"] = tuple(ref[:4]) + (locator,) + tuple(ref[5:])
                original_support = support(locator[13])
                if original_support is not None:
                    row["binding_support"] = original_support
        elif set_global:
            _vnf_runtime.action_binding_serial += 1
            revision = _vnf_runtime.action_binding_serial
        else:
            # Auxiliary projections cannot publish a new authoritative
            # selection or consume revisions. Absence forces refinement.
            continue
        row["binding_revision"] = revision
        current[row["id"]] = (revision, timeline, locator)
    if set_global:
        # A temporarily unprovable event route (for example a due timer)
        # withdraws the control, not the earlier binding evidence. Retain that
        # evidence only while its exact native screen/context is still live.
        # It grants no authority: restored rows still reprove routing and
        # compare the original binding above and again at execution.
        retained = 0
        for iid, old in previous.items():
            if iid in current or retained >= 64:
                continue
            locator = old[2]
            if len(locator) != 15 or not locator[14]:
                continue
            try:
                if locator[14][0] == "key":
                    owned = (old[1] == timeline and locator[14][3] is renpy.game.context()
                        and _vnf_bi_any(entry.displayable is locator[1] for entry in
                            renpy.exports.scene_lists().layers.get(locator[10], ())))
                elif locator[14][0] == "drag":
                    # Retain identity through a temporarily unproven rendered
                    # pointer route, never the permission to execute it. This
                    # still proves exact owner, widget, group, callbacks and
                    # geometry; the restored public row and every native phase
                    # must independently prove the rendered route again.
                    facts, reason = _vnf_drag_live(locator, rendered=False)
                    owned = old[1] == timeline and reason is None
                elif locator[14][0] == "native_dismiss":
                    owned = (old[1] == timeline
                        and locator[14][1] is _vnf_runtime.native_dismiss_scope
                        and locator[14][2] is renpy.game.context())
                else:
                    owned = False
            except Exception:
                owned = False
            if owned:
                current[iid] = old
                retained += 1
        _vnf_runtime.action_binding_rows = current

def _vnf_build_interactions(actions, set_global=True):
    """Build canonical interaction list from action-transform output.

    Args:
        actions: list of action dicts (output of
                 _vnf_apply_action_transforms)
        set_global: if True (default), update _vnf_runtime._vnf_current_interactions.
            Pass False for auxiliary builds (e.g. screen_content event)
            that should not overwrite the canonical interaction list.

    Returns:
        list of interaction dicts.
    """
    pass
    pass

    interactions = []
    seen_ids = {}
    idx = 1
    for a in actions:
        if a.get("hidden"):
            continue
        wire = _vnf_wire_row(a)
        itype = _vnf_categorize_action(wire)
        if itype is None:
            continue

        screen = wire.get("screen", "")
        label = wire.get("label", "")
        _is_disabled = bool(a.get("disabled") or a.get("caption"))
        _choice_value_index = a.get("choice_value_index")
        if a["source"] == "choice" and (
                _vnf_bi_type(_choice_value_index) not in (_vnf_bi_type(0), _vnf_bi_type(1 << 64))
                or _choice_value_index <= 0):
            # A presentation position is never a value_map key. An adapter
            # must use menu augmentation/promotion to create that binding;
            # adding or enabling an action row cannot borrow another choice.
            _is_disabled = True
            _choice_value_index = None
        # Disabled/caption items don't get a user-facing index so they
        # can't be accidentally selected by number.
        _display_idx = None if _is_disabled else idx
        # Default ID: screen:label or just label for choices.
        if a["source"] == "choice":
            iid = wire.get("id") or _vnf_text(_display_idx or label)
        else:
            iid = wire.get("id") or (u"{}:{}".format(
                screen, label) if screen else label)
            locator = a.get("_native_locator")
            if locator is not None and len(locator) >= 12:
                layer = locator[10]
                if layer and layer != "screens" and itype != "drag":
                    iid = u"@{}:{}".format(layer, iid)
        base_id = iid
        suffix = seen_ids.get(base_id, 1)
        while iid in seen_ids:
            suffix += 1
            iid = u"{}#{}".format(base_id, suffix)
        seen_ids[base_id] = suffix
        seen_ids[iid] = 1
        a["interaction_id"] = iid

        interaction = {
            "id": iid,
            "display_label": label,
            "type": itype,
            "disabled": _is_disabled,
            # Preserve why an unnumbered interaction is unavailable.
            # A game_state-only client fallback must render menu prompts
            # as captions, not as disabled choices.
            "caption": bool(a.get("caption")),
            "aliases": [],
            "source": "input" if itype == "drag" else a["source"],
            "screen": screen,
            "index": _display_idx,
        }
        # Carry through annotation if present.
        if a.get("annotation"):
            interaction["annotation"] = a["annotation"]
        for field in ("description", "tooltip", "group_description"):
            if a.get(field):
                interaction[field] = a[field]
        if "is_selected" in a:
            interaction["is_selected"] = bool(a["is_selected"])
        if a.get("playback_control") is True:
            interaction["playback_control"] = True
        # For choices, keep the value_map index for resolution.
        if a["source"] == "choice":
            interaction["choice_index"] = _choice_value_index
        # Action strings for display and matching.
        if a.get("action_strs"):
            interaction["action_strs"] = list(a["action_strs"])
        if a.get("actions"):
            interaction["action_names"] = list(a["actions"])
        # Promoted flag.
        if a.get("promoted"):
            interaction["promoted"] = True
        if a.get("_suppress_pending_action"):
            interaction["_suppress_pending_action"] = True
        # Carry original label when a transform renamed the button.
        if a.get("original_label") is not None:
            interaction["original_label"] = a["original_label"]
        # Carry category for inventory grouping.
        if a.get("_category") is not None:
            interaction["category"] = a["_category"]
        if a.get("_wait_after_action") is not None:
            interaction["wait_after_action"] = bool(a["_wait_after_action"])
        # Distinct from _wait_after_action: "this click runs script and
        # owns the whole opening", not "the UI rebuilds after this frame".
        if a.get("_story_entry") is not None:
            interaction["story_entry"] = bool(a["_story_entry"])
        # An adapter-declared decision (a chooser's confirm button): a
        # rewind to a choice can return to it.
        if a.get("_decision_point") is True:
            interaction["_decision_point"] = True
        for field in ("operations", "control_id", "units", "value", "range", "step", "integer_range"):
            if field in a:
                interaction[field] = a[field]

        # Stash inline raw ref directly on the interaction dict
        # so we can pick it up after alias providers run.
        if a["source"] == "button" and a.get("_displayable") is not None:
            interaction["_raw_ref"] = (
                a["_displayable"], a.get("_action_obj"),
                a.get("label", ""), a.get("screen", ""), a.get("_native_locator"),
                bool(a.get("_masked_form")))

        interactions.append(interaction)
        if not _is_disabled:
            idx += 1

    # Run alias providers. They name rows; they never move binding
    # authority between them (otherwise a provider could
    # rewrite choice_index/disabled or swap _raw_ref after the binding
    # guard, so the row labelled X executed Y).
    def _vnf_alias_authority(rows):
        return _VNF_NATIVE_DICT_TYPE((row.get("id"), (
            row.get("source"), row.get("display_label"), row.get("choice_index"), row.get("index"),
            bool(row.get("disabled")), row.get("type"),
            _vnf_bi_id(row.get("_raw_ref")) if row.get("_raw_ref") is not None else None))
            for row in rows)
    for _prio, fn in _vnf_alias_providers:
        try:
            authority = _vnf_alias_authority(interactions)
            transformed = fn(_vnf_copy_transform_data(interactions))
            if not _vnf_valid_transform_rows(transformed, aliases=True):
                _vnf_log(u"Alias provider {} returned invalid rows; keeping previous interactions".format(
                    getattr(fn, "__name__", _vnf_bi_type(fn).__name__)))
                continue
            # Rows may be dropped; each kept row must be an original one,
            # unchanged in identity and binding.
            kept = _vnf_alias_authority(transformed)
            if (len(kept) != len(transformed)
                    or _vnf_bi_any(authority.get(row_id) != row for row_id, row in kept.items())):
                _vnf_note_adapter_failure("alias_provider", fn, "authority_changed")
                _vnf_log(u"Alias provider {} changed row identity or binding; keeping previous interactions".format(
                    getattr(fn, "__name__", _vnf_bi_type(fn).__name__)))
                continue
            # Alias providers can omit rows, but the order of the surviving
            # bindings must still agree with the menu's printed choices.
            by_id = _VNF_NATIVE_DICT_TYPE((row["id"], row) for row in transformed)
            interactions = [by_id[row["id"]] for row in interactions if row["id"] in by_id]
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("alias_provider", fn, _vnf_bi_type(exc).__name__)
            _vnf_log("Alias provider failed; keeping previous interactions")

    interactions = _VNF_NATIVE_LIST_TYPE(_vnf_wire_row(row) for row in interactions)
    _vnf_bind_interaction_revisions(interactions, set_global)

    # Build lookup tables.
    alias_map = {}
    raw_refs = {}
    decision_points = _VNF_NATIVE_DICT_TYPE()
    for itr in interactions:
        iid = itr["id"]
        # Retain every candidate so direct/legacy alias resolution can
        # refuse collisions instead of silently selecting the first row.
        dl = _vnf_normalize_quotes(
            itr["display_label"]).lower().strip()
        for al in [dl] + itr.get("aliases", []):
            key = _vnf_normalize_quotes(al).lower().strip()
            candidates = alias_map.setdefault(key, _VNF_NATIVE_LIST_TYPE())
            if iid not in candidates:
                candidates.append(iid)
        # Pick up inline raw refs stashed during action iteration.
        if itr.get("_raw_ref") is not None:
            raw_refs[iid] = itr.pop("_raw_ref")
        # Shim-side only: the bridge's row schema has no such field.
        if itr.pop("_decision_point", None) is True:
            decision_points[iid] = True

    if set_global:
        _vnf_set_interaction_surface(interactions, alias_map, raw_refs, decision_points)

    return interactions

# --- Anomaly callbacks ---
# Mods (e.g. watchdog) register callbacks via _vnf_add_anomaly_callback.
# Called by shim-level guards with an anomaly dict.
_vnf_anomaly_callbacks = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_anomaly_callback(fn):
    """Register fn(anomaly_dict) to be called on shim-detected anomalies."""
    _vnf_validate_adapter_callback(fn)
    _vnf_anomaly_callbacks.append(fn)

def _vnf_fire_anomaly(anomaly):
    """Emit anomaly event and notify registered callbacks."""
    try:
        _vnf_dump_log_ring(anomaly.get("kind", anomaly.get("type", "anomaly")))
    except Exception:
        pass
    _ev = dict(
        type="anomaly",
        kind=anomaly.get("kind", anomaly.get("type", "unknown")),
        details=anomaly)
    # Use sync push for anomalies to ensure delivery during crashes.
    try:
        _vnf_client.push_event_sync(_ev)
    except Exception as _push_err:
        _vnf_log("Anomaly sync push failed: %s" %
                 _vnf_text(_push_err))
        try:
            _vnf_client.push_event(_ev)
        except Exception as _push_err2:
            _vnf_log("Anomaly async push also failed: %s" %
                     _vnf_text(_push_err2))
    for _cb in _vnf_anomaly_callbacks:
        _vnf_call_adapter_observer("anomaly", _cb, anomaly)

# --- Event push hooks ---
# Mods register callbacks via _vnf_add_event_hook.
# Called on every push_event/push_event_sync with the event dict.
_vnf_event_hooks = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_event_hook(fn):
    """Register fn(event_dict) for main-thread pushes only.

    Background posts skip callbacks to keep game code on the engine thread.
    """
    _vnf_validate_adapter_callback(fn)
    _vnf_event_hooks.append(fn)

def _vnf_fire_event_hooks(event):
    """Notify event hooks; contain adapter faults, preserve engine exits."""
    if not _vnf_event_hooks:
        return
    # The queued payload and the nonce cache share this event's nested
    # rows; hooks read a copy and cannot change what is sent. The event is
    # already JSON-shaped (_prepare_event): copy its containers only.
    def copy(value):
        if isinstance(value, _VNF_NATIVE_DICT_TYPE):
            return _VNF_NATIVE_DICT_TYPE((key, copy(child)) for key, child in value.items())
        if isinstance(value, (_VNF_NATIVE_LIST_TYPE, tuple)):
            return _VNF_NATIVE_LIST_TYPE(copy(child) for child in value)
        return value
    event = copy(event)
    for _cb in _vnf_event_hooks:
        _vnf_call_adapter_observer("event", _cb, event)

# --- Menu lifecycle hooks ---
# Called at menu entry, exit, and auto-skip with internal state
# not visible in pushed events.
_vnf_menu_hooks = _VNF_NATIVE_LIST_TYPE()

@_vnf_adapter_registration
def _vnf_add_menu_hook(fn):
    """Register fn(phase, data_dict). phase: 'entry', 'exit', 'auto_skip'."""
    _vnf_validate_adapter_callback(fn)
    _vnf_menu_hooks.append(fn)

def _vnf_fire_menu_hooks(phase, data):
    """Notify menu hooks; contain adapter faults, preserve engine exits."""
    for _cb in _vnf_menu_hooks:
        _vnf_call_adapter_observer("menu", _cb, phase, data)

# --- Custom command handlers ---
# Mods register handlers via _vnf_add_command_handler(name, fn).
# Handler signature: fn(cmd_name, cmd_args) -> result mapping.
# The dispatcher publishes the nonce-bound command_result exactly once.
_vnf_command_handlers = _VNF_NATIVE_DICT_TYPE()
# The shim's built-in commands and what an exception in each handler can
# mean, declared here (init -990) so the names are reserved before mods
# register at init -989; the handlers themselves register at init 999.
#   "read": changes nothing in the game; it may run while a back is pending.
#   "checks": checks first and declares "executing" (_vnf_command_phase)
#       before it changes anything.
#   "changes": may change state without declaring it, so an exception
#       may follow a change.
_VNF_BUILTIN_COMMANDS = _VNF_NATIVE_DICT_TYPE([
    ("saves", "read"), ("inspect", "read"), ("get_defaults", "read"), ("get_stats", "read"),
    ("progress", "read"), ("dump_tree", "read"), ("screenshot", "read"),
    ("save", "checks"), ("load", "checks"), ("rollback", "checks"),
    ("advance", "checks"), ("step", "checks"), ("next", "checks"),
    ("rewind", "checks"), ("backward", "checks"), ("story_back", "checks"),
    ("replay", "checks"), ("forward", "checks"), ("story_forward", "checks"),
    ("quit", "checks"), ("skip_toggle", "checks"), ("act", "checks"), ("back", "checks"),
    ("start", "changes"), ("auto_advance_on", "changes"), ("auto_advance_off", "changes"),
    ("fast_forward_on", "changes"), ("fast_forward_off", "changes"),
    ("inventory_modify", "changes"), ("stats_modify", "changes"), ("set", "changes"),
    ("resync", "changes"), ("timed_observed", "changes"), ("set_save_slot", "changes"),
    ("debug_crash", "changes"), ("release_rewind_hold", "changes"),
])
_VNF_BUILTIN_COMMAND_NAMES = _vnf_bi_frozenset(_VNF_BUILTIN_COMMANDS)
_vnf_reserved_commands = _VNF_BUILTIN_COMMAND_NAMES
_vnf_command_causal_boundaries = _VNF_NATIVE_DICT_TYPE()

_vnf_command_capabilities = _VNF_NATIVE_DICT_TYPE()

# Remote flow commands declare game-rule checks; pacing overrides remain
# explicit settings, never implicit permissions of advance/start/save.
_vnf_flow_rules = _VNF_NATIVE_DICT_TYPE({
    "start": ("start_target", "main_menu"), "save": ("startup_save",),
    "advance": ("dismiss_pause",), "step": ("dismiss_pause",),
    "next": ("dismiss_pause",),
})

@_vnf_adapter_registration
def _vnf_register_start_labels(labels):
    """Local adapter declaration; never a remotely configurable setting."""
    if isinstance(labels, basestring):
        labels = (labels,)
    if (not isinstance(labels, (list, tuple, _VNF_NATIVE_LIST_TYPE))
            or _vnf_bi_any(not isinstance(label, basestring) or not label for label in labels)):
        raise ValueError("Start labels must be a sequence of nonempty text labels.")
    vnf_player.start_labels = tuple(labels)

@_vnf_adapter_registration
def _vnf_add_command_handler(name, fn, causal_boundary=False,
                             capability="remote", adapter=None, builtin=False):
    """Declare remote authority alongside command registration.

    Existing trusted adapters default to remote. Core registrations must
    declare their class explicitly (enforced by the static contract) and
    pass builtin=True: only they may register a reserved name.
    """
    _vnf_validate_adapter_name(name)
    _vnf_validate_adapter_callback(fn)
    if not builtin and name in globals().get("_vnf_reserved_commands", ()):
        code = getattr(fn, "__code__", getattr(fn, "func_code", None))
        source = getattr(code, "co_filename", "unknown adapter").replace("\\", "/").rsplit("/", 1)[-1]
        _vnf_note_adapter_failure("reserved_command", fn,
            u"reserved_name:{} at {}:{}".format(_vnf_text(name), _vnf_text(source), getattr(code, "co_firstlineno", 0)))
        return False
    if not isinstance(causal_boundary, bool):
        raise ValueError("Command boundary must be boolean")
    if capability not in ("remote", "debug-only", "launch-only", "adapter-required", "debug-adapter-required"):
        raise ValueError("Unknown command capability: " + capability)
    if capability in ("adapter-required", "debug-adapter-required") and not adapter:
        raise ValueError("Adapter-required commands must name their adapter hook")
    if adapter is not None:
        _vnf_validate_adapter_name(adapter)
    _vnf_command_handlers[name] = fn
    _vnf_command_causal_boundaries[name] = bool(causal_boundary)
    _vnf_command_capabilities[name] = (capability, adapter)

def _vnf_command_refusal(name):
    policy = globals().get("_vnf_command_capabilities", {}).get(name)
    if policy is None:
        return "This command has no declared capability."
    capability, adapter = policy
    if capability == "launch-only":
        return "This command is launch-only; remote commands cannot change save isolation."
    if capability in ("debug-only", "debug-adapter-required") and not globals().get("_vnf_debug_enabled", False):
        return "This command requires the local debug marker."
    if capability in ("adapter-required", "debug-adapter-required"):
        hook = globals().get(adapter)
        if not callable(hook) or getattr(hook, "_vnf_core_default", False):
            return "This command requires a game adapter with an explicit writable domain."
    return None

_VNF_STANDARD_CHOICE_KEYS = _vnf_bi_frozenset({"label", "disabled", "caption", "index"})

def _vnf_build_action_list(choices, buttons, modal_screens, menu=None):
    """Merge choices and buttons into a unified action list.

    Args:
        choices: list of dicts from _vnf_patched_menu (or empty).
                 Standard keys: label, disabled, caption.
                 Extra keys from augmenters are passed through.
        buttons: list of dicts from screen scraping
                 Each has: label, actions, action_strs, screen, modal
        modal_screens: list of screen tags that are modal

    Returns:
        (actions, context) — ready for _vnf_apply_action_transforms
    """
    actions = []
    idx = 1
    has_modal = bool(modal_screens)
    has_choices = bool(choices)
    choice_labels = []

    for c in choices:
        choice_labels.append(c.get("label", ""))
        _a = {
            "label": c.get("label", ""),
            "source": "choice",
            "screen": "",
            "actions": [],
            "action_strs": [],
            "index": idx,
            "choice_value_index": c.get("index"),  # value_map key (None for disabled/caption)
            "disabled": c.get("disabled", False),
            "caption": c.get("caption", False),
            "modal": False,
        }
        # Pass through extra fields from augmenters.
        for _k in c:
            if _k not in _VNF_STANDARD_CHOICE_KEYS and _k not in _a:
                _a[_k] = c[_k]
        actions.append(_a)
        idx += 1

    for b in buttons:
        _bact = {
            "label": b.get("label", ""),
            "_label_source": b.get("_label_source"),
            "source": "button",
            "screen": b.get("screen", ""),
            "actions": list(b.get("actions", [])),
            "action_strs": list(b.get("action_strs", [])),
            "index": b.get("index", idx),
            # Widget selection can be a purely visual override. Only
            # the native action proves that this menu is already open.
            "disabled": bool(b.get("is_disabled") or
                _vnf_already_selected_menu(b.get("_action_obj"))),
            "is_selected": bool(b.get("is_selected")),
            "caption": False,
            "modal": b.get("screen", "") in modal_screens,
        }
        # Only the action itself proves this; a label or class name does not.
        if _vnf_button_is_playback_control(b):
            _bact["playback_control"] = True
        # Carry raw refs for direct button resolution.
        if b.get("_displayable") is not None:
            _bact["_displayable"] = b["_displayable"]
            _bact["_action_obj"] = b.get("_action_obj")
            _bact["_native_locator"] = b.get("_native_locator")
            if b.get("_masked_form"):
                _bact["_masked_form"] = True
        # Carry original label when screen transforms renamed the button.
        if b.get("original_label") is not None:
            _bact["original_label"] = b["original_label"]
        # Carry category annotation for inventory grouping.
        _cat = b.get("_category") or b.get("category")
        if _cat is not None:
            _bact["_category"] = _cat
        # Game mods can mark screen buttons that look like ordinary UI
        # actions but actually enter story/script flow.
        if b.get("_wait_after_action") is not None:
            _bact["_wait_after_action"] = bool(b["_wait_after_action"])
        if b.get("_story_entry") is not None:
            _bact["_story_entry"] = bool(b["_story_entry"])
        if b.get("_decision_point") is True:
            _bact["_decision_point"] = True
        for _field in ("id", "_interaction_type", "annotation", "description", "tooltip", "group_description", "operations", "control_id",
                       "units", "value", "range", "step", "integer_range"):
            if _field in b:
                _bact[_field] = b[_field]
        actions.append(_bact)
        idx += 1

    context = {
        "has_modal": has_modal,
        "modal_screens": list(modal_screens),
        "has_choices": has_choices,
        "choice_labels": choice_labels,
        "shared": _vnf_runtime._vnf_pipeline_shared,
        "_choice_menu": menu,
    }
    return actions, context

# --- Built-in action transforms ---

def _vnf_action_transform_modal_filter(actions, context):
    """Retain native controls at/above the current engine modal cut."""
    try:
        snapshot = _vnf_screen_input_snapshot()
    except Exception:
        # A genuine logical menu keeps its owned request/value map while
        # discovery is unavailable. Its existing request gate holds acts;
        # guessed screen controls must not be published.
        return [a for a in actions if a["source"] == "choice"]
    result = []
    for action in actions:
        if action["source"] == "choice":
            key = action.get("choice_value_index")
            # Before activation (the pacing delay) only the current menu's
            # own record plans its rows, once its own interaction is drawn
            # The publication pass plans a record that is not
            # yet current, so a verdict never removes a row from its map:
            # planning there matched the previous frame's buttons and
            # could disable a new menu's first choice for good.
            # Withholding waits for the request.
            value_map = _vnf_request.value_map or {}
            verdict_map = value_map or _vnf_menu_listing_map(context.get("_choice_menu"))
            verdict = (_vnf_menu_pointer_verdict(verdict_map[key], snapshot, key)
                       if key in verdict_map else None)
            if verdict in ("disabled", "ambiguous"):
                action = dict(action, disabled=True, index=None, reason="choice_" + verdict)
            if key not in value_map or verdict in ("reachable", "clipped", "reveal", "stale", "disabled", "ambiguous"):
                result.append(action)
            continue
        if (action.get("_displayable") is None
                and action.get("_native_locator") is None):
            informational = (action.get("disabled") or action.get("caption")
                or _vnf_bi_all(name == "NullAction" for name in (action.get("actions") or ())))
            if informational and _vnf_information_row_reachable(action, snapshot):
                # Adapter information has no native widget to execute. Even
                # an accidental supplied index must not become a control.
                row = dict(action)
                row["disabled"], row["index"] = True, None
                result.append(row)
            continue
        locator = action.get("_native_locator")
        if locator is None and action.get("_displayable") is not None:
            locator = _vnf_button_locator(
                action["_displayable"], action.get("screen", ""), input_snapshot=snapshot)
            action["_native_locator"] = locator
        if _vnf_locator_reachable(locator, snapshot,
                require_sensitive=not bool(action.get("disabled") or action.get("caption"))):
            result.append(action)
    return result

def _vnf_action_transform_dedup_choice_button(actions, context):
    """When both a choice and a button have the same label, keep
    only the choice to avoid double-listing."""
    if not context.get("has_choices"):
        return actions
    # Transfer authored text before discarding the rendered duplicate.
    # Labels/return values can repeat. The native resolver's captured row
    # identity must identify one canonical choice for this exact widget.
    menu = context.get("_choice_menu")
    fields = ("description", "tooltip", "group_description")
    authored = [row for row in actions if row.get("source") == "button"
        and row.get("_displayable") is not None
        and "ChoiceReturn" in row.get("actions", ())
        and _vnf_bi_any(row.get(field) for field in fields)]
    if menu and authored:
        try:
            snapshot = _vnf_screen_input_snapshot()
            by_widget = {}
            for row in actions:
                if row.get("source") != "choice" or row.get("caption") or row.get("hidden"):
                    continue
                value = menu.get("value_map", {}).get(row.get("choice_value_index"),
                    row.get("_choice_value"))
                if value is None:
                    continue
                identity_menu = dict(menu, choices=[dict(row, index=1)],
                    value_map={1: value}, pre_sets={})
                plan = _vnf_plan_choice(identity_menu, 1, snapshot)
                if plan.get("widget") is not None:
                    by_widget.setdefault(_vnf_bi_id(plan["widget"]), []).append(row)
            for button in authored:
                matches = by_widget.get(_vnf_bi_id(button["_displayable"]), ())
                if len(matches) == 1:
                    for field in fields:
                        if button.get(field) and not matches[0].get(field):
                            matches[0][field] = button[field]
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass  # Optional author text must not replace native controls.
    choice_labels = set(context.get("choice_labels", []))
    choice_keys = set(
        _vnf_normalize_focus_label(label) for label in choice_labels)
    deduped = []
    for action in actions:
        if action["source"] == "choice":
            deduped.append(action)
            continue
        action_names = set(action.get("actions", []))
        if action["label"] in choice_labels and "ChoiceReturn" in action_names:
            continue
        is_focus_choice = (
            action.get("screen") == "_focus_list"
            and "ChoiceReturn" in action_names
        )
        if (is_focus_choice
                and _vnf_normalize_focus_label(action.get("label", ""))
                in choice_keys):
            continue
        deduped.append(action)
    return deduped

def _vnf_action_transform_unavailable_roll_forward(actions, context):
    """Hide transient RollForward chrome with no replayable history."""
    try:
        if renpy.exports.roll_forward_info() is not None:
            return actions
    except Exception:
        # Unknown engine shapes retain the visible control; execution
        # remains fail-closed in the replay command itself.
        return actions
    return [
        action for action in actions
        if "RollForward" not in action.get("actions", [])
    ]

def _vnf_focus_rectangles(last_draw=False):
    """First visible focus per widget, in virtual screen coordinates."""
    rects = {}
    if last_draw or _vnf_focus_snapshot_is_current():
        for f in renpy.display.focus.focus_list:
            if f.widget is None or f.x is None:
                continue
            x, y = _vnf_bi_max(0, int(f.x)), _vnf_bi_max(0, int(f.y))
            right = _vnf_bi_min(renpy.config.screen_width, int(f.x + f.w))
            bottom = _vnf_bi_min(renpy.config.screen_height, int(f.y + f.h))
            if right > x and bottom > y:
                rects.setdefault(_vnf_bi_id(f.widget), (x, y, right, bottom))
        full = (0, 0, renpy.config.screen_width, renpy.config.screen_height)
        if full in rects.values():
            try:
                _vnf_cropped_focus_rects(rects, full)
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass  # An unfamiliar renderer keeps its focus boxes.
    return rects

def _vnf_cropped_focus_rects(rects, full):
    """Refine full-screen hit areas from the engine's drawn mask, if known.

    An image button can have a screen-sized transparent canvas. Ren'Py
    blits its cropped texture at an offset inside that canvas. Follow only
    simple translations. Never render again, sample pixels, invoke a
    callable mask or expose an asset path.
    """
    render = renpy.display.render
    todo = [render.screen_render]
    seen = _VNF_NATIVE_SET_TYPE()
    while todo and len(seen) < 4096:
        node = todo.pop()
        if _vnf_bi_type(node) is not render.Render or _vnf_bi_id(node) in seen:
            continue
        seen.add(_vnf_bi_id(node))
        if node.forward is not None:
            continue
        for child in node.children:
            if child[3]:
                todo.append(child[0])
        for widget, arg, fx, fy, w, h, mx, my, mask in node.focuses or ():
            key = _vnf_bi_id(widget)
            if (rects.get(key) != full or (fx, fy, w, h) != full or mx != 0 or my != 0
                    or _vnf_bi_type(mask) is not render.Render or mask.get_size() != (w, h)):
                continue
            x, y = 0, 0
            for depth in range(12):
                if mask.forward is not None or len(mask.children) != 1:
                    break
                child, dx, dy = mask.children[0][:3]
                x, y = x + dx, y + dy
                if _vnf_bi_type(child) is render.Render:
                    mask = child
                    continue
                if _vnf_bi_type(child).__module__.startswith("renpy."):
                    cw, ch = child.get_size()
                    if 0 <= x < x + cw <= w and 0 <= y < y + ch <= h:
                        rects[key] = (int(x), int(y), int(x + cw), int(y + ch))
                # Older engines retain the canvas. Only consult an
                # already cached native surface for this exact image.
                # Never ask an image to load, hash or compare itself.
                if rects[key] == full and x == y == 0:
                    owners = mask.render_of or ()
                    im = renpy.display.im
                    if len(owners) == 1 and _vnf_bi_type(owners[0]) is im.Image:
                        # Keep only geometry and a weak identity. Evicting a
                        # texture must not change a still-visible row's id.
                        import weakref
                        cache = getattr(_vnf_cropped_focus_rects, "bounds", None)
                        if cache is None:
                            cache = _vnf_cropped_focus_rects.bounds = _VNF_NATIVE_DICT_TYPE()
                        token = (_vnf_bi_id(owners[0]), w, h)
                        prior = cache.get(token)
                        if prior and prior[0]() is owners[0]:
                            rects[key] = prior[1]
                            break
                        for entry in im.cache.cache.copy().values():
                            if entry.what is owners[0] and entry.surf is not None:
                                surface = entry.surf
                                if surface.get_size() == (w, h):
                                    l, t, cw, ch = surface.get_bounding_rect()
                                    if cw > 0 and ch > 0:
                                        rects[key] = (l, t, l + cw, t + ch)
                                        try:
                                            ref = weakref.ref(owners[0])
                                        except TypeError:
                                            break
                                        if len(cache) >= 512:
                                            cache.pop(_vnf_bi_next(_vnf_bi_iter(cache)))
                                        cache[token] = (ref, rects[key])
                                break
                break

def _vnf_standard_action_name(action):
    """Name a button that does one thing, and that is the SDK's own.

    A picture of the word Start has no text to read. Only an exact SDK
    class on its standard target counts: a game's label, screen or variable
    name can tell what the picture does not, so those stay unnamed.
    """
    parts = _vnf_choice_action_parts(action) if action is not None else ()
    if len(parts) != 1:
        return u""
    part = parts[0]
    kind = _vnf_bi_type(part)
    for cls, name in _vnf_runtime.action_binding_types.get(("naming",), ()):
        if cls is kind:
            return {"Quit": u"Quit", "HideInterface": u"Hide interface"}[name]
    name = _vnf_binding_type_name(kind)
    if name == "Rollback":
        return u"Back"
    fields = (_vnf_binding_instance_dict(part) or {}) if name in ("Start", "ShowMenu") else {}
    target = fields.get("label" if name == "Start" else "screen")
    if name == "Start" and target is None:
        return u"Start"
    if _vnf_bi_type(target) not in (_vnf_bi_type(b""), _vnf_bi_type(u"")):
        return u""
    if name == "Start":
        return u"Start" if target == "start" else u""
    return {"load": u"Load", "save": u"Save", "preferences": u"Preferences",
            "history": u"History", "about": u"About", "help": u"Help"}.get(target, u"")

def _vnf_position_buttons(actions, context):
    """Sort only anonymous button slots. Never renumber names by sibling count."""
    slots, located = [], []
    # An action's default speech can give every image in a menu the
    # same name. Keep explicit descriptions, not that shared fallback.
    repeated_rows = _VNF_NATIVE_SET_TYPE()
    if "menu" in (context.get("modal_screens") or ()):
        first = _VNF_NATIVE_DICT_TYPE()
        for row in actions:
            if (row.get("screen") == "menu" and row.get("_label_source") == "author"
                    and not row.get("original_label") and not row.get("_masked_form")):
                key = _vnf_bi_id(row)
                other = first.setdefault(row["label"], key)
                if other != key:
                    repeated_rows.update((key, other))
    rects = None
    for i, row in enumerate(actions):
        repeated = _vnf_bi_id(row) in repeated_rows
        if (row.get("source") != "button"
                or (not repeated and row.get("label") not in ("[unlabelled]", "[unlabelled] (right click)"))
                or row.get("_masked_form") or row.get("screen") == "quick_menu"
                or row.get("_interaction_type") or _vnf_control_label_is_hidden_chrome(row)):
            continue
        if rects is None:
            rects = _vnf_focus_rectangles()
        rect = rects.get(_vnf_bi_id(row.get("_displayable")))
        if rect:
            left, top, right, bottom = rect
            x, y = (left + right) // 2, (top + bottom) // 2
            col = ("left", "center", "right")[x * 3 // renpy.config.screen_width]
            line = ("top", "middle", "bottom")[y * 3 // renpy.config.screen_height]
            suffix = "" if repeated else row["label"][len("[unlabelled]"):]
            name = u"" if repeated else _vnf_standard_action_name(row.get("_action_obj"))
            row["label"] = u"{}[image button, {} {}, x{} y{}]{}".format(
                name + u" " if name else u"", line, col, x, y, suffix)
            row.setdefault("_category", "other")
            slots.append(i)
            located.append((y, x, i, row))
    for slot, pos in _vnf_bi_zip(slots, _vnf_bi_sorted(located)):
        actions[slot] = pos[3]
    return actions

_vnf_add_action_transform(_vnf_position_buttons, priority=999)
_vnf_add_action_transform(_vnf_action_transform_modal_filter, priority=10)
_vnf_add_action_transform(_vnf_action_transform_dedup_choice_button, priority=20)
_vnf_add_action_transform(
    _vnf_action_transform_unavailable_roll_forward, priority=30)

# =========================================================================
# State Machine Classes
# =========================================================================
# Plain classes with string constants — Python 2 compatible (no Enum/dataclass).
# Each groups related flags into a single object with a reset() method.

class _VNFRequestState(_VNF_NATIVE_OBJECT_TYPE):
    """State machine for the request lifecycle.

    Replaces: _vnf_active_request_id, _vnf_active_value_map,
    _vnf_active_is_input, _vnf_received_action, _vnf_external_mode,
    _vnf_observation_start, _vnf_observation_target,
    _vnf_observation_focus_applied, _vnf_observation_choice_scrolled,
    _vnf_observation_choice_len, _vnf_scroll_correction_done.
    """
    IDLE = "idle"
    POLLING = "polling"
    RECEIVED = "received"
    OBSERVING = "observing"
    RESOLVING = "resolving"

    def __init__(self):
        self.state = self.IDLE
        self.request_id = None          # was _vnf_active_request_id
        self.value_map = None           # was _vnf_active_value_map
        self.is_input = False           # was _vnf_active_is_input
        self.received_action = None     # was _vnf_received_action
        self.external_mode = False      # was _vnf_external_mode
        self.obs_start = None           # elapsed clock; None means inactive
        self.obs_target = None          # was _vnf_observation_target
        self.action_nonce = None
        self.choice_attempt = _VNF_NATIVE_DICT_TYPE()  # one act's facts/deadline
        self.binding_nonce = None
        self.binding_validation = None
        self.input_delivery = _VNF_NATIVE_DICT_TYPE()
        self.focus_applied = False      # was _vnf_observation_focus_applied
        self.scroll_claim = None       # this act owns one live NVL viewport
        self.scroll_owner = None       # unique observation, never a pacing owner
        self.scroll_yielded = False    # a viewer edit wins for this observation
        self.scroll_failure = None    # scoped unavailable-viewport refusal
        self.choice_scrolled = False    # was _vnf_observation_choice_scrolled
        self.choice_len = 0             # was _vnf_observation_choice_len
        self.scroll_correction = False  # was _vnf_scroll_correction_done
        self.obs_deadline = None        # elapsed-clock observation lease
        self.obs_last_progress = 0.0    # last bridge lease renewal
        self.poll_token = _VNF_NATIVE_OBJECT_TYPE()
        self.poll_deadline = 0.0
        self.poll_timeout = 0.0
        self.poll_timed_out = False
        self.poll_scope = None
        self.input_wakeup_after = 0.0

    def reset(self):
        """Return to IDLE state, clear all context."""
        _vnf_finish_choice_attempt(self.choice_attempt, False)
        self.__init__()

class _VNFAutoSkipState(_VNF_NATIVE_OBJECT_TYPE):
    """State machine for auto-skip / auto-resolve.

    Replaces: _vnf_auto_resolve_next[0], _vnf_auto_resolve_after[0],
    _vnf_auto_resolve_highlighted[0], _vnf_auto_resolve_choices[0],
    _vnf_auto_resolved_flag[0], _vnf_auto_skip_last_label[0],
    _vnf_auto_skip_just_skipped[0], _vnf_auto_skip_pause_reasons.
    """
    def __init__(self):
        self.resolve_value = None       # was _vnf_auto_resolve_next[0]
        self.resolve_after = 0          # was _vnf_auto_resolve_after[0]
        self.highlighted = False         # was _vnf_auto_resolve_highlighted[0]
        self.resolve_choices = None     # was _vnf_auto_resolve_choices[0]
        self.resolve_value_map = None
        self.resolve_depth = None       # context depth of the menu to resolve
        self.resolve_owner = None
        self.resolve_context = None
        self.resolve_timeline = None
        self.blocked_since = None
        self.handover = None
        self.ready = False
        self.resolve_actions = None
        self.resolve_location = None
        self.resolve_native_input = None
        self.resolve_menu = None
        self.next_check = 0.0
        self.resolved_flag = False      # was _vnf_auto_resolved_flag[0]
        self.last_label = None          # was _vnf_auto_skip_last_label[0]
        self.last_text = None
        self.just_skipped = False       # was _vnf_auto_skip_just_skipped[0]
        self.pause_reasons = _VNF_NATIVE_LIST_TYPE()         # was _vnf_auto_skip_pause_reasons

    def reset(self):
        """Clear all auto-skip/resolve state."""
        self.clear_resolve()
        self.__init__()

    def clear_resolve(self):
        """Clear just the auto-resolve portion (keep skip tracking)."""
        _vnf_release_mouse_claim(("autoskip", self.resolve_owner))
        self.resolve_value = None
        self.resolve_after = 0
        self.highlighted = False
        self.resolve_choices = None
        self.resolve_value_map = None
        self.resolve_depth = None
        self.resolve_owner = None
        self.resolve_context = None
        self.resolve_timeline = None
        self.blocked_since = None
        self.handover = None
        self.ready = False
        self.resolve_actions = None
        self.resolve_location = None
        self.resolve_native_input = None
        self.resolve_menu = None
        self.next_check = 0.0

class _VNFPreResolveState(_VNF_NATIVE_OBJECT_TYPE):
    """State machine for pre-resolve step sequences.

    Replaces: _vnf_pre_resolve_steps, _vnf_pre_resolve_step_idx,
    _vnf_pre_resolve_step_start, _vnf_pre_resolve_step_focus,
    _vnf_pre_resolve_final_target, _vnf_pre_resolve_final_value_map.
    """
    def __init__(self):
        self.steps = _VNF_NATIVE_LIST_TYPE()                 # was _vnf_pre_resolve_steps
        self.step_idx = 0               # was _vnf_pre_resolve_step_idx
        self.step_start = None          # elapsed clock; zero is a valid start
        self.step_focus = False         # was _vnf_pre_resolve_step_focus
        self.final_target = None        # was _vnf_pre_resolve_final_target
        self.final_value_map = None     # was _vnf_pre_resolve_final_value_map
        self.button_only = False         # True = no menu resolution after steps
        self.in_flight = False            # A nested interaction cannot repeat a setup action.
        self.delivered = False            # A setup button was fired; its effect cannot be undone.

    def reset(self):
        """Clear all pre-resolve state."""
        self.__init__()

class _VNFScrollState(_VNF_NATIVE_OBJECT_TYPE):
    """State machine for NVL auto-scroll.

    Replaces: _vnf_nvl_scroll_start_time, _vnf_nvl_scroll_range,
    _vnf_nvl_scroll_adj, _vnf_nvl_scroll_content_hash,
    _vnf_nvl_scroll_done_time.
    """
    def __init__(self):
        self.start_time = None          # elapsed clock; zero is a valid start
        self.scroll_range = 0.0         # was _vnf_nvl_scroll_range
        self.adj = None                 # was _vnf_nvl_scroll_adj
        self.content_hash = 0           # was _vnf_nvl_scroll_content_hash
        self.done_time = None           # elapsed clock; None means not finished
        self.start_value = 0.0          # live position when pacing begins
        self.last_value = None          # distinguish viewer edits from our writes

    def reset(self):
        """Clear all scroll state."""
        self.__init__()

class _VNFExceptionState(_VNF_NATIVE_OBJECT_TYPE):
    """State for exception/error screen detection.

    Replaces: _vnf_scrape_visible_screens._exception_flag,
    _vnf_scrape_visible_screens._error_notified.
    """
    def __init__(self):
        self.exception_flag = False     # was _vnf_scrape_visible_screens._exception_flag
        self.error_notified = False     # was _vnf_scrape_visible_screens._error_notified
        self.screen_seen = False
        self.screen_closed = False
        self.masked_callback = False

    def reset(self):
        """Clear exception state."""
        self.__init__()

    def consume_detected(self, visible_error=False):
        """Return current error state while consuming the handler edge."""
        detected = bool(visible_error or self.exception_flag)
        self.exception_flag = False
        # A caught error never enters the SDK handler. Expire this
        # protection at the next frame, after any wrapped error.
        self.masked_callback = False
        self.screen_closed = bool(self.screen_seen and not detected)
        self.screen_seen = bool(visible_error or (self.screen_seen and detected))
        if not detected:
            self.error_notified = False
        return detected

# --- Global state machine instances ---
_vnf_request = _VNFRequestState()
_vnf_autoskip = _VNFAutoSkipState()
_vnf_preresolve = _VNFPreResolveState()
_vnf_scroll = _VNFScrollState()
_vnf_exception = _VNFExceptionState()

def _vnf_current_autoskip_text():
    try:
        return (
            _vnf_last_dialogue_push[1]
            or _vnf_runtime.last_say_text
            or getattr(renpy.store, "_last_say_what", None)
            or _vnf_runtime._vnf_auto_advance_last_what
        )
    except Exception:
        return None

def _vnf_is_autoskip_loop(label):
    if not (_vnf_autoskip.just_skipped and label == _vnf_autoskip.last_label):
        return False
    current_text = _vnf_current_autoskip_text()
    previous_text = getattr(_vnf_autoskip, "last_text", None)
    # Compare without str(): on plain-Py2 builds str() of a
    # non-ASCII unicode label raises UnicodeEncodeError.
    return (current_text or u"") == (previous_text or u"")

def _vnf_auto_skip_predicate_allows(label):
    # Mod predicates run raw inside the menu wrapper's unguarded
    # zone — a buggy predicate must not crash the host menu.
    # On error, don't auto-skip: skipping wrongly loses story
    # content irreversibly; not skipping is recoverable.
    pred = vnf_player.auto_skip_predicate
    if not pred:
        return True
    try:
        return pred(label)
    except Exception:
        if vnf_player.debug:
            _vnf_tb_module.print_exc()
        return False

def _vnf_button_is_decision_control(button, screen=""):
    """Permanent navigation/info chrome does not compete with a choice."""
    if (button.get("is_disabled") or button.get("hidden")
            or button.get("_action_obj") is None):
        return False
    if (button.get("_category") or button.get("category")) in ("navigation", "nav", "keys", "info"):
        return False
    # Older SDK screens embed quick-menu actions directly in say/nvl/input.
    # Their owner tag does not distinguish this chrome from game decisions.
    actions = button.get("actions") or ()
    if actions and _vnf_bi_all(name in ("Rollback", "RollForward", "Skip",
                                "HideInterface", "Help") for name in actions):
        return False
    # Preference() is an SDK factory, not an action class. Only exact native
    # setters targeting the actual preferences object are navigation here.
    preferences = getattr(renpy.store, "_preferences", None)
    if preferences is not None and _vnf_bi_all(
            fact["native"] in ("SetField", "ToggleField")
            and (_vnf_binding_instance_dict(fact["part"]) or {}).get("object") is preferences
            for fact in _vnf_choice_action_facts(button["_action_obj"])):
        return False
    row = dict(button, source="button", screen=button.get("screen") or screen)
    return _vnf_categorize_action(row) not in ("nav", "info", "key")

def _vnf_competing_input(screen):
    """Native input that requires a choice even if a transform rebuilds the row."""
    return (_vnf_bi_any(getattr(widget, "editable", True)
                        for path, widget in screen.get("_input_widgets", ()))
            or _vnf_bi_any(row.get("kind") != "key" and row.get("_player_usable", True)
                and not (row.get("kind") == "bar"
                         and row.get("destination") in ("scroll", "preference", "volume"))
                for row in screen.get("_input_controls", ())))

def _vnf_autoskip_other_controls(screens, choice_values, menu_input, taking_choice=True):
    """Only automatic selection needs proof that no other interaction exists."""
    for screen in screens:
        if taking_choice and screen.get("_other_interactive"):
            return True
        for button in screen.get("buttons", ()):
            if button.get("is_disabled") or button.get("hidden"):
                continue
            alternate = _vnf_button_alternate(button.get("_displayable"), button.get("_action_obj"))
            if alternate is not None and _vnf_button_is_decision_control(dict(
                    label=button.get("label", ""), _action_obj=alternate,
                    actions=[_vnf_bi_type(part).__name__ for part in _vnf_choice_action_parts(alternate)]),
                    screen.get("_tag", "")):
                return True  # Even the lone choice widget has another player decision.
    buttons = [button for screen in screens for button in screen.get("buttons", ())
               if _vnf_button_is_decision_control(button, screen.get("_tag", ""))]
    if _vnf_bi_any(_vnf_competing_input(screen) for screen in screens):
        return True
    if not buttons:
        return False
    if not choice_values:
        return True
    snapshot = _vnf_screen_input_snapshot()
    owned = set(_vnf_bi_id(widget) for value, verdict, widget, action, owner
                in _vnf_menu_pointer_targets(snapshot, menu_input)
                if verdict in ("reachable", "clipped")
                and _vnf_bi_any(_vnf_same_return_value(value, target) for target in choice_values))
    return _vnf_bi_any(_vnf_bi_id(button.get("_displayable")) not in owned for button in buttons)

# --- This frame's menu action rows ---
# One pipeline serves the menu request, the game_state scrape, the
# auto-skip holds and the auto-skip claim check: walk the showing screens,
# run the screen transforms, merge their buttons (plus the timer row),
# build the action list and run the action transforms. Callers differ
# only in discovery strictness, input discovery, eager locators, what a
# failure means and the scrape's richer button surface (focus fallback,
# key/slider/drag/hyperlink rows, menu-screen suppression, the implicit
# game-menu modal). Nothing is kept across frames.

def _vnf_build_screen_early(root):
    """Build a screen the engine has not built yet, for this scrape.

    A screen that fails to build is the game's own error; the engine
    reports it when it builds the screen itself. On Ren'Py 6.99 the
    failed build left the ui stacks open, and the next interaction then
    failed on those stacks instead. Put them back as they were.
    """
    ui = getattr(renpy, "ui", None)
    stacks = [getattr(ui, name, None) for name in ("stack", "at_stack", "imagemap_stack")]
    depths = [len(stack) if _vnf_is_sequence(stack) else None for stack in stacks]
    try:
        root.update()
    except _VNF_CONTROL_EXCEPTIONS:
        raise  # A native jump from a lazy build.
    except Exception:
        for stack, depth in _vnf_bi_zip(stacks, depths):
            if depth is not None and len(stack) > depth:
                del stack[depth:]

def _vnf_walk_action_screens(showing, input_snapshot=None, discover_inputs=False,
                             locate=False, decorate=None):
    """Walk ``showing`` (tag, root) screens once, before screen transforms.

    Each screen's buttons carry their screen tag, and the modal flag comes
    from the native snapshot row (a wrapped root may not report it).
    ``locate`` captures native locators now, as the scrape's bindings
    need; otherwise the modal filter resolves them lazily. Returns
    ``(per_screen, complete)``; ``complete`` is False when a screen could
    not be walked, which each caller weighs by its own failure policy.
    ``decorate(tag, root, data)`` adds a caller's per-screen facts (the
    scrape's input controls).
    """
    if input_snapshot is None:
        try:
            input_snapshot = _vnf_screen_input_snapshot()
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            input_snapshot = None  # Locators are then resolved lazily.
    per_screen = []
    complete = True
    private = _vnf_visual_input_masked()
    showing = list(showing)
    # Screen metadata can describe a masked sibling even with label
    # inference off. Build first and reuse the exact observed children.
    for tag, root in showing:
        try:
            if getattr(root, "child", None) is None and hasattr(root, "update"):
                _vnf_build_screen_early(root)
            if getattr(root, "child", None) is None:
                private = True  # An unbuilt sibling cannot rule out a masked field.
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            private, complete = True, False
    observed = _VNF_NATIVE_DICT_TYPE()
    private = (private or _vnf_bi_any(tag in ("_exception", "_error_handling")
                                      for tag, root in showing)
               or _vnf_masked_form((root for tag, root in showing), observed))
    for tag, root in showing:
        try:
            native = (_vnf_bi_next((row for row in input_snapshot[0] if row[2] is root), None)
                      if input_snapshot is not None else None)
            modal = native[5] if native is not None else getattr(root, "modal", False)
            data = {"_tag": tag, "_layer": native[0] if native is not None else None,
                    "modal": bool(modal), "texts": [], "_text_sections": [], "_text_paths": [],
                    "choices": [], "value_map": {}, "buttons": []}
            data["_masked_form"] = private
            data["_defer_descriptions"] = True
            if discover_inputs:
                data["_discover_inputs"] = True
            _vnf_walk_screen(root, data, _section_depth=_vnf_screen_section_depths.get(tag),
                             _observed=observed)
            if tag in ("_exception", "_error_handling"):
                # Keep the SDK's recovery buttons, never its traceback.
                data["texts"], data["_text_sections"], data["_text_paths"] = [], [], []
            widget_ids = None
            for button in data["buttons"]:
                button["screen"] = tag
                if button.get("_path") is not None:
                    try:
                        if widget_ids is None:
                            widget_ids = _vnf_screen_widget_ids(root)
                        button["_locator"] = _vnf_control_locator(
                            root, button["_path"], tag, data["_layer"], widget_ids)
                    except _VNF_CONTROL_EXCEPTIONS:
                        raise
                    except Exception:
                        pass  # An adapter aid; never costs the screen its buttons.
                if locate:
                    button["_native_locator"] = _vnf_button_locator(
                        button["_displayable"], tag, root, button.get("_path"), input_snapshot)
            # Record the veto before private widget lists are consumed or
            # lost on a retained row. Never copy widget bindings across tags.
            if discover_inputs:
                try:
                    if _vnf_competing_input(data):
                        data["_other_interactive"] = True
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    data["_other_interactive"] = True  # Preserve the rest of the screen.
            if decorate is not None:
                decorate(tag, root, data)
            per_screen.append(data)
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            complete = False
    _vnf_describe_screen_buttons(per_screen)
    return per_screen, complete

def _vnf_menu_screen_buttons(screens):
    """Buttons and modal tags of screen-transformed ``screens``."""
    buttons, modal_screens = [], []
    for data in screens:
        if data.get("modal"):
            modal_screens.append(data["_tag"])
        buttons.extend(data.get("buttons", []))
    return buttons, modal_screens

def _vnf_menu_action_rows(choices, buttons, modal_screens, menu=None, timed=True):
    """Build and transform this frame's action rows.

    ``timed`` appends the timer row to ``buttons`` in place, so a caller's
    no-transform fallback publishes the same proven timer control; the
    scrape adds it with its own surface. Exceptions are the caller's.
    """
    if timed:
        buttons.extend(_vnf_timed_rows())
    rows, context = _vnf_build_action_list(list(choices), buttons, modal_screens, menu)
    return _vnf_apply_action_transforms(rows, context), context

def _vnf_refresh_transform_pause_reasons(choice_values=None, menu_input=None, screens_out=None):
    """Let newly-opened overlays pause automation before it resolves.

    A successful refresh appends its screen-transformed frame to
    ``screens_out``, so the same tick's claim check reuses it.
    """
    try:
        # Scrape filters hide the native choice screen to avoid publishing
        # the menu twice. Its other buttons and alternate actions still
        # compete with the choice. Keep this check out of adapter output.
        snapshot = _vnf_screen_input_snapshot() if choice_values is not None else None
        _pause_showing = _vnf_get_showing_screens(
            vnf_player.scrape_visible_list, strict=True, input_snapshot=snapshot)
        _vnf_autoskip.pause_reasons[:] = []
        _pause_per = []
        if snapshot is not None:
            visible = set(_vnf_bi_id(root) for tag, root in _pause_showing)
            omitted = [(tag, root) for layer, tag, root, screen, sensitive, modal in snapshot[0]
                       if tag == "choice" and _vnf_bi_id(root) not in visible]
            if omitted:
                native, complete = _vnf_walk_action_screens(omitted, snapshot, discover_inputs=True)
                if not complete or _vnf_autoskip_other_controls(native, choice_values, menu_input):
                    _vnf_autoskip.pause_reasons.append("other_live_controls")
        if _pause_showing:
            _pause_per, complete = _vnf_walk_action_screens(
                _pause_showing, snapshot, discover_inputs=choice_values is not None)
            if choice_values is not None and not complete:
                # The resolver's ordinary blocked timer hands this menu
                # back to the agent if a fresh walk still cannot prove it.
                _vnf_autoskip.pause_reasons.append("incomplete_screen_walk")
        if _pause_per:
            _pause_per = _vnf_apply_screen_transforms(_pause_per)
            if (choice_values is not None
                    and _vnf_autoskip_other_controls(_pause_per, choice_values, menu_input)):
                _vnf_autoskip.pause_reasons.append("other_live_controls")
        if screens_out is not None:
            screens_out.append(_pause_per)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        # An unavailable observation cannot authorize automation. Keep the
        # previous reasons until a successful refresh can replace them.
        return True
    return bool(_vnf_autoskip.pause_reasons)

def _vnf_menu_row_is_option(row):
    """Whether the request builder lists a transformed row as an option.

    The builder drops hidden rows and shows captions as prompt text; an
    adapter container (``_suppress_pending_choice``, e.g. a question
    hub's lone menu row kept alive behind its topic buttons) is withheld
    from the agent. Every other choice row is listed, numbered or under
    Unavailable, as the player sees it.
    """
    return (row.get("source") == "choice" and not row.get("hidden")
            and not row.get("caption") and not row.get("_suppress_pending_choice"))

def _vnf_menu_offers_a_choice(choices, menu=None):
    """Whether this frame's transformed rows leave the request an option.

    A request listing no option (``_vnf_menu_row_is_option``) would show
    nothing to pick. A failed walk answers True: the request is published,
    as before.
    """
    if not _vnf_action_transforms:
        return True
    reasons = _VNF_NATIVE_LIST_TYPE(_vnf_autoskip.pause_reasons)
    try:
        screens = _vnf_walk_action_screens(
            _vnf_get_showing_screens(vnf_player.scrape_visible_list))[0]
        buttons, modal_screens = _vnf_menu_screen_buttons(_vnf_apply_screen_transforms(screens))
        rows = _vnf_menu_action_rows(choices, buttons, modal_screens, menu)[0]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return True
    finally:
        # An observation: the pause refresh owns this frame's holds.
        _vnf_autoskip.pause_reasons[:] = reasons
    return _vnf_bi_any(_vnf_menu_row_is_option(row) for row in rows)

def _vnf_autoskip_transform_claims(choices, value_map, menu=None, screens=None):
    """Whether action transforms withhold or set up the selectable row.

    Auto-skip returns only the native value, so each native choice must
    survive the transforms as exactly one actionable row: removed, hidden,
    disabled, caption, duplicated or set-up rows (pre_set / pre_resolve_steps)
    belong to the published request, which honours that output. The rows
    are built as the request builds them, from the pause refresh's
    screen-transformed ``screens`` of this same tick; without
    them the refresh has already held auto-skip. A failing pipeline is a
    claim: a row it could not prove free may need the agent's input, so
    the published request owns it (fail closed, logged once).
    """
    if not _vnf_action_transforms or screens is None:
        return False
    reasons = _VNF_NATIVE_LIST_TYPE(_vnf_autoskip.pause_reasons)
    failed = None
    try:
        buttons, modal_screens = _vnf_menu_screen_buttons(screens)
        rows = _vnf_menu_action_rows(choices, buttons, modal_screens, menu)[0]
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        failed = exc
        rows = ()
        if vnf_player.debug:
            _vnf_tb_module.print_exc()
    finally:
        # The pause refresh already recorded this frame's screen holds;
        # this check's action transforms do not add holds of their own.
        _vnf_autoskip.pause_reasons[:] = reasons
    if failed is not None:
        _vnf_note_adapter_failure("auto_skip_claim_check", _vnf_menu_action_rows,
                                  _vnf_bi_type(failed).__name__)
        if "transform_choice_setup" not in _vnf_autoskip.pause_reasons:
            _vnf_autoskip.pause_reasons.append("transform_choice_setup")
        return True
    survivors = _VNF_NATIVE_DICT_TYPE()
    for row in rows:
        if row.get("source") == "choice" and row.get("choice_value_index") in value_map:
            survivors.setdefault(row.get("choice_value_index"), []).append(row)
    claimed = False
    for value_index in value_map:
        matches = survivors.get(value_index, [])
        if len(matches) != 1:
            claimed = True  # Removed or duplicated by a transform.
            break
        row = matches[0]
        # A caption is unselectable in the published request.
        if (row.get("hidden") or row.get("disabled") or row.get("caption")
                or row.get("index") is None
                or row.get("pre_set") or row.get("pre_resolve_steps")):
            claimed = True
            break
    if claimed and "transform_choice_setup" not in _vnf_autoskip.pause_reasons:
        _vnf_autoskip.pause_reasons.append("transform_choice_setup")
    return claimed

def _vnf_autoskip_ready(choices, value_map, menu_input=None, menu=None):
    """One fail-closed observation used at menu entry and on resolver ticks."""
    try:
        if _vnf_timed_metadata() is not None:
            return False  # Timeout is another answer, even with one button.
        # One walk per tick: the claim check reuses the refresh's frame.
        frame = []
        paused = _vnf_refresh_transform_pause_reasons(
            choice_values=tuple(value_map.values()), menu_input=menu_input, screens_out=frame)
        # Do not short-circuit: stale transform holds cannot substitute for
        # observing a newly opened modal or unavailable native discovery.
        modal = _vnf_has_modal_overlay(strict=True, menu_input=menu_input)
        hidden = _vnf_hidden_menu_indices(dict(choices=choices, value_map=value_map))
        claimed = _vnf_autoskip_transform_claims(
            choices, value_map, menu, frame[0] if frame else None)
        return not (paused or modal or hidden or claimed)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return False

# Pre-sets to apply before resolving a choice.
# Dict mapping choice index (1-based) to list of (field, value) tuples.
# Set by action transforms (e.g. attitude buttons mapped to choices).
_vnf_runtime._vnf_choice_pre_sets = _VNF_NATIVE_DICT_TYPE()

