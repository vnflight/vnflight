"""Native skip policy through both public command frontends."""
import asyncio
import time
from native_differential.observations import read_observation


async def exercise_skip(run, call):
    replies = []
    for phase in range(5):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            evidence = read_observation(run.project / 'skip-evidence.json')
            if evidence and evidence['phase'] == phase:
                break
            await asyncio.sleep(.1)
        else:
            raise AssertionError('Skip fixture phase was not reached')
        result = await call('command', dict(name='skip_toggle'))
        assert result.get('success') is (phase >= 3), result
        if phase < 3:
            assert result.get('reason') == ('skip_unseen_text' if phase == 2 else 'skipping_disabled_by_game'), result
        else:
            assert result['skipping'] is (phase == 3), result
        replies.append(result)
        (run.project / ('skip-sample-' + str(phase))).write_text('sample', encoding='ascii')
    run.record['receipts'].append(dict(case='skip_policy', body=replies[-1],
        nonce=None, controls={}, steps=replies))
