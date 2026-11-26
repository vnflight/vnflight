"""Observed text snapshots stay separate from legacy events and decisions."""
import copy
import json

import pytest
from hypothesis import given, settings, strategies as st

from screen_snapshot_helpers import snapshot_pipeline, Container, Text, Button, Return
from test_bridge_http import provisioned_bridge, _assign_slot
from test_session_runtime import running_bridge
from credential_helpers import provision
from test_back_ready_bridge import dispatch
from test_load_readiness_bridge import begin, ready
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.format import build_state_data, format_state_text, build_wait_data, format_wait_text
from vnflight.shim_schema import shim_payload_error


def rows(*texts):
    screen=Container(*(Text(text) for text in texts));screen.modal=False
    return screen


def tick(fixture, frames, *, force=True):
    fixture.p.screens.clear()
    fixture.p.screens.update({tag:rows(*texts) for tag,texts in frames.items()})
    start=len(fixture.wire)
    fixture.ns['_vnf_scrape_visible_screens'](force=force)
    return fixture.wire[start:]


def emitted_texts(events):
    return [event.get('texts') for event in events if event['type']=='screen_content']


def test_actual_producer_dedup_mixed_transform_empty_and_unchanged():
    f=snapshot_pipeline();f.say('Same')
    tick(f,{'say':['Same']})
    events=tick(f,{'say':['Same'],'owned':['Same','Novel']})
    assert emitted_texts(events)==[['Novel']]
    assert f.reader.screen()['snapshot_texts']==['Same','Novel','Same']
    assert f.reader.screen()['texts']==['Novel']
    raw=f.p.bridge.get_screen_response()
    assert 'snapshot_texts' not in raw['screen']
    assert 'snapshot_texts' not in f.p.bridge.current_game_state
    assert 'snapshot_texts' not in json.dumps(f.p.bridge.get_state())
    prior=copy.deepcopy(f.p.bridge.get_screen())
    events=tick(f,{'say':['Same'],'owned':['Same','Novel']})
    assert not emitted_texts(events)
    assert f.p.bridge.get_screen()==prior
    def transform(screens):
        for screen in screens:
            screen['texts']=[text.upper() for text in screen['texts']][::-1]
        return screens
    f.ns['_vnf_screen_transforms'][:]=[(50,transform)]
    tick(f,{'say':['Same'],'owned':['Same','Novel']})
    assert f.reader.screen()['snapshot_texts']==['NOVEL','SAME','SAME']
    events=tick(f,{})
    assert emitted_texts(events)==[[]]  # retire the separate current-screen cache
    assert f.reader.screen()['snapshot_texts']==[]
    assert f.p.bridge.get_screen()['texts']==[]
    tick(f,{'new':['Same']})
    assert f.reader.screen()['snapshot_texts']==['SAME']


def test_availability_changes_only_emit_existing_game_state_and_keep_transform_count():
    f=snapshot_pipeline();calls=[]
    f.ns['_vnf_screen_transforms'][:]=[(50,lambda screens:(calls.append(1) or screens))]
    tick(f,{'owned':['Same']})
    # Reach the ordinary stable/backoff branch without force.
    tick(f,{'owned':['Same']},force=False)
    tick(f,{'owned':['Same']},force=False)
    before=len(calls)
    f.ns['vnf_player'].scrape_screens=False
    events=tick(f,{'owned':['Same']},force=False)
    assert len(calls)==before+1
    assert [e['type'] for e in events]==['game_state']
    assert 'snapshot_texts' not in f.p.bridge.get_screen_response()
    assert 'snapshot_texts' not in f.reader.screen()
    f.ns['vnf_player'].scrape_screens=True
    events=tick(f,{'owned':['Same']},force=False)
    assert [e['type'] for e in events]==['game_state']
    assert f.reader.screen()['snapshot_texts']==['Same']
    f.p.env['unknown']=True
    before=len(calls);events=tick(f,{'owned':['Same']},force=False)
    assert len(calls)==before+1
    assert 'snapshot_texts' not in f.p.bridge.get_screen_response()
    assert not emitted_texts(events)
    f.p.env['unknown']=False
    events=tick(f,{},force=False)
    assert [e['type'] for e in events]==['screen_content','game_state']
    assert f.reader.screen()['snapshot_texts']==[]
    # Same confirmed empty frame keeps existing backoff semantics.
    assert tick(f,{},force=False)==[]


