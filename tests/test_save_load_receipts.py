"""Save/load receipts must describe engine effects, not merely calls."""
from types import SimpleNamespace

import pytest

from test_shim_static import load_shim_functions
from test_nativeop_load_traces import load_pipeline


def save_engine(*, enabled=True, existing=None, windows=False):
    calls, events = [], []
    existing = existing or {}
    ns = load_shim_functions('_vnf_cmd_save', namespace={
        'renpy': SimpleNamespace(store=SimpleNamespace(), config=SimpleNamespace(save=enabled),
            loadsave=SimpleNamespace(save=lambda *a, **k: calls.append((a, k)),
                list_slots=lambda: list(existing), slot_json=lambda slot: existing[slot])),
        '_vnf_os': SimpleNamespace(name='nt' if windows else 'posix'),
        '_vnf_text': str, '_vnf_log': lambda *a: None,
        '_vnf_receipt': lambda **kw: dict(type='command_result', **kw),
        '_vnf_client': SimpleNamespace(push_event=events.append),
    })
    # Admission fixture; verified native writes have separate filesystem tests.
    ns['_vnf_verified_save'] = lambda slot, name, overwrite: calls.append(((slot,), dict(extra_info=name)))
    def save(**args):
        result = ns['_vnf_cmd_save']('save', args)
        return result if result is not None else events[-1]
    save.ns = ns  # For fixtures that stub more of the save path.
    return save, calls


def test_disabled_saving_is_not_confirmed():
    save, calls = save_engine(enabled=False)
    assert save(slot='checkpoint')['success'] is False
    assert calls == []


def test_declined_load_does_not_reset_or_start_restoration():
    ns, events, _, _, _, _, _ = load_pipeline()
    resets = []
    ns['renpy'].exports.load = lambda slot: None
    ns['_vnf_client'].reset_bridge = lambda **kw: resets.append(True)
    ns['_vnf_cmd_load']('load', dict(slot='checkpoint', nonce='load-1'))
    assert resets == []
    assert len(events) == 1 and events[0]['success'] is False
    assert events[0]['command'] == 'load'


@pytest.mark.parametrize('original', ['Checkpoint', 'x'*90, None])
def test_named_save_cannot_overwrite_a_different_original_name(original):
    save, calls = save_engine(existing={'1-named_checkpoint': {'_save_name': original}})
    result = save(slot='named-checkpoint', name='checkpoint!', name_derived=True)
    assert result['success'] is False
    assert calls == []


def test_same_named_save_requires_explicit_overwrite():
    save, calls = save_engine(existing={'1-named_checkpoint': {'_save_name': 'Checkpoint'}})
    assert save(slot='named-checkpoint', name='Checkpoint', name_derived=True)['reason'] == 'save_exists'
    assert not calls
    assert save(slot='named-checkpoint', name='Checkpoint', name_derived=True, overwrite=True)['success'] is True
    assert len(calls) == 1


def test_explicit_slot_requires_explicit_overwrite():
    save, calls = save_engine(existing={'named-checkpoint': {'_save_name': 'Old'}})
    assert save(slot='named-checkpoint', name='New')['reason'] == 'save_exists'
    assert not calls
    result = save(slot='named-checkpoint', name='New', overwrite=True)
    assert result['success'] is True and result['overwritten'] is True
    assert result['previous_name'] == 'Old'
    assert len(calls) == 1


def test_windows_slot_spelling_cannot_alias_an_existing_slot():
    save, calls = save_engine(windows=True, existing={'1-Checkpoint': {'_save_name': 'Old'}})
    assert save(slot='checkpoint')['success'] is False
    assert calls == []


def test_windows_namespace_case_collision_preserves_current_save_directory(tmp_path):
    import os
    (tmp_path/'vnflight'/'AgentOne').mkdir(parents=True)
    config = SimpleNamespace(savedir=str(tmp_path))
    ns = load_shim_functions('_vnf_apply_save_slot', namespace={
        'renpy': SimpleNamespace(config=config), '_vnf_text': str,
        '_vnf_runtime': SimpleNamespace(_vnf_original_savedir=str(tmp_path)),
        'os': SimpleNamespace(name='nt', path=os.path, listdir=os.listdir, makedirs=os.makedirs),
    })
    with pytest.raises(ValueError, match='collides'):
        ns['_vnf_apply_save_slot']('agentone')
    assert config.savedir == str(tmp_path)
