"""A selector cannot change meaning between the shown table and native action."""
from vnflight import act_handlers as _act_handlers
import ast
import inspect
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from python_runtime_helpers import python_script_command
from test_menu_numbering_end_to_end import menu_state, read_menu
from test_presented_label_followups import context, menu
from test_session_runtime import running_bridge
from test_shim_static import load_shim_functions, parse_shim_python
from vnflight import handlers, target_matching
from vnflight.action_outcome import action_outcome
from vnflight.format import _resolve_label_interaction, resolve_with_shown_choices


LABEL_TABLE = [
    (["Wait \u2014 listen", "Stay"], "Wait - listen", 0),
    (["[close map]", "close map and leave"], "close map", 0),
    (["[close map]", "close map"], "[close map]", 0),
    (["[close map]", "CLOSE MAP"], "Close Map", None),
    (["Plan A!", "Plan A"], "Plan   A!", 0),
    (["Leave.", "Stay"], "leave", 0),
    (["Say \u201cyes\u201d", "Stay"], 'Say "yes"', 0),
    (["KIT", "The toolkit"], "KIT", 0),
    (["The toolkit", "Stay"], "KIT", False),
    (["Inventory", "Inventory details"], "Inven", None),
    (["Leave town", "Stay"], "Leave", 0),
    (["Sneak out and leave", "Stay"], "and leave", 0),
    (["Alpha", "Beta"], "", False),
    (["\u2026", "Stay"], "?", False),
    (["?", "\u2026"], "?", 0),
    (["[]", "Stay"], "?", False),
    (["[?]", "\u2026"], "?", 0),
    # A looser match never begins inside a word (letters or digits).
    (["I walk into the forest.", "Leave"], "Rest", False),
    (["I stalk the deer.", "Leave"], "Talk", False),
    (["I stalk the deer.", "Talk to Maren"], "Talk", 1),
    (["Unrest in town", "Leave"], "rest", False),
    (["Unrest in town", "Rest a while"], "rest", 1),
    (["[map: Foggy Lake \u2014 45m, safe]", "Leave"], "Foggy Lake", 0),
    (["[map: Foggy Lake \u2014 45m, safe]", "Leave"], "Foggy", 0),
    (["Read quest notes", "Leave"], "quest", 0),
    (["Read Quest notes", "Leave"], "quest no", 0),
    (["Open the inventory", "Leave"], "inven", 0),
    (["Pay 15 coins", "Leave"], "5 coins", False),
    (["Ask about Caf\u00e9 Noir", "Leave"], "\u00e9 noir", False),
    # Hyphens and apostrophes separate words; a target that begins with
    # punctuation names its own boundary.
    (["Ask about the well-known inn", "Leave"], "known inn", 0),
    (["Rowan's camp", "Leave"], "s camp", 0),
    (["Pay the toll (5 coins)", "Leave"], "(5 coins", 0),
    # Scripts written without spaces keep matching inside a line.
    (["\u68ee\u306b\u884c\u304f\u3053\u3068\u306b\u3059\u308b", "Leave"],
     "\u884c\u304f\u3053\u3068", 0),
    (["\u0e09\u0e31\u0e19\u0e08\u0e30\u0e1e\u0e31\u0e01\u0e1c\u0e48\u0e2d\u0e19", "Leave"],
     "\u0e1e\u0e31\u0e01\u0e1c\u0e48\u0e2d\u0e19", 0),
    # An inside-word occurrence does not hide a later word-start one.
    (["Walk the forest, then rest", "Leave"], "rest", 0),
    # One ranked pass by match kind. A whole word beats a match that
    # ends mid-word, so act("Rest") does not click "Restart ..." over a row
    # where rest is a word; a prefix still beats a later word of the same
    # kind, and a tie at the best kind refuses.
    (["Restart the day", "I rest by the fire."], "Rest", 1),
    (["Take a rest", "Yes, rest", "Restart the fire"], "Rest", None),
    (["Rest here", "Restart chapter"], "Rest", 0),
    (["Restart chapter", "Leave"], "Rest", 0),
    (["Restart the day", "Restart the fire"], "Rest", None),
    (["Talkative merchant's tent", "I talk to her"], "Talk", 1),
    (["Waiter, the bill!", "I wait."], "Wait", 1),
    (["Rest by the fire", "Take a rest"], "Rest", 0),
    # Indic vowel signs and viramas, and combining accents, sit inside words.
    (["बेआराम महसूस करो",
      "लड़ो"], "आराम", False),
    (["विश्राम करो", "लड़ो"],
     "राम करो", False),
    (["बेआराम महसूस करो",
      "अब आराम करो"], "आराम", 1),
    (["Visit the éster house", "Leave"], "ster house", False),
    (["Visit the éster house", "Leave"], "éster house", 0),
    # Korean is written with spaces, so Hangul keeps word boundaries.
    (["공격하기 시작", "도망치기"],
     "격하기 시작", False),
    (["지금 공격하기", "도망치기"],
     "공격하기", 0),
    # A 2-3 character Korean or CJK target matches as a whole word;
    # without spaces, that means the label's start or a segment set off by
    # spaces or punctuation. Short Latin targets still never match partially.
    (["한국어로 말하기", "영어 한국어"],
     "한국어", 1),
    (["한국어로 말하기", "Leave"], "한국어", False),
    (["の店へ行く", "Leave"], "の店", 0),
    (["行く: の店", "Leave"], "の店", 0),
    (["魚の店へ行く", "本の店"], "の店", False),
    (["Restart", "Leave"], "re", False),
    (["Dinner", "Leave"], "inn", False),
    (["Walk to the inn", "Leave"], "inn", False),
    (["Go to the tavern", "Leave"], "Go", False),
    (["I rest by the fire.", "Leave"], "I", False),
    # Fullwidth ASCII matches as ASCII, so it keeps Latin word boundaries.
    (["Ｆｏｒｅｓｔ", "Ｌｅａｖｅ"],
     "ｒｅｓｔ", False),
    (["Ｆｏｒｅｓｔ", "Ｌｅａｖｅ"], "rest", False),
    (["Ｆｏｒｅｓｔ", "Ｌｅａｖｅ"], "forest", 0),
    (["Ｔａｋｅ　ａ　ｒｅｓｔ", "Leave"], "rest", 0),
]


