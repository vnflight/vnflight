"""The shim's logical lines as Ren'Py 6.99's script lexer splits them.

That lexer pairs single quote characters (a triple-quoted string is three
strings to it) and counts brackets between them, so a docstring that quotes a
lone bracket opens a logical line that swallows the rest of the file. The
engine then refuses the whole script ("Overly long logical line").
"""
import re
from pathlib import Path

import pytest

SHIM = Path(__file__).parents[1] / "vnflight.rpy"
LIMIT = 65536
_WORD = re.compile(r"__(\w+)|\w+| +|.", re.S)


def logical_lines(data, filename="vnflight.rpy"):
    """(first line number, length) of each logical line; raise past LIMIT."""
    backslash, newline = chr(92), chr(10)
    # parser.munge_filename: __name is read as _m1_<file stem>__name.
    stem = re.sub(r"[^a-zA-Z0-9_]", lambda m: hex(ord(m.group(0))),
                  Path(filename).stem.replace(" ", "_"))
    prefix = "_m1_" + stem + "__"
    data = data.replace(chr(13), "")
    if not data.endswith(newline):
        data += newline
    pos, number, lines = 0, 1, []
    while pos < len(data):
        start, line, depth = number, "", 0
        while True:
            c = data[pos]
            if c == newline and not depth:
                pos += 1
                number += 1
                lines.append((start, len(line)))
                break
            if c == newline:
                number += 1
            if c == backslash and data[pos + 1] == newline:
                pos += 2
                number += 1
                line += c + newline
                continue
            if c in "([{":
                depth += 1
            if c in ")]}" and depth:
                depth -= 1
            if c == "#":
                while data[pos] != newline:
                    pos += 1
                continue
            if c in "\"'`":
                delim, escape = c, False
                line += c
                pos += 1
                while pos < len(data):
                    c = data[pos]
                    if c == newline:
                        number += 1
                    pos += 1
                    line += c
                    if escape:
                        escape = False
                    elif c == delim:
                        break
                    elif c == backslash:
                        escape = True
                continue
            match = _WORD.match(data, pos)
            word, private = match.group(0), match.group(1)
            if private and "__" not in private:
                # The reader measures a private name as it renames it.
                word = prefix + private
            line += word
            if len(line) > LIMIT:
                raise ValueError("logical line from line {} runs past {} characters".format(start, LIMIT))
            pos = match.end(0)
    return lines


def test_ren_py_6_99_splits_the_shim_into_bounded_logical_lines():
    logical_lines(SHIM.read_text(encoding="utf-8"))


def test_a_quoted_lone_bracket_in_a_docstring_is_caught():
    body = '    def f():\n        """Keeps "{{" escaped."""\n        return 1\n'
    with pytest.raises(ValueError):
        logical_lines("init python:\n" + body + "    x = 1\n" * 20000)
    assert logical_lines("init python:\n" + body.replace('"{{"', "doubled braces"))


def test_a_private_name_counts_as_the_reader_renames_it():
    # 39,000 characters as written; each __x read as _m1_vnflight__x
    # takes the logical line past the limit.
    source = "init python:\n    x = (\n" + "        __x,\n" * 3000 + "    )\n"
    with pytest.raises(ValueError):
        logical_lines(source)
    assert logical_lines(source.replace("__x", "x_x"))
