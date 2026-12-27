"""Short new paths, stable existing saves, and read-only launch preparation."""
from vnflight import lifecycle_handlers
import hashlib
import os
from pathlib import Path

import pytest

from vnflight import launch_isolation, session_runtime
from vnflight.credentials import CredentialError


def legacy_path(root, game, slot):
    return root / 'isolated' / hashlib.sha256(game.encode('utf-8')).hexdigest() / slot


@pytest.mark.parametrize('slot', ['agent', 's' * 128])
def test_fresh_layout_is_bounded_and_retains_the_logical_slot(tmp_path, monkeypatch, slot):
    install = tmp_path / 'owned'
    (install / 'game').mkdir(parents=True)
    executable = install / 'owned.exe'
    executable.touch()
    base = tmp_path / 'private'
    prepared = dict(game={'id': 'owned'}, canonical='owned', root=install,
                    install_root=install, command='"' + str(executable) + '"')
    monkeypatch.setattr(launch_isolation, 'verify_plan_shim', lambda *args: None)
    # On Windows the engine's persistent file in the slot folder must fit in
    # 259 characters: a long temporary base with the longest slot name may
    # not, and launch planning then refuses before creating anything.
    save_root = launch_isolation.private_storage_container(base, 'owned', slot) / 'primary' / 'vnflight' / slot
    if launch_isolation._WINDOWS_PATHS and len(str(save_root / 'persistent.0000000000.tmp')) >= 260:
        with pytest.raises(CredentialError, match='too long for Windows'):
            session_runtime.prepare_launch_options(prepared, 'http://127.0.0.1:9', save_slot=slot,
                                                   isolation_root=base)
        assert not base.exists()
        return
    environment, _, _ = session_runtime.prepare_launch_options(prepared,
        'http://127.0.0.1:9', save_slot=slot, isolation_root=base)
    plan = prepared['launch_plan']
    container = Path(plan['storage_container'])
    assert len(str(container.relative_to(base))) <= 43
    assert container == launch_isolation.private_storage_container(base, 'owned', slot)
    assert Path(plan['save_root']) == container / 'primary' / 'vnflight' / slot
    assert environment['VNFLIGHT_SAVE_SLOT'] == slot
    assert not base.exists()
    if len(slot) == 128:
        old = legacy_path(base, 'owned', slot) / 'primary' / 'vnflight' / slot
        assert len(str(old)) - len(plan['save_root']) > 150


@pytest.mark.parametrize('stage', ['empty', 'saved', 'partial'])
def test_existing_layout_keeps_its_saves_without_copy_or_move(tmp_path, stage):
    old = legacy_path(tmp_path, 'owned', 'agent')
    old.mkdir(parents=True)
    if stage != 'empty':
        file = old / ('persistent' if stage == 'saved' else '.partial')
        file.write_bytes(b'owned existing state')
    before = {str(path.relative_to(tmp_path)): path.read_bytes()
              for path in tmp_path.rglob('*') if path.is_file()}
    assert launch_isolation.private_storage_container(tmp_path, 'owned', 'agent') == old
    after = {str(path.relative_to(tmp_path)): path.read_bytes()
             for path in tmp_path.rglob('*') if path.is_file()}
    assert before == after


def test_existing_compact_layout_is_reused_and_pair_identity_is_unambiguous(tmp_path):
    path = launch_isolation.private_storage_container(tmp_path, 'a', 'bc')
    path.mkdir(parents=True)
    assert launch_isolation.private_storage_container(tmp_path, 'a', 'bc') == path
    assert path != launch_isolation.private_storage_container(tmp_path, 'ab', 'c')
    assert path != launch_isolation.private_storage_container(tmp_path, 'b', 'bc')
    assert path == launch_isolation.private_storage_container(tmp_path, 'a', 'BC')


def test_conflicting_layouts_refuse_without_touching_either(tmp_path):
    compact = launch_isolation.private_storage_container(tmp_path, 'owned', 'agent')
    old = legacy_path(tmp_path, 'owned', 'agent')
    compact.mkdir(parents=True)
    old.mkdir(parents=True)
    for path in (compact, old):
        (path / 'persistent').write_bytes(str(path).encode())
    with pytest.raises(CredentialError, match='Both legacy and compact'):
        launch_isolation.private_storage_container(tmp_path, 'owned', 'agent')
    assert all((path / 'persistent').read_bytes() == str(path).encode() for path in (compact, old))


def test_broken_legacy_link_is_not_silently_replaced(tmp_path):
    old = legacy_path(tmp_path, 'owned', 'agent')
    old.parent.mkdir(parents=True)
    try:
        old.symlink_to(tmp_path / 'missing', target_is_directory=True)
    except OSError as error:
        if os.name == 'nt' and getattr(error, 'winerror', None) == 1314:
            pytest.skip('Windows directory symlink privilege unavailable (WinError 1314)')
        raise
    assert os.path.lexists(old) and not old.exists()
    assert launch_isolation.private_storage_container(tmp_path, 'owned', 'agent') == old


