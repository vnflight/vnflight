"""A game that trims the head of nvl_list keeps the page's suffix: no republish."""
from test_shim_static import load_shim_functions


def delta():
    return load_shim_functions("_vnf_nvl_delta_start")["_vnf_nvl_delta_start"]


def test_head_trim_retains_the_old_suffix():
    previous = [("E", "line %d" % i) for i in range(1, 11)]
    current = previous[1:] + [("E", "line 11")]
    assert delta()(previous, current, len(previous)) == 9  # only "line 11" is new


def test_one_matching_row_after_a_turnover_is_not_trusted():
    previous = [("E", "a"), ("E", "b"), ("E", "Yes.")]
    current = [("E", "Yes."), ("E", "new")]
    assert delta()(previous, current, len(previous)) == 0  # replay rather than skip


def test_plain_append_is_unchanged():
    previous = [("E", "a"), ("E", "b")]
    assert delta()(previous, previous + [("E", "c")], 2) == 2


def test_two_row_cap_trim_before_the_say_is_retained():
    previous = [("E", "line 1"), ("E", "line 2")]
    assert delta()(previous, previous[1:], 2) == 1  # pure trim: nothing new yet


def test_trim_plus_repeated_new_rows_replays():
    previous = [("E", "A"), ("E", "C"), ("E", "C"), ("E", "C")]
    current = [("E", "C")] * 4  # two dropped, two identical new messages
    assert delta()(previous, current, 4) == 0
