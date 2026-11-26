"""Outcome of a blocked request, classified by identity rather than lock site."""
from dataclasses import dataclass
from enum import Enum


class TransactionJournalError(RuntimeError):
    """Journal recovery is unavailable; retain the identity and retry."""


class GenerationTransitionError(RuntimeError):
    """A durable transition cannot publish; bridge restart is required."""


_ERROR_POLICY = (
    (GenerationTransitionError, 'permanent'),
    (TransactionJournalError, 'storage'),
    (OSError, 'storage'),
)


def operation_error_class(error):
    return next((policy for kind, policy in _ERROR_POLICY if isinstance(error, kind)),
                'unexpected')


class SlotLifecycle(str, Enum):
    OPEN = 'open'
    SEALING = 'sealing'
    FENCED = 'fenced'
    FAULTED = 'faulted'
    CLOSED = 'closed'


class ApplicationEvidence(str, Enum):
    REFUSED = 'refused_before_admission'
    ACCEPTED = 'accepted_not_durable'
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class AdmissionOutcome:
    applied: str
    retry: str
    reason: str

    @classmethod
    def blocked(cls, kind, *, evidence=ApplicationEvidence.UNKNOWN, lifecycle=SlotLifecycle.OPEN):
        unapplied = evidence == ApplicationEvidence.REFUSED and kind != 'replay'
        if lifecycle == SlotLifecycle.CLOSED and kind == 'mutation':
            return cls('no' if unapplied else 'unknown', 'never', 'slot_closed')
        if lifecycle == SlotLifecycle.FAULTED and kind != 'read':
            return cls('no' if unapplied else 'unknown', 'never',
                       'generation_transition_failed')
        if kind == 'read' or unapplied:
            return cls('no', 'same_id', 'reservation_busy')
        return cls('unknown', 'same_id', 'event_journal_unavailable')

    @classmethod
    def for_exception(cls, kind, exc, *, lifecycle=SlotLifecycle.OPEN):
        if operation_error_class(exc) == 'permanent':
            lifecycle = SlotLifecycle.FAULTED
        evidence = (ApplicationEvidence.REFUSED if getattr(exc, 'not_applied', False)
                    else ApplicationEvidence.UNKNOWN)
        return cls.blocked(kind, evidence=evidence, lifecycle=lifecycle)

    def response(self):
        status, message = {
            'slot_closed': (409, 'Slot is closed.'),
            'generation_transition_failed': (409, 'Generation publication failed; restart the bridge and observe retained outcomes before retrying any input.'),
            'reservation_busy': (503, 'Reservation is busy; retry the same request.'),
            'event_journal_unavailable': (503, 'Storage lane is busy; retry the same identity.'),
        }[self.reason]
        return status, dict(error=self.reason, reason=self.reason, message=message,
            applied=self.applied, retry=self.retry, retryable=self.retry != 'never',
            outcome='not_applied' if self.applied == 'no' else 'unconfirmed')
