"""Unicode display names use portable slots without bypassing overwrite consent."""
import ast
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace as NS

import pytest
from python_runtime_helpers import python_script_command

from vnflight.handlers import HandlerContext, _save_slot_from_display_name, handle_save, handle_load
from vnflight.save_scan import iter_save_files
from test_shim_static import _SAVE_STORE_HELPERS, load_shim_functions, parse_shim_python


@pytest.mark.parametrize('name', ['Đường sắt', 'Đường sặt', '日本語', '🎮', 'Kelvin'])
def test_unicode_name_is_stable_ascii_and_keeps_display_metadata(name):
    alias = _save_slot_from_display_name(name)
    assert alias.isascii() and len(alias) <= 78
    assert alias == _save_slot_from_display_name(name)
    calls = []
    def command(command, **args):
        calls.append((command, args))
        return dict(success=False, slot=args['slot'])  # Avoid unrelated load reconciliation.
    ctx = HandlerContext(client=NS(command=command))
    saved = handle_save(ctx, dict(name=name))
    assert calls[0] == ('save', dict(slot=alias, name=name, name_derived=True))
    handle_load(ctx, dict(slot=saved['slot']))
    assert calls[1] == ('load', dict(slot=alias))


def test_lossless_slots_stay_readable_and_lossy_names_do_not_collapse():
    assert _save_slot_from_display_name('day-3-morning') == 'named-day-3-morning'
    names = ['Day 3 - Morning', 'Day 3: morning!', 'day-3-morning', '!!!', '???',
             'checkpoint', 'Checkpoint', ' checkpoint ', 'x' * 200 + 'a', 'x' * 200 + 'b']
    slots = [_save_slot_from_display_name(name) for name in names]
    assert len(set(slots)) == len(names)
    assert all(slot.isascii() and len(slot) <= 78 for slot in slots)
    assert _save_slot_from_display_name('Đường sắt') != _save_slot_from_display_name('Đường sặt')
    assert _save_slot_from_display_name('Kelvin') == _save_slot_from_display_name('Kelvin')
    assert _save_slot_from_display_name('é') == _save_slot_from_display_name('e\u0301')


@pytest.mark.parametrize('major', [2, 3])
def test_raw_unicode_slot_refuses_only_unsafe_python2_writes(major):
    calls = []
    ns = load_shim_functions('_vnf_cmd_save', namespace={
        'renpy': NS(store=NS(), config=NS(save=True), loadsave=NS(
            list_slots=lambda: [], save=lambda *a, **kw: calls.append((a, kw)))),
        '_vnf_sys_mod': NS(version_info=(major, 7)), '_vnf_os': NS(name='posix'),
        '_vnf_client': NS(push_event=calls.append), '_vnf_receipt': lambda **kw: kw})
    ns['_vnf_verified_save'] = lambda slot, name, overwrite: ns['renpy'].loadsave.save(slot, extra_info=name)
    result = ns['_vnf_cmd_save']('save', dict(slot='named-đêm', overwrite=True))
    if major == 2:
        assert result['reason'] == 'unsupported_save_slot_encoding'
        assert 'name' in result['error'] and calls == []
    else:
        assert result is None and calls[0][0] == ('named-đêm',)


