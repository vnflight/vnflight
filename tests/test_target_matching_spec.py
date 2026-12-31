"""Contract specification and property tests for ``vnflight.target_matching``.

Covers all 15 pure label-normalization, script-boundary, tier-ranking, and
digit-conflict functions in ``target_matching.py`` (plus Python 2.7 AST
compatibility and handler integration without HTTP servers):

- T1: Text decoding, ANSI/OSC/DCS/control-character sanitization, invisible
  format stripping vs ZWJ/ZWNJ retention, fullwidth ASCII folding, and
  ``control_label_key`` literal vs exact normalization.
- T2: ``control_label_aliases`` (``ids=True`` vs ``ids=False``),
  ``control_label_is_prompt``, and ``control_label_is_hidden_chrome``.
- T3: Script & word-boundary classifiers (``control_label_letter`` including
  ``unicodedata`` absence fallback, ``control_label_hangul``,
  ``control_label_spaceless``, ``control_label_word_char``) and the 4-rank
  ``control_label_match_kind`` lattice.
- T4: ``control_label_ranked_match``, ``match_control_label`` 3-tier
  precedence, ``digit_label_conflicts``, Hypothesis rank/tie properties, and
  in-memory ``act`` label/digit/by-mode integration.
"""
from __future__ import annotations
from vnflight import act_handlers as _act_handlers
from format_helpers import patch_text_interface

import ast
import builtins
import copy
import pathlib
from types import SimpleNamespace

from hypothesis import given, settings, strategies as st
import pytest

pytestmark = pytest.mark.usefixtures("simulated_host_time")

from vnflight import cli, handlers
from vnflight.render_text import render_game_label
from vnflight.target_matching import (
    control_label_aliases,
    control_label_hangul,
    control_label_is_hidden_chrome,
    control_label_is_prompt,
    control_label_key,
    control_label_letter,
    control_label_match_kind,
    control_label_ranked_match,
    control_label_spaceless,
    control_label_text,
    control_label_visible_text,
    control_label_width_fold,
    control_label_word_char,
    digit_label_conflicts,
    match_control_label,
)


# ---------------------------------------------------------------------------
# T1: Decoding, visible-text sanitization, fullwidth folding & match keys
# ---------------------------------------------------------------------------


def test_t1_text_coercion_and_python2_syntax_contract():
    assert control_label_text(None) == ""
    assert control_label_text(0) == ""
    assert control_label_text(42) == "42"
    assert control_label_text("plain") == "plain"
    assert control_label_text("Çağrı".encode("utf-8")) == "Çağrı"
    assert "\ufffd" in control_label_text(b"bad\xffbyte")

    # Python 2.7 compatibility check: no Py3-only syntax (type annotations, f-strings, kwonly args).
    src_path = pathlib.Path(__file__).resolve().parents[1] / "src" / "vnflight" / "target_matching.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        assert not isinstance(node, (ast.JoinedStr, ast.AnnAssign)), type(node)
        if isinstance(node, ast.FunctionDef):
            assert node.returns is None
            assert not node.args.kwonlyargs and not node.args.posonlyargs
            assert all(a.annotation is None for a in node.args.args)


def test_t1_visible_text_strips_escape_sequences_and_invisibles_preserving_joiners():
    samples = [
        ("Open \x1b[31mvault", "Open vault"),
        ("Open \x9b31;1mvault", "Open vault"),
        ("Open \x1b]0;window title\x07vault", "Open vault"),
        ("Open \x1b]0;title\x1b\\vault", "Open vault"),
        ("Open \x9d0;title\x9cvault", "Open vault"),
        ("Open \x1bP1$r\x1b\\vault", "Open vault"),
        ("Open \x90dcs\x9cvault", "Open vault"),
        ("Open \x1b(Bvault", "Open vault"),
        ("Open \x9funterminated", "Open "),
        ("Open \x00\x08\x0b\x1f\x7f\x8fvault", "Open vault"),
        ("A\r\nB\rC\u2028D\u2029E\x85F\tG", "A\nB\nC\nD\nE\nF G"),
        ("No\u00ad\u200b\u200e\u200f\u202a\u202e\u2060\u2064\u2066\u2069\ufeff", "No"),
    ]
    for raw, expected in samples:
        assert control_label_visible_text(raw) == expected

    # ZWNJ (\u200c) and ZWJ (\u200d) stay in visible text, but are stripped in match keys.
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    assert "\u200c" in control_label_visible_text(persian)
    assert "\u200d" in control_label_visible_text(family)
    assert "\u200c" not in control_label_key(persian)
    assert "\u200d" not in control_label_key(family)


def test_t1_width_fold_and_control_label_key_boundaries():
    # Exact fullwidth boundaries: 0xFF00 untouched, 0xFF01 ('!') .. 0xFF5E ('~') folded, 0xFF5F untouched.
    assert control_label_width_fold("\uff00\uff01\uff21\uff5a\uff5e\uff5f\u3000") == "\uff00!Az~\uff5f "

    # Smart quotes, guillemets, dashes, and multi-whitespace normalization.
    raw = "  \u2018It\u2019s\u201a \u201b5\u2032 \u201cquote\u201d \u00abguil\u00bb \u2013 \u2014  "
    assert control_label_key(raw, exact=False) == "'It's' '5' \"quote\" \"guil\" - -"

    # exact=True: lowercases, unwraps outer brackets (unless empty inside), strips trailing decoration
    # without collapsing punctuation-only labels to empty string.
    assert control_label_key("  [Map: Foggy Lake!]  ", exact=True) == "map: foggy lake"
    assert control_label_key("[   ]", exact=True) == "[ ]"
    assert control_label_key("[OnlyLeft", exact=True) == "[onlyleft"
    assert control_label_key("OnlyRight]", exact=True) == "onlyright]"
    assert control_label_key("Go...,!?;:\u2026", exact=True) == "go"
    assert control_label_key("...", exact=True) == "..."
    assert control_label_key("?", exact=True) == "?"
    assert control_label_key("...", exact=True) != control_label_key("?", exact=True)


# ---------------------------------------------------------------------------
# T2: Aliases, prompt rows, and hidden stock quick-menu chrome
# ---------------------------------------------------------------------------


