import os
import sys


sys.path.insert(
    0,
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"),
)


def test_generated_prompt_uses_canonical_act_command():
    from vnflight.lib import generate_prompt

    prompt = generate_prompt({"id": "demo", "name": "Demo Game"})
    # The prefix follows the layout (dist/ in a clone, flat in a release).
    from vnflight.lib import cli_command_hint
    prompt = prompt.replace(cli_command_hint(), "python vnflight.py")

    assert "python vnflight.py act <N|label>" in prompt
    assert "python vnflight.py act start" in prompt
    assert "python vnflight.py act 1" in prompt
    assert 'python vnflight.py act "Continue"' in prompt
    assert "python vnflight.py cmd start --wait" not in prompt
    assert "python vnflight.py choose" not in prompt
    assert "python vnflight.py click" not in prompt


def test_generated_prompt_lists_the_play_loop_verbs_not_raw_commands():
    from vnflight.lib import cli_command_hint, generate_prompt

    prompt = generate_prompt({"id": "demo", "name": "Demo Game"}).replace(cli_command_hint(), "python vnflight.py")
    for verb in ("wait", "act", "input", "state", "back / back_all", "advance", "rewind", "save / load",
                 "adjust", "drag"):
        assert "python vnflight.py " + verb in prompt
    assert "python vnflight.py cmd" not in prompt
    assert "stops when a choice is needed" not in prompt


def test_generated_prompt_repeats_the_games_dir_it_was_generated_with(tmp_path):
    # `--games-dir X prompt g` used to print `launch g --auto` without
    # X, so the agent's launch failed when the config was not beside the code.
    from vnflight.lib import cli_command_hint, generate_prompt

    prompt = generate_prompt({"id": "demo", "name": "Demo Game"}, str(tmp_path))
    prefix = '{} --games-dir "{}"'.format(cli_command_hint(), tmp_path.resolve())
    # Launch turns auto-advance on by default, so the line has no --auto.
    assert any(line.strip() == prefix + " launch demo" for line in prompt.splitlines())
    assert prefix + " act 1" in prompt
    assert "--games-dir" not in generate_prompt({"id": "demo", "name": "Demo Game"})


def test_readme_usage_launch_turns_auto_advance_on():
    # The Usage section's `launch my_game --wait` then `wait` used to
    # read one line at a time with the README's own minimal entry. Launch
    # now turns auto-advance on by default; --no-auto is the way out.
    from pathlib import Path

    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    usage = readme.split("# Usage", 1)[1].split("# What the agent sees", 1)[0]
    launch = [line for line in usage.splitlines() if " launch my_game" in line]
    assert launch and not any("--no-auto" in line for line in launch), launch
    assert "`--no-auto`" in usage
