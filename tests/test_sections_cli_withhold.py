import json

import pytest

from test_sections_reveal import chooser, session
from vnflight import cli
from vnflight.sections import section_view


@pytest.mark.parametrize("all_folded", [False, True])
def test_withheld_cli_screen_hides_the_section_summary(monkeypatch, capsys, all_folded):
    screen = chooser(list_collapse="closed", group_collapse="closed" if all_folded else "open")
    rows = screen["game_state"]["screen_buttons"]
    if all_folded:
        rows[:] = [row for row in rows if row.get("_category")]
    ctx = session(screen)
    reader = ctx.client
    view = section_view(reader)
    if not all_folded:
        view["reveal"] = {"": {"demo_groups": True}}
    monkeypatch.setattr(cli, "_make_session", lambda *_: reader)
    monkeypatch.setattr(cli, "_cli_context", lambda *_: ctx)
    monkeypatch.setattr(cli, "_save_session", lambda *_: None)
    real_dispatch = cli.handle_tool
    def dispatch(*args):
        reply = real_dispatch(*args)
        assert reply.get("closed_sections"), reply
        # A late ordinary-lane observation at the CLI's final withholding boundary.
        reader._prefetched_events = [{"type": "narration", "_seq": 10, "text": "Unread first."}]
        return reply
    monkeypatch.setattr(cli, "handle_tool", dispatch)
    args = cli.build_parser().parse_args(["--json", "act", "Weapons"])
    assert cli.cmd_act(args, None) == 0
    result = json.loads(capsys.readouterr().out)
    if not all_folded:
        assert section_view(reader)["reveal"] == {"": {"demo_groups": True}}
    assert result.get("story_continues") and not result.get("closed_sections"), result
