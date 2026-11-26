"""Agent save names must not become live Ren'Py markup in ``_save_name``.

Native Save/Load screens draw ``text FileSaveName(slot)``; ``[..]`` is
substituted and ``{..}`` parsed as text tags, so a raw name such as
``Day 3 [before boss]`` raised on every render of that page.
"""
import re

import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node

NAMES = ["Day 3 [before boss]", "Ch.2 {pre-fight}", "Gold {b", "[[already]] {{doubled}}",
         "LLM Player Save", "", "Đà Lạt [đêm] {i}"]


@pytest.mark.parametrize("name", NAMES)
def test_escaped_save_name_has_no_live_markup_and_round_trips(name):
    helpers = load_shim_functions("_vnf_escape_save_name", "_vnf_unescape_save_name",
                                  namespace={"basestring": str})
    escaped = helpers["_vnf_escape_save_name"](name)
    # Every remaining bracket/brace is part of a doubled (literal) pair.
    assert re.sub(r"\[\[|\{\{", "", escaped).count("[") == 0
    assert re.sub(r"\[\[|\{\{", "", escaped).count("{") == 0
    assert helpers["_vnf_unescape_save_name"](escaped) == name


def test_save_command_writes_the_escaped_name():
    source = __import__("ast").unparse(function_node(parse_shim_python(), "_vnf_cmd_save"))
    assert "_vnf_verified_save(slot, _vnf_escape_save_name(_vnf_text(name)), overwrite)" in source


@pytest.mark.parametrize("function", ["_vnf_cmd_save", "_vnf_cmd_saves"])
def test_every_save_name_read_is_unescaped(function):
    source = __import__("ast").unparse(function_node(parse_shim_python(), function))
    reads = re.findall(r"[^\n]*['\"]_save_name['\"][^\n]*", source)
    assert reads, function
    for line in reads:
        assert "_vnf_unescape_save_name(" in line, line
