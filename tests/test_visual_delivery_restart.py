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
