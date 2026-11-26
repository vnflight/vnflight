"""A public row cannot manufacture historical binding proof by walking later."""
from types import SimpleNamespace as NS

import pytest

from test_action_binding_revision import surface
from vnflight import handlers
from vnflight.client import BridgeClient


def without_raw_ref(e, source='button'):
    def project(rows):
        return [dict({key:value for key,value in row.items() if key!='_raw_ref'},
                     source=source) for row in rows]
    e.ns['_vnf_alias_providers'].append((50,project))
    e.publish()
    return e.p.bridge.get_state()['game_state']['interactions'][0]


def assert_unproven(result, e, effects):
    assert result['success'] is False and result['reason']=='binding_unproven'
    assert 'not executed' in result['error'] and 'binding support' in result['error']
    assert effects==[]
    assert e.ns['_vnf_runtime']._vnf_native_action_queue is None
    assert e.ns['_vnf_runtime']._vnf_button_observation_target is None


def test_actual_alias_projection_public_number_never_rebinds_later_action():
    # A provider that drops _raw_ref moves binding
    # authority, so its output is rejected; the published row keeps its
    # historical binding and the later action change is refused.
    e,sdk,root,use,effects=surface()
    row=without_raw_ref(e)
    assert row['source']=='button' and row['index']==1 and row['binding_revision']>0
    client=BridgeClient('http://127.0.0.1:1')
    def get(path,**kw):
        state=e.p.bridge.get_state()
        return 200,{'/state':state,'/screen':{'screen':state['screen']},
            '/pending':{'pending':state['pending_request']},
            '/game-state':{'game_state':state['game_state']}}[path]
    client._get=get
    outcomes=[]
    def post(path,command,**kw):
        result=e.ns['_vnf_cmd_act']('act',dict(command['args'],nonce=command['nonce']))
        outcomes.append(result)
        e.ns['_vnf_execute_native_action_once']()
        return 200,dict(command_result=dict(type='command_result',command='act',
            nonce=command['nonce'],execution_pending=False,**result))
    client._post=post
    ctx=handlers.HandlerContext(client=client)
    shown=handlers.handle_state(ctx,{'brief':False})
    assert 'Use' in handlers.render_tool_result_text(shown)
    root.child.action=sdk.Function(use,'Herb')
    result=handlers.handle_act(ctx,{'target':'1','wait':False})
    assert len(outcomes)==1
    final=[ev for ev in e.p.events if ev.get('type')=='command_result'][-1]
    assert final['success'] is False and final['reason']=='binding_changed'
    assert effects==[]


@pytest.mark.parametrize('source',['button','screen','other',None])
def test_alias_source_variants_cannot_enter_fresh_walker_fallback(source):
    e,sdk,root,use,effects=surface();row=without_raw_ref(e,source)
    root.child.action=sdk.Function(use,'Herb')
    result=e.ns['_vnf_cmd_act']('act',dict(id=row['id'],nonce='missing-history'))
    e.ns['_vnf_execute_native_action_once']()
    # The provider's output is rejected (invalid source, or dropping
    # _raw_ref moves binding authority), preserving the
    # original historical button row.
    assert row['source']=='button' and row['binding_revision']>0
    assert result is None and effects==[]
    receipt=[ev for ev in e.p.events if ev.get('type')=='command_result'][-1]
    assert receipt['success'] is False and receipt['reason']=='binding_changed'


