"""A restored frame's nested rows are checked as a posted frame's are."""
import pytest

from vnflight.shim_schema import shim_payload_error

BAD_ROWS = {"screen_buttons": [{"id": 5, "label": "x", "operations": ["fly"]}]}


@pytest.mark.parametrize("nested", ["game_state", "screen_content"])
def test_load_ready_rows_are_validated_wherever_they_sit(nested):
    assert shim_payload_error(dict(type="screen_content", **BAD_ROWS))
    frames = dict(game_state=dict(type="game_state"), screen_content=dict(type="screen_content"))
    frames[nested] = dict(frames[nested], **BAD_ROWS)
    assert shim_payload_error(dict(type="load_ready", restore_id="owned", pending_request=None, **frames))
    good = dict(type="load_ready", restore_id="owned", pending_request=None,
                game_state=dict(type="game_state"), screen_content=dict(type="screen_content", texts=[]))
    assert shim_payload_error(good) is None
