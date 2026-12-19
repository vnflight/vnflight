"""Native save destinations, alias stability, and terminal partial-write evidence."""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from session_fixtures import agent_sessions
from test_shim_static import load_shim_functions
from vnflight.action_outcome import action_verdict
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.save_names import _save_slot_from_display_name


def save_system(directories=(), *, existing=None, windows=True, writer=None, suffix='-LT1.save',
                path_module=None):
    metadata = dict(existing or {})
    calls, events = [], []
    native_path = path_module if path_module is not None else os.path
    class FileLocation:
        def __init__(self, root):
            self.directory = str(root)

        def filename(self, slot):
            return native_path.join(self.directory, slot + suffix)

    entries = [FileLocation(root) for root in directories]
    location = NS(scan=lambda: None, active_locations=lambda: entries, json=lambda slot: metadata[slot])

    def native_save(slot, extra_info):
        calls.append((slot, extra_info))
        if writer is not None:
            writer(slot, extra_info, entries)
        metadata[slot] = {'_save_name': extra_info}

    namespace = {
        'renpy': NS(store=NS(), config=NS(save=True, savedir=str(directories[0]) if directories else ''),
                    savelocation=NS(FileLocation=FileLocation),
                    loadsave=NS(location=location, list_slots=lambda: list(metadata),
                                slot_json=lambda slot: metadata[slot], save=native_save)),
        '_vnf_os': NS(name='nt' if windows else 'posix', path=native_path),
        '_vnf_client': NS(push_event=events.append), '_vnf_receipt': lambda **kw: kw,
        '_vnf_log': lambda *args: None,
    }
    if path_module is not None:
        import builtins
        assert writer is None, 'Path emulation is only for metadata-only saves'
        def native_import(name, *args, **kwargs):
            if name == 'os':
                return namespace['_vnf_os']
            return builtins.__import__(name, *args, **kwargs)
        # The admission helper imports os locally; scope its path semantics to
        # this extracted shim, without changing the host filesystem helpers.
        namespace['__builtins__'] = dict(vars(builtins), __import__=native_import)
    ns = load_shim_functions('_vnf_cmd_save', namespace=namespace)
    # This fixture covers filename admission and public result handling.
    # Native file replacement is exercised with real SDK writers in
    # test_inventory_save_writes, never with this metadata-only backend.
    def verified(slot, name, overwrite, approved=None):
        native_save(slot, name)
        if approved is not None and "committed" in approved:
            for entry in entries:
                path = ns["_vnf_save_destination"](entry.filename(slot))
                approved["committed"][path] = ns["_vnf_save_digest"](path)
    ns["_vnf_verified_save"] = verified

    def save(**args):
        result = ns['_vnf_cmd_save']('save', args)
        return result if result is not None else events[-1]

    return NS(save=save, calls=calls, metadata=metadata, entries=entries, ns=ns)


def root_for_length(slot, length, suffix='-LT1.save.new'):
    # No directory is created: these cases test admission before serialization.
    prefix = os.path.abspath('owned-save-budget')
    root = prefix + os.sep + 'd' * (length - len(prefix) - 2 - len(slot + suffix))
    assert len(os.path.join(root, slot + suffix)) == length
    return root


def disk(slot):
    """A name-derived slot as written: page 1, one hyphen (games split at it)."""
    return '1-' + slot.replace('-', '_')


def disk_compact(slot):
    return '1-n' + hashlib.sha256(disk(slot).encode()).hexdigest()[:32]


@pytest.mark.parametrize('lengths', [(257, 262), (299,), (259, 260)])
def test_new_named_save_budgets_every_native_temporary_path(lengths):
    name = 'Postmerge owned checkpoint with a long descriptive display name'
    original = _save_slot_from_display_name(name)
    system = save_system([root_for_length(original, length) for length in lengths])
    result = system.save(slot=original, name=name, name_derived=True)
    assert result['success'] and result['overwritten'] is False
    compact = result['slot']
    assert compact != original and len(compact) == 35 and compact.isascii()
    assert system.calls == [(compact, name)]
    assert system.metadata[compact]['_save_name'] == name
    assert all(len(entry.filename(compact) + '.new') < 260 for entry in system.entries)
    # The returned physical slot is the explicit load/save identity. A second
    # named save resolves it too, and cannot overwrite without authorization.
    refused = system.save(slot=original, name=name, name_derived=True)
    assert refused['reason'] == 'save_exists' and refused['slot'] == compact
    assert len(system.calls) == 1
    updated = system.save(slot=original, name=name, name_derived=True, overwrite=True)
    assert updated['success'] and updated['slot'] == compact and updated['overwritten']


