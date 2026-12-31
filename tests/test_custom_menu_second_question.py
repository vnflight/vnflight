"""A game's own ``menu`` function may ask a second question before it returns."""
import pytest

from shim_loader import load_shim_functions
from shim_spec_helpers import Button, ChoiceReturn, menu_engine

ITEMS = [("North", 11), ("Locked", 22), ("South", 33), ("West", 44)]


def play(game_menu, picks, items=ITEMS, auto_skip=False, prepare=None):
    """Run *game_menu*; return its value, what each drawn menu offered, and events."""
    e = menu_engine()
    ns, p = e.ns, e.p
    ns["vnf_player"].auto_skip_single_choice = auto_skip
    script, seen = list(picks), []
    if prepare is not None:
        prepare(e)

    def native(rows, *args, **kwargs):
        e.layers["screens"][:] = [x for x in e.layers["screens"] if x.tag != "choice"]
        root = e.add("choice")
        entries, buttons = [], []
        for label, value in rows:
            action = value if isinstance(value, ChoiceReturn) else ChoiceReturn(value)
            action.label, action.location = label, p.contexts[-1].current
            entries.append((label, action))
            buttons.append(Button(label, action))
        root.scope["items"] = entries
        root.children, root.child = buttons, buttons[-1]
        p.env["now"] += 5
        e.scrape()
        menu = ns["_vnf_current_menu_context"][0]
        pending = p.bridge.pending_request or {}
        plans = {}
        for row in (menu or {}).get("choices", ()):
            if row.get("index") is not None:
                plan = ns["_vnf_plan_choice"](menu, row["index"])
                plans[row["label"]] = getattr(plan["action"], "label", plan["error"])
        seen.append(dict(id=pending.get("id"), offered=[c["label"] for c in pending.get("choices", ())], plans=plans))
        want = script.pop(0)
        if isinstance(want, Exception):
            raise want
        value = dict(rows)[want]
        return value.value if isinstance(value, ChoiceReturn) else value

    ns["_vnf_original_display_menu"] = ns["_vnf_sdk_display_menu"] = native
    display_menu = ns["_vnf_make_menu_wrapper"](native)
    outer = ns["_vnf_make_menu_wrapper"](lambda rows: game_menu(display_menu, rows), public_name="menu")
    try:
        value = outer(items)
    except Exception as error:
        value = error
    assert not script
    assert ns["_vnf_current_menu_context"][0] is None and not ns["menu_records"]
    assert not ns["_vnf_menu_wrapper_active"]
    return value, seen, p.events


def kinds(events, *types):
    return [(row["type"], row.get("label")) for row in events if row["type"] in types]


def confirm(display_menu, rows):
    while True:
        value = display_menu(rows)
        if display_menu([("Yes", True), ("No", False)]):
            return value


def paged(display_menu, rows):
    page = 0
    while True:
        value = display_menu(rows[page:page + 2] + [("More...", "next")])
        if value != "next":
            return value
        page = (page + 2) % len(rows)


def assert_each_menu_is_offered(seen, drawn):
    assert [row["offered"] for row in seen] == drawn
    for row in seen:
        # Every offered option is bound to the control that shows it.
        assert row["plans"] == dict((label, label) for label in row["offered"])


def test_one_delegated_menu_keeps_its_single_request():
    value, seen, events = play(lambda display_menu, rows: display_menu(rows), ["South"])
    assert value == 33
    assert_each_menu_is_offered(seen, [["North", "Locked", "South", "West"]])
    assert len(kinds(events, "choice_request")) == 1
    assert kinds(events, "choice_resolved") == [("choice_resolved", "South")]


def test_a_confirmation_is_its_own_question():
    value, seen, events = play(confirm, ["North", "No", "South", "Yes"])
    first = ["North", "Locked", "South", "West"]
    assert value == 33
    assert_each_menu_is_offered(seen, [first, ["Yes", "No"], first, ["Yes", "No"]])
    assert len(set(row["id"] for row in seen)) == 4
    assert kinds(events, "choice_resolved") == [
        ("choice_resolved", label) for label in ("North", "No", "South", "Yes")]
    assert not kinds(events, "choice_withdrawn")


