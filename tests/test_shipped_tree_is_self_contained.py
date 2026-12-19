"""The core repository's tests must not depend on private workspace content.

Local integration tests belong in the enclosing workspace, not this repo.
This guard runs in standalone clones as well as the development workspace.
"""
import os
import re
import subprocess

import pytest

_TESTS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_TESTS)

_FORBIDDEN = [
    (re.compile(r"^\s*(from|import)\s+(harness|diagnostics|vnharness|journal|recall)\b"),
     "imports a package the release does not ship"),
    (re.compile(r"renpy-\d[\w.]*-sdk"), "reads Ren'Py SDK source"),
    (re.compile(r"""_renpy6_sdk_root|/\s*["']renpy["']\s*/|/\s*["']renpy/"""
                r"""|sdk_directory\(.*\)\s*/\s*["']renpy\b"""), "reads Ren'Py engine source"),
    (re.compile(r"""ROOT\s*/\s*["']mods["']|_root,\s*["']mods["']"""), "reads the mods directory"),
    (re.compile(r"""["']mods/[A-Za-z0-9_]+\.rpy["']"""), "reads a game-specific mod file"),
    (re.compile(r"echoes_of_tomorrow/game|mystic_cafe/game"), "reads sample-game source"),
    (re.compile(r"""["'](echoes_of_tomorrow|mystic_cafe)["']\s*,\s*["']game["']"""), "reads sample-game source through a path helper"),
    (re.compile(r"GOG Games|Steam\\\\steamapps|steamapps/common"), "needs a store install"),
    (re.compile(r"""["']diagnostics/"""), "reads diagnostics fixtures"),
]

# Fake mod entries in config fixtures, fake launch commands and configured
# log locations are fine: they name files that are never opened. Only a real
# read is a dependency, so the mod-file, SDK and diagnostics patterns apply to
# lines that also open/read/glob or build a path from one.
_READ_HINT = re.compile(
    r"read_text|read_bytes|open\(|glob\(|\.exists\(|\.is_file\(|read\(\)"
    r"|ROOT\s*/|Path\(|parametrize"
)
# A diagnostics path is also read when it is joined onto another path.
_DIAGNOSTICS_JOIN = re.compile(r"""join\(|/\s*["']diagnostics/""")
_NEEDS_READ_HINT = {"reads a game-specific mod file", "reads Ren'Py SDK source",
                    "reads diagnostics fixtures"}
# A path joined onto a test's own temporary directory names an owned fake
# engine, not installed engine source.
_ENGINE_BASE = re.compile(r"""(\w+)\s*/\s*["']renpy(?:["']\s*/|/)""")
_ASSIGN = re.compile(r"^\s*([A-Za-z_][\w\s,]*?)\s*=(?!=)\s*(.+)$")
_TMP = re.compile(r"\btmp_path\b|\btmpdir\b|\btmp_path_factory\b")
_SELF = os.path.basename(__file__)


def _shipped_modules() -> list[str]:
    """Test modules a `git archive` export ships: export-ignored ones are left
    out. Inside an exported tree (no git checkout) every module is shipped."""
    names = sorted(
        n for n in os.listdir(_TESTS)
        if n.startswith("test_") and n.endswith(".py") and n != _SELF
    )
    if not os.path.exists(os.path.join(_ROOT, ".git")):
        return names
    # Send paths through stdin so collection cannot outgrow the Windows
    # command line. NUL separation keeps Git from quoting unusual names.
    result = subprocess.run(
        ["git", "-C", _ROOT, "check-attr", "--stdin", "-z", "export-ignore"],
        input="".join("tests/" + n + "\0" for n in names),
        capture_output=True, encoding="utf-8", check=True)
    fields = result.stdout.split("\0")
    ignored = {path.rsplit("/", 1)[-1]
               for path, value in zip(fields[::3], fields[2::3]) if value == "set"}
    return [n for n in names if n not in ignored]


def _temporary_names(lines) -> set[str]:
    """Names every assignment of which builds on a temporary directory."""
    seen = {}
    for line in lines:
        match = _ASSIGN.match(line)
        if not match:
            continue
        for name in match.group(1).split(","):
            name = name.strip()
            if name.isidentifier():
                seen[name] = seen.get(name, True) and bool(_TMP.search(match.group(2)))
    return {"tmp_path", "tmpdir"} | {name for name, owned in seen.items() if owned}


def test_private_test_tree_is_not_shipped():
    assert not os.path.exists(os.path.join(_TESTS, "local"))


@pytest.mark.parametrize("module", _shipped_modules())
def test_shipped_module_references_only_shipped_content(module):
    path = os.path.join(_TESTS, module)
    hits = []
    with open(path, encoding="utf-8-sig") as f:
        lines = f.readlines()
    temporary = _temporary_names(lines)
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for pattern, why in _FORBIDDEN:
            if not pattern.search(line):
                continue
            if why == "reads Ren'Py engine source":
                if (re.search(r'\.write_(?:text|bytes)\(', line)
                        and not _READ_HINT.search(line)):
                    # Creating an owned fake SDK under tmp_path is not a
                    # dependency on an installed engine's source.
                    continue
                bases = set(_ENGINE_BASE.findall(line))
                if bases and bases <= temporary:
                    continue
            if (why in _NEEDS_READ_HINT and not _READ_HINT.search(line)
                    and not (why == "reads diagnostics fixtures"
                             and _DIAGNOSTICS_JOIN.search(line))):
                continue
            hits.append(f"{module}:{lineno}: {why}: {stripped[:100]}")
    assert not hits, "\n".join(hits)
