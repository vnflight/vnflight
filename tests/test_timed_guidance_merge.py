"""An observed-start timed decision adds its note without erasing earlier guidance."""
from types import SimpleNamespace as NS

from vnflight import presented_table


def test_fixed_rollback_guidance_survives_the_timed_note():
    ctx = NS(client=NS(observe_timed_choice=lambda timed: True), _presentation_lane_epoch=0)
    rendered = {"timed_choice": {"mode": "real_time", "start": "observed", "held": True, "observed": False},
                "pacing_guidance": "This restored interaction is in a fixed-rollback region: "
                                   "its recorded answer cannot be changed. Use replay() to follow "
                                   "the recorded continuation."}
    presented_table.publish_binding(ctx, None, rendered)
    assert "Use replay()" in rendered["pacing_guidance"]
    assert "countdown starts" in rendered["pacing_guidance"]


def test_formatter_timed_sentence_is_replaced_not_duplicated():
    ctx = NS(client=NS(observe_timed_choice=lambda timed: True), _presentation_lane_epoch=0)
    rendered = {"timed_choice": {"mode": "real_time", "start": "observed", "held": True, "observed": False},
                "pacing_guidance": "This decision has about 10 seconds remaining. The timer is held "
                                   "until this decision is delivered to the agent."}
    presented_table.publish_binding(ctx, None, rendered)
    assert rendered["pacing_guidance"].count("timer") + rendered["pacing_guidance"].count("countdown") == 1
