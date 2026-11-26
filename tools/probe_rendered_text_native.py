"""Owned SDK fixture; root must schedule native runs separately.

Run: python tools/probe_rendered_text_native.py r7 --engine-root <SDK7.5.2>
Other engines: r6 with SDK6.99.12.4; r8 with SDK8.5.2.
No game/ source is read. Creates a private project and save directory, checks
actual screen widgets through both shim walkers, then runs the discovered
native Return action. This is local engine evidence, not CLI/MCP acceptance.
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
    config.name = "Rendered text fidelity acceptance"
    config.screen_width = 640
    config.screen_height = 360
    config.autosave_on_quit = False
    fidelity_name = "Global replacement"
    fidelity_gold = 12
    fidelity_inserted = "[fidelity_name]"
    _fidelity_result = {}
    def _fidelity_require(condition, detail):
        # Native SDK Python can run optimized; assert would silently disappear.
        if not condition:
            raise AssertionError(detail)
    def _fidelity_check():
        expected = {
            "escaped": "Type [fidelity_name]; 12 gold.",
            "disabled": "[fidelity_name]",
            "inserted": "[fidelity_name]",
        }
        for identifier, wanted in expected.items():
            widget = renpy.get_widget("fidelity_panel", identifier)
            data = dict(texts=[], choices=[], value_map={}, buttons=[])
            _vnf_walk_screen(widget, data)
            _fidelity_require(data["texts"] == [wanted], (identifier, widget.text, data))
            _fidelity_result[identifier] = dict(rendered=list(widget.text), scraped=data["texts"])
        # Composite textbutton ids can name the inner Text (_main), not the
        # enclosing Button. Production scrapes and resolves the screen tree.
        screen = renpy.get_screen("fidelity_panel")
        _fidelity_require(screen is not None, "missing fidelity_panel")
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        _vnf_walk_screen(screen, data)
        actions = []
        _vnf_collect_button_actions(screen, actions, "fidelity_panel")
        wanted = "Choose [fidelity_name]"
        _fidelity_require(len(data["buttons"]) == 1, data)
        _fidelity_require(data["buttons"][0]["label"] == wanted, data)
        _fidelity_require(len(actions) == 1 and actions[0][2] == wanted, actions)
        _fidelity_require(data["buttons"][0]["_displayable"] is actions[0][0],
                          "scrape and execution selected different widgets")
        _fidelity_result["button"] = wanted
        # Invoke the exact action discovered by the production lookup, then
        # verify the returned native value in the owning script interaction.
        return (getattr(renpy, "run", None) or renpy.display.behavior.run)(actions[0][1])
    def _fidelity_finish(value):
        import json
        _fidelity_require(value == "selected", value)
        _fidelity_result["return"] = value
        _fidelity_result["engine"] = list(renpy.version_tuple)
        _fidelity_result["success"] = True
        with open(config.basedir + "/result.json", "w") as stream:
            json.dump(_fidelity_result, stream)

screen fidelity_panel():
    vbox:
        text "Type [[fidelity_name]; [fidelity_gold] gold." id "escaped"
        text "[fidelity_name]" substitute False id "disabled"
        text "[fidelity_inserted]" id "inserted"
        textbutton "Choose [[fidelity_name]" id "button" action Return("selected")
    timer .4 action Function(_fidelity_check)

label start:
    call screen fidelity_panel
    $ _fidelity_finish(_return)
    $ renpy.quit()
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('engine', choices=['r6', 'r7', 'r8'])
    parser.add_argument('--engine-root', type=Path, required=True)
    parser.add_argument('--runs', type=Path,
                        default=Path(tempfile.gettempdir()) / 'vnflight_rendered_text')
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
        child = subprocess.Popen(command, cwd=run, env=env, stdout=log,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            child.wait(timeout=40)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    assert child.returncode == 0, (child.returncode, run)
    result = json.loads((run / 'result.json').read_text())
    assert result['engine'][:3] == {'r6': [6, 99, 12], 'r7': [7, 5, 2], 'r8': [8, 5, 2]}[args.engine]
    assert result['success'] and result['return'] == 'selected'
    result['shim_sha256'] = hashlib.sha256((game / 'vnflight.rpy').read_bytes()).hexdigest()
    (run / 'accepted.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
