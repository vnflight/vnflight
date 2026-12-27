"""A scripted game on a real loopback bridge, driven through the public handlers."""
import heapq
import itertools
import threading
import time

_REAL_TIME = time

import pytest

from vnflight import format as vf
from vnflight import handlers

from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401

AUTO = dict(auto_advance_requested=True, mode="shim", native_afm_enabled=False,
            pause_reason=None, line_awaits_click=False)
HELD = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False,
            pause_reason=None, line_awaits_click=True)


class ScheduledHostClock:
    """Deterministic virtual monotonic + wall clock with scheduled peer callbacks."""

    def __init__(self) -> None:
        self.now = _REAL_TIME.monotonic()
        self.wall = _REAL_TIME.time()
        self._seq = itertools.count()
        self._queue: list[tuple[float, int, object]] = []

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        return self.now

    def time(self) -> float:
        return self.wall

    def after(self, delay: float, callback) -> None:
        due = self.now + max(0.0, float(delay))
        heapq.heappush(self._queue, (due, next(self._seq), callback))

    def flush_due(self) -> None:
        while self._queue and self._queue[0][0] <= self.now + 1e-12:
            due, _, cb = heapq.heappop(self._queue)
            if due > self.now:
                self.wall += due - self.now
                self.now = due
            cb()

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        target = self.now + float(seconds)
        while self._queue and self._queue[0][0] <= target + 1e-12:
            due, _, cb = heapq.heappop(self._queue)
            if due > self.now:
                self.wall += due - self.now
                self.now = due
            cb()
        if target > self.now:
            self.wall += target - self.now
            self.now = target

    def __getattr__(self, attr: str):
        return getattr(_REAL_TIME, attr)


def install_virtual_host_clock(monkeypatch, server=None) -> ScheduledHostClock:
    import scripted_game as self_mod
    from vnflight import (
        act_settle,
        bridge as bridge_mod,
        cli,
        client,
        handlers as handlers_mod,
        presentation_lane,
        settle,
        slot_transactions,
    )

    clock = ScheduledHostClock()
    for mod in (
        act_settle,
        bridge_mod,
        cli,
        client,
        handlers_mod,
        presentation_lane,
        settle,
        slot_transactions,
        self_mod,
    ):
        monkeypatch.setattr(mod, "time", clock)
    if server is not None and hasattr(server, "shutdown_grace_seconds"):
        server.shutdown_grace_seconds = 3600.0
    return clock


class Game:
    """A scripted game peer writing straight into the slot's GameState."""

    def __init__(self, server, name, monkeypatch):
        monkeypatch.setattr(vf, "_TEXT_INTERFACE", ["mcp"])
        self.client = provision(server, name)
        self.state = server.slots.get(self.client.credential.binding.slot_id)
        self.ctx = handlers.HandlerContext(self.client)
        self.seq = 0
        self.serial = 1
        self.sid = self.client.fixture_shim_instance
        self.script = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.log = []
        self.thread.start()

    def ev(self, kind, **fields):
        self.seq += 1
        row = dict(type=kind, _source_id=self.sid, _shim_instance=self.sid, _source_lane='story',
                   _source_seq=self.seq, timeline_serial=0)
        row.update(fields)
        self.state.push_event(row)

    def frame(self, interactions=(), buttons=(), new=False, status=AUTO, **extra):
        if new:
            self.serial += 1
        self.ev('game_state', interactions=list(interactions), screen_buttons=list(buttons),
                interaction_serial=self.serial, playback_status=dict(status), **extra)

    def menu(self, rid, labels, status=AUTO, extra_inter=(), extra_btn=(), disabled=()):
        items = [dict(label=l, is_disabled=l in disabled, is_caption=False) for l in labels]
        enabled = [l for l in labels if l not in disabled]
        choices = [dict(id=str(i), index=i, choice_index=i, source="choice", type="choice",
                        display_label=l, disabled=l in disabled) for i, l in enumerate(labels, 1)]
        self.serial += 1
        self.seq += 1
        self.state.set_pending_request({
            "type": "choice_request", "id": rid, "full_items": items, "choices": enabled,
            "timeline_serial": 0, "interactions": choices + list(extra_inter),
            "_source_id": self.sid, "_shim_instance": self.sid, "_source_lane": "story",
            "_source_seq": self.seq})
        self.frame(choices + list(extra_inter), extra_btn, status=status, choices=enabled,
                   full_items=items, choice_request_id=rid)

    def _run(self):
        while not self.stop.wait(0.02):
            command = self.state.consume_command()
            if not command:
                continue
            self.log.append(command)
            handler = self.script.get(command.get("name"))
            if handler:
                handler(self, command)

    def ack_choice(self, command, label):
        nonce = command["nonce"]
        self.ev('command_result', command='act', nonce=nonce, success=True, execution_pending=True,
                resolved_as='choice', interaction_type='choice', label=label)
        self.ev('command_result', command='act', nonce=nonce, success=True, execution_pending=False,
                target_hovered=True, click_executed=True, resolved_as='choice',
                interaction_type='choice', click_render_pending=True, label=label)
        req = self.state.pending_request
        if req:
            self.ev('choice_resolved', request_id=req.get("id"), id=req.get("id"), label=label,
                    resolved_by="shim")

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(3)


