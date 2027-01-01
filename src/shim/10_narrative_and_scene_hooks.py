# -*- coding: utf-8 -*-

_vnf_reassert_label_callbacks()

_vnf_config_defaults = _vnf_snapshot_config_defaults()

import os as _vnf_os
import time as _vnf_time
import threading as _vnf_threading
import hashlib as _vnf_hashlib

# Adapters use this clock for startup-screen timing.
_time_monotonic = _vnf_clock

# NOTE: _vnf_log is defined once, in the init -990 block (guarded print +
# always-on ring + bounded debug files). A second definition here
# used to shadow it at runtime and silently drop the ring and the file.

def _vnf_apply_text_cps_preference(explicit=False):
    if vnf_player.enabled:
        # An explicit setting is deliberate even when its value is unchanged.
        _vnf_pref_claim("text_speed", "text_cps", int(vnf_player.text_cps), 10, reassert=explicit)
    else:
        _vnf_pref_release("text_speed")

def _vnf_effective_dialogue_advance_mode():
    """Resolve auto/afm/text/external dialogue advancement mode."""
    mode = _vnf_text(getattr(vnf_player, "dialogue_advance_mode", "auto") or "auto").lower()
    if mode == "auto":
        return "afm" if vnf_player.allow_user_override else "external"
    if mode in ("afm", "audio", "voice"):
        return "afm"
    if mode == "text":
        return "text"
    if mode in ("external", "instant", "turbo"):
        return "external"
    return "afm" if vnf_player.allow_user_override else "external"

def _vnf_refresh_dialogue_advance_preferences():
    if not vnf_player.enabled:
        return
    _vnf_apply_text_cps_preference()
    _vnf_pref_sync_auto_advance()
    _vnf_pref_sync_fast_forward()

def _vnf_set_config_key(key, value, remote=True):
    """Set one vnf_player config key and run preference side effects."""
    # Remote configuration is an explicit set of playback/observation
    # tunables. Adding a local config or mod field must not expose it to
    # callers; paths, credentials and callable hooks remain launch-local.
    if not hasattr(vnf_player, key) or callable(getattr(vnf_player, key, None)):
        raise KeyError(key)
    old = getattr(vnf_player, key)
    coerced = _vnf_validate_setting(key, value, remote=remote)
    if key == "allow_user_override" and coerced != old:
        # Close the old policy before changing it. Accept interactive
        # edits, but never promote external-mode edits on a mode switch.
        for name in list(_vnf_runtime.preference_claims):
            _vnf_pref_player_changed(name)
    setattr(vnf_player, key, coerced)
    if key in ("enabled", "nvl_auto_scroll") and coerced != old:
        _vnf_release_choice_scroll()
        # The disabled poller has no scroll timer. Retire the pacing clock
        # here so re-enabling cannot include time spent disabled.
        scroll = globals().get("_vnf_scroll")
        if scroll is not None:
            scroll.reset()
    if key in ("auto_advance_delay", "post_action_delay"):
        saved = _vnf_fast_forward_saved_box[0]
        if saved is not None:
            # Even a same-value explicit setting supersedes our temporary
            # pacing override. Fast-forward off must not undo that edit.
            saved.pop(key, None)
    if (key in ("screenshot_on", "screenshot_enabled")
            and (not vnf_player.screenshot_enabled
                 or vnf_player.screenshot_on not in ("interaction", "scene_change", "both"))):
        _vnf_runtime._vnf_screenshot_pending = None
    if key == "allow_user_override" and coerced != old:
        for name in list(_vnf_runtime.preference_claims):
            _vnf_pref_settle(name)
        _vnf_reconcile_request_input_policy()
    if key == "enabled" and not coerced:
        _vnf_drag_retire("drag_disabled", retained=True)
        _pending_hover = getattr(_vnf_runtime, "_vnf_pending_click", None)
        _cleanup_error = False
        try:
            try:
                _vnf_leave_target_hover_claim()
            except BaseException:
                _cleanup_error = True
                raise
            finally:
                if _pending_hover is not None:
                    # Retire both claims, preserving the first callback's
                    # native control flow if the second callback also fails.
                    _vnf_release_target_hover(
                        _pending_hover.get("_target_activation"),
                        preserve_error=_cleanup_error)
        finally:
            # Game-owned unhover callbacks must not strand our resources
            # after enabled has already become False.
            _vnf_runtime.click_render_pending = None
            _vnf_runtime.poll_enabled_token = _VNF_NATIVE_OBJECT_TYPE()
            _vnf_retire_request_poll()
            _vnf_runtime._vnf_screenshot_pending = None
            _vnf_autoskip.clear_resolve()
            _vnf_release_mouse_claim(None, all_owners=True)
            _vnf_restore_turbo()
            wanted_fast_forward = vnf_player.fast_forward
            _vnf_disable_fast_forward()
            vnf_player.fast_forward = wanted_fast_forward
            _vnf_pref_restore_all()
    elif key == "enabled" and coerced and not old:
        _vnf_refresh_dialogue_advance_preferences()
        if vnf_player.fast_forward:
            _vnf_enable_fast_forward()
        if vnf_player.turbo:
            _vnf_apply_turbo()
        if _vnf_live_request_poll_scope() is not None:
            _vnf_arm_request_poll()
    elif key == "fast_forward":
        if coerced and not old:
            _vnf_enable_fast_forward()
        elif old and not coerced:
            _vnf_disable_fast_forward()
    elif key == "turbo":
        # Apply/restore only on a real transition: re-applying while
        # already on would memorize turbo's own values as the restore
        # target (guarded again inside _vnf_apply_turbo). A failure reaches
        # the caller: set reports it as settings_partly_applied.
        if coerced and not old:
            _vnf_apply_turbo()
        elif old and not coerced:
            _vnf_restore_turbo()
    elif key == "text_cps":
        _vnf_apply_text_cps_preference(explicit=True)
    elif key == "auto_advance":
        # Reconcile even an unchanged setting: load/start may have
        # restored the store's runtime flag independently of the config.
        if coerced:
            _vnf_enable_auto_advance(explicit=True)
        else:
            _vnf_disable_auto_advance(explicit=True)
    elif key in (
        "dialogue_advance_mode",
        "reading_cps",
        "allow_user_override",
    ):
        _vnf_refresh_dialogue_advance_preferences()
    elif key == "move_host_pointer" and coerced:
        _vnf_mouse.sync()
    return old, coerced

# -------------------------------------------------------------------------
# 1. Character Callback -- captures dialogue / narration
# -------------------------------------------------------------------------

# Track last pushed dialogue for dedup (speaker, text, timestamp).
_vnf_last_dialogue_push = _VNF_NATIVE_LIST_TYPE([None, None, 0.0])

