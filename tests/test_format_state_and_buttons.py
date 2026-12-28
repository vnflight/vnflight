"""Tests for vnflight.format — label resolution, state buttons, modals, and anomalies."""
from format_helpers import patch_text_interface

import pytest
from vnflight.format import (
    _build_pending,
    _has_choice_overlay,
    _resolve_label_interaction,
    build_wait_data,
    build_state_data,
    format_event,
    format_interactions,
    format_pending_text,
    format_state_text,
    format_wait_text,
)
from vnflight import format as vnflight_format


# ---------------------------------------------------------------------------
# _resolve_label_interaction — the label-precedence defect
#
# act(target="KIT") silently fuzzy-matched an unrelated story choice
# ("The signal analysis toolkit...") because the substring tier accepted any
# lone hit with no regard for what else was on the surface.  The fix:
# category-aware precedence (exact beats fuzzy, one category beats a tie
# across categories) that refuses with candidates instead of guessing.
# ---------------------------------------------------------------------------

def _kit_interactions():
    """A KIT button and an unrelated story choice mentioning 'toolkit',
    reconstructed from a recorded agent run."""
    return [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": (
             "The signal analysis toolkit — pull the waveform apart "
             "layer by layer.")},
        {"source": "choice", "type": "choice", "index": 2,
         "display_label": (
             "The spacetime equations — if this is temporal, there "
             "must be a mechanism.")},
        {"source": "choice", "type": "choice", "index": 3,
         "display_label": "ARIA's source logs — whatever this is, "
                           "it came through our hardware."},
        {"id": "hud:KIT", "source": "button", "type": "other", "index": 4,
         "display_label": "KIT"},
    ]


def test_exact_button_wins_over_fuzzy_substring_choice_match():
    """An exact KIT button must win outright; fuzzy never even runs."""
    match = _resolve_label_interaction("KIT", _kit_interactions())

    assert match.matched is not None
    assert match.matched["id"] == "hud:KIT"
    assert match.ambiguous is None


@pytest.mark.parametrize("target", ["KIT", "LOG", "The"])
def test_short_target_requires_exact_hit_when_control_is_absent(target):
    interactions = _kit_interactions()[:3]
    match = _resolve_label_interaction(target, interactions)
    assert match.matched is None
    assert match.ambiguous is None


def test_long_dialogue_fragment_still_resolves_without_control():
    match = _resolve_label_interaction("signal analysis", _kit_interactions()[:3])
    assert match.matched["index"] == 1


@pytest.mark.parametrize("target", ["Yes", "No", "KIT"])
def test_short_exact_choice_remains_actionable(target):
    choices = [{"id": "x", "display_label": target, "type": "choice", "source": "choice"}]
    assert _resolve_label_interaction(target, choices).matched == choices[0]


def test_fuzzy_match_refuses_when_it_reaches_more_than_one_interaction():
    """Without an exact hit, a fuzzy target must resolve to exactly one
    candidate or refuse -- never guess among several."""
    interactions = [
        {"source": "button", "type": "other", "index": 1,
         "display_label": "HABITAT"},
        {"source": "button", "type": "other", "index": 2,
         "display_label": "HABITAT LOG"},
    ]

    match = _resolve_label_interaction("habi", interactions)

    assert match.matched is None
    assert match.ambiguous is not None
    assert {itr["display_label"] for itr in match.ambiguous} == {
        "HABITAT", "HABITAT LOG",
    }


def test_exact_story_choice_label_still_resolves():
    """A real, unambiguous exact choice label must still act normally."""
    match = _resolve_label_interaction(
        "ARIA's source logs — whatever this is, it came through our "
        "hardware.",
        _kit_interactions(),
    )

    assert match.matched is not None
    assert match.matched["index"] == 3
    assert match.ambiguous is None


def test_exact_match_tolerates_missing_trailing_punctuation():
    """Case/whitespace/trailing-punctuation folding: a target typed
    without the choice's own trailing period is still an exact hit, not a
    fuzzy one -- so it does not need to compete for uniqueness."""
    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Grab the toolkit."},
    ]

    match = _resolve_label_interaction("Grab the toolkit", interactions)

    assert match.matched is not None
    assert match.matched["index"] == 1
    assert match.ambiguous is None


def test_exact_match_ties_across_categories_refuse_instead_of_guessing():
    """A target that exactly matches BOTH a button and a story choice must
    refuse with both candidates rather than picking one by category."""
    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Close the hatch."},
        {"id": "hud:close", "source": "button", "type": "other", "index": 2,
         "display_label": "Close the hatch."},
    ]

    match = _resolve_label_interaction("Close the hatch", interactions)

    assert match.matched is None
    assert match.ambiguous is not None
    assert len(match.ambiguous) == 2
    assert {itr["source"] for itr in match.ambiguous} == {"choice", "button"}


def test_hidden_choice_behind_modal_lets_a_same_named_panel_button_win():
    """The modal exception: a story choice a panel covers stays in the raw
    interaction list for hidden-menu bookkeeping, but it is not really on
    the surface, so an exact tie with a visible panel control resolves to
    the control instead of refusing."""
    interactions = [
        {"source": "choice", "type": "choice", "index": 1,
         "display_label": "Call Marcus"},
        {"id": "evidence_screen:Call Marcus", "source": "button",
         "type": "other", "index": 1, "display_label": "Call Marcus"},
        {"id": "evidence_screen:CLOSE", "source": "button",
         "type": "other", "index": 2, "display_label": "CLOSE"},
    ]

    match = _resolve_label_interaction(
        "Call Marcus", interactions, {"call marcus"})

    assert match.matched is not None
    assert match.matched["id"] == "evidence_screen:Call Marcus"
    assert match.ambiguous is None

    # A target that reaches ONLY the hidden choice still resolves to
    # nothing -- the caller's own hidden-menu refusal names the panel.
    only_hidden = _resolve_label_interaction(
        "Call Marcus",
        interactions[:1],
        {"call marcus"},
    )
    assert only_hidden.matched is None
    assert only_hidden.ambiguous is None


def test_class_toggle_button_does_not_suppress_pending_choices():
    pending = {
        "type": "choice_request",
        "choices": ["I grab my pearl pendant. [Cost: 1]"],
    }
    screen = {
        "type": "screen_content",
        "screens": ["nvl", "quick_menu"],
        "buttons": [
            {
                "label": "[spell]",
                "screen": "nvl",
                "actions": ["SetField"],
                "action_strs": ["SetField field=at value=spell"],
            },
        ],
    }

    assert _has_choice_overlay(screen, pending) is False


def test_state_pending_includes_promoted_reveal_actions():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Tell a plain story."],
            "interactions": [
                {
                    "source": "choice",
                    "type": "choice",
                    "display_label": "Tell a plain story.",
                    "id": "1",
                },
                {
                    "source": "button",
                    "type": "other",
                    "display_label": "[knowledge]",
                    "id": "nvl:[knowledge]",
                    "annotation": (
                        "class ability toggle — click to reveal/hide "
                        "class-specific choices, then re-read"
                    ),
                    "promoted": True,
                },
            ],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["actions"] == [
        {
            "label": "[knowledge]",
            "annotation": (
                "class ability toggle — click to reveal/hide "
                "class-specific choices, then re-read"
            ),
            "id": "nvl:[knowledge]",
        }
    ]
    rendered = format_state_text(data, verbose=True)
    assert 'act "[knowledge]" — class ability toggle' in rendered["pending"]


def test_state_pending_uses_game_state_promoted_actions():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
        },
        "game_state": {
            "choices": ["Live choice."],
            "interactions": [
                {
                    "source": "choice",
                    "type": "choice",
                    "display_label": "Live choice.",
                    "id": "1",
                },
                {
                    "source": "button",
                    "type": "other",
                    "display_label": "[spell]",
                    "annotation": "class ability toggle",
                    "promoted": True,
                },
            ],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"][0]["label"] == "Live choice."
    assert data["pending"]["actions"] == [
        {"label": "[spell]", "annotation": "class ability toggle"}
    ]
    assert 'act "[spell]" — class ability toggle' in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_wait_pending_includes_non_choice_interaction_actions():
    pending = {
        "type": "choice_request",
        "id": "story",
        "choices": ["Stay here", "Leave"],
        "interactions": [
            {
                "source": "choice",
                "type": "choice",
                "display_label": "Stay here",
            },
            {
                "source": "choice",
                "type": "choice",
                "display_label": "Leave",
            },
            {
                "source": "button",
                "type": "topic",
                "category": "topics",
                "display_label": "Ask about the town",
                "id": "topic:town",
            },
        ],
    }

    data = build_wait_data([], pending)

    assert data["pending"]["actions"] == [
        {
            "label": "Ask about the town",
            "type": "topic",
            "category": "topics",
            "index": 3,
            "id": "topic:town",
        }
    ]
    # Non-choice actions render grouped under their category header (matching
    # state()), not as bare `act "label"` lines.
    _rendered = format_state_text(
        {"pending": data["pending"]},
        verbose=True,
    )["pending"]
    assert "--- TOPICS ---" in _rendered
    assert "Ask about the town" in _rendered
    assert 'act "Ask about the town"' not in _rendered


def test_state_pending_ignores_stale_promoted_buttons_with_live_interactions():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
            "interactions": [
                {
                    "source": "button",
                    "type": "other",
                    "display_label": "[spell]",
                    "annotation": "stale class toggle",
                    "promoted": True,
                },
            ],
            "promoted_buttons": [
                {"label": "[spell]", "annotation": "stale class toggle"},
            ],
        },
        "game_state": {
            "choices": ["Live choice."],
            "interactions": [
                {
                    "source": "choice",
                    "type": "choice",
                    "display_label": "Live choice.",
                    "id": "1",
                },
                {
                    "source": "button",
                    "type": "other",
                    "display_label": "[0]",
                    "hidden": True,
                },
            ],
            "promoted_buttons": [
                {"label": "[spell]", "annotation": "stale class toggle"},
            ],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"][0]["label"] == "Live choice."
    assert "actions" not in data["pending"]
    assert 'act "[spell]"' not in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_state_pending_treats_empty_live_interactions_as_authoritative():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
            "promoted_buttons": [
                {"label": "[spell]", "annotation": "stale class toggle"},
            ],
        },
        "game_state": {
            "choices": ["Live choice."],
            "interactions": [],
            "promoted_buttons": [
                {"label": "[spell]", "annotation": "stale class toggle"},
            ],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"][0]["label"] == "Live choice."
    assert "actions" not in data["pending"]
    assert 'act "[spell]"' not in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_state_pending_empty_live_interactions_suppress_stale_choices():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
        },
        "game_state": {
            "interactions": [],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"] == []
    assert "Stale choice." not in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_state_pending_non_choice_live_interactions_suppress_stale_choices():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "tutorial",
            "choices": ["Tell me more", "I've played this before"],
            "full_items": [
                {"label": "Tell me more"},
                {"label": "I've played this before"},
            ],
        },
        "game_state": {
            "interactions": [
                {
                    "id": "sidebar:Classes",
                    "display_label": "Classes",
                    "type": "other",
                    "source": "button",
                    "screen": "sidebar",
                    "index": 1,
                },
                {
                    "id": "sidebar:Menu",
                    "display_label": "Menu",
                    "type": "other",
                    "source": "button",
                    "screen": "sidebar",
                    "index": 2,
                },
            ],
            "screen_buttons": [
                {"label": "Classes", "screen": "sidebar", "index": 1},
                {"label": "Menu", "screen": "sidebar", "index": 2},
            ],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)

    assert data["pending"]["choices"] == []
    assert [a["label"] for a in data["pending"]["actions"]] == [
        "Classes",
        "Menu",
    ]
    assert "Tell me more" not in rendered["pending"]
    assert "I've played this before" not in rendered["pending"]
    assert "--- OTHER ---" in rendered["pending"]
    assert "Classes" in rendered["pending"]
    assert 'act "Classes"' not in rendered["pending"]
    assert [b["label"] for b in data["buttons"]] == ["Classes", "Menu"]


