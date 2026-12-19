"""An explicit screenshot shares the last published numbers, without publishing any."""
from types import SimpleNamespace as NS

from test_selected_binding_surface import public_client
from vnflight.bridge import GameState
from vnflight import handlers
from vnflight.presented_table import read_table


def test_screenshot_marks_use_the_public_numbers_and_can_be_disabled():
    bridge = GameState()
    items = [("First", "other", "Jump"), ("Settings", "nav", "ShowMenu"), ("Last", "other", "Jump")]
    rows = [dict(id="map:" + label, source="button", type=kind, screen="map", display_label=label,
                 index=i, disabled=False, binding_revision=20+i, action_names=[act])
            for i, (label, kind, act) in enumerate(items, 1)]
    buttons = [dict(id=r['id'], label=r['display_label'], actions=r["action_names"],
                    screen=r['screen'], index=r['index']) for r in rows]
    bridge.push_event(dict(type="screen_content", buttons=buttons, interactions=rows, timeline_serial=1))
    bridge.push_event(dict(type="game_state", interactions=rows, screen_buttons=buttons, timeline_serial=1))
    ctx, _ = public_client(NS(p=NS(bridge=bridge)))
    handlers.handle_tool(ctx, "state", {})
    table = read_table(ctx.client)
    sent = []

    def command(name, **kwargs):
        sent.append(kwargs)
        return dict(success=True)

    ctx.client.command = command
    ctx.client._get = lambda *a, **k: (200, dict(screenshot='png', capture_id=sent[-1]['capture_id']))
    for args in ({}, {'marks': True}, {'marks': False}):
        assert handlers.handle_screenshot(ctx, args)['screenshot_base64'] == 'png'
    for capture in sent[:2]:
        assert capture['marks']['rows'] == {
            'map:First': [21, '1'], 'map:Settings': [22, 'Settings'], 'map:Last': [23, '2']}
    assert not sent[2].get('marks')
    assert table.controls == read_table(ctx.client).controls


def test_opaque_four_byte_software_surface_is_encoded_as_rgba():
    from frame_helpers import frame_namespace
    ns, _, _ = frame_namespace(None)
    frame = NS(get_size=lambda: (640, 360), get_bytesize=lambda: 4, get_masks=lambda: (1, 2, 4, 0),
               convert_alpha=lambda: 'rgba')
    ns['renpy'].display.draw.screenshot = lambda tree: frame
    assert ns['_vnf_frame_png'](None) == b'png:rgba'


def test_automatic_capture_cannot_replace_the_requested_marks():
    bridge = GameState()
    import base64
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==")
    marked, automatic = (base64.b64encode(png + suffix).decode() for suffix in (b'a', b'b'))
    for image in (marked, automatic):
        bridge.push_event(dict(type="screenshot", capture_id="manual", image=image))
    assert bridge.get_screenshot_snapshot()['screenshot'] == automatic
    assert bridge.get_screenshot_snapshot('manual')['screenshot'] == marked
