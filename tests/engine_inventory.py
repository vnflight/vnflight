"""Pinned native engine facts; missing corpus entries fail instead of skipping."""
import json
from pathlib import Path

_CORPUS = json.loads((Path(__file__).parent / 'fixtures' /
                     'engine_inventory_permissions.json').read_text(encoding='utf-8'))


def sdk_fact(version, name):
    return _CORPUS[version]['excerpts'][name]
