# -*- coding: utf-8 -*-
"""SDK Python2 contract probe, without launching a game or graphics engine."""
from __future__ import print_function, unicode_literals
import ast
import io
import json
import os
import re
import sys
import textwrap


class Box(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def check(condition, detail):
    # SDK interpreters may default to -OO, which removes assert statements.
    if not condition:
        raise AssertionError(detail)


def function(source, name):
    lines = source.splitlines(True)
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith('def ' + name + '('))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > indent):
        end += 1
    return textwrap.dedent(''.join(lines[start:end]))


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if '--inject-native-mismatch' in sys.argv:
        # Execute the prepared native oracle in this optimized interpreter,
        # without importing the engine or launching graphics. Its first real
        # comparison must reject a deliberately incorrect walker result.
        with io.open(os.path.join(root, 'tools', 'probe_rendered_text_native.py'), encoding='utf-8') as stream:
            native_module = ast.parse('from __future__ import print_function\n' + stream.read())
        assignment = next(node for node in native_module.body if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == 'SCRIPT'
                                  for target in node.targets))
        script = ast.literal_eval(assignment.value)
        def wrong_walk(widget, data):
            data['texts'] = ['deliberately incorrect scrape']
        namespace = dict(_fidelity_result={}, _vnf_walk_screen=wrong_walk,
                         renpy=Box(get_widget=lambda *args: Box(text=['native rendered text'])))
        for name in ('_fidelity_require', '_fidelity_check'):
            exec(compile(function(script, name), name, 'exec'), namespace)
        namespace['_fidelity_check']()
        raise RuntimeError('Native oracle unexpectedly accepted the deliberate mismatch')
    with io.open(os.path.join(root, 'vnflight.rpy'), encoding='utf-8') as stream:
        shim = stream.read()
    with io.open(os.path.join(root, 'tests', 'fixtures', 'engine_rendered_text.json'), encoding='utf-8') as stream:
        sdk = json.load(stream)
    results = []
    for version in ('6.99.12', '7.5.2'):
        renpy = Box(store=Box(name='wrong', gold=12), config=Box(new_substitutions=True),
            translation=Box(translate_string=lambda value: value),
            display=Box(predict=Box(predicting=False), render=Box(redraw=lambda *args: None)),
            game=Box(preferences=Box(language=None)),
            text=Box(extras=Box(filter_text_tags=lambda value, **kwargs: value)))
        module = ast.parse(sdk[version]['substitutions'])
        module.body = [node for node in module.body if not isinstance(node, ast.ImportFrom)
            and not (isinstance(node, ast.Import) and any(alias.name == 'renpy' for alias in node.names))]
        scope = dict(renpy=renpy, basestring=basestring, unicode=unicode)
        if version.startswith('7.'):
            scope['str'] = unicode
        exec(compile(module, 'sdk-substitutions', 'exec'), scope)
        renpy.substitutions = Box(substitute=scope['substitute'])
        exec(compile(sdk[version]['set_text'], 'sdk-Text.set_text', 'exec'), scope)
        Text = type(b'Text', (object,), {b'set_text': scope['set_text']})
        text = Text()
        text.locked, text.text, text.dirty = False, None, True
        text.set_text('Literal [[name]; [gold] gold.', substitute=True)
        check(text.text == ['Literal [name]; 12 gold.'], text.text)
        production = dict(renpy=renpy, vnf_player=Box(debug=False),
            _vnf_text=unicode, _vnf_displayable_children=lambda value: [])
        for name in ('_vnf_substitute', '_vnf_walk_screen'):
            exec(compile(function(shim, name), name, 'exec'), production)
        data = dict(texts=[], choices=[], value_map={}, buttons=[])
        production['_vnf_walk_screen'](text, data)
        if '--inject-mismatch' in sys.argv:
            data['texts'] = ['deliberately incorrect scrape']
        check(data['texts'] == text.text, data)
        results.append(version)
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
    print(json.dumps(dict(passed=True, sdk_contracts=results, compiled_shim_blocks=blocks,
                         optimize=sys.flags.optimize,
                         scope='Actual Python2 method/substitution contracts; no graphics or native launch')))


if __name__ == '__main__':
    main()
