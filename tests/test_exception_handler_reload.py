"""Creator exception handlers follow fresh init while SDK store identity survives."""
import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_shim_static import parse_shim_python


ENGINES = json.loads((Path(__file__).parent / 'fixtures/engine_store_reload.json').read_text())['engines']


@pytest.fixture(params=ENGINES, ids=lambda engine: engine['version'])
def store_engine(request):
    """Execute real SDK reset/reuse methods, without importing the engine."""
    excerpts = request.param['excerpts']
    for excerpt in excerpts.values():
        assert hashlib.sha256(excerpt['code'].encode()).hexdigest() == excerpt['sha256']
    namespace = dict(DictItems=lambda value: list(value.items()),
        store_dicts={}, store_modules={}, initialized_store_dicts=set(),
        sys=SimpleNamespace(modules={}), pystr=str,
        renpy=SimpleNamespace(minstore=SimpleNamespace()), reload_modules=[])

    class StoreModule:
        def __init__(self, dictionary):
            self.__dict__ = dictionary

    namespace['StoreModule'] = StoreModule
    methods = {}
    for name in ('__init__', 'reset'):
        exec(compile(excerpts['StoreDict.' + name]['code'], '<SDK StoreDict.' + name + '>', 'exec'), namespace)
        methods[name] = namespace[name]
    namespace['StoreDict'] = type('StoreDict', (dict,), methods)
    for name in ('create_store', 'issubmodule'):
        exec(compile(excerpts[name]['code'], '<SDK ' + name + '>', 'exec'), namespace)
    namespace['create_store']('store')
    store = namespace['store_dicts']['store']

    def reload():
        exec(compile(excerpts['reload_store_modules']['code'], '<SDK reload_all store removal>', 'exec'), namespace)
        assert not store and 'store' not in namespace['sys'].modules
        # Engine module backup restores the init set, while store_dicts and
        # store_modules intentionally survive reload_all (SDK python.py).
        namespace['initialized_store_dicts'] = set()
        namespace['create_store']('store')
        assert namespace['store_dicts']['store'] is store
        return store

    args = ('short', 'full', 'traceback.txt')
    if request.param['version'].startswith('8'):
        args = (args,)
    return store, reload, args


@pytest.fixture(scope='module')
def hook_code():
    tree = parse_shim_python()
    names = ('_vnf_save_original', '_vnf_guard_hook', '_vnf_engine_entry', '_VNFPublicCallable')
    support = [node for node in tree.body if getattr(node, 'name', None) in names]
    first = next(i for i, node in enumerate(tree.body) if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == '_vnf_original_exception_handler'
                         for target in node.targets))
    last = next(i for i in range(first, len(tree.body)) if isinstance(tree.body[i], ast.If)
                and any(isinstance(node, ast.Attribute) and node.attr == 'exception_handler'
                        and isinstance(node.ctx, ast.Store) for node in ast.walk(tree.body[i])))
    return compile(ast.Module(body=support + tree.body[first:last + 1], type_ignores=[]),
                   '<actual exception hook installation>', 'exec')


def install(store, cache, config, code, enabled, *, legacy=False):
    observations = []
    store.update(renpy=SimpleNamespace(config=config), _vnf_sys_mod=cache,
        _VNF_NATIVE_OBJECT_TYPE=object, _VNF_NATIVE_DICT_TYPE=dict,
        _VNF_CONTROL_EXCEPTIONS=(), _vnf_is_renpy6=legacy,
        vnf_player=SimpleNamespace(enabled=enabled), _vnf_exception=SimpleNamespace(),
        _vnf_mouse=SimpleNamespace(sync=lambda: None), _vnf_text=str,
        _vnf_log=lambda message: None, _vnf_append_anomaly_log=lambda message: None,
        _vnf_fire_anomaly=observations.append)
    exec(code, store)
    return observations


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('change', ['unchanged', 'edited', 'added', 'removed'])
def test_reload_uses_current_creator_handler_with_reused_store(store_engine, hook_code, enabled, change):
    store, reload, args = store_engine
    cache = SimpleNamespace(_vnf_patch_originals={})
    config = SimpleNamespace(exception_handler=None)
    calls = []
    store['calls'] = calls
    if change != 'added':
        exec("def old_helper(): return 'old'\ndef game_handler(*args):\n    calls.append(('old', args))\n    return old_helper()", store)
        config.exception_handler = store['game_handler']
    initial_creator = config.exception_handler
    install(store, cache, config, hook_code, enabled)
    assert config.exception_handler(*args) == ('old' if initial_creator else False)
    assert calls == ([('old', args)] if initial_creator else [])

    assert reload() is store
    calls.clear()
    store['calls'] = calls
    config = SimpleNamespace(exception_handler=None)
    if change == 'unchanged':
        exec("def old_helper(): return 'old'\ndef game_handler(*args):\n    calls.append(('old', args))\n    return old_helper()", store)
        config.exception_handler = store['game_handler']
    elif change in ('edited', 'added'):
        exec("def game_handler(*args):\n    calls.append(('new', args))\n    return 'new'", store)
        config.exception_handler = store['game_handler']
    creator = config.exception_handler
    expected = 'old' if change == 'unchanged' else False if change == 'removed' else 'new'
    install(store, cache, config, hook_code, enabled)
    # Repeated installation must retain the creator, not wrap the preceding
    # shim wrapper. Otherwise forwarding recurses through the shared store.
    observations = install(store, cache, config, hook_code, enabled)
    assert config.exception_handler(*args) == expected
    assert calls == ([(expected, args)] if creator else [])
    assert len(observations) == int(enabled)