@pytest.mark.parametrize("labels,target,expected", LABEL_TABLE)
def test_resolvers_obey_one_independently_specified_label_table(labels, target, expected):
    rows = [dict(id="row:" + str(i), index=i + 1, source="choice",
                 display_label=label) for i, label in enumerate(labels)]
    shim = load_shim_functions("_vnf_resolve_act_interaction", namespace={
        "_vnf_current_interactions": rows,
    })
    public = _resolve_label_interaction(target, rows)
    native, ties = shim["_vnf_resolve_act_interaction"]({"label": target})
    assert public.matched == native and public.ambiguous == ties
    if expected is False:
        assert native is None and not ties
    elif expected is None:
        assert native is None and len(ties) == 2
    else:
        assert native is rows[expected] and ties is None


@pytest.mark.parametrize("description,label,expected", [
    # A description prefix ending mid-word does not beat a whole-word label.
    ("Restores 2 health", "I rest by the fire.", 1),
    # At the same kind the description counts as much as a label prefix.
    ("Rest 2 hours", "I rest by the fire.", 0),
    ("Rest 2 hours", "Restart the day", 0),
    ("Restores 2 health", "Restart the day", None),
])
def test_description_counts_no_higher_than_the_label_at_the_same_kind(description, label, expected):
    rows = [dict(id="row:0", index=1, source="choice", display_label="Make camp",
                 description=description),
            dict(id="row:1", index=2, source="choice", display_label=label)]
    shim = load_shim_functions("_vnf_resolve_act_interaction", namespace={
        "_vnf_current_interactions": rows,
    })
    public = _resolve_label_interaction("Rest", rows)
    native, ties = shim["_vnf_resolve_act_interaction"]({"label": "Rest"})
    assert public.matched == native and public.ambiguous == ties
    if expected is None:
        assert native is None and len(ties) == 2
    else:
        assert native is rows[expected] and ties is None


