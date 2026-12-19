"""The shim's wire encoder repairs lone surrogates instead of dropping the event.

Ren'Py 7.4/7.5's Python 2 decodes localized OS error bytes with surrogateescape,
so `_vnf_text(WindowsError)` carries lone surrogates into save receipts.
"""
import json

import pytest

from test_shim_static import load_shim_functions


@pytest.fixture(scope="module")
def shim():
    return load_shim_functions(
        "_vnf_stringify", "_vnf_text", "_vnf_is_mapping", "_vnf_is_list", "_vnf_is_sequence",
        "_vnf_validate_json_strings", "_vnf_validate_wire_json", "_vnf_repair_wire_surrogates",
        "_vnf_encode_wire",
        namespace=dict(_vnf_json_module=json, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
                       basestring=str))


@pytest.mark.parametrize("value, expected", [
    ("Gro\udcdfe", "Gro�e"),                 # lone low (surrogateescape)
    ("a\ud83d", "a�"),                               # lone high at the end
    ("\ud83d😀", "�\U0001f600"),           # high, then a valid pair
    ("\ud83d\n\ude00", "�\n�"),                 # pair split by another escape
    ("\U0001f600 ok", "\U0001f600 ok"),                   # valid pair unchanged
    ("\\udc80 literal", "\\udc80 literal"),               # escaped backslash, not an escape
    ("\\\udc80", "\\�"),                             # escaped backslash, then a lone low
    ("plain", "plain"),
])
def test_lone_surrogates_become_replacement_characters(shim, value, expected):
    wire = shim["_vnf_encode_wire"]({"error": value, value: 1})
    decoded = json.loads(wire.decode("utf-8"))
    assert decoded == {"error": expected, expected: 1}


def test_custom_object_text_is_repaired_too(shim):
    class Err(object):
        def __str__(self):
            return "x\udce6y"
    assert json.loads(shim["_vnf_encode_wire"]({"e": Err()}).decode("utf-8")) == {"e": "x�y"}


def test_keys_merged_by_repair_are_refused(shim):
    with pytest.raises(ValueError, match="merge entries"):
        shim["_vnf_encode_wire"]({"files": {"a\udc81.save": 1, "a\udc82.save": 2}})


def test_control_text_is_repaired_before_identity():
    ns = load_shim_functions("_vnf_stringify", "_vnf_text", "_vnf_wire_row",
                             namespace=dict(_VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
                                            basestring=str))
    row = ns["_vnf_wire_row"]({"label": "Gro\udcdfe", "screen": "inventory",
                               "aliases": ["x\ud83d"], "id": "inventory:Gro\udcdfe"})
    assert row["label"] == "Gro\ufffde" and row["id"] == "inventory:Gro\ufffde"
    assert row["aliases"] == ["x\ufffd"]
    assert ns["_vnf_text"]("\U0001f600 \ud83d\ude00") == "\U0001f600 \U0001f600"


def test_wide_unicode_validator_rejects_literal_surrogates(shim):
    with pytest.raises(ValueError):
        shim["_vnf_validate_json_strings"]("\ud83d\ude00")
    assert shim["_vnf_text"]("\ud83d\ude00").encode() == "\U0001f600".encode()
