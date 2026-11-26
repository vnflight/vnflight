"""Delta storage for passive-overlay snapshots in the bridge transcript.

A passive overlay (a terminal, a log panel) is cumulative: every changed
sample repeats its whole scrollback, once in ``overlay_texts`` and again in
``overlay_texts_by_screen``, ``texts`` and the row-id lists. Storing each
sample in full made the retained transcript grow with the square of the
panel's length.

The store keeps the full value of every such field as of the oldest
retained snapshot (the baseline) and as of the newest one. A stored snapshot
holds, per field, the slice of the previous snapshot's value it reuses plus
the rows it adds. Readers get rows rebuilt by replaying the deltas from the
baseline, equal to what the shim sent. The JSONL event log is unaffected.
"""
from __future__ import annotations

from typing import Any, Iterable, Iterator


class RowDelta:
    """``previous[start:stop] + append`` for one list field."""
    __slots__ = ("start", "stop", "append")

    def __init__(self, start: int, stop: int, append: list):
        self.start, self.stop, self.append = start, stop, append

    def apply(self, previous: tuple) -> list:
        return list(previous[self.start:self.stop]) + list(self.append)


class MapDelta:
    """Per-key row deltas for a field mapping a key (a screen tag) to rows."""
    __slots__ = ("rows",)

    def __init__(self, rows: dict):
        self.rows = rows


# The fields a cumulative panel repeats in full on every sample. Others are
# stored as sent (small, and read directly by bridge code and tests).
DELTA_FIELDS = frozenset((
    "overlay_texts", "texts", "screen_texts", "snapshot_texts", "passive_overlay_row_seqs",
    "overlay_texts_by_screen", "modal_texts_by_screen", "passive_overlay_row_seqs_by_screen",
))


def is_passive_snapshot(row: dict) -> bool:
    return row.get("type") == "screen_content" and bool(row.get("passive_overlay_snapshot"))


def _scalar_rows(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in value)


def _kind(value: Any) -> str | None:
    if _scalar_rows(value):
        return "list"
    if (isinstance(value, dict) and value
            and all(isinstance(key, str) and _scalar_rows(rows) for key, rows in value.items())):
        return "map"
    return None


# Row comparisons one encode may spend per row of its two inputs. A repetitive
# panel (blank lines) matches its first row at many starts; the scan keeps the
# best reuse found within the budget, so its cost under the GameState lock
# stays linear. Decoding is exact whichever reuse is chosen.
_ENCODE_SCAN_BUDGET = 4


def _scan_starts(count: int, hint: int | None):
    """Start 0 (a cumulative panel), the field's previous start (a panel
    scrolling at a steady rate), then every other start in order."""
    first = (0, hint) if type(hint) is int and 0 < hint < count else (0,)
    yield from first
    for start in range(1, count):
        if start not in first:
            yield start


def _encode_rows(previous: tuple, rows: list, hint: int | None = None):
    """The longest reuse of ``previous`` as a prefix of ``rows`` found within
    the scan budget; raw if none."""
    best_start = best_length = 0
    if rows and previous:
        first = rows[0]
        budget = _ENCODE_SCAN_BUDGET * (len(previous) + len(rows))
        for start in _scan_starts(len(previous), hint):
            if budget <= 0:
                break
            item = previous[start]
            if item != first or type(item) is not type(first):
                continue
            length = 0
            limit = min(len(previous) - start, len(rows))
            while (length < limit and previous[start + length] == rows[length]
                   and type(previous[start + length]) is type(rows[length])):
                length += 1
            budget -= length + 1
            if length > best_length:
                best_start, best_length = start, length
                if length == limit:
                    break
    if best_length < 2:
        return list(rows)  # Nothing worth a reference; stored as sent.
    return RowDelta(best_start, best_start + best_length, rows[best_length:])


def _decode_rows(previous: tuple, stored) -> list:
    return stored.apply(previous) if isinstance(stored, RowDelta) else list(stored)


