"""Credential replacement must establish privacy before writing secrets."""
from pathlib import Path

import pytest

from vnflight import credentials as c
from test_credentials import binding
from test_private_launch_file_mode import assert_private


def write(path, kind):
    if kind == "session":
        c.update_session(path, lambda value: None, initial=c.new_session(binding()))
    else:
        c.write_private_document(path, {"token": "test-secret"})


@pytest.mark.parametrize("kind", ["session", "operator"])
def test_replacement_file_is_protected_before_content(tmp_path, monkeypatch, kind):
    target = tmp_path / (kind + ".json")
    restricted = []
    original = c.restrict_private_file
    def restrict(path):
        assert Path(path).read_bytes() == b""
        original(path)
        assert_private(Path(path))
        restricted.append(path)
    monkeypatch.setattr(c, "restrict_private_file", restrict)
    write(target, kind)
    write(target, kind)
    assert len(restricted) == 2
    assert_private(target)


@pytest.mark.parametrize("kind", ["session", "operator"])
def test_privacy_failure_preserves_original_and_leaves_no_temp(tmp_path, monkeypatch, kind):
    target = tmp_path / (kind + ".json")
    write(target, kind)
    original = target.read_bytes()
    def refused(path):
        assert Path(path).read_bytes() == b""
        raise PermissionError("ACL refused")
    monkeypatch.setattr(c, "restrict_private_file", refused)
    with pytest.raises(PermissionError, match="ACL refused"):
        write(target, kind)
    assert target.read_bytes() == original
    assert set(p.name for p in tmp_path.iterdir()) == {
        target.name, target.name + ".lock", '.credential-admission.lock'}
