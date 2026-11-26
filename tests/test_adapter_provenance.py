import copy
import hashlib
import json
from urllib.parse import urlsplit

import pytest

from vnflight import adapter_provenance as provenance, cli, lib, mod_fetch
from test_cli import _make_install_root, _install_args, FakeClientState, _MOD_CONFIG


def fetched(monkeypatch, tmp_path, url):
    data = b'init python:\n    pass\n'
    digest = hashlib.sha256(data).hexdigest()
    raw = json.dumps(dict(manifest_version=1, license=dict(file='LICENSE', sha256=digest),
        games=dict(mygame=dict(mods=[dict(file='thing.rpy', target='vnf_thing.rpy',
                                       requires_shim_api=1, sha256=digest)])))).encode()
    monkeypatch.setattr(mod_fetch, '_mods_download', lambda url, *args:
        raw if urlsplit(url).path.endswith('manifest.json') else data)
    shim = tmp_path/'source.rpy'
    shim.write_text('_vnf_shim_api = 9', encoding='utf-8')
    return mod_fetch.fetch_mods_manifest(url, hashlib.sha256(raw).hexdigest(),
                                        tmp_path/'fetched', shim_path=shim)


@pytest.mark.parametrize('explicit', [False, True])
def test_fetched_adapter_keeps_provenance_through_install_and_reinstall(tmp_path, monkeypatch, capsys, explicit):
    commit = 'a'*40
    url = 'https://raw.githubusercontent.com/example/mods/'+commit+'/manifest.json?token=secret#private'
    manifest = fetched(monkeypatch, tmp_path, url)
    config = copy.deepcopy(_MOD_CONFIG)
    config['mods_manifest'] = str(manifest)
    config['games']['mygame'].pop('mods', None)
    if explicit:
        config['games']['mygame']['mods'] = [dict(source=str(manifest.parent/'thing.rpy'), target='vnf_thing.rpy')]
    (tmp_path/'install').mkdir()
    root, install = _make_install_root(tmp_path/'install', config=config)
    (root/'vnflight.rpy').write_text('_vnf_shim_api = 9\n'+lib._ALWAYS_ON_FROM, encoding='utf-8')
    args = _install_args('mygame', root)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    receipt = lib.read_install_receipt(install/'game')
    source = receipt['adapter_sources'][0]
    assert source['source'] == str((manifest.parent/'thing.rpy').resolve())
    assert source['sha256'] == hashlib.sha256((install/'game/vnf_thing.rpy').read_bytes()).hexdigest()
    assert source['manifest'] == dict(path=str(manifest.resolve()),
        sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
        source_url=url.split('?')[0], source_commit=commit)
    assert lib.shim_status('mygame', str(root))['ok']
    capsys.readouterr()
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    output = capsys.readouterr().out
    assert 'already up to date' in output and commit in output
    assert 'secret' not in output and 'private' not in output
    note = manifest.parent/provenance.SOURCE_NOTE
    assert 'secret' not in note.read_text() and 'private' not in note.read_text()
    (install/'game/vnf_thing.rpy').write_text('modified', encoding='utf-8')
    assert not lib.shim_status('mygame', str(root))['ok']


@pytest.mark.parametrize('kind', ['absent', 'damaged', 'stale', 'wrong_url', 'too_large', 'non_text_url', 'too_deep'])
def test_bad_download_note_never_claims_remote_origin(tmp_path, kind):
    manifest = tmp_path/'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    note = tmp_path/provenance.SOURCE_NOTE
    if kind == 'damaged': note.write_text('{', encoding='utf-8')
    elif kind == 'stale': note.write_text(json.dumps(provenance.source_note('https://example.org/manifest.json', '0'*64)))
    elif kind == 'wrong_url': note.write_text(json.dumps(dict(version=1, manifest_sha256=digest, source_url='file:///manifest')))
    elif kind == 'too_large': note.write_text(' '*65537)
    elif kind == 'non_text_url': note.write_text(json.dumps(dict(version=1, manifest_sha256=digest, source_url=[])))
    elif kind == 'too_deep': note.write_text('['*32000 + '0' + ']'*32000, encoding='utf-8')
    assert provenance.manifest_record(manifest) == dict(path=str(manifest.resolve()), sha256=digest)


def test_deep_optional_note_does_not_block_adapter_install(tmp_path, monkeypatch):
    manifest = fetched(monkeypatch, tmp_path, 'https://example.org/manifest.json')
    (manifest.parent/provenance.SOURCE_NOTE).write_text('['*32000 + '0' + ']'*32000, encoding='utf-8')
    config = copy.deepcopy(_MOD_CONFIG)
    config['mods_manifest'] = str(manifest)
    config['games']['mygame'].pop('mods', None)
    (tmp_path/'install').mkdir()
    root, install = _make_install_root(tmp_path/'install', config=config)
    (root/'vnflight.rpy').write_text('_vnf_shim_api = 9\n'+lib._ALWAYS_ON_FROM, encoding='utf-8')
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    receipt = lib.read_install_receipt(install/'game')
    assert receipt['adapter_sources'][0]['manifest'] == dict(
        path=str(manifest.resolve()), sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())
    assert lib.shim_status('mygame', str(root))['ok']


def test_deep_receipt_is_refused_and_reinstall_repairs_it(tmp_path):
    root, install = _make_install_root(tmp_path, config=copy.deepcopy(_MOD_CONFIG))
    args = _install_args('mygame', root)
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    path = install/'game'/lib.INSTALL_RECEIPT_NAME
    receipt = json.loads(path.read_text(encoding='utf-8'))
    receipt.pop('adapter_sources')
    path.write_text(json.dumps(receipt)[:-1] + ', "adapter_sources":' + '['*32000 + '0' + ']'*32000 + '}', encoding='utf-8')
    with pytest.raises(ValueError, match='Invalid installation receipt'):
        lib.read_install_receipt(install/'game')
    assert not lib.shim_status('mygame', str(root))['ok']
    assert cli.cmd_install_shim(args, FakeClientState()) == 0
    assert lib.shim_status('mygame', str(root))['ok']


def test_plain_file_has_no_invented_manifest_or_remote_origin(tmp_path):
    path = tmp_path/'local.rpy'
    path.write_bytes(b'owned adapter')
    row = provenance.adapter_record(path, 'vnf_local.rpy')
    assert set(row) == {'source', 'target', 'sha256'}
    assert provenance.valid_adapter_records([row])
    assert not provenance.valid_adapter_records([row, dict(row, target='vnf_LOCAL.rpy')])
    assert not provenance.valid_adapter_records([dict(row, source='bad\npath')])


def test_receipt_provenance_cannot_bypass_installed_hash_check(tmp_path):
    config = copy.deepcopy(_MOD_CONFIG)
    root, install = _make_install_root(tmp_path, config=config)
    assert cli.cmd_install_shim(_install_args('mygame', root), FakeClientState()) == 0
    path = install/'game'/lib.INSTALL_RECEIPT_NAME
    receipt = json.loads(path.read_text())
    receipt['adapter_sources'][0]['sha256'] = '0'*64
    path.write_text(json.dumps(receipt))
    (install/'game/vnf_thing.rpy').write_text('changed')
    assert not lib.shim_status('mygame', str(root))['ok']
