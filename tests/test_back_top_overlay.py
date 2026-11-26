"""back closes the topmost registered overlay.

Showing screens come topmost first; the owner loop kept the
last match, so with two registered overlays back hid the bottom one and still
reported success.
"""
from test_modal_reachability import engine


def test_the_interaction_owner_names_the_topmost_registered_overlay():
    e = engine()
    e.add("map_panel")
    e.add("journal")  # shown later: topmost
    e.ns["_vnf_overlay_screens"].update(["journal", "map_panel"])
    assert e.ns["_vnf_interaction_owner"]()["overlay"] == "journal"
