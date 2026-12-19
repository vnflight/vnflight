"""Launch shows the title controls it records, and records only what it shows."""
from argparse import Namespace
from unittest.mock import patch

import pytest

from test_cli import FakeClientState
from test_tree_sections import _scraped_button_state, acted, session
from vnflight import cli
from vnflight.handlers import handle_tool
from vnflight.presented_table import shown_decision_snapshot


def _args(as_json=False):
    return Namespace(game="owned", bridge="http://bridge", games_dir=None, fast_forward=False,
                     auto=True, timeout=None, save_slot=None, quiet=False, json=as_json,
                     wait=False, target_slot=None, token=None, defer_default_profile=True)


def _title(compact):
    row = dict(id="owned:start", label="Start game", screen="main_menu", actions=["Start"])
    if compact:
        row["_category"] = "navigation"  # Rendered as "Start game | ..." without a number.
    return {"context": {"context": "main_menu", "available_commands": ["start", "quit"]},
            "status": "running", "game_state": {"screen_buttons": [row]}}


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("compact", [False, True], ids=["numbered", "compact"])
def test_launch_displays_the_button_it_records(capsys, as_json, compact):
    ctx = session(_title(compact))
    saved = []
    with patch.object(cli, "launch_game", return_value=(True, "Launched", 1)), \
            patch.object(cli, "_make_session", return_value=ctx.client), \
            patch.object(cli, "_save_session", side_effect=lambda *a: saved.append(shown_decision_snapshot(a[0]))), \
            patch.object(cli.time, "sleep", return_value=None):
        assert cli.cmd_launch(_args(as_json), FakeClientState()) == 0
    printed = capsys.readouterr().out
    assert "Start game" in printed, printed
    assert "Start game" in str(saved), saved
    assert "title screen is up" not in printed and "available_commands" not in printed
    result = handle_tool(ctx, "act", {"target": "start", "wait": False})
    assert acted(ctx), result


def test_title_polls_the_launch_does_not_show_record_nothing(capsys):
    """A poll whose view launch discards keeps its rows private: the next
    act cannot reach a control the reader never saw."""
    ctx = session(_title(compact=True))
    real = cli._private_state_read

    def unshown(context, fmt):
        result = real(context, fmt)
        # The real read ran; treat its view as having nothing to show.
        return {key: value for key, value in result.items() if key not in ("controls", "buttons", "_data")}

    saved = []
    with patch.object(cli, "launch_game", return_value=(True, "Launched", 1)), \
            patch.object(cli, "_make_session", return_value=ctx.client), \
            patch.object(cli, "_private_state_read", side_effect=unshown), \
            patch.object(cli, "_save_session", side_effect=lambda *a: saved.append(shown_decision_snapshot(a[0]))), \
            patch.object(cli.time, "sleep", return_value=None):
        assert cli.cmd_launch(_args(), FakeClientState()) == 0
    printed = capsys.readouterr().out
    assert "title screen is up" in printed and "Start game" not in printed, printed
    assert "Start game" not in str(saved), saved
    assert "Start game" not in str(shown_decision_snapshot(ctx.client))
    result = handle_tool(ctx, "act", {"target": "start", "wait": False})
    assert not acted(ctx), result


def test_title_hint_describes_the_last_poll(capsys):
    title = {"context": {"context": "main_menu", "available_commands": ["start"]}, "game_state": {}}
    story = {"context": {"context": "in_game"}, "game_state": {}}
    ctx = session(story)
    polls = [title]  # One unpopulated title poll, then the story.
    with patch.object(cli, "launch_game", return_value=(True, "Launched", 1)), \
            patch.object(cli, "_make_session", return_value=ctx.client), \
            patch.object(ctx.client, "state", side_effect=lambda: polls.pop(0) if polls else story), \
            patch.object(cli, "_save_session"), patch.object(cli.time, "sleep", return_value=None):
        assert cli.cmd_launch(_args(), FakeClientState()) == 0
    printed = capsys.readouterr().out
    assert "title screen is up" not in printed, printed


def _launched(ctx, **extra):
    patches = [patch.object(cli, "launch_game", return_value=(True, "Launched", 1)),
               patch.object(cli, "_make_session", return_value=ctx.client),
               patch.object(cli, "_save_session"), patch.object(cli.time, "sleep", return_value=None)]
    patches += [patch.object(ctx.client, name, side_effect=fn) for name, fn in extra.items()]
    return patches


def _run(patches, args):
    from contextlib import ExitStack
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return cli.cmd_launch(args, FakeClientState())


def test_a_title_frame_with_only_disabled_rows_is_polled_again(capsys):
    """A fade-in frame lists the title's buttons disabled: launch polls on
    and shows the frame whose control can be used."""
    enabled = _title(compact=False)
    fading = _title(compact=False)
    fading["game_state"] = {"screen_buttons": [dict(enabled["game_state"]["screen_buttons"][0], sensitive=False)]}
    ctx = session(enabled)
    reads = []

    def state(*args, **kwargs):
        reads.append(1)
        return _scraped_button_state(fading if len(reads) <= 4 else enabled)

    assert _run(_launched(ctx, state=state), _args()) == 0
    printed = capsys.readouterr().out
    assert len(reads) > 4, reads
    assert "Start game" in printed and "disabled" not in printed.lower(), printed
    result = handle_tool(ctx, "act", {"target": "Start game", "wait": False})
    assert acted(ctx), result


def test_launch_json_prints_one_object_per_reply(capsys):
    ctx = session(_title(compact=False))
    assert _run(_launched(ctx), _args(as_json=True)) == 0
    printed = capsys.readouterr().out.strip()
    assert printed and "\n\n" not in printed, printed


def test_the_polls_waiting_for_the_title_read_privately(capsys):
    """The polls that wait for the title deliver nothing: the client reads
    them as private, so its own read caches stay as they were."""
    ctx = session({"context": {"context": "in_game"}, "game_state": {}})
    modes = []
    real = ctx.client.state

    def state(*args, **kwargs):
        modes.append(getattr(ctx.client, "_private_state_read", False))
        return real(*args, **kwargs)

    assert _run(_launched(ctx, state=state), _args()) == 0
    assert modes and all(modes), modes


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_a_title_behind_unread_story_points_to_wait(capsys, as_json):
    """A studio card or title line still unread ahead of the title is read
    with wait; state would only say so."""
    ctx = session(_title(compact=False))
    unread = {"unread_story": True, "controls": [], "game_status": "unread_story"}
    with patch.object(cli, "launch_game", return_value=(True, "Launched", 1)), \
            patch.object(cli, "_make_session", return_value=ctx.client), \
            patch.object(cli, "_private_state_read", return_value=unread) as probe, \
            patch.object(cli, "_save_session"), patch.object(cli.time, "sleep", return_value=None):
        assert cli.cmd_launch(_args(as_json), FakeClientState()) == 0
    # Only wait reads the queued story: the first such probe ends the polls.
    assert probe.call_count == 1
    printed = capsys.readouterr().out
    if as_json:
        assert '"unread_story": true' in printed, printed
    else:
        assert "`wait`" in printed and "`state`" not in printed, printed
