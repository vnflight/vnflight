"""Rule B audit: an armed single-choice `menu:` with narrator_menu (Ren'Py's default:
Menu.execute narrates the caption, then calls display_menu WITHOUT the caption row;
ast.py Menu.execute). The shim stages that narration (vnflight.rpy:19200-19201) and the
autoskip arm flushes it immediately (vnflight.rpy:22244), before the menu ends. When the
skip then falls back to a manual request (rule B: "a manual fallback request is their
owner"), _vnf_restore_raw_menu_captions (vnflight.rpy:21595) has put the same caption in
the request's choices. Real menu wrapper via the suite's menu_pipeline."""
import json
from test_autoskip_disabled_information import menu_pipeline
from vnflight.format import build_wait_data, format_wait_text


def test_narrated_caption_on_handover():
    caption = 'The bridge collapses behind you.'
    p, items, publish, client = menu_pipeline([('enabled', 'Continue')])
    ns = p.ns
    ns['renpy'].config.narrator_menu = True
    import ast
    from test_shim_static import shim_nodes
    ns['_vnf_pending_menu_caption'] = [None]
    exec(compile(ast.Module(body=shim_nodes('_vnf_stage_menu_caption', '_vnf_attach_pending_menu_caption',
                                            '_vnf_commit_pending_menu_caption', '_vnf_flush_pending_menu_caption'),
                            type_ignores=[]), '<real caption staging>', 'exec'), ns)
    # Menu AST captured by the shim's execute hook: caption row + the choice.
    ns['_vnf_raw_menu_items'][0] = [dict(label=caption, is_caption=True),
                                    dict(label='Continue', is_caption=False)]
    # Menu.execute's narrator say(interact=False) was staged by the callback.
    ns['_vnf_pending_menu_caption'][0] = dict(type='narration', text=caption, mode='adv')

    def native(native_items):
        publish()
        p.env['modal'] = True  # a modal blocks the skip past its deadline -> handover
        p.env['now'] = ns['_vnf_autoskip'].resolve_after
        ns['_vnf_periodic_auto_resolve']()
        p.env['now'] += 1.5
        ns['_vnf_periodic_auto_resolve']()
        p.env['modal'] = False
        publish()
        return 0
    ns['_vnf_make_menu_wrapper'](native)(items)
    narration = [e.get('text') for e in p.events if e['type'] == 'narration']
    requests = [e for e in p.events if e['type'] == 'choice_request']
    print()
    assert narration == [], "the fallback request is the caption's owner (rule B)"
    print("request captions:", [c for c in (requests[0].get('choices') if requests else []) if isinstance(c, dict) and c.get('caption')]
          or [c for c in (requests[0].get('full_items') or []) if c.get('is_caption')] if requests else None)
    assert bool(requests) and caption in json.dumps(requests[0])
    order = [(e['type'], e.get('text')) for e in p.events if e['type'] in ('narration', 'choice_request', 'auto_skipped')]
    print("event order:", order)
    from vnflight.format import build_state_data, format_state_text
    from vnflight.handlers import render_tool_result_text
    tr = client.transcript()
    narr = [e for e in tr if e['type'] == 'narration']
    first = format_wait_text(build_wait_data(narr))
    print("wait #1 (during the blocked skip):", repr(render_tool_result_text(first)))
    state = format_state_text(build_state_data(client.state()))
    print("state() after the handover:", repr(render_tool_result_text(state)))
