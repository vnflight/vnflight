"""A choice counts as story progress when an option is picked.

"Picked" means the menu returned an option's value, whoever activated it; a
HUD or screen control that ends the menu with its own value is not a pick.
"""
import pytest

from test_modal_reachability import engine
from test_visible_action_scrape import Return
from test_shim_static import load_shim_functions


def _menu_with_click(agent_click, returned):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    ns = load_shim_functions('_vnf_wrap_interact_rewind_hold', namespace=ns)
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_claim_interact_rewind_hold'] = lambda: None
    picks = []
    wrapper = ns['_vnf_make_menu_wrapper']
    wrapper.__globals__['_vnf_note_story_choice'] = lambda: picks.append(returned)

    def custom(items):
        menu = ns['_vnf_current_menu_context'][0]
        control = Return(returned)

        def interaction(**kw):
            if agent_click:
                # What the agent click executor records after a native click
                # whose action returned a value.
                ns['_vnf_record_menu_click'](menu, control, returned, 'Map' if returned == 'open_map' else 'Go north')
            return returned
        return ns['_vnf_wrap_interact_rewind_hold'](interaction)(type='screen')

    wrapper(custom, public_name='menu')([('Go north', 'north'), ('Go south', 'south')])
    return picks


@pytest.mark.parametrize('agent_click', [True, False])
def test_a_control_returning_its_own_value_is_not_a_choice_made(agent_click):
    assert _menu_with_click(agent_click, 'open_map') == []


@pytest.mark.parametrize('agent_click', [True, False])
def test_an_option_returned_by_anyone_is_one_choice_made(agent_click):
    assert _menu_with_click(agent_click, 'north') == ['north']


def test_a_pick_in_a_renumbered_menu_is_matched_in_the_current_numbering():
    """After the visibility filter renumbers a
    published menu, completion read the first-published map, missed the pick
    and never counted it as a choice made."""
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    ns = load_shim_functions('_vnf_wrap_interact_rewind_hold', namespace=ns)
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_claim_interact_rewind_hold'] = lambda: None
    picks = []
    wrapper = ns['_vnf_make_menu_wrapper']
    wrapper.__globals__['_vnf_note_story_choice'] = lambda: picks.append('picked')

    def custom(items):
        menu = ns['_vnf_current_menu_context'][0]
        # The first draw did not render "Go west": republished as 1, 2.
        kept = [dict(c) for c in menu['choices'] if c.get('label') != 'Go west']
        for number, choice in enumerate(kept, 1):
            choice['index'] = number
        menu['choices'] = kept
        menu['value_map'] = {1: 'north', 2: 'south'}

        def interaction(**kw):
            ns['_vnf_record_menu_completion'](dict(frame=menu['frame'], index=2,
                value='south', label='Go south'))
            return 'south'
        return ns['_vnf_wrap_interact_rewind_hold'](interaction)(type='screen')

    wrapper(custom, public_name='menu')([('Go west', 'west'), ('Go north', 'north'), ('Go south', 'south')])
    assert picks == ['picked']


def test_resync_moves_the_menu_wrappers_request_id():
    """Resync updated ctx['req_id'] but not the
    wrapper_req holder that completion, user_choice and the exit hook read."""
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    ns = load_shim_functions('_vnf_wrap_interact_rewind_hold', '_vnf_cmd_resync', namespace=ns)
    ns['_vnf_current_pause'] = lambda: None
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_claim_interact_rewind_hold'] = lambda: None
    seen = []

    def custom(items):
        menu = ns['_vnf_current_menu_context'][0]
        old = menu['req_id']
        ns['_vnf_client']._get = lambda path: {'pending': None}
        ns['_vnf_cmd_resync']('resync', {'nonce': 'resync-holder'})
        seen.append((old, menu['req_id'], menu['wrapper_req'][0]))
        return ns['_vnf_wrap_interact_rewind_hold'](lambda **kw: 'north')(type='screen')

    ns['_vnf_make_menu_wrapper'](custom, public_name='menu')([('Go north', 'north'), ('Go south', 'south')])
    (old, new, holder), = seen
    assert new != old and holder == new
