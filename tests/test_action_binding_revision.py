"""Published binding revisions survive only proven selected-action continuity."""
import copy

import pytest
from hypothesis import given, settings, strategies as st

from sdk_action_bindings import install
from test_modal_reachability import engine
from test_covered_menu_projection import context_for
from test_tooltip_widget_identity import composite_source
from vnflight import handlers
from vnflight.client import BridgeClient
from vnflight.decision import interaction_fingerprint
from vnflight.shim_schema import shim_payload_error


def surface():
    e = engine(); sdk = install(e.ns)
    effects = []
    def use(item): effects.append(item)
    root = e.add('inventory', label='Use')
    root.child.action = sdk.Function(use, 'Potion')
    composite_source(root.child, ('owned-revision.rpy', 10))
    e.publish()
    return e, sdk, root, use, effects


def current(e):
    return e.p.bridge.get_state()['game_state']['interactions'][0]


@pytest.mark.parametrize('mutate', [False,True])
def test_public_old_state_rebind_rescrape_act_refuses_then_new_state_can_act(mutate):
    e,sdk,root,use,effects = surface()
    old = copy.deepcopy(e.p.bridge.get_state())
    assert 'binding_revision' not in old['game_state']['screen_buttons'][0]
    assert old['game_state']['interactions'][0]['binding_revision'] > 0
    target='1'
    client = BridgeClient('http://127.0.0.1:1')
    def get(path,**kw):
        state=e.p.bridge.get_state()
        return 200, {'/state':state, '/screen':{'screen':state['screen']},
            '/pending':{'pending':state['pending_request']},
            '/game-state':{'game_state':state['game_state']}}[path]
    client._get=get
    ctx = handlers.HandlerContext(client=client)
    handlers.handle_state(ctx, {'brief':False})
    if mutate: root.child.action.args = ('Herb',)
    else: root.child.action = sdk.Function(use, 'Herb')
    e.publish()
    live = e.p.bridge.get_state()
    assert old['game_state']['interactions'][0]['id'] == current(e)['id']
    assert old['game_state']['interactions'][0]['binding_revision'] != current(e)['binding_revision']
    sent=[]
    def post(path, command, **kw):
        sent.append(command)
        result=e.ns['_vnf_cmd_act']('act',dict(command['args'],nonce=command['nonce']))
        assert not result or result.get('success') is not False, result
        return 200,dict(ok=True,success=True,action_id=1,transaction_state='accepted',pending=True)
    client._post=post
    refused=handlers.handle_act(ctx, {'target':target,'wait':False})
    assert refused.get('error') or refused.get('ok') is False, refused
    assert sent == [] and effects == []
    # Direct stale-wire caller cannot bypass the public client's check.
    result=e.ns['_vnf_cmd_act']('act',dict(id=current(e)['id'],
        expected_interaction=interaction_fingerprint(old['game_state']['interactions'][0])))
    assert result['reason']=='stale_interaction'
    handlers.handle_state(ctx, {'brief':False})
    accepted=handlers.handle_act(ctx, {'target':target,'wait':False})
    assert accepted.get('ok') and len(sent)==1, accepted
    e.ns['_vnf_execute_native_action_once']()
    assert effects == ['Herb']


