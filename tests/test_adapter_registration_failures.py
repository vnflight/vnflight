"""Invalid public declarations cannot crash init or poison later registration."""
import ast
import copy
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


CALLBACK = lambda *args: None
CASES = [
    ('_vnf_register_setting', ('mod_toggle', 'bool'), ('poll_interval', 'bool')),
    ('_vnf_register_setting', ('mod_rate', 'float', 0, 1), ('mod_rate', 'float', 2, 1)),
    ('_vnf_register_setting', ('mod_mode', 'enum', None, None, ['yes']), ('mod_mode', 'enum', None, None, 'yes')),
    ('_vnf_set_progress_graph', ({'owned': {}},), ({'bad': []},)),
    ('_vnf_add_progress_node', ('owned',), ('bad', None, 'not-a-list')),
    ('_vnf_add_progress_checker', (CALLBACK,), (None,)),
    ('_vnf_set_progress_interpreter', (CALLBACK,), (17,)),
    ('_vnf_register_label_callback', (CALLBACK,), (None,)),
    ('_vnf_set_screen_display_name', ('owned', 'Owned'), ([], 'Owned')),
    ('_vnf_set_timer_description', ('owned_timeout', 'The question expires'), ('owned_timeout', None)),
    ('_vnf_set_timer_description', ('owned_timeout', 'The question expires'), ('bad', 'x' * 513)),
    ('_vnf_exempt_screen_timers', ('owned_clock', 'The clock only redraws'), ('owned_clock', None)),
    ('_vnf_exempt_screen_timers', ('owned_clock', 'The clock only redraws'), ('x' * 513, 'Too long')),
    ('_vnf_expect_text_after', ('owned_map', 3), ('owned_map', 6)),
    ('_vnf_expect_text_after', (CALLBACK, 2.5), (None, 2.5)),
    ('_vnf_register_overlay_screen', ('owned',), ('bad', 'false')),
    ('_vnf_set_overlay_presentation', ('owned', 'modal'), ('bad', 'typo')),
    ('_vnf_register_menu_screen', ('owned',), ([],)),
    ('_vnf_register_button_category', ('owned', 'Owned'), ('bad', None)),
    ('_vnf_register_button_category', ('owned', 'Owned', False, 'closed'), ('bad', 'Bad', False, 'folded')),
    ('_vnf_set_screen_section_depth', ('owned', 2), ('bad', -1)),
    ('_vnf_register_info_block', ('owned', 'Owned', 'STATS', ['hp']), ('bad', 'Bad', None, None, None, 'never')),
    ('_vnf_register_info_block', ('owned', 'Owned'), ('STATS', 'Stats', None, ['hp'])),
    ('_vnf_add_anomaly_callback', (CALLBACK,), (None,)),
    ('_vnf_add_event_hook', (CALLBACK,), (None,)),
    ('_vnf_add_menu_hook', (CALLBACK,), (None,)),
    ('_vnf_register_start_labels', (['owned'],), ([None],)),
    ('_vnf_add_command_handler', ('owned', CALLBACK), ('bad', CALLBACK, False, 'typo')),
    ('_vnf_add_command_handler', ('owned', CALLBACK), ('bad', None)),
]
for name in ('_vnf_add_screen_transform', '_vnf_add_action_transform',
             '_vnf_add_menu_augmenter', '_vnf_add_alias_provider', '_vnf_add_input_control_transform'):
    CASES.extend((name, (CALLBACK, 10), args) for args in
                 ((None,), (CALLBACK, 'first'), (CALLBACK, float('nan')), (CALLBACK, float('inf'))))

CONTAINERS = ('_vnf_screen_transforms', '_vnf_input_control_transforms', '_vnf_action_transforms', '_vnf_menu_augmenters',
    '_vnf_alias_providers', '_vnf_progress_checkers', '_vnf_progress_graph',
    '_vnf_screen_display_names', '_vnf_timer_descriptions', '_vnf_timer_exempt_screens', '_vnf_text_follows_rules',
    '_vnf_overlay_screens', '_vnf_passive_overlay_screens',
    '_vnf_retained_overlay_screens', '_vnf_modal_overlay_screens', '_vnf_menu_screens',
    '_vnf_button_categories', '_vnf_info_blocks', '_vnf_screen_section_depths', '_vnf_anomaly_callbacks',
    '_vnf_event_hooks', '_vnf_menu_hooks', '_vnf_command_handlers',
    '_vnf_command_causal_boundaries', '_vnf_command_capabilities', '_vnf_config_defaults')