# Ren'Py narrates a bare menu caption immediately before display_menu(),
# while the choice request is published separately. Keep that prompt in a
# one-shot handoff so both cross the bridge as one mutation.
if (not hasattr(_vnf_sys_mod, "_vnf_pending_menu_caption")
        or _vnf_bi_type(_vnf_sys_mod._vnf_pending_menu_caption)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_pending_menu_caption = _VNF_NATIVE_LIST_TYPE((None,))
else:
    _vnf_sys_mod._vnf_pending_menu_caption[0] = None
_vnf_pending_menu_caption = _vnf_sys_mod._vnf_pending_menu_caption

def _vnf_stage_menu_caption(event):
    _vnf_pending_menu_caption[0] = _VNF_NATIVE_DICT_TYPE(event)

def _vnf_attach_pending_menu_caption(choices):
    """Attach the staged prompt without releasing it before publication."""
    event = _vnf_pending_menu_caption[0]
    if not event:
        return
    label = event.get("text") or ""
    if not label:
        return
    # Ren'Py 6/7 carry narration as value=None rows because their
    # callbacks do not provide ``what``. Newer engines may carry both
    # forms. Any inline caption set is authoritative, including menus
    # assembled from several caption rows.
    for choice in choices:
        if choice.get("caption"):
            return
    choices.insert(0, {
        "index": None,
        "label": label,
        "caption": True,
        "disabled": False,
    })

def _vnf_commit_pending_menu_caption():
    """Release prompt ownership after its request has been queued."""
    _vnf_pending_menu_caption[0] = None

def _vnf_restore_raw_menu_captions(choices, raw_items, clean_label):
    """Restore narrator-menu rows omitted from display_menu items."""
    if (not getattr(renpy.config, "narrator_menu", False)
            or _vnf_bi_any(choice.get("caption") for choice in choices)):
        return choices
    raw_captions = [item.get("label", "") for item in (raw_items or []) if item.get("is_caption")]
    # The narrator already spoke the prompt: that is the text on screen.
    staged = (_vnf_pending_menu_caption[0] or {}).get("text")
    if staged and raw_captions:
        spoken = staged
    else:
        # Converted as the one line the narrator speaks: a {done}, also one
        # that a substitution puts in, ends all the captions after it.
        spoken = clean_label("\n".join(_vnf_stringify(caption) for caption in raw_captions if caption))
    if spoken:
        # Menu.execute speaks every nonempty caption without evaluating
        # its condition, joined into one narrator payload. Preserve that
        # exact unit so screen-text dedup sees the string Ren'Py drew.
        choices.insert(0, {
            "index": None,
            "label": spoken,
            "caption": True,
            "disabled": False,
        })
    return choices

def _vnf_flush_pending_menu_caption():
    """Publish a staged prompt when no choice request will own it."""
    event = _vnf_pending_menu_caption[0]
    _vnf_pending_menu_caption[0] = None
    if event:
        _vnf_client.push_event(event)

def _vnf_executing_menu_statement():
    """True when the statement Ren'Py is executing is a `menu:` block.

    Ren'Py renders a menu's bare-string caption lines through the
    NARRATOR, not through the character who spoke last:

        renpy/ast.py  Menu.execute()
            if renpy.config.narrator_menu and label:
                narration.append(label)
            ...
            renpy.exports.say(None, "\\n".join(narration),
                              interact=False)

    That say never runs through ast.Say.execute(), so it never
    updates store._last_say_who -- the stale value still names the
    previous speaker.  Detecting the menu statement lets the
    callback drop that stale speaker instead of attributing the
    caption to them.  Works for `menu:` and `nvl menu:` alike (both
    are ast.Menu nodes).
    """
    try:
        _ctx = renpy.game.context()
        _name = getattr(_ctx, "current", None)
        if _name is not None:
            _node = renpy.game.script.lookup(_name)
            if _node is not None:
                return isinstance(_node, renpy.ast.Menu)
    except Exception:
        pass
    # Fallback for builds where the node lookup is unavailable:
    # ast.statement_name() records "menu" / "menu-with-caption" /
    # "menu-nvl-with-caption" before the narration say fires.
    try:
        _stmt = getattr(renpy.ast, "current_statement_name", None)
        if isinstance(_stmt, basestring):
            return _stmt.startswith("menu")
    except Exception:
        pass
    return False

def _vnf_rendered_text_tokens(widget):
    """Observe native Text output without update(), rendering or callbacks."""
    if getattr(widget, "tokenized", False):
        return getattr(widget, "text", None)
    if not getattr(widget, "dirty", True):
        return getattr(widget, "tokens", None)
    return None

def _vnf_text_tokens_markup(tokens, icon_labels=False):
    """Preserve TEXT as literal text and TAG as markup; never stringify images."""
    support = renpy.text.textsupport
    pieces = []
    displayable = getattr(support, "DISPLAYABLE", None)
    after_image = False
    for kind, text in tokens:
        if kind == support.TEXT:
            pieces.append(_vnf_text(text).replace(u"{", u"{{"))
        elif kind == support.PARAGRAPH:
            pieces.append(u"\n")
        elif kind == support.TAG:
            if text == "_end":
                break  # The native layout hides everything after this cut.
            if after_image and text == "alt":
                # Text.get_displayables replaced the image tag. Restore
                # only its position for the adjacent icon label below.
                pieces.append(u"{image=}")
            pieces.append(u"{" + _vnf_text(text) + u"}")
        after_image = icon_labels and displayable is not None and kind == displayable
    return u"".join(pieces)

def _vnf_apply_custom_text_tags(tokens):
    # Use the shipped processor, including its recursive expansion and
    # per-TEXT replacement policy. R6/R7 declare an unused self argument;
    # R8 makes this a staticmethod. No Text construction or render occurs.
    # Raw intake follows Ren'Py's pure/prediction-safe tag contract;
    # a rendered widget instead supplies its existing tokens directly.
    text_type = renpy.text.text.Text
    method = text_type.apply_custom_tags
    if isinstance(text_type.__dict__.get("apply_custom_tags"), staticmethod):
        return method(tokens)
    function = getattr(method, "__func__", getattr(method, "im_func", method))
    return function(None, tokens)

def _vnf_plain_text(value, allow=None, dialogue=False, safe=False, tokens=None, transforms=True,
                    dialogue_markup=None):
    value = _vnf_text(value)
    if tokens is not None:
        value = _vnf_text_tokens_markup(tokens, icon_labels=not dialogue)
    else:
        if dialogue and "{done" in value:
            # Dialogue pauses/cuts are processed before custom text tags.
            parsed = renpy.character.DialogueTextTags(value)
            value = parsed.text[:parsed.pause_end[-1]]
        config = getattr(renpy, "config", None)
        if transforms and (getattr(config, "custom_text_tags", None)
                or getattr(config, "self_closing_custom_text_tags", None)
                or getattr(config, "replace_text", None) is not None):
            support = renpy.text.textsupport
            try:
                raw_tokens = support.tokenize(value)
            except Exception:
                if not (safe or bool(getattr(config, "safe_text", False))):
                    raise
                raw_tokens = [(support.TEXT, value)]
            value = _vnf_text_tokens_markup(_vnf_apply_custom_text_tags(raw_tokens), icon_labels=not dialogue)
    if dialogue_markup is not None:
        # Keep the actual post-substitution, post-transform markup for the
        # fast boundary. Running a game's tag callbacks twice is unsafe.
        dialogue_markup.append(value)
    if safe or bool(getattr(getattr(renpy, "config", None), "safe_text", False)):
        # Native safe text draws an unknown tag's CONTENT as literal text
        # (without braces). Use the engine's own tag registry/tokenizer,
        # including custom tags; do not guess at tag names by version.
        support = renpy.text.textsupport
        config = getattr(renpy, "config", None)
        known = set(getattr(renpy.text.extras, "text_tags", {}))
        known.update(getattr(config, "custom_text_tags", {}) or {})
        known.update(getattr(config, "self_closing_custom_text_tags", {}) or {})
        try:
            tokens = support.tokenize(value)
        except Exception:
            # Text.get_tokens draws the entire string on a tokenizer error
            # in safe mode. Passing it to filter_text_tags would fail again.
            return value
        pieces = []
        for kind, text in tokens:
            name = text.lstrip("/").partition("=")[0].partition(":")[0]
            if kind == support.TAG and name not in known and not name.startswith("#"):
                pieces.append(text.replace(u"{", u"{{"))
            elif kind == support.TAG:
                pieces.append(u"{" + text + u"}")
            else:
                pieces.append(u"\n" if kind == support.PARAGRAPH else text.replace(u"{", u"{{"))
        value = u"".join(pieces)
    if not dialogue and "{image=" in value and "{alt}" in value:
        # An icon label or name plate ("{image=map}{alt}Map{/alt}") is
        # named by its alt text, as self-voicing reads it, not by the file
        # name. An empty alt keeps the image, named "<map>" below.
        import re as _vnf_alt_re
        def _alt_label(match):
            if match.group(1):
                return "{{"
            if _vnf_alt_re.sub(r"\{[^{}]*\}", "", match.group(3)).strip():
                return match.group(3)
            return u"" if match.group(2) == u"{image=}" else match.group(2)
        value = _vnf_alt_re.sub(r"(\{\{)|(\{image=[^{}]*\})\{alt\}(.*?)\{/alt\}", _alt_label, value)
    if (_vnf_bi_any("{" + tag in value for tag in ("alt", "rt", "art"))
            # Ren'Py 8.2+ reads U+3010 word U+FF5C reading U+3011 as ruby too.
            or getattr(getattr(renpy, "config", None), "lenticular_bracket_ruby", False) and u"\u3010" in value):
        # Use native tokens: escaped braces are literal text, and hidden
        # spans may contain nested formatting or other hidden spans.
        support = renpy.text.textsupport
        pieces, hidden = [], []
        for kind, text in support.tokenize(value):
            if kind == support.TAG:
                name = text.partition("=")[0]
                if name in ("alt", "rt", "art"):
                    hidden.append(name)
                elif name.startswith("/") and hidden and name[1:] == hidden[-1]:
                    hidden.pop()
                elif not hidden:
                    pieces.append(u"{" + text + u"}")
            elif not hidden:
                pieces.append(u"\n" if kind == support.PARAGRAPH else text.replace(u"{", u"{{"))
        value = u"".join(pieces)
    import re as _vnf_colour_re
    if ("{alpha" in value or "{s}" in value
            # Only a 4- or 8-digit colour carries its own opacity.
            or _vnf_colour_re.search(r"\{color=#?(?:[0-9a-fA-F]{4}){1,2}\}", value)):
        # Text drawn at zero opacity is invisible to a player, and
        # struck-out text reads as withdrawn, not as plain prose. Opacity
        # follows the native rule: +/- add, * scales, else absolute; a
        # {color} sets its own opacity, as the engine parses it.
        support = renpy.text.textsupport
        pieces, alphas, strikes = [], [1.0], []
        for kind, text in support.tokenize(value):
            visible = alphas[-1] > 0
            if kind != support.TAG:
                if visible:
                    pieces.append(u"\n" if kind == support.PARAGRAPH else text.replace(u"{", u"{{"))
                continue
            name, _sep, arg = text.partition("=")
            if name == "alpha":
                try:
                    if arg[:1] in ("+", "-"):
                        alpha = alphas[-1] + float(arg)
                    elif arg[:1] == "*":
                        alpha = alphas[-1] * float(arg[1:])
                    else:
                        alpha = float(arg)
                    # Color.replace_opacity clamps, then truncates to a
                    # byte. Nested tags start from that stored opacity.
                    alpha = int(_vnf_bi_min(_vnf_bi_max(alpha, 0.0), 1.0) * 255) / 255.0
                except ValueError:
                    alpha = alphas[-1]
                alphas.append(alpha)
            elif name == "color":
                try:
                    alpha = renpy.easy.color(arg)[3] / 255.0
                except Exception:
                    alpha = alphas[-1]
                alphas.append(alpha)
                if alpha > 0:
                    pieces.append(u"{" + text + u"}")
            elif name in ("/alpha", "/color"):
                if name == "/color" and alphas[-1] > 0:
                    pieces.append(u"{" + text + u"}")
                if len(alphas) > 1:
                    alphas.pop()
            elif name == "s":
                strikes.append(visible)
                if visible:
                    pieces.append(u"~~")
            elif name == "/s":
                if strikes and strikes.pop():
                    pieces.append(u"~~")
            elif visible:
                pieces.append(u"{" + text + u"}")
        value = u"".join(pieces)
    if "{image=" in value:
        # An inline image is part of the line or label a
        # player reads ("Got <coin> 5 coins"); name it instead of leaving
        # a gap. Choice and button rows still carry the raw tags as
        # _image_tags for adapters.
        import re as _vnf_image_re
        value = _vnf_image_re.sub(r"(\{\{)|\{image=([^{}]*)\}",
            lambda match: "{{" if match.group(1) else (
                u"<" + match.group(2).strip().replace("\\", "/").rsplit("/", 1)[-1]
                .rsplit(".", 1)[0] + u">"), value)
    # filter_text_tags returns Ren'Py markup escapes, not display text.
    import re as _vnf_re
    # These tags insert visible line breaks. Preserve escaped braces while
    # translating them before the engine removes formatting markup.
    value = _vnf_re.sub(r"(\{\{)|\{(?:p(?:=[^{}]*)?|vspace=[^{}]*)\}",
        lambda match: "{{" if match.group(1) else "\n", value)
    # {space=N} draws horizontal space; keep the words apart.
    value = _vnf_re.sub(r"(\{\{)|\{space=[^{}]*\}",
        lambda match: "{{" if match.group(1) else " ", value)
    return renpy.text.extras.filter_text_tags(value, allow=allow).replace("{{", "{")

def _vnf_player_visible_text(value, dialogue=False):
    """Convert raw display text once: translate, substitute, then strip tags.

    Menu AST labels and parameterized layer text reach Text untranslated.
    Already-rendered dialogue/screen text must not enter this intake.
    """
    raw = _vnf_stringify(value) or ""
    try:
        raw = renpy.translation.translate_string(raw)
    except Exception:
        pass
    return _vnf_plain_text(_vnf_substitute(raw), allow=set(), dialogue=dialogue)

def _vnf_label_list(values):
    return ", ".join(u"'{}'".format(_vnf_text(value)) for value in values)

def _vnf_clean_event_text(value, dialogue_markup=None):
    """Resolve substitutions and tags before path-specific trimming."""
    _raw = _vnf_stringify(value)
    if _raw is None:
        return ""
    return _vnf_plain_text(
        _vnf_substitute(_raw), allow=set(), dialogue=True, dialogue_markup=dialogue_markup)

def _vnf_character_raw_name_state(who):
    """Resolve the engine's speaker value, still containing text markup."""
    if who is None:
        return None, True
    try:
        char = (renpy.python.py_eval(who)
                if isinstance(who, basestring) else who)
        if isinstance(char, basestring):
            return _vnf_stringify(char), True
        name = getattr(char, "name", None)
        if callable(name):
            name = name()
        elif getattr(char, "dynamic", False) and name is not None:
            # Only the Character's explicit source expression is code.
            # Values obtained from it or text substitution remain text.
            name = renpy.python.py_eval(name)
        if name is None:
            return None, False
        raw = _vnf_stringify(name)
        if raw is None:
            return None, False
        # A literal Character name is text even when a store variable has
        # the same spelling. Only explicit dynamic names are expressions.
        name = renpy.substitutions.substitute(raw)[0]
        return _vnf_stringify(name), True
    except Exception:
        fallback = _vnf_stringify(who)
        if fallback is None:
            return None, False
        return fallback, False

def _vnf_character_display_name_state(who):
    """Resolve a Character or store symbol, then convert its name once."""
    name, resolved = _vnf_character_raw_name_state(who)
    if name and "{" in name:
        name = _vnf_plain_text(name, allow=set())
    return name, resolved

def _vnf_alt_speaker_name(raw):
    """The {alt} name of an icon name plate ("{image=...}{alt}Eileen{/alt}").

    It has no visible text; its alt text is the author's name for it, as
    self-voicing reads it. Keep the speaker instead of narration.
    """
    import re
    _alt_names = re.findall(r"\{alt\}(.*?)\{/alt\}", _vnf_text(raw) or u"")
    if not _alt_names:
        return None
    return _vnf_plain_text(u" ".join(_alt_names), allow=[]).strip() or None

def _vnf_nvl_row_display_name(who):
    """Strings are display text; Character objects use their name path.

    Both fall back to an icon plate's {alt} name, as the say callback
    does: the row must name the same speaker to claim the callback's line
    (otherwise the line was published twice).
    """
    if who is None:
        return None
    if isinstance(who, basestring):
        return _vnf_plain_text(who, allow=set()) or _vnf_alt_speaker_name(who)
    if hasattr(who, "name"):
        return (_vnf_character_display_name(who)
                or _vnf_alt_speaker_name(getattr(who, "name", None)))
    _vnf_log("[NVL] unsupported speaker type; publishing as narration")
    return None

def _vnf_character_display_name(who):
    """Resolve a Character, DynamicCharacter, or store symbol."""
    return _vnf_character_display_name_state(who)[0]

_vnf_runtime.say_owner = None
_vnf_runtime.say_serial = 0

def _vnf_extend_scope():
    scope = getattr(_vnf_runtime, "extend_scope", None)
    if (scope is not None and scope["context"] is renpy.game.context()
            and scope["timeline"] == _vnf_runtime.timeline_serial):
        return scope
    return None

def _vnf_say_recorded(node):
    """Whether this Say left its own line in the store as extend's base.

    A speaker with record_say False (extend itself, a game's aside) speaks
    without replacing _last_say_what. _last_say_who proves nothing here: a
    switch to or from NVL mode replaces it before the line is displayed."""
    if getattr(node, "who_fast", False):  # A plain name: looking it up runs nothing.
        if not _vnf_stored_field(renpy.ast.eval_who(node.who, True), "record_say", True):
            return False
    store = renpy.store
    absent = object()
    own, recorded = getattr(store, "_last_raw_what", absent), getattr(store, "_last_say_what", absent)
    return not (_vnf_is_plain_value(own) and _vnf_is_plain_value(recorded) and own != recorded)

def _vnf_story_extension_delta(old, new, prefix="", suffix=""):
    """Prove an append inside the engine's known text decoration."""
    if not old or not old.startswith(prefix) or not new.startswith(prefix):
        return None
    if suffix and (not old.endswith(suffix) or not new.endswith(suffix)):
        return None
    end = -len(suffix) if suffix else None
    old_body, new_body = old[len(prefix):end], new[len(prefix):end]
    return new_body[len(old_body):] if new_body.startswith(old_body) else None

def _vnf_story_decoration(text):
    scope = getattr(_vnf_runtime, "character_text", None)
    if (scope is not None and scope[0] is renpy.game.context()
            and scope[1] == _vnf_runtime.timeline_serial):
        for offset in range(2, len(scope), 2):
            prefix, suffix = scope[offset:offset + 2]
            # NVL intake trims the whole displayed line. Only decoration
            # at the outer edges is affected; inner whitespace is retained.
            for left, right in ((prefix, suffix), (prefix.lstrip(), suffix.rstrip())):
                if text.startswith(left) and (not right or text.endswith(right)):
                    return left, right
    return "", ""

def _vnf_extend_delta(text, speaker=None):
    scope = _vnf_extend_scope()
    if scope is not None and scope.get("parent") is not None:
        if scope.get("consumed") and text != scope.get("published_text"):
            return None
        if speaker is not None and scope["parent"].get("character") != speaker:
            return None
        parent = scope["parent"]
        prefix, suffix = _vnf_story_decoration(text)
        if (prefix, suffix) != (parent.get("text_prefix", ""), parent.get("text_suffix", "")):
            return None
        # These values have already passed the engine's text intake.
        return _vnf_story_extension_delta(parent["text"], text, prefix, suffix)
    return None

def _vnf_fast_continuation_parent(raw, text, speaker, mode):
    """The last story line a hand-written ``{fast}`` line continues.

    ``extend`` expands to ``e "Hello.{nw}"`` then ``e "Hello.{fast} more"``;
    written by hand, no extend scope exists. The proof is the native
    ``{fast}`` tag plus the same speaker, mode and decoration around a
    strict prefix of the last story line of this timeline.

    ADV only: the say window replaces "Hello." with the longer line. An
    NVL page keeps both entries ("Hello." above "Hello. And goodbye.";
    only a real extend drops the earlier one), and nvl clear starts a new
    page, so each NVL line stays its own story line.
    """
    raw = _vnf_text(raw) if raw is not None else u""
    if mode != "adv" or "{fast" not in raw or _vnf_extend_scope() is not None:
        return None
    previous = getattr(_vnf_runtime, "last_story", None)
    if not previous or previous[0] != _vnf_runtime.timeline_serial:
        return None
    parent = previous[1]
    if (parent.get("character") != speaker or parent.get("mode") != mode
            or not parent.get("story_id")):
        return None
    prefix, suffix = _vnf_story_decoration(text)
    if (prefix, suffix) != (parent.get("text_prefix", ""), parent.get("text_suffix", "")):
        return None
    delta = _vnf_story_extension_delta(parent.get("text"), text, prefix, suffix)
    if delta is None:
        return None
    # A sprite change can redraw a non-waiting line. Once the player
    # advanced it or saw a menu, the same words count as another say.
    if not delta and (not parent.get("_visual_change")
            or parent.get("_redraw_menu_serial") != getattr(_vnf_runtime, "menu_serial", 0)):
        return None
    # Intake already clipped {done} and expanded custom tags. The last
    # fast tag must be exactly at the end of the visible base. A longer
    # instant line like "Nobody came.{fast}" does not continue "No".
    support = renpy.text.textsupport
    tokens = list(support.tokenize(raw))
    cut = None
    for index, (kind, value) in enumerate(tokens):
        if kind == support.TAG and value == "fast":
            cut = index
    if cut is None:
        return None
    visible = _vnf_plain_text(u"", allow=[], dialogue=True, tokens=tokens[:cut])
    base = parent["text"][:-len(suffix)] if suffix else parent["text"]
    if visible != base:
        return None
    return parent

def _vnf_story_edit_metadata(event, fast_parent=None, allow_edit=True):
    """An identity and an optional proven edit for one native occurrence."""
    event["story_id"] = _vnf_uuid_module.uuid4().hex
    prefix, suffix = _vnf_story_decoration(event["text"])
    if prefix or suffix:
        event.update(text_prefix=prefix, text_suffix=suffix)
    if not allow_edit:
        # A custom page row can drain between do_extend and the
        # replacement say. It owns a story ID but cannot edit the base.
        return
    scope = _vnf_extend_scope()
    if scope is None and fast_parent is not None:
        delta = _vnf_story_extension_delta(fast_parent["text"], event["text"], prefix, suffix)
        if delta is not None:
            event["extends"] = fast_parent["story_id"]
            event["append_text"] = delta
    if scope is not None and not scope.get("consumed"):
        scope["consumed"] = True
        scope["published_text"] = event["text"]
        parent = scope.get("parent")
        if parent is not None:
            delta = _vnf_extend_delta(event["text"], event.get("character"))
            # Outside display_say there is no native occurrence evidence.
            # Only a verified append can connect those callbacks.
            if delta is not None or parent.get("_say_serial"):
                event["extends"] = parent["story_id"]
            if delta is not None:
                event["append_text"] = delta

def _vnf_publish_story_event(event, fast_parent=None, nvl_entry=None, redraw_menu_serial=None):
    """Metadata failure may lose an edit hint, never the spoken line."""
    if nvl_entry is None:
        serial = (getattr(_vnf_runtime, "say_owner", None) or {}).get("serial")
    else:
        # A watcher can drain an unowned page row during an unrelated
        # display_say. A missing receipt must stay unowned in that case.
        serial = _vnf_nvl_row_say_serial(nvl_entry)
    try:
        _vnf_story_edit_metadata(event, fast_parent, allow_edit=nvl_entry is None or serial is not None)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        event.pop("extends", None)
        event.pop("append_text", None)
    if event.get("append_text") == "":
        # No new story row, but a further extend still owns this base.
        previous = getattr(_vnf_runtime, "last_story", None)
        if previous and previous[1].get("story_id") == event.get("extends"):
            previous[1]["_say_serial"] = serial
            previous[1]["_redraw_menu_serial"] = redraw_menu_serial
            if fast_parent is not None:
                previous[1].pop("_visual_change", None)
        return
    _vnf_client.push_event(event)
    if event.get("story_id"):
        # This records what the player saw, not the mutable native history.
        # The formatter verifies both identity and text before replacing it.
        _vnf_runtime.last_story = (_vnf_runtime.timeline_serial, _VNF_NATIVE_DICT_TYPE(
            event, _say_serial=serial, _redraw_menu_serial=redraw_menu_serial))
        # Visual order follows displayed lines across title boundaries.
        # A load explicitly clears this identity with its abandoned story.
        _vnf_client._visual_last_story_id = event["story_id"]

def _vnf_menu_redisplay_statement():
    """A menu caption Say is a separate statement immediately before Menu."""
    if _vnf_executing_menu_statement():
        return True
    try:
        node = renpy.game.script.lookup(renpy.game.context().current)
        successor = getattr(node, "next", None)
        # SDK6 wraps each translated Say in an EndTranslate boundary.
        # Skip only that engine-owned boundary, never another story node.
        end_translate = getattr(renpy.ast, "EndTranslate", None)
        if end_translate is not None and isinstance(successor, end_translate):
            successor = successor.next
        source = node
        translator = getattr(renpy.game.script, "translator", None)
        identifier = getattr(renpy.game.context(), "translate_identifier", None)
        original = getattr(translator, "default_translates", {}).get(identifier)
        if original is not None:
            after = getattr(original, "after", None) or getattr(original, "next", None)
            if end_translate is not None and isinstance(after, end_translate):
                after = after.next
            candidates = ([original] if isinstance(original, renpy.ast.Say) else
                          [item for item in getattr(original, "block", ())
                           if isinstance(item, renpy.ast.Say)])
            if after is successor and len(candidates) == 1:
                # Translated Say lives in tl/<language>, but the native
                # translation chain identifies its original menu caption.
                source = candidates[0]
        return (isinstance(node, renpy.ast.Say)
                and getattr(node, "interact", True) is False
                and isinstance(successor, renpy.ast.Menu)
                # The parser places a caption's Say before its Menu in
                # execution order, but its source is inside that Menu
                # (SDK6 assigns the caption the Menu header's own line).
                # A standalone nointeract Say before the header is a new
                # occurrence even if its text repeats the previous line.
                and getattr(source, "filename", None) is not None
                and source.filename == getattr(successor, "filename", None)
                and getattr(source, "linenumber", 0) >= getattr(successor, "linenumber", 0))
    except Exception:
        return False

def _vnf_wrap_extend(original):
    def before(state, *args, **kwargs):
        # A rewind can replay extend before do_add or the next interaction.
        # Baseline the restored page before the legacy drain sees its rows.
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        # A legacy NVL row may still be queued when do_extend removes it.
        _vnf_flush_nvl_entries("before_extend")
        context = renpy.game.context()
        timeline = _vnf_runtime.timeline_serial
        previous_story = getattr(_vnf_runtime, "last_story", None)
        parent = previous_story[1] if previous_story and previous_story[0] == timeline else None
        # Fast skip can leave display_say before any callback. Empty NVL
        # statements likewise have no row. Keep the visual anchor intact,
        # but never attach their continuation to an earlier occurrence.
        if parent is not None and (not parent.get("text") or
                parent.get("_say_serial") != getattr(_vnf_runtime, "say_serial", None)
                or not getattr(_vnf_runtime, "say_scripted", True)):
            parent = None
        state["previous"] = getattr(_vnf_runtime, "extend_scope", None)
        state["scope"] = _VNF_NATIVE_DICT_TYPE(context=context, timeline=timeline,
                                               parent=parent, consumed=False)
        _vnf_runtime.extend_scope = state["scope"]
    def after(state, result):
        _vnf_flush_nvl_entries("after_extend")
    def cleanup(state):
        if "scope" in state and getattr(_vnf_runtime, "extend_scope", None) is state["scope"]:
            _vnf_runtime.extend_scope = state["previous"]
    return _VNFPublicCallable(
        _vnf_wrap_engine_call(original, before, after, cleanup, scoped=True), "extend", original)

def _vnf_wrap_display_say(original, public_name="renpy.display_say"):
    """Expose the engine's actual say arguments during its callbacks.

    Script Say nodes update _last_say_*, Python Character calls do not.
    Both ADV and NVL enter display_say with resolved who/what on 6/7/8.
    Keep the scope on the runtime module and restore it on every unwind,
    including nested dialogue and engine control-flow exceptions.
    """
    runtime = _vnf_runtime
    def before(state, who, what, *args, **kwargs):
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        interactive = kwargs.get("interact", args[1] if len(args) > 1 else True)
        interaction_type = kwargs.get("type", args[11] if len(args) > 11 else None)
        advance = kwargs.get("advance", args[15] if len(args) > 15 else True)
        multiple = kwargs.get("multiple", args[16] if len(args) > 16 else None)
        if multiple is not None:
            interactive = interactive and multiple[0] == multiple[1]
        state.update(previous=getattr(runtime, "display_say_payload", None),
                     previous_owner=getattr(runtime, "say_owner", None), hold=None)
        # Fast skip can stop on this unseen line inside display_say.
        # Keep the requested interaction, and let show_done prove it drew.
        # A skipped line must not consume a pending rewind hold.
        if interactive and getattr(getattr(renpy, "config", None), "skipping", None) != "fast":
            state["hold"] = _vnf_claim_rewind_hold()
        serial = getattr(_vnf_runtime, "say_serial", 0) + 1
        _vnf_runtime.say_serial = serial
        # A Python Character call displays a line without replacing the
        # scripted _last_say_what used by extend. It cannot be its base,
        # even when the two strings or their speakers happen to match. A
        # nested context shares _last_say_what, so its line can be the base.
        context = renpy.game.context()
        _vnf_runtime.say_scripted = False
        try:
            # A Python call to extend also updates _last_say_what. Only its
            # own replacement say can carry ownership into the next extend.
            extending = _vnf_extend_scope()
            extending = extending is not None and not extending.get("consumed")
            node = renpy.game.script.lookup(context.current)
            if (isinstance(node, renpy.ast.Say) and (extending or _vnf_say_recorded(node))
                    or extending and state["previous_owner"] is None):
                _vnf_runtime.say_scripted = True
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass  # An unknown statement cannot establish an extend parent.
        _vnf_claim_nvl_row_say(who, what, serial)
        state["owner"] = _vnf_runtime.say_owner = _VNF_NATIVE_DICT_TYPE(
            serial=serial, context=renpy.game.context(), interactive=bool(interactive),
            interaction_type=interaction_type, advance=bool(advance),
            text=what, shown=False, shown_serial=0, started=None, hold=state["hold"])
        _vnf_runtime.display_say_payload = (who, what)
    def after(state, result):
        if state:
            _vnf_release_rewind_hold(state.get("owner", {}).get("hold", state["hold"]))
    def cleanup(state):
        if state:
            try:
                _vnf_abandon_rewind_hold(state.get("owner", {}).get("hold", state["hold"]))
            finally:
                runtime.display_say_payload = state["previous"]
                runtime.say_owner = state["previous_owner"]
    def execute(*args, **kwargs):
        show_function = kwargs.get("show_function", args[2] if len(args) > 2 else None)
        if show_function is None:
            return original(*args, **kwargs)
        owner = getattr(runtime, "say_owner", None)
        drawn = []
        def show(*show_args, **show_kwargs):
            drawn.append(True)
            # A drawn line ends the rows a fast skip passed (see below).
            runtime.fast_skipped_rows = None
            result = show_function(*show_args, **show_kwargs)
            # SDK6 returns Text; newer SDKs may return its screen/id/layer.
            # Retain that native owner, never compare authored raw strings
            # against custom-tag processing or predicted extend suffixes.
            if owner is not None:
                owner["widget"] = result
            return result
        if len(args) > 2:
            args = args[:2] + (show,) + args[3:]
        else:
            kwargs["show_function"] = show
        result = original(*args, **kwargs)
        # The engine's only early return: fast skip passes the line before
        # any callback. Not a published line; count it for one gap row.
        # An NVL row stays on the page; its row publisher skips it too.
        if (not drawn and vnf_player.enabled
                and getattr(getattr(renpy, "config", None), "skipping", None) == "fast"):
            _vnf_client.note_fast_skipped_line()
            skipped = getattr(runtime, "fast_skipped_rows", None) or _VNF_NATIVE_LIST_TYPE()
            skipped.extend(_vnf_nvl_fingerprint((
                (kwargs.get("who", args[0] if args else None),
                 kwargs.get("what", args[1] if len(args) > 1 else "")),)) or ())
            runtime.fast_skipped_rows = skipped
        return result
    display_say = _vnf_wrap_engine_call(execute, before, after, cleanup, scoped=True)
    return _VNFPublicCallable(display_say, public_name, original)

def _vnf_wrap_character_text(original):
    """Carry literal Character decoration through ADV and NVL callbacks.

    Never re-evaluate a game expression to guess the decoration. Dynamic
    patterns retain the conservative append behavior if proof is absent.
    """
    def before(state, character, what, *args, **kwargs):
        state["previous"] = getattr(_vnf_runtime, "character_text", None)
        values = (getattr(character, "what_prefix", ""), getattr(character, "what_suffix", ""))
        if _vnf_bi_all(isinstance(value, basestring) and "[" not in value for value in values):
            prefix, suffix = (_vnf_plain_text(value, allow=[]) for value in values)
            _vnf_runtime.character_text = (renpy.game.context(), _vnf_runtime.timeline_serial, prefix, suffix)
            translate = getattr(getattr(renpy, "translation", None), "translate_string", None)
            if translate is not None:
                translated = tuple(translate(value) for value in values)
                # Literal string-table lookup is side-effect free. Never
                # evaluate substitutions introduced by a translation.
                if _vnf_bi_all(isinstance(value, basestring) and "[" not in value for value in translated):
                    translated = tuple(_vnf_plain_text(value, allow=[]) for value in translated)
                    if translated != (prefix, suffix):
                        _vnf_runtime.character_text += translated
                # SDK6 and who_what_sub_compat=0 translate the combined
                # literal pattern, not its two affixes. Split only the one
                # known placeholder; never evaluate a translated expression.
                combined = translate(values[0] + "[[what]" + values[1])
                if isinstance(combined, basestring) and combined.count("[[what]") == 1:
                    affixes = tuple(combined.split("[[what]"))
                    if _vnf_bi_all("[" not in value for value in affixes):
                        _vnf_runtime.character_text += tuple(_vnf_plain_text(value, allow=[]) for value in affixes)
        else:
            _vnf_runtime.character_text = None
        state["installed"] = _vnf_runtime.character_text
    def after(state, result):
        # A callback-free NVL row needs the same decoration while its
        # occurrence is delivered; cleanup then restores the parent scope.
        _vnf_flush_nvl_entries("character_return")
    def cleanup(state):
        if "previous" in state and getattr(_vnf_runtime, "character_text", None) is state.get("installed"):
            _vnf_runtime.character_text = state["previous"]
    wrapped = _vnf_guard_hook(
        _vnf_wrap_engine_call(original, before, after, cleanup, scoped=True), original)
    # Bound-method pickles resolve this name on the Character instance.
    # The descriptor must remain loadable with or without the shim.
    wrapped.__name__ = original.__name__
    wrapped.__module__ = original.__module__
    if hasattr(original, "__qualname__"):
        wrapped.__qualname__ = original.__qualname__
    return wrapped

renpy.character.ADVCharacter.__call__ = _vnf_wrap_character_text(
    _vnf_save_original("ADVCharacter.__call__", renpy.character.ADVCharacter, "__call__"))

# ADV calls the character module's function; NVL uses its public alias.
# Persist originals so a full restart cannot stack wrappers.
_vnf_say_owners_seen = _VNF_NATIVE_SET_TYPE()
for _vnf_say_owner, _vnf_say_key in ((renpy.character, "character_display_say"),
                             (renpy, "public_display_say"),
                             (renpy.exports, "exports_display_say")):
    if _vnf_bi_id(_vnf_say_owner) in _vnf_say_owners_seen:
        continue
    _vnf_say_owners_seen.add(_vnf_bi_id(_vnf_say_owner))
    if _vnf_say_key not in _vnf_sys_mod._vnf_patch_originals:
        _vnf_sys_mod._vnf_patch_originals[_vnf_say_key] = _vnf_say_owner.display_say
    _vnf_say_owner.display_say = _vnf_wrap_display_say(
        _vnf_sys_mod._vnf_patch_originals[_vnf_say_key],
        "renpy.character.display_say" if _vnf_say_owner is renpy.character else "renpy.display_say")

def _vnf_wrap_slow_done_init(original):
    """Note whether the say segment about to be drawn waits for a click.

    display_say builds one SlowDone per segment with the engine's own
    DialogueTextTags delay: None waits for a click; {nw}, {w=N} and {p=N}
    segments carry a delay and end by themselves (6.99.12 through 8.5).
    It is built before the segment's show callback on 6.99 and after it
    on 7.4+, always before show_done marks the segment drawn.
    """
    def slow_done_init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        try:
            owner = getattr(_vnf_runtime, "say_owner", None)
            if owner is not None and owner["context"] is renpy.game.context():
                owner["segment_waits"] = getattr(self, "delay", 0) is None
        except Exception:
            pass
    slow_done_init._vnf_public_name = "renpy.character.SlowDone.__init__"
    slow_done_init._vnf_original = original
    return slow_done_init

if _vnf_bi_type(getattr(renpy.character, "SlowDone", None)) is _vnf_bi_type:
    renpy.character.SlowDone.__init__ = _vnf_wrap_slow_done_init(
        _vnf_save_original("SlowDone.__init__", renpy.character.SlowDone, "__init__"))

def _vnf_drawn_game_timer():
    """A game timer that will still fire, on the frame this interaction drew,
    and whose action may end the interaction: _vnf_timer_may_end, the rule
    the timed-choice hold uses. A Jump/Call/Return, a one-shot unreadable
    game action, or a cosmetic tick whose If() alternative ends it (the
    cookbook countdown) counts. Hide/Show/SetVariable timers and lists of
    them (a Notify toast, a HUD clock) and repeating Function polls (a
    music quantizer) do not. Our own pollers and adapter-exempt screens
    are not game timers.
    """
    frame = getattr(_vnf_runtime, "key_event_frame", None)
    timer_type = getattr(getattr(renpy.display, "behavior", None), "Timer", None)
    if (frame is None or timer_type is None or frame[1] is not renpy.game.context()
            or frame[2] != _vnf_runtime.timeline_serial):
        return False
    seen, pending = set(), [(frame[0], 0)]
    while pending:
        node, depth = pending.pop()
        if node is None or _vnf_screen_depth_exceeded(depth) or _vnf_bi_id(node) in seen:
            continue
        seen.add(_vnf_bi_id(node))
        if isinstance(node, timer_type) and not _vnf_internal_timer(node):
            state = getattr(node, "state", None)
            live = state is None or not state.started or state.next_event is not None
            if live:
                try:
                    ends = _vnf_timer_may_end(node)
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    ends = True
                if ends:
                    return True
        pending.extend((child, depth + 1) for child in _vnf_displayable_children(node))
    return False

def _vnf_line_awaits_click():
    """Positive evidence that the game waits for a click on what it drew.

    Either a presented say (not a menu or transition) that advances on a
    click and whose drawn segment has no {nw}/{w=N}/{p=N} delay, or an
    owned untimed, dismissable pause after story. Native skipping or a
    live game timer on the drawn frame moves on by itself. Unknown is False.
    """
    if getattr(renpy.config, "skipping", None):
        return False
    owner = _vnf_presented_say()
    if owner is not None:
        waits = owner.get("advance", True) and owner.get("segment_waits") is True
    else:
        try:
            pause = (_vnf_current_pause()
                     if renpy.exports.current_interact_type() == "pause"
                     and not getattr(renpy.game.interface, "trans_pause", False) else None)
        except Exception:
            return False
        waits = bool(pause is not None and not pause["hard"] and not _vnf_pause_ends_by_itself(pause)
                     and pause["dismiss_pause"] and getattr(renpy.store, "_dismiss_pause", True))
    return bool(waits) and not _vnf_drawn_game_timer()

def _vnf_wrap_empty_window(original, public_name="renpy.config.empty_window"):
    """Mark decoration calls before narrator prefixes obscure empty text."""
    def empty_window(*args, **kwargs):
        previous = getattr(_vnf_runtime, "drawing_empty_window", False)
        _vnf_runtime.drawing_empty_window = True
        try:
            return original(*args, **kwargs)
        finally:
            _vnf_runtime.drawing_empty_window = previous
    empty_window._vnf_empty_window_wrapper = True
    return _VNFPublicCallable(empty_window, public_name, original)

def _vnf_install_empty_window_guards():
    # Both hooks are engine-owned decoration paths. Ordinary game narrator
    # calls still run outside this scope. Repeated init must not stack wraps.
    for name in ("empty_window", "choice_empty_window"):
        original = getattr(renpy.config, name, None)
        if callable(original) and not getattr(original, "_vnf_empty_window_wrapper", False):
            _vnf_sys_mod._vnf_patch_originals["config_" + name] = original
            setattr(renpy.config, name, _vnf_wrap_empty_window(original, "renpy.config." + name))

_vnf_install_empty_window_guards()

def _vnf_character_callback(event, interact, **kwargs):
    """
    Called by Ren'Py for every character say statement.
    We capture on "begin" to push dialogue to the bridge.
    """
    if not vnf_player.enabled or getattr(_vnf_runtime, "drawing_empty_window", False):
        return

    _owner = getattr(_vnf_runtime, "say_owner", None)
    if _owner is not None and _owner["context"] is renpy.game.context():
        if event == "begin":
            _owner.pop("visual_story", None)
        if event in ("begin", "show", "end"):
            _owner["shown"] = False
        elif event == "show_done" and interact and _owner["interactive"]:
            if _owner.get("hold") is None:
                _owner["hold"] = _vnf_claim_rewind_hold()
            _owner["shown"] = True
            _owner["shown_serial"] += 1
            _owner["started"] = _vnf_clock()
            if getattr(vnf_player, "see_visuals", False) and _owner.get("visual_story"):
                _widget = _owner.get("widget")
                if isinstance(_widget, tuple) and len(_widget) == 3:
                    try:
                        _widget = renpy.display.screen.get_widget(*_widget)
                    except _VNF_CONTROL_EXCEPTIONS:
                        raise
                    except Exception:
                        _widget = None
                _vnf_runtime.visual_say = (_vnf_runtime.timeline_serial,
                    _owner["context"], _widget, _owner["visual_story"][1])

    if event != "begin":
        return

    # ADV says do not pass through NVLCharacter.do_add. Observe the
    # rollback edge here as the universal story-entry fallback; for NVL
    # the earlier do_add observation makes this idempotent.
    try:
        _vnf_engine_entry(_vnf_observe_rollback_resume)
    except Exception:
        pass

    # The display entry point already has evaluated names, prefixes and
    # interpolated text. Never replace an intentionally empty string with
    # the previous script statement's text.
    _display_payload = getattr(_vnf_runtime, "display_say_payload", None)
    if _display_payload is not None:
        who, what = _display_payload
    else:
        who, _what_fallback = _vnf_get_last_say()
        what = kwargs.get("what")
    if _display_payload is None and not what:
        what = _what_fallback
        # ast.Say records the source before exports.say applies legacy
        # percent interpolation. R7 callbacks omit ``what``; reproduce
        # that engine step only for the raw store fallback, never for an
        # already-rendered callback or scraped Text payload.
        try:
            if getattr(renpy.config, "old_substitutions", False):
                what = what % renpy.exports.tag_quoting_dict
        except Exception:
            pass

    if what is None or (not interact and what == ""):
        return

    # Narrator captions run under ast.Menu without updating _last_say_*.
    # The display scope supplies their real text even on Ren'Py 6/7.
    # Only fall back to callback evidence when a custom display path
    # bypasses display_say; do not attribute its stale store speaker to
    # the narrator. A named Python character retains its own speaker.
    _menu_caption = False
    if (not interact) and _vnf_executing_menu_statement():
        try:
            _own_what = what if _display_payload is not None else kwargs.get("what")
            _has_own_what = (
                _own_what is not None and _vnf_text(_own_what) != "")
        except Exception:
            _has_own_what = False
        if _has_own_what and (_display_payload is None or who is None):
            _menu_caption = True
            who = None

    # Resolve who to a display name.
    what = _vnf_text(what)
    dialogue_markup = []
    if _display_payload is not None:
        # Character.prefix_suffix already interpolated both values.
        # Repeating substitution would turn literal [[name] into data.
        who_name = (_vnf_plain_text(_vnf_text(who), allow=[])
                    if who is not None else None)
        clean_what = _vnf_plain_text(what, allow=[], dialogue=True, dialogue_markup=dialogue_markup)
    else:
        who_name = _vnf_character_display_name(who)
        clean_what = _vnf_clean_event_text(what, dialogue_markup=dialogue_markup)
    if not who_name and who is not None:
        who_name = _vnf_alt_speaker_name(
            who if _display_payload is not None else getattr(who, "name", None))

    # Detect NVL vs ADV mode for the event.
    is_nvl = False
    try:
        # Ren'Py passes the Character's display ``type`` to every callback.
        # Character(kind=nvl) also copies type="nvl" into display_args; it
        # does not retain a ``kind`` attribute.  Do not infer ownership from
        # mode alone: an ADV Character may use mode="nvl" without producing
        # an nvl_list row for the fallback watcher to claim.
        char_type = kwargs.get("type")
        type_known = char_type is not None
        if _vnf_text(char_type).lower() == "nvl":
            is_nvl = True
        # Only the raw fallback identifies a Character expression. A
        # display payload's speaker is already rendered, even with type=None.
        if not type_known and who is not None and _display_payload is None:
            char = renpy.python.py_eval(who) if isinstance(who, basestring) else who
            display_args = getattr(char, "display_args", None)
            if display_args is not None:
                try:
                    char_type = display_args.get("type")
                except Exception:
                    char_type = None
                type_known = char_type is not None
            if _vnf_text(char_type).lower() == "nvl":
                is_nvl = True
            char_kind = getattr(char, "kind", None)
            if not type_known and not is_nvl and char_kind is not None:
                kind_name = getattr(char_kind, "name", None) or _vnf_text(char_kind)
                if "nvl" in _vnf_text(kind_name).lower():
                    is_nvl = True
        # Last-resort compatibility fallback for engines which provide no
        # callback/display type.  Known 6.x, 7.x, and 8.x engines do.
        if not type_known and not is_nvl:
            current_mode = getattr(renpy.store, "_mode", None)
            if current_mode == "nvl":
                is_nvl = True
    except Exception:
        pass

    if is_nvl:
        clean_what = clean_what.strip()
        if not clean_what:
            return
    # ADV deliberately preserves Ren'Py's exact callback payload,
    # including outer whitespace and whitespace-only says. Such says can
    # be presentation/window-control beats; changing this contract would
    # make upgraded transcripts silently differ from the played script.

    # Track last narration for pacing delay calculations.
    _delta = _vnf_extend_delta(clean_what, who_name)
    _fast_parent = None
    if _delta is None:
        try:
            _fast_parent = _vnf_fast_continuation_parent(
                dialogue_markup[0] if dialogue_markup else None, clean_what,
                _vnf_stringify(who_name) if who_name else None,
                "nvl" if is_nvl else "adv")
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            _fast_parent = None  # No proof: publish the whole line.
        if _fast_parent is not None:
            _delta = _vnf_story_extension_delta(
                _fast_parent["text"], clean_what, *_vnf_story_decoration(clean_what))
    _vnf_runtime.last_say_text = clean_what if _delta is None else _delta
    if _owner is not None and _owner["context"] is renpy.game.context():
        _owner["pacing_text"] = _vnf_runtime.last_say_text

    if who_name:
        ev = dict(type="dialogue",
                  character=_vnf_stringify(who_name),
                  text=clean_what,
                  mode="nvl" if is_nvl else "adv")
    else:
        ev = dict(type="narration", text=clean_what, mode="nvl" if is_nvl else "adv")
        if _menu_caption:
            # Marks the line as the menu's own prompt text rather
            # than ordinary narration (diagnostics / formatters).
            ev["menu_caption"] = True

    # Completed advances own the next story event in their native
    # context, even when a slow frame delays it. Mouse activity alone
    # cannot turn that known transition into a player click.
    _was_shim_advanced = _vnf_take_shim_advance()
    _afm_on = False
    try:
        _afm_on = bool(_vnf_native_afm_plays())
    except Exception:
        pass
    _shim_age = (_vnf_clock() - _vnf_runtime._vnf_last_shim_action_time
                 if _vnf_runtime._vnf_last_shim_action_time is not None else 0.0)
    if (_shim_age > 1.0 and _vnf_runtime._vnf_last_shim_action_time is not None
            and _vnf_mouse.is_user_active()
            and not _was_shim_advanced
            and not _afm_on):
        ev["user_initiated"] = True

    # Dedup: when Ren'Py re-displays the last say as menu context,
    # the callback fires again with interact=False and identical text.
    # Suppress the duplicate — the menu will follow immediately.
    _dedup_key = (_vnf_stringify(who_name) if who_name else None,
                  clean_what)
    if (is_nvl
            and _vnf_claim_nvl_prepublished_callback_event(ev, who)):
        _vnf_last_dialogue_push[0] = _dedup_key[0]
        _vnf_last_dialogue_push[1] = _dedup_key[1]
        _vnf_last_dialogue_push[2] = _vnf_time.time()
        # Since 6.99.13, do_done persists the row after this callback; let
        # the forward ledger consume that page occurrence too. Older 6.x
        # already persisted it in do_add, so noting here would leave stale
        # ownership capable of claiming a later identical fallback.
        _persists_on_done = True
        try:
            _parsed_version = _vnf_renpy_version
            _persists_on_done = (
                not _parsed_version
                or _parsed_version == (0,)
                or _parsed_version >= (6, 99, 13))
        except Exception:
            pass
        if _persists_on_done:
            _vnf_note_nvl_callback_event(ev, who)
        _vnf_log(u"[NVL] suppressed boundary-owned callback: {}: {}".format(
            who_name or "Narrator", clean_what[:60]))
        return
    if (vnf_player.dialogue_dedup and not interact and _vnf_extend_scope() is None
            and _vnf_menu_redisplay_statement()):
        if (_vnf_last_dialogue_push[0] == _dedup_key[0]
                and _vnf_last_dialogue_push[1] == _dedup_key[1]):
            _vnf_log(u"[dedup] suppressed menu-context re-display: {}: {}".format(
                who_name or "Narrator", clean_what[:60]))
            # NVLCharacter.do_add runs before this callback and records
            # the re-display in nvl_list even though it is not a new
            # story occurrence. Give that fallback row an owner so its
            # delivery cannot depend on watcher timing.
            if is_nvl:
                _vnf_note_nvl_callback_event(ev, who)
            return
    # Always track the last push for dedup comparison.
    _vnf_last_dialogue_push[0] = _dedup_key[0]
    _vnf_last_dialogue_push[1] = _dedup_key[1]
    _vnf_last_dialogue_push[2] = _vnf_time.time()

    _vnf_log(u"{}{}: {}".format("[NVL] " if is_nvl else "", who_name or "Narrator", clean_what[:80]))
    if _menu_caption:
        _vnf_stage_menu_caption(ev)
    else:
        _redraw_menu_serial = None
        if not is_nvl:
            try:
                # The engine handles escaped tags and {fast} cancelling
                # an earlier {nw}. Failure to parse keeps both lines.
                if not interact or ("{nw" in what and renpy.character.DialogueTextTags(what).no_wait):
                    _redraw_menu_serial = getattr(_vnf_runtime, "menu_serial", 0)
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass
        _vnf_publish_story_event(ev, _fast_parent, redraw_menu_serial=_redraw_menu_serial)
        if (not is_nvl and ev.get("story_id") and ev.get("append_text") != ""
                and _owner is not None
                and _owner["context"] is renpy.game.context()):
            _owner["visual_story"] = (_vnf_runtime.timeline_serial, ev["story_id"])
    if is_nvl:
        _vnf_note_nvl_callback_event(ev, who)

    # When dialogue auto-advances (interact=False), reset scrape
    # hash so subsequent scrapes see fresh state.  Don't push a
    # separate screen_content — the dialogue event already covers it.
    if not interact:
        _vnf_runtime._vnf_last_visible_scrape_hash = None
        _vnf_last_scrape_text_pairs[:] = []
        _vnf_forget_prompt_showings()

# Register the callback.
_vnf_character_callback = _vnf_observer_hook(_vnf_character_callback)
_vnf_register_engine_callback("all_character_callbacks", _vnf_character_callback)

# -------------------------------------------------------------------------
# 1a-2. Exception Handler Hook
# -------------------------------------------------------------------------
# Ren'Py's exception screen runs in a separate context, invisible to the
# scraper.  Hook config.exception_handler to set a flag that the scraper
# checks on each cycle.

_vnf_original_exception_handler = None

def _vnf_call_exception_handler(handler, args):
    # Match the engine's 8.4+ compatibility dispatch before calling game
    # code. A TypeError from inside the handler must never cause a retry.
    if len(args) == 1:
        import inspect as _exception_inspect
        _signature = getattr(_exception_inspect, "signature", None)
        if _signature is not None:
            try:
                _signature(handler).bind(*args)
            except TypeError:
                return handler(*args[0])
    return handler(*args)

def _vnf_observe_exception(*args):
    """Hook that fires when Ren'Py catches an exception.

    Ren'Py 7: called as (short, full, traceback_fn) — 3 args.
    Ren'Py 8.4+: called as (traceback_exception,) — 1 arg.
    """
    _vnf_exception.exception_flag = True  # was _vnf_scrape_visible_screens._exception_flag
    _vnf_mouse.sync()
    # A rethrown form error can include the submitted value in both
    # SDK signatures. Do not stringify it, even for the local log.
    if getattr(_vnf_exception, "masked_callback", False):
        _vnf_exception.masked_callback = False
        _desc = "The action on the masked form did not complete."
    elif len(args) == 1:
        _kind = getattr(args[0], "exc_type_str", None)
        _desc = ((_vnf_text(_kind) + ": ") if _kind else "") + _vnf_text(args[0])
        _desc = _desc[:200]
    else:
        _desc = _vnf_text(args[0])[:200] if args else "unknown"
    _vnf_log("Exception handler fired: %s" % _desc)
    # Write to a dedicated file for reliable detection.
    try:
        import datetime as _dt
        _vnf_append_anomaly_log("[%s] EXCEPTION: %s\n" % (_dt.datetime.now().isoformat(), _desc))
    except Exception:
        pass
    # Fire anomaly — use _vnf_fire_anomaly which tries sync push.
    # If HTTP push fails (bridge thread blocked during exception),
    # also write directly to the bridge's event buffer via the
    # internal API (bypassing HTTP).
    _anomaly_ev = {
        "type": "renpy_exception",
        "message": "Ren'Py exception: %s" % _desc,
    }
    try:
        _vnf_fire_anomaly(_anomaly_ev)
    except Exception:
        pass
    # Also write anomaly to the anomaly log with push result.
    try:
        import datetime as _dt2
        _vnf_append_anomaly_log("[%s] PUSH ATTEMPTED\n" % _dt2.datetime.now().isoformat())
    except Exception:
        pass
def _vnf_exception_handler(*args):
    _vnf_engine_entry(_vnf_observe_exception, *args)
    # Call original handler outside the observer boundary.
    if _vnf_original_exception_handler:
        return _vnf_call_exception_handler(_vnf_original_exception_handler, args)
    return False  # False = show default exception screen.

def _vnf_exception_passthrough(*args):
    if _vnf_original_exception_handler:
        return _vnf_call_exception_handler(_vnf_original_exception_handler, args)
    return False

_vnf_exception_handler = _VNFPublicCallable(
    _vnf_exception_handler, "renpy.config.exception_handler", _vnf_exception_passthrough)
# Ren'Py added this hook in 7.3.5. An existing None is a supported
# hook with no game callback. Leave an absent hook alone.
if not _vnf_is_renpy6 and hasattr(renpy.config, "exception_handler"):
    _vnf_original_exception_handler = _vnf_save_original(
        "exception_handler", renpy.config, "exception_handler")
    renpy.config.exception_handler = _vnf_exception_handler

# -------------------------------------------------------------------------
# NVL List Watcher -- fallback for builds where character callbacks
#     don't fire for NVL characters. Polls nvl_list and pushes
#     dialogue/narration events for any that the callback missed.
# -------------------------------------------------------------------------

_vnf_nvl_watch_last_len = _VNF_NATIVE_LIST_TYPE([0])
_vnf_nvl_watch_first_fp = _VNF_NATIVE_LIST_TYPE([None])  # semantic page snapshot for in-place changes
def _vnf_prepare_nvl_entry_queue():
    """Return the native tracker queue and whether this is a re-init."""
    _existing = getattr(_vnf_sys_mod, "_vnf_nvl_entries_since_watch", None)
    _queue_exists = _vnf_bi_type(_existing) is _VNF_NATIVE_LIST_TYPE
    _reloaded = bool(
        _queue_exists
        or hasattr(_vnf_sys_mod, "_vnf_nvl_added_since_watch")
        or hasattr(_vnf_sys_mod, "_vnf_nvl_tracker_wrapper")
        or hasattr(_vnf_sys_mod, "_vnf_nvl_tracker_class")
        or hasattr(_vnf_sys_mod, "_vnf_nvl_done_tracker_wrapper")
        or hasattr(_vnf_sys_mod, "_vnf_nvl_done_tracker_class"))
    if not _queue_exists:
        _existing = _VNF_NATIVE_LIST_TYPE()
        _vnf_sys_mod._vnf_nvl_entries_since_watch = _existing
    else:
        # Callback ownership is interaction-local and does not survive a
        # Shift+R re-init. Drop its paired pending entries; the watcher is
        # baselined below so the visible page is not replayed either.
        _existing[:] = []
    return _existing, _reloaded

(_vnf_nvl_entries_since_watch,
 _vnf_nvl_tracker_reloaded) = _vnf_prepare_nvl_entry_queue()
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_added_since_watch")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_added_since_watch)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_added_since_watch = _VNF_NATIVE_LIST_TYPE((0,))
_vnf_nvl_added_since_watch = _vnf_sys_mod._vnf_nvl_added_since_watch
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_tracker_page_fp")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_tracker_page_fp)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_tracker_page_fp = _VNF_NATIVE_LIST_TYPE((None,))
else:
    _vnf_sys_mod._vnf_nvl_tracker_page_fp[0] = None
_vnf_nvl_tracker_page_fp = _vnf_sys_mod._vnf_nvl_tracker_page_fp
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_done_tracker_depth")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_done_tracker_depth)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_done_tracker_depth = _VNF_NATIVE_LIST_TYPE((0,))
else:
    _vnf_sys_mod._vnf_nvl_done_tracker_depth[0] = 0
_vnf_nvl_done_tracker_depth = _vnf_sys_mod._vnf_nvl_done_tracker_depth
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_add_merge_suppressed")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_add_merge_suppressed)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_add_merge_suppressed = (
        _VNF_NATIVE_LIST_TYPE((0,)))