def test_format_interactions_uses_custom_category_headers():
    rendered = format_interactions(
        [
            {
                "display_label": "Morning category: Royal Demeanor",
                "type": "other",
                "category": "demo_morning_groups",
            },
            {
                "display_label": "Done",
                "type": "other",
                "category": "demo_ui",
                "disabled": True,
            },
        ],
        colour=False,
        extra_categories={
            "demo_morning_groups": {"header": "MORNING CATEGORIES"},
            "demo_ui": {"header": "UI", "compact": True},
        },
    )

    assert "--- MORNING CATEGORIES ---" in rendered
    assert "--- UI ---" in rendered
    assert "DEMO_MORNING_GROUPS" not in rendered


def test_state_uses_game_state_button_category_headers():
    data = build_state_data({
        "status": "running",
        "game_state": {
            "button_categories": {
                "demo_week_menu": {"header": "WEEK MENU", "compact": True},
            },
            "screen_buttons": [
                {
                    "label": "Classes",
                    "screen": "sidebar",
                    "_category": "demo_week_menu",
                },
            ],
        },
    })
    rendered = format_state_text(data, verbose=True)

    assert "--- WEEK MENU ---" in rendered["buttons"]
    assert "DEMO_WEEK_MENU" not in rendered["buttons"]


def test_categorized_buttons_preserve_annotations():
    data = build_state_data({
        "status": "running",
        "game_state": {
            "button_categories": {
                "demo_morning_groups": {
                    "header": "MORNING CATEGORIES",
                },
            },
            "screen_buttons": [
                {
                    "label": "Morning category: Royal Demeanor",
                    "annotation": "active",
                    "_category": "demo_morning_groups",
                },
            ],
        },
    })
    rendered = format_state_text(data, verbose=True)

    assert "Morning category: Royal Demeanor — active" in rendered["buttons"]


def test_state_pending_non_choice_live_interactions_keep_pending_choice_interactions():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "outfit",
            "choices": [
                "Boarding School Uniform",
                "Uniform - Boosts Military",
                "Done",
            ],
            "interactions": [
                {
                    "id": "1",
                    "display_label": "Boarding School Uniform",
                    "type": "choice",
                    "source": "choice",
                    "index": 1,
                },
                {
                    "id": "2",
                    "display_label": "Uniform - Boosts Military",
                    "type": "choice",
                    "source": "choice",
                    "index": 2,
                },
                {
                    "id": "3",
                    "display_label": "Done",
                    "type": "choice",
                    "source": "choice",
                    "index": 3,
                },
            ],
        },
        "game_state": {
            "interactions": [
                {
                    "id": "sidebar:Classes",
                    "display_label": "Classes",
                    "type": "other",
                    "source": "button",
                    "screen": "sidebar",
                    "index": 1,
                },
            ],
            "screen_buttons": [
                {"label": "Classes", "screen": "sidebar", "index": 1},
            ],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)["pending"]

    assert [c["label"] for c in data["pending"]["choices"]] == [
        "Boarding School Uniform",
        "Uniform - Boosts Military",
        "Done",
    ]
    assert "Boarding School Uniform" in rendered
    assert "Uniform - Boosts Military" in rendered
    assert "--- OTHER ---" in rendered
    assert "Classes" in rendered
    assert 'act "Classes"' not in rendered


def test_state_pending_empty_screen_interactions_do_not_suppress_choices():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
            "promoted_buttons": [
                {"label": "[spell]", "annotation": "stale class toggle"},
            ],
        },
        "screen": {
            "type": "screen_content",
            "interactions": [],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"][0]["label"] == "Stale choice."
    rendered = format_state_text(data, verbose=True)["pending"]
    assert "Stale choice." in rendered
    assert 'act "[spell]"' not in rendered


def test_state_pending_non_choice_screen_interactions_do_not_suppress_choices():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Legitimate pending choice."],
        },
        "screen": {
            "type": "screen_content",
            "interactions": [
                {
                    "id": "sidebar:Classes",
                    "display_label": "Classes",
                    "type": "other",
                    "source": "button",
                    "screen": "sidebar",
                    "index": 1,
                },
            ],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)["pending"]

    assert data["pending"]["choices"][0]["label"] == "Legitimate pending choice."
    assert "Legitimate pending choice." in rendered
    assert "--- OTHER ---" in rendered
    assert "Classes" in rendered
    assert 'act "Classes"' not in rendered


def test_brief_state_suppresses_empty_inventory_bookkeeping():
    rendered = format_state_text(
        {
            "status": "waiting_for_input",
            "pending": {
                "type": "choice_request",
                "choices": ["Take the chalk", "Enter the workshop"],
            },
            "inventory": {"current": [], "version": 0},
        },
        verbose=False,
    )

    assert "pending" in rendered
    assert "brief" not in rendered


def test_state_uses_pending_when_live_choices_duplicate_pending_rows():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "dialogue",
            "choices": [
                "\u2022 ''Hi!''",
                "\u2022 ''Just checking in on you.''",
                "\u2022 [Continue down the stairs.]",
            ],
            "full_items": [
                {"label": "\u2022 ''Hi!''", "is_disabled": False},
                {
                    "label": "\u2022 ''Just checking in on you.''",
                    "is_disabled": False,
                },
                {
                    "label": "\u2022 [Continue down the stairs.]",
                    "is_disabled": False,
                },
            ],
        },
        "game_state": {
            "choices": [
                "\u2022 ''Hi!''",
                "\u2022 ''Just checking in on you.''",
                "\u2022 [Continue down the stairs.]",
                "''Hi!''",
                "''Just checking in on you.''",
                "[Continue down the stairs.]",
            ],
            "full_items": [
                {"label": "\u2022 ''Hi!''", "is_disabled": False},
                {
                    "label": "\u2022 ''Just checking in on you.''",
                    "is_disabled": False,
                },
                {
                    "label": "\u2022 [Continue down the stairs.]",
                    "is_disabled": False,
                },
                {"label": "''Hi!''", "is_disabled": False},
                {"label": "''Just checking in on you.''", "is_disabled": False},
                {"label": "[Continue down the stairs.]", "is_disabled": False},
            ],
        },
    }

    data = build_state_data(raw)
    rendered = format_state_text(data, verbose=True)["pending"]

    assert [c["label"] for c in data["pending"]["choices"]] == [
        "\u2022 ''Hi!''",
        "\u2022 ''Just checking in on you.''",
        "\u2022 [Continue down the stairs.]",
    ]
    assert "4:" not in rendered
    assert rendered.count("''Hi!''") == 1


def test_brief_state_keeps_status_when_buttons_are_all_disabled():
    rendered = format_state_text(
        {
            "status": "blocked_on_choice",
            "buttons": [{"label": "Locked", "disabled": True}],
            "inventory": {"current": [], "version": 0},
        },
        verbose=False,
    )

    assert rendered["brief"] == "status: blocked_on_choice"
    assert "Locked (disabled)" in rendered["buttons"]
    assert rendered["controls"] == []


def test_brief_state_renders_main_menu_navigation_as_text():
    rendered = format_state_text(
        {
            "status": "screen_actions",
            "buttons": [
                {"label": "Start", "_category": "navigation"},
                {"label": "Load", "_category": "navigation"},
                {"label": "Quit", "_category": "navigation"},
            ],
        },
        verbose=False,
    )

    assert rendered["buttons"] == (
        "--- NAVIGATION ---\n  Start  |  Load  |  Quit"
    )


def test_brief_state_shows_no_inventory_line_without_a_summary():
    rendered = format_state_text(
        {
            "status": "waiting_for_input",
            "inventory": {"current": ["Key"], "version": 1},
        },
        verbose=False,
    )

    # Nothing to act on and no summary: the lifecycle value, not the items.
    assert rendered["brief"] == "status: waiting_for_input"