def test_t2_aliases_prompt_and_hidden_chrome():
    row = {
        "display_label": "Go right",
        "label": "Ignored raw",
        "id": "choice:2",
        "annotation": "friendly",
        "description": "head east",
        "aliases": ["East", "", None],
        "exact_aliases": ["2: Go right", ""],
    }
    with_ids = control_label_aliases(row, ids=True)
    without_ids = control_label_aliases(row, ids=False)
    assert with_ids == [
        "Go right",
        "choice:2", "choice:2: Go right",
        "friendly", "friendly: Go right",
        "head east", "head east: Go right",
        "East",
        "2: Go right",
    ]
    assert without_ids == [
        "Go right",
        "friendly", "friendly: Go right",
        "head east", "head east: Go right",
        "East",
    ]
    # Fallback to label when display_label absent; empty/None annotation ignored.
    assert control_label_aliases({"label": "Stay", "id": "", "annotation": None}, ids=True) == ["Stay"]

    assert control_label_is_prompt({}) is False
    assert control_label_is_prompt({"caption": True}) is True
    assert control_label_is_prompt({"is_caption": 1}) is True

    # Hidden chrome rules: screen must be _focus_list, nvl, or input.
    for screen in ("_focus_list", "nvl", "input"):
        assert control_label_is_hidden_chrome({"screen": screen, "label": "Q.Load", "actions": ["FileLoad"]}) is True
        assert control_label_is_hidden_chrome({"screen": screen, "display_label": "Save (right click)", "action_names": ["FileSave"]}) is True
        assert control_label_is_hidden_chrome({"screen": screen, "label": "[unlabelled]", "action_strs": ["ShowMenu screen=history"]}) is True
        assert control_label_is_hidden_chrome({"screen": screen, "label": "", "action_strs": ["ShowMenu screen=quest_log"]}) is False
        assert control_label_is_hidden_chrome({"screen": screen, "label": "Attack", "actions": ["FileLoad"]}) is False
        assert control_label_is_hidden_chrome({"screen": screen, "label": "Save", "actions": ["Jump"]}) is False
    assert control_label_is_hidden_chrome({"screen": "hud", "label": "Q.Load", "actions": ["FileLoad"]}) is False


# ---------------------------------------------------------------------------
# T3: Unicode script classifiers & 4-rank partial match lattice
# ---------------------------------------------------------------------------


def test_t3_script_classifiers_and_unicodedata_fallback(monkeypatch):
    # Combining mark (U+0301 COMBINING ACUTE ACCENT, category Mn; U+093E DEVANAGARI VOWEL SIGN AA, Mc)
    assert control_label_letter("a") is True
    assert control_label_letter("5") is True
    assert control_label_letter("\u0301") is True
    assert control_label_letter("\u093e") is True
    assert control_label_letter("-") is False
    assert control_label_letter("\u2014") is False

    # Simulate Ren'Py 6.99.4 missing unicodedata: ASCII punctuation -> False (<=127), non-ASCII -> True (>127).
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "unicodedata":
            raise ImportError("no unicodedata")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert control_label_letter("\x7f") is False
    assert control_label_letter("\x80") is True
    monkeypatch.setattr(builtins, "__import__", real_import)

    # Exact Hangul block boundaries: 0x1100..0x11FF, 0x3130..0x318F, 0xA960..0xA97F, 0xAC00..0xD7FF
    for lo, hi in ((0x1100, 0x1200), (0x3130, 0x3190), (0xA960, 0xA980), (0xAC00, 0xD800)):
        assert control_label_hangul(chr(lo - 1)) is False
        assert control_label_hangul(chr(lo)) is True
        assert control_label_hangul(chr(hi - 1)) is True
        assert control_label_hangul(chr(hi)) is False

    # Exact spaceless block boundaries: 0x0E00..0x109F, 0x1780..0x17FF, >=0x2E80 except Hangul
    for lo, hi in ((0x0E00, 0x10A0), (0x1780, 0x1800)):
        assert control_label_spaceless(chr(lo - 1)) is False
        assert control_label_spaceless(chr(lo)) is True
        assert control_label_spaceless(chr(hi - 1)) is True
        assert control_label_spaceless(chr(hi)) is False
    assert control_label_spaceless(chr(0x2E7F)) is False
    assert control_label_spaceless(chr(0x2E80)) is True
    assert control_label_spaceless("\u4e2d") is True
    assert control_label_spaceless("\ud55c") is False  # Hangul uses spaces!

    # Word chars: letters/digits/combining marks EXCEPT spaceless scripts
    assert control_label_word_char("a") is True
    assert control_label_word_char("\ud55c") is True
    assert control_label_word_char("\u4e2d") is False
    assert control_label_word_char(" ") is False


def test_t3_match_kind_ranks_and_short_script_rules():
    # Rank 0: whole-word prefix; Rank 1: whole word later; Rank 2: prefix mid-word; Rank 3: later word mid-word.
    assert control_label_match_kind("rest now", "rest", inside=True) == 0
    assert control_label_match_kind("take a rest", "rest", inside=True) == 1
    assert control_label_match_kind("take a rest", "rest", inside=False) is None
    assert control_label_match_kind("restart chapter", "rest", inside=True) == 2
    assert control_label_match_kind("please restart", "rest", inside=True) == 3
    # Mid-word starts ("forest", "stalk") never match!
    assert control_label_match_kind("walk into the forest", "rest", inside=True) is None
    assert control_label_match_kind("i stalk the deer", "talk", inside=True) is None
    # Best rank wins when multiple occurrences appear in one text!
    assert control_label_match_kind("please restart or take a rest", "rest", inside=True) == 1

    # Short (<=3 chars) Latin rejected; 4 chars allowed; 2-3 char Hangul / CJK allowed at start or whole segment!
    # A part never ends or starts inside a number: that is another option.
    for label, part in (("buy 10", "buy 1"), ("pay 1,000 gold", "pay 1"), ("wait 1.5 hours", "wait 1"),
                        ("pay 1,500 gold", "500 gold"), ("wait 1.5 hours", "5 hours"),
                        ("buy 1 500", "buy 1"), ("buy 1'500 pears", "buy 1"), ("buy 1 500 pears", "500 pears")):
        assert control_label_match_kind(label, part, inside=True) is None, (label, part)
    assert control_label_match_kind("buy 1 (cheap)", "buy 1", inside=True) == 0
    assert control_label_match_kind("room 1. the attic", "room 1", inside=True) == 0
    assert control_label_match_kind("room 1 2nd floor", "room 1", inside=True) == 0
    assert control_label_match_kind("take 2 1000 volt cells", "take 2", inside=True) == 0
    menu = [{"label": u"Buy 1,000", "id": "a"}, {"label": u"Buy 1\u202f500", "id": "b"}]
    assert match_control_label("Buy 1", menu)[0] is None
    assert match_control_label("Buy 1", [{"label": u"Buy 1\u00a0000", "id": "a"}])[0] is None
    assert control_label_match_kind("buy 10, then buy 1", "buy 1", inside=True) == 1
    assert control_label_match_kind("restart", "re", inside=True) is None
    assert control_label_match_kind("the door", "the", inside=True) is None
    assert control_label_match_kind("\u6771\u4eac\u99c5", "\u6771\u4eac", inside=True) == 0  # label start allowed in CJK
    assert control_label_match_kind("\u5317\u6771\u4eac", "\u6771\u4eac", inside=True) is None  # preceded by CJK letter at end
    assert control_label_match_kind(" \u6771\u4eac\u99c5", "\u6771\u4eac", inside=True) is None  # space before, CJK letter after!
    assert control_label_match_kind("\u5317 \u6771\u4eac \u99c5", "\u6771\u4eac", inside=True) == 1
    assert control_label_match_kind("\u6771\u4eac", "\u6771\u4eac", inside=False) == 0
    assert control_label_match_kind("\ud55c\uad6d\uc5b4 \uc124\uc815", "\uc124\uc815", inside=True) == 1
    assert control_label_match_kind("\ud55c\uad6d\uc5b4", "\ud55c\uad6d", inside=True) is None  # Hangul uses word_char boundaries


# ---------------------------------------------------------------------------
# T4: Ranked matching, 3-tier precedence, digit conflicts & act() integration
# ---------------------------------------------------------------------------


