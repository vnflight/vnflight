"""A wait that withholds a menu for its unread prompt says story is waiting,
never "No new dialogue or decision yet"."""
from types import SimpleNamespace as NS

from vnflight import handlers
from vnflight.format import format_wait_text


def test_withheld_menu_marks_unread_story(monkeypatch):
    monkeypatch.setattr(handlers, "_decision_prefix_delivered", lambda ctx, raw: False)
    ctx = NS(client=NS(state=lambda timeout=None: {
        "pending_request": {"type": "choice_request", "id": "m", "choices": ["A friend", "Run away"]}}))
    data = {"pending": {"id": "m", "choices": ["A friend", "Run away"]},
            "_pending_raw": {"id": "m", "choices": ["A friend", "Run away"]}}
    handlers._replace_stale_pending_from_state(ctx, data, deadline=None)
    assert "pending" not in data and data["unread_story"] is True
    out = format_wait_text(data, fmt="text")
    assert out.get("unread_story") is True
    assert "unread story" in out.get("pacing_guidance", "")
