"""Real Ren'Py 6.99.12 callback test with local receipt capture, no bridge.

Runs only an isolated minimal game and save directory. It exercises a real load
while a click/rewind is queued, plus the legacy engine's rollback permission
facts. It does not claim HTTP or main-thread polling coverage.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

parser = argparse.ArgumentParser()
parser.add_argument('--core', type=Path, required=True)
args = parser.parse_args()
sdk = Path(os.environ.get('VNFLIGHT_RENPY6_SDK',
                          Path(__file__).resolve().parents[2] / 'renpy-6.99.12.4-sdk'))
for kind in ('click', 'rewind', 'remote'):
    run = Path(tempfile.gettempdir()) / ('vnflight_legacy_rewind_' + kind + '_' + str(time.time_ns()))
    game = run / 'game'
    game.mkdir(parents=True)
    shutil.copy2(args.core / 'vnflight.rpy', game / 'vnflight.rpy')
    (game / 'script.rpy').write_text('''
init python:
    config.name = "Legacy rewind/load probe"
    config.save_directory = "vnflight-legacy-rewind-probe"
    config.autosave_on_quit = False
init 1100 python:
    import json as _probe_json
    vnf_player.enabled = True
    vnf_player.auto_advance = False
    vnf_player.auto_advance_on_start = False
    _vnf_client.push_event = lambda *args, **kwargs: {"ok": True}
    _vnf_client.push_event_sync = lambda *args, **kwargs: {"ok": True}
    def _probe_tick():
        stage = renpy.session.get("probe_stage", 0)
        if stage == 0:
            renpy.session["probe_stage"] = 1
            renpy.end_interaction(True)
        elif stage == 1:
            renpy.session["probe_stage"] = 2
            if "KIND" == "click":
                _vnf_queue_native_click(Return("wrong"), "old", "old", nonce="native-old")
            else:
                _vnf_queue_native_command("rewind", {"nonce": "native-old"}, Rollback(force=False), kind="rollback")
            if "KIND" == "remote":
                # reset_bridge is transport only; use actual command/load
                # unwind and actual registered engine after-load callback.
                _vnf_client.reset_bridge = lambda *args, **kwargs: {"ok": True}
                _vnf_cmd_load("load", {"slot": "legacy-checkpoint"})
            else:
                renpy.load("legacy-checkpoint")
        elif stage == 2:
            renpy.session["probe_stage"] = 3
            facts = {}
            previous = config.rollback_enabled
            config.rollback_enabled = False
            facts["config"] = _vnf_rewind_refusal_reason() is not None
            config.rollback_enabled = previous
            previous = getattr(renpy.store, "_rollback", True)
            renpy.store._rollback = False
            facts["store"] = _vnf_rewind_refusal_reason() is not None
            renpy.store._rollback = previous
            context = renpy.game.context()
            previous = context.rollback
            context.rollback = False
            facts["context"] = _vnf_rewind_refusal_reason() is not None
            context.rollback = previous
            renpy.block_rollback()
            facts["checkpoint"] = _vnf_rewind_refusal_reason() is not None
            result = {"version": renpy.version_tuple, "kind": "KIND", "flags": facts,
                      "cache": _vnf_command_result_cache.get("native-old"),
                      "queued": _vnf_runtime._vnf_native_action_queue is not None,
                      "pending": _vnf_runtime.native_command_pending is not None}
            with open(config.basedir + "/result.json", "w") as stream:
                _probe_json.dump(result, stream)
            renpy.quit()
screen say(who, what):
    vbox:
        text what id "what"
    timer .5 action Function(_probe_tick)
label start:
    "Before legacy checkpoint."
    $ renpy.save("legacy-checkpoint")
    "After legacy checkpoint."
    $ renpy.quit()
'''.replace('KIND', kind), encoding='utf-8')
    command = [str(sdk / 'lib/windows-i686/python.exe'), '-EO', str(sdk / 'renpy.py'),
               str(run), '--savedir', str(run / 'saves')]
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('VNFLIGHT_', 'RENPY_'))}
    environment.update(RENPY_SKIP_MAIN_MENU='1', RENPY_SKIP_SPLASHSCREEN='1')
    print('PROBE', run, flush=True)
    with (run / 'process.txt').open('w', encoding='utf-8') as stream:
        child = subprocess.Popen(command, cwd=run, env=environment, stdout=stream,
                                 stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            child.wait(timeout=75)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            print('OWNED_PROCESS_CLEANUP', child.returncode, flush=True)
    assert child.returncode == 0, run
    result = json.loads((run / 'result.json').read_text(encoding='utf-8'))
    assert all(result['flags'].values()), result
    assert result['cache']['success'] is False and not result['queued'] and not result['pending'], result
    print('NATIVE_LEGACY_LOAD_PASS', json.dumps(result), flush=True)
