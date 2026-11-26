"""A launch command that cannot run is refused before a bridge starts."""


def test_a_refused_launch_command_is_refused_before_any_bridge_starts(tmp_path, monkeypatch):
    import json
    from vnflight import lib
    (tmp_path / 'game').mkdir()
    config = dict(games=dict(g5=dict(game_dir='.', launch='steam -applaunch 123')))
    (tmp_path / 'vnflight.json').write_text(json.dumps(config), encoding='utf-8')
    monkeypatch.setattr(lib, 'shim_report', lambda *a: (None, None))
    started = []
    ok, message, slot = lib.launch_game('g5', None, str(tmp_path), False, False, None,
                                        runtime_factory=lambda: started.append(1))
    assert not ok and slot is None and 'Unsupported launcher command' in message
    assert started == []  # No session, and so no bridge, was started.