else:
    _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] = 0
_vnf_nvl_add_merge_suppressed = (
    _vnf_sys_mod._vnf_nvl_add_merge_suppressed)
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_active_legacy_adds")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_active_legacy_adds)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_active_legacy_adds = _VNF_NATIVE_LIST_TYPE()
else:
    _vnf_sys_mod._vnf_nvl_active_legacy_adds[:] = []
_vnf_nvl_active_legacy_adds = (
    _vnf_sys_mod._vnf_nvl_active_legacy_adds)
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_current_adds_during_legacy")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_current_adds_during_legacy)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_current_adds_during_legacy = (
        _VNF_NATIVE_LIST_TYPE())
else:
    _vnf_sys_mod._vnf_nvl_current_adds_during_legacy[:] = []
_vnf_nvl_current_adds_during_legacy = (
    _vnf_sys_mod._vnf_nvl_current_adds_during_legacy)
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_capture_reset_epoch")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_capture_reset_epoch)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_capture_reset_epoch = (
        _VNF_NATIVE_LIST_TYPE((0,)))
_vnf_nvl_capture_reset_epoch = (
    _vnf_sys_mod._vnf_nvl_capture_reset_epoch)
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_recorded_adds_pending_done")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_recorded_adds_pending_done)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done = (
        _VNF_NATIVE_LIST_TYPE())
