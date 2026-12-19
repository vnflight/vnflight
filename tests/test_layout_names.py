"""Controls without a name of their own take the label their layout shows."""
import pytest

from test_input_discovery import environment, publish, Bar, Drag
from test_visible_action_scrape import Container, Text, Button, Return


class Box(Container):
    def __init__(self, layout, *children):
        super().__init__(*children)
        self.default_layout = layout


def HBox(*children):
    return Box('horizontal', *children)


def VBox(*children):
    return Box('vertical', *children)


def Fixed(*children):
    return Box('fixed', *children)


class Grid(Container):
    def __init__(self, cols, rows, *children, transpose=False):
        super().__init__(*children)
        self.cols, self.rows, self.transpose = cols, rows, transpose


class ImageButton(Container):
    """An image-only button: no text child, no author text."""
    def __init__(self, action=None):
        super().__init__()
        self.action = action
        self.style = None
    def is_sensitive(self): return True


class Hotspot(ImageButton):
    pass


class NullAction:
    def __call__(self): return None


def layout_environment():
    ns = environment()
    ns['renpy'].display.layout.MultiBox = Box
    ns['renpy'].display.layout.Grid = Grid
    ns['_vnf_runtime'].input_discovery_types[id(Drag)] = (Drag, 'Drag')
    return ns


def bar_labels(tree):
    _, rows = publish(layout_environment(), tree)
    return [row['label'] for row in rows if row['kind'] == 'bar']


def walked(tree):
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    layout_environment()['_vnf_walk_screen'](tree, data)
    return data


def test_a_label_beside_a_bar_in_its_row_names_it():
    assert bar_labels(HBox(Text('Music volume'), Bar(), Text('70%'))) == ['Music volume']


def test_a_label_above_a_bar_in_a_vbox_names_it():
    assert bar_labels(VBox(Text('Text speed'), Bar())) == ['Text speed']


@pytest.mark.parametrize('tree', [
    # Text after a bar is as often its state or the next heading as its name.
    lambda: HBox(Bar(), Text('Volume')),
    lambda: VBox(Text('HP'), HBox(Bar(), Text('Healthy'))),
    # Labels on both sides: the scale's ends, not a name.
    lambda: VBox(Text('Volume'), HBox(Text('Low'), Bar(), Text('High'))),
], ids=['after', 'status-after', 'both-ends'])
def test_text_after_a_lone_bar_does_not_name_it(tree):
    assert bar_labels(tree())[-1] == 'Bar'


def test_a_named_control_keeps_the_label_before_it():
    ns = layout_environment()
    ns['_vnf_author_text'] = lambda widget, action, label='': (
        {'description': 'Music volume'} if isinstance(widget, Bar) and getattr(widget, 'alt', None) else {})
    first, second = Bar(), Bar()
    first.alt = True
    _, rows = publish(ns, VBox(Text('Music'), first, second))
    assert [row['label'] for row in rows] == ['Music volume', 'Bar']


def test_alternating_labels_and_bars_pair_one_to_one():
    # The stock preferences screen: label, bar, label, bar inside one vbox,
    # a bar nested in its own hbox with a named button.
    tree = VBox(Text('Music Volume'), HBox(Bar(), Button('Test', Return('t'))),
                Text('Sound Volume'), HBox(Bar()))
    assert bar_labels(tree) == ['Music Volume', 'Sound Volume']


@pytest.mark.parametrize('transpose', [False, True])
def test_a_grid_of_label_bar_pairs_names_every_bar(transpose):
    # Many skill bars, each row a label, its value readout and the bar.
    skills = ['Charm', 'Lore', 'Weapons', 'Faith']
    cells = []
    for skill in skills:
        cells.extend([Text(skill), Text('10.7'), Bar()])
    if transpose:  # Column-major children, same visual rows.
        cells = [cells[row * 3 + col] for col in range(3) for row in range(len(skills))]
    assert bar_labels(Grid(3, len(skills), *cells, transpose=transpose)) == skills


def test_a_grid_column_names_a_bar_when_its_row_holds_no_label():
    tree = Grid(2, 2, Text('Health'), Text('Mana'), Bar(), Bar())
    assert bar_labels(tree) == ['Health', 'Mana']


@pytest.mark.parametrize('tree', [
    # A header over several bars is not each bar's name.
    lambda: VBox(Text('Skills'), Bar(), Bar()),
    # The item before the second bar is a labelled group, not its label.
    lambda: VBox(Text('Header'), HBox(Bar(), Text('Strength')), Bar()),
    # A fixed places children by position: its order is not a reading order.
    lambda: Fixed(Text('HP'), Bar()),
    # Value readouts (any text with a digit changes with the value) and
    # paragraphs are not names.
    lambda: HBox(Text('42'), Bar()),
    lambda: HBox(Text('HP 30/100'), Bar()),
    lambda: VBox(Text('A long paragraph that explains what this meter will do for you.'), Bar()),
    # Labels after bars, with several bars: which goes with which is unclear.
    lambda: HBox(Bar(), Text('Left'), Bar(), Text('Right')),
], ids=['header', 'labelled-group', 'fixed', 'number', 'value-text', 'paragraph', 'trailing-labels'])
def test_ambiguous_neighbours_leave_a_bar_unnamed(tree):
    labels = bar_labels(tree())
    # Only the grouped bar's own label ('Strength') may appear.
    assert labels[-1] == 'Bar' and set(labels) <= {'Bar', 'Strength'}


