"""Native outcomes independently verify transformed and scraped choice bindings."""
import pytest

from test_autoskip_handover import Button, ChoiceReturn
from test_modal_reachability import engine
from test_own_modal_choice_publication import install_scraper
from test_shim_static import exec_shim_nodes, shim_nodes
from vnflight.format import build_state_data, format_state_text


def menu_engine(labels=('North', 'Locked (disabled)', 'South', 'West')):
    e = engine()
    e.scrape = install_scraper(e)
    exec_shim_nodes(shim_nodes('_vnf_disabled_choice_is_rendered', '_vnf_unwrap_choice_value'), e.ns)
    e.ns['vnf_player'].auto_skip_single_choice = False
    actions = [ChoiceReturn(value) for value in (11, 22, 33, 44)[:len(labels)]]
    for action, label in zip(actions, labels):
        action.label, action.location = label, e.p.contexts[-1].current
        if label.startswith('Locked'):
            action.get_sensitive = lambda: False  # The engine disables it.
    e.ns['renpy'].exports.is_sensitive = lambda action: getattr(action, 'get_sensitive', lambda: True)()
    e.items = list(zip(labels, actions))
    def begin(index):
        e.ns['_vnf_request'].obs_target = index
        return 0
    e.ns['_vnf_begin_observation'] = begin  # controlled pacing IO only
    return e


def draw(e, order=None):
    root = e.add('owned_choice', modal=True)
    items = e.items if order is None else [e.items[i] for i in order]
    # An insensitive action draws an insensitive button, as Button.per_interact does.
    root.children = [Button(label, action, sensitive=action.get_sensitive()) for label, action in items]
    root.child = root.children[-1]
    return root


def public_controls(e):
    return format_state_text(build_state_data(e.p.bridge.get_state()), fmt='json')['controls']


@pytest.mark.parametrize('change', ['reenable', 'replace', 'borrow', 'copy'])
def test_real_wrapper_rejects_manufactured_or_duplicated_choice_bindings(change):
    e = menu_engine()
    def transform(rows, context):
        rows = list(rows)
        north = next((row for row in rows if row['source'] == 'choice' and row['label'] == 'North'), None)
        south = next((row for row in rows if row['source'] == 'choice' and row['label'] == 'South'), None)
        if change == 'reenable':
            next(row for row in rows if row['label'] == 'Locked (disabled)')['disabled'] = False
        elif change == 'replace' and south is not None:
            rows[rows.index(south)] = dict(source='choice', label='Intruder',
                index=2, choice_value_index=south['choice_value_index'], actions=[])
        elif change == 'borrow' and south is not None and north is not None:
            north['choice_value_index'] = south['choice_value_index']
            south['hidden'] = True
        elif change == 'copy' and south is not None:
            rows.append(dict(south, label='Copied South'))
        return rows
    e.ns['_vnf_action_transforms'].append((99, transform))
    target = dict(reenable='Locked (disabled)', replace='Intruder', borrow='North', copy='Copied South')[change]

    def native(items):
        draw(e, [3, 2, 1, 0])
        bad_id = None
        for scrape in (False, True):
            if scrape:
                e.scrape()
            rows = e.ns['_vnf_runtime']._vnf_current_interactions
            bad = next((row for row in rows if row['source'] == 'choice'
                        and row['display_label'] == target), None)
            if bad is not None:
                assert bad['disabled'] and bad['index'] is None, (scrape, bad)
                assert bad['choice_index'] is None
                bad_id = bad['id']
                assert not any(row['label'] == target for row in public_controls(e))
                e.ns['_vnf_cmd_act']('act', dict(id=bad_id, nonce='wrong-target'))
                e.ns['_vnf_finish_observation']()
            assert bad_id is not None
            # A visible native button may survive after the invalid logical
            # row disappears. It must retain its own action, never the key
            # borrowed by the rejected transform.
            for row in rows:
                if row['source'] == 'button' and row['display_label'] == target:
                    ref = e.ns['_vnf_runtime']._vnf_interaction_raw_refs[row['id']]
                    assert ref[1] is dict(e.items)[target]
            assert e.p.ends == []
        good = next(row for row in public_controls(e) if row['label'] == 'West')
        selected = next(row for row in e.ns['_vnf_runtime']._vnf_current_interactions
                        if row['display_label'] == good['label'])
        e.ns['_vnf_cmd_act']('act', dict(id=selected['id'], nonce='right-target'))
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [44]  # Native oracle; unrelated to transformed indices.
        return 44

    assert e.ns['_vnf_make_menu_wrapper'](native)(e.items) == 44


