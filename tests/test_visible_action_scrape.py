"""Visibility and menu provenance through the real shim walkers and publisher."""
from types import SimpleNamespace as NS
import time

import pytest
from hypothesis import given, settings, strategies as st
from test_shim_static import load_shim_functions


class Container:
    def __init__(self, *children):
        self.children = list(children)
        self.child = children[-1] if children else None


class Text:
    def __init__(self, text): self.text = [text]


class Button(Container):
    def __init__(self, label, action=None, sensitive=True):
        super().__init__(Text(label))
        self.action, self.sensitive = action, sensitive
        self.style = NS(child=None, alt=None, activate_sound=None)
    def is_sensitive(self): return self.sensitive


class ShowIf(Container):
    def __init__(self, condition, *children):
        super().__init__(*children)
        self.condition, self.show_child = condition, True


class Return:
    def __init__(self, value): self.value = value
    def __call__(self): return self.value
    def __eq__(self, other):
        return type(self) is type(other) and self.__dict__ == other.__dict__


class ChoiceReturn(Return):
    def get_sensitive(self): return True


def shim():
    return load_shim_functions('_vnf_walk_screen', '_vnf_button_subtree',
        '_vnf_button_label', '_vnf_collect_button_actions', '_vnf_menu_rendered_buttons',
        '_vnf_actable_scraped_choice_labels', '_vnf_action_transform_dedup_choice_button',
        '_vnf_normalize_focus_label', namespace=dict(
            vnf_player=NS(debug=False), _vnf_substitute=lambda value: value,
            _vnf_action_label_hint=lambda action: '',
            renpy=NS(store=NS(Return=Return), ui=NS(ChoiceReturn=ChoiceReturn),
                     text=NS(extras=NS(filter_text_tags=lambda text, **kw:text)),
                     exports=NS(is_sensitive=lambda action:True, get_screen=lambda name:None, play=lambda sound:None,
                                in_fixed_rollback=lambda:False))))


def scrape(ns, tree):
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    ns['_vnf_walk_screen'](tree, data)
    return data


class NativeScreen(Container):
    """Native ScreenDisplayable-shaped root, retaining the tested widget paths."""
    def __init__(self, *children, modal=False, transient=False):
        super().__init__(*children)
        self.layer, self.tag = 'screens', None
        self.modal, self.transient, self.phase = modal, transient, 1
        self.screen, self.scope = NS(sensitive=True), {}
        self.copied_from = None


def native_screen_roots(ns, pairs):
    """Opt in to real ordered discovery; do not stub locator/reachability logic."""
    ns['_vnf_screen_input_snapshot'].__globals__['_vnf_is_renpy6'] = False
    renpy = ns['renpy']
    if not hasattr(renpy, 'config'):
        renpy.config = NS()
    renpy.config.layers, renpy.config.top_layers = ['screens'], []
    renpy.python = NS(py_eval=lambda expression, **kwargs: expression)
    if not hasattr(renpy, 'display'):
        renpy.display = NS()
    renpy.display.screen = NS(ScreenDisplayable=NativeScreen, OLD=4, HIDE=3)
    from native_screen_context import install_native_screen_context
    install_native_screen_context(ns)

    def scene_lists():
        entries = []
        for tag, root in pairs():
            assert isinstance(root, NativeScreen)
            root.tag = tag
            entries.append(NS(tag=tag, displayable=root, zorder=0))
        return NS(layers={'screens': entries})

    renpy.exports.scene_lists = scene_lists


def native_screens(ns, pairs):
    """Supply explicit native scene ownership for live-execution fixtures."""
    class Screen(Container):
        pass
    roots = {}
    ns['_vnf_is_renpy6'] = True
    ns['renpy'].config = NS(layers=['screens'], top_layers=[])
    def scene_lists():
        if not hasattr(ns['renpy'], 'display'):
            ns['renpy'].display = NS()
        ns['renpy'].display.screen = NS(ScreenDisplayable=Screen, OLD=4, HIDE=3)
        entries = []
        for tag, tree in pairs():
            root = roots.setdefault((tag, id(tree)), Screen(tree))
            root.layer, root.tag, root.modal = 'screens', tag, False
            root.screen = NS()  # Legacy engine Screen has no sensitive expression.
            entries.append(NS(tag=tag, displayable=root, zorder=0))
        return NS(layers={'screens': entries})
    ns['renpy'].exports.scene_lists = scene_lists


