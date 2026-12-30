"""Static shim contract checks: outbox ordering, critical retries, rewind/load, NVL scroll, and act resolution."""

from __future__ import annotations

import ast
import types

import pytest

from vnflight.bridge import GameState
from shim_loader import (
    exec_shim_nodes,
    function_node,
    install_fixture_menu_owner,
    load_shim_functions,
    parse_shim_python,
)
import test_shim_static
from test_shim_static import (
    _load_resolve_act_interaction,
    assigned_names,
    global_names,
)


def test_bridge_outbox_sends_prior_events_before_sync_boundary():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    sent = []
    def record_post(path, data, timeout=2.0):
        sent.append((path, data["value"], data["_source_seq"]))
        return {"ok": True}

    client._post = record_post

    client._queue_post("/event", {"value": "story"})
    client._queue_post("/request", {"value": "choice"}, wait=True)

    assert sent == [
        ("/event", "story", 1),
        ("/request", "choice", 2),
    ]


def test_bridge_outbox_preserves_a_concurrent_burst_before_request_boundary():
    """A loaded producer burst remains one contiguous source chronology."""
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    sent = []
    sent_lock = threading.Lock()

    def slow_post(path, data, timeout=2.0):
        # Make queue pressure visible while keeping completion deterministic.
        time.sleep(0.001)
        with sent_lock:
            sent.append((path, data["_source_seq"]))
        return {"ok": True}

    client._post = slow_post
    producers = []
    for producer in range(8):
        thread = threading.Thread(target=lambda owner=producer: [
            client._queue_post("/event", {"value": (owner, index)})
            for index in range(25)
        ])
        producers.append(thread)
        thread.start()
    for thread in producers:
        thread.join()

    client._queue_post("/request", {"value": "choice"}, wait=True)

    assert [source_seq for _path, source_seq in sent] == list(range(1, 202))
    assert sent[-1] == ("/request", 201)


def test_screenshot_lane_cannot_block_story_request_barrier():
    import threading
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": __import__("time"),
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    screenshot_started = threading.Event()
    release_screenshot = threading.Event()
    sent = []

    def post(path, data, timeout=2.0):
        if data.get("type") == "screenshot":
            screenshot_started.set()
            release_screenshot.wait(2.0)
        sent.append((path, data.get("type"), data["_source_id"]))
        return {"ok": True}

    client._post = post
    client._queue_post("/event", {"type": "screenshot", "image": "large"})
    assert screenshot_started.wait(1.0)

    result = client._queue_post(
        "/request", {"type": "choice_request"}, wait=True)

    assert result == {"ok": True}
    assert sent == [("/request", "choice_request", client._source_id)]
    release_screenshot.set()


def test_screenshot_lane_coalesces_waiting_frames_to_latest():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    first_started = threading.Event()
    release_first = threading.Event()
    sent = []

    def post(path, data, timeout=2.0):
        if data.get("image") == "A":
            first_started.set()
            release_first.wait(2.0)
        sent.append(data.get("image"))
        return {"ok": True}

    client._post = post
    client._queue_post("/event", {"type": "screenshot", "image": "A"})
    assert first_started.wait(1.0)
    client._queue_post("/event", {"type": "screenshot", "image": "B"})
    client._queue_post("/event", {"type": "screenshot", "image": "C"})
    release_first.set()
    deadline = time.time() + 1.0
    while len(sent) < 2 and time.time() < deadline:
        time.sleep(0.01)

    assert sent == ["A", "C"]


def test_repeated_bridge_failures_attempt_async_backlog_and_retain_barrier():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    logs = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": logs.append,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    recovered, attempted = threading.Event(), threading.Event()
    accepted = []
    def post(path, data, timeout=2.0):
        if path == '/transport':
            return {'ok': True}
        attempted.set()
        if not recovered.is_set():
            return None
        accepted.append((path, data.get('value')))
        return {'ok': True}
    client._post = post
    client._delivery_retry_delay = .01
    client._queue_post("/event", {"type": "game_state", "value": 0})
    assert attempted.wait(1)
    for index in range(1, 20):
        client._queue_post("/event", {"type": "game_state", "value": index})
    barrier_result = []
    barrier = threading.Thread(target=lambda: barrier_result.append(
        client._queue_post(
            "/request", {"type": "choice_request"}, wait=True)))
    barrier.start()
    try:
        barrier.join(.05)
        assert barrier.is_alive()  # An unacknowledged source row cannot be skipped.
        assert not accepted
        recovered.set()
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        barrier.join(2.0)
        assert not barrier.is_alive()
        assert barrier_result == [{'ok': True}]
        assert accepted == [('/event', i) for i in range(20)] + [('/request', None)]
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        barrier.join(2)
    with client._outbox_condition:
        assert not client._outbox
        assert type(client._outbox) is namespace["_VNF_NATIVE_LIST_TYPE"]


def test_bridge_failure_fast_drain_does_not_shorten_barrier_timeout():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    observed_timeouts = []

    def record_failure(path, _data, timeout=2.0):
        if path == '/transport':
            return {'ok': True}
        observed_timeouts.append((path, timeout))
        return None if len(observed_timeouts) == 1 else {'ok': True}

    client._post = record_failure
    client._outbox_failure_streak = 1
    client._delivery_retry_delay = .01

    # Replaceable snapshots may fast-drain; story lines are now retained
    # barriers and must keep their full delivery budget.
    client._queue_post("/event", {"type": "game_state"}, timeout=2.0)
    client._queue_post(
        "/request", {"type": "choice_request"}, timeout=2.0, wait=True,
    )

    try:
        assert observed_timeouts[0] == ('/event', .25)
        assert 1.9 <= next(timeout for path, timeout in observed_timeouts if path == '/request') <= 2.0
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()


def test_bridge_barrier_expires_in_queue_without_late_submission():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(enabled=True))
    client.slot_id = 1
    first_started = threading.Event()
    release_first = threading.Event()
    sent = []

    def blocked_post(path, data, timeout=2.0):
        sent.append((path, data.get("type")))
        if data.get("type") == "narration":
            first_started.set()
            release_first.wait(1.0)
        return {"ok": True}

    client._post = blocked_post
    client._queue_post("/event", {"type": "narration"})
    assert first_started.wait(1.0)

    started = time.time()
    result = client._queue_post(
        "/inventory", {"type": "inventory"}, timeout=0.05, wait=True,
    )
    elapsed = time.time() - started
    with client._outbox_condition:
        assert not any(
            item["path"] == "/inventory" for item in client._outbox
        )
    release_first.set()
    assert client._queue_post(
        "/reset", {"type": "probe"}, timeout=1.0, wait=True,
    ) == {"ok": True}

    assert result is None
    assert elapsed < 0.5
    assert sent == [("/event", "narration"), ("/reset", "probe")]


def test_menu_teardown_cancels_current_replacement_request_id():
    from test_autoskip_handover import pipeline

    p = pipeline()
    p.ns["vnf_player"].auto_skip_single_choice = False
    cancelled = []
    p.ns["_vnf_client"].cancel_request_retry = cancelled.append
    # The visibility filter updates the same mutable handle retained by the
    # wrapper. Its separate contract tests verify the complete rebase.
    visibility = function_node(parse_shim_python(), "_vnf_periodic_vis_check")
    assert any(isinstance(node, ast.Assign)
               and any(ast.unparse(target) == "pending['wrapper_req'][0]"
                       for target in node.targets)
               and isinstance(node.value, ast.Name) and node.value.id == "_new_rid"
               for node in ast.walk(visibility))

    def native(items):
        context = p.ns["_vnf_current_menu_context"][0]
        p.bridge.pending_request = None
        p.ns["_vnf_cmd_resync"]("resync", {})
        replacement = context["req_id"]
        assert replacement == "request-2"
        context["wrapper_req"][0] = replacement
        cancelled[:] = []  # Observe teardown, not resync admission.
        return 0

    assert p.run(native) == 0
    assert "request-2" in cancelled and "request-1" not in cancelled
    endings = [event for event in p.events
               if event["type"] in ("choice_resolved", "choice_withdrawn")]
    assert [(event["type"], event["request_id"]) for event in endings] == [
        ("choice_resolved", "request-2")]


