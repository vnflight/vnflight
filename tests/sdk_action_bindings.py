"""Portable exact SDK classes, with explicit controlled engine IO."""
import functools
import json
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace as NS


@lru_cache(maxsize=None)
def actions(version='7.5.2'):
    row = json.loads((Path(__file__).parent / 'fixtures/engine_action_bindings.json').read_text(encoding='utf-8'))[version]
    engine = NS(object=NS(Object=object), restart_interaction=lambda:None,
                config=NS(fix_rollback_without_choice=False), game=NS(persistent=NS(_chosen={})))
    env = dict(functools=functools, renpy=engine, config=NS(debug_equality=False), _type=type,
               PY2=version != '8.5.2', Accessor=object, Manager=object, store=NS(),
               _ShowMenu__NoShowTransition=object(), __FieldNotFound=object(), __Sentinel=object())
    for definition in row['definitions']:
        exec(compile(definition['source'], definition['path'], 'exec'), env)
    # Ren'Py rewrites private store names in init blocks. Plain Python's class
    # mangling needs the corresponding aliases when running these SDK methods.
    if '__set_field' in env:
        for owner in ('SetField', 'ToggleField'):
            env['_' + owner + '__set_field'] = env['__set_field']
            env['_' + owner + '__get_field'] = env['__get_field']
    if row['generated_setters']:
        manager = env['Set']
        for name in ('Field','Variable','Dict','ScreenVariable','LocalVariable'):
            accessor = env[name]
            env['Set'+name] = type('Set'+name,
                (accessor, manager, env['Action'], env['FieldEquality']),
                dict(identity_fields=manager.identity_fields+accessor.identity_fields,
                     equality_fields=manager.equality_fields+accessor.equality_fields))
    if row['generated_setters']:
        manager = env['Toggle']
        for name in ('Field', 'Variable', 'Dict', 'ScreenVariable', 'LocalVariable'):
            accessor = env[name]
            env['Toggle' + name] = type('Toggle' + name,
                (accessor, manager, env['Action'], env['FieldEquality']),
                dict(identity_fields=manager.identity_fields + accessor.identity_fields,
                     equality_fields=manager.equality_fields + accessor.equality_fields))
    return NS(**env)


def install(ns, version='7.5.2'):
    sdk = actions(version)
    if not hasattr(ns['renpy'], 'store'):
        ns['renpy'].store = NS()
    if not hasattr(ns['renpy'], 'ui'):
        ns['renpy'].ui = NS()
    for name in ('DictEquality','Function','NullAction','Return','Jump','Call','Show','Hide','ShowMenu',
                 'SetField','SetDict','SetScreenVariable','SetVariable','SetLocalVariable',
                 'Confirm', 'Start', 'FileLoad', 'ToggleField', 'ToggleVariable', 'ToggleDict',
                 'ToggleScreenVariable', 'ToggleLocalVariable'):
        if hasattr(sdk, name): setattr(ns['renpy'].store, name, getattr(sdk, name))
    ns['renpy'].ui.ChoiceReturn = sdk.ChoiceReturn
    ns['renpy'].ui.ChoiceJump = sdk.ChoiceJump
    ns['_vnf_runtime'].action_binding_types = ns['_vnf_capture_sdk_action_types']()
    for name in ('Partial', 'Curry'):
        if hasattr(sdk, name): ns['_vnf_runtime'].action_binding_types[(False, id(getattr(sdk, name)))] = (getattr(sdk, name), name)
    return sdk
