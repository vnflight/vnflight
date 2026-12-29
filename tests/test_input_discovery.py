"""Read-only input observations must not become commands or story boundaries."""
from types import SimpleNamespace as NS

import pytest

from test_visible_action_scrape import shim, scrape, Container, Text, ShowIf, Button, Return
from vnflight.action_surface import action_screen_signature, enabled_button_content_signature
from vnflight.format import build_state_data, format_state_text, format_wait_text, presented_controls
from vnflight.handlers import _merge_decision_data, _rendered_has_story_text, render_tool_result_text
from vnflight.shim_schema import shim_payload_error


class Bar:
    def __init__(self, value=None):
        self.value = value
        self.adjustment = Adjustment()


class Adjustment:
    def __init__(self):
        self._value, self._range, self._step = 10, 100, 1
    def change(self, value):
        raise AssertionError("discovery called change")


class Keymap:
    def __init__(self):
        self.keymap = {"i": lambda: pytest.fail("key action called")}


class Drag:
    def __init__(self, name="Gem"):
        self.drag_name, self.draggable, self.droppable = name, True, False


class FieldValue:
    def __init__(self, owner):
        self.object, self.field = owner, "text_cps"
    def get_adjustment(self):
        raise AssertionError("discovery called provider")


def environment():
    ns = shim()
    # This fixture models metadata-only fake widgets, not an audited drag SDK.
    ns['_vnf_drag_initialize'] = lambda: False
    ns['_vnf_drag_facts'] = lambda widget, owner: (None, 'drag_engine_version_unproven')
    ns['_vnf_runtime'].input_discovery_types = {
        id(cls): (cls, cls.__name__) for cls in (Bar, Adjustment, Keymap, Drag, FieldValue)}
    ns['renpy'].store._preferences = object()
    ns['renpy'].store.persistent = object()
    return ns


def publish(ns, tree):
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    ns['_vnf_walk_screen'](tree, data)
    snapshot = ([('screens', 'probe', tree, None, True, False)], {id(tree)})
    rows = ns['_vnf_publish_input_controls'](data, tree, snapshot)
    return data, rows


def test_discovery_does_not_execute_providers_or_number_new_controls():
    ns = environment()
    bar = Bar(FieldValue(ns['renpy'].store._preferences))
    tree = Container(Text('Text speed'), bar, Keymap(), Drag(), Button('Done', Return('done')))
    data, rows = publish(ns, tree)
    assert [r['kind'] for r in rows] == ['bar', 'key', 'drag']
    assert rows[0]['destination'] == 'preference'
    assert rows[0]['value'] == 10 and rows[0]['range'] == 100
    assert all(r['operations'] == [] and 'index' not in r for r in rows)
    assert rows[2]['read_only_reason'] == 'drag_engine_version_unproven'
    assert [r['label'] for r in data['buttons']] == ['Done']
    assert shim_payload_error({'input_controls': rows}) is None
    ids = [r['id'] for r in rows]
    bar.adjustment._value = 60
    assert [r['id'] for r in publish(ns, tree)[1]] == ids
    assert publish(ns, tree)[1][0]['value'] == 60


def test_each_published_key_is_assessed_with_its_own_action():
    # Every key of a multi-key Keymap was assessed
    # with the first key's action.
    ns = environment()
    widget = Keymap()
    actions = {"i": object(), "j": object()}
    widget.keymap = dict(actions)
    tree = Container(widget)
    assessed = []
    ns['_vnf_key_consumer'] = lambda key, scan=None: ((widget, None), None)
    ns['_vnf_key_action_supported'] = lambda action: assessed.append(action) or False
    _, rows = publish(ns, tree)
    assert [r['key'] for r in rows] == ['i', 'j']
    assert all(r['routing'] == 'proven' for r in rows)
    assert assessed == [actions['i'], actions['j']]


def test_hidden_and_covered_inputs_not_published():
    ns = environment()
    tree = Container(ShowIf(False, Keymap(), Bar()), Drag())
    data, rows = publish(ns, tree)
    assert [r['kind'] for r in rows] == ['drag']
    modal = Container()
    snapshot = ([('screens', 'probe', tree, None, True, False),
                 ('screens', 'modal', modal, None, False, True)], {id(modal)})
    assert ns['_vnf_publish_input_controls'](data, tree, snapshot) == []


