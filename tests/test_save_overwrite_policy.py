"""Existing saves are never replaced without a typed explicit opt-in."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions
from test_save_load_receipts import save_engine
from vnflight.handlers import HandlerContext, handle_save, handle_command


@pytest.mark.parametrize('name', [123, False, 0, [], {}])
def test_invalid_save_names_never_reach_the_writer(name):
    for generic in (False, True):
        calls = []
        ctx = HandlerContext(client=NS(command=lambda *a, **kw: calls.append(a)))
        params = {'name': name}
        result = handle_command(ctx, {'name': 'save', 'args': params}) if generic else handle_save(ctx, params)
        assert result['reason'] == 'invalid_save_arguments' and not calls
    save, calls = save_engine()
    assert save(name=name)['reason'] == 'invalid_save_arguments'
    assert not calls


@pytest.mark.parametrize('name', ['Alpha', 'alpha', 'agent_2-3', 'nul', 'COM1', 'Lpt9', '../one', '\u65e5\u672c', ''])
def test_agent_namespace_validation_matches_core(name):
    from vnflight.credentials import validate_save_slot
    shim = load_shim_functions('_vnf_validate_save_namespace')['_vnf_validate_save_namespace']
    try:
        expected = validate_save_slot(name)
    except ValueError:
        with pytest.raises(ValueError):
            shim(name)
    else:
        assert shim(name) == expected == name.lower()


@pytest.mark.parametrize('windows', [False, True])
def test_case_collision_is_refused_on_every_host(windows):
    save, calls = save_engine(existing={'1-Alpha': {}}, windows=windows)
    assert save(slot='1-alpha', overwrite=True)['reason'] == 'save_case_collision'
    assert not calls


@pytest.mark.parametrize('suffix', ['-LT1.save', '.save', '.sav'])
@pytest.mark.parametrize('overwrite', [False, True])
def test_debug_destination_also_requires_explicit_overwrite(tmp_path, suffix, overwrite):
    import os
    slot = '_vnf_dbg_checkpoint'
    destination = tmp_path / 'vnflight' / '_debug' / (slot + suffix)
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b'original')
    calls, events = [], []
    secondary = tmp_path / 'second'
    secondary.mkdir()
    class FileLocation:
        def __init__(self, root):
            self.root = root
        def filename(self, slot):
            return str(self.root / (slot + suffix))
        def unlink(self, slot):
            Path(self.filename(slot)).unlink(missing_ok=True)
    locations = [FileLocation(root) for root in (tmp_path, secondary)]
    def save(slot, extra_info):
        calls.append(slot)
        for root in (tmp_path, secondary):
            (root / (slot + suffix)).write_bytes(b'replacement')
    def unlink(slot):
        for root in (tmp_path, secondary):
            (root / (slot + suffix)).unlink(missing_ok=True)
    ns = load_shim_functions('_vnf_cmd_save', namespace={
        'renpy': NS(store=NS(), config=NS(save=True, savedir=str(tmp_path)),
            savelocation=NS(FileLocation=FileLocation),
            loadsave=NS(list_slots=lambda: [], save=save, unlink_save=unlink,
                location=NS(scan=lambda: None, active_locations=lambda: locations))),
        '_vnf_os': os, '_vnf_log': lambda *a: None,
        '_vnf_client': NS(push_event=events.append), '_vnf_receipt': lambda **kw: kw})
    # This fixture tests overwrite admission and debug-file relocation with raw
    # bytes. Actual archive verification uses SDK writers in test_inventory_save_writes.
    def verified(slot, name, overwrite, approved=None):
        save(slot, name)
        if approved is not None and "committed" in approved:
            for entry in locations:
                path = ns["_vnf_save_destination"](entry.filename(slot))
                approved["committed"][path] = ns["_vnf_save_digest"](path)
    ns["_vnf_verified_save"] = verified
    result = ns['_vnf_cmd_save']('save', {'slot': slot, 'overwrite': overwrite})
    if overwrite:
        assert events[-1]['success'] and events[-1]['overwritten']
        assert destination.read_bytes() == b'replacement'
        assert not (secondary / (slot + suffix)).exists()
        assert not (tmp_path / (slot + suffix)).exists()
    else:
        assert result['reason'] == 'save_exists' and not calls
        assert destination.read_bytes() == b'original'


@pytest.mark.parametrize('params,filename', [({'name': 'Checkpoint'}, '1-1'), ({'slot': '3'}, '1-3'),
    ({'slot': '2-1'}, '2-1'), ({'slot': 'named-checkpoint', 'name': 'Old', 'name_derived': True}, '1-named_checkpoint')])
def test_every_slot_form_preserves_existing_save(params, filename):
    save, calls = save_engine(existing={filename: {'_save_name': 'Old'}})
    result = save(**params)
    assert result['reason'] == 'save_exists' and result['existing_name'] == 'Old'
    assert not calls


@pytest.mark.parametrize('value', ['false', 'true', 0, 1, [], {}, None])
def test_raw_command_requires_actual_boolean(value):
    save, calls = save_engine(existing={'1-1': {'_save_name': 'Old'}})
    assert save(overwrite=value)['success'] is False
    assert not calls


@pytest.mark.parametrize('generic', [False, True])
@pytest.mark.parametrize('overwrite', [False, True])
def test_public_named_and_generic_entry_preserve_overwrite_argument(generic, overwrite):
    calls = []
    def command(name, **args):
        calls.append((name, args))
        return {'success': True}
    ctx = HandlerContext(client=NS(command=command))
    params = {'slot': '3', 'overwrite': overwrite}
    result = handle_command(ctx, {'name': 'save', 'args': params}) if generic else handle_save(ctx, params)
    assert result['success'] and calls == [('save', params)]


def test_cli_and_mcp_declare_explicit_opt_in():
    from vnflight.cli import build_parser
    from vnflight.mcp import _TOOLS
    parser = build_parser()
    assert parser.parse_args(['save']).overwrite is False
    assert parser.parse_args(['save', '3', '--overwrite']).overwrite is True
    save = next(tool for tool in _TOOLS if tool['name'] == 'save')
    assert save['parameters']['properties']['overwrite']['type'] == 'boolean'
    assert save['parameters']['properties']['overwrite']['default'] is False


@settings(max_examples=35, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(['1-1', '1-3', 'named-checkpoint']), st.booleans()), min_size=1, max_size=12))
def test_generated_save_history_preserves_old_bytes_until_explicit_replace(operations):
    files = {'1-1': {'_save_name': 'Player checkpoint', 'bytes': 'original'}}
    expected = {'1-1': 'original'}
    events = []
    def native_save(slot, extra_info):
        files[slot] = {'_save_name': extra_info, 'bytes': extra_info}
    ns = load_shim_functions('_vnf_cmd_save', namespace={
        'renpy': NS(store=NS(), config=NS(save=True), loadsave=NS(
            list_slots=lambda: list(files), slot_json=lambda slot: files[slot], save=native_save)),
        '_vnf_os': NS(name='posix'), '_vnf_log': lambda *a: None,
        '_vnf_client': NS(push_event=events.append), '_vnf_receipt': lambda **kw: kw})
    # A metadata-only writer is the boundary for this admission-history model;
    # the real transactional writer is covered with filesystem failure injection.
    ns['_vnf_verified_save'] = lambda slot, name, overwrite: native_save(slot, name)
    for step, (slot, overwrite) in enumerate(operations):
        content = 'checkpoint-%d' % step
        allowed = slot not in expected or overwrite
        result = ns['_vnf_cmd_save']('save', dict(slot=slot, name=content, overwrite=overwrite))
        result = result if result is not None else events[-1]
        assert result['success'] is allowed
        if allowed:
            expected[slot] = content
        assert {slot: row['bytes'] for slot, row in files.items()} == expected


@pytest.mark.parametrize('stage', ['scan', 'list', 'metadata'])
def test_unreadable_save_directory_never_falls_through_to_write(stage):
    calls = []
    def broken(*args):
        raise OSError('unreadable')
    ns = load_shim_functions('_vnf_cmd_save', namespace={
        'renpy': NS(store=NS(), config=NS(save=True), loadsave=NS(
            location=NS(scan=broken if stage == 'scan' else lambda: None),
            list_slots=broken if stage == 'list' else lambda: ['1-1'],
            slot_json=broken if stage == 'metadata' else lambda slot: {},
            save=lambda *a, **kw: calls.append(a))), '_vnf_os': NS(name='posix')})
    assert ns['_vnf_cmd_save']('save', {'overwrite': True})['success'] is False
    assert not calls
