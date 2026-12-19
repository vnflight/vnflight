"""The pinned engine excerpt corpus is exactly what the capture tool cuts from
the owned SDKs. A checkout without those SDKs skips this check; the tests that
use the corpus still run."""
import json
from pathlib import Path

import pytest

from tools.capture_inventory_engine_fixtures import TIMED_ONLY_VERSIONS, VERSIONS, capture
from python_runtime_helpers import sdk_directory

CORPUS = Path(__file__).parent / 'fixtures' / 'engine_inventory_permissions.json'


def test_corpus_matches_a_fresh_capture_from_the_owned_sdks():
    missing = [str(sdk_directory(v)) for v in VERSIONS + TIMED_ONLY_VERSIONS
               if not sdk_directory(v).is_dir()]
    if missing:
        pytest.skip('SDK integration fixture is not installed: ' + ', '.join(missing))
    root = sdk_directory(VERSIONS[0]).parent
    assert capture(root) == json.loads(CORPUS.read_text(encoding='utf-8'))