@settings(max_examples=12, deadline=None)
@given(st.lists(st.tuples(st.lists(st.sampled_from(['Same','Other','Third']),max_size=4),st.booleans()),min_size=1,max_size=10))
def test_independent_frame_sequence_model(frames):
    f=snapshot_pipeline();f.say('Same')
    for text_list, enabled in frames:
        f.ns['vnf_player'].scrape_screens=enabled
        tick(f,{'owned':text_list} if text_list else {})
        response=f.p.bridge.get_screen_response()
        if enabled:
            assert response['snapshot_texts']==text_list
            assert f.reader.screen()['snapshot_texts']==text_list
        else:
            assert 'snapshot_texts' not in response
        assert 'snapshot_texts' not in json.dumps(f.p.bridge.get_state())


@pytest.mark.parametrize('value',[None,False,'text',{},[1],['text',None]])
def test_invalid_present_snapshot_shape_rejected(value):
    assert shim_payload_error({'type':'game_state','snapshot_texts':value})
    assert shim_payload_error({'type':'load_ready','game_state':{'snapshot_texts':value}})


def test_explicit_empty_older_producer_and_defensive_copy_without_prior_screen():
    gs=GameState();original=['Current'];event={'type':'game_state','snapshot_texts':original}
    gs.push_event(event);original.append('Later mutation')
    client=BridgeClient('http://127.0.0.1:1')
    client._get=lambda *a,**kw:(200,gs.get_screen_response())
    assert client.screen()=={'snapshot_texts':['Current']}
    first=client.screen();first['snapshot_texts'].append('Caller mutation')
    assert client.screen()=={'snapshot_texts':['Current']}
    gs.push_event({'type':'game_state','snapshot_texts':[]})
    assert client.screen()=={'snapshot_texts':[]}
    gs.push_event({'type':'game_state'})
    assert client.screen() is None
    gs.push_event({'type':'screen_content','texts':['Legacy']})
    assert client.screen()['texts']==['Legacy']
    assert 'snapshot_texts' not in client.screen()


@pytest.mark.parametrize('edge',['reset','game_started','game_resumed'])
def test_reset_boundaries_retire_snapshot(edge):
    gs=GameState();gs.push_event({'type':'game_state','snapshot_texts':['Old']})
    if edge=='reset':gs.reset()
    else:gs.push_event({'type':edge,'reason':'rollback'})
    assert 'snapshot_texts' not in gs.get_screen_response()


def test_load_ready_and_back_use_accepted_capture_and_strip_nested_metadata():
    gs=GameState();gs.push_event({'type':'game_state','snapshot_texts':['Old']})
    begin(gs)
    assert gs.get_screen_response()=={'screen':None}
    event=ready();event['game_state']['snapshot_texts']=['Restored']
    gs.push_event(event)
    assert gs.get_screen_response()['snapshot_texts']==['Restored']
    assert 'snapshot_texts' not in json.dumps(gs.get_state())
    stale=ready(restore_id='old');stale['game_state']['snapshot_texts']=['Stale']
    gs.push_event(stale)
    assert gs.get_screen_response()['snapshot_texts']==['Restored']
    event=dispatch(gs);event['game_state']['snapshot_texts']=['Back']
    gs.push_event(event)
    assert gs.get_screen_response()['snapshot_texts']==['Back']
    assert 'snapshot_texts' not in json.dumps(gs.get_state())
    stale=copy.deepcopy(event);stale['game_state']['snapshot_texts']=['Stale back']
    gs.push_event({'type':'game_started'})
    gs.push_event({'type':'game_state','snapshot_texts':['New run']})
    gs.push_event(stale)
    assert gs.get_screen_response()['snapshot_texts']==['New run']


def test_metadata_does_not_change_decision_or_public_state_wait():
    gs=GameState();gs.push_event({'type':'context','context':'in_game'})
    gs.push_event({'type':'screen_content','texts':['Novel'],'screens':['owned']})
    control={'id':'owned','display_label':'Continue','type':'button','source':'button','screen':'owned','index':1,'action_names':['Return']}
    gs.push_event({'type':'game_state','interactions':[control],'screen_buttons':[]})
    before=gs.get_state();formatted=format_state_text(build_state_data(before),fmt='json')
    wait=format_wait_text(build_wait_data([gs.get_screen()]),fmt='json')
    gs.push_event({'type':'game_state','interactions':[control],'screen_buttons':[],'snapshot_texts':['Same','Novel']})
    after=gs.get_state()
    assert after['decision']==before['decision']
    assert format_state_text(build_state_data(after),fmt='json')==formatted
    assert format_wait_text(build_wait_data([gs.get_screen()]),fmt='json')==wait


