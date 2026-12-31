"""Accepted targets must descend from the requested row, independently of proof.

The generator tracks provenance; it does not reconstruct the matcher. Positive
examples separately prevent an always-refuse implementation from passing.
"""
from types import SimpleNamespace as NS

from hypothesis import example, given, settings, strategies as st
import pytest

from native_text_model import filter_text_tags
from test_shim_static import load_shim_functions


class ChoiceReturn:
    def __init__(self, value):
        self.value = value


@pytest.fixture(scope='module')
def match_rows():
    ns = load_shim_functions('_vnf_match_menu_rows', '_vnf_menu_label_forms', '_vnf_menu_label_explains', '_vnf_choice_return_value',
                             '_vnf_plain_text')
    ns['renpy'].ui = NS(ChoiceReturn=ChoiceReturn)
    ns['renpy'].text = NS(extras=NS(filter_text_tags=filter_text_tags))
    return ns['_vnf_match_menu_rows']


@st.composite
def delegated_rows(draw):
    rows = draw(st.lists(st.tuples(st.sampled_from((
        'Alpha', 'Beta', '{i}Alpha{/i}', '{image=dice.png}Alpha',
        '{image=cost.png}Alpha', '> Alpha', 'Use [word]', 'Use [[word]')),
        st.integers(0, 3), st.booleans()), min_size=1, max_size=4))
    transforms = draw(st.lists(st.tuples(st.integers(0, len(rows)-1),
        st.sampled_from(('same', 'colour', 'strip', 'prefix')), st.booleans(),
        st.one_of(st.none(), st.integers(0, 3)), st.booleans()), max_size=7))
    return rows, transforms


@settings(max_examples=400, deadline=None)
@example(([('{image=dice.png} Attack', 0, False), ('{image=cost.png} Attack', 1, False)],
          [(1, 'strip', False, 0, False)]))
@example(([('Attack', 0, False), ('Attack', 1, False)], [(1, 'same', False, 0, False)]))
@given(delegated_rows())
def test_generated_delegations_never_select_another_source(match_rows, scenario):
    rows, transforms = scenario
    sources = [(label, ChoiceReturn(value) if captured else value)
               for label, value, captured in rows]
    candidates = []
    for origin, decoration, same_tuple, new_value, replaced_action in transforms:
        label, value, captured = rows[origin]
        if same_tuple:
            candidate = sources[origin]
        else:
            displayed = {'same': label, 'prefix': '> ' + label,
                         'colour': '{color=#f00}' + label + '{/color}',
                         'strip': filter_text_tags(label, allow=set())}[decoration]
            action = (ChoiceReturn(value) if replaced_action else sources[origin][1]) if captured else (
                value if new_value is None else new_value)
            candidate = (displayed, action)
        candidates.append(candidate)
    result = match_rows(sources, candidates)
    assert len(set(result.values())) == len(result)
    for source, target in result.items():
        # Neither equal values nor equal labels can substitute for provenance.
        assert transforms[target][0] == source
        if rows[source][2]:
            assert candidates[target][1] is sources[source][1]
        else:
            assert candidates[target][1] == sources[source][1]


@pytest.mark.parametrize('captured', [False, True])
def test_row_relabel_requires_action_identity_while_unique_tags_are_cosmetic(match_rows, captured):
    value = ChoiceReturn(0) if captured else 0
    original = ('Alpha', value)
    assert match_rows([original], [('{color=#f00}Alpha{/color}', value)]) == {0: 0}
    assert match_rows([original], [('Beta', value)]) == ({0: 0} if captured else {})


@pytest.mark.parametrize('labels', [('Alpha', 'Beta'), ('Attack', 'Attack'),
    ('{image=dice.png} Attack', '{image=cost.png} Attack'), ('{b}Attack{/b}', 'Attack')])
@pytest.mark.parametrize('drop', [False, True])
def test_renumbered_rows_never_alias_after_decoration_is_removed(match_rows, labels, drop):
    sources = [(label, i) for i, label in enumerate(labels)]
    rendered = [(filter_text_tags(label, allow=set()), i)
                for i, (label, _) in enumerate(reversed(sources))]
    assert match_rows(sources, rendered[:1] if drop else rendered) == {}


@pytest.mark.parametrize('intact_copies', [0, 4], ids=['one-row', 'with-intact-copies'])
@pytest.mark.parametrize('values', [(0, 0), (0, 1)], ids=['same-value', 'renumbered'])
def test_an_icon_stripped_copy_cannot_prove_the_plain_row(match_rows, intact_copies, values):
    """The engine's tag filter drops an icon outright, so an icon row and a
    plain row with the same text render alike: the label proves neither."""
    original = [('{image=dice.png}Alpha', values[0]), ('Alpha', values[1])]
    stripped = filter_text_tags(original[0][0], allow=set())
    copies = [(original[0][0], values[0])] * intact_copies + [(stripped, values[1])]
    assert 1 not in match_rows(original, copies)


