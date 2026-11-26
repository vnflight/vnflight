"""A disappearing custom menu does not turn persistent HUD into its outcome."""
import pytest

from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from test_target_hover_activation import setup


@pytest.mark.parametrize('annotation', ['absent', None, False, True])
@pytest.mark.parametrize('successor', ['hud', 'reordered_hud', 'revision_churn',
    'new_navigation', 'new_words', 'disabled_words', 'pre_receipt_words'])
def test_custom_return_needs_new_postreceipt_actionable_content(monkeypatch, annotation, successor):
    now = fake_clock(monkeypatch)
    p = scenario()
    def row(label, screen, kind='other', **extra):
        return dict(id=screen+':'+label, display_label=label, screen=screen,
                    source='button', type=kind, **extra)
    hud = [row(label, 'hud') for label in ('Map', 'Journal', 'Inventory')]
    choices = [row(label, 'choose', 'choice') for label in ('Go left', 'Go right')]
    p.event('game_state', interactions=choices + hud)
    p.admit()
    next_rows = list(hud)
    if successor == 'reordered_hud': next_rows.reverse()
    elif successor == 'revision_churn': next_rows = [dict(r, id='new-'+r['id'], binding_revision=91) for r in hud]
    elif successor == 'new_navigation': next_rows += [row('Save', 'quick_menu', 'nav')]
    elif successor in ('new_words', 'pre_receipt_words'): next_rows += [row('happiness', '_focus_list')]
    elif successor == 'disabled_words': next_rows += [row('happiness', '_focus_list', disabled=True)]
    if successor == 'pre_receipt_words': p.event('game_state', interactions=next_rows)
    flags = {} if annotation == 'absent' else dict(wait_after_action=annotation, story_entry=annotation)
    p.final(interaction_type='choice', **flags)
    if successor != 'pre_receipt_words': p.event('game_state', interactions=next_rows)
    now[0] += 2
    result = p.game.get_action_transaction('one')
    expected = 'settled' if successor == 'new_words' and annotation is not True else 'applied'
    assert result['transaction_state'] == expected, result


@pytest.mark.parametrize('annotation', ['absent', None, False, True])
def test_button_receipt_preserves_optional_story_annotations(annotation):
    p = setup()
    p.e.publish()
    row = p.ns['_vnf_runtime']._vnf_current_interactions[0]
    if annotation != 'absent':
        row.update(wait_after_action=annotation, story_entry=annotation)
    p.ns['_vnf_cmd_act']('act', dict(id=row['id'], nonce='metadata'))
    receipt = next(r for r in p.e.p.events if r.get('command') == 'act' and r.get('execution_pending'))
    expected = None if annotation == 'absent' else annotation
    assert receipt.get('wait_after_action') is expected
    assert receipt.get('story_entry') is expected


@pytest.mark.parametrize('annotation', [None, False, True])
def test_native_navigation_completion_preserves_unannotated_controls(monkeypatch, annotation):
    fake_clock(monkeypatch)
    p = scenario(); p.admit()
    p.final(interaction_type='nav', wait_after_action=annotation, story_entry=annotation)
    p.event('navigation_completed', nonce='one')
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == ('applied' if annotation else 'settled')


def test_unannotated_text_only_click_still_settles_on_owned_render(monkeypatch):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit()
    p.final(wait_after_action=None, story_entry=None, click_render_pending=True)
    p.screen(click_completed_nonce='one', dialogue={'who': '', 'what': 'Changed text'})
    now[0] += 2
    result = p.game.get_action_transaction('one')
    assert result['transaction_state'] == 'settled'
    assert result['settled_by'] == 'click_render_completed'
