"""Native skip command admission and truthful delayed menu transitions."""
from types import SimpleNamespace as NS
import pytest
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('sensitive', [False, True])
def test_skip_uses_native_default_and_honors_sensitivity(sensitive):
    calls = []
    action = NS(get_sensitive=lambda: sensitive)
    ns = load_shim_functions('_vnf_cmd_skip_toggle', '_vnf_skip_refusal', namespace={
        'renpy': NS(config=NS(skipping=None, allow_skipping=False, layers=[], top_layers=[]),
                    exports=NS(scene_lists=lambda: NS(layers={}))), 'Skip': lambda: action,
        '_vnf_queue_native_command': lambda *args, **kw: calls.append((args, kw))})
    result = ns['_vnf_cmd_skip_toggle']('skip_toggle', {'nonce': 'skip'})
    if sensitive:
        assert calls == [(('skip_toggle', {'nonce': 'skip'}, action), {'kind': 'skip'})]
    else:
        assert calls == [] and result['reason'] == 'skipping_disabled_by_game'
    assert ns['renpy'].config.skipping is None  # Only the native action may change it.


@pytest.mark.parametrize('allow,store_skip,main,seen,unseen,reason', [
    (False, True, False, False, False, 'skipping_disabled_by_game'),
    (True, False, False, False, False, 'skipping_disabled_by_game'),
    (True, True, True, False, False, 'skipping_main_menu'),
    (True, True, False, False, False, 'skip_unseen_text'),
    (True, True, False, True, False, 'skipping_unavailable'),
])
def test_skip_refusal_reports_the_failed_native_predicate(allow, store_skip, main, seen, unseen, reason):
    renpy = NS(config=NS(allow_skipping=allow),
        store=NS(_skipping=store_skip, main_menu=main, _preferences=NS(skip_unseen=unseen)),
        game=NS(context=lambda: NS(seen_current=lambda _: seen)))
    ns = load_shim_functions('_vnf_skip_refusal', namespace={'renpy': renpy})
    assert ns['_vnf_skip_refusal'](NS(get_sensitive=lambda: False))['reason'] == reason


def test_menu_skip_reports_pending_mode_instead_of_claiming_off():
    events = []
    pending = dict(name='skip_toggle', kind='skip', skip_target=True, nonce=None)
    ns = load_shim_functions('_vnf_finish_native_command', namespace={
        '_vnf_runtime': NS(native_command_pending=pending),
        'renpy': NS(config=NS(skipping=None)), '_vnf_receipt': lambda **kw: kw,
        '_vnf_client': NS(push_event_sync=events.append)})
    ns['_vnf_finish_native_command'](True)
    assert events[0]['success'] is True and events[0]['skipping_pending'] is True
    assert 'skipping' not in events[0] and events[0]['causal_boundary'] is True