@pytest.mark.parametrize('windows', [False, True])
def test_fitting_named_alias_is_unchanged(windows):
    slot = _save_slot_from_display_name('normal-checkpoint')
    system = save_system([root_for_length(disk(slot), 254), root_for_length(disk(slot), 259)], windows=windows)
    assert system.save(slot=slot, name='normal-checkpoint', name_derived=True)['slot'] == disk(slot)
    assert system.calls == [(disk(slot), 'normal-checkpoint')]


@pytest.mark.parametrize('derived', [False, True])
@pytest.mark.parametrize('overwrite', [False, True])
def test_existing_long_slot_is_never_renamed_or_implicitly_replaced(derived, overwrite):
    slot = _save_slot_from_display_name('a long original player checkpoint')
    key = disk(slot) if derived else slot
    system = save_system([root_for_length(key, 270)], existing={key: {'_save_name': 'Original'}})
    result = system.save(slot=slot, name='Original', name_derived=derived, overwrite=overwrite)
    assert result['reason'] == ('save_path_too_long' if overwrite else 'save_exists')
    assert result['slot'] == key and system.calls == []
    assert system.metadata == {key: {'_save_name': 'Original'}}


@pytest.mark.parametrize('derived', [False, True])
def test_unfitting_explicit_or_compact_slot_refuses_before_any_write(derived):
    slot = _save_slot_from_display_name('a long checkpoint which cannot fit anywhere')
    system = save_system([root_for_length(slot, 350 if derived else 260)])
    result = system.save(slot=slot, name='Name', name_derived=derived, overwrite=True)
    assert result['reason'] == 'save_path_too_long'
    assert result['mutation_may_have_applied'] is False and result['execution_applied'] is False
    assert action_verdict(result).kind == 'refused' and system.calls == []
    if not derived:
        assert result['slot'] == slot


def test_compact_alias_remains_stable_after_location_change_and_nfc_equivalent_name():
    name = '\u00e9' + ' a long checkpoint description'
    slot = _save_slot_from_display_name(name)
    system = save_system([root_for_length(slot, 275)])
    compact = system.save(slot=slot, name=name, name_derived=True)['slot']
    shorter = save_system([os.path.abspath('short')], existing=system.metadata)
    equivalent = 'e\u0301' + name[1:]
    assert _save_slot_from_display_name(equivalent) == slot
    refused = shorter.save(slot=slot, name=equivalent, name_derived=True)
    assert refused['reason'] == 'save_exists' and refused['slot'] == compact
    assert shorter.save(slot=slot, name=equivalent, name_derived=True, overwrite=True)['slot'] == compact
    assert slot not in shorter.metadata


@pytest.mark.parametrize('overwrite', [False, True])
@pytest.mark.parametrize('original_name', ['Unrelated player save', None])
def test_compact_hash_collision_cannot_adopt_an_unrelated_existing_slot(overwrite, original_name):
    name = 'a long checkpoint description'
    slot = _save_slot_from_display_name(name)
    compact = disk_compact(slot)
    system = save_system([root_for_length(slot, 275)], existing={compact: {'_save_name': original_name}})
    result = system.save(slot=slot, name=name, name_derived=True, overwrite=overwrite)
    assert result['reason'] == 'save_alias_collision' and system.calls == []
    assert system.metadata[compact]['_save_name'] == original_name
    # An explicit slot retains its existing, separately authorized semantics.
    assert system.save(slot=compact, name='Replacement', overwrite=True)['success']


