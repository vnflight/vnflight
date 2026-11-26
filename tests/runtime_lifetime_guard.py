"""Collect possible runtime writes through lexical names, without running the shim.

Local assignments kill aliases in statement order. Branches and enclosing
closure cells use a possible-alias union: this is a declaration guard, not a
proof of callback timing or general interprocedural data flow. Arguments,
unrelated receivers named ``runtime``, and nested local shadows are not aliases.
"""
import ast


def runtime_attribute_writes(tree):
    # The shim must compile on Python 2. Do not silently misclassify the
    # enclosing-scope bindings of unsupported assignment expressions.
    if any(isinstance(node, ast.NamedExpr) for node in ast.walk(tree)):
        raise ValueError('Assignment expressions are outside the shim lifetime guard subset')
    found = set()
    root = '_vnf_runtime'
    module_aliases = {root}

    def names(target):
        return {n.id for n in ast.walk(target)
                if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}

    def scope_bindings(body):
        bound, external, globals_ = set(), set(), set()
        def collect(node):
            if isinstance(node, (ast.Lambda, ast.GeneratorExp, ast.ListComp,
                                 ast.SetComp, ast.DictComp)):
                # Their targets are not function-local statement bindings.
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
                return
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                external.update(node.names)
                if isinstance(node, ast.Global):
                    globals_.update(node.names)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                bound.update(a.asname or a.name.split('.')[0] for a in node.names)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                bound.add(node.id)
            for child in ast.iter_child_nodes(node):
                collect(child)
        for node in body:
            collect(node)
        return bound - external, globals_

    def scope(body, inherited, parameters=(), local=True, class_scope=False):
        aliases = set(inherited)
        if local:
            bound, globals_ = scope_bindings(body)
            aliases.difference_update(bound | set(parameters) | globals_)
            aliases.update(globals_ & module_aliases)
        canonical = root in aliases
        nested = []

        def expression(node, env):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                if isinstance(node.value, ast.Name) and node.value.id in env:
                    found.add(node.attr)
            for child in ast.iter_child_nodes(node):
                expression(child, env)

        def assign(target, value, env):
            expression(target, env)
            is_alias = isinstance(value, ast.Name) and value.id in env
            env.difference_update(names(target))
            if isinstance(target, ast.Name) and (is_alias or target.id == root and canonical):
                env.add(target.id)

        def block(statements, env):
            for node in statements:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nested.append((node, set(env)))
                    for value in node.decorator_list + node.args.defaults + [
                            x for x in node.args.kw_defaults if x is not None]:
                        expression(value, env)
                    env.discard(node.name)
                elif isinstance(node, ast.ClassDef):
                    scope(node.body, env, local=False, class_scope=True)
                    env.discard(node.name)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    if node.value is not None:
                        expression(node.value, env)
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    # Evaluate one RHS before assigning any of a=b=runtime.
                    value_alias = isinstance(node.value, ast.Name) and node.value.id in env
                    for target in targets:
                        assign(target, node.value, env)
                        if value_alias and isinstance(target, ast.Name):
                            env.add(target.id)
                elif isinstance(node, (ast.AugAssign, ast.Delete)):
                    for target in node.targets if isinstance(node, ast.Delete) else [node.target]:
                        assign(target, None, env)
                elif isinstance(node, ast.If):
                    expression(node.test, env)
                    env = block(node.body, set(env)) | block(node.orelse, set(env))
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                    expression(node.iter if isinstance(node, (ast.For, ast.AsyncFor)) else node.test, env)
                    body_env = set(env)
                    if hasattr(node, 'target'):
                        assign(node.target, None, body_env)
                    env.update(block(node.body, body_env))
                    env.update(block(node.orelse, set(env)))
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        expression(item.context_expr, env)
                        if item.optional_vars is not None:
                            assign(item.optional_vars, None, env)
                    env = block(node.body, env)
                elif isinstance(node, ast.Try):
                    entry = set(env)
                    paths = block(node.orelse, block(node.body, set(entry)))
                    for handler in node.handlers:
                        handler_env = set(entry)
                        if handler.name:
                            handler_env.discard(handler.name)
                        paths.update(block(handler.body, handler_env))
                    env = block(node.finalbody, paths)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    env.difference_update(a.asname or a.name.split('.')[0] for a in node.names)
                else:
                    expression(node, env)
                for _, captured in nested:
                    captured.update(env)
                if not local and not class_scope:
                    module_aliases.update(env)
            return env

        block(body, aliases)
        for node, captured in nested:
            args = node.args
            parameters = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
            parameters += [a.arg for a in (args.vararg, args.kwarg) if a is not None]
            # Class attributes are not lexical cells available to methods.
            scope(node.body, inherited if class_scope else captured, parameters)

    scope(tree.body, {root}, local=False)
    return found
