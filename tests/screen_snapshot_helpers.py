"""Complete owned scraper/callback/transport fixture for text snapshot contracts."""
import ast
import collections
import copy
from types import SimpleNamespace as NS
from test_autoskip_handover import pipeline
from test_visible_action_scrape import Container,Text,Button,Return
from test_shim_static import shim_nodes,_character_callback_env,_FakeSayNode,_FakeCharacter
from vnflight.client import BridgeClient
from vnflight.format import build_state_data,format_state_text,build_wait_data,format_wait_text,format_event
from vnflight.handlers import strip_internal_result_fields

def snapshot_pipeline():
    p=pipeline();ns=p.ns;wire=[];before_dedup=[]
    names=['_vnf_scrape_visible_screens','_vnf_visual_observe_screens','_vnf_visual_capture_possible','_vnf_panel_text_tags','_vnf_scrape_emit_texts',
           '_vnf_scrape_text_pairs','_vnf_modal_delta_texts','_vnf_prompt_body_due_tags', '_vnf_emit_prompt_story', '_vnf_prompt_showing', '_vnf_prompt_drawn_action', '_vnf_prompt_context', '_vnf_forget_prompt_showings', '_vnf_current_interaction', '_vnf_prompt_screen_tags', '_vnf_screen_awaits_return', '_vnf_in_game_menu_context','_vnf_overlay_instance_generation',
           '_remember_scene_text','_dedup_event','_prepare_event','push_event','_vnf_scene_wrapper']
    exec(compile(ast.Module(body=shim_nodes(*names),type_ignores=[]),
        '<complete owned production functions>','exec'),ns)
    def post(path,event):
        wire.append(copy.deepcopy(event));p.bridge.push_event(event)
    client=NS(slot_id='owned',_cfg=NS(enabled=True),_scene_texts=collections.OrderedDict(),
              _request_caption_texts=set(),_post_async=post)
    import threading
    ns["_vnf_threading_module"] = threading
    client._engine_thread = threading.current_thread()
    client._outbox_condition = threading.Condition()
    client._remember_scene_text=lambda text:ns['_remember_scene_text'](client,text)
    def dedup(event):
        before_dedup.append(copy.deepcopy(event));return ns['_dedup_event'](client,event)
    client._dedup_event=dedup
    client._prepare_event=lambda event:ns['_prepare_event'](client,event)
    client.push_event=lambda event:ns['push_event'](client,event)
    ns.update(_vnf_client=client,_vnf_event_hooks=[],_vnf_restore_event=lambda event:event,
        _vnf_focus_snapshot_is_current=lambda:True,_vnf_begin_restore_capture=lambda:False,
        _vnf_begin_back_capture=lambda:False,_vnf_record_restore_screen=lambda *a:None,
        _vnf_refresh_screen_inputs=lambda screens, **kwargs:False,
        _vnf_is_generic_game_menu_showing=lambda:False,_vnf_menu_screens=set(),
        _vnf_exception=NS(consume_detected=lambda seen:False,screen_closed=False,error_notified=False),
        _vnf_error_screen_visible=[False],_vnf_screen_section_depths={},
        _vnf_overlay_screens=set(),_vnf_passive_overlay_screens=set(),
        _vnf_overlay_instance_state={},
        _vnf_retained_overlay_screens=set(),_vnf_modal_overlay_screens=set(),
        _vnf_screen_display_names={},_vnf_filled_input_screen=[None],_vnf_screen_input_widget=[None],
        _vnf_capture_inventory_stats=lambda:([],{}),_vnf_last_scrape_text_pairs=[],_vnf_prompt_bodies_shown=[],
        _vnf_original_scene=lambda *a,**kw:None,_vnf_request_screenshot=lambda *a:None)
    ns['vnf_player'].adaptive_scrape=False
    ns['vnf_player'].auto_advance=False
    ns['vnf_player'].auto_advance_delay=.3
    ns['vnf_player'].scrape_screens=True
    ns['vnf_player'].screenshot_enabled=False
    ns['vnf_player'].screenshot_on='both'
    ns['renpy'].display.focus.focus_list=[]
    ns['renpy'].store.main_menu=False
    ns['_vnf_screen_transforms']=[]
    ns['_vnf_runtime']._vnf_last_shim_action_time=None
    ns['_vnf_runtime']._vnf_last_scrape_time=None
    ns['_vnf_runtime']._vnf_last_visible_scrape_hash=None
    ns['_vnf_runtime']._vnf_consecutive_unchanged_scrapes=0
    ns['_vnf_runtime']._vnf_last_scraped_screens=frozenset()
    ns['_vnf_runtime']._vnf_synthetic_input_req=None
    ns['_vnf_runtime']._vnf_orphan_skip_next=False
    ns['_vnf_runtime']._vnf_overlay_active_instance_tags=frozenset()
    ns['_vnf_runtime']._vnf_overlay_instance_serial=0
    reader=BridgeClient('http://127.0.0.1:1')
    def get(path,**kwargs):
        if path=='/screen': return 200,p.bridge.get_screen_response()
        assert path=='/state'
        return 200,p.bridge.get_state()
    reader._get=get
    callback, _, state=_character_callback_env(_FakeSayNode(),'speaker','Same',
        characters={'speaker':_FakeCharacter('Owned speaker')},return_state=True)
    callback.__globals__['_vnf_client']=client
    def say(text):
        state.node=_FakeSayNode();state.last_say_what=text
        callback('begin',True,what=text)
    def scrape(tag=None,text='Same',modal=False,overlay=False,button=False):
        p.screens.clear()
        if tag:
            scr=Container(Text(text),*( [Button('Same',Return('owned'))] if button else []))
            scr.modal=modal;p.screens[tag]=scr
            if overlay:ns['_vnf_overlay_screens'].add(tag);ns['_vnf_passive_overlay_screens'].add(tag)
        pre=len(before_dedup);post=len(wire)
        ns['_vnf_scrape_visible_screens'](force=True)
        return dict(pre=before_dedup[pre:],wire=wire[post:],
            state=strip_internal_result_fields(format_state_text(build_state_data(reader.state()),fmt='json')),
            screen_endpoint=reader.screen(),
            event_rendering=[format_event(e,colour=False) for e in wire[post:]],
            wait=strip_internal_result_fields(format_wait_text(build_wait_data(wire[post:]),fmt='json')),
            cache=list(client._scene_texts))
    return NS(p=p, ns=ns, wire=wire, before=before_dedup, client=client, reader=reader, say=say, scrape=scrape)
