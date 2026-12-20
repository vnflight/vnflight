"""CLI hints quote an artifact path that contains spaces."""
import os
from pathlib import Path
import shlex

from vnflight import lib


class _OsNamed:
    """lib's view of ``os`` under another platform name; the real module stays untouched."""

    def __init__(self, name):
        self.name = name

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_hint_quotes_a_path_with_spaces(monkeypatch, tmp_path):
    artifact = (tmp_path / "My Games" / "vnflight.py")
    monkeypatch.setattr(lib, "_single_file_artifact", lambda: artifact)
    monkeypatch.chdir(tmp_path)
    hint = lib.cli_command_hint()
    assert hint in ('python "My Games/vnflight.py"', "python3 'My Games/vnflight.py'")
    assert (shlex.split(hint, posix=os.name != "nt")[1].strip('"') == "My Games/vnflight.py")


def test_plain_path_stays_unquoted(monkeypatch, tmp_path):
    monkeypatch.setattr(lib, "_single_file_artifact", lambda: tmp_path / "vnflight.py")
    monkeypatch.chdir(tmp_path)
    assert lib.cli_command_hint() == ("python vnflight.py" if os.name == "nt" else "python3 vnflight.py")


def test_windows_hint_quotes_shell_metacharacters(monkeypatch, tmp_path):
    monkeypatch.setattr(lib, 'os', _OsNamed('nt'))
    monkeypatch.setattr(lib, '_single_file_artifact', lambda: tmp_path / 'R&D' / 'vnflight.py')
    monkeypatch.chdir(tmp_path)
    assert lib.cli_command_hint() == 'python "R&D/vnflight.py"'


def test_windows_hint_uses_literal_quotes_for_powershell_expansions(monkeypatch, tmp_path):
    monkeypatch.setattr(lib, 'os', _OsNamed('nt'))
    monkeypatch.chdir(tmp_path)
    for folder in ('pay$day', 'a`tb'):
        monkeypatch.setattr(lib, '_single_file_artifact', lambda folder=folder: tmp_path / folder / 'vnflight.py')
        assert lib.cli_command_hint() == "python '" + folder + "/vnflight.py'"


def test_absolute_hint_uses_forward_slashes(monkeypatch, tmp_path):
    elsewhere = tmp_path / 'release' / 'vnflight.py'
    (tmp_path / 'work').mkdir()
    monkeypatch.setattr(lib, '_single_file_artifact', lambda: elsewhere)
    monkeypatch.chdir(tmp_path / 'work')
    hint = lib.cli_command_hint()
    assert '\\' not in hint and elsewhere.as_posix() in hint


def test_a_named_launcher_replaces_the_script_path(monkeypatch, tmp_path):
    monkeypatch.setattr(lib, '_single_file_artifact', lambda: tmp_path / 'vnflight.py')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('VNFLIGHT_COMMAND', 'vnflight')
    assert lib.cli_command_hint() == 'vnflight'
    monkeypatch.setenv('VNFLIGHT_COMMAND', '  ')
    assert lib.cli_command_hint() == ("python vnflight.py" if os.name == "nt" else "python3 vnflight.py")
