"""A confirmed native activation preserves the button's audio feedback."""
from types import SimpleNamespace as NS

import pytest

from test_modal_reachability import controls, engine


def sound_button():
    e = engine()
    root = e.add('owned_audio', label='Choose')
    widget = root.child
    widget.style = NS(activate_sound='owned-click.ogg')
    e.ns['renpy'].display.behavior = NS(Button=type(widget))
    e.ns['renpy'].exports.play = lambda sound: e.calls.append(('play', sound))
    return e, root, widget


def test_public_click_plays_once_immediately_before_its_action():
    e, root, widget = sound_button()
    assert ('Choose', 'owned_audio:Choose') in controls(e.publish())
    e.act('owned_audio:Choose')
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == [('play', 'owned-click.ogg'), 'Choose']


def test_refused_click_does_not_play_a_sound():
    e, root, widget = sound_button()
    e.publish()
    e.ns['_vnf_cmd_act']('act', dict(id='owned_audio:Choose', nonce='refused'))
    e.add('cover', modal=True)
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == []


def test_planned_choice_uses_the_same_activation_sound_once():
    from test_screen_snapshot_index import observed_legacy_menu

    e, root, widget = sound_button()
    menu = observed_legacy_menu(e, 17)
    def choose(self):
        e.calls.append('choice')
        return self.value
    ChoiceReturn = type('ChoiceReturn', (), dict(value=17, __call__=choose,
                                               get_sensitive=lambda self: True))
    action = ChoiceReturn()
    action.location = menu['frame']['location']
    widget.action = action
    e.ns['_vnf_runtime'].action_binding_types[(False, id(ChoiceReturn))] = (ChoiceReturn, 'ChoiceReturn')
    e.ns['renpy'].exports.is_sensitive = lambda action: action.get_sensitive()
    plan = e.ns['_vnf_plan_choice'](menu, 1)
    assert plan['error'] is None and plan['widget'] is widget
    e.ns['_vnf_run_menu_choice'](17, plan=plan)
    assert e.calls == [('play', 'owned-click.ogg'), 'choice']
    assert e.p.ends == [17]


@pytest.mark.parametrize('kind', ['hover', 'unhover', 'input_action'])
def test_nonactivation_callbacks_do_not_play_button_audio(kind):
    e, root, widget = sound_button()
    e.ns['_vnf_run_button_action'](lambda: e.calls.append(kind), root)
    assert e.calls == [kind]
