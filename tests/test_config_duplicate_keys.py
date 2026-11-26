"""Duplicate keys in vnflight.json are an error, not last-wins."""
from vnflight.lib import _load_config_with_error


def test_duplicate_keys_are_reported(tmp_path):
    (tmp_path / "vnflight.json").write_text(
        '{"games": {}, "strict_action_bindings": true, "strict_action_bindings": false}', encoding="utf-8")
    config, error = _load_config_with_error(str(tmp_path))
    assert config is None
    assert "duplicate key 'strict_action_bindings'" in error


def test_nested_duplicate_game_entry_is_reported(tmp_path):
    (tmp_path / "vnflight.json").write_text(
        '{"games": {"g": {"path": "a"}, "g": {"path": "b"}}}', encoding="utf-8")
    config, error = _load_config_with_error(str(tmp_path))
    assert config is None and "duplicate key 'g'" in error


def test_repeated_comment_keys_are_allowed(tmp_path):
    (tmp_path / "vnflight.json").write_text(
        '{"_comment": "a", "games": {}, "_comment": "b"}', encoding="utf-8")
    config, error = _load_config_with_error(str(tmp_path))
    assert error is None and config["games"] == {}


def test_a_profile_named_default_is_rejected(tmp_path):
    """set_profile("default") restores engine defaults; a profile of that name never applies."""
    (tmp_path / "vnflight.json").write_text(
        '{"games": {}, "profiles": {"default": {"auto_advance": true}}}', encoding="utf-8")
    config, error = _load_config_with_error(str(tmp_path))
    assert config is None and "profiles.default is reserved" in error
