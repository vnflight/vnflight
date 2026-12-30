"""Slider release semantics against the archived, verbatim SDK Adjustments.

These are mechanism tests, not native render or public command acceptance.  The
native owned-game checks cover real screen scope and post-rebuild observation.
"""
import json
from pathlib import Path
from types import SimpleNamespace as NS
import types

import pytest

from test_shim_static import load_shim_functions


SDK = json.loads((Path(__file__).parent / 'fixtures/engine_nvl_adjustments.json').read_text())


def release_environment(version, *, value=10, limit=100, result=None, fail=None,
                        step=10, force_step=False):
    events = []
    engine = dict(renpy=NS(object=NS(Object=object),
        display=NS(render=NS(redraw=lambda *a: None, invalidate=lambda *a: None)),
        exports=NS(restart_interaction=lambda: None)), adj_registered={})
    exec(compile(SDK[version]['Adjustment'], SDK[version]['path'], 'exec'), engine)
    def changed(position):
        events.append(('changed', position))
        if fail:
            raise fail
        return result
    options = dict(range=limit, value=value, changed=changed, step=step)
    if version != '6.99.12':
        options['force_step'] = force_step
    adjustment = engine['Adjustment'](**options)
    def released():
        events.append(('released', adjustment.value))
        return 'released-result'
    bar = NS(adjustment=adjustment)
    if version != '6.99.12':
        bar.released = released
    ns = load_shim_functions('_vnf_slider_release', '_vnf_slider_number', namespace={
        'renpy': NS(display=NS(behavior=NS(run=lambda action: action() if action else None))),
        '_vnf_is_legacy': version == '6.99.12',
        '_vnf_slider_has_released': lambda widget: version != '6.99.12',
    })
    return ns, bar, events


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('requested,expected', [
    (-20, 0), (60, 60), (120, 100), (-1e300, 0), (1e300, 100), (1e308, 100)])
def test_native_release_clamps_and_runs_callbacks_in_order(version, requested, expected):
    ns, bar, events = release_environment(version)
    metadata = {}
    result = ns['_vnf_slider_release'](bar, object(), requested, metadata)
    assert events == [('changed', expected)] + ([] if version == '6.99.12' else [('released', expected)])
    assert bar.adjustment.value == expected
    assert metadata['applied_value'] == expected
    assert result == (None if version == '6.99.12' else 'released-result')


@pytest.mark.parametrize('version', SDK)
def test_unchanged_release_still_calls_native_release_hook(version):
    ns, bar, events = release_environment(version)
    ns['_vnf_slider_release'](bar, object(), 10, {})
    assert events == ([] if version == '6.99.12' else [('released', 10)])


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('result', [0, False, 'finish'])
def test_non_none_changed_return_short_circuits_release(version, result):
    ns, bar, events = release_environment(version, result=result)
    observed = ns['_vnf_slider_release'](bar, object(), 60, {})
    assert observed is result
    assert events == [('changed', 60)]


@pytest.mark.parametrize('version', SDK)
def test_changed_exception_is_not_swallowed_or_followed_by_release(version):
    class EngineControl(Exception):
        pass
    failure = EngineControl('leave interaction')
    ns, bar, events = release_environment(version, fail=failure)
    with pytest.raises(EngineControl) as caught:
        ns['_vnf_slider_release'](bar, object(), 60, {})
    assert caught.value is failure
    assert events == [('changed', 60)]


@pytest.mark.parametrize('version', SDK)
def test_fractional_integer_position_refuses_before_callbacks(version):
    ns, bar, events = release_environment(version)
    with pytest.raises(ValueError):
        ns['_vnf_slider_release'](bar, object(), 60.75, {})
    assert bar.adjustment.value == 10
    assert events == []


@pytest.mark.parametrize('version', SDK)
def test_float_range_keeps_fractional_position(version):
    ns, bar, events = release_environment(version, value=.1, limit=1.0, step=.1)
    ns['_vnf_slider_release'](bar, object(), .625, {})
    assert bar.adjustment.value == .625
    assert events[0] == ('changed', .625)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('requested', [-1, 0, 5, 10, 11])