def fixture():
    logs = []
    ns = load_shim_functions(*sorted({row[0] for row in CASES}), namespace={
        '_vnf_runtime': NS(adapter_settings={}, label_callbacks=[], _vnf_progress_interpreter=None),
        '_vnf_log': logs.append, '_vnf_dump_log_ring': lambda reason: None,
        'vnf_player': NS(start_labels=('start',)), '_vnf_config_defaults': {},
        '_VNF_CONTROL_EXCEPTIONS': (),
        '_VNF_BUILTIN_INFO_BLOCKS': ('STATUS', 'STATS', 'INVENTORY'),
        '_VNF_TEXT_FOLLOWS_MAX_SECONDS': 5.0,
    })
    lists = {'_vnf_screen_transforms', '_vnf_input_control_transforms', '_vnf_action_transforms', '_vnf_menu_augmenters',
             '_vnf_alias_providers', '_vnf_progress_checkers', '_vnf_anomaly_callbacks',
             '_vnf_event_hooks', '_vnf_menu_hooks', '_vnf_text_follows_rules'}
    sets = {'_vnf_overlay_screens', '_vnf_passive_overlay_screens', '_vnf_retained_overlay_screens',
            '_vnf_modal_overlay_screens', '_vnf_menu_screens'}
    for name in CONTAINERS:
        ns[name] = [] if name in lists else set() if name in sets else {}
    ns['renpy'].config = NS(label_callbacks=[])
    return ns, logs


def snapshot(ns):
    return copy.deepcopy([*(ns.get(name) for name in CONTAINERS),
        ns['_vnf_runtime'].adapter_settings, ns['_vnf_runtime'].label_callbacks,
        ns['_vnf_runtime']._vnf_progress_interpreter, vars(ns['vnf_player']),
        ns['renpy'].config.label_callbacks])


@pytest.mark.parametrize('name,valid,invalid', CASES)
def test_invalid_declaration_is_contained_and_previous_registrations_survive(name, valid, invalid):
    ns, logs = fixture()
    assert ns[name](*valid) is True, logs
    before = snapshot(ns)
    assert ns[name](*invalid) is False
    assert snapshot(ns) == before
    assert len(logs) == 1
    diagnostic = list(ns['_vnf_runtime'].adapter_hook_failures.values())
    assert diagnostic == [dict(hook='registration', callback=name, reason='ValueError')]
    # A bad adapter cannot prevent a subsequent valid adapter from registering.
    assert ns[name](*valid) is True


@pytest.mark.parametrize('modern', [False, True])
def test_registration_boundary_preserves_engine_control_exit(modern):
    ns, _ = fixture()
    signal_type = type('EngineRestart', (BaseException if modern else Exception,), {})
    ns['_VNF_CONTROL_EXCEPTIONS'] = () if modern else (signal_type,)
    signal = signal_type()
    def register():
        raise signal
    with pytest.raises(signal_type) as caught:
        ns['_vnf_adapter_registration'](register)()
    assert caught.value is signal
    assert not getattr(ns['_vnf_runtime'], 'adapter_hook_failures', {})


def test_public_registration_functions_use_the_same_boundary():
    functions = {node.name: node for node in ast.walk(parse_shim_python())
                 if isinstance(node, ast.FunctionDef)}
    for name in {row[0] for row in CASES}:
        assert any(isinstance(node, ast.Name) and node.id == '_vnf_adapter_registration'
                   for node in functions[name].decorator_list), name


def test_optional_progress_fields_can_be_cleared():
    ns, logs = fixture()
    assert ns['_vnf_set_progress_interpreter'](CALLBACK) is True
    assert ns['_vnf_set_progress_interpreter'](None) is True
    assert ns['_vnf_runtime']._vnf_progress_interpreter is None
    assert ns['_vnf_set_progress_graph']({'owned': {'next': None, 'check': None}}) is True
    assert not logs
