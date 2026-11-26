"""Native Linux claim census; only this test's child is ever terminated."""
import os
from pathlib import Path
import subprocess
import sys
import pytest
from vnflight.process_ownership import runtime_process_state, read_owned_process, owned_process_state


@pytest.mark.skipif(os.name == 'nt' or not Path('/proc').is_dir(), reason='Linux procfs identity')
def test_project_scoped_census_recovers_after_child_exit(tmp_path):
    project = tmp_path/'owned-project'
    project.mkdir()
    root = str(Path(sys.executable).resolve().parent)
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(project)])
    try:
        identity = read_owned_process(child.pid)
        assert owned_process_state(identity) == 'alive'
        assert runtime_process_state([root], str(project)) == 'alive'
        assert runtime_process_state([root], str(tmp_path/'different-project')) == 'dead'
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert owned_process_state(identity) == 'dead'
    assert runtime_process_state([root], str(project)) == 'dead'


@pytest.mark.skipif(os.name == 'nt' or not Path('/proc').is_dir(), reason='Linux procfs identity')
def test_unscoped_claim_census_ignores_inaccessible_services_older_than_creator(tmp_path):
    creator = read_owned_process(os.getpid())
    assert runtime_process_state([tmp_path], creator=creator) == 'dead'