def test_stale_menu_empty_screen_interactions_do_not_suppress_pending():
    raw = {
        "status": "waiting_for_input",
        "context": {"context": "in_game"},
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stay here"],
        },
        "screen": {
            "type": "screen_content",
            "screens": ["menu"],
            "interactions": [],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"][0]["label"] == "Stay here"
    assert "Stay here" in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_state_pending_empty_live_choices_are_authoritative():
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story",
            "choices": ["Stale choice."],
        },
        "game_state": {
            "choices": [],
            "full_items": [],
            "interactions": [],
        },
    }

    data = build_state_data(raw)

    assert data["pending"]["choices"] == []
    assert "Stale choice." not in format_state_text(
        data,
        verbose=True,
    )["pending"]


def test_no_enabled_pending_still_shows_promoted_actions():
    rendered = format_pending_text({
        "type": "choice",
        "id": "blocked",
        "choices": [
            {"label": "Requires knowledge.", "disabled": True, "index": None}
        ],
        "actions": [
            {
                "label": "[knowledge]",
                "annotation": "class ability toggle",
            }
        ],
    })

    # No header for a menu with nothing selectable (owner decision).
    assert "NO AVAILABLE CHOICES" not in rendered and "CHOICE REQUIRED" not in rendered
    assert 'act "[knowledge]" — class ability toggle' in rendered


def test_format_pending_text_groups_navigation_under_header():
    # Faithful minimal reproduction of a live adapter-game choice screen
    # (playthrough_20260705_100258.jsonl): four story choices plus the
    # quick_menu navigation buttons (_category="navigation").  The wait()
    # / state()-with-pending path (build_pending -> format_pending_text)
    # used to flatten these nav buttons into bare `act "label"` lines with
    # no category header, so they read like loose extra choices.
    raw = {
        "type": "choice_request",
        "id": "req1",
        "choices": [
            "I could just look for another shelter.",
            "I need to look around. Cautiously.",
            "I dismount and sneak to the gate.",
            "I get off the horse and enter the camp briskly.",
        ],
        "full_items": [
            {"is_disabled": False, "is_caption": False,
             "label": "I could just look for another shelter."},
            {"is_disabled": False, "is_caption": False,
             "label": "I need to look around. Cautiously."},
            {"is_disabled": False, "is_caption": False,
             "label": "I dismount and sneak to the gate."},
            {"is_disabled": False, "is_caption": False,
             "label": "I get off the horse and enter the camp briskly."},
        ],
        "interactions": [
            {"index": 1, "choice_index": 1, "screen": "", "disabled": False,
             "source": "choice", "type": "choice", "id": "1",
             "display_label": "I could just look for another shelter."},
            {"index": 2, "choice_index": 2, "screen": "", "disabled": False,
             "source": "choice", "type": "choice", "id": "2",
             "display_label": "I need to look around. Cautiously."},
            {"index": 3, "choice_index": 3, "screen": "", "disabled": False,
             "source": "choice", "type": "choice", "id": "3",
             "display_label": "I dismount and sneak to the gate."},
            {"index": 4, "choice_index": 4, "screen": "", "disabled": False,
             "source": "choice", "type": "choice", "id": "4",
             "display_label": "I get off the horse and enter the camp briskly."},
            {"category": "navigation", "index": None, "screen": "quick_menu",
             "disabled": True, "source": "button", "action_names": ["none"],
             "type": "nav", "id": "quick_menu:Wait", "display_label": "Wait"},
            {"category": "navigation", "index": 5, "screen": "quick_menu",
             "disabled": False, "source": "button",
             "action_names": ["SelectedIf", "ShowMenu"],
             "type": "nav", "id": "quick_menu:Settings",
             "display_label": "Settings"},
            {"category": "navigation", "index": 6, "screen": "quick_menu",
             "disabled": False, "source": "button",
             "action_names": ["FileTakeScreenshot", "FileSave", "Notify"],
             "type": "nav", "id": "quick_menu:Q. Save",
             "display_label": "Q. Save"},
            {"category": "navigation", "index": 7, "screen": "quick_menu",
             "disabled": False, "source": "button",
             "action_names": ["FileLoad"],
             "type": "nav", "id": "quick_menu:Q. Load",
             "display_label": "Q. Load"},
            {"category": "navigation", "index": 8, "screen": "quick_menu",
             "disabled": False, "source": "button",
             "action_names": ["SelectedIf", "ShowMenu"],
             "type": "nav", "id": "quick_menu:Archive",
             "display_label": "Archive"},
        ],
    }
    rendered = format_pending_text(_build_pending(raw))

    # Numbered story choices are untouched.
    assert "--- CHOICE REQUIRED ---" in rendered
    assert "  1: I could just look for another shelter." in rendered
    assert "  4: I get off the horse and enter the camp briskly." in rendered

    # Navigation buttons render under their category header as one compact
    # pipe-separated line, matching state()'s screen rendering — disabled
    # buttons marked "(disabled)".
    assert "--- NAVIGATION ---" in rendered
    nav_line = next(
        line for line in rendered.splitlines()
        if "Settings" in line and "|" in line
    )
    assert "Wait (disabled)" in nav_line
    assert "Settings" in nav_line
    assert "Q. Save" in nav_line
    assert "Archive" in nav_line

    # No bare, ungrouped `act "label"` lines for the nav buttons.
    assert 'act "Settings"' not in rendered
    assert 'act "Q. Save"' not in rendered
    assert 'act "Archive"' not in rendered


def test_format_pending_text_filters_stale_skip_ahead_action():
    rendered = format_pending_text({
        "type": "choice",
        "id": "duel",
        "choices": [
            {"label": "Magic sword", "index": 1},
            {"label": "Dazzle him", "index": 2},
        ],
        "actions": [
            {"label": "Skip Ahead", "_suppress_pending_action": True},
            {"label": "Show Log"},
        ],
    })

    assert "Magic sword" in rendered
    assert 'act "Skip Ahead"' not in rendered
    assert 'act "Show Log"' in rendered


def test_format_event_filters_suppressed_promoted_actions():
    rendered = format_event({
        "type": "choice_request",
        "choices": ["Magic sword", "Dazzle him"],
        "promoted_buttons": [
            {"label": "Skip Ahead", "_suppress_pending_action": True},
            {"label": "Show Log"},
        ],
    })

    assert "Magic sword" in rendered
    assert 'act "Skip Ahead"' not in rendered
    assert 'act "Show Log"' in rendered


def test_modal_screen_without_choice_buttons_suppresses_pending_choices():
    pending = {
        "type": "choice_request",
        "choices": ["Underlying choice"],
    }
    screen = {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["inventory"],
        "buttons": [
            {
                "label": "Food Rations",
                "screen": "inventory",
                "actions": ["Return"],
                "action_strs": ["Return"],
            },
        ],
    }

    assert _has_choice_overlay(screen, pending) is True


def test_generic_modal_screen_suppresses_underlying_pending_choices():
    """A Ren'Py generic ``menu`` wrapper masks the story menu beneath it."""
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": "story-menu",
            "choices": ["Enter the inn", "Leave"],
        },
        "game_state": {
            "screen_buttons": [
                {
                    "label": "Return",
                    "screen": "menu",
                    "actions": ["Return"],
                },
                {
                    "label": "Preferences",
                    "screen": "menu",
                    "actions": ["ShowMenu"],
                },
            ],
        },
        "screen": {
            "type": "screen_content",
            "overlay_active": False,
            "modal_screens": ["menu"],
            "buttons": [],
            "texts": ["Settings"],
        },
    }

    data = build_state_data(raw)

    assert "pending" not in data
    assert data["_overlay_active"] is True
    assert [button["label"] for button in data["buttons"]] == [
        "Return", "Preferences",
    ]


def test_modal_choice_does_not_repeat_passive_terminal_scrollback():
    """A modal choice must not claim its passive underlay's cumulative rows."""
    terminal_rows = [
        "INCOMING TRANSMISSION — ANOMALOUS SOURCE",
        "ELARA. YOU STAYED. GOOD.",
        "MY POWER BUDGET FOR THIS WINDOW IS SMALL. TWO QUESTIONS.",
    ]
    raw = {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "choices": ["What is coming?", "Stop."],
        },
        "screen": {
            "type": "screen_content",
            "modal_screens": ["echo_terminal_choice"],
            "texts": terminal_rows,
            "overlay_texts": terminal_rows,
            "overlay_texts_by_screen": {
                "echo_terminal_live": terminal_rows,
            },
            "overlay_screens": ["echo_terminal_live"],
        },
    }

    data = build_state_data(raw)

    assert data["_overlay_active"] is True
    assert "_screen_texts" not in data


def test_modal_keeps_own_text_above_passive_terminal_scrollback():
    raw = {
        "status": "waiting_for_input",
        "screen": {
            "type": "screen_content",
            "overlay_active": True,
            "modal_screens": ["confirm"],
            "texts": ["OLD TERMINAL ROW", "Delete this save?"],
            "overlay_texts": ["OLD TERMINAL ROW"],
            "overlay_texts_by_screen": {
                "echo_terminal_live": ["OLD TERMINAL ROW"],
            },
            "overlay_screens": ["echo_terminal_live"],
        },
    }

    data = build_state_data(raw)

    assert data["_screen_texts"] == ["Delete this save?"]
    assert data["_overlay_snapshot_identity"] == (
        ("confirm", "echo_terminal_live"), ()
    )


def test_blocking_overlay_snapshot_identity_includes_generation():
    data = build_state_data({
        "status": "waiting_for_input",
        "screen": {
            "type": "screen_content",
            "overlay_active": True,
            "overlay_screens": ["station_log"],
            "overlay_generations": {"station_log": "run-3"},
            "overlay_texts": ["STATION LOG", "ENTRY"],
        },
    })

    assert data["_overlay_snapshot_identity"] == (
        ("station_log",), (("station_log", "run-3"),)
    )


