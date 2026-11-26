"""Reset reads retained command evidence before discarding the old timeline."""
import copy

import pytest

from vnflight.bridge import GameState


@pytest.mark.parametrize('source', ['transcript', 'delivered'])
@pytest.mark.parametrize('pending', [False, True])
def test_reset_uses_retained_receipts_even_after_fast_nonce_cache_eviction(tmp_path, source, pending):
    game = GameState(storage_dir=str(tmp_path))
    receipt = dict(type='command_result', command='save', nonce='retained', success=True,
                   execution_pending=pending, _seq=1)
    if source == 'transcript':
        game.transcript.append(receipt)
    else:
        game._delivered_command_result_nonces['retained'] = receipt
    # A completed command can still have a queued recovery copy; the receipt
    # proves completion. A deferred command may only have its retained receipt.
    if not pending:
        game.pending_commands.append(dict(name='save', nonce='retained'))
    before = copy.deepcopy((game.transcript, game._delivered_command_result_nonces,
                            game.pending_commands))
    try:
        fields, _ = game._plan_reset()
        assert (game.transcript, game._delivered_command_result_nonces, game.pending_commands) == before
        rows = [row for row in fields['transcript'] if row.get('nonce') == 'retained']
        if pending:
            assert len(rows) == 1
            assert rows[0]['success'] is False and rows[0]['outcome_unconfirmed'] is True
            assert rows[0]['execution_pending'] is False
            assert fields['_delivered_command_result_nonces']['retained'] == rows[0]
        else:
            assert rows == []  # Do not invent a cancellation for completed work.
    finally:
        game._durability.close(5)