def test_each_page_offers_what_it_draws():
    value, seen, events = play(paged, ["More...", "West"])
    assert value == 44
    assert_each_menu_is_offered(seen, [["North", "Locked", "More..."], ["South", "West", "More..."]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", "More..."), ("choice_resolved", "West")]
    # The whole list, which the game never drew, ends before the first page.
    order = [row["type"] for row in events if row["type"] in ("choice_withdrawn", "choice_resolved")]
    assert order == ["choice_withdrawn", "choice_resolved", "choice_resolved"]


@pytest.mark.parametrize("pick,expected", [("North", 0), ("South", 1)])
def test_a_first_question_that_reuses_the_menus_values_is_asked(pick, expected):
    def ask_first(display_menu, rows):
        if display_menu([("Yes", True), ("No", False)]):
            return display_menu(rows)

    value, seen, events = play(ask_first, ["Yes", pick], items=[("North", 0), ("South", 1)])
    assert value == expected
    assert_each_menu_is_offered(seen, [["Yes", "No"], ["North", "South"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", "Yes"), ("choice_resolved", pick)]


@pytest.mark.parametrize("yes,no", [("Yes", "No"), ("Yes, continue", "No, cancel")])
@pytest.mark.parametrize("pick,expected", [("Yes", 0), ("No", 1)])
def test_a_confirmation_worded_like_the_menu_is_not_credited_to_it(yes, no, pick, expected):
    def ask_first(display_menu, rows):
        if display_menu([(yes, True), (no, False)]):
            return display_menu(rows)

    value, seen, events = play(ask_first, [yes, pick], items=[("Yes", 0), ("No", 1)])
    assert value == expected
    assert_each_menu_is_offered(seen, [[yes, no], ["Yes", "No"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", yes), ("choice_resolved", pick)]


def test_a_renderer_that_renumbers_values_offers_the_rows_it_draws():
    def renumbered(display_menu, rows):
        return rows[display_menu([(label, i) for i, (label, _) in enumerate(rows)])][1]

    value, seen, events = play(renumbered, ["South"])
    assert value == 33
    assert_each_menu_is_offered(seen, [["North", "Locked", "South", "West"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", "South")]


def test_a_page_control_that_reuses_a_hidden_rows_value_is_offered():
    def two_pages(display_menu, rows):
        return display_menu(rows[2:]) if display_menu(rows[:2] + [("More...", 2)]) == 2 else None

    items = [("North", 0), ("West", 1), ("South", 2), ("East", 3)]
    value, seen, events = play(two_pages, ["More...", "South"], items=items)
    assert value == 2
    assert_each_menu_is_offered(seen, [["North", "West", "More..."], ["South", "East"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", "More..."), ("choice_resolved", "South")]


def test_a_shorter_list_keeps_the_request():
    value, _, events = play(lambda display_menu, rows: display_menu(rows[:2]), ["North"])
    assert value == 11 and len(kinds(events, "choice_request")) == 1


def test_reworded_rows_are_offered_as_they_are_drawn():
    def numbered(display_menu, rows):
        return display_menu([("%d) %s" % (i, label), value) for i, (label, value) in enumerate(rows, 1)])

    value, seen, events = play(numbered, ["3) South"])
    assert value == 33
    assert_each_menu_is_offered(seen, [["1) North", "2) Locked", "3) South", "4) West"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", "3) South")]


@pytest.mark.parametrize("marker", ["", "> ", "1) "])
@pytest.mark.parametrize("names", [("Go", "Stay", "Go back", "Stay here"), ("Back", "Out", "? Back", "? Out")])
@pytest.mark.parametrize("pick", [2, 3])
def test_a_renumbered_page_is_not_taken_for_rows_with_similar_names(names, pick, marker):
    def subpage(display_menu, rows):
        page = rows[2:]
        chosen = display_menu([(marker + label, i) for i, (label, _) in enumerate(page)])
        return page[chosen][1] if display_menu([("Yes", True), ("No", False)]) else None

    drawn = [marker + name for name in names]
    value, seen, events = play(subpage, [drawn[pick], "Yes"], items=list(zip(names, range(4))))
    assert value == pick
    assert_each_menu_is_offered(seen, [drawn[2:], ["Yes", "No"]])
    assert kinds(events, "choice_resolved") == [("choice_resolved", drawn[pick]), ("choice_resolved", "Yes")]


@pytest.mark.parametrize("auto_skip", [False, True])
def test_an_answer_is_reported_before_the_function_goes_on(auto_skip):
    held = []

    def tell(display_menu, rows):
        value = display_menu(rows)
        # A line here must not run under the answered request.
        held.append((list(kinds(held[0].p.events, "choice_resolved", "auto_skipped", "user_choice")),
                     held[0].p.bridge.pending_request, held[0].ns["_vnf_current_menu_context"][0]))
        return value

    items = [("Go", 7)] if auto_skip else ITEMS
    pick = items[0][0]
    value, _, events = play(tell, [pick], items=items, auto_skip=auto_skip, prepare=held.append)
    said, pending, menu = held[1]
    assert value == items[0][1] and menu is None and not pending
    assert said == kinds(events, "choice_resolved", "auto_skipped", "user_choice") and said


def test_a_prompt_survives_the_request_that_carried_it():
    def prompt(e):
        e.ns["_vnf_pending_menu_caption"] = [dict(
            type="narration", text="Where to?", mode="adv", menu_caption=True)]
        names = ["_vnf_%s_pending_menu_caption" % name for name in ("attach", "flush", "commit")]
        loaded = load_shim_functions(*names, namespace=e.ns)
        e.ns.update((name, loaded[name]) for name in names)

    _, _, events = play(paged, ["More...", "West"], prepare=prompt)
    assert [row["text"] for row in events if row["type"] == "narration"] == ["Where to?"]


@pytest.mark.parametrize("game_menu,picks", [(paged, ["More...", "West"]), (confirm, ["North", "Yes"])])
def test_a_menu_restored_by_a_rewind_releases_its_hold(game_menu, picks):
    held = []

    def rewound(e):
        held.append(e.ns["_vnf_runtime"])
        held[0].rewind_hold = dict(claimed=False, context=e.ns["renpy"].game.context(), serial=1)

    play(game_menu, picks, prepare=rewound)
    assert held[0].rewind_hold is None


def test_a_menu_that_leaves_from_its_second_question_cleans_up():
    leave = RuntimeError("left")
    value, seen, events = play(confirm, ["North", leave])
    assert value is leave
    assert seen[1]["offered"] == ["Yes", "No"]
    assert kinds(events, "choice_resolved") == [("choice_resolved", "North")]


@pytest.mark.parametrize("pick", ["Yes", "No"])
def test_a_confirmation_after_a_single_choice_is_asked(pick):
    def ask(display_menu, rows):
        return display_menu(rows), display_menu([("Yes", True), ("No", False)])

    value, seen, events = play(ask, ["Go", pick], items=[("Go", 7)], auto_skip=True)
    assert value == (7, pick == "Yes")
    assert seen[1]["offered"] == ["Yes", "No"]
    assert seen[1]["plans"] == {"Yes": "Yes", "No": "No"}


def test_a_renderer_that_only_decorates_labels_keeps_the_request():
    def decorated(display_menu, rows):
        return display_menu([("> " + label, value) for label, value in rows])

    value, seen, events = play(decorated, ["> West"])
    assert value == 44
    assert len(kinds(events, "choice_request")) == 1
    assert seen[0]["offered"] == ["North", "Locked", "South", "West"]