@pytest.mark.skipif(os.name != 'nt', reason='Uses the active Windows filesystem spelling rules')
def test_compact_alias_case_collision_preserves_existing_native_file(tmp_path):
    name = 'Checkpoint with a long descriptive display name'
    slot = _save_slot_from_display_name(name)
    compact = disk_compact(slot)
    root = tmp_path / ('d' * (240 - len(str(tmp_path)) - len(compact + '-LT1.save.new') - 2))
    root.mkdir()
    existing = compact.upper()
    path = root / (existing + '-LT1.save')
    path.write_bytes(b'player original')
    system = save_system([root], existing={existing: {'_save_name': name}})
    result = system.save(slot=slot, name=name, name_derived=True, overwrite=True)
    assert result['reason'] == 'save_case_collision' and system.calls == []
    assert path.read_bytes() == b'player original'


def test_distinct_lossy_names_keep_distinct_compact_aliases():
    names = ['Checkpoint with a descriptive name!', 'Checkpoint with a descriptive name?',
             'checkpoint-with-a-long-descriptive-name']
    system = save_system([root_for_length(_save_slot_from_display_name(names[-1]), 262)])
    results = [system.save(slot=_save_slot_from_display_name(name), name=name, name_derived=True)
               for name in names]
    assert all(result['success'] for result in results)
    assert len({result['slot'] for result in results}) == len(names)


def test_windows_budget_counts_utf16_units_and_engine_suffix():
    slot = 'named-checkpoint'
    root = root_for_length(slot, 250).replace('d' * 12, '\U0001f3ae' * 12, 1)
    system = save_system([root])
    assert len(system.entries[0].filename(slot) + '.new') == 250
    assert system.save(slot=slot)['reason'] == 'save_path_too_long'
    assert system.calls == []
    # The engine chooses its suffix; a shorter filename need not be rejected.
    short_suffix = save_system([root_for_length(slot, 259, '.save.new')], suffix='.save')
    assert short_suffix.save(slot=slot)['success']


@pytest.mark.parametrize('opaque', [False, True])
def test_posix_and_opaque_custom_stores_keep_native_behavior(opaque):
    slot = _save_slot_from_display_name('a long checkpoint description')
    system = save_system([] if opaque else [root_for_length(slot, 320)], windows=opaque)
    result = system.save(slot=slot, name='Name', name_derived=True)
    assert result['success'] and result['slot'] == disk(slot)


def test_custom_filename_backend_is_not_assumed_to_use_native_file_writer():
    system = save_system(['owned'])
    system.entries[:] = [NS(filename=lambda slot: 'virtual/' + 'x' * 400 + slot)]
    assert system.save(slot='named-custom')['success']


def test_explicit_extended_windows_paths_keep_native_behavior():
    import ntpath
    root = '\\\\?\\C:\\' + 'd' * 280
    system = save_system([root], path_module=ntpath)
    filename = system.entries[0].filename('named-explicit')
    assert len(filename) > 260 and ntpath.abspath(filename).startswith('\\\\?\\')
    assert system.save(slot='named-explicit')['success']
    ordinary = save_system([root[4:]], path_module=ntpath)
    assert ordinary.save(slot='named-explicit')['reason'] == 'save_path_too_long'
    assert ordinary.calls == []


def test_unreadable_native_filename_never_falls_through_to_write():
    system = save_system(['owned'])
    def broken(slot):
        raise OSError('destination unavailable')
    system.entries[0].filename = broken
    assert system.save(slot='1-1')['success'] is False
    assert system.calls == []


@pytest.mark.parametrize('byte_path', [False, True])
def test_native_ascii_byte_and_unicode_filenames_have_the_same_budget(byte_path):
    slot = 'named-checkpoint'
    system = save_system([root_for_length(slot, 260)])
    filename = system.entries[0].filename
    if byte_path:
        system.entries[0].filename = lambda slot: filename(slot).encode('ascii')
    assert system.save(slot=slot)['reason'] == 'save_path_too_long' and system.calls == []


def test_native_control_flow_exception_is_not_reported_as_io_failure():
    class NativeControl(Exception):
        pass
    def write(*args):
        raise NativeControl()
    system = save_system(writer=write)
    system.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeControl,)
    with pytest.raises(NativeControl):
        system.save(slot='1-1')


