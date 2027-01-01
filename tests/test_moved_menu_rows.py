"""A menu screen may sort its rows, and a menu is read without extra effects."""
import ast
from types import SimpleNamespace as NS

import pytest

from engine_visible_text import engine as text_engine
from test_autoskip_disabled_information import menu_pipeline
from test_modal_reachability import engine, sdk_node
from test_rendered_text_fidelity import engine as substitution_engine
from test_shim_static import shim_nodes
from test_visible_action_scrape import Button, Return


def run_menu(rows, arrange, choose, modal=False, draw=list):
    """Draw *rows* through the SDK's own choice actions; return what ran."""
    e = engine()
    ns, r = e.ns, e.ns["renpy"]
    ns["vnf_player"].auto_skip_single_choice = False
    r.exports.in_fixed_rollback = lambda: False
    r.game.persistent = NS(_chosen={})
    r.config.fix_rollback_without_choice = False
    sdk = dict(renpy=r, Action=object)
    nodes = [sdk_node("8.5.2", name) for name in ("ChoiceActionBase", "ChoiceReturn")]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<SDK>", "exec"), sdk)
    choice_return = sdk["ChoiceReturn"]
    r.ui.ChoiceReturn = choice_return
    ns["_vnf_runtime"].action_binding_types[(False, id(choice_return))] = (choice_return, "ChoiceReturn")
    seen = {}

    def native(items):
        root = e.add("choice", modal=modal)
        entries = [(label, choice_return(label, value, e.p.contexts[-1].current)) for label, value in items]
        root.scope["items"] = entries
        arrange(entries, choice_return)
        controls = draw(entries)
        root.children = [Button(label, action) for label, action in controls]
        root.child = root.children[-1]
        r.display.focus.focus_list[:] = [NS(screen=root, x=50, y=50 + i * 80, w=200, h=50, widget=w)
                                         for i, w in enumerate(root.children)]
        e.publish()
        plan = ns["_vnf_plan_choice"](ns["_vnf_current_menu_context"][0], choose)
        drawn = [label for widget, (label, action) in zip(root.children, controls) if widget is plan["widget"]]
        seen.update(action=drawn[0] if drawn else None, error=plan["error"])
        if modal:
            seen["blocked_by"] = ns["_vnf_has_modal_overlay"]()
        return 0

    ns["_vnf_original_display_menu"] = ns["_vnf_sdk_display_menu"] = native
    ns["_vnf_make_menu_wrapper"](native)(rows)
    e.p.bridge._durability.close()
    return seen


def by_label(rows, sdk):
    rows.sort(key=lambda row: row[0])


@pytest.mark.parametrize("arrange", [lambda rows, sdk: None, by_label, lambda rows, sdk: rows.reverse()],
                         ids=["as is", "sorted", "reversed"])
@pytest.mark.parametrize("choose,label", [(1, "Walk"), (2, "Run")])
def test_a_choice_runs_its_own_row_wherever_the_screen_put_it(arrange, choose, label):
    assert run_menu([("Walk", 0), ("Run", 0)], arrange, choose) == dict(action=label, error=None)


def test_a_row_the_screen_removed_is_refused():
    seen = run_menu([("Walk", 0), ("Run", 0)], lambda rows, sdk: rows.pop(0), 1)
    assert seen["action"] is None and seen["error"]


@pytest.mark.parametrize("value", [0, 1], ids=["same value", "own value"])
@pytest.mark.parametrize("rebuild", [
    lambda label, action, sdk: (label, Return(action.value)),
    lambda label, action, sdk: (label, sdk(label, action.value, None)),
    lambda label, action, sdk: (label, sdk("> " + label, action.value, action.location)),
], ids=["plain return", "no location", "other label"])
@pytest.mark.parametrize("choose,label", [(1, "Walk"), (2, "Run")])
def test_a_rebuilt_row_is_found_by_its_label_not_its_position(value, rebuild, choose, label):
    def arrange(rows, sdk):
        by_label(rows, sdk)
        rows[:] = [rebuild(name, action, sdk) for name, action in rows]

    assert run_menu([("Walk", 0), ("Run", value)], arrange, choose) == dict(action=label, error=None)


def test_a_rebuilt_row_nothing_names_runs_only_by_a_value_of_its_own():
    def arrange(rows, sdk):
        by_label(rows, sdk)
        rows[:] = [("Option %d" % n, Return(action.value)) for n, (_label, action) in enumerate(rows)]

    assert run_menu([("Walk", 0), ("Run", 1)], arrange, 1) == dict(action="Option 1", error=None)
    seen = run_menu([("Walk", 0), ("Run", 0)], arrange, 1)
    assert seen["action"] is None and seen["error"]


