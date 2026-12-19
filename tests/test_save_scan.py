import os
import sys
import json
import zipfile
import pickle
import re
import types
from argparse import Namespace
from pathlib import Path

import pytest

sys.path.insert(
    0,
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"),
)

from vnflight import cli
from vnflight.handlers import HandlerContext, handle_save_scan
from vnflight import save_scan


def class_reference_pickle(monkeypatch, class_name, protocol):
    """Synthetic references only: no game classes or player saves are loaded."""
    store = types.ModuleType('store')
    cls = type(class_name, (), {'__module__': 'store'})
    setattr(store, class_name, cls)
    monkeypatch.setitem(sys.modules, 'store', store)
    return pickle.dumps({'player_settings': cls()}, protocol=protocol)


def test_known_class_signatures_cover_owned_shim_declarations():
    shim = (Path(__file__).resolve().parents[1] / 'vnflight.rpy').read_text(encoding='utf-8')
    names = set(re.findall(r'^    class ((?:_VNF|VNF)\w+)\(', shim, re.MULTILINE))
    # Retired shim classes must remain detectable in historical saves.
    assert names <= set(save_scan.SAVE_SCAN_SHIM_CLASSES)
    assert all(save_scan.classify_save_scan_pattern(name) == 'current'
               for name in save_scan.SAVE_SCAN_SHIM_CLASSES)


@pytest.mark.parametrize('class_name', save_scan.SAVE_SCAN_SHIM_CLASSES)
@pytest.mark.parametrize('protocol', [2, 4])
@pytest.mark.parametrize('zipped', [False, True])
def test_known_class_references_are_detected_without_loading_pickle(tmp_path, monkeypatch, class_name, protocol, zipped):
    blob = class_reference_pickle(monkeypatch, class_name, protocol)
    def forbidden(*args, **kwargs):
        raise AssertionError('Scanner must never unpickle save data')
    monkeypatch.setattr(pickle, 'load', forbidden)
    monkeypatch.setattr(pickle, 'loads', forbidden)
    path = tmp_path / 'synthetic.save'
    if zipped:
        with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('json', '{}')
            archive.writestr('log', blob)
    else:
        path.write_bytes(blob)
    before = path.read_bytes()
    result = save_scan.scan_save_file(path)
    assert path.read_bytes() == before
    assert result['risk'] == 'possible_shim_reference'
    assert result['categories'] == ['current']
    assert result['matches'] == [dict(entry='log' if zipped else '<raw>',
        pattern=class_name, category='current', count=1,
        snippets=result['matches'][0]['snippets'])]
    assert class_name in result['matches'][0]['snippets'][0]


@pytest.mark.parametrize('class_name', ['PlayerConfig', 'BridgeClient', 'RequestState',
                                      'VNFQuest', '_VNFGameSettings'])
@pytest.mark.parametrize('protocol', [2, 4])
def test_ordinary_game_class_references_do_not_trigger_new_patterns(tmp_path, monkeypatch, class_name, protocol):
    path = tmp_path / 'ordinary.save'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('log', class_reference_pickle(monkeypatch, class_name, protocol))
    result = save_scan.scan_save_file(path)
    assert result['risk'] == 'none'
    assert result['matches'] == []
    assert 'best-effort byte scan, not proof' in save_scan.format_save_scan_results(tmp_path, [result])


@pytest.mark.parametrize('json_output', [False, True])
def test_public_cli_reports_class_only_zip_and_counts_files_once(tmp_path, monkeypatch, capsys, json_output):
    monkeypatch.setattr(cli, 'default_state_dir', lambda: str(tmp_path / 'client-state'))
    path = tmp_path / 'class-only.save'
    with zipfile.ZipFile(path, 'w') as archive:
        for name in ('VNFPlayerConfig', '_VNFRequestState', 'VNFBridgeClient'):
            archive.writestr(name, class_reference_pickle(monkeypatch, name, 4))
    nested = tmp_path / 'nested'
    nested.mkdir()
    (nested / 'unrequested.save').write_bytes(b'vnflight')
    monkeypatch.setattr(sys, 'argv', ['vnflight', 'save-scan', str(tmp_path)] + (['--json'] if json_output else []))
    assert cli.main() == 0
    out = capsys.readouterr().out
    if json_output:
        result = json.loads(out)
        assert result['count'] == result['possible_shim_coupled'] == result['current_vnflight'] == 1
        assert result['recursive'] is False
        assert len(result['results'][0]['matches']) == 3
    else:
        assert 'Scanned 1 save file(s)' in out
        assert 'current vnflight/vnf=1' in out
        assert 'VNFPlayerConfig (current)' in out
        assert 'Treat matches as warnings.' in out


