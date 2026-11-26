"""Aggregate scoped reset receipts without losing any target's outcome."""


def summarize_reset(rows):
    outcomes = {row['outcome'] for row in rows}
    incomplete = outcomes - {'reset', 'already_applied', 'retired'}
    retry = bool(incomplete & {'busy', 'unconfirmed', 'persistence_failed'})
    applied = bool(outcomes & {'reset', 'already_applied'})
    faulted = 'generation_transition_failed' in incomplete
    return dict(
        ok=not incomplete,
        outcome=('no_targets' if not rows else 'completed' if not incomplete else
                 'partial' if applied else 'unconfirmed' if 'unconfirmed' in incomplete else
                 'scope_changed' if incomplete == {'scope_changed'} else
                 'restart_required' if faulted else 'not_applied'),
        retryable=retry,
        retain_identity=bool(incomplete - {'scope_changed'}),
        status=503 if retry else 409 if incomplete else 200,
        error_reason=('generation_transition_failed' if faulted else
                      'reset_scope_changed' if not retry else
                      'reservation_busy' if incomplete <= {'busy', 'scope_changed'} else
                      'event_journal_unavailable') if incomplete else None,
    )


def reset_lines(rows):
    descriptions = {
        'reset': 'reset applied', 'already_applied': 'already applied; no new reset',
        'retired': 'slot retired', 'busy': 'not applied; retry the same reset',
        'unconfirmed': 'unconfirmed; reconcile the same reset',
        'persistence_failed': 'storage unavailable; reconcile the same reset',
        'scope_changed': 'target changed; observe this slot before another reset',
        'generation_transition_failed': 'restart the bridge; observe retained outcomes',
    }
    return ['Slot {}: {}.'.format(row['slot_id'], descriptions.get(row.get('outcome'),
                'outcome unavailable; observe this slot before retrying')) for row in rows]
