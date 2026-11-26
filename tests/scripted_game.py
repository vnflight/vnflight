"""A scripted game on a real loopback bridge, driven through the public handlers."""
import threading

from vnflight import format as vf
from vnflight import handlers

from credential_helpers import provision

AUTO = dict(auto_advance_requested=True, mode="shim", native_afm_enabled=False,
            pause_reason=None, line_awaits_click=False)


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
        self.thread.join(3)