def test_resolution_expired_behind_request_is_retried_in_order():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    elapsed = [100.0]
    logs = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_elapsed_time": lambda: elapsed[0],
        "_vnf_log": logs.append,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    sent = []
    request_entered = threading.Event()
    release_request = threading.Event()
    resolution_completed = threading.Event()
    caller_done = threading.Event()
    caller_errors = []

    def held_request(path, data, timeout=2.0):
        if data.get("type") == "input_request":
            request_entered.set()
            assert release_request.wait(5), "Request release was not signalled"
        sent.append((path, data.get("type"), data.get("request_id")))
        if data.get("type") == "input_resolved":
            resolution_completed.set()
        return {"ok": True}

    client._post = held_request
    original_queue_post = client._queue_post

    def short_deadline(path, data, timeout=2.0, wait=False, **kwargs):
        return original_queue_post(
            path, data, timeout=0.05, wait=wait, **kwargs)

    client._queue_post = short_deadline
    caller = None
    try:
        request_id = client.push_request(
            "input_request", prompt="Name", default="")
        assert request_entered.wait(2), logs

        def resolve():
            try:
                client.push_event_sync({
                    "type": "input_resolved", "request_id": request_id,
                })
            except BaseException as error:
                caller_errors.append(error)
            finally:
                caller_done.set()

        # Engine-thread publication is deliberately nonblocking. A background
        # caller exercises the synchronous deadline without blocking the engine.
        caller = threading.Thread(target=resolve)
        caller.start()
        assert caller_done.wait(2), logs
        assert not caller_errors
        with client._outbox_condition:
            retained = list(client._critical_event_items.values())
            resolution = next(item for item in retained
                              if item['data'].get('type') == 'input_resolved')
            assert resolution['wait'] is True and not resolution['started']
            assert resolution in client._outbox and not resolution['done'].is_set()
            assert sent == []
            elapsed[0] = resolution['deadline'] + 1.0
            assert namespace['_vnf_clock']() > resolution['deadline']

        # A caller's expired wait cannot discard its retained lifecycle event.
        release_request.set()
        assert resolution_completed.wait(2), logs
        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: not client._critical_event_items, timeout=2), logs
            assert client._critical_event_items == {}
        assert sent == [
            ("/request", "input_request", None),
            ("/event", "input_resolved", request_id),
        ]
    finally:
        release_request.set()
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        workers = [client._outbox_worker_thread, client._screenshot_worker_thread]
        if caller is not None:
            workers.append(caller)
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive()


@pytest.mark.parametrize(
    "delivery_mode", ["not_accepted", "accepted"])
def test_critical_event_retries_in_place_before_later_story_output(
    delivery_mode,
):
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [{"name": "set"}],
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()
    attempts = []
    narration_published = threading.Event()

    def publish(path, event, _timeout=2.0):
        attempts.append(dict(event))
        if len(attempts) == 1:
            if delivery_mode != "not_accepted":
                state.push_event(dict(event))
            return None
        sequence = state.push_event(dict(event))
        if event["type"] == "narration":
            narration_published.set()
        return {"ok": True, "event_counter": sequence}

    try:
        client._post = publish
        client.push_event_sync({
            "type": "command_result",
            "command": "set",
            "nonce": "set-1",
            "success": True,
        })
        client.push_event({"type": "narration", "text": "After set."})

        # A host clock correction must not shorten the delivery budget.
        deadline = time.monotonic() + 3.0
        while ((client._critical_event_items or len(attempts) < 3
                or not narration_published.is_set())
               and time.monotonic() < deadline):
            time.sleep(0.01)

        assert [event["type"] for event in attempts] == [
            "command_result", "command_result", "narration",
        ]
        assert attempts[0]["_source_id"] == attempts[1]["_source_id"]
        assert attempts[0]["_source_seq"] == attempts[1]["_source_seq"]
        assert [event["type"] for event in state.transcript] == [
            "command_result", "narration",
        ]
        assert client._critical_event_items == {}
        assert restarts == [True]
    finally:
        client._closed = True
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        workers = (client._outbox_worker_thread, client._screenshot_worker_thread)
        for worker in workers:
            worker.join(2)
        assert all(not worker.is_alive() for worker in workers)


def test_successful_critical_event_does_not_restart_without_pending_command():
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [None],
        "_vnf_is_renpy6": False,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    following_observation = threading.Event()
    def publish(_path, event, timeout=2.0):
        if event.get('type') == 'game_state':
            following_observation.set()
        return {"ok": True}
    client._post = publish

    client.push_event_sync({
        "type": "command_result",
        "command": "set",
        "nonce": "set-1",
        "success": True,
    })

    client.push_event({'type': 'game_state', 'interactions': []})
    # Map retirement happens before the worker's restart check. The following
    # ordered item proves it has passed that check before the negative assertion.
    assert following_observation.wait(2.0)
    assert client._critical_event_items == {}
    assert restarts == []


@pytest.mark.parametrize("status", [403, 409])
def test_terminal_critical_event_rejection_suspends_without_unblocking(status):
    import threading
    import time
    import types
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    restarts = []
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_pending_command_box": [{"name": "set"}],
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "renpy": types.SimpleNamespace(
            exports=types.SimpleNamespace(
                restart_interaction=lambda: restarts.append(True))),
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    suspended = threading.Event()
    def reject(path, *_args, **_kwargs):
        if path == "/transport":
            suspended.set()
        return {"_vnf_delivery_rejected": True, "status": status}
    client._post = reject

    try:
        client.push_event_sync({
            "type": "command_result", "command": "set",
            "nonce": "set-rejected", "success": True,
        })
        # The first rejected attempt releases the synchronous caller before
        # the worker publishes its suspension. Wait for that publication,
        # not for a scheduler-dependent immediate read of the shared field.
        assert suspended.wait(5), "rejected receipt never published its suspension"
        assert client._critical_event_items
        assert client._transport_suspension["retryable"] is False
        assert restarts == []
    finally:
        client._closed = True
        with client._outbox_condition:
            client._outbox_condition.notify_all()
        client._outbox_worker_thread.join(5)
        assert not client._outbox_worker_thread.is_alive()


def test_critical_event_acceptance_unknown_is_retained_deterministically():
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()
    first_started = threading.Event()
    release_first = threading.Event()
    attempts = []

    def publish(_path, event, _timeout=2.0):
        attempts.append(dict(event))
        if len(attempts) == 1:
            state.push_event(dict(event))
            first_started.set()
            release_first.wait(2.0)
            return None
        sequence = state.push_event(dict(event))
        return {"ok": True, "event_counter": sequence}

    client._post = publish
    event = {
        "type": "command_result",
        "command": "advance",
        "nonce": "advance-1",
        "success": True,
    }
    result = []

    def submit():
        result.append(client._queue_post(
            "/event", event, timeout=0.01, wait=True))

    submitter = threading.Thread(target=submit)
    submitter.start()
    assert first_started.wait(1.0)
    submitter.join(1.0)
    assert not submitter.is_alive()
    assert result[0][0] is client.POST_ACCEPTANCE_UNKNOWN

    release_first.set()
    deadline = time.time() + 2.0
    while client._critical_event_items and time.time() < deadline:
        time.sleep(0.01)

    assert len(attempts) == 2
    assert attempts[0]["_source_seq"] == attempts[1]["_source_seq"]
    assert len(state.transcript) == 1
    assert client._critical_event_items == {}