class TestScreenButtonsKeyPresence:
    """Regression tests for the empty-list-vs-missing-key fix.

    Bug: format used `if game_state.get("screen_buttons")` which
    treats empty list `[]` as falsy and falls through to stale
    `screen.buttons` cache.  Fix: check `"screen_buttons" in game_state`.
    """

    def test_empty_screen_buttons_in_game_state_clears_stale(self):
        """game_state with screen_buttons=[] should override stale screen cache."""
        raw = {
            "status": "running",
            "game_state": {"type": "game_state", "screen_buttons": []},
            "screen": {
                "type": "screen_content",
                "buttons": [
                    {"label": "Continue", "actions": ["NullAction"]},
                    {"label": "Quit", "actions": ["Quit"]},
                ],
            },
        }
        data = build_state_data(raw)
        # The empty list in game_state should win — no buttons surfaced.
        assert "buttons" not in data

    def test_missing_screen_buttons_falls_back_to_screen(self):
        """game_state without screen_buttons key should fall back to screen cache."""
        raw = {
            "status": "running",
            "game_state": {"type": "game_state"},
            "screen": {
                "type": "screen_content",
                "buttons": [
                    {"label": "Continue", "actions": ["NullAction"]},
                ],
            },
        }
        data = build_state_data(raw)
        assert "buttons" in data
        labels = [b["label"] for b in data["buttons"]]
        assert "Continue" in labels

    def test_populated_screen_buttons_used(self):
        """Non-empty game_state.screen_buttons should be used directly."""
        raw = {
            "status": "running",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {"label": "Travel", "screen": "navigation"},
                ],
            },
        }
        data = build_state_data(raw)
        assert "buttons" in data
        assert data["buttons"][0]["label"] == "Travel"

    def test_choicereturn_filtered_from_raw_fallback(self):
        """When falling back to screen.buttons, ChoiceReturn entries are filtered."""
        raw = {
            "status": "running",
            "game_state": {},
            "screen": {
                "buttons": [
                    {"label": "Choice 1", "actions": ["ChoiceReturn"]},
                    {"label": "Map", "actions": ["NullAction"]},
                ],
            },
        }
        data = build_state_data(raw)
        labels = [b["label"] for b in data.get("buttons", [])]
        assert "Choice 1" not in labels
        assert "Map" in labels
        assert data["buttons"][0]["disabled"] is True

    def test_nullaction_game_state_button_is_disabled(self):
        raw = {
            "status": "idle",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "label": "Buy Marshbules: ? (too expensive)",
                        "screen": "shopscreen",
                        "actions": ["NullAction"],
                        "_category": "shop",
                    },
                ],
                "interactions": [
                    {
                        "display_label": "Buy Marshbules: ? (too expensive)",
                        "type": "shop",
                        "action_names": ["NullAction"],
                        "disabled": False,
                    },
                ],
            },
        }

        data = build_state_data(raw)

        assert data["buttons"][0]["disabled"] is True
        assert data["_interactions"][0]["disabled"] is True

    def test_compact_game_state_button_renders_disabled_suffix(self):
        raw = {
            "status": "idle",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "_category": "navigation",
                        "label": "Sleep",
                        "screen": "quick_menu",
                        "actions": ["NullAction"],
                        "is_disabled": True,
                    },
                    {
                        "_category": "navigation",
                        "label": "Map",
                        "screen": "quick_menu",
                        "actions": ["Show"],
                    },
                ],
            },
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert "Sleep (disabled)" in rendered.get("buttons", "")
        assert "Map" in rendered.get("buttons", "")

    def test_game_state_buttons_preserve_interaction_indices(self):
        raw = {
            "status": "idle",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "label": "Wait",
                        "screen": "quick_menu",
                        "actions": ["none"],
                        "_category": "navigation",
                    },
                    {
                        "label": "[Sell: Bronze Rod]",
                        "screen": "selling",
                        "actions": ["Jump"],
                        "_category": "shop",
                    },
                ],
                "interactions": [
                    {
                        "index": None,
                        "display_label": "Wait",
                        "screen": "quick_menu",
                        "category": "navigation",
                        "action_names": ["none"],
                    },
                    {
                        "index": 12,
                        "display_label": "[Sell: Bronze Rod]",
                        "screen": "selling",
                        "category": "shop",
                        "action_names": ["Jump"],
                    },
                ],
            },
        }

        data = build_state_data(raw)

        sell_button = next(
            b for b in data["buttons"]
            if b["label"] == "[Sell: Bronze Rod]"
        )
        assert sell_button["index"] == 12

    def test_mundanejob_buttons_render_as_options(self):
        raw = {
            "status": "idle",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "label": "Work for 2",
                        "screen": "mundanejob",
                        "actions": ["Hide", "Jump"],
                        "_category": "rest_util",  # the adapter's category
                    },
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "--- OPTIONS ---" in rendered["buttons"]
        assert "--- OTHER ---" not in rendered["buttons"]

    def test_live_choice_interactions_render_when_pending_missing(self):
        raw = {
            "status": "running",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {"label": "Inventory", "screen": "quick_menu"},
                    {"label": "Settings", "screen": "quick_menu"},
                ],
                "interactions": [
                    {
                        "type": "choice",
                        "display_label": "I nod and change the topic.",
                        "disabled": False,
                    },
                    {
                        "type": "choice",
                        "display_label": "This option is blocked.",
                        "disabled": True,
                    },
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "I nod and change the topic" in rendered.get("pending", "")
        assert "This option is blocked" in rendered.get("pending", "")
        assert "Inventory" in rendered.get("buttons", "")

    def test_default_focus_list_chrome_not_added_to_pending_actions(self):
        raw = {
            "status": "running",
            "pending_request": {
                "type": "choice_request",
                "id": "next",
                "choices": ["Keep working."],
            },
            "game_state": {
                "interactions": [
                    {
                        "type": "choice",
                        "source": "choice",
                        "display_label": "Keep working.",
                        "disabled": False,
                    },
                    {
                        "type": "nav",
                        "category": "navigation",
                        "screen": "_focus_list",
                        "display_label": "Save Game",
                        "_category": "other",
                        "action_names": ["ShowMenu"],
                    },
                    {
                        "type": "nav",
                        "category": "navigation",
                        "screen": "_focus_list",
                        "display_label": "History",
                        "_category": "other",
                        "action_names": ["ShowMenu"],
                    },
                    {
                        "type": "other",
                        "category": "other",
                        "screen": "_focus_list",
                        "display_label": "Skip",
                        "_category": "other",
                        "action_names": ["Skip"],
                    },
                ],
                "screen_buttons": [
                    {
                        "label": "History",
                        "screen": "_focus_list",
                        "_category": "other",
                        "actions": ["ShowMenu"],
                    },
                    {
                        "label": "Save Game",
                        "screen": "_focus_list",
                        "_category": "other",
                        "actions": ["ShowMenu"],
                    },
                    {
                        "label": "Skip",
                        "screen": "_focus_list",
                        "_category": "other",
                        "actions": ["Skip"],
                    },
                ],
            },
        }

        pending = build_state_data(raw)["pending"]
        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert pending["choices"][0]["label"] == "Keep working."
        assert "actions" not in pending
        assert "History" not in rendered.get("buttons", "")
        assert "Save Game" not in rendered.get("buttons", "")
        assert "Skip" not in rendered.get("buttons", "")

    def test_focus_skip_ahead_not_added_to_pending_actions(self):
        raw = {
            "status": "running",
            "pending_request": {
                "type": "choice_request",
                "id": "duel",
                "choices": ["Magic sword", "Dazzle him"],
                "promoted_buttons": [
                    {
                        "label": "Skip Ahead",
                        "_suppress_pending_action": True,
                    },
                    {
                        "label": "Show Log",
                        "screen": "end_menu_screen",
                    },
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "Magic sword" in rendered.get("pending", "")
        assert 'act "Skip Ahead"' not in rendered.get("pending", "")
        assert 'act "Show Log"' in rendered.get("pending", "")

    def test_unflagged_skip_ahead_can_remain_pending_action(self):
        raw = {
            "status": "running",
            "pending_request": {
                "type": "choice_request",
                "id": "skip",
                "choices": ["Wait"],
                "promoted_buttons": [{"label": "Skip Ahead"}],
            },
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert 'act "Skip Ahead"' in rendered.get("pending", "")

    def test_overlay_does_not_synthesize_hidden_choice_interactions(self):
        raw = {
            "status": "running",
            "game_state": {
                "type": "game_state",
                "interactions": [
                    {
                        "type": "choice",
                        "display_label": "Stale story choice.",
                        "disabled": False,
                    },
                ],
            },
            "screen": {
                "overlay_active": True,
                "buttons": [
                    {"label": "Close", "screen": "inventory", "actions": ["Return"]},
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "Stale story choice" not in rendered.get("pending", "")
        assert "Close" in rendered.get("buttons", "")

    def test_screen_return_button_does_not_synthesize_pending_choice(self):
        raw = {
            "status": "running",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "label": "TELESCOPE - boosts observation range",
                        "screen": "power_allocation_screen",
                        "actions": ["SetVariable"],
                        "_category": "items",
                    },
                    {
                        "label": "HEATING - keeps the station liveable",
                        "screen": "power_allocation_screen",
                        "actions": ["SetVariable"],
                        "_category": "items",
                    },
                    {
                        "label": "Confirm",
                        "screen": "power_allocation_screen",
                        "actions": ["Return"],
                        "_category": "items",
                    },
                ],
                "interactions": [
                    {
                        "source": "button",
                        "type": "items",
                        "category": "items",
                        "display_label": "TELESCOPE - boosts observation range",
                        "screen": "power_allocation_screen",
                        "action_names": ["SetVariable"],
                    },
                    {
                        "source": "button",
                        "type": "items",
                        "category": "items",
                        "display_label": "HEATING - keeps the station liveable",
                        "screen": "power_allocation_screen",
                        "action_names": ["SetVariable"],
                    },
                    {
                        "source": "button",
                        "type": "choice",
                        "category": "items",
                        "display_label": "Confirm",
                        "screen": "power_allocation_screen",
                        "action_names": ["Return"],
                    },
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "pending" not in data
        assert rendered.get("buttons", "").count("Confirm") == 1

    def test_stream_closure_is_reported_beside_any_cached_controls(self):
        data = build_wait_data([{"type": "process_gone", "_seq": 3}], stream_closed=True)
        data["buttons"] = [{"label": "Start", "screen": "main_menu", "actions": ["Start"]}]
        assert format_wait_text(data, fmt="json")["stream_closed"] is True
        assert format_wait_text(data)["stream_closed"] is True

    def test_json_state_uses_effective_status_but_preserves_raw_status(self):
        raw = {
            "status": "ended",
            "screen": {
                "buttons": [
                    {"label": "New Game", "screen": "main_menu", "actions": ["Jump"]},
                ],
            },
        }
        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True, fmt="json")

        # A closed stream overrides cached controls.
        assert rendered["status"] == "ended"
        assert rendered["stream_closed"] is True
        assert rendered["controls"] == []

    def test_running_status_hidden_when_buttons_are_actionable(self):
        raw = {
            "status": "running",
            "screen": {
                "buttons": [
                    {"label": "Return", "screen": "shop", "actions": ["Return"]},
                ],
            },
        }
        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "status" not in rendered
        assert "Return" in rendered.get("buttons", "")

    def test_idle_status_hidden_when_buttons_are_actionable(self):
        raw = {
            "status": "idle",
            "game_state": {
                "screen_buttons": [
                    {
                        "label": "Ask about work",
                        "screen": "nvl",
                        "actions": ["Jump"],
                        "_category": "topics",
                    },
                ],
            },
            "screen": {
                "button_categories": {
                    "topics": {"header": "TOPICS"},
                },
            },
        }
        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "status" not in rendered
        assert "Ask about work" in rendered.get("buttons", "")

    def test_info_button_does_not_consume_visible_topic_number(self):
        raw = {
            "status": "idle",
            "game_state": {
                "screen_buttons": [
                    {
                        "label": "A contextual hint.",
                        "screen": "nvl",
                        "actions": ["NullAction"],
                        "_category": "info",
                    },
                    {
                        "label": "Ask about herbs.",
                        "screen": "nvl",
                        "actions": ["SetField", "Jump"],
                        "_category": "topics",
                    },
                ],
            },
            "screen": {
                "button_categories": {
                    "topics": {"header": "TOPICS"},
                },
            },
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert "  1: Ask about herbs." in rendered.get("buttons", "")
        assert "  2: Ask about herbs." not in rendered.get("buttons", "")

    def test_state_button_numbers_continue_after_pending_choices(self):
        raw = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["Go north", "Go south"],
            },
            "game_state": {
                "type": "game_state",
                "choices": ["Go north", "Go south"],
                "interactions": [
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 1,
                        "display_label": "Go north",
                    },
                    {
                        "source": "choice",
                        "type": "choice",
                        "index": 2,
                        "display_label": "Go south",
                    },
                    {
                        "source": "button",
                        "type": "topic",
                        "category": "topics",
                        "index": 3,
                        "display_label": "Ask about herbs.",
                        "screen": "nvl",
                        "action_names": ["SetField", "Jump"],
                    },
                ],
                "screen_buttons": [
                    {
                        "label": "Ask about herbs.",
                        "screen": "nvl",
                        "actions": ["SetField", "Jump"],
                        "_category": "topics",
                    },
                ],
            },
            "screen": {
                "button_categories": {
                    "topics": {"header": "TOPICS"},
                },
            },
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert "  1: Go north" in rendered.get("pending", "")
        assert "  2: Go south" in rendered.get("pending", "")
        # Rendered once: in the pending block, numbered after the choices;
        # the buttons block must not repeat it.
        assert "  3: Ask about herbs." in rendered.get("pending", "")
        assert "Ask about herbs." not in rendered.get("buttons", "")

    def test_button_numbers_skip_disabled_pending_choices(self):
        # Regression: a visible disabled choice must NOT consume a button
        # number. Two enabled + one disabled choice + one topic button →
        # the topic is button 3, not 4 (the renderer offset must match the
        # resolver, which counts enabled choices only).
        raw = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["Ask about herbs", "Ask about roads"],
                "full_items": [
                    {"label": "Ask about herbs", "is_disabled": False},
                    {"label": "Ask about roads", "is_disabled": False},
                    {"label": "Pay the toll (need 5 coin)", "is_disabled": True},
                ],
            },
            "game_state": {
                "type": "game_state",
                "choices": ["Ask about herbs", "Ask about roads"],
                "interactions": [
                    {"source": "choice", "type": "choice", "index": 1,
                     "display_label": "Ask about herbs"},
                    {"source": "choice", "type": "choice", "index": 2,
                     "display_label": "Ask about roads"},
                    {"source": "button", "type": "topic", "category": "topics",
                     "index": 3, "display_label": "Open the map", "screen": "nvl",
                     "action_names": ["Jump"]},
                ],
                "screen_buttons": [
                    {"label": "Open the map", "screen": "nvl",
                     "actions": ["Jump"], "_category": "topics"},
                ],
            },
            "screen": {"button_categories": {"topics": {"header": "TOPICS"}}},
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)
        pending = rendered.get("pending", "")
        buttons = rendered.get("buttons", "")

        assert "  1: Ask about herbs" in pending
        assert "  2: Ask about roads" in pending
        # The disabled choice is shown but unnumbered.
        assert "Pay the toll" in pending
        assert "3: Pay the toll" not in pending
        # The topic button continues at 3 (after the 2 enabled choices),
        # not 4 (which would skip past the disabled choice's phantom slot).
        assert "  3: Open the map" in rendered.get("pending", "")
        assert "  4: Open the map" not in rendered.get("pending", "")
        assert "Open the map" not in buttons

    def test_caption_does_not_consume_choice_number(self):
        # Regression: a menu caption (prompt line) must render unnumbered
        # and must not shift the choices after it. Shim emits captions in
        # full_items with is_caption=True, excluded from the enabled-only
        # choices list.
        raw = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["Fight", "Flee"],
                "full_items": [
                    {"label": "What do you do now, hero?", "is_caption": True},
                    {"label": "Fight", "is_disabled": False},
                    {"label": "Flee", "is_disabled": False},
                ],
            },
        }
        rendered = format_state_text(build_state_data(raw), verbose=True)
        pending = rendered.get("pending", "")

        assert "  | What do you do now, hero?" in pending
        # Caption is not numbered, and choices keep the shim's numbering.
        assert "1: What do you do now" not in pending
        assert "  1: Fight" in pending
        assert "  2: Flee" in pending

    @pytest.mark.parametrize("verbose", [False, True])
    def test_call_screen_choice_buttons_not_duplicated(self, verbose):
        # Regression (real Echoes echo_terminal_choice shape): the bridge
        # has NO pending_request and NO game_state.choices — only
        # screen_buttons in the "choices" category (plain Return() actions)
        # plus matching choice-type interactions. The format layer
        # synthesizes a pending choice block from those interactions, so
        # the same options must not ALSO render as numbered buttons.
        raw = {
            "status": "screen_actions",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {"label": "The signal analysis toolkit.", "screen": "",
                     "actions": ["Return"], "_category": "choices"},
                    {"label": "The spacetime equations.", "screen": "",
                     "actions": ["Return"], "_category": "choices"},
                    {"label": "ARIA's source logs.", "screen": "",
                     "actions": ["Return"], "_category": "choices"},
                ],
                "interactions": [
                    {"source": "button", "type": "choice", "category": "choices",
                     "index": 1, "display_label": "The signal analysis toolkit.",
                     "action_names": ["Return"]},
                    {"source": "button", "type": "choice", "category": "choices",
                     "index": 2, "display_label": "The spacetime equations.",
                     "action_names": ["Return"]},
                    {"source": "button", "type": "choice", "category": "choices",
                     "index": 3, "display_label": "ARIA's source logs.",
                     "action_names": ["Return"]},
                ],
            },
        }
        data = build_state_data(raw)
        # Pending is synthesized from the choice interactions.
        assert data.get("pending", {}).get("type") == "choice"
        rendered = format_state_text(data, verbose=verbose)
        pending = rendered.get("pending", "")
        buttons = rendered.get("buttons", "")

        # Brief mode must preserve the same decision as full state.
        assert "  1: The signal analysis toolkit." in pending
        assert "  3: ARIA's source logs." in pending
        # Not duplicated as buttons 4-6.
        assert "4:" not in buttons
        assert "The signal analysis toolkit." not in buttons

    def test_focus_list_continue_renders_once_as_numbered_choice(self):
        raw = {
            "status": "screen_actions",
            "game_state": {
                "type": "game_state",
                "screen_buttons": [
                    {
                        "label": "\u2022 [End this.]",
                        "screen": "_focus_list",
                        "actions": ["Return"],
                        "category": "choices",
                        "index": 1,
                    },
                ],
                "interactions": [
                    {
                        "source": "button",
                        "type": "choice",
                        "category": "choices",
                        "index": 1,
                        "id": "_focus_list:\u2022 [End this.]",
                        "display_label": "\u2022 [End this.]",
                        "screen": "_focus_list",
                        "action_names": ["Return"],
                    },
                ],
            },
        }

        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert data.get("pending", {}).get("type") == "choice"
        assert "  1: [End this.]" in rendered.get("pending", "")
        assert "\u2022 [End this.]" not in rendered.get("pending", "")
        assert "_focus_list" not in rendered.get("pending", "")
        assert "End this" not in rendered.get("buttons", "")

    def test_screen_content_focus_list_continue_uses_public_category(self):
        raw = {
            "status": "screen_actions",
            "screen": {
                "type": "screen_content",
                "buttons": [
                    {
                        "label": "\u2022 [Get up.]",
                        "screen": "_focus_list",
                        "actions": ["Return"],
                        "category": "choices",
                        "index": 1,
                    },
                ],
                "interactions": [
                    {
                        "source": "button",
                        "type": "choice",
                        "category": "choices",
                        "index": 1,
                        "id": "_focus_list:\u2022 [Get up.]",
                        "display_label": "\u2022 [Get up.]",
                        "screen": "_focus_list",
                        "action_names": ["Return"],
                    },
                ],
            },
        }

        rendered = format_state_text(build_state_data(raw), verbose=True)

        assert "  1: [Get up.]" in rendered.get("pending", "")
        assert "\u2022 [Get up.]" not in rendered.get("pending", "")
        assert "Get up" not in rendered.get("buttons", "")

    def test_dedup_keeps_same_label_button_in_other_category(self):
        # The choice/button dedup must not drop a legitimate
        # button that merely shares a label with an enabled choice. Only
        # "choices"-category duplicates (call-screen Return buttons) get
        # dropped; a topics/nav button keeps its number and act(N) range.
        raw = {
            "status": "waiting_for_input",
            "pending_request": {
                "type": "choice_request",
                "choices": ["Ask about the bridge"],
            },
            "game_state": {
                "type": "game_state",
                "choices": ["Ask about the bridge"],
                "screen_buttons": [
                    # Real choice duplicate (choices category) -> dropped.
                    {"label": "Ask about the bridge", "screen": "",
                     "actions": ["Return"], "_category": "choices"},
                    # Coincidental same label in a different category -> kept.
                    {"label": "Ask about the bridge", "screen": "nvl",
                     "actions": ["Jump"], "_category": "topics"},
                ],
            },
            "screen": {"button_categories": {"topics": {"header": "TOPICS"}}},
        }
        data = build_state_data(raw)
        btns = data.get("buttons", [])
        cats = [b.get("_category") for b in btns
                if (b.get("label") or "") == "Ask about the bridge"]
        # The choices-category copy is gone; the topics copy survives.
        assert "choices" not in cats
        assert "topics" in cats

    def test_notifyimage_buttons_are_informational(self):
        raw = {
            "status": "waiting_for_input",
            "game_state": {
                "screen_buttons": [
                    {
                        "label": "You sold the iron scraps.\n+7",
                        "screen": "notifyimage",
                        "actions": ["Hide"],
                        "_category": "info",  # the adapter's category
                    },
                ],
            },
        }
        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert "--- OTHER ---" not in rendered.get("buttons", "")
        assert "--- INFO ---" in rendered.get("buttons", "")
        assert "You sold the iron scraps" in rendered.get("buttons", "")

    def test_stale_menu_screen_hidden_when_pending_choice_is_in_game(self):
        raw = {
            "status": "running",
            "context": {"context": "in_game"},
            "pending_request": {
                "type": "choice_request",
                "id": "next",
                "choices": ["Stay here"],
            },
            "screen": {
                "screens": ["menu"],
                "buttons": [
                    {"label": "Start", "screen": "menu", "actions": ["Start"]},
                ],
            },
        }
        data = build_state_data(raw)
        rendered = format_state_text(data, verbose=True)

        assert data["_lifecycle"]["stale_menu_overlay"] is True
        assert "Stay here" in rendered.get("pending", "")
        assert "Start" not in rendered.get("buttons", "")