@pytest.mark.parametrize('values', [(0, 0), (0, 1)], ids=['same-value', 'renumbered'])
def test_a_marker_prefixed_copy_cannot_prove_the_row_it_now_reads_as(match_rows, values):
    """A renderer's "> " marker can turn one row into another row's label."""
    original = [('Alpha', values[0]), ('> Alpha', values[1])]
    assert 1 not in match_rows(original, [('> Alpha', values[1])])


@pytest.mark.parametrize('marker', ['', '> '], ids=['bare', 'marked'])
@pytest.mark.parametrize('values', [(0, 0), (0, 1)], ids=['same-value', 'renumbered'])
def test_a_stripped_label_with_a_literal_brace_is_compared_as_displayed(match_rows, marker, values):
    """The engine's tag filter keeps "{{" escaped; the label shown reads "{"."""
    label = 'Show {{name}'
    original = [('{image=dice.png}' + label, values[0]), (marker + label, values[1])]
    candidate = (marker + filter_text_tags(original[0][0], allow=set()), values[1])
    assert 1 not in match_rows(original, [candidate])


def test_a_stripped_icon_only_row_explains_a_bare_marker(match_rows):
    original = [('{image=dice.png}', 0), ('> ', 0)]
    stripped = filter_text_tags(original[0][0], allow=set())
    assert stripped == ''
    # Built at run time: an equal constant tuple would be the source row itself.
    assert 1 not in match_rows(original, [('> ' + stripped, 0)])


def test_a_label_matches_when_no_other_row_explains_it(match_rows):
    # An intact icon row: the plain sibling cannot render as "<dice>Alpha".
    original = [('{image=dice.png}Alpha', 0), ('Alpha', 0)]
    assert match_rows(original, [('{image=dice.png}Alpha', 0)]) == {0: 0}
    # Letters ahead of a label make a different label, not a marker.
    assert match_rows([('go', 0), ('Let go', 0)], [('Let go', 0)]) == {1: 0}
    assert match_rows([('Alpha', 0), ('> Alpha', 0)], [('Alpha', 0)]) == {0: 0}


def test_an_icon_row_still_matches_by_tuple_or_captured_action(match_rows):
    original = [('{image=dice.png}Alpha', 0), ('Alpha', 0)]
    assert match_rows(original, [original[1]]) == {1: 0}
    first, second = ChoiceReturn(0), ChoiceReturn(0)
    captured = [('{image=dice.png}Alpha', first), ('Alpha', second)]
    assert match_rows(captured, [(filter_text_tags(captured[0][0], allow=set()), first)]) == {0: 0}


def test_unique_rows_can_be_reordered_and_dropped(match_rows):
    assert match_rows([('Alpha', 0), ('Beta', 1), ('Gamma', 2)],
                      [('{b}Gamma{/b}', 2), ('Alpha', 0)]) == {0: 1, 2: 0}


@pytest.mark.parametrize('captured', [False, True])
def test_identity_proves_rows_even_with_colliding_labels(match_rows, captured):
    sources = [('Attack', ChoiceReturn(i) if captured else i) for i in range(2)]
    candidates = [('relabeled', row[1]) for row in reversed(sources)] if captured else list(reversed(sources))
    assert match_rows(sources, candidates) == {0: 1, 1: 0}


@pytest.mark.parametrize('side', ['source', 'target'])
@pytest.mark.parametrize('proof', ['tuple', 'action'])
def test_duplicate_identity_is_ambiguous_in_either_direction(match_rows, side, proof):
    action = ChoiceReturn(0)
    row = ('Alpha', action)
    rows = [row, row if proof == 'tuple' else ('Beta', action)]
    other = row if proof == 'tuple' else ('Other', action)
    result = match_rows(rows, [other]) if side == 'source' else match_rows([other], rows)
    assert result == {}


@pytest.mark.parametrize('bad', ['Unclosed {', b'non-ascii-\xff'])
def test_unusable_labels_refuse_without_escaping_or_disabling_identity(match_rows, bad):
    original = (bad, 0)
    assert match_rows([original], [(bad, 0)]) == {}
    assert match_rows([original], [original]) == {0: 0}
    action = ChoiceReturn(0)
    assert match_rows([(bad, action)], [('relabeled', action)]) == {0: 0}


def test_raw_label_proof_preserves_interpolation_versus_literal_brackets(match_rows):
    assert match_rows([('Use [word]', 0), ('Use [[word]', 1)],
                      [('Use [[word]', 0), ('Use [word]', 1)]) == {}
