"""Read-only launch contract over the operator's actual configured games."""
import json
import os
from pathlib import Path
import pytest
from vnflight.launch_isolation import plan_launch
from vnflight.launch_execution import _install_claim_path
from vnflight.lib import _find_game_install_path


def test_real_configured_launchers_choose_identical_private_storage(tmp_path):
    config = Path(os.environ.get('VNFLIGHT_REAL_CONFIG') or
                  Path(__file__).resolve().parents[2] / 'vnflight/vnflight.json')
    if not config.is_file():
        pytest.skip('Set VNFLIGHT_REAL_CONFIG to exercise the installed-games contract')
    games = json.loads(config.read_text(encoding='utf-8'))['games']
    checked = []
    for game_id, game in games.items():
        if game_id.startswith('_'):
            continue
        container = tmp_path/game_id
        common = dict(project_root=config.parent, save_slot='contract',
                      multipersistent_directory=container/'multipersistent')
        cli = plan_launch(game.get('isolated_launch') or game['launch'],
            install_root=_find_game_install_path(game_id, str(config.parent)), **common)
        host_plan = plan_launch(game['launch'], configured=game.get('isolated_launch'),
                          project_container=container, **common)
        assert cli == host_plan, game_id
        assert _install_claim_path(cli) == _install_claim_path(host_plan)
        assert cli['parts'][0].strip('"') == cli['parts'][0]
        assert all(Path(p).is_relative_to(container) for p in cli['write_roots'])
        assert not Path(cli['source_game_dir']).is_relative_to(container)
        assert not container.exists(), 'planning must not create storage'
        checked.append(game_id)
    assert checked, 'No configured games were exercised'
