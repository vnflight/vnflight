"""Conservative AST guard for containers escaping into Ren'Py shim runtime state.

Fresh local containers are safe within their creation checkpoint. This guard
checks storage boundaries, including local aliases appended to a retained box.
It is not an interprocedural proof; engine-backed tests cover selected callbacks.
"""
import ast


CONTAINERS = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)
STORE_FACTORIES = {'list', 'dict', 'set', 'sorted'}
MUTATORS = {'append', 'extend', 'insert', 'update', 'setdefault', 'add'}


def runtime_container_violations(tree, readonly=(), story=()):
    failures = set()
    readonly = set(readonly)
    story = set(story)

    def story_target(node):
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        return isinstance(node, ast.Name) and node.id in story

    def name(node):
        return ast.unparse(node)

    def runtime(node):
        if isinstance(node, ast.Name):
            return node.id.lower().startswith(('_vnf_', '_vnflight_'))
        if isinstance(node, (ast.Attribute, ast.Subscript)):
            return runtime(node.value) or isinstance(node.value, ast.Name) and node.value.id == 'self'
        return False

    def visit_scope(body, local=False):
        aliases = {}
        retained_aliases = set()
        global_names = {global_name for node in body for child in ast.walk(node)
                        if isinstance(child, ast.Global) for global_name in child.names}

        def retained(node):
            if runtime(node):
                return True
            while isinstance(node, (ast.Attribute, ast.Subscript)):
                node = node.value
            return isinstance(node, ast.Name) and node.id in retained_aliases

        def unsafe(node):
            if isinstance(node, CONTAINERS):
                return True
            if isinstance(node, ast.Tuple):
                return unsafe_items(node)
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id.startswith('_VNF_NATIVE_'):
                    return any(unsafe_items(arg) for arg in node.args) or any(
                        unsafe(kw.value) for kw in node.keywords)
                return isinstance(node.func, ast.Name) and node.func.id in STORE_FACTORIES
            if isinstance(node, ast.Name):
                return aliases.get(node.id, (False, False))[0]
            if isinstance(node, ast.IfExp):
                return unsafe(node.body) or unsafe(node.orelse)
            if isinstance(node, ast.BoolOp):
                return any(unsafe(value) for value in node.values)
            return False

        def unsafe_items(node):
            if isinstance(node, ast.Name):
                return aliases.get(node.id, (False, False))[1]
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                return any(unsafe(item) for item in node.elts)
            if isinstance(node, ast.Dict):
                return any(unsafe(item) for item in node.values)
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
                return unsafe(node.elt)
            if isinstance(node, ast.DictComp):
                return unsafe(node.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                return any(unsafe_items(arg) for arg in node.args) or any(
                    unsafe(kw.value) for kw in node.keywords)
            return False

        def report(node, target, value):
            key = name(target)
            shallow_copy = isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Slice)
            if key not in readonly and not story_target(target) and (unsafe_items(value) if shallow_copy else unsafe(value)):
                failures.add((node.lineno, key, name(value)))

        def walk(node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit_scope(node.body, local=True)
                return
            if isinstance(node, ast.ClassDef):
                visit_scope(node.body)
                return
            if isinstance(node, ast.If):
                walk(node.test)
                before = dict(aliases), set(retained_aliases)
                for child in node.body:
                    walk(child)
                left = dict(aliases), set(retained_aliases)
                aliases.clear(); aliases.update(before[0])
                retained_aliases.clear(); retained_aliases.update(before[1])
                for child in node.orelse:
                    walk(child)
                for key in set(left[0]) | set(aliases):
                    a, b = left[0].get(key, (False, False)), aliases.get(key, (False, False))
                    aliases[key] = (a[0] or b[0], a[1] or b[1])
                retained_aliases.update(left[1])
                return
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if retained(target) and (not local or not isinstance(target, ast.Name) or target.id in global_names):
                        report(node, target, value)
                    if isinstance(target, ast.Name):
                        aliases[target.id] = (unsafe(value), unsafe_items(value))
                        if retained(value):
                            retained_aliases.add(target.id)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in MUTATORS and retained(node.func.value)
                    and not story_target(node.func.value)):
                for value in node.args:
                    if node.func.attr in ('extend', 'update'):
                        if unsafe_items(value):
                            failures.add((node.lineno, name(node.func.value), name(value)))
                    else:
                        report(node, node.func.value, value)
            for child in ast.iter_child_nodes(node):
                walk(child)

        for node in body:
            walk(node)

    visit_scope(tree.body)
    return sorted(failures)