# ---------------------------------------------------------------------------
# Anomaly formatting (shared helper used by cli.py and other clients)
# ---------------------------------------------------------------------------

def test_format_anomaly_text_renders_kind_and_first_detail():
    from vnflight.format import format_anomaly_text

    s = format_anomaly_text({
        "type": "anomaly",
        "kind": "orphaned_choice_screen",
        "details": {"screen": "rest_screen", "request_id": "r-42"},
    })

    assert "orphaned_choice_screen" in s
    assert "screen=rest_screen" in s
    assert "request_id=r-42" in s


def test_format_anomaly_text_prefers_explicit_text_when_present():
    from vnflight.format import format_anomaly_text

    assert format_anomaly_text({"text": "raw warning"}) == "raw warning"


def test_format_anomaly_text_handles_empty_event():
    from vnflight.format import format_anomaly_text

    assert format_anomaly_text({}) == "unknown"
    assert format_anomaly_text(None) == ""


def test_anomaly_summary_returns_canonical_shape():
    from vnflight.format import anomaly_summary

    out = anomaly_summary({
        "type": "anomaly",
        "kind": "duplicate_buttons",
        "details": {"label": "Continue", "duplicates": ["a", "b", "c"]},
    })
    assert out["kind"] == "duplicate_buttons"
    assert "duplicate_buttons" in out["summary"]
    assert "label=Continue" in out["summary"]
    assert out["details"] == {"label": "Continue", "duplicates": ["a", "b", "c"]}


