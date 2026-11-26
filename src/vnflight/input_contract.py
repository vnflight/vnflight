"""Public input records exclude masked values; delivery retains its private text."""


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