def _shown_match(choices, target, rows=None):
    labels = [c["label"] if isinstance(c, dict) else c for c in choices]
    rows = rows or [dict(id="choice:%d" % i, index=i, source="choice", type="choice",
                         display_label=label) for i, label in enumerate(labels, 1)]
    return resolve_with_shown_choices(_resolve_label_interaction, target, rows, choices)


@pytest.mark.parametrize("choices,target,expected", [
    (["Restart the day", "I rest by the fire."], "Rest", "I rest by the fire."),
    (["Restart chapter", "Leave"], "Rest", "Restart chapter"),
    (["Ｆｏｒｅｓｔ", "Leave"], "ｒｅｓｔ", None),
    (["Restart", "Leave"], "re", None),
    (["本の店", "の店へ行く"], "の店",
     "の店へ行く"),
    (["Take a rest", "Yes, rest"], "Rest", None),
    (["I walk into the forest.", "Leave"], "Rest", None),
    ([{"label": "Go left", "annotation": "friendly"}, "Restart"], "friendly: go", "Go left"),
    ([{"label": "Go left", "annotation": "friendly"}, "Restart"], "go left  (friendly)", "Go left"),
    ([{"label": "Go left", "annotation": "friendly"}, "Restart"], "Go left (friendly)", "Go left"),
    ([{"label": "Go left", "annotation": "friendly"}, "Restart"], "friendly", "Go left"),
])
def test_shown_choice_forms_use_the_same_match_kinds(choices, target, expected):
    """Annotated forms a choice was printed in join the one label matcher."""
    match = _shown_match(choices, target)
    assert (match.matched or {}).get("display_label") == expected


def test_numbered_duplicate_labels_require_consistent_identity():
    rows = [dict(id=name, source="choice", display_label="Stay") for name in ("b", "a")]
    printed = [dict(id=name, label="Stay", index=i) for i, name in enumerate(("a", "b"), 1)]

    def match():
        return resolve_with_shown_choices(
            _resolve_label_interaction, "1: Stay", rows, [], printed=printed).matched

    assert match() is rows[1]
    rows[0]["choice_index"], rows[1]["choice_index"] = 1, 2
    assert match() is None  # The ids and choice indices contradict each other.
    for row in rows:
        row.pop("choice_index")
    for choice in printed:
        choice.pop("id")
    assert match() is None  # Array position alone cannot distinguish the two.


def test_shown_annotation_is_exact_only_when_typed_whole():
    choices = [{"label": "Go left", "annotation": "friendly"}, "Restart"]
    assert _shown_match(choices, "Go left  (friendly)").exact
    partial = _shown_match(choices, "friendly: go")
    assert partial.matched and not partial.exact


def test_partial_target_never_matches_an_internal_id():
    """Only Close was shown; a part of its id must not reach it."""
    rows = [dict(id="quest_log:Close", index=1, source="button", type="choice",
                 screen="quest_log", label="Close", display_label="Close", action_names=["Return"])]
    choices = [{"label": "Close", "id": "quest_log:Close", "index": 1}]
    match = _shown_match(choices, "quest", rows)
    assert match.matched is None and not match.ambiguous
    assert _shown_match(choices, "quest_log:Close", rows).matched is rows[0]


def test_annotated_form_returns_the_callers_rows_and_ties_refuse():
    rows = [dict(id="a", index=1, source="choice", type="choice", display_label="Yes"),
            dict(id="b", index=2, source="button", type="choice", display_label="Yes")]
    match = _shown_match([{"label": "Yes", "annotation": "agree"}], "Yes  (agree)", rows)
    assert match.matched is None and match.ambiguous == rows
    assert all(any(row is original for original in rows) for row in match.ambiguous)


def _quick_menu_row(label, action, index):
    return dict(id="_focus_list:" + label, index=index, source="button", screen="_focus_list",
                display_label=label, label=label, actions=[action], action_names=[action])


