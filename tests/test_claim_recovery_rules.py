"""Recovery must protect a live handoff without pinning a dead registered game."""
import itertools
import os
import subprocess
import sys
import pytest
from vnflight import launch_execution as claims
from vnflight.credentials import CredentialError
from vnflight.process_ownership import read_owned_process


def test_every_phase_and_liveness_combination(monkeypatch):
    monkeypatch.setattr(claims, 'boot_identity', lambda: None)
    monkeypatch.setattr(claims, 'owned_process_state', lambda record: record['state'] if record else 'unknown')
    monkeypatch.setattr(claims, '_native_state', lambda claim: claim['runtime'])
    for phase, has_game in itertools.product(('prepared','spawning','running'), (False,True)):
        for creator, launcher, game, runtime in itertools.product(('alive','dead','unknown'), repeat=4):
            claim = dict(phase=phase, creator={'state':creator}, launcher={'state':launcher}, runtime=runtime)
            if has_game: claim['game'] = {'state':game}
            result = claims.claim_recovery(claim)
            required = (game,launcher,runtime) if has_game else ((creator,launcher) if phase=='prepared' else (creator,launcher,runtime))
            assert result['reclaimable'] == all(value=='dead' for value in required), claim
            assert result['abandonable'] == all(value!='alive' for value in required), claim
            assert bool(result['blockers']) is (not result['reclaimable'])


def test_crashed_game_reclaimed_while_creator_remains_alive(tmp_path, monkeypatch):
    monkeypatch.setattr(claims, '_install_claim_directory', lambda:tmp_path/'claims')
    monkeypatch.setattr(claims, '_native_state', lambda claim:'dead')
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        game = read_owned_process(child.pid)
    finally:
        child.terminate()
        child.wait(timeout=30)
    path = tmp_path/'claims'/('a'*64+'.json')
    with claims.session_lock(claims._claim_lock()):
        claims._write_claim(path, dict(version=1, phase='running', creator=read_owned_process(os.getpid()),
            game=game, launcher=game, storage_roots={}))
    assert claims.list_claims()[0]['reclaimable']
    claims.reclaim_claim(path.stem)
    assert not path.exists()


def test_reclaim_rechecks_runtime_and_retains_a_new_unknown_or_live_result(tmp_path, monkeypatch):
    monkeypatch.setattr(claims, '_install_claim_directory', lambda: tmp_path/'claims')
    monkeypatch.setattr(claims, 'boot_identity', lambda: None)
    monkeypatch.setattr(claims, 'owned_process_state', lambda identity: 'dead')
    states = iter(('dead', 'unknown', 'alive', 'dead'))
    monkeypatch.setattr(claims, '_native_state', lambda claim: next(states))
    path = tmp_path/'claims'/('b'*64+'.json')
    claim = dict(version=1, phase='spawning', creator={}, launcher={}, storage_roots={})
    with claims.session_lock(claims._claim_lock()):
        claims._write_claim(path, claim)
    assert claims.claim_reclaimable(claim)
    for state in ('unknown', 'alive'):
        with pytest.raises(CredentialError, match='runtime='+state):
            claims.reclaim_claim(path.stem)
        assert claims._read_install_claim(path) == claim
    claims.reclaim_claim(path.stem)
    assert not path.exists()