def test_anomaly_summary_handles_non_dict_input():
    from vnflight.format import anomaly_summary

    assert anomaly_summary(None) == {}
    assert anomaly_summary("not a dict") == {}


def test_menu_caption_narration_renders_without_a_speaker_prefix():
    """The shim publishes a `menu:` caption as narration (see
    _vnf_executing_menu_statement) precisely so it cannot inherit the
    previous speaker.  The extra menu_caption marker must not disturb
    rendering: the caption reads as the prompt it is, while the say that
    preceded it keeps its speaker."""
    data = build_wait_data([
        {"type": "dialogue", "character": "Dr. Chen",
         "text": "You have that look. The one from the review board."},
        {"type": "narration", "text": "Should I tell him?",
         "menu_caption": True},
    ])

    rendered = format_wait_text(data)["text"]

    assert "[Dr. Chen] You have that look." in rendered
    assert "Should I tell him?" in rendered
    assert "[Dr. Chen] Should I tell him?" not in rendered


# ---------------------------------------------------------------------------
# (disabled) marker dedupe — Adapter-game labels carry their own suffix
# ---------------------------------------------------------------------------

def test_mark_disabled_does_not_double_game_side_suffix():
    from vnflight.format import _mark_disabled

    assert _mark_disabled("Wait") == "Wait (disabled)"
    label = "I'm too exhausted to brew potions. (Required vitality: 1) (disabled)"
    assert _mark_disabled(label) == label
    # Trailing whitespace does not defeat the check.
    assert _mark_disabled("Rest (disabled)  ") == "Rest (disabled)  "


def test_pending_actions_do_not_double_disabled_suffix():
    from vnflight.format import format_pending_text

    pending = {
        "type": "choice",
        "choices": [{"index": 1, "label": "Go on."}],
        "actions": [
            {
                "label": "Sleep (disabled)",
                "category": "navigation",
                "is_disabled": True,
            },
        ],
    }
    text = format_pending_text(pending)
    assert "Sleep (disabled)" in text
    assert "(disabled) (disabled)" not in text


# ---------------------------------------------------------------------------
# Modal overlay presentation
#
# A full-screen panel (Echoes' LOG/KIT/MAP) is what the player is looking at.
# Layering its rows over the observatory scene described a screen nobody could
# see, and silently dropping the hub menu left the agent with no idea a
# decision was waiting underneath.  A declared modal panel is the primary
# surface: its rows are the story text, its own buttons are the numbered list,
# and the covered menu is reported, not erased.
# ---------------------------------------------------------------------------


_MODAL_PANEL_ROWS = [
    "EVIDENCE LOG",
    "1. Cracked antenna mount",
    "2. Marcus's last transmission",
]
_MODAL_HUB_CHOICES = ["Check the generator", "Call Marcus", "Head outside"]


def _modal_panel_raw(*, declare_modal=True, panel_name=True):
    """An Echoes hub menu with the LOG panel open on top of it."""
    screen = {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["evidence_screen"],
        "overlay_screens": ["echo_terminal_live", "evidence_screen"],
        "overlay_texts_by_screen": {
            "echo_terminal_live": ["> QUERY ARIA"],
            "evidence_screen": list(_MODAL_PANEL_ROWS),
        },
        "texts": [
            "Select station section",
            "STATION STATUS",
            "> QUERY ARIA",
        ] + _MODAL_PANEL_ROWS,
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    }
    if declare_modal:
        screen["modal_overlay_screens"] = ["evidence_screen"]
    if panel_name:
        screen["screen_names"] = {"evidence_screen": "LOG"}
    return {
        "status": "waiting_for_input",
        "context": {"context": "in_game"},
        "pending_request": {
            "type": "choice_request",
            "id": "hub-7",
            "choices": list(_MODAL_HUB_CHOICES),
        },
        "game_state": {
            "screen_buttons": [
                {"label": "CLOSE", "screen": "evidence_screen",
                 "actions": ["Hide"], "index": 1},
            ],
        },
        "screen": screen,
    }


def _modal_panel_closed_raw():
    """The same hub menu once the panel is gone."""
    return {
        "status": "waiting_for_input",
        "context": {"context": "in_game"},
        "pending_request": {
            "type": "choice_request",
            "id": "hub-7",
            "choices": list(_MODAL_HUB_CHOICES),
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": i,
                 "display_label": label, "disabled": False}
                for i, label in enumerate(_MODAL_HUB_CHOICES, 1)
            ],
            "screen_buttons": [],
        },
        "screen": {
            "type": "screen_content",
            "screens": ["observatory_map", "nvl"],
            "texts": ["Select station section"],
        },
    }


def test_modal_overlay_makes_the_panel_the_primary_surface():
    data = build_state_data(_modal_panel_raw())

    assert data["_modal_overlay_screens"] == ["evidence_screen"]
    # The panel body, in panel order — not the map and HUD rows underneath
    # it, and not the passive terminal that is still technically visible.
    assert data["_screen_texts"] == _MODAL_PANEL_ROWS
    # The covered menu is not numbered.
    assert "pending" not in data
    assert "_pending_raw" not in data
    # But it is not erased either.
    assert data["_hidden_menu"]["panel"] == "LOG"
    assert data["_hidden_menu"]["count"] == 3
    assert data["_hidden_menu"]["labels"] == _MODAL_HUB_CHOICES
    assert data["_hidden_menu"]["screens"] == ["evidence_screen"]
    assert [b["label"] for b in data["buttons"]] == ["CLOSE"]


