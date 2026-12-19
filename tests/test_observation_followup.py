"""SDK-shaped labels and failed adapter outputs retain live control identity."""
import threading
from types import SimpleNamespace as NS

from hypothesis import given, settings, strategies as st
import pytest

from test_visible_action_scrape import NativeScreen, native_screen_roots, shim, scrape, Container, ShowIf, Text
from test_shim_static import load_shim_functions


class Function:
    pass


def test_cancelled_delayed_button_retires_once_without_queuing_an_action():
    events, unblocked = [], []
    ns = load_shim_functions('_vnf_cancel_button_observation', namespace=dict(
        _vnf_unblock_mouse=lambda: unblocked.append(True),
        _vnf_client=NS(push_event=events.append)))
    runtime = ns['_vnf_runtime']
    runtime._vnf_button_observation_start = 1
    runtime._vnf_button_observation_target = (object(), object(), 'Button', 'panel', None, 'owned', None)
    runtime._vnf_button_observation_focus_applied = True
    ns['_vnf_cancel_button_observation']('timeline reset')
    ns['_vnf_cancel_button_observation']('timeline reset')
    assert len(events) == 1 and events[0]['nonce'] == 'owned'
    assert events[0]['reason'] == 'button_observation_cancelled'
    assert events[0]['success'] is False and events[0]['execution_pending'] is False
    assert unblocked == [True]
    assert runtime._vnf_button_observation_target is None
    assert runtime._vnf_button_observation_start is None
    assert runtime._vnf_button_observation_focus_applied is False
    assert runtime._vnf_native_action_queue is None


def test_delayed_button_failure_finishes_its_nonce_without_fallback_execution():
    events = []
    def broken(*args): raise RuntimeError('outline failed')
    ns = load_shim_functions('_vnf_execute_button_observation', namespace=dict(
        vnf_player=NS(enabled=True), _vnf_time_module=NS(time=lambda: 10),
        _vnf_show_button_outline=broken, _vnf_unblock_mouse=lambda: None,
        _vnf_client=NS(push_event=events.append)))
    runtime = ns['_vnf_runtime']
    runtime._vnf_button_observation_start = 1
    runtime._vnf_button_observation_target = (object(), object(), 'Button', 'panel', None, 'owned', None)
    runtime._vnf_button_observation_focus_applied = False
    ns['_vnf_execute_button_observation']()
    assert len(events) == 1 and events[0]['nonce'] == 'owned'
    assert events[0]['success'] is False and events[0]['execution_pending'] is False
    assert runtime._vnf_native_action_queue is None


def test_async_final_receipt_replaces_pending_cache_and_cannot_regress():
    ns = load_shim_functions('_prepare_event', '_vnf_remember_command_result', namespace=dict(
        _vnf_command_result_cache={}, _vnf_command_result_order=[]))
    client = NS(_outbox_condition=threading.Condition(), _dedup_event=lambda event: event)
    pending = dict(type='command_result', command='act', nonce='choice', success=True, execution_pending=True)
    ns['_prepare_event'](client, pending)
    ns['_prepare_event'](client, dict(pending, execution_pending=False))
    ns['_prepare_event'](client, pending)
    assert ns['_vnf_command_result_cache']['choice']['execution_pending'] is False


class ImageButton:
    def __init__(self, alt=None, filename='map/town.png'):
        self.style = NS(alt=alt)
        self.state_children = {'idle_': NS(filename=filename)}
        self.children, self.child = [], None
        self.action = Function()
        self.focusable = True  # The native Button exposes tooltips only while focusable.
    def is_sensitive(self):
        return True


@pytest.mark.parametrize('alt,tooltip,expected', [('Town', 'Other', 'Town'),
    (None, None, '[Image: map/town.png]'), (None, 'Town', 'Town')])
@pytest.mark.parametrize('visible', [True, False])
def test_sdk_imagebutton_label_matches_scrape_execution_and_locator(alt, tooltip, expected, visible):
    ns = shim()
    # These fixture labels contain no substitutions; retain the SDK's pair
    # return shape used by the real author-text intake.
    ns['renpy'].substitutions = NS(substitute=lambda text, **kw: (text, False))
    ns['vnf_player'].infer_control_labels = True  # Explicitly test the optional filename fallback.
    button = ImageButton(alt)
    button._get_tooltip = lambda: tooltip
    root = NativeScreen(ShowIf(visible, button))
    ns['renpy'].exports.get_screen = lambda tag: root
    ns['_vnf_get_showing_screens'] = lambda: [('map', root)]
    native_screen_roots(ns, lambda: [('map', root)])
    rows = scrape(ns, root)['buttons']
    found = []
    ns['_vnf_collect_button_actions'](root, found, 'map')
    assert [row['label'] for row in rows] == ([expected] if visible else [])
    assert [row[2] for row in found] == ([expected] if visible else [])
    if visible:
        assert rows[0]['_image'] == 'map/town.png' and rows[0]['has_image']
        assert rows[0]['_label_source'] == ('author' if alt or tooltip else 'image')
        locator = ns['_vnf_button_locator'](button, 'map')
        assert ns['_vnf_live_button_action'](button.action, 'renamed', locator) is button.action
        root.children[0].condition = False
        assert ns['_vnf_live_button_action'](button.action, 'map', locator) is None