def test_auxiliary_build_does_not_allocate_or_rebind_and_retirement_is_not_aba():
    e,sdk,root,use,_=surface(); ns=e.ns
    original=current(e)['binding_revision']; runtime=ns['_vnf_runtime']
    prior_rows=runtime.action_binding_rows; serial=runtime.action_binding_serial
    def preview():
        locator=ns['_vnf_button_locator'](root.child,'inventory')
        actions=[dict(source='button',label='Use',screen='inventory',actions=['Function'],
            _displayable=root.child,_action_obj=root.child.action,_native_locator=locator)]
        return ns['_vnf_build_interactions'](actions,set_global=False)[0]
    assert preview()['binding_revision']==original
    root.child.action=sdk.Function(use,'Herb')
    assert 'binding_revision' not in preview()
    assert runtime.action_binding_rows is prior_rows and runtime.action_binding_serial==serial
    # An alias provider carrying an old public row cannot supply authority.
    ns['_vnf_alias_providers'].append((50,lambda rows:[dict(row,binding_revision=original) for row in rows]))
    assert 'binding_revision' not in preview()
    assert runtime.action_binding_rows is prior_rows and runtime.action_binding_serial==serial
    invalid=[dict(id='inventory:Use',source='button',binding_revision=original,
                  _raw_ref=(root.child,root.child.action,'Use','inventory',None))]
    ns['_vnf_bind_interaction_revisions'](invalid,False)
    assert 'binding_revision' not in invalid[0]
    e.publish(); changed=current(e)['binding_revision']
    root.child.action=sdk.Function(use,'Potion'); e.publish()
    assert current(e)['binding_revision']>changed>original
    ns['_vnf_build_interactions']([])
    e.publish(); reopened=current(e)['binding_revision']
    assert reopened>changed
    runtime.timeline_serial+=1; e.publish()
    assert current(e)['binding_revision']>reopened


def test_stable_scrape_binding_only_change_reaches_bridge_without_new_story_event():
    from screen_snapshot_helpers import snapshot_pipeline, Container, Button
    f=snapshot_pipeline();sdk=install(f.ns)
    def use(item): pass
    widget=Button('Use',sdk.Function(use,'Potion'))
    composite_source(widget,('owned-revision.rpy',10))
    root=Container(widget);root.modal=False
    f.p.screens['inventory']=root
    for _ in range(3): f.ns['_vnf_scrape_visible_screens'](force=False)
    old=f.p.bridge.get_state()['game_state']['interactions'][0]
    widget.action=sdk.Function(use,'Herb')
    start=len(f.wire)
    f.ns['_vnf_scrape_visible_screens'](force=False)
    new=f.p.bridge.get_state()['game_state']['interactions'][0]
    assert new['binding_revision']>old['binding_revision']
    assert [event['type'] for event in f.wire[start:]]==['game_state']
    published=f.wire[start]['interactions'][0]
    assert published['id']==old['id']==new['id']
    assert published['binding_revision']==new['binding_revision']
    serial=f.ns['_vnf_runtime'].action_binding_serial
    start=len(f.wire)
    # The single canonical surface already carries the minted revision into
    # both publication and scan evidence. It needs no second refinement event;
    # unchanged scans must stay quiet with that same published authority.
    f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.wire[start:]==[]
    assert f.p.bridge.get_state()['game_state']['interactions'][0]==new
    start=len(f.wire)
    for _ in range(4): f.ns['_vnf_scrape_visible_screens'](force=False)
    assert f.wire[start:]==[] and f.ns['_vnf_runtime'].action_binding_serial==serial


@settings(max_examples=25, deadline=None)
@given(st.lists(st.sampled_from(['same','other','mutate','remove','timeline']),min_size=1,max_size=12))
def test_generated_revision_continuity_and_retirement(events):
    e,sdk,root,use,_=surface(); prior=current(e)['binding_revision']; item='Potion'
    for event in events:
        previous_item=item
        if event=='other': item='Herb' if item=='Potion' else 'Potion'
        if event=='mutate':
            item='Herb' if item=='Potion' else 'Potion'; root.child.action.args=(item,)
        else: root.child.action=sdk.Function(use,item)
        if event=='remove': e.ns['_vnf_build_interactions']([])
        if event=='timeline': e.ns['_vnf_runtime'].timeline_serial+=1
        e.publish(); revision=current(e)['binding_revision']
        if item==previous_item and event not in ('remove','timeline'): assert revision==prior
        else: assert revision>prior
        prior=revision


@pytest.mark.parametrize('value',[True,False,0,-1,'1',None,{},[]])
def test_binding_revision_wire_contract_rejects_malformed(value):
    assert shim_payload_error({'type':'game_state','interactions':[{'binding_revision':value}]})
    assert shim_payload_error({'type':'game_state','interactions':[{'binding_revision':1}]}) is None