@settings(max_examples=40, deadline=None)
@given(st.lists(st.lists(st.booleans(), min_size=1, max_size=5), min_size=1, max_size=8))
def test_scrape_and_execution_discovery_share_showif_condition(paths):
    ns = shim()
    roots, expected = [], []
    for i, conditions in enumerate(paths):
        label = 'button-%d' % i
        tree = Button(label, Return(label))
        for condition in conditions:
            tree = ShowIf(condition, tree)
        roots.append(tree)
        if all(conditions): expected.append(label)
    root = Container(*roots)
    assert [b['label'] for b in scrape(ns, root)['buttons']] == expected
    actions = []
    ns['_vnf_collect_button_actions'](root, actions, 'test')
    assert [row[2] for row in actions] == expected
    # A hide transition keeps the child rendered but must revoke action access.
    roots[0].condition = False
    actions = []
    ns['_vnf_collect_button_actions'](root, actions, 'test')
    assert 'button-0' not in [row[2] for row in actions]


def test_single_child_fallback_does_not_revisit_empty_or_input_subtrees():
    ns = shim()
    counts = []
    class Empty:
        @property
        def children(self):
            counts.append(1)
            return []
    root = Empty()
    for _ in range(15): root = Container(root)
    scrape(ns, root)
    assert len(counts) == 1
    Input = type('Input', (), {})
    widget = Input()
    root = Container(Container(Container(widget)))
    assert scrape(ns, root)['_input_widgets'] == [((0, 0, 0), widget)]
    legacy = NS(children=[], child=Button('Legacy', Return('yes')))
    assert scrape(ns, legacy)['buttons'][0]['label'] == 'Legacy'


@pytest.mark.parametrize('tag', ['choice', 'nvl', 'custom_menu'])
def test_only_proven_menu_renderer_supplies_enabled_and_disabled_evidence(tag):
    ns = shim()
    menu = Container(Button('North', ChoiceReturn(1)), Button('Locked', None, False))
    hud = Container(Button('Inventory', Return('inventory')), Button('Unrelated', None, False))
    data = scrape(ns, hud)
    for b in data['buttons']: b['screen'] = 'hud'
    if tag == 'choice':
        ns['renpy'].exports.get_screen = lambda name: menu if name == 'choice' else None
    else:
        rendered = scrape(ns, menu)
        for b in rendered['buttons']: b['screen'] = tag
        data['buttons'].extend(rendered['buttons'])
    evidence = ns['_vnf_menu_rendered_buttons'](data, dict(value_map={1:1}))
    assert [b['label'] for b in evidence] == ['North', 'Locked']
    assert ns['_vnf_actable_scraped_choice_labels'](evidence, ['Inventory']) == ['North']
    assert ns['_vnf_actable_scraped_choice_labels'](data['buttons'][:2], ['Inventory']) == []


def test_hud_with_same_label_as_choice_keeps_its_independent_action():
    ns = shim()
    choice = dict(source='choice', label='Same')
    buttons = [dict(source='button', label='Same', screen=screen, actions=[action])
               for screen, action in [('hud', 'Return'), ('hud', 'Jump'),
                                      ('_focus_list', 'Return'), ('nvl', 'ChoiceReturn')]]
    assert ns['_vnf_action_transform_dedup_choice_button'](
        [choice]+buttons, dict(has_choices=True, choice_labels=['Same'])) == [choice]+buttons[:3]


@settings(max_examples=30, deadline=None)
@given(visible=st.booleans(), sensitive=st.booleans(), rebuilt=st.booleans(),
       changed=st.booleans())
