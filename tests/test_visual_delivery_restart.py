"""Synthetic history; restarting a reader must not replay delivered images."""
from types import SimpleNamespace as NS

import pytest

from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.visual_history import VisualDelivery, VisualHistory, interleaved_visual_items
from test_visual_history import frame, visual_story_result
from test_mcp_capabilities import provisioned_mcp_runtime


def reader(tmp_path, history, *, session='agent', game='game-a', bridge='bridge-a', slot=1):
    credential = Credential(CredentialRole.SLOT,
        CredentialBinding('http://127.0.0.1:9600', bridge, game, slot), 'private-token')
    client = BridgeClient(credential.binding.bridge_url, credential=credential)
    client.session_runtime = NS(path=tmp_path / (session + '.json'))
    client.instance_id = 'stream-a'
    client._instance_reset_generation = 0
    client.see_visuals = True
    def read(**options):
        options.pop('timeout')
        return history.snapshot(**options)
    client.visual_history = read
    feed = VisualDelivery()
    client.on_binding_reset(feed.reset)
    return feed, NS(client=client, hooks=NS(format_screenshot=None))


def deliver(feed, ctx, result=None):
    return feed.attach(ctx, result or {'text': 'Synthetic scene.'}, feed.scope(ctx.client), {})


def test_restart_skips_delivered_frames_but_keeps_new_ones(tmp_path):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    assert len(deliver(feed, ctx)['_visual_observations']['visual_frames']) == 1
    restarted, fresh_ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(restarted, fresh_ctx)
    history.append(frame(2))
    assert [x['seq'] for x in deliver(restarted, fresh_ctx)['_visual_observations']['visual_frames']] == [2]
    assert fresh_ctx.client.cursor == 0  # Visual delivery consumes no narration.
    saved = (tmp_path / 'agent.visual.json').read_text()
    assert 'private-token' not in saved
    assert frame(1)['image'] not in saved


def test_restart_preserves_large_delivery_ledger_behind_unread_frame(tmp_path):
    history = VisualHistory()
    history.append(frame(1, after_story_id='second'))
    for n in range(2, 202):
        history.append(frame(n))
    feed, ctx = reader(tmp_path, history)
    assert len(deliver(feed, ctx)['_visual_observations']['visual_frames']) == 200
    restarted, fresh_ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(restarted, fresh_ctx)
    page = deliver(restarted, fresh_ctx, visual_story_result())['_visual_observations']
    assert [f['seq'] for f in page['visual_frames']] == [1]


def test_restart_keeps_anchor_for_capture_after_previous_reply(tmp_path):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx, visual_story_result())
    history.append(frame(1, after_story_id='second'))
    restarted, fresh_ctx = reader(tmp_path, history)
    boundary = restarted.begin(fresh_ctx.client, {})
    result = restarted.attach(fresh_ctx, {'text': 'Next scene.'}, restarted.scope(fresh_ctx.client), {}, boundary=boundary)
    items = interleaved_visual_items(result['text'], result, result['_visual_observations'])
    assert [kind for kind, value in items] == ['image', 'text']


@pytest.mark.parametrize('change', [dict(session='other-agent'), dict(game='game-b'),
    dict(bridge='bridge-b'), dict(slot=2)])
def test_checkpoint_does_not_cross_agent_or_game_binding(tmp_path, change):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx)
    other, other_ctx = reader(tmp_path, history, **change)
    assert deliver(other, other_ctx)['_visual_observations']['visual_frames']


def test_load_keeps_visual_position_and_delivered_anchors(tmp_path):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx, visual_story_result())
    ctx.client.reset_binding()
    ctx.client.see_visuals = True
    ctx.client.instance_id = 'stream-a'
    ctx.client._instance_reset_generation = 1
    # The shim drops its anchor at a load, so only a capture taken before it
    # names a pre-load line. That line was delivered: its picture follows,
    # placed before the new receipt, and frame 1 is not repeated.
    history.append(frame(2, after_story_id='second'))
    page = deliver(feed, ctx)['_visual_observations']
    assert [f['capture_sequence'] for f in page['visual_frames']] == [2]
    assert 'second' in page['_previous_story_ids']
    restarted, fresh_ctx = reader(tmp_path, history)
    fresh_ctx.client._instance_reset_generation = 1
    assert '_visual_observations' not in deliver(restarted, fresh_ctx)


def test_history_reset_does_not_skip_new_frames_or_keep_old_anchors(tmp_path):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    deliver(feed, ctx, visual_story_result())
    replacement = VisualHistory()
    replacement.append(frame(1))
    restarted, fresh_ctx = reader(tmp_path, replacement)
    page = deliver(restarted, fresh_ctx)['_visual_observations']
    assert page['gap']['reason'] == 'history_reset'
    assert len(page['visual_frames']) == 1
    assert page['_previous_story_ids'] == []


@pytest.mark.parametrize('bad', ['{broken', '[]', '{"version":1}', 'x' * (256 * 1024 + 1)],
                         ids=['malformed', 'wrong-type', 'incomplete', 'oversized'])
