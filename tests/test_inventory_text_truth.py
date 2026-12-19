"""Display data is literal and row metadata belongs to one occurrence."""
import pytest
from vnflight.format import format_event, format_state_text
from vnflight.handlers import _rendered_transcript_entries
from test_hidden_text import shim, VERSIONS


def test_transcript_continuation_is_marked_without_repeating_parent():
    event = dict(type="dialogue", character="Ada", text="First. More.",
                 extends="first", append_text=" More.")
    text = _rendered_transcript_entries([event])[0][2]
    assert "[continued]" in text and "More." in text and "First." not in text
    assert _rendered_transcript_entries([dict(type="narration", text=" \t\n")]) == []


def test_same_label_does_not_borrow_another_rows_annotation():
    event = dict(type="choice_request", choices=["Repeat", "Repeat"],
                 full_items=[dict(label="Repeat"), dict(label="Repeat", annotation="costs 5")])
    text = format_event(event, colour=False)
    assert "1: Repeat\n" in text
    assert "2: Repeat  (costs 5)" in text


@pytest.mark.parametrize("label", ["", " ", "\t"])
def test_legacy_choice_render_keeps_the_number_of_an_unlabelled_control(label):
    from vnflight.format import _build_pending, format_pending_text
    event = dict(type="choice_request", choices=["Left", label, "Right"])
    for text in (format_event(event, colour=False), format_pending_text(_build_pending(event))):
        assert "1: Left" in text
        assert "2: [unlabelled choice]" in text
        assert "3: Right" in text
        assert "4:" not in text


@pytest.mark.parametrize("nested", [False, True])
def test_info_lists_every_held_item(nested):
    from vnflight.info import build_info_tree, render_info
    items = ["item" + str(n) for n in range(12)]
    tree = build_info_tree(dict(stats={}, inventory=dict(current=items) if nested else items))
    text = render_info(tree, None, "text")["text"]
    assert text.startswith("--- INVENTORY (12) ---") and "item11" in text
    assert "items:" not in str(format_state_text(dict(inventory=items, status="running"), verbose=False))


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("tag", ["alt", "rt", "art"])
def test_hidden_text_intake_decodes_bytes_before_native_tokenizer(version, tag):
    plain = shim(version)["_vnf_plain_text"]
    text = "Đà Lạt {" + tag + "}hidden{/" + tag + "} visible %%"
    assert plain(text.encode("utf-8"), allow=set()) == plain(text, allow=set())
    assert "hidden" not in plain(text.encode("utf-8"), allow=set())
    assert plain("literal %%", allow=set()) == "literal %%"
