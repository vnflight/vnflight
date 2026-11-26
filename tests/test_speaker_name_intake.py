"""SDK substitution output remains display data, even on the callback fallback."""
import pytest

from test_rendered_text_fidelity import engine, SDK
from test_shim_static import _character_callback_env, _FakeSayNode, _FakeCharacter


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('name', ['[player_name]', 'player_name', 'marker.touch()'])
@pytest.mark.parametrize('rendered_payload', [False, True])
def test_resolved_speaker_text_never_becomes_code(version, name, rendered_payload):
    calls = []
    class Marker:
        def touch(self):
            calls.append('executed')
            return 'changed'
    sdk, _, _ = engine(version, {'player_name': 'marker.touch()', 'marker': Marker()})
    sdk.python.py_eval = lambda expr: eval(expr, {'__builtins__': {}}, vars(sdk.store))
    callback, pushed, _ = _character_callback_env(
        _FakeSayNode(), _FakeCharacter(name), 'Owned line', return_state=True)
    ns = callback.__globals__
    ns['renpy'].store, ns['renpy'].python = sdk.store, sdk.python
    ns['renpy'].substitutions = sdk.substitutions
    if rendered_payload:
        ns['_vnf_runtime'].display_say_payload = ('marker.touch()', 'Owned line')
    callback('begin', True, what='Owned line', type='say')
    assert calls == []
    expected = name if not rendered_payload and name == 'player_name' else 'marker.touch()'
    assert pushed[-1]['character'] == expected


@pytest.mark.parametrize('version', SDK)
def test_explicit_dynamic_character_evaluates_source_once_not_its_result(version):
    calls = []
    class Marker:
        def name(self):
            calls.append('name')
            return 'marker.touch()'
        def touch(self):
            pytest.fail('a resolved dynamic name was executed')
    sdk, _, _ = engine(version, {'marker': Marker()})
    sdk.python.py_eval = lambda expr: eval(expr, {'__builtins__': {}}, vars(sdk.store))
    character = _FakeCharacter('marker.name()')
    character.dynamic = True
    callback, pushed, _ = _character_callback_env(
        _FakeSayNode(), character, 'Owned line', return_state=True)
    ns = callback.__globals__
    ns['renpy'].store, ns['renpy'].python = sdk.store, sdk.python
    ns['renpy'].substitutions = sdk.substitutions
    callback('begin', True, what='Owned line', type='say')
    assert calls == ['name'] and pushed[-1]['character'] == 'marker.touch()'


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('kind', ['dynamic', 'callable', 'literal'])
@pytest.mark.parametrize('value, expected', [
    ('collision_name', 'collision_name'),
    ('[collision_name]', 'Rendered name'),
])
def test_resolved_character_name_is_not_another_store_reference(version, kind, value, expected):
    calls = []
    class Marker:
        def name(self):
            calls.append('name')
            return value
    marker = Marker()
    sdk, _, _ = engine(version, {'marker': marker, 'collision_name': 'Rendered name'})
    sdk.python.py_eval = lambda expr: eval(expr, {'__builtins__': {}}, vars(sdk.store))
    character = _FakeCharacter('marker.name()' if kind == 'dynamic' else
                               marker.name if kind == 'callable' else value)
    character.dynamic = kind == 'dynamic'
    callback, pushed, _ = _character_callback_env(
        _FakeSayNode(), character, 'Owned line', return_state=True)
    ns = callback.__globals__
    ns['renpy'].store, ns['renpy'].python = sdk.store, sdk.python
    ns['renpy'].substitutions = sdk.substitutions
    callback('begin', True, what='Owned line', type='say')
    assert calls == ([] if kind == 'literal' else ['name'])
    assert pushed[-1]['character'] == expected
