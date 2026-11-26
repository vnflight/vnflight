"""Attribution follows a completed native advance, not its elapsed frame time."""
from types import SimpleNamespace as N

import pytest

from test_advance_wait_ownership import SDK, model
from test_shim_static import exec_shim_nodes, shim_nodes


def dialogue(version):
    p = model(version)
    ns, runtime = p.ns, p.runtime
    exec_shim_nodes(shim_nodes('_vnf_character_callback', '_vnf_periodic_auto_advance'), ns)
    wall, events = [100.0], []
    p.renpy.game.contexts = [p.context]
    p.renpy.game.preferences = N(afm_enable=False)
    p.renpy.exports.end_interaction = p.renpy.end_interaction
    ns['_vnf_client'].push_event = ns['_vnf_client'].push_event_sync = events.append
    ns['_vnf_mouse'] = N(is_user_active=lambda: True)
    ns['_vnf_time'] = ns['_vnf_time_module'] = N(time=lambda: wall[0])
    ns['_vnf_elapsed_time'] = lambda: wall[0]
    ns['_vnf_plain_text'] = lambda value, **kwargs: value
    ns['_vnf_executing_menu_statement'] = lambda: False
    ns['_vnf_pref_sync_auto_advance'] = lambda: None
    ns['_vnf_refresh_transform_pause_reasons'] = lambda: False
    ns['_vnf_effective_dialogue_advance_mode'] = lambda: 'external'
    ns['_vnf_auto_advance_active'] = True
    player = ns['vnf_player']
    player.dialogue_dedup = False
    player.auto_advance = True
    player.reading_cps = player.text_cps = player.auto_advance_delay = player.post_reveal_hold = 0
    runtime._vnf_last_shim_action_time = 1.0

    def say(text, act=None):
        def original(*args, **kwargs):
            ns['_vnf_character_callback']('begin', interact=True, type='say')
            ns['_vnf_character_callback']('show_done', interact=True, type='say')
            return p.interact(lambda: act() if act else None, 'say')
        return ns['_vnf_wrap_display_say'](original)(None, text, interact=True, type='say')

    def advance():
        assert ns['_vnf_cmd_advance']('advance', {'nonce': 'owned-advance'}) is None
        return p.execute_timer()

    def story(text):
        return next(event for event in events if event.get('text') == text)

    return p, wall, events, say, advance, story


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('automatic', [False, True])
def test_slow_successor_has_one_scoped_shim_attribution(version, automatic):
    p, wall, events, say, advance, story = dialogue(version)
    action = p.ns['_vnf_periodic_auto_advance'] if automatic else advance
    assert say('First', action) is True
    wall[0] += 120
    say('After the slow frame')
    assert story('After the slow frame').get('user_initiated') is not True
    if not automatic:
        assert any(event.get('nonce') == 'owned-advance' and event.get('success') for event in events)
    wall[0] += 120
    say('After a player click')
    assert story('After a player click')['user_initiated'] is True


@pytest.mark.parametrize('version', SDK)
def test_refused_advance_does_not_claim_a_later_player_click(version):
    p, wall, events, say, advance, story = dialogue(version)
    def refuse():
        assert p.ns['_vnf_cmd_advance']('advance', {'nonce': 'refused'}) is None
        p.runtime.say_owner['shown'] = False
        return p.execute_timer()
    assert say('First', refuse) is None
    assert any(event.get('nonce') == 'refused' and event.get('success') is False for event in events)
    wall[0] += 120
    say('Player advanced')
    assert story('Player advanced')['user_initiated'] is True


@pytest.mark.parametrize('automatic', [False, True])
def test_child_dialogue_cannot_consume_the_parent_advance(automatic):
    p, wall, _, say, advance, story = dialogue('8.5.2')
    assert say('Parent', p.ns['_vnf_periodic_auto_advance'] if automatic else advance) is True
    wall[0] += 120
    child = N(current='child')
    p.contexts[0] = child
    p.renpy.game.contexts.append(child)
    say('Child player click')
    assert story('Child player click')['user_initiated'] is True
    p.renpy.game.contexts.pop()
    p.contexts[0] = p.context
    say('Parent successor')
    assert story('Parent successor').get('user_initiated') is not True


def test_timeline_change_does_not_attribute_old_advance():
    p, wall, _, say, advance, story = dialogue('8.5.2')
    assert say('Before load', advance) is True
    p.runtime.timeline_serial += 1
    wall[0] += 120
    say('New timeline player click')
    assert story('New timeline player click')['user_initiated'] is True


def test_failed_automatic_dismissal_does_not_claim_the_players_next_line():
    p, wall, _, say, _, story = dialogue('8.5.2')
    def fail(_value):
        raise RuntimeError('engine did not dismiss')
    p.renpy.exports.end_interaction = fail
    assert say('Still waiting', p.ns['_vnf_periodic_auto_advance']) is None
    wall[0] += 120
    say('Player finally dismissed')
    assert story('Player finally dismissed')['user_initiated'] is True


def test_retired_contexts_do_not_accumulate_pending_attribution():
    p, wall, _, say, advance, story = dialogue('8.5.2')
    for index in range(100):
        child = N(current='child-%d' % index)
        p.contexts[0] = child
        p.renpy.game.contexts[:] = [p.context, child]
        assert say('Child %d' % index, advance) is True
    assert len(p.ns['_vnf_shim_advance_contexts']) == 1
    p.contexts[0] = p.context
    p.renpy.game.contexts[:] = [p.context]
    wall[0] += 120
    say('Parent player click')
    assert story('Parent player click')['user_initiated'] is True