@pytest.mark.parametrize('same_file', [False, True])
def test_native_collision_check_decodes_legacy_path_without_skipping_identity(tmp_path, same_file):
    legacy = 'named-đêm'
    destination = tmp_path / 'named-owned.save'
    destination.write_bytes(b'owned existing save')
    other = tmp_path / (legacy + '.save')
    if same_file:
        os.link(destination, other)
    else:
        other.write_bytes(b'legacy save')

    class FileLocation:
        directory = os.fsencode(tmp_path)

        def filename(self, slot):
            # R7's Unicode-directory/encoded-slot join fails for this old slot.
            slot.encode('ascii')
            return str(tmp_path / (slot + '.save'))

    ns = load_shim_functions('_vnf_save_name_collision', namespace={
        '_vnf_os': os, 'renpy': NS(savelocation=NS(FileLocation=FileLocation),
            exports=NS(fsdecode=os.fsdecode), savegame_suffix='.save')})
    result = ns['_vnf_save_name_collision']('named-owned', [legacy], FileLocation())
    assert result == (legacy if same_file else None)
    assert destination.read_bytes() == b'owned existing save'
    assert other.read_bytes() == (b'owned existing save' if same_file else b'legacy save')

    # A subclass may choose a different physical layout: never replace its
    # failed path resolver with the stock FileLocation recipe.
    class CustomLocation(FileLocation):
        pass
    with pytest.raises(UnicodeError):
        ns['_vnf_save_name_collision']('named-owned', [legacy], CustomLocation())


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2'])
@pytest.mark.parametrize('unicode_savedir', [False, True])
def test_real_python2_save_location_roundtrip_and_overwrite(tmp_path, version, unicode_savedir):
    executable_path = os.environ.get('VNFLIGHT_PYTHON2')
    engine_variable = {'6.99.12': 'VNFLIGHT_SDK69912', '7.5.2': 'VNFLIGHT_SDK752'}[version]
    engine_path = os.environ.get(engine_variable)
    if not executable_path or not engine_path:
        pytest.skip('Set VNFLIGHT_PYTHON2 and {} for the optional SDK check'.format(engine_variable))
    executable = Path(executable_path)
    engine = Path(engine_path)
    if not executable.is_file() or not (engine / 'savelocation.py').is_file():
        pytest.skip('Actual Python2 and SDK save-location sources required')
    names = ['Đường sắt', 'Đường sặt']
    source = '\n\n'.join(ast.unparse(node) for node in parse_shim_python().body
                         if (isinstance(node, ast.FunctionDef) and node.name in {
                             '_vnf_cmd_save', '_vnf_cmd_load', '_vnf_engine_entry',
                             '_vnf_begin_load_attempt', '_vnf_finish_load_attempt',
                             '_vnf_fail_load_attempt', '_vnf_restore_for_loaded_log', '_vnf_new_restore',
                             '_vnf_flow_command_refusal', '_vnf_in_engine_startup', '_vnf_refusal',
                             '_vnf_save_name_collision', '_vnf_save_path_fits',
                             '_vnf_verified_save', '_vnf_replace_save_file', '_vnf_create_save_file',
                             '_vnf_save_destination', '_vnf_save_digest', '_vnf_save_version', '_vnf_pin_save_version', '_vnf_held_save_metadata', '_vnf_claim_save_file', '_vnf_shared_cycle',
                             '_vnf_apply_save_slot', '_vnf_validate_save_namespace',
                             '_vnf_compact_save_slot', '_vnf_escape_save_name',
                             '_vnf_unescape_save_name', '_vnf_save_backend_refusal',
                             '_vnf_quick_save_slot', '_vnf_quick_save_rotation', '_vnf_quick_save_reserved',
                             '_vnf_quick_save_write', '_vnf_quick_save_rotate', '_vnf_quick_save_files',
                             # Phase marker, slot naming, save locations.
                             '_vnf_command_phase', '_vnf_bare_number_slot', '_vnf_page_one_slot',
                             '_vnf_bare_quick_load_target', '_vnf_quick_load_slot',
                             '_vnf_active_save_locations', '_vnf_file_save_locations',
                             '_vnf_game_save_locations', '_vnf_named_save_slots',
                             # Whose saves a write replaces, and the quick save's plan.
                             '_vnf_save_owner_kind', '_vnf_save_metadata_owner', '_vnf_save_copies',
                             '_vnf_location_copy', '_vnf_quick_save_plan', '_vnf_quick_save_ambiguity', '_vnf_save_folder_ambiguity', '_vnf_file_name_text', '_vnf_file_name_folds', '_vnf_copies_owner',
                             '_vnf_hidden_other_copies', '_vnf_hidden_refused_copy', '_vnf_other_save_error',
                             '_vnf_quick_save_backend_refusal', '_vnf_engine_cycle_saves', *_SAVE_STORE_HELPERS}) or
                         (isinstance(node, ast.Assign) and any(
                             isinstance(target, ast.Name) and target.id in (
                                 '_vnf_flow_rules', '_VNF_NATIVE_OBJECT_TYPE')
                             for target in node.targets)))
    payload = tmp_path / 'save.json'
    payload.write_text(json.dumps(dict(source=source, names=names,
        aliases=[_save_slot_from_display_name(name) for name in names], engine=str(engine),
        version=version, unicode_savedir=unicode_savedir)), encoding='utf-8')
    script = tmp_path / 'save_probe.py'
    # The shipped SDK executable sets optimize=2 even with -E: bare asserts
    # would disappear, including any operation used inside an assertion.
    class EnforceAssertions(ast.NodeTransformer):
        def visit_Assert(self, node):
            return ast.copy_location(ast.If(
                test=ast.UnaryOp(op=ast.Not(), operand=node.test),
                body=[ast.Raise(exc=ast.Call(func=ast.Name(id='AssertionError', ctx=ast.Load()),
                    args=[node.msg or ast.Constant(value='save probe assertion failed')], keywords=[]), cause=None)],
                orelse=[]), node)
    enforced = ast.fix_missing_locations(EnforceAssertions().visit(ast.parse(PY2_PROBE)))
    script.write_text('# -*- coding: utf-8 -*-\n' + ast.unparse(enforced), encoding='utf-8')
    result = subprocess.run(python_script_command(executable, script, payload), cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'save roundtrip passed' in result.stdout
    # The public scanner observes the same files; no alias migration is needed.
    files = iter_save_files(tmp_path / 'saves')
    assert len(files) == 4
    for alias in json.loads(payload.read_text())['aliases']:
        assert any(path.name == alias + '-LT1.save' for path in files)


PY2_PROBE = r'''
from __future__ import unicode_literals, print_function
import ast, json, os, shutil, sys, threading, types, zipfile
data = json.load(open(sys.argv[1]))
def extract(path, name):
    nodes = [n for n in ast.parse(open(path, 'rb').read()).body if getattr(n, 'name', None) == name]
    return compile(ast.Module(body=nodes), path, 'exec')
fs = dict(renpy_pure=lambda f: f, unicode=unicode, PY2=True, sys=sys)
if data['version'].startswith('7'): fs['str'] = unicode
exec(extract(os.path.join(data['engine'], 'exports.py'), 'fsencode'), fs)
exec(extract(os.path.join(data['engine'], 'exports.py'), 'fsdecode'), fs)
renpy = types.ModuleType(b'renpy')
renpy.emscripten = False
renpy.savegame_suffix = b'-LT1.save'
renpy.exports = types.ModuleType(b'renpy.exports')
renpy.exports.fsencode = fs['fsencode']
renpy.exports.fsdecode = fs['fsdecode']
renpy.util = types.ModuleType(b'renpy.util')
renpy.util.expose_directory = lambda path: None
renpy.util.expose_file = lambda path: None
renpy.version = 'owned SDK fixture'
scope = dict(renpy=renpy, os=os, zipfile=zipfile, json=json, disk_lock=threading.RLock(), clear_slot=lambda slot: None,
             safe_rename=None, shutil=shutil, unicode=unicode)
exec(extract(os.path.join(data['engine'], 'savelocation.py'), 'FileLocation'), scope)
writer = dict(renpy=renpy, os=os, shutil=shutil, zipfile=zipfile)
exec(extract(os.path.join(data['engine'], 'loadsave.py'), 'safe_rename'), writer)
exec(extract(os.path.join(data['engine'], 'loadsave.py'), 'SaveRecord'), writer)
directory = os.path.join(os.getcwd(), b'saves')
os.mkdir(directory)
if data['unicode_savedir']: directory = unicode(directory)
location = scope['FileLocation'](directory)
legacy = u'named-\u0111\u00eam'
# Simulate an existing legacy file without asking FileLocation to address an
# unsupported Unicode slot. That is exactly the write the shim must refuse.
legacy_path = os.path.join(fs['fsencode'](directory), fs['fsencode'](legacy + renpy.savegame_suffix))
with open(legacy_path, 'wb') as stream: stream.write(b'player-original')
metadata, events, calls, loads, load_cache = {}, [], [], [], {}
class Box(object):
    def __init__(self, **kw): self.__dict__.update(kw)
class Loaded(Exception): pass
def save(slot, extra_info):
    calls.append(slot)
    payload = json.dumps({'_save_name': extra_info}).encode('utf-8')
    record = writer['SaveRecord'](b'', extra_info, payload, b'owned frozen state')
    location.save(slot, record)
    metadata[slot] = {'_save_name': extra_info}
    location.scan()
def load(slot):
    assert slot in location.list()
    assert os.path.isfile(location.filename(slot))
    loads.append(slot)
    renpy.game.log = object()  # SDK6/7 install the loaded log before transfer.
    raise Loaded()
renpy.store = Box()
renpy.savelocation = Box(FileLocation=scope['FileLocation'], disk_lock=scope['disk_lock'])
renpy.config = Box(save=True, savedir=directory)
renpy.game = Box(log=object(), context=lambda: Box(current=('owned.rpy', 1), return_stack=[]))
renpy.loadsave = Box(location=location, list_slots=location.list,
                     slot_json=lambda slot: metadata[slot], save=save)
renpy.exports.load = load
ns = dict(renpy=renpy, _vnf_os=os, _vnf_sys_mod=sys, _vnf_text=unicode,
          _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_SET_TYPE=set,
          _vnf_log=lambda *args: None, _vnf_receipt=lambda **kw: kw,
          _vnf_client=Box(push_event=events.append, push_event_sync=events.append, reset_bridge=lambda **kw: None),
          _vnf_clear_active_request=lambda: None, _vnf_autoskip=Box(reset=lambda: None),
          _vnf_deferred_choice=[None], _vnf_pending_vis_check=[None],
          _vnf_uuid_module=Box(uuid4=lambda: 'loaded-' + str(len(loads))),
          _vnf_remember_command_result=lambda nonce, event: load_cache.update({nonce: dict(event)}),
          _vnf_is_load_success_exception=lambda exc: isinstance(exc, Loaded),
          _VNF_CONTROL_EXCEPTIONS=(),
          _vnf_save_tag=lambda: None,  # An isolated store: no ownership checks.
          _vnf_private_saves=lambda: False)
exec(compile(data['source'], '<current-shim-save-load>', 'exec'), ns)
# Launch-file JSON supplies Unicode namespace names on Python 2. Decode the
# engine's byte savedir before joining, preserving the original on reset.
original_config_dir = renpy.config.savedir
byte_savedir = fs['fsencode'](os.path.join(os.getcwd(), u'\u00e9-owned'))
renpy.config.savedir = byte_savedir
ns.update(_vnf_os_module=os, _vnf_runtime=Box(_vnf_original_savedir=None),
          _vnf_rebuild_save_location=lambda: None, _vnf_reload_persistent=lambda: None)
ns['_vnf_apply_save_slot'](u'owned')
assert renpy.config.savedir == os.path.join(fs['fsdecode'](byte_savedir), u'vnflight', u'owned')
assert os.path.isdir(renpy.config.savedir)
ns['_vnf_apply_save_slot'](None)
assert renpy.config.savedir == byte_savedir
renpy.config.savedir = original_config_dir
def command(operation, **args):
    result = ns['_vnf_cmd_' + operation](operation, args)
    return result if result is not None else events[-1]
for name, alias in zip(data['names'], data['aliases']):
    assert alias.encode('ascii')
    saved = command('save', slot=alias, name=name)
    assert saved['success'] and not saved['overwritten'], saved
    assert metadata[alias]['_save_name'] == name
    assert alias in location.list()
    original = open(location.filename(alias), 'rb').read()
    refused = command('save', slot=alias, name='replacement')
    assert refused['reason'] == 'save_exists' and not refused['success']
    assert open(location.filename(alias), 'rb').read() == original
    replaced = command('save', slot=alias, name='replacement', overwrite=True)
    assert replaced['success'] and replaced['overwritten'] and replaced['previous_name'] == name
    event_count = len(events)
    nonce = 'load-' + alias
    try: command('load', slot=alias, nonce=nonce)
    except Loaded: pass
    else: raise AssertionError('load never reached the engine')
    assert len(events) == event_count and loads[-1] == alias
    assert load_cache[nonce]['execution_pending'] and load_cache[nonce]['slot'] == alias
    ns['_vnf_restore_for_loaded_log']()  # Native after_load settlement for this exact log.
    assert events[-1]['success'] and events[-1]['slot'] == alias
    assert len(events) == event_count + 1 and events[-1]['execution_pending'] is False
    assert load_cache[nonce] == events[-1] and ns['_vnf_runtime']._vnf_load_attempt is None
assert loads == data['aliases']
assert command('save', slot='1-1', name='ASCII')['success']
assert command('save', slot='1-1')['reason'] == 'save_exists'
before = len(calls)
assert command('save', slot=legacy, overwrite=True)['reason'] == 'unsupported_save_slot_encoding'
assert len(calls) == before and open(legacy_path, 'rb').read() == b'player-original'
# The no-overwrite create on this Python: a file another writer landed first stays.
stage, taken = os.path.join(directory, u'claim.new'), os.path.join(directory, u'claim')
for path, body in ((stage, b'ours'), (taken, b'theirs')):
    with open(path, 'wb') as stream: stream.write(body)
try: ns['_vnf_create_save_file'](stage, taken)
except EnvironmentError: pass
else: raise AssertionError('create replaced an existing file')
assert open(taken, 'rb').read() == b'theirs' and os.path.exists(stage)
os.remove(taken)
assert ns['_vnf_create_save_file'](stage, taken) is True
assert open(taken, 'rb').read() == b'ours' and not os.path.exists(stage)
os.remove(taken)
print('save roundtrip passed')
'''