def test_critical_retry_uses_fresh_timeout_after_caller_budget_expires():
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    now = [100.0]
    namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
        "_vnf_elapsed_time": lambda: now[0],
    }
    exec_shim_nodes([client_node], namespace)
    client = namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    critical_timeouts = []
    narration_started = threading.Event()
    release_narration = threading.Event()

    def publish(path, event, timeout=2.0):
        if path == "/event" and event.get("type") == "narration":
            narration_started.set()
            assert release_narration.wait(5.0)
        elif path == "/event" and event.get("type") == "command_result":
            critical_timeouts.append(timeout)
            if len(critical_timeouts) == 1:
                # The failed first attempt consumes the remaining caller budget.
                now[0] = 102.25
                return None
        return {"ok": True}

    client._post = publish
    # The engine thread only queues. A background caller still owns a bounded
    # synchronous budget, which must not shorten later retained retries.
    caller = threading.Thread(target=client.push_event_sync, args=({
        "type": "command_result",
        "command": "advance",
        "nonce": "advance-1",
        "success": True,
    },))
    try:
        client.push_event({"type": "narration", "text": "Before."})
        assert narration_started.wait(5.0)
        caller.start()
        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: bool(client._critical_event_items), timeout=5.0)
            item = next(iter(client._critical_event_items.values()))
            assert item["wait"] and not item["started"]
            assert item["deadline"] == 102.0
            # Advance only after the synchronous receipt is actually queued.
            now[0] = 101.75
        release_narration.set()
        caller.join(5.0)
        assert not caller.is_alive()

        with client._outbox_condition:
            assert client._outbox_condition.wait_for(
                lambda: not client._critical_event_items, timeout=5.0)

        # Transport-health POSTs are not receipt delivery attempts.
        assert critical_timeouts == pytest.approx([0.25, 2.0])
        assert now[0] > item["deadline"]
        assert client._critical_event_items == {}
    finally:
        client._closed = True
        release_narration.set()
        for condition in (client._outbox_condition, client._screenshot_outbox_condition):
            with condition:
                condition.notify_all()
        for worker in (caller, client._outbox_worker_thread, client._screenshot_worker_thread):
            if worker.ident is not None:
                worker.join(5.0)
                assert not worker.is_alive()


def test_shim_forwards_nonce_to_all_command_results():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert 'and cmd_name in ("set", "get_defaults")' not in source
    # One push wrapper routes a handler's own receipt through the one
    # receipt path.
    assert "def _command_push(fallback)" in source
    assert '_event.get("type") == "command_result"' in source
    assert '_event.get("command") == cmd_name' in source
    assert "return _vnf_publish_command_result(_cmd_nonce, _event, deliver)" in source
    assert "_vnf_publish_command_result(_cmd_nonce, _handler_result)" in source
    assert source.count("_vnf_publish_command_result(_cmd_nonce, _event)") >= 2
    assert "finally:" in source
    assert "_vnf_client.push_event = _old_push_event" in source
    assert "_vnf_client.push_event_sync = _old_push_event_sync" in source


def test_critical_outbox_state_is_native_and_pauses_command_consumption():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()

    assert "self._outbox = _VNF_NATIVE_LIST_TYPE()" in source
    assert "self._critical_event_items = _VNF_NATIVE_DICT_TYPE()" in source
    assert "item = _VNF_NATIVE_DICT_TYPE({" in source
    assert "result = _VNF_NATIVE_LIST_TYPE((None,))" in source
    assert "self._delivery_attempt_limit = 4" in source
    assert 'resume_pending_command = (policy["blocks_commands"]' in source
    assert "and not self._critical_event_items)" in source
    poller_screen = source[
        source.index("screen vnf_command_poller():"):
        source.index("screen vnf_player_debug():")
    ]
    assert "not _vnf_client.has_pending_critical_events()" in poller_screen
    for function_name in (
        "_vnf_command_poll_worker",
        "_vnf_periodic_check_pending_command",
        "_vnf_interact_execute_command",
        "_vnf_6x_poll_and_execute",
    ):
        function_source = ast.unparse(function_node(module, function_name))
        assert "has_pending_critical_events" in function_source


def test_pending_command_is_not_executed_across_critical_barrier():
    pending = {"name": "set", "args": {}, "nonce": "set-2"}
    calls = []
    client = types.SimpleNamespace(
        has_pending_critical_events=lambda: True,
    )
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [pending],
        "_vnf_client": client,
        "_vnf_command_handlers": {
            "set": lambda _name, _args: calls.append(True),
        },
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    assert ns["_vnf_pending_command_box"][0] is pending
    assert calls == []


