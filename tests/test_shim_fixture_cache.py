"""Compilation may be shared; test state and caller-owned ASTs must not be."""
import ast
import gc
import os

import pytest

import test_shim_static as shim


def test_cached_compilation_executes_fresh_globals_classes_and_defaults():
    nodes = ast.parse("def probe(values=[]):\n    return values\n").body
    first = shim.exec_shim_nodes(nodes)
    second = shim.exec_shim_nodes(nodes)
    first["probe"]().append("changed")
    first["_vnf_runtime"].preference_claims["changed"] = True
    assert second["probe"]() == []
    assert second["preference_claims"] == {}
    assert first["probe"].__globals__ is first
    assert second["probe"].__globals__ is second
    assert first["_VNFAutoSkipState"] is not second["_VNFAutoSkipState"]
    assert first["_vnf_autoskip"] is not second["_vnf_autoskip"]
    assert first["_vnf_runtime"] is not second["_vnf_runtime"]


def test_cached_code_uses_current_injected_namespace():
    nodes = ast.parse("def probe():\n    return injected\n").body
    for value in (11, 22, 11):
        namespace = {"injected": value}
        assert shim.exec_shim_nodes(nodes, namespace) is namespace
        assert namespace["probe"]() == value


def test_modified_caller_node_is_not_replaced_by_cached_name():
    nodes = ast.parse("def probe():\n    return 11\n").body
    assert shim.exec_shim_nodes(nodes)["probe"]() == 11
    nodes[0].body[0].value.value = 22
    assert shim.exec_shim_nodes(nodes)["probe"]() == 22
    nodes[0].body[0].value.value = 11
    assert shim.exec_shim_nodes(nodes)["probe"]() == 11


def test_public_ast_mutation_does_not_contaminate_cached_loader():
    misses = shim._fixture_source_index.cache_info().misses
    before = shim.load_shim_functions("_vnf_text")["_vnf_text"]("hello")
    collecting = gc.isenabled()
    module = shim.parse_shim_python()
    assert gc.isenabled() == collecting
    node = shim.function_node(module, "_vnf_text")
    node.body = ast.parse("return 'contaminated'").body
    assert shim.load_shim_functions("_vnf_text")["_vnf_text"]("hello") == before
    assert ast.dump(shim.function_node(shim.parse_shim_python(), "_vnf_text")) != ast.dump(node)
    selected, cls = shim.shim_nodes('_vnf_text', classes=('_VNFRequestState',))
    assert ast.dump(selected) == ast.dump(shim.function_node(shim.parse_shim_python(), '_vnf_text'))
    assert ast.dump(cls) == ast.dump(next(n for n in module.body
                                        if isinstance(n, ast.ClassDef) and n.name == '_VNFRequestState'))
    selected.body = ast.parse("return 'contaminated'").body
    cls.name = 'Contaminated'
    again, fresh_cls = shim.shim_nodes('_vnf_text', classes=('_VNFRequestState',))
    assert ast.dump(again) != ast.dump(selected)
    assert fresh_cls.name == '_VNFRequestState'
    assert shim._fixture_source_index.cache_info().misses - misses <= 1
    assert shim.load_shim_functions('_vnf_text')['_vnf_text']('hello') == before


def test_content_change_invalidates_even_when_size_and_mtime_match(tmp_path, monkeypatch):
    path = tmp_path / "fixture.rpy"
    source = shim.SHIM.read_text(encoding="utf-8")
    source += "\ninit python:\n    def cache_probe():\n        return 11\n"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(shim, "SHIM", path)
    assert shim.load_shim_functions("cache_probe")["cache_probe"]() == 11
    assert shim.shim_nodes('cache_probe')[0].body[0].value.value == 11
    stat = path.stat()
    path.write_text(source[:-3] + "22\n", encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size
    assert shim.load_shim_functions("cache_probe")["cache_probe"]() == 22
    assert shim.shim_nodes('cache_probe')[0].body[0].value.value == 22
    path.write_text(source + "\ninit python:\n    invalid syntax!\n", encoding="utf-8")
    with pytest.raises(SyntaxError):
        shim.load_shim_functions("cache_probe")


def test_index_preserves_first_breadth_first_function_match():
    source = """init python:
    def outer():
        def probe():
            return 'nested'
    def probe():
        return 'first top-level'
    def probe():
        return 'second top-level'
"""
    module, functions = shim._fixture_source_index(source, "example.rpy")
    assert functions["probe"] is shim.function_node(module, "probe")
    assert functions["probe"].body[0].value.value == "first top-level"


def test_prelude_compiles_once_across_distinct_function_selections():
    shim.load_shim_functions("_vnf_text")
    prelude_misses = shim._support_prelude_code.cache_info().misses
    ns_a = shim.load_shim_functions("_vnf_cmd_act")
    ns_b = shim.load_shim_functions("_vnf_cmd_save")
    ns_c = shim.load_shim_functions("_vnf_push_game_state")
    assert shim._support_prelude_code.cache_info().misses == prelude_misses
    assert ns_a["_vnf_cmd_act"].__globals__ is ns_a
    assert ns_b["_vnf_cmd_save"].__globals__ is ns_b
    assert ns_c["_vnf_push_game_state"].__globals__ is ns_c
    assert ns_a["_vnf_runtime"] is not ns_b["_vnf_runtime"]
    assert ns_b["_vnf_runtime"] is not ns_c["_vnf_runtime"]
