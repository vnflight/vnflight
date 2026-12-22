"""Experimental, bounded rendered-frame history. Not a story delivery cursor."""

import base64
import sys
from .visual_settings import byte_limit, reply_images

from collections import deque
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import uuid
import time


# A runner publishes its reply seconds after staging. Older handoff files were
# handed off long ago: remove them when the folder is pruned, at most hourly.
_HANDOFF_MAX_AGE = 24 * 3600
_HANDOFF_RESCAN = 3600
_HANDOFF_SCANS = {}  # directory -> monotonic time of the last pruning


def _handoff_bytes(directory, *, clock=None, wall_clock=None):
    """Bytes staged in the folder now, by every writer sharing it.

    Summed from the folder on each new file, never from this process's own
    accounting: several MCP servers may stage into one folder.
    """
    now_mono = time.monotonic if clock is None else clock
    now_wall = time.time if wall_clock is None else wall_clock
    key = str(directory)
    pruned = _HANDOFF_SCANS.get(key)
    prune = pruned is None or now_mono() - pruned >= _HANDOFF_RESCAN
    total, cutoff = 0, now_wall() - _HANDOFF_MAX_AGE
    with os.scandir(directory) as entries:
        for entry in entries:
            # Only names this writer stages; the folder may hold other files.
            if (not re.fullmatch(r'[0-9a-f]{64}\.png', entry.name)
                    or not entry.is_file(follow_symlinks=False)):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if prune and info.st_mtime < cutoff:
                    os.unlink(entry.path)
                    continue
            except OSError:
                continue
            total += info.st_size
    if prune:
        _HANDOFF_SCANS[key] = now_mono()
    return total


def _refresh_reused(target, *, now_ns=None):
    """Mark a staged frame as reused by this reply; False if it is gone.

    Keeps the hourly pruning from expiring it. The new mtime always differs
    from the old one, even within one clock tick, so a writer re-checking its
    own fresh write sees the reuse.
    """
    try:
        now = time.time_ns() if now_ns is None else now_ns
        os.utime(target, ns=(now, max(now, target.stat().st_mtime_ns + 1000)))
    except FileNotFoundError:
        return False   # withdrawn meanwhile: stage it anew
    except OSError:
        pass
    return True


def _withdraw_own_write(target, written):
    """Remove a just-staged file unless another writer has reused it.

    The file is first moved aside, so no reuse can land between the check
    and the removal: a reuse before the move shows in the mtime and the file
    goes back; a reuse after it finds no file and stages its own copy.
    """
    aside = target.with_name(uuid.uuid4().hex + '.withdrawing')
    try:
        os.replace(target, aside)
    except OSError:
        return
    try:
        if aside.stat().st_mtime_ns == written:
            aside.unlink()
            return
    except OSError:
        pass
    try:
        os.replace(aside, target)   # reused: the folder stays over until a later pass
    except OSError:
        pass


# Windows rename is atomic and fails when the destination exists.
_RENAME_REFUSES_EXISTING = os.name == 'nt'


def _publish_if_absent(temporary, target, raw, written):
    """Publish the staged frame under its final name only if that is absent.

    Returns the published file's own mtime. A hard link, or a Windows rename,
    keeps the staged file's, read before publication. Some drives (FAT/exFAT,
    some network shares) have no hard links. On Windows a rename publishes
    atomically and refuses an existing name. Elsewhere the frame is created
    exclusively and written in place as a last resort: a later duplicate still
    cannot overwrite it, but until the write ends a duplicate's reply or a log
    reader can see an incomplete frame, and a crash mid-write can leave one.
    """
    try:
        os.link(temporary, target)
        return written
    except FileExistsError:
        raise
    except OSError:
        if not target.parent.is_dir():
            raise
    if _RENAME_REFUSES_EXISTING:
        os.rename(temporary, target)  # FileExistsError if another writer won.
        return written
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            descriptor = None
            stream.write(raw)
            stream.flush()
            return os.fstat(stream.fileno()).st_mtime_ns
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        try:
            target.unlink()
        except OSError:
            pass
        raise


def image_content_kwargs(data, *, clock=None, wall_clock=None, now_ns=None):
    """Optional local image handoff; CLI event logs can truncate base64.

    A staged file is not a delivery record. Only the client's completed reply
    makes its content hash meaningful to a log reader.
    """
    import os
    import base64
    import hashlib
    from pathlib import Path
    result = dict(type='image', data=data, mimeType='image/png')
    root = os.environ.get('VNFLIGHT_VISUAL_HANDOFF_DIR')
    if not root:
        return result
    temporary = None
    try:
        if not isinstance(data, str):
            return result
        raw = base64.b64decode(data, validate=True)
        digest = hashlib.sha256(raw).hexdigest()
        # Delivery provenance must survive a full/unwritable handoff folder
        # and an image too large to stage. A log reader can show an
        # unavailable asset, but must retain every occurrence the agent received.
        result['_meta'] = {'vnflight/image': {'sha256': digest}}
        if len(raw) > 2 * 1024 * 1024 or not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            return result
        directory = Path(root)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (digest + '.png')
        refresh_kwargs = {"now_ns": now_ns} if now_ns is not None else {}
        handoff_kwargs = {}
        if clock is not None:
            handoff_kwargs["clock"] = clock
        if wall_clock is not None:
            handoff_kwargs["wall_clock"] = wall_clock
        if not (target.exists() and _refresh_reused(target, **refresh_kwargs)):
            limit = byte_limit('VNFLIGHT_VISUAL_HANDOFF_BYTES', 1024**3)
            if _handoff_bytes(directory, **handoff_kwargs) + len(raw) > limit:
                return result
            temporary = directory / (uuid.uuid4().hex + '.tmp')
            temporary.write_bytes(raw)
            # This write's own mtime, read before publication: a reuse right
            # after publication must not pass for it.
            written = temporary.stat().st_mtime_ns
            try:
                # Publish only if absent: a writer that loses the race to the
                # same frame reuses the winner's file and never withdraws it.
                written = _publish_if_absent(temporary, target, raw, written)
            except FileExistsError:
                _refresh_reused(target, **refresh_kwargs)
                return result
            # Another writer may have staged meanwhile: re-check the folder
            # and withdraw this file rather than exceed the shared budget.
            if _handoff_bytes(directory, **handoff_kwargs) > limit:
                _withdraw_own_write(target, written)
    except (ValueError, OSError):
        pass  # Image delivery itself never depends on the handoff folder.
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return result


def _bound_image_reply(content, budget):
    """Preserve the action text; bound image contribution at the MCP boundary.

    Include framing, provenance and duplicated log-reader text, which are not in
    the bridge's image-page budget. No image-count limit is imposed. The
    budget is the bridge's VNFLIGHT_VISUAL_REPLY_BYTES, reported in its page.
    """
    if not any(part.type == 'image' for part in content):
        return content
    total = 1024  # CallToolResult framing and omission metadata allowance.
    text_parts, caption, costs = [], '', {}
    text_offset = 0
    for index, part in enumerate(content):
        if hasattr(part, 'model_dump'):
            block = part.model_dump(by_alias=True, exclude_none=True)
        elif part.type == 'text':
            block = dict(type='text', text=part.text)
        else:
            block = dict(type=part.type, data=part.data, mimeType=part.mimeType,
                         _meta=getattr(part, 'meta', None))
        size = len(json.dumps(block, ensure_ascii=True).encode('utf-8')) + 2
        if part.type != 'image':
            total += size
            if part.type == 'text':
                caption = part.text[-600:]
                text_offset += len(part.text) + bool(text_parts)
                text_parts.append(part.text)
            continue
        entry = dict(sha256='0' * 64, mime_type=part.mimeType,
                     caption=caption, text_offset=text_offset)
        costs[index] = size + len(json.dumps(entry, ensure_ascii=True).encode('utf-8')) + 2
        # If an earlier image is omitted, this one inherits that text caption.
        # Budget for it even when the untrimmed batch would use an empty caption.
    text = '\n'.join(text_parts)
    if len(text) <= 128 * 1024:
        total += len(json.dumps(text, ensure_ascii=True).encode('utf-8'))
    keep = set()
    for index, size in costs.items():
        # As at the bridge, the first image goes alone even over the limit:
        # otherwise it would be deferred again on every later reply.
        if total + size <= budget or not keep:
            keep.add(index)
            total += size
        else:
            break  # Oldest first: the deferred tail must not precede earlier frames.
    if len(keep) == len(costs):
        return content
    retained = {(getattr(content[i], 'meta', None) or {}).get('vnflight/visual-sequence') for i in keep}
    result = [part for index, part in enumerate(content)
              if (part.type != 'image' or index in keep)
              and ((getattr(part, 'meta', None) or {}).get('vnflight/motion-caption') is None
                   or part.meta['vnflight/motion-caption'] in retained)]
    if result:
        last = result[-1]
        last.meta = dict(getattr(last, 'meta', None) or {},
                         **{'vnflight/visual-omitted': len(costs) - len(keep)})
    return result


