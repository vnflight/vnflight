"""Shown forms own idle interactions, while HUD fields and parent forms do not."""
from types import SimpleNamespace as NS

import pytest

from test_custom_input_screen import _field_environment, _field, _screen
from optional_tools import needs_tool
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('kind,offered', [('pause', True), ('misc', True), ('screen', True),
    ('say', False), ('nvl', False), ('menu', False), ('choice', False),
    ('input', False), ('unknown', False)])
def test_shown_form_eligibility_uses_native_interaction(kind, offered):
    ns, request, requests, _, _ = _field_environment()
    ns['renpy'].exports.current_interact_type = lambda: kind
    screen = _screen(_field())
    screen['modal'] = False
    assert ns['_vnf_refresh_screen_inputs']([screen]) is offered
    assert bool(requests) is offered
    assert bool(request.request_id) is offered


@pytest.mark.parametrize('kind', ['pause', 'misc', 'screen'])
def test_parent_shown_form_is_not_adopted_in_a_nested_context(kind):
    ns, request, requests, events, owners = _field_environment()
    ns['renpy'].exports.current_interact_type = lambda: kind
    parent = NS(scene_lists=NS(get_displayable_by_tag=lambda layer, tag: owners[tag]))
    child = NS(scene_lists=NS(get_displayable_by_tag=lambda layer, tag: owners[tag]))
    stack = [parent]
    ns['renpy'].game.contexts = stack
    ns['renpy'].game.context = lambda: stack[-1]
    frame = lambda: dict(_screen(_field()), modal=False)
    assert ns['_vnf_refresh_screen_inputs']([frame()])
    parent_id = request.request_id
    stack.append(child)
    assert not ns['_vnf_refresh_screen_inputs']([frame()])
    assert request.request_id is None and len(requests) == 1
    assert events[-1]['request_id'] == parent_id and events[-1]['success'] is False
    stack.pop()
    assert ns['_vnf_refresh_screen_inputs']([frame()])
    assert request.request_id != parent_id


def test_owned_child_form_does_not_inherit_the_parent_input_delivery():
    ns, request, requests, events, owners = _field_environment()
    ns['renpy'].exports.current_interact_type = lambda: 'misc'
    parent_owner = owners['form']
    parent = NS(scene_lists=NS(get_displayable_by_tag=lambda layer, tag: parent_owner))
    child = NS()
    stack = [parent]
    ns['renpy'].game.contexts = stack
    ns['renpy'].game.context = lambda: stack[-1]
    frame = lambda: dict(_screen(_field()), modal=False)
    ns['_vnf_refresh_screen_inputs']([frame()])
    old = request.request_id
    request.input_delivery.update(accepted=True, input_nonce='parent', text='Parent text')
    stack.append(child)
    owners['form'] = object()
    # Distinct declared screens; no transform wrappers in this field fixture.
    ns['_vnf_native_screen_displayable'] = lambda root: root
    assert ns['_vnf_refresh_screen_inputs']([frame()])
    assert request.request_id != old and len(requests) == 2
    assert not request.input_delivery.get('accepted')
    assert events[-1]['input_nonce'] == 'parent'


def test_synthetic_delivery_cannot_find_a_parent_widget_before_next_scrape():
    ns, _, _, _, owners = _field_environment()
    context = ns['renpy'].game.context()
    widget = _field()
    owners['form'].child = widget
    ns['_vnf_refresh_screen_inputs']([_screen(widget)])
    from test_legacy_transport_workers import add_production
    add_production(ns, '_vnf_find_input_widget')
    assert ns['_vnf_find_input_widget']() is widget
    ns['renpy'].game.context = lambda: object()
    assert ns['_vnf_find_input_widget']() is None
    ns['renpy'].game.context = lambda: context
    assert ns['_vnf_find_input_widget']() is widget


