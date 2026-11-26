"""Evidence at callback entry, lost grabs, and source-pin normalization."""
from types import SimpleNamespace as NS
import hashlib
import pytest
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('name', ['dragged', 'dropped', 'dragging'])
@pytest.mark.parametrize('raises', [False, True])
def test_callback_can_retire_before_return_without_losing_release_evidence(name, raises):
    seen = []
    def callback(*args):
        # This is the exact boundary at which disable/load can retire input.
        seen.append((operation['released'], len(operation['callbacks'])))
        if raises:
            raise ValueError('callback ended')
        return 'done'
    source, target = NS(), NS()
    setattr(target if name == 'dropped' else source, name, callback)
    operation = dict(dispatching=True, source=source, computed_target=target,
        pending={'type': 3 if name != 'dragging' else 2}, released=False,
        callbacks=[], callback_status='complete', source_control_id='source',
        computed_target_control_id='target')
    runtime = NS(drag_operation=operation, drag_pygame=NS(MOUSEBUTTONUP=3),
                 drag_originals={'run': lambda action, *a, **kw: action(*a, **kw)})
    ns = load_shim_functions('_vnf_drag_observe_run', namespace={
        '_vnf_runtime': runtime, '_vnf_drag_return_value': lambda value: {'value': value}})
    args = (target, [source]) if name == 'dropped' else ([source], target) if name == 'dragged' else ([source],)
    if raises:
        with pytest.raises(ValueError): ns['_vnf_drag_observe_run'](callback, *args)
    else:
        assert ns['_vnf_drag_observe_run'](callback, *args) == 'done'
    assert seen == [(name != 'dragging', 1)]
    assert operation['callbacks'][0]['status'] == ('raised' if raises else 'returned')


def test_missing_grab_is_not_attributed_to_another_pointer():
    grab = [None]
    ns = load_shim_functions('_vnf_drag_grab_loss_reason', namespace={
        'renpy': NS(display=NS(focus=NS(get_grab=lambda: grab[0])))})
    assert ns['_vnf_drag_grab_loss_reason']() == 'drag_grab_lost'
    grab[0] = object()
    assert ns['_vnf_drag_grab_loss_reason']() == 'pointer_taken_over'


def test_source_pins_accept_checkout_line_endings_but_not_changed_code():
    ns = load_shim_functions('_vnf_drag_source_hash')
    source = b'def event():\n    return 1\n'
    expected = hashlib.sha256(source).hexdigest()
    for raw in (source, source.replace(b'\n', b'\r\n')):
        assert ns['_vnf_drag_source_hash'](raw) == expected
    assert ns['_vnf_drag_source_hash'](source.replace(b'1', b'2')) != expected