@pytest.mark.parametrize('change',['choice_index','disabled','swap_raw_ref','display_label'])
def test_an_alias_provider_cannot_move_binding_authority(change):
    # Providers ran after the binding guard and could
    # rewrite a row's binding fields; such output is now rejected whole.
    e,sdk,root,use,effects=surface()
    before=e.p.bridge.get_state()['game_state']['interactions'][0]
    def project(rows):
        rows=[dict(row) for row in rows]
        if change=='choice_index':rows[0]['choice_index']=7
        elif change=='disabled':rows[0]['disabled']=not rows[0].get('disabled')
        elif change=='swap_raw_ref':rows[0]['_raw_ref']=tuple(rows[0]['_raw_ref'][:4])+(object(),)
        else:rows[0]['display_label']='Something else'
        rows[0]['aliases']=['marker']
        return rows
    e.ns['_vnf_alias_providers'].append((50,project))
    e.publish()
    row=e.p.bridge.get_state()['game_state']['interactions'][0]
    assert row['display_label']==before['display_label'] and 'marker' not in row.get('aliases',[])
    assert row.get('choice_index')==before.get('choice_index') and row.get('disabled')==before.get('disabled')


def test_an_alias_provider_may_add_aliases():
    e,sdk,root,use,effects=surface()
    def project(rows):
        return [dict(row,aliases=list(row.get('aliases') or [])+['marker']) for row in rows]
    e.ns['_vnf_alias_providers'].append((50,project))
    e.publish()
    assert 'marker' in e.p.bridge.get_state()['game_state']['interactions'][0]['aliases']
    e.act(e.ns['_vnf_runtime']._vnf_current_interactions[0]['id'])
    assert effects==['Potion']


@pytest.mark.parametrize('gap',['no_revision','boolean_revision','zero_revision','negative_revision','no_map','map_mismatch',
    'timeline_mismatch','no_locator','legacy_raw_ref','replaced_locator'])
def test_each_required_historical_component_is_enforced(gap):
    e,sdk,root,use,effects=surface();ns=e.ns;runtime=ns['_vnf_runtime']
    row=runtime._vnf_current_interactions[0];iid=row['id']
    raw=runtime._vnf_interaction_raw_refs[iid];record=runtime.action_binding_rows[iid]
    if gap=='no_revision':row.pop('binding_revision')
    elif gap=='boolean_revision':row['binding_revision']=True
    elif gap=='zero_revision':row['binding_revision']=0
    elif gap=='negative_revision':row['binding_revision']=-1
    elif gap=='no_map':runtime.action_binding_rows={}
    elif gap=='map_mismatch':runtime.action_binding_rows[iid]=(record[0]+1,)+record[1:]
    elif gap=='timeline_mismatch':runtime.action_binding_rows[iid]=(record[0],record[1]-1,record[2])
    elif gap=='no_locator':runtime._vnf_interaction_raw_refs[iid]=raw[:4]+(None,)
    elif gap=='legacy_raw_ref':runtime._vnf_interaction_raw_refs[iid]=raw[:4]
    else:runtime._vnf_interaction_raw_refs[iid]=raw[:4]+(tuple(list(raw[4])),)
    result=ns['_vnf_cmd_act']('act',dict(id=iid,nonce='missing-history'))
    assert_unproven(result,e,effects)


def test_unchanged_published_button_keeps_native_dispatch():
    e,_,_,_,effects=surface()
    e.act(e.ns['_vnf_runtime']._vnf_current_interactions[0]['id'])
    assert effects==['Potion']


def test_a_late_observation_setup_fault_never_clicks_after_the_failure_receipt():
    # The observation target was armed before the
    # outline/delay helpers; if one raised, the handler's failure receipt
    # went out and the armed observation still clicked and reported success.
    e,sdk,root,use,effects=surface()
    player=e.ns['vnf_player']
    player.observation_delay_clicks=True
    player.allow_user_override=True
    def broken_delay(label):
        raise RuntimeError('delay helper failed')
    e.ns['_vnf_button_observation_delay']=broken_delay
    e.ns['_vnf_show_button_outline']=lambda *args: True
    iid=e.ns['_vnf_runtime']._vnf_current_interactions[0]['id']
    with pytest.raises(RuntimeError):
        e.ns['_vnf_cmd_act']('act',dict(id=iid,nonce='late-fault'))
    assert e.ns['_vnf_runtime']._vnf_button_observation_target is None
    assert effects==[]
