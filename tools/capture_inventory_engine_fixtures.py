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
        # The quick-save rotation: per-location renames and the newest copy.
        for cls, names in (('FileLocation', ('rename',)),
                           ('MultiLocation', ('rename', 'newest', 'list', 'active_locations'))):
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
        corpus[version] = dict(license='Ren\'Py, MIT license; https://www.renpy.org/doc/html/license.html',
                               source_sha256=hashes, excerpts=rows)
    return corpus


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