def test_t4_match_control_label_tiers_ties_and_digit_conflicts():
    assert match_control_label("   ", [{"id": "a", "label": "A"}]) == (None, None, False)

    # Digit targets never match by row id alone.
    rows = [{"id": "1", "display_label": "First"}, {"id": "2", "display_label": "1"}]
    found, tied, exact = match_control_label("1", rows)
    assert found is rows[1] and tied is None and exact is True

    # Non-digit ID outranks literal/exact label on another row.
    r1 = {"id": "first", "display_label": "First", "description": "Open \x1b[31mvault"}
    r2 = {"id": "second", "display_label": "Second", "description": "Open vault"}
    assert match_control_label("Open vault", [r1, r2]) == (None, [r1, r2], True)
    r2_id = dict(r2, id="Open vault")
    assert match_control_label("Open vault", [r1, r2_id]) == (r2_id, None, True)

    # Unseen internal ID ("quest_log:Close") never matches partially; "[image button, ...]" skipped in partial.
    close_btn = {"id": "quest_log:Close", "display_label": "Close"}
    img_btn = {"id": "img1", "display_label": "[image button, quest icon]"}
    assert match_control_label("quest", [close_btn, img_btn]) == (None, None, False)
    assert match_control_label("quest_log:Close", [close_btn, img_btn]) == (close_btn, None, True)

    # 3-tier priority: shown choice (even partial!) beats prompt caption and hidden quick-menu chrome!
    prompt = {"id": "cap", "display_label": "Back", "caption": True}
    chrome = {"id": "qback", "screen": "_focus_list", "label": "Back", "actions": ["Rollback"]}
    choice = {"id": "hub", "display_label": "Back to hub"}
    assert match_control_label("Back", [prompt, chrome, choice]) == (choice, None, False)
    # Prompt matches exact-only when no choice matches, and beats chrome.
    assert match_control_label("Back", [prompt, chrome]) == (prompt, None, True)
    assert match_control_label("Bac", [prompt, chrome]) == (None, None, False)
    # Chrome matches exact-only last.
    assert match_control_label("Back", [chrome]) == (chrome, None, True)

    # Prompt and chrome tiers are strictly partial=False even for >=4-char prefixes!
    prompt_long = {"id": "cap2", "display_label": "Choose wisely", "caption": True}
    chrome_long = {"id": "qhist", "screen": "_focus_list", "label": "History", "actions": ["ShowMenu"]}
    assert match_control_label("Choose", [prompt_long, chrome_long]) == (None, None, False)
    assert match_control_label("Hist", [prompt_long, chrome_long]) == (None, None, False)

    # Case-insensitive exact rank (distinct from literal rank), partial=False 4-char rejection,
    # 1-char vs 2-char CJK partial boundary, [image button, ...] before valid row, and label fallback.
    row_case = {"id": "rc", "label": "Walk North!"}
    assert control_label_ranked_match("walk north", [row_case], partial=False) == (row_case, None, True)
    assert control_label_ranked_match("Walk", [row_case], partial=False) == (None, None, False)
    cjk_row = {"id": "cjk:secret", "label": "\u6771\u4eac \u99c5"}
    assert control_label_ranked_match("\u6771", [cjk_row], partial=True) == (None, None, False)
    assert control_label_ranked_match("\u6771\u4eac", [cjk_row], partial=True) == (cjk_row, None, False)
    assert match_control_label("Walk", [img_btn, row_case]) == (row_case, None, False)
    # Partial alias matching must NOT match internal id ("secret_id:Close") and only matches alias prefix!
    alias_row = {"id": "secret_id", "label": " Door ", "description": "wooden gate"}
    assert control_label_ranked_match("secret", [alias_row], partial=True) == (None, None, False)
    assert control_label_ranked_match("gate", [alias_row], partial=True) == (None, None, False)
    assert control_label_ranked_match("wood", [alias_row], partial=True) == (alias_row, None, False)

    # 1-char exact query with no exact match does not run partial (len(exact) < 2).
    assert control_label_ranked_match("x", [{"id": "a", "display_label": "xylophone"}], partial=True) == (None, None, False)

    # Description/annotation partial matches prefix-only (inside=False), while display_label matches inside=True.
    by_desc = {"id": "d1", "display_label": "Potion", "description": "restores health"}
    by_desc_late = {"id": "d2", "display_label": "Elixir", "description": "slowly restores mana"}
    assert match_control_label("restores", [by_desc, by_desc_late]) == (by_desc, None, False)

    # digit_label_conflicts
    controls = [{"number": 1, "label": "5"}, {"number": 2, "label": "[1.]"}, {"number": 3, "label": "3"}]
    assert digit_label_conflicts("", controls) == []
    assert digit_label_conflicts("1a", controls) == []
    assert digit_label_conflicts("3", controls) == []  # row 3 has label "3" -> same row, no conflict!
    assert digit_label_conflicts("1", controls) == [controls[1]]


def test_t4_in_sanitized_ansi_control_labels_preserve_a():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands

    # 1. Sanitized ANSI/control labels preserve wire identity while beating prefix neighbors.
    for raw_label in ("Open \x1b[31mvault", "Open \x1b]0;title\x07vault", "Open \x00vault", "Open\t vault"):
        assert render_game_label(raw_label) == "Open vault"
        gs, ctx, cmds = make_in_memory_ctx()
        rows = [
            {"id": "exact-vault", "display_label": raw_label, "label": raw_label, "source": "button", "type": "shop", "enabled": True},
            {"id": "north-vault", "display_label": "Open vault north", "label": "Open vault north", "source": "button", "type": "shop", "enabled": True},
        ]
        gs.push_event({"type": "game_state", "interactions": rows, "screen_buttons": rows})
        shown = handlers.handle_tool(ctx, "state", {})
        assert "1: Open vault" in handlers.render_tool_result_text(shown)
        res = handlers.handle_tool(ctx, "act", {"target": "Open vault", "wait": False})
        assert res.get("ok") and cmds[-1]["args"]["id"] == "exact-vault"
        assert cmds[-1]["args"]["expected_interaction"]["display_label"] == raw_label