@pytest.mark.parametrize('external', [False, True])
@pytest.mark.parametrize('entry', ['_vnf_execute_observation', '_vnf_finish_observation'])
def test_accepted_form_never_submits_to_child_before_the_next_draw(external, entry):
    from test_legacy_input_event import fixture
    from test_legacy_transport_workers import add_production
    ns, request, widget, events, calls, destination, _ = fixture(changed=True)
    parent, child = object(), object()
    current = [parent]
    ns['renpy'].game.context = lambda: current[0]
    ns['renpy'].game.contexts = current
    ns['_vnf_screen_input_context'][0] = parent
    ns['_vnf_screen_input_widget'][0] = widget
    ns['_vnf_is_renpy6'] = False
    ns['vnf_player'].typing_speed = 100
    ns['vnf_player'].post_typing_delay = 0
    request.obs_target = 'Alexandra'
    request.obs_start, request.obs_deadline = .1, .5
    request.external_mode = external
    add_production(ns, '_vnf_find_input_widget', '_vnf_execute_observation',
                   '_vnf_scrape_visible_screens', '_vnf_visible_scrape_interact_callback')
    ns.update(_vnf_focus_snapshot_is_current=lambda: False,
              _vnf_observe_rollback_resume=lambda: None, _vnf_resume_parent_menu=lambda: None)
    ns['vnf_player'].debug = False
    current[0] = child
    ns['_vnf_visible_scrape_interact_callback']()
    assert request.request_id == 'name'  # The old view survives until a draw.
    ns[entry]()
    assert not calls and not events and not destination
    assert request.obs_target == 'Alexandra' and request.obs_start == .1
    assert not request.input_delivery.get('submitted')
    current[0] = parent
    ns[entry]()
    assert destination == {'name': 'Alex'} and not calls
    assert len(events) == 1 and events[0]['success'] is True
    assert events[0]['screen_open'] is True


@pytest.mark.parametrize('external', [False, True])
def test_timed_form_cannot_submit_into_following_say_in_the_same_context(external):
    from test_legacy_input_event import fixture
    from test_legacy_transport_workers import add_production
    ns, request, widget, events, calls, destination, _ = fixture(changed=True)
    ns['_vnf_screen_input_widget'][0] = widget
    kind = ['pause']
    ns['renpy'].exports.current_interact_type = lambda: kind[0]
    ns['renpy'].config = NS(skipping=None, screen_width=800, screen_height=600)
    ns['_vnf_is_renpy6'] = False
    ns['vnf_player'].typing_speed, ns['vnf_player'].post_typing_delay = 100, 0
    ns['vnf_player'].debug = False
    request.obs_target, request.obs_start, request.obs_deadline = 'Alexandra', .1, .5
    request.external_mode = external
    widget.value = NS(enter=lambda: 'confirmed-parent-form')
    add_production(ns, '_vnf_find_input_widget', '_vnf_execute_observation',
        '_vnf_scrape_visible_screens', '_vnf_visible_scrape_interact_callback',
        '_vnf_wrap_display_say')
    ns.update(_vnf_focus_snapshot_is_current=lambda: False,
        _vnf_observe_rollback_resume=lambda: None, _vnf_resume_parent_menu=lambda: None,
        _VNFPublicCallable=lambda fn, *args: fn)
    assert ns['_vnf_input_observation_current']()
    def native_say(who, what):
        kind[0] = 'say'  # The game's timer returned, without changing Context.
        ns['_vnf_visible_scrape_interact_callback']()
        assert request.request_id == 'name'  # No new render/scrape yet.
        ns['_vnf_execute_observation']()
        ns['_vnf_finish_observation']()  # Revalidate at the final writer too.
        return 'native dialogue untouched'
    assert ns['_vnf_wrap_display_say'](native_say)(None, 'Following dialogue') == 'native dialogue untouched'
    assert not calls and not events and not destination
    assert not request.input_delivery.get('submitted')


@pytest.mark.parametrize('replacement', ['hidden', 'replaced'])
@pytest.mark.parametrize('modal', [False, True])
def test_form_owner_must_still_be_the_live_screen_before_submit(replacement, modal):
    from test_legacy_input_event import fixture, NativeScreen
    ns, request, _, events, calls, destination, _ = fixture(changed=True)
    ns['_vnf_screen_input_owner'][0].modal = modal
    assert ns['_vnf_input_observation_current']()
    live = None if replacement == 'hidden' else NativeScreen(modal=modal)
    ns['renpy'].exports.get_screen = lambda tag, layer=None: live
    request.obs_target = 'Alexandra'
    ns['_vnf_finish_observation']()
    assert not calls and not events and not destination
    assert not request.input_delivery.get('submitted')


@pytest.mark.parametrize('modal,called,kind,valid', [
    (False, False, 'say', False), (False, False, 'menu', False),
    (True, False, 'say', True), (False, True, 'screen', True),
    (False, True, 'say', False), (False, False, 'pause', True)])
def test_delivery_uses_the_same_modal_called_and_shown_form_policy(modal, called, kind, valid):
    from test_legacy_input_event import fixture
    ns, _, _, _, _, _, _ = fixture(changed=True)
    ns['_vnf_screen_input_owner'][0].modal = modal
    ns['renpy'].exports.current_interact_type = lambda: kind
    if called:
        ns['_vnf_runtime'].called_screen_owner = (ns['renpy'].game.context(),
            dict(screen='name_input', layer=None))
    assert ns['_vnf_input_observation_current']() is valid