def test_delayed_button_execution_rechecks_live_action(visible, sensitive, rebuilt, changed):
    ns = shim()
    events, executed = [], []
    original = Return('chosen')
    fresh = Return('different' if changed else 'chosen') if rebuilt or changed else original
    observed = Button('Same label', original)
    tree = ShowIf(True, observed)
    root = NativeScreen(tree)
    ns.pop('_vnf_runtime')
    ns = load_shim_functions('_vnf_execute_native_action_once', namespace=ns)
    ns.update(vnf_player=NS(enabled=True),
              _vnf_client=NS(push_event=events.append), _vnf_time=time,
              _vnf_shim_resolved_flag=[False],
              _vnf_focus_snapshot_is_current=lambda: True,
              _vnf_begin_native_menu_entry=lambda *a:None)
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](observed, 'panel')
    assert locator[1] is root and locator[3] is observed
    ns['_vnf_queue_native_click'](original, 'Same label', 'panel',
                                  nonce='owned', native_locator=locator)
    # Retain the selected observation before changing the live frame. Capturing
    # after mutation would incorrectly bless changed bindings as new choices.
    current = Button('Same label', fresh, sensitive) if rebuilt else observed
    current.action, current.sensitive = fresh, sensitive
    tree.children, tree.child, tree.condition = [current], current, visible
    ns['renpy'].run = lambda action: executed.append(action)
    ns['_vnf_execute_native_action_once']()
    assert bool(executed) == (visible and sensitive and not changed)
    assert len(events) == 1 and events[0]['nonce'] == 'owned'
    assert events[0]['success'] == bool(executed)
    if executed:
        assert executed[0] is fresh
        assert events[0]['binding_validation'] == 'matched'
        assert events[0]['binding_counts']['matched_executions'] == 1
    else:
        assert events[0]['reason'] == ('binding_changed' if visible and sensitive and changed
                                      else 'control_unavailable')
    assert ns['_vnf_shim_resolved_flag'][0] == bool(executed)
    ns['_vnf_execute_native_action_once']()
    assert len(events) == 1
    assert len(executed) == int(visible and sensitive and not changed)


def test_unnamed_ui_button_uses_current_focus_evidence():
    ns = shim()
    action = Return('ui')
    widget = Button('UI', action)
    ns['_vnf_get_showing_screens'] = lambda: []
    ns['_vnf_focus_snapshot_is_current'] = lambda: True
    ns['renpy'].display = NS(focus=NS(focus_list=[NS(widget=widget, screen=None)]))
    from native_focus_model import install_fixture_renderer
    install_fixture_renderer(ns)
    native_screens(ns, lambda: [])
    locator = ns['_vnf_button_locator'](widget, '_focus_list')
    assert ns['_vnf_live_button_action'](action, '_focus_list', locator) is action
    ns['_vnf_focus_snapshot_is_current'] = lambda: False
    assert ns['_vnf_live_button_action'](action, '_focus_list', locator) is None


def test_duplicate_equivalent_buttons_prefer_the_original_action():
    ns = shim()
    first, second = Return('back'), Return('back')
    widget = Button('Back top', first)
    root = NativeScreen(widget, Button('Back bottom', second))
    native_screen_roots(ns, lambda: [('panel', root)])
    locator = ns['_vnf_button_locator'](widget, 'panel')
    assert ns['_vnf_live_button_action'](first, 'panel', locator) is first


def test_explicitly_scraped_screen_can_execute_despite_default_skip_list():
    ns = shim()
    action = Return('quick')
    widget = Button('Quick', action)
    root = NativeScreen(widget)
    ns['_vnf_get_showing_screens'] = lambda: []
    ns['renpy'].exports.get_screen = lambda tag: root if tag == 'quick_menu' else None
    native_screen_roots(ns, lambda: [('quick_menu', root)])
    locator = ns['_vnf_button_locator'](widget, 'quick_menu')
    assert ns['_vnf_live_button_action'](action, 'quick_menu', locator) is action


@pytest.mark.parametrize('with_owner', [False, True])
def test_known_action_without_original_locator_cannot_supply_binding_evidence(with_owner):
    ns = shim()
    action = Return('chosen')
    root = NativeScreen(Button('Same label', action))
    native_screen_roots(ns, lambda: [('panel', root)])
    reason, owners = [], []
    assert ns['_vnf_live_button_action'](action, 'panel', refusal=reason,
               screen_owner=owners if with_owner else None) is None
    assert reason == ['binding_unproven'] and owners == []


