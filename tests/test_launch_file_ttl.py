"""A launch file cannot extend its own lifetime with a "ttl" field."""
import json
import time

from vnflight.lib import _launch_file_awaiting_claim


def test_writer_side_ignores_a_planted_ttl(tmp_path):
    target = tmp_path / "vnflight_launch.json"
    target.write_text(json.dumps({"written_at": time.time() - 3600, "ttl": 10 ** 9}), encoding="utf-8")
    assert _launch_file_awaiting_claim(target) is False
    target.write_text(json.dumps({"written_at": time.time() - 60}), encoding="utf-8")
    assert _launch_file_awaiting_claim(target) is True