def test_invalid_checkpoint_cannot_block_delivery(tmp_path, bad):
    (tmp_path / 'agent.visual.json').write_text(bad)
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    assert deliver(feed, ctx)['_visual_observations']['visual_frames']


def test_formatter_failure_does_not_checkpoint_undelivered_images(tmp_path):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    ctx.hooks.format_screenshot = lambda image: None
    assert deliver(feed, ctx)['_visual_observations']['unavailable']
    restarted, fresh_ctx = reader(tmp_path, history)
    assert deliver(restarted, fresh_ctx)['_visual_observations']['visual_frames']


def test_checkpoint_write_failure_preserves_action_and_in_memory_cursor(tmp_path, monkeypatch):
    from vnflight import credentials
    def fail(*a, **kw):
        raise OSError('disk unavailable')
    monkeypatch.setattr(credentials, 'write_private_document', fail)
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    result = deliver(feed, ctx, {'success': True})
    assert result['success'] is True
    assert result['_visual_observations']['visual_frames']
    assert '_visual_observations' not in deliver(feed, ctx)


def test_rebound_call_cannot_write_checkpoint_for_new_attachment(tmp_path):
    history = VisualHistory()
    history.append(frame(1))
    feed, ctx = reader(tmp_path, history)
    def read(**kw):
        ctx.client.reset_binding()
        return history.snapshot()
    ctx.client.visual_history = read
    result = {'success': True}
    assert deliver(feed, ctx, result) is result
    assert not (tmp_path / 'agent.visual.json').exists()


def test_restarted_mcp_server_only_delivers_new_images(monkeypatch, provisioned_mcp_runtime):
    # Real MCP content models: image replies are assembled inside the lane.
    from test_visual_motion_delivery import install_wait, run_mcp
    history = VisualHistory()
    history.append(frame(1))
    contexts = install_wait(monkeypatch, history)
    def restart():
        replies = []
        async def once(call): replies.append(await call('wait', {}))
        run_mcp(monkeypatch, once)
        return [part for part in replies[0].content if part.type == 'image']
    assert len(restart()) == 1
    assert restart() == []
    history.append(frame(2))
    assert len(restart()) == 1
    assert len({id(ctx.visual_delivery) for ctx in contexts}) == 3


def test_private_readiness_probe_never_consumes_agent_images(tmp_path, monkeypatch):
    history = VisualHistory()
    history.append(frame(1))
    probe, ctx = reader(tmp_path, history)
    def unexpected_read(**kw):
        pytest.fail('Private readiness read fetched agent images')
    ctx.client.visual_history = unexpected_read
    monkeypatch.setenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT', '1')
    result = {'text': 'Current screen.'}
    assert deliver(probe, ctx, result) is result
    assert not (tmp_path / 'agent.visual.json').exists()
    monkeypatch.delenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT')
    actual, agent_ctx = reader(tmp_path, history)
    assert deliver(actual, agent_ctx)['_visual_observations']['visual_frames']
    checkpoint = (tmp_path / 'agent.visual.json').read_bytes()
    history.append(frame(2))
    monkeypatch.setenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT', '1')
    assert deliver(probe, ctx, result) is result
    assert (tmp_path / 'agent.visual.json').read_bytes() == checkpoint
    monkeypatch.delenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT')
    restarted, new_ctx = reader(tmp_path, history)
    assert [f['seq'] for f in deliver(restarted, new_ctx)['_visual_observations']['visual_frames']] == [2]


def test_session_envelope_mcp_restarts_do_not_repeat_delivered_story(monkeypatch, tmp_path, provisioned_mcp_runtime):
    from vnflight import mcp
    from vnflight.presentation_lane import run_public_tool
    from test_mcp_capabilities import _capture_tool_arguments
    from test_reader_continuation import context as rc_context, state_with, row

    state = state_with(row(1, "First delivered line."))
    read = rc_context(tmp_path, state).client._get
    monkeypatch.setattr(mcp.BridgeClient, "_get", lambda self, *a, **k: read(*a, **k))
    delivered = []

    def dispatch(ctx, name, args):
        result = run_public_tool(ctx, name, args, lambda ctx, _: {"story": ctx.client.poll(timeout=0)})
        delivered.append([r["text"] for r in result.get("story", [])])
        return result

    _capture_tool_arguments(monkeypatch, mcp, "wait", {}, on_dispatch=dispatch)
    state.update(transcript=[row(1, "First delivered line."), row(2, "During restart.")], event_counter=2)
    _capture_tool_arguments(monkeypatch, mcp, "wait", {}, on_dispatch=dispatch)
    _capture_tool_arguments(monkeypatch, mcp, "wait", {}, on_dispatch=dispatch)
    assert delivered == [["First delivered line."], ["During restart."], []]