def test_missing_synthetic_widget_refuses_instead_of_returning_raw_text():
    from test_legacy_input_event import fixture
    ns, request, _, events, calls, destination, _ = fixture(changed=True)
    request.obs_target = 'Alexandra'
    ns['_vnf_find_input_widget'] = lambda: None
    ns['_vnf_finish_observation']()
    assert not calls and not destination
    assert len(events) == 1 and events[0]['success'] is False
    assert 'no longer available' in events[0]['reason']
    assert request.input_delivery['submitted'] is False


@needs_tool('run_shown_input_native.py')
def test_native_runner_distinguishes_public_input_choice_and_idle_states(monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from run_shown_input_native import has_input_request
    assert has_input_request({'status': 'blocked_on_input', 'pending': {
        'type': 'input', 'prompt': 'Owned form'}})
    assert not has_input_request({'status': 'blocked_on_choice', 'pending': {
        'type': 'choice', 'choices': [{'label': 'Continue'}]}})
    assert not has_input_request({'status': 'running', 'pending': None})


@pytest.mark.parametrize('source', ['shim_limit', 'external_instant', 'fast_forward', 'script', 'music'])
@pytest.mark.parametrize('form', [False, True, 'observer_error'])
def test_only_shim_pacing_waits_for_a_shown_form(source, form):
    widget, context = object(), object()
    native, timeouts = [], []
    record = dict(context=context, source=source)
    if source in ('shim_limit', 'external_instant', 'fast_forward'):
        record['paced_behavior'] = widget
    def observe():
        if form == 'observer_error':
            raise RuntimeError('discovery unavailable')
        return form
    ns = load_shim_functions('_vnf_wrap_paced_pause_event', namespace={
        'vnf_player': NS(enabled=True), '_vnf_pause_has_decision': observe,
        '_vnf_runtime': NS(pause_scopes=[record]), '_vnf_log': lambda text: None,
        'renpy': NS(game=NS(context=lambda: context, interface=NS(timeout=timeouts.append)))})
    def original(*args):
        native.append(args)
        return 'native result'
    wrapped = ns['_vnf_wrap_paced_pause_event'](original)
    held = source in ('shim_limit', 'external_instant', 'fast_forward') and form is not False
    assert wrapped(widget, 'event', 0, 0, 6) == (None if held else 'native result')
    assert bool(native) is not held
    assert timeouts == ([.05] if held else [])
    ns['vnf_player'].enabled = False
    assert wrapped(widget, 'event', 0, 0, 6) == 'native result'


def test_native_pause_event_exceptions_are_not_observer_errors():
    ns = load_shim_functions('_vnf_wrap_paced_pause_event', namespace={'vnf_player': NS(enabled=False)})
    def native(*args):
        raise ValueError('game timer failure')
    with pytest.raises(ValueError, match='game timer failure'):
        ns['_vnf_wrap_paced_pause_event'](native)(object(), 'event', 0, 0, 1)


@pytest.mark.parametrize('failure', ['widget_gone', 'typing_refused', 'helper_error'])
def test_a_failed_delivery_to_a_waiting_native_input_offers_a_fresh_attempt(failure):
    """The failure was reported, the bridge
    cleared the request, and nothing offered it again while renpy.input still
    waited for text."""
    from test_legacy_input_event import fixture
    ns, request, _, events, calls, destination, _ = fixture(changed=True, synthetic=False)
    scope = request.poll_scope
    cancelled = []
    ns['_vnf_client'].cancel_request_retry = cancelled.append
    extra = load_shim_functions('_vnf_reoffer_native_input', namespace=dict(ns))
    ns['_vnf_reoffer_native_input'] = extra['_vnf_reoffer_native_input']
    if failure == 'widget_gone':
        ns['_vnf_find_input_widget'] = lambda: None
    elif failure == 'typing_refused':
        ns['_vnf_show_input_text'] = lambda text: False
    else:
        def broken():
            raise ValueError('lookup failed')
        ns['_vnf_find_input_widget'] = broken
    request.obs_target = 'Alexandra'
    ns['_vnf_finish_observation']()
    assert not calls and not destination
    assert len(events) == 1 and events[0]['success'] is False
    assert cancelled == ['name']
    assert scope.request_id is None and scope.input_prompt_attempted is False
    assert 'accepted' not in scope.input_delivery
