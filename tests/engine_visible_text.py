"""Pinned SDK text parser services; usable by Python 2 contract probes too."""
from __future__ import unicode_literals
import io
import json
import os
import re
import textwrap


class Box(object):
    def __init__(self, **values):
        self.__dict__.update(values)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with io.open(os.path.join(ROOT, 'tests', 'fixtures', 'engine_visible_text.json'), encoding='utf-8') as stream:
    SDK = json.load(stream)
with io.open(os.path.join(ROOT, 'tests', 'fixtures', 'engine_custom_text.json'), encoding='utf-8') as stream:
    CUSTOM = json.load(stream)


def function(source, name):
    lines = source.splitlines(True)
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith('def ' + name + '('))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > indent):
        end += 1
    return textwrap.dedent(''.join(lines[start:end]))


def engine(version):
    # Mechanical Cython-to-Python adaptation: erase C declarations only.
    source = SDK['tokenizer']['source'].replace('def tokenize(unicode s):', 'def tokenize(s):')
    source = re.sub(r'(?m)^(\s*)cdef \w+ (\w+)(.*)$',
        lambda match: match.group(1) + match.group(2) + match.group(3) if '=' in match.group(3) else '', source)
    scope = dict(TEXT=1, TAG=2, PARAGRAPH=3)
    exec(compile(source, SDK['tokenizer']['path'], 'exec'), scope)
    support = Box(tokenize=scope['tokenize'], TEXT=1, TAG=2, PARAGRAPH=3, DISPLAYABLE=4)
    renpy = Box(text=Box(textsupport=support, extras=Box()),
        config=Box(skipping=None, custom_text_tags={}, self_closing_custom_text_tags={}, replace_text=None),
        game=Box(preferences=Box(self_voicing=False)))
    facts = SDK['engines'][version]
    try:
        string_type = unicode
    except NameError:
        string_type = str
    scope = dict(re=re, renpy=renpy, less_pauses=False, basestring=string_type,
        unicode=string_type, str=string_type, textsupport=support, TEXT=1, TAG=2, PARAGRAPH=3)
    custom_scope = dict(scope, DISPLAYABLE=4)
    if version.startswith('6.'):
        custom_scope['str'] = bytes
    exec(compile(CUSTOM[version]['method'], CUSTOM[version]['path'], 'exec'), custom_scope)
    transform = custom_scope['apply_custom_tags']
    if CUSTOM[version]['static']:
        transform = staticmethod(transform)
    renpy.text.text = Box(Text=type(str('Text'), (object,), dict(apply_custom_tags=transform)))
    # SDK6 spells iterator advancement i.next(); its algorithm is unchanged.
    exec(compile(facts['tag_re'] + '\n' + facts['dialogue'].replace('i.next()', 'next(i)'),
                 facts['path'], 'exec'), scope)
    renpy.character = Box(DialogueTextTags=scope['DialogueTextTags'])
    if 'filter' in facts:
        exec(compile(facts['filter'], facts['filter_path'], 'exec'), scope)
        renpy.text.extras.filter_text_tags = scope['filter_text_tags']
    else:
        with io.open(os.path.join(ROOT, 'vnflight.rpy'), encoding='utf-8') as stream:
            shim = stream.read()
        scope['_vnf_text'] = string_type
        exec(compile(function(shim, '_vnf_filter_text_tags'), 'sdk6-filter-backport', 'exec'), scope)
        renpy.text.extras.filter_text_tags = scope['_vnf_filter_text_tags']
    return renpy
