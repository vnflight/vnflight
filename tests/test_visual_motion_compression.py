"""Owned synthetic PNGs: losslessness, worker ownership, bounds and fallback."""
import io
import random
from pathlib import Path
import struct
import threading
import zlib

from PIL import Image
import pytest

from test_visual_motion_prototype import module, make, finish


def png(width=32, height=16, color=(29, 60, 90), split=False):
    row = bytes(color)*width
    pixels = (b'\x00' + row)*height
    packed = zlib.compress(pixels, 0)
    chunks = [module._png_chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)),
              module._png_chunk(b'tEXt', b'owned\x00fixture')]
    if split:
        chunks.extend(module._png_chunk(b'IDAT', p) for p in (packed[:10], packed[10:]))
    else:
        chunks.append(module._png_chunk(b'IDAT', packed))
    return b'\x89PNG\r\n\x1a\n'+b''.join(chunks)+module._png_chunk(b'IEND', b'')


@pytest.mark.parametrize('level', [1, 6])
@pytest.mark.parametrize('split', [False, True])
def test_recompression_preserves_pixels_metadata_and_is_smaller(level, split):
    original = png(split=split)
    result = module.recompress_png(original, level, 4096)
    assert len(result) < len(original)
    before, after = Image.open(io.BytesIO(original)), Image.open(io.BytesIO(result))
    assert before.tobytes() == after.tobytes()
    assert before.info == after.info


def test_work_bounds_apply_to_inflated_data_too():
    original = png(256, 256)
    compressed = module.recompress_png(original, 6, 1024*1024)
    assert len(compressed) < 4096
    with pytest.raises(ValueError, match='inflated bound'):
        module.recompress_png(compressed, 1, 4096)
    with pytest.raises(ValueError, match='input bound'):
        module.recompress_png(original, 1, 4096)


def test_invalid_png_falls_back_without_losing_later_frames(tmp_path):
    r, now = make(tmp_path, compression_level=1)
    r.observe(1, 'broken', lambda: b'not-png')
    now[0] = .2
    good = png()
    r.observe(1, 'good', lambda: good)
    report = finish(r)
    bad, ok = report['samples']
    assert bad['compression_error'] == 'ValueError'
    assert bad['status'] == ok['status'] == 'written'
    assert (Path(r.directory)/bad['file']).read_bytes() == b'not-png'
    assert ok['stored_bytes'] < ok['bytes']


def test_worker_compression_does_not_block_recent_originals(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original_function = module.recompress_png
    threads = []
    def blocked(*args):
        threads.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return original_function(*args)
    monkeypatch.setattr(module, 'recompress_png', blocked)
    original = png()
    r, now = make(tmp_path, compression_level=1, recent_bytes=len(original)*2,
                  queue_bytes=len(original)*2)
    try:
        r.observe(1, 'first', lambda: original)
        assert entered.wait(5)
        # Recent originals are available while encoding is still blocked.
        assert r.recent_frames() == [(1, original)]
        for n in range(1, 6):
            now[0] = n*.2
            r.observe(1, 'later', lambda: original)
        recent = r.recent_frames()
        assert [seq for seq,_ in recent] == [5, 6]
        assert sum(len(frame) for _,frame in recent) <= len(original)*2
    finally:
        release.set()
        report = finish(r)
    assert all(t is not threading.current_thread() for t in threads)
    assert report['peak_pending_bytes'] <= len(original)*2
    assert report['peak_recent_bytes'] <= len(original)*2
    assert any(s['status']=='queue_evicted' for s in report['samples'])
    assert report['samples'][-1]['compression'] == 'smaller'
    r.clear_recent()
    assert not r.recent_frames()


def test_bad_crc_and_truncated_stream_are_rejected():
    data = png()
    with pytest.raises(ValueError):
        module.recompress_png(data[:-2], 1, 4096)
    damaged = bytearray(data)
    damaged[20] ^= 1
    with pytest.raises(ValueError, match='checksum'):
        module.recompress_png(bytes(damaged), 1, 4096)


def test_no_compression_keeps_exact_sdk_bytes(tmp_path):
    r, now = make(tmp_path, compression_level=0)
    original = png()
    r.observe(1, 'frame', lambda: original)
    report = finish(r)
    sample = report['samples'][0]
    assert sample['compression'] == 'original'
    assert (Path(r.directory)/sample['file']).read_bytes() == original


def test_no_storage_growth_for_incompressible_frame():
    noise = Image.frombytes('RGB', (128, 128), random.Random(42).randbytes(128*128*3))
    buffer = io.BytesIO()
    noise.save(buffer, format='PNG', compress_level=6)
    original = buffer.getvalue()
    result = module.recompress_png(original, 1, 128*128*4)
    assert len(result) <= len(original)
    assert Image.open(io.BytesIO(result)).tobytes() == noise.tobytes()


def test_animated_png_and_bad_stream_are_not_rewritten():
    original = png()
    animated = original[:33] + module._png_chunk(b'acTL', struct.pack('>II', 2, 0)) + original[33:]
    with pytest.raises(ValueError, match='Animated PNG'):
        module.recompress_png(animated, 1, 4096)
    # Valid PNG CRC but a truncated zlib stream must not become a new picture.
    packed = zlib.compress((b'\x00'+bytes((29,60,90))*32)*16, 0)[:-1]
    broken = original[:33] + module._png_chunk(b'IDAT', packed) + module._png_chunk(b'IEND', b'')
    with pytest.raises(ValueError, match='stream checksum'):
        module.recompress_png(broken, 1, 4096)
