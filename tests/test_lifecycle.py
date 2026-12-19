from vnflight.lifecycle import (
    actions_are_disabled,
    classify_lifecycle,
    item_is_default_focus_chrome,
    item_is_disabled,
)


def test_lifecycle_suppresses_raw_ended_with_pending_choice():
    state = {
        "status": "ended",
        "pending_request": {
            "type": "choice_request",
            "id": "camp",
            "choices": ["Look around"],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["raw_status"] == "ended"
    assert lifecycle["effective_status"] == "blocked_on_choice"
    assert lifecycle["terminal"] is False
    assert lifecycle["suppress_raw_ended"] is True


def test_lifecycle_marks_stale_menu_overlay_during_gameplay_choice():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "pending_request": {
            "type": "choice_request",
            "id": "next",
            "choices": ["Stay"],
        },
        "screen": {
            "screens": ["menu", "vnf_command_poller"],
            "buttons": [{"label": "Start", "screen": "menu"}],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["effective_status"] == "blocked_on_choice"
    assert lifecycle["stale_menu_overlay"] is True


def test_lifecycle_marks_stale_main_menu_pending():
    state = {
        "status": "running",
        "context": {"context": "main_menu"},
        "pending_request": {
            "type": "choice_request",
            "id": "old-ending-continue",
            "choices": ["(continue)"],
        },
        "game_state": {
            "screen_buttons": [
                {"label": "Continue", "screen": "menu", "actions": ["LoadMostRecent"]},
                {"label": "New Game", "screen": "menu", "actions": ["Start"]},
            ],
        },
        "screen": {
            "screens": ["menu"],
            "buttons": [
                {"label": "Continue", "screen": "menu", "actions": ["LoadMostRecent"]},
                {"label": "New Game", "screen": "menu", "actions": ["Start"]},
            ],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["effective_status"] == "screen_actions"
    assert lifecycle["stale_main_menu_pending"] is True


def test_explicit_main_menu_screen_overrides_lagging_game_context():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "config": {"infer_endings": True},
        "game_state": {"screen_buttons": []},
        "screen": {
            "main_menu": True,
            "screens": ["menu"],
            "buttons": [
                {"label": "Start", "screen": "menu", "actions": ["Start"]},
            ],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["raw_context"] == "in_game"
    assert lifecycle["context"] == "main_menu"
    assert lifecycle["screen_main_menu_boundary"] is True
    assert lifecycle["effective_status"] == "screen_actions"
    assert lifecycle["has_screen_actions"] is True


def test_main_menu_screen_is_the_title_boundary_whatever_the_ending_policy():
    # The ending-inference policy (infer_endings) no longer gates the title
    # boundary: a fresh store.main_menu sample is newer than in_game.
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": True,
        "config": {"infer_endings": False},
        "screen": {"main_menu": True, "screens": ["menu"], "buttons": []},
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["context"] == "main_menu"
    assert lifecycle["screen_main_menu_boundary"] is True
    assert lifecycle["effective_status"] == "menu"


def test_bare_pre_game_context_is_starting_not_playing():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": False,
        "config": {"infer_endings": True},
        "game_state": {"screen_buttons": []},
        "transcript": [
            {"type": "context", "context": "in_game", "_seq": 1},
        ],
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["raw_context"] == "in_game"
    assert lifecycle["awaiting_first_interaction"] is True
    assert lifecycle["effective_status"] == "starting"


def test_explicit_empty_canonical_buttons_retire_stale_screen_actions():
    state = {
        "status": "running", "gameplay_seen": True,
        "context": {"context": "in_game"},
        "screen": {"buttons": [{"label": "Old action", "actions": ["Return"]}]},
    }
    assert classify_lifecycle(state)["has_screen_actions"] is True
    state["game_state"] = {"screen_buttons": []}
    assert classify_lifecycle(state)["has_screen_actions"] is False
    assert classify_lifecycle(state)["effective_status"] == "playing"


def test_real_gameplay_evidence_keeps_bare_context_playing():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "gameplay_seen": True,
        "config": {"infer_endings": True},
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["awaiting_first_interaction"] is False
    assert lifecycle["effective_status"] == "playing"


def test_missing_gameplay_verdict_keeps_legacy_bare_context_playing():
    lifecycle = classify_lifecycle({
        "status": "running",
        "context": {"context": "in_game"},
    })

    assert lifecycle["awaiting_first_interaction"] is False
    assert lifecycle["effective_status"] == "playing"


def test_lifecycle_keeps_terminal_ended_when_only_disabled_buttons_remain():
    state = {
        "status": "ended",
        "screen": {
            "buttons": [
                {"label": "Continue", "enabled": False},
            ],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["effective_status"] == "ended"
    assert lifecycle["terminal"] is True
    assert lifecycle["has_screen_actions"] is False


def test_lifecycle_ignores_quick_menu_as_screen_actions():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "screen_buttons": [
                {
                    "label": "Q. Save",
                    "screen": "quick_menu",
                    "actions": ["FileSave"],
                },
            ],
        },
        "screen": {
            "screens": ["quick_menu"],
            "buttons": [
                {
                    "label": "Q. Save",
                    "screen": "quick_menu",
                    "actions": ["FileSave"],
                },
            ],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert lifecycle["effective_status"] == "playing"
    assert lifecycle["has_screen_actions"] is False
    assert lifecycle["has_screen_buttons"] is True


def test_lifecycle_ignores_default_focus_list_chrome_as_screen_actions():
    state = {
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "screen_buttons": [
                {
                    "label": "History",
                    "screen": "_focus_list",
                    "actions": ["ShowMenu"],
                },
                {
                    "label": "Q.Save",
                    "screen": "_focus_list",
                    "actions": ["FileTakeScreenshot", "FileSave"],
                },
            ],
        },
    }

    lifecycle = classify_lifecycle(state)

    assert item_is_default_focus_chrome(state["game_state"]["screen_buttons"][0])
    assert lifecycle["effective_status"] == "playing"
    assert lifecycle["has_screen_actions"] is False


def test_default_focus_list_chrome_predicate_keeps_non_chrome_actions():
    assert item_is_default_focus_chrome({
        "label": "Back",
        "screen": "_focus_list",
        "actions": ["Return"],
    }) is False
    assert item_is_default_focus_chrome({
        "label": "Talk",
        "screen": "_focus_list",
        "actions": ["ShowMenu"],
    }) is False
    assert item_is_default_focus_chrome({
        "label": "Save",
        "screen": "_focus_list",
        "actions": ["CustomSaveAction"],
    }) is False


def test_lifecycle_disabled_predicate_handles_common_button_flags():
    assert item_is_disabled({"label": "A", "disabled": True}) is True
    assert item_is_disabled({"label": "A", "is_disabled": True}) is True
    assert item_is_disabled({"label": "A", "sensitive": False}) is True
    assert item_is_disabled({"label": "A", "enabled": False}) is True
    assert item_is_disabled({"label": "A", "actions": ["NullAction"]}) is True
    assert item_is_disabled({"label": "A", "action_names": ["None"]}) is True
    assert item_is_disabled({"label": "A", "actions": ["Jump"]}) is False


def test_lifecycle_action_list_disabled_only_when_all_actions_are_noops():
    assert actions_are_disabled(["NullAction"]) is True
    assert actions_are_disabled(["NullAction", "None"]) is True
    assert actions_are_disabled(["NullAction", "Jump"]) is False
    assert actions_are_disabled([]) is False


_STOCK_QUICK_MENU = [
    {"label": "Back", "screen": "_focus_list", "actions": ["Rollback"]},
    {"label": "History", "screen": "_focus_list", "actions": ["ShowMenu"]},
    {"label": "Skip", "screen": "_focus_list", "actions": ["Skip"]},
    {"label": "Auto", "screen": "_focus_list", "actions": ["ToggleField"]},
    {"label": "Save", "screen": "_focus_list", "actions": ["ShowMenu"]},
    {"label": "Q.Save", "screen": "_focus_list", "actions": ["FileTakeScreenshot", "FileSave"]},
    # QuickLoad() is built as a FileLoad on the quick page.
    {"label": "Q.Load", "screen": "_focus_list", "actions": ["FileLoad"]},
    {"label": "Prefs", "screen": "_focus_list", "actions": ["ShowMenu"]},
]


def test_stock_quick_menu_is_chrome_not_a_decision():
    """A quick menu with Q.Load used to classify as screen_actions, so
    every wait returned at once while a game's opening was still landing."""
    from vnflight.lifecycle import has_actionable_screen_buttons

    for button in _STOCK_QUICK_MENU:
        assert item_is_default_focus_chrome(button), button["label"]
    screen = {"screens": ["say", "quick_menu"], "buttons": list(_STOCK_QUICK_MENU)}
    assert has_actionable_screen_buttons(screen) is False

    lifecycle = classify_lifecycle({
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {"screen_buttons": []},
        "screen": screen,
    })
    assert lifecycle["has_screen_actions"] is False
    assert lifecycle["effective_status"] != "screen_actions"

    # A real control on the same surface is still a decision.
    real = dict(screen, buttons=_STOCK_QUICK_MENU + [
        {"label": "Open the door", "screen": "room", "actions": ["Jump"]}])
    assert has_actionable_screen_buttons(real) is True


import pytest  # noqa: E402


@pytest.mark.parametrize("label", ["F.Skip", "F. Skip", "Fast Skip"])
def test_legacy_quick_menu_fast_skip_is_focus_chrome(label):
    # The 6.99 template's quick menu has
    # textbutton _("F.Skip") action Skip(fast=True, confirm=True), sensitive on
    # seen text; it was offered as the only numbered control on a seen line.
    from vnflight.lifecycle import has_actionable_screen_buttons, item_is_default_focus_chrome
    row = {"screen": "_focus_list", "label": label, "actions": ["Skip"], "id": "_focus_list:" + label}
    assert item_is_default_focus_chrome(row)
    assert not has_actionable_screen_buttons({"buttons": [row]})
    # The same words on a game's own screen, or with another action, stay a control.
    assert not item_is_default_focus_chrome(dict(row, screen="shop"))
    assert not item_is_default_focus_chrome(dict(row, actions=["Jump"]))


@pytest.mark.parametrize("screen", ["nvl", "input"])
@pytest.mark.parametrize("label,action", [("Back", "Rollback"), ("Skip", "Skip"), ("F.Skip", "Skip"),
                                          ("Auto", "ToggleField"), ("Q.Save", "FileSave"),
                                          ("Prefs", "ShowMenu")])
def test_legacy_quick_menu_inside_nvl_and_input_screens_is_chrome(screen, label, action):
    # The 6.99 template's nvl and input screens `use quick_menu`,
    # so its buttons were numbered as the line's controls (1: Back ...).
    from vnflight.lifecycle import item_is_default_focus_chrome
    row = {"screen": screen, "label": label, "actions": [action]}
    assert item_is_default_focus_chrome(row)
    # By screen and action, never by label alone: a game's own nvl choice stays.
    assert not item_is_default_focus_chrome(dict(row, actions=["Jump"]))
    assert not item_is_default_focus_chrome(dict(row, screen="say_window"))


def test_newer_title_projection_ignores_stale_control_availability():
    from vnflight.format import build_state_data

    start = dict(screen="menu", label="Start", actions=["Start"])
    for unavailable in (dict(hidden=True), dict(is_caption=True), dict(disabled=True)):
        stale = dict(start, id="old", source="button", type="topic", display_label="Start", **unavailable)
        raw = dict(status="running", context=dict(context="in_game"),
                   game_state=dict(_seq=1, interactions=[stale]),
                   screen=dict(_seq=2, main_menu=True, screens=["menu"], buttons=[start]))
        data = build_state_data(raw)
        assert [row["label"] for row in data.get("buttons", []) if not item_is_disabled(row)] == ["Start"]
        assert data["buttons"][0].get("id") != "old"