class GameControl(BaseException):
    pass


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('error_type', [RuntimeError, TypeError, GameControl])
def test_reloaded_creator_errors_propagate_once(store_engine, hook_code, enabled, error_type):
    store, reload, args = store_engine
    cache = SimpleNamespace(_vnf_patch_originals={})
    config = SimpleNamespace(exception_handler=None)
    install(store, cache, config, hook_code, enabled)
    reload()
    failure = error_type('creator failed')
    calls = []
    store.update(failure=failure, calls=calls)
    exec('def game_handler(*args):\n    calls.append(args)\n    raise failure', store)
    config = SimpleNamespace(exception_handler=store['game_handler'])
    observations = install(store, cache, config, hook_code, enabled)
    with pytest.raises(error_type) as raised:
        config.exception_handler(*args)
    assert raised.value is failure
    assert calls == [args]
    assert len(observations) == int(enabled)


@pytest.mark.parametrize("legacy", [True, False], ids=["6.x", "early-7.x"])
def test_engine_without_exception_hook_remains_unchanged(hook_code, legacy):
    cache = SimpleNamespace(_vnf_patch_originals={})
    config = SimpleNamespace()
    install({}, cache, config, hook_code, True, legacy=legacy)
    assert not hasattr(config, 'exception_handler')


def test_modern_exception_anomaly_includes_engine_type_without_traceback(hook_code):
    class TracebackException:
        # Ren'Py 8.4+: __str__ is only the message; exc_type_str is the
        # engine's display name (including a custom type's module).
        exc_type_str = "owned_game.ScriptError"

        def __str__(self):
            return "invalid branch"

    value = TracebackException()
    forwarded = []
    config = SimpleNamespace(exception_handler=lambda exc: forwarded.append(exc))
    observations = install({}, SimpleNamespace(_vnf_patch_originals={}),
                           config, hook_code, True)
    config.exception_handler(value)
    assert forwarded == [value]
    assert observations == [{
        "type": "renpy_exception",
        "message": "Ren'Py exception: owned_game.ScriptError: invalid branch",
    }]


@pytest.mark.parametrize("modern", [True, False])
@pytest.mark.parametrize("caught", [False, True, "wrapped"])
def test_masked_callback_error_is_private_only_in_observer(monkeypatch, hook_code, modern, caught):
    from test_external_link_policy import prepare
    from native_input_submission_helpers import make_model
    seen, logs = [], []
    def creator(*args):
        seen.append(args)
    config = SimpleNamespace(exception_handler=creator)
    p = prepare(monkeypatch, "8.5.2")
    store = {}
    anomalies = install(store, SimpleNamespace(_vnf_patch_originals={}), config, hook_code, True)
    p.ns["_vnf_exception"] = store["_vnf_exception"]
    store["_vnf_append_anomaly_log"] = logs.append
    model = make_model("8.5.2")
    field = model.Input(dict(default="", editable=True, length=None, pixel_width=None,
                             allow=None, exclude="{}", mask="*"))
    field.update_text("probe-secret", True)
    p.ns["renpy"].display.behavior.Input = model.Input
    p.owner.children.append(field)
    def validate():
        int(field.content)
    p.owner.child.action = p.sdk.Function(validate)
    p.queue()
    with pytest.raises(ValueError) as error:
        p.execute()
    if caught:
        import sys
        store.update(_vnf_bi_id=id, _vnf_sys_mod=sys)
        if caught == "wrapped":
            try:
                raise RuntimeError("invalid input: %s" % error.value) from error.value
            except RuntimeError as exc:
                config.exception_handler(*((exc,) if modern else (str(exc), "traceback", "file")))
            assert "probe-secret" not in repr((logs, anomalies))
            return
        node = next(n for n in parse_shim_python().body if isinstance(n, ast.ClassDef)
                    and n.name == "_VNFExceptionState")
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<state>", "exec"), store)
        pending = store["_VNFExceptionState"]()
        pending.masked_callback = store["_vnf_exception"].masked_callback
        assert pending.masked_callback and not pending.consume_detected()
        store["_vnf_exception"] = pending
        try:
            raise ValueError("unrelated")
        except ValueError as exc:
            config.exception_handler(*((exc,) if modern else ("unrelated", "traceback", "file")))
        assert "unrelated" in str(anomalies[-1])
        return
    args = (error.value,) if modern else (str(error.value), "traceback", "file")
    config.exception_handler(*args)
    assert seen == [args] and "probe-secret" in str(seen)
    assert anomalies and logs
    assert "probe-secret" not in repr((logs, anomalies, p.ending()))
    config.exception_handler(*(("public",) if modern else ("public", "traceback", "file")))
    assert "public" in str(anomalies[-1])
