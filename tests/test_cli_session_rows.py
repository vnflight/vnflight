"""CLI continuation rows are per session; stop still fences in-flight readers."""
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_cli_slot_concurrency import slots  # noqa: F401  (fixture)
from vnflight.cli import _cli_state_key
from vnflight.credentials import Principal, build_child_env
from vnflight.lib import ClientState


def test_one_session_file_has_one_row_however_it_is_spelled(tmp_path):
    (tmp_path / "sess").mkdir()
    target = tmp_path / "sess" / "op.json"
    target.write_text("{}")
    spellings = {str(target), str(tmp_path / "sess" / ".." / "sess" / "op.json")}
    if os.name == "nt":
        spellings.add(str(target).lower())
    keys = {_cli_state_key(NS(bridge_url="http://127.0.0.1:1", slot_prefix="/1",
                              session_runtime=NS(path=Path(s).absolute(), principal=Principal("operator"))))
            for s in spellings}
    assert len(keys) == 1


@pytest.mark.parametrize('seed', ['plain', 'session'])
def test_stop_fences_an_inflight_wait_with_a_session_row(slots, seed):
    from credential_helpers import cli_state_key_for
    session_file = Path(slots.directory) / 'sessions' / 'concurrency.json'
    env = build_child_env(dict(os.environ), kind='agent', data_dir=slots.directory, session_file=session_file)
    key = (slots.url + '/1' if seed == 'plain' else
           cli_state_key_for(NS(bridge_url=slots.url, slot_prefix='/1'), env))
    state = ClientState(str(slots.directory))
    state.set_cursor(key, 99)
    state.set_deferred_events(key, [{'type': 'narration', 'text': 'held'}])
    state.save()
    owner = slots.start(1, 'wait', '--timeout', '10')
    slots.wait_entered(owner)
    slots.finish(slots.start(1, 'stop', alias=True))
    slots.release.set()
    out, err = owner.communicate(timeout=30)
    # The wait's result stays one JSON document; the fence is a stderr note.
    assert owner.returncode == 1 and 'invalidated by stop' in err and 'The command ran' in err
    json.loads(out)
    assert ClientState(str(slots.directory)).data[key].get('cursor', 0) == 0
