"""Operator settings cross launch boundaries, never ambient env or remote set."""
import pytest

from vnflight import credentials, lib


@pytest.mark.parametrize('strict', [None, False, True])
def test_child_game_policy_is_explicit_and_never_inherited(strict):
    parent = {'VNFLIGHT_STRICT_ACTION_BINDINGS': '1',
              'vnflight_strict_action_bindings': '1', 'PATH': 'unchanged'}
    env = credentials.build_child_env(parent, kind='game', shim_token='owned', game_id='fixture',
        game_launch_id='launch', bridge_url='http://localhost:9500',
        strict_action_bindings=strict)
    assert env['VNFLIGHT_STRICT_ACTION_BINDINGS'] == ('1' if strict else '0')
    assert 'vnflight_strict_action_bindings' not in env
    assert env['PATH'] == 'unchanged'
    assert parent['VNFLIGHT_STRICT_ACTION_BINDINGS'] == '1'


def test_agent_child_does_not_inherit_operator_policy(tmp_path):
    env = credentials.build_child_env({'VNFLIGHT_STRICT_ACTION_BINDINGS': '1'},
        kind='agent', data_dir=tmp_path, session_file=tmp_path/'session.json')
    assert 'VNFLIGHT_STRICT_ACTION_BINDINGS' not in env


@pytest.mark.parametrize('invalid', ['false', 1, {}, []])
def test_invalid_selected_profile_policy_is_rejected(invalid):
    config = {'profiles': {'owned': {'strict_action_bindings': invalid}}}
    with pytest.raises(ValueError, match='must be a boolean'):
        lib.resolve_operator_policy(config, {'default_profile': 'owned'})
    assert lib.resolve_operator_policy(config, {
        'default_profile': 'owned', 'strict_action_bindings': False}) == {
        'strict_action_bindings': False, 'external_links': 'return'}


def test_profile_filter_does_not_mutate_operator_configuration():
    settings = {'strict_action_bindings': True, 'external_links': 'open', 'auto_advance': True,
                'auto_advance_delay': 0.4}
    assert lib.playback_profile_settings(settings) == {
        'auto_advance': True, 'auto_advance_delay': 0.4}
    assert settings['strict_action_bindings'] is True


@pytest.mark.parametrize("policy", ["return", "open"])
def test_external_link_policy_is_operator_only_and_crosses_both_handoffs(policy, tmp_path):
    import json
    config = {"profiles": {"owned": {"external_links": policy}}}
    selected = lib.resolve_operator_policy(config, {"default_profile": "owned"})
    assert selected["external_links"] == policy
    env = credentials.build_child_env({"VNFLIGHT_EXTERNAL_LINKS": "open"},
        kind="game", shim_token="owned", game_id="owned", game_launch_id="owned-launch",
        bridge_url="http://127.0.0.1:8385", **selected)
    assert env["VNFLIGHT_EXTERNAL_LINKS"] == policy
    game = tmp_path / "game"
    game.mkdir()
    target = game / lib.LAUNCH_FILE_NAME
    path, warning = lib._write_launch_payload(game, target, "http://127.0.0.1:8385",
        "owned", None, None, "owned-launch", game_id="owned", **selected)
    assert path and warning is None
    assert json.loads(target.read_text())["external_links"] == policy
    assert lib.playback_profile_settings({"external_links": "open"}) == {}
    assert "external_links" in lib.OPERATOR_SETTING_REASONS


def test_external_link_open_authority_is_not_inherited_or_given_to_an_agent(tmp_path):
    parent = {"VNFLIGHT_EXTERNAL_LINKS": "open", "vnflight_external_links": "open"}
    game = credentials.build_child_env(parent, kind="game", shim_token="owned", game_id="owned",
        game_launch_id="owned-launch", bridge_url="http://127.0.0.1:8385")
    assert game["VNFLIGHT_EXTERNAL_LINKS"] == "return"
    assert "vnflight_external_links" not in game
    agent = credentials.build_child_env(parent, kind="agent", data_dir=tmp_path,
        session_file=tmp_path / "session.json")
    assert not any(key.lower() == "vnflight_external_links" for key in agent)
    with pytest.raises(credentials.CredentialError):
        credentials.build_child_env(parent, kind="agent", data_dir=tmp_path,
            session_file=tmp_path / "session.json", external_links="open")


@pytest.mark.parametrize("invalid", [None, False, 1, "OPEN", "always", {}, []])
def test_external_link_policy_rejects_config_typos(invalid):
    with pytest.raises(ValueError, match="external_links"):
        lib.resolve_operator_policy({}, {"external_links": invalid})


@pytest.mark.parametrize("policy", ["return", "open"])
def test_shim_launch_file_policy_wins_and_remote_set_has_no_authority(tmp_path, monkeypatch, policy):
    from test_shim_static import _launch_file_namespace, load_shim_functions
    from types import SimpleNamespace
    target = tmp_path / "vnflight_launch.json"
    path, error = lib._write_launch_payload(tmp_path, target, "http://localhost:1",
        None, None, None, "owned", external_links=policy)
    assert path and error is None
    monkeypatch.setenv("VNFLIGHT_ENABLED", "1")
    monkeypatch.setenv("VNFLIGHT_EXTERNAL_LINKS", "return" if policy == "open" else "open")
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns["VNFPlayerConfig"]().external_links == policy
    ns = load_shim_functions("_vnf_set_config_key",
        namespace={"vnf_player": SimpleNamespace(external_links=policy)})
    with pytest.raises((ValueError, KeyError)):
        ns["_vnf_set_config_key"]("external_links", "open")
    assert ns["vnf_player"].external_links == policy