def test_modal_overlay_renders_panel_rows_note_and_panel_buttons():
    rendered = format_state_text(
        build_state_data(_modal_panel_raw()), verbose=True)

    assert rendered["text"] == "\n".join(_MODAL_PANEL_ROWS)
    assert rendered["overlay_note"] == (
        "Underlying menu hidden behind LOG: 3 choices "
        "(close the panel to act)"
    )
    # The panel's own control owns number 1; nothing renumbers the hub menu.
    assert "1: CLOSE" in rendered["buttons"]
    assert "pending" not in rendered
    for label in _MODAL_HUB_CHOICES:
        assert label not in rendered["buttons"]


def test_modal_overlay_note_falls_back_to_the_screen_tag():
    """A mod that registers no display name still gets an honest name."""
    data = build_state_data(_modal_panel_raw(panel_name=False))

    assert data["_hidden_menu"]["panel"] == "evidence_screen"
    assert "hidden behind evidence_screen" in format_state_text(
        data, verbose=True)["overlay_note"]


def test_modal_overlay_note_reaches_brief_state_and_wait():
    raw = _modal_panel_raw()
    data = build_state_data(raw)

    assert "hidden behind LOG" in format_state_text(data)["overlay_note"]

    wait_rendered = format_wait_text({
        "_overlay_active": True,
        "_modal_overlay_screens": data["_modal_overlay_screens"],
        "_hidden_menu": data["_hidden_menu"],
        "_screen_texts": data["_screen_texts"],
        "buttons": data["buttons"],
    })

    assert wait_rendered["overlay_note"] == (
        "Underlying menu hidden behind LOG: 3 choices "
        "(close the panel to act)"
    )
    assert wait_rendered["screen_text"] == "\n".join(_MODAL_PANEL_ROWS)
    assert "pending" not in wait_rendered


def test_modal_note_counts_only_choices_that_would_be_numbered():
    raw = _modal_panel_raw()
    raw["pending_request"]["choices"] = [
        {"label": "Marcus is unreachable", "is_caption": True},
        {"label": "Check the generator"},
        {"label": "Force the airlock", "is_disabled": True},
        {"label": "Call Marcus"},
    ]
    data = build_state_data(raw)

    assert data["_hidden_menu"]["count"] == 2
    assert data["_hidden_menu"]["labels"] == [
        "Check the generator", "Call Marcus",
    ]
    assert "2 choices" in format_state_text(data, verbose=True)["overlay_note"]


def test_closing_the_modal_restores_the_menu_and_its_numbering():
    """Open then close: the covered menu comes back numbered from 1."""
    open_data = build_state_data(_modal_panel_raw())
    closed_data = build_state_data(_modal_panel_closed_raw())

    assert "pending" not in open_data
    assert [
        (c["label"], c["index"]) for c in closed_data["pending"]["choices"]
    ] == [(label, i) for i, label in enumerate(_MODAL_HUB_CHOICES, 1)]
    # The panel is gone from every presentation channel.
    assert "_modal_overlay_screens" not in closed_data
    assert "_hidden_menu" not in closed_data
    assert "_overlay_active" not in closed_data

    rendered = format_state_text(closed_data, verbose=True)
    assert "overlay_note" not in rendered
    for i, label in enumerate(_MODAL_HUB_CHOICES, 1):
        assert "{}: {}".format(i, label) in rendered["pending"]


def test_undeclared_overlay_keeps_the_layered_presentation():
    """an adapter game's journal is blocking, not modal: nothing changes for it.

    Without ``modal_overlay_screens`` the scene rows stay in the overlay text
    channel and no hidden-menu note appears — byte-for-byte the old contract.
    """
    data = build_state_data(_modal_panel_raw(declare_modal=False))

    assert "_modal_overlay_screens" not in data
    assert "_hidden_menu" not in data
    assert data["_overlay_active"] is True
    # Legacy behavior: the scene's own rows are still merged in, and only the
    # passive terminal's contribution is subtracted.
    assert data["_screen_texts"] == [
        "Select station section", "STATION STATUS",
    ] + _MODAL_PANEL_ROWS
    assert "overlay_note" not in format_state_text(data, verbose=True)


def test_modal_panel_name_is_recorded_without_a_covered_menu():
    """The panel name must be available to a refusal aimed at a
    BUTTON on the surface underneath, where there is no ``_hidden_menu`` to
    read it from.  Every panel open in the recorded runs was over the
    navigation row, never over a numbered menu.
    """
    raw = _modal_panel_raw()
    raw.pop("pending_request")
    data = build_state_data(raw)

    assert data["_modal_overlay_screens"] == ["evidence_screen"]
    assert data["_modal_overlay_panel"] == "LOG"
    # No covered menu, so the note stays silent — this gating was confirmed
    # correct against all 53 modal frames in the recorded bridge logs.
    assert "_hidden_menu" not in data
    assert "overlay_note" not in format_state_text(data, verbose=True)


def test_modal_panel_name_falls_back_to_the_tag_without_a_covered_menu():
    raw = _modal_panel_raw(panel_name=False)
    raw.pop("pending_request")

    assert build_state_data(raw)["_modal_overlay_panel"] == "evidence_screen"


def test_undeclared_overlay_records_no_panel_name():
    raw = _modal_panel_raw(declare_modal=False)
    raw.pop("pending_request")

    assert "_modal_overlay_panel" not in build_state_data(raw)


def test_modal_panel_rows_survive_a_missing_contributor_entry():
    """A declared modal with no scraped rows falls back, never blanks out."""
    raw = _modal_panel_raw()
    raw["screen"]["overlay_texts_by_screen"].pop("evidence_screen")
    data = build_state_data(raw)

    assert data["_modal_overlay_screens"] == ["evidence_screen"]
    # No provenance for the panel: keep the legacy body rather than claiming
    # the panel is empty.
    assert _MODAL_PANEL_ROWS[0] in data["_screen_texts"]


# --- Anomaly visibility -------------------------------------------------
#
# 578c4247 moved every anomaly into status.anomalies, which no renderer
# printed: orphaned_choice_screen lines were interleaving with dialogue.
# The side effect was that a crashed game (renpy_exception) also went
# unreported to agents — agents in one run clicked an exception screen for 60+
# tool calls without ever being told the game had crashed. Errors are
# visible by default now; the noisy kinds stay opt-in.

def _anomaly_event(kind, message):
    return {
        "type": "anomaly",
        "kind": kind,
        "details": {"type": kind, "message": message},
    }


_EXC_EVENT = _anomaly_event(
    "renpy_exception",
    "Ren'Py exception: While running game code:\n"
    "Exception: The say screen must return a Text object.",
)
_NOISE_EVENT = _anomaly_event("duplicate_buttons", "2 duplicate buttons")


def test_wait_reports_a_game_error_by_default():
    from vnflight.format import format_wait_text

    data = build_wait_data([
        _EXC_EVENT,
        {"type": "dialogue", "character": "Voss", "text": "hello"},
    ])
    note = format_wait_text(data)["anomaly_note"]

    assert "GAME ERROR" in note
    assert "renpy_exception" in note
    # The message is flattened to one line and carries the "clicking its
    # buttons will not resume" advice those agents never got.
    assert "\n" not in note
    assert "exception screen" in note


def test_wait_hides_scrape_diagnostics_by_default_and_shows_them_on_all():
    from vnflight.format import format_wait_text

    data = build_wait_data([_NOISE_EVENT])

    assert "anomaly_note" not in format_wait_text(data)
    note_all = format_wait_text(data, anomalies="all")["anomaly_note"]
    assert "duplicate_buttons" in note_all
    assert "GAME ERROR" not in note_all


def test_anomalies_off_suppresses_even_a_game_error():
    from vnflight.format import format_wait_text

    data = build_wait_data([_EXC_EVENT])

    assert "anomaly_note" not in format_wait_text(data, anomalies="off")
    # The structured channel is untouched by visibility: JSON consumers and
    # other tools still read status.anomalies as before.
    assert data["status"]["anomalies"]


def test_state_surfaces_the_bridge_sticky_anomaly():
    import time

    from vnflight.format import format_state_text

    latched = dict(_EXC_EVENT, _latched_at=time.time())
    data = build_state_data({"status": "in_game", "anomaly": latched})

    assert data["anomalies"] == [latched]
    assert "GAME ERROR" in format_state_text(data)["anomaly_note"]
    assert "anomaly_note" not in format_state_text(data, anomalies="off")


def test_state_without_an_anomaly_adds_no_key():
    data = build_state_data({"status": "in_game"})

    assert "anomalies" not in data


def test_repeated_identical_anomalies_render_once():
    from vnflight.format import format_wait_text

    data = build_wait_data([_EXC_EVENT, _EXC_EVENT, _EXC_EVENT])

    assert format_wait_text(data)["anomaly_note"].count("GAME ERROR") == 1


def test_one_exception_reported_by_hook_and_screen_detector_renders_once():
    # The exception hook's anomaly and the screen detector's
    # generic one printed two GAME ERROR blocks with the same guidance.
    from vnflight.format import format_wait_text

    generic = _anomaly_event(
        "renpy_exception", "Ren'Py exception detected. The game may need Ignore/Reload.")
    note = format_wait_text(build_wait_data([_EXC_EVENT, generic]))["anomaly_note"]
    assert note.count("GAME ERROR") == 1 and note.count("exception screen") == 1
    assert "The say screen must return a Text object" in note
    assert "Ren'Py exception detected" not in note
    # A different error kind is still its own line.
    other = _anomaly_event("script_error", "Ren'Py exception in an init block")
    note = format_wait_text(build_wait_data([_EXC_EVENT, other]))["anomaly_note"]
    assert note.count("GAME ERROR") == 2 and "script_error" in note


def test_anomaly_error_classification():
    from vnflight.format import anomaly_is_error

    assert anomaly_is_error("renpy_exception", "")
    # Kind may be missing when a mod reports free-form text.
    assert anomaly_is_error("unknown", "Ren'Py exception: boom")
    assert not anomaly_is_error("duplicate_buttons", "2 duplicate buttons")
    assert not anomaly_is_error("orphaned_choice_screen", "menu without say")