def test_current_runtime_module_signature_is_still_detected():
    matches = save_scan.scan_save_bytes(b'_vnflight_runtime', entry='log')
    assert any(m['pattern'] == 'vnflight' and m['category'] == 'current' for m in matches)


def test_scan_save_file_finds_vnflight_tokens_in_zip_member(tmp_path):
    save = tmp_path / "slot-LT1.save"
    with zipfile.ZipFile(save, "w") as zf:
        zf.writestr("json", "{}")
        zf.writestr("log", b"store.vnf_player references vnflight runtime")

    result = save_scan.scan_save_file(save)

    assert result["risk"] == "possible_shim_reference"
    assert {m["pattern"] for m in result["matches"]} >= {"vnflight", "vnf_"}
    assert {m["category"] for m in result["matches"]} == {"current"}
    assert result["categories"] == ["current"]
    assert {m["entry"] for m in result["matches"]} == {"log"}


def test_scan_save_file_reports_clean_zip_save(tmp_path):
    save = tmp_path / "clean-LT1.save"
    with zipfile.ZipFile(save, "w") as zf:
        zf.writestr("json", '{"_save_name": "Clean"}')
        zf.writestr("log", b"store.player_health")

    result = save_scan.scan_save_file(save)

    assert result["risk"] == "none"
    assert result["matches"] == []


def test_scan_save_file_finds_raw_save_tokens(tmp_path):
    save = tmp_path / "raw.save"
    save.write_bytes(b"pickle-ish data with llm_player state")

    result = save_scan.scan_save_file(save)

    assert result["risk"] == "possible_shim_reference"
    assert any(m["pattern"] == "llm_" for m in result["matches"])
    assert "legacy" in result["categories"]


def test_save_scan_summary_counts_categories_per_save(tmp_path):
    current = tmp_path / "current.save"
    legacy = tmp_path / "legacy.save"
    mixed = tmp_path / "mixed.save"
    current.write_bytes(b"vnflight and vnf_player")
    legacy.write_bytes(b"llm_player old state")
    mixed.write_bytes(b"vnf_player plus llm_player")

    results = [save_scan.scan_save_file(p) for p in [current, legacy, mixed]]
    summary = save_scan.summarize_save_scan_results(results)

    assert summary["count"] == 3
    assert summary["possible_shim_coupled"] == 3
    assert summary["current_vnflight"] == 2
    assert summary["legacy_llm"] == 2
    assert summary["other"] == 0


def test_scan_save_file_skips_oversized_raw_saves(tmp_path, monkeypatch):
    save = tmp_path / "large.save"
    save.write_bytes(b"llm_player state hidden behind a raw size limit")
    monkeypatch.setattr(save_scan, "SAVE_SCAN_RAW_LIMIT", 8)

    result = save_scan.scan_save_file(save)

    # Skipped, so not known to be clean.
    assert result["risk"] == "incomplete"
    assert result["matches"] == []
    assert "skipped <raw>" in result["warnings"][0]


def test_cmd_save_scan_prints_warning_summary(tmp_path, capsys):
    save = tmp_path / "slot-LT1.save"
    with zipfile.ZipFile(save, "w") as zf:
        zf.writestr("log", b"store.vnf_player")

    args = Namespace(path=str(tmp_path), recursive=False, json=False)

    assert cli.cmd_save_scan(args, object()) == 0
    out = capsys.readouterr().out
    assert "Scanned 1 save file(s)" in out
    assert "Possible shim-coupled saves: 1" in out
    assert "current vnflight/vnf=1" in out
    assert "slot-LT1.save" in out
    assert "vnf_ (current)" in out


