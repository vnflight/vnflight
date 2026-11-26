"""Agent-facing numbers never print in exponent form.

``%g`` turned a gold delta into "(gold +1.23457e+06)" and an item count into
"Gold coin x1.23457e+06" while the footer and JSON were exact.
"""
from decimal import Decimal
from fractions import Fraction

import pytest

from vnflight.format import build_wait_data, format_wait_text
from vnflight.presentation import stat_delta_line
from vnflight.render_text import display_number


@pytest.mark.parametrize("value,signed,text", [
    (1234567, True, "+1234567"), (-1234567, True, "-1234567"), (1234567.0, False, "1234567"),
    (10 ** 20, False, "100000000000000000000"), (1e20, False, "100000000000000000000"),
    (2.5, False, "2.5"), (2.5, True, "+2.5"), (-0.25, True, "-0.25"), (3, False, "3"),
    (0.1 + 0.2, False, "0.3"), (1234567.5, True, "+1234567.5"), (0.00001, False, "0.00001"),
    (12.3456789, False, "12.3457"), (0, True, "+0"),
    # Bools as %g printed them, other number types keep the sign,
    # and beyond a readable positional range the shortest repr is used.
    (True, True, "+1"), (False, False, "0"), (Fraction(5, 2), True, "+2.5"),
    (Decimal("1234567"), True, "+1234567"), (Decimal("2.5"), True, "+2.5"),
    (1e300, False, "1e+300"), (1.5e-12, False, "1.5e-12"), (float("inf"), True, "+inf"),
])
def test_display_number_is_exact_for_integers_and_never_exponential(value, signed, text):
    assert display_number(value, signed=signed) == text


def test_story_stat_delta_prints_large_gold_exactly():
    assert stat_delta_line([{"stat": "gold", "delta": 1234567}]) == "(gold +1234567)"
    assert stat_delta_line([{"stat": "gold", "delta": -1234567.0}]) == "(gold -1234567)"
    assert stat_delta_line([{"stat": "mood", "delta": 2.5}]) == "(mood +2.5)"


def test_status_stat_delta_prints_large_gold_exactly():
    data = build_wait_data([{"type": "stats_update", "changed": {"gold": 1234667},
                             "previous": {"gold": 100}}])
    assert format_wait_text(data)["status"] == "(stats updated: gold: 1234667 (+1234567))"


def test_inventory_count_and_delta_print_exactly():
    data = build_wait_data([{
        "type": "inventory_update",
        "inventory": [{"name": "Gold coin", "quantity": 1234567}],
        "changed": [{"name": "Gold coin", "quantity": 1234567}],
        "removed": [{"name": "Gold coin", "quantity": 1}],
    }])
    assert format_wait_text(data)["status"] == "[inventory updated] Gold coin x1234567 (+1234566)"


def test_stat_values_print_without_exponent():
    data = build_wait_data([{"type": "stats_update", "changed": {"gold": 1e16, "rich": True},
                             "previous": {"gold": 0.0}}])
    status = format_wait_text(data)["status"]
    assert "gold: 10000000000000000 (+10000000000000000)" in status, status
    assert "rich: True" in status, status
