"""An auto-taken option is told where it happened in the story."""
from vnflight.format import build_wait_data, format_wait_text


def _events():
    # Roadwarden: Leto's question was auto-taken; Tulia's answer followed.
    return [
        {'type': 'narration', 'text': 'Tulia looks up from the nets.', '_seq': 10},
        {'type': 'auto_skipped', 'label': '“Need help with fishing today?”', '_seq': 11},
        {'type': 'dialogue', 'character': 'Tulia', 'text': 'Always.', '_seq': 12},
    ]


def test_auto_take_note_sits_between_the_question_and_the_answer():
    data = build_wait_data(_events())
    assert data['status']['auto_skipped'] == ['“Need help with fishing today?”']
    rendered = format_wait_text(data)
    assert rendered['text'].splitlines() == [
        'Tulia looks up from the nets.',
        '(only option, taken automatically: “Need help with fishing today?”)',
        '[Tulia] Always.',
    ]
    assert 'status' not in rendered


def test_repeated_auto_take_of_the_same_label_is_told_each_time():
    events = _events() + [
        {'type': 'auto_skipped', 'label': '“Need help with fishing today?”', '_seq': 13},
        {'type': 'dialogue', 'character': 'Tulia', 'text': 'Still yes.', '_seq': 14},
    ]
    lines = format_wait_text(build_wait_data(events))['text'].splitlines()
    assert lines.count('(only option, taken automatically: “Need help with fishing today?”)') == 2
    assert lines[-1] == '[Tulia] Still yes.'