class PassiveSnapshotStore:
    """Field values per snapshot boundary; see the module docstring."""

    def __init__(self):
        self.baseline: dict[tuple[str, str], Any] = {}
        self.latest: dict[tuple[str, str], Any] = {}
        # The state after every CHECKPOINT_EVERY-th stored snapshot, by _seq,
        # so an incremental read replays a few rows, not the whole window.
        self.checkpoints: dict[Any, dict] = {}
        self._stored = 0
        self._hints: dict[tuple, int | None] = {}

    @staticmethod
    def _advance(state: dict, row: dict, *, encode: bool,
                 hints: dict | None = None) -> tuple[dict, dict]:
        """Return (row with fields swapped, next state) for one snapshot row.

        ``encode`` turns a full row into its stored form; otherwise a stored
        row is rebuilt. Both directions update the state identically.
        ``hints`` (encode only) keeps each field's last reuse start.
        """
        hints = {} if hints is None else hints

        def encoded(previous, full, key):
            stored = _encode_rows(previous, full, hints.get(key))
            hints[key] = stored.start if isinstance(stored, RowDelta) else None
            return stored

        result = dict(row)
        state = dict(state)
        for field, value in row.items():
            if field not in DELTA_FIELDS:
                continue
            if encode:
                kind = _kind(value)
            else:
                kind = ("list" if isinstance(value, RowDelta)
                        else "map" if isinstance(value, MapDelta) else _kind(value))
            if kind == "list":
                previous = state.get((field, "list"), ())
                full = value if encode else _decode_rows(previous, value)
                result[field] = encoded(previous, full, (field,)) if encode else full
                state[(field, "list")] = tuple(full)
            elif kind == "map":
                previous = state.get((field, "map"), {})
                rows = value.rows if isinstance(value, MapDelta) else value
                full = {key: (stored if encode else _decode_rows(previous.get(key, ()), stored))
                        for key, stored in rows.items()}
                if encode:
                    result[field] = MapDelta({key: encoded(previous.get(key, ()), stored, (field, key))
                                              for key, stored in full.items()})
                else:
                    result[field] = full
                state[(field, "map")] = {key: tuple(stored) for key, stored in full.items()}
        return result, state

    CHECKPOINT_EVERY = 32

    def compact(self, row: dict) -> dict:
        """The stored form of a newly retained snapshot row."""
        stored, self.latest = self._advance(self.latest, row, encode=True, hints=self._hints)
        self._stored += 1
        if self._stored % self.CHECKPOINT_EVERY == 0 and row.get("_seq") is not None:
            self.checkpoints[row["_seq"]] = self.latest
        return stored

    def expand(self, transcript: list, start: int = 0, stop: int | None = None) -> list:
        """Rows ``transcript[start:stop]`` as sent, rebuilt from the baseline."""
        stop = len(transcript) if stop is None else stop
        start = max(0, min(start, stop))
        state, replay = self.baseline, 0
        for index in range(start - 1, -1, -1):
            row = transcript[index]
            if is_passive_snapshot(row) and row.get("_seq") in self.checkpoints:
                state, replay = self.checkpoints[row["_seq"]], index + 1
                break
        rows = []
        for index in range(replay, stop):
            row = transcript[index]
            if is_passive_snapshot(row):
                full, state = self._advance(state, row, encode=False)
            else:
                full = row
            if index >= start:
                rows.append(full)
        return rows

    def retire(self, rows: Iterable[dict]) -> None:
        """Advance the baseline past rows leaving the front of the transcript."""
        state = self.baseline
        for row in rows:
            if is_passive_snapshot(row):
                _, state = self._advance(state, row, encode=False)
                self.checkpoints.pop(row.get("_seq"), None)
        self.baseline = state

    def cleared(self) -> "PassiveSnapshotStore":
        """A store for an emptied transcript: the newest values are its
        baseline. A new object, so a reset planned on a projection never
        changes the live store before it commits."""
        store = PassiveSnapshotStore()
        store.baseline = store.latest = self.latest
        return store

    def stored_rows(self, rows: Iterable[dict]) -> Iterator[int]:
        """Diagnostic: how many list entries the stored rows hold."""
        for row in rows:
            count = 0
            for value in row.values():
                if isinstance(value, RowDelta):
                    count += len(value.append)
                elif isinstance(value, MapDelta):
                    count += sum(len(v.append) if isinstance(v, RowDelta) else len(v)
                                 for v in value.rows.values())
                elif isinstance(value, list):
                    count += len(value)
            yield count
