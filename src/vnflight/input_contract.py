"""Public input records exclude masked values; delivery retains its private text."""

import hashlib
import json

from .action_outcome import refusal
from .decision import DECISION_TIMELINE_FIELDS


INPUT_PROMPT_CHANGED = "The text prompt changed before input was accepted. Read the new prompt with wait."


def input_prompt_changed_refusal() -> dict:
    return refusal("input_prompt_changed", INPUT_PROMPT_CHANGED, accepted=False,
                   confirmed=False, retry_safe=True, mutation_may_have_applied=False)


def input_prompt_identity(pending, decision) -> dict | None:
    """Pin one question and timeline without hashing any default or supplied answer."""
    if not isinstance(pending, dict) or pending.get("type") != "input_request" or not pending.get("id"):
        return None
    identity = {key: (decision or {}).get(key) for key in DECISION_TIMELINE_FIELDS}
    identity.update(id=pending["id"], seq=pending.get("_seq"),
                    prompt=pending.get("prompt"), masked=bool(pending.get("masked")),
                    prompt_unverified=bool(pending.get("prompt_unverified")))
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=True).encode("ascii")
    return dict(id=identity["id"], seq=identity["seq"], fingerprint=hashlib.sha256(encoded).hexdigest())


def public_input_record(record: dict) -> dict:
    private = {'attempt_id'}
    if record.get('masked') is True:
        private.update({"default", "value", "current", "text", "submitted_text"})
    return {key: value for key, value in record.items()
            if key not in private}


def input_request_finished(request: dict | None, events: list[dict]) -> bool:
    return bool(request and request.get("type") in {"input", "input_request"}
                and request.get("id") and any(
                    event.get("type") == "input_resolved"
                    and event.get("request_id") == request["id"] for event in events))
