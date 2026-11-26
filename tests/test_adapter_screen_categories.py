"""An unrelated game's controls cannot inherit another game's screen policy."""
import ast

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


def classifier():
    ns = load_shim_functions('_vnf_categorize_action')
    constants = {'_VNF_SCREEN_CATEGORIES', '_VNF_NAV_ACTIONS',
                 '_VNF_QUICK_FILE_ACTIONS', '_VNF_FILE_SLOT_SCREENS'}
    nodes = [node for node in parse_shim_python().body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id in constants
                     for target in node.targets)]
    assert len(nodes) == len(constants)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<real-screen-categories>', 'exec'), ns)
    return ns['_vnf_categorize_action']


@pytest.mark.parametrize('screen', ['doubleimage', 'doubleimage2', 'tutorialtooltips',
                                    'characterstatus', 'shopscreen', 'my_shopscreen_widget',
                                    'achievements', 'notifyimage', 'mundanejob'])
def test_game_specific_screen_names_do_not_hide_or_reclassify_other_games(screen):
    categorize = classifier()
    assert categorize(dict(source='button', screen=screen, actions=['SetField'])) == 'other'
    assert categorize(dict(source='button', screen=screen, actions=['Return'])) == 'choice'


def test_generic_categories_and_adapter_overrides_remain_available():
    categorize = classifier()
    assert categorize(dict(source='button', screen='hud', actions=['NullAction'])) == 'info'
    assert categorize(dict(source='button', screen='custom', actions=['SetField'],
                           _interaction_type='shop')) == 'shop'


@pytest.mark.parametrize('screen', ['doubleimage', 'doubleimage2', 'tutorialtooltips', 'characterstatus',
                                    'achievements', 'notifyimage', 'mundanejob'])
def test_format_layer_does_not_reclassify_adapter_owned_screen_names(screen):
    """One adapter owns these names; another game's live button stays a control."""
    from vnflight.format import _categorize_button
    assert _categorize_button(dict(label='Unlock gallery', screen=screen, actions=['Return'])) not in (None, 'info')
