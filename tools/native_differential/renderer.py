"""Explicit renderer selection and runtime observations for owned gate games."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path


def requested_renderer(engine):
    if 'renderer' not in engine:
        return None
    # This opt-in contract is deliberately limited to the software renderer
    # supported by every SDK in the gate. It is not a general environment hook.
    if engine['renderer'] != 'sw':
        raise ValueError('Gate renderer override must be sw')
    return engine['renderer']


def engine_environment(engine, environment):
    result = dict(environment)
    renderer = requested_renderer(engine)
    if renderer is not None:
        result['RENPY_RENDERER'] = renderer
    return result


@contextmanager
def renderer_scope(engine):
    """Only the sequential launch-containment check needs ambient spawn inheritance."""
    before = os.environ.get('RENPY_RENDERER')
    renderer = requested_renderer(engine)
    try:
        if renderer is not None:
            os.environ['RENPY_RENDERER'] = renderer
        yield
    finally:
        if renderer is not None:
            if before is None:
                os.environ.pop('RENPY_RENDERER', None)
            else:
                os.environ['RENPY_RENDERER'] = before


def install_renderer_probe(engine, game):
    """Observe after display startup; the observer never selects a renderer."""
    if requested_renderer(engine) is None:
        return
    source = '''init 1001 python:
    import json as owned_renderer_json
    import os as owned_renderer_os
    owned_renderer_recorded = False
    def owned_record_renderer():
        global owned_renderer_recorded
        if not owned_renderer_recorded:
            destination = owned_renderer_os.path.join(owned_renderer_os.environ['OWNED_DIFFERENTIAL_ROOT'], 'renderer.json')
            with open(destination, 'w') as owned_renderer_stream:
                owned_renderer_json.dump(dict(renderer=renpy.get_renderer_info()['renderer']), owned_renderer_stream)
            owned_renderer_recorded = True
    config.interact_callbacks.append(owned_record_renderer)
'''
    (Path(game) / 'owned_renderer.rpy').write_text(source, encoding='utf-8')


def record_renderer(engine, record, path, phase='interaction'):
    requested = requested_renderer(engine)
    if requested is None:
        return
    path = Path(path)
    raw = path.read_bytes()
    observed = json.loads(raw)['renderer']
    if observed != requested:
        raise ValueError('Owned game renderer differs from the engine manifest')
    evidence = record.setdefault('renderer', dict(requested=requested, observations={}))
    if evidence['requested'] != requested:
        raise ValueError('Renderer request changed within a run')
    evidence['observations'][phase] = dict(renderer=observed, path=str(path.resolve()),
        sha256=hashlib.sha256(raw).hexdigest())


def validate_renderer_evidence(engine, record, phases=('interaction',)):
    """Return the exact bytes verified for each requested phase."""
    requested = requested_renderer(engine)
    if requested is None:
        return {}
    evidence = record.get('renderer', {})
    observations = evidence.get('observations', {})
    if evidence.get('requested') != requested or set(observations) != set(phases):
        raise ValueError('Missing requested renderer evidence')
    verified = {}
    for phase, row in observations.items():
        raw = Path(row['path']).read_bytes()
        if (row.get('renderer') != requested
                or hashlib.sha256(raw).hexdigest() != row.get('sha256')
                or json.loads(raw).get('renderer') != requested):
            raise ValueError('Renderer observation differs from captured evidence')
        verified[phase] = raw
    return verified