def test_debug_archive_failure_reports_the_completed_native_write_as_uncertain(tmp_path):
    def write(slot, name, entries):
        Path(entries[0].filename(slot)).write_bytes(b'owned diagnostic save')
    system = save_system([tmp_path], writer=write)
    # The native save succeeds, but the fixture deliberately has no makedirs
    # operation for the archive. Preserve that save and report the failure.
    result = system.save(slot='_vnf_dbg_owned')
    assert result['reason'] == 'debug_save_cleanup_failed'
    assert Path(system.entries[0].filename('_vnf_dbg_owned')).read_bytes() == b'owned diagnostic save'
    assert action_verdict(result).kind == 'unconfirmed' and action_verdict(result).recovery == 'state'
    assert result['retry_safe'] is False


@pytest.mark.parametrize('stage', ['primary', 'secondary'])
def test_native_exception_is_terminal_uncertainty_even_if_primary_already_exists(tmp_path, stage):
    roots = [tmp_path / 'primary', tmp_path / 'sync']
    for root in roots:
        root.mkdir()
    def write(slot, name, entries):
        if stage == 'secondary':
            Path(entries[0].filename(slot)).write_bytes(b'owned durable primary')
        Path(entries[0 if stage == 'primary' else 1].filename(slot) + '.new').write_bytes(b'owned partial')
        raise OSError('owned native write failure')
    system = save_system(roots, writer=write)
    result = system.save(slot='named-checkpoint')
    assert result['reason'] == 'save_write_unconfirmed'
    assert result['outcome_unconfirmed'] and result['mutation_may_have_applied']
    assert result['command_retired'] and result['pending'] is False and result['retry_safe'] is False
    assert action_verdict(result).kind == 'unconfirmed' and action_verdict(result).recovery == 'state'
    assert 'Inspect the slot' in result['error'] and 'do not blindly repeat' in result['error']
    assert Path(system.entries[0].filename('named-checkpoint')).exists() is (stage == 'secondary')


@pytest.mark.parametrize('structured', [False, True])
def test_partial_save_receipt_survives_real_bridge_client_and_cli_without_resubmission(
        agent_sessions, tmp_path, monkeypatch, capsys, structured):
    from vnflight import cli
    session = agent_sessions[0]
    client = session.client
    game = session.server.slots.get(client.credential.binding.slot_id)
    game.push_event(dict(type='context', context='in_game'))
    primary = tmp_path / 'primary'
    primary.mkdir()
    def write(slot, name, entries):
        Path(entries[0].filename(slot)).write_bytes(b'owned durable primary')
        raise OSError('later native location failed')
    system = save_system([primary], writer=write)
    post, posts = client._post, []
    def submit(path, body, **kwargs):
        response = post(path, body, **kwargs)
        if path == '/command':
            posts.append(body)
            command = game.consume_command()
            assert command['name'] == 'save' and command['nonce'] == body['nonce']
            receipt = system.save(**command['args'])
            game.push_event(dict(receipt, type='command_result', command='save', nonce=body['nonce']))
        return response
    monkeypatch.setattr(client, '_post', submit)
    ctx = HandlerContext(client)
    monkeypatch.setattr(cli, '_make_session', lambda *args: client)
    monkeypatch.setattr(cli, '_cli_context', lambda *args: ctx)
    monkeypatch.setattr(cli, '_save_session', lambda *args: None)
    args = cli.build_parser().parse_args((['--json'] if structured else []) + ['save', 'owned'])
    assert cli.cmd_save(args, object()) == 3
    output = capsys.readouterr().out
    assert 'unconfirmed' in output and 'Inspect the slot' in output
    assert len(posts) == len(system.calls) == 1
    assert Path(system.entries[0].filename('1-owned')).read_bytes() == b'owned durable primary'
    if structured:
        rendered = json.loads(output)
        assert rendered['action_outcome'] == 'unconfirmed'
        assert not rendered.get('retry_command') and not rendered.get('acceptance_unknown')
    monkeypatch.setattr(client, '_post', lambda *a, **kw: pytest.fail('Terminal save was resubmitted'))
    observed = handle_tool(ctx, 'command', {'name': 'save', 'command_nonce': posts[0]['nonce']})
    assert observed['reason'] == 'save_write_unconfirmed' and observed['action_outcome'] == 'unconfirmed'
    assert observed['pending'] is False and action_verdict(observed).recovery == 'state'
    assert game.consume_command() is None and len(system.calls) == 1