@pytest.mark.parametrize('actions,kept', [([], False), (['NullAction'], False),
    (['NullAction', 'NullAction'], False), (['Hide'], True),
    (['NullAction', 'Function'], True)])
@pytest.mark.parametrize('label_source', ['image', 'alt', 'text', 'action_value', 'action_hint'])
def test_real_emitter_filter_and_builder_preserve_meaningful_labels(actions, kept, label_source):
    ns = shim()
    ns['vnf_player'].infer_control_labels = True  # Exercise every declared label provenance.
    ns.update(dict(
            _vnf_alias_providers=[], _VNF_STANDARD_CHOICE_KEYS=set(),
            _VNF_QUOTE_MAP={}, _VNF_SCREEN_CATEGORIES={}, _VNF_NAV_ACTIONS=set(),
            _VNF_QUICK_FILE_ACTIONS=set(), _VNF_FILE_SLOT_SCREENS=set()))
    ns = load_shim_functions('_vnf_transform_drop_null_unlabelled',
        '_vnf_build_action_list', '_vnf_build_interactions',
        '_vnf_categorize_action', '_vnf_normalize_quotes', namespace=ns)
    button = ImageButton()
    button.action = [type(name, (), {})() for name in actions] or None
    # An authored label identical to the fallback must retain its provenance.
    expected = '[Image: map/town.png]'
    if label_source == 'alt': button.style.alt = expected
    if label_source == 'text':
        # An ImageButton draws style.child in place of its state images.
        button.style.child = Text(expected)
    if label_source == 'action_value':
        button.action = type('Function', (), {'value': expected})()
    if label_source == 'action_hint':
        ns['_vnf_button_label'].__globals__['_vnf_action_label_hint'] = lambda action: expected
    rows = scrape(ns, Container(button))['buttons']
    assert rows[0]['_label_source'] == label_source
    screens = ns['_vnf_transform_drop_null_unlabelled']([dict(_tag='hud', buttons=rows)])
    result, context = ns['_vnf_build_action_list']([], screens[0]['buttons'], [])
    interactions = ns['_vnf_build_interactions'](result, set_global=False)
    assert bool(interactions) == (kept or label_source != 'image')
    if interactions:
        assert interactions[0]['display_label'] == expected
        assert result[0]['_label_source'] == label_source


def test_semantic_relabel_before_decorative_filter_preserves_null_info():
    ns = shim()
    ns['vnf_player'].infer_control_labels = True
    ns = load_shim_functions('_vnf_apply_screen_transforms',
        '_vnf_transform_drop_null_unlabelled', namespace=ns)
    button = ImageButton()
    button.action = type('NullAction', (), {})()
    rows = scrape(ns, Container(button))['buttons']
    assert rows[0]['_label_source'] == 'image'
    def label_status(screens):
        row = screens[0]['buttons'][0]
        row['original_label'] = row['label']
        row['label'] = 'Health: full'
        row['_label_source'] = 'adapter'
        return screens
    ns['_vnf_screen_transforms'] = [(9, label_status),
        (10, ns['_vnf_transform_drop_null_unlabelled'])]
    result = ns['_vnf_apply_screen_transforms']([dict(_tag='hud', buttons=rows)])
    assert result[0]['buttons'][0]['label'] == 'Health: full'
    assert result[0]['buttons'][0]['_label_source'] == 'adapter'


def transforms():
    logs = []
    ns = load_shim_functions('_vnf_apply_action_transforms', '_vnf_build_interactions',
        '_vnf_categorize_action', '_vnf_normalize_quotes', namespace=dict(
            _vnf_action_transforms=[], _vnf_alias_providers=[], _vnf_log=logs.append,
            _VNF_QUOTE_MAP={}, _VNF_SCREEN_CATEGORIES={}, _VNF_NAV_ACTIONS=set(),
            _VNF_QUICK_FILE_ACTIONS=set(), _VNF_FILE_SLOT_SCREENS=set(),
            vnf_player=NS(debug=False)))
    return ns, logs


