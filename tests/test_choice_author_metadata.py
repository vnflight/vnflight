"""Authored choice text follows the captured native row through canonical dedup."""
import pytest

from test_author_control_text import author_environment
from test_choice_publication_identity import draw, menu_engine
from test_shim_static import exec_shim_nodes, shim_nodes
from test_visible_action_scrape import ChoiceReturn, ShowIf
from vnflight.format import build_state_data, build_wait_data, format_state_text, format_wait_text
from vnflight.handlers import _merge_decision_data


@pytest.mark.parametrize('shape', ['distinct', 'duplicate_label', 'duplicate_value'])
def test_canonical_choice_preserves_its_own_author_text_in_public_state_and_wait(shape):
    labels = ('Buy', 'Buy') if shape == 'duplicate_label' else ('Buy', 'Leave')
    e = menu_engine(labels)
    author_environment(e)
    if shape == 'duplicate_value':
        e.items[1][1].value = e.items[0][1].value
    ran = []
    def run(action):
        ran.append(action)
        return action()
    e.ns['renpy'].run = run

    def native(items):
        root = draw(e, [1, 0])  # Screen order differs from captured menu order.
        widget = root.children[0]
        widget.style.alt = 'Buy the rope'
        widget._get_tooltip = lambda: 'Costs 20 gold. This purchase is final.'
        e.scrape()
        state = e.p.bridge.get_state()
        rows = [row for row in state['game_state']['interactions'] if row['source'] == 'choice']
        assert len(rows) == 2
        assert not rows[0].get('description') and not rows[0].get('tooltip')
        assert rows[1]['description'] == 'Buy the rope'
        assert rows[1]['tooltip'] == 'Costs 20 gold. This purchase is final.'
        state_data = build_state_data(state)
        wait_data = build_wait_data(state['transcript'], pending=state['pending_request'])
        _merge_decision_data(wait_data, state_data)  # Public wait's live decision projection.
        for fmt in ('text', 'json'):
            public = format_state_text(state_data, fmt=fmt)
            waiting = format_wait_text(wait_data, fmt=fmt)
            for result in (public, waiting):
                assert 'Buy the rope' in str(result)
                assert 'Costs 20 gold. This purchase is final.' in str(result)
        e.ns['_vnf_cmd_act']('act', dict(id=rows[1]['id'], nonce='authored-choice'))
        e.ns['_vnf_finish_observation']()
        assert ran == [items[1][1]]
        assert ran[0] is items[1][1]  # Equal native return values are not an identity oracle.
        assert e.p.ends == [items[1][1].value]
        return items[1][1].value

    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


def test_disabled_canonical_choice_keeps_its_authored_description_without_becoming_enabled():
    e = menu_engine(('Locked (disabled)', 'Leave'))
    author_environment(e)
    e.items[0][1].get_sensitive = lambda: False

    def native(items):
        root = draw(e)
        root.children[0].sensitive = False
        root.children[0].style.alt = 'A locked route'
        e.scrape()
        row = next(row for row in e.p.bridge.get_state()['game_state']['interactions']
                   if row['source'] == 'choice' and row['display_label'] == 'Locked (disabled)')
        assert row['description'] == 'A locked route'
        assert row['disabled'] and row['index'] is None
        return 22

    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


@pytest.mark.parametrize('unrelated', ['hidden_child', 'same_label_hud'])
def test_hidden_or_unrelated_widget_metadata_cannot_enter_a_canonical_choice(unrelated):
    e = menu_engine(('Buy', 'Leave'))
    author_environment(e)
    exec_shim_nodes(shim_nodes('_vnf_periodic_vis_check'), e.ns)

    def native(items):
        root = draw(e)
        if unrelated == 'hidden_child':
            root.children[0].style.alt = 'Hidden author description'
            root.children[0]._get_tooltip = lambda: pytest.fail('Hidden widget tooltip was read')
            root.children[0] = ShowIf(False, root.children[0])
        else:
            widget = e.add('hud', label='Buy').child
            widget.action = ChoiceReturn(11)
            widget.action.label = 'Buy'
            widget.action.location = ('owned_hud.rpy', 1)
            widget.style.alt = 'Unrelated author description'
        e.scrape()
        if unrelated == 'hidden_child':
            e.scrape()  # Visibility reissue publishes its next canonical surface.
        rows = [row for row in e.p.bridge.get_state()['game_state']['interactions']
                if row['source'] == 'choice']
        assert any(row['display_label'] == 'Leave' for row in rows)
        assert all(not row.get('description') for row in rows)
        if unrelated == 'hidden_child':
            assert 'Hidden author description' not in str(e.p.bridge.get_state())
        return 22

    e.ns['_vnf_make_menu_wrapper'](native)(e.items)


def test_a_clickable_choice_whose_label_ends_in_disabled_stays_selectable():
    # Label wording is game text. Only the engine's sensitivity
    # disables a choice; Roadwarden's hint rows are marked by its adapter.
    e = menu_engine(('Rest (disabled)', 'Leave'))

    def native(items):
        draw(e)
        e.scrape()
        rows = [row for row in e.p.bridge.get_state()['game_state']['interactions']
                if row['source'] == 'choice']
        assert [(row['display_label'], row['disabled'], row['index'] is not None)
                for row in rows] == [('Rest (disabled)', False, True), ('Leave', False, True)]
        # Selectable means it acts: the native return of that row.
        e.ns['_vnf_cmd_act']('act', dict(id=rows[0]['id'], nonce='suffix-choice'))
        e.ns['_vnf_finish_observation']()
        assert e.p.ends == [items[0][1].value]
        return items[0][1].value

    assert e.ns['_vnf_make_menu_wrapper'](native)(e.items) == 11


def test_host_numbers_an_enabled_choice_whose_label_ends_in_disabled():
    # Host half: lifecycle.item_is_disabled read the label too, so
    # the agent saw a selectable "Wait here (disabled)" unnumbered.
    from test_choice_publication_identity import public_controls
    from vnflight.lifecycle import item_is_disabled
    e = menu_engine(('Wait here (disabled)', 'Leave'))

    def native(items):
        draw(e)
        e.scrape()
        controls = public_controls(e)
        pending = e.p.bridge.get_state()['pending_request']
        numbered = [(row['label'], row.get('number', row.get('index'))) for row in controls
                    if row['label'] in ('Wait here (disabled)', 'Leave')]
        assert [label for label, number in numbered] == ['Wait here (disabled)', 'Leave'], (controls, pending)
        assert all(number is not None for label, number in numbered), numbered
        return items[0][1].value

    assert e.ns['_vnf_make_menu_wrapper'](native)(e.items) == 11
    assert not item_is_disabled(dict(label='Wait here (disabled)'))
    assert item_is_disabled(dict(label='Wait here (disabled)', disabled=True))
