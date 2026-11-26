"""An adapter can compare rendered labels without changing raw AST metadata."""
import copy

import pytest

from test_modal_reachability import engine
from test_normal_play_surface_followup import text_namespace
from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


@pytest.mark.parametrize('broken', [False, True])
def test_real_menu_wrapper_gives_augmenter_display_rows_and_preserves_raw_rows(broken):
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    text, calls = text_namespace([])
    visible_text = text['_vnf_player_visible_text']
    def display_text(label):
        if label == 'bad raw row':
            raise ValueError('owned display error')
        return visible_text(label)
    raw = [dict(label='Ask [name]', condition='can_ask', ast_index=3,
                has_block=True, is_caption=False, item_kwargs={'condition': 'can_ask'}),
           dict(label='Go north', condition='can_go', ast_index=7,
                has_block=True, is_caption=False)]
    if broken:
        raw.append(dict(label='bad raw row', condition=True, ast_index=8, has_block=True, is_caption=False))
    before = copy.deepcopy(raw)
    ns['_vnf_raw_menu_items'][0] = raw
    exec_shim_nodes([function_node(parse_shim_python(), name) for name in
                    ('_vnf_apply_menu_augmenters', '_vnf_make_menu_wrapper')], ns)
    ns['_vnf_player_visible_text'] = display_text
    seen = []
    def augment(ctx):
        # Assertions belong outside the guarded adapter callback so a shim
        # catch cannot turn a failed assertion into a passing test.
        seen.append(dict(ctx))
        return ctx
    ns['_vnf_menu_augmenters'][:] = [(50, augment)]
    def native(items):
        assert items == [('Ask [name]', 'ask'), ('Go north', 'north')]
        return 'north'
    assert ns['_vnf_make_menu_wrapper'](native)([('Ask [name]', 'ask'), ('Go north', 'north')]) == 'north'
    assert len(seen) == 1 and raw == before
    ctx = seen[0]
    assert ctx['raw_ast_items'] == raw and ctx['raw_ast_items'] is not raw
    display = ctx['display_ast_items']
    if broken:
        assert display is None
    else:
        assert [row['label'] for row in display] == ['Hỏi Đinh', 'Đi về phía bắc']
        assert [row['label'] for row in display] == [row['label'] for row in ctx['choices']]
        assert [row['ast_index'] for row in display] == [3, 7]
        assert display[0]['condition'] == 'can_ask'
        assert display[0]['item_kwargs'] == {'condition': 'can_ask'}
        assert all(a is not b for a, b in zip(display, raw))
        display[0]['label'] = 'adapter annotation'
        assert raw == before