def test_float_range_keeps_float_type_for_whole_positions_and_clamping(version, requested):
    ns, bar, events = release_environment(version, value=.1, limit=10.0, step=.1)
    metadata = {}
    ns['_vnf_slider_release'](bar, object(), requested, metadata)
    assert bar.adjustment.value == min(max(requested, 0), 10)
    assert type(bar.adjustment.value) is float
    assert type(metadata['applied_value']) is float
    assert type(events[0][1]) is float  # The game's changed() sees native float semantics.


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('force_step', [True, 'release'])
def test_release_delegates_step_rounding_to_engine(version, force_step):
    ns, bar, events = release_environment(version, force_step=force_step)
    ns['_vnf_slider_release'](bar, object(), 65, {})
    # SDK7 imports its compatibility round; both native engines use ties-to-even.
    assert bar.adjustment.value == 60
    assert events == [('changed', 60), ('released', 60)]


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('step', [25, 65])
def test_a_forced_step_past_the_end_reports_the_position_the_engine_keeps(version, step):
    # Range 100, step 65 rounds 99 to 130; the Adjustment keeps 100.
    ns, bar, events = release_environment(version, value=10, step=step, force_step=True)
    metadata = {}
    ns['_vnf_slider_release'](bar, object(), 99, metadata)
    assert bar.adjustment.value == 100
    assert metadata['applied_value'] == 100
    assert events == [('changed', 100), ('released', 100)]


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_same_requested_position_can_still_round_on_release(version):
    ns, bar, events = release_environment(version, value=65, force_step='release')
    ns['_vnf_slider_release'](bar, object(), 65, {})
    assert events == [('changed', 60), ('released', 60)]


@pytest.mark.parametrize('value,accepted', [(0, True), (1.5, True), (-2, True),
    (True, False), (False, False), ('60', False), (None, False),
    (float('nan'), False), (float('inf'), False), (-float('inf'), False), (10 ** 500, False)])
def test_numeric_validation_accepts_only_finite_exact_numbers(value, accepted):
    ns = load_shim_functions('_vnf_slider_number')
    assert ns['_vnf_slider_number'](value) is accepted


def test_numeric_validation_never_runs_custom_conversion_or_comparison():
    class Hostile(float):
        def __float__(self): raise AssertionError('conversion ran')
        def __lt__(self, other): raise AssertionError('comparison ran')
        def __gt__(self, other): raise AssertionError('comparison ran')
    ns = load_shim_functions('_vnf_slider_number')
    assert ns['_vnf_slider_number'](Hostile(60)) is False


def facts_environment():
    """Explicit data fixtures for admission; native mechanisms are tested above."""
    class FieldValue:
        def __init__(self, destination, name):
            self.object, self.field = destination, name
            self.range, self.offset, self.step = 100, 0, 10
            self.max_is_zero, self.force_step, self.action = False, False, None
        def changed(self, value):
            raise AssertionError('facts called changed')
        def get_adjustment(self):
            raise AssertionError('facts called provider')
    class ScreenVariableValue(FieldValue):
        def __init__(self, name):
            super().__init__(None, None)
            self.variable = name
    class Adjustment:
        def __init__(self, provider):
            self.range, self.value, self.step = provider.range, 10, provider.step
            self.force_step = provider.force_step
            self.adjustable, self.raw_changed = True, None
            self.changed = provider.changed
        def change(self, value):
            raise AssertionError('facts called change')
        def round_value(self, value, release):
            raise AssertionError('facts called round')
    class Bar:
        def __init__(self, provider):
            self.value, self.adjustment = provider, Adjustment(provider)
            self.focusable, self.hidden, self.released = True, False, None
    store = types.ModuleType('owned_test_store')
    store.amount, store.other = 10, 20
    owner = NS(scope={'amount': 10, 'other': 20})
    ns = load_shim_functions('_vnf_capture_slider_methods', '_vnf_slider_number',
        '_vnf_slider_methods_native', '_vnf_slider_facts', '_vnf_slider_same', '_vnf_slider_live',
        '_vnf_slider_has_released',
        '_vnf_key_function', namespace={
            'renpy': NS(store=store), '_vnf_types': types,
            '_vnf_binding_instance_dict': lambda value: vars(value),
            '_vnf_capture_action_binding': lambda action: action,
            '_vnf_assess_action_binding': lambda evidence, action: 'matched' if evidence is action else 'changed',
        })
    classes = (FieldValue, ScreenVariableValue, Adjustment, Bar)
    ns['_vnf_runtime'].input_discovery_types = {id(cls): (cls, cls.__name__) for cls in classes}
    ns['_vnf_input_type'] = lambda value: next((name for cls, name in
        ns['_vnf_runtime'].input_discovery_types.values() if type(value) is cls), None)
    ns['_vnf_runtime'].slider_methods = ns['_vnf_capture_slider_methods']()
    return ns, Bar, FieldValue, ScreenVariableValue, store, owner