@pytest.mark.parametrize("target,extra,expected", [
    # act("Load") once clicked the unprinted quick-menu Q.Load.
    ("Load", [], None),
    ("Save", [], None),
    ("Load", ["Load the cart"], "Load the cart"),
    # An exact label still names chrome: the quick menu is on screen.
    ("Q.Load", [], "Q.Load"),
    ("q.save", [], "Q.Save"),
])
def test_unprinted_quick_menu_answers_only_to_its_exact_label(target, extra, expected):
    rows = [_quick_menu_row("Q.Save", "FileSave", 1), _quick_menu_row("Q.Load", "FileLoad", 2),
            _quick_menu_row("Skip", "Skip", 3)]
    rows += [dict(id="story:" + label, index=10 + i, source="button", screen="say_extras",
                  display_label=label, label=label, actions=["Jump"])
             for i, label in enumerate(extra)]
    shim = load_shim_functions("_vnf_resolve_act_interaction", namespace={
        "_vnf_current_interactions": rows,
    })
    public = _resolve_label_interaction(target, rows)
    native, ties = shim["_vnf_resolve_act_interaction"]({"label": target})
    assert public.matched == native and public.ambiguous == ties is None
    assert (native and native["display_label"]) == expected


# Printed choices against the unprinted quick menu (Back, Skip,
# Save, History, Prefs). Expected is the printed label, "chrome:<label>" for
# a quick-menu row, or None for a refusal.
CHROME_TABLE = [
    (["Back to hub", "Leave"], "back", "Back to hub"),
    (["Skip the queue", "Leave"], "skip", "Skip the queue"),
    (["History lesson", "Leave"], "history", "History lesson"),
    (["Save the cat", "Leave"], "save", "Save the cat"),
    (["Back", "Leave"], "Back", "Back"),
    (["Save", "Leave"], "Save", "Save"),
    (["Go on", "Leave"], "Back", "chrome:Back"),
    (["Go on", "Leave"], "_focus_list:Skip", "chrome:Skip"),
    (["Go on", "Leave"], "hist", None),
]


def _chrome_rows(labels):
    chrome = [_quick_menu_row(label, action, 20 + i) for i, (label, action) in enumerate((
        ("Back", "Rollback"), ("Skip", "Skip"), ("Save", "ShowMenu"), ("History", "ShowMenu"),
        ("Prefs", "ShowMenu")))]
    return [dict(id="row:" + str(i), index=i + 1, source="choice", display_label=label)
            for i, label in enumerate(labels)] + chrome


def _chrome_expected(row):
    if row is None:
        return None
    return ("chrome:" if row["id"].startswith("_focus_list:") else "") + row["display_label"]


@pytest.mark.parametrize("labels,target,expected", CHROME_TABLE)
def test_printed_rows_rank_before_unprinted_quick_menu(labels, target, expected):
    rows = _chrome_rows(labels)
    shim = load_shim_functions("_vnf_resolve_act_interaction", namespace={
        "_vnf_current_interactions": rows,
    })
    public = _resolve_label_interaction(target, rows)
    native, ties = shim["_vnf_resolve_act_interaction"]({"label": target})
    assert public.matched == native and public.ambiguous == ties is None
    assert _chrome_expected(native) == expected


@pytest.mark.parametrize("labels,target,expected", LABEL_TABLE)
def test_label_table_holds_without_unicodedata(monkeypatch, labels, target, expected):
    """Ren'Py 6.99.4's Windows Python has no unicodedata: non-ASCII then
    joins words, which may only refuse, never match inside a word."""
    import sys
    monkeypatch.setitem(sys.modules, "unicodedata", None)
    rows = [dict(id="row:" + str(i), display_label=label) for i, label in enumerate(labels)]
    matched, ties, _ = target_matching.match_control_label(target, rows)
    if expected is False:
        assert matched is None and not ties
    elif expected is None:
        assert matched is None and len(ties) == 2
    else:
        assert matched is rows[expected] and ties is None


def test_generated_shim_policy_is_exactly_the_package_policy():
    shim = Path(__file__).parents[1].joinpath("vnflight.rpy").read_text(encoding="utf-8")
    generated = shim.split("    # BEGIN GENERATED TARGET MATCHING\n", 1)[1].split(
        "    # END GENERATED TARGET MATCHING", 1)[0]
    generated = "\n".join(line[4:] if line.startswith("    ") else line
                          for line in generated.splitlines())
    generated = re.sub(r"\b_vnf_(control_label_\w+|match_control_label|digit_label_conflicts)\b",
                       r"\1", generated)
    generated = re.sub(r"\b_vnf_bi_(\w+)\(", r"\1(", generated)  # store-safe built-in aliases
    expected = [node for node in ast.parse(inspect.getsource(target_matching)).body
                if isinstance(node, ast.FunctionDef) and node.name != "digit_label_conflicts"]
    assert ast.dump(ast.parse(generated), include_attributes=False) == ast.dump(
        ast.Module(body=expected, type_ignores=[]), include_attributes=False)