def test_http_snapshot_sibling_and_real_client_wait_keep_legacy_view(provisioned_bridge):
    fx=provisioned_bridge;slot=_assign_slot(fx);base='/' + str(slot)
    screen={'type':'screen_content','screens':['owned'],'texts':['Delta'],
            'buttons':[{'label':'Continue','actions':['Return'],'index':1}]}
    assert fx.post(base+'/event',screen)[0]==200
    assert fx.post(base+'/event',{'type':'game_state','snapshot_texts':['Same','Delta']})[0]==200
    code,data,_=fx.get(base+'/screen')
    assert code==200 and data['snapshot_texts']==['Same','Delta']
    assert data['screen']['texts']==['Delta']
    assert 'snapshot_texts' not in data['screen']
    client=fx.clients[slot]
    assert client.screen()['snapshot_texts']==['Same','Delta']
    assert fx.post(base+'/event',{'type':'narration','text':'Existing line'})[0]==200
    poll=client.poll
    # Keep genuine HTTP polling; shorten only its idle long-poll budget.
    client.poll=lambda timeout=5.0,**kwargs:poll(timeout=min(timeout,.1),**kwargs)
    waited=client.wait(timeout=5.0)
    assert waited.screen and waited.screen['texts']==['Delta']
    assert 'snapshot_texts' not in waited.screen
    assert 'Same' not in json.dumps(format_wait_text(build_wait_data(waited.events),fmt='json'))
    assert fx.post(base+'/event',{'type':'game_state','snapshot_texts':False})[0]==400
    assert fx.get(base+'/screen')[1]['snapshot_texts']==['Same','Delta']


def _menu_page(game, tag, body, label):
    row = dict(id=tag, source="button", type="shop", screen=tag, label=label,
               display_label=label, enabled=True, index=1)
    game.push_event(dict(type="screen_content", screens=[tag], main_menu=True,
                         interactions=[row], buttons=[row], texts=[body]))
    game.push_event(dict(type="game_state", screens=[tag], main_menu=True,
                         interactions=[row], screen_buttons=[row], snapshot_texts=[body]))


def _render_title_state(tmp_path, page_changes_before_text_read):
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
    game = GameState(storage_dir=str(tmp_path))
    client = BridgeClient()
    game.push_event(dict(type="context", context="main_menu"))
    _menu_page(game, "first", "First page instructions", "Go to second page")
    screen_reads = []

    def read(path, params=None, **kwargs):
        if path == "/state":
            return 200, game.get_state()
        if path == "/screen":
            screen_reads.append(path)
            if page_changes_before_text_read and len(screen_reads) == 1:
                _menu_page(game, "second", "Second page instructions", "Go to first page")
            return 200, game.get_screen_response()
        if path == "/status":
            return 200, {}
        if path == "/transcript":
            return 200, {"transcript": game.get_transcript()}
        raise AssertionError(path)

    client._get = read
    try:
        return render_tool_result_text(handle_tool(HandlerContext(client), "state", {}))
    finally:
        game._close_log()


def test_title_page_text_and_controls_come_from_one_page(tmp_path):
    text = _render_title_state(tmp_path, True)
    # The controls were read from the first page; its text goes with them.
    assert "Go to second page" in text and "Second page instructions" not in text
    assert "First page instructions" in text


def test_title_page_full_text_on_a_stable_page(tmp_path):
    text = _render_title_state(tmp_path, False)
    assert "First page instructions" in text and "Go to second page" in text


def test_title_state_binds_the_page_it_shows(running_bridge):
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text
    client = provision(running_bridge, "title-page")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type="context", context="main_menu"))
    _menu_page(game, "first", "First page instructions", "Go to second page")
    http_get = client._get
    changed = []

    def read(path, *args, **kwargs):
        reply = http_get(path, *args, **kwargs)
        if path == "/state" and not changed:
            # The page changes right after the state snapshot is taken.
            changed.append(path)
            _menu_page(game, "second", "Second page instructions", "Go to first page")
        return reply

    client._get = read
    ctx = HandlerContext(client)
    text = render_tool_result_text(handle_tool(ctx, "state", {}))
    # The shown control and its number belong to the snapshot's page.
    assert "First page instructions" in text and "Go to second page" in text
    assert "Second page instructions" not in text and "Go to first page" not in text
    refused = handle_tool(ctx, "act", dict(target="1", wait=False))
    assert refused.get("reason") == "stale_numbered_surface"
    assert game.consume_command() is None

    text = render_tool_result_text(handle_tool(ctx, "state", {}))
    assert "Second page instructions" in text and "Go to first page" in text
    handle_tool(ctx, "act", dict(target="1", wait=False))
    command = game.consume_command() or {}
    assert (command.get("args") or {}).get("id") == "second"