def test_fresh_slot_read_policy_delivers_opening_narration_for_unknown_and_off_visuals(tmp_path):
    from vnflight.reader_continuation import attach_reader
    from test_reader_continuation import context as rc_context, state_with, row, reply

    state_unknown = state_with(row(1, "Opening narration."))
    state_unknown["see_visuals"] = None
    ctx_unknown = rc_context(tmp_path / "unknown", state_unknown)
    assert attach_reader(ctx_unknown, mark_new=False) is True
    state_unknown["see_visuals"] = True
    assert [r["text"] for r in reply(ctx_unknown)] == ["Opening narration."]

    state_off = dict(state_with(row(1, "Opening narration.")), see_visuals=False)
    ctx_off = rc_context(tmp_path / "off", state_off)
    assert attach_reader(ctx_off, mark_new=False)
    assert [r["text"] for r in reply(ctx_off)] == ["Opening narration."]
    assert ctx_off.reader_continuation is None
    assert not (tmp_path / "off" / "agent.reader.json").exists()


@pytest.mark.parametrize("late_kind", ["connection", "restart"])
def test_hidden_late_story_does_not_publish_image_as_current(tmp_path, late_kind):
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.presentation import story_section
    from test_visual_history import PNG

    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    feed.start_new(ctx.client)
    history.append(frame(1, after_story_id="old-line"))
    boundary = feed.begin(ctx.client, {})
    history.append(frame(2, after_story_id="current-line"))
    data = build_wait_data(
        [
            {
                "type": "narration",
                "text": "Earlier observation.",
                "story_id": "old-line",
                "_source_id": "old-shim",
                "_source_seq": 1,
                "_seq": 2,
                "late_delivery": late_kind,
            },
            {
                "type": "narration",
                "text": "Current observation.",
                "story_id": "current-line",
                "_source_id": "current-shim",
                "_source_seq": 2,
                "_seq": 3,
            },
        ]
    )
    text = "Selected.\n" + format_wait_text(data)["delivery_note"] + "\nCurrent observation."
    result = {"text": text, "_story_render_sections": [story_section(r) for r in data["story"]]}
    out = feed.attach(ctx, result, feed.scope(ctx.client), {}, boundary=boundary)
    page = out["_visual_observations"]
    assert [f["seq"] for f in page["visual_frames"]] == [2]
    assert interleaved_visual_items(text, out, page) == [("text", text), ("image", PNG)]
    assert "old-line" not in feed.story_ids
    restarted, fresh_ctx = reader(tmp_path, history)
    again = restarted.attach(fresh_ctx, {"text": "Current controls."}, restarted.scope(fresh_ctx.client), {})
    assert not again.get("_visual_observations", {}).get("visual_frames")


def _owned_budget_png(seed):
    import base64
    import io
    import random
    from PIL import Image

    pixels = random.Random(seed).randbytes(96 * 96 * 3)
    stream = io.BytesIO()
    Image.frombytes("RGB", (96, 96), pixels).save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


def test_reader_checkpoint_carries_deferred_still_across_restarts(tmp_path):
    def still(number):
        return frame(
            number,
            image=_owned_budget_png(41 + number),
            before_story=True,
            view_anchor="%032x" % number,
            view_kind="map",
            view_stage="settled",
        )

    history = VisualHistory(max_response_bytes=48 * 1024)
    history.reply_images = 2
    history.append(still(1))
    history.append(still(2))
    seen = []
    for index in range(4):
        if index == 1:
            history.append(still(3))
            history.append(still(4))
        feed, ctx = reader(tmp_path, history)
        observed = deliver(feed, ctx).get("_visual_observations", {})
        seen.append([f["seq"] for f in observed.get("visual_frames", [])])
    assert seen == [[1], [2], [4], []]


def test_all_sampling_drains_backlog_beyond_ledger_through_one_reader(tmp_path):
    history = VisualHistory(max_response_bytes=512)
    assert history.reply_images is None
    for n in range(1, 8201):
        history.append(frame(n))
    feed, ctx = reader(tmp_path, history)
    seen = []
    for _ in range(3):
        observed = deliver(feed, ctx)["_visual_observations"]
        assert not observed.get("unavailable")
        seen.append([f["seq"] for f in observed["visual_frames"]])
    assert seen == [[1], [2], [3]] and feed.deferred == []


def test_count_sampling_keeps_skip_ledger_readable_behind_deferred_map(tmp_path, monkeypatch):
    monkeypatch.setenv("VNFLIGHT_VISUAL_REPLY_IMAGES", "2")
    history = VisualHistory(max_response_bytes=512)
    assert history.reply_images == 2
    for n in range(1, 8201):
        view = {"view_kind": "map", "view_stage": "settled", "view_anchor": "%032x" % n} if n <= 2 else {}
        history.append(frame(n, before_story=True, **view))
    feed, ctx = reader(tmp_path, history)
    seen = []
    for _ in range(3):
        observed = deliver(feed, ctx)["_visual_observations"]
        assert not observed.get("unavailable")
        assert len(feed.consumed) <= 8192 and len(feed.deferred) <= 8192
        seen.append([f["seq"] for f in observed["visual_frames"]])
    assert seen[:2] == [[1], [2]] and seen[2][0] > 8192