@pytest.mark.parametrize("scrape", [False, True])
def test_ascii_dash_cannot_bind_a_stale_label_to_the_current_menu(running_bridge, scrape):
    state, ctx = context(running_bridge)
    menu(state, "before", ["Wait \u2014 listen", "Stay"], scrape=scrape)
    handlers.handle_tool(ctx, "state", {})
    state.push_event(dict(type="choice_resolved", request_id="before"))
    menu(state, "after", ["Wait \u2014 listen carefully", "Go"], scrape=scrape)
    result = handlers.handle_tool(ctx, "act", {"target": "Wait - listen", "wait": False})
    assert result["reason"] == "stale_presented_surface", result
    assert result["execution_applied"] is False
    assert not state._act_transactions and state.consume_command() is None


def test_decorative_close_label_wins_before_leave_prefix(running_bridge):
    state, ctx = context(running_bridge)
    menu(state, "menu", ["[close map]", "close map and leave"])
    handlers.handle_tool(ctx, "state", {})
    result = handlers.handle_tool(ctx, "act", {"target": "close map", "wait": False})
    assert result.get("ok"), result
    assert state.consume_command()["args"]["id"] == "choice:1"


@pytest.mark.parametrize("target", ["1", "2"])
def test_digit_label_cannot_silently_mean_a_different_number(target):
    raw = menu_state()
    row = raw["game_state"]["interactions"][-1]
    row["display_label"] = target
    raw["game_state"]["screen_buttons"][-1]["label"] = target
    ctx, _ = read_menu(raw, True, "state")
    result = handlers.handle_tool(ctx, "act", {"target": target, "wait": False})
    assert result["reason"] == "ambiguous_digit_target"
    assert row["id"] in result["error"]
    assert result["execution_applied"] is False and result["action_outcome"] == "refused"
    assert not [call for call in ctx.client.action_calls if call[0] == "act"]
    result = handlers.handle_tool(ctx, "act", {"target": row["id"], "wait": False})
    assert result.get("ok"), result
    assert [call for call in ctx.client.action_calls if call[0] == "act"] == [("act", row["id"])]


@pytest.mark.parametrize("target", ["", " \t ", None, [], True])
def test_empty_or_malformed_target_never_submits(target):
    ctx, _ = read_menu(menu_state(), True, "state")
    result = handlers.handle_tool(ctx, "act", {"target": target, "wait": False})
    assert result["reason"] == "invalid_target"
    assert result["execution_applied"] is False
    assert action_outcome(result) == "refused"
    assert not [call for call in ctx.client.action_calls if call[0] == "act"]


def test_surface_read_exception_cannot_fall_through_to_dispatch(monkeypatch):
    ctx, _ = read_menu(menu_state(), True, "state")
    monkeypatch.setattr(_act_handlers, "handle_state",
                        lambda *_: (_ for _ in ()).throw(ValueError("fixture")))
    result = handlers.handle_act(ctx, {"target": "Go left", "wait": False})
    assert result["reason"] == "act_state_unavailable"
    assert result["execution_applied"] is False
    assert not [call for call in ctx.client.action_calls if call[0] == "act"]


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
def test_invalid_acceptance_budget_refuses_before_send(timeout):
    ctx, _ = read_menu(menu_state(), True, "state")
    result = handlers.handle_act(ctx, {"target": "Go left", "accept_timeout": timeout})
    assert result["reason"] == "invalid_accept_timeout"
    assert result["execution_applied"] is False
    assert not [call for call in ctx.client.action_calls if call[0] == "act"]


