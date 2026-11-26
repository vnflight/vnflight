"""Check the proposed independent oracle before binding it to production.

These tests do not claim the current shim implements this contract. Native
wrapper/publication facts and a production transition adapter remain required.
"""
from hypothesis import given, settings, strategies as st

from autoskip_handover_oracle import ArmedMenu


def observe(menu, now, clear, **kwargs):
    return menu.observe(now, owner=kwargs.pop("owner", 7),
                        depth=kwargs.pop("depth", 2), clear=clear, **kwargs)


def test_both_pacing_and_continuous_block_duration_are_required():
    menu = ArmedMenu(7, 2, 4.0)
    menu, effects = observe(menu, 0.0, False)
    assert not effects
    menu, effects = observe(menu, 3.9, False)
    assert not effects
    menu, effects = observe(menu, 4.0, False)
    assert effects == (("request", 7),)
    assert menu.terminal == "requested"

    menu = ArmedMenu(7, 2, 4.0)
    menu, _ = observe(menu, 3.8, None)
    menu, effects = observe(menu, 4.0, None)
    assert not effects
    menu, effects = observe(menu, 4.8, None)
    assert effects == (("request", 7),)


def test_clear_and_unobserved_nested_context_break_continuity():
    for interrupt in (dict(clear=True), dict(clear=False, depth=3)):
        menu, _ = observe(ArmedMenu(7, 2, 4.0), 2.0, False)
        menu, _ = observe(menu, 3.0, **interrupt)
        menu, effects = observe(menu, 3.5, False)
        assert not effects
        menu, effects = observe(menu, 4.0, False)
        assert not effects
        menu, effects = observe(menu, 4.5, False)
        assert effects == (("request", 7),)


def test_short_block_recovers_original_auto_resolution_once():
    menu, _ = observe(ArmedMenu(7, 2, 4.0), 4.0, None)
    menu, effects = observe(menu, 4.5, True)
    assert effects == (("resolve", 7),)
    menu, effects = observe(menu, 7.0, True)
    assert not effects


def test_handover_never_resolves_on_later_recovery():
    menu, _ = observe(ArmedMenu(7, 2, 0.0), 0.0, False)
    menu, effects = observe(menu, 1.0, False)
    assert effects == (("request", 7),)
    menu, effects = observe(menu, 2.0, True)
    assert not effects


def test_replacement_and_disable_retire_only_the_old_operation():
    old, _ = observe(ArmedMenu(7, 2, 0.0), 0.0, False)
    old, effects = observe(old, 2.0, False, owner=8)
    assert old.terminal == "cancelled" and not effects
    newer = ArmedMenu(8, 2, 3.0)
    old, effects = observe(old, 3.0, True, owner=8)
    assert not effects and newer.terminal is None
    newer, effects = observe(newer, 3.0, True, owner=8)
    assert effects == (("resolve", 8),)

    disabled, effects = observe(ArmedMenu(7, 2, 0.0), 2.0, True, enabled=False)
    assert disabled.terminal == "cancelled" and not effects
    disabled, effects = observe(disabled, 3.0, True)
    assert not effects


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 15),
                         st.sampled_from((True, False, None)),
                         st.booleans(), st.booleans(), st.booleans()),
                min_size=1, max_size=60))
def test_generated_transitions_never_dispatch_blocked_or_stale(samples):
    menu = ArmedMenu(7, 2, 4.0)
    now = 0.0
    history = []
    for step, clear, same_owner, same_depth, enabled in samples:
        now += step / 10.0
        prior = menu
        menu, effects = observe(menu, now, clear, owner=7 if same_owner else 8,
                                depth=2 if same_depth else 3, enabled=enabled)
        history.extend(effects)
        assert len(history) <= 1
        if effects:
            assert enabled and same_owner and same_depth
            assert prior.terminal is None and now >= prior.deadline
            kind, effect_owner = effects[0]
            assert effect_owner == 7
            if kind == "resolve":
                assert clear is True
            else:
                assert kind == "request" and clear is not True
                assert prior.blocked_since is not None
                assert now - prior.blocked_since >= 1.0
        if not enabled or not same_owner:
            assert not effects