def test_a_rebuilt_row_that_names_another_choice_is_refused():
    def arrange(rows, sdk):
        by_label(rows, sdk)
        rows[:] = [("%d) %s" % (n + 1, label), Return(n)) for n, (label, _action) in enumerate(rows)]

    for choose in (1, 2):
        seen = run_menu([("Walk", 0), ("Run", 1)], arrange, choose)
        assert seen["action"] is None and seen["error"]


def test_a_numbered_row_is_still_found_by_the_label_in_it():
    def arrange(rows, sdk):
        by_label(rows, sdk)
        rows[:] = [("%d) %s" % (n + 1, label), Return(action.value)) for n, (label, action) in enumerate(rows)]

    assert run_menu([("Walk", 0), ("Run", 0)], arrange, 1) == dict(action="2) Walk", error=None)


def test_equal_rows_are_told_apart_only_in_an_untouched_order():
    rows = [("Take", 0), ("Leave", 1), ("Take", 0)]
    assert run_menu(rows, lambda entries, sdk: None, 1) == dict(action="Take", error=None)
    for arrange in (lambda entries, sdk: entries.insert(0, entries.pop()), lambda entries, sdk: entries.pop(0)):
        for choose in (1, 3):
            seen = run_menu(rows, arrange, choose)
            assert seen["action"] is None and seen["error"]
        assert run_menu(rows, arrange, 2) == dict(action="Leave", error=None)


def test_an_entry_holding_another_rows_action_is_refused():
    def arrange(rows, sdk):
        (walk, _), (run, action) = rows
        rows[:] = [(walk, action), (run, Return(0))]

    seen = run_menu([("Walk", 0), ("Run", 0)], arrange, 1)
    assert seen["action"] is None and seen["error"]
    assert run_menu([("Walk", 0), ("Run", 0)], arrange, 2) == dict(action="Run", error=None)


@pytest.mark.parametrize("value", [0, 1], ids=["same value", "own value"])
@pytest.mark.parametrize("decorate", ["%s", "1) %s"])
def test_a_control_drawn_with_another_choices_text_is_refused(value, decorate):
    def swapped(entries):
        (walk, first), (run, second) = entries
        return [(decorate % run, first), (decorate % walk, second)]

    for draw in (swapped, lambda entries: swapped(entries)[:1]):
        seen = run_menu([("Walk", 0), ("Run", value)], lambda entries, sdk: None, 1, draw=draw)
        assert seen["action"] is None and seen["error"]


@pytest.mark.parametrize("text", ["2. %s", "%s (before you Run)", "", "???"])
def test_a_decorated_or_textless_control_still_runs_its_own_action(text):
    def draw(entries):
        return [(text % label if "%" in text else text, action) for label, action in entries]

    rows = [("Walk", 0), ("Run", 1)]
    assert run_menu(rows, lambda entries, sdk: None, 1, draw=draw)["error"] is None


def test_lettered_rows_are_not_named_by_their_letter():
    def arrange(rows, sdk):
        rows.reverse()
        rows[:] = [("%s) %s" % ("AB"[n], label), action) for n, (label, action) in enumerate(rows)]

    for choose, text in ((1, "B) A"), (2, "A) B")):
        assert run_menu([("A", 0), ("B", 1)], arrange, choose) == dict(action=text, error=None)


def test_a_numbered_number_is_not_another_choice():
    def arrange(rows, sdk):
        rows.reverse()
        rows[:] = [("%d) %s" % (n + 1, label), action) for n, (label, action) in enumerate(rows)]

    for choose, text in ((1, "3) 1"), (2, "2) 2"), (3, "1) 3")):
        assert run_menu([("1", 0), ("2", 1), ("3", 2)], arrange, choose) == dict(action=text, error=None)


@pytest.mark.parametrize("arrange", [lambda rows, copied: rows.insert(0, copied), lambda rows, copied: rows.append(copied),
                                     lambda rows, copied: rows.__setitem__(1, copied)],
                         ids=["before", "after", "instead of the other"])
def test_a_copied_row_leaves_the_choice_ambiguous(arrange):
    def add_copy(rows, sdk):
        label, action = rows[0]
        arrange(rows, (label, sdk(label, action.value, action.location)))

    def draw(entries):
        return [("%s (offer %d)" % (label, n), action) for n, (label, action) in enumerate(entries)]

    seen = run_menu([("Walk", 0), ("Run", 1)], add_copy, 1, draw=draw)
    assert seen["action"] is None and seen["error"]


def test_a_copy_under_an_equal_caption_leaves_the_choice_ambiguous():
    def arrange(rows, sdk):
        label, action = rows[0]
        rows[1] = (label, sdk(label, action.value, action.location))

    seen = run_menu([("Walk", 0), ("Walk", 1)], arrange, 1)
    assert seen["action"] is None and seen["error"]


