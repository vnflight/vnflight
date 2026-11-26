"""Visual capture fixes (host): synthetic slots, frames and replies only."""
import base64
import io
import json
import os
import time
import zlib

import pytest
from PIL import Image

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.presentation_lane import run_public_tool
from vnflight.reader_continuation import ReaderContinuation, attach_reader
from vnflight.visual_history import VisualDelivery, VisualHistory, deflate_png_base64
from test_reader_continuation import context, state_with, row, reply
from test_visual_history import frame, PNG
from test_visual_motion_delivery import motion_frame, run_mcp, install_wait, report_reply_bytes
from test_mcp_capabilities import provisioned_mcp_runtime
from test_bridge_http import provisioned_bridge, _assign_slot


def owned_png(color='red', size=(40, 40), level=0):
    stream = io.BytesIO()
    Image.new('RGB', size, color).save(stream, format='PNG', compress_level=level)
    return base64.b64encode(stream.getvalue()).decode('ascii')


def pixels(image):
    return Image.open(io.BytesIO(base64.b64decode(image))).convert('RGBA').tobytes()


def eligibility():
    return dict(anchors=[], consumed=[], current_view='')


# Images off must keep the normal attach.

@pytest.mark.parametrize('connected', [False, True])
def test_visuals_off_without_setting_runs_story_tools(tmp_path, connected):
    state = state_with(row(1, 'Synthetic old line.'))
    del state['see_visuals']
    if connected:
        state['game_state'] = {'interactions': []}  # older shim: no setting key
    ctx = context(tmp_path, state)
    ctx.visual_delivery = VisualDelivery()
    assert attach_reader(ctx) is True
    assert ctx.reader_attach_pending is None
    result = run_public_tool(ctx, 'wait', {}, lambda c, p: {'ok': True})
    assert result == {'ok': True}
    assert ctx.client.cursor == 1  # normal fast-forward, as with images off
    assert not (tmp_path / 'agent.reader.json').exists()


def test_older_shim_with_visual_checkpoint_is_images_off(tmp_path):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    assert (tmp_path / 'agent.reader.json').exists()
    del state['see_visuals']
    state['game_state'] = {'interactions': []}
    restarted = context(tmp_path, state)
    restarted.client.see_visuals = False
    assert attach_reader(restarted) is True
    assert reply(restarted) == []
    assert not (tmp_path / 'agent.reader.json').exists()


# Images attach after the lane's row release.

def _flush_fixture(tmp_path, monkeypatch, history, *, prepare=None):
    ctx = context(tmp_path, state_with(row(1, 'x')))
    ctx.client.cursor = 5
    ctx.client.instance_id = 'stream-a'
    feed = ctx.visual_delivery = VisualDelivery()
    def read(**options):
        options.pop('timeout', None)
        return history.snapshot(**options)
    ctx.client.visual_history = read
    feed.start_new(ctx.client)
    ctx.reader_continuation = ReaderContinuation()
    ctx.visual_reply_prepare = prepare
    token = 'content:' + 'a' * 64
    ctx.overlay.pending_deliveries = [dict(id=1, text='ECHO-7: owned terminal line', _bridge_seq=3,
        _cursor_fenced=True, _visual_content_tokens=[token])]
    def wait(c, p):
        return {'text': 'Narration.', '_story_render_sections': [dict(channel='text', text='Narration.')]}
    monkeypatch.setitem(handlers._HANDLERS, 'wait', wait)
    return ctx, token


def test_flushed_terminal_rows_anchor_their_images(tmp_path, monkeypatch):
    history = VisualHistory()
    ctx, token = _flush_fixture(tmp_path, monkeypatch, history)
    anchor = 'b' * 32
    history._content_views[anchor] = [token]
    history.append(frame(1, view_anchor=anchor, view_kind='terminal'))
    result = handlers.handle_tool(ctx, 'wait', {})
    assert 'ECHO-7' in result.get('screen_text', '')
    assert [f['capture_sequence'] for f in result['_visual_observations']['visual_frames']] == [1]
    saved = json.loads((tmp_path / 'agent.visual.json').read_text())
    assert token in saved['story_ids']
    assert (tmp_path / 'agent.reader.json').exists()


def test_prepared_reply_includes_flushed_rows(tmp_path, monkeypatch):
    history = VisualHistory()
    seen = []
    def prepare(name, arguments, result, page):
        seen.append(result.get('screen_text'))
        return {'content': []}
    ctx, _ = _flush_fixture(tmp_path, monkeypatch, history, prepare=prepare)
    history.append(motion_frame(1, before_story=True))
    handlers.handle_tool(ctx, 'wait', {})
    assert seen and 'ECHO-7' in seen[0]