def annotate_image_batch(content, *, reply_bytes=None):
    """Keep this reply's ordered images recoverable from a shortened CLI event.

    Only hashes of images actually in this reply are included. Capture history
    is deliberately not consulted. Metadata adds no text to the model's view.
    Automatic image replies pass the bridge's reply budget.
    """
    if reply_bytes is not None:
        content = _bound_image_reply(content, reply_bytes)
    images = [part for part in content if part.type == 'image']
    if not images:
        return content
    batch = []
    caption = ''
    text_parts = []
    text_offset = 0
    for part in content:
        if part.type == 'text':
            caption = part.text[-600:]
            text_offset += len(part.text) + bool(text_parts)
            text_parts.append(part.text)
        elif part.type == 'image':
            asset = (getattr(part, 'meta', None) or {}).get('vnflight/image')
            if not isinstance(asset, dict) or not asset.get('sha256'):
                continue  # Only this image lacks provenance; its caption carries on.
            batch.append(dict(sha256=asset['sha256'], mime_type=part.mimeType,
                              caption=caption, text_offset=text_offset))
            caption = ''
    if not batch:
        return content
    # The CLI retains the final image. Put the manifest there once, avoiding
    # quadratic metadata growth as the number of delivered frames increases.
    for part in images[-1:]:
        part.meta = dict(part.meta or {}, **{'vnflight/image-batch': batch})
        # The CLI's event summary can shorten mixed content. Preserve only the
        # text actually in this reply, with the same joining convention as the
        # MCP clients' event logs, so its image offsets remain meaningful to a log reader.
        text = '\n'.join(text_parts)
        if len(text) <= 128 * 1024:
            part.meta['vnflight/reply-text'] = text
    return content


def visual_content_token(epoch, seq, text):
    """Coverage of a particular published text row, never global text matching."""
    import hashlib
    from .render_text import render_game_text
    if not isinstance(epoch, str) or not re.fullmatch(r'[0-9a-f]{32}', epoch) or type(seq) is not int:
        return None
    value = render_game_text(text).strip()
    if not value:
        return None
    return 'content:' + hashlib.sha256((epoch + ':' + str(seq) + ':' + value).encode('utf-8')).hexdigest()


# A caller with no reading checkpoint evidence (as opposed to a reading
# checkpoint, or its absence, that names no image checkpoint).
_NO_READER_EVIDENCE = object()

_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


def deflate_png_base64(image, *, max_pixels_bytes=256 * 1024**2):
    """Losslessly recompress a PNG's image data; anything unexpected is kept.

    Ren'Py writes screenshots with zlib level 0. The filtered scanlines are
    unchanged, so the decoded pixels are identical. Returns the original
    string when the result would not be smaller or the PNG is unusual.
    """
    import struct
    import zlib
    try:
        if not isinstance(image, str):
            return image
        raw = base64.b64decode(image, validate=True)
        if not raw.startswith(_PNG_SIGNATURE):
            return image
        before, after, data = [], [], []
        offset = 8
        while offset < len(raw):
            length, kind = struct.unpack('>I4s', raw[offset:offset + 8])
            chunk = raw[offset:offset + 12 + length]
            if len(chunk) != 12 + length:
                return image
            if kind == b'IDAT':
                if after:
                    return image  # Non-contiguous image data is not a PNG.
                data.append(chunk[8:8 + length])
            elif data:
                after.append(chunk)
            else:
                before.append(chunk)
            offset += 12 + length
            if kind == b'IEND':
                break
        if not data or not before or before[0][4:8] != b'IHDR':
            return image
        inflater = zlib.decompressobj()
        pixels = inflater.decompress(b''.join(data), max_pixels_bytes)
        if inflater.unconsumed_tail or not inflater.eof:
            return image
        packed = zlib.compress(pixels, 6)
        idat = (struct.pack('>I', len(packed)) + b'IDAT' + packed
                + struct.pack('>I', zlib.crc32(b'IDAT' + packed) & 0xffffffff))
        result = _PNG_SIGNATURE + b''.join(before) + idat + b''.join(after)
        if len(result) >= len(raw):
            return image
        return base64.b64encode(result).decode('ascii')
    except (ValueError, struct.error, zlib.error):
        return image