@settings(max_examples=30, deadline=None)
@given(bad=st.one_of(st.none(), st.integers(), st.text(), st.just([None]),
                    st.just([{}]), st.just([{'source': 'button', 'aliases': 5}])))
def test_invalid_action_result_keeps_previous_rows_and_private_native_identity(bad):
    ns, logs = transforms()
    widget, locator = object(), {'native': object()}
    rows = [dict(source='button', label='Town', aliases=['Go'],
                 _displayable=widget, _native_locator=locator)]
    def bad_provider(candidate, context):
        candidate[0]['label'] = 'Wrong'
        candidate[0]['aliases'].append('Wrong')
        return bad
    ns['_vnf_action_transforms'] = [(0, bad_provider)]
    result = ns['_vnf_apply_action_transforms'](rows, {})
    assert result == rows
    assert result[0]['label'] == 'Town' and result[0]['aliases'] == ['Go']
    assert result[0]['_displayable'] is widget and result[0]['_native_locator'] is locator
    assert logs


@pytest.mark.parametrize('malformation', ['none', 'missing_id', 'bad_aliases', 'exception'])
def test_alias_provider_failure_keeps_interactions_playable(malformation):
    ns, logs = transforms()
    def provider(rows):
        rows[0]['display_label'] = 'Wrong'
        rows[0]['aliases'].append('Wrong')
        if malformation == 'none': return None
        if malformation == 'missing_id': rows[0].pop('id')
        if malformation == 'bad_aliases': rows[0]['aliases'] = 7
        if malformation == 'exception': raise ValueError('bad adapter')
        return rows
    ns['_vnf_alias_providers'] = [(0, provider)]
    result = ns['_vnf_build_interactions']([dict(source='button', screen='map', label='Town')], set_global=False)
    assert len(result) == 1 and result[0]['display_label'] == 'Town'
    assert result[0]['id'] == 'map:Town' and result[0]['aliases'] == []
    assert logs


def test_valid_provider_edits_and_empty_list_remain_supported():
    ns, _ = transforms()
    def rename(rows, ctx):
        rows[0]['label'] = 'Renamed'
        return rows
    ns['_vnf_action_transforms'] = [(0, rename)]
    rows = ns['_vnf_apply_action_transforms']([dict(source='button', label='Town')], {})
    assert rows[0]['label'] == 'Renamed'
    ns['_vnf_action_transforms'] = [(0, lambda rows, ctx: [])]
    assert ns['_vnf_apply_action_transforms'](rows, {}) == []
    ns['_vnf_alias_providers'] = [(0, lambda rows: [])]
    assert ns['_vnf_build_interactions']([dict(source='button', label='Town')], set_global=False) == []


@pytest.mark.parametrize('pipeline', ['action', 'alias'])
def test_engine_control_exceptions_still_propagate(pipeline):
    ns, _ = transforms()
    class Control(Exception): pass
    def provider(*args): raise Control()
    ns['_VNF_CONTROL_EXCEPTIONS'] = (Control,)
    with pytest.raises(Control):
        if pipeline == 'action':
            ns['_vnf_action_transforms'] = [(0, provider)]
            ns['_vnf_apply_action_transforms']([], {})
        else:
            ns['_vnf_alias_providers'] = [(0, provider)]
            ns['_vnf_build_interactions']([], set_global=False)


@settings(max_examples=35, deadline=None)
@given(bad=st.one_of(st.none(), st.text(), st.integers(),
                    st.lists(st.dictionaries(st.text(max_size=3), st.integers()), min_size=1, max_size=3)))
def test_action_name_corruption_is_rejected_before_real_categorizer(bad):
    ns, logs = transforms()
    rows = [dict(source='button', screen='map', label='Town', actions=['Function'])]
    def provider(candidate, context):
        candidate[0]['actions'] = bad
        return candidate
    ns['_vnf_action_transforms'] = [(0, provider)]
    observed = ns['_vnf_apply_action_transforms'](rows, {})
    result = ns['_vnf_build_interactions'](observed, set_global=False)
    assert result[0]['display_label'] == 'Town'
    assert result[0]['action_names'] == ['Function']
    assert logs


@pytest.mark.parametrize('screen', [None, 42, [], {}])
def test_wire_screen_normalization_precedes_categorizer(screen):
    ns, logs = transforms()
    ns['_vnf_action_transforms'] = [(0, lambda rows, context: [dict(
        source='button', screen=screen, label='Town', actions=['Function'])])]
    rows = ns['_vnf_apply_action_transforms']([], {})
    result = ns['_vnf_build_interactions'](rows, set_global=False)
    assert result[0]['display_label'] == 'Town'
    assert isinstance(result[0]['screen'], str)
    assert not logs
