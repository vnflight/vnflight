"""Owned dialog -> plain ui.interact buttons, through the public CLI.

Use --engine r6/r7/r8 and --engine-root for the Ren'Py SDK (r6: renpy-6.99.12.4-sdk).
No commercial game files are read. Private credentials remain under --runs.
Run engines sequentially; each run owns its bridge, process and save directory.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

SCRIPT = r'''
init -999 python:
    import os
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
    config.name = "Owned dialog completion"
    config.screen_width = 640
    config.screen_height = 360
    config.save_directory = None
    config.savedir = os.path.join(config.basedir, "saves")
init python:
    def owned_word(word):
        return word
screen main_menu():
    tag menu
    textbutton "Start" action Start()
screen dialog():
    modal True
    textbutton "OK" action Return(True) xalign .5 yalign .5
screen say(who, what):
    text what id "what"
label start:
    $ vnf_player.auto_advance = False
    $ vnf_player.auto_skip_single_choice = False
    $ vnf_player.pause_timeout = None
    call screen dialog
    python:
        ui.vbox(xalign=.5, yalign=.5)
        for word in ["happiness", "summer"]:
            ui.textbutton(word, clicked=renpy.curry(owned_word)(word))
        ui.close()
        picked = ui.interact()
        with open(config.basedir + "/picked.json", "w") as stream:
            import json
            json.dump(picked, stream)
    "Done."
    $ renpy.pause(600, hard=True)
'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=["r6", "r7", "r8"], required=True)
    parser.add_argument("--engine-root", type=Path, required=True)
    parser.add_argument("--runs", type=Path, default=Path(tempfile.gettempdir()) / "vnflight_dialog_return")
    args = parser.parse_args()
    core = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(core / "src"))
    from vnflight.session_runtime import open_session, stop_reservation, stop_session_bridge
    run = args.runs.resolve() / (args.engine + "_" + str(time.time_ns()))
    project = run / "probe"
    game = project / "game"
    game.mkdir(parents=True)
    (game / "script.rpy").write_text(SCRIPT, encoding="utf-8")
    shutil.copyfile(core / "vnflight.rpy", game / "vnflight.rpy")
    sdk = args.engine_root.resolve()
    if args.engine == "r6":
        command = [str(sdk / "lib/windows-i686/python.exe"), "-EO", str(sdk / "renpy.py")]
    else:
        folder = "py2-windows-x86_64" if args.engine == "r7" else "py3-windows-x86_64"
        command = [str(sdk / "lib" / folder / "python.exe"), str(sdk / "renpy.py")]
    command += [str(project), "--savedir", str(project / "saves")]
    config = json.loads((core / "vnflight.default.json").read_text(encoding="utf-8"))
    config["games"] = {"probe": dict(name="Owned dialog", game_dir=str(project),
                                    launch=subprocess.list2cmdline(command), default_profile="hybrid", mods=[])}
    (run / "vnflight.json").write_text(json.dumps(config), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VNFLIGHT_", "RENPY_"))}
    env.update(VNFLIGHT_DATA_DIR=str(run / "data"), PYTHONIOENCODING="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(sock.getsockname()[1])
    evidence = []
    def cli(*words):
        started = time.monotonic()
        proc = subprocess.run([sys.executable, str(core / "dist/vnflight.py"), "--games-dir", str(run),
                               "--bridge", url, "--debug-json", *words], env=env, cwd=core,
                              capture_output=True, text=True, encoding="utf-8", timeout=100)
        evidence.append(dict(args=words, code=proc.returncode, seconds=time.monotonic()-started,
                             stdout=proc.stdout, stderr=proc.stderr))
        (run / "evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        if proc.returncode:
            raise AssertionError((words, proc.returncode, proc.stdout[-500:], proc.stderr[-500:]))
        return proc.stdout
    runtime = None
    print("OWNED_RUN", run, flush=True)
    try:
        cli("launch", "probe", "--wait", "--save-slot", "owned_dialog", "--timeout", "60")
        runtime = open_session(bridge_url=url, environment=env)
        if "OK" not in json.dumps(runtime.client().state().get("game_state") or {}):
            cli("act", "Start")
        result = cli("act", "OK", "--timeout", "10")
        if json.loads(result).get("transaction_state") != "settled":
            raise AssertionError("Dialog did not complete promptly")
        cli("act", "happiness", "--timeout", "10")
        if json.loads((project / "picked.json").read_text()) != "happiness":
            raise AssertionError("Wrong successor action")
        print(json.dumps(dict(engine=args.engine, passed=True,
                              calls=[dict(args=e["args"], seconds=round(e["seconds"], 3)) for e in evidence])), flush=True)
    finally:
        runtime = runtime or open_session(bridge_url=url, environment=env)
        for identity, record in list(runtime.refresh()["reservations"].items()):
            if record["status"] not in ("ended", "expired", "cancelled") or "process" in record:
                stop_reservation(runtime, identity)
        stop_session_bridge(runtime)


if __name__ == "__main__":
    main()