@settings(max_examples=30, deadline=None)
@given(hidden=st.booleans(), same_value=st.booleans(), offscreen=st.booleans())
def test_menu_visibility_uses_positive_evidence_and_preserves_duplicate_values(hidden, same_value, offscreen):
    ns = shim()
    first, second = ChoiceReturn(1), ChoiceReturn(1 if same_value else 2)
    first.label, second.label = 'First', 'Second'
    tree = Container(ShowIf(not hidden, Button('First', first)), Button('Second', second))
    # Offscreen geometry is irrelevant: a viewport may still own eligible rows.
    tree.children[1].offscreen = offscreen
    # The public scraper deliberately excludes ADV choice; evidence must read it.
    ns['_vnf_get_showing_screens'] = lambda: []
    ns['renpy'].exports.get_screen = lambda tag: tree if tag == 'choice' else None
    menu = dict(value_map={1:first.value, 2:second.value, 3:3}, choices=[
        dict(index=1,label='First'), dict(index=2,label='Second'),
        dict(index=3,label='Absent from focus')])
    assert ns['_vnf_hidden_menu_indices'](menu) == ({1} if hidden else set())
    # An unrelated ChoiceReturn with this value cannot revive the hidden row.
    unrelated = ChoiceReturn(first.value)
    unrelated.label = 'HUD action'
    ns['_vnf_get_showing_screens'] = lambda: [('hud', Button('HUD action', unrelated))]
    assert ns['_vnf_hidden_menu_indices'](menu) == ({1} if hidden else set())


def test_hidden_choice_refuses_before_setup_mutates_store():
    ns = shim()
    action = ChoiceReturn(1)
    action.label = 'Hidden'
    menu = dict(value_map={1:1}, choices=[dict(index=1,label='Hidden')])
    ns['_vnf_get_showing_screens'] = lambda: [('choice', ShowIf(False, Button('Hidden', action)))]
    ns.pop('_vnf_runtime')
    ns = load_shim_functions('_vnf_finish_observation', namespace=ns)
    events, effects = [], []
    runtime = ns['_vnf_runtime']
    menu.update(req_id='owned', native_input=(runtime.active_menu_serial,
        runtime.timeline_serial, ns['renpy'].game.context(), len(ns['renpy'].game.contexts)))
    ns.update(_vnf_current_menu_context=[menu],
              _vnf_request=NS(action_nonce='owned', is_input=False, obs_target=1, value_map={1:1}, choice_attempt={}),
              _vnf_preresolve=NS(reset=lambda:None, steps=[], step_index=0),
              _VNFRequestState=NS(RESOLVING='resolving', POLLING='polling'),
              _vnf_unblock_mouse=lambda:None,
              _vnf_client=NS(push_event=events.append),
              vnf_player=NS(pre_resolve_enabled=True),
              _vnf_choice_pre_resolve_steps={1:[dict(type='click_button',label='Setup')]},
              _vnf_choice_pre_sets={1:[('protected', True)]})
    ns['renpy'].end_interaction = effects.append
    ns['_vnf_finish_observation']()
    assert effects == [] and ns['_vnf_request'].state == 'polling'
    assert len(events) == 1 and events[0]['success'] is False
    assert events[0]['nonce'] == 'owned' and 'hidden' in events[0]['error']


