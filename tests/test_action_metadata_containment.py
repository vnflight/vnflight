"""Optional action descriptions cannot erase unrelated visible controls."""
import ast
import copy
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from screen_snapshot_helpers import snapshot_pipeline, Container, Button
from test_visible_action_scrape import shim, scrape
from test_shim_static import shim_nodes
from vnflight.format import build_state_data, format_state_text


FIELDS = ('property', 'field', 'variable', 'screen', 'value', 'label')


class Function:
    def __call__(self):
        raise AssertionError('Metadata capture must not execute actions')


def hostile(attribute, error=RuntimeError, formatting=False):
    class BadValue:
        def __format__(self, spec):
            raise error('owned formatting failure')
    def read(self):
        if formatting:
            return BadValue()
        raise error('owned getter failure')
    return type('HostileAction', (Function,), {attribute: property(read)})()


def fixture(focus=False):
    f = snapshot_pipeline()
    logs = []
    f.ns['_vnf_log'] = logs.append
    # The shared fixture layers extracted functions from copied namespaces.
    # Compile the actual helper into this producer's current engine boundary.
    exec(compile(ast.Module(body=shim_nodes('_vnf_action_metadata_detail', '_vnf_get_focus_screen_name'),
                            type_ignores=[]), '<actual metadata helper>', 'exec'), f.ns)
    f.ns['_vnf_walk_screen'].__globals__['_vnf_action_metadata_detail'] = f.ns['_vnf_action_metadata_detail']
    if focus:
        f.ns['_vnf_is_generic_game_menu_showing'] = lambda: True
    return f, logs


def publish(f, widgets, focus=False):
    if focus:
        # A built screen always has a child, even when it exposes its
        # controls only through focus. A missing child means still unbuilt.
        screen = Container(Container())
        f.ns['renpy'].display.focus.focus_list = [
            NS(widget=w, arg=None, screen=NS(screen_name=('menu',))) for w in widgets]
        tag = 'menu'
    else:
        screen = Container(*widgets)
        tag = 'owned'
    screen.modal = False
    f.p.screens.clear()
    f.p.screens[tag] = screen
    f.ns['_vnf_scrape_visible_screens'](force=True)
    return format_state_text(build_state_data(f.reader.state()), fmt='json')


@pytest.mark.parametrize('focus', [False, True])
@pytest.mark.parametrize('attribute', FIELDS)
@pytest.mark.parametrize('formatting', [False, True])
def test_real_producer_retains_healthy_siblings_and_reports_missing_detail(focus, attribute, formatting):
    f, logs = fixture(focus)
    actions = [Function(), hostile(attribute, formatting=formatting), Function()]
    widgets = [Button(label, action) for label, action in zip(('Before', 'Hostile', 'After'), actions)]
    public = publish(f, widgets, focus)
    rows = f.p.bridge.current_game_state['screen_buttons']
    assert [r['label'] for r in rows] == ['Before', 'Hostile', 'After']
    assert all(not r['is_disabled'] for r in rows)
    assert not any(attribute + '=' in s for s in rows[1]['action_strs'])
    assert len(logs) == 1
    assert 'HostileAction.' + attribute in logs[0]
    assert 'RuntimeError' in logs[0]
    # Normal controls retain their canonical order and bindings. Generic-menu
    # focus rows may be navigation-only, as in the original duplicate probe.
    assert [r['label'] for r in public['controls']] == ([] if focus else ['Before', 'Hostile', 'After'])
    assert [r['number'] for r in public['controls']] == ([] if focus else [1, 2, 3])
    raw = f.ns['_vnf_runtime']._vnf_interaction_raw_refs
    for action in actions:
        assert any(ref[1] is action for ref in raw.values())


@pytest.mark.parametrize('focus', [False, True])
@pytest.mark.parametrize('base', [Exception, BaseException])
def test_control_exception_aborts_capture_without_replacing_prior_public_frame(focus, base):
    f, logs = fixture(focus)
    publish(f, [Button('Prior', Function())], focus)
    before_state = copy.deepcopy(f.reader.state())
    before_screen = copy.deepcopy(f.reader.screen())
    event_count = len(f.wire)
    class Rollback(base):
        pass
    f.ns['_VNF_CONTROL_EXCEPTIONS'] = (Rollback,)
    with pytest.raises(Rollback):
        publish(f, [Button('Before', Function()), Button('Hostile', hostile('value', Rollback))], focus)
    assert len(f.wire) == event_count
    assert f.reader.state() == before_state
    assert f.reader.screen() == before_screen
    assert not logs


def test_descriptive_values_unchanged_and_logging_is_bounded():
    ns = shim()
    clock, logs = [10.0], []
    ns.update(_vnf_time_monotonic=lambda: clock[0], _vnf_log=logs.append)
    good = Function()
    good.value, good.field, good.label = False, 'owned', '\u0110abel'
    expected = 'Function field=owned value=False label=\u0110abel'
    assert scrape(ns, Button('Normal', good))['buttons'][0]['action_strs'] == [expected]
    action = hostile('value')
    for i in range(100):
        scrape(ns, Button('Hostile', action))
    assert len(logs) == 1
    clock[0] = 14.99
    scrape(ns, Button('Hostile', action))
    assert len(logs) == 1
    clock[0] = 15.0
    scrape(ns, Button('Hostile', action))
    assert len(logs) == 2


@settings(max_examples=25, deadline=None)
@given(st.lists(st.one_of(st.none(), st.sampled_from(FIELDS)), min_size=1, max_size=8),
       st.booleans())
def test_hostile_metadata_never_removes_healthy_siblings(pattern, formatting):
    f, logs = fixture()
    widgets = [Button('Control %d' % i, Function() if attr is None else hostile(attr, formatting=formatting))
               for i, attr in enumerate(pattern)]
    public = publish(f, widgets)
    expected = ['Control %d' % i for i in range(len(pattern))]
    assert [row['label'] for row in public['controls']] == expected
    assert [row['number'] for row in public['controls']] == list(range(1, len(pattern) + 1))
    assert len(logs) == int(any(attr is not None for attr in pattern))


@pytest.mark.parametrize("infer", [False, True])
def test_unbuilt_sibling_keeps_focus_metadata_private(infer):
    f, logs = fixture(focus=True)
    f.ns["vnf_player"].infer_control_labels = infer
    menu = Container(Container())
    form = Container()
    menu.modal = form.modal = False
    attempts = []
    form.update = lambda: attempts.append(True)  # Still no child after the build.
    f.p.screens.update(menu=menu, form=form)
    f.ns["renpy"].display.focus.focus_list = [
        NS(widget=Button("Submit", hostile("value")), arg=None, screen=NS(screen_name=("menu",)))]
    f.ns["_vnf_scrape_visible_screens"](force=True)
    assert attempts
    assert [r["label"] for r in f.p.bridge.current_game_state["screen_buttons"]] == ["Submit"]
    assert not logs  # Even a failing metadata getter should never run here.
