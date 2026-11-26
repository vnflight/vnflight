"""A button is selected for the agent only when the game draws it selected.

Roadwarden's topic buttons (SetField setup, already holding its values, plus
Jump) are engine-selected but drawn like their peers; they used to be hidden by
a Jump/Call/Return special case, now by the drawn-selection rule (Nov 7 2026
probe: every topic button's style draws no selected state).
"""
from types import SimpleNamespace as NS

import pytest

from test_selection_drawn import HELPERS, Style, label, namespace


def _kind(name):
    return type(name, (), {"get_selected": lambda self: True})


SetField, Jump, Call, Return = (_kind(n) for n in ("SetField", "Jump", "Call", "Return"))

PLAIN = {"color": "#816271", "hover_color": "#f6d6bd"}
DRAWN = {"color": "#816271", "selected_color": "#ffffff"}


def selected(action, label_props, widget_override=None):
    ns = namespace()
    ns["renpy"].display = NS(behavior=NS(is_selected=lambda a: True))
    widget = NS(action=action, style=Style({}), children=[label(label_props)])
    if widget_override is not None:
        widget.is_selected = lambda: widget_override
    return ns["_vnf_button_is_selected"](widget)


@pytest.mark.parametrize("transfer", [Jump, Call, Return])
def test_topic_button_drawn_like_its_peers_is_not_selected(transfer):
    assert selected([SetField(), SetField(), transfer()], PLAIN) is False
    assert selected(transfer(), PLAIN, widget_override=True) is False


@pytest.mark.parametrize("transfer", [Jump, Call, Return])
def test_a_transfer_button_the_game_draws_selected_is_reported(transfer):
    # A chapter list highlighting the current chapter: the player sees it.
    assert selected([SetField(), transfer()], DRAWN) is True


def test_real_toggles_keep_their_selected_state():
    assert selected([SetField()], DRAWN) is True
    assert selected(SetField(), DRAWN, widget_override=False) is False