def _retained_size(value):
    """Conservative object-size accounting, including metadata-only loss markers."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(_retained_size(k) + _retained_size(v) for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        size += sum(_retained_size(v) for v in value)
    return size + 64  # deque/tuple bookkeeping allowance


def _wire_size(frame, images):
    metadata = {k: v for k, v in frame.items() if k != 'image'}
    raw = frame.get('image', b'') if images else b''
    return len(json.dumps(metadata).encode('utf-8')) + ((len(raw) + 2) // 3 * 4) + 64


class VisualHistory:
    """Mutated under GameState's lock; detached reads encode outside it."""

    def __init__(self, *, max_frames=None, max_bytes=None,
                 max_frame_bytes=8 * 1024 * 1024, max_response_bytes=None,
                 read_settings=True):
        self.epoch = uuid.uuid4().hex
        self.max_frames = max_frames
        self.max_bytes = max_bytes if max_bytes is not None else 1536 * 1024**2
        self.max_frame_bytes = max_frame_bytes
        self.max_response_bytes = max_response_bytes if max_response_bytes is not None else 16 * 1024**2
        self.reply_images = None
        self._configured = False
        self._explicit_bytes = (max_bytes, max_response_bytes)
        if read_settings:
            self.configure()
        self._frames = deque()
        self._bytes = 0
        self._serial = 0
        self._source = None
        self._source_seq = 0
        self._content_views = {}
        self._acknowledged = 0
        # Serial when the game last reported see_visuals switched on: a reader
        # that saw images off starts there, not at the end of its first call.
        self._enabled_serial = None

    def note_visuals_enabled(self):
        self._enabled_serial = self._serial

    def _enabled_cursor(self):
        return {} if self._enabled_serial is None else {
            'enabled_cursor': self.epoch + ':' + str(self._enabled_serial)}

    def configure(self):
        if self._configured:
            return
        # Parse atomically and only when the visual feature is used. An invalid
        # optional setting must not prevent an images-off bridge from starting.
        retained, response = self._explicit_bytes
        retained = retained if retained is not None else byte_limit('VNFLIGHT_VISUAL_BUFFER_BYTES', 1536 * 1024**2)
        response = response if response is not None else byte_limit('VNFLIGHT_VISUAL_REPLY_BYTES', 16 * 1024**2)
        count = reply_images()
        self.max_bytes, self.max_response_bytes, self.reply_images = retained, response, count
        self._configured = True

    def keep_reply_tail(self):
        """Closure: keep the newest unacknowledged frames, up to one reply.

        Only a reader's acknowledgement (the ``after`` of its next automatic
        read) counts as delivery. A served page may have been trimmed by the
        MCP reply guard or never consumed, so it stays readable until then.
        """
        self.discard_through(self.epoch + ':' + str(self._acknowledged))
        kept, total = deque(), 0
        for frame, size in reversed(self._frames):
            wire = _wire_size(frame, True)
            if kept and total + wire > self.max_response_bytes:
                break
            kept.appendleft((frame, size))
            total += wire
        self._frames = kept
        self._bytes = sum(size for _, size in kept)

    def acknowledge(self, cursor, *, release=False):
        """Record an automatic reader's cursor: its earlier replies were read."""
        epoch, _, number = str(cursor).partition(':')
        if epoch != self.epoch or not number.isdigit() or int(number) > self._serial:
            return
        self._acknowledged = max(self._acknowledged, int(number))
        if release:
            self.discard_through(cursor)

    def discard_through(self, cursor):
        """Drop frames at or before a reader's cursor in this epoch."""
        epoch, _, number = str(cursor).partition(':')
        if epoch != self.epoch or not number.isdigit():
            return
        while self._frames and self._frames[0][0]['seq'] <= int(number):
            _, size = self._frames.popleft()
            self._bytes -= size

    def detached(self):
        """Immutable frame references, copied under the slot lock.

        Appends never mutate stored frames. Selection, JSON sizing and base64
        encoding can therefore run on this snapshot after releasing that lock.
        """
        from copy import copy
        snapshot = copy(self)
        snapshot._frames = tuple(self._frames)
        return snapshot

    def observe_screen(self, event):
        """Bind a passive terminal sample to every text row in its snapshot.

        Screens with controls still require their exact observed view. Only a
        complete, provenance-bearing passive text snapshot gets this fallback.
        """
        seqs = event.get('passive_overlay_row_seqs') or []
        by_screen = event.get('overlay_texts_by_screen') or {}
        contributors = event.get('overlay_screens') or []
        if (not isinstance(seqs, list)
                or not isinstance(by_screen, dict)
                or not isinstance(contributors, list)
                or any(not isinstance(tag, str) for tag in contributors)
                or len(contributors) != len(set(contributors))
                or set(contributors) != set(by_screen)
                or any(not isinstance(values, list) for values in by_screen.values())):
            return
        rows = [text for tag in contributors for text in by_screen[tag]]
        if (not rows or len(rows) != len(seqs) or len(rows) > 128
                or any(not isinstance(text, str) for text in rows)):
            return
        tokens = [visual_content_token(self.epoch, seq, text) for seq, text in zip(seqs, rows)]
        if not all(tokens):
            return
        # Later cumulative snapshots can deliver earlier rows, including a
        # snapshot that has gained buttons. Keep their text proof too, without
        # granting those control-bearing images the content-only fallback.
        event['_visual_content_epoch'] = self.epoch
        view = event.get('visual_view') or {}
        emitted = event.get('texts') or []
        if (not isinstance(view, dict) or view.get('kind') != 'terminal'
                or view.get('content_only') is not True or event.get('overlay_active')
                or not isinstance(view.get('anchor'), str)
                or not re.fullmatch(r'[0-9a-f]{32}', view['anchor'])
                or not isinstance(emitted, list) or any(text not in rows for text in emitted)):
            return
        self._content_views[view['anchor']] = tokens
        while len(self._content_views) > 128:
            del self._content_views[next(iter(self._content_views))]

    def append(self, event):
        visual = event.get('visual')
        if not isinstance(visual, dict):
            return
        self.configure()
        source = event.get('_source_id')
        seq = visual.get('sequence')
        if not isinstance(source, str) or type(seq) is not int or seq < 1:
            return
        if source == self._source and seq <= self._source_seq:
            return
        gap = None
        if source != self._source:
            if self._source is not None:
                gap = {'reason': 'capture_source_changed'}
            self._source_seq = 0
        if seq > self._source_seq + 1:
            gap = {'reason': 'captures_missing', 'count': seq - self._source_seq - 1}
        self._source, self._source_seq = source, seq
        self._serial += 1
        frame = {'seq': self._serial, 'source': source, 'capture_sequence': seq}
        from .visual_motion import motion_metadata
        motion = motion_metadata(visual.get('motion'))
        if motion is not None:
            frame['motion'] = motion
        if isinstance(event.get('_shim_instance'), str):
            frame['shim_instance'] = event['_shim_instance']
        anchor = visual.get('after_story_id')
        if isinstance(anchor, str) and 0 < len(anchor) <= 128:
            frame['after_story_id'] = anchor
        elif visual.get('before_story') is True:
            frame['before_story'] = True
        for key in ('view_anchor', 'view_occurrence'):
            value = visual.get(key)
            if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value):
                frame[key] = value
        if visual.get('view_kind') in ('map', 'terminal', 'panel'):
            frame['view_kind'] = visual['view_kind']
        if visual.get('view_stage') in ('settled', 'sample'):
            frame['view_stage'] = visual['view_stage']
        if frame.get('view_kind') == 'terminal' and visual.get('view_closing') is True:
            frame['view_closing'] = True
        requirements = self._content_views.get(frame.get('view_anchor'))
        if requirements:
            frame['content_requirements'] = list(requirements)
        if gap:
            frame['gap_before'] = gap
        for key in ('timeline_serial', 'say_serial'):
            value = visual.get(key)
            if type(value) is int and value >= 0:
                frame[key] = value
        captured = visual.get('captured_at')
        if type(captured) in (int, float) and math.isfinite(captured) and captured >= 0:
            frame['captured_at'] = captured
        triggers = visual.get('triggers')
        if isinstance(triggers, list):
            frame['triggers'] = [x for x in triggers[:4]
                                 if x in ('scene_change', 'interaction', 'manual',
                                          'presentation_change', 'initial_view', 'selected_view')]
        image = event.get('image')
        raw = None
        if isinstance(image, str) and len(image) <= (self.max_frame_bytes + 2) // 3 * 4:
            try:
                raw = base64.b64decode(image, validate=True)
            except ValueError:
                pass
        if isinstance(image, str) and (len(image) > (self.max_frame_bytes + 2) // 3 * 4
                                       or len(raw or b'') > self.max_frame_bytes):
            frame['image_unavailable'] = 'frame_size_limit'
        elif not raw:
            frame['image_unavailable'] = 'invalid_image'
        else:
            # The bridge recompresses at ingest. Never retain the base64 twin.
            frame['image'] = raw
        size = _retained_size(frame)
        if size > self.max_bytes:
            frame.pop('image', None)
            frame['image_unavailable'] = 'buffer_size_limit'
            size = _retained_size(frame)
        self._frames.append((frame, size))
        self._bytes += size
        while (self.max_frames is not None and len(self._frames) > self.max_frames) or self._bytes > self.max_bytes:
            _, dropped_size = self._frames.popleft()
            self._bytes -= dropped_size

    def snapshot(self, *, after=None, limit=None, images=True, automatic=False, eligibility=None,
                 status_only=False, view=None, current_timeline=None):
        if type(status_only) is not bool or (view is not None and
                (not isinstance(view, str) or len(view) > 128)):
            raise ValueError('Invalid visual status request')
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 8):
            raise ValueError('limit must be an integer from 1 to 8')
        if limit is None:
            limit = self.reply_images if automatic else 4
        if type(images) is not bool:
            raise ValueError('images must be a boolean')
        if eligibility is not None:
            if (not isinstance(eligibility, dict)
                    or set(eligibility) - {'anchors', 'consumed', 'deferred', 'current_view'}
                    or not isinstance(eligibility.get('anchors'), list)
                    or len(eligibility['anchors']) > 8192
                    or any(not isinstance(x, str) or len(x) > 160 for x in eligibility['anchors'])
                    or not isinstance(eligibility.get('consumed'), list)
                    or len(eligibility['consumed']) > 8192
                    or any(type(x) is not int or x < 0 for x in eligibility['consumed'])
                    or not isinstance(eligibility.get('deferred', []), list)
                    or len(eligibility.get('deferred', [])) > 8192
                    or any(type(x) is not int or x < 0 for x in eligibility.get('deferred', []))
                    or not isinstance(eligibility.get('current_view', ''), str)
                    or len(eligibility.get('current_view', '')) > 128):
                raise ValueError('Invalid visual eligibility')
        offset = 0
        gap = None
        if after is not None:
            if not isinstance(after, str) or len(after) > 80:
                raise ValueError('after must be a visual-history cursor')
            try:
                epoch, number = after.split(':')
                offset = int(number)
                if offset < 0:
                    raise ValueError()
            except (ValueError, TypeError):
                raise ValueError('after must be a visual-history cursor') from None
            if epoch != self.epoch:
                offset = 0
                gap = {'reason': 'history_reset'}
            elif offset > self._serial:
                raise ValueError('after is ahead of this visual history')
        floor = self._frames[0][0]['seq'] if self._frames else self._serial + 1
        if offset + 1 < floor:
            gap = {'reason': 'history_reset' if gap else 'retention',
                   'unavailable_through': floor - 1}
            offset = floor - 1
        if status_only:
            # No eligibility ledger, sizing, copying or base64 work for probes.
            return {'visual_frames': [], 'latest_cursor': self.epoch + ':' + str(self._serial),
                    'view_ready': bool(view and any(f['seq'] > offset and f.get('view_anchor') == view
                                                   for f, _ in self._frames)),
                    **self._enabled_cursor()}
        frames = []
        response_bytes = 0
        pending = [(frame, _wire_size(frame, images)) for frame, _ in self._frames if frame['seq'] > offset]
        if automatic and current_timeline:
            # Deferred motion belongs to its captured timeline, not the loaded
            # scene. Keep still-image history's established behavior unchanged.
            def obsolete(f):
                instance = current_timeline.get('shim_instance')
                timeline = current_timeline.get('timeline_serial')
                return bool(f.get('motion') and instance and f.get('shim_instance') and (
                    f['shim_instance'] != instance or (type(timeline) is int
                    and type(f.get('timeline_serial')) is int and f['timeline_serial'] < timeline)))
            pending = [item for item in pending if not obsolete(item[0])]
        held = []
        held_motion = []
        expired = []
        previously_consumed = set()
        previously_deferred = set()
        if automatic and eligibility is not None:
            anchors = set(eligibility['anchors'])
            if not (gap and gap['reason'] == 'history_reset'):
                previously_consumed = set(eligibility['consumed'])
                # Only a count sample can outsample a deferred still. Without
                # one the cursor already keeps every deferred frame ahead.
                if limit is not None:
                    previously_deferred = set(eligibility.get('deferred', []))
            available = []
            for item in pending:
                f = item[0]
                if f['seq'] in previously_consumed:
                    continue
                anchor = ('view:' + f['view_anchor'] if f.get('view_anchor')
                          else f.get('after_story_id'))
                requirements = f.get('content_requirements')
                # A closing sample shows content changed after the view's
                # picture, under the same (already credited) anchor. Its
                # rows, not that anchor, prove the agent got the text.
                by_anchor = anchor in anchors and not (f.get('view_closing') and requirements)
                view_or_story_ready = (f.get('before_story') or by_anchor
                    or (requirements and all(token in anchors for token in requirements)))
                # A panel image may also contain a separately delivered say.
                dialogue_ready = (not f.get('view_anchor') or not f.get('after_story_id')
                                  or f['after_story_id'] in anchors)
                if view_or_story_ready and dialogue_ready:
                    available.append(item)
                elif f['seq'] <= self._serial - 8192:
                    # Anchor coverage is bounded too. An image whose text never
                    # arrives must not pin all subsequent delivery forever.
                    # Expire the image, never claim its narration was delivered.
                    expired.append(f['seq'])
                else:
                    held.append(f['seq'])
                    if f.get('motion'):
                        held_motion.append(f['seq'])
            pending = available
        if held_motion:
            # A later frame of the same animation cannot illustrate narration
            # before its earlier frame. Other motion segments remain independent.
            blocked_segments = {}
            held_motion = set(held_motion)
            for f, _ in self._frames:
                if f['seq'] in held_motion:
                    segment = f['motion']['segment']
                    blocked_segments.setdefault(segment, f['seq'])
            available = []
            for item in pending:
                f = item[0]
                if f['seq'] > blocked_segments.get(f.get('motion', {}).get('segment'), float('inf')):
                    held.append(f['seq'])
                else:
                    available.append(item)
            pending = available
        # Keep the out-of-order delivery ledger bounded without forgetting an
        # already delivered frame. Excess ready frames wait behind the barrier.
        # A count sample can leave a deferred still behind the cursor, so its
        # skipped frames are listed too: it samples only the oldest frames the
        # ledger can record and leaves the rest, unsampled, for a later read.
        # Deferred selections always fit and go first.
        if automatic and (held or limit is not None):
            capacity = 8192 - len({n for n in previously_consumed if n > offset})
            carried_items = [item for item in pending if item[0]['seq'] in previously_deferred]
            rest = [item for item in pending if item[0]['seq'] not in previously_deferred]
            room = max(0, capacity - len(carried_items))
            if len(rest) > room:
                held.extend(f['seq'] for f, _ in rest[room:])
                pending = sorted(carried_items + rest[:room], key=lambda item: item[0]['seq'])
        candidates = pending
        motion_delivery = automatic and any(f.get('motion') for f, _ in pending)
        selected = [item for item in pending if item[0].get('view_anchor')]
        # A still that already won selection and was deferred for bytes keeps
        # its place: it goes first, and new captures fill only what is left.
        carried = [] if motion_delivery else [item for item in pending if item[0]['seq'] in previously_deferred]
        carried_seqs = {f['seq'] for f, _ in carried}
        carry_over = []
        if carried and limit is not None and len(carried) > limit:
            carry_over = [f['seq'] for f, _ in carried[limit:]]
            carried = carried[:limit]
        if not motion_delivery and automatic and selected and limit is not None:
            current = (eligibility or {}).get('current_view')
            representatives = {}
            for item in selected:
                f = item[0]
                occurrence = f.get('view_occurrence', f['view_anchor'])
                prior = representatives.get(occurrence)
                if prior is None or (bool(f.get('view_closing')), f.get('view_stage') == 'settled', f['seq']) > (
                        bool(prior[0].get('view_closing')), prior[0].get('view_stage') == 'settled', prior[0]['seq']):
                    representatives[occurrence] = item
            priority = sorted(representatives.values(), key=lambda item: (
                item[0].get('view_anchor') == current,
                item[0].get('view_kind') in ('map', 'terminal'), item[0]['seq']), reverse=True)
            primary = {f['seq'] for f, _ in priority}
            priority += sorted((item for item in pending if item[0]['seq'] not in primary),
                               key=lambda item: item[0]['seq'], reverse=True)
            # Sampling picks by count only. Bytes are the deferral pass's job
            # below: a chosen frame that does not fit waits for the next reply.
            fresh = [item for item in priority if item[0]['seq'] not in carried_seqs]
            candidates = sorted(carried + fresh[:limit - len(carried)], key=lambda item: item[0]['seq'])
        elif not motion_delivery and automatic and limit is not None and len(pending) > limit:
            # Spread the bounded selection over the observed interval, keeping
            # both ends. It is sampling, not a promise of complete playback.
            others = [item for item in pending if item[0]['seq'] not in carried_seqs]
            slots = limit - len(carried)
            if slots <= 0 or not others:
                spread = []
            elif len(others) <= slots:
                spread = others
            else:
                indices = ([len(others) - 1] if slots == 1 else
                           [i * (len(others) - 1) // (slots - 1) for i in range(slots)])
                spread = [others[i] for i in indices]
            candidates = sorted(carried + spread, key=lambda item: item[0]['seq'])
        # Oldest first. The byte budget defers the rest to a later reply; it
        # never consumes a frame. A still larger than the whole budget still
        # goes alone, so a large configured capture size is never lost here,
        # and later motion samples queued behind it cannot hold it back.
        deferred = []
        for index, (frame, size) in enumerate(candidates):
            if limit is not None and len(frames) >= limit:
                if motion_delivery:
                    held.extend(f['seq'] for f, _ in candidates[index:])
                    break
                if automatic:
                    continue
                break
            if response_bytes + size > self.max_response_bytes and (
                    frames or not automatic or (motion_delivery and frame.get('motion'))):
                if motion_delivery:
                    held.extend(f['seq'] for f, _ in candidates[index:])
                elif automatic:
                    deferred = [f['seq'] for f, _ in candidates[index:]]
                    held.extend(deferred)
                break
            copied = deepcopy(frame)
            if not images:
                copied.pop('image', None)
            elif isinstance(copied.get('image'), bytes):
                copied['image'] = base64.b64encode(copied['image']).decode('ascii')
            frames.append(copied)
            response_bytes += size
        if carry_over:
            deferred = deferred + carry_over
            held.extend(carry_over)
        cursor = frames[-1]['seq'] if frames else offset
        if automatic:
            cursor = min(held) - 1 if held else self._serial
        result = {'visual_frames': frames, 'next_cursor': self.epoch + ':' + str(cursor),
                  'latest_cursor': self.epoch + ':' + str(self._serial),
                  'has_more': cursor < self._serial,
                  **self._enabled_cursor(),
                  'capture_mode': 'event_samples',
                  'timing': 'captured_at is process-monotonic seconds, not animation duration'}
        if gap:
            result['gap'] = gap
        if expired:
            result['expired_unmatched_frames'] = len(expired)
        if automatic:
            # MCP assembly applies the bridge's budget: one setting, one place.
            result['reply_bytes'] = self.max_response_bytes
            result['omitted_frames'] = len(pending) - len(frames)
            if motion_delivery:
                result['deferred_frames'] = result.pop('omitted_frames')
            if eligibility is not None:
                result['consumed_sequences'] = sorted(
                    previously_consumed | ({f['seq'] for f in frames} if motion_delivery
                                           else {f['seq'] for f, _ in pending} - set(deferred)))
                result['consumed_sequences'] = [n for n in result['consumed_sequences'] if n > cursor]
                if not motion_delivery and limit is not None:
                    # At most one sample's worth per read (limit <= 8192).
                    result['deferred_sequences'] = sorted(n for n in set(deferred) if n > cursor)
                    # The sample's own skips, below or above the cursor. If the
                    # MCP reply guard later moves the cursor back, they stay
                    # skipped. Bounded by the ledger capacity applied above.
                    chosen = {f['seq'] for f, _ in candidates}
                    result['skipped_sequences'] = sorted(f['seq'] for f, _ in pending if f['seq'] not in chosen)
                result['held_frames'] = len(held)
            gaps = [f['gap_before'] for f, _ in pending if f.get('gap_before')]
            if gaps:
                result['capture_gaps'] = deepcopy(gaps)
        return result


class VisualDelivery:
    """One session's visual cursor, used inside the presentation lane.

    The checkpoint survives normal MCP restarts. It records response assembly,
    not a remote acknowledgement: an interrupted transport can still lose a reply.
    It never advances the story cursor or changes the outcome of an action.
    """

    _CHECKPOINT_LIMIT = 2 * 1024 * 1024

    def __init__(self, *, clock=None, sleep=None):
        self._clock = clock
        self._sleep = sleep
        self.cursor = None
        self.reply_cursor = None
        self.generation = 0
        self.story_ids = deque(maxlen=8192)
        self.reset_story_ids = deque(maxlen=8192)
        self.consumed = []
        self.deferred = []
        self._checkpoint_scope = None
        self.mark = None
        self._persisted = None
        self._origin = None

    def reset(self):
        self.cursor = None
        self.reply_cursor = None
        self.generation += 1
        self.story_ids.clear()
        self.reset_story_ids.clear()
        self.consumed = []
        self.deferred = []
        self._checkpoint_scope = None
        self.mark = None
        self._persisted = None
        self._origin = None
        self._unsaved = False
        self._needs_baseline = False
        self._baseline_configuration_error = None
        self._baseline_since_enabled = False

    def start_new(self, client):
        """Match a fresh narration reader: old pictures are not new output.

        A reader that saw images off starts where the game switched them on,
        so the first reply after the switch carries its own lines' pictures.
        """
        since_enabled = getattr(self, '_baseline_since_enabled', False)
        self.reset()
        scope = self.scope(client)
        try:
            # latest_cursor is independent of paging. Read one metadata row,
            # not the entire retained backlog, to establish the baseline.
            page = client.visual_history(images=False, limit=1, timeout=2.0)
            if scope != self.scope(client):
                return
            self._baseline_configuration_error = page.get('configuration_error')
            self.cursor = page['latest_cursor']
            enabled = page.get('enabled_cursor')
            if since_enabled and isinstance(enabled, str):
                epoch, _, number = enabled.partition(':')
                latest_epoch, _, latest = self.cursor.partition(':')
                if epoch == latest_epoch and number.isdigit() and latest.isdigit() and int(number) <= int(latest):
                    self.cursor = enabled
            self.reply_cursor = self.cursor
            self._checkpoint_scope = self._checkpoint(client)
        except Exception:
            if scope != self.scope(client):
                return
            # Retry the baseline before this reader can deliver any images.
            self._needs_baseline = True
            self._baseline_since_enabled = since_enabled
        else:
            self._needs_baseline = False

    def resume(self, client, reader_mark=None):
        """A narration checkpoint alone must not replay old opening pictures."""
        if not self._restore(client, reader_mark) and self.cursor is None:
            self.start_new(client)

    def scope(self, client):
        return (self.generation, getattr(client, 'bridge_url', None),
                getattr(client, 'slot_prefix', None), getattr(client, 'credential', None),
                getattr(getattr(client, 'session_runtime', None), 'path', None))

    def _checkpoint(self, client):
        from .credentials import CredentialRole
        credential = getattr(client, 'credential', None)
        runtime = getattr(client, 'session_runtime', None)
        if (runtime is None or not getattr(runtime, 'path', None)
                or getattr(credential, 'role', None) != CredentialRole.SLOT):
            return None
        binding = credential.binding
        return (Path(runtime.path).with_suffix('.visual.json'),
                [binding.bridge_url, binding.bridge_launch_id,
                 binding.game_launch_id, binding.slot_id])

    def _restore(self, client, reader_mark=_NO_READER_EVIDENCE):
        """Load the image checkpoint paired with the reading position.

        reader_mark is the image mark the reading checkpoint names; None when
        no reading checkpoint names one (including none existing yet). True
        only when this rolled back to the state before the first image
        checkpoint: its cursor (even None) is the position to read from.
        """
        checkpoint = self._checkpoint(client)
        if checkpoint is None or checkpoint == self._checkpoint_scope:
            return False
        self._checkpoint_scope = checkpoint
        self.mark = None
        self._persisted = None
        self._origin = None
        self.cursor = None
        self.reply_cursor = None
        self.story_ids.clear()
        self.reset_story_ids.clear()
        self.consumed = []
        self.deferred = []
        path, binding = checkpoint
        try:
            with path.open('rb') as stream:
                raw = stream.read(self._CHECKPOINT_LIMIT + 1)
            if len(raw) > self._CHECKPOINT_LIMIT:
                return False
            saved = json.loads(raw)
            if not isinstance(saved, dict) or saved.get('version') != 1 or saved.get('binding') != binding:
                return False
            previous = saved.get('previous')
            origin = False
            if (reader_mark is not _NO_READER_EVIDENCE and saved.get('mark') != reader_mark
                    and isinstance(previous, dict) and previous.get('mark') == reader_mark):
                # The process stopped between this image checkpoint and the
                # reading one: the narration repeats, so do its images. With
                # no reading checkpoint naming one yet, that is the state
                # before this reader's first image checkpoint.
                saved = previous
                origin = reader_mark is None
            if origin and saved.get('cursor') is None:
                pass  # That reader read its images from the start.
            elif (not isinstance(saved.get('cursor'), str)
                    or not re.fullmatch(r'[0-9a-f]{32}:[0-9]{1,20}', saved['cursor'])):
                return False
            self.cursor = saved['cursor']
            reply_cursor = saved.get('reply_cursor')
            if (self.cursor and isinstance(reply_cursor, str)
                    and re.fullmatch(r'[0-9a-f]{32}:[0-9]{1,20}', reply_cursor)
                    and reply_cursor.split(':')[0] == self.cursor.split(':')[0]):
                self.reply_cursor = reply_cursor
            consumed = saved.get('consumed', [])
            if isinstance(consumed, list) and len(consumed) <= 8192 and all(type(n) is int and n >= 0 for n in consumed):
                self.consumed = consumed
            deferred = saved.get('deferred', [])
            if isinstance(deferred, list) and len(deferred) <= 8192 and all(type(n) is int and n >= 0 for n in deferred):
                self.deferred = deferred
            # Delivered anchors belong to this cursor's visual epoch, not to
            # the narration stream: a load keeps the epoch, and frames of
            # narration delivered before it still arrive. Occurrence ids are
            # unique, so they cannot match the loaded timeline's lines.
            ids = saved.get('story_ids')
            if (isinstance(ids, list)
                    and len(ids) <= 8192
                    and all(isinstance(x, str) and 0 < len(x) <= 128 for x in ids)):
                self.story_ids.extend(ids)
                pending = saved.get('reset_story_indices', [])
                if (isinstance(pending, list) and len(pending) <= 8192
                        and all(type(x) is int and 0 <= x < len(ids) for x in pending)):
                    self.reset_story_ids.extend(ids[x] for x in pending)
            if isinstance(saved.get('mark'), str):
                self.mark = saved['mark']
                self._persisted = {k: v for k, v in saved.items() if k != 'previous'}
            elif origin:
                self._origin = saved
            return origin
        except (OSError, ValueError):
            pass  # Optional delivery memory must never prevent an action/read.
        return False

    def _state(self, binding, mark):
        ids = [x for x in self.story_ids if isinstance(x, str) and 0 < len(x) <= 128]
        pending = set(self.reset_story_ids)
        return dict(version=1, binding=binding, mark=mark,
                    consumed=list(self.consumed), deferred=list(self.deferred),
                    cursor=self.cursor, reply_cursor=self.reply_cursor, story_ids=ids,
                    reset_story_indices=[i for i, identity in enumerate(ids) if identity in pending])

    def _note_origin(self, client):
        """Before this reader's first image checkpoint, remember its state.

        A reading checkpoint written before then (or none at all) names no
        image mark; the first image checkpoint keeps this state as the one
        such a reading position belongs to.
        """
        checkpoint = self._checkpoint(client)
        if checkpoint is not None and self._persisted is None:
            self._origin = self._state(checkpoint[1], None)

    def _save(self, client):
        checkpoint = self._checkpoint(client)
        if checkpoint is None or not self.cursor:
            return
        from .credentials import session_lock, write_private_document
        path, binding = checkpoint
        current = self._state(binding, uuid.uuid4().hex)
        saved = current
        # Keep the state the last reading checkpoint may still name (it is
        # saved after this one), unless both would exceed the restore limit.
        # Before the first image checkpoint that is the state no mark names.
        previous = self._persisted if self._persisted is not None else self._origin
        if (previous is not None and previous.get('binding') == binding
                and len(json.dumps(dict(current, previous=previous), ensure_ascii=True))
                <= self._CHECKPOINT_LIMIT):
            saved = dict(current, previous=previous)
        try:
            # Use the existing atomic private-file writer, with a short lock wait.
            # The session envelope itself (including its credentials) is untouched.
            with session_lock(path, timeout=.05):
                write_private_document(path, saved)
        except (OSError, ValueError):
            return  # Keep the in-memory cursor even if this checkpoint cannot save.
        self.mark = current['mark']
        self._persisted = current
        self._origin = None

    def begin(self, client, arguments):
        """Record frames already present before this public call can act."""
        self._call_visuals = getattr(client, 'see_visuals', False) is True
        if (not getattr(client, 'see_visuals', False)
                or os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') == '1'):
            return None
        scope = self.scope(client)
        now_fn = time.monotonic if self._clock is None else self._clock
        timeout = 2.0
        deadline = arguments.get('_response_deadline')
        if isinstance(deadline, (int, float)):
            timeout = min(timeout, max(0, deadline - now_fn()))
        try:
            page = client.visual_history(status_only=True, images=False, timeout=timeout) if timeout > 0 else {}
            if scope == self.scope(client):
                return page.get('latest_cursor')
        except Exception:
            pass  # Lack of evidence must not classify a new capture as old.
        return None

    def save_pending(self, client):
        """Write the checkpoint an attach(save=False) left for the lane."""
        if getattr(self, '_unsaved', False):
            self._unsaved = False
            self._save(client)

    def _commit(self, client, save):
        if save:
            self._save(client)
        else:
            self._unsaved = True

    def attach(self, ctx, result, scope, arguments, *, boundary=None, tool_name=None, save=True):
        client = ctx.client
        current_scope = self.scope(client)
        # A load observed in this call resets the setting until the next state
        # read reports it again; the call's own setting still anchors its lines.
        visuals = getattr(client, 'see_visuals', False) or (
            getattr(self, '_call_visuals', False) and not getattr(client, '_see_visuals_observed', False))
        if (isinstance(result, dict) and visuals
                and os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') != '1'
                and scope != current_scope and scope[1:] == current_scope[1:]):
            # A new game/load can reset the reader during this very wait.
            # Its returned narration was still delivered. Keep those exact ids
            # so delayed captures do not wait forever for already-read lines.
            # Never credit another binding. The same binding then reads its
            # pictures in this call, as its next call would: the loaded
            # scene's first frame belongs with the load's own reply.
            self._restore(client)
            self._note_origin(client)
            identities = _delivered_identities(result)
            self.reset_story_ids.extend(identities)
            if not getattr(client, 'see_visuals', False):
                self.story_ids.extend(identities)
                self._commit(client, save)
                return result
            scope = current_scope
        if (not getattr(client, 'see_visuals', False) and getattr(client, '_see_visuals_observed', False)
                and scope == self.scope(client)
                and os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') != '1'):
            from .reader_continuation import disable_reader
            disable_reader(ctx)
        # A private preflight starts a throwaway MCP reader. Its state response
        # never reaches the agent, so it must neither fetch nor checkpoint images.
        if (os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') == '1'
                or not isinstance(result, dict) or not getattr(client, 'see_visuals', False)
                or scope != self.scope(client)):
            return result
        if getattr(self, '_needs_baseline', False):
            self.start_new(client)
            new_scope = self.scope(client)
            # start_new resets our cursor once; a second reset or reattachment
            # during that read belongs to another delivery scope.
            if new_scope[0] != scope[0] + 1 or new_scope[1:] != scope[1:]:
                return result
            scope = new_scope
            if self._needs_baseline:
                if self._baseline_configuration_error:
                    return dict(result, _visual_observations={
                        'configuration_error': self._baseline_configuration_error})
                return result
        if getattr(ctx, 'reader_continuation', None) is None:
            # Images now follow this reader: its narration position must
            # checkpoint with them, wherever their delivery started.
            from .reader_continuation import ReaderContinuation
            ctx.reader_continuation = ReaderContinuation()
        self._restore(client)
        self._note_origin(client)
        from .presentation import presentation_value
        presentation = presentation_value(result)
        if not presentation and isinstance(result.get('wait'), dict):
            presentation = presentation_value(result['wait'])
        view = result.get('_visual_view') or presentation.get('visual_view') or {}
        if not view and isinstance(result.get('wait'), dict):
            view = result['wait'].get('_visual_view') or {}
        view_anchor = view.get('anchor', '')
        delivered = _delivered_identities(result)
        anchors = list(self.story_ids) + delivered
        if isinstance(view_anchor, str) and view_anchor:
            anchors.append('view:' + view_anchor)
        eligibility = dict(anchors=list(dict.fromkeys(anchors))[-8192:],
                           consumed=self.consumed, deferred=self.deferred, current_view=view_anchor)
        now_fn = time.monotonic if self._clock is None else self._clock
        sleep_fn = time.sleep if self._sleep is None else self._sleep
        timeout = 2.0
        deadline = arguments.get('_response_deadline')
        if isinstance(deadline, (int, float)):
            timeout = min(timeout, max(0.0, deadline - now_fn()))
        try:
            # A pulsing map/panel uses the shim's two-second fallback. A
            # quarter-second read otherwise hands its controls back without the
            # picture, which then arrives on the next action. Only a new view
            # gets this bounded grace; narration and terminal reveals never wait.
            grace = 2.25 if view.get('kind') in ('map', 'panel') else .25
            if isinstance(deadline, (int, float)):
                grace = min(grace, max(0.0, deadline - now_fn()))
            opportunity = now_fn() + grace
            waiting_for_view = bool(view_anchor and 'view:' + view_anchor not in self.story_ids)
            page = (client.visual_history(after=self.cursor, automatic=True,
                    images=not waiting_for_view, timeout=timeout,
                    **({'status_only': True, 'view': view_anchor} if waiting_for_view
                       else {'eligibility': eligibility}))
                    if timeout > 0 else {'error': 'Visual read deadline expired'})
            # A static map can need one scheduled redraw after the state scrape.
            # Give a newly observed view a deadline-bounded opportunity;
            # never wait for a terminal's whole reveal or delay repeat reads.
            while (waiting_for_view
                   and isinstance(page, dict) and 'visual_frames' in page
                   and not page.get('configuration_error')
                   and not page.get('view_ready')
                   and now_fn() + .05 < opportunity):
                sleep_fn(.05)
                try:
                    page = client.visual_history(after=self.cursor, automatic=True, images=False,
                        timeout=min(.5, max(.001, opportunity - now_fn())),
                        status_only=True, view=view_anchor)
                except Exception:
                    break  # Still try the single final image read.
            if waiting_for_view:
                # Metadata polls never consume delivery. Fetch the bytes once,
                # even if the final readiness poll failed transiently.
                remaining = timeout if not isinstance(deadline, (int, float)) else min(timeout, max(0, deadline - now_fn()))
                page = (client.visual_history(after=self.cursor, automatic=True, images=True,
                        timeout=remaining, eligibility=eligibility) if remaining > 0
                        else {'error': 'Visual read deadline expired'})
            if not isinstance(page, dict) or 'visual_frames' not in page:
                raise ValueError('Visual read unavailable')
            for frame in page['visual_frames']:
                if frame.get('image') and ctx.hooks.format_screenshot:
                    frame['image'] = ctx.hooks.format_screenshot(frame['image'])
                    if not isinstance(frame['image'], str) or not frame['image']:
                        raise ValueError('Image formatter returned no image')
        except Exception:
            # Do not change the action's outcome or consume the image cursor.
            page = {'unavailable': True}
        if scope != self.scope(client):
            return result
        if (page.get('gap') or {}).get('reason') == 'history_reset':
            self.story_ids.clear()
            # These lines were returned after the reader reset, before its
            # first image read discovered the new visual-history epoch.
            self.story_ids.extend(self.reset_story_ids)
            self.consumed = []
            self.deferred = []
        if 'visual_frames' in page:
            self.reset_story_ids.clear()
        page['_previous_story_ids'] = list(self.story_ids)
        page['_previous_consumed'] = list(self.consumed)
        page['_previous_deferred'] = list(self.deferred)
        page['_capture_boundary'] = boundary or self.reply_cursor
        if page.get('latest_cursor'):
            self.reply_cursor = page['latest_cursor']
        self.story_ids.extend(delivered)
        if view_anchor:
            self.story_ids.append('view:' + view_anchor)
        prepare = getattr(ctx, 'visual_reply_prepare', None)
        if prepare is not None and any(f.get('motion') or f.get('image') for f in page.get('visual_frames', [])):
            # MCP assembles and budgets the actual reply before this checkpoint,
            # so its byte guard defers frames instead of consuming them. Keep
            # the prepared reply so the outer renderer cannot budget twice.
            try:
                page['_prepared_reply'] = prepare(tool_name, arguments, result, page)
            except Exception:
                if not _drop_unpreparable_frames(prepare, tool_name, arguments, result, page):
                    # Image assembly is optional. Preserve the action result and
                    # leave the old cursor in place for the next successful read.
                    if delivered or view_anchor:
                        self._commit(client, save)
                    return dict(result, _visual_observations={'unavailable': True})
                try:
                    page['_prepared_reply'] = prepare(tool_name, arguments, result, page)
                except Exception:
                    if delivered or view_anchor:
                        self._commit(client, save)
                    return dict(result, _visual_observations={'unavailable': True})
            if scope != self.scope(client):
                return result
            # The prepared MCP content now owns the encoded images. Keep only
            # frame metadata here so logging this envelope cannot duplicate them.
            page['visual_frames'] = [{k: v for k, v in f.items() if k != 'image'}
                                     for f in page.get('visual_frames', [])]
        if page.get('next_cursor'):
            self.cursor = page['next_cursor']
            self.consumed = page.get('consumed_sequences', [])
            self.deferred = page.get('deferred_sequences', [])
            self._commit(client, save)
        elif delivered or view_anchor:
            # The cursor stays, but these lines were read: a late image for
            # them must not be held after a restart.
            self._commit(client, save)
        if (page.get('visual_frames') or page.get('gap') or page.get('unavailable') or page.get('configuration_error')
                or page.get('expired_unmatched_frames') or page.get('_prepared_reply') is not None):
            return dict(result, _visual_observations=page)
        return result


def _drop_unpreparable_frames(prepare, tool_name, arguments, result, page):
    """Mark the frames a reply cannot carry as unavailable, keeping the rest.

    One bad frame must not hold every later image behind the cursor. A fault
    without any frame is not a frame's: report False and keep them all.
    """
    def fails(frames):
        trial = {k: v for k, v in page.items() if k not in ('visual_frames', '_prepared_reply')}
        trial['visual_frames'] = deepcopy(frames)
        try:
            prepare(tool_name, arguments, result, trial)
        except Exception:
            return True
        return False
    if fails([]):
        return False
    bad = [frame for frame in page.get('visual_frames', []) if fails([frame])]
    if not bad:
        return False
    for frame in bad:
        frame.pop('image', None)
        frame.setdefault('image_unavailable', 'reply_error')
    return True


def _visual_story_sections(result):
    """Use the final composition's occurrence plan, not a stale nested wait."""
    from .overlay_presentation import _story_render_sections
    return _story_render_sections(result) if isinstance(result, dict) else []


def _delivered_identities(result):
    """Every story occurrence and content token this reply carries.

    One rule for all formats: text carries its story as rendered sections,
    JSON as structured story rows. Crediting reads both; only text placement
    needs the sections' positions.
    """
    if not isinstance(result, dict):
        return []
    from .presentation import story_parts
    identities = []
    for section in _visual_story_sections(result):
        identities += _section_story_ids(section) + list(section.get('_visual_content_tokens') or [])
    rows = result.get('_story_rows') if isinstance(result.get('story'), list) else None
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict):
            identities += [part['_story_id'] for part in story_parts(row)
                           if isinstance(part.get('_story_id'), str) and part['_story_id']]
            identities += list(row.get('_visual_content_tokens') or [])
    return list(dict.fromkeys(identities))


def _section_story_ids(section):
    """Native screenshot anchors name story ids, not delivery occurrences.

    Real bridge rows use source/sequence occurrence ids. The native story id
    survives composition in the atomic story parts, including continuations.
    """
    return [part['_story_id'] for part in section.get('_story_parts', ())
            if isinstance(part, dict) and isinstance(part.get('_story_id'), str)
            and part['_story_id']]


_UNAVAILABLE_LABELS = {
    'frame_size_limit': 'Image exceeds the capture size limit.',
    'buffer_size_limit': 'Image exceeds the visual history byte limit.',
    'invalid_image': 'Image data was missing or invalid.',
    'reply_error': 'Image could not be added to this reply.',
}


class FrameCaption(str):
    """Text that should travel with one specific frame if the reply is trimmed."""

    def __new__(cls, text, frame):
        caption = super().__new__(cls, text)
        caption.sequence = frame.get("seq")
        return caption


def interleaved_visual_items(text, result, page, *, enabled=True, debug=False):
    """Place frames after their identified rendered story occurrence.

    Whole rendered sections are matched in order, on line boundaries. A
    hidden or deduplicated occurrence sits where its line would have been:
    just before the next placed line (at the end when none follows).
    Unplaced frames stay at the end, and no frame can overtake an earlier
    capture.
    """
    if page.get('configuration_error'):
        return [('text', text)] + visual_content_items(page, debug=debug)
    if not enabled and debug:
        return [('text', text)] + visual_content_items(page, debug=debug)
    positions, cursor = {}, 0
    sections = _visual_story_sections(result)
    current_ids = {identity for section in sections for identity in
                   _section_story_ids(section) + list(section.get('_visual_content_tokens') or [])}
    first_story = None

    def line_find(value, start):
        # The first occurrence can sit inside a longer line (the receipt
        # "Selected 1: Wait." before the narration "Wait."): try the next one.
        start = text.find(value, start)
        while start >= 0 and ((start and text[start - 1] != '\n')
                              or (start + len(value) < len(text) and text[start + len(value)] != '\n')):
            start = text.find(value, start + 1)
        return start

    def identities(section):
        return _section_story_ids(section) + list(section.get('_visual_content_tokens') or ())

    shown = [section for section in (sections if enabled else ()) if section.get('text', '')]
    hidden = []
    # Where each shown rolled-back or loaded notice starts and ends, by the
    # timeline it starts: an image captured in that timeline sits after its
    # notice and before the notice that starts a later timeline.
    boundaries = []
    for index, section in enumerate(shown):
        value = section['text']
        start = line_find(value, cursor)
        # The next section whose line is shown: a hidden one in between has
        # no place to compare with (two hidden lines in a row).
        following = next((found for found in (line_find(later['text'], cursor)
                                              for later in shown[index + 1:]) if found >= 0), None)
        if start < 0 or (following is not None and following < start):
            # This section's own line was not shown (display dedupe); a
            # later section's line with the same words is not its place.
            # It takes the place its line would have had: just before the
            # next placed line, so its picture keeps capture order there.
            hidden += identities(section)
            continue
        if hidden:
            before = max(cursor, len(text[:start].rstrip('\n')))
            positions.update((identity, before) for identity in hidden)
            hidden = []
        if first_story is None and (section.get('occurrence_ids') or _section_story_ids(section) or section.get('_visual_content_tokens')):
            first_story = start
        cursor = start + len(value)
        positions.update((identity, cursor) for identity in identities(section))
        if type(section.get('_timeline_boundary_serial')) is int:
            boundaries.append((section['_timeline_boundary_serial'], start, cursor))
    previous = set(page.get('_previous_story_ids') or ())
    pieces, cursor, noted_motion = [], 0, set()
    for frame in page.get('visual_frames') or ():
        if not frame.get('image'):
            continue
        anchor = frame.get('after_story_id')
        offset = positions.get(anchor)
        requirements = frame.get('content_requirements') or []
        current_content = anchor in current_ids or any(token in current_ids for token in requirements)
        if frame.get('view_anchor'):
            # Screen images describe the observation as a whole. A late image
            # stays in this reply; never rewrite an older delivered entry.
            offset = len(text)
            if requirements and all(token in positions or token in previous for token in requirements):
                offset = max((positions.get(token, 0) for token in requirements), default=0)
            if anchor:
                # Both parts of a mixed panel/dialogue image must precede it.
                # If formatting hid the say, do not invent an earlier position.
                offset = max(offset, positions.get(anchor, 0 if anchor in previous else len(text)))
        preceding = _capture_precedes_call(frame, page) and not current_content
        serial = frame.get('timeline_serial')
        # A timeline whose notice this reply shows is not an earlier one,
        # even when a later notice starts the current timeline.
        shown_timeline = type(serial) is int and any(s == serial for s, _, _ in boundaries)
        earlier_timeline = (_earlier_visual_timeline(frame, page) and not current_content
                            and not shown_timeline)
        if preceding:
            # Presence before the call is evidence; an old say anchor alone is
            # not. A choice can create a new image without publishing a say.
            offset = 0
        elif earlier_timeline:
            # No ordering proof (e.g. delayed transport): retain the picture,
            # but explicitly distinguish it from the loaded/current scene.
            offset = len(text)
        elif offset is None or not current_content:
            offset = first_story if enabled and first_story is not None and (anchor in previous or frame.get('before_story') is True) else len(text)
        if not earlier_timeline and type(serial) is int:
            # A landing's image (its anchor the last line before a rewind)
            # comes after the notice that starts its timeline, also when
            # both were captured before this call.
            offset = max([offset] + [end for s, _, end in boundaries if s <= serial])
            if shown_timeline:
                # ...and before the notice that leaves that timeline.
                offset = min([offset] + [start for s, start, _ in boundaries if s > serial])
        if not enabled:
            offset = len(text)  # Structured text stays intact; images follow it.
        offset = max(cursor, offset)
        if offset > cursor:
            pieces.append(('text', text[cursor:offset]))
        if earlier_timeline and not preceding:
            pieces.append(('text', FrameCaption('Image from an earlier game timeline.', frame)))
        if frame.get('motion'):
            # This describes the observed anchor, not the age of the scene.
            # A new scene can follow a choice without publishing a new say.
            # Never relabel that as an old scene merely because its say is old.
            earlier = anchor in previous and anchor not in current_ids
            segment = frame['motion']['segment']
            pieces.append(('motion', dict(frame, _earlier_narration=(
                earlier and segment not in noted_motion))))
            if earlier:
                noted_motion.add(segment)
        pieces.append(('image', frame['image']))
        cursor = offset
    if cursor < len(text):
        pieces.append(('text', text[cursor:]))
    return pieces or [('text', text)]


def _capture_precedes_call(frame, page):
    boundary, latest = page.get('_capture_boundary'), page.get('latest_cursor')
    if (not isinstance(boundary, str) or not isinstance(latest, str)
            or type(frame.get('seq')) is not int):
        return False
    try:
        epoch, number = boundary.split(':')
        return epoch == latest.split(':')[0] and 0 < frame['seq'] <= int(number)
    except (ValueError, TypeError):
        return False


def _earlier_visual_timeline(frame, page):
    current = page.get('current_timeline') or {}
    return (isinstance(frame.get('shim_instance'), str)
            and frame['shim_instance'] == current.get('shim_instance')
            and type(frame.get('timeline_serial')) is int
            and type(current.get('timeline_serial')) is int
            and frame['timeline_serial'] < current['timeline_serial'])


def visual_content_items(page, *, debug=False):
    """Plain content descriptors, converted to MCP types at the boundary."""
    if page.get('configuration_error'):
        return [('text', 'Automatic images unavailable: ' + str(page['configuration_error']))]
    if not debug:
        return [part for f in page.get('visual_frames', []) if f.get('image')
                for part in ([('motion', f)] if f.get('motion') else []) + [('image', f['image'])]]
    if page.get('unavailable'):
        return [('text', 'Visual observations could not be read for this reply.')]
    frames = page.get('visual_frames') or []
    note = 'Visual observations captured during play (in capture order):'
    if page.get('omitted_frames'):
        note += ' {} captures omitted to limit image volume.'.format(page['omitted_frames'])
    if page.get('gap') or page.get('capture_gaps'):
        note += ' Part of the visual history is unavailable.'
    if page.get('expired_unmatched_frames'):
        note += ' {} captures expired without a matching delivered anchor.'.format(page['expired_unmatched_frames'])
    content = [('text', note)]
    for frame in frames:
        label = 'Captured frame {}'.format(frame['capture_sequence'])
        if 'captured_at' in frame:
            label += ' at {:.3f}s'.format(frame['captured_at'])
        if 'timeline_serial' in frame:
            label += ', timeline {}'.format(frame['timeline_serial'])
        if 'say_serial' in frame:
            label += ', dialogue {}'.format(frame['say_serial'])
        label += ' (historical observation, not a new actionable screen).'
        if frame.get('image_unavailable'):
            label += ' ' + _UNAVAILABLE_LABELS.get(frame['image_unavailable'], 'Image unavailable.')
        content.append(('text', FrameCaption(label, frame) if frame.get('image') else label))
        if frame.get('image'):
            if frame.get('motion'):
                content.append(('motion', frame))
            content.append(('image', frame['image']))
    return content
