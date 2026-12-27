"""The title screen's controls never arrive ahead of the ending that led there."""
import pytest
from vnflight import handlers
from scripted_game import call, running_bridge, virtual_clock, virtual_game  # noqa: F401


def _title(g):
    button = dict(id="b1", screen="main_menu", label="Begin", actions=["Start"], action_strs=["Start()"], index=1)
    row = dict(id="b1", index=1, source="button", type="other", screen="main_menu", display_label="Begin",
               action_names=["Start"], action_strs=["Start()"])
    g.ev("screen_content", screens=["main_menu"], buttons=[button], interactions=[row], texts=["A Title"],
         main_menu=True, title_showing=True, choices_covered=False, modal_screens=[])
    g.frame([row], [button], new=True)


@pytest.mark.parametrize("unread", ["ending", "left_to_title", None])
def test_late_title_waits_for_its_ending(virtual_game, unread):
    """A reply that ran out of time looks once more for a decision. A title
    that opened meanwhile is shown only when its ending was delivered."""
    g = virtual_game("late-title-%s" % unread)
    g.ev("narration", text="The last line.")
    g.frame(new=True)
    _, text, _ = call(g.ctx, "wait", dict(timeout=1))
    assert "The last line." in text
    g.ev("game_started")
    if unread:
        g.ev(unread, **(dict(basis="inferred", adapter_declared=False) if unread == "ending" else {}))
    _title(g)
    data = {"story": [{"type": "narration", "text": "The last line."}]}
    handlers._merge_current_decision(g.ctx, data)
    assert bool(data.get("buttons")) is (unread is None)
    # The next read delivers both, in order.
    _, text, _ = call(g.ctx, "wait", dict(timeout=5))
    assert "Begin" in text
    if unread:
        note = "[Ending reached" if unread == "ending" else "[Returned to the title.]"
        assert text.index(note) < text.index("Begin")