@pytest.mark.parametrize('slot', ['../escape', 'nul', '', 'a/b'])
def test_invalid_names_are_refused_before_selecting_a_path(tmp_path, slot):
    with pytest.raises(CredentialError):
        launch_isolation.private_storage_container(tmp_path, 'owned', slot)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('layout', ['fresh', 'legacy', 'compact', 'conflict'])
def test_private_mcp_preflight_uses_the_child_session_root_before_stop(tmp_path, monkeypatch, layout):
    from types import SimpleNamespace
    from vnflight import handlers, mcp

    install = tmp_path / 'owned'
    (install / 'game').mkdir(parents=True)
    executable = install / 'owned.exe'
    executable.touch()
    base = tmp_path / 'session-data'
    old = legacy_path(base, 'owned', 'agent')
    compact = launch_isolation.private_storage_container(base, 'owned', 'agent')
    roots = ([old, compact] if layout == 'conflict' else
             [old] if layout == 'legacy' else [compact] if layout == 'compact' else [])
    for root in roots:
        root.mkdir(parents=True)
        (root / 'sentinel').write_bytes(b'existing checkpoint')
    prepared = dict(game={'id': 'owned'}, canonical='owned', root=install,
                    install_root=install, command='"' + str(executable) + '"')
    monkeypatch.setattr(session_runtime, 'prepare_session_launch', lambda *args, **kwargs: prepared)
    monkeypatch.setattr(launch_isolation, 'verify_plan_shim', lambda *args: None)
    runtime = SimpleNamespace(data_dir=base)
    client = SimpleNamespace(session_runtime=runtime, bridge_url='http://127.0.0.1:9', slot_prefix='/old',
                             is_up=lambda **kw: True)
    ctx = handlers.HandlerContext(client)
    calls = []
    monkeypatch.setattr(lifecycle_handlers, 'handle_stop', lambda *args: calls.append('stop') or
                        {'ok': False, 'error': 'fixture stops after read-only planning'})
    ctx.hooks.run_cli = lambda *args, **kwargs: pytest.fail('No child should start in this fixture')
    params = mcp.apply_private_launch_policy('launch', {'game_id': 'owned', 'save_slot': 'Agent'}, shared_bridge=False)
    result = handlers.handle_launch(ctx, params)
    if layout == 'conflict':
        assert calls == []
        assert result['reason'] == 'launch_preflight_failed'
        assert 'Both legacy and compact' in result['error']
    else:
        assert calls == ['stop']
        assert Path(prepared['launch_plan']['storage_container']) == (old if layout == 'legacy' else compact)
    assert all((root / 'sentinel').read_bytes() == b'existing checkpoint' for root in roots)
    assert client.slot_prefix == '/old'
    assert not (install / '.vnflight').exists()


def test_private_mcp_without_bound_runtime_refuses_before_stop(monkeypatch):
    from types import SimpleNamespace
    from vnflight import handlers
    client = SimpleNamespace(bridge_url='http://127.0.0.1:9', slot_prefix='/old')
    ctx = handlers.HandlerContext(client)
    monkeypatch.setattr(lifecycle_handlers, 'handle_stop', lambda *args: pytest.fail('Missing runtime must not stop a game'))
    result = handlers.handle_launch(ctx, {'game_id': 'owned', 'save_slot': 'agent', '_stop_existing': True})
    assert result['reason'] == 'launch_preflight_failed'
    assert 'provisioned session' in result['error']


@pytest.mark.parametrize('launch', ['owned/bin/gone.exe', '{root}/owned/bin/gone.exe', 'missing-path-executable'])
def test_private_replacement_refuses_a_missing_executable_before_stopping(tmp_path, monkeypatch, launch):
    # Every path form of a declared environment handoff is checked before
    # the running game is asked to stop for its replacement.
    import json
    import shutil
    from types import SimpleNamespace
    from vnflight import handlers, lib, mcp

    game = tmp_path / 'owned' / 'game'
    game.mkdir(parents=True)
    shutil.copyfile(lib.shim_source_path(), game / 'vnflight.rpy')
    monkeypatch.setenv('PATH', str(tmp_path / 'empty-path'))
    (tmp_path / 'vnflight.json').write_text(json.dumps({'games': {'owned': {
        'game_dir': 'owned', 'launch': launch.format(root=tmp_path.as_posix()), 'handoff': 'environment',
    }}}), encoding='utf-8')
    assert lib.shim_report('owned', str(tmp_path))[0] is None
    client = SimpleNamespace(bridge_url='http://127.0.0.1:9', slot_prefix='/1', is_up=lambda **kwargs: True,
                             session_runtime=SimpleNamespace(data_dir=tmp_path / 'data'))
    ctx = handlers.HandlerContext(client, games_dir=str(tmp_path))
    monkeypatch.setattr(lifecycle_handlers, 'handle_stop', lambda *args: pytest.fail('A missing replacement stopped the game'))
    params = mcp.apply_private_launch_policy('launch', {'game_id': 'owned'}, shared_bridge=False)
    result = handlers.handle_launch(ctx, params)
    assert result.get('reason') == 'launch_preflight_failed'
    assert 'not found' in result['error']
    assert client.slot_prefix == '/1'