def test_state_ignores_a_resolved_anomaly_latch():
    """Story progress since the latch decides, not age.

    A live adapter-game slot once carried a duplicate_buttons latch for
    thousands of turns of healthy play; reporting it forever would train
    agents to ignore the one message that matters. But an exception screen
    that has been up for an hour is still the current situation: the bridge
    marks the latch resolved only when a later story event arrives, and
    the renderer trusts that mark alone.
    """
    import time

    from vnflight.format import format_state_text

    old_but_current = dict(_EXC_EVENT, _latched_at=time.time() - 3600)
    resolved = dict(
        _EXC_EVENT, _latched_at=time.time() - 5,
        _resolved_at=time.time(), _resolved_by="dialogue")

    assert format_state_text(
        build_state_data({"status": "in_game", "anomaly": old_but_current})
    )["anomaly_note"]
    stale_data = build_state_data({"status": "in_game", "anomaly": resolved})
    assert "anomaly_note" not in format_state_text(stale_data)
    # Still available to diagnostics, just not presented as current.
    assert stale_data["_stale_anomaly"] == resolved
    assert "anomalies" not in stale_data


def test_latched_and_streamed_copies_of_one_anomaly_render_once(monkeypatch):
    """A wait carries the streamed event AND the bridge latch (merged from
    the decision snapshot); the agent must read one line, not two."""
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    import time

    from vnflight.format import format_wait_text

    data = build_wait_data([_EXC_EVENT])
    data["anomalies"] = [dict(_EXC_EVENT, _latched_at=time.time())]

    note = format_wait_text(data)["anomaly_note"]
    assert note.count("GAME ERROR") == 1
    assert "message=" not in note
    assert 'act(target="Ignore")' in note
    assert 'act(target="Rollback")' in note
    assert "Neither back() nor rewind() dismisses" in note


def test_unstamped_anomaly_latch_is_not_treated_as_current():
    """Bridge and client ship as one artifact: every latch is stamped.

    An unstamped latch is malformed, so it is not presented as something
    happening now.
    """
    from vnflight.format import format_state_text

    data = build_state_data({"status": "in_game", "anomaly": _EXC_EVENT})

    assert "anomaly_note" not in format_state_text(data)
    assert data["_stale_anomaly"] == _EXC_EVENT


def test_input_hint_names_the_documented_cli_invocation():
    from vnflight.format import format_pending_text

    text = format_pending_text({"type": "input", "prompt": "What is your name?"})
    from vnflight.lib import cli_command_hint
    assert f'{cli_command_hint()} input "your text"' in text
    assert 'vnflight input "your text" in CLI' not in text


def test_state_does_not_render_pending_actions_a_second_time_as_buttons():
    """With a menu pending, the quick-menu button rode along in the pending
    block ("4: Q.Load") and was rendered again in the buttons block."""
    from vnflight.format import _buttons_not_in_pending_actions

    pending = {"actions": [
        {"label": "Q.Load", "category": "other", "index": 4, "id": "quick:load"},
        {"label": "Journal", "type": "other"},
    ]}
    buttons = [
        {"label": "Q.Load", "id": "quick:load", "index": 0},
        {"label": "journal", "index": 1},
        {"label": "Map", "index": 2},
    ]
    kept = _buttons_not_in_pending_actions(buttons, pending)
    assert [b["label"] for b in kept] == ["Map"]
    # Nothing listed as an action: buttons are untouched.
    assert _buttons_not_in_pending_actions(buttons, {"actions": []}) == buttons


def test_quick_menu_file_actions_are_navigation_not_numbered_buttons():
    """Mystic Cafe's "Q.Load" (FileLoad on the quick menu) arrives from the
    focus-list scrape with screen "_focus_list", so the quick_menu screen
    rule never saw it and it was numbered under OTHER BUTTONS on every
    read.  It is stock quick-menu chrome like Q.Save beside it: hidden from
    the button list (the `load` verb is the way to load), never a decision.
    Slot buttons on the load screen keep their own category."""
    from vnflight.format import _categorize_button

    quick = {"label": "Q.Load", "screen": "_focus_list", "actions": ["FileLoad"]}
    assert _categorize_button(quick) is None
    quick_save_fallback = {"label": "Q.Save", "screen": "_focus_list",
                           "actions": ["FileTakeScreenshot", "FileSave"]}
    assert _categorize_button(quick_save_fallback) is None
    quick_save = {"label": "Q.Save", "screen": "quick_menu", "actions": ["FileSave"]}
    assert _categorize_button(quick_save) == "navigation"
    slot = {"label": "1. Empty Slot", "screen": "load", "actions": ["FileLoad"]}
    assert _categorize_button(slot) not in ("navigation", None)


def test_state_button_takes_navigation_from_the_shim_typed_interaction():
    """A shim-typed nav interaction keeps its category; stock quick-menu
    chrome (here Q.Load beside it) is not listed at all."""
    from vnflight.format import build_state_data

    raw = {
        "status": "running",
        "context": {"context": "in_game"},
        "game_state": {
            "type": "game_state",
            "interactions": [
                {"id": "_focus_list:Q.Load", "display_label": "Q.Load",
                 "type": "nav", "source": "button", "screen": "_focus_list",
                 "index": 6, "action_names": ["FileLoad"]},
                {"id": "hud:Map", "display_label": "Map",
                 "type": "nav", "source": "button", "screen": "hud",
                 "index": 7, "action_names": ["ShowMenu"]},
            ],
            "screen_buttons": [
                {"label": "Q.Load", "screen": "_focus_list",
                 "actions": ["FileLoad"], "index": 6},
                {"label": "Map", "screen": "hud",
                 "actions": ["ShowMenu"], "index": 7},
            ],
        },
    }
    data = build_state_data(raw)
    labels = [b.get("label") for b in data["buttons"]]
    assert "Q.Load" not in labels
    assert labels == ["Map"]
    assert data["buttons"][0]["_category"] == "navigation"


def test_no_enabled_choices_guidance_points_at_shown_controls_before_rollback():
    from vnflight.format import _no_enabled_choices_guidance
    # Shown controls speak for themselves (driver view): no line at all.
    assert _no_enabled_choices_guidance([None, "navigation"]) == ""
    # Navigation can lead on (Roadwarden's Travel): no dead-end alarm.
    assert _no_enabled_choices_guidance(["navigation", "navigation"]) == ""
    without = _no_enabled_choices_guidance([])
    assert "`load` or `rewind`" in without and "dead end" in without


def test_discovery_only_inputs_stay_out_of_text():
    # Every agent in one run called the keys/scroll-bar summary line noise.
    from vnflight.format import _attach_input_controls
    rows = ([dict(kind="key", label="Key " + k) for k in "FiImMjJcC"] + [dict(kind="key", label="Key K_F5")]
            + [dict(kind="bar", label="story text", destination="scroll", value=0, range=0)]
            + [dict(kind="bar", label="Bar", destination="unknown", value=900.0, range=900.0)]
            + [dict(kind="drag", label="Card", droppable=True)]
            + [dict(kind="bar", label="Volume", operations=["adjust"])])
    shown = {"controls": [dict(number=1, label="Go")]}
    result = _attach_input_controls(dict(shown), {"input_controls": rows})
    assert "input_guidance" not in result
    assert result["input_controls"] == rows
    # With nothing operable shown, say why instead of looking like a busy game.
    # Roadwarden's travel and sleep pass through such a screen: name the way on.
    bare = _attach_input_controls({}, {"input_controls": rows})
    assert bare["input_guidance"].startswith(
        "No control vnflight can operate is shown; this screen's inputs "
        "(10 keys, 1 scroll bar, 1 bar, 1 drop target) are discovery only; ")
    assert "wait" in bare["input_guidance"].rsplit(";", 1)[1]


@pytest.mark.parametrize("label", ["10.7", "0.0", "45%", "10/100", "-3"])
def test_a_bar_named_only_by_its_number_is_not_listed(label):
    # Long Live the Queen's skill bars carry only their value as text.
    from vnflight.format import _attach_input_controls
    rows = [dict(kind="bar", label=label, destination="value", value=10, range=100),
            dict(kind="bar", label="Health", destination="value", value=30, range=100)]
    result = _attach_input_controls({"controls": [dict(number=1, label="Go")]}, {"input_controls": rows})
    assert result["input_guidance"] == "Bar values (not operable here): Health 30/100."
    assert result["input_controls"] == rows


def test_discovery_summary_keeps_a_status_bars_value():
    from vnflight.format import _attach_input_controls
    rows = [dict(kind="bar", label="Health", destination="value", value=30, range=100)]
    result = _attach_input_controls({}, {"input_controls": rows})
    assert result["input_guidance"].startswith("Bar values (not operable here): Health 30/100.")


@pytest.mark.parametrize("item,chrome", [
    (dict(screen="_focus_list", display_label="Auto forward", actions=["ToggleField"],
          action_strs=["ToggleField field=afm_enable"]), True),
    (dict(screen="_focus_list", display_label="[unlabelled]", actions=["ShowMenu"],
          action_strs=["ShowMenu screen=history"]), True),
    (dict(screen="_focus_list", display_label="[unlabelled]", actions=["ShowMenu"],
          action_strs=["ShowMenu screen=inventory_panel"]), False),
    (dict(screen="_focus_list", display_label="[unlabelled]", actions=["Jump"],
          action_strs=["Jump label=chapter2"]), False),
    (dict(screen="cabin", display_label="Auto forward", actions=["ToggleField"],
          action_strs=["ToggleField field=afm_enable"]), False),
])
def test_default_quick_menu_chrome_covers_auto_forward_and_image_menu_buttons(item, chrome):
    from vnflight.lifecycle import item_is_default_focus_chrome
    assert item_is_default_focus_chrome(item) is chrome


def test_narration_does_not_repeat_the_discovery_only_explanation():
    # StP: every narration response (story, no controls) carried the line.
    from vnflight.format import _attach_input_controls
    rows = [dict(kind="key", label="Key K_j"), dict(kind="key", label="Key K_F5")]
    narration = _attach_input_controls({"text": "[The Narrator] You're at a stop by the docks."},
                                       {"input_controls": rows})
    assert "input_guidance" not in narration
