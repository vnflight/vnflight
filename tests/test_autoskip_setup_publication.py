"""Adapter setup belongs to explicit acts, never a bare automatic return."""
import pytest

from test_autoskip_handover import pipeline
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('refused', [False, True])
def test_action_transform_setup_belongs_to_the_validated_choice(refused):
    p = pipeline()
    ns = p.ns
    ns['vnf_player'].auto_skip_single_choice = False
    ns['renpy'].store.owned_attitude = 'before'

    def transform(rows, context):
        for row in rows:
            if row['source'] == 'choice':
                row['pre_set'] = [('owned_attitude', 'selected')]
        return rows

    ns['_vnf_action_transforms'].append((50, transform))

    def native(items):
        p.render()
        p.screens['nvl'].children[0].sensitive = not refused
        req = ns['_vnf_request']
        req.action_nonce, req.obs_target = 'transformed-setup', 1
        ns['_vnf_finish_observation']()
        assert ns['renpy'].store.owned_attitude == ('before' if refused else 'selected')
        assert p.ends == ([] if refused else [0])
        return 0

    p.run(native)


@pytest.mark.parametrize('raw', [False, True])
@pytest.mark.parametrize('setup', ['none', 'empty', 'other', 'pre_sets', 'pre_resolve', 'both'])
def test_complete_wrapper_publishes_single_choice_needing_setup(raw, setup):
    p = pipeline()
    ns = p.ns
    ns.update(load_shim_functions('_vnf_apply_menu_augmenters', namespace=ns))
    ns['renpy'].store.owned_attitude = 'before'
    ns['vnf_player'].pre_resolve_enabled = True
    ns['_vnf_raw_menu_items'][0] = []
    needs_setup = setup in ('pre_sets', 'pre_resolve', 'both')

    def augment(ctx):
        if setup in ('pre_sets', 'both'):
            ctx['pre_sets'][1] = [('owned_attitude', 'selected')]
        if setup in ('pre_resolve', 'both'):
            ctx['pre_resolve_steps'][1] = [{'type': 'wait', 'duration': 0.1}]
        if setup == 'empty':
            ctx['pre_sets'][1] = []
            ctx['pre_resolve_steps'][1] = []
        if setup == 'other':
            # Metadata for a removed/unselectable row cannot block the sole
            # ordinary continuation that remains in the actual value map.
            ctx['pre_sets'][2] = [('owned_attitude', 'unselected')]
        return ctx

    ns['_vnf_menu_augmenters'][:] = [(50, augment)]

    def native(items):
        if raw:
            # A custom renderer's call_screen records this owner before draw;
            # equal raw values alone cannot claim an unrelated screen's row.
            menu = ns['_vnf_current_menu_context'][0] or ns['_vnf_autoskip'].resolve_menu
            menu['frame']['called_screen'] = dict(
                screen='nvl', layer='screens')
        p.render()
        p.env['now'] = 100.0
        ns['_vnf_periodic_auto_resolve']()
        if needs_setup:
            assert not p.ends
            assert ns['_vnf_autoskip'].resolve_value is None
            assert p.bridge.pending_request['type'] == 'choice_request'
            assert ns['_vnf_request'].value_map == {1: 0}
            if setup in ('pre_sets', 'both'):
                assert ns['_vnf_runtime']._vnf_choice_pre_sets[1] == [
                    ('owned_attitude', 'selected')]
            if setup in ('pre_resolve', 'both'):
                assert ns['_vnf_runtime']._vnf_choice_pre_resolve_steps[1] == [
                    {'type': 'wait', 'duration': 0.1}]
        else:
            assert p.ends == [0]
        assert ns['renpy'].store.owned_attitude == 'before'
        # Controlled native return stands for a later viewer choice. It also
        # exercises the real wrapper's one matching completion event.
        return 0

    assert p.run(native, raw=raw) == 0
    types = [e['type'] for e in p.events]
    assert types.count('choice_request') == int(needs_setup)
    assert types.count('choice_resolved') == int(needs_setup)
    assert types.count('auto_skipped') == int(not needs_setup)
