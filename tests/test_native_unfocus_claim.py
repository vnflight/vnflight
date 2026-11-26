"""Native SDK unfocus consumes a shim hover claim even between periodic ticks."""
import pytest

from test_legacy_transport_workers import add_production
from test_target_hover_activation import RECORDS, setup


def fixture(version):
    p = setup(version)
    ns = p.ns
    add_production(ns, '_vnf_native_unfocus_claim', '_vnf_button_unfocus')
    base = type(p.owner.child)

    class Base(base):
        def focus(self, default=False): pass
        def unfocus(self, default=False): pass
        def set_transform_event(self, event): pass

    env = dict(run=ns['renpy'].display.behavior.run,
               run_unhovered=ns['renpy'].display.behavior.run_unhovered)
    exec(RECORDS[version]['focus']['source'], env)
    exec(RECORDS[version]['unfocus']['source'], env)
    button_type = type('Button', (Base,), dict(focus=env['focus'], unfocus=env['unfocus']))
    env['Button'] = button_type
    widget = button_type.__new__(button_type)
    widget.__dict__.update(p.owner.child.__dict__)
    widget.role = ''
    widget.child.set_transform_event = lambda event: None
    p.owner.child = widget
    p.owner.children = [widget]
    calls = []
    widget.unhovered = lambda: calls.append('unhover')
    ns['_vnf_original_button_unfocus'] = button_type.unfocus
    button_type.unfocus = ns['_vnf_button_unfocus']
    p.queue()
    ns['_vnf_execute_native_action_once']()
    p.frame()
    ns['_vnf_execute_native_action_once']()
    return p, widget, calls, ns['_vnf_runtime'].target_hover_claim


@pytest.mark.parametrize('version', list(RECORDS))
def test_native_unfocus_owns_callback_and_later_shim_release_is_inert(version):
    p, widget, calls, stage = fixture(version)
    def passover():
        widget.focus()
        widget.unfocus()
    p.ns['_vnf_run_button_action'](passover, p.owner)
    assert calls == ['unhover'] and stage['released']
    assert p.ns['_vnf_runtime'].target_hover_claim is None
    p.ns['_vnf_release_target_hover'](stage)
    assert calls == ['unhover']


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('mode', ['disabled', 'default', 'foreign_widget', 'foreign_context', 'foreign_owner', 'dispatch_owner'])
def test_unrelated_native_unfocus_does_not_take_claim(version, mode):
    p, widget, calls, stage = fixture(version)
    kwargs = {}
    if mode == 'disabled': p.ns['vnf_player'].enabled = False
    elif mode == 'default': kwargs = {'default': True}
    elif mode == 'foreign_widget':
        other = type(widget).__new__(type(widget))
        other.__dict__.update(widget.__dict__)
        widget = other
    elif mode == 'foreign_context': p.e.p.contexts[-1].current = 'new-story'
    elif mode == 'foreign_owner': p.e.layers['screens'].clear()
    p.ns['_vnf_run_button_action'](lambda: widget.unfocus(**kwargs),
                                  p.poller if mode == 'dispatch_owner' else p.owner)
    assert stage.get('released') is not True
    assert p.ns['_vnf_runtime'].target_hover_claim is stage
    assert calls == ([] if mode == 'default' else ['unhover'])


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('kind', ['pending', 'rebuilt'])
def test_native_unfocus_matches_pending_stage_or_same_native_focus_name(version, kind):
    p, widget, calls, stage = fixture(version)
    if kind == 'pending':
        p.ns['_vnf_runtime'].target_hover_claim = None
        p.ns['_vnf_runtime']._vnf_pending_click = {'_target_activation': stage}
    else:
        name = ('owned-screen', 'Sword')
        stage['focus_name'] = widget.full_focus_name = name
        rebuilt = type(widget).__new__(type(widget))
        rebuilt.__dict__.update(widget.__dict__)
        widget = rebuilt
    p.ns['_vnf_run_button_action'](widget.unfocus, p.owner)
    assert stage['released'] and calls == ['unhover']
    p.ns['_vnf_release_target_hover'](stage)
    assert calls == ['unhover']


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('base', [Exception, BaseException])
def test_native_callback_exception_passes_through_and_cannot_be_replayed(version, base):
    p, widget, calls, stage = fixture(version)
    original = type('NativeControl', (base,), {})('unfocus')
    def fail():
        calls.append('unhover')
        raise original
    widget.unhovered = fail
    with pytest.raises(type(original)) as caught:
        p.ns['_vnf_run_button_action'](widget.unfocus, p.owner)
    assert caught.value is original and stage['released']
    p.ns['_vnf_release_target_hover'](stage)
    assert calls == ['unhover']


@pytest.mark.parametrize('args,kwargs', [((), {}), ((True,), {}), ((), {'default': False}),
                                      ((True, False), {}), ((), {'foreign': object()})])
def test_disabled_wrapper_forwards_arguments_and_return_unchanged(args, kwargs):
    p, widget, calls, stage = fixture('7.5.2')
    p.ns['vnf_player'].enabled = False
    received = []
    sentinel = object()
    def original(*a, **kw):
        received.append((a, kw))
        return sentinel
    p.ns['_vnf_original_button_unfocus'] = original
    assert widget.unfocus(*args, **kwargs) is sentinel
    assert received == [((widget,) + args, kwargs)]
    assert stage.get('released') is not True and calls == []
