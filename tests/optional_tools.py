"""Skip markers for tests of development tools that a tree may leave out.

The public source export (``git archive``) omits the release gate and the
native runners built on it; tests of those files skip there instead of
failing.
"""
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / 'tools'


def needs_tool(*names):
    """Skip unless every named file exists under tools/."""
    missing = [name for name in names if not (TOOLS / name).exists()]
    return pytest.mark.skipif(bool(missing), reason='not in this tree: '
                              + ', '.join('tools/' + name for name in missing))
