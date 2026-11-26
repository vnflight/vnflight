"""The shipped Markdown must be clean UTF-8 with no double-encoded text.

A script that opens a repo file without ``encoding="utf-8"`` on Windows reads
``—`` as cp1252 and writes it back as ``â€”``; PowerShell's ``Set-Content``
adds a BOM or writes ANSI.  Both have reached the public docs before, so the
bytes are checked here rather than at export time.
"""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = sorted([ROOT / "README.md", *(ROOT / "docs").glob("*.md")])

# UTF-8 of a cp1252 mis-decode of a common non-ASCII character: "â" followed
# by a C1 punctuation byte (— – “ ” ’ … ), "Ă" (cp1250 variant), and "Â"
# before a non-breaking space or a copyright sign.
DOUBLE_ENCODED = (
    b"\xc3\xa2\xe2\x82\xac",   # "â€" — the em/en dash and curly-quote family
    b"\xc3\xa2\xe2\x80",       # "â€œ"/"â€" seen through a second pass
    b"\xc4\x82",               # "Ă"
    b"\xc3\x82\xc2\xa0",       # "Â" + NBSP
    b"\xc3\x82\xc2\xa9",       # "Â©"
)


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_markdown_is_clean_utf8(path):
    data = path.read_bytes()
    assert not data.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM"
    data.decode("utf-8")  # raises on ANSI bytes
    for line_no, line in enumerate(data.split(b"\n"), 1):
        for sig in DOUBLE_ENCODED:
            assert sig not in line, (
                f"double-encoded text at line {line_no}: {line[:100]!r}")
