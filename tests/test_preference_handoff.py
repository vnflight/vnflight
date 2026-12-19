"""An agent setting made after a player edit outlasts a temporary feature."""
import pytest

from test_preference_ledger import preference_session


@pytest.mark.parametrize("feature", ["fast_forward", "turbo"])
@pytest.mark.parametrize("edit_during_feature", [False, True])
def test_agent_speed_set_after_player_edit_survives_release(feature, edit_during_feature):
    ns, prefs, _ = preference_session()
    set_option = ns["_vnf_set_config_key"]
    set_option("text_cps", 45)
    if not edit_during_feature:
        prefs.text_cps = 60
    set_option(feature, True)
    if edit_during_feature:
        prefs.text_cps = 60
    set_option("text_cps", 50)
    set_option(feature, False)
    ns["_vnf_refresh_dialogue_advance_preferences"]()
    assert prefs.text_cps == 50
