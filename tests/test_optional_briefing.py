"""An unreadable optional briefing is its own game's problem, never the listing's."""
import json

import pytest

from vnflight import cli, lib


def _config(tmp_path):
    (tmp_path / "vnflight.json").write_text(json.dumps({"games": {
        "island": {"briefing_text": "Explore the island."},
        "inn": {"briefing": "inn.md"}}}), encoding="utf-8")
    (tmp_path / "inn.md").write_text("Innkeeper’s introduction.", encoding="cp1252")


def _run(tmp_path, capsys, *argv):
    args = cli.build_parser().parse_args(["--games-dir", str(tmp_path), *argv])
    rc = cli.COMMAND_MAP[args.command](args, None)
    return rc, capsys.readouterr().out


def test_discovery_reports_the_unreadable_briefing_on_its_own_game(tmp_path):
    _config(tmp_path)
    games = {game["id"]: game for game in lib.discover_games(str(tmp_path))}
    assert games["island"]["has_briefing"] and "briefing_error" not in games["island"]
    assert not games["inn"]["has_briefing"]
    assert "not valid UTF-8" in games["inn"]["briefing_error"]


@pytest.mark.parametrize("json_output", [True, False])
def test_games_lists_every_game_and_names_the_unreadable_briefing(tmp_path, capsys, json_output):
    _config(tmp_path)
    rc, out = _run(tmp_path, capsys, *(["--json"] if json_output else []), "games")
    assert rc == 0
    if json_output:
        listed = {game["id"]: game for game in json.loads(out)["games"]}
        assert listed["island"]["short_desc"] == "Explore the island."
        assert "not valid UTF-8" in listed["inn"]["briefing_error"]
    else:
        assert "Explore the island." in out and "briefing unreadable" in out


def test_briefing_of_another_game_still_reads_and_the_broken_one_says_why(tmp_path, capsys):
    _config(tmp_path)
    rc, out = _run(tmp_path, capsys, "--json", "briefing", "island")
    assert rc == 0 and json.loads(out)["briefing"] == "Explore the island."
    rc, out = _run(tmp_path, capsys, "--json", "briefing", "inn")
    assert rc == 1 and "not valid UTF-8" in json.loads(out)["error"]


def test_auto_discovered_game_with_an_unreadable_briefing_is_still_listed(tmp_path):
    for name in ("alpha", "beta"):
        (tmp_path / name / "game").mkdir(parents=True)
        (tmp_path / name / "game" / "vnflight.rpy").write_text("", encoding="utf-8")
    (tmp_path / "alpha" / "game_briefing.md").write_bytes(b"Caf\xe9 story.")
    (tmp_path / "beta" / "game_briefing.md").write_text("Beta story.", encoding="utf-8")
    games = {game["id"]: game for game in lib.discover_games(str(tmp_path))}
    assert games["beta"]["short_desc"] == "Beta story."
    assert "not valid UTF-8" in games["alpha"]["briefing_error"]