def test_unknown_provider_and_custom_conversions_are_not_called():
    ns = environment()
    class Meta(type):
        def __eq__(self, other):
            raise AssertionError('metaclass equality')
    class Opaque(metaclass=Meta):
        def __getattribute__(self, key):
            raise AssertionError('provider property')
        def __str__(self):
            raise AssertionError('conversion')
    bar = Bar(Opaque())
    bar.adjustment._value = Opaque()
    _, rows = publish(ns, Container(bar))
    assert rows[0]['destination'] == 'unknown'
    assert 'value' not in rows[0]


def test_insensitive_owner_is_an_observed_fact_not_key_routing_proof():
    ns = environment()
    tree = Container(Keymap())
    data, _ = publish(ns, tree)
    rows = ns['_vnf_publish_input_controls'](data, tree,
        ([('screens', 'probe', tree, None, False, False)], {id(tree)}))
    assert rows[0]['screen_sensitive'] is False
    assert rows[0]['routing'] == 'unverified'
    assert rows[0]['read_only_reason'] == 'key_frame_unavailable'


def test_subclasses_do_not_inherit_trusted_storage_and_duplicate_names_have_distinct_ids():
    ns = environment()
    class CustomBar(Bar):
        @property
        def adjustment(self):
            raise AssertionError('custom adjustment getter')
        def __init__(self):
            pass
    _, rows = publish(ns, Container(CustomBar(), Drag('Same'), Drag('Same')))
    assert len(rows) == 2
    assert rows[0]['id'] != rows[1]['id']


@pytest.mark.parametrize('fmt', ['text', 'json'])
def test_public_state_wait_clear_metadata_without_changing_control_surface(fmt):
    ns = environment()
    _, rows = publish(ns, Container(Keymap(), Bar()))
    base = {'interactions': [], 'screen_buttons': [], 'input_controls': []}
    changed = dict(base, input_controls=rows)
    assert action_screen_signature(base) == action_screen_signature(changed)
    assert enabled_button_content_signature(base) == enabled_button_content_signature(changed)
    data = build_state_data({'status': 'running', 'game_state': changed})
    output = format_state_text(data, fmt=fmt)
    assert output['input_controls'] == rows
    assert not _rendered_has_story_text(output)
    # Nothing operable is shown, so the text says why (discovery only).
    assert 'discovery only' in render_tool_result_text(output)
    assert presented_controls(data, output) == []
    wait = {}
    _merge_decision_data(wait, data)
    waiting = format_wait_text(wait, fmt=fmt)
    assert waiting['input_controls'] == rows
    assert not _rendered_has_story_text(waiting)
    _merge_decision_data(wait, build_state_data({'status': 'running', 'game_state': base}))
    assert format_wait_text(wait, fmt=fmt)['input_controls'] == []


@pytest.mark.parametrize('change', [{'operations': ['act']}, {'index': 1}, {'value': float('nan')}])
def test_schema_refuses_actionable_or_invalid_discovery(change):
    _, rows = publish(environment(), Container(Bar()))
    rows[0].update(change)
    assert shim_payload_error({'input_controls': rows})


class Viewport:
    def __init__(self):
        self.xadjustment, self.yadjustment = Adjustment(), Adjustment()


def _scroll_environment():
    ns = environment()
    ns['_vnf_runtime'].input_discovery_types[id(Viewport)] = (Viewport, 'Viewport')
    return ns


def _viewport_scrollbar(viewport):
    bar = Bar()
    bar.adjustment = viewport.yadjustment
    return bar


@pytest.mark.parametrize('bar_first', [False, True])
def test_a_viewport_scrollbar_is_a_scroll_bar_not_a_labelled_value(bar_first):
    # Echoes log panel: the viewport's own scrollbar took the last log
    # line as its label and printed as "Bar values (not operable here)".
    ns = _scroll_environment()
    viewport = Viewport()
    bar = _viewport_scrollbar(viewport)
    parts = [bar, viewport] if bar_first else [viewport, bar]
    data, rows = publish(ns, Container(Text('Antenna rerouted'), *parts))
    assert [(r['kind'], r['destination'], r['label']) for r in rows] == [('bar', 'scroll', 'Scroll bar')]
    assert all('_adjustment_id' not in r for r in rows)
    assert 'Bar values' not in format_state_text(build_state_data(
        {'status': 'running', 'game_state': {'interactions': [], 'input_controls': rows}}))


