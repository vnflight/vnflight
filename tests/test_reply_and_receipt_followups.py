"""Replies keep their timer, receipts, warnings and picture marks to the end."""
import hashlib
from types import SimpleNamespace as NS

import pytest

import build_vnflight
from vnflight import handlers, lib, process_ownership
from vnflight.surface_format import _format_pending_action_groups, _json_button_summary
from vnflight.wait_reconcile import _adopt_render, _carry_outage_note


def ticks(value, created_at, boot="boot"):
    return dict(pid=10, created_at=created_at, executable="/game", linux_start_ticks=value, linux_boot_id=boot)


@pytest.mark.parametrize("child, parent, before", [
    (ticks(500, 99.0), ticks(400, 100.0), False),  # The clock was set back; the ticks still agree.
    (ticks(300, 101.0), ticks(400, 100.0), True),
    (ticks(500, 99.0, "other"), ticks(400, 100.0), True),  # Ticks of another boot say nothing.
    (dict(created_at=99.0), dict(created_at=100.0), True),
    (dict(created_at=100.0), dict(created_at=100.0), False),
])
def test_start_order_uses_ticks_of_the_same_boot(child, parent, before):
    assert process_ownership._started_before(child, parent) is before


def test_a_read_failure_after_story_survives_the_newer_render():
    result = dict(ok=True, text="First.", warning="Own note.")
    note = "The story above was read; then the bridge stopped answering."
    _adopt_render(result, dict(text="Second.", warning=note, _outage_reported=True, _outage_note=note))
    assert result["warning"] == "Own note. " + note
    assert result["_outage_reported"] is True


def test_a_later_successful_read_retires_the_outage_note():
    note = "The bridge stopped answering."
    result = dict(ok=True, warning="Own note. " + note, _outage_reported=True, _outage_note=note)
    _carry_outage_note(result, dict(text="Second."))
    assert result == dict(ok=True, warning="Own note.")
    result = dict(warning=note, _outage_reported=True, _outage_note=note)
    _carry_outage_note(result, {})
    assert result == {}


def test_an_unrelated_warning_and_outage_mark_stay():
    result = dict(warning="Own note.", _outage_reported=True)
    _carry_outage_note(result, {})
    assert result == dict(warning="Own note.", _outage_reported=True)


def test_compact_sections_show_annotations_in_text_and_json():
    row = dict(label="Buy", annotation="3 coins", category="shop", screen="shop")
    extra = {"shop": dict(label="SHOP", hint="act_label", compact=True)}
    text = "\n".join(_format_pending_action_groups([row, dict(row, label="Sell", annotation="")], extra))
    assert "Buy \u2014 3 coins" in text and "Sell \u2014" not in text
    assert _json_button_summary({"shop": [row]}) == {"shop": ["Buy \u2014 3 coins"]}


def test_always_on_source_without_its_marker_matches_no_file(tmp_path):
    source = tmp_path / "vnflight.rpy"
    source.write_text("init python:\n    pass\n", encoding="utf-8")
    plain = hashlib.sha256(b"init python:\n    pass\n").hexdigest()
    assert lib._expected_fingerprints(source, False) == {plain}
    assert lib._expected_fingerprints(source, True) == set()


def test_pictures_are_prepared_from_the_finished_reply():
    """The prepared reply is sent as is, so later rewrites would never be seen."""
    source = open(handlers.__file__, encoding="utf-8").read()
    body = source[source.index("def attach_images("):source.index("return visual.attach(")]
    assert body.index("_finish_stream_reply(") < body.index("_name_menu_page_controls(")


@pytest.mark.parametrize("arguments, shim, dist", [
    (["--check"], True, True),
    (["--check", "--shim-only"], True, False),
    (["--check", "--single-file", "--output", "other.py"], False, True),
    (["--check", "--single-file", "--output", "other.py", "--shim-output", "other.rpy"], True, True),
])
def test_check_covers_what_the_same_build_writes(monkeypatch, arguments, shim, dist):
    calls = []
    monkeypatch.setattr(build_vnflight, "check_artifacts", lambda *args, **kw: calls.append(kw) or [])
    monkeypatch.setattr("sys.argv", ["build_vnflight.py", *arguments])
    build_vnflight.main()
    assert (calls[0]["check_shim"], calls[0]["check_dist"]) == (shim, dist)


def test_shim_only_check_ignores_stale_dist(tmp_path):
    shim = tmp_path / "vnflight.rpy"
    build_vnflight.build_shim(shim)
    assert build_vnflight.check_artifacts(tmp_path / "missing.py", shim, check_dist=False) == []
    shim.write_text("stale", encoding="utf-8")
    assert len(build_vnflight.check_artifacts(tmp_path / "missing.py", shim, check_dist=False)) == 1


@pytest.mark.parametrize("state", ["settled", "failed"])
@pytest.mark.parametrize("fmt", ["text", "quiet", "json"])
def test_a_finished_choice_without_output_does_not_block_the_next_act(monkeypatch, state, fmt):
    """An act sent without waiting, then a state read, already shows the new
    screen: refusing the next act only to repeat the receipt costs a turn."""
    from vnflight import act_handlers
    transaction = dict(transaction_state=state, admission_open=False, resolved_as="choice", success=True,
                       resolved_label="East",
                       action_nonce="first")
    monkeypatch.setattr(act_handlers, "handle_wait", lambda ctx, params: dict(transaction=dict(transaction)))
    nonces = iter(["first"])
    ctx = NS(output_format=fmt, client=NS(_next_auto_action_nonce=lambda: next(nonces, None),
                                             rendered_receipts=[],
                                             _active_action_nonces=()))
    import time
    call = NS(params={}, act_deadline=time.monotonic() + 5)
    assert act_handlers._drain_previous_action_before_act(ctx, call) is None


def test_a_menu_page_is_checked_once_per_reply():
    """A second, different answer would contradict pictures already prepared."""
    from vnflight.act_settle import act_story_handback_hint
    screen = sorted(handlers._GAME_MENU_PAGE_SCREENS)[0]
    answers = iter([(503, {}), (200, dict(context=dict(context="game_menu")))])
    ctx = NS(client=NS(_get=lambda *args, **kw: next(answers)))
    result = dict(warning=act_story_handback_hint(), _data=dict(buttons=[dict(screen=screen)]))
    handlers._name_menu_page_controls(ctx, result)
    handlers._name_menu_page_controls(ctx, result)
    assert result["warning"] == act_story_handback_hint()
    assert next(answers)[0] == 200  # The second read never happened.
