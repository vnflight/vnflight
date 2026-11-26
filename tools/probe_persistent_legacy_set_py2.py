# -*- coding: utf-8 -*-
"""Actual SDK6 RevertableSet isolation contract; no engine/game launch or saves."""
from __future__ import print_function, unicode_literals
import argparse
import hashlib
import io
import json
import os
import sets
import sys
import textwrap


class Box(object):
    def __init__(self, **values):
        self.__dict__.update(values)


class Persistent(Box):
    def __getattr__(self, name):
        return None


def require(condition, detail):
    # SDK Python defaults to optimization=2: never use removable assertions.
    if not condition:
        raise AssertionError(detail)


def extract(source, prefix):
    lines = source.splitlines(True)
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith(prefix))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > indent):
        end += 1
    return textwrap.dedent(''.join(lines[start:end]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--legacy-sdk', required=True)
    parser.add_argument('--inject-source-leak', action='store_true')
    args = parser.parse_args()
    sdk_path = os.path.join(args.legacy_sdk, 'renpy', 'python.py')
    with io.open(sdk_path, encoding='utf-8') as stream:
        sdk_source = stream.read()
    with open(sdk_path, 'rb') as stream:
        sdk_hash = hashlib.sha256(stream.read()).hexdigest()
    scope = dict(sets=sets, renpy=Box(game=Box(log=None)), mutator=lambda method: method)
    # Exact SDK class and actual Python2 sets.Set; only rollback logging is a boundary.
    exec(compile(extract(sdk_source, 'class RevertableSet('), sdk_path, 'exec'), scope)
    legacy_set = scope['RevertableSet']
    require(issubclass(legacy_set, sets.Set) and not issubclass(legacy_set, set),
            'SDK6 class must exercise its actual non-native-set ancestry')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with io.open(os.path.join(root, 'vnflight.rpy'), encoding='utf-8') as stream:
        shim = stream.read()
    count = 0
    for init_phase in (False, True):
        for saved in (False, True):
            source = Persistent(_preferences=Box(volume=0))
            originals = dict(_achievements=set(['player-achievement']),
                             _voice_mute=legacy_set(['player-voice']))
            source.__dict__.update(originals)
            source._progress = {'player-secret': 1}
            source.game_progress = 'player-ending'
            destination = Persistent(_preferences=Box(volume=1))
            expected = dict(_achievements=set(['destination-achievement']),
                            _voice_mute=legacy_set(['destination-voice'])) if saved else {}
            destination.__dict__.update(expected)
            module = Box(backup={'source': 'private'}, persistent_mtime=5,
                         init=lambda: destination, update=lambda: None)
            engine = Box(persistent=module, game=Box(persistent=source,
                         preferences=source._preferences, context=lambda: Box(init_phase=init_phase)))
            namespace = dict(renpy=engine, set=legacy_set,
                             _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_SET_TYPE=set)
            for name in ('_vnf_reload_persistent', '_vnf_persistent_default_nodes',
                         '_vnf_reapply_early_persistent_defaults'):
                exec(compile(extract(shim, 'def ' + name + '('), name, 'exec'), namespace)
            namespace['_vnf_reload_persistent']()
            if args.inject_source_leak:
                source._voice_mute = originals['_voice_mute']
            for name, original in originals.items():
                actual = getattr(source, name)
                require(type(actual) is type(original), ('wrong container type', name, type(actual)))
                require(not set(actual).intersection(original), ('source content leaked', name))
                require(set(original) == set(['player-achievement' if name == '_achievements' else 'player-voice']),
                        ('source mutated', name))
                if saved:
                    require(actual is expected[name], ('destination identity replaced', name))
                    require(bool(actual), ('destination contents erased', name))
                else:
                    require(not actual and actual is not original, ('fresh container is not isolated', name))
            require(source._progress == {} and source.game_progress is None, 'other source data leaked')
            require(engine.game.persistent is source and source._preferences is engine.game.preferences,
                    'stable engine aliases replaced')
            require(source._preferences.volume == 1, 'source preferences leaked')
            require(module.backup == {} and module.persistent_mtime == 0, 'source cache retained')
            count += 1
    print(json.dumps(dict(passed=True, cases=count, optimize=sys.flags.optimize,
                         sdk_source=sdk_path, sdk_sha256=sdk_hash,
                         scope='Exact SDK6 class plus actual owned reload, no native/game/save access')))


if __name__ == '__main__':
    main()