@pytest.mark.parametrize('screen', [False, True])
def test_rebuilt_provider_preserves_destination_without_pinning_current_value(screen):
    ns, Bar, FieldValue, ScreenValue, store, owner = facts_environment()
    provider = lambda: ScreenValue('amount') if screen else FieldValue(store, 'amount')
    first, error = ns['_vnf_slider_facts'](Bar(provider()), owner)
    assert error is None
    second_bar = Bar(provider())
    second_bar.adjustment.value = 30
    second, error = ns['_vnf_slider_facts'](second_bar, owner)
    assert error is None
    assert ns['_vnf_slider_same'](first, second)
    changed = ScreenValue('other') if screen else FieldValue(store, 'other')
    third, error = ns['_vnf_slider_facts'](Bar(changed), owner)
    assert error is None
    assert not ns['_vnf_slider_same'](first, third)


@pytest.mark.parametrize('name', ['_private', 'persistent.amount', 'amount.missing', '', 'missing'])
def test_nonpublic_or_dotted_or_missing_fields_are_not_write_authority(name):
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    facts, reason = ns['_vnf_slider_facts'](Bar(FieldValue(store, name)), owner)
    assert facts is None and reason


def test_arbitrary_object_with_numeric_field_is_not_store_authority():
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    facts, reason = ns['_vnf_slider_facts'](Bar(FieldValue(NS(amount=10), 'amount')), owner)
    assert facts is None and reason == 'protected_or_unknown_destination'


@pytest.mark.parametrize('mutation', ['disabled', 'hidden', 'unfocusable', 'callback_receiver',
    'raw_callback', 'provider_method', 'zero_range', 'step_mismatch'])
def test_ineligible_live_storage_refuses_without_running_callbacks(mutation):
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    bar = Bar(FieldValue(store, 'amount'))
    if mutation == 'disabled': bar.adjustment.adjustable = False
    if mutation == 'hidden': bar.hidden = True
    if mutation == 'unfocusable': bar.focusable = False
    if mutation == 'callback_receiver': bar.adjustment.changed = FieldValue(store, 'amount').changed
    if mutation == 'raw_callback': bar.adjustment.raw_changed = lambda *args: pytest.fail('raw callback ran')
    if mutation == 'provider_method': bar.value.changed = lambda *args: pytest.fail('provider callback ran')
    if mutation == 'zero_range': bar.adjustment.range = 0
    if mutation == 'step_mismatch': bar.adjustment.step = 9
    facts, reason = ns['_vnf_slider_facts'](bar, owner)
    assert facts is None and reason


def test_release_rounding_mode_is_a_supported_native_configuration():
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    provider = FieldValue(store, 'amount')
    provider.force_step = 'release'
    facts, reason = ns['_vnf_slider_facts'](Bar(provider), owner)
    assert reason is None and facts is not None


@pytest.mark.parametrize('mutation', ['rounding_mismatch', 'zero_rounding_step'])
def test_changed_live_rounding_configuration_cannot_acquire_authority(mutation):
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    provider = FieldValue(store, 'amount')
    if mutation == 'zero_rounding_step':
        provider.force_step, provider.step = True, 0
    bar = Bar(provider)
    if mutation == 'rounding_mismatch': bar.adjustment.force_step = True
    facts, reason = ns['_vnf_slider_facts'](bar, owner)
    assert facts is None and reason


