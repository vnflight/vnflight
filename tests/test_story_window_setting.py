"""The act()/wait() story window: session setting, then configured default.

An agent once waited up to 184 s per act while a scene played.
The design: let agents choose (set_format story_window) and let the
operator set a default (vnflight.json story_window_seconds, per game or
top level); VNFLIGHT_STORY_WINDOW_SECONDS still wins over the file.
"""
import json
from types import SimpleNamespace as NS

import pytest

from vnflight import act_settle, handlers


def _ctx(config, game="echoes", window=None):
    document = {"reservations": {"L": {"game_id": game}}}
    client = NS(credential=NS(binding=NS(game_launch_id="L")), session_runtime=NS(document=document))
    ctx = handlers.HandlerContext(client=client, config=config)
    ctx.story_window = window
    return ctx


def test_the_file_setting_loads(monkeypatch, tmp_path):
    """The validator once rejected the documented key,
    so vnflight.json stopped loading and the window stayed at the default."""
    from vnflight.lib import _load_config

    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    (tmp_path / "vnflight.json").write_text(json.dumps({
        "story_window_seconds": 90,
        "games": {"echoes": {"name": "Echoes", "story_window_seconds": 45}},
    }), encoding="utf-8")

    assert _load_config(str(tmp_path))["story_window_seconds"] == 90
    ctx = _ctx(None)
    ctx.games_dir = str(tmp_path)
    assert handlers._story_window(ctx) == 45.0


@pytest.mark.parametrize("value", [True, "60", float("nan"), float("inf")])
def test_the_file_setting_must_be_a_finite_number(value):
    from vnflight.lib import _config_validation_error

    assert _config_validation_error({"story_window_seconds": value}) == (
        "story_window_seconds must be a number")
    assert _config_validation_error({"games": {"g": {"story_window_seconds": value}}}) == (
        "games.g.story_window_seconds must be a number")


def test_cli_reads_the_games_dir_config(tmp_path):
    from vnflight.cli import _cli_context

    ctx = _cli_context(NS(), NS(games_dir=str(tmp_path), json=False, quiet=False))
    assert ctx.games_dir == str(tmp_path)


def test_session_value_wins(monkeypatch):
    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    assert handlers._story_window(_ctx({"story_window_seconds": 90}, window=30.0)) == 30.0


def test_per_game_then_top_level_default(monkeypatch):
    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    config = {"story_window_seconds": 90, "games": {"echoes": {"story_window_seconds": 45}}}
    assert handlers._story_window(_ctx(config)) == 45.0
    assert handlers._story_window(_ctx(config, game="roadwarden")) == 90.0
    assert handlers._story_window(_ctx({})) is None


def test_operator_env_wins_over_the_file(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_STORY_WINDOW_SECONDS", "120")
    assert handlers._story_window(_ctx({"story_window_seconds": 45})) is None


@pytest.mark.parametrize("value,expected", [(5, 20.0), (60, 60.0), (10_000, act_settle.STORY_WINDOW_LIMITS[1]),
                                            ("60", None), (True, None), (float("nan"), None)])
def test_values_are_clamped_to_the_call_budget(value, expected):
    assert act_settle.clamp_story_window(value) == expected


def test_the_window_bounds_a_call_budget():
    assert act_settle.story_handback_seconds(300.0, 30.0) == 30.0
    assert act_settle.story_handback_seconds(30.0, 120.0) == 30.0


@pytest.mark.parametrize("configured, expected", [(None, 240.0), (45.0, 45.0)])
def test_act_uses_the_shared_window_and_honours_explicit_settings(monkeypatch, configured, expected):
    from test_handlers import _choice_handoff_settle, _choice_handoff_act_params

    monkeypatch.delenv("VNFLIGHT_STORY_WINDOW_SECONDS", raising=False)
    ctx = _ctx({"story_window_seconds": configured} if configured else {})
    seen = []

    def read(ctx, params):
        seen.append(params)
        return {"_interrupted": True}

    monkeypatch.setattr(handlers, "handle_wait", read)
    _choice_handoff_settle(ctx, {}, _choice_handoff_act_params(handlers.time.monotonic(), timeout=290))
    assert seen[0]["_handback_seconds"] == expected
    assert seen[0]["_act_story_handback"]


def test_settings_report_both_windows_when_they_differ():
    from vnflight.tool_text import render_tool_text
    text = render_tool_text("set_format", dict(ok=True, story_window_seconds=285.0, act_story_window_seconds=20.0))
    assert "act 20 s" in text and "wait 285 s" in text
