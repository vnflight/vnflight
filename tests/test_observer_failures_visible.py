"""A shim observer that keeps failing is counted and reported, not only logged."""
from types import SimpleNamespace as NS

from test_shim_static import load_shim_functions

NATIVE_DICT = dict


class StoreDict(dict):
    """Store code rebinds dict to RevertableDict; native entries are not one."""


def test_repeated_observer_failures_are_counted():
    clock = [100.0]
    logged = []
    runtime = NS()
    ns = load_shim_functions("_vnf_engine_entry", namespace=dict(
        _vnf_runtime=runtime, _vnf_clock=lambda: clock[0], _vnf_log=logged.append,
        _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,), _VNF_NATIVE_DICT_TYPE=dict, _vnf_text=str,
        dict=StoreDict, _vnf_is_mapping=lambda value: isinstance(value, NATIVE_DICT)))
    ns.update(_vnf_runtime=runtime, _vnf_clock=lambda: clock[0], _vnf_log=logged.append)

    def _vnf_scrape_visible_screens():
        raise ValueError("custom displayable")
    for _ in range(50):
        assert ns["_vnf_engine_entry"](_vnf_scrape_visible_screens) is None
        clock[0] += 0.2  # poller ticks, 10 s in total
    (entry,) = runtime.observer_failures.values()
    assert entry["name"] == "_vnf_scrape_visible_screens" and entry["count"] == 50
    assert entry["last_error"] == "ValueError" and len(logged) <= 2


def _entry():
    logged, runtime = [], NS()
    ns = load_shim_functions("_vnf_engine_entry", namespace=dict(
        _vnf_runtime=runtime, _vnf_clock=lambda: 100.0, _vnf_log=logged.append,
        _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,), _VNF_NATIVE_DICT_TYPE=dict, _vnf_text=str,
        dict=StoreDict, _vnf_is_mapping=lambda value: isinstance(value, NATIVE_DICT)))
    ns.update(_vnf_runtime=runtime, _vnf_log=logged.append)
    return ns["_vnf_engine_entry"], runtime, logged


def test_short_lived_callbacks_are_recorded_under_their_own_names():
    entry, runtime, _logged = _entry()

    def make(name):
        def callback():
            raise ValueError(name)
        callback.__name__ = name
        return callback
    entry(make("record"))           # per-call closures; their ids are reused
    finished = make("finished")
    for _ in range(20):
        entry(finished)
    counts = {e["name"]: e["count"] for e in runtime.observer_failures.values()}
    assert counts == {"record": 1, "finished": 20}


def test_observers_past_the_cap_are_still_counted_and_logged():
    entry, runtime, logged = _entry()
    for i in range(70):
        def callback():
            raise ValueError("x")
        callback.__name__ = "observer_%d" % i
        entry(callback)
    names = [e["name"] for e in runtime.observer_failures.values()]
    assert len(names) == 65 and "(other observers)" in names
    assert any("observer_64" in line for line in logged)


def test_shim_never_type_checks_against_a_bare_store_container():
    # In store code dict/list/set are the Revertable types; native values
    # never match a bare isinstance against them.
    # The type argument is found by paren depth, so a nested call in the
    # first argument cannot hide it.
    import re
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding="utf-8")
    code = [line for line in source.splitlines() if not line.lstrip().startswith("#")]

    def type_argument(line, start):
        depth, comma = 0, None
        for index in range(start, len(line)):
            char = line[index]
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
                if depth == 0:
                    return line[comma + 1:index].strip() if comma else None
            elif char == "," and depth == 1:
                comma = index
        return None

    bare = [line.strip() for line in code
            for match in re.finditer(r"\bisinstance\(", line)
            if type_argument(line, match.end() - 1) in ("dict", "list", "set")]
    assert bare == []
    assert type_argument('isinstance(d.get("x"), dict)', 10) == "dict"
    assert type_argument("isinstance(v, (A, set))", 10) == "(A, set)"
