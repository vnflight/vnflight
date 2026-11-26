"""Native alpha-mask admission without arbitrary mask callback authority."""
import textwrap
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from sdk_drag_native import engine_drag


def facts_environment(mask):
    class Drag: pass
    class DragGroup: pass
    def joined(widget):
        pytest.fail('capture cannot invoke joined callback')
    group = DragGroup()
    group.sensitive, group.min_overlap = True, 1
    group.children = []
    for name in ('Gem', 'Socket'):
        widget = Drag()
        widget.__dict__.update(drag_group=group, drag_joined=joined, child=object(),
            style=NS(child=None, focus_mask=mask), draggable=True, droppable=True,
            mouse_drop=False, drag_handle=(0.0,0.0,1.0,1.0), drag_offscreen=False,
            drag_name=name, drag_raise=True, x=100, y=100, w=80, h=80)
        group.children.append(widget)
    runtime = NS(drag_backend_ready=True, drag_sdk6=False, drag_default_joined=joined,
        drag_default_joined_function=(joined, joined.__code__))
    environment = {'_vnf_runtime':runtime,
        'renpy':NS(display=NS(dragdrop=NS(Drag=Drag, DragGroup=DragGroup))),
        '_vnf_drag_methods_native':lambda widget: True,
        '_vnf_drag_passive':lambda child: True, '_vnf_binding_instance_dict':vars}
    ns = load_shim_functions('_vnf_drag_facts', '_vnf_drag_same', '_vnf_drag_endpoint_child',
        '_vnf_slider_number', '_vnf_key_function', '_vnf_key_same_function', namespace=environment)
    ns.update(environment)
    return ns, group, object()


class HostileMask:
    def __eq__(self, other):
        pytest.fail('mask admission must not invoke equality')
    def __call__(self, *args):
        pytest.fail('mask admission must not invoke arbitrary mask')


@pytest.mark.parametrize('mask,allowed', [(None,True), (True,True), (False,False),
    (1,False), (HostileMask(),False), (lambda *a: pytest.fail('mask invoked'),False)])
def test_mask_admission_is_exact_native_none_or_true(mask, allowed):
    ns, group, owner = facts_environment(mask)
    facts, reason = ns['_vnf_drag_facts'](group.children[0], owner)
    if allowed:
        assert reason is None and all(member[-1] is mask for member in facts['members'])
    else:
        assert facts is None and reason == 'unsupported_drag_child'


@pytest.mark.parametrize('member_index', [0,1])
@pytest.mark.parametrize('geometry', [False,True])
def test_mask_toggle_on_either_endpoint_invalidates_captured_binding(member_index, geometry):
    ns, group, owner = facts_environment(None)
    old, reason = ns['_vnf_drag_facts'](group.children[0], owner)
    assert reason is None
    group.children[member_index].style.focus_mask = True
    current, reason = ns['_vnf_drag_facts'](group.children[0], owner)
    assert reason is None and not ns['_vnf_drag_same'](old, current, geometry=geometry)


@pytest.mark.parametrize('hit', ['source','transparent','other'])
def test_native_focus_hit_remains_required_at_alpha_masked_start(hit):
    source = NS(x=100,y=100,w=80,h=80)
    target = NS(x=500,y=100,w=80,h=80)
    focused = NS(widget=source,x=100,y=100,w=80,h=80)
    queries = []
    def focus_at_point(x,y):
        queries.append((x,y))
        return None if hit == 'transparent' else NS(widget=source if hit == 'source' else object())
    ns = load_shim_functions('_vnf_drag_geometry', '_vnf_slider_number', namespace={
        'renpy':NS(display=NS(focus=NS(focus_list=[focused]),render=NS(focus_at_point=focus_at_point)),
            config=NS(screen_width=800,screen_height=600))})
    actual = ns['_vnf_drag_geometry'](source,target)
    assert actual == (((140,140),(540,140)) if hit == 'source' else None)
    assert queries == [(140,140)]


@pytest.mark.parametrize('family', ['69912', '752', '852'])
def test_exact_sdk_true_mask_uses_rendered_child_not_arbitrary_mask_render(family):
    native = engine_drag(family)['focus_mask']
    calls = []
    native_mask = object()
    def subsurface(rect):
        calls.append(('subsurface',rect))
        return native_mask
    def render_mask(*args): pytest.fail('True must not enter arbitrary-mask render path')
    widget = NS(style=NS(focus_mask=True))
    namespace = dict(self=widget,cr=NS(subsurface=subsurface),
        rv=NS(add_focus=lambda *args:calls.append(('focus',args))),
        renpy=NS(display=NS(render=NS(render=render_mask))),fx=0,fy=0,fw=80,fh=80,st=0,at=0)
    exec(compile(textwrap.dedent(native['source']),native['path'],'exec'),namespace)
    assert calls == [('subsurface',(0,0,80,80)),('focus',(widget,None,0,0,80,80,0,0,native_mask))]