class VirtualGame(Game):
    """Thread-free deterministic peer driven by ScheduledHostClock."""

    def __init__(self, server, name, monkeypatch, clock: ScheduledHostClock):
        monkeypatch.setattr(vf, "_TEXT_INTERFACE", ["mcp"])
        self.clock = clock
        self.client = provision(server, name)
        self.state = server.slots.get(self.client.credential.binding.slot_id)
        self.ctx = handlers.HandlerContext(self.client)
        self.seq = 0
        self.serial = 1
        self.sid = self.client.fixture_shim_instance
        self.script = {}
        self.stop = threading.Event()
        self.thread = None
        self.log = []
        self._wrap_client(self.client)

    def _wrap_client(self, client_obj) -> None:
        orig_post = client_obj._post

        def hooked_post(path, body, **kwargs):
            answer = orig_post(path, body, **kwargs)
            if path == "/command" and isinstance(answer, tuple) and answer[0] == 200:
                self.clock.after(0.02, self.drain_commands)
            return answer

        client_obj._post = hooked_post

    def after(self, delay: float, callback) -> None:
        self.clock.after(delay, callback)

    def drain_commands(self) -> None:
        if self.stop.is_set():
            return
        while True:
            command = self.state.consume_command()
            if not command:
                break
            self.log.append(command)
            handler = self.script.get(command.get("name"))
            if handler:
                handler(self, command)


def call(ctx, name, params=None):
    started = time.monotonic()
    result = handlers.handle_tool(ctx, name, dict(params or {}))
    return result, handlers.render_tool_result_text(result), time.monotonic() - started


@pytest.fixture
def virtual_clock(running_bridge, monkeypatch):  # noqa: F811
    return install_virtual_host_clock(monkeypatch, server=running_bridge)


@pytest.fixture
def virtual_game(running_bridge, monkeypatch, virtual_clock):  # noqa: F811
    games = []

    def make(name):
        games.append(VirtualGame(running_bridge, name, monkeypatch, virtual_clock))
        return games[-1]

    yield make
    for g in games:
        g.close()


@pytest.fixture
def game(running_bridge, monkeypatch):  # noqa: F811
    games = []

    def make(name):
        games.append(Game(running_bridge, name, monkeypatch))
        return games[-1]
    yield make
    for g in games:
        g.close()


def _travel_rows(category):
    rows = [dict(id="travel:%s" % n, index=i, source="button", type="other", screen="travel",
                 display_label=n, action_names=["Return"], action_strs=["Return %s" % n],
                 category=category) for i, n in enumerate(("Lake", "Forest"), 1)]
    buttons = [dict(id=r["id"], screen="travel", label=r["display_label"], actions=["Return"],
                    action_strs=r["action_strs"], index=r["index"], category=category)
               for r in rows]
    return rows, buttons
