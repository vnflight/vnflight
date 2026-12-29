"""Routing algebra and public projection; real SDK acceptance lives in diagnostics."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight.format import build_state_data, format_state_text, presented_controls
from vnflight.shim_schema import shim_payload_error


class MultiBox:
    def __init__(self, *children, reverse=False, layer=False):
        self.children = list(children)
        self.offsets = [(0, 0)] * len(children)
        self.start_times = [None] * len(children)
        self.first = False
        self.layer_name = None
        self.layers = {'screens': self} if layer else None
        self.style = NS(order_reverse=reverse)
    def event(self, *args):
        raise AssertionError('prediction called event')


class ScreenDisplayable:
    def __init__(self, child, modal=False, sensitive=True):
        self.child, self.modal = child, modal
        self.screen = NS(sensitive=sensitive)
        self.phase = 1
    def event(self, *args):
        raise AssertionError('prediction called screen')


class Keymap:
    def __init__(self, capture=True):
        self.keymap = {'i': object()}
        self.capture = capture
    def event(self, *args):
        raise AssertionError('prediction dispatched')


class Timer:
    def __init__(self, next_event, started=True):
        class TimerState:
            pass
        self.state = TimerState()
        self.state.next_event, self.state.started = next_event, started
    def event(self, *args):
        raise AssertionError('prediction ran timer')


class Text:
    def __init__(self, callback=None, embedded=()):
        self.slow_done, self.displayable_offsets = callback, embedded
    def event(self, *args):
        raise AssertionError('prediction ran text')


def environment():
    renpy = NS(display=NS(screen=NS(OLD=4, HIDE=3), interface=NS(event_time=100),
                          focus=NS(get_focused=lambda: None)))
    ns = load_shim_functions('_vnf_key_route_facts', '_vnf_key_route_result',
                             namespace={'renpy': renpy})
    ns['_vnf_runtime'].key_route_types = {
        id(cls): (cls, cls.__name__, ns['_vnf_key_function'](cls.event))
        for cls in (MultiBox, ScreenDisplayable, Keymap, Timer, Text)}
    ns['_vnf_key_match'] = lambda ev, key: key == 'i'
    # Exercise the same two-stage predictor used by live key planning.
    ns['_vnf_key_route'] = lambda node, ev: ns['_vnf_key_route_result'](
        ns['_vnf_key_route_facts'](node), ev, ns['_vnf_key_match'])
    return ns


def test_native_order_and_later_opaque_consumer():
    ns = environment()
    first, last = Keymap(), Keymap()
    owner = ScreenDisplayable(MultiBox(first, last))
    route = ns['_vnf_key_route']
    assert route(owner, None) == (last, owner)
    owner.child.style.order_reverse = True
    assert route(owner, None) == (first, owner)
    owner.child = MultiBox(object(), first)
    assert route(owner, None) == (first, owner)
    owner.child = MultiBox(first, object())
    assert route(owner, None) == 'unknown'


def test_modal_cut_does_not_hide_underlay_but_insensitive_is_unknown():
    ns = environment()
    key = Keymap()
    lower = ScreenDisplayable(MultiBox(key))
    modal = ScreenDisplayable(MultiBox(), modal=True)
    layers = MultiBox(lower, modal, layer=True)
    assert ns['_vnf_key_route'](layers, None) == 'pass'
    assert ns['_vnf_key_route'](MultiBox(key, layers), None) == 'unknown'  # underlay lacks screen owner
    modal.screen.sensitive = False
    assert ns['_vnf_key_route'](layers, None) == 'unknown'
    modal.screen.sensitive = 'custom_callback()'
    assert ns['_vnf_key_route'](layers, None) == 'unknown'


@pytest.mark.parametrize('due,started,expected', [(None, True, 'key'), (11, True, 'key'),
    (10, True, 'unknown'), (9, True, 'unknown'), (11, False, 'unknown')])
def test_timer_passivity_uses_native_shown_time(due, started, expected):
    ns = environment()
    key = Keymap()
    owner = ScreenDisplayable(MultiBox(key, Timer(due, started)))
    root = MultiBox(owner, layer=True)
    root.start_times = [90]
    result = ns['_vnf_key_route'](root, None)
    assert result == ((key, owner) if expected == 'key' else expected)


@pytest.mark.parametrize('text', [Text(callback=lambda: None), Text(embedded=[object()])])
def test_text_with_callbacks_or_embedded_displayables_is_not_passive(text):
    ns = environment()
    assert ns['_vnf_key_route'](ScreenDisplayable(MultiBox(Keymap(), text)), None) == 'unknown'


def test_unknown_storage_and_method_changes_never_run_game_code():
    ns = environment()
    class Hostile(list):
        def __iter__(self): raise AssertionError('custom iteration')
        def __len__(self): raise AssertionError('custom length')
    root = MultiBox(Keymap())
    root.children = Hostile(root.children)
    assert ns['_vnf_key_route'](root, None) == 'unknown'
    key = Keymap()
    original = Keymap.event.__code__
    try:
        Keymap.event.__code__ = (lambda *args: None).__code__
        assert ns['_vnf_key_route'](key, None) == 'unknown'
    finally:
        Keymap.event.__code__ = original


def test_non_capture_and_malformed_render_are_not_authority():
    ns = environment()
    assert ns['_vnf_key_route'](ScreenDisplayable(MultiBox(Keymap(False))), None) == 'unknown'
    owner = ScreenDisplayable(MultiBox(Keymap()))
    owner.child.offsets = []
    assert ns['_vnf_key_route'](owner, None) == 'unknown'


def test_row_error_cannot_escape_into_ordinary_screen_scraping():
    ns = environment()
    def fail(key): raise ValueError('bad game keymap')
    ns['_vnf_key_consumer_checked'] = fail
    assert ns['_vnf_key_consumer']('i') == (None, 'unknown_key_routing')


def test_no_frame_has_no_key_authority():
    ns = environment()
    ns['_vnf_runtime'].key_event_frame = None
    assert ns['_vnf_key_consumer']('i') == (None, 'key_frame_unavailable')


def test_frame_pending_covers_restart_context_and_timeline():
    ns = environment()
    context = object()
    ns['renpy'].game = NS(context=lambda: context)
    runtime = ns['_vnf_runtime']
    runtime.timeline_serial = 2
    runtime.key_event_frame = None
    pending = ns['_vnf_key_frame_pending']
    assert pending()
    runtime.key_event_frame = (object(), context, 2)
    assert not pending()
    ns['renpy'].display.interface.restart_interaction = True
    assert pending()
    ns['renpy'].display.interface.restart_interaction = False
    runtime.timeline_serial = 3
    assert pending()
    runtime.timeline_serial = 2
    context = object()
    assert pending()


@pytest.mark.parametrize('change', ['none', 'winner', 'owner', 'binding', 'timeline', 'context'])
def test_execution_revalidates_selected_native_route_and_original_binding(change):
    ns = environment()
    context, owner, root, action, captured = [object() for _ in range(5)]
    widget = Keymap()
    widget.keymap = {'i': action}
    ns['renpy'].game = NS(context=lambda: context)
    ns['renpy'].display.behavior = NS(is_sensitive=lambda a: True)
    ns['_vnf_runtime'].timeline_serial = 1
    ns['_vnf_key_action_supported'] = lambda a: True
    ns['_vnf_displayable_children'] = lambda node: [widget] if node is root else []
    ns['_vnf_key_consumer'] = lambda key: ((widget, owner), None)
    compared = []
    def assess(before, after):
        compared.append((before, after))
        return 'changed' if change == 'binding' else 'matched'
    ns['_vnf_assess_action_binding'] = assess
    locator = ('screen', root, (0,), widget, 'Key i', None, None, (), None, False,
               'screens', 'screen', (), captured, ('key','i',owner,context,1))
    if change == 'winner': ns['_vnf_key_consumer'] = lambda key: ((Keymap(), owner), None)
    if change == 'owner': ns['_vnf_key_consumer'] = lambda key: ((widget, object()), None)
    if change == 'timeline': ns['_vnf_runtime'].timeline_serial = 2
    if change == 'context': context = object()
    reasons, owners, evidence, widgets = [], [], [], []
    result = ns['_vnf_live_key_action'](locator, reasons, owners, evidence, widgets)
    if change == 'none':
        assert result is action and owners == [owner] and widgets == [widget]
        assert compared == [(captured, action)] and evidence == ['matched'] and not reasons
    else:
        assert result is None and reasons and not owners and not widgets
        if change == 'binding': assert reasons == ['binding_changed']


@pytest.mark.parametrize('key', ['i', 'j'])
def test_each_key_of_a_multi_key_keymap_runs_its_own_action(key):
    # Every key was once bound to the first key's action,
    # so all but one key published as operable and then refused.
    ns = environment()
    context, owner, root, captured = [object() for _ in range(4)]
    actions = {'i': object(), 'j': object()}
    widget = Keymap()
    widget.keymap = dict(actions)
    ns['renpy'].game = NS(context=lambda: context)
    ns['renpy'].display.behavior = NS(is_sensitive=lambda a: True)
    ns['_vnf_runtime'].timeline_serial = 1
    ns['_vnf_key_action_supported'] = lambda a: True
    ns['_vnf_displayable_children'] = lambda node: [widget] if node is root else []
    ns['_vnf_key_consumer'] = lambda name: ((widget, owner), None)
    ns['_vnf_assess_action_binding'] = lambda before, after: 'matched'
    locator = ('screen', root, (0,), widget, 'Key ' + key, None, None, (), None, False,
               'screens', 'screen', (), captured, ('key', key, owner, context, 1))
    reasons, owners, evidence, widgets = [], [], [], []
    assert ns['_vnf_live_key_action'](locator, reasons, owners, evidence, widgets) is actions[key]
    assert not reasons


def test_sdk_action_instance_override_is_informational_without_calling_it():
    ns = environment()
    class Return:
        def __call__(self): return 'ok'
        def get_sensitive(self): return True
    ns['_vnf_runtime'].key_action_contracts = {id(Return): (Return, tuple(
        (name, ns['_vnf_key_function'](getattr(Return, name))) for name in ('__call__', 'get_sensitive')))}
    action = Return()
    assert ns['_vnf_key_action_supported'](action)
    action.get_sensitive = lambda: pytest.fail('sensitivity override called')
    assert not ns['_vnf_key_action_supported'](action)
    del action.get_sensitive
    original = Return.__call__.__code__
    try:
        Return.__call__.__code__ = (lambda self: 'changed').__code__
        assert not ns['_vnf_key_action_supported'](action)
    finally:
        Return.__call__.__code__ = original


def test_operable_key_schema_requires_proven_sensitive_key_and_hides_discovery_hint():
    row = dict(id='input:key', label='Key i', screen='probe', layer='screens', kind='key',
        routing='proven', screen_sensitive=True, availability='operable', operations=['act'])
    assert shim_payload_error(dict(input_controls=[row])) is None
    for change in (dict(kind='bar'), dict(routing='unverified'), dict(screen_sensitive=False)):
        assert shim_payload_error(dict(input_controls=[dict(row, **change)]))
    data = build_state_data({'status': 'running', 'game_state': {'input_controls': [row]}})
    rendered = format_state_text(data)
    assert not rendered.get('input_guidance')


@pytest.mark.parametrize('mapping,defaults,key,minimum_visits', [
    ({'alias': ['alias']}, {}, 'alias', 1),
    ({'alias': ['fallback']}, {'fallback': ['alias']}, 'alias', 1),
    # Every route is under the depth limit; only shared expansion work can refuse.
    ({'a%d' % i: ['a%d' % (i + 1)] * 2 for i in range(7)}, {}, 'a0', 250),
])
def test_alias_cycle_or_expansion_budget_refuses_before_compilation(mapping, defaults, key, minimum_visits):
    calls = []
    behavior = NS(compile_event=lambda *args: calls.append(args), event_cache={})
    renpy = NS(config=NS(keymap=mapping, default_keymap=defaults, key_aliases={}),
               display=NS(behavior=behavior))
    ns = load_shim_functions('_vnf_key_match', namespace={'renpy': renpy})
    ns['_vnf_runtime'].key_matchers = {}
    visits = []
    sequence = ns['_vnf_key_sequence']
    def counted(value):
        visits.append(type(value))
        return sequence(value)
    ns['_vnf_key_sequence'] = counted
    with pytest.raises(ValueError, match='Unbounded key alias'):
        ns['_vnf_key_match'](None, key)
    assert calls == []
    assert minimum_visits <= len(visits) <= 258  # Shared, not one fresh budget per branch.


def test_bounded_repeated_aliases_remain_usable():
    behavior = NS(event_cache={})
    calls = []
    def compile_event(key, keydown):
        calls.append((key, keydown))
        return 'ev.key == 105'
    behavior.compile_event = compile_event
    renpy = NS(config=NS(keymap={'inventory': ['i'] * 32}, default_keymap={}, key_aliases={}),
               display=NS(behavior=behavior))
    ns = load_shim_functions('_vnf_key_match', namespace={'renpy': renpy})
    ns['_vnf_runtime'].key_matchers = {}
    assert ns['_vnf_key_match'](NS(key=105), 'inventory') is True
    assert ns['_vnf_key_match'](NS(key=106), 'inventory') is False
    assert calls == [('inventory', True)] * 2


@pytest.mark.parametrize('method', ['__call__', 'get_sensitive', 'value_to_set', 'current_value'])
def test_action_descriptor_replacement_is_rejected_without_binding_or_calling(method):
    ns = environment()
    calls = []
    class Action:
        def __call__(self): return None
        def get_sensitive(self): return True
        def value_to_set(self): return 1
        def current_value(self): return 0
    names = ('__call__', 'get_sensitive', 'value_to_set', 'current_value')
    ns['_vnf_runtime'].key_action_contracts = {id(Action): (Action, tuple(
        (name, ns['_vnf_key_function'](getattr(Action, name))) for name in names))}
    class Descriptor:
        def __get__(self, *args):
            calls.append('descriptor')
            raise AssertionError('game descriptor executed')
        def __call__(self, *args):
            calls.append('call')
            raise AssertionError('opaque method executed')
        def __getattribute__(self, name):
            if name in ('__func__', 'im_func', '__code__', 'func_code'):
                calls.append(name)
                raise AssertionError('opaque callable introspected')
            return object.__getattribute__(self, name)
    action = Action()
    assert ns['_vnf_key_action_supported'](action)
    replacement = Descriptor()
    setattr(Action, method, replacement)
    assert not ns['_vnf_key_action_supported'](action)
    assert ns['_vnf_key_function'](replacement) == (None, None)
    assert calls == []


def test_event_descriptor_replacement_never_binds_the_descriptor(monkeypatch):
    ns = environment()
    calls = []
    class Descriptor:
        def __get__(self, *args):
            calls.append('descriptor')
            raise AssertionError('event descriptor bound')
    key = Keymap()
    monkeypatch.setattr(Keymap, 'event', Descriptor())
    assert ns['_vnf_key_route'](ScreenDisplayable(MultiBox(key)), None) == 'unknown'
    assert calls == []


@pytest.mark.parametrize('helper', ['_vnf_key_action_supported', '_vnf_key_periodic_passive'])
def test_nested_action_lists_have_one_bounded_budget(helper):
    ns = environment()
    class Action:
        def __call__(self): raise AssertionError('action executed during discovery')
        def periodic(self, *args): raise AssertionError('periodic executed during discovery')
    ns['_vnf_runtime'].key_action_contracts = {id(Action): (Action, (
        ('__call__', ns['_vnf_key_function'](Action.__call__)),))}
    ns['_vnf_runtime'].key_route_prelude = (None, None, None, None,
                                           ns['_vnf_key_function'](Action.periodic))
    ns['_vnf_runtime'].action_binding_types[(False, id(Action))] = (Action, 'Return')
    ns['_vnf_runtime'].key_periodic_types = {id(Action): Action}
    visits = []
    class_attr = ns['_vnf_key_class_attr']
    def counted(cls, name):
        if name in ('periodic', '__call__'):
            visits.append(name)
        return class_attr(cls, name)
    ns['_vnf_key_class_attr'] = counted
    action = Action()
    assert ns[helper]([[action] * 16] * 16)
    visits[:] = []
    assert not ns[helper]([[action] * 1024] * 4)
    assert 0 < len(visits) <= 2048
    recursive = [action]
    recursive.append(recursive)
    visits[:] = []
    assert not ns[helper](recursive)
    assert len(visits) <= 16


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_reused_click_executor_runs_key_action_once_without_hover_or_focus(version):
    from test_target_hover_activation import setup
    p = setup(version)
    p.queue()
    ns = p.ns
    widget = Keymap()
    widget.style = NS(activate_sound='key.ogg')
    widget.hovered = lambda: pytest.fail('key must not run hovered')
    widget.unhovered = lambda: pytest.fail('key must not run unhovered')
    ns['_vnf_runtime'].input_discovery_types = {id(Keymap): (Keymap, 'Keymap')}
    ns['_vnf_runtime'].target_hover_claim = None
    ns['_vnf_prepare_focus_actions'] = lambda *args: pytest.fail('key must not prepare focus')
    sounds = []
    ns['renpy'].exports.play = lambda name: sounds.append(name)
    def resolve(action, screen_name, locator=None, **output):
        # Isolate executor behavior; route/binding eligibility has separate tests.
        output['screen_owner'].append(p.owner)
        output['live_widget'].append(widget)
        output['binding_assessment'].append('matched')
        return action
    ns['_vnf_live_button_action'] = resolve
    ns['_vnf_execute_native_action_once']()
    ns['_vnf_execute_native_action_once']()
    assert p.effects == [('use', 'Potion')]  # Hover would have changed this to Sword.
    assert sounds == ['key.ogg']
    assert p.owner.scope['selection'] == 'Potion'
    assert ns['renpy'].current_screen() is p.poller
    assert ns['renpy'].display.focus.get_focused() is p.previous
    assert len(p.ending()) == 1
    assert p.ending()[0]['success'] is True
    assert p.ending()[0]['click_executed'] is True
    assert not p.ending()[0].get('target_hovered')
    assert ns['_vnf_runtime'].target_hover_claim is None


def binding_publication(version='7.5.2'):
    from sdk_action_bindings import install
    from test_modal_reachability import engine
    e = engine()
    ns = e.ns
    sdk = install(ns, version)
    owner = e.add('keys')
    widget = Keymap()
    owner.child = widget
    def row(value='A', number=0, key=True):
        action = sdk.Return(value)
        locator = ('keys', owner, (number,), widget, 'Key i',
                   ns['_vnf_button_action_shape'](action), None, (), None, False,
                   'screens', 'keys', (), ns['_vnf_capture_action_binding'](action),
                   ('key', 'i', owner, ns['renpy'].game.context(),
                    ns['_vnf_runtime'].timeline_serial))
        if not key:
            locator = locator[:14]
        return dict(id='keys:Key i:%d' % number, label='Key i', screen='keys', source='button',
                    actions=['KeyBinding'], _category='keys', _displayable=widget,
                    _action_obj=action, _native_locator=locator)
    def publish(*rows):
        return ns['_vnf_build_interactions'](list(rows))
    return NS(e=e, ns=ns, owner=owner, widget=widget, row=row, publish=publish)


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_withdrawn_key_retains_evidence_but_no_public_admission_authority(version):
    p = binding_publication(version)
    initial = p.publish(p.row())[0]
    revision = initial['binding_revision']
    p.publish()
    runtime = p.ns['_vnf_runtime']
    assert runtime.action_binding_rows[initial['id']][0] == revision
    assert runtime._vnf_current_interactions == []
    assert runtime._vnf_interaction_raw_refs == {}
    args = dict(id=initial['id'], nonce='withdrawn-key', expected_interaction={
        'id': initial['id'], 'binding_revision': revision})
    result = p.ns['_vnf_cmd_act']('act', args)
    assert result['success'] is False and result['reason'] == 'stale_interaction'
    assert runtime._vnf_native_action_queue is None
    assert p.e.calls == []
    restored = p.publish(p.row())[0]
    assert restored['binding_revision'] == revision


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_changed_key_binding_cannot_reuse_revision_after_withdrawal(version):
    p = binding_publication(version)
    initial = p.publish(p.row('A'))[0]
    p.publish()
    restored = p.publish(p.row('B'))[0]
    assert restored['id'] == initial['id']
    assert restored['binding_revision'] != initial['binding_revision']
    result = p.ns['_vnf_cmd_act']('act', dict(id=initial['id'], nonce='changed-key',
        expected_interaction={'id': initial['id'], 'binding_revision': initial['binding_revision']}))
    assert result['success'] is False and result['reason'] == 'stale_interaction'
    assert p.ns['_vnf_runtime']._vnf_native_action_queue is None


@pytest.mark.parametrize('loss', ['owner', 'replacement', 'layer', 'context', 'timeline'])
def test_missing_key_evidence_is_dropped_when_original_native_ownership_ends(loss):
    p = binding_publication()
    initial = p.publish(p.row())[0]
    if loss == 'owner':
        p.e.layers['screens'].clear()
    elif loss == 'replacement':
        p.e.layers['screens'].clear()
        p.e.add('keys')  # Matching screen name is not the original native owner.
    elif loss == 'layer':
        p.e.layers['overlay'][:] = p.e.layers['screens']
        p.e.layers['screens'].clear()
    elif loss == 'context':
        p.ns['renpy'].game.context = lambda: object()
    else:
        p.ns['_vnf_runtime'].timeline_serial += 1
    p.publish()
    assert initial['id'] not in p.ns['_vnf_runtime'].action_binding_rows
    assert p.ns['_vnf_runtime']._vnf_current_interactions == []


def test_withdrawn_key_evidence_is_bounded_and_does_not_retain_ordinary_buttons():
    p = binding_publication()
    rows = [p.row(number=index) for index in range(70)]
    rows.append(p.row(number=100, key=False))
    p.publish(*rows)
    p.publish()
    retained = p.ns['_vnf_runtime'].action_binding_rows
    assert len(retained) == 64
    assert 'keys:Key i:100' not in retained
    assert p.ns['_vnf_runtime']._vnf_interaction_raw_refs == {}


def test_a_key_action_is_matched_by_its_published_label():
    # An input-control transform may rename a key row; act must match that
    # published label, not the scraper's "Key <name>".
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding='utf-8')
    assert 'label = _vnf_text(row.get("label") or u"").strip() or u"Key " + row["key"]' in source


def test_native_key_route_reaches_deep_layout_but_keeps_its_work_budget():
    ns = environment()
    key = Keymap()
    branch = key
    for _ in range(72):
        branch = MultiBox(branch)
    owner = ScreenDisplayable(branch)
    assert ns["_vnf_key_route"](owner, None) == (key, owner)
    bounded = ns["_vnf_key_route_facts"](owner, budget=[2])
    assert ns["_vnf_key_route_result"](bounded, None, ns["_vnf_key_match"]) == "unknown"
