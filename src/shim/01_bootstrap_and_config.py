# -*- coding: utf-8 -*-

# Shim functions run with the game store as their globals, so a game
# variable named like a built-in (``default sum = 0``, ``$ next = "ch2"``,
# ``default round = 1``) would shadow it for every shim function.
# Ren'Py's own common code does not rely on these names, so such games run
# natively. Snapshot them here, before game init, and call the aliases.
# Reading the store (not __builtin__) keeps Ren'Py 7's Python 2 compat
# rebindings. ``type`` is included: 6.99-7.4 common code never calls it and
# 7.5+ only from Function.__eq__. Built-ins common code relies on (len,
# getattr, isinstance, ...) cannot be shadowed without breaking the game.
(_vnf_bi_all, _vnf_bi_any, _vnf_bi_next, _vnf_bi_round, _vnf_bi_sum, _vnf_bi_id,
 _vnf_bi_min, _vnf_bi_max, _vnf_bi_iter, _vnf_bi_sorted, _vnf_bi_reversed,
 _vnf_bi_vars, _vnf_bi_slice, _vnf_bi_zip, _vnf_bi_abs, _vnf_bi_ord, _vnf_bi_chr,
 _vnf_bi_hash, _vnf_bi_open, _vnf_bi_frozenset, _vnf_bi_type) = (
    all, any, next, round, sum, id, min, max, iter, sorted, reversed,
    vars, slice, zip, abs, ord, chr, hash, open, frozenset, type)

import os as _vnf_os_module
import threading as _vnf_threading_module
import json as _vnf_json_module
import time as _vnf_time_module

def _vnf_stringify(value):
    """Return a Py2/Py3-safe text value, or None on conversion failure."""
    if value is None:
        return None
    try:
        if isinstance(value, bytes) and not isinstance(value, _vnf_bi_type(u"")):
            return value.decode("utf-8", "replace")
    except Exception:
        pass
    if isinstance(value, basestring):
        return value
    try:
        return u"{}".format(value)
    except Exception:
        try:
            # On Python 2, ``str`` may succeed by returning non-ASCII
            # bytes. Route that result through the byte-decoding branch
            # above instead of leaking it into event or UI text.
            return _vnf_stringify(str(value))
        except Exception:
            return None

def _vnf_text(value, default=u""):
    """Return text suitable for event, UI, and diagnostic paths."""
    result = _vnf_stringify(value)
    if result is None:
        return default
    if isinstance(result, _vnf_bi_type(u"")):
        import re
        if re.search(u"[\ud800-\udfff]", result):
            # Lone UTF-16 halves (Ren'Py 7.4/7.5 surrogateescape, split
            # narrow text) become U+FFFD here, before control identities
            # are derived, so ids match the repaired wire copy.
            result = re.sub(u"[\ud800-\udbff][\udc00-\udfff]|[\ud800-\udfff]",
                lambda match: (u"�" if len(match.group()) == 1 else match.group()
                    if str is bytes else match.group().encode("utf-16-le", "surrogatepass").decode("utf-16-le")), result)
    return result

def _vnf_native_str(value):
    """Native ``str`` for OS and network identifiers (URLs, hosts, paths).

    Python 2 resolves a ``unicode`` host through the ``idna`` codec, which
    Ren'Py 6.99's stripped stdlib does not ship. JSON (launch file, bridge
    replies) yields ``unicode`` there, so encode it to ASCII bytes. Python 3
    keeps text as it is.
    """
    if value is None:
        return None
    import sys
    if sys.version_info[0] < 3 and isinstance(value, _vnf_bi_type(u"")):
        return value.encode("ascii")
    return value

import collections as _vnf_collections
_vnf_log_ring = _vnf_collections.deque(maxlen=200)

def _vnf_log(msg):
    try:
        _line = "[%s] %s" % (_vnf_time_module.strftime("%H:%M:%S"), _vnf_text(msg))
    except Exception:
        _line = "<unprintable>"
    _vnf_log_ring.append(_line)
    if getattr(globals().get("vnf_player"), "debug", False):
        try:
            print("[vnflight] " + _vnf_text(msg))
        except Exception:
            pass
        try:
            _path = _vnf_debug_log_file()
            if _path:
                _vnf_append_diagnostic_log(_path, _vnf_text(_line) + u"\n")
        except Exception:
            pass

def _vnf_make_elapsed_clock(time_module):
    """Elapsed seconds unaffected by wall-clock changes; suspend is OS-specific."""
    clock = getattr(time_module, "monotonic", None)
    if clock is not None:
        return clock
    import sys as clock_sys
    if clock_sys.platform == "win32":
        # CPython 2's Windows clock uses QueryPerformanceCounter. On Unix
        # this same API measures CPU time and must never time our waits.
        time_module.clock()
        return time_module.clock
    import ctypes as clock_ctypes
    if clock_sys.platform.startswith("linux"):
        class Timespec(clock_ctypes.Structure):
            _fields_ = [("tv_sec", clock_ctypes.c_long),
                        ("tv_nsec", clock_ctypes.c_long)]
        try:
            gettime = clock_ctypes.CDLL(None, use_errno=True).clock_gettime
        except AttributeError:
            # SDK6/7 can run on glibc older than 2.17.
            gettime = clock_ctypes.CDLL("librt.so.1", use_errno=True).clock_gettime
        gettime.argtypes = [clock_ctypes.c_int, clock_ctypes.POINTER(Timespec)]
        gettime.restype = clock_ctypes.c_int
        def clock():
            value = Timespec()
            if gettime(1, clock_ctypes.byref(value)) != 0:  # CLOCK_MONOTONIC
                raise OSError(clock_ctypes.get_errno(), "Monotonic clock unavailable")
            return value.tv_sec + value.tv_nsec / 1000000000.0
    elif clock_sys.platform == "darwin":
        library = clock_ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        class Timebase(clock_ctypes.Structure):
            _fields_ = [("numer", clock_ctypes.c_uint32),
                        ("denom", clock_ctypes.c_uint32)]
        timebase = library.mach_timebase_info
        timebase.argtypes = [clock_ctypes.POINTER(Timebase)]
        timebase.restype = clock_ctypes.c_int
        value = Timebase()
        if timebase(clock_ctypes.byref(value)) != 0 or not value.denom:
            raise OSError("Monotonic clock timebase unavailable")
        scale = float(value.numer) / value.denom / 1000000000.0
        absolute = library.mach_absolute_time
        absolute.argtypes = []
        absolute.restype = clock_ctypes.c_uint64
        def clock():
            return absolute() * scale
    else:
        raise OSError("No elapsed clock on this Python 2 platform")
    clock()  # Validate at init; never silently switch a live deadline's origin.
    return clock

def _vnf_safe_elapsed_clock(time_module):
    try:
        return _vnf_make_elapsed_clock(time_module)
    except Exception as exc:
        # An unsupported host must still be able to play without the shim.
        # This fallback is only for disabled initialization/diagnostics; no
        # active deadline is allowed to change its clock origin.
        globals()["_vnf_elapsed_clock_error"] = _vnf_bi_type(exc).__name__
        _vnf_log("Elapsed clock unavailable; shim disabled (%s)." % _vnf_bi_type(exc).__name__)
        return time_module.time

_vnf_elapsed_clock_error = None
_vnf_elapsed_time = _vnf_safe_elapsed_clock(_vnf_time_module)

def _vnf_clock():
    """Process-local elapsed seconds; not a wall clock or cross-process deadline."""
    return _vnf_elapsed_time()

_vnf_time_monotonic = _vnf_clock

# Ren'Py rebinds ``dict`` and ``list`` in store code to its revertable
# container classes, while json.loads and bridge internals still return
# the native Python types.  Capture the native bases once and use these
# predicates everywhere; checking against the rebound names rejects valid
# bridge JSON in-engine even though the same code passes ordinary tests.
_VNF_NATIVE_DICT_TYPE = _vnf_bi_type(_vnf_json_module.loads("{}"))
_VNF_NATIVE_LIST_TYPE = _vnf_bi_type(_vnf_json_module.loads("[]"))
_VNF_NATIVE_OBJECT_TYPE = _VNF_NATIVE_DICT_TYPE.__mro__[-1]
try:
    import builtins as _vnf_native_builtins
except ImportError:
    import __builtin__ as _vnf_native_builtins
_VNF_NATIVE_SET_TYPE = _vnf_native_builtins.set
def _vnf_is_plain_value(value):
    """Built-in values whose equality never runs game code.

    Exact types only: a game subclass may define its own __eq__. The
    large literal is Python 2's long (Python 3's int).
    """
    kind = _vnf_bi_type(value)
    if kind is _vnf_bi_type(()):
        return _vnf_bi_all(_vnf_is_plain_value(part) for part in value)
    return _vnf_bi_any(kind is cls for cls in (
        _vnf_bi_type(None), _vnf_bi_type(True), _vnf_bi_type(0), _vnf_bi_type(0x10000000000000000),
        _vnf_bi_type(0.0), _vnf_bi_type(u""), _vnf_bi_type(b"")))

def _vnf_same_return_value(value, returned):
    """Whether a choice's return value is the returned one, without game code.

    The same object always matches; built-in scalars (and tuples of them)
    compare by value. Any other value matches only itself: comparing it
    would run a game-defined __eq__ on a row nobody selected.
    """
    if value is returned:
        return True
    if not (_vnf_is_plain_value(value) and _vnf_is_plain_value(returned)):
        return False
    try:
        return bool(value == returned)
    except Exception:
        return False  # Python 2 text/bytes comparisons can raise.

if not hasattr(renpy.exports, "is_sensitive") and hasattr(renpy.ui, "is_sensitive"):
    renpy.exports.is_sensitive = renpy.ui.is_sensitive

# Live displayables and context bookkeeping must never become save roots.
# A module is outside Ren'Py's store tracking; this binding stays init-only.
import types as _vnf_types
import sys as _vnf_sys

def _vnf_bind_elapsed_wait(owner, name):
    """Keep native synchronization; change only an owned Python 2 wait's clock."""
    method = getattr(owner, name, None)
    function = getattr(method, "__func__", getattr(method, "im_func", None))
    scope = getattr(function, "__globals__", None)
    if scope is None or scope.get("_time") is not _vnf_time_module.time:
        return owner  # Modern native waits and third-party implementations.
    scope = _VNF_NATIVE_DICT_TYPE(scope)
    # Capture the provider itself: shutdown can outlive the old store on
    # reload. Never replace threading._time or a method on its classes.
    scope["_time"] = _vnf_elapsed_time
    replacement = _vnf_types.FunctionType(function.__code__, scope,
        function.__name__, function.__defaults__, function.__closure__)
    setattr(owner, name, _vnf_types.MethodType(replacement, owner))
    return owner

def _vnf_condition(*args, **kwargs):
    return _vnf_bind_elapsed_wait(_vnf_threading_module.Condition(*args, **kwargs), "wait")

def _vnf_event():
    event = _vnf_threading_module.Event()
    condition = getattr(event, "_Event__cond", None)
    if condition is not None:
        _vnf_bind_elapsed_wait(condition, "wait")
    return event

def _vnf_thread(*args, **kwargs):
    worker = _vnf_threading_module.Thread(*args, **kwargs)
    condition = getattr(worker, "_Thread__block", None)
    if condition is not None:
        _vnf_bind_elapsed_wait(condition, "wait")
    return _vnf_bind_elapsed_wait(worker, "join")

_vnf_runtime = _vnf_sys.modules.setdefault(
    "_vnflight_runtime", _vnf_types.ModuleType(_vnf_bi_type(_vnf_types.__name__)("_vnflight_runtime")))
# This module survives utter_restart, but callbacks close over the old
# store, which Ren'Py clears. Start before the first registration, not
# beside the later label registry (that would discard our early hooks).
_vnf_runtime.engine_callbacks = _VNF_NATIVE_DICT_TYPE()
_vnf_runtime.adapter_api_failures = _VNF_NATIVE_DICT_TYPE()
_vnf_runtime.adapter_hook_failures = _VNF_NATIVE_DICT_TYPE()
_vnf_runtime.adapter_settings = _VNF_NATIVE_DICT_TYPE()
# Re-declared by a successfully initialized adapter on every init cycle.
_vnf_runtime.adapter_ending_events = False
# Input interception is installed after game init. Remember the early SDK
# entry point separately so a later game wrapper cannot confer bare-widget
# authority on a field it creates before calling the engine input routine.
if not hasattr(_vnf_runtime, "bare_input_function"):
    _vnf_early_input = getattr(renpy.exports, "input", None)
    _vnf_runtime.bare_input_function = (_vnf_early_input
        if _vnf_bi_type(_vnf_early_input) is _vnf_types.FunctionType
        and getattr(_vnf_early_input, "__module__", None) in
            ("renpy.exports", "renpy.exports.inputexports") else None)
    _vnf_runtime.bare_input_code = getattr(_vnf_runtime.bare_input_function, "__code__", None)
    _vnf_early_wrapper = getattr(getattr(renpy.ui, "Wrapper", None), "__call__", None)
    _vnf_runtime.bare_input_wrapper_code = getattr(
        getattr(_vnf_early_wrapper, "im_func", _vnf_early_wrapper), "__code__", None)
if getattr(_vnf_runtime, "poll_shutdown", None) is not None:
    _vnf_runtime.poll_shutdown.set()
_vnf_runtime.poll_shutdown = _vnf_event()

def _vnf_reset_poll_transport():
    # Init/reload owns these native process objects, never the save store.
    for worker in getattr(_vnf_runtime, "poll_workers", {}).values():
        worker["wake"].set()
        with worker["lock"]:
            worker["retired"] = True
            connection = worker.get("socket")
            worker["socket"] = None
        if connection is not None:
            try:
                connection.shutdown(2)
            except Exception:
                pass
            try:
                connection.close()
            except Exception:
                pass
    _vnf_runtime.poll_lock = _vnf_threading_module.RLock()
    _vnf_runtime.poll_workers = _VNF_NATIVE_DICT_TYPE()
    _vnf_runtime.request_poll_owner = None
    _vnf_runtime.poll_enabled_token = _VNF_NATIVE_OBJECT_TYPE()

