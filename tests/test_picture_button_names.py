"""A picture button that only does a standard Ren'Py thing is listed by that name."""
from types import SimpleNamespace as NS

import pytest

from scripted_game import call, game, running_bridge  # noqa: F401
from test_shim_static import load_shim_functions
from test_title_act_hint import POSITION, show_title
from vnflight.target_matching import match_control_label


class Start:
    def __init__(self, label="start"):
        self.label = label


class ShowMenu:
    def __init__(self, screen=None):
        self.screen = screen


class Rollback:
    pass


class Quit:
    pass


class HideInterface:
    pass


class Play:
    pass


def namer():
    sdk = dict(Start=Start, ShowMenu=ShowMenu, Rollback=Rollback, Play=Play)
    types = {(False, id(cls)): (cls, name) for name, cls in sdk.items()}
    types[("naming",)] = [(Quit, "Quit"), (HideInterface, "HideInterface")]
    ns = load_shim_functions('_vnf_standard_action_name', '_vnf_binding_type_name', '_vnf_choice_action_parts',
                             '_vnf_binding_instance_dict')
    ns['_vnf_standard_action_name'].__globals__['_vnf_runtime'] = NS(action_binding_types=types)
    return ns['_vnf_standard_action_name']


@pytest.mark.parametrize("action,name", [
    (Start(), "Start"), (Start(None), "Start"), ([Start()], "Start"),
    (ShowMenu("load"), "Load"), (ShowMenu("save"), "Save"), (ShowMenu("preferences"), "Preferences"),
    (ShowMenu("history"), "History"), (ShowMenu("about"), "About"), (ShowMenu("help"), "Help"),
    (Rollback(), "Back"), (Quit(), "Quit"), (HideInterface(), "Hide interface"),
])
def test_a_standard_action_names_its_picture(action, name):
    assert namer()(action) == name


def test_nothing_private_or_guessed_becomes_a_name():
    name = namer()

    class Text(str):
        def __eq__(self, other):
            pytest.fail("no game comparison")
        __hash__ = str.__hash__

    fake = type("Start", (), {"label": "start"})()
    derived = type("Quit", (Quit,), {})()
    for action in (None, [], Start("secret_route"), ShowMenu("secret_gallery"), ShowMenu(), ShowMenu(Text("load")),
                   fake, derived, Play(), [Start(), Play()], lambda: None):
        assert name(action) == "", action


def rows(*labels):
    return [dict(id=str(n), display_label=label, screen="title") for n, label in enumerate(labels)]


def test_act_takes_the_name_alone_and_never_a_word_of_the_position():
    shown = rows("Start " + POSITION, "Load [image button, top left, x92 y51]", POSITION)
    assert match_control_label("start", shown)[0] is shown[0]
    assert match_control_label("Load", shown)[0] is shown[1]
    for word in ("top", "left", "image", "button", "x92"):
        assert match_control_label(word, shown)[0] is None
    twins = rows("Start " + POSITION, "Start [image button, top left, x92 y51]")
    found, tied, _ = match_control_label("Start", twins)
    assert found is None and len(tied) == 2


@pytest.mark.parametrize("labels,target", [
    (["Load " + POSITION, "Start " + POSITION, "Quit " + POSITION], 'act(target="Start")'),
    (["Start over", "Start " + POSITION, "Quit " + POSITION], "Start " + POSITION),
])
def test_the_title_hint_uses_the_short_name_when_it_is_enough(game, labels, target):
    g = game("picture-title")
    show_title(g, labels)
    _, text, _ = call(g.ctx, "wait", {"timeout": 3})
    assert target in text, text
