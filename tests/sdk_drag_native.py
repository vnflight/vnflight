"""Portable verbatim engine-source fixtures; no installed engine is consulted."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path


@lru_cache(maxsize=None)
def engine_drag(family):
    fixture = Path(__file__).parent / 'fixtures' / 'engine_drag_native.json'
    rows = json.loads(fixture.read_text(encoding='utf-8'))['engines'][family]
    for row in rows.values():
        assert hashlib.sha256(row['source'].encode('utf-8')).hexdigest() == row['source_sha256']
        assert 'Permission is hereby granted' in row['license']
    return rows
