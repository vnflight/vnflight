"""--help keeps both the verb list and the exit-code contract."""
from vnflight.cli import build_parser


def test_help_lists_verbs_and_exit_codes():
    text = build_parser().format_help()
    assert "3 outcome unconfirmed" in text
    assert "Never repeat an unconfirmed operation with a new identity." in text
    assert "launch" in text