def test_t4_in_act_numeric_menu_reason():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands
    def act_on_numeric_menu(target, by=None):
        gs, ctx, cmds = make_in_memory_ctx()
        labels = ["5", "3", "1"]
        gs.set_pending_request({"type": "choice_request", "id": "m", "choices": labels, "timeline_serial": 1})
        gs.push_event({
            "type": "game_state",
            "choices": labels,
            "screen_buttons": [],
            "interactions": [
                {"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "screen": "", "display_label": lbl}
                for i, lbl in enumerate(labels, 1)
            ],
        })
        handlers.handle_tool(ctx, "state", {})
        params = {"target": target, "wait": False}
        if by is not None:
            params["by"] = by
        return handlers.handle_tool(ctx, "act", params), (cmds[-1]["args"]["id"] if cmds else None)

    amb, sent = act_on_numeric_menu(1)
    assert sent is None and amb["reason"] == "ambiguous_digit_target"
    assert "--by number" in amb["error"] and "--by label" in amb["error"]


def test_t4_in_act_numeric_menu():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands
    def act_on_numeric_menu(target, by=None):
        gs, ctx, cmds = make_in_memory_ctx()
        labels = ["5", "3", "1"]
        gs.set_pending_request({"type": "choice_request", "id": "m", "choices": labels, "timeline_serial": 1})
        gs.push_event({
            "type": "game_state",
            "choices": labels,
            "screen_buttons": [],
            "interactions": [
                {"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "screen": "", "display_label": lbl}
                for i, lbl in enumerate(labels, 1)
            ],
        })
        handlers.handle_tool(ctx, "state", {})
        params = {"target": target, "wait": False}
        if by is not None:
            params["by"] = by
        return handlers.handle_tool(ctx, "act", params), (cmds[-1]["args"]["id"] if cmds else None)
    res_lbl, sent_lbl = act_on_numeric_menu("5", by="label")
    assert res_lbl.get("ok") and sent_lbl == "1"


def test_t4_in_act_numeric_menu_d():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands
    def act_on_numeric_menu(target, by=None):
        gs, ctx, cmds = make_in_memory_ctx()
        labels = ["5", "3", "1"]
        gs.set_pending_request({"type": "choice_request", "id": "m", "choices": labels, "timeline_serial": 1})
        gs.push_event({
            "type": "game_state",
            "choices": labels,
            "screen_buttons": [],
            "interactions": [
                {"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "screen": "", "display_label": lbl}
                for i, lbl in enumerate(labels, 1)
            ],
        })
        handlers.handle_tool(ctx, "state", {})
        params = {"target": target, "wait": False}
        if by is not None:
            params["by"] = by
        return handlers.handle_tool(ctx, "act", params), (cmds[-1]["args"]["id"] if cmds else None)
    res_num, sent_num = act_on_numeric_menu("1", by="number")
    assert res_num.get("ok") and sent_num == "1"


def test_t4_in_act_numeric_menu_e():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands
    def act_on_numeric_menu(target, by=None):
        gs, ctx, cmds = make_in_memory_ctx()
        labels = ["5", "3", "1"]
        gs.set_pending_request({"type": "choice_request", "id": "m", "choices": labels, "timeline_serial": 1})
        gs.push_event({
            "type": "game_state",
            "choices": labels,
            "screen_buttons": [],
            "interactions": [
                {"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "screen": "", "display_label": lbl}
                for i, lbl in enumerate(labels, 1)
            ],
        })
        handlers.handle_tool(ctx, "state", {})
        params = {"target": target, "wait": False}
        if by is not None:
            params["by"] = by
        return handlers.handle_tool(ctx, "act", params), (cmds[-1]["args"]["id"] if cmds else None)
    res_bad_lbl, sent_bad = act_on_numeric_menu("2", by="label")
    assert not res_bad_lbl.get("ok") and sent_bad is None


def test_t4_in_act_numeric_menu_reason_f():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands
    def act_on_numeric_menu(target, by=None):
        gs, ctx, cmds = make_in_memory_ctx()
        labels = ["5", "3", "1"]
        gs.set_pending_request({"type": "choice_request", "id": "m", "choices": labels, "timeline_serial": 1})
        gs.push_event({
            "type": "game_state",
            "choices": labels,
            "screen_buttons": [],
            "interactions": [
                {"id": str(i), "index": i, "choice_index": i, "source": "choice", "type": "choice", "screen": "", "display_label": lbl}
                for i, lbl in enumerate(labels, 1)
            ],
        })
        handlers.handle_tool(ctx, "state", {})
        params = {"target": target, "wait": False}
        if by is not None:
            params["by"] = by
        return handlers.handle_tool(ctx, "act", params), (cmds[-1]["args"]["id"] if cmds else None)
    res_bad_by, _ = act_on_numeric_menu("5", by="index")
    assert res_bad_by["reason"] == "invalid_argument"


def test_t4_in_copied_numbered_lines_walk_right_a():
    from vnflight.bridge import GameState
    def make_in_memory_ctx():
        import json
        from vnflight.client import BridgeClient

        gs = GameState()
        gs.configure_identity(1, "target-spec")
        gs.push_event({"type": "context", "context": "in_game"})
        commands = []
        bc = BridgeClient("http://127.0.0.1:1")

        def get(path, **kwargs):
            params = kwargs.get("params") or {}
            if path == "/transaction":
                nonce = params.get("action_nonce") or params.get("nonce")
                if "ack" in params:
                    gs.acknowledge_action_events(nonce, int(params["ack"]))
                tx = gs.get_action_transaction(nonce, independent="ack" not in params)
                return (200, {"transaction": tx}) if tx else (404, {})
            st_raw = gs.get_state(since=int(params.get("since", 0)))
            st = json.loads(json.dumps(st_raw, default=str))
            return 200, {
                "/state": st,
                "/status": {"status": st["status"], "event_counter": st["event_counter"]},
                "/screen": {"screen": st["screen"]},
                "/pending": {"pending": st["pending_request"]},
                "/game-state": {"game_state": st["game_state"]},
            }[path]

        def post(path, body, **kw):
            if path != "/command":
                return 200, {"ok": True}
            accepted, message, receipt = gs.submit_command_with_ack(body)
            if accepted:
                commands.append(body)
            return (200 if accepted else 409), dict(receipt or {}, ok=accepted, success=accepted, message=message)

        bc._get = get
        bc._post = post
        return gs, handlers.HandlerContext(bc), commands

    # 3. Copied numbered lines ("2: Walk right", "2. Walk right") and annotations.
    gs2, ctx2, cmds2 = make_in_memory_ctx()
    gs2.set_pending_request({
        "type": "choice_request",
        "id": "m2",
        "choices": ["Walk left", "Walk right"],
        "full_items": [{"label": "Walk left", "annotation": "bold"}, {"label": "Walk right", "annotation": "ask"}],
        "timeline_serial": 1,
    })
    gs2.push_event({
        "type": "game_state",
        "choices": ["Walk left", "Walk right"],
        "screen_buttons": [],
        "interactions": [
            {"id": "c1", "index": 1, "choice_index": 1, "source": "choice", "type": "choice", "screen": "choice", "display_label": "Walk left"},
            {"id": "c2", "index": 2, "choice_index": 2, "source": "choice", "type": "choice", "screen": "choice", "display_label": "Walk right"},
        ],
    })
    handlers.handle_tool(ctx2, "state", {})
    assert handlers.handle_tool(ctx2, "act", {"target": "2: Walk", "wait": False, "timeout": 0.2})["reason"] == "target_not_visible"
    assert handlers.handle_tool(ctx2, "act", {"target": "Walk", "wait": False, "timeout": 0.2})["reason"] == "ambiguous_target"
    assert handlers.handle_tool(ctx2, "act", {"target": "2: Walk right  (ask)", "wait": False}).get("ok")
    assert cmds2[-1]["args"]["id"] == "c2"


def test_t4_in_cli_passes_through_act_drag(monkeypatch):
    # 4. CLI passes --by through for act and drag.
    seen_cli = []
    monkeypatch.setattr(cli, "_make_session", lambda *a: object())
    monkeypatch.setattr(cli, "_cli_context", lambda *a, **k: object())
    monkeypatch.setattr(cli, "handle_tool", lambda c, name, p: seen_cli.append((name, dict(p))) or {"error": "stop"})
    monkeypatch.setattr(cli, "_save_session", lambda *a: None)
    parser = cli.build_parser()
    cli.cmd_act(parser.parse_args(["--json", "act", "5", "--by", "label", "--no-wait"]), object())
    cli.cmd_drag(parser.parse_args(["--json", "drag", "1", "--to", "2", "--by", "number"]), object())
    assert [p.get("by") for _, p in seen_cli] == ["label", "number"]


@given(
    labels=st.lists(
        st.text(alphabet="abcdeFGHIJ 123!?", min_size=1, max_size=14),
        min_size=1,
        max_size=6,
    ),
    query=st.text(alphabet="abcdeFGHIJ 123!?", min_size=0, max_size=8),
)
@settings(max_examples=80, deadline=None)
def test_t4_property_tie_symmetry_and_unique_winner(labels, query):
    rows = [{"id": f"row_{i}", "display_label": lbl} for i, lbl in enumerate(labels)]
    found, tied, exact = match_control_label(query, rows)
    assert not (found is not None and tied is not None)
    if found is not None:
        # Reversing row order must still select the exact same unique winner!
        rev_found, rev_tied, rev_exact = match_control_label(query, list(reversed(rows)))
        assert rev_found == found and rev_tied is None and rev_exact is exact
    elif tied is not None:
        assert len(tied) >= 2


def test_t5_partial_digit_label_row_numbered_digit(monkeypatch):
    from vnflight import format as vnflight_format, presented_table
    from vnflight.format import _resolve_label_interaction
    from vnflight.presented_table import PresentedTable
    rows_id = [
        {"id": "quest_log:Close", "display_label": "Close", "label": "Close", "type": "other", "source": "button", "screen": "quest_log"},
        {"id": "hud:Read quest notes", "display_label": "Read quest notes", "label": "Read quest notes", "type": "other", "source": "button", "screen": "hud"},
    ]
    assert _resolve_label_interaction("quest", rows_id).matched["display_label"] == "Read quest notes"
    assert _resolve_label_interaction("quest_log:Close", rows_id).matched["display_label"] == "Close"

    # 2. Digit that is only a label (no row numbered 2) vs digit that is both a displayed number and another row's label.
    only_lbl = handlers._digit_target_refusal("2", [{"number": 1, "label": "2", "id": None, "source": "button"}])
    assert only_lbl["reason"] == "ambiguous_digit_target"
    assert "is a control's label, not a displayed number" in only_lbl["error"]
    assert "both a number" not in only_lbl["error"]

    both_rows = [{"number": 1, "label": "Leave town", "id": "choice:leave"}, {"number": 4, "label": "1", "id": "keypad:one"}]
    both_ref = handlers._digit_target_refusal("1", both_rows)
    assert both_ref["ambiguous_controls"] == both_rows
    assert all(r["id"] in both_ref["error"] for r in both_rows) and "that label" not in both_ref["error"]

    # 3. Interface-specific digit refusal wording across CLI/MCP and act/drag/adjust + static call-site audit.
    for iface in ("cli", "mcp"):
        patch_text_interface(monkeypatch, [iface])
        for tool in ("act", "drag"):
            err = handlers._digit_target_refusal("3", [{"number": 1, "label": "3", "id": None}, {"number": 3, "label": "Go", "id": "go"}], tool)["error"]
            assert f"Repeat the {tool} with" in err and "CLI" not in err
            if iface == "mcp":
                assert "--by" not in err and 'by="number"' in err and 'by="label"' in err
            else:
                assert "by=" not in err and "--by number" in err and "--by label" in err

    patch_text_interface(monkeypatch, ["mcp"])
    for op in ("act", "adjust"):
        adj_rows = [{"number": 1, "label": "2", "id": "vol"}, {"number": 2, "label": "Speed", "id": "speed"}]
        act_call = handlers._ActCall(
            params={}, target="2", act_deadline=0.0, operation=op,
            target_str="2", is_numeric=True, table=PresentedTable(controls=adj_rows, stands=True),
        )
        assert f"Repeat the {op} with" in handlers._resolve_act_target(None, act_call)["error"]

    from vnflight import act_resolution
    d_calls = [
        node
        for mod_file in (handlers.__file__, act_resolution.__file__)
        for node in ast.walk(ast.parse(pathlib.Path(mod_file).read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_digit_target_refusal"
    ]
    assert len(d_calls) == 2
    for dc in d_calls:
        assert len(dc.args) == 3 or any(kw.arg == "tool" for kw in dc.keywords)


def test_t5_auto_retry_preserves_original_request_fingerprint_for_dedup():
    from unittest.mock import patch
    from vnflight import format as vnflight_format, presented_table
    from vnflight.action_outcome import ACTION_SUBMISSION, ActionSubmission, action_request_fingerprint
    def _retry_recover(target: str, recovery_params: dict | None = None):
        shown = {"decision": {}, "controls": [{"number": 1, "label": "Go"}]}
        receipts: dict[str, dict] = {}
        c_ns = SimpleNamespace(presented_decision=shown)
        ctx = handlers.HandlerContext(client=c_ns)
        calls: list[dict] = []
        submitted: list[str] = []

        def composed(context, params):
            calls.append(dict(params))
            if len(calls) == 1:
                return {"ok": False, "reason": "stale_numbered_surface", "_stale_numeric_act": True, "error": "Did not act: changed."}
            tok = ACTION_SUBMISSION.set(ActionSubmission())
            try:
                return handlers._handle_act_pipeline(context, params)
            finally:
                ACTION_SUBMISSION.reset(tok)

        def submit(_context, call_obj):
            submitted.append(call_obj.params.get("target"))
            rec = {
                "ok": True, "success": True, "action_nonce": "retry-nonce", "transaction_state": "accepted",
                "request_fingerprint": ACTION_SUBMISSION.get().request_fingerprint,
            }
            receipts["retry-nonce"] = rec
            call_obj.result, call_obj.finished = rec, True

        with patch.object(_act_handlers, "_handle_act_composed", composed), \
                patch.object(presented_table, "retry_rebind", lambda *_a: shown), \
                patch.object(_act_handlers, "_act_interrupt_requested", lambda *_a: False), \
                patch.object(_act_handlers, "_ACT_RETRY_BACKOFF_S", 0), \
                patch.object(_act_handlers, "_drain_previous_action_before_act", lambda *_a: None), \
                patch.object(_act_handlers, "_read_pre_act_surface", lambda *_a: None), \
                patch.object(_act_handlers, "_resolve_act_target", lambda *_a: None), \
                patch.object(_act_handlers, "_snapshot_pre_act_sequence", lambda *_a: None), \
                patch.object(_act_handlers, "_bind_numeric_act_target", lambda *_a: None), \
                patch.object(_act_handlers, "_submit_act", submit):
            res = handlers._act_with_auto_retry(ctx, {"target": target, "wait": False})
            c_ns.action_transaction = lambda nonce, **_kw: receipts[nonce]
            tok = ACTION_SUBMISSION.set(ActionSubmission())
            try:
                recov = handlers._handle_act_pipeline(
                    ctx, dict(recovery_params or {"target": target}, action_nonce=res["action_nonce"], wait=False)
                )
            finally:
                ACTION_SUBMISSION.reset(tok)
        return calls, submitted, receipts, res, recov

    for tgt in ("Go", "1"):
        calls, submitted, receipts, res, recov = _retry_recover(tgt)
        assert (calls[1]["target"], calls[1]["by"]) == ("1", "number")
        assert res["retry"] == "pending" and res["action_nonce"] == "retry-nonce"
        assert receipts["retry-nonce"]["request_fingerprint"] == action_request_fingerprint(tgt)
        assert recov["deduplicated"] is True and recov["action_nonce"] == "retry-nonce" and submitted == ["1"]

    _, sub_diff, _, _, rec_diff = _retry_recover("Go", {"target": "Stay"})
    assert rec_diff["reason"] == "nonce_payload_mismatch" and sub_diff == ["1"]
    _, _, recs_mode, _, rec_mode = _retry_recover("1", {"target": "1", "by": "label"})
    assert recs_mode["retry-nonce"]["request_fingerprint"] == action_request_fingerprint("1")
    assert rec_mode["reason"] == "nonce_payload_mismatch"


from argparse import Namespace
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sys
from types import SimpleNamespace as NS
from typing import Any
import pytest
from transcript_fakes import Fake, ProbeClient
from vnflight import (
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    lib,
    mcp,
)
from vnflight.action_outcome import action_request_fingerprint, mcp_tool_failed
from vnflight.bridge import GameState
from vnflight.cli import _cli_state_key, build_parser
from vnflight.client import BridgeClient, RESERVATION_PENDING_MESSAGE
from vnflight.credentials import CredentialError, Principal, new_session, update_session
from vnflight.format import (
    _format_inspect_result,
    _late_command_result_text,
    build_wait_data,
    format_event,
    format_state_text,
    format_wait_text,
    set_text_interface,
)
from vnflight.handlers import (
    _STORY_RENDER_SECTIONS_KEY,
    HandlerContext,
    _carry_delivery_gaps,
    _merge_newer_render,
    handle_tool,
    render_tool_result_text,
)
from vnflight.lib import ClientState
from vnflight.presentation import story_section
from vnflight.session_runtime import open_session
from vnflight.shim_schema import shim_payload_error
from inmem_bridge_helpers import _inmem_bridge_client


def test_t6_action_request_fingerprint_separates_operations_and_values() -> None:
    # 1a. action_request_fingerprint separation across operation, adjustment float/int/53-bit, and drag drop_target
    fp_adj = action_request_fingerprint("Power", "adjust", value=1)
    assert fp_adj == action_request_fingerprint("Power", "adjust", value=1.0)
    assert fp_adj != action_request_fingerprint("Power", "adjust", value=2)
    assert action_request_fingerprint("Power", "adjust", value=2**53) != action_request_fingerprint("Power", "adjust", value=2**53 + 1)
    assert fp_adj != action_request_fingerprint("Power")
    assert action_request_fingerprint("Gem", "drag", drop_target="Box") != action_request_fingerprint("Gem", "drag", drop_target="Hole")


def _push_menu(gs: GameState, rid: str, labels: list[str], timeline: int = 1) -> None:
    rows = [
        {"id": f"choice:{i}", "source": "choice", "type": "choice", "index": i,
         "choice_index": i, "display_label": label, "screen": "choice"}
        for i, label in enumerate(labels, 1)
    ]
    gs.set_pending_request({"type": "choice_request", "id": rid, "choices": list(labels),
                            "interactions": rows, "timeline_serial": timeline})
    gs.push_event({"type": "game_state", "choice_request_id": rid, "choices": list(labels),
                   "interactions": rows, "screen_buttons": [], "timeline_serial": timeline})


def _miss_act_submission(client, ctx, args, monkeypatch):
    post = client._post_continuation

    def lose_submission(path, data, **kwargs):
        if path == "/command":
            return 0, {"error": "timed out"}
        return post(path, data, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(client, "_post_continuation", lose_submission)
        return handle_tool(ctx, "act", args)


@pytest.mark.parametrize("boundary", ["reset", "load"])
def test_uncertain_act_cannot_choose_a_new_row_after_reset(tmp_path, monkeypatch, boundary):
    mgr, client, *_ = _inmem_bridge_client(tmp_path, "retry-menu")
    gs = mgr.get(client.credential.binding.slot_id)
    try:
        gs.push_event({"type": "context", "context": "in_game"})
        _push_menu(gs, "first", ["Go left", "Stay"])
        ctx = HandlerContext(client)
        handle_tool(ctx, "state", {})
        args = {"target": "1", "action_nonce": "old", "wait": False}
        first = _miss_act_submission(client, ctx, args, monkeypatch)
        assert first["transaction_state"] == "acceptance_unknown"
        assert client._uncertain_act_commands["old"]["args"]["label"] == "Go left"
        assert gs.consume_command() is None

        if boundary == "reset":
            assert client.reset_bridge()
        else:
            with monkeypatch.context() as mp:
                mp.setattr(client, "command", lambda *a, **kw: {"ok": True, "success": True})
                assert handle_tool(ctx, "load", {"slot": "1-1"})["ok"]
            gs.push_event({"type": "choice_resolved", "request_id": "first"})
        _push_menu(gs, "second", ["Jump", "Leave"], timeline=2)
        if boundary == "load":
            handle_tool(ctx, "wait", {"timeout": 0.2})
        handle_tool(ctx, "state", {})
        retry = handle_tool(ctx, "act", dict(args))
        assert gs.consume_command() is None, retry
        assert retry["reason"] == "outcome_unconfirmed"
        assert not retry["pending"]
        observed = client.wait(action_nonce="old", timeout=0.1).transaction
        assert observed["reason"] == "outcome_unconfirmed" and not observed["pending"]

        handle_tool(ctx, "state", {})
        assert handle_tool(ctx, "act", dict(args, action_nonce="new"))["ok"]
        assert gs.consume_command()["args"]["label"] == "Jump"
    finally:
        gs._durability.close()


@pytest.mark.parametrize("changed", [{"target": "choice:1"}, {"by": "number"}])
def test_retry_without_receipt_preserves_original_selector(tmp_path, monkeypatch, changed):
    mgr, client, *_ = _inmem_bridge_client(tmp_path, "same-row")
    gs = mgr.get(client.credential.binding.slot_id)
    try:
        gs.push_event({"type": "context", "context": "in_game"})
        _push_menu(gs, "first", ["Go left", "Stay"])
        ctx = HandlerContext(client)
        handle_tool(ctx, "state", {})
        args = {"target": "1", "action_nonce": "once", "wait": False}
        assert _miss_act_submission(client, ctx, args, monkeypatch)["transaction_state"] == "acceptance_unknown"
        assert gs.consume_command() is None
        retry = handle_tool(ctx, "act", dict(args, **changed))
        assert gs.consume_command() is None
        assert retry["reason"] == "nonce_payload_mismatch"
        assert handle_tool(ctx, "act", dict(args))["ok"]
        cmd = gs.consume_command()
        assert cmd["nonce"] == "once" and cmd["request_fingerprint"] == action_request_fingerprint("1")
    finally:
        gs._durability.close()


def test_reset_still_allows_lookup_of_a_settled_act(tmp_path):
    mgr, client, *_ = _inmem_bridge_client(tmp_path, "receipt-menu")
    gs = mgr.get(client.credential.binding.slot_id)
    try:
        gs.push_event({"type": "context", "context": "in_game"})
        _push_menu(gs, "first", ["Go left", "Stay"])
        ctx = HandlerContext(client)
        handle_tool(ctx, "state", {})
        args = {"target": "1", "action_nonce": "old", "wait": False}
        assert handle_tool(ctx, "act", args)["ok"]
        assert gs.consume_command()["nonce"] == "old"
        gs.push_event({"type": "command_result", "command": "act", "nonce": "old",
                       "success": True, "label": "Go left", "resolved_as": "choice",
                       "execution_applied": True})
        with gs._lock:
            gs._settle_transaction_locked(gs._act_transactions["old"])
        assert client.reset_bridge()
        handle_tool(ctx, "state", {})
        retry = handle_tool(ctx, "act", args)
        assert retry["deduplicated"] and retry["transaction_state"] == "settled"
        assert retry["execution_applied"] is True
        assert gs.consume_command() is None
    finally:
        gs._durability.close()


def test_t6_action_inmem_bridge_push_menu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for target in ("1", "Go left", "Go le"):
        for wait_flag in (False, True):
            for lost_reply in (False, True):
                mgr, client, _, _, _, _ = _inmem_bridge_client(tmp_path, f"orig-{target[:2]}-{wait_flag}-{lost_reply}")
                gs = mgr.get(client.credential.binding.slot_id)
                assert gs is not None
                try:
                    gs.push_event({"type": "context", "context": "in_game"})
                    _push_menu(gs, "first", ["Go left", "Stay"])
                    ctx = HandlerContext(client)
                    handle_tool(ctx, "state", {})
                    res = handle_tool(ctx, "act", {"target": target, "action_nonce": "once", "wait": False})
                    assert res.get("ok"), res
                    cmd = gs.consume_command()
                    assert cmd["nonce"] == "once" and cmd["args"]["id"] == "choice:1"
                    fp = action_request_fingerprint(target)
                    assert cmd["request_fingerprint"] == fp
                    gs.push_event({"type": "command_result", "command": "act", "nonce": "once", "success": True, "label": "Go left", "resolved_as": "choice", "execution_applied": True, "request_fingerprint": "f" * 64})
                    with gs._lock:
                        rec = gs._act_transactions["once"]
                        gs._settle_transaction_locked(rec)
                        snap = copy.deepcopy(rec)
                    assert gs._persist_transaction_snapshot(snap)
                    gs.push_event({"type": "choice_resolved", "request_id": "first"})
                    _push_menu(gs, "second", ["Go left forever", "Stay instead"])
                    if lost_reply:
                        client._uncertain_act_commands["once"] = client._accepted_act_commands.pop("once")
                    else:
                        client._retire_auto_action_nonce("once", "settled")
                    with monkeypatch.context() as mp:
                        for fn_name in ("_read_pre_act_surface", "_resolve_act_target", "_drain_previous_action_before_act"):
                            mp.setattr(_act_handlers, fn_name, lambda *_a: pytest.fail("Re-resolved a retained act"))
                        replay = handle_tool(ctx, "act", {"target": target, "action_nonce": "once", "wait": wait_flag, "result_timeout": 2})
                    assert replay["deduplicated"] is True and replay["transaction_state"] == "settled"
                    assert replay.get("execution_applied", (replay.get("transaction") or {}).get("execution_applied")) is True
                    assert gs.consume_command() is None and gs.get_action_transaction("once")["request_fingerprint"] == fp
                    with gs._lock:
                        rec["drain_index"] = gs._transaction_event_total(rec)
                        gs._compact_transaction_locked(rec)
                        assert rec["request_fingerprint"] == fp
                        comp = copy.deepcopy(rec)
                    if target == "1" and not wait_flag and not lost_reply:
                        assert gs._persist_transaction_snapshot(comp)
                        rec_gs = GameState()
                        rec_gs._transaction_log_path = gs._transaction_log_path
                        try:
                            rec_gs._load_transaction_journal()
                            assert rec_gs.get_action_transaction("once")["request_fingerprint"] == fp
                        finally:
                            rec_gs._durability.close()
                finally:
                    gs._durability.close()

    for idx_m, change in enumerate(({"target": "Stay"}, {"target": "2"}, {"target": "choice:1"})):
        mgr_m, client_m, _, _, _, _ = _inmem_bridge_client(tmp_path, f"mismatch-{idx_m}")
        gs_m = mgr_m.get(client_m.credential.binding.slot_id)
        try:
            gs_m.push_event({"type": "context", "context": "in_game"})
            _push_menu(gs_m, "first", ["Go left", "Stay"])
            ctx_m = HandlerContext(client_m)
            handle_tool(ctx_m, "state", {})
            assert handle_tool(ctx_m, "act", {"target": "1", "action_nonce": "once", "wait": False}).get("ok")
            assert gs_m.consume_command()["nonce"] == "once"
            mis = handle_tool(ctx_m, "act", {"action_nonce": "once", "wait": False, **change})
            assert mis["reason"] == "nonce_payload_mismatch" and not mis.get("success") and gs_m.consume_command() is None
        finally:
            gs_m._durability.close()

    # 1c. adjust target mode declaration & refusals + inspect shim failure formatting
    adj_tool = next(t for t in mcp._TOOLS if t["name"] == "adjust")
    assert adj_tool["parameters"]["properties"]["by"]["enum"] == ["auto", "number", "label"]
    assert build_parser().parse_args(["adjust", "4", "60", "--by", "number"]).by == "number"

    submitted: list[Any] = []
    ctx_adj = NS(client=NS(command=lambda *a, **_k: submitted.append(a)))
    assert handlers.handle_adjust(ctx_adj, {"target": "4", "value": 60, "by": "bogus"})["reason"] == "invalid_argument"
    assert handlers.handle_adjust(ctx_adj, {"target": "Volume", "value": 60, "by": "number"})["reason"] == "invalid_target"
    assert not submitted


def test_t6_format_inspect_handle_observer() -> None:
    insp_txt = _format_inspect_result(
        {
            "success": True,
            "observer_failures": [{"name": "_vnf_scrape_visible_screens", "count": 50, "last_error": "ValueError"}],
            "adapter_hook_failures": [{"hook": "event", "callback": "on_event", "reason": "raised"}],
            "adapter_api_failures": [{"adapter": "demo", "required": 9, "available": 6, "reason": "shim_api_mismatch"}],
        },
        colour=False,
    )
    assert "observer _vnf_scrape_visible_screens: failed 50 time(s), last ValueError" in insp_txt
    assert "adapter event on_event: raised" in insp_txt
    assert "adapter demo disabled: shim_api_mismatch (requires shim API 9, available 6)" in insp_txt

    sent_i: list[str] = []
    cl_i = NS(
        state=lambda **_k: {"status": "running"},
        state_error=None,
        command=lambda name, **_k: (sent_i.append(name), {"success": True, "observer_failures": [{"name": "record", "count": 3, "last_error": "KeyError"}], "adapter_hook_failures": []})[1],
        slot_prefix=None,
        bridge_url=None,
        last_request_id=None,
    )
    out_i = handlers.handle_inspect(NS(client=cl_i), {})
    assert sent_i == ['inspect']
    assert out_i['observer_failures'] == [{'name': 'record', 'count': 3, 'last_error': 'KeyError'}]
    assert 'adapter_hook_failures' not in out_i


def test_t7_displayed_resolve_label_interaction_mockclient() -> None:
    from host_spec_helpers import MockClient, ScriptedBridgeClient
    from vnflight.format import _resolve_label_interaction

    rows = [
        {"id": "map:STORAGE", "label": "STORAGE", "source": "button", "tooltip": "Requisitions"},
        {"id": "map:KIT", "label": "KIT", "source": "button", "description": "Equipment"},
        {"id": "c1", "label": "Ask", "source": "choice", "annotation": "polite"},
    ]
    for target, row in (
        ("STORAGE — Requisitions", rows[0]),
        ("storage - requisitions", rows[0]),
        ("KIT — Equipment", rows[1]),
        ("Ask (polite)", rows[2]),
        ("Ask — polite", rows[2]),
    ):
        m = _resolve_label_interaction(target, rows)
        assert m.matched is row and m.exact
    assert _resolve_label_interaction("Requisitions", rows).matched is None
    assert _resolve_label_interaction("STORAGE — Requisitions — more", rows).matched is None

    lab = {"id": "map:LAB (current)", "label": "LAB (current)", "source": "button", "annotation": "ARIA station", "is_selected": True}
    comms = {"id": "map:COMMS", "label": "COMMS", "source": "button", "annotation": "Antenna array"}
    for target in ("LAB (current) — ARIA station", "LAB (current) — ARIA station (selected)"):
        m_sel = _resolve_label_interaction(target, [lab, comms])
        assert m_sel.matched is lab and m_sel.exact
    assert _resolve_label_interaction("COMMS — Antenna array (selected)", [lab, comms]).matched is None

    plain = {"id": "a", "label": "Go — North", "source": "button"}
    described = {"id": "b", "label": "Go", "source": "button", "tooltip": "North"}
    m_pri = _resolve_label_interaction("Go — North", [plain, described])
    assert m_pri.matched is plain and m_pri.exact and not m_pri.ambiguous
    m_pfx = _resolve_label_interaction("STORAGE — Req", rows[:2])
    assert m_pfx.matched is None and not m_pfx.ambiguous
    twins = [dict(rows[0], id="s1"), dict(rows[0], id="s2")]
    assert _resolve_label_interaction("STORAGE — Requisitions", twins).ambiguous == twins

    mc_map = MockClient()
    mc_map._state = {
        "status": "waiting_for_input",
        "game_state": {
            "interactions": [
                {"label": "STORAGE", "display_label": "STORAGE", "source": "button", "type": "button", "screen": "map", "tooltip": "Requisitions", "id": "map:STORAGE", "actions": ["Function"]},
                {"label": "KIT", "display_label": "KIT", "source": "button", "type": "button", "screen": "map", "id": "map:KIT", "actions": ["Function"]},
            ]
        },
    }
    res_map = handlers.handle_tool(handlers.HandlerContext(client=mc_map), "act", {"target": "STORAGE — Requisitions", "wait": False})
    assert res_map.get("action_outcome") != "refused" and ("act", "map:STORAGE") in mc_map.action_calls


def test_t7_displayed_wait_panel_handle_act() -> None:
    from host_spec_helpers import MockClient, ScriptedBridgeClient
    def _wait_panel_client(extra=None):
        tag = "waitscreen"
        inter = [
            {"id": "waitscreen:Evening", "display_label": "Evening", "type": "other", "disabled": True, "source": "button", "screen": tag, "index": 1},
            {"id": "waitscreen:0:15", "display_label": "0:15", "type": "other", "disabled": False, "source": "button", "screen": tag, "index": 2},
        ]
        cl = ScriptedBridgeClient(
            state={
                "status": "running",
                "game_state": {
                    "interactions": inter,
                    "screen_buttons": [{"label": r["display_label"], "screen": tag, "index": r["index"], "actions": ["Function"], "disabled": r["disabled"]} for r in inter],
                },
            }
        )
        cl.set_screen(
            {
                "type": "screen_content", "_seq": 50, "overlay_active": True, "overlay_screens": [tag],
                "overlay_generations": {tag: "instance:1"}, "screen_names": {tag: "Wait"}, "screens": ["hud", tag],
                "texts": ["WAIT UNTIL..."], "buttons": [{"label": "Evening", "screen": tag}, {"label": "0:15", "screen": tag}],
                "interactions": inter, **(extra or {}),
            }
        )
        return cl

    c_abs = _wait_panel_client()
    r_abs = handlers.handle_act(handlers.HandlerContext(client=c_abs), {"target": "Sleep", "wait": False})
    assert r_abs["reason"] == "target_not_visible" and "The Wait panel is open." in r_abs["error"] and "back" in r_abs["error"]
    assert not [b for _, b in c_abs.http_posts if b.get("name") == "act"]
    r_dis = handlers.handle_act(handlers.HandlerContext(client=_wait_panel_client()), {"target": "Evening", "wait": False})
    assert r_dis["reason"] == "interaction_disabled" and r_dis["error"] == "Interaction is disabled: 'Evening'. The Wait panel is open."
    r_anon = handlers.handle_act(handlers.HandlerContext(client=_wait_panel_client({"screen_names": {}})), {"target": "Sleep", "wait": False})
    assert "A panel is open." in r_anon["error"] and "waitscreen" not in r_anon["error"]
    r_pas = handlers.handle_act(
        handlers.HandlerContext(client=_wait_panel_client({"overlay_screens": ["waitscreen", "hud_log"], "active_overlays": ["waitscreen"], "screen_names": {"waitscreen": "Wait", "hud_log": "Log"}})),
        {"target": "Evening", "wait": False},
    )
    assert r_pas["error"] == "Interaction is disabled: 'Evening'. The Wait panel is open."
    import hashlib
    from vnflight.action_outcome import action_request_fingerprint
    assert action_request_fingerprint("café") == hashlib.sha256(b'{"operation":"act","target":"caf\\u00e9"}').hexdigest()
    assert handlers._target_was_visible_in_snapshot("", {"screen": {"buttons": [{"label": "Evening"}]}}) is False
    assert handlers._target_was_visible_in_snapshot("Evening", {"screen": {"buttons": [{"label": "Evening"}]}}) is True


def test_tm_choice_on_looser_pass_outranks_caption_prompt_while_unmatched_prompt_survives() -> None:
    from shim_loader import load_shim_functions

    prompt = dict(id="p", display_label="Go north", label="Go north", caption=True)
    shim_match = load_shim_functions("_vnf_match_control_label")["_vnf_match_control_label"]
    for choice_label in ("Go north!", "Go north to the hills"):
        choice = dict(id="2", display_label=choice_label, label=choice_label)
        for matcher in (match_control_label, shim_match):
            matched, tied, _ = matcher("Go north", [prompt, choice])
            assert matched is choice and tied is None

    other = dict(id="2", display_label="Stay", label="Stay")
    for matcher in (match_control_label, shim_match):
        assert matcher("Go north", [prompt, other])[0] is prompt
        assert matcher("Go no", [prompt, other])[0] is None
