"""Prepared local-renderer acceptance. Do not run while the root gate is active.

python tools/probe_legacy_compat_native.py r6 --engine-root <SDK6.99.12.4>
python tools/probe_legacy_compat_native.py r7 --engine-root <SDK7.5.2>
python tools/probe_legacy_compat_native.py r8 --engine-root <SDK8.5.2>

Creates only our own minimal project; reads no game/ files. No bridge is used:
the actual shim screenshot emitter is recorded locally, not replaced by a fake
capture. Native engines/save folders/processes are isolated and run one at a time.
Host-side PNG content verification requires Pillow (already available locally).
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import zipfile


SCRIPT = r'''
init python:
    config.name = "Legacy compatibility acceptance"
    config.screen_width = 640
    config.screen_height = 360
    config.thumbnail_width = 320
    config.thumbnail_height = 180
    config.autosave_on_quit = False
    _legacy_images = []
    _legacy_results = {}
    _legacy_tick = 0
    _legacy_frame = 0
    _legacy_phase = "cold"
    def _legacy_check(condition, detail):
        # Engine runtimes optimize Python (R6 -O; SDK7 defaults to level 2).
        # Never put actions/checks inside assert: the whole statement vanishes.
        if not condition:
            raise AssertionError(detail)
    def _legacy_event(event, *args, **kwargs):
        global _legacy_frame
        if event.get("type") == "screenshot":
            import base64, hashlib, struct
            raw = base64.b64decode(event["image"])
            _legacy_check(raw[:8] == b"\x89PNG\r\n\x1a\n", "Captured frame is not PNG")
            _legacy_frame += 1
            name = "frame-%04d.png" % _legacy_frame
            with open(config.basedir + "/" + name, "wb") as stream:
                stream.write(raw)
            _legacy_images.append(dict(size=list(struct.unpack(">II", raw[16:24])),
                                       file=name, sha256=hashlib.sha256(raw).hexdigest(),
                                       phase=_legacy_phase))
        return {"ok": True}
    def _legacy_setup():
        # The environment disabled the shim during init. Retire its dormant
        # client before enabling only local observation in this owned fixture.
        _vnf_client._closed = True
        _vnf_client.push_event = _legacy_event
        _vnf_client.push_event_sync = _legacy_event
        vnf_player.enabled = True
        vnf_player.auto_advance = False
        vnf_player.allow_user_override = True
        vnf_player.pause_timeout = None
        vnf_player.screenshot_enabled = True
        vnf_player.screenshot_size = (160, 90)
        vnf_player.screenshot_min_interval = 0
        _legacy_begin("interaction", "cold")
        iface = renpy.game.interface
        _legacy_results["cold_start"] = dict(
            started=bool(getattr(iface, "started", False)),
            has_surface=getattr(iface, "surftree", None) is not None,
            captures_before=_legacy_frame, manual_warmup=False)
    def _legacy_begin(mode, phase=None):
        global _legacy_phase
        _legacy_phase = phase or mode
        vnf_player.screenshot_on = mode
        del _legacy_images[:]
        _vnf_screenshot_last_push[0] = 0
        _vnf_screenshot_last_hash[0] = None
    def _legacy_animate():
        global _legacy_tick
        _legacy_tick += 1
        renpy.restart_interaction()
    def _legacy_expect(name, wanted):
        _legacy_results[name] = list(_legacy_images)
        _legacy_check(bool(_legacy_images) is wanted, (name, _legacy_images))
        _legacy_check(all(image["size"] == [160, 90] for image in _legacy_images),
                      ("Unexpected frame size", name, _legacy_images))
    def _legacy_manual():
        global _legacy_phase
        _legacy_phase = "manual"
        renpy.take_screenshot()
        iface = renpy.game.interface
        old_bytes, old_surface = iface.screenshot, iface.screenshot_surface
        sized_result = _vnf_cmd_screenshot("screenshot", {"size": [160, 90], "hide_gui": False})
        _legacy_check(sized_result["success"], ("Sized manual capture failed", sized_result))
        _legacy_check(bool(_legacy_images), "Sized capture emitted no frame")
        _legacy_check(_legacy_images[-1]["size"] == [160, 90], _legacy_images[-1])
        _legacy_check(iface.screenshot is old_bytes and iface.screenshot_surface is old_surface,
                      "Sized capture replaced native thumbnail buffers")
        # Save the real native thumbnail, not a fixture PNG or pickled model.
        renpy.loadsave.save("1-legacy-probe", extra_info="Owned compatibility probe")
        vnf_player.screenshot_size = None
        # None preserves the renderer's physical framebuffer dimensions,
        # which can differ from virtual screen dimensions (window scaling/DPI).
        if hasattr(renpy.exports, "screenshot_to_bytes"):
            native_frame = renpy.display.draw.screenshot(iface.surftree)
        else:
            native_frame = renpy.display.draw.screenshot(iface.surftree, iface.fullscreen_video)
        _legacy_results["native_full_size"] = list(native_frame.get_size())
        _legacy_results["virtual_size"] = [config.screen_width, config.screen_height]
        del native_frame
        frame_count = len(_legacy_images)
        full_result = _vnf_cmd_screenshot("screenshot", {"hide_gui": False})
        _legacy_check(full_result["success"], ("Full-size manual capture failed", full_result))
        _legacy_check(len(_legacy_images) > frame_count, "Full-size capture emitted no new frame")
        _legacy_results["full_size"] = _legacy_images[-1]["size"]
        _legacy_results["full_size_frame"] = _legacy_images[-1]
        vnf_player.screenshot_size = (160, 90)
        _legacy_results["manual_and_thumbnail"] = True
        _vnf_move_mouse(100, 100)
        _vnf_move_mouse(110, 110, duration=.05)
    def _legacy_finish():
        import json
        expected = u"Literal {{token} visible"
        _legacy_check(renpy.text.extras.filter_text_tags(
            u"Literal {{token} {b}visible{/b}", allow=set()) == expected,
            "Escaped-brace filtering differs from expected text")
        _legacy_results["escaped_braces"] = expected
        _legacy_results["engine"] = list(renpy.version_tuple)
        _legacy_results["success"] = True
        with open(config.basedir + "/result.json", "w") as stream:
            json.dump(_legacy_results, stream)

screen legacy_animation():
    text str(_legacy_tick) xalign .5 yalign .5
    timer .2 repeat True action Function(_legacy_animate)

screen legacy_cold_hold():
    # No restarting timer, manual capture or warmup. The first visible scene
    # must eventually be captured while this one interaction stays open.
    timer 3.0 action Return(True)

label start:
    $ _legacy_setup()
    scene expression Solid("#264057")
    call screen legacy_cold_hold
    # Preserve an empty/stale cold outcome for the host oracle, rather than
    # interrupting later diagnostics with an engine assertion/error screen.
    $ _legacy_results["cold"] = list(_legacy_images)
    $ _legacy_begin("none")
    show screen legacy_animation
    $ renpy.pause(2.6, hard=True)
    $ _legacy_expect("none", False)
    $ _legacy_manual()
    $ _legacy_begin("interaction")
    $ renpy.pause(.6, hard=True)
    $ _legacy_expect("interaction", True)
    $ _legacy_begin("scene_change")
    $ renpy.pause(.6, hard=True)
    $ _legacy_expect("scene_change_without_scene", False)
    scene expression Solid("#574026")
    $ renpy.pause(.6, hard=True)
    $ _legacy_expect("scene_change", True)
    $ _legacy_begin("both")
    $ renpy.pause(.6, hard=True)
    $ _legacy_expect("both", True)
    $ _legacy_begin("none")
    $ vnf_player.enabled = False
    $ _legacy_disabled_result = _vnf_cmd_screenshot("screenshot", {"size": [160, 90]})
    $ _legacy_check(not _legacy_disabled_result["success"], ("Disabled capture succeeded", _legacy_disabled_result))
    $ _legacy_check(not _legacy_images, "Disabled capture emitted a frame")
    $ _legacy_finish()
    $ renpy.quit()
'''


def check_frame_content(result, run):
    """Verify captured pixels, including first-frame eventuality and freshness."""
    from PIL import Image

    expected_full_size = result['native_full_size']
    assert len(expected_full_size) == 2 and all(v > 0 for v in expected_full_size)
    assert result['full_size'] == expected_full_size, (result['full_size'], expected_full_size)
    assert result['cold_start']['captures_before'] == 0
    assert result['cold_start']['manual_warmup'] is False
    blue, brown = (38, 64, 87), (87, 64, 38)
    summaries = {}
    for phase, expected in [('cold', blue), ('interaction', blue),
                            ('scene_change', brown), ('both', brown)]:
        frames = result.get(phase, [])
        assert frames, 'No eventual automatic capture for ' + phase
        colors, digests = [], []
        for frame in frames:
            assert frame['phase'] == phase
            path = (run / frame['file']).resolve()
            assert path.parent == run.resolve(), 'Frame path escaped owned run'
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            assert digest == frame['sha256']
            with Image.open(path) as image:
                assert image.size == (160, 90)
                # The timer text is centered; this known background region
                # distinguishes scene content from dimensions/PNG identity.
                pixel = image.convert('RGB').getpixel((20, 12))
            colors.append(pixel)
            digests.append(digest)
        assert any(all(abs(a - b) <= 2 for a, b in zip(pixel, expected))
                   for pixel in colors), ('Only stale/wrong scene content', phase, colors)
        summaries[phase] = dict(background_pixels=colors, distinct_frames=len(set(digests)))
    assert summaries['interaction']['distinct_frames'] >= 2, 'Changing native timer text never changed captured content'
    full_path = (run / result['full_size_frame']['file']).resolve()
    assert full_path.parent == run.resolve()
    with Image.open(full_path) as image:
        assert image.size == tuple(expected_full_size)
    return summaries


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('engine', choices=['r6', 'r7', 'r8'])
    parser.add_argument('--engine-root', type=Path, required=True)
    parser.add_argument('--runs', type=Path, default=Path(tempfile.gettempdir()) / 'vnflight_legacy_compat')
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
            child.wait(timeout=50)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    assert child.returncode == 0, (child.returncode, run)
    result = json.loads((run / 'result.json').read_text())
    assert result['engine'][:3] == {'r6': [6, 99, 12], 'r7': [7, 5, 2], 'r8': [8, 5, 2]}[args.engine]
    result['frame_content'] = check_frame_content(result, run)
    archives = list((run / 'saves').glob('1-legacy-probe*.save'))
    assert len(archives) == 1
    with zipfile.ZipFile(archives[0]) as archive:
        thumbnail = archive.read('screenshot.png')
    result['saved_thumbnail_dimensions'] = list(struct.unpack('>II', thumbnail[16:24]))
    assert result['saved_thumbnail_dimensions'] == [320, 180], result
    assert result['success']
    result['shim_sha256'] = hashlib.sha256((game / 'vnflight.rpy').read_bytes()).hexdigest()
    (run / 'accepted.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
