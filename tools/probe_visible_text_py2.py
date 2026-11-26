# -*- coding: utf-8 -*-
"""Pinned SDK parser contracts and shim compilation under the SDK Python 2."""
from __future__ import print_function, unicode_literals
import io
import json
import os
import re
import sys
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tests'))
from engine_visible_text import SDK, engine, function


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


with io.open(os.path.join(ROOT, 'vnflight.rpy'), encoding='utf-8') as stream:
    shim = stream.read()
for version in sorted(SDK['engines']):
    scope = dict(renpy=engine(version))
    exec(compile(function(shim, '_vnf_plain_text'), 'visible-text', 'exec'), scope)
    plain = scope['_vnf_plain_text']
    require(plain('Đinh {{rt} {rt}hidden{b}nested{/b}{/rt} λ', allow=set()) == 'Đinh {rt}  λ', version)
    source = 'Visible{done}HIDDEN'
    require(plain(source, allow=set(), dialogue=True) == ('VisibleHIDDEN' if version.startswith('6.') else 'Visible'), version)
    require(plain(source, allow=set()) == 'VisibleHIDDEN', version)
    if not version.startswith('6.'):
        require(plain('A{alt}hidden{art}ruby{/art}{/alt}B', allow=set()) == 'AB', version)
blocks = 0
lines = shim.splitlines(True)
for start, line in enumerate(lines):
    if not re.match(r'^(?:init .*python|python early):\s*$', line):
        continue
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith((' ', '\t'))):
        end += 1
    compile(textwrap.dedent(''.join(lines[start + 1:end])), 'shim-block', 'exec')
    blocks += 1
print(json.dumps(dict(passed=True, engine_contracts=sorted(SDK['engines']),
                     compiled_shim_blocks=blocks, python=sys.version, optimize=sys.flags.optimize)))