def test_shim_save_load_emit_matching_command_results_without_fake_quick_aliases():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert '_vnf_add_command_handler("quicksave", _vnf_cmd_save)' not in source
    assert '_vnf_add_command_handler("quickload", _vnf_cmd_load)' not in source
    save = function_node(parse_shim_python(), "_vnf_cmd_save")
    receipts = [node for node in ast.walk(save)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_vnf_receipt"]
    fields = [{kw.arg: ast.unparse(kw.value) for kw in call.keywords}
              for call in receipts]
    assert fields and all(row["command"] == "cmd_name" for row in fields)
    successes = [row for row in fields if row.get("success") == "True"]
    assert len(successes) == 1
    assert successes[0]["slot"] == "slot"


def test_shim_load_resets_only_after_load_success_signal():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_cmd_load(")
    end = source.index("\n    def _vnf_cmd_rollback(", start)
    load_source = source[start:end]

    call_pos = load_source.index("            _load_fn(slot)")
    control_pos = load_source.index("        except BaseException as _load_e:")
    success_pos = load_source.index(
        "            if _vnf_is_load_success_exception(_load_e):")
    failure_pos = load_source.index(
        "            if not isinstance(_load_e, Exception):")
    reset_call = load_source.index("                _observe_load_transfer(_load_e)")
    assert call_pos < control_pos < success_pos < reset_call < failure_pos
    # The bookkeeping helper lives in a separate frame to preserve Python 2's
    # native traceback. Its definition is not an early reset invocation.
    load = function_node(parse_shim_python(), "_vnf_cmd_load")
    native_try = next(node for node in ast.walk(load) if isinstance(node, ast.Try)
                      and any(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                              and isinstance(stmt.value.func, ast.Name)
                              and stmt.value.func.id == "_load_fn" for stmt in node.body))
    declined = "\n".join(ast.unparse(node) for node in native_try.orelse)
    assert "_observe_load_transfer" not in declined
    assert "_vnf_reset_after_load_transfer" not in declined
    assert "_vnf_after_load_callback()" not in declined
    assert "success=False" in declined


def test_native_load_and_rollback_emit_resume_events():
    module = parse_shim_python()
    after_load = function_node(module, "_vnf_after_load_callback")
    observe_rollback = function_node(module, "_vnf_observe_rollback_resume")
    rollback = function_node(module, "_vnf_rollback_resume_interact_callback")
    finish_rollback = function_node(module, "_vnf_finish_rollback_resume")

    after_load_source = ast.unparse(after_load)
    observe_rollback_source = ast.unparse(observe_rollback)
    rollback_source = ast.unparse(rollback)
    finish_source = ast.unparse(finish_rollback)
    assert "game_resumed" in after_load_source and "load" in after_load_source
    assert "_vnf_engine_entry(_vnf_observe_rollback_resume)" in rollback_source
    assert "_vnf_finish_rollback_resume()" in observe_rollback_source
    assert "game_resumed" in finish_source and "rollback" in finish_source


class _FakeRewindExports:
    def __init__(self, can_rollback_value):
        self._can_rollback_value = can_rollback_value

    def can_rollback(self):
        return self._can_rollback_value


class _FakeRewindGame:
    def __init__(self, context_rollback):
        self._context = types.SimpleNamespace(rollback=context_rollback)

    def context(self):
        return self._context


class _FakeRewindRenpy:
    """Stubs only the can_rollback() signals _vnf_cmd_rewind consults.

    ``rollback_enabled``/``context_rollback`` mirror the two SDK eras
    exercised by real games: 7.5.2's ``can_rollback()`` only checks
    ``config.rollback_enabled`` + the rollback log, while 8.x additionally
    checks ``store._rollback`` and ``context().rollback`` first.
    """

    def __init__(
        self,
        can_rollback_value,
        rollback_enabled=True,
        store_rollback=True,
        context_rollback=True,
    ):
        self.exports = _FakeRewindExports(can_rollback_value)
        self.config = types.SimpleNamespace(rollback_enabled=rollback_enabled,
                                            layers=['screens'], top_layers=[])
        self.exports.scene_lists = lambda: types.SimpleNamespace(layers={'screens': []})
        self.store = types.SimpleNamespace(_rollback=store_rollback)
        self.game = _FakeRewindGame(context_rollback)


class _FakeRollbackAction:
    """Stand-in for the common00 ``Rollback`` screen action."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class _RewindRecordingClient:
    def __init__(self):
        self.events = []

    def push_event(self, event):
        self.events.append(event)


def _load_rewind_namespace(fake_renpy, is_legacy):
    client = _RewindRecordingClient()
    namespace = {
        "_vnf_is_legacy": is_legacy,
        "renpy": fake_renpy,
        "_vnf_client": client,
        "_vnf_text": lambda value: str(value),
        "Rollback": _FakeRollbackAction,
        "_vnf_native_action_queue": None,
    }
    ns = load_shim_functions(
        "_vnf_cmd_rewind", "_vnf_rewind_refusal_reason",
        namespace=namespace,
    )
    return ns, client


def test_rewind_queues_rollback_when_checkpoint_available_on_renpy75():
    fake_renpy = _FakeRewindRenpy(can_rollback_value=True, rollback_enabled=True)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert client.events == []  # No completion before the queued native call.
    assert isinstance(ns["_vnf_native_action_queue"], _FakeRollbackAction)


def test_rewind_refusal_names_game_disabled_reason():
    # e.g. an adapter game's options.rpy sets config.rollback_enabled = False
    # game-wide; can_rollback() is False from the very first interaction,
    # not just after a specific choice.
    fake_renpy = _FakeRewindRenpy(can_rollback_value=False, rollback_enabled=False)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "rollback_disabled_by_game"
    assert event["error"] == "Rewind is disabled by the game. Use load() on a save to go back, or continue."
    assert ns["_vnf_native_action_queue"] is None


def test_rewind_refusal_names_context_blocked_reason_on_renpy8():
    # A called screen / nested interaction (renpy.game.context().rollback
    # False) only gates can_rollback() on the 8.x export -- not on 7.x/6.x.
    fake_renpy = _FakeRewindRenpy(
        can_rollback_value=False,
        rollback_enabled=True,
        store_rollback=True,
        context_rollback=False,
    )
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=False)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "context_blocks_rollback"
    assert "called screen" in event["error"]


def test_rewind_refusal_names_no_checkpoint_reason_on_legacy():
    # rollback is enabled and no game-side gate applies -- can_rollback()
    # is False only because the rollback log has no checkpoint yet.
    fake_renpy = _FakeRewindRenpy(can_rollback_value=False, rollback_enabled=True)
    ns, client = _load_rewind_namespace(fake_renpy, is_legacy=True)

    ns["_vnf_cmd_rewind"]("rewind", {})

    assert len(client.events) == 1
    event = client.events[0]
    assert event["success"] is False
    assert event["reason"] == "no_checkpoint_yet"


def test_shim_load_preserves_state_on_failure_and_resets_on_success():
    class LoadSucceeded(Exception):
        pass

    class FakeClient:
        def __init__(self):
            self.events = []
            self.reset_count = 0

        def push_event_sync(self, event):
            self.events.append(event)

        def reset_bridge(self, **kw):
            self.reset_count += 1

    class FakeAutoskip:
        def __init__(self):
            self.reset_count = 0

        def reset(self):
            self.reset_count += 1

    client = FakeClient()
    autoskip = FakeAutoskip()
    active_clear_count = [0]
    deferred_choice = ["pending-choice"]
    pending_vis_check = ["pending-visibility"]
    load_behavior = [RuntimeError("corrupt save")]

    def fake_load(_slot):
        raise load_behavior[0]

    namespace = load_shim_functions(
        "_vnf_cmd_load", "_vnf_new_restore",
        namespace={
            "uuid": __import__("uuid"),
            "_VNF_CONTROL_EXCEPTIONS": (LoadSucceeded,),
            "_vnf_is_load_success_exception": (
                lambda exc: isinstance(exc, LoadSucceeded)),
            "_vnf_autoskip": autoskip,
            "_vnf_clear_active_request": lambda: active_clear_count.__setitem__(
                0, active_clear_count[0] + 1),
            "_vnf_client": client,
            "_vnf_deferred_choice": deferred_choice,
            "_vnf_log": lambda _message: None,
            "_vnf_pending_vis_check": pending_vis_check,
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(_in_replay=False),
                exports=types.SimpleNamespace(load=fake_load),
                loadsave=types.SimpleNamespace(list_slots=lambda: ["1-1"]),
            ),
        },
    )
    cmd_load = namespace["_vnf_cmd_load"]

    cmd_load("load", {"slot": "1"})

    assert active_clear_count == [0]
    assert autoskip.reset_count == 0
    assert client.reset_count == 0
    assert deferred_choice == ["pending-choice"]
    assert pending_vis_check == ["pending-visibility"]
    assert client.events[-1]["success"] is False
    assert client.events[-1]["error"] == "corrupt save"

    load_behavior[0] = LoadSucceeded()
    with pytest.raises(LoadSucceeded):
        cmd_load("load", {"slot": "1"})

    assert active_clear_count == [1]
    assert autoskip.reset_count == 1
    assert client.reset_count == 1
    assert deferred_choice == [None]
    assert pending_vis_check == [None]
    # The transfer resets stale presentation, but only after_load can certify
    # application. No success is emitted from the exception alone.
    assert len(client.events) == 1 and client.events[0]["success"] is False
    attempt = namespace["_vnf_runtime"]._vnf_load_attempt
    assert attempt["receipt"]["execution_pending"] is True
    assert attempt["receipt"]["slot"] == "1-1"
    assert attempt["restore"] is namespace["_vnf_runtime"]._vnf_restore


def test_shim_transform_pipelines_log_failures_and_preserve_control_flow():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    for fn_name, log_text in (
        ("_vnf_apply_screen_transforms", "Screen transform error in"),
        ("_vnf_apply_action_transforms", "Action transform error in"),
    ):
        start = source.index("    def {}(".format(fn_name))
        end = source.index("\n    def ", start + 8)
        fn_source = source[start:end]
        assert "except _VNF_CONTROL_EXCEPTIONS:\n                raise" in fn_source
        if fn_name == "_vnf_apply_action_transforms":
            assert "if vnf_player.debug:" in fn_source
        assert log_text in fn_source
        assert "_vnf_tb_module.format_exc()" in fn_source


def test_shim_profiles_support_text_dialogue_advance_mode():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert 'self.dialogue_advance_mode = "auto"' in source
    assert "self.text_cps = 0" in source
    assert "self.post_reveal_hold = 0.0" in source
    assert "def _vnf_effective_dialogue_advance_mode" in source
    assert "def _vnf_apply_text_cps_preference" in source
    assert '_vnf_pref_claim("text_speed", "text_cps", int(vnf_player.text_cps), 10, reassert=explicit)' in source
    assert "renpy.game.preferences.text_cps =" not in source
    assert 'elif key == "fast_forward":' in source
    assert "_reveal_time + vnf_player.post_reveal_hold" in source
    assert "_read_time + vnf_player.auto_advance_delay" in source


def test_save_slot_redirect_has_logger_before_init_call():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    log_pos = source.index("def _vnf_log(msg):")
    apply_pos = source.index("def _vnf_apply_save_slot(slot_name):")
    init_call_pos = source.index("_vnf_apply_save_slot(vnf_player.save_slot)")

    assert log_pos < apply_pos < init_call_pos


def test_act_command_handler_keeps_observation_metadata_in_runtime():
    module = parse_shim_python()
    fn = function_node(module, "_vnf_cmd_act")
    button = function_node(module, "_vnf_cmd_act_button")  # The act's button click.

    names = {
        "_vnf_button_observation_start",
        "_vnf_button_observation_focus_applied",
    }
    assert not (names & (global_names(fn) | global_names(button)))
    assert names <= {node.attr for node in ast.walk(button) if isinstance(node, ast.Attribute)
                     and isinstance(node.value, ast.Name) and node.value.id == "_vnf_runtime"}


def test_button_observation_queues_native_action_and_pending_click():
    module = parse_shim_python()
    fn = function_node(module, "_vnf_execute_button_observation")

    assert "_vnf_pending_click" not in assigned_names(fn)
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "_vnf_queue_native_click"]
    assert len(calls) == 1  # An observation fault refuses; it must not execute a fallback.
    writer = function_node(module, "_vnf_queue_native_click")
    assert "_vnf_pending_click" not in global_names(writer)
    assert "_vnf_pending_click" not in assigned_names(writer)
    assert {node.attr for node in ast.walk(writer) if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)} == {
                "_vnf_native_action_queue", "_vnf_pending_click_action", "_vnf_pending_click"}


def test_nvl_scroll_tracks_rebuilt_adjustment_with_same_geometry():
    """A Ren'Py interaction restart must not strand choice observation."""
    class Adjustment:
        def __init__(self, value):
            self.range = 600
            self.page = 300
            self.value = value

        def change(self, value):
            self.value = value

    old_adjustment = Adjustment(120)
    live_adjustment = Adjustment(600)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=None,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_auto_scroll_tick",
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(
                nvl_auto_scroll=True,
                nvl_auto_scroll_delay=0.0,
                nvl_auto_scroll_speed=100.0,
                reading_cps=0.0,
            ),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(
                    restart_interaction=lambda: None,
                ),
            ),
        },
    )

    ns["_vnf_nvl_auto_scroll_tick"]()

    assert scroll.adj is live_adjustment
    assert scroll.done_time == 12.0
    now[0] = 14.1
    assert ns["_vnf_nvl_scroll_in_progress"]() is False


