"""Generated positive play loops through public dispatch and real HTTP.

Each example owns its server, credentials and fake engine. The fake engine only
publishes successive menus and receipts; production handlers/client/bridge do
all presentation binding and action validation. Native callback order remains
outside this test. No production sleeps or clocks are replaced.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
import threading

from hypothesis import example, given, settings, strategies as st

from credential_helpers import provision
from vnflight import handlers
from vnflight.bridge import BridgeHandler, SlotManager, ThreadedHTTPServer


@contextmanager
def play_session(surfaces=(True,) * 6, category_rows=False):
    with TemporaryDirectory(prefix="vnflight-property-") as directory:
        manager = SlotManager(storage_dir=str(Path(directory) / "bridge"), admin_token="fixture-admin")
        server = ThreadedHTTPServer(("127.0.0.1", 0), BridgeHandler, manager=manager)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        stop = threading.Event()
        engine = None
        try:
            client = provision(server, "generated-play")
            state = manager.get(client.credential.binding.slot_id)
            delivered = queue.Queue()

            def publish(scene):
                labels = ["North %d" % scene, "South %d" % scene]
                if surfaces[scene]:
                    state.set_pending_request(dict(type="choice_request", id="menu-%d" % scene,
                        choices=labels, timeline_serial=1))
                rows = [dict(id=str(i), index=i, choice_index=i, source="choice" if surfaces[scene] else "screen",
                             type="choice" if surfaces[scene] else "button", screen="map",
                             display_label=label) for i, label in enumerate(labels, 1)]
                if category_rows:
                    assert not surfaces[scene]
                    rows[0]['category'], rows[1]['category'] = 'custom_topics', 'custom_shop'
                    rows = [dict(id='disabled', index=None, source='button', type='info',
                                 screen='map', display_label='Unavailable', disabled=True,
                                 category='custom_topics'), rows[1], rows[0]]
                state.push_event(dict(type="game_state", interactions=rows,
                    choices=labels if surfaces[scene] else [],
                    screen_buttons=[] if surfaces[scene] else rows))

            state.push_event(dict(type="narration", text="Playing", timeline_serial=1))
            publish(0)

            def run_engine():
                scene = 0
                seen = set()
                try:
                    while not stop.wait(.01):
                        command = state.consume_command()
                        if not command or command["nonce"] in seen:
                            continue
                        seen.add(command["nonce"])
                        if command["name"] == "advance":
                            state.push_event(dict(type="command_result", command="advance",
                                nonce=command["nonce"], success=False,
                                reason="choice_active", error="A choice request is active; use act()."))
                            continue
                        assert command["name"] == "act", command
                        target = command["args"].get("id")
                        assert target in ("1", "2"), command
                        state.push_event(dict(type="command_result", command="act", nonce=command["nonce"], success=True))
                        if surfaces[scene]:
                            state.push_event(dict(type="choice_resolved", request_id="menu-%d" % scene))
                        scene += 1
                        state.push_event(dict(type="narration", text="Scene %d" % scene))
                        publish(scene)
                        delivered.put((scene, target))
                except BaseException as error:
                    delivered.put(error)

            engine = threading.Thread(target=run_engine, daemon=True)
            engine.start()
            yield handlers.HandlerContext(client), delivered
        finally:
            stop.set()
            if engine is not None:
                engine.join(3)
            server.shutdown()
            server.server_close()
            server_thread.join(3)


def assert_menu_returned(result, scene, fmt):
    assert not result.get("error") and result.get("ok") is not False, result
    # Inspect returned public data, not the client's internal binding. A test
    # that only checked admission could pass even if no menu had been shown.
    public = {k: v for k, v in result.items() if not k.startswith("_")}
    labels = ["North %d" % scene, "South %d" % scene]
    if fmt == "json":
        assert [(r.get("number"), r.get("label")) for r in public.get("controls", [])] == list(enumerate(labels, 1)), public
    else:
        pending = public.get("pending") or public.get("buttons", "")
        assert isinstance(pending, str), public
        for number, label in enumerate(labels, 1):
            assert "%d: %s" % (number, label) in pending, public


def read_opening(context, fmt):
    state = handlers.handle_tool(context, 'state', {})
    assert state.get('unread_story') and not state.get('controls'), state
    read = handlers.handle_tool(context, 'wait', dict(timeout=2, _min_wait=0))
    story = json.dumps(read.get('story')) if fmt == 'json' else read.get('text', '')
    assert story.count('Playing') == 1, read
    assert_menu_returned(read, 0, fmt)


@settings(max_examples=12, deadline=None)
@example(fmt="text", surfaces=[True, False, True, False, True, False], steps=[("act", 2), ("wait", 1), ("state", 2)])
@example(fmt="json", surfaces=[False, True, False, True, False, True], steps=[("wait", 2), ("act", 1), ("state", 2)])
@given(fmt=st.sampled_from(["text", "json"]), surfaces=st.lists(st.booleans(), min_size=6, max_size=6), steps=st.lists(
    st.tuples(st.sampled_from(["act", "wait", "state"]), st.integers(1, 2)), min_size=2, max_size=4))
def test_returned_numbers_remain_playable(fmt, surfaces, steps):
    with play_session(surfaces) as (context, delivered):
        context.output_format = fmt
        read_opening(context, fmt)
        assert_menu_returned(handlers.handle_tool(context, "state", {}), 0, fmt)
        for scene, (presenter, number) in enumerate(steps, 1):
            result = handlers.handle_tool(context, "act", dict(target=str(number),
                # state is observational: it does not acknowledge a previous
                # act's unread output. Drain through act first in that case.
                wait=presenter != "wait", timeout=4))
            assert result.get("ok") is not False and not result.get("error"), result
            executed = delivered.get(timeout=5)
            assert executed == (scene, str(number)), executed
            if presenter != "act":
                result = handlers.handle_tool(context, presenter, dict(timeout=4) if presenter == "wait" else {})
            assert_menu_returned(result, scene, fmt)
        # Consume the final presentation too; otherwise the last generated
        # presenter would never have its binding checked.
        result = handlers.handle_tool(context, "act", dict(target="1", wait=False))
        assert result.get("ok") is not False and not result.get("error"), result
        executed = delivered.get(timeout=5)
        assert executed == (len(steps) + 1, "1"), executed


@settings(max_examples=4, deadline=None)
@given(number=st.integers(1, 2), fmt=st.sampled_from(["text", "json"]))
def test_refused_advance_returns_playable_menu(number, fmt):
    with play_session() as (context, delivered):
        context.output_format = fmt
        read_opening(context, fmt)
        result = handlers.handle_tool(context, "advance", dict(timeout=4))
        assert result.get("ok") is False and result.get("error"), result
        assert_menu_returned(dict(result, ok=True, error=None), 0, fmt)
        result = handlers.handle_tool(context, "act", dict(target=str(number), wait=False))
        assert result.get("ok") is not False and not result.get("error"), result
        assert delivered.get(timeout=5) == (1, str(number))


@settings(max_examples=4, deadline=None)
@given(choice=st.booleans(), number=st.integers(1, 2))
def test_wait_keeps_poll_presentation_when_composition_read_fails(choice, number):
    with play_session((choice,) * 6) as (context, delivered):
        original = context.client.state
        context.client.state = lambda **kwargs: {}
        try:
            result = handlers.handle_tool(context, "wait", dict(timeout=2))
        finally:
            context.client.state = original
        assert_menu_returned(result, 0, "text")
        result = handlers.handle_tool(context, "act", dict(target=str(number), wait=False))
        assert result.get("ok") is not False and not result.get("error"), result
        assert delivered.get(timeout=5) == (1, str(number))


def test_disabled_category_order_through_state_act_and_wait():
    with play_session((False,) * 6, category_rows=True) as (context, delivered):
        read_opening(context, 'text')
        assert_menu_returned(handlers.handle_tool(context, 'state', {}), 0, 'text')
        for scene, presenter in enumerate(('act', 'wait', 'state'), 1):
            result = handlers.handle_tool(context, 'act', dict(target='1',
                wait=presenter != 'wait', timeout=4))
            assert result.get('ok') is not False and not result.get('error'), result
            assert delivered.get(timeout=5) == (scene, '1')
            if presenter != 'act':
                result = handlers.handle_tool(context, presenter,
                    dict(timeout=4) if presenter == 'wait' else {})
            assert_menu_returned(result, scene, 'text')
        result = handlers.handle_tool(context, 'act', dict(target='2', wait=False))
        assert result.get('ok') is not False and not result.get('error'), result
        assert delivered.get(timeout=5) == (4, '2')