else:
    _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done[:] = []
_vnf_nvl_recorded_adds_pending_done = (
    _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done)
if (not hasattr(_vnf_sys_mod, "_vnf_nvl_done_in_progress_entries")
        or _vnf_bi_type(_vnf_sys_mod._vnf_nvl_done_in_progress_entries)
        is not _VNF_NATIVE_LIST_TYPE):
    _vnf_sys_mod._vnf_nvl_done_in_progress_entries = (
        _VNF_NATIVE_LIST_TYPE())
else:
    _vnf_sys_mod._vnf_nvl_done_in_progress_entries[:] = []
_vnf_nvl_done_in_progress_entries = (
    _vnf_sys_mod._vnf_nvl_done_in_progress_entries)

def _vnf_await_nvl_row_say(row):
    """Let the next display_say, and no later one, own this queued row."""
    _receipts = [
        _receipt for _receipt in getattr(_vnf_runtime, "nvl_row_says", None) or ()
        if _vnf_bi_any(_receipt["row"] is _entry for _entry in
                       _vnf_sys_mod._vnf_nvl_entries_since_watch)]
    _receipts.append(_VNF_NATIVE_DICT_TYPE(row=row, serial=None, open=True))
    _vnf_runtime.nvl_row_says = _VNF_NATIVE_LIST_TYPE(_receipts)

def _vnf_claim_nvl_row_say(who, what, serial):
    """Native do_add runs just before its display_say, with the same text."""
    _receipts = getattr(_vnf_runtime, "nvl_row_says", None)
    if _receipts and _receipts[-1]["open"]:
        _receipts[-1]["open"] = False
        if _receipts[-1]["row"] == (who, what):
            _receipts[-1]["serial"] = serial

def _vnf_nvl_row_say_serial(row):
    """The say that queued this exact row; a row added by a screen has none."""
    for _receipt in getattr(_vnf_runtime, "nvl_row_says", None) or ():
        if _receipt["row"] is row:
            return _receipt["serial"]
    return None

