"""Observation preserves availability, aliases and native callable identity."""
import ast
import pickle
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


@pytest.mark.parametrize('available', ['absent', 'unknown', 'complete'])
@pytest.mark.parametrize('enabled', [False, True])
def test_restore_captions_do_not_invent_complete_or_disabled_text(available, enabled):
    rows, remembered = [], {}
    ns = load_shim_functions('_vnf_publish_restore_capture', namespace=dict(
        vnf_player=NS(scrape_screens=enabled),
        _vnf_client=NS(_queue_post=lambda path, row, **kw: rows.append(row) or object())))
    ns['_vnf_layer_caption_snapshot'] = lambda: [('owned-tag', 'Visible caption')]
    ns['_vnf_layer_caption_state'] = lambda: remembered
    game_state = dict(interactions=[])
    if available != 'absent':
        game_state['snapshot_texts'] = ['Full body'] if available == 'complete' else None
    snapshot = dict(screen_content=dict(texts=['Delta body'] if enabled else []), game_state=game_state)
    ns['_vnf_publish_restore_capture'](dict(restore_id='owned'), snapshot, dict(pending_request=None))
    result = rows[0]
    assert result['screen_content']['texts'] == (['Delta body', 'Visible caption'] if enabled else [])
    assert remembered == ({'owned-tag': 'Visible caption'} if enabled else {})
    if available == 'absent':
        assert 'snapshot_texts' not in result['game_state']
    else:
        assert result['game_state']['snapshot_texts'] == (
            ['Full body'] + (['Visible caption'] if enabled else []) if available == 'complete' else None)
    assert snapshot['game_state'] == game_state


class OwnedNVL:
    def do_add(self, who, what, multiple=None): return who, what, multiple
    def do_done(self, who, what, multiple=None): return who, what, multiple


def test_nvl_bound_methods_pickle_with_and_without_observer(monkeypatch):
    originals = {name: getattr(OwnedNVL, name) for name in ('do_add', 'do_done')}
    ns = load_shim_functions('_vnf_install_nvl_add_tracker', '_vnf_install_nvl_done_tracker',
        namespace=dict(renpy=NS(store=NS(NVLCharacter=OwnedNVL)),
            _vnf_sys_mod=NS(_vnf_nvl_added_since_watch=[0], _vnf_nvl_entries_since_watch=[]),
            vnf_player=NS(enabled=False)))
    try:
        ns['_vnf_install_nvl_add_tracker']()
        ns['_vnf_install_nvl_done_tracker']()
        for name, original in originals.items():
            payload = pickle.dumps(getattr(OwnedNVL(), name), protocol=2)
            assert pickle.loads(payload).__func__ is getattr(OwnedNVL, name)
            assert getattr(OwnedNVL, name).__name__ == original.__name__
            setattr(OwnedNVL, name, original)
            assert pickle.loads(payload)('Speaker', 'Text') == ('Speaker', 'Text', None)
    finally:
        for name, original in originals.items():
            setattr(OwnedNVL, name, original)


@pytest.mark.parametrize('alias', [False, True])
def test_display_say_installs_once_per_owner_even_after_reload(alias):
    from test_auto_advance_ownership import harness
    ns, _, _, _ = harness()
    engine = ns['renpy']
    calls = []
    def native(*args, **kwargs):
        calls.append(ns['_vnf_runtime'].say_serial)
    engine.exports = engine if alias else NS(display_say=native)
    engine.character, engine.display_say = NS(display_say=native), native
    ns['_vnf_sys_mod'] = NS(_vnf_patch_originals={})
    ns['_vnf_runtime'].say_serial = 0
    loop = next(node for node in parse_shim_python().body if isinstance(node, ast.For)
        and isinstance(node.target, ast.Tuple)
        and any(isinstance(part, ast.Name) and part.id == '_vnf_say_owner' for part in node.target.elts))
    for _ in range(2):
        ns['_vnf_say_owners_seen'] = set()
        exec(compile(ast.Module(body=[loop], type_ignores=[]), '<actual patch loop>', 'exec'), ns)
        previous = ns['_vnf_runtime'].say_serial
        engine.display_say(None, 'Owned line')
        assert calls[-1] == previous + 1
        assert ns['_vnf_runtime'].say_owner is None