def test_nvl_scroll_rebuilt_before_bottom_clears_prior_settle_time():
    class Adjustment:
        def __init__(self, value):
            self.range = 600
            self.page = 300
            self.value = value

        def change(self, value):
            self.value = value

    old_adjustment = Adjustment(600)
    live_adjustment = Adjustment(120)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=11.0,
    )
    ns = load_shim_functions(
        "_vnf_nvl_auto_scroll_tick",
        namespace={
            "vnf_player": types.SimpleNamespace(
                nvl_auto_scroll=True,
                nvl_auto_scroll_delay=10.0,
                nvl_auto_scroll_speed=100.0,
                reading_cps=0.0,
            ),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: 12.0),
            "renpy": types.SimpleNamespace(
                exports=types.SimpleNamespace(
                    restart_interaction=lambda: None,
                ),
            ),
        },
    )

    ns["_vnf_nvl_auto_scroll_tick"]()

    assert scroll.adj is live_adjustment
    assert scroll.done_time is None


def test_nvl_scroll_bottom_observed_outside_tick_starts_grace_period():
    adjustment = types.SimpleNamespace(range=600, page=300, value=600)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=None,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(nvl_auto_scroll=True),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
        },
    )

    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time == 12.0
    now[0] = 14.1
    assert ns["_vnf_nvl_scroll_in_progress"]() is False


def test_nvl_scroll_gate_rebuild_before_bottom_restarts_settle_time():
    old_adjustment = types.SimpleNamespace(range=600, page=300, value=600)
    live_adjustment = types.SimpleNamespace(range=600, page=300, value=120)
    scroll = types.SimpleNamespace(
        start_time=10.0,
        adj=old_adjustment,
        content_hash=hash((600, 300)),
        scroll_range=600,
        done_time=9.0,
    )
    now = [12.0]
    ns = load_shim_functions(
        "_vnf_nvl_scroll_in_progress",
        namespace={
            "vnf_player": types.SimpleNamespace(nvl_auto_scroll=True),
            "_vnf_scroll": scroll,
            "_vnf_find_nvl_viewport_adj": lambda: live_adjustment,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
        },
    )

    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time is None
    live_adjustment.value = 600
    assert ns["_vnf_nvl_scroll_in_progress"]() is True
    assert scroll.done_time == 12.0


def test_choice_observation_has_progress_lease_and_hard_deadline():
    now = [15.0]
    finished = []
    events = []
    request = types.SimpleNamespace(
        obs_start=1.0,
        obs_target=1,
        obs_deadline=20.0,
        obs_last_progress=1.0,
        external_mode=False,
        is_input=False,
        focus_applied=True,
        scroll_correction=True,
        choice_scrolled=False,
        choice_len=1,
    )
    ns = load_shim_functions(
        "_vnf_execute_observation",
        namespace={
            "vnf_player": types.SimpleNamespace(
                enabled=True,
                choice_delay_speed_scroll=0.0,
                choice_delay_offset_scroll=0.0,
                choice_delay_speed_no_scroll=0.0,
                choice_delay_offset_no_scroll=0.0,
            ),
            "_vnf_request": request,
            "_vnf_nvl_scroll_in_progress": lambda: True,
            "_vnf_finish_observation": lambda: finished.append(True),
            "_vnf_highlight_choice": lambda _target: True,
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_log": lambda _message: None,
            "_vnf_time": types.SimpleNamespace(time=lambda: now[0]),
            "_vnf_elapsed_time": lambda: now[0],
            "time": types.SimpleNamespace(time=lambda: now[0]),
            "renpy": types.SimpleNamespace(),
            "_vnf_EndInteraction": type("EndInteraction", (Exception,), {}),
            "_VNF_CONTROL_EXCEPTIONS": (),
        },
    )

    ns["_vnf_current_menu_context"][0] = {}
    install_fixture_menu_owner(ns)
    ns["_vnf_execute_observation"]()
    assert finished == []
    assert events[-1]["type"] == "observation_progress"
    assert events[-1]["phase"] == "nvl_scroll"

    now[0] = 20.0
    ns["_vnf_execute_observation"]()
    assert finished == [True]


