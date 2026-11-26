"""A non-story dialog Return can lead to controls that are not story choices."""
import pytest

from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario


@pytest.mark.parametrize("successor", ["words", "unchanged", "blank", "disabled", "pre_receipt",
                                     "late_pre_receipt", "story_chrome", "story_words",
                                     "revision_only", "id_only", "malformed", "information"])
def test_dialog_return_owns_distinct_postreceipt_controls(monkeypatch, successor):
    now = fake_clock(monkeypatch)
    p = scenario()
    dialog = [dict(id="dialog:OK", display_label="OK", screen="dialog", index=1,
                   source="button", type="choice", action_names=["Return"], binding_revision=1)]
    words = [dict(id="word:" + word, display_label=word, screen="_focus_list", index=i,
                  source="button", type="other", action_names=["Curry"], binding_revision=i + 1)
             for i, word in enumerate(["happiness", "summer"], 1)]
    p.event("game_state", interactions=dialog)
    p.admit()
    frame_rows = words
    if successor == "unchanged":
        frame_rows = dialog
    elif successor == "blank":
        frame_rows = []
    elif successor == "revision_only":
        frame_rows = [dict(dialog[0], binding_revision=27)]
    elif successor == "id_only":
        frame_rows = [dict(dialog[0], id="new-OK")]
    elif successor == "malformed":
        frame_rows = [{}]
    elif successor == "information":
        frame_rows = [dict(words[0], is_caption=True)]
    elif successor == "disabled":
        frame_rows = [dict(words[0], disabled=True)]
    elif successor == "story_chrome":
        frame_rows = [dict(id="quick_menu:save", display_label="Save", type="nav", source="button")]
    if successor == "pre_receipt":
        p.event("game_state", interactions=frame_rows)
    story = successor.startswith("story_")
    receipt = p.final(interaction_type="choice", wait_after_action=story, story_entry=story)
    # A native Return ends the interaction. It does not request the shim's
    # same-interaction click_completed_nonce frame, unlike an in-place toggle.
    assert "click_render_pending" not in receipt
    if successor != "pre_receipt":
        fields = {"_source_seq": receipt["_source_seq"] - 1} if successor == "late_pre_receipt" else {}
        p.event("game_state", interactions=frame_rows, **fields)
    now[0] += 2
    transaction = p.game.get_action_transaction("one")
    if successor == "words":
        assert transaction["transaction_state"] == "settled", transaction
        assert transaction["settled_screen"]["interactions"] == words
    else:
        assert transaction["transaction_state"] == "applied", transaction
        assert not transaction.get("settle_observed")