_vnf_reset_poll_transport()

def _vnf_is_mapping(value):
    return isinstance(value, _VNF_NATIVE_DICT_TYPE)

def _vnf_is_list(value):
    return isinstance(value, _VNF_NATIVE_LIST_TYPE)

def _vnf_is_sequence(value):
    return _vnf_is_list(value) or isinstance(value, tuple)

def _vnf_validate_json_strings(value):
    """Reject invalid scalars before SDK6/7's permissive UTF-8 codec/JSON C code.

    Narrow Python 2 represents astral characters as valid surrogate pairs.
    Its UTF-8 'strict' codec also accepts lone surrogates, so codec success
    alone is insufficient. Scan keys as well as values without chasing cycles.
    """
    import re
    import sys
    pending, visited = _VNF_NATIVE_LIST_TYPE((value,)), set()
    while pending:
        item = pending.pop()
        if isinstance(item, (basestring, bytes)):
            text = item if isinstance(item, _vnf_bi_type(u"")) else item.decode("utf-8", "strict")
            high = None
            for match in re.finditer(u"[\ud800-\udfff]", text):
                if sys.maxunicode != 0xffff:
                    raise ValueError("Unpaired Unicode surrogate")
                point, position = _vnf_bi_ord(match.group()), match.start()
                if point <= 0xdbff:
                    if high is not None:
                        raise ValueError("Unpaired Unicode surrogate")
                    high = position
                elif high is None or position != high + 1:
                    raise ValueError("Unpaired Unicode surrogate")
                else:
                    high = None
            if high is not None:
                raise ValueError("Unpaired Unicode surrogate")
        elif _vnf_is_mapping(item) or _vnf_is_sequence(item):
            if _vnf_bi_id(item) in visited:
                continue
            visited.add(_vnf_bi_id(item))
            if _vnf_is_mapping(item):
                pending.extend(item.keys())
                pending.extend(item.values())
            else:
                pending.extend(item)

def _vnf_validate_wire_json(text):
    """Check escaped Unicode before SDK6/7's unsafe JSON decoder sees it.

    dumps(ensure_ascii=True) validates byte strings and emits ASCII. Scan
    its escapes, not every Python container. A literal "\\ud800" is escaped
    as "\\\\ud800" and is ordinary text; consume escape pairs to tell them
    apart. Valid UTF-16 surrogate pairs remain valid on narrow Python 2.
    """
    import re
    high_end = None
    for match in re.finditer(r'\\(?:u([dD][89a-fA-F][0-9a-fA-F]{2})|.)', text):
        scalar = match.group(1)
        if scalar is None:
            continue
        if int(scalar, 16) <= 0xdbff:
            if high_end is not None:
                raise ValueError("Unpaired Unicode surrogate")
            high_end = match.end()
        elif high_end is None or match.start() != high_end:
            raise ValueError("Unpaired Unicode surrogate")
        else:
            high_end = None
    if high_end is not None:
        raise ValueError("Unpaired Unicode surrogate")

def _vnf_repair_wire_surrogates(text):
    """Replace lone UTF-16 escapes in ensure_ascii JSON with U+FFFD.

    Ren'Py 7.4/7.5's Python 2 decodes localized OS error bytes with
    surrogateescape, and narrow builds can split engine text. The bridge
    repairs these too; dropping the whole event would lose receipts and
    error screens. Escape pairs are consumed exactly as the validator does.
    """
    import re
    out, state = _VNF_NATIVE_LIST_TYPE(), _VNF_NATIVE_DICT_TYPE(last=0, high=None)
    def replace(match):
        out.append(text[state["last"]:match.start()] + "\\ufffd")
        state["last"] = match.end()
    for match in re.finditer(r'\\(?:u([dD][89a-fA-F][0-9a-fA-F]{2})|.)', text):
        scalar, high = match.group(1), state["high"]
        if (scalar is not None and int(scalar, 16) >= 0xdc00 and high is not None
                and match.start() == high.end()):
            state["high"] = None  # a valid pair
            continue
        if high is not None:
            replace(high)
            state["high"] = None
        if scalar is None:
            continue
        if int(scalar, 16) <= 0xdbff:
            state["high"] = match
        else:
            replace(match)
    if state["high"] is not None:
        replace(state["high"])
    if not out:
        return text
    out.append(text[state["last"]:])
    return "".join(out)

def _vnf_encode_wire(payload):
    """One JSON policy for producer snapshots and every HTTP request.

    Engine sets and custom values keep their textual wire representation.
    Non-finite numbers become text too: NaN/Infinity are not JSON numbers.
    Ordinary payloads use the native encoder without a copying walk.
    Non-finite values take the normalization path. Invalid keys, cycles
    and broken Unicode still fail before the legacy SDK's JSON decoder.
    """
    import math
    def text_default(value):
        if isinstance(value, bytes):
            _vnf_validate_json_strings(value)
        return _vnf_text(value)  # lone surrogates are repaired below
    def normalize(value, parents):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return text_default(value)
        if _vnf_is_mapping(value) or _vnf_is_sequence(value):
            identity = _vnf_bi_id(value)
            if identity in parents:
                raise ValueError("Circular wire payload")
            parents.add(identity)
            try:
                if _vnf_is_mapping(value):
                    normalized = _VNF_NATIVE_DICT_TYPE((text_default(key) if isinstance(key, float)
                        and (math.isnan(key) or math.isinf(key)) else key, normalize(item, parents))
                        for key, item in value.items())
                    if len(normalized) != len(value):
                        raise ValueError("Wire key normalization would merge entries")
                    return normalized
                return [normalize(item, parents) for item in value]
            finally:
                parents.remove(identity)
        return value
    try:
        text = _vnf_json_module.dumps(payload, ensure_ascii=True,
            default=text_default, allow_nan=False)
    except ValueError:
        text = _vnf_json_module.dumps(normalize(payload, set()), ensure_ascii=True,
            default=text_default, allow_nan=False)
    repaired = _vnf_repair_wire_surrogates(text)
    if repaired is not text:
        # Keys that differed only in a lone half would now collide; refuse
        # that merge exactly as normalization does, never drop an entry.
        def unique_pairs(items):
            seen = set()
            for key, _ in items:
                if key in seen:
                    raise ValueError("Wire key normalization would merge entries")
                seen.add(key)
            return _VNF_NATIVE_DICT_TYPE(items)
        _vnf_validate_wire_json(repaired)
        _vnf_json_module.loads(repaired, object_pairs_hook=unique_pairs)
        text = repaired
    else:
        _vnf_validate_wire_json(text)
    return text.encode("utf-8")

# ------------------------------------------------------------------
# Shift+R reload guard: store monkey-patch originals on the sys
# module (guaranteed to survive any reload — sys is never reimported).
# On first init, saves the real original.  On reload, returns the
# already-saved original instead of the currently-patched function.
# ------------------------------------------------------------------
import sys as _vnf_sys_mod
def _vnf_retire_previous_runtime(previous):
    if previous is not None:
        previous._closed = True
        for _vnf_condition_name in ("_outbox_condition", "_screenshot_outbox_condition"):
            _vnf_condition = getattr(previous, _vnf_condition_name, None)
            if _vnf_condition is not None:
                with _vnf_condition:
                    getattr(_vnf_condition, "notify_all", _vnf_condition.notifyAll)()
    for _vnf_callback_kind in ("label_callbacks", "interact_callbacks", "start_interact_callbacks",
                               "periodic_callbacks", "start_callbacks",
                               "all_character_callbacks", "all_nvl_callbacks", "after_load_callbacks",
                               "save_json_callbacks", "quit_callbacks", "overlay_functions"):
        _vnf_callbacks = getattr(renpy.config, _vnf_callback_kind, None)
        if _vnf_callbacks is not None:
            _vnf_callbacks[:] = [_vnf_cb for _vnf_cb in _vnf_callbacks
                             if not (getattr(_vnf_cb, "__name__", "").startswith("_vnf_")
                                     or getattr(_vnf_cb, "_vnf_enabled_guard", False))]
    _vnf_label_callback = getattr(renpy.config, "label_callback", None)
    if getattr(_vnf_label_callback, "_vnf_label_dispatcher", False):
        renpy.config.label_callback = _vnf_label_callback._vnf_previous_label_callback

_vnf_old_client = getattr(_vnf_sys_mod, "_vnf_live_client", None)
_vnf_retire_previous_runtime(_vnf_old_client)
if not hasattr(_vnf_sys_mod, "_vnf_patch_originals"):
    _vnf_sys_mod._vnf_patch_originals = _VNF_NATIVE_DICT_TYPE()

def _vnf_save_original(key, target_obj, attr_name):
    _reg = _vnf_sys_mod._vnf_patch_originals
    current = getattr(target_obj, attr_name)
    # Developer reload rebuilds store globals; do not retain a function
    # whose globals belong to the previous (now cleared) store.
    if (key not in _reg or ((target_obj is getattr(renpy, "store", None)
            or target_obj is getattr(renpy, "config", None))
            and not getattr(current, "_vnf_public_name", None))):
        _reg[key] = current
    original = _reg[key]
    seen = set()
    while getattr(original, "_vnf_public_name", None) and _vnf_bi_id(original) not in seen:
        seen.add(_vnf_bi_id(original))
        native = getattr(original, "_vnf_original", None)
        if native is None:
            break
        original = native
    _reg[key] = original
    return original

class _VNFPublicCallable(_VNF_NATIVE_OBJECT_TYPE):
    """A live wrapper whose save contains only an engine/public lookup.

    Ren'Py saves names assigned after init, including ``menu = nvl_menu``.
    Serializing the handler closure or this shim class would make that save
    fail, or require the shim forever. Resolve the public callable at load
    time instead, whether the shim is still installed or has been removed.
    """
    def __init__(self, callback, public_name, fallback=None, guard_agent=False):
        self._vnf_callback = callback
        self._vnf_original = fallback
        self._vnf_call = (_vnf_guard_hook(callback, fallback, guard_agent)
                          if fallback is not None else callback)
        self._vnf_public_name = public_name
        self.__name__ = getattr(callback, "__name__", public_name)

    def __call__(self, *args, **kwargs):
        return self._vnf_call(*args, **kwargs)

    def __getattr__(self, name):
        _callback = self.__dict__.get("_vnf_callback")
        if _callback is None:
            raise AttributeError(name)
        try:
            return getattr(_callback, name)
        except AttributeError:
            return getattr(self.__dict__.get("_vnf_original"), name)

    def __reduce__(self):
        if self._vnf_public_name == "menu" and self._vnf_original is not None:
            # Capture only a callable the game's own module can restore.
            # Closures, lambdas and a shadowed function named menu retain
            # the public-name route; inventing a value pickle breaks saves.
            # That route intentionally restores the loading session's menu,
            # rather than trying to serialize an unsaveable temporary callable.
            original = self._vnf_original
            module = __import__("sys").modules.get(getattr(original, "__module__", ""))
            name = getattr(original, "__name__", None)
            if module is not None and name and getattr(module, name, None) is original:
                return (renpy.python.py_eval,
                        ("(_vnf_make_menu_wrapper(saved_callable, public_name='menu') "
                         "if '_vnf_make_menu_wrapper' in globals() else saved_callable)",
                         None, {"saved_callable": original}))
        return (renpy.python.py_eval, (self._vnf_public_name,))
try:
    import uuid as _vnf_uuid_module
except ImportError:
    # Ren'Py 6.x ships a stripped Python without uuid.
    # Never consume the game's random stream: seeded/replayed games must
    # neither repeat shim identities nor change their own random outcomes.
    import binascii as _vnf_uuid_binascii
    class _vnf_uuid_module:
        @staticmethod
        def uuid4():
            class _FakeUUID:
                def __init__(self):
                    self._hex = _vnf_uuid_binascii.hexlify(_vnf_os_module.urandom(16))
                    if _vnf_sys.version_info[0] >= 3:
                        self._hex = self._hex.decode("ascii")
                    self.hex = self._hex
                def __str__(self):
                    return self._hex
            return _FakeUUID()
import atexit as _vnf_atexit_module
import base64 as _vnf_base64_module
import traceback as _vnf_tb_module

# Version detection
# Extract version number from string like "Ren'Py 7.5.2" or "Ren'Py 8.5.2"
_vnf_version_str = renpy.version()
# Split by space and take the last part (the actual version number)
_vnf_version_part = _vnf_version_str.split()[-1]
def _vnf_parse_renpy_version(value):
    """Parse Ren'Py versions with build suffixes (e.g. 8.5.0+custom)."""
    parts = []
    words = _vnf_text(value).split()
    for raw in (words[-1] if words else "").split('.'):
        digits = ""
        for ch in raw:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            parts.append(int(digits))
    return tuple(parts) if parts else (0,)
_vnf_renpy_version = _vnf_parse_renpy_version(_vnf_version_part)

def _vnf_labelize_action_identifier(value):
    """Convert safe action identifiers into readable button labels."""
    if value is None:
        return ""
    raw = _vnf_text(value).strip()
    if not raw:
        return ""
    lowered = raw.lower()
    known = {
        "start": "Start Game",
        "load": "Load Game",
        "save": "Save Game",
        "preferences": "Preferences",
        "prefs": "Preferences",
        "checklist": "Checklist",
        "bonus": "Bonus",
        "quit": "Quit",
    }
    if lowered in known:
        return known[lowered]
    raw = raw.replace("_", " ").replace("-", " ")
    return " ".join(w[:1].upper() + w[1:] for w in raw.split() if w)