def _vnf_install_nvl_add_tracker():
    """Track NVL occurrences before display, independent of callbacks."""
    # v5 existed in development builds before the era-aware wrapper was
    # committed. Keep the number monotonic so Shift+R upgrades those too.
    _tracker_version = 10
    _state_list_type = _vnf_bi_type(_vnf_sys_mod._vnf_nvl_added_since_watch)
    if not hasattr(_vnf_sys_mod, "_vnf_nvl_recorded_adds_pending_done"):
        _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done = _state_list_type()
    if not hasattr(_vnf_sys_mod, "_vnf_nvl_add_merge_suppressed"):
        _vnf_sys_mod._vnf_nvl_add_merge_suppressed = _state_list_type((0,))
    if not hasattr(_vnf_sys_mod, "_vnf_nvl_active_legacy_adds"):
        _vnf_sys_mod._vnf_nvl_active_legacy_adds = _state_list_type()
    if not hasattr(_vnf_sys_mod, "_vnf_nvl_current_adds_during_legacy"):
        _vnf_sys_mod._vnf_nvl_current_adds_during_legacy = _state_list_type()
    if not hasattr(_vnf_sys_mod, "_vnf_nvl_capture_reset_epoch"):
        _vnf_sys_mod._vnf_nvl_capture_reset_epoch = _state_list_type((0,))
    try:
        _nvl_class = renpy.store.NVLCharacter
        _current = _nvl_class.do_add
    except Exception:
        return
    if getattr(_current, "_vnf_owned_nvl_add_tracker", False):
        if (getattr(_current, "_vnf_nvl_tracker_version", None)
                == _tracker_version):
            _vnf_sys_mod._vnf_nvl_tracker_class = _nvl_class
            _vnf_sys_mod._vnf_nvl_tracker_wrapper = _current
            return
        # Upgrade an older owned wrapper without stacking its counter.
        _current = getattr(
            _current, "_vnf_original_nvl_add", _current)
    # A game/mod may cooperatively wrap our tracker after init. On reload,
    # do not wrap that outer function again: it still delegates through the
    # recorded tracker, while stacking ours would double-count. If a mod
    # replaces it without delegation, tracking degrades to the conservative
    # capped-page replay rather than risking a silent drop.
    _tracked_class = getattr(_vnf_sys_mod, "_vnf_nvl_tracker_class", None)
    _tracked_wrapper = getattr(
        _vnf_sys_mod, "_vnf_nvl_tracker_wrapper", None)
    if (_tracked_class is not None
            and getattr(_tracked_wrapper,
                        "_vnf_nvl_tracker_version", None)
            == _tracker_version):
        try:
            if issubclass(_nvl_class, _tracked_class):
                return
        except Exception:
            if _tracked_class is _nvl_class:
                return
    _legacy_counter_wrapper = bool(
        _tracked_wrapper is not None
        and getattr(_tracked_wrapper,
                    "_vnf_owned_nvl_add_tracker", False)
        and getattr(_tracked_wrapper,
                    "_vnf_nvl_tracker_version", None)
        != _tracker_version)
    _legacy_exact_wrapper = bool(
        _legacy_counter_wrapper
        and (getattr(_tracked_wrapper,
                     "_vnf_nvl_tracker_version", 0) or 0) >= 2)
    def _tracked_nvl_add(self, *args, **kwargs):
        # Rollback rebuilds the restored NVL row before the ordinary
        # interact/periodic observers necessarily run. Baseline that
        # restored page before pre-add capture can publish it as fresh;
        # ownership for this reconstructed occurrence is recorded below.
        try:
            _vnf_engine_entry(_vnf_observe_rollback_resume)
        except Exception:
            pass
        try:
            # Each do_add begins a new story occurrence. A callback which
            # did not arrive before this point must not let the prior
            # boundary claim this occurrence, including in a reentrant
            # cooperative wrapper while legacy suppression remains active.
            _vnf_nvl_prepublished_callbacks[:] = []
        except Exception:
            pass
        if vnf_player.enabled:
            try:
                # A custom screen may append directly to nvl_list between
                # ordinary do_add calls. Publish those rows before the
                # next callback so their story order is retained.
                _vnf_capture_untracked_nvl_delta("pre-add", True)
                # A nested say shares the outer display's temporary page.
                # Count the outer row as part of the baseline while the
                # child runs, without letting its do_done consume the
                # parent's receipt (even for the same speaker and words).
                outer = getattr(_vnf_runtime, "nvl_display", None)
                if outer is not None and not outer["nested"]:
                    outer["nested"] = True
                    _vnf_claim_recorded_nvl_add(outer["character"], outer["args"])
                    page = _vnf_nvl_fingerprint(getattr(renpy.store, "nvl_list", None))
                    _vnf_nvl_tracker_page_fp[0] = _vnf_nvl_watch_first_fp[0] = page
                    _vnf_nvl_watch_last_len[0] = len(page or ())
            except Exception:
                pass
        try:
            _before_page = _vnf_nvl_tracker_page_fp[0]
        except Exception:
            _before_page = None
        _target = ((args[0], args[1]) if len(args) >= 2 else None)
        _before_counter = _vnf_sys_mod._vnf_nvl_added_since_watch[0]
        _before_reset_epoch = (
            _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0])
        _before_entry_matches = 0
        if _legacy_exact_wrapper and _target is not None:
            _before_entry_matches = _vnf_bi_sum(
                1 for _entry in
                _vnf_sys_mod._vnf_nvl_entries_since_watch
                if _entry == _target)
        _nested_record_start = len(
            _vnf_sys_mod._vnf_nvl_current_adds_during_legacy)
        _active_legacy_add = None
        _legacy_completed = False
        _legacy_abandoned = False
        if _legacy_counter_wrapper:
            _active_record_type = _vnf_bi_type(
                _vnf_sys_mod._vnf_nvl_active_legacy_adds)
            _active_legacy_add = _active_record_type((
                _vnf_bi_id(self),
                args[0] if len(args) >= 1 else None,
                args[1] if len(args) >= 2 else None,
                False,
                _legacy_exact_wrapper,
                _before_entry_matches,
                _nested_record_start,
                _before_reset_epoch,
                False,
                _before_counter))
            _vnf_sys_mod._vnf_nvl_active_legacy_adds.append(
                _active_legacy_add)
            _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] += 1
        try:
            _result = _current(self, *args, **kwargs)
        finally:
            if _legacy_counter_wrapper:
                try:
                    # Preserve nested calls through this tracker while
                    # removing exactly one bookkeeping record made by the
                    # legacy wrapper around this call. This cleanup belongs
                    # in finally because a cooperative outer wrapper may
                    # raise after the legacy tracker has already returned.
                    _nested_records = (
                        _vnf_sys_mod._vnf_nvl_current_adds_during_legacy[
                            _nested_record_start:])
                    _current_reset_epoch = (
                        _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0])
                    _current_nested_records = [
                        _record for _record in _nested_records
                        if (len(_record) >= 4
                            and _record[3] == _current_reset_epoch)
                    ]
                    _reset_during_call = (
                        _current_reset_epoch != _before_reset_epoch)
                    if (_legacy_exact_wrapper
                            and _target is not None):
                        _nested_target_records = _vnf_bi_sum(
                            1 for _record in _current_nested_records
                            if len(_record) >= 3
                            and _record[1] == args[0]
                            and _record[2] == args[1])
                        _after_entry_matches = _vnf_bi_sum(
                            1 for _entry in
                            _vnf_sys_mod._vnf_nvl_entries_since_watch
                            if _entry == _target)
                        _legacy_recorded = (
                            _after_entry_matches
                            - (0 if _reset_during_call
                               else _before_entry_matches)
                            > _nested_target_records)
                    else:
                        _legacy_recorded = (
                            _vnf_sys_mod._vnf_nvl_added_since_watch[0]
                            - (0 if _reset_during_call
                               else _before_counter)
                            > len(_current_nested_records))
                    _boundary_published = bool(
                        _active_legacy_add is not None
                        and len(_active_legacy_add) >= 9
                        and _active_legacy_add[8])
                    _compensate_legacy = bool(
                        _legacy_recorded and not _boundary_published)
                    _legacy_completed = bool(
                        _compensate_legacy
                        and _active_legacy_add is not None
                        and _active_legacy_add[3])
                    _legacy_abandoned = bool(
                        _boundary_published
                        or (_reset_during_call and not _legacy_recorded))
                    if (_compensate_legacy
                            and _vnf_sys_mod._vnf_nvl_added_since_watch[0]
                            > 0):
                        _vnf_sys_mod._vnf_nvl_added_since_watch[0] -= 1
                    if (_compensate_legacy and _legacy_exact_wrapper
                            and _target is not None):
                        _entries = _vnf_sys_mod._vnf_nvl_entries_since_watch
                        for _index in range(
                                len(_entries) - 1, -1, -1):
                            if _entries[_index] == _target:
                                del _entries[_index]
                                break
                        _pending_entries = (
                            _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done)
                        _character_id = _vnf_bi_id(self)
                        for _index in range(
                                len(_pending_entries) - 1, -1, -1):
                            _pending = _pending_entries[_index]
                            if (len(_pending) >= 3
                                    and _pending[0] == _character_id
                                    and _pending[1] == args[0]
                                    and _pending[2] == args[1]):
                                del _pending_entries[_index]
                                break
                finally:
                    if _active_legacy_add is not None:
                        for _index in range(
                                len(_vnf_sys_mod._vnf_nvl_active_legacy_adds)
                                - 1, -1, -1):
                            if (_vnf_sys_mod._vnf_nvl_active_legacy_adds[
                                    _index] is _active_legacy_add):
                                del _vnf_sys_mod._vnf_nvl_active_legacy_adds[
                                    _index]
                                break
                    _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] = _vnf_bi_max(
                        0,
                        _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] - 1)
                    if (_vnf_sys_mod._vnf_nvl_add_merge_suppressed[0]
                            == 0):
                        _vnf_sys_mod._vnf_nvl_current_adds_during_legacy[
                            :] = []
        if _legacy_abandoned:
            return _result
        try:
            # Before 6.99.13, Ren'Py persists the say here. Newer engines
            # only prepare/evict, so an identical append there can only be
            # a custom row and must publish.
            try:
                _persists_in_add = _vnf_renpy_version < (6, 99, 13)
            except Exception:
                _persists_in_add = False
            _tracked_entry = (
                (args[0], args[1])
                if ((_persists_in_add or _legacy_completed)
                    and len(args) >= 2) else None)
            _merge_previous = (
                _vnf_nvl_tracker_page_fp[0]
                if _legacy_completed else _before_page)
            _vnf_merge_nvl_method_delta(
                _merge_previous,
                _vnf_nvl_fingerprint(
                    getattr(renpy.store, "nvl_list", None)),
                _tracked_entry, "post-add", vnf_player.enabled)
        except Exception:
            pass
        if vnf_player.enabled:
            _vnf_sys_mod._vnf_nvl_added_since_watch[0] += 1
            if len(args) >= 2:
                _row = (args[0], args[1])
                _vnf_sys_mod._vnf_nvl_entries_since_watch.append(_row)
                try:
                    _vnf_await_nvl_row_say(_row)
                except Exception:
                    pass
                if not _legacy_completed:
                    try:
                        # A character instance has at most one active NVL
                        # say. If a custom flow skipped do_done, its receipt
                        # must not claim a later interaction from the same
                        # character.
                        _character_id = _vnf_bi_id(self)
                        _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done[:] = [
                            _pending for _pending in
                            _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done
                            if _pending[0] != _character_id
                        ]
                        _vnf_sys_mod._vnf_nvl_recorded_adds_pending_done.append(
                            (_character_id, args[0], args[1], False))
                    except Exception:
                        pass
                try:
                    if (_vnf_sys_mod._vnf_nvl_add_merge_suppressed[0]
                            > 0):
                        _vnf_sys_mod._vnf_nvl_current_adds_during_legacy.append(
                            (_vnf_bi_id(self), args[0], args[1],
                             _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0],
                             bool(_persists_in_add or _legacy_completed)))
                except Exception:
                    pass
        return _result

    for _attribute in ("__name__", "__module__", "__qualname__"):
        if hasattr(_current, _attribute):
            setattr(_tracked_nvl_add, _attribute, getattr(_current, _attribute))
    _tracked_nvl_add._vnf_owned_nvl_add_tracker = True
    _tracked_nvl_add._vnf_nvl_tracker_version = _tracker_version
    _tracked_nvl_add._vnf_original_nvl_add = _current
    _nvl_class.do_add = _tracked_nvl_add
    _vnf_sys_mod._vnf_nvl_tracker_class = _nvl_class
    _vnf_sys_mod._vnf_nvl_tracker_wrapper = _tracked_nvl_add

_vnf_install_nvl_add_tracker()

def _vnf_install_nvl_done_tracker():
    """Advance the semantic page shadow after Ren'Py persists a row."""
    _tracker_version = 1
    try:
        _nvl_class = renpy.store.NVLCharacter
        _current = _nvl_class.do_done
    except Exception:
        return
    if getattr(_current, "_vnf_owned_nvl_done_tracker", False):
        if (getattr(_current, "_vnf_nvl_done_tracker_version", None)
                == _tracker_version):
            _vnf_sys_mod._vnf_nvl_done_tracker_class = _nvl_class
            _vnf_sys_mod._vnf_nvl_done_tracker_wrapper = _current
            return
        _current = getattr(
            _current, "_vnf_original_nvl_done", _current)
    def _tracked_nvl_done(self, *args, **kwargs):
        _outermost = (_vnf_nvl_done_tracker_depth[0] == 0)
        _recorded_add = False
        _in_progress_entry = None
        _vnf_nvl_done_tracker_depth[0] += 1
        try:
            if _outermost and vnf_player.enabled:
                try:
                    # Stock do_display pops its temporary row before
                    # entering do_done. Keep the receipt claimable, but do
                    # not let an older identical persistent row stand in
                    # for that vanished temporary occurrence.
                    _vnf_deactivate_recorded_nvl_display(self, args)
                    # Catch custom rows added between do_add and do_done
                    # before the ordinary row changes the persistent page.
                    _vnf_capture_untracked_nvl_delta("pre-done", True)
                except Exception:
                    pass
                try:
                    _recorded_add = _vnf_claim_recorded_nvl_add(
                        self, args)
                    if (_recorded_add
                            and _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0]
                            > 0
                            and len(args) >= 2):
                        for _active_add in _vnf_bi_reversed(
                                _vnf_sys_mod._vnf_nvl_active_legacy_adds):
                            if (len(_active_add) >= 4
                                    and _active_add[0] == _vnf_bi_id(self)
                                    and _active_add[1] == args[0]
                                    and _active_add[2] == args[1]):
                                _active_add[3] = True
                                break
                    if _recorded_add and len(args) >= 2:
                        _in_progress_entry = (
                            _vnf_bi_id(self), args[0], args[1], False)
                        _vnf_nvl_done_in_progress_entries.append(
                            _in_progress_entry)
                except Exception:
                    _recorded_add = False
            try:
                _before_page = _vnf_nvl_tracker_page_fp[0]
            except Exception:
                _before_page = None
            _result = _current(self, *args, **kwargs)
            if _outermost:
                try:
                    _in_progress_consumed = False
                    if _in_progress_entry is not None:
                        for _pending in (
                                _vnf_nvl_done_in_progress_entries):
                            if (_pending[:3]
                                    == _in_progress_entry[:3]):
                                _in_progress_consumed = bool(
                                    len(_pending) >= 4 and _pending[3])
                                break
                    _tracked_entry = (
                        (args[0], args[1])
                        if (_recorded_add
                            and not _in_progress_consumed) else None)
                    _merge_previous = (
                        _vnf_nvl_tracker_page_fp[0]
                        if _in_progress_consumed else _before_page)
                    _vnf_merge_nvl_method_delta(
                        _merge_previous,
                        _vnf_nvl_fingerprint(
                            getattr(renpy.store, "nvl_list", None)),
                        _tracked_entry, "post-done",
                        vnf_player.enabled)
                    if _recorded_add:
                        # The exact stream already owns this occurrence.
                        # Baseline its now-persistent page so a watcher
                        # that ran inside do_display cannot replay it.
                        _persistent_fp = _vnf_nvl_fingerprint(
                            getattr(renpy.store, "nvl_list", None))
                        _vnf_nvl_watch_first_fp[0] = _persistent_fp
                        _vnf_nvl_watch_last_len[0] = len(
                            _persistent_fp or ())
                except Exception:
                    pass
            return _result
        finally:
            if _in_progress_entry is not None:
                try:
                    for _index, _pending in enumerate(
                            _vnf_nvl_done_in_progress_entries):
                        if _pending[:3] == _in_progress_entry[:3]:
                            del _vnf_nvl_done_in_progress_entries[_index]
                            break
                except Exception:
                    pass
            _vnf_nvl_done_tracker_depth[0] = _vnf_bi_max(
                0, _vnf_nvl_done_tracker_depth[0] - 1)

    for _attribute in ("__name__", "__module__", "__qualname__"):
        if hasattr(_current, _attribute):
            setattr(_tracked_nvl_done, _attribute, getattr(_current, _attribute))
    _tracked_nvl_done._vnf_owned_nvl_done_tracker = True
    _tracked_nvl_done._vnf_nvl_done_tracker_version = _tracker_version
    _tracked_nvl_done._vnf_original_nvl_done = _current
    _nvl_class.do_done = _tracked_nvl_done
    _vnf_sys_mod._vnf_nvl_done_tracker_class = _nvl_class
    _vnf_sys_mod._vnf_nvl_done_tracker_wrapper = _tracked_nvl_done

_vnf_install_nvl_done_tracker()

def _vnf_install_nvl_display_tracker():
    """Temporary display ownership ends even when native display unwinds."""
    try:
        _cls = renpy.store.NVLCharacter
        _original = _cls.do_display
        _original = getattr(_original, "_vnf_original_nvl_display", _original)
    except Exception:
        return

    def _tracked_display(self, *args, **kwargs):
        _epoch = _vnf_nvl_capture_reset_epoch[0]
        _timeline = getattr(_vnf_runtime, "timeline_serial", None)
        _rollback_serial = getattr(_vnf_runtime, "rollback_serial", 0)
        _game = getattr(renpy, "game", None)
        _log = getattr(_game, "log", None)
        _completed = False
        _outer = getattr(_vnf_runtime, "nvl_display", None)
        _display = None
        if (vnf_player.enabled and _vnf_renpy_version >= (6, 99, 13) and len(args) >= 2
                and _vnf_nvl_recorded_adds_pending_done
                and _vnf_nvl_recorded_adds_pending_done[-1][0] == _vnf_bi_id(self)):
            _display = _VNF_NATIVE_DICT_TYPE(character=self, args=args[:2], nested=False)
            _vnf_runtime.nvl_display = _display
        try:
            _result = _original(self, *args, **kwargs)
            _completed = True
            return _result
        finally:
            try:
                if _display is not None and _vnf_runtime.nvl_display is _display:
                    _vnf_runtime.nvl_display = _outer
                    if (_completed and vnf_player.enabled
                            and (_display["nested"] or _epoch != _vnf_nvl_capture_reset_epoch[0])
                            and _timeline == getattr(_vnf_runtime, "timeline_serial", None)
                            and _rollback_serial == getattr(_vnf_runtime, "rollback_serial", 0)):
                        # A nested nvl clear retires the page, but the
                        # suspended call still persists its own row next.
                        _vnf_nvl_recorded_adds_pending_done.append(
                            (_vnf_bi_id(self), args[0], args[1], False))
                if (vnf_player.enabled and _epoch == _vnf_nvl_capture_reset_epoch[0]
                        and len(args) >= 2):
                    # Capture extra native rows while the temporary row is
                    # still excluded. A Jump/{done} can leave that row on
                    # the engine page; it is now persistent, already owned
                    # by do_add, and must no longer be stripped every tick.
                    if _completed:
                        _vnf_deactivate_recorded_nvl_display(self, args)
                    _same_timeline = (
                        _log is not None and _log is getattr(_game, "log", None)
                        # Native abnormal=False rollback restores the page
                        # without setting after_rollback on 7.5-8.3.
                        and _rollback_serial == getattr(_vnf_runtime, "rollback_serial", 0)
                        # interact clears after_rollback before input. A
                        # second rollback can set it True again: equality
                        # with its entry value is not timeline proof.
                        and not bool(getattr(_game, "after_rollback", False))
                        and not bool(getattr(
                            _vnf_sys_mod, "_vnf_rollback_pending", (False,))[0]))
                    if _completed or _same_timeline:
                        _vnf_capture_untracked_nvl_delta("post-display", True)
                    # Load/rollback may replace the store before our epoch
                    # observer runs. Only a same-timeline unwind (e.g. Jump)
                    # can publish direct rows before baselining the page.
                    _vnf_deactivate_recorded_nvl_display(self, args)
                    if not _completed:
                        _vnf_claim_recorded_nvl_add(self, args)
                    _fp = _vnf_strip_active_nvl_display_entries(
                        _vnf_nvl_fingerprint(renpy.store.nvl_list))
                    _vnf_nvl_tracker_page_fp[0] = _fp
                    _vnf_nvl_watch_first_fp[0] = _fp
                    _vnf_nvl_watch_last_len[0] = len(_fp or ())
            except Exception:
                pass  # Observation must never replace native control flow.

    for _attribute in ("__name__", "__module__", "__qualname__"):
        if hasattr(_original, _attribute):
            setattr(_tracked_display, _attribute, getattr(_original, _attribute))
    _tracked_display._vnf_original_nvl_display = _original
    _cls.do_display = _tracked_display

_vnf_install_nvl_display_tracker()

def _vnf_nvl_speaker_key(value):
    """Canonicalize display-only speaker decoration for matching."""
    _name = _vnf_stringify(value)
    if not _name:
        return None
    _name = _name.strip()  # NVL callbacks already supply display text.
    # Older NVL screens commonly apply who_prefix="[" and
    # who_suffix="]". Do not strip other punctuation: ``ARIA`` and
    # ``(ARIA)`` can be intentional, distinct display names.
    while _name.startswith("[") and _name.endswith("]"):
        _name = _name[1:-1].strip()
    return _name or None

def _vnf_nvl_event_key(ev):
    """Return the semantic occurrence key shared by both NVL paths."""
    _text = _vnf_stringify(ev.get("text") or "") or ""
    return (_vnf_nvl_speaker_key(ev.get("character")), _text.strip())

def _vnf_note_nvl_callback_event(ev, speaker_source=None, fallback=False):
    """Remember one NVL occurrence already emitted by the callback."""
    _name, _text = _vnf_nvl_event_key(ev)
    _source = (_vnf_stringify(speaker_source)
               if isinstance(speaker_source, basestring) else None)
    _record = (_name, _text, _source)
    _vnf_nvl_callback_occurrences.append(_record + (True,) if fallback else _record)

def _vnf_note_nvl_prepublished_callback(entry, origin, epoch):
    """Remember a fallback row delivered before its NVL callback."""
    _ev = _vnf_nvl_entry_event(entry)
    if _ev is None:
        return
    _name, _text = _vnf_nvl_event_key(_ev)
    for _marker in _vnf_nvl_prepublished_callbacks:
        if _marker[0] == origin and _marker[1] == epoch:
            return
    _vnf_nvl_prepublished_callbacks.append(
        (origin, epoch, _name, _text))

def _vnf_claim_nvl_prepublished_callback_event(
        ev, speaker_source=None):
    """Consume one callback whose occurrence was boundary-published."""
    if not _vnf_nvl_prepublished_callbacks:
        return False
    _callback_name, _callback_text = _vnf_nvl_event_key(ev)
    for _index, _marker in enumerate(
            _vnf_nvl_prepublished_callbacks):
        if _marker[3] != _callback_text:
            continue
        _same_speaker = (_marker[2] == _callback_name)
        if not _same_speaker:
            continue
        del _vnf_nvl_prepublished_callbacks[:_index + 1]
        return True
    return False