def test_choice_observation_deadline_stays_inside_bridge_idle_budget():
    request = types.SimpleNamespace()
    ns = load_shim_functions(
        "_vnf_begin_observation",
        namespace={
            "vnf_player": types.SimpleNamespace(action_timeout=900.0),
            "_vnf_request": request,
            "_VNFRequestState": types.SimpleNamespace(OBSERVING="observing"),
            "_vnf_time": types.SimpleNamespace(time=lambda: 100.0),
            "_vnf_elapsed_time": lambda: 100.0,
        },
    )

    duration = ns["_vnf_begin_observation"](3)

    assert duration == 90.0
    assert request.obs_deadline == 190.0
    assert request.obs_target == 3
    assert request.state == "observing"

    vnf_player = ns["vnf_player"]
    vnf_player.action_timeout = object()
    assert ns["_vnf_begin_observation"](4) == 90.0


def test_act_button_observation_skips_main_menu_context():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    assert 'not getattr(renpy.store, "main_menu", False)' in source
    assert 'matched_screen not in ("menu", "main_menu")' in source


def test_direct_choice_observation_delay_is_numeric_for_cli_consumers():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    start = source.index("def _vnf_cmd_act")
    end = source.index("def _vnf_cmd_screenshot", start)
    body = source[start:end]

    assert 'type="observation_started"' in body
    assert "delay=0.0" in body
    assert "delay=None" not in body


def _exact_button_shim_interactions():
    """A reconstructed recorded surface: a KIT button alongside a story
    choice whose label happens to contain the substring "kit"."""
    return [
        {"id": "1", "source": "choice", "index": 1,
         "display_label": (
             "The signal analysis toolkit - pull the waveform apart "
             "layer by layer.")},
        {"id": "2", "source": "choice", "index": 2,
         "display_label": (
             "The spacetime equations - if this is temporal, there "
             "must be a mechanism.")},
        {"id": "3", "source": "choice", "index": 3,
         "display_label": "ARIA's source logs - whatever this is, it "
                           "came through our hardware."},
        {"id": "hud:KIT", "source": "button", "index": 4,
         "display_label": "KIT"},
    ]


@pytest.mark.parametrize("target", ["KIT", "LOG", "The"])
def test_act_resolver_short_absent_control_does_not_select_story(target):
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions()[:3])
    assert ns["_vnf_resolve_act_interaction"]({"label": target}) == (None, None)


def test_act_resolver_exact_button_wins_over_fuzzy_toolkit_choice():
    """act(target="KIT") must resolve to the exact KIT button, never
    the story choice that merely contains "kit" as a substring."""
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"label": "KIT"})

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "hud:KIT"


def test_act_resolver_exact_story_choice_label_still_resolves():
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({
        "label": "ARIA's source logs - whatever this is, it came "
                 "through our hardware.",
    })

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "3"


def test_act_resolver_fuzzy_match_refuses_when_ambiguous():
    """Without an exact hit, a fuzzy target must land on exactly one
    interaction or refuse -- never guess among several."""
    interactions = [
        {"id": "map:HABITAT", "source": "button", "index": 1,
         "display_label": "HABITAT"},
        {"id": "map:HABITAT_LOG", "source": "button", "index": 2,
         "display_label": "HABITAT LOG"},
    ]
    ns = _load_resolve_act_interaction(interactions)

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"label": "habi"})

    assert matched is None
    assert ambiguous is not None
    assert {itr["id"] for itr in ambiguous} == {
        "map:HABITAT", "map:HABITAT_LOG",
    }


def test_act_resolver_exact_match_ties_across_categories_refuse():
    """A target that exactly matches BOTH a story choice and a button must
    refuse instead of silently preferring one category."""
    interactions = [
        {"id": "1", "source": "choice", "index": 1,
         "display_label": "Close the hatch."},
        {"id": "hud:close", "source": "button", "index": 2,
         "display_label": "Close the hatch."},
    ]
    ns = _load_resolve_act_interaction(interactions)

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({
        "label": "Close the hatch.",
    })

    assert matched is None
    assert ambiguous is not None
    assert {itr["source"] for itr in ambiguous} == {"choice", "button"}


def test_act_resolver_numeric_index_is_unambiguous():
    ns = _load_resolve_act_interaction(_exact_button_shim_interactions())

    matched, ambiguous = ns["_vnf_resolve_act_interaction"]({"index": 4})

    assert ambiguous is None
    assert matched is not None
    assert matched["id"] == "hud:KIT"


def test_act_command_pushes_candidate_list_on_ambiguous_target():
    """The command handler surfaces every candidate and never queues a
    click when the resolver comes back ambiguous."""
    events = []
    interactions = [
        {"id": "map:HABITAT", "source": "button", "index": 1,
         "display_label": "HABITAT"},
        {"id": "map:HABITAT_LOG", "source": "button", "index": 2,
         "display_label": "HABITAT LOG"},
    ]
    ns = load_shim_functions(
        "_vnf_cmd_act", "_vnf_resolve_act_interaction", "_vnf_act_candidate_desc",
        namespace={
            "_vnf_current_interactions": interactions,
            "_vnf_interaction_aliases": {},
            "_vnf_normalize_quotes": lambda s: s,
            "_vnf_text": lambda v, default=u"": v,
            "_vnf_client": types.SimpleNamespace(push_event=events.append),
            "_vnf_native_action_queue": None,
            "_vnf_pending_click": None,
            "_vnf_button_observation_start": None,
            "_vnf_button_observation_target": None,
            "_vnf_button_observation_focus_applied": None,
        },
    )

    ns["_vnf_cmd_act"]("act", {"label": "habi"})

    assert len(events) == 1
    result = events[0]
    assert result["success"] is False
    assert "matches more than one thing" in result["error"]
    assert "HABITAT" in result["error"]
    assert "HABITAT LOG" in result["error"]
    # Fail closed: nothing was queued to click.
    assert ns["_vnf_native_action_queue"] is None
    assert ns["_vnf_pending_click"] is None


def test_interaction_builder_uniquifies_duplicate_ids():
    ns = load_shim_functions("_vnf_build_interactions", namespace={
        "_vnf_normalize_quotes": lambda text: text})
    actions = [dict(source="button", label="Use", screen="inventory",
                    type="button", index=i) for i in (1, 2)]
    rows = ns["_vnf_build_interactions"](actions, set_global=False)
    assert [row["id"] for row in rows] == ["inventory:Use", "inventory:Use#2"]


def test_selected_state_survives_real_action_and_interaction_builders():
    ns = load_shim_functions(
        "_vnf_build_action_list", "_vnf_build_interactions", "_vnf_categorize_action",
        namespace={"_vnf_alias_providers": [], "_vnf_pipeline_shared": {}, "_VNF_SCREEN_CATEGORIES": {},
                   "_VNF_NAV_ACTIONS": frozenset(), "_VNF_QUICK_FILE_ACTIONS": frozenset(), "_VNF_FILE_SLOT_SCREENS": frozenset(), "_vnf_normalize_quotes": lambda x: x},
    )
    for selected in (False, True):
        actions, _ = ns["_vnf_build_action_list"]([], [{
            "label": "Mute All", "screen": "menu", "actions": ["Preference"],
            "is_selected": selected,
        }], [])
        interactions = ns["_vnf_build_interactions"](actions, set_global=False)
        assert actions[0]["is_selected"] is selected
        assert interactions[0]["is_selected"] is selected
        assert not interactions[0]["disabled"]
        menus, _ = ns["_vnf_build_action_list"]([], [{
            "label": "About", "screen": "menu", "actions": ["ShowMenu"],
            "is_selected": selected,
            "_action_obj": type("ShowMenu", (), {"get_selected": lambda self: selected})(),
        }], [])
        assert menus[0]["disabled"] is selected