def _vnf_action_label_hint(action):
    """Best-effort label for image-only buttons with descriptive actions."""
    if action is None:
        return ""
    actions = action if _vnf_is_sequence(action) else [action]
    for a in actions:
        cls_name = a.__class__.__name__
        func = getattr(a, "func", None)
        args = getattr(a, "args", None)
        if getattr(func, "__name__", "") == "_returns" and args:
            return _vnf_labelize_action_identifier(args[0])
        if cls_name == "Start":
            label = getattr(a, "label", None)
            return _vnf_labelize_action_identifier(label or "start")
        if cls_name == "ShowMenu":
            screen = getattr(a, "screen", None)
            return _vnf_labelize_action_identifier(screen)
        if cls_name == "Jump":
            label = getattr(a, "label", None)
            if label:
                for suffix in ("_nofade_page", "_weekend_page", "_page"):
                    if _vnf_text(label).endswith(suffix):
                        label = _vnf_text(label)[:-len(suffix)]
                        break
                return _vnf_labelize_action_identifier(label)
        if cls_name in ("Quit", "Save", "Load", "QuickSave", "QuickLoad"):
            return _vnf_labelize_action_identifier(cls_name)
    return ""
_vnf_is_legacy = _vnf_sys_mod.version_info[0] == 2   # transport follows Python, even on custom builds
_vnf_is_renpy6 = _vnf_renpy_version < (7, 0)   # 6.x only (DDLC era: no overlay_screens, interact_callbacks polling)

# Ren'Py 6.x compat: filter_text_tags doesn't exist before ~7.0.
# Use the engine tokenizer so escaped literal braces remain text.
if not hasattr(renpy.text.extras, "filter_text_tags"):
    def _vnf_filter_text_tags(s, allow=None, deny=None):
        """Backport the native allow/deny contract using the legacy tokenizer."""
        if (allow is None) == (deny is None):
            raise Exception("Only one of the allow and deny keyword arguments should be given to filter_text_tags.")
        try:
            _value = (_vnf_text(s) if isinstance(s, basestring)
                      else u"{}".format(s))
        except Exception:
            _value = _vnf_text(s)
        _support = renpy.text.textsupport
        _result = []
        for _kind, _text in _support.tokenize(_value):
            if _kind == _support.PARAGRAPH:
                _result.append(u"\n")
            elif _kind == _support.TAG:
                _name = _text.partition("=")[0]
                if _name.startswith("/"):
                    _name = _name[1:]
                if ((_name in allow) if allow is not None else (_name not in deny)):
                    _result.append(u"{" + _text + u"}")
            else:
                _result.append(_text.replace(u"{", u"{{"))
        return u"".join(_result)
    renpy.text.extras.filter_text_tags = _vnf_filter_text_tags

# Ren'Py 6.x compat: get_displayable doesn't exist before ~7.0.
if not hasattr(renpy.display.screen, "get_displayable"):
    renpy.display.screen.get_displayable = lambda *a, **kw: None

# urllib compatibility shim
if _vnf_is_legacy:
    import urllib2 as _vnf_urllib_request
    import urllib as _vnf_urllib_parse
    from urlparse import urlsplit as _vnf_urlsplit
else:
    import urllib.request as _vnf_urllib_request
    import urllib.parse as _vnf_urllib_parse
    from urllib.parse import urlsplit as _vnf_urlsplit
_VNF_HAS_URLLIB = True

def _vnf_is_loopback_host(host):
    """Literal loopback only; no DNS, platform inet_pton, or game HTTP policy."""
    if host == "localhost":
        return True
    if ":" not in host:
        parts = host.split(".")
        return (len(parts) == 4 and parts[0] == "127" and _vnf_bi_all(
            part and _vnf_bi_all(c in "0123456789" for c in part)
            and len(part) <= 3 and (len(part) == 1 or part[0] != "0")
            and int(part) <= 255 for part in parts))
    # Python 2's Windows socket module may lack inet_pton. Expand just the
    # IPv6 textual grammar here; scoped addresses are not accepted.
    if "." in host:
        prefix, tail = host.rsplit(":", 1)
        if not _vnf_is_loopback_host(tail) or tail == "localhost":
            return False
        octets = [int(part) for part in tail.split(".")]
        host = prefix + ":%x:%x" % ((octets[0] << 8) + octets[1],
                                    (octets[2] << 8) + octets[3])
    if host.count("::") > 1:
        return False
    if "::" in host:
        left, right = host.split("::")
        left = left.split(":") if left else []
        right = right.split(":") if right else []
        missing = 8 - len(left) - len(right)
        if missing < 1:
            return False
        parts = left + ["0"] * missing + right
    else:
        parts = host.split(":")
    if len(parts) != 8 or not _vnf_bi_all(
            1 <= len(part) <= 4 and _vnf_bi_all(c in "0123456789abcdef" for c in part)
            for part in parts):
        return False
    words = [int(part, 16) for part in parts]
    return ((_vnf_bi_all(word == 0 for word in words[:-1]) and words[-1] == 1)
            or (_vnf_bi_all(word == 0 for word in words[:5]) and words[5] == 65535
                and words[6] >> 8 == 127))