# An open motion frame without an image must not stall images.

def test_open_motion_frame_without_image_keeps_later_images(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory()
    bad = motion_frame(1, image='!!!notbase64', before_story=True)
    bad['visual']['motion'] = dict(version=2, segment='b' * 32, kind='preserved_changes', frame=1,
                                   closed=False, at=.1, observed_seconds=.1)
    history.append(bad)
    history.append(frame(2, image=owned_png('blue'), before_story=True))
    install_wait(monkeypatch, history)
    replies = []
    async def twice(call):
        replies.append(await call('wait', {}))
        replies.append(await call('wait', {}))
    run_mcp(monkeypatch, twice)
    assert sum(p.type == 'image' for p in replies[0].content) == 1
    assert any('Motion sample 1 is unavailable' in p.text for p in replies[0].content if p.type == 'text')
    assert not any(p.type == 'image' for p in replies[1].content)


def test_one_unpreparable_frame_is_skipped_and_the_cursor_moves(tmp_path):
    from test_visual_delivery_restart import reader, deliver
    history = VisualHistory()
    history.append(motion_frame(1))
    history.append(motion_frame(2))
    feed, ctx = reader(tmp_path, history)
    def prepare(name, arguments, result, page):
        if any(f['seq'] == 1 and f.get('image') for f in page['visual_frames']):
            raise KeyError('owned frame fault')
        return {'content': []}
    ctx.visual_reply_prepare = prepare
    page = deliver(feed, ctx)['_visual_observations']
    assert page['visual_frames'][0]['image_unavailable'] == 'reply_error'
    assert feed.cursor.endswith(':2')


# Lossless recompression at bridge ingest.

def test_bridge_recompresses_history_frames_without_changing_pixels():
    image = owned_png('red', (320, 180))
    state = GameState()
    state.push_event(frame(1, image=image))
    stored = state._visual_history._frames[0][0]['image']
    assert len(stored) < len(base64.b64decode(image)) // 4
    assert pixels(base64.b64encode(stored).decode('ascii')) == pixels(image)
    ordinary = dict(type='screenshot', image=image)
    state.push_event(ordinary)
    assert state.latest_screenshot == image  # no visual key: untouched


def test_recompression_keeps_unusual_input():
    assert deflate_png_base64('!!!') == '!!!'
    compressed = owned_png(level=9)
    assert deflate_png_base64(compressed) == compressed


# Low: the byte guard defers stills, oldest first; large frames are not lost.

def test_byte_guard_defers_stills_in_capture_order():
    from vnflight.visual_history import _wire_size
    history = VisualHistory()
    for n in range(1, 4):
        history.append(frame(n, image=owned_png(('red', 'green', 'blue')[n - 1], level=9)))
    # Room for one frame per page.
    history.max_response_bytes = max(_wire_size(f, True) for f, _ in history._frames) + 10
    seen, cursor, consumed = [], None, []
    for _ in range(4):
        page = history.snapshot(after=cursor, automatic=True, eligibility=dict(eligibility(), consumed=consumed))
        seen.extend(f['capture_sequence'] for f in page['visual_frames'])
        cursor, consumed = page['next_cursor'], page['consumed_sequences']
    assert seen == [1, 2, 3]


def test_frame_larger_than_the_reply_budget_is_still_delivered():
    history = VisualHistory(max_response_bytes=100)
    history.append(frame(1))
    assert len(history.snapshot(automatic=True, eligibility=eligibility())['visual_frames']) == 1


def test_mcp_byte_guard_defers_stills_to_later_replies(monkeypatch, provisioned_mcp_runtime):
    history = VisualHistory()
    images = [owned_png(color, (40, 40)) for color in ('red', 'green', 'blue')]
    for n, image in enumerate(images, 1):
        history.append(frame(n, image=image, before_story=True))
    size = len(images[0])
    report_reply_bytes(monkeypatch, history, size + 4000)
    install_wait(monkeypatch, history)
    replies = []
    async def once(call): replies.append(await call('wait', {}))
    for _ in range(4):
        run_mcp(monkeypatch, once)
    delivered = [p.data for r in replies for p in r.content if p.type == 'image']
    assert [pixels(d) for d in delivered] == [pixels(i) for i in images]


# One audited history route.

def test_screenshot_route_has_no_history_mode(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    gs = provisioned_bridge.manager.get(slot)
    gs.push_event({'type': 'game_state', 'see_visuals': True, 'interactions': []})
    gs.push_event(frame(1))
    code, body, _ = provisioned_bridge.get('/%s/screenshot?history=1&limit=1' % slot)
    assert 'visual_frames' not in body


# The handoff folder ages out handed-off files, pruning at most once an hour.

def test_handoff_folder_prunes_old_files_once_an_hour(tmp_path, monkeypatch):
    from vnflight import visual_history
    from vnflight.visual_history import image_content_kwargs
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    old = tmp_path / ('0' * 64 + '.png')
    old.write_bytes(b'old')
    os.utime(old, (time.time() - 3 * 86400,) * 2)
    assert image_content_kwargs(owned_png('red'))['_meta']
    assert not old.exists()
    later = tmp_path / ('1' * 64 + '.png')
    later.write_bytes(b'old')
    os.utime(later, (time.time() - 3 * 86400,) * 2)
    for color in ('green', 'blue'):
        assert image_content_kwargs(owned_png(color))['_meta']
    assert later.exists()  # within the hour: no second pruning
    assert len(list(tmp_path.glob('*.png'))) == 4


# Several MCP servers may share one handoff folder: its budget is what is on
# disk, not what this process staged.

def test_handoff_budget_counts_files_other_writers_staged(tmp_path, monkeypatch):
    import base64
    from vnflight import visual_history
    from vnflight.visual_history import image_content_kwargs
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    images = [owned_png(color) for color in ('red', 'green', 'blue')]
    sizes = [len(base64.b64decode(image)) for image in images]
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_BYTES', str(sizes[0] + sizes[1]))
    image_content_kwargs(images[0])
    # Another process stages the second image directly.
    raw = base64.b64decode(images[1])
    import hashlib
    (tmp_path / (hashlib.sha256(raw).hexdigest() + '.png')).write_bytes(raw)
    assert image_content_kwargs(images[2])['data'] == images[2]   # delivery is unaffected
    assert sum(p.stat().st_size for p in tmp_path.glob('*.png')) <= sizes[0] + sizes[1]
    assert len(list(tmp_path.glob('*.png'))) == 2


def test_retained_history_default_is_generous(monkeypatch):
    monkeypatch.delenv('VNFLIGHT_VISUAL_BUFFER_BYTES', raising=False)
    assert VisualHistory().max_bytes == 1536 * 1024**2


def _publish_platform(monkeypatch, platform):
    """Force the Windows rename branch or the in-place last resort.

    The Windows branch relies on rename refusing an existing name; on other
    hosts os.rename replaces it, so emulate the Windows rule there.
    """
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_RENAME_REFUSES_EXISTING', platform == 'nt')
    if platform == 'nt' and os.name != 'nt':
        real = os.rename

        def rename(src, dst, *args, **kwargs):
            if os.path.lexists(dst):
                raise FileExistsError(17, 'File exists', str(dst))
            return real(src, dst, *args, **kwargs)
        monkeypatch.setattr(visual_history.os, 'rename', rename)


def _without_hard_links(monkeypatch):
    # FAT/exFAT and some network shares refuse hard links.
    import errno
    from vnflight import visual_history

    def link(src, dst, *args, **kwargs):
        raise PermissionError(errno.EPERM, 'hard links are not supported', str(dst))
    monkeypatch.setattr(visual_history.os, 'link', link)


@pytest.mark.parametrize('hard_links', [True, False])
@pytest.mark.parametrize('reused', [False, True])
def test_a_concurrent_overflow_withdraws_only_an_unreused_own_write(tmp_path, monkeypatch, reused, hard_links):
    import base64
    import hashlib
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    if not hard_links:
        _without_hard_links(monkeypatch)
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_BYTES', '1000')
    raw = b'\x89PNG\r\n\x1a\n' + b'x' * 600
    data = base64.b64encode(raw).decode()
    target = tmp_path / (hashlib.sha256(raw).hexdigest() + '.png')
    real, checks = visual_history._handoff_bytes, []

    def handoff_bytes(directory):
        checks.append(directory)
        if len(checks) == 2:  # between this write and its re-check
            if reused:  # another writer reuses the same frame for its reply
                assert visual_history.image_content_kwargs(data)['data'] == data
            (tmp_path / ('f' * 64 + '.png')).write_bytes(b'y' * 600)  # and the folder overflows
        return real(directory)

    monkeypatch.setattr(visual_history, '_handoff_bytes', handoff_bytes)
    assert visual_history.image_content_kwargs(data)['data'] == data
    # An unreused own write is withdrawn; a reused frame named in another
    # reply stays, and the folder waits for a later pass.
    assert target.exists() is reused


def _hook_publication(monkeypatch, target, before=None, after=None):
    """Run hooks once around publishing a staged .tmp under target's name.

    Publication is os.link (publish-if-absent); os.replace is hooked too so
    the same scenario also runs against a replace-based publisher.
    """
    from pathlib import Path
    from vnflight import visual_history
    done = []

    def wrap(real):
        def publish(src, dst, *args, **kwargs):
            if Path(dst) != target or Path(src).suffix != '.tmp' or done:
                return real(src, dst, *args, **kwargs)
            done.append(True)
            if before:
                before()
            outcome = real(src, dst, *args, **kwargs)
            if after:
                after()
            return outcome
        return publish

    for name in ('link', 'replace'):
        monkeypatch.setattr(visual_history.os, name, wrap(getattr(visual_history.os, name)))


def test_a_reuse_racing_an_overflow_withdrawal_keeps_its_staged_frame(tmp_path, monkeypatch):
    # Another writer reuses the frame at the last moment before the
    # overflowing writer removes it: at the move aside (or, for a plain
    # check-then-unlink, at the unlink). Its reply names the frame, so the
    # staged file must survive.
    import base64
    import hashlib
    from pathlib import Path
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    red, blue = (base64.b64decode(owned_png(color, size=(8, 8))) for color in ('red', 'blue'))
    payload = base64.b64encode(red).decode()
    target = tmp_path / (hashlib.sha256(red).hexdigest() + '.png')
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_BYTES', str(max(len(red), len(blue))))
    replace, unlink, raced = os.replace, Path.unlink, []

    def reuse_now():
        if not raced:
            raced.append(True)
            assert visual_history.image_content_kwargs(payload)['data'] == payload

    def racing_replace(src, dst):
        if Path(src) == target:      # withdrawing
            reuse_now()
        return replace(src, dst)

    def racing_unlink(path, *args, **kwargs):
        if path == target:
            reuse_now()
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(visual_history.os, 'replace', racing_replace)
    monkeypatch.setattr(Path, 'unlink', racing_unlink)
    # Publishing: a different writer fills the folder first.
    _hook_publication(monkeypatch, target, before=lambda: visual_history.image_content_kwargs(
        base64.b64encode(blue).decode()))
    visual_history.image_content_kwargs(payload)
    assert raced and target.read_bytes() == red


def test_a_reuse_that_finds_its_frame_withdrawn_stages_it_again(tmp_path, monkeypatch):
    import base64
    import hashlib
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    payload = owned_png('red', size=(8, 8))
    raw = base64.b64decode(payload)
    target = tmp_path / (hashlib.sha256(raw).hexdigest() + '.png')
    target.write_bytes(raw)

    def withdrawn_meanwhile(path, *args, **kwargs):
        os.unlink(path)   # another writer moved it aside after our exists() check
        raise FileNotFoundError(path)

    monkeypatch.setattr(visual_history.os, 'utime', withdrawn_meanwhile)
    assert visual_history.image_content_kwargs(payload)['data'] == payload
    assert target.read_bytes() == raw


@pytest.mark.parametrize('reuse_at', ['none', 'before_withdrawal', 'just_after_publication'])
def test_an_overflow_withdraws_only_a_frame_nobody_reused(tmp_path, monkeypatch, reuse_at):
    import base64
    import hashlib
    from pathlib import Path
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    red, blue = (base64.b64decode(owned_png(color, size=(8, 8))) for color in ('red', 'blue'))
    payload = base64.b64encode(red).decode()
    target = tmp_path / (hashlib.sha256(red).hexdigest() + '.png')
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_BYTES', str(max(len(red), len(blue))))
    replace, steps = os.replace, []

    def reuse():
        assert visual_history.image_content_kwargs(payload)['data'] == payload
        steps.append('reused')

    def withdrawing(src, dst):
        if Path(src) == target and reuse_at == 'before_withdrawal' and 'reused' not in steps:
            reuse()
        replace(src, dst)

    monkeypatch.setattr(visual_history.os, 'replace', withdrawing)
    # Both writers passed admission; another frame lands first.
    _hook_publication(monkeypatch, target,
                      before=lambda: visual_history.image_content_kwargs(base64.b64encode(blue).decode()),
                      after=reuse if reuse_at == 'just_after_publication' else None)
    assert visual_history.image_content_kwargs(payload)['data'] == payload
    # The folder went over: an unreused own write is withdrawn, a reused
    # frame (named in another reply) stays.
    assert target.exists() is (reuse_at != 'none')


def test_a_late_duplicate_publisher_never_removes_the_first_writers_frame(tmp_path, monkeypatch):
    # Two writers both find the frame absent. The first completes; another
    # frame then takes the folder over budget; the delayed duplicate must
    # neither replace nor withdraw the first writer's file.
    import base64
    import hashlib
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    red, blue = (base64.b64decode(owned_png(color, size=(8, 8))) for color in ('red', 'blue'))
    red_path = tmp_path / (hashlib.sha256(red).hexdigest() + '.png')
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_BYTES', str(max(len(red), len(blue))))
    role = threading.local()
    reached = {name: threading.Event() for name in ('duplicate', 'blue')}
    go = {name: threading.Event() for name in reached}
    blue_visible, finish_blue = threading.Event(), threading.Event()

    def wrap(real):
        def publish(src, dst, *args, **kwargs):
            name = getattr(role, 'name', None)
            if name not in reached or Path(src).suffix != '.tmp':
                return real(src, dst, *args, **kwargs)
            reached[name].set()
            assert go[name].wait(10)
            try:
                return real(src, dst, *args, **kwargs)
            finally:
                if name == 'blue':
                    blue_visible.set()
                    assert finish_blue.wait(10)
        return publish

    for name in ('link', 'replace'):
        monkeypatch.setattr(visual_history.os, name, wrap(getattr(visual_history.os, name)))

    def stage(name, raw):
        role.name = name
        return visual_history.image_content_kwargs(base64.b64encode(raw).decode())

    with ThreadPoolExecutor(max_workers=2) as pool:
        duplicate = pool.submit(stage, 'duplicate', red)
        other = pool.submit(stage, 'blue', blue)
        try:
            assert all(event.wait(10) for event in reached.values())
            stage('first', red)
            assert red_path.read_bytes() == red
            go['blue'].set()
            assert blue_visible.wait(10)
            go['duplicate'].set()
            duplicate.result(timeout=10)
        finally:
            for event in go.values():
                event.set()
            finish_blue.set()
        other.result(timeout=10)
    assert red_path.read_bytes() == red


@pytest.mark.parametrize('platform', ['nt', 'posix'])  # atomic rename, or the in-place last resort
def test_a_drive_without_hard_links_still_gets_the_frame_and_never_overwrites_it(tmp_path, monkeypatch, platform):
    import base64
    import hashlib
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    _without_hard_links(monkeypatch)
    _publish_platform(monkeypatch, platform)
    red = base64.b64decode(owned_png('red', size=(8, 8)))
    payload = base64.b64encode(red).decode()
    target = tmp_path / (hashlib.sha256(red).hexdigest() + '.png')
    result = visual_history.image_content_kwargs(payload)
    assert result['data'] == payload
    assert target.read_bytes() == red
    assert not list(tmp_path.glob('*.tmp'))
    # A later writer of the same frame reuses it: the published file is never
    # rewritten (a marker standing in for the first writer's file survives).
    target.write_bytes(red + b'first-writer')
    before = target.stat().st_mtime_ns
    assert visual_history.image_content_kwargs(payload)['data'] == payload
    assert target.read_bytes() == red + b'first-writer'
    assert target.stat().st_mtime_ns >= before
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('platform', ['nt', 'posix'])  # atomic rename, or the in-place last resort
def test_without_hard_links_a_frame_published_meanwhile_is_reused_not_overwritten(tmp_path, monkeypatch, platform):
    import base64
    import errno
    import hashlib
    from vnflight import visual_history
    monkeypatch.setattr(visual_history, '_HANDOFF_SCANS', {})
    monkeypatch.setenv('VNFLIGHT_VISUAL_HANDOFF_DIR', str(tmp_path))
    red = base64.b64decode(owned_png('red', size=(8, 8)))
    payload = base64.b64encode(red).decode()
    target = tmp_path / (hashlib.sha256(red).hexdigest() + '.png')
    _publish_platform(monkeypatch, platform)

    def link(src, dst, *args, **kwargs):
        # Another writer publishes the same frame after our absence check.
        target.write_bytes(red + b'first-writer')
        raise PermissionError(errno.EPERM, 'hard links are not supported', str(dst))
    monkeypatch.setattr(visual_history.os, 'link', link)
    assert visual_history.image_content_kwargs(payload)['data'] == payload
    assert target.read_bytes() == red + b'first-writer'
    assert not list(tmp_path.glob('*.tmp'))
