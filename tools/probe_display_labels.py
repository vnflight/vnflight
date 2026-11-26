"""Run final-display comparisons against an SDK's actual tag tokenizer."""
from __future__ import print_function, unicode_literals
import io
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(globals().get('__file__', sys.argv[0]))))
from probe_rendered_text_py2 import function, check
try:
    basestring
except NameError:
    basestring = str
sys.path.insert(0, sys.argv[1])
import renpy
import renpy.text
legacy_modules = ('Lib' if os.name == 'nt' else os.path.join('lib', 'python2.7'))
legacy_text = os.path.join(os.path.dirname(sys.executable), legacy_modules, 'renpy', 'text')
if os.path.isdir(legacy_text):
    renpy.text.__path__.append(legacy_text)
import renpy.text.extras

with io.open(sys.argv[2], encoding='utf-8') as stream:
    source = stream.read()
ns = dict(renpy=renpy, basestring=basestring, _vnf_is_mapping=lambda v: isinstance(v, dict),
          _vnf_is_sequence=lambda v: isinstance(v, (list, tuple)), _vnf_log=lambda msg: None,
          _vnf_stringify=lambda value: value)
ns['_vnf_text'] = lambda value: value
if not hasattr(renpy.text.extras, 'filter_text_tags'):
    ns['_vnf_text'] = unicode
    exec(compile(function(source, '_vnf_filter_text_tags'), 'legacy_filter', 'exec'), ns)
    renpy.text.extras.filter_text_tags = ns['_vnf_filter_text_tags']
for name in ('_vnf_plain_text', '_vnf_normalize_focus_label',
             '_vnf_disabled_choice_is_rendered', '_vnf_nvl_speaker_key',
             '_vnf_character_display_name_state', '_vnf_character_display_name', '_vnf_nvl_row_display_name', '_vnf_nvl_entry_event'):
    exec(compile(function(source, name), name, 'exec'), ns)
plain, normalize = ns['_vnf_plain_text'], ns['_vnf_normalize_focus_label']
for raw, display in [('Pick {{A}', 'Pick {A}'), ('Pick {{B}', 'Pick {B}'),
                     ('Press {{ to open', 'Press { to open'), ('{i}Pick {{A}{/i}', 'Pick {A}')]:
    converted = plain(raw, allow=set())
    check(converted == display, 'Unexpected native display: ' + repr(converted))
    check(normalize(converted) == display, 'Display text was interpreted twice')
    check(normalize(normalize(converted)) == display, 'Display comparison must be idempotent')
for raw, display in [('Tired.{p}So tired.', 'Tired.\nSo tired.'),
                     ('First{p=0.5}Second{vspace=20}Third', 'First\nSecond\nThird'),
                     ('Literal {{p} then{p}next', 'Literal {p} then\nnext')]:
    check(plain(raw, allow=set()) == display, 'Visible paragraph was glued or interpreted twice')
rows = [dict(label=plain('Pick {{A}', allow=set()), index=1)]
other = plain('Pick {{B}', allow=set())
check(not ns['_vnf_disabled_choice_is_rendered'](rows[0], [dict(label=other)]), 'Wrong disabled match')
ns['_vnf_character_raw_name_state'] = lambda value: (getattr(value, 'name', value), True)
class OwnedCharacter(object):
    pass

for raw, name in [('Guard {{1}', 'Guard {1}'), ('Guard {{2}', 'Guard {2}'),
                  ('Ann {{', 'Ann {'), ('{color=#0ff}[ARIA>]{/color}', '[ARIA>]')]:
    check(ns['_vnf_character_display_name_state'](raw) == (name, True),
          'NVL raw speaker intake did not produce display text')
    check(ns['_vnf_nvl_row_display_name'](raw) == name, 'NVL row intake changed a rendered speaker')
    speaker = OwnedCharacter()
    speaker.name = raw
    check(ns['_vnf_nvl_row_display_name'](speaker) == name, 'NVL Character row lost its name')
check(ns['_vnf_nvl_row_display_name'](42) is None, 'Unknown speaker must not publish its repr')
def must_not_evaluate(value):
    raise AssertionError('Row speaker reached expression evaluation')
ns['_vnf_character_display_name_state'] = must_not_evaluate
for name in ('[Eileen]', 'store.secret', '__import__("os")'):
    event = ns['_vnf_nvl_entry_event']((name, 'One line'))
    check(event == dict(type='dialogue', character=name, text='One line', mode='nvl'),
          'NVL row speaker was evaluated instead of displayed')
for name in ('Guard {1}', 'Guard {2}', 'Ann {', '{???}'):
    check(ns['_vnf_nvl_speaker_key'](name) == name, 'NVL display name was interpreted as markup')
print('Native tokenizer and display-label comparisons passed')