def test_inside_word_target_refuses_and_word_target_still_acts(running_bridge):
    """act("Rest") once picked "I walk into the forest."."""
    state, ctx = context(running_bridge)
    menu(state, "menu", ["I walk into the forest.", "I stalk the deer.", "Leave"])
    handlers.handle_tool(ctx, "state", {})
    for target in ("Rest", "Talk"):
        result = handlers.handle_tool(ctx, "act", {"target": target, "wait": False})
        assert result["reason"] == "target_not_visible", result
        assert result["execution_applied"] is False
        assert state.consume_command() is None
    result = handlers.handle_tool(ctx, "act", {"target": "the deer", "wait": False})
    assert result.get("ok"), result
    assert state.consume_command()["args"]["id"] == "choice:2"


def test_snapshot_visibility_uses_the_act_matcher():
    snapshot = {"request": {"choices": [{"display_label": "I walk into the forest."},
                                        {"display_label": "Rowan's camp"}]}}
    assert not handlers._target_was_visible_in_snapshot("Rest", snapshot)
    assert handlers._target_was_visible_in_snapshot("the forest", snapshot)
    assert handlers._target_was_visible_in_snapshot("I walk", snapshot)
    assert handlers._target_was_visible_in_snapshot("s camp", snapshot)
    # One control listed under two surfaces is not a tie.
    twice = {"screen": {"interactions": [{"display_label": "KIT"}],
                        "screen_buttons": [{"label": "KIT"}]}}
    assert handlers._target_was_visible_in_snapshot("KIT", twice)


def test_generated_shim_policy_runs_the_label_table_under_python2(tmp_path):
    """The shim's generated matcher gives the host's answers on the SDK's Python 2."""
    executable = Path(os.environ.get("VNFLIGHT_PYTHON2", os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..",
        "renpy-7.5.2-sdk/lib/py2-windows-x86_64/python.exe")))
    if not executable.is_file():
        pytest.skip("Set VNFLIGHT_PYTHON2 to run the actual Python 2 fixture gate")
    names = {"_vnf_" + node.name for node in ast.parse(inspect.getsource(target_matching)).body
             if isinstance(node, ast.FunctionDef) and node.name != "digit_label_conflicts"}
    source = "\n\n".join(ast.unparse(node) for node in parse_shim_python().body
                         if isinstance(node, ast.FunctionDef) and node.name in names)
    cases = []
    tables = ([(labels, target, [dict(id="row:" + str(i), display_label=label)
                                 for i, label in enumerate(labels)])
               for labels, target, _ in LABEL_TABLE]
              + [(labels, target, _chrome_rows(labels)) for labels, target, _ in CHROME_TABLE])
    for labels, target, rows in tables:
        matched, ties, exact = target_matching.match_control_label(target, rows)
        cases.append(dict(rows=rows, target=target, expected=[
            matched and matched["id"], [row["id"] for row in ties or ()], exact]))
    payload = tmp_path / "cases.json"
    payload.write_text(json.dumps({"source": source, "cases": cases}), encoding="utf-8")
    runner = tmp_path / "probe.py"
    runner.write_text(PY2_MATCH_PROBE, encoding="utf-8")
    result = subprocess.run(python_script_command(executable, runner, payload), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "label cases passed: %d" % len(cases) in result.stdout, result.stdout


PY2_MATCH_PROBE = r'''# -*- coding: utf-8 -*-
from __future__ import unicode_literals, print_function
import __builtin__, __future__, io, json, sys
data = json.loads(io.open(sys.argv[1], encoding="utf-8").read())
namespace = {}
for name in ("all", "any", "next", "round", "sum", "id", "min", "max", "iter", "sorted",
             "reversed", "vars", "slice", "zip", "abs", "ord", "chr", "hash", "open",
             "frozenset", "type"):
    namespace["_vnf_bi_" + name] = getattr(__builtin__, name)
# Ren'Py compiles game Python with unicode_literals, as the shim block runs.
exec(compile(data["source"], "generated", "exec",
             __future__.unicode_literals.compiler_flag, True), namespace)
for case in data["cases"]:
    matched, ties, exact = namespace["_vnf_match_control_label"](case["target"], case["rows"])
    got = [matched and matched["id"], [row["id"] for row in ties or ()], exact]
    if got != case["expected"]:
        print("MISMATCH", repr(case["target"]), got, case["expected"])
        sys.exit(1)
print("label cases passed: %d" % len(data["cases"]))
'''