def test_the_named_bar_keeps_its_value_line_and_an_unnamed_one_stays_out():
    from vnflight.format import _attach_input_controls
    _, rows = publish(layout_environment(), VBox(HBox(Text('Charm'), Bar()), VBox(Text('Skills'), Bar(), Bar())))
    result = _attach_input_controls({"controls": [dict(number=1, label="Go")]}, {"input_controls": rows})
    assert result["input_guidance"] == "Bar values (not operable here): Charm 10/100."


def test_an_authored_alt_names_a_bar_before_its_layout():
    ns = layout_environment()
    ns['_vnf_author_text'] = lambda widget, action, label='': (
        {'description': 'Courage'} if isinstance(widget, Bar) else {})
    _, rows = publish(ns, HBox(Text('Charm'), Bar()))
    assert rows[0]['label'] == 'Courage' and 'description' not in rows[0]


def test_a_scroll_bar_stays_a_scroll_bar():
    from test_input_discovery import Viewport, _viewport_scrollbar
    ns = layout_environment()
    ns['_vnf_runtime'].input_discovery_types[id(Viewport)] = (Viewport, 'Viewport')
    viewport = Viewport()
    _, rows = publish(ns, HBox(Text('Log'), viewport, _viewport_scrollbar(viewport)))
    assert [(r['destination'], r['label']) for r in rows] == [('scroll', 'Scroll bar')]


@pytest.mark.parametrize('tree', [
    # Even a list of labelled icons: the same shape as a title bar over a row.
    lambda: VBox(HBox(Text('Inventory'), ImageButton(Return('inv'))),
                 HBox(Text('Map'), ImageButton(Return('map')))),
    lambda: VBox(Text('Market'), Hotspot(Return('market')), Text('Docks'), Hotspot(Return('docks'))),
    lambda: Fixed(Text('Market'), Hotspot(Return('market')), Text('Docks'), Hotspot(Return('docks'))),
])
def test_buttons_are_never_named_by_the_text_beside_them(tree):
    data = walked(tree())
    assert [b['label'] for b in data['buttons']] == ['[unlabelled]', '[unlabelled]']
    assert all(b['_label_source'] != 'layout' for b in data['buttons'])


def test_a_button_still_keeps_a_label_from_reaching_the_next_bar():
    # Label, icon, bar: the label belongs to the icon's row, not the bar.
    assert bar_labels(HBox(Text('Volume'), ImageButton(Return('mute')), Bar())) == ['Bar']


@pytest.mark.parametrize('tree', [
    # A panel's title bar: the text names the panel, not its close icon.
    lambda: VBox(HBox(Text('Inventory'), ImageButton(Return('close'))), Text('A rusty key')),
    # Narration above an icon is not the icon's name.
    lambda: VBox(Text('You open the door.'), ImageButton(Return('go'))),
])
def test_a_lone_icon_button_is_not_named_by_its_neighbour(tree):
    assert [b['label'] for b in walked(tree())['buttons']] == ['[unlabelled]']


def test_text_buttons_are_neither_renamed_nor_taken_as_labels():
    data = walked(HBox(Button('Save', Return('s')), ImageButton(Return('x'))))
    assert [b['label'] for b in data['buttons']] == ['Save', '[unlabelled]']


def test_a_decorative_button_beside_text_is_still_dropped():
    from test_shim_static import load_shim_functions
    data = walked(VBox(HBox(Text('Gold'), ImageButton(NullAction())), HBox(Text('Gems'), ImageButton(NullAction()))))
    assert [b['label'] for b in data['buttons']] == ['[unlabelled]', '[unlabelled]']
    drop = load_shim_functions('_vnf_transform_drop_null_unlabelled')['_vnf_transform_drop_null_unlabelled']
    assert drop([dict(data, _tag='hud')])[0]['buttons'] == []


def test_a_drag_is_named_by_its_own_text_then_its_layout():
    inner = Drag(None)
    inner.children, inner.child = [Text('Ruby')], None
    _, rows = publish(layout_environment(), VBox(inner))
    assert [r['label'] for r in rows] == ['Ruby']
    _, rows = publish(layout_environment(), VBox(Text('Gem'), Drag(None)))
    assert [r['label'] for r in rows] == ['Gem']
    _, rows = publish(layout_environment(), VBox(Text('Gems'), Drag(None), Drag(None)))
    assert [r['label'] for r in rows] == ['Drag control', 'Drag control']
    _, rows = publish(layout_environment(), VBox(Text('Gem'), Drag('ruby')))
    assert [r['label'] for r in rows] == ['ruby']


def test_a_name_two_controls_would_share_names_neither():
    # Act and adjust select by label; a shared name would be ambiguous.
    assert bar_labels(VBox(HBox(Text('Volume'), Bar()), HBox(Text('Volume'), Bar()))) == ['Bar', 'Bar']
    data = walked(VBox(Button('Map', Return('m')), HBox(Text('Map'), ImageButton(Return('x')))))
    assert [b['label'] for b in data['buttons']] == ['Map', '[unlabelled]']


def test_a_name_dropped_as_taken_does_not_count_as_a_list_partner():
    # "Sort" is already a text button's name, so the Sort icon stays unnamed
    # and the Inventory icon is the only neighbour-named button left.
    data = walked(VBox(Button('Sort', Return('s')),
                       HBox(Text('Inventory'), ImageButton(Return('inv'))),
                       HBox(Text('Sort'), ImageButton(Return('sort')))))
    assert [b['label'] for b in data['buttons']] == ['Sort', '[unlabelled]', '[unlabelled]']