def _vnf_claim_nvl_callback_event(ev, include_fallback=True):
    """Consume the matching callback occurrence, preserving repeats."""
    if not _vnf_nvl_callback_occurrences:
        return False
    _fallback_name, _fallback_text = _vnf_nvl_event_key(ev)
    # The watcher/lifecycle drain owns this ledger alongside the pending
    # add stream. Never evict a live marker by count: a noninteractive NVL
    # burst may contain more than one page before the watcher runs.
    # Skip stale heads rather than poisoning later occurrences.
    for _index, _occurrence in enumerate(
            _vnf_nvl_callback_occurrences):
        if not include_fallback and len(_occurrence) > 3 and _occurrence[3]:
            continue
        _callback_name = _occurrence[0]
        _callback_text = _occurrence[1]
        if _callback_text != _fallback_text:
            continue
        _same_speaker = (_callback_name == _fallback_name)
        if not _same_speaker:
            continue
        # Both sources preserve story order. Any unmatched markers before
        # this occurrence belong to abandoned or already-observed rows;
        # retaining them could falsely claim a later repeated line.
        if include_fallback:
            del _vnf_nvl_callback_occurrences[:_index + 1]
        else:
            _vnf_nvl_callback_occurrences[:_index + 1] = [
                row for row in _vnf_nvl_callback_occurrences[:_index]
                if len(row) > 3 and row[3]]
        return True
    return False

def _vnf_nvl_entry_event(_nvl_entry):
    """Convert one Ren'Py nvl_list row to a bridge event."""
    if _nvl_entry is None:
        return None
    try:
        _nvl_who = _nvl_entry[0]
        _nvl_what = _nvl_entry[1] if len(_nvl_entry) > 1 else None
        if _nvl_what is None:
            return None
        _nvl_clean = _vnf_plain_text(_vnf_text(_nvl_what), allow=[], dialogue=True).strip()
        if not _nvl_clean:
            return None
        _nvl_name = _vnf_nvl_row_display_name(_nvl_who)
        if _nvl_name:
            _ev = dict(type="dialogue", character=_nvl_name,
                       text=_nvl_clean, mode="nvl")
        else:
            _ev = dict(type="narration", text=_nvl_clean, mode="nvl")
        return _ev
    except Exception:
        return None

def _vnf_publish_nvl_entry(_nvl_entry, source, include_fallback=True):
    """Publish one fallback row unless the callback owns its occurrence."""
    _skipped = getattr(_vnf_runtime, "fast_skipped_rows", None)
    if _skipped:
        # The engine's fast skip passed this row: the gap row tells it.
        _row = (_vnf_nvl_fingerprint((_nvl_entry,)) or (None,))[0]
        if _row in _skipped:
            _skipped.remove(_row)
            return False
    _ev = _vnf_nvl_entry_event(_nvl_entry)
    if _ev is None:
        return False
    if (_vnf_claim_nvl_callback_event(_ev) if include_fallback else
            _vnf_claim_nvl_callback_event(_ev, include_fallback=False)):
        _vnf_log(u"[NVL {}] callback-owned row: {}".format(
            source, _ev.get("text", "")[:80]))
        return False
    _vnf_log(u"[NVL {}] {}: {}".format(
        source, _ev.get("character") or "Narrator",
        _ev.get("text", "")[:80]))
    # A legacy row is drained after its say returned and restored the
    # owner. The next extend still replaces this row on the page.
    _vnf_publish_story_event(_ev, nvl_entry=_nvl_entry)
    return True

def _vnf_nvl_fingerprint(nvl):
    """Return a semantic fingerprint of the current page, or None.

    Ren'Py may reconstruct RevertableList row objects while preserving the
    same on-screen NVL page. Object identity would treat that reconstruction
    as an in-place clear and replay the full cumulative page. The complete
    row sequence is needed because a replacement page may retain its first
    line while changing later rows.
    """
    if not nvl:
        return None
    try:
        _rows = []
        for _e in nvl:
            if _e is None:
                _rows.append(("", ""))
                continue
            _who = _vnf_text(_e[0]) if len(_e) > 0 else ""
            _what = _vnf_text(_e[1]) if len(_e) > 1 else ""
            _rows.append((_who, _what))
        return tuple(_rows)
    except Exception:
        return None

def _vnf_nvl_delta_start(previous, current, delivered,
                         window_limit=None, added=0):
    """Return the first row that has not retained its prior occurrence."""
    if current is None:
        return 0
    if previous is None:
        return 0
    if added:
        # do_add runs once per NVL occurrence before display. It is the
        # authoritative answer for append, extend, capped head eviction,
        # and multiple occurrences between watcher ticks.
        return _vnf_bi_min(delivered, _vnf_bi_max(0, len(current) - added))
    if current == previous:
        return _vnf_bi_min(delivered, len(current))

    _limit = _vnf_bi_min(len(previous), len(current))
    _common = 0
    while _common < _limit and previous[_common] == current[_common]:
        _common += 1

    _at_window_limit = bool(
        window_limit and len(previous) >= window_limit
        and len(current) >= window_limit
        and len(previous) == len(current))
    if delivered >= len(previous) and _at_window_limit:
        # At a hard cap, semantic overlap cannot distinguish retained rows
        # from complete turnover with repeated prose. Without do_add
        # provenance, replay rather than risk skipping a new occurrence.
        _retained = 0
    else:
        _retained = _common
        if _common < len(previous):
            # A game that caps its own page (nvl_list.pop(0), a slice, a
            # do_add override) drops rows from the head: the old page's
            # suffix is the new page's prefix. Trust that only where
            # repeated prose cannot fake it: a pure trim (nothing new yet,
            # the pre-add capture), or a trim plus exactly one new row that
            # repeats none of the retained rows. Otherwise replay.
            for _k in range(_vnf_bi_min(len(previous), len(current)), 0, -1):
                if previous[len(previous) - _k:] == current[:_k]:
                    _extra = current[_k:]
                    if not _extra or (len(_extra) == 1 and _k >= 2
                                      and _extra[0] not in current[:_k]):
                        _retained = _vnf_bi_max(_retained, _k)
                    break
    # Never skip a row that the prior cursor had not delivered.
    return _vnf_bi_min(delivered, _retained)

def _vnf_filter_pending_nvl_display_entries(entries):
    """Remove temporary display rows already owned by the exact stream.

    Ren'Py temporarily appends an NVL row while ``do_display`` runs. Its
    periodic callback can observe that page between do_add and do_done.
    Suppress only occurrences backed by both an outstanding add receipt
    and the current exact batch; do_done remains the sole receipt consumer.
    """
    _exact_counts = {}
    for _tracked in _vnf_nvl_entries_since_watch:
        _event = _vnf_nvl_entry_event(_tracked)
        if _event is None:
            continue
        _key = _vnf_nvl_event_key(_event)
        _exact_counts[_key] = _exact_counts.get(_key, 0) + 1
    _candidates = {}
    for _index, _pending in enumerate(
            _vnf_nvl_recorded_adds_pending_done):
        _event = _vnf_nvl_entry_event((_pending[1], _pending[2]))
        if _event is None:
            continue
        _key = _vnf_nvl_event_key(_event)
        _active = bool(len(_pending) >= 4 and _pending[3])
        if not _active and not _exact_counts.get(_key, 0):
            continue
        if not _active:
            _exact_counts[_key] -= 1
        _candidates.setdefault(_key, []).append(_index)
    if not _candidates:
        return _VNF_NATIVE_LIST_TYPE(entries)
    _result = _VNF_NATIVE_LIST_TYPE()
    for _entry in entries:
        _event = _vnf_nvl_entry_event(_entry)
        _key = (_vnf_nvl_event_key(_event)
                if _event is not None else None)
        _matches = _candidates.get(_key, [])
        if _matches:
            _pending_index = _matches.pop(0)
            _pending = _vnf_nvl_recorded_adds_pending_done[
                _pending_index]
            if len(_pending) < 4 or not _pending[3]:
                _vnf_nvl_recorded_adds_pending_done[_pending_index] = (
                    _pending[0], _pending[1], _pending[2], True)
            continue
        _result.append(_entry)
    return _result

def _vnf_filter_in_progress_nvl_done_entries(entries):
    """Remove rows already owned by an outer do_done exact occurrence."""
    _candidates = {}
    for _index, _pending in enumerate(
            _vnf_nvl_done_in_progress_entries):
        if len(_pending) >= 4 and _pending[3]:
            continue
        _event = _vnf_nvl_entry_event((_pending[1], _pending[2]))
        if _event is None:
            continue
        _key = _vnf_nvl_event_key(_event)
        _candidates.setdefault(_key, []).append(_index)
    if not _candidates:
        return _VNF_NATIVE_LIST_TYPE(entries)
    _result = _VNF_NATIVE_LIST_TYPE()
    for _entry in entries:
        _event = _vnf_nvl_entry_event(_entry)
        _key = (_vnf_nvl_event_key(_event)
                if _event is not None else None)
        _matches = _candidates.get(_key, [])
        if _matches:
            _pending_index = _matches.pop(0)
            _pending = _vnf_nvl_done_in_progress_entries[
                _pending_index]
            _vnf_nvl_done_in_progress_entries[_pending_index] = (
                _pending[0], _pending[1], _pending[2], True)
            continue
        _result.append(_entry)
    return _result

def _vnf_strip_active_nvl_display_entries(entries):
    """Return the persistent page beneath active do_display rows."""
    _result = _VNF_NATIVE_LIST_TYPE(entries or ())
    for _index, _pending in enumerate(
            _vnf_nvl_recorded_adds_pending_done):
        if len(_pending) < 4 or not _pending[3]:
            continue
        _event = _vnf_nvl_entry_event((_pending[1], _pending[2]))
        _key = (_vnf_nvl_event_key(_event)
                if _event is not None else None)
        _matched = False
        for _entry_index in range(len(_result) - 1, -1, -1):
            _entry_event = _vnf_nvl_entry_event(_result[_entry_index])
            if (_entry_event is not None
                    and _vnf_nvl_event_key(_entry_event) == _key):
                del _result[_entry_index]
                _matched = True
                break
        if not _matched:
            _vnf_nvl_recorded_adds_pending_done[_index] = (
                _pending[0], _pending[1], _pending[2], False)
    return tuple(_result)

def _vnf_capture_untracked_nvl_delta(source, publish_now=False):
    """Merge direct nvl_list mutations with the exact do_add stream.

    Some custom NVL screens append rows without calling
    NVLCharacter.do_add. The tracker remains authoritative for calls it
    observes, while this semantic shadow contributes only page changes
    that occurred between those calls. Rows found before another do_add
    are published immediately to preserve chronology; trailing rows join
    the next watcher batch.
    """
    try:
        if _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] > 0:
            return
    except Exception:
        pass
    _nvl = getattr(renpy.store, "nvl_list", None)
    _current = _vnf_nvl_fingerprint(_nvl)
    _semantic_current = _vnf_strip_active_nvl_display_entries(_current)
    _previous = _vnf_nvl_tracker_page_fp[0]
    if _semantic_current == _previous:
        return
    try:
        _window_limit = renpy.config.nvl_list_length
    except Exception:
        _window_limit = None
    _start = _vnf_nvl_delta_start(
        _previous, _semantic_current, len(_previous or ()),
        _window_limit, 0)
    _new_entries = _vnf_filter_pending_nvl_display_entries(
        (_semantic_current or ())[_start:])
    _publish_entries = _vnf_filter_in_progress_nvl_done_entries(
        _new_entries)
    for _entry in _publish_entries:
        if publish_now:
            _vnf_publish_and_queue_nvl_entry(_entry, source)
        else:
            _vnf_nvl_entries_since_watch.append(_entry)
    # The semantic shadow represents persistent rows. Rows removed above
    # belong to do_display's temporary page and must not become its base.
    _vnf_nvl_tracker_page_fp[0] = tuple(
        (_semantic_current or ())[:_start]) + tuple(_new_entries)

def _vnf_publish_and_queue_nvl_entry(entry, source):
    """Publish now, then queue an ownership copy for page baselining."""
    _event = _vnf_nvl_entry_event(entry)
    if _event is None:
        return
    _vnf_publish_nvl_entry(entry, source, include_fallback=False)
    _vnf_note_nvl_callback_event(_event, fallback=True)
    _vnf_nvl_entries_since_watch.append(entry)

def _vnf_merge_nvl_method_delta(previous, current, tracked_entry,
                                source, publish=True):
    """Baseline stock NVL mutations while preserving override extras."""
    if source == "post-add":
        try:
            if _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] > 0:
                return
        except Exception:
            pass
    _previous = previous or ()
    _current = current or ()
    _limit = _vnf_bi_min(len(_previous), len(_current))
    _retained = _limit
    while (_retained > 0
            and tuple(_previous[-_retained:])
            != tuple(_current[:_retained])):
        _retained -= 1
    _new_entries = _VNF_NATIVE_LIST_TYPE(_current[_retained:])
    if tracked_entry is not None:
        _tracked_event = _vnf_nvl_entry_event(tracked_entry)
        _tracked_key = (_vnf_nvl_event_key(_tracked_event)
                        if _tracked_event is not None else None)
        if _tracked_key is not None:
            for _index, _entry in enumerate(_new_entries):
                _event = _vnf_nvl_entry_event(_entry)
                if (_event is not None
                        and _vnf_nvl_event_key(_event) == _tracked_key):
                    del _new_entries[_index]
                    break
    if publish:
        for _entry in _new_entries:
            _vnf_publish_and_queue_nvl_entry(_entry, source)
    _vnf_nvl_tracker_page_fp[0] = current

def _vnf_claim_recorded_nvl_add(character, done_args):
    """Claim the exact do_add receipt corresponding to one do_done."""
    if len(done_args) < 2:
        return False
    _target_event = _vnf_nvl_entry_event(
        (done_args[0], done_args[1]))
    if _target_event is None:
        return False
    _target_key = _vnf_nvl_event_key(_target_event)
    _character_id = _vnf_bi_id(character)
    for _index, _pending in enumerate(
            _vnf_nvl_recorded_adds_pending_done):
        if _pending[0] != _character_id:
            continue
        _event = _vnf_nvl_entry_event((_pending[1], _pending[2]))
        if (_event is not None
                and _vnf_nvl_event_key(_event) == _target_key):
            del _vnf_nvl_recorded_adds_pending_done[_index]
            return True
    return False

def _vnf_deactivate_recorded_nvl_display(character, done_args):
    """Mark a claimed do_display row absent before do_done persistence."""
    if len(done_args) < 2:
        return
    _target_event = _vnf_nvl_entry_event(
        (done_args[0], done_args[1]))
    if _target_event is None:
        return
    _target_key = _vnf_nvl_event_key(_target_event)
    _character_id = _vnf_bi_id(character)
    for _index, _pending in enumerate(
            _vnf_nvl_recorded_adds_pending_done):
        if _pending[0] != _character_id:
            continue
        _event = _vnf_nvl_entry_event((_pending[1], _pending[2]))
        if (_event is not None
                and _vnf_nvl_event_key(_event) == _target_key):
            _vnf_nvl_recorded_adds_pending_done[_index] = (
                _pending[0], _pending[1], _pending[2], False)
            return

def _vnf_reconcile_equal_nvl_tail(nvl):
    """Consume callback ownership when a bounded roll looks unchanged.

    A full NVL window containing repeated identical rows can roll from one
    occurrence to another without changing its semantic fingerprint. The
    callback already published the new occurrence; claim its final visible
    row here so that marker cannot suppress a later fallback event.
    """
    if not nvl or not _vnf_nvl_callback_occurrences:
        return
    _ev = _vnf_nvl_entry_event(nvl[-1])
    if _ev is None:
        return
    _remaining = len(_vnf_nvl_callback_occurrences)
    _claimed = 0
    while _remaining > 0 and _vnf_claim_nvl_callback_event(_ev):
        _claimed += 1
        _remaining -= 1
    if _claimed:
        _vnf_log(
            u"[NVL watch] callback-owned equal-page tail x{}: {}".format(
                _claimed, _ev.get("text", "")[:80]))

def _vnf_prepare_legacy_boundary_entries(entries):
    """Include proven legacy rows and identify their exact occurrences."""
    _result = _VNF_NATIVE_LIST_TYPE(entries or ())
    _candidates = _VNF_NATIVE_LIST_TYPE()
    try:
        _current_epoch = _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0]
        _nested_records = (
            _vnf_sys_mod._vnf_nvl_current_adds_during_legacy)
        _active_records = _vnf_sys_mod._vnf_nvl_active_legacy_adds
    except Exception:
        return _result, _candidates
    # Match nested records to their actual exact-stream tuple. Object
    # identity survives the list copies and page reordering below, letting
    # the publisher create reverse callback ownership only if that exact
    # occurrence really emits.
    _reserved_indices = set()
    for _record in _vnf_bi_reversed(_nested_records):
        if len(_record) < 4 or _record[3] != _current_epoch:
            continue
        _target = (_record[1], _record[2])
        for _index in range(len(_result) - 1, -1, -1):
            if _index in _reserved_indices:
                continue
            if _result[_index] == _target:
                _reserved_indices.add(_index)
                _candidates.append((
                    _result[_index], ("nested", _vnf_bi_id(_record)),
                    _current_epoch))
                break
    for _active in _vnf_bi_reversed(_active_records):
        if len(_active) < 10:
            continue
        if _active[7] != _current_epoch:
            continue
        _target = (_active[1], _active[2])
        _baseline = _active[5]
        _nested_target_count = _vnf_bi_sum(
            1 for _record in _nested_records[_active[6]:]
            if (len(_record) >= 4
                and _record[1] == _active[1]
                and _record[2] == _active[2]
                and _record[3] == _current_epoch))
        if _active[4]:
            _current_count = _vnf_bi_sum(
                1 for _entry in _result if _entry == _target)
            _legacy_recorded = (
                _current_count - _baseline > _nested_target_count)
        else:
            _counter_baseline = _active[9]
            _current_nested_count = _vnf_bi_sum(
                1 for _record in _nested_records[_active[6]:]
                if (len(_record) >= 4
                    and _record[3] == _current_epoch))
            _legacy_recorded = (
                _vnf_nvl_added_since_watch[0] - _counter_baseline
                > _current_nested_count)
        if not _legacy_recorded:
            continue
        _active[8] = True
        if not _active[4] and len(_active) >= 3:
            _result.append(_target)
            _candidates.append((
                _result[-1], ("active", _vnf_bi_id(_active)), _current_epoch))
        else:
            for _index in range(len(_result) - 1, -1, -1):
                if _index in _reserved_indices:
                    continue
                if _result[_index] == _target:
                    _reserved_indices.add(_index)
                    _candidates.append((
                        _result[_index], ("active", _vnf_bi_id(_active)),
                        _current_epoch))
                    break
    return _result, _candidates