def test_cmd_save_scan_json_includes_category_summary(tmp_path, capsys):
    current = tmp_path / "current.save"
    legacy = tmp_path / "legacy.save"
    current.write_bytes(b"vnflight and vnf_player")
    legacy.write_bytes(b"llm_player old state")

    args = Namespace(path=str(tmp_path), recursive=False, json=True)

    assert cli.cmd_save_scan(args, object()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 2
    assert data["possible_shim_coupled"] == 2
    assert data["errors"] == 0
    assert data["current_vnflight"] == 1
    assert data["legacy_llm"] == 1
    assert data["other"] == 0
    assert len(data["results"]) == 2


def test_handle_save_scan_reuses_scanner_for_mcp(tmp_path):
    save = tmp_path / "slot-LT1.save"
    with zipfile.ZipFile(save, "w") as zf:
        zf.writestr("log", b"store.vnf_player")

    result = handle_save_scan(
        HandlerContext(client=object()),
        {"path": str(tmp_path)},
    )

    assert result["count"] == 1
    assert result["possible_shim_coupled"] == 1
    assert result["current_vnflight"] == 1
    assert result["legacy_llm"] == 0
    assert result["errors"] == 0


def test_handle_save_scan_ignores_non_save_files_for_mcp(tmp_path):
    secret = tmp_path / "notes.txt"
    secret.write_text("contains llm_player but is not a Ren'Py save")

    result = handle_save_scan(
        HandlerContext(client=object()),
        {"path": str(secret)},
    )

    assert result["count"] == 0
    assert result["possible_shim_coupled"] == 0
    assert result["results"] == []


def test_iter_save_files_recursive_flag(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    root_save = tmp_path / "root.save"
    nested_save = nested / "nested.save"
    root_save.write_bytes(b"")
    nested_save.write_bytes(b"")

    assert save_scan.iter_save_files(tmp_path, recursive=False) == [root_save]
    assert save_scan.iter_save_files(tmp_path, recursive=True) == [nested_save, root_save]


def test_iter_save_files_ignores_non_save_file_paths(tmp_path):
    note = tmp_path / "note.txt"
    upper = tmp_path / "slot.SAVE"
    note.write_bytes(b"llm_player")
    upper.write_bytes(b"")

    assert save_scan.iter_save_files(note, recursive=False) == []
    assert save_scan.iter_save_files(tmp_path, recursive=False) == [upper]


def test_zip_without_its_directory_is_an_incomplete_scan(tmp_path, capsys):
    sample = tmp_path / "sample.save"
    with zipfile.ZipFile(sample, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("log", b"owned save fixture: _VNFRequestState")
    args = Namespace(path=str(sample), recursive=False, json=True, quiet=False)

    def read():
        code = cli.cmd_save_scan(args, None)
        data = json.loads(capsys.readouterr().out)
        return code, data["results"][0], data.get("incomplete", False)

    code, row, incomplete = read()
    assert code == 0 and row["risk"] == "possible_shim_reference" and not incomplete
    # Only the central directory is lost; the compressed entry remains.
    raw = sample.read_bytes()
    sample.write_bytes(raw[:raw.index(zipfile.stringCentralDir)])
    code, row, incomplete = read()
    assert code == 1 and incomplete
    assert row["complete"] is False and row["risk"] == "incomplete"
    assert any("ZIP" in warning for warning in row["warnings"])


def test_raw_legacy_save_still_scans_complete(tmp_path):
    sample = tmp_path / "legacy.save"
    sample.write_bytes(b"\x80\x02 plain pickle bytes")
    row = save_scan.scan_save_file(sample)
    assert row["complete"] is True and row["risk"] == "none"



def test_a_zip_entry_larger_than_its_directory_claims_is_read_only_to_the_limit(tmp_path, monkeypatch):
    import struct
    import zipfile
    from vnflight import save_scan
    monkeypatch.setattr(save_scan, "SAVE_SCAN_ENTRY_LIMIT", 4096)
    path = tmp_path / "understated.save"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("log", b"\0" * (1024 * 1024))
    blob = bytearray(path.read_bytes())
    # The directory and local header understate the entry as 1000 bytes.
    struct.pack_into("<I", blob, blob.rfind(b"PK\x01\x02") + 24, 1000)
    struct.pack_into("<I", blob, blob.find(b"PK\x03\x04") + 22, 1000)
    path.write_bytes(bytes(blob))
    reads = []
    original = zipfile.ZipExtFile.read
    monkeypatch.setattr(zipfile.ZipExtFile, "read", lambda self, n=-1: reads.append(n) or original(self, n))
    save_scan.scan_save_file(path)
    assert reads and all(0 <= n <= 4097 for n in reads)
