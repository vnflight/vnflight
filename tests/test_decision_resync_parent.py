from types import SimpleNamespace as NS
from test_shim_static import load_shim_functions
from vnflight.action_surface import request_decision_id

def _resume_ns(menu):
    published = []
    rt = NS(_vnf_menu_wrapper_active=True, timeline_serial=3, active_menu_serial=7,
            suspended_menus=[], _vnf_current_interactions=[], _vnf_choice_pre_sets={},
            _vnf_choice_pre_resolve_steps={}, _vnf_pipeline_shared={})
    ctx_obj = object()
    outer = dict(wrapper_active=True, context=ctx_obj, serial=7, menu=menu, autoskip={},
                 shim_resolved=False, pipeline_shared={},
                 surface=dict(interactions=[], aliases={}, raw_refs={}, decision_points={},
                              binding_rows=None))
    rt.suspended_menus.append((outer, 3))
    cur = [None]
    ns = load_shim_functions('_vnf_resume_parent_menu', '_vnf_act_decision_is_current', namespace={
        'vnf_player': NS(enabled=True, allow_user_override=True),
        '_vnf_runtime': rt,
        '_vnf_observe_rollback_resume': lambda: None,
        'renpy': NS(game=NS(context=lambda: ctx_obj)),
        '_vnf_autoskip': NS(__dict__={}),
        '_vnf_shim_resolved_flag': [False],
        '_vnf_publish_request': lambda t, **kw: (published.append(kw), 'resumed-3')[1],
        '_vnf_current_menu_context': cur,
        '_vnf_set_active_choice_request': lambda *a, **k: None,
        '_vnf_request': NS(request_id='resumed-3'),
    })
    ns['_vnf_publish_request'] = lambda t, **kw: (published.append(kw), 'resumed-3')[1]
    ns['_vnf_set_active_choice_request'] = lambda *a, **k: None
    ns['_vnf_observe_rollback_resume'] = lambda: None
    return ns, published, cur


def test_resumed_parent_after_resync_has_new_decision():
    # State left by _vnf_cmd_resync (vnflight.rpy:7155-7157) on the parent menu.
    menu = {'req_kwargs': {'choices': []}, 'value_map': {1: 'a'}, 'choices': [],
            'req_id': 'resync-2', 'reissue_root_request_id': 'orig-1', 'wrapper_req': [None]}
    ns, published, cur = _resume_ns(menu)
    ns['_vnf_resume_parent_menu']()
    # The bridge sees the resumed request without reissue fields: its own id.
    bridge_request = dict(published[0], id='resumed-3')
    bridge_decision = {'timeline_serial': 3, 'request_id': request_decision_id(bridge_request)}
    print('bridge decision request_id', bridge_decision['request_id'],
          '| shim menu root', cur[0].get('reissue_root_request_id'), 'req_id', cur[0]['req_id'])
    ok = ns['_vnf_act_decision_is_current'](bridge_decision, {'source': 'choice'})
    print('shim accepts fresh decision on resumed parent:', ok)
    assert ok is True
    assert not ns["_vnf_act_decision_is_current"]({"timeline_serial": 3, "request_id": "orig-1"}, {"source": "choice"})


def test_resumed_parent_without_prior_resync_is_fine():
    menu = {'req_kwargs': {'choices': []}, 'value_map': {1: 'a'}, 'choices': [],
            'req_id': 'orig-1', 'wrapper_req': [None]}
    ns, published, cur = _resume_ns(menu)
    ns['_vnf_resume_parent_menu']()
    assert ns['_vnf_act_decision_is_current']({'timeline_serial': 3, 'request_id': 'resumed-3'},
                                              {'source': 'choice'})
    assert not ns['_vnf_act_decision_is_current']({'timeline_serial': 3, 'request_id': 'orig-1'},
                                                  {'source': 'choice'})




def test_bridge_reads_the_shim_logical_id_without_rederiving_it():
    assert request_decision_id(dict(id="wire", logical_request_id="logical",
                                   reissue_root_request_id="obsolete")) == "logical"


def test_shim_and_package_agree_on_request_ownership():
    from vnflight.decision import DecisionRef, decision_still_valid, decision_target_key
    import itertools
    for source, kind, request, serial in itertools.product(
            ["choice", "button", "screen"], ["choice", "button"], ["old", "new"], [1, 2]):
        row = dict(id="row", source=source, type=kind)
        original = dict(instance_id="i", reset_generation=0, epoch=0,
                        timeline_serial=1, request_id="old",
                        target_occurrences={decision_target_key(row): 1})
        current = dict(original, timeline_serial=serial, request_id=request)
        ns = load_shim_functions("_vnf_act_decision_is_current", namespace={
            "_vnf_runtime": NS(timeline_serial=serial),
            "_vnf_current_menu_context": [{"req_id": request, "logical_request_id": request}],
            "_vnf_request": NS(request_id=request)})
        assert ns["_vnf_act_decision_is_current"](original, row) == decision_still_valid(
            DecisionRef.from_binding(original, target=row), current, interactions=[row])


def test_resumed_parent_republishes_parent_extras_not_child_controls():
    menu = {'req_kwargs': {'choices': [], 'interactions': [], 'screen_buttons': []},
            'value_map': {1: 'a'}, 'choices': [], 'req_id': 'parent', 'wrapper_req': [None]}
    ns, published, current = _resume_ns(menu)
    rt = ns['_vnf_runtime']
    outer, serial = rt.suspended_menus[0]
    outer['surface']['interactions'] = [dict(id='parent-key', source='input', type='key',
                                             display_label='Key i')]
    rt._vnf_current_interactions = [dict(id='child-key', source='input', type='key')]
    ns['_vnf_resume_parent_menu']()
    assert [row['id'] for row in published[0]['interactions']] == ['parent-key']
    assert [row['id'] for row in published[0]['screen_buttons']] == ['parent-key']


def test_one_helper_moves_every_holder_of_a_menus_request_id():
    """Resync, parent resume and the visibility republish each moved a
    different subset of these."""
    holder = ['old-1']
    scope = NS(request_id='old-1', logical_id='old-1')
    menu = {'req_id': 'old-1', 'logical_request_id': 'old-1', 'wrapper_req': holder, 'scope': scope}
    adopt = load_shim_functions('_vnf_menu_adopt_request', namespace={})['_vnf_menu_adopt_request']
    adopt(menu, 'reissued-2', 'old-1')  # A reissue keeps its logical root.
    assert (menu['req_id'], menu['logical_request_id'], holder[0]) == ('reissued-2', 'old-1', 'reissued-2')
    assert (scope.request_id, scope.logical_id) == ('reissued-2', 'old-1')
    adopt(menu, 'fresh-3')  # A fresh publication is its own root.
    assert (menu['logical_request_id'], holder[0], scope.logical_id) == ('fresh-3', 'fresh-3', 'fresh-3')
