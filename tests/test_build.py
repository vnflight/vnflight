"""Tests for build_vnflight.py — split and standalone artifacts."""

import sys
import os
import ast
import json
import re
import subprocess
import tempfile
import textwrap
import types

import pytest

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_src = os.path.join(_root, "src")
if _src not in sys.path:
    sys.path.insert(0, _src)
if _root not in sys.path:
    sys.path.insert(1, _root)


def _read_normalized(path: str) -> str:
    """Read a file and strip CR so platform-newline drift doesn't fail comparison."""
    with open(path, "rb") as f:
        return f.read().decode("utf-8").replace("\r\n", "\n")


def _read_repo_text(*parts: str) -> str:
    return open(os.path.join(_root, *parts), encoding="utf-8").read()


@pytest.fixture(scope="module")
def standalone_artifact(tmp_path_factory):
    out = tmp_path_factory.mktemp("standalone") / "vnflight.py"
    result = subprocess.run(
        [sys.executable, os.path.join(_root, "build_vnflight.py"),
         "--single-file", "--output", str(out)],
        capture_output=True, text=True, cwd=_root, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    # The single-file option changes packaging only: there is one generated
    # product body, and no companion module is needed for this artifact.
    assert out.read_bytes() == open(
        os.path.join(_root, "dist", "_vnflight_runtime.py"), "rb").read()
    assert not out.with_name("_vnflight_runtime.py").exists()
    return out


class TestBuildScript:
    """Tests for the vnflight build process."""


    def test_build_script_exists(self):
        assert os.path.exists(os.path.join(_root, "build_vnflight.py"))

    def test_source_modules_exist(self):
        src_dir = os.path.join(_root, "src", "vnflight")
        assert os.path.exists(os.path.join(src_dir, "lib.py"))
        assert os.path.exists(os.path.join(src_dir, "format.py"))
        assert os.path.exists(os.path.join(src_dir, "cli.py"))
        assert os.path.exists(os.path.join(src_dir, "mcp.py"))
        assert os.path.exists(os.path.join(src_dir, "__init__.py"))

    def test_source_modules_parse(self):
        """All source modules should be valid Python."""
        src_dir = os.path.join(_root, "src", "vnflight")
        for fname in os.listdir(src_dir):
            if fname.endswith(".py"):
                path = os.path.join(src_dir, fname)
                source = open(path, encoding="utf-8").read()
                try:
                    ast.parse(source)
                except SyntaxError as e:
                    assert False, f"Syntax error in {fname}: {e}"

    def test_built_file_parses(self):
        """The built vnflight.py should be valid Python (if it exists)."""
        built = os.path.join(_root, "vnflight_built.py")
        if os.path.exists(built):
            source = open(built, encoding="utf-8").read()
            ast.parse(source)  # Would raise SyntaxError on failure.

    def test_vnflight_py_matches_build_output(self):
        """Committed vnflight.py must equal what build_vnflight.py produces.

        Without this, hand-edits to src/vnflight/ that aren't followed by a
        build run go unnoticed and vnflight.py drifts. CI shouldn't accept
        a state where running the build script would change a tracked file.
        """
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "vnflight_check.py")
            result = subprocess.run(
                [sys.executable, os.path.join(_root, "build_vnflight.py"),
                 "--output", out],
                capture_output=True, text=True, cwd=_root, timeout=60,
            )
            assert result.returncode == 0, (
                f"build_vnflight.py failed: stderr={result.stderr}"
            )
            committed = _read_normalized(os.path.join(_root, "dist", "vnflight.py"))
            built = _read_normalized(out)
            assert _read_normalized(os.path.join(tmp, "_vnflight_runtime.py")) == \
                _read_normalized(os.path.join(_root, "dist", "_vnflight_runtime.py"))
            if committed != built:
                # Show a tight summary; full diff would be 10k+ lines.
                msg = (
                    "vnflight.py is out of sync with build_vnflight.py output. "
                    "Run `python build_vnflight.py` to "
                    "regenerate.\n"
                    f"  committed: {len(committed):,} chars / "
                    f"{committed.count(chr(10)):,} lines\n"
                    f"  built:     {len(built):,} chars / "
                    f"{built.count(chr(10)):,} lines"
                )
                # Find the first differing line for a useful pointer.
                c_lines = committed.splitlines()
                b_lines = built.splitlines()
                for i, (a, b) in enumerate(zip(c_lines, b_lines)):
                    if a != b:
                        msg += (
                            f"\n  first diff at line {i + 1}:\n"
                            f"    committed: {a!r}\n"
                            f"    built:     {b!r}"
                        )
                        break
                assert False, msg

    def test_vnflight_py_exists(self):
        """The committed artifact lives at dist/vnflight.py."""
        assert os.path.exists(os.path.join(_root, "dist", "vnflight.py"))

    def test_vnflight_py_executes_delivery_ownership(self):
        code = (
            "import runpy; "
            "ns=runpy.run_path('dist/vnflight.py', run_name='artifact_test'); "
            "c=ns['BridgeClient'].__new__(ns['BridgeClient']); "
            "c._delivered_action_events=set(); "
            "c._delivered_action_event_ownership=set(); "
            "c._record_delivered_action_events([(1, 2)]); "
            "assert c._action_event_was_delivered((1, 2)); "
            "c.reset_action_event_delivery(); "
            "assert not c._action_event_was_delivered((1, 2))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert result.returncode == 0, result.stderr

    def test_vnflight_py_executes_multihop_stop_cleanup(self):
        """Flattened single-file runtime must resolve all stop cleanup helpers without stripped-alias errors."""
        code = textwrap.dedent(
            """
            from contextlib import nullcontext
            import runpy
            from types import SimpleNamespace

            ns = runpy.run_path("dist/vnflight.py", run_name="artifact_test")
            mod_g = ns["stop_reservation"].__globals__
            rec = lambda pid: {"pid": pid, "created_at": pid, "executable": "/owned/bin"}
            for mode in ("root_alive", "root_dead", "write_error", "limit"):
                root, mid, child = rec(1000), rec(1001), rec(1100)
                descendants = [mid] if mode != "limit" else [rec(i) for i in range(1001, 1033)]
                known = {"status": "pending", "process": root, "slot_id": 1, "launched_children": list(descendants)}
                doc = {"reservations": {"a": known}}
                ended, calls = set(), []
                if mode == "root_dead":
                    ended.add(1000)

                def capture(parent, *, handle_held, _root=root, _mid=mid, _child=child, _desc=descendants, _ended=ended):
                    if parent == _root:
                        return list(_desc)
                    if parent == _mid and handle_held and _mid["pid"] in _ended:
                        return [_child]
                    return []

                def mutate(fn, _doc=doc, _mid=mid, _ended=ended, _mode=mode):
                    if fn.__name__ == "merge" and _mid["pid"] in _ended and _mode == "write_error":
                        raise OSError("transient write failure")
                    fn(_doc)
                    return _doc

                def terminate(r, _calls=calls, _ended=ended, _child=child, _mode=mode):
                    _calls.append(r["pid"])
                    if r == _child and _mode == "limit":
                        return False
                    _ended.add(r["pid"])
                    return True

                client = SimpleNamespace(
                    free_slot=lambda *_: (True, {}),
                    _request=lambda *_a: (200, {"cleanup": {"pending": True}}),
                )
                rt = SimpleNamespace(
                    selected=lambda _, _k=known: ("a", _k.copy()),
                    mutate=mutate,
                    binding=SimpleNamespace(bridge_url="http://127.0.0.1:9", bridge_launch_id="b"),
                    client=lambda **_kw: client,
                    reservation_status=lambda *_a, **_kw: (200, {"state": "pending"}),
                )
                mod_g["probe_bridge"] = lambda _: {"bridge_launch_id": "b"}
                mod_g["owned_process_state"] = lambda r, _ended=ended: "dead" if r["pid"] in _ended else "alive"
                mod_g["terminate_owned_process"] = terminate
                mod_g["held_owned_process"] = lambda r, _ended=ended: nullcontext(r["pid"] not in _ended)
                mod_g["capture_launched_children"] = capture
                if mode == "limit":
                    try:
                        ns["stop_reservation"](rt, "a", quit_wait=0, release_install=False, warnings=[], retained_raises=True)
                    except ns["StopIncomplete"]:
                        pass
                    else:
                        raise AssertionError("expected StopIncomplete")
                    assert 1100 in calls and child in known["launched_children"] and len(known["launched_children"]) == 32
                else:
                    ns["stop_reservation"](rt, "a", quit_wait=0, release_install=False, warnings=[], retained_raises=True)
                    assert 1100 in calls and 1100 in ended and known["status"] == "ended"
            """
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert result.returncode == 0, result.stderr

    def test_vnflight_py_parses(self):
        source = open(os.path.join(_root, "dist", "vnflight.py"), encoding="utf-8").read()
        ast.parse(source)

    def test_vnflight_py_executes_presentation_merge(self):
        """Stripped package imports must not leave unresolved aliases."""
        code = (
            "import runpy; "
            "ns=runpy.run_path('dist/vnflight.py', run_name='artifact_test'); "
            "assert ns['_merge_story_render_sections_by_bridge_sequence']"
            "([], []) == []"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert result.returncode == 0, result.stderr

    def test_vnflight_py_settles_unannotated_navigation(self):
        """Exercise the consumer too: flattening imports must preserve its helper."""
        code = (
            "import runpy; "
            "ns=runpy.run_path('dist/vnflight.py', run_name='artifact_test'); "
            "observer=ns['_ActSettleObserver'](None, pre_surface_sig=None, "
            "story_entry=False, rescrape_expected=False); "
            "observer.note_transaction(dict(transaction_state='settled', "
            "settled_by='navigation_completed', resolved_as='button', "
            "interaction_type='nav', wait_after_action=None, story_entry=None)); "
            "assert observer._navigation_completed"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert result.returncode == 0, result.stderr

    def test_vnflight_py_executes_action_surface_projection(self):
        """The built artifact must retain the extracted signature policy."""
        code = (
            "import json, runpy; "
            "ns=runpy.run_path('dist/vnflight.py', run_name='artifact_test'); "
            "value=ns['actionable_request_signature']({"
            "'id':'next','reissue_root_request_id':'root',"
            "'type':'choice_request','choices':[{'label':'Continue'}]}); "
            "data=json.loads(value); "
            "assert data['request_id']=='root'; "
            "assert data['choices']==[{'label':'Continue'}]"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert result.returncode == 0, result.stderr

    def test_shim_exists(self):
        assert os.path.exists(os.path.join(_root, "vnflight.rpy"))

    def test_shim_load_uses_public_renpy_load_api(self):
        source = open(os.path.join(_root, "vnflight.rpy"), encoding="utf-8").read()
        assert 'getattr(renpy.exports, "load", None)' in source
        assert "renpy.loadsave.list_slots()" in source
        assert "Save slot '{}' not found" in source
        assert '_load_fn(slot)' in source
        assert 'success=False' in source
        assert "renpy.loadsave.load(slot)" not in source

    def test_bridge_exists(self):
        assert os.path.exists(os.path.join(_root, "src", "vnflight", "bridge.py"))

    def test_bridge_parses(self):
        source = open(os.path.join(_root, "src", "vnflight", "bridge.py"), encoding="utf-8").read()
        ast.parse(source)


class TestDuplicateNameGuard:
    """Duplicate top-level names across concatenated modules shadow each
    other in the built file (last module wins), so the artifact behaves
    differently from the tested package — e.g. lib.py's
    _normalized_game_id_collision used to silently replace client.py's
    version in vnflight.py.  The build must fail on any new duplicate."""

    def test_guard_detects_cross_module_duplicates(self):
        import build_vnflight

        dups = build_vnflight._find_duplicate_definitions({
            "a.py": "def foo():\n    return 1\n\nBAR = 1\n",
            "b.py": "def foo():\n    return 2\n\ndef unique():\n    pass\n",
            "c.py": "BAR = 2\n",
        })
        assert dups == {"foo": ["a.py", "b.py"], "BAR": ["a.py", "c.py"]}

    def test_guard_detects_duplicate_classes(self):
        import build_vnflight

        dups = build_vnflight._find_duplicate_definitions({
            "a.py": "class Thing:\n    pass\n",
            "b.py": "class Thing:\n    pass\n",
        })
        assert dups == {"Thing": ["a.py", "b.py"]}

    def test_guard_ignores_imports_and_same_module_rebinds(self):
        import build_vnflight

        dups = build_vnflight._find_duplicate_definitions({
            "a.py": "def foo():\n    return 1\n",
            # Importing a shared name is the sanctioned way to reuse it;
            # rebinding within one module shadows identically in package
            # and artifact, so neither is a build-breaking duplicate.
            "b.py": "from .a import foo\n\nlocal = 1\nlocal = 2\n",
        })
        assert dups == {}

    def test_guard_honours_allowlist(self):
        import build_vnflight

        dups = build_vnflight._find_duplicate_definitions(
            {
                "bridge.py": "def main():\n    pass\n",
                "cli.py": "def main():\n    pass\n",
            },
        )
        assert dups == {}  # "main" is the documented deliberate override.
        dups = build_vnflight._find_duplicate_definitions(
            {
                "bridge.py": "def main():\n    pass\n",
                "cli.py": "def main():\n    pass\n",
            },
            allowlist=frozenset(),
        )
        assert dups == {"main": ["bridge.py", "cli.py"]}

    def test_build_aborts_on_synthetic_duplicate(self, monkeypatch, tmp_path):
        import build_vnflight

        (tmp_path / "one.py").write_text(
            "def collide():\n    return 1\n", encoding="utf-8"
        )
        (tmp_path / "two.py").write_text(
            "def collide():\n    return 2\n", encoding="utf-8"
        )
        monkeypatch.setattr(build_vnflight, "SRC_DIR", tmp_path)
        monkeypatch.setattr(build_vnflight, "MODULE_ORDER", ["one.py", "two.py"])
        out = tmp_path / "out.py"
        with pytest.raises(SystemExit):
            build_vnflight.build(out)
        assert not out.exists()

    def test_every_package_module_is_in_the_single_file_build(self):
        # A module left out of MODULE_ORDER makes its names undefined only in
        # the single-file artifact, where the package tests do not look.
        import build_vnflight

        package = os.path.join(_root, "src", "vnflight")
        modules = {name for name in os.listdir(package) if name.endswith(".py")}
        missing = sorted(modules - set(build_vnflight.MODULE_ORDER) - {"__init__.py", "__main__.py"})
        assert missing == [], "Not in build_vnflight.MODULE_ORDER: " + ", ".join(missing)

    def test_real_modules_have_no_unallowlisted_duplicates(self):
        import build_vnflight

        module_sources = {}
        for mod_name in build_vnflight.MODULE_ORDER:
            path = os.path.join(_root, "src", "vnflight", mod_name)
            if os.path.exists(path):
                module_sources[mod_name] = open(path, encoding="utf-8").read()
        dups = build_vnflight._find_duplicate_definitions(module_sources)
        assert dups == {}, (
            "Duplicate top-level names across src/vnflight modules — the "
            f"built vnflight.py would shadow them: {dups}"
        )

    def test_real_modules_do_not_alias_stripped_intra_package_imports(self):
        """The concatenated build strips imports, not their alias contract."""
        import build_vnflight

        offenders = []
        allowed = [
            ("cli.py", ("main",), "bridge", 1,
             "run_bridge_server", "_bridge_run"),
        ]
        seen_allowed = []
        for mod_name in build_vnflight.MODULE_ORDER:
            path = os.path.join(_root, "src", "vnflight", mod_name)
            if not os.path.exists(path):
                continue
            tree = ast.parse(open(path, encoding="utf-8").read())
            scope = []

            class ImportAliasVisitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node):
                    scope.append(node.name)
                    self.generic_visit(node)
                    scope.pop()

                visit_AsyncFunctionDef = visit_FunctionDef

                def visit_ImportFrom(self, node):
                    intra_package = node.level > 0 or (
                        node.module or "").startswith("vnflight.")
                    if not intra_package:
                        return
                    for alias in node.names:
                        if not alias.asname or alias.asname == alias.name:
                            continue
                        signature = (
                            mod_name, tuple(scope), node.module, node.level,
                            alias.name, alias.asname,
                        )
                        if signature in allowed:
                            seen_allowed.append(signature)
                        else:
                            offenders.append(
                                f"{mod_name}:{node.lineno} "
                                f"{alias.name} as {alias.asname}"
                            )

            ImportAliasVisitor().visit(tree)

        assert offenders == [], (
            "Intra-package aliases are stripped by the single-file "
            f"build and become undefined: {offenders}"
        )
        assert seen_allowed == allowed, (
            "The CLI bridge-mode import has an explicit built-artifact "
            "fallback. Its scope and occurrence count are part of the narrow "
            "exception; update it when that code changes: "
            f"{seen_allowed}"
        )


class TestConfigFiles:
    """Tests for configuration files."""

    def test_vnflight_json_exists(self):
        path = os.path.join(_root, "vnflight.json")
        if not os.path.exists(path):
            # Try default.
            path = os.path.join(_root, "vnflight.default.json")
        assert os.path.exists(path), "Neither vnflight.json nor vnflight.default.json found"

    def test_vnflight_json_valid(self):
        for name in ("vnflight.json", "vnflight.default.json"):
            path = os.path.join(_root, name)
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                assert isinstance(data, dict)
                break

    def test_vnflight_game_ids_do_not_have_normalized_collisions(self):
        for name in ("vnflight.json", "vnflight.default.json"):
            path = os.path.join(_root, name)
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            seen: dict[str, str] = {}
            for game_id in (data.get("games") or {}):
                normalized = re.sub(r"[^a-z0-9]+", "", game_id.lower())
                previous = seen.get(normalized)
                assert previous is None, (
                    f"{name} has normalized game-id collision: "
                    f"{previous!r} and {game_id!r}"
                )
                seen[normalized] = game_id

    def test_default_configs_have_required_fields(self):
        for name in ("vnflight.default.json",):
            path = os.path.join(_root, name)
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                assert "games" in data or "profiles" in data, \
                    f"{name} should have 'games' or 'profiles'"


    def test_default_config_mod_entries_use_the_form_install_shim_accepts(self):
        """install-shim indexes mod["source"] / mod["target"]; the default
        config's examples were plain strings and crashed the quick install
        for anyone who copied them."""
        # Dev repo: the default template and the release template.
        # Assembled release tree: the staged vnflight.json template.
        candidates = [
            os.path.join(_root, "vnflight.default.json"),
            os.path.join(_root, "release_assets", "vnflight.release.json"),
            os.path.join(_root, "vnflight.json"),
        ]
        checked = 0
        for path in candidates:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            checked += 1
            for game_id, game in (data.get("games") or {}).items():
                if not isinstance(game, dict):  # "_comment" keys
                    continue
                for mod in game.get("mods") or []:
                    assert isinstance(mod, dict), (path, game_id, mod)
                    source = mod.get("source")
                    target = mod.get("target")
                    assert isinstance(source, str) and source.endswith(".rpy"), (path, game_id, mod)
                    assert isinstance(target, str) and target.startswith("vnf_"), (path, game_id, mod)
        assert checked, "no config template found"


class TestArtifactLayouts:
    """The committed artifact must resolve its project root from both
    layouts users get: a clone (dist/vnflight.py, shim and config one level
    up) and a flat release folder, with either artifact format."""

    def _layout(self, tmp_path, flat, standalone):
        import shutil
        root = tmp_path / ("flat" if flat else "clone")
        root.mkdir()
        target = root / "vnflight.py" if flat else root / "dist" / "vnflight.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        if standalone:
            shutil.copy(standalone, target)
        else:
            shutil.copy(os.path.join(_root, "dist", "vnflight.py"), target)
            shutil.copy(os.path.join(_root, "dist", "_vnflight_runtime.py"), target.parent)
        shutil.copy(os.path.join(_root, "vnflight.rpy"), root / "vnflight.rpy")
        game = root / "mygame"
        (game / "game").mkdir(parents=True)
        (root / "vnflight.json").write_text(json.dumps({
            "games": {"mygame": {"name": "My Game", "launch": "renpy.exe mygame",
                                 "game_dir": "mygame", "mods": []}}}), encoding="utf-8")
        return root, target, game

    def _run(self, root, target, *args):
        rel = os.path.relpath(target, root).replace(os.sep, "/")
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   VNFLIGHT_DATA_DIR=str(root / ".state"))
        return subprocess.run(
            [sys.executable, rel, *args], cwd=root, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=120)

    @pytest.mark.parametrize("flat", [False, True], ids=["clone-dist", "flat-release"])
    @pytest.mark.parametrize("single_file", [False, True], ids=["split", "single"])
    def test_games_and_install_shim_resolve_the_root(self, tmp_path, flat, single_file,
                                                    standalone_artifact):
        root, target, game = self._layout(
            tmp_path, flat, standalone_artifact if single_file else None)

        games = self._run(root, target, "games")
        assert games.returncode == 0, games.stdout + games.stderr
        assert "mygame" in games.stdout

        install = self._run(root, target, "--yes", "--quiet", "install-shim", "mygame")
        assert install.returncode == 0, install.stdout + install.stderr
        assert (game / "game" / "vnflight.rpy").read_bytes() == \
            (root / "vnflight.rpy").read_bytes()


class TestVersionConstant:
    """One version string: src/vnflight/__init__.py.  The build copies it
    into the artifact; nothing else may spell it out."""

    def test_artifact_version_equals_the_package_version(self):
        sys.path.insert(0, os.path.join(_root, "src"))
        try:
            from vnflight import __version__
        finally:
            sys.path.pop(0)
        text = open(os.path.join(_root, "dist", "vnflight.py"), encoding="utf-8").read()
        found = re.findall(r'^__version__ = "([^"]+)"$', text, re.M)
        assert found == [__version__]
        assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)

    def test_no_module_hardcodes_a_version(self):
        src = os.path.join(_root, "src", "vnflight")
        for name in os.listdir(src):
            if not name.endswith(".py") or name == "__init__.py":
                continue
            text = open(os.path.join(src, name), encoding="utf-8").read()
            assert not re.search(r'^VERSION\s*=\s*"', text, re.M), name
            assert not re.search(r'"version":\s*"\d+\.\d+', text), name



@pytest.mark.parametrize("unknown", [["--to=sample-value"], ["--to", "sample-value"]])
def test_mcp_cli_usage_error_omits_option_values(unknown):
    result = subprocess.run([sys.executable, os.path.join(_root, "dist", "vnflight.py"), "mcp", *unknown],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert result.returncode == 2 and "error" in result.stderr
    assert "sample-value" not in result.stderr + result.stdout


def test_artifact_exports_private_hub_http_request_helper():
    import io
    import runpy
    import urllib.error

    ns = runpy.run_path(os.path.join(_root, "dist", "vnflight.py"), run_name="artifact_http_helper_test")
    helper = ns.get("_http_request")
    assert callable(helper)
    seen = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b'{"ok": true, "slots": [1]}'

    def _fake_urlopen(req, timeout=5.0):
        seen.append((req.get_method(), req.full_url, req.data, timeout))
        if req.full_url.endswith("/conflict"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=None, fp=io.BytesIO(b'{"error": "busy"}')
            )
        return _FakeResp()

    helper.__globals__["bridge_urlopen"] = _fake_urlopen
    code, payload = helper("POST", "http://127.0.0.1:19500/status", {"probe": 1}, timeout=1.5)
    assert code == 200 and payload == {"ok": True, "slots": [1]}
    assert seen[0] == ("POST", "http://127.0.0.1:19500/status", b'{"probe": 1}', 1.5)
    err_code, err_payload = helper("GET", "http://127.0.0.1:19500/conflict", timeout=1.0)
    assert err_code == 409 and err_payload == {"error": "busy"}


class TestShimBuild:
    """Tests for assembling root vnflight.rpy from src/shim/ and target_matching.py."""

    def test_vnflight_rpy_matches_shim_build_output_and_check_is_readonly(self, tmp_path):
        import build_vnflight as bv

        shim_path = os.path.join(_root, "vnflight.rpy")
        before_stat = os.stat(shim_path)
        before_bytes = open(shim_path, "rb").read()
        assert bv.assemble_shim() == _read_normalized(shim_path)

        check = subprocess.run(
            [sys.executable, os.path.join(_root, "build_vnflight.py"), "--check"],
            capture_output=True, text=True, cwd=_root, timeout=60,
        )
        assert check.returncode == 0, check.stderr
        assert open(shim_path, "rb").read() == before_bytes
        assert os.stat(shim_path).st_mtime_ns == before_stat.st_mtime_ns

        stale_shim = tmp_path / "vnflight.rpy"
        stale_shim.write_text("# stale\n", encoding="utf-8")
        stale_check = subprocess.run(
            [
                sys.executable, os.path.join(_root, "build_vnflight.py"),
                "--check", "--shim-output", str(stale_shim),
            ],
            capture_output=True, text=True, cwd=_root, timeout=60,
        )
        assert stale_check.returncode == 1
        assert stale_shim.read_text(encoding="utf-8") == "# stale\n"

    def test_shim_manifest_rejects_missing_duplicate_and_unexpected_files(self, tmp_path):
        import shutil
        import build_vnflight as bv

        copy_dir = tmp_path / "shim"
        shutil.copytree(os.path.join(_root, "src", "shim"), copy_dir)
        assert bv.validate_shim_manifest(copy_dir)

        dup_manifest = bv.SHIM_MANIFEST + ({"kind": "py", "file": "01_bootstrap_and_config.py"},)
        with pytest.raises(ValueError, match="Duplicate shim slice"):
            bv.validate_shim_manifest(copy_dir, dup_manifest)

        extra = copy_dir / "99_unexpected.py"
        extra.write_text("# -*- coding: utf-8 -*-\npass\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Unexpected shim slice"):
            bv.validate_shim_manifest(copy_dir)
        extra.unlink()

        (copy_dir / "02_bridge_client.py").unlink()
        with pytest.raises(FileNotFoundError, match="Missing shim slice"):
            bv.validate_shim_manifest(copy_dir)

    def test_shim_slices_have_no_unexpected_duplicate_definitions(self, tmp_path):
        import build_vnflight as bv

        assert bv._find_duplicate_shim_definitions() == {}

        d1 = tmp_path / "a.py"
        d2 = tmp_path / "b.py"
        d1.write_text("# -*- coding: utf-8 -*-\ndef _vnf_dup():\n    return 1\n", encoding="utf-8")
        d2.write_text("# -*- coding: utf-8 -*-\ndef _vnf_dup():\n    return 2\n", encoding="utf-8")
        mini = ({"kind": "py", "file": "a.py"}, {"kind": "py", "file": "b.py"})
        assert bv._find_duplicate_shim_definitions(tmp_path, mini) == {
            "_vnf_dup": ["src/shim/a.py", "src/shim/b.py"],
        }
        with pytest.raises(ValueError, match="Duplicate top-level shim definitions"):
            bv.assemble_shim(tmp_path, mini)

        # Raw .rpy slices with python blocks (including headers with trailing comments)
        # are checked alongside .py slices too.
        raw_dir = tmp_path / "raw_dup"
        raw_dir.mkdir()
        (raw_dir / "a.py").write_text("# -*- coding: utf-8 -*-\ndef _vnf_cmd_load():\n    return 1\n", encoding="utf-8")
        for header in ("init 999 python:", "init 999 python:  # start hook"):
            (raw_dir / "tail.rpy").write_text(f"{header}\n    def _vnf_cmd_load():\n        return 2\n", encoding="utf-8")
            raw_manifest = ({"kind": "py", "file": "a.py"}, {"kind": "raw", "file": "tail.rpy"})
            assert bv._find_duplicate_shim_definitions(raw_dir, raw_manifest) == {
                "_vnf_cmd_load": ["src/shim/a.py", "src/shim/tail.rpy"],
            }
            with pytest.raises(ValueError, match="Duplicate top-level shim definitions"):
                bv.assemble_shim(raw_dir, raw_manifest)

    def test_shim_slices_compile_on_supported_pythons(self):
        from pathlib import Path
        import build_vnflight as bv

        py_paths = [
            Path(_root) / "src" / "shim" / entry["file"]
            for entry in bv.SHIM_MANIFEST
            if entry["kind"] == "py"
        ]
        assert py_paths
        for path in py_paths:
            raw = path.read_bytes()
            text = raw.decode("utf-8").replace("\r\n", "\n")
            assert text.splitlines()[0] == bv.SHIM_CODING_COOKIE, path.name
            compile(raw, str(path), "exec")
            ast.parse(text, filename=str(path), feature_version=(3, 10))

        # When Ren'Py's Python 2.7 runtime is configured, verify direct byte-source compilation
        # using the SDK's pythonlib2.7 bootstrap when present (required by Ren'Py 6.99.4).
        py27 = os.environ.get("VNFLIGHT_PYTHON2") or os.environ.get("VNFLIGHT_TEST_PYTHON2")
        if py27 and os.path.isfile(py27):
            exe = Path(py27)
            stdlib = exe.parent.parent / "pythonlib2.7"
            compile_loop = (
                "for p in paths:\n"
                "    with open(p, 'rb') as f: src = f.read()\n"
                "    compile(src, p, 'exec')\n"
            )
            if stdlib.is_dir():
                cmd = [
                    str(exe), "-E", "-OO", "-S", "-c",
                    "import sys; sys.path[:0] = sys.argv[1:3]; paths = sys.argv[3:]\n" + compile_loop,
                    str(stdlib), str(exe.parent / "Lib"), *(str(p) for p in py_paths),
                ]
            else:
                cmd = [
                    str(exe), "-E", "-c",
                    "import sys; paths = sys.argv[1:]\n" + compile_loop,
                    *(str(p) for p in py_paths),
                ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            assert res.returncode == 0, res.stdout + res.stderr

    def test_locate_shim_line_maps_built_lines_to_exact_source_lines(self):
        from pathlib import Path
        import build_vnflight as bv

        built_lines = _read_normalized(os.path.join(_root, "vnflight.rpy")).splitlines()
        root_path = Path(_root)

        def _find_line(needle: str, occurrence: int | None = None) -> int:
            matches = [i + 1 for i, ln in enumerate(built_lines) if ln == needle]
            if occurrence is None:
                assert len(matches) == 1, (needle, matches)
                return matches[0]
            assert occurrence < len(matches), (needle, occurrence, matches)
            return matches[occurrence]

        # Derive every probe from built text so future edits shifting line numbers stay green.
        probes = [
            1,
            _find_line("python early:"),
            _find_line("init -990 python:"),
            _find_line("    class VNFBridgeClient(_VNF_NATIVE_OBJECT_TYPE):"),
            _find_line("    def _vnf_screen_widget_ids(root):"),
            _find_line("init 999 python:", occurrence=0),
            _find_line("    # BEGIN GENERATED TARGET MATCHING"),
            _find_line("    def _vnf_control_label_text(value):"),
            _find_line("    def _vnf_control_label_visible_text(value):"),
            _find_line("    def _vnf_cmd_act(cmd_name, cmd_args):"),
            _find_line("init 999 python:", occurrence=1),
            _find_line("screen vnf_command_poller():"),
        ]
        for ln in probes:
            source_label, source_line = bv.locate_shim_line(ln)
            built_text = built_lines[ln - 1]
            if source_label.startswith("src/shim/"):
                slice_lines = _read_normalized(str(root_path / source_label)).splitlines()
                slice_text = slice_lines[source_line - 1]
                expected = ("    " + slice_text if slice_text else "") if source_label.endswith(".py") else slice_text
                assert expected == built_text, (ln, source_label, source_line, expected, built_text)
            elif source_label == "src/vnflight/target_matching.py":
                tm_lines = _read_normalized(str(root_path / source_label)).splitlines()
                assert tm_lines[source_line - 1] in (
                    "def control_label_text(value):",
                    "def control_label_visible_text(value):",
                )
            elif source_label.startswith("<shim-header: "):
                assert built_text in ("init -990 python:", "init 999 python:")
            else:
                assert source_label == "<generated: target_matching marker>"
                assert built_text == "    # BEGIN GENERATED TARGET MATCHING"

        act_line = _find_line("    def _vnf_cmd_act(cmd_name, cmd_args):")
        cli_res = subprocess.run(
            [sys.executable, os.path.join(_root, "build_vnflight.py"), "--locate-shim-line", str(act_line)],
            capture_output=True, text=True, cwd=_root, timeout=30,
        )
        assert cli_res.returncode == 0, cli_res.stderr
        assert cli_res.stdout.strip().startswith("src/shim/13_act_commands_and_dispatch.py:")

        with pytest.raises(ValueError, match="out of range"):
            bv.locate_shim_line(len(built_lines) + 1)
        with pytest.raises(ValueError, match=">= 1"):
            bv.locate_shim_line(0)

    def test_build_shim_writes_lf_bytes_and_is_idempotent(self, tmp_path):
        import build_vnflight as bv

        out = tmp_path / "vnflight.rpy"
        assert bv.build_shim(out) is True
        raw = out.read_bytes()
        assert b"\r\n" not in raw
        assert bv.build_shim(out) is False
        assert bv.check_artifacts(shim_output=out) == []
        # Rejects CRLF drift in --check and rewrites it back to clean LF bytes.
        out.write_bytes(raw.replace(b"\n", b"\r\n"))
        assert bv.check_artifacts(shim_output=out) != []
        assert bv.build_shim(out) is True
        assert out.read_bytes() == raw
        assert bv.check_artifacts(shim_output=out) == []


class TestModuleGroupLists:
    """Guard against newly split *_handlers.py or *_format.py modules missing from shared scan lists."""

    def test_module_family_lists_cover_all_split_modules(self):
        import build_vnflight as bv
        import clock_helpers
        from module_groups import (
            BRIDGE_FILENAMES,
            CLI_FILENAMES,
            FORMAT_FILENAMES,
            HANDLER_FILENAMES,
            LIB_FILENAMES,
            import_modules,
        )

        src_dir = os.path.join(_root, "src", "vnflight")
        all_py = {name for name in os.listdir(src_dir) if name.endswith(".py")}

        expected_handlers = {name for name in all_py if name == "handlers.py" or name.endswith("_handlers.py")}
        expected_formats = {name for name in all_py if name == "format.py" or name.endswith("_format.py") or name.startswith("format_")}
        assert set(HANDLER_FILENAMES) == expected_handlers, (
            f"HANDLER_FILENAMES out of sync: missing={expected_handlers - set(HANDLER_FILENAMES)}, "
            f"extra={set(HANDLER_FILENAMES) - expected_handlers}"
        )
        assert set(FORMAT_FILENAMES) == expected_formats, (
            f"FORMAT_FILENAMES out of sync: missing={expected_formats - set(FORMAT_FILENAMES)}, "
            f"extra={set(FORMAT_FILENAMES) - expected_formats}"
        )

        module_order = set(bv.MODULE_ORDER)
        for group in (HANDLER_FILENAMES, FORMAT_FILENAMES, LIB_FILENAMES, CLI_FILENAMES, BRIDGE_FILENAMES):
            assert len(group) == len(set(group))
            for fname in group:
                assert fname in all_py, f"Missing module file {fname}"
                assert fname in module_order, f"{fname} missing from build_vnflight.MODULE_ORDER"

        assert set(clock_helpers.HANDLER_CLOCK_MODULES) == set(import_modules(HANDLER_FILENAMES))
        assert set(clock_helpers.FORMAT_CLOCK_MODULES) == set(import_modules(FORMAT_FILENAMES))
        assert set(clock_helpers.LIB_CLOCK_MODULES) == set(import_modules(LIB_FILENAMES))
        assert set(clock_helpers.CLI_CLOCK_MODULES) == set(import_modules(CLI_FILENAMES))
        assert set(clock_helpers.BRIDGE_CLOCK_MODULES) == set(import_modules(BRIDGE_FILENAMES))