def test_a_rebuilt_row_numbered_like_another_choice_is_refused():
    def arrange(rows, sdk):
        rows[:] = [("%d) %s" % (n + 1, label), Return(action.value)) for n, (label, action) in enumerate(rows)]

    seen = run_menu([("2", 0), ("1", 1)], arrange, 1)
    assert seen["action"] is None and seen["error"]


def test_ten_numbered_rows_all_stay_available():
    def arrange(rows, sdk):
        rows[:] = [("%d) %s" % (n + 1, label), Return(action.value)) for n, (label, action) in enumerate(rows)]

    rows = [(str(n), n - 1) for n in range(21, 30)] + [("Leave", 9)]
    assert run_menu(rows, arrange, 10) == dict(action="10) Leave", error=None)
    rows = [(str(n), n - 1) for n in range(1, 10)] + [("Leave", 9)]
    assert run_menu(rows, arrange, 10) == dict(action="10) Leave", error=None)


def test_rows_that_exchanged_their_actions_are_refused():
    def arrange(rows, sdk):
        (walk, first), (run, second) = rows
        rows[:] = [(walk, second), (run, first)]

    for choose in (1, 2):
        seen = run_menu([("Walk", 0), ("Run", 0)], arrange, choose)
        assert seen["action"] is None and seen["error"]


def test_a_sorted_modal_menu_does_not_block_its_own_choices():
    seen = run_menu([("Walk", 0), ("Run", 1)], by_label, 1, modal=True)
    assert seen == dict(action="Walk", error=None, blocked_by=None)


@pytest.mark.parametrize("staged,cut", [(True, "{done}"), (False, "{done}"), (False, "[cut]")])
def test_prompt_cut_off_by_done_is_not_told_in_full(staged, cut):
    p, items, publish, client = menu_pipeline([("enabled", "Continue")])
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    ns["renpy"].config.narrator_menu = True
    sdk = text_engine("8.5.2")
    ns["renpy"].text, ns["renpy"].character = sdk.text, sdk.character
    words, _widget, _config = substitution_engine("8.5.2", dict(cut="{done}"))
    ns["renpy"].substitutions, ns["renpy"].translation = words.substitutions, words.translation
    ns["_vnf_pending_menu_caption"] = [None]
    names = ["_vnf_stage_menu_caption", "_vnf_attach_pending_menu_caption",
             "_vnf_commit_pending_menu_caption", "_vnf_flush_pending_menu_caption",
             "_vnf_restore_raw_menu_captions", "_vnf_plain_text", "_vnf_player_visible_text",
             "_vnf_substitute"]
    exec(compile(ast.Module(body=shim_nodes(*names), type_ignores=[]), "<caption>", "exec"), ns)
    caption = "Which door?" + cut + " The hidden exit is on the left."
    ns["_vnf_raw_menu_items"][0] = [dict(label=caption, is_caption=True),
                                    dict(label="Nobody hears this.", is_caption=True),
                                    dict(label="Continue", is_caption=False)]
    if staged:
        ns["_vnf_stage_menu_caption"](dict(type="narration", mode="adv", menu_caption=True,
            text=ns["_vnf_plain_text"](caption, allow=[], dialogue=True)))

    def native(items):
        publish()
        return 0

    ns["_vnf_make_menu_wrapper"](native)(items)
    request = [event for event in p.events if event["type"] == "choice_request"][0]
    p.bridge._durability.close()
    assert [row["label"] for row in request["full_items"] if row["is_caption"]] == ["Which door?"]


def test_reading_a_menu_evaluates_no_hidden_row_and_each_shown_row_once():
    effects = []

    class Game:
        @property
        def reveal(self):
            effects.append("hidden")
            return "secret"

        @property
        def card(self):
            effects.append("shown")
            return str(effects.count("shown"))

    p, items, publish, client = menu_pipeline([("enabled", "Take [game.card]")])
    ns = p.ns
    ns["vnf_player"].auto_skip_single_choice = False
    sdk, widget, _ = substitution_engine("8.5.2", dict(game=Game()))
    sdk.config.interpolate_exprs = True
    sdk.python.py_eval = lambda code, glob, scope: getattr(scope["game"], code.split(".")[1])
    ns["renpy"].substitutions, ns["renpy"].translation = sdk.substitutions, sdk.translation
    exec(compile(ast.Module(body=shim_nodes("_vnf_substitute", "_vnf_player_visible_text"), type_ignores=[]),
                 "<intake>", "exec"), ns)

    def run(augmenters):
        effects[:] = []
        ns["_vnf_menu_augmenters"][:] = augmenters
        ns["_vnf_raw_menu_items"][0] = [dict(label="Read [game.reveal]", is_caption=False, condition="False"),
                                        dict(label=items[0][0], is_caption=False, condition="True")]
        before = []
        ns["_vnf_make_menu_wrapper"](lambda rows: before.extend(effects) or 0)(items)
        return before

    assert run([]) == ["shown"]
    p.bridge._durability.close()
