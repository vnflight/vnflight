"""An auto-taken option is told where it happened in the story."""
from vnflight.format import build_wait_data, format_wait_text


def _events():
    # The game takes the question automatically before the reply arrives.
    return [
        {'type': 'narration', 'text': 'Maren puts down the brush.', '_seq': 10},
        {'type': 'auto_skipped', 'label': '“Need more paint today?”', '_seq': 11},
        {'type': 'dialogue', 'character': 'Maren', 'text': 'Always.', '_seq': 12},
    ]


def test_auto_take_note_sits_between_the_question_and_the_answer():
    data = build_wait_data(_events())
    assert data['status']['auto_skipped'] == ['“Need more paint today?”']
    rendered = format_wait_text(data)
    assert rendered['text'].splitlines() == [
        'Maren puts down the brush.',
        '(only option, taken automatically: “Need more paint today?”)',
        '[Maren] Always.',
    ]
    assert 'status' not in rendered


def test_repeated_auto_take_of_the_same_label_is_told_each_time():
    events = _events() + [
        {'type': 'auto_skipped', 'label': '“Need more paint today?”', '_seq': 13},
        {'type': 'dialogue', 'character': 'Maren', 'text': 'Still yes.', '_seq': 14},
    ]
    lines = format_wait_text(build_wait_data(events))['text'].splitlines()
    assert lines.count('(only option, taken automatically: “Need more paint today?”)') == 2
    assert lines[-1] == '[Maren] Still yes.'
