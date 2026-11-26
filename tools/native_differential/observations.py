"""Read SDK fixture snapshots while their writers may be replacing the contents."""
import asyncio
import json
import time


def _read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def read_observation(path):
    try:
        return _read(path)
    except (OSError, ValueError):
        return None


def read_complete(path, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return _read(path)
        except (OSError, ValueError):
            time.sleep(.05)
    raise TimeoutError('No complete fixture JSON snapshot: ' + str(path))


async def read_complete_async(path, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return _read(path)
        except (OSError, ValueError):
            await asyncio.sleep(.05)
    raise TimeoutError('No complete fixture JSON snapshot: ' + str(path))