def _vnf_merge_forced_boundary_page_entries(entries):
    """Merge direct page rows with exact ownership during a forced drain."""
    _result = _VNF_NATIVE_LIST_TYPE(entries or ())
    _nvl = getattr(renpy.store, "nvl_list", None)
    if not _nvl:
        return _result
    try:
        _current_epoch = _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0]
        _active_records = _vnf_sys_mod._vnf_nvl_active_legacy_adds
        _nested_records = (
            _vnf_sys_mod._vnf_nvl_current_adds_during_legacy)
    except Exception:
        return _result

    try:
        _persists_in_add = _vnf_renpy_version < (6, 99, 13)
    except Exception:
        _persists_in_add = False
    _page_owned = _VNF_NATIVE_LIST_TYPE()
    for _active in _active_records:
        if (len(_active) >= 9 and _active[8]
                and len(_active) >= 8
                and _active[7] == _current_epoch):
            if _persists_in_add or bool(_active[3]):
                _page_owned.append((_active[1], _active[2]))
    for _record in _nested_records:
        if len(_record) >= 4 and _record[3] == _current_epoch:
            _nested_persisted = (
                bool(_record[4]) if len(_record) >= 5
                else _persists_in_add)
            if _nested_persisted:
                _page_owned.append((_record[1], _record[2]))

    # Remove the current exact occurrences from the accumulated queue.
    # Reinsert them while walking the live page delta so direct rows keep
    # their real position relative to the legacy say. Search from the end
    # because an identical older occurrence may still be queued.
    _removed_by_key = {}
    for _owned_entry in _vnf_bi_reversed(_page_owned):
        _owned_fp = _vnf_nvl_fingerprint((_owned_entry,))
        _owned_key = (_owned_fp[0] if _owned_fp else None)
        if _owned_key is None:
            continue
        for _index in range(len(_result) - 1, -1, -1):
            _entry_fp = _vnf_nvl_fingerprint((_result[_index],))
            if _entry_fp and _entry_fp[0] == _owned_key:
                _removed_by_key.setdefault(_owned_key, []).insert(
                    0, _result[_index])
                del _result[_index]
                break

    try:
        _previous = _vnf_nvl_tracker_page_fp[0] or ()
    except Exception:
        _previous = ()
    # Forced boundaries can run while do_display has temporarily appended
    # the current say. Reconcile against the persistent page beneath it;
    # the exact stream already owns that occurrence.
    _semantic_nvl = _vnf_strip_active_nvl_display_entries(_nvl)
    _current = _vnf_nvl_fingerprint(_semantic_nvl) or ()
    try:
        _window_limit = renpy.config.nvl_list_length
    except Exception:
        _window_limit = None
    _start = _vnf_nvl_delta_start(
        _previous, _current, len(_previous), _window_limit, 0)
    for _entry in _semantic_nvl[_start:]:
        _entry_fp = _vnf_nvl_fingerprint((_entry,))
        _entry_key = (_entry_fp[0] if _entry_fp else None)
        _owned_entries = _removed_by_key.get(_entry_key, [])
        if _owned_entries:
            _result.append(_owned_entries.pop(0))
        else:
            _result.append(_entry)
    # A modern do_add may own an occurrence without persisting it until
    # do_done. Preserve such exact rows even though the live page cannot
    # place them.
    for _owned_entries in _removed_by_key.values():
        _result.extend(_owned_entries)
    try:
        _vnf_nvl_tracker_page_fp[0] = tuple(_current)
    except Exception:
        pass
    return _result

def _vnf_publish_forced_boundary_entry(entry, source, candidates):
    """Publish one forced row and transfer its callback ownership."""
    _published = _vnf_publish_nvl_entry(entry, source)
    if not _published:
        return False
    for _index, _candidate in enumerate(candidates):
        if _candidate[0] is not entry:
            continue
        _vnf_note_nvl_prepublished_callback(
            entry, _candidate[1], _candidate[2])
        del candidates[_index]
        break
    return True

def _vnf_flush_nvl_entries(source, force_boundary=False):
    """Publish unseen rows and advance the NVL-list observation cursor."""
    _suppressed = False
    try:
        # An upgraded cooperative wrapper may still be executing an old
        # tracker. Let the current wrapper normalize its ownership before
        # a reentrant watcher can publish or drain the legacy record.
        _suppressed = bool(
            _vnf_sys_mod._vnf_nvl_add_merge_suppressed[0] > 0)
        if _suppressed and not force_boundary:
            return
    except Exception:
        pass
    nvl = getattr(renpy.store, "nvl_list", None)
    try:
        # Capture direct mutations after the final do_add in this batch.
        _vnf_capture_untracked_nvl_delta(source)
    except Exception:
        pass
    try:
        _tracked_entries = _VNF_NATIVE_LIST_TYPE(
            _vnf_nvl_entries_since_watch)
    except Exception:
        _tracked_entries = []
    _forced_exact_stream = bool(
        _suppressed and force_boundary and _tracked_entries)
    _forced_callback_candidates = _VNF_NATIVE_LIST_TYPE()
    if _suppressed and force_boundary:
        (_tracked_entries, _forced_callback_candidates) = (
            _vnf_prepare_legacy_boundary_entries(_tracked_entries))
        _tracked_entries = _vnf_merge_forced_boundary_page_entries(
            _tracked_entries)
        _forced_exact_stream = bool(
            _forced_exact_stream or _tracked_entries)
    try:
        _done_in_progress = bool(
            _vnf_nvl_done_in_progress_entries)
    except Exception:
        _done_in_progress = False
    if nvl is None:
        for _nvl_entry in _tracked_entries:
            if _suppressed and force_boundary:
                _vnf_publish_forced_boundary_entry(
                    _nvl_entry, source, _forced_callback_candidates)
            else:
                _vnf_publish_nvl_entry(_nvl_entry, source)
        _vnf_nvl_callback_occurrences[:] = []
        _vnf_nvl_watch_last_len[0] = 0
        _vnf_nvl_watch_first_fp[0] = None
        try:
            _vnf_nvl_tracker_page_fp[0] = None
        except Exception:
            pass
        try:
            _vnf_nvl_entries_since_watch[:] = []
        except Exception:
            pass
        try:
            _vnf_nvl_added_since_watch[0] = 0
        except Exception:
            pass
        return
    try:
        _observed_nvl = _vnf_nvl_tracker_page_fp[0]
    except Exception:
        _observed_nvl = None
    if _observed_nvl is None:
        _observed_nvl = _vnf_nvl_fingerprint(nvl) or ()
    _fp = tuple(_observed_nvl)
    _raw_fp = _vnf_nvl_fingerprint(nvl) or ()
    if tuple(_raw_fp) == _fp:
        _observed_rows = nvl
    else:
        # Preserve the engine's raw row objects for publication while the
        # semantic fingerprint omits temporary do_display occurrences.
        _observed_rows = _VNF_NATIVE_LIST_TYPE()
        _target_index = 0
        for _raw_row, _raw_key in _vnf_bi_zip(nvl, _raw_fp):
            if (_target_index < len(_fp)
                    and _raw_key == _fp[_target_index]):
                _observed_rows.append(_raw_row)
                _target_index += 1
        if _target_index != len(_fp):
            _observed_rows = _fp
    _cur_len = len(_fp)
    try:
        _added = _vnf_nvl_added_since_watch[0]
    except Exception:
        _added = 0
    if _tracked_entries or _done_in_progress or _forced_exact_stream:
        # The do_add wrapper is an exact occurrence stream. Prefer it to
        # reconstructing chronology from the cumulative page: repeated
        # extends and capped eviction can collapse several additions into
        # one visible row, but every occurrence remains present here.
        for _nvl_entry in _tracked_entries:
            if _suppressed and force_boundary:
                _vnf_publish_forced_boundary_entry(
                    _nvl_entry, source, _forced_callback_candidates)
            else:
                _vnf_publish_nvl_entry(_nvl_entry, source)
        _vnf_nvl_entries_since_watch[:] = []
        _vnf_nvl_callback_occurrences[:] = []
        try:
            _semantic_fp = _vnf_nvl_tracker_page_fp[0]
        except Exception:
            _semantic_fp = _fp
        if _semantic_fp is None:
            _semantic_fp = _fp
        _vnf_nvl_watch_last_len[0] = len(_semantic_fp or ())
        _vnf_nvl_watch_first_fp[0] = _semantic_fp
        _vnf_nvl_added_since_watch[0] = 0
        return
    if _fp == _vnf_nvl_watch_first_fp[0] and not _added:
        _vnf_reconcile_equal_nvl_tail(_observed_rows)
    try:
        _window_limit = renpy.config.nvl_list_length
    except Exception:
        _window_limit = None
    _start = _vnf_nvl_delta_start(
        _vnf_nvl_watch_first_fp[0], _fp,
        _vnf_nvl_watch_last_len[0], _window_limit, _added)
    for _nvl_entry in _observed_rows[_start:]:
        _vnf_publish_nvl_entry(_nvl_entry, source)
    # With no exact tracker stream, a completed semantic replay is still
    # the ownership boundary. Any unmatched marker describes a row that
    # was replaced, evicted, or abandoned and must not claim a later line.
    _vnf_nvl_callback_occurrences[:] = []
    _vnf_nvl_watch_last_len[0] = _cur_len
    _vnf_nvl_watch_first_fp[0] = _fp
    try:
        _vnf_nvl_tracker_page_fp[0] = _fp
    except Exception:
        pass
    try:
        _vnf_nvl_added_since_watch[0] = 0
    except Exception:
        pass
    try:
        _vnf_nvl_entries_since_watch[:] = []
    except Exception:
        pass

def _vnf_reset_nvl_capture_state():
    """Drop occurrence ownership from an abandoned Ren'Py timeline."""
    try:
        _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0] += 1
    except Exception:
        pass
    _vnf_nvl_callback_occurrences[:] = []
    _vnf_nvl_watch_last_len[0] = 0
    _vnf_nvl_watch_first_fp[0] = None
    try:
        _vnf_nvl_tracker_page_fp[0] = None
    except Exception:
        pass
    try:
        _vnf_nvl_added_since_watch[0] = 0
    except Exception:
        pass
    try:
        _vnf_nvl_entries_since_watch[:] = []
    except Exception:
        pass
    try:
        _vnf_nvl_recorded_adds_pending_done[:] = []
    except Exception:
        pass

def _vnf_baseline_nvl_capture_state():
    """Treat a restored NVL page as existing state, not new dialogue."""
    try:
        _vnf_sys_mod._vnf_nvl_capture_reset_epoch[0] += 1
    except Exception:
        pass
    _vnf_nvl_callback_occurrences[:] = []
    # A load/rollback replaces the pending interaction. No callback from a
    # forced drain in the abandoned timeline may claim restored dialogue.
    _vnf_nvl_prepublished_callbacks[:] = []
    try:
        _vnf_nvl_added_since_watch[0] = 0
    except Exception:
        pass
    try:
        _vnf_nvl_entries_since_watch[:] = []
    except Exception:
        pass
    try:
        _vnf_nvl_recorded_adds_pending_done[:] = []
    except Exception:
        pass
    _nvl = getattr(renpy.store, "nvl_list", None) or []
    _vnf_nvl_watch_last_len[0] = len(_nvl)
    _vnf_nvl_watch_first_fp[0] = _vnf_nvl_fingerprint(_nvl)
    try:
        _vnf_nvl_tracker_page_fp[0] = _vnf_nvl_watch_first_fp[0]
    except Exception:
        pass

if _vnf_nvl_tracker_reloaded:
    _vnf_baseline_nvl_capture_state()

def _vnf_periodic_nvl_watch():
    """Check nvl_list for new entries and push dialogue events."""
    if not vnf_player.enabled:
        _vnf_baseline_nvl_capture_state()
        return
    if (_vnf_is_renpy6
            and bool(getattr(
                _vnf_sys_mod, "_vnf_rollback_pending", (False,))[0])):
        # The shared observer consumes both the SDK6 latch and the counted
        # native boundary, regardless of which observation runs first.
        _vnf_engine_entry(_vnf_observe_rollback_resume)
    elif not _vnf_is_renpy6:
        # Periodic callbacks can run before interact callbacks on the
        # first modern Ren'Py tick after rollback. Retire the rollback
        # edge before the restored cumulative NVL page can be scraped.
        _vnf_engine_entry(_vnf_observe_rollback_resume)
        try:
            if bool(getattr(renpy.game, "after_rollback", False)):
                # The restored interaction can rebuild its current NVL
                # row before that row's character callback runs. Keep the
                # restored page baselined until callback ownership is
                # available; the first post-rollback tick then publishes
                # only a genuinely missed row.
                return
        except Exception:
            pass
    _vnf_flush_nvl_entries("watch")

_vnf_periodic_nvl_watch_callback = _vnf_safe_periodic(
    _vnf_periodic_nvl_watch)
_vnf_register_engine_callback("periodic_callbacks",
    _vnf_periodic_nvl_watch_callback)

# -------------------------------------------------------------------------
# 2. Scene / Show / Hide -- track visual context
# -------------------------------------------------------------------------

if callable(getattr(renpy.store, "extend", None)):
    renpy.store.extend = _vnf_wrap_extend(_vnf_save_original("extend", renpy.store, "extend"))

_vnf_original_show = _vnf_save_original("show", renpy.exports, "show")
_vnf_original_hide = _vnf_save_original("hide", renpy.exports, "hide")
_vnf_original_scene = _vnf_save_original("scene", renpy.exports, "scene")

def _vnf_observe_visual(kind, args, kwargs):
    previous = getattr(_vnf_runtime, "last_story", None)
    if previous is not None:
        previous[1]["_visual_change"] = True
    if kind in ("show", "hide"):
        name = args[0] if args else kwargs.get("name")
        img_name = name if isinstance(name, str) else " ".join(name) if isinstance(name, tuple) else _vnf_text(name)
        _vnf_client.push_event(dict(type=kind, name=img_name))
        _vnf_log(kind + ": " + img_name)
    elif kind == "scene":
        layer = args[0] if args else kwargs.get("layer", "master")
        _vnf_client.push_event(dict(type="scene", layer=layer))
        _vnf_log("scene cleared: " + _vnf_text(layer))

def _vnf_layer_caption_text(shown, hidden=None):
    """Read positively identified native Text without resolving it again.

    Missing images also materialize as Text. Require a direct native Text
    or a registered native text/transform behind its ImageReference.
    """
    text_type = renpy.text.text.Text
    image_api = getattr(renpy.display, "image", None)
    image_type = getattr(image_api, "ImageReference", ())
    parameter_type = getattr(renpy.text.extras, "ParameterizedText", ())
    transform_api = getattr(renpy.display, "transform", getattr(renpy.display, "motion", None))
    transform_types = tuple(cls for cls in (
        getattr(transform_api, "Transform", None),
        getattr(transform_api, "ATLTransform", None)) if cls is not None)
    def native_transform(value):
        return _vnf_bi_any(_vnf_bi_type(value) is cls for cls in transform_types)
    transparent = False
    node, seen = shown, set()
    while node is not None and _vnf_bi_id(node) not in seen and len(seen) < 32:
        seen.add(_vnf_bi_id(node))
        if _vnf_bi_type(node) is text_type:
            if getattr(node, "mask", None) is not None:
                return None
            if transparent:
                if hidden is not None:
                    hidden.append(True)
                return None
            pieces = node.text if _vnf_is_list(node.text) else [node.text]
            return _vnf_plain_text("".join(part for part in pieces
                if isinstance(part, basestring)), allow=set(),
                tokens=_vnf_rendered_text_tokens(node)) or None
        if native_transform(node):
            # An ATL transform has default opacity until the engine first
            # evaluates it. Do not execute it just to inspect a caption.
            transparent = transparent or _vnf_transform_hides_text(node) or (
                _vnf_bi_type(node) is getattr(transform_api, "ATLTransform", None)
                and getattr(node, "active", None) is False)
            # Read the current native child only. Do not render/update ATL
            # or invoke a game subclass's child property to discover text.
            node = node.child
            continue
        if _vnf_bi_type(node) is image_type:
            name = node.name
            if _vnf_bi_type(name) is text_type or native_transform(name):
                node = getattr(node, "target", None)
                continue
            parts = tuple(name.split()) if isinstance(name, basestring) else name
            if not isinstance(parts, tuple):
                return None
            parameters = []
            registered = None
            images = getattr(image_api, "images", {})
            while parts:
                registered = images.get(parts)
                if registered is not None:
                    break
                parameters.insert(0, parts[-1])
                parts = parts[:-1]
            registered_transform = native_transform(registered)
            if (_vnf_bi_type(registered) is not text_type and _vnf_bi_type(registered) is not parameter_type
                    and not registered_transform):
                return None
            if _vnf_bi_type(registered) is parameter_type:
                parameters.extend(getattr(getattr(node, "_args", None), "args", ()))
                if not parameters:
                    # Native ParameterizedText rejects a missing argument.
                    # Its resulting error Text is not a story caption.
                    return None
            target = getattr(node, "target", None)
            if registered_transform and not native_transform(target):
                # A failed native duplication can replace the whole image
                # with an error Text. That is not the registered caption.
                return None
            node = target
            continue
        return None
    return None

def _vnf_layer_caption_state():
    """Keep only live contexts; a timeline boundary discards all baselines."""
    context = renpy.game.context()
    timeline = _vnf_runtime.timeline_serial
    live = getattr(renpy.game, "contexts", [context])
    states = _VNF_NATIVE_LIST_TYPE(row for row in
        (getattr(_vnf_runtime, "layer_caption_states", None) or ())
        if row[1] == timeline and _vnf_bi_any(row[0] is current for current in live))
    state = _vnf_bi_next((row for row in states if row[0] is context), None)
    if state is None:
        state = (context, timeline, _VNF_NATIVE_DICT_TYPE())
        states.append(state)
    _vnf_runtime.layer_caption_states = states
    return state[2]

def _vnf_layer_caption_snapshot():
    """Read current normal scene entries for restoration, without execution."""
    rows = []
    scenes = renpy.game.context().scene_lists
    layers = []
    for setting in ("bottom_layers", "layers", "top_layers"):
        for layer in getattr(renpy.config, setting, ()):
            if layer not in layers:
                layers.append(layer)
    for layer in layers:
        for entry in scenes.layers.get(layer, ()):
            tag = entry.tag
            if (tag is None or tag.startswith(("hide$", "replaced$"))
                    or scenes.get_displayable_by_tag(layer, tag) is not entry.displayable):
                continue
            text = _vnf_layer_caption_text(entry.displayable)
            if text:
                rows.append(((layer, tag), text))
    return rows