@pytest.mark.parametrize('target,expected', [('West', 44), ('South', 33)])
def test_sparse_keys_hidden_rows_and_reordered_widgets_keep_native_targets(target, expected):
    e = menu_engine()
    exec_shim_nodes(shim_nodes('_vnf_apply_menu_augmenters'), e.ns)
    e.ns['_vnf_raw_menu_items'][0] = []
    def augment(ctx):
        remap = {1: 7, 2: 31, 3: 99}
        ctx['value_map'] = {remap[key]: value for key, value in ctx['value_map'].items()}
        for row in ctx['choices']:
            if row['index'] is not None:
                row['index'] = remap[row['index']]
        ctx['next_idx'] = 100
        return ctx
    e.ns['_vnf_menu_augmenters'][:] = [(50, augment)]
    def transform(rows, context):
        for row in rows:
            if row['label'] == 'North':
                row['hidden'] = True
        return sorted(rows, key=lambda row: row['label'], reverse=True)
    e.ns['_vnf_action_transforms'].append((99, transform))

    def native(items):
        assert e.ns['_vnf_request'].value_map == {1: 44, 2: 33}
        initial = e.ns['_vnf_runtime']._vnf_current_interactions
        assert [(row['display_label'], row['choice_index']) for row in initial if not row['disabled']] == [
            ('West', 1), ('South', 2)]
        draw(e, [1, 2, 0, 3])
        e.scrape()
        controls = public_controls(e)
        assert [row['label'] for row in controls] == ['West', 'South']
        selected = next(row for row in e.ns['_vnf_runtime']._vnf_current_interactions
                        if row['display_label'] == target)
        e.ns['_vnf_cmd_act']('act', dict(id=selected['id'], nonce='sparse-key'))
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [expected]
        return expected

    assert e.ns['_vnf_make_menu_wrapper'](native)(e.items) == expected


def test_unbound_scraped_label_cannot_borrow_a_sparse_value_map_key():
    e = menu_engine(('North', 'South'))
    exec_shim_nodes(shim_nodes('_vnf_apply_menu_augmenters'), e.ns)
    e.ns['_vnf_raw_menu_items'][0] = []
    def augment(ctx):
        ctx['value_map'] = {7: 11, 3: 22}
        ctx['choices'][0]['index'], ctx['choices'][1]['index'] = 7, 3
        ctx['next_idx'] = 8
        return ctx
    e.ns['_vnf_menu_augmenters'][:] = [(50, augment)]
    transforms = list(e.ns['_vnf_action_transforms'])
    e.ns['_vnf_action_transforms'][:] = []
    def screen_transform(screens):
        for screen in screens:
            screen['buttons'].append(dict(label='Unbound', screen=screen['_tag'],
                actions=['ChoiceReturn']))
        return screens
    e.ns['_vnf_screen_transforms'].append((99, screen_transform))

    def native(items):
        assert e.ns['_vnf_request'].value_map == {7: 11, 3: 22}
        e.ns['_vnf_action_transforms'][:] = transforms
        draw(e)
        e.scrape()
        assert [row['label'] for row in public_controls(e)] == ['North', 'South']
        e.ns['_vnf_cmd_act']('act', dict(id='Unbound', nonce='unbound'))
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == []
        return 11

    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


def test_disabled_transform_row_has_no_live_key_after_visibility_renumber():
    e = menu_engine(('North', 'South', 'West'))
    exec_shim_nodes(shim_nodes('_vnf_periodic_vis_check'), e.ns)
    e.ns['vnf_player'].filter_hidden_choices = True
    e.ns['vnf_player'].vis_check_filter = None
    def transform(rows, context):
        for row in rows:
            if row['source'] == 'choice' and row['label'] == 'North': row['disabled'] = True
        return rows
    e.ns['_vnf_action_transforms'].append((29, transform))
    def native(items):
        draw(e, [0, 1])
        e.ns['_vnf_periodic_vis_check']()
        rows = e.ns['_vnf_runtime']._vnf_current_interactions
        north = next(row for row in rows if row['display_label'] == 'North')
        assert north['disabled'] and north.get('index') is None and north.get('choice_index') is None
        resolved, ambiguous = e.ns['_vnf_resolve_act_interaction'](dict(index=1))
        assert not ambiguous and resolved['display_label'] == 'South'
        return 22
    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


def test_visibility_republication_keeps_caption_out_of_request_only_numbering():
    from vnflight.format import build_wait_data, PresentedSurface
    e = menu_engine(('North', 'South', 'West'))
    e.items.insert(0, ('What now?', None))
    exec_shim_nodes(shim_nodes('_vnf_periodic_vis_check'), e.ns)
    e.ns['vnf_player'].filter_hidden_choices = True
    e.ns['vnf_player'].vis_check_filter = None

    def native(items):
        draw(e, [1, 3])  # Hide South without rebuilding the engine menu.
        e.ns['_vnf_periodic_vis_check']()
        pending = e.p.bridge.pending_request
        assert pending['full_items'][0] == dict(
            label='What now?', is_caption=True, is_disabled=False)
        assert not any(key.startswith('_native') for row in pending['full_items'] for key in row)
        surface = PresentedSurface(build_wait_data([], pending))
        rows = surface.pending['choices']
        assert [(row.get('index'), row['label']) for row in rows] == [
            (None, 'What now?'), (1, 'North'), (2, 'West')]
        return 11

    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


