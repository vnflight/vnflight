"""A failed append must not poison the next successful journal write."""
import builtins
import json

import pytest

from vnflight.bridge import GameState, TransactionJournalError


@pytest.mark.parametrize("writer", ["snapshot", "event", "meta", "backlog"])
@pytest.mark.parametrize("failure_stage", ["write", "flush"])
def test_partial_append_then_success_remains_restorable(tmp_path, monkeypatch, writer, failure_stage):
    path = tmp_path / "transactions.jsonl"
    state = GameState()
    state._transaction_log_path = str(path)
    assert state._persist_transaction_meta(reset_generation=3, next_action_id=9)
    original = path.read_bytes()
    event = {"type": "narration", "text": "retained", "_seq": 7, "action_id": 8}
    record = {"action_nonce": "one", "action_id": 8, "reset_generation": 3,
              "transaction_state": "settled", "revision": 1}
    real_open = builtins.open
    failed = []

    class PartialWrite:
        def __init__(self, stream):
            self.stream = stream
            self.buffer = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def write(self, text):
            if failure_stage == "flush":
                self.buffer += text
                return len(text)
            self.partial_write(text)

        def flush(self):
            self.partial_write(self.buffer)

        def partial_write(self, text):
            self.stream.write(text[:17])
            self.stream.flush()
            failed.append(True)
            raise OSError("injected short disk write")

    def faulty_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if str(file) == str(path) and mode == "a" and not failed:
            return PartialWrite(stream)
        return stream

    monkeypatch.setattr(builtins, "open", faulty_open)
    if writer == "snapshot":
        result = state._persist_transaction(record)
    elif writer == "event":
        result = state._persist_transaction_event("one", event)
    elif writer == "meta":
        result = state._persist_transaction_meta(reset_generation=4)
    else:
        line = json.dumps({"journal_type": "act_transaction_event",
                           "action_nonce": "one", "event": event}) + "\n"
        state._transaction_event_backlog = [("one", line)]
        result = state._flush_transaction_events()
    assert result is False
    assert path.read_bytes().startswith(original)
    assert not path.read_bytes().endswith(b"\n")
    # A different successful writer must repair the partial tail too.
    assert state._persist_transaction(record)
    restored = GameState()
    restored._transaction_log_path = str(path)
    restored._load_transaction_journal()
    assert restored.reset_generation == 3
    assert restored._next_action_id == 9
    assert restored.get_action_transaction("one")["action_nonce"] == "one"
    if writer in {"event", "backlog"}:
        assert restored._act_transactions["one"]["events"] == [event]
    for line in path.read_bytes().splitlines():
        json.loads(line)


@pytest.mark.parametrize("tail", [b'{"incomplete":', b'{"utf8":"\xe2\x82',
                                 b'{"long":"' + b'x' * 20000])
def test_append_repairs_only_partial_tail_and_preserves_complete_rows(tmp_path, tail):
    path = tmp_path / "transactions.jsonl"
    valid = json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 4})
    path.write_bytes(valid.encode() + b"\n" + tail)
    state = GameState()
    state._transaction_log_path = str(path)
    assert state._persist_transaction_meta(reset_generation=5)
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [r["reset_generation"] for r in rows] == [4, 5]


def test_append_preserves_complete_json_without_final_delimiter(tmp_path):
    path = tmp_path / "transactions.jsonl"
    path.write_text(json.dumps({"journal_type": "act_transaction_meta", "reset_generation": 4}))
    state = GameState()
    state._transaction_log_path = str(path)
    assert state._persist_transaction_meta(reset_generation=5)
    assert [json.loads(line)["reset_generation"] for line in path.read_bytes().splitlines()] == [4, 5]


def retained_journal(tmp_path):
    state = GameState()
    path = tmp_path / 'transactions.jsonl'
    state._transaction_log_path = str(path)
    record = dict(action_nonce='retained', action_id=1, reset_generation=0,
                  transaction_state='settled', revision=1)
    event = dict(type='narration', text='Retained story', _seq=1, action_id=1)
    rows = [dict(journal_type='act_transaction', record=record),
            dict(journal_type='act_transaction_event', action_nonce='retained', event=event)]
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    state._offloaded_transaction_nonces['retained'] = None
    return state, path, event


@pytest.mark.parametrize('operation', ['read', 'compact'])
@pytest.mark.parametrize('tail', [b'{"incomplete":', b'{"utf8":"\xe2\x82',
    b'{"journal_type":"act_transaction_meta","reset_generation":0}'])