@pytest.mark.parametrize('on_class', [False, True])
def test_method_absence_is_part_of_native_contract(on_class):
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    bar = Bar(FieldValue(store, 'amount'))
    # Use the actual archived SDK6 class, not a guess about its methods.
    _, native_bar, _ = release_environment('6.99.12')
    bar.adjustment = native_bar.adjustment
    bar.adjustment.changed = bar.value.changed
    cls = type(bar.adjustment)
    ns['_vnf_runtime'].input_discovery_types[id(cls)] = (cls, 'Adjustment')
    ns['_vnf_runtime'].slider_methods = ns['_vnf_capture_slider_methods']()
    assert not hasattr(bar.adjustment, 'round_value')
    target = type(bar.adjustment) if on_class else bar.adjustment
    target.round_value = lambda *args: 0
    facts, reason = ns['_vnf_slider_facts'](bar, owner)
    assert facts is None and reason == 'unsupported_value_provider'


def test_added_release_callback_is_not_native_on_legacy_bar():
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    bar = Bar(FieldValue(store, 'amount'))
    bar.released = object()
    ns['_vnf_key_action_supported'] = lambda action: True
    facts, reason = ns['_vnf_slider_facts'](bar, owner)
    assert facts is None and reason == 'unsupported_slider_callback'


@pytest.mark.parametrize('mutation,reason', [
    ('unchanged', None), ('rebuilt', None), ('retarget', 'binding_changed'),
    ('context', 'slider_scope_changed'), ('timeline', 'slider_scope_changed'),
    ('owner', 'slider_scope_changed'), ('covered', 'control_unavailable'),
    ('covered_at_point', 'control_unavailable'),
    ('old_frame', 'slider_frame_unavailable'), ('clipped', None),
    ('player_drag', 'pointer_in_use'),
])
def test_execution_revalidates_scope_binding_render_and_player_grab(mutation, reason):
    ns, Bar, FieldValue, _, store, owner = facts_environment()
    target = Bar(FieldValue(store, 'amount'))
    facts, error = ns['_vnf_slider_facts'](target, owner)
    assert error is None
    root, context = NS(children=[target]), object()
    ns['_vnf_runtime'].timeline_serial = 7
    ns['renpy'].game = NS(context=lambda: context)
    focus = NS(focus_list=[NS(widget=target)], get_grab=lambda: None)
    ns['renpy'].display = NS(focus=focus)
    ns['renpy'].config = NS(screen_width=800, screen_height=600)
    ns['_vnf_screen_input_snapshot'] = lambda: ([('screens', 'probe', root, owner, True, False)], {id(root)})
    ns['_vnf_locator_reachable'] = lambda *args: True
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['_vnf_displayable_children'] = lambda widget: getattr(widget, 'children', [])
    locator = [None] * 15
    locator[1], locator[2] = root, (0,)
    locator[14] = ('slider', owner, context, 7, facts)
    if mutation == 'rebuilt':
        target = Bar(FieldValue(store, 'amount'))
        root.children[0] = target
        focus.focus_list = [NS(widget=target)]
    if mutation == 'retarget':
        target.value.field = 'other'
    if mutation == 'context': ns['renpy'].game.context = lambda: object()
    if mutation == 'timeline': ns['_vnf_runtime'].timeline_serial += 1
    if mutation == 'owner':
        ns['_vnf_screen_input_snapshot'] = lambda: ([('screens', 'probe', root, object(), True, False)], {id(root)})
    if mutation == 'covered': ns['_vnf_locator_reachable'] = lambda *args: False
    from native_focus_model import Render, install_layout
    native_target = Render(target, focus=True, rect=(0, 100 if mutation == 'clipped' else 0, 100, 40))
    children = [Render(children=[native_target], clip=(0, 0, 100, 50))]
    if mutation == 'covered_at_point':
        children.append(Render(modal='window', rect=(0, 0, 100, 50)))
    install_layout(ns, Render(root, children=children))
    if mutation == 'old_frame': ns['_vnf_focus_snapshot_is_current'] = lambda: False
    if mutation == 'player_drag': focus.get_grab = lambda: target
    widget, current_owner, refused = ns['_vnf_slider_live'](locator)
    assert refused == reason
    if reason is None:
        assert widget is target and current_owner is owner
    else:
        assert widget is None and current_owner is None