@pytest.mark.parametrize('target,expected_value', [('North', 11), ('South', 22), ('West', 33)])
@pytest.mark.parametrize('hide_all', [False, True])
def test_restored_hidden_choices_keep_original_native_actions(target, expected_value, hide_all):
    from test_visible_action_scrape import ShowIf
    e = menu_engine(('North', 'South', 'West'))
    exec_shim_nodes(shim_nodes('_vnf_periodic_vis_check'), e.ns)
    e.ns['vnf_player'].filter_hidden_choices = True
    e.ns['vnf_player'].vis_check_filter = None

    def native(items):
        root = draw(e)
        children = [ShowIf(True, button) for button in root.children]
        root.children, root.child = children, children[-1]
        menu = e.ns['_vnf_current_menu_context'][0]
        original = {row['display_label']: row['id'] for row in
                    e.ns['_vnf_runtime']._vnf_current_interactions
                    if row['source'] == 'choice'}
        frames = [(False, True, True)]
        if hide_all:
            frames.append((False, False, False))
        frames.append((True, True, True))
        native_values = dict(North=11, South=22, West=33)
        for phase, visible in enumerate(frames):
            for child, shown in zip(children, visible):
                child.condition = shown
            # Feed a different current non-choice surface each draw. Restoring
            # the original choices must not revive the previous extra control.
            runtime = e.ns['_vnf_runtime']
            extra = dict(id='help-%d' % phase, source='button', display_label='Help')
            runtime._vnf_current_interactions = [
                row for row in runtime._vnf_current_interactions
                if row['source'] == 'choice'] + [extra]
            assert e.ns['_vnf_update_menu_visibility'](menu)
            rows = e.p.bridge.pending_request['interactions']
            assert [row['id'] for row in rows if row['source'] != 'choice'] == [extra['id']]
            choices = [row for row in rows if row['source'] == 'choice']
            expected = [label for (label, _), shown in zip(items, visible) if shown]
            assert [(row['display_label'], row['id']) for row in choices] == [
                (label, original[label]) for label in expected]
            for row in choices:
                assert menu['value_map'][row['choice_index']] == native_values[row['display_label']]
        # Act immediately after publication, with no repairing scrape in between.
        e.ns['_vnf_cmd_act']('act', dict(id=original[target], nonce='restored-choice'))
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [expected_value]
        assert any(event.get('type') == 'command_result' and event.get('success') is True
                   and event.get('label') == target for event in e.p.events)
        return expected_value

    assert e.ns['_vnf_make_menu_wrapper'](native)(e.items) == expected_value


@pytest.mark.parametrize("order", [None, [0, 1]])
def test_first_visibility_pass_restores_choice_identity_and_setup(order):
    from test_visible_action_scrape import ShowIf

    e = menu_engine(("North", "South", "West"))
    ns = e.ns
    exec_shim_nodes(shim_nodes("_vnf_periodic_vis_check"), ns)
    ns["vnf_player"].filter_hidden_choices = True
    ns["vnf_player"].vis_check_filter = None
    ns["renpy"].end_interaction = e.p.ends.append

    def add_setup(rows, context):
        for row in rows:
            if row["source"] == "choice" and row["label"] == "North":
                row["pre_set"] = [("attitude", "polite")]
        return rows

    ns["_vnf_action_transforms"].append((29, add_setup))

    def native(items):
        root = draw(e, order)
        children = [ShowIf(True, button) for button in root.children]
        root.children, root.child = children, children[-1]
        menu = ns["_vnf_current_menu_context"][0]
        children[0].condition = False
        ns["_vnf_periodic_vis_check"]()
        assert menu["value_map"] == ({1: 22, 2: 33} if order is None else {1: 22})
        e.scrape()
        children[0].condition = True
        ns["_vnf_update_menu_visibility"](menu)
        e.scrape()
        assert menu["value_map"] == ({1: 11, 2: 22, 3: 33} if order is None else {1: 11, 2: 22})
        ns["_vnf_cmd_act"]("act", dict(id="1", nonce="restored"))
        ns["_vnf_finish_observation"]()
        if ns["_vnf_runtime"]._vnf_native_action_queue:
            ns["_vnf_execute_native_action_once"]()
        assert ns["renpy"].store.attitude == "polite"
        assert e.p.ends == [11]
        return 11

    assert ns["_vnf_make_menu_wrapper"](native)(e.items) == 11
