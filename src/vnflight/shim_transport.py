"""Per-reservation admission of shim incarnations and ordered delivery lanes.

An exclusive reservation lease serializes claims with live deliveries. Each
slot's delivery lock serializes check/apply/commit independently of polls. Positions
are committed only after a successful HTTP effect; retries of failed effects
remain admissible. This is transport identity, not malformed-payload recovery.
"""

class ShimTransportWindow:
    RETENTION = 4096

    def __init__(self):
        self.instance = None
        self.retired = set()
        self.positions = {}
        self.committed = {}
        self.report = {"state": "healthy"}

    @staticmethod
    def valid_instance(value):
        return isinstance(value, str) and 0 < len(value) <= 128

    def claim_error(self, instance, replaces=None):
        if not self.valid_instance(instance):
            return "invalid_shim_instance"
        if instance in self.retired:
            return "retired_shim_instance"
        if self.instance is not None and instance != self.instance:
            lineage = [replaces] if isinstance(replaces, str) else replaces
            if (not isinstance(lineage, list) or not 1 <= len(lineage) <= 8
                    or not all(self.valid_instance(item) for item in lineage)
                    or self.instance not in lineage):
                return "shim_predecessor_mismatch"
        return None

    def claim(self, instance, replaces=None):
        error = self.claim_error(instance, replaces)
        if error:
            raise ValueError(error)
        if instance == self.instance:
            return False
        if self.instance is not None:
            self.retired.add(self.instance)
        self.instance = instance
        self.positions.clear()
        self.committed.clear()
        self.report = {"state": "healthy"}
        return True

    def check(self, route, payload):
        instance = payload.get("_shim_instance")
        if not self.valid_instance(instance):
            return "invalid_shim_instance"
        if instance != self.instance:
            return "retired_shim_instance" if instance in self.retired else "unclaimed_shim_instance"
        # Diagnostics bypass the story lane and have their own monotonic clock.
        if route == "/transport":
            serial = payload.get("report_seq")
            if type(serial) is not int or serial < 1:
                return "invalid_transport_position"
            if serial <= self.report.get("report_seq", 0):
                return "stale_transport_report"
            return None
        lane, seq = payload.get("_source_lane"), payload.get("_source_seq")
        if not isinstance(lane, str) or lane not in {"story", "screenshot"} or type(seq) is not int or seq < 1:
            return "invalid_shim_position"
        if (route != "/event" or payload.get("type") != "screenshot") and lane != "story":
            return "invalid_shim_lane"
        if route == "/event" and payload.get("type") == "screenshot" and lane != "screenshot":
            return "invalid_shim_lane"
        if seq in self.committed.get(lane, ()):
            return "duplicate_shim_position"
        floor = self.positions.get(lane, 0)
        # Screenshots are replaceable observations, unlike story rows. A late
        # unseen frame must not overwrite a newer frame.
        if lane == "screenshot" and seq <= floor:
            return "stale_screenshot_position"
        if seq <= floor - self.RETENTION:
            return "expired_shim_position"
        return None

    def commit(self, route, payload):
        if route != "/transport":
            lane = payload["_source_lane"]
            self.positions[lane] = max(self.positions.get(lane, 0), payload["_source_seq"])
            seen = self.committed.setdefault(lane, set())
            seen.add(payload["_source_seq"])
            cutoff = self.positions[lane] - self.RETENTION
            seen.difference_update(seq for seq in tuple(seen) if seq <= cutoff)
