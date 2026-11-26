"""Persistent isolation recognizes native sets in Ren'Py's rebound store."""
import functools
import json
from pathlib import Path
import re
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


SDK = json.loads((Path(__file__).parent / 'fixtures/engine_persistent_sets.json').read_text(encoding='utf-8'))


def legacy_set_base():
    """CPython2's dict-backed sets.Set, with explicit Python3 syntax adapters.

    The original licensed definition is shipped, so no local interpreter or
    engine is required. This is not a native Python2 execution claim.
    """
    source = SDK['legacy_base']['source']
    source = re.sub(r'raise TypeError, \(([^)]*)\)', r'raise TypeError(\1)', source)
    source = re.sub(r'raise TypeError, ("[^"\n]*")', r'raise TypeError(\1)', source)
    source = source.replace('from itertools import ifilter, ifilterfalse',
                            'from itertools import filterfalse as ifilterfalse\nifilter = filter')
    source = source.replace('return self._data.iterkeys()', 'return iter(self._data)')
    source = source.replace('elements = self._data.keys()', 'elements = list(self._data.keys())')
    namespace = {'xrange': range}
    exec(compile(source, SDK['legacy_base']['url'], 'exec'), namespace)
    return namespace['Set']


def sdk_store_set(version):
    # Only rollback logging is outside this isolated type boundary.
    namespace = {'renpy': NS(game=NS(log=None)), 'mutator': lambda method: method,
                 '_method_wrapper': functools.wraps, 'functools': functools}
    if version.startswith('6.'):
        namespace['sets'] = NS(Set=legacy_set_base())
    exec(compile(SDK[version]['source'], SDK[version]['path'], 'exec'), namespace)
    return namespace['RevertableSet']


class StoreSet(set):
    """Portable equivalent of the store's rebound set constructor."""


class Persistent:
    def __getattr__(self, name):
        # Ren'Py persistent fields default to None when absent.
        return None


def check_isolation(store_set, saved_values, init_phase, inject_leak=False):
    source = Persistent()
    source._preferences = NS(volume=0)
    fields = ('_achievements', '_seen_translates', '_voice_mute')
    constructors = {name: store_set if name == '_voice_mute' else set for name in fields}
    original_sets = {name: constructors[name](['player-' + name]) for name in fields}
    source.__dict__.update(original_sets)
    source._achievement_progress = {'player-achievement': 10}
    source.game_progress = {'player-ending'}
    source._unrelated_scalar = 'player-secret'
    destination = Persistent()
    destination._preferences = NS(volume=1)
    destination_sets = {name: constructors[name](['agent-' + name]) for name in fields} if saved_values else {}
    destination.__dict__.update(destination_sets)
    module = NS(backup={'game_progress': source.game_progress}, persistent_mtime=123,
                init=lambda: destination, update=lambda: None)
    engine = NS(persistent=module, game=NS(persistent=source, preferences=source._preferences,
                context=lambda: NS(init_phase=init_phase)))
    ns = load_shim_functions('_vnf_reload_persistent', '_vnf_persistent_default_nodes',
                            '_vnf_reapply_early_persistent_defaults',
                            namespace={'renpy': engine, 'set': store_set})
    ns['_vnf_reload_persistent']()
    if inject_leak:
        source._voice_mute = original_sets['_voice_mute']
    assert engine.game.persistent is source
    assert engine.game.preferences is source._preferences
    assert source._preferences.volume == 1
    for name in fields:
        value = getattr(source, name)
        assert type(value) is constructors[name]
        # Legacy sets.Set deliberately compares unequal to native set even
        # with identical members; check membership and exact type separately.
        assert not value.intersection(original_sets[name]), 'source content leaked'
        assert set(value) == (set(destination_sets[name]) if saved_values else set())
        assert set(original_sets[name]) == {'player-' + name}
        if saved_values:
            assert value is destination_sets[name]
    assert source._achievement_progress == {}
    assert source.game_progress is None and source._unrelated_scalar is None
    assert module.backup == {} and module.persistent_mtime == 0
    # Equivalent to the native achievement backend's has(name) operation.
    assert ('player-_achievements' in source._achievements) is False


@pytest.mark.parametrize('store_set', [set, StoreSet])
@pytest.mark.parametrize('saved_values', [False, True])
@pytest.mark.parametrize('init_phase', [False, True])
def test_native_sets_keep_empty_engine_shape_without_copying_player_progress(store_set, saved_values, init_phase):
    check_isolation(store_set, saved_values, init_phase)


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
@pytest.mark.parametrize('saved_values', [False, True])
@pytest.mark.parametrize('init_phase', [False, True])
def test_isolation_with_bundled_sdk_store_set_class(version, saved_values, init_phase):
    store_set = sdk_store_set(version)
    assert issubclass(store_set, set) is (not version.startswith('6.'))
    assert not isinstance(set(), store_set)
    check_isolation(store_set, saved_values, init_phase)


@pytest.mark.parametrize('saved_values', [False, True])
def test_legacy_set_contract_rejects_source_content_leak(saved_values):
    with pytest.raises(AssertionError, match='source content leaked'):
        check_isolation(sdk_store_set('6.99.12'), saved_values, init_phase=False,
                        inject_leak=True)