def test_stock_menu_return_is_navigation_but_valued_return_stays_choice():
    ns = load_shim_functions("_vnf_categorize_action", namespace={
        "_VNF_SCREEN_CATEGORIES": {}, "_VNF_NAV_ACTIONS": frozenset(), "_VNF_QUICK_FILE_ACTIONS": frozenset(), "_VNF_FILE_SLOT_SCREENS": frozenset(),
    })
    action = {"source": "button", "screen": "menu", "actions": ["Return"],
              "action_strs": ["Return"]}
    assert ns["_vnf_categorize_action"](action) == "nav"
    assert ns["_vnf_categorize_action"](dict(action, action_strs=["Return value=yes"])) == "choice"
    assert ns["_vnf_categorize_action"](dict(action, screen="star_map_screen")) == "choice"


def test_focus_toggle_selection_is_sampled_and_changes_scrape_signature():
    scrape = function_node(parse_shim_python(), "_vnf_scrape_visible_screens")
    sample = next(node for node in ast.walk(scrape) if isinstance(node, ast.Assign)
                  and "_focus_selected" in assigned_names(node))
    signature = next(node for node in ast.walk(scrape) if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "btn_sigs" for t in node.targets))
    code = compile(ast.fix_missing_locations(ast.Module(body=[sample, signature], type_ignores=[])),
                   "<focus-selection>", "exec")
    results = []
    for selected in (False, True):
        ns = load_shim_functions("_vnf_button_is_selected", "_vnf_selection_drawn", "_vnf_style_selection_differs", "_vnf_selection_values_differ", "_vnf_prefix_image_name", "_vnf_prefix_resolution", "_vnf_drawn_selected_prefix", "_vnf_atl_handler_maps", "_vnf_engine_role_state", "_vnf_selection_atl_maps", "_vnf_atl_draws_selection", "_vnf_surface_screen_buttons", namespace={
            "_w": types.SimpleNamespace(action=["Preference"], is_selected=lambda: selected)})
        ns["_surface_buttons"] = ns["_vnf_surface_screen_buttons"]({
            "actions": [{"source": "button", "label": "Mute All", "actions": ["Preference"],
                         "is_selected": selected}], "interactions": []})
        exec(code, ns)
        assert ns["_focus_selected"] is selected
        results.append(ns["btn_sigs"])
    assert results[0] != results[1]
    assert '"is_selected": _focus_selected' in test_shim_static.SHIM.read_text(encoding="utf-8")


def test_wait_after_action_hint_flows_to_button_act_result():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_build_action_list")
    function_node(parse_shim_python(), "_vnf_build_interactions")
    function_node(parse_shim_python(), "_vnf_execute_pending_command")

    assert '"_wait_after_action"' in source
    assert 'interaction["wait_after_action"] = bool(a["_wait_after_action"])' in source
    assert 'wait_after_action=_itr_matched.get("wait_after_action")' in source


def test_story_navigation_commands_are_distinct_from_overlay_back():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()
    function_node(module, "_vnf_execute_pending_command")
    function_node(module, "_vnf_story_advance_block_reason")
    function_node(module, "_vnf_cmd_advance")
    function_node(module, "_vnf_cmd_rewind")
    function_node(module, "_vnf_cmd_replay")
    function_node(module, "_vnf_cmd_back")

    for alias, handler in (
        ("advance", "advance"), ("step", "advance"), ("next", "advance"),
        ("rewind", "rewind"), ("backward", "rewind"), ("story_back", "rewind"),
        ("replay", "replay"), ("forward", "replay"), ("story_forward", "replay"),
        ("back", "back"),
    ):
        assert (
            '_vnf_add_command_handler("{}", _vnf_cmd_{}, causal_boundary=True, capability="remote", builtin=True)'.format(
                alias, handler)
            in source
        )
    assert "_block_reason = _vnf_story_advance_block_reason()" in source
    assert 'u"A choice request is active; <use act()>."' in source
    assert 'u"An input request is active; <use input_text()>."' in source
    assert '_vnf_queue_native_command(cmd_name, cmd_args, Return(True), kind="advance")' in source
    rewind = function_node(parse_shim_python(), '_vnf_cmd_rewind')
    queued = [node for node in ast.walk(rewind) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == '_vnf_queue_native_command']
    assert len(queued) == 1
    assert any(kw.arg == 'kind' and isinstance(kw.value, ast.Constant)
               and kw.value.value == 'rollback' for kw in queued[0].keywords)
    # The queued action: a plain rewind's unforced Rollback, or the rollback to a choice.
    assert isinstance(queued[0].args[2], ast.Name) and queued[0].args[2].id == 'action'
    constructors = [node for node in ast.walk(rewind) if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name) and node.func.id == 'Rollback']
    assert len(constructors) == 1 and [(kw.arg, kw.value.value) for kw in constructors[0].keywords] == [('force', False)]
    assert '_vnf_queue_native_command(cmd_name, cmd_args, RollForward(), kind="rollforward")' in source


def test_manual_advance_refuses_during_pre_request_menu_window():
    ns = load_shim_functions(
        "_vnf_story_advance_block_reason",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "renpy": types.SimpleNamespace(
                store=types.SimpleNamespace(main_menu=False),
                exports=types.SimpleNamespace(get_screen=lambda _name: None),
            ),
            "_vnf_has_modal_overlay": lambda: False,
            "_vnf_request": types.SimpleNamespace(
                request_id=None, is_input=False),
            "_vnf_current_menu_context": [object()],
        },
    )

    install_fixture_menu_owner(ns)
    assert ns["_vnf_story_advance_block_reason"]() == dict(success=False, execution_applied=False,
        reason="choice_active", error="A choice/menu interaction is active; use act().")


def test_unavailable_roll_forward_is_not_exposed_as_an_action():
    renpy = types.SimpleNamespace(exports=types.SimpleNamespace(
        roll_forward_info=lambda: None))
    ns = load_shim_functions(
        "_vnf_action_transform_unavailable_roll_forward",
        namespace={"renpy": renpy},
    )
    actions = [
        {"label": "Forward", "actions": ["RollForward"]},
        {"label": "Preferences", "actions": ["ShowMenu"]},
    ]

    assert ns["_vnf_action_transform_unavailable_roll_forward"](
        actions, {}) == [actions[1]]

    renpy.exports.roll_forward_info = lambda: ("checkpoint",)
    assert ns["_vnf_action_transform_unavailable_roll_forward"](
        actions, {}) == actions


def test_auto_advance_on_uses_enable_helper_once():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_cmd_auto_advance_on")

    assert (
        source.count(
            '_vnf_add_command_handler("auto_advance_on", '
            '_vnf_cmd_auto_advance_on, causal_boundary=True, capability="remote", builtin=True)')
        == 1
    )
    assert "_vnf_enable_auto_advance()" in source