@pytest.mark.parametrize('bar_first', [False, True])
@pytest.mark.parametrize('nested', ['bar', 'viewport'])
def test_a_scrollbar_pairs_with_its_viewport_across_a_button(nested, bar_first):
    # A bar inside a button, walked after its viewport,
    # stayed "unknown"; the reverse nesting has the same boundary.
    ns = _scroll_environment()
    viewport = Viewport()
    bar = _viewport_scrollbar(viewport)
    inner = bar if nested == 'bar' else viewport
    button = Button('Container', Return('x'))
    button.children = [inner]
    button.child = inner
    outer = viewport if nested == 'bar' else bar
    parts = [button, outer] if (nested == 'bar') == bar_first else [outer, button]
    _, rows = publish(ns, Container(Text('Antenna rerouted'), *parts))
    assert [(r['kind'], r['destination'], r['label']) for r in rows] == [('bar', 'scroll', 'Scroll bar')]


def test_a_numeric_meter_without_a_provider_keeps_its_label():
    ns = _scroll_environment()
    class MultiBox(Container):  # vbox: the meter's label is the text above it
        def __init__(self, *children):
            super().__init__(*children)
            self.default_layout = 'vertical'
    ns['renpy'].display.layout.MultiBox = MultiBox
    data, rows = publish(ns, MultiBox(Text('Hull integrity'), Viewport(), Bar()))
    assert [(r['destination'], r['label']) for r in rows] == [('unknown', 'Hull integrity')]


@pytest.mark.parametrize('sensitive', [False, True])
def test_insensitive_drag_screen_records_insensitive_screen_read_only_reason(sensitive):
    ns = environment()
    ns['_vnf_runtime'].drag_actions = []
    root = Container(Drag())
    facts = {'roles': ('drag_source',)}
    ns['_vnf_drag_initialize'] = lambda: True
    ns['_vnf_drag_facts'] = lambda *args: (facts, None)
    inspected = []
    ns['_vnf_drag_live'] = lambda locator: (inspected.append(locator), None)
    snapshot = ([('screens', 'owned_board', root, object(), sensitive, False)], {id(root)})
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    ns['_vnf_walk_screen'](root, data)
    row, = ns['_vnf_publish_input_controls'](data, root, snapshot)
    assert row['screen_sensitive'] is sensitive
    assert bool(inspected) is sensitive and bool(ns['_vnf_runtime'].drag_actions) is sensitive
    if sensitive:
        assert row['operations'] == ['drag_source'] and row['availability'] == 'operable'
    else:
        assert row['operations'] == [] and row['read_only_reason'] == 'insensitive_screen'


@pytest.mark.parametrize('current', [False, True])
def test_key_route_change_records_key_configuration_changed_read_only_reason(tmp_path, monkeypatch, current):
    from screen_snapshot_helpers import Return as SnapReturn, snapshot_pipeline

    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    row = dict(
        id='input:key',
        label='Key i',
        screen='owned',
        layer='screens',
        kind='key',
        routing='proven',
        screen_sensitive=True,
        availability='operable',
        operations=['act'],
    )
    scans = []

    def discover(data, root, snapshot, scan):
        scans.append(scan)
        f.ns['_vnf_runtime'].key_actions.append(
            dict(
                label='Key i',
                screen='owned',
                actions=['KeyBinding'],
                action_strs=['KeyBinding i'],
                _category='keys',
                category='keys',
                _interaction_type='key',
                _displayable=root,
                _action_obj=SnapReturn('key-result'),
            )
        )
        return [dict(row)]

    f.ns['_vnf_publish_input_controls'] = discover
    f.ns['_vnf_key_scan_current'] = lambda scan: (scans and scan is scans[0]) and current
    result = f.scrape('owned')
    state = next(e for e in result['wire'] if e['type'] == 'game_state')
    published, = state['input_controls']
    assert bool(f.ns['_vnf_runtime'].key_actions) is current
    if current:
        assert published['operations'] == ['act'] and published['routing'] == 'proven'
    else:
        assert published['operations'] == [] and published['availability'] == 'discovery_only'
        assert published['routing'] == 'unverified'
        assert published['read_only_reason'] == 'key_configuration_changed'
