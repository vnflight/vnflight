"""Bottom screens share the native screen order and action authority."""
import pytest

from test_modal_reachability import controls, engine


def bottom_engine():
    e = engine()
    e.ns['renpy'].config.bottom_layers = ['bottom', 'underlay']
    e.layers.update(bottom=[], underlay=[])
    return e


@pytest.mark.parametrize('layer', ['bottom', 'underlay'])
def test_bottom_layer_is_discovered_and_its_public_control_executes(layer):
    e = bottom_engine()
    screen = e.add('owned_bottom', layer=layer, label='Continue below')
    e.add('ordinary', label='Ordinary')
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    assert any(row[2] is screen for row in snapshot[0])
    assert ('owned_bottom', screen) in e.ns['_vnf_get_showing_screens']()
    iid = '@' + layer + ':owned_bottom:Continue below'
    assert ('Continue below', iid) in controls(e.publish())
    e.act(iid)
    assert e.calls == ['Continue below']


@pytest.mark.parametrize('cover_layer', ['underlay', 'screens', 'overlay', 'top'])
def test_a_higher_modal_still_blocks_bottom_controls(cover_layer):
    e = bottom_engine()
    lower = e.add('owned_bottom', layer='bottom', label='Continue below')
    locator = e.ns['_vnf_button_locator'](lower.child, 'owned_bottom', lower)
    e.add('cover', layer=cover_layer, modal=True, label='Close cover')
    public = controls(e.publish())
    assert 'Continue below' not in [label for label, _ in public]
    assert 'Close cover' in [label for label, _ in public]
    assert e.ns['_vnf_live_button_action'](lower.child.action, 'owned_bottom', locator) is None
    e.act('@bottom:owned_bottom:Continue below')
    assert e.calls == []


def test_bottom_modal_does_not_cover_an_ordinary_layer_above_it():
    e = bottom_engine()
    e.add('bottom_modal', layer='bottom', modal=True, label='Bottom modal')
    e.add('upper', label='Above')
    assert ('Above', 'upper:Above') in controls(e.publish())
    e.act('upper:Above')
    assert e.calls == ['Above']


@pytest.mark.parametrize('bad_order', ['duplicate', 'absent'])
def test_incomplete_bottom_order_cannot_authorize_a_click(bad_order):
    e = bottom_engine()
    target = e.add('owned_bottom', layer='bottom')
    if bad_order == 'duplicate':
        e.ns['renpy'].config.bottom_layers.append('screens')
    else:
        del e.layers['underlay']
    with pytest.raises(RuntimeError, match='Native screen'):
        e.ns['_vnf_screen_input_snapshot']()
    assert e.ns['_vnf_live_button_action'](target.child.action, 'owned_bottom') is None