def test_command_results_declare_gameplay_causal_boundaries():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()
    function_node(module, "_vnf_add_command_handler")
    function_node(module, "_vnf_execute_pending_command")

    assert "_vnf_command_causal_boundaries = _VNF_NATIVE_DICT_TYPE()" in source
    assert '"causal_boundary"' in source
    assert "_vnf_command_causal_boundaries.get(" in source
    assert "cmd_name, False)" in source
    registrations = {
        n.args[0].value: {kw.arg: kw.value for kw in n.keywords}
        for n in ast.walk(module) if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name) and n.func.id == "_vnf_add_command_handler"
    }
    for command in (
        "auto_advance_on", "fast_forward_on", "inventory_modify",
        "stats_modify",
    ):
        assert registrations[command]["causal_boundary"].value is True
    for command in (
        "save", "screenshot", "inspect", "get_stats",
        "auto_advance_off", "fast_forward_off", "skip_toggle",
    ):
        assert "causal_boundary" not in registrations[command]
    function_node(module, "_vnf_cmd_skip_toggle")
    skip_source = source[
        source.index("    def _vnf_cmd_skip_toggle"):
        source.index("    def _vnf_cmd_auto_advance_on")
    ]
    assert 'kind="skip"' in skip_source


def test_command_failure_with_unprintable_exception_still_emits_result():
    class UnprintableError(Exception):
        def __str__(self):
            raise UnicodeEncodeError("ascii", "\u0110", 0, 1, "non-ascii")

    class RecordingClient:
        def __init__(self):
            self.events = []
            self.methods = []

        def push_event(self, event):
            self.methods.append("async")
            self.events.append(dict(event))

        def push_event_sync(self, event):
            self.methods.append("sync")
            self.events.append(dict(event))

        def has_pending_critical_events(self):
            return False

    def fail(_name, _args):
        raise UnprintableError()

    client = RecordingClient()
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [{
            "name": "explode", "args": {}, "nonce": "nonce-1",
        }],
        "_vnf_command_handlers": {"explode": fail},
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    admission, terminal = client.events
    assert admission == {
        "type": "command_result", "command": "explode", "nonce": "nonce-1",
        "success": True, "execution_pending": True, "status": "started",
        "retry_safe": False, "causal_boundary": False,
    }
    assert terminal == {
        "type": "command_result",
        "command": "explode",
        "success": False,
        "error": "unknown command failure",
        "nonce": "nonce-1",
        "execution_pending": False,
        "reason": "adapter_command_failed",
        "outcome_unconfirmed": True,
        "mutation_may_have_applied": True,
        "retry_safe": False,
        "causal_boundary": False,
    }
    assert client.methods == ["sync", "sync"]


def test_nonce_command_handler_async_result_is_promoted_to_sync_delivery():
    class RecordingClient:
        def __init__(self):
            self.events = []
            self.methods = []

        def push_event(self, event):
            self.methods.append("async")
            self.events.append(dict(event))

        def push_event_sync(self, event):
            self.methods.append("sync")
            self.events.append(dict(event))

        def has_pending_critical_events(self):
            return False

    client = RecordingClient()

    def succeed(name, _args):
        client.push_event({
            "type": "command_result",
            "command": name,
            "success": True,
        })

    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [{
            "name": "set", "args": {}, "nonce": "nonce-1",
        }],
        "_vnf_command_handlers": {"set": succeed},
        "_vnf_command_result_cache": {},
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": lambda _nonce, _event: None,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()

    assert client.methods == ["sync"]
    assert client.events == [{
        "type": "command_result",
        "command": "set",
        "success": True,
        "causal_boundary": False,
        "nonce": "nonce-1",
    }]


class _OutboxDrained(BaseException):
    """Raised where the ordered worker would idle: its outbox is empty."""


def drain_outbox_synchronously(client):
    """Run the client's ordered worker on this thread until it would idle.

    The fixture never starts the worker thread, so delivery does not depend on
    thread scheduling (a 2 s wait for the background worker once timed out
    on a loaded machine). A retry wait with an empty outbox also stops the
    drain, leaving the retained item visible to the caller's assertions.
    """
    condition = client._outbox_condition
    wait = condition.wait

    def wait_unless_idle(timeout=None):
        if not client._outbox:
            raise _OutboxDrained()
        return wait(timeout)
    condition.wait = wait_unless_idle
    try:
        client._outbox_worker()
    except _OutboxDrained:
        pass
    finally:
        condition.wait = wait


@pytest.mark.parametrize("first_receipt", ["pending", "delivered"])
def test_cached_command_replay_does_not_duplicate_bridge_receipt(first_receipt):
    import threading
    import time
    import uuid

    module = parse_shim_python()
    client_node = next(
        node for node in module.body
        if isinstance(node, ast.ClassDef) and node.name == "VNFBridgeClient"
    )
    client_namespace = {
        "os": __import__("os"),
        "threading": threading,
        "time": time,
        "uuid": uuid,
        "_vnf_log": lambda _message: None,
        "_vnf_event_hooks": [],
    }
    exec_shim_nodes([client_node], client_namespace)
    # Delivery is driven below on this thread; no worker thread runs.
    client_namespace["_vnf_thread"] = lambda *a, **kw: types.SimpleNamespace(
        daemon=True, start=lambda: None)
    client = client_namespace["VNFBridgeClient"](types.SimpleNamespace(
        enabled=True, debug=False))
    client.slot_id = 1
    state = GameState()

    def publish(_path, event, _timeout=2.0):
        sequence = state.push_event(dict(event))
        return {"ok": True, "event_counter": sequence}

    client._post = publish
    handler_calls = []

    def succeed(name, _args):
        handler_calls.append(name)
        client.push_event({
            "type": "command_result",
            "command": name,
            "success": True,
        })

    cache = {}

    def remember(nonce, event):
        cache[nonce] = dict(event)

    command = {"name": "set", "args": {}, "nonce": "nonce-1"}
    namespace = {
        "vnf_player": types.SimpleNamespace(enabled=True),
        "_vnf_pending_command_box": [dict(command)],
        "_vnf_command_handlers": {"set": succeed},
        "_vnf_command_result_cache": cache,
        "_vnf_command_causal_boundaries": {},
        "_vnf_client": client,
        "_vnf_log": lambda _message: None,
        "_vnf_remember_command_result": remember,
        "_VNF_CONTROL_EXCEPTIONS": (),
    }
    ns = load_shim_functions(
        "_vnf_execute_pending_command", namespace=namespace)

    ns["_vnf_execute_pending_command"]()
    if first_receipt == "delivered":
        drain_outbox_synchronously(client)
        assert not client._critical_event_items and len(state.transcript) == 1
    ns["_vnf_pending_command_box"][0] = dict(command)
    # Pending: the retained receipt is a barrier and the command waits.
    # Delivered: the cached receipt replays instead of re-running the handler.
    ns["_vnf_execute_pending_command"]()
    assert (ns["_vnf_pending_command_box"][0] is not None) is (first_receipt == "pending")

    drain_outbox_synchronously(client)
    assert not client._critical_event_items
    assert handler_calls == ["set"]
    assert len(state.transcript) == 1
    assert state.transcript[0]["type"] == "command_result"
    assert state.transcript[0]["nonce"] == "nonce-1"


def test_full_restart_diag_does_not_filter_native_arguments():
    fn = function_node(parse_shim_python(), "_vnf_diag_full_restart")
    assert fn.args.vararg.arg == "args" and fn.args.kwarg.arg == "kwargs"
    calls = [node for node in ast.walk(fn) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name)
             and node.func.id == "_vnf_orig_full_restart"]
    assert len(calls) == 1
    assert isinstance(calls[0].args[0], ast.Starred)
    assert calls[0].keywords[0].arg is None

