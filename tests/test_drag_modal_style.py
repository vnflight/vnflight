"""Absent SDK6 modal style is distinct from an unproven modern style."""
import re
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from sdk_drag_native import engine_drag


class HostileModal:
    def __bool__(self): pytest.fail('modal proof must not invoke truth conversion')
    def __eq__(self, other): pytest.fail('modal proof must not invoke equality')


@pytest.mark.parametrize('sdk6', [True,False])
@pytest.mark.parametrize('modal,allowed', [(None,True),(False,True),(True,False),
    (0,False),(1,False),(HostileModal(),False)])
def test_modal_style_accepts_only_explicit_inert_values(sdk6, modal, allowed):
    ns=load_shim_functions('_vnf_drag_nonmodal_style', namespace={'_vnf_runtime':NS(drag_sdk6=sdk6)})
    assert ns['_vnf_drag_nonmodal_style'](NS(modal=modal)) is allowed


@pytest.mark.parametrize('runtime,allowed', [(NS(drag_sdk6=True),True),
    (NS(drag_sdk6=False),False),(NS(),False),(NS(drag_sdk6=1),False)])
def test_absent_modal_requires_exact_audited_sdk6_flag(runtime, allowed):
    ns=load_shim_functions('_vnf_drag_nonmodal_style', namespace={'_vnf_runtime':runtime})
    assert ns['_vnf_drag_nonmodal_style'](NS()) is allowed


@pytest.mark.parametrize('sdk6', [True,False])
@pytest.mark.parametrize('path', ['child_window','sibling_button','root_window'])
def test_all_three_drag_routes_use_family_aware_modal_proof(sdk6, path):
    Solid=type('Solid',(),{})
    Window=type('Window',(),{})
    Button=type('Button',(),{})
    group=object()
    child=Solid()
    node=Button() if path=='sibling_button' else Window()
    node.__dict__.update(child=child,children=[child],
        style=NS(child=None,background=None,foreground=None))
    environment={'_vnf_runtime':NS(drag_sdk6=sdk6),
        '_vnf_binding_instance_dict':vars, '_vnf_drag_methods_native':lambda value:True,
        '_vnf_key_periodic_passive':lambda value:True,
        '_vnf_key_route_type':lambda value:'Button' if type(value) is Button else 'Window',
        'renpy':NS(display=NS(layout=NS(Window=Window,MultiBox=type('MultiBox',(),{}),LiveTile=type('LiveTile',(),{})),
            behavior=NS(Button=Button),imagelike=NS(Solid=Solid,Frame=type('Frame',(),{})),
            im=NS(Image=type('Image',(),{}),Tile=type('ImageTile',(),{})),
            image=NS(ImageReference=type('ImageReference',(),{}))),text=NS(text=NS(Text=type('Text',(),{}))))}
    ns=load_shim_functions('_vnf_drag_nonmodal_style','_vnf_drag_passive','_vnf_drag_single_child',
        '_vnf_drag_route_passive','_vnf_drag_pointer_tree',namespace=environment)
    ns.update(environment)
    if path=='child_window': result=ns['_vnf_drag_passive'](node)
    elif path=='sibling_button': result=ns['_vnf_drag_route_passive'](node,group)
    else:
        ns['_vnf_drag_passive']=lambda value:False
        node.children=[group]
        result=ns['_vnf_drag_pointer_tree'](node,group,())
    assert result is sdk6


@pytest.mark.parametrize('family', ['69912', '752', '852'])
def test_native_window_button_dispatch_matches_modal_property_family(family):
    native = engine_drag(family)
    sdk6 = family == '69912'
    window, button = native['Window']['source'], native['Button']['source']
    assert window.startswith('class Window(Container):')
    assert button.startswith('class Button(renpy.display.layout.Window):')
    assert 'super(Button, self).event(ev, x, y, st)' in button
    if sdk6:
        assert not re.search(r'^    def event\(',window,re.M)
        event = native['container_event']['source']
        assert 'modal' not in event and 'style.modal' not in window and 'style.modal' not in button
    else:
        event=re.search(r'^    def event\(.*?(?=^    def |\Z)',window,re.M|re.S).group(0)
        assert 'check_modal(self.style.modal' in event
