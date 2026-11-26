"""Local read budgets and cache lifetimes survive changes to the system clock."""
import pytest

from vnflight import client as module


class Clock:
    def __init__(self):
        self.elapsed = 1000.0
        self.wall = 1700000000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        assert 0 <= seconds <= 1
        self.elapsed += seconds
        self.wall += seconds
        assert self.elapsed < 1003, "A clock step extended a one-second read budget"


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(module, 'time', clock)
    return clock


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_poll_budget_survives_clock_step_without_losing_late_events(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    reads = []
    story = dict(type='narration', text='The next observed line.', _seq=1)

    def get(path, *, timeout, **kwargs):
        assert path == '/state'
        reads.append(timeout)
        clock.sleep(min(.05, timeout))
        if len(reads) == 1:
            clock.wall += clock_step
        return 200, dict(status='playing', transcript=[])

    monkeypatch.setattr(client, '_get', get)
    assert client.poll(timeout=1) == []
    assert 1 <= clock.elapsed - 1000 < 1.15
    assert len(reads) > 1 and all(0 < timeout <= 1 for timeout in reads)

    # Expiring a read does not retire the cursor or lose a later delivery.
    monkeypatch.setattr(client, '_get', lambda *a, **kw: (200, dict(transcript=[story])))
    assert client.poll(timeout=0) == [story]
    assert client.cursor == 1


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_stale_request_drain_preserves_story_and_elapsed_budget(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    old = dict(id='old', type='choice_request')
    story = dict(type='narration', text='Still waiting.', _seq=1)
    reads = []

    def poll(*, timeout):
        reads.append(timeout)
        clock.sleep(min(.1, timeout))
        if len(reads) == 1:
            clock.wall += clock_step
            return [story]
        return []

    monkeypatch.setattr(client, 'poll', poll)
    monkeypatch.setattr(client, 'pending', lambda: old)
    assert module.drain_stale_pending_request(client, old, timeout=1) == old
    assert clock.elapsed - 1000 == pytest.approx(1)
    assert len(reads) > 1
    assert client._take_held_events() == [story]


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_latest_slot_cache_expires_by_elapsed_time(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    slots = []

    def select(selector):
        assert selector == 'latest:owned'
        slots.append(selector)
        return dict(slot_id=len(slots))

    monkeypatch.setattr(client, '_select_slot', select)
    client._resolve_slot('latest:owned')
    assert client.slot_prefix == '/1'
    clock.wall += clock_step
    clock.sleep(.5)
    client._refresh_dynamic_slot()
    assert client.slot_prefix == '/1' and len(slots) == 1
    clock.sleep(.6)
    client._refresh_dynamic_slot()
    assert client.slot_prefix == '/2' and len(slots) == 2


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_accepted_action_age_uses_elapsed_time_and_keeps_its_saved_timestamp(clock, clock_step):
    client = module.BridgeClient()
    client._track_action_nonce('accepted', 7)
    started = client._action_nonce_started['accepted']
    assert started == 1700000000.0
    clock.wall += clock_step
    clock.elapsed += 1
    assert client._next_auto_action_nonce() == 'accepted'
    assert 'accepted' in client._active_action_nonces
    assert client._action_nonce_started['accepted'] == started
    clock.elapsed += module._AUTO_ACTION_NONCE_MAX_AGE_SECONDS
    # Retirement is delivered once, retaining uncertainty rather than denial.
    assert client._next_auto_action_nonce() == 'accepted'
    assert client._auto_action_nonce_retired['accepted'] == 'age_cap'
    assert client._next_auto_action_nonce() is None
    assert not client._action_nonce_age_deadlines


def test_unresolved_slot_refreshes_at_clock_origin_then_reuses_zero_timestamp(clock, monkeypatch):
    client = module.BridgeClient()
    clock.elapsed = 0.0
    client._dynamic_slot_selector = 'latest:owned'
    client.slot_prefix = '/stale'
    assert client._dynamic_slot_resolved_at is None
    selected = []

    def select(selector):
        selected.append(selector)
        return dict(slot_id=len(selected))

    monkeypatch.setattr(client, '_select_slot', select)
    client._refresh_dynamic_slot()
    assert client.slot_prefix == '/1'
    assert client._dynamic_slot_resolved_at == 0.0
    clock.elapsed = .5
    client._refresh_dynamic_slot()
    assert client.slot_prefix == '/1' and len(selected) == 1
    clock.elapsed = 1.1
    client._refresh_dynamic_slot()
    assert client.slot_prefix == '/2' and len(selected) == 2


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_restored_action_age_does_not_restart_the_remaining_window(clock, clock_step):
    client = module.BridgeClient()
    client._action_nonce_started['restored'] = clock.wall - 590
    client._track_action_nonce('restored', 7)
    clock.wall += clock_step
    clock.elapsed += 9
    assert client._next_auto_action_nonce() == 'restored'
    assert 'restored' in client._active_action_nonces
    # A same-nonce admission retry cannot restart its original age limit.
    client._track_action_nonce('restored', 7)
    clock.elapsed += 2
    assert client._next_auto_action_nonce() == 'restored'
    assert client._auto_action_nonce_retired['restored'] == 'age_cap'


@pytest.mark.parametrize('saved_age', [601, -3600])
def test_restored_expired_or_future_timestamp_has_a_bounded_age(clock, saved_age):
    client = module.BridgeClient()
    client._action_nonce_started['restored'] = clock.wall - saved_age
    client._track_action_nonce('restored', 7)
    if saved_age < 0:
        clock.elapsed += module._AUTO_ACTION_NONCE_MAX_AGE_SECONDS
    assert client._next_auto_action_nonce() == 'restored'
    assert client._auto_action_nonce_retired['restored'] == 'age_cap'


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_cli_binds_the_saved_age_before_the_live_state_probe(clock, monkeypatch, tmp_path, clock_step):
    from argparse import Namespace
    from vnflight import cli
    from vnflight.lib import ClientState

    client = module.BridgeClient()
    client.instance_id = 'same-game'
    client._instance_reset_generation = 1
    client._action_nonce_started['saved'] = clock.wall - 590
    client._track_action_nonce('saved', 7)
    store = ClientState(str(tmp_path))
    cli._save_session(client, Namespace(), store)
    fresh = module.BridgeClient()
    def state():
        clock.wall += clock_step
        return dict(instance_id='same-game', reset_generation=1)
    monkeypatch.setattr(fresh, 'state', state)
    monkeypatch.setattr(cli, '_select_cli_session', lambda *args: fresh)
    restored = cli._make_session(Namespace(), ClientState(str(tmp_path)))
    clock.elapsed += 9
    assert restored._next_auto_action_nonce() == 'saved'
    assert 'saved' in restored._active_action_nonces
    clock.elapsed += 2
    assert restored._next_auto_action_nonce() == 'saved'
    assert restored._auto_action_nonce_retired['saved'] == 'age_cap'


@pytest.mark.parametrize('same_stream_load', [False, True])
def test_timeline_change_retains_age_only_for_observing_the_same_stream_load(clock, same_stream_load):
    client = module.BridgeClient()
    client.instance_id = 'game'
    client._instance_reset_generation = 1
    client._track_action_nonce('accepted', 7)
    clock.elapsed += 599
    clock.wall -= 3600
    update = dict(instance_id='game', reset_generation=2)
    if same_stream_load:
        update['timeline_boundary'] = dict(instance_id='game', reset_generation=2, boundary_seq=20)
    assert client._observe_instance(update)
    clock.elapsed += 2
    if same_stream_load:
        assert client._next_auto_action_nonce() == 'accepted'
        assert client._auto_action_nonce_retired['accepted'] == 'age_cap'
    else:
        assert client._next_auto_action_nonce() is None
    assert not client._action_nonce_age_deadlines


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_scoped_wait_keeps_its_budget_and_the_accepted_receipt(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    reads = []
    def get(path, *, params, timeout):
        assert path == '/transaction' and params == {'action_nonce': 'accepted'}
        reads.append(timeout)
        clock.sleep(min(.05, timeout))
        if len(reads) == 1:
            clock.wall += clock_step
        return 200, dict(transaction=dict(action_nonce='accepted', action_id=7,
            transaction_state='accepted', pending=True))
    monkeypatch.setattr(client, '_get', get)
    result = client.wait(timeout=1, action_nonce='accepted')
    assert 1 <= clock.elapsed - 1000 < 1.01
    assert len(reads) > 1 and all(0 < timeout <= 1 for timeout in reads)
    assert result.transaction['action_nonce'] == 'accepted'
    assert result.transaction['transaction_state'] == 'accepted'


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_plain_wait_delivers_story_and_uses_one_elapsed_budget(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    reads = []
    story = dict(type='narration', text='The new line.', _seq=1)
    def get(path, *, timeout, **kwargs):
        reads.append((path, timeout))
        clock.sleep(min(.05, timeout))
        if len(reads) == 1:
            clock.wall += clock_step
        if path == '/state':
            since = int(kwargs.get('params', {}).get('since', 0))
            return 200, dict(status='playing', transcript=[story] if since < 1 else [])
        assert path in ('/pending', '/screen', '/status')
        return 200, {}
    monkeypatch.setattr(client, '_get', get)
    result = client.wait(timeout=1)
    assert 1 <= clock.elapsed - 1000 < 1.15
    assert result.events == [story]
    assert all(0 < timeout <= 1 for _, timeout in reads)


@pytest.mark.parametrize('clock_step', [-3600, 3600])
@pytest.mark.parametrize('stage', ['state', 'outcome', 'submission'])
def test_input_confirmation_budget_keeps_the_same_attempt(clock, monkeypatch, clock_step, stage):
    client = module.BridgeClient()
    posts = []
    jumped = False

    def step(boundary, timeout):
        nonlocal jumped
        assert 0 < timeout <= 1
        clock.sleep(min(.05, timeout))
        if boundary == stage and not jumped:
            clock.wall += clock_step
            jumped = True

    def state(*, timeout):
        step('state', timeout)
        return dict(instance_id='game', reset_generation=1,
                    pending_request=dict(type='input_request', id='prompt'))

    def get(path, *, params, timeout):
        assert path == '/input-result' and params['request_id'] == 'prompt'
        step('outcome', timeout)
        return 200, dict(request_id='prompt', instance_id='game', reset_generation=1,
                         status='pending' if posts else 'available')

    def post(path, body, *, timeout):
        assert path == '/act' and body['request_id'] == 'prompt'
        step('submission', timeout)
        posts.append(dict(body))
        return 200, dict(accepted=True)

    monkeypatch.setattr(client, 'state', state)
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    result = client.input_text('Owned name', deadline=clock.elapsed + 1)
    assert 1 <= clock.elapsed - 1000 < 1.01
    assert result['accepted'] and result['input_pending'] and not result['confirmed']
    assert len(posts) == 1 and client._pending_input['body'] == posts[0]
    monkeypatch.setattr(client, '_get', lambda *a, **kw: (200, dict(
        request_id='prompt', instance_id='game', reset_generation=1,
        status='resolved', success=True, resolved_by='external', input_nonce='native-input')))
    assert client.input_text('Owned name', request_id='prompt')['confirmed']
    assert len(posts) == 1 and client._pending_input is None


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_lost_input_retry_spacing_uses_elapsed_time(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    posts = []
    monkeypatch.setattr(client, 'state', lambda **kw: dict(
        instance_id='game', reset_generation=1,
        pending_request=dict(type='input_request', id='prompt')))

    def get(path, *, params, timeout):
        assert path == '/input-result'
        clock.sleep(min(.05, timeout))
        return 200, dict(request_id='prompt', instance_id='game', reset_generation=1,
                         status='available')

    def post(path, body, *, timeout):
        assert path == '/act' and 0 < timeout <= 2
        posts.append((clock.elapsed, dict(body)))
        if len(posts) == 1:
            clock.wall += clock_step
            return 0, dict(error='lost reply')
        return 200, dict(accepted=True)

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    result = client.input_text('Owned name', timeout=2)
    assert 2 <= clock.elapsed - 1000 < 2.01
    assert len(posts) == 2 and posts[1][0] - posts[0][0] >= 1
    assert posts[0][1] == posts[1][1] == client._pending_input['body']
    assert result['input_pending'] and not result['confirmed']
