"""Every registered state box is assigned at shim module level.

A shim edit once deleted
_vnf_action_metadata_log_after, and the test loader quietly created it
(load_shim_functions setdefaults every registered box), so no test noticed
that the contained metadata failure would raise NameError at runtime.
"""
import ast
import re

from test_shim_static import SHIM, parse_shim_python


def test_every_registered_box_has_a_module_level_assignment():
    source = SHIM.read_text(encoding="utf-8")
    block = source[source.index('"boxes": {'):source.index('"native_boxes"')]
    names = re.findall(r'"(_vnf_[A-Za-z0-9_]+)": \(', block)
    assert names
    module = parse_shim_python()
    assigned = {target.id for node in ast.walk(module) if isinstance(node, ast.Assign)
                for target in node.targets if isinstance(target, ast.Name)}
    assert [name for name in names if name not in assigned] == []
