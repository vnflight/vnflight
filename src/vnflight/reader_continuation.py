"""MCP reading continuity across restarts for opt-in visual sessions.

Records completed response assembly, not remote transport acknowledgement.
Losing a response in transport can still require transcript recovery. Restoring
this checkpoint never replays a command or restores a submission payload.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from .client_decisions import command_receipt_watches
from .credentials import CredentialRole, session_lock, write_private_document
from .delivery_ownership import validate_ownership_tuples
from .overlay_presentation import OverlayPresentationState
from .presented_table import check_shown_decision, restore_shown_decision, shown_decision_snapshot


# Held rows and scoped-delivery receipts must travel with the cursor. Saving
# only the cursor loses parked story and repeats previously delivered drains.
_CLIENT_FIELDS = (
    'cursor', 'instance_id', '_instance_reset_generation', 'last_request_id',
    '_abandoned_story_floor', '_load_parked_unread', '_reset_gap_cursor', '_reset_gap_held_min',
    '_reset_read_held_min', '_prefetched_events', '_action_delivery_reset_generation', '_state_poll_serial',
    '_delivered_input_results', 'rendered_receipts', '_command_receipt_watches',
    '_active_action_nonces', '_action_ids_by_nonce', '_action_numbers_by_nonce',
    '_action_boundary_floor_by_nonce', '_action_nonce_started',
    '_action_nonce_unknown_streak', '_auto_action_nonce_retired',
    # An undelivered "reading position not restored" notice outlives a restart.
    '_reading_position_lost',
)
_OVERLAY_MAPS = ('durable_receipts', 'recovered_occurrences',
                 'rendered_screen_event_receipts')
_OVERLAY_SETS = ('retained_contributors', 'transcript_rescued_seqs',
                 'terminal_presentation_receipts')
_OVERLAY_TUPLES = ('screen_key', 'ordinary_screen_presentation_receipt')


def _tuple_tree(value):
    return tuple(_tuple_tree(x) for x in value) if isinstance(value, list) else value


def _overlay_snapshot(overlay):
    with overlay.lock:
        result = {name: getattr(overlay, name) for name in overlay.__dataclass_fields__
                  if name != 'lock'}
        for name in _OVERLAY_MAPS:
            result[name] = list(result[name].items())
        for name in _OVERLAY_SETS:
            result[name] = list(result[name])
        return result


def _restore_overlay(saved):
    overlay = OverlayPresentationState()
    if set(saved) != set(overlay.__dataclass_fields__) - {'lock'}:
        raise ValueError('Unknown presentation checkpoint schema')
    for name, value in saved.items():
        if name in _OVERLAY_MAPS:
            value = {_tuple_tree(k): _tuple_tree(v) for k, v in value}
        elif name in _OVERLAY_SETS:
            value = {_tuple_tree(x) for x in value}
        elif name in _OVERLAY_TUPLES:
            value = _tuple_tree(value)
        elif name in ('pending_deliveries', 'provisional_deliveries'):
            for record in value:
                if (not isinstance(record, dict) or not isinstance(record.get('text'), str)
                        or type(record.get('id')) is not int or record['id'] == 0):
                    raise ValueError('Invalid overlay delivery')
                for key in ('_durable_receipt', '_recovered_occurrence', 'screen_key'):
                    if key in record:
                        record[key] = _tuple_tree(record[key])
        default = getattr(overlay, name)
        if default is not None and type(value) is not type(default):
            raise ValueError('Invalid presentation checkpoint field')
        setattr(overlay, name, value)
    return overlay


class ReaderContinuation:
    """One provisioned MCP reader; save inside the serialized presentation lane."""

    MAX_BYTES = 8 * 1024 * 1024

    def __init__(self):
        self._attached = None

    @staticmethod
    def checkpoint(client):
        credential = getattr(client, 'credential', None)
        runtime = getattr(client, 'session_runtime', None)
        if (not getattr(runtime, 'path', None)
                or getattr(credential, 'role', None) != CredentialRole.SLOT):
            return None
        binding = credential.binding
        return (Path(runtime.path).with_suffix('.reader.json'),
                [binding.bridge_url, binding.bridge_launch_id,
                 binding.game_launch_id, binding.slot_id])

    def attach(self, ctx, *, warn=None, mark_new=True, terminal=False):
        client = ctx.client
        checkpoint = self.checkpoint(client)
        if os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') == '1' or checkpoint is None:
            return client.attach_to_running_slot(**({'warn': warn} if warn else {})) if mark_new else True
        if checkpoint == self._attached:
            return True
        try:
            restored = _read_checkpoint(checkpoint)
            if restored is None:
                return self._attach_new(ctx, checkpoint, warn, mark_new)
            saved, fields, shown, overlay, ownership = restored
        except FileNotFoundError:
            return self._attach_new(ctx, checkpoint, warn, mark_new)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            # No trustworthy continuation: use the ordinary fresh-reader attach,
            # not an unbounded replay of old narration into a new context.
            print('Reading checkpoint unavailable; attaching at current state: ' + str(exc),
                  file=sys.stderr)
            attached = self._attach_new(ctx, checkpoint, warn, True)
            if attached:
                # The fresh attach starts at the current decision: tell the
                # reader that unread lines before it may have been skipped.
                client._reading_position_lost = True
            return attached
        for name, value in fields.items():
            setattr(client, name, value)
        client.install_delivered_ownership(ownership)
        if callable(getattr(client, 'restore_text_follows', None)):
            client.restore_text_follows(saved.get('text_follows') or [])
        # Paired with the restored instance: the first read below clears the
        # presented table if the game instance or timeline has since changed.
        restore_shown_decision(client, shown)
        ctx.overlay = overlay
        self._attached = checkpoint
        if terminal:
            # Only a fully validated visual reader checkpoint proves prior
            # opt-in here. Keep saving its final delivery position on archives.
            client.see_visuals = True
        # Restore BEFORE reading: the existing _observe_instance policy handles
        # loads, resets and archive recovery. A temporarily unavailable bridge
        # leaves the saved epoch intact for the next successful poll to check.
        client.state()
        visual = getattr(ctx, 'visual_delivery', None)
        if visual is not None:
            visual.resume(client, saved.get('visual_mark'))
        return True

    def _attach_new(self, ctx, checkpoint, warn, mark_new):
        visual = getattr(ctx, 'visual_delivery', None)
        if mark_new and visual is not None:
            visual.start_new(ctx.client)
        elif visual is not None:
            # No reading checkpoint names an image checkpoint: narration
            # repeats from the reader's start, so pair the images the same way.
            visual._restore(ctx.client, None)
        attached = ctx.client.attach_to_running_slot(**({'warn': warn} if warn else {})) if mark_new else True
        if attached:
            self._attached = checkpoint
            if mark_new and visual is not None:
                visual._save(ctx.client)
        return attached

    def save(self, ctx):
        if (os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') == '1'
                or getattr(ctx, 'reader_attach_pending', None) is not None):
            return
        if not getattr(ctx.client, 'see_visuals', False):
            if getattr(ctx.client, '_see_visuals_observed', False):
                disable_reader(ctx)
            return
        client = ctx.client
        checkpoint = self.checkpoint(client)
        if checkpoint is None or not getattr(client, 'instance_id', None):
            return
        path, binding = checkpoint
        saved = dict(version=1, binding=binding,
                     client={k: getattr(client, k, None) for k in _CLIENT_FIELDS},
                     ownership=list(client._delivered_action_event_ownership),
                     text_follows=(client.text_follows_checkpoint()
                                   if callable(getattr(client, 'text_follows_checkpoint', None)) else []),
                     shown_decision=shown_decision_snapshot(client),
                     overlay=_overlay_snapshot(ctx.overlay),
                     # The image checkpoint this reading position belongs to.
                     visual_mark=getattr(getattr(ctx, 'visual_delivery', None), 'mark', None))
        try:
            saved['client']['_command_receipt_watches'] = command_receipt_watches(
                getattr(client, '_command_receipt_watches', {}))
            if len(json.dumps(saved, ensure_ascii=True).encode('utf-8')) > self.MAX_BYTES:
                raise ValueError('Reading checkpoint exceeds size limit')
            with session_lock(path, timeout=.05):
                write_private_document(path, saved)
        except (OSError, ValueError, TypeError) as exc:
            # Retain the older checkpoint: a restart may repeat its suffix, but
            # must not fast-forward over unread output after a disk failure.
            print('Could not save reading checkpoint: ' + str(exc), file=sys.stderr)


def disable_reader(ctx):
    """Turning off visuals must not resurrect a cursor on the next restart."""
    if os.environ.get('VNFLIGHT_MCP_PRIVATE_PREFLIGHT') == '1':
        return
    checkpoint = ReaderContinuation.checkpoint(ctx.client)
    if checkpoint is not None:
        from .session_runtime import retire_reader_checkpoints
        if not retire_reader_checkpoints(ctx.client.session_runtime.path):
            print('Could not retire disabled visual reading checkpoints.', file=sys.stderr)
    ctx.reader_continuation = None
    visual = getattr(ctx, 'visual_delivery', None)
    if visual is not None:
        visual.reset()
        visual._needs_baseline = True
        # Images were seen off: when they come on, start at the switch.
        visual._baseline_since_enabled = True


def attach_reader(ctx, *, warn=None, mark_new=True):
    # Discover the slot's opt-in without consuming any transcript. Images-off
    # sessions keep the released attach behavior, retiring old visual state only.
    client = ctx.client
    confirmed_off = False
    # A session envelope can already bind the slot without a --slot selector.
    # Discover its setting too, while keeping the fresh-slot cursor policy.
    if mark_new or getattr(getattr(client, 'credential', None), 'role', None) == CredentialRole.SLOT:
        binding = (client.bridge_url, client.slot_prefix, client.credential)
        try:
            code, data = client._get('/state', params={'transcript': 'none'}, timeout=3.0)
        except Exception:
            code, data = 0, None
        known = (code == 200 and isinstance(data, dict)
                 and binding == (client.bridge_url, client.slot_prefix, client.credential))
        setting = data.get('see_visuals') if known else None
        # An ended slot (archives report game_state {}) can no longer say.
        ended = known and (data.get('status') == 'ended' or bool(data.get('reservation_ended')))
        if (known and not ended and type(setting) is not bool
                and isinstance(data.get('game_state'), dict)):
            # A game reporting state without the setting (an older shim) has
            # images off. Only a cleared game_state leaves the setting unknown.
            setting = False
        if type(setting) is not bool:
            checkpoint = ReaderContinuation.checkpoint(client)
            damaged = False
            try:
                protected = _read_checkpoint(checkpoint) is not None
            except FileNotFoundError:
                protected = False
            except OSError:
                protected = True  # Retry a temporarily unavailable file.
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
                # A corrupt file does not establish visual opt-in. Avoid
                # starting image delivery or replacing its visual checkpoint.
                print('Reading checkpoint unavailable; attaching at current state: ' + str(exc),
                      file=sys.stderr)
                protected = False
                damaged = True
            if not protected:
                # No reading position to protect: the ordinary attach. Images
                # start where narration starts: at the current point when the
                # attach fast-forwarded it, else at the start with the story.
                ctx.reader_continuation = None
                visual = getattr(ctx, 'visual_delivery', None)
                if visual is not None:
                    visual.reset()
                ctx.reader_attach_pending = None
                mark_new = mark_new or damaged
                attached = client.attach_to_running_slot(**({'warn': warn} if warn else {})) if mark_new else True
                if damaged and attached:
                    client._reading_position_lost = True
                if visual is not None:
                    visual._needs_baseline = bool(mark_new and attached)
                return attached
            if ended:
                # Archives discard game_state permanently. Recover the reading
                # checkpoint; no future screen can resolve this unknown setting.
                if ctx.reader_continuation is None:
                    ctx.reader_continuation = ReaderContinuation()
                ctx.reader_attach_pending = None
                return ctx.reader_continuation.attach(ctx, warn=warn, mark_new=mark_new, terminal=True)
            # Do not fast-forward over a visual reading position before the
            # game reports its setting. The next public call retries this
            # before consuming any rows.
            ctx.reader_attach_pending = {'mark_new': mark_new}
            if warn:
                warn('Reading attachment deferred until the game setting is available.')
            return False
        client.see_visuals = setting
        client._see_visuals_observed = True
        confirmed_off = setting is False
    if not getattr(client, 'see_visuals', False):
        # A connection outage is not evidence that the user disabled visuals.
        if confirmed_off:
            disable_reader(ctx)
        else:
            ctx.reader_continuation = None
        attached = client.attach_to_running_slot(**({'warn': warn} if warn else {})) if mark_new else True
    else:
        if ctx.reader_continuation is None:
            ctx.reader_continuation = ReaderContinuation()
        attached = ctx.reader_continuation.attach(ctx, warn=warn, mark_new=mark_new)
    # As for any attach: a failed one (e.g. a game not registered yet) leaves
    # the cursor at the start. Only an unknown setting with a saved position
    # defers (above); a restored checkpoint itself never fails here.
    ctx.reader_attach_pending = None
    return attached


def _read_checkpoint(checkpoint):
    """Distinguish another binding's file from a damaged reading position."""
    if checkpoint is None:
        return None
    path, binding = checkpoint
    with path.open('rb') as stream:
        raw = stream.read(ReaderContinuation.MAX_BYTES + 1)
    if len(raw) > ReaderContinuation.MAX_BYTES:
        raise ValueError('Reading checkpoint exceeds size limit')
    saved = json.loads(raw)
    if (not isinstance(saved, dict) or saved.get('version') != 1
            or not isinstance(saved.get('binding'), list) or len(saved['binding']) != len(binding)):
        raise ValueError('Invalid reading checkpoint header')
    if any(type(x) is not type(y) for x, y in zip(saved['binding'], binding)):
        raise ValueError('Invalid reading checkpoint binding')
    if saved['binding'] != binding:
        return None
    fields = saved['client']
    if (set(fields) - set(_CLIENT_FIELDS) or type(fields.get('cursor')) is not int
            or fields['cursor'] < 0 or not isinstance(fields.get('instance_id'), str) or not fields['instance_id']
            or not isinstance(fields.get('_prefetched_events'), list)
            or any(not isinstance(e, dict) or not isinstance(e.get('type'), str)
                   or not e['type'] for e in fields['_prefetched_events'])
            or type(fields.get('_reading_position_lost', False)) is not bool):
        raise ValueError('Invalid reading checkpoint')
    # Without the decision last shown, a restarted reader could bind
    # an old answer to a newer decision behind unread story.
    shown = saved['shown_decision']
    check_shown_decision(shown)
    overlay = _restore_overlay(saved['overlay'])
    ownership = validate_ownership_tuples(saved['ownership'])
    if not isinstance(saved.get('text_follows', []), list):
        raise ValueError('Invalid text_follows checkpoint')
    for name in ('_instance_reset_generation', '_action_delivery_reset_generation',
                 '_reset_gap_cursor', '_reset_gap_held_min', '_reset_read_held_min', '_abandoned_story_floor'):
        if fields.get(name) is not None and type(fields[name]) is not int:
            raise ValueError('Invalid reading checkpoint counter')
    if type(fields.get('_state_poll_serial', 0)) is not int:
        raise ValueError('Invalid poll serial')
    for name in ('_active_action_nonces', '_delivered_input_results'):
        if not isinstance(fields.get(name, []), list) or any(not isinstance(n, str) for n in fields.get(name, [])):
            raise ValueError('Invalid reading checkpoint list')
    # Validate before installing any state. Wait uses these values in
    # arithmetic and can consume new events before encountering a bad row.
    def positive_id(value):
        return type(value) is int and value > 0

    for name, valid in (
            ('_action_ids_by_nonce', positive_id),
            ('_action_numbers_by_nonce', positive_id),
            ('_action_boundary_floor_by_nonce', positive_id),
            ('_action_nonce_started', lambda v: type(v) in (int, float) and 0 <= v <= sys.float_info.max),
            ('_action_nonce_unknown_streak', lambda v: type(v) is int and v >= 0),
            ('_auto_action_nonce_retired', lambda v: isinstance(v, str) and bool(v))):
        table = fields.get(name, {})
        if not isinstance(table, dict) or any(not nonce or not valid(value) for nonce, value in table.items()):
            raise ValueError('Invalid reading checkpoint action table')
    parked = fields.get('_load_parked_unread')
    if parked is not None and (not isinstance(parked, list) or any(type(n) is not int or n <= 0 for n in parked)):
        raise ValueError('Invalid parked transcript rows')
    fields['_command_receipt_watches'] = command_receipt_watches(fields.get('_command_receipt_watches', {}))
    return saved, fields, shown, overlay, ownership


def forget_reader_attachment(ctx):
    """A binding reset restarts the client cursor; re-apply the checkpoint."""
    reader = getattr(ctx, 'reader_continuation', None)
    if reader is not None:
        reader._attached = None
