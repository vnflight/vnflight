"""Capture the SDK excerpts used by inventory/permission regression tests.

Run against owned engine SDKs, never a game installation. The shipped tests
read this corpus so a standalone checkout exercises the same native code.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import textwrap

VERSIONS = ('6.99.4', '7.4.11', '7.5.2', '8.0.3', '8.2.3', '8.5.2')


def definition(source, name, indent=''):
    match = re.search(r'(?m)^' + indent + r'(?:class|def) ' + re.escape(name) + r'\(', source)
    if match is None:
        raise ValueError('Missing SDK definition: ' + name)
    lines = source[match.start():].splitlines(True)
    end = next((i for i in range(1, len(lines)) if lines[i].strip()
                and not lines[i].startswith(indent + ' ')
                and not lines[i].startswith(indent + '#')), len(lines))
    return textwrap.dedent(''.join(lines[:end]))


def class_source(source, name):
    """A class at any nesting depth, dedented to its own `class` line."""
    lines = source.splitlines()
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(('class ' + name + '(', 'class ' + name + ':')):
            indent = len(line) - len(stripped)
            selected = [stripped]
            for following in lines[index + 1:]:
                if following.strip() and len(following) - len(following.lstrip()) <= indent:
                    break
                selected.append(following[indent:])
            return '\n'.join(selected)
    raise ValueError('Missing SDK class: ' + name)


def method(source, cls, name, indent=''):
    return definition(definition(source, cls, indent), name, '    ')


def capture(root):
    corpus = {}
    for version in VERSIONS:
        sdk = root / ('renpy-' + version + '-sdk') / 'renpy'
        rows, hashes = {}, {}

        def read(path):
            content = (sdk / path).read_bytes()
            hashes[path] = hashlib.sha256(content).hexdigest()
            return content.decode('utf-8')

        def remember(path, names):
            source = read(path)
            for name in names:
                rows[path + ':' + name] = definition(source, name)

        remember('loadsave.py', ('safe_rename', 'SaveRecord', 'list_slots', 'slot_json',
                                 'rename_save', 'cycle_saves'))
        source = read('savelocation.py')
        for cls in ('FileLocation', 'MultiLocation'):
            rows['savelocation.py:' + cls + '.save'] = method(source, cls, 'save')
        # The quick-save rotation: per-location renames and the newest copy;
        # add: a location a game adds itself (left out of an isolated launch).
        for cls, names in (('FileLocation', ('rename', '__init__')),
                           ('MultiLocation', ('rename', 'newest', 'list', 'active_locations', 'add'))):
            for name in names:
                rows['savelocation.py:' + cls + '.' + name] = method(source, cls, name)
        tree = ast.parse(source)
        support = ('SyncfsLock', 'pause_syncfs', 'resume_syncfs', 'syncfs')
        rows['savelocation.py:sync_support'] = '\n'.join(
            ast.get_source_segment(source, node) for node in tree.body
            if getattr(node, 'name', None) in support)
        for path, classes in (('common/00action_menu.rpy', ('ShowMenu',)),
                              ('common/00action_file.rpy', ('FileSave', 'FileLoad'))):
            source = read(path)
            for cls in classes:
                rows[path + ':' + cls + '.get_sensitive'] = method(source, cls, 'get_sensitive', '    ')
        source = read('display/focus.py')
        rows['display/focus.py:before_interact'] = definition(source, 'before_interact')
        rows['display/focus.py:has_old_max_default'] = bool(
            re.search(r'(?m)^old_max_default\s*=', source))
        source = read('display/behavior.py')
        for cls, name in (('Button', 'event'), ('ImageButton', 'get_child')):
            rows['display/behavior.py:' + cls + '.' + name] = method(source, cls, name)
        source = read('display/layout.py')
        rows['display/layout.py:Window.get_child'] = method(source, 'Window', 'get_child')
        rows['display/layout.py:MultiBox.event'] = method(source, 'MultiBox', 'event')
        start = source.index('        child = self.get_child()', source.index('class Window('))
        end = source.index('        # Render the child.', start)
        rows['display/layout.py:Window.select_child'] = textwrap.dedent(source[start:end])
        path = 'rollback.py' if (sdk / 'rollback.py').is_file() else 'python.py'
        rows[path + ':unfreeze'] = definition(read(path), 'unfreeze', '    ')
        if version in ('8.2.3', '8.5.2'):
            remember('savetoken.py', ('check_load',))
        # The rollback action's class chain, for constructing the shim's rewind.
        for path, name in (('object.py', 'Object'), ('ui.py', 'Action'),
                           ('common/00library.rpy', 'DictEquality'),
                           ('common/00action_other.rpy', 'Rollback')):
            rows[path + ':' + name] = class_source(read(path), name)
        rows.update(timed_excerpts(sdk, read))
        corpus[version] = dict(license=LICENSE, source_sha256=hashes, excerpts=rows)
    # 6.99.12.4 adds the timer, modal and startup excerpts only: the SDK6
    # build whose engine game-bundled copies use.
    for version in TIMED_ONLY_VERSIONS:
        sdk = root / ('renpy-' + version + '-sdk') / 'renpy'
        hashes = {}

        def read(path):
            content = (sdk / path).read_bytes()
            hashes[path] = hashlib.sha256(content).hexdigest()
            return content.decode('utf-8')

        rows = timed_excerpts(sdk, read)
        corpus[version] = dict(license=LICENSE, source_sha256=hashes, excerpts=rows)
    return corpus


LICENSE = 'Ren\'Py, MIT license; https://www.renpy.org/doc/html/license.html'
TIMED_ONLY_VERSIONS = ('6.99.12.4',)
DISPLAY_ACTIONS = (('common/00action_other.rpy', 'common/00action_control.rpy', 'common/00action_audio.rpy'),
                   ('Notify', 'ToggleScreen', 'With', 'SetMute'))


def timed_excerpts(sdk, read):
    """Timer, modal-routing, menu, rollback and startup excerpts, cut exactly
    as the tests used to cut them from an installed SDK. An excerpt a version
    does not have is left out; a test asking for it fails on the lookup."""
    rows = {}

    def between(source, start, end, at=0):
        begin = source.index(start, at)
        return source[begin:source.index(end, begin + 1)]

    source = read('display/behavior.py')
    rows['display/behavior.py:timer_classes'] = source[
        source.index('class TimerState('):source.index('class MouseArea(')]
    if 'def run(action,' in source:
        rows['display/behavior.py:run'] = between(source, 'def run(action,', '\ndef ')
    source = read('display/layout.py')
    rows['display/layout.py:Container.event'] = textwrap.dedent(
        between(source, '    def event(', '\n    def ', source.index('class Container(')))
    if 'def default_modal_function(' in source:
        rows['display/layout.py:modal_functions'] = between(source, 'def default_modal_function(', '\nclass ')
    source = read('display/screen.py')
    rows['display/screen.py:ScreenDisplayable.event'] = textwrap.dedent(
        between(source, '    def event(', '\n    def ', source.index('class ScreenDisplayable(')))
    source = read('display/transition.py')
    rows['display/transition.py:Transition,Dissolve'] = '\n\n'.join(
        ast.get_source_segment(source, node) for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name in ('Transition', 'Dissolve'))
    source = read('sl2/sldisplayables.py')
    source = source[source.index('class ShowIf('):]
    boundary = re.search(r'\n(?=\S)', source)
    rows['sl2/sldisplayables.py:ShowIf'] = source[:boundary.start()] if boundary else source
    source = read('ast.py')
    menu = source[source.index('class Menu('):]
    rows['ast.py:Menu.execute'] = textwrap.dedent(between(menu, '    def execute(self):', '\n    def '))
    if (sdk / 'exports.py').is_file():
        rows['exports.py:rollback'] = between(read('exports.py'), 'def rollback(', '\ndef ')
    source = read('common/00gltest.rpy')
    rows['common/00gltest.rpy:__gl_test'] = textwrap.dedent(
        between(source, '    def __gl_test():', '\n    def _gl_performance_test():'))
    source = read('common/00action_other.rpy')
    start = source.index('    def If(')
    end = source.index('\n    @', start) if '\n    @' in source[start:] else len(source)
    rows['common/00action_other.rpy:If'] = textwrap.dedent(
        source[start:min(end, source.index('\n    class ', start))])
    paths, names = DISPLAY_ACTIONS
    for path in paths:
        source = read(path)
        found = {}
        for name in names:
            match = re.search(r'\n    class ' + name + r'\(.*?(?=\n    \S)', source, re.S)
            if match:
                found[name] = textwrap.dedent(match.group(0))
        rows[path + ':display_actions'] = found
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk-parent', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] /
                        'tests/fixtures/engine_inventory_permissions.json')
    args = parser.parse_args()
    data = capture(args.sdk_parent)
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('Captured', sum(len(value['excerpts']) for value in data.values()), 'SDK excerpts in', args.output)


if __name__ == '__main__':
    main()
