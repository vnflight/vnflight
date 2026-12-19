"""Rotation must protect a shared store even if the game syncs during a rename."""
import pytest

from test_quick_save_rotation_check import CaseUnknownLocation, put, shared_engine, snapshot, TAG


class AddedLocation(CaseUnknownLocation):
    def json(self, slot):
        info = super().json(slot)
        if info and self.saves[slot].startswith("agent"):
            info["_vnf_owner"] = TAG
        return info


@pytest.mark.parametrize("version", ["7.5.2", "8.5.2"])
@pytest.mark.parametrize("present", [False, True])
def test_shared_rotation_cannot_overwrite_a_synced_player_save(tmp_path, version, present):
    save, a, b, _, written = shared_engine(version, tmp_path)
    cloud = AddedLocation()
    cloud.saves["quick-1"] = "agent copy"
    if present:
        cloud.saves["quick-2"] = "player only"
    put(a, "quick-1", "agent source", 1700000100)
    save.ns["renpy"].loadsave.location.locations.append(cloud)
    # A native move can cause an immediate sync before the game location moves.
    a.sync = lambda: cloud.saves.update({"quick-2": "player only"})
    previous = snapshot(tmp_path), cloud.saves.copy()
    result = save()
    assert (snapshot(tmp_path), cloud.saves) == previous
    assert not written
    assert result["reason"] == ("save_not_own" if present else "existing_saves_unverifiable")


@pytest.mark.parametrize("failure", ["rotation", "write", None])
def test_authorized_game_backend_can_rotate_but_cannot_prove_no_change(tmp_path, failure):
    save, a, b, _, written = shared_engine("8.5.2", tmp_path)
    cloud = AddedLocation()
    cloud.saves["quick-1"] = "agent source"
    sdk = save.ns["renpy"].loadsave
    sdk.location.locations.append(cloud)
    sdk.slot_json = cloud.json
    cycle = sdk.cycle_saves

    def rotate(*args):
        cycle(*args)
        if failure == "rotation":
            raise IOError("after opaque rename")

    def write(*args, **kwargs):
        if failure == "write":
            return dict(success=False, mutation_may_have_applied=False, reason="save_write_refused")
        written.append("quick-1")

    sdk.cycle_saves = rotate
    save.ns["_vnf_verified_save"] = write
    result = save(other=True)
    assert cloud.saves == {"quick-2": "agent source"}
    if failure:
        assert result["outcome_unconfirmed"] and result["mutation_may_have_applied"]
        assert result["retry_safe"] is False
        assert not result.get("quick_saves_rotated")  # no positive native evidence
    else:
        assert result["success"] and written == ["quick-1"]
