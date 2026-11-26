"""Prepared owned-project NVL acceptance; run only with coordinator approval.

No bridge, player saves, or game scripts are used. This exercises the actual
focus finder, poller timer, Viewport rendering, and native Adjustment changes.
It does not claim public-act receipt timing or physical mouse-input acceptance.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


SCRIPT = r'''
init python:
    config.name = "Owned NVL scroll acceptance"
    config.screen_width = 640
    config.screen_height = 360
    config.autosave_on_quit = False
    def _nvl_probe_check(condition, message):
        if not condition:
            raise AssertionError(message)
    def _nvl_probe_setup():
        global _nvl_probe_adj, _nvl_probe_height, _nvl_probe_phase
        global _nvl_probe_samples, _nvl_probe_results, _nvl_probe_started
        _vnf_client._closed = True
        _vnf_client.push_event = lambda *a, **k: None
        _vnf_client.push_event_sync = lambda *a, **k: None
        vnf_player.enabled = True
        vnf_player.auto_advance = False
        vnf_player.allow_user_override = True
        vnf_player.pause_timeout = None
        vnf_player.screenshot_enabled = False
        vnf_player.nvl_auto_scroll = True
        vnf_player.nvl_auto_scroll_delay = .3
        vnf_player.nvl_auto_scroll_speed = 100
        _vnf_scroll.reset()
        _nvl_probe_adj = renpy.ui.adjustment()
        _nvl_probe_height = 600
        _nvl_probe_phase = "warm"
        _nvl_probe_started = _vnf_time.time()
        _nvl_probe_samples = _VNF_NATIVE_LIST_TYPE()
        _nvl_probe_results = _VNF_NATIVE_DICT_TYPE()
    def _nvl_probe_tick():
        global _nvl_probe_phase, _nvl_probe_height, _nvl_probe_started
        adj = _vnf_find_nvl_viewport_adj()
        now = _vnf_time.time()
        if adj is None:
            _nvl_probe_check(now - _nvl_probe_started < 4, "Native focus discovery did not find nvl Viewport")
            return
        _nvl_probe_check(adj is _nvl_probe_adj, "Finder returned a different adjustment")
        busy = _vnf_nvl_scroll_in_progress()
        elapsed = now - _nvl_probe_started
        _nvl_probe_samples.append(dict(phase=_nvl_probe_phase, elapsed=elapsed,
            value=adj.value, range=adj.range, page=adj.page, busy=busy))
        if _nvl_probe_phase == "warm":
            _nvl_probe_check(adj.range == 400 and adj.page == 200, "Unexpected native geometry")
            if adj.value == 400 and not busy:
                _nvl_probe_height = 640
                _nvl_probe_phase = "growth_pending"
                _nvl_probe_started = now
                renpy.restart_interaction()
        elif _nvl_probe_phase == "growth_pending":
            if adj.range == 440:
                _nvl_probe_check(adj.value == 400, "Growth reset or moved the viewer position")
                _nvl_probe_phase = "growth"
                _nvl_probe_started = now
        elif _nvl_probe_phase == "growth":
            _nvl_probe_check(adj.value >= 400, "Scroll moved backward")
            if adj.value > 400 and "growth_first_move" not in _nvl_probe_results:
                _nvl_probe_results["growth_first_move"] = elapsed
            if adj.value == 440 and "growth_bottom" not in _nvl_probe_results:
                _nvl_probe_results["growth_bottom"] = elapsed
            if adj.value == 440 and not busy:
                _nvl_probe_check(.1 <= _nvl_probe_results["growth_first_move"] < 1.5,
                                 "Growth did not resume from current position after delay")
                _nvl_probe_check(_nvl_probe_results["growth_bottom"] < 2,
                                 "Growth traversed old pixels before reaching bottom")
                _nvl_probe_check(elapsed - _nvl_probe_results["growth_bottom"] >= 1.8,
                                 "Bottom grace was skipped")
                _nvl_probe_results["growth_settled"] = elapsed
                adj.change(120)
                _nvl_probe_phase = "retreat"
                _nvl_probe_started = now
        elif _nvl_probe_phase == "retreat":
            if elapsed < .2:
                _nvl_probe_check(adj.value == 120, "Viewer retreat immediately overwritten")
            if elapsed >= .9:
                _nvl_probe_check(145 <= adj.value <= 210, "Retreat did not rebase pacing")
                _nvl_probe_results["retreat_value"] = adj.value
                _vnf_set_config_key("nvl_auto_scroll", False)
                _nvl_probe_phase = "disabled"
                _nvl_probe_started = now
        elif _nvl_probe_phase == "disabled":
            _nvl_probe_check(adj.value == _nvl_probe_results["retreat_value"], "Disabled scroll moved")
            _nvl_probe_check(not busy, "Disabled scroll held observation")
            if elapsed >= 1.2:
                _vnf_set_config_key("nvl_auto_scroll", True)
                _nvl_probe_phase = "resumed"
                _nvl_probe_started = now
        elif _nvl_probe_phase == "resumed":
            delta = adj.value - _nvl_probe_results["retreat_value"]
            if elapsed < .2:
                _nvl_probe_check(delta == 0, "Disabled time was counted on resume")
            if elapsed >= .9:
                _nvl_probe_check(25 <= delta <= 90, "Resume did not restart local pacing")
                import json
                _nvl_probe_results["engine"] = list(renpy.version_tuple)
                _nvl_probe_results["samples"] = list(_nvl_probe_samples)
                _nvl_probe_results["success"] = True
                with open(config.basedir + "/result.json", "w") as stream:
                    json.dump(_nvl_probe_results, stream)
                renpy.quit()

screen nvl():
    viewport:
        id "owned_nvl_viewport"
        xysize (400, 200)
        draggable True
        arrowkeys True
        yadjustment _nvl_probe_adj
        fixed:
            xysize (400, _nvl_probe_height)
            add Solid("#345678")
            text "Owned scrolling page" ypos 10
            text "Appended content" ypos (_nvl_probe_height - 30)

screen nvl_probe_control():
    timer .05 action Function(_nvl_probe_tick) repeat True

label start:
    $ _nvl_probe_setup()
    show screen nvl
    show screen vnf_command_poller
    show screen nvl_probe_control
    $ renpy.pause(25, hard=True)
    $ _nvl_probe_check(False, "Native acceptance timed out before all phases completed")
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('engine', choices=['r6', 'r7', 'r8'])
    parser.add_argument('--engine-root', required=True, type=Path)
    parser.add_argument('--runs', type=Path,
                        default=Path(tempfile.gettempdir()) / 'vnflight_nvl_scroll')
    args = parser.parse_args()
    core = Path(__file__).resolve().parents[1]
    run = args.runs.resolve() / (args.engine + '_' + str(time.time_ns()))
    game = run / 'game'
    game.mkdir(parents=True)
    shutil.copyfile(core / 'vnflight.rpy', game / 'vnflight.rpy')
    (game / 'script.rpy').write_text(SCRIPT, encoding='utf-8')
    sdk = args.engine_root.resolve()
    if args.engine == 'r6':
        command = [str(sdk / 'lib/windows-i686/python.exe'), '-EO', str(sdk / 'renpy.py')]
    else:
        folder = 'py2-windows-x86_64' if args.engine == 'r7' else 'py3-windows-x86_64'
        command = [str(sdk / 'lib' / folder / 'python.exe'), str(sdk / 'renpy.py')]
    command += [str(run), '--savedir', str(run / 'saves')]
    env = {k: v for k, v in os.environ.items() if not k.startswith(('VNFLIGHT_', 'RENPY_'))}
    env.update(RENPY_SKIP_MAIN_MENU='1', RENPY_SKIP_SPLASHSCREEN='1',
               VNFLIGHT_ENABLED='0', VNFLIGHT_BRIDGE_URL='http://127.0.0.1:1')
    print('OWNED_RUN', run, flush=True)
    with (run / 'process.txt').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(command, cwd=run, env=env, stdout=log, stderr=subprocess.STDOUT,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            child.wait(timeout=45)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    assert child.returncode == 0, (child.returncode, run)
    result = json.loads((run / 'result.json').read_text())
    assert result['engine'][:3] == {'r6': [6, 99, 12], 'r7': [7, 5, 2], 'r8': [8, 5, 2]}[args.engine]
    assert result['success'] and result['growth_bottom'] < 2
    assert {row['phase'] for row in result['samples']} >= {'warm', 'growth', 'retreat', 'disabled', 'resumed'}
    result['shim_sha256'] = hashlib.sha256((game / 'vnflight.rpy').read_bytes()).hexdigest()
    (run / 'accepted.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k != 'samples'}), flush=True)


if __name__ == '__main__':
    main()
