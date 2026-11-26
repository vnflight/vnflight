"""Independent observers must not replay the abandoned timeline after native Load."""
from vnflight.client import BridgeClient
from vnflight.format import build_wait_data
from test_bridge_http import provisioned_bridge, _assign_slot
from test_load_readiness_bridge import ready


def test_native_load_preserves_new_story_for_two_observers(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    game = provisioned_bridge.manager.get(slot)
    clients = [BridgeClient('http://127.0.0.1:%d' % provisioned_bridge.port,
                            slot=str(slot), credential=provisioned_bridge.clients[slot].credential) for _ in range(2)]
    for index in range(5):
        game.push_event({'type': 'narration', 'text': 'old-%d' % index})
    for client in clients:
        assert len([e for e in client.poll() if e.get('type') == 'narration']) == 5
    # Also invalidate unread held rows from the abandoned branch.
    clients[1]._hold_events([{'type': 'narration', 'text': 'abandoned', '_seq': 5}])
    game.push_event({'type': 'game_resumed', 'reason': 'load', 'restore_id': 'restore-1'})
    game.push_event(ready(nonce=None))
    game.push_event({'type': 'narration', 'text': 'after-load'})
    for index, client in enumerate(clients):
        events = client.poll()
        # The second observer's parked unread row is reported, not dropped silently.
        notices = [e for e in events if e.get('event_gap')]
        assert len(notices) == index and all('1 unread line(s)' in e['text'] for e in notices)
        events = [e for e in events if not e.get('event_gap')]
        assert [e['text'] for e in events if e.get('type') == 'narration'] == ['after-load']
        story = build_wait_data(events)['story']
        assert story[0]['source'] == 'timeline_boundary'
        assert 'Game loaded' in story[0]['text']
        assert story[-1]['text'] == 'after-load'
        assert not any(e.get('type') == 'transcript_gap' for e in events)
        assert client.poll() == []


def test_new_bridge_instance_still_delivers_its_first_rows(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    game = provisioned_bridge.manager.get(slot)
    client = BridgeClient('http://127.0.0.1:%d' % provisioned_bridge.port, slot=str(slot), credential=provisioned_bridge.clients[slot].credential)
    client.instance_id, client.reset_generation, client.cursor = 'previous-instance', 0, 999
    game.push_event({'type': 'narration', 'text': 'new-run'})
    assert [e['text'] for e in client.poll() if e.get('type') == 'narration'] == ['new-run']
