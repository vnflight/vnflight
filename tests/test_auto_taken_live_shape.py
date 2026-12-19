"""The auto-taken record on the act result shape a real game produced.

The fixture is two composed button-act results captured where the act rule ran
(game text replaced). Their story survives only as text and render sections:
no story rows, and no wait recorded the take on the session.
"""
import copy
import json
import re
from pathlib import Path

from vnflight import handlers
from test_handlers import MockClient

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'auto_taken_button_act.json').read_text(
    encoding='utf-8'))
TAKEN_LINE = re.compile(r'\(only option, taken automatically: (.*)\)$', re.S)


def _captured(case):
    return copy.deepcopy(FIXTURE[case])


def _as_built_now(result):
    # The capture predates auto_taken_label; story_section now adds it to the
    # section of every auto_skipped row.
    for section in result['_story_render_sections']:
        match = TAKEN_LINE.match(section['text'])
        if match and any(i.endswith(':auto_skipped') for i in section.get('occurrence_ids') or ()):
            section['auto_taken_label'] = match.group(1)
    return result


def _settled(result):
    handlers._drop_auto_taken_from_act_result(handlers.HandlerContext(MockClient()), result)
    return handlers.render_tool_result_text(result)


def test_the_capture_reports_one_option_as_both_taken_and_pending():
    text = handlers.render_tool_result_text(_captured('taken_row'))
    assert 'only option, taken automatically: Reply 1.' in text
    assert 'will be taken automatically: Reply 1.' in text
    assert 'story' not in FIXTURE['taken_row'] and '_story_rows' not in FIXTURE['taken_row']


def test_a_row_the_response_shows_as_taken_is_not_offered_again():
    text = _settled(_as_built_now(_captured('taken_row')))
    assert 'will be taken automatically' not in text and 'SCENE CONTINUES' not in text
    assert text.count('Reply 1.') == 1
    assert 'No choice yet' in text


def test_the_genuinely_upcoming_row_stays_visible():
    text = _settled(_as_built_now(_captured('upcoming_row')))
    assert '(only option, will be taken automatically: Reply 3.)' in text
    assert 'This moves on by itself' in text
