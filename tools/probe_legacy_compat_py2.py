# -*- coding: utf-8 -*-
"""No game launch: production fallback versus real SDK tokenizer/filter.

Use SDK7.5.2's Python2 executable, --sdk <sdk root>, --legacy-renpy <6.99.12 renpy dir>.
The legacy tokenizer executes its exact Cython algorithm with type declarations
erased; the comparison tokenizer is the actual compiled SDK7 extension. This is
not a claim of native6 compiled-tokenizer or graphical acceptance.
"""
from __future__ import print_function, unicode_literals
import sys
# The shipped R6 interpreter needs explicit engine-library paths under -S;
# these contain only SDK modules, never game scripts or player data.
if '--compiled-legacy-root' in sys.argv:
    _legacy_root = sys.argv[sys.argv.index('--compiled-legacy-root') + 1]
    sys.path[:0] = [_legacy_root + '/lib/pythonlib2.7',
                   _legacy_root + '/lib/windows-i686/Lib']
import argparse
import hashlib
import io
import json
import os
import random
import re
import textwrap
import types


def check_equal(actual, expected, detail):
    # SDK interpreters optimize by default; assert would skip this check.
    if actual != expected:
        raise AssertionError((detail, expected, actual))


def function(source, name):
    lines = source.splitlines(True)
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith('def ' + name + '('))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        end += 1
    return textwrap.dedent(''.join(lines[start:end]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sdk', required=True)
    parser.add_argument('--legacy-renpy', required=True)
    parser.add_argument('--compiled-legacy-root')
    args = parser.parse_args()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sdk = os.path.abspath(args.sdk)
    sys.path.insert(0, os.path.join(sdk, 'lib', 'py2-windows-x86_64'))
    renpy = types.ModuleType(b'renpy')
    renpy.__path__ = [os.path.join(sdk, 'renpy')]
    text = types.ModuleType(b'renpy.text')
    text.__path__ = [os.path.join(sdk, 'renpy', 'text')]
    if args.compiled_legacy_root:
        text.__path__.insert(0, os.path.join(args.compiled_legacy_root,
            'lib', 'windows-i686', 'Lib', 'renpy', 'text'))
    renpy.text = text
    sys.modules['renpy'] = renpy
    sys.modules['renpy.text'] = text
    import renpy.text.textsupport as native

    legacy_path = os.path.join(args.legacy_renpy, 'text', 'textsupport.pyx')
    with io.open(legacy_path, encoding='utf-8') as stream:
        legacy_source = stream.read()
    algorithm = function(legacy_source, 'tokenize').replace('def tokenize(unicode s):', 'def tokenize(s):')
    # Only Cython scalar/local declaration syntax changes; branches stay exact.
    algorithm = re.sub(r'(?m)^(\s*)cdef \w+ (\w+) =', r'\1\2 =', algorithm)
    algorithm = re.sub(r'(?m)^\s*cdef \w+ \w+\s*$', '', algorithm)
    legacy = dict(TEXT=native.TEXT, TAG=native.TAG, PARAGRAPH=native.PARAGRAPH)
    exec(compile(algorithm, legacy_path, 'exec'), legacy)
    legacy_support = types.ModuleType(b'legacy_textsupport')
    for name in ('TEXT', 'TAG', 'PARAGRAPH', 'tokenize'):
        setattr(legacy_support, name, legacy[name])

    with io.open(os.path.join(root, 'vnflight.rpy'), encoding='utf-8') as stream:
        shim = stream.read()
    blocks = 0
    lines = shim.splitlines(True)
    for index, line in enumerate(lines):
        if not re.match(r'^(?:init .*python|python early):\s*$', line):
            continue
        end = index + 1
        while end < len(lines) and (not lines[end].strip() or lines[end].startswith((' ', '\t'))):
            end += 1
        compile(textwrap.dedent(''.join(lines[index + 1:end])), 'shim-block-%s' % index, 'exec')
        blocks += 1
    production = dict(renpy=renpy, basestring=basestring)
    for name in ('_vnf_stringify', '_vnf_text'):
        exec(compile(function(shim, name), name, 'exec'), production)
    exec(compile(function(shim, '_vnf_filter_text_tags'), 'production-filter', 'exec'), production)
    with io.open(os.path.join(sdk, 'renpy', 'text', 'extras.py'), encoding='utf-8') as stream:
        reference_source = stream.read()
    reference = dict(textsupport=native, TAG=native.TAG, PARAGRAPH=native.PARAGRAPH, str=unicode)
    exec(compile(function(reference_source, 'filter_text_tags'), 'sdk-filter', 'exec'), reference)

    def result(fn, value, kwargs):
        try:
            return ('value', fn(value, **kwargs))
        except Exception as exc:
            return ('error', type(exc).__name__, unicode(exc))

    examples = ['Use {{token} now', '{{', '{{{b}bold{/b}', 'Đinh {i}đêm{/i}',
                'a\nb', '{}', '{', '{open', '{/b}', 'x{{{{y', '{//b}']
    rng = random.Random(6912)
    for unused in range(160):
        examples.append(''.join(rng.choice(['abc', 'Đλ', '{{token}', '{{', '\n',
                                           '{b}', '{/b}', '{color=red}', '{/color}', ' '])
                                for index in range(rng.randrange(1, 15))))
    policies = [{'allow': set()}, {'allow': set(['b'])}, {'deny': set()},
                {'deny': set(['color'])}, {}, {'allow': set(), 'deny': set()}]
    comparisons = 0
    for value in examples:
        for policy in policies:
            expected = result(reference['filter_text_tags'], value, policy)
            for support in (native, legacy_support):
                renpy.text.textsupport = support
                actual = result(production['_vnf_filter_text_tags'], value, policy)
                check_equal(actual, expected, (value, policy))
                comparisons += 1
    byte_comparisons = 0
    # The shim's existing text boundary decodes UTF8 with replacement. Compare
    # those explicit bytes to the SDK filter on the independently decoded text.
    for value in (b'plain', u'\u0110inh {b}ok{/b}'.encode('utf-8'),
                  b'\xff {i}ok{/i}', b'Use {{token} {b}now{/b}'):
        for policy in policies:
            expected = result(reference['filter_text_tags'], value.decode('utf-8', 'replace'), policy)
            for support in (native, legacy_support):
                renpy.text.textsupport = support
                actual = result(production['_vnf_filter_text_tags'], value, policy)
                check_equal(actual, expected, ('byte boundary', repr(value), policy))
                byte_comparisons += 1
    # Prove a deliberately corrupted production result cannot pass under the
    # same optimized interpreter that executed every comparison above.
    original_filter = production['_vnf_filter_text_tags']
    production['_vnf_filter_text_tags'] = lambda *a, **kw: u'CORRUPTED'
    mutation_rejected = False
    try:
        check_equal(result(production['_vnf_filter_text_tags'], u'plain', {'allow': set()}),
                    result(reference['filter_text_tags'], u'plain', {'allow': set()}),
                    'deliberately corrupted production filter')
    except AssertionError:
        mutation_rejected = True
    finally:
        production['_vnf_filter_text_tags'] = original_filter
    if not mutation_rejected:
        raise RuntimeError('Comparison oracle accepted a corrupted production result')
    print(json.dumps(dict(passed=True, comparisons=comparisons,
                          byte_comparisons=byte_comparisons,
                          optimize=sys.flags.optimize, mutation_rejected=mutation_rejected,
                          native_tokenizer=getattr(native, '__file__', '<built-in SDK tokenizer>'),
                          interpreter=sys.executable,
                          compiled_shim_blocks=blocks,
                          legacy_source_sha256=hashlib.sha256(legacy_source.encode('utf-8')).hexdigest(),
                          scope='Python2 contract; no game or renderer launch')))


if __name__ == '__main__':
    main()
