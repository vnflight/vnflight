"""Command observation keeps one budget when the system clock changes."""
import pytest

from vnflight import client as module
from test_client_elapsed_clock import clock
from test_load_readiness import client as load_client, frame


@pytest.mark.parametrize('clock_step', [-3600, 3600])
@pytest.mark.parametrize('stage', ['preflight', 'submission', 'receipt'])
@pytest.mark.parametrize('deferred', [False, True])
def test_command_budget_survives_each_transport_boundary(clock, monkeypatch, clock_step, stage, deferred):
    client = module.BridgeClient()
    calls = []
    jumped = False
    polls = 0
    story = dict(type='narration', text='Still observing the command.', _seq=1)

    def step(boundary, timeout):
        nonlocal jumped
        calls.append((boundary, timeout))
        clock.sleep(min(.05, timeout))
        if stage == boundary and not jumped:
            jumped = True
            clock.wall += clock_step

    def get(path, *, timeout, **kwargs):
        assert path == '/state'
        step('preflight', timeout)
        return 200, dict(instance_id='owned', reset_generation=1,
                         command_replay_epoch=0, transcript=[], event_counter=0)

    def post(path, data, *, timeout):
        assert path == '/command' and data['nonce'] == 'observed'
        step('submission', timeout)
        return 200, dict(accepted=True)

    def poll(*, timeout, include_prefetched):
        nonlocal polls
        assert include_prefetched is False
        step('receipt', timeout)
        polls += 1
        if polls != 1:
            return []
        ack = dict(type='command_result', command='owned_counter', nonce='observed',
                   success=True, execution_pending=True, expected_duration=300, _seq=2)
        return [story, ack] if deferred else [story]

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    monkeypatch.setattr(client, 'poll', poll)
    result = client.command('owned_counter', amount=1, _fresh_nonce='observed',
                            _deadline=clock.elapsed + 1)
    assert 1 <= clock.elapsed - 1000 < 1.15
    assert all(0 < timeout <= 1 for _, timeout in calls)
    assert sum(boundary == 'submission' for boundary, _ in calls) == 1
    assert result['mutation_may_have_applied'] and not result['confirmed']
    assert result['command_nonce'] == 'observed'
    assert client._take_held_events() == [story]


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_load_budget_keeps_its_pending_identity_and_fresh_story(clock, monkeypatch, clock_step):
    client = load_client()
    reads = []
    story = dict(type='narration', text='After the restore boundary.', _seq=12)

    def get(path, *, params, timeout):
        assert path == '/state'
        reads.append(timeout)
        clock.sleep(min(.05, timeout))
        if len(reads) == 1:
            clock.wall += clock_step
        return 200, frame(rows=[story] if int(params.get('since', 0)) < 12 else [])

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('An applied load was submitted again'))
    result = client._wait_load_ready('load', 1)
    assert 1 <= clock.elapsed - 1000 < 1.01
    assert len(reads) > 1 and all(0 < timeout <= 1 for timeout in reads)
    assert result['pending'] and result['applied'] and not result['presentation_ready']
    assert client._pending_load['nonce'] == 'load'
    assert client._take_held_events() == [story]
    monkeypatch.setattr(client, '_get', lambda *a, **kw: (200, frame(ready=True)))
    assert client._wait_load_ready('load', .5)['presentation_ready']


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_save_protocol_check_spends_only_elapsed_submission_time(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    posts = []

    def status(path, *, timeout):
        assert path == "/status" and timeout == 1
        clock.sleep(.1)
        clock.wall += clock_step
        return 200, dict(shim_protocol_version=module.SHIM_PROTOCOL_VERSION)

    def post(path, data, *, timeout):
        posts.append((path, data, timeout))
        return 200, dict(accepted=True)

    monkeypatch.setattr(client, '_get', status)
    monkeypatch.setattr(client, '_post', post)
    result = client._send_command('save', {'slot': 'owned-checkpoint'}, 'save-clock', timeout=1)
    assert result.ok
    assert len(posts) == 1 and posts[0][0] == '/command'
    assert posts[0][1]['nonce'] == 'save-clock'
    assert posts[0][2] == pytest.approx(.9)


@pytest.mark.parametrize('clock_step', [-3600, 3600])
def test_proven_unsent_command_retry_uses_the_remaining_submission_budget(clock, monkeypatch, clock_step):
    client = module.BridgeClient()
    original = dict(name='owned_counter', nonce='same-command', args={'amount': 1},
                    instance_id='owned', reset_generation=1, command_replay_epoch=0)
    client._uncertain_command_submissions['same-command'] = original
    posts = []

    def post(path, data, *, timeout):
        posts.append((path, data, timeout))
        assert data == original
        if path == '/command-result':
            clock.sleep(.1)
            clock.wall += clock_step
            return 409, dict(reason='command_not_received', accepted=False,
                             retry_safe=True, mutation_may_have_applied=False)
        assert path == '/command'
        return 200, dict(accepted=True)

    monkeypatch.setattr(client, '_post', post)
    result = client._send_command('owned_counter', nonce='same-command', timeout=1, observe_only=True)
    assert result.ok
    assert [path for path, _, _ in posts] == ['/command-result', '/command']
    assert posts[1][2] == pytest.approx(.9)
