"""A retry can use absence only while the first send's evidence is complete."""
import pytest

from vnflight.bridge import GameState


def envelope(game, nonce='retry'):
    state = game.get_state()
    return dict(name='set', args={'setting': 'owned-fixture', 'value': 1}, nonce=nonce,
                **{key: state[key] for key in ('instance_id', 'reset_generation', 'command_replay_epoch')})


def test_lost_before_acceptance_can_resend_same_nonce_exactly_once(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    command = envelope(game)
    ok, _, absent = game.observe_command_result(command)
    assert not ok and absent['reason'] == 'command_not_received'
    assert absent['mutation_may_have_applied'] is False and absent['retry_safe']
    assert game.submit_command_with_ack(command)[0]
    assert game.submit_command_with_ack(command)[0]
    assert game.pending_commands == [command]
    ok, _, pending = game.observe_command_result(command)
    assert ok and pending['pending'] and 'command_not_received' != pending.get('reason')


@pytest.mark.parametrize('boundary', ['reset', 'restart', 'eviction'])
def test_original_window_cannot_claim_safe_absence_after_boundary(tmp_path, boundary):
    game = GameState(storage_dir=str(tmp_path))
    command = envelope(game)
    if boundary == 'restart':
        game = GameState(storage_dir=str(tmp_path))
    elif boundary == 'reset':
        game.reset()
    else:
        # Complete through the public event path, then exceed both bounded
        # evidence caches. No mutation of those caches is needed for this test.
        assert game.submit_command_with_ack(command)[0]
        game.push_event(dict(type='command_result', command='set', nonce='retry', success=True))
        for index in range(game._MAX_COMMAND_RESULT_NONCES + game._MAX_COMMAND_NONCES + 1):
            current = envelope(game, 'other-' + str(index))
            assert game.submit_command_with_ack(current)[0]
            game.push_event(dict(type='command_result', command='set', nonce=current['nonce'], success=True))
        assert 'retry' not in game._recent_command_nonces
        # Transcript receipts must expire too; retention is a separate bound.
        game.transcript.clear()
        assert game.get_state()['command_replay_epoch'] > command['command_replay_epoch']
    before = list(game.pending_commands)
    for operation in (game.observe_command_result, game.submit_command_with_ack):
        ok, _, outcome = operation(command)
        assert not ok and outcome['reason'] == 'command_replay_window_expired'
        assert outcome['mutation_may_have_applied'] is True and not outcome['retry_safe']
    assert game.pending_commands == before


def test_retained_nonce_reads_result_before_expired_window_guard(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    command = envelope(game)
    assert game.submit_command_with_ack(command)[0]
    for index in range(game._MAX_COMMAND_RESULT_NONCES + game._MAX_COMMAND_NONCES + 1):
        current = envelope(game, 'other-' + str(index))
        assert game.submit_command_with_ack(current)[0]
        game.push_event(dict(type='command_result', command='set', nonce=current['nonce'], success=True))
    assert game.get_state()['command_replay_epoch'] > command['command_replay_epoch']
    assert game.observe_command_result(command)[0]
    assert game.submit_command_with_ack(command)[0]
    assert game.pending_commands == [command]


def test_stateless_unknown_nonce_is_not_proof_of_non_acceptance(tmp_path):
    game = GameState(storage_dir=str(tmp_path))
    ok, _, outcome = game.observe_command_result(dict(name='set', nonce='unknown'))
    assert not ok and outcome['mutation_may_have_applied'] is True
    assert outcome['retry_safe'] is False


@pytest.mark.parametrize('lost_after_admission', [False, True])
def test_eviction_before_first_send_does_not_expire_later_recovery(tmp_path, lost_after_admission):
    game = GameState(storage_dir=str(tmp_path))
    game._MAX_COMMAND_NONCES = game._MAX_COMMAND_RESULT_NONCES = 4
    def finish(command):
        assert game.submit_command_with_ack(command)[0]
        game.push_event(dict(type='command_result', command='set',
                             nonce=command['nonce'], success=True))
    # Saturate the caches before minting the first envelope. Later traffic
    # evicts only these earlier admissions, which cannot be the missing send.
    for index in range(8):
        finish(envelope(game, 'before-' + str(index)))
    command = envelope(game)
    if lost_after_admission:
        assert game.submit_command_with_ack(command)[0]
    for index in range(3):
        finish(envelope(game, 'after-' + str(index)))
    ok, _, observation = game.observe_command_result(command)
    assert ok is lost_after_admission
    if lost_after_admission:
        assert observation['pending']
    else:
        assert observation['reason'] == 'command_not_received' and observation['retry_safe']
        assert not observation['mutation_may_have_applied']
    assert game.submit_command_with_ack(command)[0]
    assert game.submit_command_with_ack(command)[0]
    assert game.pending_commands == [command]


@pytest.mark.parametrize('position', [-1, True, 0.5, 999])
def test_replay_position_must_be_a_real_observed_admission(tmp_path, position):
    game = GameState(storage_dir=str(tmp_path))
    command = dict(envelope(game), command_replay_epoch=position)
    for operation in (game.observe_command_result, game.submit_command_with_ack):
        ok, _, result = operation(command)
        assert not ok and result['reason'] == 'command_replay_window_expired'
    assert not game.pending_commands