class _VNFBridgeHTTP(_VNF_NATIVE_OBJECT_TYPE):
    """Bridge-only urllib facade; leave the game's own HTTP policy alone."""
    def __init__(self, module):
        self.module = module
        class NoRedirect(module.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        self.direct = module.build_opener(module.ProxyHandler({}), NoRedirect())

    def __getattr__(self, name):
        return getattr(self.module, name)

    def Request(self, url, *args, **kwargs):
        # Slot ids and launch-file URLs arrive as Python 2 unicode; a
        # unicode URL makes httplib resolve the host through idna.
        return self.module.Request(_vnf_native_str(url), *args, **kwargs)

    def urlopen(self, request, timeout=3.0):
        if not hasattr(request, "get_full_url"):
            request = _vnf_native_str(request)
        url = request.get_full_url() if hasattr(request, "get_full_url") else request
        parsed = _vnf_urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() in ("http", "https") and _vnf_is_loopback_host(host):
            return self.direct.open(request, timeout=timeout)
        raise ValueError("The shim bridge must be a loopback HTTP endpoint")

_vnf_urllib_request = _VNFBridgeHTTP(_vnf_urllib_request)

# Ren'Py function shims
if not hasattr(renpy, "exports"):
    renpy.exports = renpy

try:
    _vnf_EndInteraction = renpy.display.core.EndInteraction
except AttributeError:  # legacy
    _vnf_EndInteraction = getattr(renpy, "EndInteraction", Exception)

# SDK convenience tuples omit display-core EndInteraction. Complete the
# contract on every version, not just engines missing the tuple entirely.
_VNF_CONTROL_EXCEPTIONS = getattr(renpy.game, "CONTROL_EXCEPTIONS", None)
if not _VNF_CONTROL_EXCEPTIONS:
    _vnf_ctrl = _VNF_NATIVE_LIST_TYPE()
    for _vnf_exc_name in (
        "JumpException", "JumpOutException", "CallException",
        "FullRestartException", "UtterRestartException",
        "QuitException", "RestartTopContext",
    ):
        _vnf_exc_cls = getattr(renpy.game, _vnf_exc_name, None)
        if _vnf_exc_cls is not None:
            _vnf_ctrl.append(_vnf_exc_cls)
    # Also include EndInteraction so it is never swallowed.
    if _vnf_EndInteraction is not Exception:
        _vnf_ctrl.append(_vnf_EndInteraction)
    _VNF_CONTROL_EXCEPTIONS = tuple(_vnf_ctrl) if _vnf_ctrl else (Exception,)
if _vnf_EndInteraction is not Exception and _vnf_EndInteraction not in _VNF_CONTROL_EXCEPTIONS:
    _VNF_CONTROL_EXCEPTIONS = tuple(_VNF_CONTROL_EXCEPTIONS) + (_vnf_EndInteraction,)
# Legacy adapter contract: native control flow must never be swallowed.
_CONTROL_EXCEPTIONS = _VNF_CONTROL_EXCEPTIONS

# A successful renpy.load() never returns.  Ren'Py 8.x raises
# rollback.UnfreezeException, a BaseException that is NOT in
# CONTROL_EXCEPTIONS; 6/7 raise RestartContext in a rollback-capable
# story context, or RestartTopContext from a non-rollback menu context.
# The load handler
# must treat both as "loaded" (reset, confirm, re-raise).  Catching only
# _VNF_CONTROL_EXCEPTIONS left every Ren'Py 8 load unconfirmed ("submitted
# but not confirmed") and skipped the after-load reset (Sep 8 2026).
_VNF_LOAD_SUCCESS_EXCEPTIONS = tuple(
    _c for _c in (
        getattr(getattr(renpy, "rollback", None), "UnfreezeException", None),
        getattr(renpy.game, "UnfreezeException", None),
        getattr(renpy.game, "RestartTopContext", None),
        getattr(renpy.game, "RestartContext", None),
    ) if _c is not None
)

def _vnf_is_load_success_exception(exc):
    """True for the exception a successful renpy.load() raises."""
    if isinstance(exc, _VNF_LOAD_SUCCESS_EXCEPTIONS):
        return True
    # By name as well: the class lives in renpy.rollback on 8.x and the
    # module attribute may not be reachable through `renpy` at init.
    return _vnf_bi_type(exc).__name__ in ("UnfreezeException", "RestartTopContext", "RestartContext")

def _vnf_native_control_transfer(exc):
    """Native exits shared by choice and button executors across SDKs."""
    if isinstance(exc, (_vnf_EndInteraction,) + _VNF_CONTROL_EXCEPTIONS
                  + _VNF_LOAD_SUCCESS_EXCEPTIONS):
        return True
    # Modern SDKs move these classes between modules and omit them from
    # CONTROL_EXCEPTIONS. Ordinary game Exceptions are never named exits.
    return (not isinstance(exc, Exception) and _vnf_bi_type(exc).__name__ in (
        "RollbackException", "RestartContext", "RestartTopContext", "UnfreezeException"))

# Ren'Py lists these among CONTROL_EXCEPTIONS, but they are failures, not
# a transfer the action made.
_VNF_INTERRUPTED_EXITS = ("KeyboardInterrupt", "ParseErrorException")

def _vnf_native_exit(exc):
    """How a native call ended: the one rule every executor reports by.

    "interrupted": KeyboardInterrupt or ParseErrorException (failures);
    "transfer": EndInteraction or a jump, call, restart, quit, rollback or
    load (the action ran); "error": an ordinary game exception;
    "unknown": any other BaseException. Whether an exit must propagate is
    a separate question (_vnf_native_control_transfer).
    """
    if _vnf_bi_type(exc).__name__ in _VNF_INTERRUPTED_EXITS:
        return "interrupted"
    if _vnf_native_control_transfer(exc):
        return "transfer"
    return "error" if isinstance(exc, Exception) else "unknown"

def _vnf_native_exit_ran(exc):
    """Whether a native call that exited with exc ran (ended or transferred)."""
    return _vnf_native_exit(exc) == "transfer"

def _vnf_native_exit_reason(exc, fallback):
    """The agent-facing reason a native exit did not run the action."""
    if _vnf_native_exit(exc) == "interrupted":
        return u"The action was interrupted ({}).".format(_vnf_text(_vnf_bi_type(exc).__name__))
    return fallback

def _vnf_setting_schema():
    # Explicit domains, independent of current values (including mod edits).
    return {
        "auto_advance": ("bool", None, None, True),
        "auto_advance_on_start": ("bool", None, None, True),
        "auto_skip_single_choice": ("bool", None, None, True),
        "fast_forward": ("bool", None, None, True),
        "turbo": ("bool", None, None, True),
        "allow_user_override": ("bool", None, None, True),
        "lock_input_during_observation": ("bool", None, None, True),
        "move_host_pointer": ("bool", None, None, True),
        "suppress_default_focus": ("bool", None, None, True),
        "observation_delay_clicks": ("bool", None, None, True),
        "pre_resolve_enabled": ("bool", None, None, True),
        "filter_hidden_choices": ("bool", None, None, True),
        "infer_control_labels": ("bool", None, None, True),
        "screenshot_enabled": ("bool", None, None, True),
        "see_visuals": ("bool", None, None, True),
        "visual_scenes": ("bool", None, None, True),
        "visual_screens": ("bool", None, None, True),
        "visual_motion": ("bool", None, None, True),
        "debug": ("bool", None, None, True),
        "scrape_screens": ("bool", None, None, True),
        "adaptive_scrape": ("bool", None, None, True),
        "dialogue_dedup": ("bool", None, None, True),
        "nvl_auto_scroll": ("bool", None, None, True),
        "scrape_visible_screens": ("bool", None, None, True),
        "enabled": ("bool", None, None, False),
        "strict_action_bindings": ("bool", None, None, False),
        "external_links": ("enum", ("return", "open"), None, False),
        "timed_choices": ("enum", ("auto", "hold", "real_time"), None, True),
        "timer_start": ("enum", ("shown", "observed"), None, True),
        "selection_outline": ("enum", ("fallback", "always", "off"), None, True),
        "auto_advance_delay": ("float", 0.0, 3600.0, True),
        "pause_timeout": ("float", 0.0, 3600.0, True),
        "post_reveal_hold": ("float", 0.0, 3600.0, True),
        "post_action_delay": ("float", 0.0, 3600.0, True),
        "choice_highlight_delay": ("float", 0.0, 3600.0, True),
        "choice_delay_speed_no_scroll": ("float", 0.0, 3600.0, True),
        "choice_delay_offset_no_scroll": ("float", 0.0, 3600.0, True),
        "choice_delay_speed_scroll": ("float", 0.0, 3600.0, True),
        "choice_delay_offset_scroll": ("float", 0.0, 3600.0, True),
        "post_typing_delay": ("float", 0.0, 3600.0, True),
        "click_delay_speed": ("float", 0.0, 3600.0, True),
        "click_delay_offset": ("float", 0.0, 3600.0, True),
        "pre_resolve_step_delay": ("float", 0.0, 3600.0, True),
        "screenshot_min_interval": ("float", 0.0, 3600.0, True),
        "scrape_screens_delay": ("float", 0.0, 3600.0, True),
        "nvl_auto_scroll_delay": ("float", 0.0, 3600.0, True),
        "reading_cps": ("float", 0, 10000, True),
        "typing_speed": ("float", 0, 10000, True),
        "text_cps": ("int", 0, 10000, True),
        "nvl_auto_scroll_speed": ("float", 0, 10000, True),
        "poll_interval": ("float", 0.01, 60, True),
        "command_poll_interval": ("float", 0.01, 60, True),
        "action_timeout": ("float", 1, 86400, True),
        "pacing": ("enum", ('text', 'audio', 'off'), None, True),
        "dialogue_advance_mode": ("enum", ('auto', 'afm', 'audio', 'voice', 'text', 'external', 'instant', 'turbo'), None, True),
        "stat_mode": ("enum", ('normal', 'debug'), None, True),
        "screenshot_on": ("enum", ('both', 'scene_change', 'interaction', 'none'), None, True),
        "screenshot_size": ("size", 1, 8192, True),
        "screenshot_outbox_mb": ("int", 1, 65536, True),
        "scrape_visible_list": ("names", None, None, True),
        "scrape_extra_screens": ("names", None, None, True),
    }

def _vnf_adapter_registration(register):
    """Reject a bad declaration without preventing the player's game init."""
    import functools as _adapter_functools
    @_adapter_functools.wraps(register)
    def guarded(*args, **kwargs):
        try:
            result = register(*args, **kwargs)
            return True if result is None else result
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            _vnf_note_adapter_failure("registration", register, _vnf_bi_type(exc).__name__)
            return False
    return guarded

def _vnf_validate_adapter_callback(callback, priority=50):
    import math as _adapter_math
    if not callable(callback):
        raise ValueError("Adapter callback must be callable")
    if (isinstance(priority, bool) or not isinstance(priority, (int, float))
            or _adapter_math.isnan(priority) or _adapter_math.isinf(priority)):
        raise ValueError("Adapter priority must be a finite number")

def _vnf_validate_adapter_name(name):
    if not isinstance(name, basestring) or not name.strip():
        raise ValueError("Adapter registration requires a nonempty name")

@_vnf_adapter_registration
def _vnf_register_setting(name, kind, minimum=None, maximum=None, choices=None, namespace="mod"):
    """Opt a mod-owned player field into remote configuration at init."""
    if (not isinstance(namespace, basestring) or not namespace.replace("_", "").isalnum()
            or namespace in ("vnf", "vnflight", "bridge", "slot", "save", "debug")
            or not isinstance(name, basestring) or not name.startswith(namespace + "_")
            or name in _vnf_setting_schema()):
        raise ValueError("Adapter settings need their namespace prefix and cannot replace core settings")
    if kind not in ("bool", "int", "float", "enum"):
        raise ValueError("Unsupported setting type")
    if kind in ("int", "float"):
        import math as _math
        if (isinstance(minimum, (basestring, bool)) or isinstance(maximum, (basestring, bool))
                or minimum is None or maximum is None or (_math.isnan(float(minimum)) or _math.isinf(float(minimum)))
                or (_math.isnan(float(maximum)) or _math.isinf(float(maximum))) or minimum > maximum):
            raise ValueError("Numeric settings require finite ordered bounds")
    if kind == "enum" and (not choices or isinstance(choices, basestring)
            or not _vnf_bi_all(isinstance(x, basestring) for x in choices)):
        raise ValueError("Enum settings require string choices")
    rows = getattr(_vnf_runtime, "adapter_settings", None)
    if rows is None:
        rows = _VNF_NATIVE_DICT_TYPE()
        _vnf_runtime.adapter_settings = rows
    row = (kind, tuple(choices) if kind == "enum" else minimum, maximum, True)
    if name in rows and rows[name] != row:
        raise ValueError("Setting already registered with another domain")
    rows[name] = row
    if hasattr(vnf_player, name) and name not in _vnf_config_defaults:
        _vnf_config_defaults[name] = getattr(vnf_player, name)

def _vnf_validate_setting(key, value, remote=True):
    rows = _vnf_setting_schema()
    rows.update(getattr(_vnf_runtime, "adapter_settings", {}))
    if key not in rows:
        raise KeyError(key)
    kind, lower, upper, allowed = rows[key]
    if remote and not allowed:
        raise ValueError(u"{} is local-only".format(key))
    if kind == "bool":
        if isinstance(value, bool):
            return value
        word = _vnf_text(value).strip().lower()
        if word in ("true", "1", "yes", "false", "0", "no"):
            return word in ("true", "1", "yes")
        raise ValueError("Expected a boolean")
    if kind in ("int", "float"):
        import math as _math
        number = float(value)
        if (_math.isnan(number) or _math.isinf(number)
                or not lower <= number <= upper or isinstance(value, bool)):
            raise ValueError(u"{} must be finite and between {} and {}".format(key, lower, upper))
        if kind == "int" and number != int(number):
            raise ValueError("Expected a whole number")
        return int(number) if kind == "int" else number
    if kind == "enum":
        if key in _vnf_setting_schema() and isinstance(value, basestring):
            value = value.lower()
        if not isinstance(value, basestring) or value not in lower:
            raise ValueError(u"{} must be one of {}".format(key, lower))
        return value
    if kind == "size":
        if value is None:
            return None
        if (not _vnf_is_sequence(value) or len(value) != 2
                or _vnf_bi_any(isinstance(n, bool) or not isinstance(n, int)
                       or not lower <= n <= upper for n in value)):
            raise ValueError("Expected two positive pixel dimensions, at most 8192")
        return tuple(value)
    if kind == "names":
        if value is None:
            return None
        if not _vnf_is_sequence(value) or not _vnf_bi_all(isinstance(n, basestring) for n in value):
            raise ValueError("Expected a list of screen names")
        return list(value)
    raise ValueError("Unknown setting domain")

def _vnf_poll_interval(key):
    # Local config/mods can bypass remote validation. Never let a bad local
    # interval kill or indefinitely sleep a worker (notably Python 2).
    try:
        return _vnf_validate_setting(key, getattr(vnf_player, key))
    except (ValueError, TypeError, OverflowError):
        return 0.25

def _vnf_snapshot_config_defaults():
    """Freeze declared adapter/core settings after adapter initialization."""
    defaults = _VNF_NATIVE_DICT_TYPE()
    for name, value in vnf_player.__dict__.items():
        try:
            checked = _vnf_validate_setting(name, value)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        defaults[name] = _vnf_json_module.loads(_vnf_encode_wire(checked))
    return defaults

def _vnf_guard_hook(callback, fallback=None, guard_agent=False):
    """Check enablement when an installed hook runs, not when it is built."""
    if fallback is None and getattr(callback, "_vnf_enabled_guard", False):
        return callback
    def _vnf_guarded(*args, **kwargs):
        if (not getattr(globals().get("vnf_player"), "enabled", False)
                and not (guard_agent and getattr(globals().get("_vnf_runtime"), "agent_action_depth", 0))):
            if fallback is not None:
                return fallback(*args, **kwargs)
            return None
        return callback(*args, **kwargs)
    try:
        # The callback's native name; a nameless callable (a partial) keeps
        # ours. Never a literal: Python 2 refuses a unicode __name__.
        _vnf_guarded.__name__ = callback.__name__
    except Exception:
        pass
    _vnf_guarded._vnf_enabled_guard = True
    _vnf_guarded._vnf_source_callback = callback
    return _vnf_guarded

def _vnf_engine_entry(*call_args, **kwargs):
    """Observer boundary: preserve native control flow, contain shim faults."""
    # Engine APIs (notably display_say) pass their own callback= keyword.
    # Python 2 has no positional-only parameters: take the observer from
    # *args so every native keyword reaches it unchanged.
    # A persistent SDK hook can run while a failed reload has cleared
    # the store, including the exception types used by this observer.
    # In-flight scope cleanup must still run after the store clears.
    callback, args = call_args[0], call_args[1:]
    control = globals().get("_VNF_CONTROL_EXCEPTIONS", ())
    try:
        return callback(*args, **kwargs)
    except control:
        raise
    except Exception as error:
        if getattr(error, "_vnf_load_state_changed", False):
            raise  # Native unfreeze already replaced state; Ren'Py must handle it.
        try:
            now = _vnf_clock()
            failures = getattr(_vnf_runtime, "observer_failures", None)
            if failures is None:
                failures = _VNF_NATIVE_DICT_TYPE()
                _vnf_runtime.observer_failures = failures
            name = getattr(callback, "__name__", "?")
            # One bounded record per observer name (closures and bound
            # methods are short-lived, so their ids are reused); inspect
            # reports it, so a scrape failing on every tick is visible.
            # Logging stays rate-limited per live callback.
            key = _vnf_text(name)[:128]
            if key not in failures and len(failures) >= 64:
                key = u"(other observers)"
            entry = failures.get(key)
            # Not isinstance(entry, dict): store code rebinds dict to
            # RevertableDict, so a native entry never matched and every
            # failure restarted its record.
            if not _vnf_is_mapping(entry):
                entry = _VNF_NATIVE_DICT_TYPE(name=key, count=0, logged=_VNF_NATIVE_DICT_TYPE())
                failures[key] = entry
            entry["count"] += 1
            entry["last_error"] = _vnf_text(_vnf_bi_type(error).__name__)[:128]
            entry["last_at"] = now
            logged = entry["logged"]
            identity = _vnf_bi_id(callback)
            if now - logged.get(identity, -1e30) >= 10.0:
                if identity not in logged and len(logged) >= 16:
                    logged.clear()
                logged[identity] = now
                log = globals().get("_vnf_log")
                if callable(log):
                    log(u"Engine observer {} failed: {}".format(name, entry["last_error"]))
        except Exception:
            pass  # A broken diagnostic must not replace the game's outcome.
        return None

def _vnf_note_adapter_failure(kind, callback, reason):
    """Keep one bounded diagnostic per hook failure, without argument text."""
    try:
        failures = getattr(_vnf_runtime, "adapter_hook_failures", None)
        if failures is None:
            failures = _VNF_NATIVE_DICT_TYPE()
            _vnf_runtime.adapter_hook_failures = failures
        name = _vnf_text(getattr(callback, "__name__", _vnf_bi_type(callback).__name__))[:200]
        key = (kind, name, reason)
        if key in failures or len(failures) >= 64:
            return
        failures[key] = dict(hook=kind, callback=name, reason=reason)
        _vnf_log(u"Adapter {} '{}' failed: {}".format(kind, name, reason))
        dump = globals().get("_vnf_dump_log_ring")
        if callable(dump):
            dump("adapter_hook_failure")
    except BaseException:
        pass  # Diagnostic failure must not affect the game's control flow.

def _vnf_call_adapter_observer(kind, callback, *args):
    """Contain adapter errors, while leaving native control exits untouched."""
    try:
        return callback(*args)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        _vnf_note_adapter_failure(kind, callback, _vnf_bi_type(exc).__name__)
        return None

def _vnf_observer_hook(callback, always=False):
    """Install a shim-only callback; never contain the game's own call."""
    if getattr(callback, "_vnf_observer_boundary", False):
        return callback
    def observed(*args, **kwargs):
        return _vnf_engine_entry(callback, *args, **kwargs)
    try:
        # The callback's native name; a nameless callable (a partial) keeps
        # ours. Never a literal: Python 2 refuses a unicode __name__.
        observed.__name__ = callback.__name__
    except Exception:
        pass
    observed._vnf_source_callback = callback
    guarded = observed if always else _vnf_guard_hook(observed)
    guarded._vnf_source_callback = callback
    guarded._vnf_observer_boundary = True
    return guarded

def _vnf_install_hook(callback, kind="observer", always=False):
    """Observers contain shim errors; executors preserve game exceptions."""
    if kind == "observer":
        return _vnf_observer_hook(callback, always=always)
    if kind != "executor":
        raise ValueError("Unknown engine hook kind")
    return callback if always else _vnf_guard_hook(callback)

def _vnf_wrap_engine_call(original, before=None, after=None, cleanup=None, scoped=False):
    """Guard observations around a native call, preserving its exceptions."""
    entry = _vnf_engine_entry
    def wrapped(*args, **kwargs):
        if globals().get("_vnf_runtime") is None:
            return original(*args, **kwargs)
        # Scope observers fill this before doing work that can fail. Cleanup
        # must see partial progress even when the observer never returns.
        state = _VNF_NATIVE_DICT_TYPE() if scoped else None
        try:
            if before is not None:
                if scoped:
                    entry(before, state, *args, **kwargs)
                else:
                    state = entry(before, *args, **kwargs)
            result = original(*args, **kwargs)
            if after is not None:
                entry(after, state, result)
            return result
        finally:
            if cleanup is not None:
                entry(cleanup, state)
    return wrapped

# Periodic callback helper
def _vnf_safe_periodic(callback):
    """Gate a periodic observer at call time and isolate its exceptions.

    No supported Ren'Py version runs periodic_callbacks with
    per-callback error handling: on 6.x one unhandled exception
    kills all subsequent callbacks in the same tick, and on
    7.x/8.x it propagates out of interact_core to the error
    screen.  Control-flow exceptions still pass through.
    """
    return _vnf_observer_hook(callback)

def _vnf_register_engine_callback(kind, callback, first=False):
    """Retain only our registrations, separately from a game's list."""
    registry = getattr(_vnf_runtime, "engine_callbacks", None)
    if registry is None:
        registry = _VNF_NATIVE_DICT_TYPE()
        _vnf_runtime.engine_callbacks = registry
    owned = registry.setdefault(kind, _VNF_NATIVE_LIST_TYPE())
    if not _vnf_bi_any(entry[0] is callback for entry in owned):
        owned.append((callback, first))
    callbacks = getattr(renpy.config, kind)
    if not _vnf_bi_any(existing is callback for existing in callbacks):
        if first:
            callbacks.insert(0, callback)
        else:
            callbacks.append(callback)

def _vnf_reassert_engine_callbacks():
    """Repair replacements at an interaction boundary, without wrapping again."""
    registry = getattr(_vnf_runtime, "engine_callbacks", {})
    for kind, owned in tuple(registry.items()):
        for callback, first in tuple(owned):
            _vnf_register_engine_callback(kind, callback, first=first)
    _vnf_reassert_label_callbacks()

def _vnf_finish_retirement():
    # This main-thread cleanup must run after the worker disables polling.
    # Never touch preferences for a client replaced by a reload.
    client = globals().get("_vnf_client")
    if client is None or not getattr(client, "_retirement_cleanup_pending", False):
        return
    try:
        _vnf_release_choice_scroll()
        scroll = globals().get("_vnf_scroll")
        if scroll is not None:
            scroll.reset()
        _vnf_set_config_key("enabled", False, remote=False)
        _vnf_unblock_mouse()
        client._retirement_cleanup_pending = False
    except Exception:
        _vnf_tb_module.print_exc()

_vnf_finish_retirement = _vnf_observer_hook(_vnf_finish_retirement, always=True)
_vnf_register_engine_callback("periodic_callbacks", _vnf_finish_retirement)

def _register_periodic(callback, interval, kind="observer"):
    callback = _vnf_install_hook(callback, kind=kind)
    if hasattr(renpy, "add_periodic_callback"):
        renpy.add_periodic_callback(callback, interval)
        return
    # periodic_callbacks tick at the display framerate clamp
    # (~20/s); no supported version honors an interval natively,
    # so throttle here.  interval <= 0 means every tick.
    if interval and interval > 0:
        _inner = callback
        _last_run = _VNF_NATIVE_LIST_TYPE((None,))
        def _throttled():
            _now = _vnf_clock()
            if (_last_run[0] is not None
                    and 0 <= _now - _last_run[0] < interval):
                return
            _last_run[0] = _now
            _inner()
        try:
            # The callback's native name; a nameless callable (a partial) keeps
            # ours. Never a literal: Python 2 refuses a unicode __name__.
            _throttled.__name__ = callback.__name__
        except Exception:
            pass
        callback = _vnf_install_hook(_throttled, kind=kind)
    _vnf_register_engine_callback("periodic_callbacks", callback)

@_vnf_adapter_registration
def _vnf_register_periodic(callback, interval):
    """Register an adapter observer, with the same boundary as other hooks."""
    _vnf_validate_adapter_callback(callback, interval)
    if interval < 0:
        raise ValueError("Periodic intervals must be non-negative")
    def observe():
        return _vnf_call_adapter_observer("periodic", callback)
    try:
        # The callback's native name; a nameless callable (a partial) keeps
        # ours. Never a literal: Python 2 refuses a unicode __name__.
        observe.__name__ = callback.__name__
    except Exception:
        pass
    _register_periodic(observe, interval)

# Observation exclusions are initialized before adapter registration. They
# never remove screens from native input reachability checks.
_VNF_VISIBLE_SCRAPE_SKIP = _VNF_NATIVE_SET_TYPE((
    "say", "choice", "ctc", "notify", "skip_indicator", "_",
    "quick_menu", "text_input",
))

@_vnf_adapter_registration
def _vnf_include_screen(screen_tag):
    """Include a normally omitted screen in dynamic observation."""
    _vnf_validate_adapter_name(screen_tag)
    _VNF_VISIBLE_SCRAPE_SKIP.discard(screen_tag)

def _vnf_menu_active():
    """Observe a running menu without exposing its mutable frame."""
    return bool(globals().get("_vnf_current_menu_context", (None,))[0])

def _vnf_pause_autoskip(reason):
    """Hold automatic selection for the current scrape only."""
    if not isinstance(reason, basestring) or not reason.strip() or len(reason) > 128:
        return False
    if reason not in _vnf_autoskip.pause_reasons:
        _vnf_autoskip.pause_reasons.append(reason)
    return True

def _vnf_operator_debug_enabled():
    """Report only the operator marker, never the remote logging setting."""
    return bool(globals().get("_vnf_debug_enabled", False))

def _vnf_publish_narration(text):
    """Publish an observed adapter notice, never a request or a receipt."""
    if not isinstance(text, basestring) or not text or len(text) > 8192:
        return False
    client = globals().get("_vnf_client")
    if client is None or not vnf_player.enabled:
        return False
    try:
        return client.push_event(
            _VNF_NATIVE_DICT_TYPE(type="narration", text=_vnf_text(text), source="adapter"),
            return_item=True) is not None
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        _vnf_note_adapter_failure("narration", _vnf_publish_narration, _vnf_bi_type(exc).__name__)
        return False

# Last-say accessor (covers both versions)
def _vnf_get_last_say():
    store = renpy.store
    who = getattr(store, "_last_say_who", None)
    what = getattr(store, "_last_say_what", None)

    if who is None and hasattr(store, "_last_say_name"):
        who = getattr(store, "_last_say_name")
    if what is None and hasattr(store, "_last_say_text"):
        what = getattr(store, "_last_say_text")
    return who, what

# =========================================================================
# Configuration
# =========================================================================

# ------------------------------------------------------------------
# Launch-file handshake
#
# steam://rungameid/... (and other launcher-mediated) games are
# started by the PLATFORM launcher, not by the vnflight launcher, so
# the env vars the launcher sets on its spawned process
# (VNFLIGHT_BRIDGE_URL / VNFLIGHT_SHIM_TOKEN / VNFLIGHT_SAVE_SLOT)
# never reach this shim.  The launcher therefore also writes
# game/vnflight_launch.json with the same values at launch time.
# A FRESH file (written_at within the validity window) is
# this-launch intent and WINS over env — a warm Steam process tree
# can carry stale env from an earlier launch.  Absent or stale
# file -> env -> defaults.
# ------------------------------------------------------------------

_VNF_LAUNCH_FILE_NAME = "vnflight_launch.json"
_VNF_LAUNCH_RECEIPT_PREFIX = "vnflight_registration_"

def _vnf_safe_launch_id(value):
    """A launch id usable in a receipt file name, else None.

    Only a plain string of ASCII letters, digits, '-' and '_' (at most
    128): a list, object or path-like id never reaches a file name.
    """
    if not isinstance(value, basestring) or not 0 < len(value) <= 128:
        return None
    for _ch in value:
        if not (u"a" <= _ch <= u"z" or u"A" <= _ch <= u"Z"
                or u"0" <= _ch <= u"9" or _ch in u"-_"):
            return None
    return _vnf_text(value)
_VNF_LAUNCH_FILE_TTL = 900.0  # seconds; an older file is stale
_vnf_runtime._vnf_launch_file_note = None  # deferred log line (_vnf_log not defined yet)

def _vnf_read_launch_file(gamedir=None, now=None):
    """Return the parsed launch-file dict when present and fresh.

    Returns None for absent, stale, or malformed files.  This runs
    during config init and must never crash the shim — any problem
    falls through to the env-var path.
    """
    try:
        if gamedir is None:
            gamedir = getattr(renpy.config, "gamedir", None)
        if not gamedir:
            return None
        path = _vnf_os_module.path.join(gamedir, _VNF_LAUNCH_FILE_NAME)
        if not _vnf_os_module.path.isfile(path):
            return None
        f = _vnf_bi_open(path, "rb")
        try:
            raw = f.read()
        finally:
            f.close()
        if not isinstance(raw, str):
            raw = raw.decode("utf-8")
        data = _vnf_json_module.loads(raw)
        # No isinstance(data, dict) here: inside Ren'Py store code
        # the name `dict` is rebound to RevertableDict, while
        # json.loads returns a PLAIN dict — the isinstance check
        # would always fail.  Duck-type on .get instead.
        if not callable(getattr(data, "get", None)):
            _vnf_runtime._vnf_launch_file_note = (
                "Launch file ignored (not a JSON object): " + path)
            return None
        # An empty id means "none", as before; any other value must be
        # a plain safe id, never a list/object.
        if (data.get("launch_id") not in (None, u"")
                and _vnf_safe_launch_id(data.get("launch_id")) is None):
            _vnf_runtime._vnf_launch_file_note = (
                "Launch file ignored (malformed launch_id): " + path)
            return None
        try:
            written_at = float(data.get("written_at") or 0)
        except (TypeError, ValueError):
            written_at = 0.0
        # vnflight's writer never sets a lifetime; a file's own "ttl" is
        # ignored so a planted file cannot stay fresh forever.
        ttl = _VNF_LAUNCH_FILE_TTL
        if now is None:
            now = _vnf_time_module.time()
        age = now - written_at
        # Reject missing/zero timestamps and clocks far in the
        # future as stale — only a provably-fresh file wins.
        owned_claim = (bool(data.get("launch_id"))
                       and data.get("launch_id") == getattr(_vnf_runtime, "owned_launch_id", None)
                       and _vnf_text(data.get("claimed_by") or "") == _vnf_text(_vnf_os_module.getpid()))
        if written_at <= 0 or (age > ttl and not owned_claim) or age < -ttl:
            _vnf_runtime._vnf_launch_file_note = (
                "Launch file stale (age {0:.0f}s, ttl {1:.0f}s), "
                u"falling back to env: {2}".format(age, ttl, path))
            return None
        # Claim protocol: there is one launch file per game, so two
        # near-simultaneous launches of the SAME game race — the second
        # write can land inside our boot window and point both copies
        # at one bridge.  Whoever adopts the file stamps its pid into
        # it (see _vnf_claim_launch_file); a file claimed by ANOTHER
        # live process is not ours to use.  Our OWN pid is fine:
        # utter_restart re-runs init and re-reads the same file.
        claimed_by = data.get("claimed_by")
        if claimed_by:
            try:
                claimed_pid = int(claimed_by)
            except (TypeError, ValueError):
                claimed_pid = -1
            if claimed_pid != _vnf_os_module.getpid():
                _vnf_runtime._vnf_launch_file_note = (
                    "Launch file already claimed by pid {0}, falling "
                    u"back to env: {1}".format(claimed_by, path))
                return None
        return data
    except Exception:
        _vnf_runtime._vnf_launch_file_note = (
            "Launch file unreadable, falling back to env: "
            + _vnf_text(_vnf_tb_module.format_exc()))
        return None

def _vnf_restrict_launch_file(path):
    """Restrict a new, still-empty credential file before writing any secrets."""
    if _vnf_os_module.name != "nt":
        _vnf_os_module.chmod(path, 0o600)
        return
    import ctypes
    from ctypes import wintypes
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    apply = security.SetFileSecurityW
    apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    apply.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    # Protected DACL: the file owner and SYSTEM only, no game-folder inheritance.
    if not convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not apply(_vnf_text(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)

def _vnf_claim_launch_file(data, gamedir=None):
    """Stamp our pid into the launch file so parallel launches serialize.

    Rewrites the file with the SAME payload plus claimed_by/claimed_at.
    written_at is preserved untouched — it is the launcher's freshness
    stamp, not ours.  The launcher waits for this claim before
    overwriting a fresh file, so the sooner it lands the shorter the
    window in which a second launch of this game could steal us.

    Best effort only: this runs during config init and must never
    crash the shim, so every failure just leaves a note and returns
    False.  Losing the claim costs a serialization guarantee, not the
    launch — we already have the values we need in memory.
    """
    tmp = None
    try:
        if gamedir is None:
            gamedir = getattr(renpy.config, "gamedir", None)
        if not gamedir:
            return False
        path = _vnf_os_module.path.join(gamedir, _VNF_LAUNCH_FILE_NAME)
        # Duck-typed copy (data is a PLAIN dict from json.loads, while
        # `dict` here is RevertableDict -- see the reader's note).
        payload = {}
        _items = getattr(data, "items", None)
        if _items is None:
            return False
        for _k, _v in _items():
            payload[_k] = _v
        payload["claimed_by"] = _vnf_os_module.getpid()
        payload["claimed_at"] = _vnf_time_module.time()
        tmp = path + u".claim-{0}".format(_vnf_os_module.getpid())
        raw = _vnf_json_module.dumps(payload)
        if not isinstance(raw, bytes):
            raw = raw.encode("utf-8")
        # O_BINARY: Windows otherwise opens the descriptor in text mode.
        f = _vnf_os_module.fdopen(_vnf_os_module.open(tmp, _vnf_os_module.O_WRONLY | _vnf_os_module.O_CREAT
            | _vnf_os_module.O_EXCL | getattr(_vnf_os_module, "O_BINARY", 0), 0o600), "wb")
        try:
            _vnf_restrict_launch_file(tmp)
            f.write(raw)
            f.flush()
            _vnf_os_module.fsync(f.fileno())
        finally:
            f.close()
        # os.replace is Py3-only; on Py2 (Ren'Py 6/7) os.rename cannot
        # clobber an existing file on Windows, so unlink first.  Both
        # steps are guarded: a lost claim must not abort the launch.
        _replace = getattr(_vnf_os_module, "replace", None)
        if _replace is not None:
            _replace(tmp, path)
        else:
            try:
                _vnf_os_module.remove(path)
            except OSError:
                pass
            _vnf_os_module.rename(tmp, path)
        _vnf_runtime.owned_launch_id = payload.get("launch_id")
        return True
    except Exception:
        if tmp:
            try:
                _vnf_os_module.remove(tmp)
            except Exception:
                pass
        _vnf_runtime._vnf_launch_file_note = (
            "Launch file claim failed (parallel launches of this game "
            "may collide): " + _vnf_text(_vnf_tb_module.format_exc()))
        return False

_VNFLIGHT_SHIM_PROTOCOL_VERSION = 1

def _vnf_record_launch_registration(data, status, reason=None, slot_id=None,
                                    gamedir=None):
    """Best-effort registration receipt for the process-owned launch file."""
    if not data or not data.get("launch_id"):
        return False
    # The id becomes part of a file name: plain safe characters only.
    launch_id = _vnf_safe_launch_id(data.get("launch_id"))
    if launch_id is None:
        return False
    tmp = None
    try:
        if gamedir is None:
            gamedir = getattr(renpy.config, "gamedir", None)
        if not gamedir:
            return False
        path = _vnf_os_module.path.join(
            gamedir,
            _VNF_LAUNCH_RECEIPT_PREFIX + launch_id + ".json",
        )
        payload = {
            "launch_id": launch_id,
            "status": status,
            "shim_protocol_version": _VNFLIGHT_SHIM_PROTOCOL_VERSION,
            "game_pid": _vnf_os_module.getpid(),
            "recorded_at": _vnf_time_module.time(),
        }
        if reason:
            payload["reason"] = reason
        if slot_id is not None:
            payload["slot_id"] = slot_id
        tmp = path + u".registration-{0}".format(_vnf_os_module.getpid())
        raw = _vnf_json_module.dumps(payload)
        if not isinstance(raw, bytes):
            raw = raw.encode("utf-8")
        f = _vnf_bi_open(tmp, "wb")
        try:
            f.write(raw)
        finally:
            f.close()
        _replace = getattr(_vnf_os_module, "replace", None)
        if _replace is not None:
            _replace(tmp, path)
        else:
            try:
                _vnf_os_module.remove(path)
            except OSError:
                pass
            _vnf_os_module.rename(tmp, path)
        return True
    except Exception:
        if tmp:
            try:
                _vnf_os_module.remove(tmp)
            except Exception:
                pass
        return False

class VNFPlayerConfig(_VNF_NATIVE_OBJECT_TYPE):
    """
    Runtime configuration for the vnflight shim.

    Set these in a script or from the console:
        vnf_player.enabled = True
        vnf_player.bridge_url = "http://localhost:8385"
    """

    def __init__(self):
        # Master switch -- nothing happens if False.
        # Enabled via environment variable to avoid slowing down normal play.
        self.enabled = _vnf_os_module.environ.get("VNFLIGHT_ENABLED") == "1"
        # Keep the install-shim enable marker independent of host support:
        # an always-on install must still stay disabled without a clock.
        if globals().get("_vnf_elapsed_clock_error"):
            self.enabled = False

        # Bridge server URL (no trailing slash).
        # Override with VNFLIGHT_BRIDGE_URL env var for custom port.
        self.bridge_url = _vnf_os_module.environ.get("VNFLIGHT_BRIDGE_URL", "http://127.0.0.1:8385")

        # Separate native-peer capability. The launcher passes it through
        # VNFLIGHT_SHIM_TOKEN; agents never receive it. Only this capability
        # can register the game, publish events or consume native commands.
        # An unprovisioned player launch stays disconnected.
        # A direct launch has one identity, supplied by its parent. Never
        # read or claim the install's shared store-launch file in that mode.
        self._launch_id = _vnf_os_module.environ.get("VNFLIGHT_LAUNCH_ID") or None
        self.shim_token = _vnf_os_module.environ.pop("VNFLIGHT_SHIM_TOKEN", None) or None
        # Engine reloads reuse this process-owned credential. Descendants
        # must not inherit it, and a different launch/bridge cannot borrow it.
        _credential_key = (self._launch_id, self.bridge_url)
        if self.shim_token is not None and self._launch_id is not None:
            _vnf_runtime.shim_launch_credential = (_credential_key, self.shim_token)
        elif self._launch_id is not None:
            _previous = getattr(_vnf_runtime, "shim_launch_credential", None)
            if _previous is not None and _previous[0] == _credential_key:
                self.shim_token = _previous[1]
        _env_game_id = _vnf_os_module.environ.get("VNFLIGHT_GAME_ID")
        self.game_id = None
        if _env_game_id:
            try:
                self.game_id = _vnf_json_module.loads(_env_game_id)
                if not isinstance(self.game_id, basestring) or not self.game_id:
                    raise ValueError("Invalid game identity")
            except (TypeError, ValueError):
                self.game_id = None
                self.enabled = False
                _vnf_log("Invalid launch game identity; shim disabled.")
        self._launch_file = (_vnf_read_launch_file()
                             if self.enabled and not self._launch_id else None)
        # Operator launch policy; ordinary remote playback settings cannot
        # weaken it. A fresh launch file overrides inherited environment.
        self.strict_action_bindings = (_vnf_os_module.environ.get("VNFLIGHT_STRICT_ACTION_BINDINGS") == "1")
        self.external_links = "open" if _vnf_os_module.environ.get("VNFLIGHT_EXTERNAL_LINKS") == "open" else "return"
        if self._launch_file is not None:
            self.strict_action_bindings = self._launch_file.get("strict_action_bindings") is True
            self.external_links = "open" if self._launch_file.get("external_links") == "open" else "return"
        if self._launch_file is not None:
            if self._launch_file.get("launch_id"):
                self._launch_id = _vnf_text(self._launch_file["launch_id"])
            if self._launch_file.get("game_id"):
                self.game_id = _vnf_text(self._launch_file["game_id"])
            if self._launch_file.get("bridge_url"):
                try:
                    self.bridge_url = _vnf_native_str(_vnf_text(self._launch_file["bridge_url"]))
                except UnicodeError:
                    # A non-ASCII URL is not a loopback bridge; the
                    # transport's loopback check refuses it later.
                    self.bridge_url = _vnf_text(self._launch_file["bridge_url"])
            _lf_token = self._launch_file.get("shim_token")
            self.shim_token = _vnf_text(_lf_token) if _lf_token else None
            # Take the claim immediately: the launcher waits for it
            # before overwriting a fresh file, so claiming is what
            # serializes two near-simultaneous launches of the SAME
            # game (otherwise the later write lands mid-boot and both
            # copies dial the same bridge).  A claim already present
            # here is our own pid (the reader rejects other pids), so
            # skip the rewrite -- e.g. utter_restart re-running init.
            if self.enabled and not self._launch_file.get("claimed_by"):
                _vnf_claim_launch_file(self._launch_file)

        # --- Auto-advance ---
        # If True, dialogue (say) interactions are auto-advanced.
        self.auto_advance = False

        # Seconds to wait before auto-advancing a say interaction.
        # Set to 0 for instant advance (useful for headless runs).
        self.auto_advance_delay = 0.3

        # If True, auto-advance is automatically enabled when the
        # game transitions from the main menu to in-game (i.e. the
        # external client does not need to send "auto_advance_on").
        # Useful for hybrid mode where a user is watching but the
        # LLM is driving dialogue progression.
        self.auto_advance_on_start = True

        # --- Infinite pause handling ---
        # Maximum duration (seconds) for bare/infinite pause()
        # statements (delay=None).  These normally block until
        # the player clicks.  Set to a positive number to cap
        # them, or None to leave them infinite (requires manual
        # auto_advance_on or user click to dismiss).
        # When visible text is on screen, the timeout is extended
        # to max(pause_timeout, text_length / reading_cps).
        self.pause_timeout = 5.0

        # --- Single-option choice auto-skip ---
        # If True, menus with exactly one selectable choice are
        # resolved automatically without pushing a choice_request.
        # This eliminates mechanical "act 1" round-trips for
        # what are effectively "continue" prompts.
        self.auto_skip_single_choice = True
        # Game screen timers wait for a decision unless real time is
        # explicitly requested. Releasing a hold runs the native timer.
        # auto: hold only timers whose action can end the decision
        # (Jump/Call/Return); hold: every game timer; real_time: none.
        self.timed_choices = "auto"
        self.timer_start = "shown"

        # --- Auto-skip predicate ---
        # Optional callback: fn(label) -> bool.  When set, called
        # BEFORE auto-skipping a single-choice menu.  Return True
        # to allow auto-skip, False to block it (the menu will be
        # pushed as a normal choice_request instead).
        # Use this for menus that act as containers for screen
        # buttons (e.g. Roadwarden's question hubs where the
        # player clicks a button, not the menu choice).
        self.auto_skip_predicate = None

        # --- Auto-skip event filter ---
        # Optional callback: fn(label) -> bool.  When set, called
        # before pushing an auto_skipped event.  Return True to
        # emit the event (narrative action the LLM should see),
        # False to suppress it (internal bookkeeping).
        # Game-specific mods can register a filter at init -989.
        self.auto_skip_event_filter = None

        # --- Auto-skip callback ---
        # Optional callback: fn(label).  Called during auto-skip
        # BEFORE the choice is resolved.  Mods can use this for
        # game-specific cleanup (e.g. clearing NVL buffers for
        # bookkeeping menus that the game expects the player to
        # click through with a natural delay).
        self.auto_skip_callback = None

        # --- Pre-menu callback ---
        # Optional callback: fn(choice_labels, is_nvl).  Called
        # before a multi-choice menu is pushed to the bridge.
        # Mods can use this for game-specific cleanup like
        # deduplicating NVL buffers when a hub re-enters.
        self.pre_menu_callback = None

        # --- Input prompt transform ---
        # Optional callback: fn(prompt, default, screen) -> prompt.
        # Mods can use this to replace game-internal input labels
        # before they are exposed through pending input_request data.
        self.input_prompt_transform = None

        # --- Pre-choice pacing ---
        # Delay before a choice becomes actionable, giving a
        # user observer time to read preceding text.  Applies
        # to ALL choices (single and multi-option) in hybrid
        # mode.  In external-only mode, only applies to
        # auto-skipped single choices.
        #   "off"    — no delay
        #   "text"   — delay based on reading_cps and visible
        #              text length (good for text-heavy games)
        #   "audio"  — wait for the voice channel to finish
        #              (good for voiced games)
        self.pacing = "text"

        # --- Reading speed ---
        # Characters per second for estimating how long a user
        # needs to read on-screen text.  Used by pacing="text".
        # Set to 0 to fall back to auto_advance_delay.
        # Average comfortable reading speed is ~15-20 CPS.
        self.reading_cps = 40

        # --- Dialogue advancement ---
        # "auto" preserves the old split: AFM for user-overridable
        # sessions, instant custom auto-advance for external sessions.
        # "afm" lets Ren'Py advance say lines (best for voiced games).
        # "text" uses vnflight's own text-length timer, including a
        # minimum hold after the final character is visible.
        self.dialogue_advance_mode = "auto"

        # Ren'Py text reveal speed.  0 means all at once.  Profiles can
        # set this to a nonzero value for viewer-facing typewriter text.
        self.text_cps = 0

        # Minimum seconds to keep a line visible after it has fully
        # revealed in dialogue_advance_mode="text".
        self.post_reveal_hold = 0.0

        # --- Fast-forward (external-only) ---
        # If True, removes all text display delays so dialogue
        # appears instantly and auto-advance fires immediately.
        # Intended for external-only mode where no user is watching.
        # Sets: text_cps=0, auto_advance_delay=0, post_action_delay=0,
        #        afm_time=1, and dismisses pause() immediately.
        # (Scene transitions are turbo's job, not this one.)
        self.fast_forward = False

        # --- Turbo (validation playthroughs) ---
        # If True, strip RENDERING delay so an agent can walk a route as
        # fast as the engine allows:
        #   preferences.text_cps  = 0  (instant text reveal)
        #   preferences.transitions = 0  (no scene transitions)
        #   renpy.pause(delay) is clamped to _VNF_TURBO_MAX_PAUSE
        # The pre-turbo values are remembered, so setting turbo back to
        # False restores them exactly (see _vnf_apply_turbo /
        # _vnf_restore_turbo).  Unlike fast_forward this does NOT touch
        # auto-advance or the vnf_player pacing delays, so the two are
        # independent and compose in any order.
        #
        # Normally set through the "turbo" PROFILE (vnflight.json),
        # which bundles this key with the profile's pacing values;
        # set_profile("default") clears it again.
        self.turbo = False

        # --- Delays for observation ---
        # Minimum observation interval after an external action; never a sleep.
        self.post_action_delay = 0.2
        # Seconds to highlight a choice before selecting it (hybrid mode).
        # The mouse cursor is moved to the target button for this duration
        # so it gets native hover styling before the choice is confirmed.
        # (Deprecated in favor of dynamic delays below)
        self.choice_highlight_delay = 1.5

        # Dynamic choice delays for hybrid mode.
        # Delay = speed * len(choice_text) + offset
        self.choice_delay_speed_no_scroll = 0.02
        self.choice_delay_offset_no_scroll = 1.2
        self.choice_delay_speed_scroll = 0.05
        self.choice_delay_offset_scroll = 2.5

        # Assumed typing speed (chars per second) for input delay calculation.
        # Used to compute a natural delay: len(text) / typing_speed.
        self.typing_speed = 10.0
        # Extra seconds to wait after the computed typing delay before
        # submitting input (simulates a pause before hitting Enter).
        self.post_typing_delay = 2.0

        # --- Hybrid mode ---
        # If True, the normal GUI is shown alongside external polling.
        # User clicks and external actions race -- first one wins.
        # If False, only external input is accepted (menu is not shown).
        self.allow_user_override = True

        # If True, block mouse clicks during the observation delay so
        # the user cannot accidentally override the LLM's highlighted
        # choice.  The cursor is also parked in a dead zone to prevent
        # hover tooltips.  Set to False to allow click-through.
        self.lock_input_during_observation = True

        # The observation pause shows its target in the game's own hover
        # style (style only: no focus change, hovered action, hover sound
        # or tooltip). "fallback" adds the yellow outline only where that
        # cannot apply, or while another control holds the real hover;
        # "always" outlines every target; "off" never draws the outline.
        self.selection_outline = "fallback"

        # If True, visual observation parks the operating-system pointer on
        # highlighted controls. Disable for unattended parallel runs: SDL
        # cursor warps are host-global when another game's window briefly gains
        # focus, and can make another game misclassify shim output as user.
        # Internal focus and action execution do not depend on the warp.
        _pointer_setting = _vnf_os_module.environ.get("VNFLIGHT_MOVE_HOST_POINTER")
        if (
            self._launch_file is not None
            and "move_host_pointer" in self._launch_file
        ):
            _pointer_setting = self._launch_file.get("move_host_pointer")
        if _pointer_setting is None:
            self.move_host_pointer = True
        elif isinstance(_pointer_setting, (str, bytes, _vnf_bi_type(u""))):
            self.move_host_pointer = _pointer_setting.strip().lower() not in (
                "0", "false", "no", "off", "")
        else:
            self.move_host_pointer = bool(_pointer_setting)

        # If True, suppress default focus on choice buttons during
        # active requests (prevents the first choice from appearing
        # highlighted before the LLM picks one).  Disable for games
        # that rely on hover-driven tooltips, since suppression
        # interferes with the focus/unfocus lifecycle.
        self.suppress_default_focus = True

        # If True, screen-button actions highlight the target button and
        # wait before firing, mirroring the choice observation pipeline.
        self.observation_delay_clicks = True
        # Delay = click_delay_speed * len(button_label) + click_delay_offset
        self.click_delay_speed = 0.02
        self.click_delay_offset = 0.3

        # If True, transforms can define pre_resolve_steps that
        # execute visually (highlight + click) before the menu resolves.
        self.pre_resolve_enabled = True
        # How long each pre_resolve step highlights before firing.
        self.pre_resolve_step_delay = 0.5

        # If True, cross-reference menu choices against rendered
        # ChoiceReturn buttons after the menu renders.  Choices
        # not visible on screen (e.g. class-gated) are filtered
        # out and a replacement request is pushed.
        self.filter_hidden_choices = False
        # Optional callable to override vis-check filtering.
        # Signature: fn(pending_data, rendered_labels, hidden_labels,
        #               scraped_buttons)
        # Return False to skip filtering (keep all choices).
        # Return True (or None) to proceed with normal filtering.
        # Set by game mods that need to disable filtering when
        # state-toggling buttons (e.g. class actions) are present.
        self.vis_check_filter = None

        # Use visible/authored names by default. Internal action values,
        # Jump labels and image filenames are optional label guesses.
        self.infer_control_labels = False

        # Seconds to wait for an external action before giving up.
        # Only used when allow_user_override is False.
        self.action_timeout = 120.0

        # --- Screenshots ---
        # If True, capture a screenshot and push it on each interaction.
        self.screenshot_enabled = True
        # Experimental rendered-frame history; separate from story delivery.
        self.see_visuals = False
        self.visual_scenes = True
        self.visual_screens = True
        self.visual_motion = False

        # Screenshot size (width, height) or None for native resolution.
        self.screenshot_size = (640, 360)

        # Memory bound (MiB) for screenshots waiting to reach the bridge.
        self.screenshot_outbox_mb = 512

        # When to capture: "interaction", "scene_change", or "both".
        self.screenshot_on = "both"

        # Minimum seconds between screenshot PUSHES.  Under auto-advance
        # and restart_interaction churn the interaction/scene-change
        # callbacks can fire ~20x/sec; this gate keeps the bridge from
        # being saturated.  A vision-heavy profile can lower it; the
        # manual `screenshot` command (force=True) always bypasses it.
        self.screenshot_min_interval = 1.0

        # --- Polling ---
        # How often (seconds) to poll the bridge for external actions
        # during a menu/input interaction.
        self.poll_interval = 0.15

        # How often (seconds) to poll for commands.
        self.command_poll_interval = 0.25

        # --- Logging ---
        # If True, _vnf_log prints to stdout / Ren'Py log AND appends to
        # bounded files under debug_logs (default: the game's own
        # directory). Off on the golden path: VNFLIGHT_DEBUG=1 or the
        # launch file's "debug" turn it on (per-game "debug" in
        # vnflight.json, overridable with launch --debug/--no-debug).
        self.debug = self.enabled and _vnf_os_module.environ.get("VNFLIGHT_DEBUG") == "1"
        self.debug_logs = _vnf_os_module.environ.get("VNFLIGHT_DEBUG_LOGS") or None
        if self._launch_file is not None:
            if "debug" in self._launch_file:
                self.debug = bool(self._launch_file.get("debug"))
            if self._launch_file.get("debug_logs"):
                self.debug_logs = _vnf_text(self._launch_file["debug_logs"])

        # --- Screen Scraping ---
        # If True, `call screen` is intercepted and scraped for text/choices.
        # This allows the LLM to drive custom GUIs (like frame-based menus).
        # Off by default — enable in game-specific mods that need it.
        self.scrape_screens = False  # Emit screen_content events (texts/buttons)
        # Delay before scraping to allow screen animations/init to complete.
        self.scrape_screens_delay = 0.5
        # Adaptive scrape backoff: when True, scrape frequency reduces
        # when idle (no actions, unchanged content).  Disabled by default.
        self.adaptive_scrape = False

        # --- Dialogue Dedup ---
        # Suppress consecutive identical dialogue pushes (same speaker
        # + text within a short window).  Catches Ren'Py re-displaying
        # the last say as menu context.  Default True.
        self.dialogue_dedup = True

        # --- NVL Auto-Scroll ---
        # If True, automatically scroll NVL viewports when text
        # overflows the visible area.  Smooth scroll starts after
        # a short initial delay so the reader can absorb the first
        # lines.
        self.nvl_auto_scroll = True
        # Seconds to wait before auto-scroll begins.
        self.nvl_auto_scroll_delay = 4.0
        # Pixels per second to scroll.  0 = derive from reading_cps.
        self.nvl_auto_scroll_speed = 0

        # --- Visible Screen Scraping ---
        # If True, an interact callback periodically scrapes currently
        # visible screens for text content and pushes `screen_content`
        # events to the bridge.  This captures embedded screens (e.g.
        # a random-quote frame inside `navigation` / `main_menu`) that
        # are never invoked via `call screen`.
        self.scrape_visible_screens = False
        # Which screens to scrape.  None means auto-detect based on
        # context (main_menu, navigation, game_menu).  Set to a list
        # of screen names to override, e.g. ["main_menu", "navigation"].
        self.scrape_visible_list = None
        # Extra screens to ALWAYS include alongside whatever the
        # scraper discovers (e.g. overlay screens like "selling",
        # "map_display" that appear alongside call_screen menus).
        self.scrape_extra_screens = _VNF_NATIVE_LIST_TYPE()

        # --- Stat Exposure Mode ---
        # Controls how inventory/stats are exposed to the LLM.
        # "normal" - Only player-visible stats (what UI shows)
        # "debug"  - All internal variables including hidden counters, quest flags, etc.
        # Games can override this via their shim files if they support dual-mode exposure.
        self.stat_mode = "normal"  # options: "normal", "debug"

        # --- Save Slot ---
        # Isolate saves per agent/slot. When set, Ren'Py's save
        # directory is redirected to a subdirectory.
        # Resolution: launch file (fresh) → env var VNFLIGHT_SAVE_SLOT
        # → bridge command.
        # Empty string = use default save directory (no isolation).
        self.save_slot = _vnf_os_module.environ.get("VNFLIGHT_SAVE_SLOT", "")
        if self._launch_file is not None:
            _lf_slot = self._launch_file.get("save_slot")
            self.save_slot = _vnf_text(_lf_slot) if _lf_slot else ""
        # The launcher's slot that owns this launch's saves in a shared
        # save folder; it lasts across relaunches of that slot. Empty is
        # the launcher's default slot.
        self.save_owner = _vnf_os_module.environ.get("VNFLIGHT_SAVE_OWNER", "")
        if self._launch_file is not None:
            _lf_owner = self._launch_file.get("save_owner")
            self.save_owner = _vnf_text(_lf_owner) if isinstance(_lf_owner, basestring) else ""

    def __repr__(self):
        attrs = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        if "shim_token" in attrs:
            attrs["shim_token"] = "<private>"
        lines = ["VNFPlayerConfig:"]
        for k, v in _vnf_bi_sorted(attrs.items()):
            lines.append(u"  {} = {!r}".format(k, v))
        return "\n".join(lines)

# =========================================================================
# Inventory/Stats Capture
# =========================================================================

def _vnf_get_inventory_stats():
    """
    Returns (inventory, stats) for the current game state.
    This function can be overridden by games to customize how they
    expose their inventory and stats data.

    Returns:
        inventory: list of dicts with keys like 'name', 'quantity', 'description'
        stats: dict of stat_name -> value
    """
    inventory = []

    # Check for inventory list
    if hasattr(renpy.store, "inventory"):
        inv = renpy.store.inventory
        if _vnf_is_sequence(inv):
            for item in inv:
                if hasattr(item, "name"):
                    inventory.append({
                        "name": _vnf_text(item.name),
                        "quantity": getattr(item, "quantity", 1),
                        "description": getattr(item, "description", "")
                    })
                else:
                    inventory.append({"name": _vnf_text(item)})
        elif _vnf_is_mapping(inv):
            for name, qty in inv.items():
                row = {"name": _vnf_text(name)}
                if _vnf_is_plain_value(qty):
                    row["quantity"] = qty
                else:
                    # {id: item}. An object's repr is a memory address, which
                    # says nothing and changes with every load. Only stored
                    # values: a game's property can raise or have effects.
                    for field in ("name", "quantity", "description"):
                        value = _vnf_stored_field(qty, field)
                        if value is not None and _vnf_is_plain_value(value):
                            row[field] = _vnf_text(value) if field == "name" else value
                inventory.append(row)

    # Check for individual stats
    stats = {}
    stat_vars = ["strength", "dexterity", "intelligence", "charisma",
                 "hp", "max_hp", "energy", "money", "gold", "faith", "sanity"]
    for var in stat_vars:
        # "faith" can just as well be a Character: not a stat, and its text
        # is a memory address that changes with every load.
        value = getattr(renpy.store, var, None)
        if value is not None and (_vnf_is_plain_value(value)
                or _vnf_is_sequence(value) or _vnf_is_mapping(value)):
            stats[var] = value

    # Check for stats object
    if hasattr(renpy.store, "stats") and hasattr(renpy.store.stats, "__dict__"):
        for k, v in renpy.store.stats.__dict__.items():
            if not k.startswith("_") and (_vnf_is_plain_value(v)
                    or _vnf_is_sequence(v) or _vnf_is_mapping(v)):
                stats[k] = v

    return inventory, stats

def _vnf_capture_inventory_stats():
    """Guard the overridable hook at one boundary for every consumer."""
    try:
        inventory, stats = _vnf_get_inventory_stats()
        if not _vnf_is_list(inventory) or not _vnf_is_mapping(stats):
            raise ValueError("expected (inventory list, stats mapping)")
        # Observations must not retain live game containers: in-place
        # mutations would otherwise rewrite the previous baseline too.
        # JSON decoding creates native containers, never rollback-tracked copies.
        return tuple(_vnf_json_module.loads(_vnf_json_module.dumps(
            [inventory, stats], ensure_ascii=True, skipkeys=True, default=_vnf_text)))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        _vnf_note_adapter_failure("inventory_stats", _vnf_get_inventory_stats, _vnf_bi_type(exc).__name__)
        _vnf_log("Inventory/stats hook failed: " + _vnf_text(_vnf_tb_module.format_exc()))
        # Failure is no observation, never proof that every item/stat
        # disappeared. All publishers preserve their last valid sample.
        return None, None

def _vnf_apply_inventory_changes(changes):
    """Adapters may replace this with an explicit game-item whitelist."""
    return _vnf_refusal(reason="unsupported_operation",
        error="Inventory changes require a game adapter with an explicit writable domain.")

_vnf_apply_inventory_changes._vnf_core_default = True

def _vnf_apply_stats_changes(changes):
    """Adapters may replace this with an explicit game-stat whitelist."""
    return _vnf_refusal(reason="unsupported_operation",
        error="Stat changes require a game adapter with an explicit writable domain.")

_vnf_apply_stats_changes._vnf_core_default = True

# =========================================================================
# Game Progress Tracking
# =========================================================================
#
# Two data sources, one interpreter:
#   1. Passive checkers — read game variables to detect state.
#   2. Active tracker — hooks label callbacks to log visited labels.
#   3. Interpreter — game mod combines both into a progress report.
#
# Mods register via:
#   _vnf_add_progress_checker(fn)       # fn() -> dict
#   _vnf_set_progress_interpreter(fn)   # fn(passive, active) -> dict
# The active label tracker is built-in (no mod needed).

_vnf_progress_checkers = _VNF_NATIVE_LIST_TYPE()    # list of fn() -> dict
_vnf_runtime._vnf_progress_interpreter = None  # fn(passive_results, label_history, graph_state) -> dict
_vnf_current_progress_node = None  # last known graph node (for change detection)
_VNF_MAX_LABEL_HISTORY = 500   # cap to prevent unbounded growth
# Label-triggered graph nodes reached this run. Unlike the capped label
# history, a reached node stays visited. Bounded by the graph.
_vnf_visited_progress_nodes = ()

# --- Progress Graph ---
# Nodes: {name: {"check": fn, "next": [names], "terminal": bool,
#                 "game_terminal": bool, "thread": str, "phase": str,
#                 "label": str, "label_trigger": bool}}
# "check" is optional — if omitted, node is reached by label tracking alone.
# "next" defines edges to possible successor nodes.
# "terminal" marks graph-thread endpoints; "game_terminal" marks endings.
# "label" is a human-readable description.
_vnf_runtime.progress_graph = _VNF_NATIVE_DICT_TYPE()
_vnf_progress_graph = _vnf_runtime.progress_graph

@_vnf_adapter_registration
def _vnf_set_progress_graph(graph):
    """Set the progress graph. Each node:
        {"check": fn() -> bool, "next": [node_names], "terminal": bool, "label": str}
    check and terminal are optional. label defaults to node name.
    Copy the outer mapping; node dictionaries remain shared with the mod.
    Registration is runtime configuration, never saved story state."""
    replacement = _VNF_NATIVE_DICT_TYPE(graph)
    for name, node in replacement.items():
        _vnf_validate_adapter_name(name)
        if not _vnf_is_mapping(node):
            raise ValueError("Progress graph nodes must be mappings")
        if node.get("check") is not None:
            _vnf_validate_adapter_callback(node["check"])
        if node.get("next") is not None and not _vnf_is_sequence(node["next"]):
            raise ValueError("Progress successors must be a sequence")
        for successor in node.get("next") or ():
            _vnf_validate_adapter_name(successor)
    _vnf_progress_graph.clear()
    _vnf_progress_graph.update(replacement)

@_vnf_adapter_registration
def _vnf_add_progress_node(name, check=None, next_nodes=None,
                           terminal=False, label=None, thread="main",
                           phase=None, game_terminal=False,
                           label_trigger=True):
    """Add or update a single node in the progress graph."""
    _vnf_validate_adapter_name(name)
    if check is not None:
        _vnf_validate_adapter_callback(check)
    if next_nodes is not None and not _vnf_is_sequence(next_nodes):
        raise ValueError("Progress successors must be a sequence")
    for successor in next_nodes or ():
        _vnf_validate_adapter_name(successor)
    _vnf_progress_graph[name] = _VNF_NATIVE_DICT_TYPE(
        check=check, next=_VNF_NATIVE_LIST_TYPE(next_nodes or ()), terminal=terminal,
        game_terminal=game_terminal, thread=thread or "main", phase=phase,
        label=label or name, label_trigger=label_trigger)

def _vnf_resolve_graph_state():
    """Walk the progress graph using label history and passive checks."""
    if not _vnf_progress_graph:
        return {
            "nodes": {
                "visited": [],
                "active": [],
                "completed": [],
                "terminal": [],
            },
            "threads": {},
            "available_next": [],
            "completion": 0.0,
            "game_terminal": False,
        }

    # Set of labels the game has visited, plus every label-triggered node
    # reached this run even after it left the capped history.
    visited_labels = set(l for l, t in globals().get("_vnf_label_history", ()))
    visited_labels.update(globals().get("_vnf_visited_progress_nodes", ()))

    # Walk graph: a node is "visited" if its name is in label history
    # OR its check function returns True.
    visited_nodes = set()
    for name, node in _vnf_progress_graph.items():
        check_fn = node.get("check")
        if node.get("label_trigger", True) and name in visited_labels:
            visited_nodes.add(name)
        elif check_fn:
            if _vnf_call_adapter_observer("progress_graph", check_fn):
                visited_nodes.add(name)

    active_nodes = set()
    completed_nodes = set()
    terminal_nodes = set()
    game_terminal = False
    threads = {}
    available_next = []

    for name in visited_nodes:
        node = _vnf_progress_graph.get(name, {})
        thread = node.get("thread") or "main"
        thread_state = threads.setdefault(thread, {
            "active": [],
            "completed": [],
            "terminal": False,
        })
        if node.get("terminal"):
            terminal_nodes.add(name)
            completed_nodes.add(name)
            thread_state["terminal"] = True
            if node.get("game_terminal"):
                game_terminal = True
            continue

        next_nodes = node.get("next", []) or []
        next_visited = [
            n for n in next_nodes
            if n in visited_nodes
        ]
        if next_visited:
            completed_nodes.add(name)
        else:
            active_nodes.add(name)
            for n in next_nodes:
                next_node = _vnf_progress_graph.get(n, {})
                available_next.append({
                    "from": name,
                    "thread": thread,
                    "node": n,
                    "visited": n in visited_nodes,
                    "label": next_node.get("label", n),
                    "phase": next_node.get("phase"),
                    "terminal": bool(next_node.get("terminal", False)),
                    "game_terminal": bool(next_node.get("game_terminal", False)),
                })

    for name in active_nodes:
        node = _vnf_progress_graph.get(name, {})
        thread = node.get("thread") or "main"
        threads.setdefault(thread, {
            "active": [],
            "completed": [],
            "terminal": False,
        })["active"].append(name)
    for name in completed_nodes:
        node = _vnf_progress_graph.get(name, {})
        thread = node.get("thread") or "main"
        threads.setdefault(thread, {
            "active": [],
            "completed": [],
            "terminal": False,
        })["completed"].append(name)

    total = len(_vnf_progress_graph)
    completion = float(len(visited_nodes)) / float(total) if total > 0 else 0.0

    return {
        "nodes": {
            "visited": _vnf_bi_sorted(list(visited_nodes)),
            "active": _vnf_bi_sorted(list(active_nodes)),
            "completed": _vnf_bi_sorted(list(completed_nodes)),
            "terminal": _vnf_bi_sorted(list(terminal_nodes)),
        },
        "threads": threads,
        "available_next": available_next,
        "completion": _vnf_bi_round(completion, 3),
        "game_terminal": game_terminal,
    }

@_vnf_adapter_registration
def _vnf_add_progress_checker(fn):
    """Register a passive progress checker. Called with no args, returns a dict
    describing current game state (e.g. {"chapter": 3, "quest": "find_tribe"})."""
    _vnf_validate_adapter_callback(fn)
    _vnf_progress_checkers.append(fn)

@_vnf_adapter_registration
def _vnf_declare_ending_events():
    """This adapter publishes ending events from its game_terminal
    progress nodes, so the generic inferred ending is off by default."""
    _vnf_runtime.adapter_ending_events = True

def _vnf_publish_adapter_ending(name, via="label"):
    """One ending per reached node: a node with both a label trigger and
    a check shares one edge (the periodic set records a label entry, and
    a check edge skips a node the label path already entered)."""
    replay = globals().get("_vnf_in_replay")
    if callable(replay) and replay():
        return
    node = (globals().get("_vnf_progress_graph") or {}).get(name) or {}
    label_reach = globals().get("_vnf_progress_label_reach")
    if (via == "label" and node.get("check") and label_reach is not None
            and name not in (globals().get("_vnf_progress_emitted") or ())):
        # The check's coming True edge is this reach too.
        label_reach.add(name)
    edges = globals().get("_vnf_ending_edges_open")
    if node.get("game_terminal") and edges is not None:
        if name in edges:
            return  # the other observation of the same reached edge
        edges.add(name)
    if node.get("game_terminal"):
        _vnf_client.push_event(_VNF_NATIVE_DICT_TYPE(
            type="ending", basis="adapter", node=name,
            label=node.get("label", name), timestamp=_vnf_time_module.time()))

@_vnf_adapter_registration
def _vnf_set_progress_interpreter(fn):
    """Register the progress interpreter. Takes (passive_results, label_history, graph_state)
    and returns a unified progress dict. Only one interpreter active at a time."""
    if fn is not None:
        _vnf_validate_adapter_callback(fn)
    _vnf_runtime._vnf_progress_interpreter = fn

def _vnf_progress_node_event(name, previous=None):
    node = _vnf_progress_graph[name]
    return dict(type="progress_change", **{
        "from": previous, "to": name, "label": node.get("label", name),
        "terminal": node.get("terminal", False),
        "game_terminal": node.get("game_terminal", False),
        "thread": node.get("thread", "main"), "phase": node.get("phase"),
        "timestamp": _vnf_time_module.time(),
    })

def _vnf_publish_resume_progress():
    """Publish restored values before a verified label node can freeze them."""
    if not vnf_player.enabled or _vnf_in_replay():
        return
    try:
        inventory, stats = _vnf_capture_inventory_stats()
        _vnf_publish_inventory_stats(inventory, stats)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        pass
    name = globals().get("_vnf_current_progress_node")
    node = globals().get("_vnf_progress_graph", {}).get(name)
    if node is not None and node.get("label_trigger", True):
        # These are restored store facts, not another label transition.
        # Do not invoke a game callback or re-evaluate passive node checks.
        _vnf_client.push_event(dict(_vnf_progress_node_event(name), restored=True))
    # Restored progress is the comparison baseline: a check-based node
    # already true in the restored state is not newly reached.
    _vnf_baseline_progress_checks()

def _vnf_on_label(label_name, abnormal=False):
    """Label callback — records visited labels and emits progress_change events."""
    global _vnf_current_progress_node, _vnf_label_history, _vnf_visited_progress_nodes
    if not vnf_player.enabled:
        return
    # Filter internal/system labels.
    if label_name and not label_name.startswith("_"):
        now = _vnf_time_module.time()
        _vnf_label_history = (tuple(globals().get("_vnf_label_history", ())) + ((label_name, now),))[-_VNF_MAX_LABEL_HISTORY:]
        visited = tuple(globals().get("_vnf_visited_progress_nodes", ()))
        if (label_name in _vnf_progress_graph and label_name not in visited
                and _vnf_progress_graph[label_name].get("label_trigger", True)):
            _vnf_visited_progress_nodes = visited + (label_name,)

        # Emit progress_change event on graph node transitions. A
        # gallery replay revisits labels outside the playthrough.
        if (
                label_name in _vnf_progress_graph
                and (not globals().get("_vnf_in_replay") or not _vnf_in_replay())
                and _vnf_progress_graph[label_name].get(
                    "label_trigger", True)
                and label_name != _vnf_current_progress_node):
            old_node = _vnf_current_progress_node
            _vnf_current_progress_node = label_name
            edges = globals().get("_vnf_ending_edges_open")
            if edges is not None and old_node is not None:
                edges.discard(old_node)  # leaving a node closes its edge
            _vnf_client.push_event(_vnf_progress_node_event(label_name, old_node))
            _vnf_publish_adapter_ending(label_name)

_vnf_runtime.label_callbacks = _VNF_NATIVE_LIST_TYPE()

def _vnf_reassert_label_callbacks():
    """Restore our chain after game init or a runtime callback replacement."""
    for callback in tuple(getattr(_vnf_runtime, "label_callbacks", ())):
        _vnf_register_label_callback(callback)

@_vnf_adapter_registration
def _vnf_register_label_callback(callback):
    """Chain game callbacks on 6/7; use the engine's callback list on 8."""
    _vnf_validate_adapter_callback(callback)
    callbacks = getattr(_vnf_runtime, "label_callbacks", None)
    if callbacks is None:
        callbacks = _VNF_NATIVE_LIST_TYPE()
        _vnf_runtime.label_callbacks = callbacks
    for existing in callbacks:
        if existing is callback or getattr(existing, "_vnf_source_callback", None) is callback:
            callback = existing
            break
    else:
        callback = _vnf_observer_hook(callback)
    if callback not in callbacks:
        callbacks.append(callback)
    if hasattr(renpy.config, "label_callbacks"):
        if callback not in renpy.config.label_callbacks:
            renpy.config.label_callbacks.append(callback)
        return
    current = getattr(renpy.config, "label_callback", None)
    if not getattr(current, "_vnf_label_dispatcher", False):
        def _vnf_label_dispatcher(*args, **kwargs):
            # Native exceptions behave exactly as without the shim.
            stack = getattr(_vnf_runtime, "label_dispatch_stack", ())
            try:
                context = renpy.game.context()
            except Exception:
                context = None
            # A chained dispatcher forwards this same occurrence. A game
            # callback may also enter a real label in a nested context.
            label = args[0] if args else kwargs.get("name")
            abnormal = args[1] if len(args) > 1 else kwargs.get("abnormal", False)
            # Legacy chains may call old(name), dropping abnormal=True.
            # It is still the active occurrence in this same context.
            forwarded = _vnf_bi_any(item[0] is context and item[1] == label
                            for item in stack)
            _vnf_runtime.label_dispatch_stack = stack + ((context, label, abnormal),)
            try:
                if not forwarded:
                    for fn in tuple(callbacks):
                        _vnf_engine_entry(fn, label, abnormal)
                if current is not None:
                    current(*args, **kwargs)
            finally:
                _vnf_runtime.label_dispatch_stack = stack
        def _vnf_label_passthrough(*args, **kwargs):
            if current is not None:
                return current(*args, **kwargs)
            return None
        _vnf_label_dispatcher = _VNFPublicCallable(
            _vnf_label_dispatcher, "renpy.config.label_callback", _vnf_label_passthrough)
        _vnf_label_dispatcher._vnf_label_dispatcher = True
        _vnf_label_dispatcher._vnf_previous_label_callback = current
        _vnf_label_dispatcher._vnf_callbacks = callbacks
        renpy.config.label_callback = _vnf_label_dispatcher
    callbacks = renpy.config.label_callback._vnf_callbacks
    if callback not in callbacks:
        callbacks.append(callback)

_vnf_on_label = _vnf_observer_hook(_vnf_on_label)
_vnf_register_label_callback(_vnf_on_label)

def _vnf_get_progress():
    """Get current game progress from all registered sources.

    Returns a dict with:
      - passive: list of dicts from passive checkers
      - active: list of (label, timestamp) from label tracker
      - graph: dict with current_node, visited, available_next, completion
      - interpreted: dict from the interpreter (if registered)
      - terminal: bool — True if the game has reached an ending
    """
    # Collect passive checker results.
    passive_results = []
    for fn in _vnf_progress_checkers:
        result = _vnf_call_adapter_observer("progress_checker", fn)
        if result:
            if _vnf_is_mapping(result):
                passive_results.append(result)
            else:
                _vnf_note_adapter_failure("progress_checker", fn, "invalid_result")

    # Active: label history.
    active = list(globals().get("_vnf_label_history", ()))

    # Graph: walk the progress graph.
    graph_state = _vnf_resolve_graph_state()

    # Interpret if a game mod provided an interpreter.
    interpreted = {}
    terminal = False
    if _vnf_runtime._vnf_progress_interpreter:
        result = _vnf_call_adapter_observer("progress_interpreter",
            _vnf_runtime._vnf_progress_interpreter, passive_results, active, graph_state)
        if _vnf_is_mapping(result):
            interpreted = result
            terminal = bool(
                interpreted.get("game_terminal", interpreted.get("terminal", False))
            )
        elif result is not None:
            _vnf_note_adapter_failure("progress_interpreter",
                _vnf_runtime._vnf_progress_interpreter, "invalid_result")
    else:
        # Default: merge passive results + graph terminal.
        for r in passive_results:
            interpreted.update(r)
            if r.get("game_terminal", r.get("terminal")):
                terminal = True
        if graph_state.get("game_terminal"):
            terminal = True
        interpreted["nodes"] = graph_state.get("nodes", {})
        interpreted["threads"] = graph_state.get("threads", {})
        interpreted["available_next"] = graph_state.get("available_next", [])
        interpreted["completion"] = graph_state.get("completion", 0.0)
        interpreted["game_terminal"] = terminal

    return {
        "passive": passive_results,
        "active": active,
        "graph": graph_state,
        "interpreted": interpreted,
        "terminal": terminal,
    }

