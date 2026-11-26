"""Best-effort bookkeeping, deliberately separate from credential persistence."""
import json
import os
from pathlib import Path
from functools import lru_cache

from .credentials import is_path_link
from .diagnostics import diagnostic
from .jsonl_store import JsonlStore


@lru_cache(maxsize=128)
def _unavailable(path):
    diagnostic('Optional ownership note unavailable; automatic retention will keep this file: ' + str(path))


def write_owned_note(path, document):
    """Publish a non-secret cleanup hint. Failure never authorizes cleanup.

    Unlike credential documents, notes may live in ordinary log directories.
    They need neither a private parent nor a persistent lock file. An incomplete
    or missing note simply leaves its associated file outside retention.
    """
    temporary = None
    try:
        target = Path(path)
        if is_path_link(target) or is_path_link(target.parent):
            return False
        encoded = json.dumps(document, ensure_ascii=True).encode('utf-8')
        if target.is_file() and target.stat().st_size <= 16384:
            if target.read_bytes() == encoded:
                return True
        fd, temporary = JsonlStore.stage(target)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encoded)
        os.replace(temporary, target)
        temporary = None
        return True
    except Exception:
        # The caller's durable operation is independent of this optional hint.
        _unavailable(str(path))
        return False
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