@settings(max_examples=20, deadline=None)
@given(st.lists(st.booleans(), min_size=2, max_size=6))
def test_hidden_choice_reissue_and_next_scrape_keep_one_identity(hidden):
    ns = shim()
    ns.pop('_vnf_runtime')
    ns = load_shim_functions('_vnf_periodic_vis_check', '_vnf_build_action_list',
                            '_vnf_build_interactions', '_vnf_categorize_action', namespace=ns)
    pushed, receipts = [], []
    ns.update(vnf_player=NS(enabled=True, debug=True), _vnf_normalize_quotes=lambda x:x,
              _vnf_alias_providers=[], _vnf_pipeline_shared={}, _VNF_SCREEN_CATEGORIES={},
              _VNF_NAV_ACTIONS=frozenset(), _VNF_QUICK_FILE_ACTIONS=frozenset(),
              _VNF_FILE_SLOT_SCREENS=frozenset(),
              _VNF_STANDARD_CHOICE_KEYS=frozenset(('label','index','disabled','caption')),
              _vnf_client=NS(cancel_request_retry=lambda rid:None,
                  push_request=lambda kind,**kw:pushed.append(kw) or ('new-%d' % len(pushed)), push_event=receipts.append),
              _vnf_preresolve=NS(steps=[]),
              _VNFRequestState=NS(POLLING='polling'), _vnf_unblock_mouse=lambda:None,
              _vnf_set_active_choice_request=lambda *a,**kw:None)
    choices = [dict(label='Same',index=i+1) for i in range(len(hidden))]
    children = []
    for i, is_hidden in enumerate(hidden):
        action = ChoiceReturn(i+1)
        action.label = 'Same'
        children.append(ShowIf(not is_hidden, Button('Same', action)))
    ns['_vnf_get_showing_screens'] = lambda: []
    ns['renpy'].exports.get_screen = lambda tag:Container(*children) if tag == 'choice' else None
    actions, _ = ns['_vnf_build_action_list'](choices, [], [])
    original = ns['_vnf_build_interactions'](actions)
    ns['_vnf_runtime']._vnf_choice_pre_sets = {i+1:[('value',i+1)] for i in range(len(hidden))}
    ns['_vnf_runtime']._vnf_choice_pre_resolve_steps = {}
    menu = dict(wrapper_req=['old'], req_id='old', choices=choices,
                value_map={i+1:i+1 for i in range(len(hidden))}, positive_only=True,
                pre_sets={i+1: (('value', i+1),) for i in range(len(hidden))},
                req_kwargs=dict(choices=choices, interactions=original))
    runtime = ns['_vnf_runtime']
    menu['native_input'] = (runtime.active_menu_serial, runtime.timeline_serial,
                            ns['renpy'].game.context(), len(ns['renpy'].game.contexts))
    menu['scope'] = ns['_VNFRequestScope']('choice_request')
    menu['scope'].request_id = 'old'
    ns['_vnf_current_menu_context'][0] = menu
    def reset_setup():
        ns['_vnf_preresolve'].steps = []
        ns['_vnf_preresolve'].final_value_map = None
    ns['_vnf_preresolve'].reset = reset_setup
    for phase, frame in enumerate((hidden, [True]*len(hidden), [False]*len(hidden), hidden)):
        if phase == 1 and not all(hidden):
            ns['_vnf_request'].action_nonce = 'during-setup'
            ns['_vnf_preresolve'].steps = [dict(type='wait', duration=10)]
            ns['_vnf_preresolve'].final_value_map = dict(menu['value_map'])
        for child, blocked in zip(children, frame): child.condition = not blocked
        changed = ns['_vnf_update_menu_visibility'](menu)
        if phase == 1 and not all(hidden):
            assert ns['_vnf_preresolve'].steps == []
            assert ns['_vnf_preresolve'].final_value_map is None
            assert any(e.get('nonce') == 'during-setup' and not e['success'] for e in receipts)
        survivors = [row for row, drop in zip(original, frame) if not drop]
        expected_ids = [row['id'] for row in survivors]
        if changed:
            assert [row['id'] for row in pushed[-1]['interactions']] == expected_ids
        actions, _ = ns['_vnf_build_action_list'](menu['choices'], [], [])
        rebuilt = ns['_vnf_build_interactions'](actions)
        assert [row['id'] for row in rebuilt] == expected_ids
        assert [row['choice_index'] for row in rebuilt] == list(range(1, len(survivors)+1))
        for index, row in enumerate(survivors, 1):
            assert menu['value_map'][index] == row['choice_index']
            assert ns['_vnf_runtime']._vnf_choice_pre_sets[index] == [('value',row['choice_index'])]
            assert menu['pre_sets'][index] == (('value', row['choice_index']),)
