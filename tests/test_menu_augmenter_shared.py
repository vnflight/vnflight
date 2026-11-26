"""The real menu wrapper commits observer facts without accepting row edits."""
import pytest

from test_autoskip_handover import pipeline
from test_shim_static import exec_shim_nodes, shim_nodes


def menu_pipeline():
    p = pipeline()
    exec_shim_nodes(shim_nodes('_vnf_apply_menu_augmenters'), p.ns)
    p.ns['vnf_player'].auto_skip_single_choice = False
    p.ns['_vnf_raw_menu_items'][0] = [('Continue', True, 0)]
    return p


@pytest.mark.parametrize('row_edit', ['none', 'valid', 'malformed'])
def test_none_augmenter_keeps_shared_facts_for_later_adapter_stages(row_edit):
    p = menu_pipeline()
    seen = []

    def observer(ctx):
        ctx['shared'].update(attitude_vals={'friendly'}, class_action_vals={'force'})
        if row_edit == 'valid':
            ctx['choices'][0]['label'] = 'Uncommitted row'
        elif row_edit == 'malformed':
            ctx['choices'][:] = [None]
            ctx['value_map'].clear()
        return None

    def later(ctx):
        seen.append(dict(ctx['shared']))
        assert ctx['choices'][0]['label'] == 'Continue'
        assert ctx['value_map'] == {1: 0}

    def transform(rows, context):
        seen.append(dict(context['shared']))
        return rows

    p.ns['_vnf_menu_augmenters'][:] = [(10, observer), (20, later)]
    p.ns['_vnf_action_transforms'].append((99, transform))

    def native(items):
        assert p.ns['_vnf_request'].value_map == {1: 0}
        assert p.bridge.pending_request['choices'] == [dict(id='1', label='Continue')]
        return 0

    p.run(native)
    assert len(seen) >= 2
    assert all(row == dict(attitude_vals={'friendly'}, class_action_vals={'force'}) for row in seen)


@pytest.mark.parametrize('outcome', ['invalid_shared', 'invalid_result', 'exception'])
def test_invalid_or_failed_augmenter_cannot_replace_committed_shared_state(outcome):
    p = menu_pipeline()

    def first(ctx):
        ctx['shared']['known'] = ['original']

    def rejected(ctx):
        ctx['shared']['known'].append('uncommitted')
        if outcome == 'invalid_shared':
            ctx['shared'] = []
            return None
        if outcome == 'invalid_result':
            ctx['choices'][:] = [None]
            return ctx
        raise ValueError('owned failure')

    p.ns['_vnf_menu_augmenters'][:] = [(10, first), (20, rejected)]
    p.run(lambda items: 0)
    assert p.ns['_vnf_runtime']._vnf_pipeline_shared == {'known': ['original']}