def test_recovery_read_and_compaction_repair_tail_without_an_append(tmp_path, operation, tail):
    state, path, event = retained_journal(tmp_path)
    prefix = path.read_bytes()
    path.write_bytes(prefix + tail)
    if operation == 'compact':
        state._MAX_TRANSACTION_JOURNAL_BYTES = 1
        assert state._maybe_rewrite_transaction_journal()
    view = state.get_action_transaction('retained')
    assert view['transaction_state'] == 'settled'
    assert view['events'] == [event]
    assert path.read_bytes().endswith(b'\n')
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert any(row.get('event') == event for row in rows)
    if operation == 'read':
        # Complete JSON lacking only its delimiter is retained, not truncated.
        expected = prefix if tail.startswith((b'{"incomplete"', b'{"utf8"')) else prefix + tail + b'\n'
        assert path.read_bytes() == expected


@pytest.mark.parametrize('bad_row', [b'{broken\n',
    b'{"journal_type":"act_transaction","record":{}}\n'])
def test_compaction_reports_strict_refusal_and_preserves_malformed_history(tmp_path, monkeypatch, bad_row):
    state, path, _ = retained_journal(tmp_path)
    path.write_bytes(path.read_bytes() + bad_row)
    before = path.read_bytes()
    messages = []
    monkeypatch.setattr('vnflight.bridge.diagnostic', lambda message, **kwargs: messages.append(message))
    state._MAX_TRANSACTION_JOURNAL_BYTES = 1
    assert not state._maybe_rewrite_transaction_journal()
    assert not state._maybe_rewrite_transaction_journal()
    with pytest.raises(TransactionJournalError):
        state.get_action_transaction('retained')
    assert len(messages) == 1
    assert 'Journal compaction refused' in messages[0]
    assert 'Strict recovery' in messages[0]
    assert str(path) in messages[0]
    assert path.read_bytes() == before


@pytest.mark.parametrize('writer', ['snapshot', 'event', 'meta'])
def test_repeated_failed_sync_reuses_exact_bytes_without_advancing_watermark(tmp_path, monkeypatch, writer):
    from vnflight.jsonl_store import JsonlStore
    path = tmp_path / 'bounded.jsonl'
    game = GameState()
    game._transaction_log_path = str(path)
    assert game._persist_transaction_meta()
    original_sync = JsonlStore.sync
    def fail(stream):
        stream.flush()
        raise OSError('persistent fsync outage')
    monkeypatch.setattr(JsonlStore, 'sync', fail)
    record = dict(action_nonce='bounded', action_id=1, reset_generation=0,
                  transaction_state='accepted', revision=1, accepted_at=3.0)
    event = dict(type='narration', text='retained', _seq=1, action_id=1)
    operation = dict(snapshot=lambda: game._persist_transaction(record),
                     event=lambda: game._flush_transaction_events(),
                     meta=lambda: game._persist_transaction_meta(reset_generation=1))[writer]
    if writer == 'event':
        assert not game._persist_transaction_event('bounded', event)
    else:
        assert not operation()
    frozen = path.read_bytes()
    for attempt in range(12):
        assert not operation()
        assert path.read_bytes() == frozen
    monkeypatch.setattr(JsonlStore, 'sync', original_sync)
    assert operation()
    assert path.read_bytes() == frozen
    if writer == 'event':
        assert not game._transaction_event_backlog


@pytest.mark.parametrize('cut', ['first', 'second', 'partial', 'full', 'no_newline'])
def test_retry_resumes_a_partly_written_multiline_batch(tmp_path, cut):
    import os
    rows = [json.dumps({'seq': i, 'text': 'Đà Lạt\u2028test'}, ensure_ascii=False) + '\n'
            for i in range(3)]
    head = json.dumps({'older': True}) + '\n'
    frozen = ''.join(rows)
    encode = lambda value: value.replace('\n', os.linesep).encode('utf-8')
    partial = dict(first=encode(rows[0]), second=encode(''.join(rows[:2])),
        partial=encode(rows[0]) + encode(rows[1])[:11], full=encode(frozen),
        no_newline=encode(rows[0]).rstrip(b'\r\n'))[cut]
    path = tmp_path / 'batch.jsonl'
    path.write_bytes(encode(head) + partial)
    game = GameState()
    game._transaction_log_path = str(path)
    game._append_journal_batch_locked(frozen)
    assert [json.loads(row) for row in path.read_bytes().splitlines()] == [
        json.loads(head), *(json.loads(row) for row in rows)]
    before = path.read_bytes()
    game._append_journal_batch_locked(frozen)
    assert path.read_bytes() == before


def test_retry_never_reuses_an_equal_fragment_inside_another_record(tmp_path):
    from vnflight.jsonl_store import JsonlStore
    path = tmp_path / 'boundary.jsonl'
    suffix = '{"seq": 2}\n'
    path.write_text('{"nested": ' + suffix, encoding='utf-8')
    assert JsonlStore(path).missing_suffix(suffix) == suffix
