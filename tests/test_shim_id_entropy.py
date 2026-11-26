"""SDK6 identities must not share the game's deterministic random stream."""
import ast
import os
import random
import subprocess
import sys
import textwrap

from test_shim_static import SHIM, iter_python_blocks
from python_runtime_helpers import python_script_command, sdk_python


def fallback_source():
    for _, source in iter_python_blocks(SHIM.read_text(encoding="utf-8")):
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Try) and any(
                    isinstance(child, ast.Import)
                    and any(alias.asname == "_vnf_uuid_module" for alias in child.names)
                    for child in node.body)):
                body = node.handlers[0].body
                return textwrap.dedent("\n".join(source.splitlines()[
                    body[0].lineno - 1:body[-1].end_lineno]))
    raise AssertionError("SDK6 identity fallback not found")


CHECK = """
def check(condition, message):
    if not condition:
        raise RuntimeError(message)
random.seed(1729)
before = random.getstate()
one = _vnf_uuid_module.uuid4()
check(random.getstate() == before, 'Shim identity consumed game randomness')
random.seed(1729)
two = _vnf_uuid_module.uuid4()
check(one.hex != two.hex, 'Reseeding the game repeated a shim identity')
check(len(one.hex) == len(two.hex) == 32, 'Identity is not 128-bit hex')
check(int(one.hex, 16) >= 0 and str(one) == one.hex, 'Identity is not a native string')
print('Identity entropy and native string verified')
"""


def test_fallback_is_independent_of_game_randomness():
    namespace = dict(_vnf_os_module=os, _vnf_sys=sys, random=random)
    prior = random.getstate()
    try:
        exec(fallback_source() + CHECK, namespace)
    finally:
        random.setstate(prior)


def test_sdk6_fallback_uses_os_entropy_under_its_own_python(tmp_path):
    python = sdk_python('6.99.4')
    bootstrap = "import sys, os, random\n_vnf_os_module = os\n_vnf_sys = sys\n"
    script = tmp_path / 'sdk6_id_entropy.py'
    script.write_text('# -*- coding: utf-8 -*-\n' + bootstrap + fallback_source() + CHECK, encoding='utf-8')
    # The SDK ships .pyo stdlib files only. CHECK deliberately uses explicit
    # raises, because -OO would erase Python assert statements.
    result = subprocess.run(python_script_command(python, script),
                            text=True, capture_output=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stderr
    assert "verified" in result.stdout
