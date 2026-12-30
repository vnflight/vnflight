"""Adapters see each control's private locator and may rename, hide or group input rows."""
import traceback
from types import SimpleNamespace as NS

from test_input_discovery import Bar, FieldValue, Keymap, Drag, publish
from test_layout_names import layout_environment, HBox, VBox, ImageButton
from test_visible_action_scrape import Text, Return
from vnflight.format import _attach_input_controls


class ScreenVariableValue:
    def __init__(self, variable):
        self.variable = variable


def environment(*transforms):
    ns = layout_environment()
    ns['_vnf_runtime'].input_discovery_types[id(ScreenVariableValue)] = (ScreenVariableValue, 'ScreenVariableValue')
    failures = []
    ns['_vnf_note_adapter_failure'] = lambda kind, fn, reason: failures.append((kind, fn.__name__, reason))
    ns['_vnf_tb_module'] = traceback
    ns['_vnf_input_control_transforms'][:] = [(50, fn) for fn in transforms]
    return ns, failures


def skills(*names):
    """A screen root with a screen-language id on the first bar."""
    rows = []
    for name in names:
        bar = Bar(ScreenVariableValue('skill_' + name.lower()))
        bar.style = NS(name=None, parent=('skill_bar',))
        rows.append(HBox(Text(name), bar))
    root = VBox(*rows)
    root.widgets = {'first_skill': rows[0].children[1]}
    return root


def test_rows_carry_a_private_locator_that_is_never_published():
    seen = []
    def observe(rows):
        seen.extend(rows)
        return rows
    ns, failures = environment(observe)
    _, rows = publish(ns, skills('Charm', 'Lore'))
    assert [row['label'] for row in seen] == ['Charm', 'Lore']
    locator = seen[0]['_locator']
    assert locator == {'screen': 'probe', 'layer': 'screens', 'path': [0, 1], 'widget_id': 'first_skill',
                       'style': 'skill_bar',
                       'value_source': {'type': 'ScreenVariableValue', 'variable': 'skill_charm'}}
    assert 'widget_id' not in seen[1]['_locator']
    assert seen[0]['id'] == rows[0]['id'] and seen[0]['screen'] == 'probe'
    # Variable names can spoil hidden state: nothing private reaches the agent.
    assert all(not key.startswith('_') for row in rows for key in row)
    assert 'skill_charm' not in repr(rows)
    assert not failures


def test_a_preference_field_names_its_owner_and_field():
    seen = []
    ns, _ = environment(lambda rows: seen.extend(rows) or rows)
    publish(ns, HBox(Text('Text speed'), Bar(FieldValue(ns['renpy'].store._preferences))))
    assert seen[0]['_locator']['value_source'] == {'type': 'FieldValue', 'field': 'text_cps',
                                                   'owner': 'preferences'}


def test_a_transform_renames_hides_and_groups_rows():
    def adapter(rows):
        for row in rows:
            source = row['_locator'].get('value_source', {})
            if source.get('variable') == 'skill_lore':
                row['hidden'] = True
            row['group_description'] = 'Skills'
            row['label'] = row['label'].upper()
        return rows
    ns, failures = environment(adapter)
    _, rows = publish(ns, skills('Charm', 'Lore', 'Faith'))
    assert [(row['label'], row['group_description']) for row in rows] == [('CHARM', 'Skills'), ('FAITH', 'Skills')]
    assert not failures
    result = _attach_input_controls({'controls': [dict(number=1, label='Go')]}, {'input_controls': rows})
    assert result['input_guidance'] == 'Bar values (not operable here): Skills: CHARM 10/100, FAITH 10/100.'


def test_a_row_left_out_is_hidden_and_keys_and_drags_are_offered_too():
    kinds = []
    def adapter(rows):
        kinds.extend(row['kind'] for row in rows)
        return [row for row in rows if row['kind'] != 'drag']
    ns, failures = environment(adapter)
    _, rows = publish(ns, VBox(Keymap(), Drag('gem'), HBox(Text('Charm'), Bar())))
    assert kinds == ['key', 'drag', 'bar']
    assert [row['kind'] for row in rows] == ['key', 'bar']
    assert not failures


def test_a_failing_or_invalid_transform_is_contained_and_later_ones_still_run():
    def broken(rows):
        raise KeyError('missing')
    def invalid(rows):
        return [dict(rows[0], label=7)]
    def stranger(rows):
        return rows + [dict(rows[0], id='input:other')]
    def rename(rows):
        return [dict(row, label='Courage') for row in rows]
    ns, failures = environment(broken, invalid, stranger, rename)
    _, rows = publish(ns, skills('Charm'))
    assert [row['label'] for row in rows] == ['Courage']
    assert failures == [('input_control_transform', 'broken', 'KeyError'),
                        ('input_control_transform', 'invalid', 'ValueError'),
                        ('input_control_transform', 'stranger', 'ValueError')]


def test_buttons_carry_the_same_locator_in_screen_transforms():
    ns, _ = environment()
    button = ImageButton(Return('inv'))
    button.style = NS(name=('inventory_button',), parent=None)
    root = VBox(HBox(Text('Inventory'), button))
    root.widgets = {'inventory': button}
    locator = ns['_vnf_control_locator'](root, (0, 1), 'hud', 'screens')
    assert locator == {'screen': 'hud', 'layer': 'screens', 'path': [0, 1],
                       'widget_id': 'inventory', 'style': 'inventory_button'}


def test_rebuilt_rows_keep_the_original_locator_for_the_next_adapter():
    seen = []

    def rebuild(rows):
        for row in rows:
            row['_locator']['path'].clear()
            row['_locator']['value_source']['variable'] = 'edited'
        return [{'id': row['id'], 'label': 'Changed'} for row in reversed(rows)]

    ns, failures = environment(rebuild, lambda rows: seen.extend(rows) or rows)
    _, result = publish(ns, skills('Charm', 'Lore'))
    assert not failures
    assert [row['label'] for row in result] == ['Changed', 'Changed']
    assert [row['_locator']['path'] for row in seen] == [[1, 1], [0, 1]]
    assert [row['_locator']['value_source']['variable'] for row in seen] == ['skill_lore', 'skill_charm']