def _vnf_observe_layer_text(args, kwargs, kind="show", nested_shows=()):
    """Observe successful lifetime changes and publish each caption once."""
    # The restored scene can rebuild before the first say or menu
    # reports the rollback. Its captions are not new story on the
    # abandoned timeline. Only an accepted rollback opens this gap.
    if (getattr(_vnf_runtime, "rollback_serial", 0)
            > getattr(_vnf_runtime, "rollback_observed_serial", 0)):
        return
    scenes = renpy.game.context().scene_lists
    state = _vnf_layer_caption_state()
    # A None baseline holds only a tag, never hidden content. Watch the
    # current displayable until its first visible draw or removal.
    if kind == "draw":
        for key, previous in list(state.items()):
            if previous is None:
                _vnf_publish_layer_caption(scenes, key, state)
        return
    # Custom hide/scene callbacks can be no-ops. Retire only captions
    # actually absent or replaced after the native operation succeeds.
    for key, previous in list(state.items()):
        shown = scenes.get_displayable_by_tag(*key)
        if shown is None or (previous is not None and _vnf_layer_caption_text(shown) != previous):
            del state[key]
    if kind != "show":
        return
    # A config.show hook may show another tag as well as delegating
    # the original show. Read each tag once, from the final scene.
    default_layer = getattr(renpy.exports, "default_layer", None)
    seen = set()
    for args, kwargs in [(args, kwargs)] + list(nested_shows):
        name = args[0] if args else kwargs.get("name")
        parts = name.split() if isinstance(name, basestring) else name
        if not parts:
            continue
        tag = (args[5] if len(args) > 5 else kwargs.get("tag")) or parts[0]
        layer = args[2] if len(args) > 2 else kwargs.get("layer")
        layer = default_layer(layer, tag) if default_layer else (layer or "master")
        key = (layer, tag)
        if key not in seen:
            seen.add(key)
            _vnf_publish_layer_caption(scenes, key, state)

def _vnf_publish_layer_caption(scenes, key, state):
    hidden = []
    clean_text = _vnf_layer_caption_text(scenes.get_displayable_by_tag(*key), hidden)
    if hidden:
        state[key] = None
    elif not clean_text:
        state.pop(key, None)
    elif state.get(key) != clean_text:
        event = dict(type="narration", text=clean_text,
            source="text_overlay", story_id=_vnf_uuid_module.uuid4().hex)
        item = _vnf_client.push_event(event, return_item=True)
        if item is not None:
            state[key] = clean_text
            # Native layer captions are narration too. Anchor subsequent
            # scene captures after this occurrence without changing the
            # spoken-line edit parent used by extend and {fast}.
            _vnf_client._visual_last_story_id = event["story_id"]
            _vnf_log("text_overlay: " + clean_text[:40])

def _vnf_call_visual(kind, original, args, kwargs):
    if not vnf_player.enabled:
        _vnf_runtime.layer_caption_states = None
        return original(*args, **kwargs)
    active = getattr(_vnf_runtime, "visual_hook_stack", None)
    if active is None:
        active = _VNF_NATIVE_LIST_TYPE()
        _vnf_runtime.visual_hook_stack = active
    nested_shows = _vnf_bi_next((calls for op, calls in active if op == kind), None)
    outer = nested_shows is None
    if outer:
        nested_shows = _VNF_NATIVE_LIST_TYPE()
    active.append((kind, nested_shows))
    try:
        if outer:
            _vnf_engine_entry(_vnf_observe_visual, kind, args, kwargs)
        # The game's original runs outside the observation boundary.
        result = original(*args, **kwargs)
        if outer:
            _vnf_engine_entry(_vnf_observe_layer_text, args, kwargs, kind, nested_shows)
        elif kind == "show":
            nested_shows.append((args, kwargs))
        if outer and (kind in ("show", "scene") or
                (kind == "hide" and getattr(vnf_player, "see_visuals", False))):
            _vnf_engine_entry(_vnf_request_screenshot, "scene_change")
        return result
    finally:
        active.pop()

def _vnf_show_wrapper(*args, **kwargs):
    return _vnf_call_visual("show", _vnf_original_show, args, kwargs)

def _vnf_hide_wrapper(*args, **kwargs):
    return _vnf_call_visual("hide", _vnf_original_hide, args, kwargs)

def _vnf_scene_wrapper(*args, **kwargs):
    return _vnf_call_visual("scene", _vnf_original_scene, args, kwargs)

def _vnf_config_visual_hook(kind):
    original = _vnf_save_original("config_" + kind, renpy.config, kind)
    def observed(*args, **kwargs):
        return _vnf_call_visual(kind, original, args, kwargs)
    return _VNFPublicCallable(observed, "renpy.config." + kind, original)

_vnf_show_wrapper = _VNFPublicCallable(_vnf_show_wrapper, "renpy.show", _vnf_original_show)
_vnf_hide_wrapper = _VNFPublicCallable(_vnf_hide_wrapper, "renpy.hide", _vnf_original_hide)
_vnf_scene_wrapper = _VNFPublicCallable(_vnf_scene_wrapper, "renpy.scene", _vnf_original_scene)
renpy.exports.show = _vnf_show_wrapper
renpy.exports.hide = _vnf_hide_wrapper
renpy.exports.scene = _vnf_scene_wrapper

# Hook Pause statement to handle fast-forward and reporting
_vnf_original_pause = _vnf_save_original("pause", renpy.exports, "pause")
_vnf_runtime.pause_scopes = _VNF_NATIVE_LIST_TYPE()

def _vnf_current_pause():
    """A pause owns only its context, never a nested screen or dialogue."""
    context = renpy.game.context()
    for record in _vnf_bi_reversed(getattr(_vnf_runtime, "pause_scopes", ())):
        if record["context"] is context:
            return record
    return None

def _vnf_pause_ends_by_itself(record):
    """Will this pause end without a click? A game timer, our own cap or
    pacing (shim_limit, external_instant, fast-forward), or a predicting
    pause all do; only a genuinely unbounded bare pause waits."""
    return bool(record is not None and (
        _vnf_pause_is_timed(record) or record.get("paced_delay") is not None
        or record["source"] not in ("bare", "script", "music") or record.get("predict")))

def _vnf_pause_is_timed(record, zero_delay_only=False):
    """Will the engine end this pause by itself?

    Native resolution may remove a music timer (nothing playing), or
    change it for rollback. A shim cap remains a dismissable bare pause.
    The engine's own zero delay (6.99 renpy.pause after a rollback or
    load with no roll-forward value, a bare pause included; 7.x/8.x a
    timed pause only) is a one-frame fact: its PauseBehavior fires on
    the first frame unless something blocks its events (a modal screen
    above the 6.99 transient layer, screen.py IgnoreLayers; on 7.x/8.x
    config.modal_blocks_pause, behavior.py). An unblocked one ends within
    one event-loop pass, so the pause still being current on a later
    drawn frame, or 0.1 s after its first drawn frame was seen (a still
    modal screen schedules no further draws), proves it is held; from
    then on it is an ordinary pause. zero_delay_only asks just that.
    """
    if record is None:
        return False
    pending = False
    if record.get("engine_delay") == 0 and not record.get("engine_delay_held"):
        frame = getattr(_vnf_runtime, "key_event_frame", None)
        seen = record.get("engine_delay_frame")
        clock = globals().get("_vnf_clock")
        now = clock() if clock is not None else None
        if frame is None or frame is record.get("engine_delay_prior_frame"):
            pending = True  # Not drawn yet: the first frame is still to come.
        elif seen is None:
            record["engine_delay_frame"] = frame
            record["engine_delay_seen_at"] = now
            pending = True
        elif frame is seen and (now is None or record.get("engine_delay_seen_at") is None
                                or now - record["engine_delay_seen_at"] < 0.1):
            pending = True
        else:
            record["engine_delay_held"] = True
    if zero_delay_only:
        return pending
    if record.get("engine_delay_held"):
        # Observed held: the engine zeroed this pause's timer (a load, 6.99
        # even for a scripted or music delay) and something blocks it.
        # Only a screen control moves it on; the original timer kind no
        # longer applies to guidance, pause_reason or awaited kinds.
        return False
    return pending or (record["source"] in ("script", "music")
                       and record["resolved_delay"] is not None)

def _vnf_observe_pausebehavior(delay, *args, **kwargs):
    # SDK6 builds a PauseBehavior before ui.interact rather than passing
    # pause= to it. This observes the engine's one audio-clock resolution.
    # engine_delay is the engine's own timer only, never our paced one
    # (built inside ui.interact; _vnf_wrap_interact_rewind_hold).
    record = _vnf_current_pause()
    if record is not None:
        record["resolved_delay"] = delay
        if not record.get("building_paced"):
            record["engine_delay"] = delay
            record["engine_delay_prior_frame"] = getattr(_vnf_runtime, "key_event_frame", None)
def _vnf_pause_dismiss_reason(source, hard=False, timed=False, dismiss_pause=True):
    """Manual dismiss obeys the game; automatic pacing never fakes a timer click.

    Explicit fast-forward changes the native timer to zero instead of
    injecting True, so the engine retains its timeout return value.
    A predicting pause counts as timed: it ends once prediction is done.
    """
    if source == "fast_forward":
        return None
    if hard:
        return "hard_pause"
    if not dismiss_pause:
        return "pause_not_dismissable"
    if source == "automatic" and timed:
        return "timed_pause"
    return None

def _vnf_pause_arguments(args, kwargs):
    """One pause call, named by the running engine pause signature.

    Positions differ by engine: the fifth is checkpoint on 6.99 to 7.4
    and predict from 7.5. Pacing and playback status both read this.
    When the signature cannot be read, as for a game wrapper taking
    star args, only the four leading positions every supported engine
    shares are named; the rest count by keyword alone.
    """
    names = ("delay", "music", "with_none", "hard")
    try:
        import inspect as _pause_inspect
        signature = getattr(_pause_inspect, "signature", None)
        if signature is not None:
            read = _VNF_NATIVE_LIST_TYPE()
            for parameter in signature(_vnf_original_pause).parameters.values():
                if parameter.kind not in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD):
                    break
                read.append(parameter.name)
        else:
            read = _pause_inspect.getargspec(_vnf_original_pause).args
        if read and read[0] == "delay":
            names = tuple(read)
    except Exception:
        pass  # Inspection runs no game code; unreadable keeps the shared prefix.
    bound = _VNF_NATIVE_DICT_TYPE(_vnf_bi_zip(names, args))
    bound.update(kwargs)
    return bound

def _vnf_pause_wrapper(*args, **kwargs):
    if not vnf_player.enabled:
        return _vnf_original_pause(*args, **kwargs)

    called = _vnf_pause_arguments(args, kwargs)
    delay = called.get("delay")
    music = called.get("music")
    # 7.5+ predict=True ends once prediction is done, returning False:
    # like a timer, automatic pacing must not end it with a click result.
    _predict = bool(called.get("predict", False))
    # A music pause is timed by the engine (hard=False), never a bare one.
    native_bare = delay is None and music is None
    source = "music" if music is not None else "script" if delay is not None else "bare"
    _override_delay = False
    # The engine can derive its timer from a music position. Do not cap
    # that call as a bare pause before the engine has resolved the timer.
    _scripted_timer = delay is not None or music is not None
    _hard = bool(called.get("hard", False))
    _automatic_allowed = _vnf_pause_dismiss_reason("automatic", _hard, _scripted_timer or _predict,
        getattr(renpy.store, "_dismiss_pause", True)) is None
    _vnf_log(u"pause: delay={}".format(delay))
    _vnf_client.push_event(dict(type="pause", delay=delay))

    if vnf_player.fast_forward:
        source = "fast_forward"
        delay = 0.0
        _override_delay = True
        # Native pause resolves music after delay, so it would otherwise
        # replace our explicit fast-forward timer with the audio delay.
        if len(args) > 1:
            args = (args[0], None) + args[2:]
        elif "music" in kwargs:
            kwargs["music"] = None
    elif _automatic_allowed and delay is None and not vnf_player.allow_user_override:
        source = "external_instant"
        # External mode: dismiss bare pauses instantly (content
        # warnings, splash screens, etc.).  No user is watching.
        delay = 0.0
        _override_delay = True
        _vnf_log("External mode: auto-dismissing bare pause")
    elif _automatic_allowed and delay is None and vnf_player.pause_timeout is not None:
        source = "shim_limit"
        # Cap infinite pause.  Base on reading time if text visible.
        effective = vnf_player.pause_timeout
        if vnf_player.reading_cps > 0:
            try:
                text_len = 0
                previous = getattr(_vnf_runtime, "pause_panels", None) or {}
                panels = _VNF_NATIVE_DICT_TYPE()
                for _tag, _scr in _vnf_get_showing_screens():
                    _sd = {"texts": [], "choices": [], "value_map": {}, "buttons": []}
                    _vnf_walk_screen(_scr, _sd)
                    texts = _sd["texts"]
                    if _tag in _vnf_passive_overlay_screens:
                        # A scrolling panel leaves earlier rows visible
                        # across bare pauses. Charge only the new suffix.
                        panel = tuple(line for text in texts for line in text.splitlines())
                        panels[_tag] = panel
                        old = previous.get(_tag, ())
                        # Skip a fixed header before matching the scrollback.
                        prefix = 0
                        while prefix < len(old) and prefix < len(panel) and old[prefix] == panel[prefix]:
                            prefix += 1
                        overlap = _vnf_bi_min(len(old), len(panel)) - prefix
                        while overlap and old[-overlap:] != panel[prefix:prefix + overlap]:
                            overlap -= 1
                        texts = panel[prefix + overlap:]
                    for _t in texts:
                        text_len += len(_t)
                _vnf_runtime.pause_panels = panels
                if text_len > 0:
                    effective = _vnf_bi_max(effective, text_len / float(vnf_player.reading_cps))
            except Exception:
                pass
        delay = effective
        _override_delay = True
        _vnf_log(u"Capping infinite pause to {:.1f}s".format(delay))

    if _override_delay and not native_bare:
        # Preserve the caller's positional/keyword layout, including
        # invalid duplicates for the original callable to reject.
        if args:
            args = (delay,) + args[1:]
        else:
            kwargs["delay"] = delay
    runtime = _vnf_runtime
    scopes = runtime.pause_scopes
    record = _VNF_NATIVE_DICT_TYPE(context=renpy.game.context(), source=source,
        hard=_hard, dismiss_pause=getattr(renpy.store, "_dismiss_pause", True),
        resolved_delay=delay, paced_delay=delay if _override_delay and native_bare else None,
        # 7.5+: a bare predicting pause ends once prediction is done.
        predict=_predict)
    scopes.append(record)
    runtime._vnf_auto_advance_last_what = None
    try:
        return _vnf_original_pause(*args, **kwargs)
    finally:
        # Load may have retired the old scopes. Never resurrect one while
        # unwinding a native control exception or a nested context.
        scopes[:] = [entry for entry in scopes if entry is not record]
        runtime._vnf_auto_advance_last_what = None
        pending = getattr(runtime, "native_command_pending", None)
        if (pending is not None and pending.get("pause_owner") is record
                and pending.get("phase") != "executing"):
            if runtime._vnf_native_action_queue is pending["action"]:
                runtime._vnf_native_action_queue = None
            _vnf_engine_entry(_vnf_finish_native_command, **_vnf_refusal(
                reason="advance_pause_ended", error="The pause ended before advance could run."))

_vnf_pause_wrapper = _VNFPublicCallable(_vnf_pause_wrapper, "renpy.pause", _vnf_original_pause)
renpy.exports.pause = _vnf_pause_wrapper
renpy.pause = _vnf_pause_wrapper

_vnf_original_pausebehavior = _vnf_save_original("ui.pausebehavior", renpy.ui, "pausebehavior")
renpy.ui.pausebehavior = _VNFPublicCallable(
    _vnf_wrap_engine_call(_vnf_original_pausebehavior,
        before=_vnf_observer_hook(_vnf_observe_pausebehavior)),
    "renpy.ui.pausebehavior", _vnf_original_pausebehavior)

def _vnf_pause_has_decision():
    """Hold artificial pacing for usable forms or decision controls."""
    snapshot = _vnf_screen_input_snapshot()
    screens = []
    for layer, tag, root, screen, sensitive, modal in snapshot[0]:
        if not sensitive:
            continue
        data = dict(_tag=tag, _layer=layer, modal=modal, texts=[], choices=[],
                    value_map={}, buttons=[], _discover_inputs=True)
        if not _vnf_screen_input_eligible(data, None, "pause"):
            continue
        _vnf_walk_screen(root, data)
        screens.append(data)
    return _vnf_autoskip_other_controls(_vnf_apply_screen_transforms(screens), (), None,
                                        taking_choice=False)

def _vnf_wrap_paced_pause_event(original):
    def event(widget, *args, **kwargs):
        player = globals().get("vnf_player")
        if player is not None and player.enabled:
            record = _vnf_current_pause()
            # Fast-forward skips ordinary pauses through this same zero
            # timer, but never a rewind landing or an unanswered decision.
            if record is not None and record.get("paced_behavior") is widget:
                hold = getattr(_vnf_runtime, "rewind_hold", None)
                if hold is not None and hold["context"] is renpy.game.context():
                    # A restored pause waits for advance like a restored
                    # line; periodic auto-advance holds the same way.
                    renpy.game.interface.timeout(0.05)
                    return None
                # A new shown screen is built inside interact(), after the
                # artificial timer was added. Check after native rendering,
                # before that timer can dismiss an unanswered decision. Unknown
                # discovery also waits; the engine's own timers are untouched.
                decision = _vnf_engine_entry(_vnf_pause_has_decision)
                record["decision_present"] = decision
                record["held_for_decision"] = decision is not False
                if record["held_for_decision"]:
                    renpy.game.interface.timeout(0.05)
                    return None
        return original(widget, *args, **kwargs)
    return event

_vnf_original_pause_event = _vnf_save_original(
    "PauseBehavior.event", renpy.display.behavior.PauseBehavior, "event")
renpy.display.behavior.PauseBehavior.event = _vnf_install_hook(
    _vnf_wrap_paced_pause_event(_vnf_original_pause_event), kind="executor", always=True)

# Also patch the top-level renpy.show / renpy.hide / renpy.scene aliases.
renpy.show = _vnf_show_wrapper
renpy.hide = _vnf_hide_wrapper
renpy.scene = _vnf_scene_wrapper

# CRITICAL: Also patch renpy.config.show / .scene / .hide which are the
# actual references used by the AST (show_imspec / Scene.execute / Hide.execute).
# These are set in renpy.config.init() to point at renpy.exports.show etc.
# at import time, so our later monkey-patch of renpy.exports.* doesn't
# affect them unless we patch here too.
if hasattr(renpy.config, "show"):
    renpy.config.show = _vnf_config_visual_hook("show")
    renpy.config.hide = _vnf_config_visual_hook("hide")
    renpy.config.scene = _vnf_config_visual_hook("scene")

