# -*- coding: utf-8 -*-
# =========================================================================
# Bridge Client
# =========================================================================

class VNFBridgeClient(_VNF_NATIVE_OBJECT_TYPE):
    """
    Handles HTTP communication with the Bridge Server.
    All network calls are wrapped so they never crash the game.
    """

    POST_ACCEPTANCE_UNKNOWN = object()

    # Logical delivery policies share one source-ordered worker: later
    # requests/load boundaries must not overtake earlier story. Retention,
    # retry and command gating are separate contracts, not one "critical" bit.
    DELIVERY_POLICIES = {
        "lifecycle": {"retry": "bounded", "rejection": "suspend", "budget": 64, "blocks_commands": True},
        "story": {"retry": "transient", "rejection": "diagnostic", "budget": 256, "blocks_commands": False},
        "diagnostic": {"retry": "transient", "rejection": "log", "budget": "one per contiguous gap", "blocks_commands": False},
        "observation": {"retry": "none", "rejection": "drop", "budget": 64, "blocks_commands": False},
        "screenshot": {"retry": "none", "rejection": "drop", "budget": 1, "blocks_commands": False},
    }
    DELIVERY_HEALTH_RETRY_SECONDS = 1.0
    DELIVERY_HEALTH_DEGRADED_SECONDS = 10.0
    LIFECYCLE_OCCURRENCES = ("game_started", "left_to_title", "process_exiting", "mod_loaded",
                             "ending")
    # user_choice and progress_change are one-time edges told in story
    # order: they retry in place with their original stamp, like a line.
    STORY_OCCURRENCES = ("dialogue", "narration", "notification", "screen_text", "auto_skipped",
                         "user_choice", "progress_change")
    SNAPSHOT_EVENTS = ("game_state", "screen_content")
    # State samples whose producers have already moved their baseline on.
    # A lost one is sent again, as its latest value, on the snapshot
    # republish path (one-time edges are STORY_OCCURRENCES instead).
    LATEST_VALUE_EVENTS = ("context", "inventory_update", "stats_update")
    DELIVERY_OUTCOMES = {
        "accepted": "done", "busy": "retry",
        "no_response": "retry_sequenced", "server_error": "fault_budget",
        "rejected": "reject",
    }

    def __init__(self, config):
        self._rejected_gap_count = 0
        self._delivery_health_last_report = None
        self._delivery_health_serial = 0
        self._cfg = config
        self._engine_thread = _vnf_threading_module.current_thread()
        self._closed = False
        self._retirement_cleanup_pending = False
        self._scene_texts = __import__("collections").OrderedDict()
        self._request_caption_texts = _VNF_NATIVE_SET_TYPE()
        self._lock = _vnf_threading_module.Lock()
        self.slot_id = None
        self.command_poll_timeout = 2.0
        # At most one admitted drag can need its terminal disable receipt.
        # This private item is not a remotely supplied transport option.
        self._disabled_drag_terminal = None
        # Every bridge mutation shares one ordered outbox.  The old
        # fire-and-forget path created a daemon thread per event, so a
        # later request/state sample could arrive before the narration
        # that caused it.  One worker preserves Ren'Py emission order
        # without blocking the interaction thread for ordinary events.
        self._outbox_condition = _vnf_condition()
        self._outbox = _VNF_NATIVE_LIST_TYPE()
        # Bound retained mutations when a bridge accepts TCP but stops
        # answering. Screenshots use their own latest-frame lane below,
        # so ordinary play never fills this with large image payloads.
        self._outbox_limit = self.DELIVERY_POLICIES["observation"]["budget"]
        self._snapshot_republish_needed = False
        # Lost state samples, as (revision, epoch, payload). A revision is
        # minted when a sample is admitted; the epoch moves at a timeline
        # boundary. Only the newest admitted sample of its type, from the
        # current timeline, is ever kept or sent again.
        self._republish_events = _VNF_NATIVE_LIST_TYPE()
        self._sample_serial = 0
        self._sample_epoch = 0
        self._sample_revisions = _VNF_NATIVE_DICT_TYPE()
        self._outbox_failure_streak = 0
        self._delivery_attempt_limit = 4
        self._delivery_retry_delay = 0.25
        self._delivery_status_interval = 2.0
        self._transport_suspension = None
        # Request closures and nonce-bearing command receipts are ordered
        # barriers. One retained item per stable identity retries in place,
        # so a failed receipt cannot move behind later story output.
        self._critical_event_items = _VNF_NATIVE_DICT_TYPE()
        self._critical_event_limit = self.DELIVERY_POLICIES["lifecycle"]["budget"]
        self._story_event_limit = self.DELIVERY_POLICIES["story"]["budget"]
        self._story_event_items = _VNF_NATIVE_DICT_TYPE()
        self._story_gap_item = None
        self._lifecycle_gap_item = None
        # Lines the engine's fast skip passed without displaying them,
        # told as one gap before the next story row, request or boundary.
        self._fast_skipped_lines = 0
        # The item the ordered worker is sending; a restart hands it over.
        self._outbox_inflight = None
        self._source_id = str(_vnf_uuid_module.uuid4())
        # Only a locally known reload predecessor may hand over this slot.
        # Keep a short lineage for repeated reloads whose claim reply was
        # lost (or whose claim never reached the bridge). Never adopt an
        # arbitrary active identity from a server error.
        _previous = globals().get("_vnf_old_client")
        self._predecessors = _VNF_NATIVE_LIST_TYPE()
        if _previous is not None and getattr(_previous, "_source_id", None):
            self._predecessors.append(_previous._source_id)
            self._predecessors.extend(getattr(_previous, "_predecessors", ())[:7])
        self._source_event_serial = 0
        self._adopt_predecessor_story(_previous)
        self._outbox_worker_thread = _vnf_thread(
            target=self._outbox_worker)
        self._outbox_worker_thread.daemon = True
        self._outbox_worker_thread.start()
        self._screenshot_outbox_condition = _vnf_condition()
        self._screenshot_outbox = _VNF_NATIVE_LIST_TYPE()
        self._screenshot_source_id = str(_vnf_uuid_module.uuid4())
        self._screenshot_source_serial = 0
        self._screenshot_worker_thread = _vnf_thread(
            target=self._screenshot_outbox_worker)
        self._screenshot_worker_thread.daemon = True
        self._screenshot_worker_thread.start()
        # Derive game_id from the parent of the game directory.
        # renpy.config.gamedir is e.g. ".../echoes_of_tomorrow/game",
        # so we want the parent directory name as game_id.
        try:
            import renpy.config as _rc
            raw_id = _vnf_os_module.path.basename(_vnf_os_module.path.dirname(_rc.gamedir))
            self.game_id = getattr(self._cfg, "game_id", None) or raw_id.lower().replace(" ", "_")
        except Exception:
            self.game_id = getattr(self._cfg, "game_id", None) or "unknown"

    # -- low level --

    def _url(self, path):
        base = self._cfg.bridge_url.rstrip("/")
        if self.slot_id is not None:
            return base + "/" + str(self.slot_id) + path
        return base + path

    def _admin_url(self, path):
        """URL for admin endpoints (no slot prefix)."""
        return self._cfg.bridge_url.rstrip("/") + path

    def _auth_headers(self, with_content_type=True):
        """Request headers, including the slot token when configured.

        The bridge gates reserved slots on the X-VNFlight-Shim-Token header;
        the launcher hands the token to the game process via the
        VNFLIGHT_SHIM_TOKEN env var. Py2/Py3 compatible (plain dict
        passed to urllib2.Request / urllib.request.Request).
        """
        headers = _VNF_NATIVE_DICT_TYPE()
        if with_content_type:
            headers["Content-Type"] = "application/json"
        headers["X-VNFlight-Shim-Protocol"] = str(
            _VNFLIGHT_SHIM_PROTOCOL_VERSION)
        token = getattr(self._cfg, "shim_token", None)
        if token:
            headers["X-VNFlight-Shim-Token"] = token
        return headers

    def assign_slot(self, disable_on_failure=False, retry_window=0.0):
        """Request a slot, retrying only transient startup failures."""
        if not _VNF_HAS_URLLIB or not self._cfg.enabled:
            return False
        _vnf_time = __import__("time")
        _record_registration = globals().get(
            "_vnf_record_launch_registration", lambda *args, **kwargs: False)
        _launch_file = getattr(self._cfg, "_launch_file", None)
        if not getattr(self._cfg, "shim_token", None):
            # An always-on installation may be started by the player,
            # without a launcher reservation. Tokenless registration is
            # never accepted, so do not block startup contacting a port.
            reason = "No session credential supplied; launch through vnflight to connect."
            _vnf_log(reason)
            if _launch_file is not None:
                _record_registration(_launch_file, "failed", reason=reason)
            if disable_on_failure:
                self._cfg.enabled = False
            return False
        retry_seconds = _vnf_bi_max(float(retry_window or 0.0), 0.0)
        deadline = _vnf_clock() + retry_seconds
        _assignment = {
            "game_id": self.game_id,
            "shim_instance": self._source_id,
            "replaces": self._predecessors,
            "game_pid": _vnf_os_module.getpid(),
            "shim_protocol_version": _VNFLIGHT_SHIM_PROTOCOL_VERSION,
        }
        if retry_window:
            _assignment["registration_retry_mode"] = "finite"
            # The bridge receives an epoch timestamp; only this process
            # measures the retry budget with the elapsed clock.
            _assignment["registration_retry_until"] = _vnf_time.time() + retry_seconds
        else:
            _assignment["registration_retry_mode"] = "single"
        _assignment_launch_id = (
            _launch_file.get("launch_id") if _launch_file else None)
        if _assignment_launch_id is None:
            _assignment_launch_id = getattr(self._cfg, "_launch_id", None)
        if _assignment_launch_id:
            _assignment["launch_id"] = _vnf_text(_assignment_launch_id)
        body = _vnf_json_module.dumps(_assignment).encode("utf-8")
        last_error = None
        while True:
            remaining = deadline - _vnf_clock()
            if retry_window and last_error is not None and remaining <= 0:
                break
            timeout = 3.0
            if retry_window:
                timeout = _vnf_bi_max(0.001, _vnf_bi_min(timeout, remaining))
            try:
                req = _vnf_urllib_request.Request(
                    self._admin_url("/slots/assign"),
                    data=body,
                    headers=self._auth_headers(),
                )
                if _vnf_is_legacy:
                    req.get_method = lambda: "POST"
                else:
                    req.method = "POST"
                resp = _vnf_urllib_request.urlopen(req, timeout=timeout)
                try:
                    data = _vnf_json_module.loads(resp.read().decode("utf-8"))
                    # Ren'Py replaces the store-level ``dict`` name with
                    # RevertableDict, while json.loads returns a native
                    # Python dict.  Validate the mapping contract instead
                    # of rejecting a successful assignment by type.
                    if not hasattr(data, "get"):
                        raise ValueError("assignment response is not an object")
                except Exception as parse_error:
                    reason = "Malformed slot assignment response: %s" % (
                        _vnf_text(parse_error),)
                    _vnf_log(reason)
                    _record_registration(
                        _launch_file, "failed", reason=reason)
                    if disable_on_failure:
                        self._cfg.enabled = False
                    return False
                _bridge_protocol = data.get("shim_protocol_version")
                if _bridge_protocol != _VNFLIGHT_SHIM_PROTOCOL_VERSION:
                    reason = (
                        "Bridge protocol mismatch (shim %s, bridge %r). "
                        "Restart the bridge from the current vnflight checkout."
                        % (_VNFLIGHT_SHIM_PROTOCOL_VERSION, _bridge_protocol)
                    )
                    _vnf_log(reason)
                    _record_registration(
                        _launch_file, "failed", reason=reason)
                    if disable_on_failure:
                        self._cfg.enabled = False
                    return False
                _poll_timeout = data.get("command_poll_timeout", 2.0)
                try:
                    _poll_timeout = float(_poll_timeout)
                    if _poll_timeout != _poll_timeout:
                        raise ValueError("invalid command poll timeout")
                    _poll_timeout = _vnf_bi_max(1.5, _vnf_bi_min(30.0, _poll_timeout))
                except (TypeError, ValueError):
                    _poll_timeout = 2.0
                self.command_poll_timeout = _poll_timeout
                self.slot_id = data.get("slot_id")
                if self.slot_id is None:
                    reason = "Bridge returned no slot id during assignment."
                    _vnf_log(reason)
                    _record_registration(
                        _launch_file, "failed", reason=reason)
                    if disable_on_failure:
                        self._cfg.enabled = False
                    return False
                for condition in (self._outbox_condition, self._screenshot_outbox_condition):
                    with condition:
                        if hasattr(condition, "notify_all"):
                            condition.notify_all()
                        else:
                            condition.notifyAll()
                _record_registration(
                    _launch_file, "assigned", slot_id=self.slot_id)
                _vnf_log("Assigned slot %s for game '%s'" % (
                    self.slot_id, self.game_id))
                return True
            except Exception as e:
                last_error = e
                code = int(getattr(e, "code", 0) or 0)
                error_data = {}
                if code:
                    try:
                        error_data = _vnf_json_module.loads(e.read().decode("utf-8"))
                        if not _vnf_is_mapping(error_data):
                            error_data = {}
                    except Exception:
                        pass
                # Retry an explicitly pending startup reservation within
                # the caller's finite registration budget.
                terminal = error_data.get("error_class") == "reject"
                if terminal:
                    reason = error_data.get("error") or _vnf_text(
                        e, "slot assignment refused")
                    _vnf_log(
                        "Slot assignment refused (shim protocol %s): %s"
                        % (_VNFLIGHT_SHIM_PROTOCOL_VERSION, reason)
                    )
                    _record_registration(
                        _launch_file, "failed", reason=reason)
                    if disable_on_failure:
                        self._cfg.enabled = False
                    return False
                if not retry_window or _vnf_clock() >= deadline:
                    break
                _vnf_time.sleep(_vnf_bi_min(0.25, _vnf_bi_max(0.0, deadline - _vnf_clock())))

        reason = "Slot assignment failed after bounded retries: %s" % (
            _vnf_text(last_error, "unknown transport failure"),)
        _vnf_log(reason)
        if disable_on_failure:
            _record_registration(_launch_file, "failed", reason=reason)
            self._cfg.enabled = False
        return False

    def _retire_slot(self, code):
        """A rejected reservation is terminal; never adopt another launch."""
        if code not in (403, 410):
            return False
        with self._lock:
            if self._closed:
                return True
            self._closed = True
            self._retirement_cleanup_pending = True
        _vnf_log("Bridge reservation ended (HTTP %s). Polling stopped; relaunch the game from its owner session." % code)
        if globals().get("_vnf_client", self) is self:
            self._cfg.enabled = False
            shutdown = getattr(globals().get("_vnf_runtime"), "poll_shutdown", None)
            if shutdown is not None:
                shutdown.set()
        for condition, queue in ((self._outbox_condition, self._outbox),
                                 (self._screenshot_outbox_condition, self._screenshot_outbox)):
            with condition:
                for item in queue:
                    item["done"].set()
                del queue[:]
                notify = getattr(condition, "notify_all", None) or condition.notifyAll
                notify()
        return True

    def _disabled_drag_terminal_current(self, item, path, data):
        return (item is not None and self._disabled_drag_terminal is item
            and not self._closed and globals().get("_vnf_client") is self
            and item["source_id"] == self._source_id and item["slot_id"] == self.slot_id
            and item["timeline"] == _vnf_runtime.timeline_serial
            and path == "/event" and data is item["data"]
            and data.get("type") == "command_result" and data.get("command") == "act"
            and data.get("operation") == "drag" and data.get("reason") == "drag_disabled"
            and data.get("nonce") == item["nonce"] and data.get("success") is False
            and data.get("execution_pending") is False and data.get("drag_phase") == "cancelled"
            and data.get("_source_id") == self._source_id
            and data.get("_shim_instance") == self._source_id
            and data.get("_source_lane") == "story")

    def _push_disabled_drag_terminal(self, event, owner):
        """Deliver only an admitted drag's terminal disable outcome.

        This is an explicit receipt-order exception: the cancellation may
        overtake paused earlier items. Story rows retain their mutual order
        and their disabled state; only this receipt gains delivery permission.
        Its source stamp remains in the ordinary lane; late progress cannot
        reopen a terminal drag. No registration, polling or transport
        diagnostics gain disabled permission.
        """
        if (self._closed or globals().get("_vnf_client") is not self
                or owner is not _vnf_runtime.drag_operation
                or owner.get("client") is not self or not owner.get("terminal")
                or not owner.get("nonce") or event.get("nonce") != owner["nonce"]
                or owner.get("timeline") != _vnf_runtime.timeline_serial
                or event.get("type") != "command_result" or event.get("command") != "act"
                or event.get("operation") != "drag" or event.get("reason") != "drag_disabled"
                or event.get("success") is not False or event.get("execution_pending") is not False
                or event.get("drag_phase") != "cancelled" or self.slot_id is None
                or _vnf_bi_any(event.get(key) != owner.get(key) for key in
                       ("instance_id", "reset_generation", "source_control_id", "target_control_id"))):
            return None
        with self._outbox_condition:
            if self._disabled_drag_terminal is not None:
                return None
            self._source_event_serial += 1
            payload = _VNF_NATIVE_DICT_TYPE(event, timeline_serial=owner["timeline"],
                _shim_instance=self._source_id, _source_id=self._source_id,
                _source_lane="story", _source_seq=self._source_event_serial,
                _source_ts=_vnf_time_module.time())
            item = _VNF_NATIVE_DICT_TYPE(data=payload, nonce=owner["nonce"],
                source_id=self._source_id, slot_id=self.slot_id, timeline=owner["timeline"],
                done=_vnf_event(), status="pending")
            self._disabled_drag_terminal = item
        worker = _vnf_thread(target=self._disabled_drag_terminal_worker, args=(item,))
        worker.daemon = True
        try:
            worker.start()
        except Exception:
            with self._outbox_condition:
                if self._disabled_drag_terminal is item:
                    self._disabled_drag_terminal = None
            item["status"] = "worker_unavailable"
            item["done"].set()
            _vnf_log("Disabled drag cancellation worker could not start; terminal result remains in the command cache.")
            return None
        return item

    def _disabled_drag_terminal_worker(self, item):
        attempts = 0
        try:
            while self._disabled_drag_terminal_current(item, "/event", item["data"]):
                result = self._post("/event", item["data"], 1.0, _terminal_item=item)
                kind = self._delivery_result_kind(result)
                if kind == "accepted":
                    item["status"] = "delivered"
                    return
                if kind == "rejected":
                    item["status"] = "rejected"
                    _vnf_log("Disabled drag cancellation receipt rejected; no gesture will be retried.")
                    return
                # An uncertain/lost reply retries this same bounded item and
                # source occurrence. Do not enter the disabled /transport loop.
                attempts = _vnf_bi_min(attempts + 1, 6)
                with self._outbox_condition:
                    self._outbox_condition.wait(_vnf_bi_min(1.0, self._delivery_retry_delay * (2 ** (attempts - 1))))
            item["status"] = "owner_retired"
        finally:
            item["done"].set()
            with self._outbox_condition:
                if self._disabled_drag_terminal is item:
                    self._disabled_drag_terminal = None

    def _post(self, path, data, timeout=2.0, _terminal_item=None):
        if self._closed:
            return None
        if path == "/transport":
            data = _VNF_NATIVE_DICT_TYPE(data, _shim_instance=self._source_id)
        allowed_terminal = self._disabled_drag_terminal_current(_terminal_item, path, data)
        if (not _VNF_HAS_URLLIB or (not self._cfg.enabled and not allowed_terminal)
                or (_terminal_item is not None and not allowed_terminal)
                or getattr(self, "_closed", False)):
            return None
        try:
            body = _vnf_encode_wire(data)
        except (TypeError, ValueError, UnicodeError, OverflowError, RuntimeError) as e:
            _vnf_log(u"Bridge payload cannot be serialized: {0}".format(_vnf_text(e)))
            return _VNF_NATIVE_DICT_TYPE({"_vnf_delivery_rejected": True,
                                         "error": _vnf_text(e)})
        try:
            # Recovery updates URL, slot and token together under this
            # lock. Never publish through the temporary unscoped identity.
            with self._lock:
                if self.slot_id is None:
                    return None
                if (_terminal_item is not None
                        and not self._disabled_drag_terminal_current(_terminal_item, path, data)):
                    return None
                req = _vnf_urllib_request.Request(
                    self._url(path), data=body, headers=self._auth_headers())
            # Set method for POST request - compatible with both Python 2.7 and 3
            if _vnf_is_legacy:
                # Python 2.7 workaround: override get_method
                req.get_method = lambda: "POST"
            else:
                # Python 3: use method attribute
                req.method = "POST"
            resp = _vnf_urllib_request.urlopen(req, timeout=timeout)
            return _vnf_json_module.loads(resp.read().decode("utf-8"))
        except Exception as e:
            if self._cfg.debug:
                _vnf_tb_module.print_exc()
            code = int(getattr(e, "code", 0) or 0)
            failure = {}
            if code:
                try:
                    failure = _vnf_json_module.loads(e.read().decode("utf-8"))
                except Exception:
                    pass
            if self._retire_slot(code):
                return _VNF_NATIVE_DICT_TYPE(_vnf_delivery_rejected=True, status=code)
            # Only the bridge's declared reason can prove rejection or
            # retryability. An unclassified HTTP failure is uncertain.
            error_class = failure.get("error_class") if _vnf_is_mapping(failure) else None
            if error_class == "retry":
                return _VNF_NATIVE_DICT_TYPE(_vnf_delivery_busy=True,
                    reason=failure.get("error_reason", failure.get("error", "delivery_retry")))
            if error_class == "reject":
                return _VNF_NATIVE_DICT_TYPE(_vnf_delivery_rejected=True, status=code,
                    reason=failure.get("error_reason", "delivery_rejected"),
                    repairable=failure.get("repairable") is True)
            if error_class == "fault":
                return _VNF_NATIVE_DICT_TYPE(_vnf_delivery_server_error=True, status=code)
            if code:
                return _VNF_NATIVE_DICT_TYPE(_vnf_delivery_server_error=True,
                    reason="error_contract_missing", status=code)
            return None

    def _delivery_result_kind(self, result):
        """One classification shared by the ordered and screenshot lanes."""
        if result is None:
            return "no_response"
        if _vnf_is_mapping(result):
            for marker, kind in (("_vnf_delivery_busy", "busy"),
                                 ("_vnf_delivery_rejected", "rejected"),
                                 ("_vnf_delivery_server_error", "server_error")):
                if result.get(marker):
                    return kind
        return "accepted"

    def _post_async(self, path, data, timeout=2.0):
        """Queue a POST behind earlier bridge mutations."""
        self._queue_post(path, data, timeout=timeout, wait=False)

    def _suspend_delivery(self, item, attempts, rejection=None):
        """Park an uncertain receipt until its exact suspension is retried.

        Only diagnostic traffic bypasses the story lane.
        A rejected frozen receipt cannot be repaired by resending its bytes.
        Never fabricate a failed operation from a rejected
        receipt: the operation may already have succeeded. The original
        source occurrence stays at its head, so recovery cannot execute
        an action twice or publish later story before its receipt.
        """
        payload = item["data"]
        report = _VNF_NATIVE_DICT_TYPE({
            "_shim_instance": self._source_id,
            "state": "suspended", "suspension_id": str(_vnf_uuid_module.uuid4()),
            "source_id": payload.get("_source_id"),
            "source_seq": payload.get("_source_seq"),
            "event_type": payload.get("type"), "attempts": attempts,
            "reason": ("delivery_rejected" if rejection else "delivery_unconfirmed"),
            "retryable": not bool(rejection),
        })
        with self._outbox_condition:
            self._delivery_health_serial += 1
            report["report_seq"] = self._delivery_health_serial
            self._transport_suspension = report
        self._delivery_health_sent = ("suspended",)
        if report["retryable"]:
            _vnf_log("Receipt delivery suspended. Inspect transport, then use recover_transport(retry=True) or CLI recover --retry. No game action will be replayed.")
        else:
            _vnf_log("Receipt content was rejected. Retrying identical bytes cannot repair it. Fix the shim/adapter and relaunch; the original action may already have run.")
        item["done"].set()
        while not getattr(self, "_closed", False):
            if item.get("cancelled"):
                self._clear_transport_suspension()
                return False
            state = self._post("/transport", report, timeout=2.0)
            if _vnf_is_mapping(state) and state.get("_vnf_delivery_rejected"):
                _vnf_log("Transport diagnostics rejected; receipt remains retained. Repair the bridge and restart the shim.")
                with self._outbox_condition:
                    while not getattr(self, "_closed", False) and not item.get("cancelled"):
                        self._outbox_condition.wait(self._delivery_status_interval)
                return False
            if (_vnf_is_mapping(state)
                    and state.get("suspension_id") == report["suspension_id"]
                    and state.get("retry_requested") and report["retryable"]):
                return True
            with self._outbox_condition:
                self._outbox_condition.wait(self._delivery_status_interval)
        return False

    def _delivery_health_report(self):
        with self._outbox_condition:
            report = self._delivery_health_snapshot()
            if "report_seq" not in report:
                self._delivery_health_serial += 1
                report["report_seq"] = self._delivery_health_serial
            return report

    def _delivery_health_snapshot(self):
        """Derive health from the retained head, not remembered transitions."""
        if self._transport_suspension is not None:
            return _VNF_NATIVE_DICT_TYPE(self._transport_suspension)
        report = _VNF_NATIVE_DICT_TYPE(state="healthy", rejected_gap_count=self._rejected_gap_count)
        if getattr(self, "_outbox_worker_error", None):
            report.update(state="degraded", retryable=True, reason="ordered_worker_error")
        head = getattr(self, "_delivery_head", None)
        if head is None or head.get("cancelled") or "last_result" not in head:
            return report
        elapsed = _vnf_bi_max(0.0, _vnf_clock() - head["retry_started"])
        gap_fault = (head["data"].get("type") == "delivery_gap"
                     and head.get("server_failures", 0) >= self._delivery_attempt_limit)
        if elapsed < self.DELIVERY_HEALTH_RETRY_SECONDS and not gap_fault:
            return report
        report.update(state="degraded" if gap_fault or elapsed >= self.DELIVERY_HEALTH_DEGRADED_SECONDS else "retrying",
            retryable=True, reason=head["last_reason"], head_age=elapsed, last_result=head["last_result"],
            source_id=head["data"].get("_source_id"), source_seq=head["data"].get("_source_seq"),
            event_type=head["data"].get("type"))
        return report

    def _clear_transport_suspension(self):
        # A retired head no longer determines health. The bridge may still
        # have its own journal backlog; acknowledging this report need not
        # mean aggregate health is good, and cannot hold the outbox here.
        with self._outbox_condition:
            self._delivery_head = None
            self._transport_suspension = None
        self._publish_delivery_health()

    def _publish_delivery_health(self):
        # Diagnostic failures must not prevent the next ordered item from
        # being attempted, or turn an acknowledged item into a second POST.
        try:
            self._try_publish_delivery_health()
        except Exception:
            self._delivery_health_sent = ("unacknowledged",)

    def _try_publish_delivery_health(self):
        if not self._cfg.enabled:
            return
        report = self._delivery_health_report()
        previous = getattr(self, "_delivery_health_sent", None)
        key = tuple(report.get(k) for k in ("state", "source_id", "source_seq", "reason", "rejected_gap_count"))
        if previous is None and report["state"] == "healthy" and not self._rejected_gap_count:
            return
        if key == previous and (report["state"] == "healthy" or
                self._delivery_health_last_report is not None and
                _vnf_clock() - self._delivery_health_last_report < 1.0):
            return
        # Remember an attempted report too, so a lost response is retried
        # while idle. This is delivery bookkeeping, never a health source.
        self._delivery_health_sent = key
        state = self._post("/transport", report, timeout=2.0)
        if _vnf_is_mapping(state) and self._delivery_result_kind(state) == "accepted":
            self._delivery_health_last_report = _vnf_clock()
        elif self._delivery_result_kind(state) == "rejected":
            self._delivery_health_last_report = _vnf_clock()
        else:
            self._delivery_health_sent = ("unacknowledged",)

    def _report_delivery_retry(self, item, result, started):
        item.update(retry_started=started, last_result=self._delivery_result_kind(result),
            last_reason=result.get("reason", "delivery_unavailable") if _vnf_is_mapping(result) else "connection_unavailable")
        self._delivery_head = item
        self._publish_delivery_health()

    def _gap_weight(self, data):
        """How many story lines a lost row stands for in a transcript gap.

        A progress marker is not a line; a gap row carries its own count.
        """
        if data.get("type") == "progress_change":
            return 0
        if data.get("type") == "delivery_gap":
            return _vnf_bi_max(1, int(data.get("count", 1) or 1))
        return 1

    def _story_gap_payload(self, original, reason, count=1):
        # Keep the occurrence's position. For an uncertain HTTP failure,
        # source dedup preserves an already-committed story instead of
        # appending a duplicate gap after it. Never mint a new source id.
        payload = _VNF_NATIVE_DICT_TYPE((key, original[key]) for key in (
            "_source_id", "_source_seq", "_source_ts", "_shim_instance", "_source_lane",
            "timeline_serial", "action_id", "startup") if key in original)
        payload.update(type="delivery_gap", reason=reason, count=count)
        return payload

    def _rejected_receipt_payload(self, original):
        # Same source occurrence; the outcome is unknown, never a failure.
        payload = _VNF_NATIVE_DICT_TYPE((key, original[key]) for key in (
            "_source_id", "_source_seq", "_source_ts", "_shim_instance", "_source_lane",
            "timeline_serial") if key in original)
        payload.update(type="command_result", success=False, outcome_unconfirmed=True,
            mutation_may_have_applied=True, retry_safe=False, reason="receipt_rejected",
            error="The bridge rejected this command's result as malformed; its outcome is unknown. "
                  "Read the current state before continuing.")
        for key in ("command", "nonce"):
            if isinstance(original.get(key), basestring):
                payload[key] = original[key]
        return payload

    def _retained_items(self, item):
        return (self._story_event_items if item.get("delivery_policy") == "story"
                else self._critical_event_items)

    def _outbox_worker(self):
        """Send queued bridge mutations in their source order."""
        while not getattr(self, "_closed", False):
            item = None
            try:
                # Init callbacks and an utter restart can enqueue before assignment.
                if self.slot_id is None:
                    with self._outbox_condition:
                        while self.slot_id is None and not self._closed:
                            self._outbox_condition.wait()
                        if self._closed:
                            return
                self._publish_delivery_health()
                with self._outbox_condition:
                    if not self._outbox and not getattr(self, "_closed", False):
                        # Python 2 implements timed waits by waking repeatedly.
                        # A healthy idle lane needs only a producer notification.
                        pending_report = getattr(self, "_delivery_health_sent", None) == ("unacknowledged",)
                        self._outbox_condition.wait(self._delivery_status_interval if pending_report else None)
                    if getattr(self, "_closed", False):
                        return
                    if not self._outbox:
                        continue
                    item = self._outbox.pop(0)
                    _notify_all = getattr(
                        self._outbox_condition, "notify_all", None)
                    if _notify_all is None:
                        _notify_all = self._outbox_condition.notifyAll
                    _notify_all()
                    if item.get("cancelled"):
                        self._retained_items(item).pop(item.get("critical_key"), None)
                        item["done"].set()
                        continue
                    self._outbox_inflight = item
                    critical_key = item.get("critical_key")
                    policy_name = item.get("delivery_policy", "observation")
                    policy = self.DELIVERY_POLICIES["diagnostic"
                        if item["data"].get("type") == "delivery_gap" else policy_name]
                    item["started"] = True
                    if self._story_gap_item is item:
                        self._story_gap_item = None
                    if self._lifecycle_gap_item is item:
                        self._lifecycle_gap_item = None
                    if item.get("wait"):
                        remaining = item["deadline"] - _vnf_clock()
                        if remaining <= 0 and critical_key is None:
                            item["done"].set()
                            continue
                        item["started"] = True
                first_attempt = True
                attempts = 0
                busy_attempts = 0
                server_failures = 0
                retry_started = _vnf_clock()
                while True:
                    if "accepted_result" in item:
                        result = item["accepted_result"]
                        break  # Resume local completion, never repeat delivery.
                    if item.get("worker_abandoned"):
                        result = None
                        break
                    if item.get("worker_faults", 0) >= self._delivery_attempt_limit:
                        # A lifecycle receipt cannot be replaced by a story
                        # gap. Retain it with visible, explicit recovery.
                        if not self._suspend_delivery(item, item["worker_faults"]):
                            result = None
                            break
                        item["worker_faults"] = 0
                    if item.get("cancelled"):
                        result = None
                        self._clear_transport_suspension()
                        break
                    if getattr(self, "_closed", False):
                        result = None
                        break
                    if not self._cfg.enabled:
                        # Disabled observations stay ordered and paused. They
                        # are not network failures, nor allowed to block the
                        # separate, narrowly owned terminal cancellation item.
                        with self._outbox_condition:
                            self._outbox_condition.wait(0.1)
                        continue
                    if item.get("wait") and critical_key is None:
                        remaining = item["deadline"] - _vnf_clock()
                        if remaining <= 0:
                            item["expired_while_paused"] = True
                            result = None
                            break  # A paused synchronous observation expired.
                    effective_timeout = item["timeout"]
                    if (first_attempt and item.get("wait")
                            and remaining > 0):
                        effective_timeout = _vnf_bi_min(effective_timeout, remaining)
                    if (first_attempt and self._outbox_failure_streak
                            and not item.get("wait")
                            and critical_key is None):
                        # Probe a fresh observation briefly after an outage.
                        # Its retained retries need the full timeout or a
                        # healthy but slower bridge can never acknowledge it.
                        effective_timeout = _vnf_bi_min(effective_timeout, 0.25)
                    result = self._post(
                        item["path"], item["data"], effective_timeout)
                    result_kind = self._delivery_result_kind(result)
                    if result_kind == "accepted":
                        item["accepted_result"] = result
                    outcome = self.DELIVERY_OUTCOMES[result_kind]
                    if not self._cfg.enabled and result_kind in ("no_response", "server_error", "busy"):
                        continue  # Disable raced an already-started request.
                    if outcome == "retry" or (outcome == "retry_sequenced"
                            and item["data"].get("_source_seq") is not None):
                        if outcome == "retry_sequenced":
                            self._outbox_failure_streak += 1
                            item["done"].set()
                        self._report_delivery_retry(item, result, retry_started)
                        # Busy is non-acceptance; no response is uncertain.
                        # Source dedup makes both safe to retry without ever
                        # replaying the operation that produced this receipt.
                        if getattr(self, "_closed", False):
                            result = None
                            break
                        first_attempt = False
                        busy_attempts = _vnf_bi_min(busy_attempts + 1, 6)
                        with self._outbox_condition:
                            self._outbox_condition.wait(_vnf_bi_min(1.0,
                                self._delivery_retry_delay * (2 ** (busy_attempts - 1))))
                        continue
                    busy_attempts = 0
                    attempts += 1
                    rejected = outcome == "reject"
                    if outcome == "fault_budget":
                        server_failures += 1
                    if policy["retry"] == "none" or getattr(self, "_closed", False):
                        break
                    if outcome == "done":
                        self._clear_transport_suspension()
                        break
                    self._outbox_failure_streak += 1
                    # Release a synchronous caller at its deadline while this
                    # worker retains the original source occurrence as the
                    # ordering barrier. Later mutations cannot overtake it.
                    item["done"].set()
                    first_attempt = False
                    if policy["retry"] == "transient":
                        self._report_delivery_retry(item, result, retry_started)
                        if rejected or server_failures >= self._delivery_attempt_limit:
                            if policy["rejection"] == "diagnostic" and not self._gap_weight(item["data"]):
                                break  # A progress marker is not a story line: no gap.
                            if policy["rejection"] == "diagnostic":
                                reason = "delivery_rejected" if rejected else "delivery_unconfirmed"
                                _vnf_log(u"Story delivery {0}; publishing an explicit transcript gap.".format(reason))
                                item["data"] = self._story_gap_payload(item["data"], reason)
                                policy = self.DELIVERY_POLICIES["diagnostic"]
                                attempts = server_failures = 0
                                continue
                            if rejected:
                                # Definite rejection cannot be fixed by retrying
                                # this same gap. Keep a compact public diagnostic
                                # while allowing later receipts to drain.
                                self._rejected_gap_count += _vnf_bi_max(1, int(item["data"].get("count", 1)))
                                _vnf_log("Bridge rejected a story gap; transcript may be incomplete. Later deliveries will continue.")
                                break
                            # Gap failures remain visible and retained. Their
                            # current attempt budget is evidence for health.
                            item["server_failures"] = server_failures
                            self._report_delivery_retry(item, result, retry_started)
                        # A bridge blip is not an operator-recoverable failure.
                        # No HTTP reply retains the same source indefinitely;
                        # non-busy server errors consume a bounded attempt budget.
                        with self._outbox_condition:
                            self._outbox_condition.wait(_vnf_bi_min(1.0,
                                self._delivery_retry_delay * (2 ** _vnf_bi_min(attempts - 1, 6))))
                        continue
                    if (rejected and item["data"].get("type") == "command_result"
                            and not item.get("rejected_receipt_substituted")):
                        # A malformed receipt (often an adapter's) used to park
                        # every later receipt and command forever. Keep its
                        # position with a minimal receipt that claims nothing
                        # either way; only a rejected substitute suspends.
                        item["rejected_receipt_substituted"] = True
                        rejected_receipt = item["data"]
                        item["data"] = self._rejected_receipt_payload(rejected_receipt)
                        # A same-nonce replay must return what the bridge
                        # now holds, not the rejected receipt; but never
                        # overwrite a newer receipt cached since.
                        try:
                            nonce = item["data"].get("nonce")
                            public = lambda row: dict((key, value) for key, value in row.items()
                                                      if not _vnf_text(key).startswith("_"))
                            if nonce is not None:
                                # Compare and replace atomically: a final receipt may
                                # be cached concurrently. RLock.
                                with _vnf_runtime.command_result_lock:
                                    cached = _vnf_command_result_cache.get(nonce)
                                    if cached is None or public(cached) == public(rejected_receipt):
                                        _vnf_command_result_cache.pop(nonce, None)
                                        _vnf_remember_command_result(nonce, item["data"])
                        except Exception:
                            pass
                        attempts = 0
                        continue
                    if rejected or attempts >= self._delivery_attempt_limit:
                        if not self._suspend_delivery(item, attempts, rejection=result if rejected else None):
                            break
                        attempts = 0
                    else:
                        with self._outbox_condition:
                            self._outbox_condition.wait(self._delivery_retry_delay * (2 ** (attempts - 1)))
                self._clear_transport_suspension()
                result_kind = self._delivery_result_kind(result)
                item["result"][0] = None if result_kind == "server_error" else result
                if (policy_name == "observation"
                        and item["data"].get("type") in self.SNAPSHOT_EVENTS
                        and result_kind != "accepted"):
                    with self._outbox_condition:
                        self._snapshot_republish_needed = True
                if (policy_name == "observation" and result_kind != "accepted"
                        and not item.get("cancelled")):
                    with self._outbox_condition:
                        self._retain_republish(item["data"], rejected=result_kind == "rejected",
                                               sample=item.get("sample"))
                item["done"].set()
                if item.get("expired_while_paused"):
                    pass  # Expiry is neither network progress nor a failure.
                elif result_kind in ("no_response", "server_error"):
                    self._outbox_failure_streak += 1
                else:
                    self._outbox_failure_streak = 0
                if critical_key is not None:
                    resume_pending_command = False
                    with self._outbox_condition:
                        retained = self._retained_items(item)
                        # A restart closes this client mid-send. Its unsent
                        # story stays retained for the successor's handover.
                        if retained.get(critical_key) is item and not (
                                getattr(self, "_closed", False) and "accepted_result" not in item
                                and item.get("delivery_policy") == "story"):
                            retained.pop(critical_key, None)
                        resume_pending_command = (policy["blocks_commands"]
                                                  and not self._critical_event_items)
                        _notify_all = getattr(
                            self._outbox_condition, "notify_all", None)
                        if _notify_all is None:
                            _notify_all = self._outbox_condition.notifyAll
                        _notify_all()
                    if resume_pending_command:
                        try:
                            # SDK6 consumes this mailbox on periodic ticks.
                            # A worker wake could restart its already-dispatched
                            # command after the main thread clears the mailbox.
                            _has_pending_command = (
                                not _vnf_is_renpy6
                                and _vnf_pending_command_box[0] is not None)
                        except Exception:
                            _has_pending_command = False
                        if _has_pending_command:
                            try:
                                renpy.exports.restart_interaction()
                            except Exception:
                                pass
                if not getattr(self, "_closed", False):
                    self._outbox_inflight = None
                self._outbox_worker_error = None
            except Exception as error:
                now = _vnf_clock()
                self._outbox_worker_error = "ordered_worker_error"
                if item is not None:
                    item["worker_faults"] = item.get("worker_faults", 0) + 1
                    item.update(last_result="worker_error", last_reason="ordered_worker_error")
                    item.setdefault("retry_started", now)
                    self._delivery_head = item
                    if ("accepted_result" not in item
                            and item["worker_faults"] >= self._delivery_attempt_limit):
                        lane = item.get("delivery_policy", "observation")
                        if (lane == "story" and item["data"].get("type") != "delivery_gap"
                                and self._gap_weight(item["data"])):
                            item["data"] = self._story_gap_payload(item["data"], "ordered_worker_error")
                            item["worker_faults"] = 0
                        elif lane in ("story", "diagnostic", "observation"):
                            if item["data"].get("type") == "delivery_gap":
                                self._rejected_gap_count += _vnf_bi_max(1, int(item["data"].get("count", 1)))
                            item["worker_abandoned"] = True
                try:
                    if now - getattr(self, "_outbox_error_logged", -1e30) >= 10.0:
                        self._outbox_error_logged = now
                        _vnf_log(u"Ordered delivery worker retrying retained item: {}".format(_vnf_text(error)))
                except Exception:
                    pass
                with self._outbox_condition:
                    if item is not None:
                        self._outbox.insert(0, item)
                    self._outbox_condition.wait(0.25)


    def _screenshot_outbox_worker(self):
        """Send screenshots independently; only the latest queued frame matters."""
        while not getattr(self, "_closed", False):
            with self._screenshot_outbox_condition:
                while (self.slot_id is None or not self._screenshot_outbox) and not self._closed:
                    self._screenshot_outbox_condition.wait()
                if getattr(self, "_closed", False):
                    return
                item = self._screenshot_outbox.pop(0)
            result = self._post(
                item["path"], item["data"], item["timeout"])
            item["result"][0] = (None if self._delivery_result_kind(result) == "server_error" else result)
            item["done"].set()

    def _queue_screenshot(self, path, data, timeout=2.0, wait=False):
        """Queue screenshots outside the story barrier lane, bounded in memory."""
        payload = _VNF_NATIVE_DICT_TYPE(data)
        # A `screenshot` command frame: its receipt already reported success.
        explicit = payload.pop("_explicit_capture", None) is True
        visual = payload.get("visual")
        if (_vnf_is_mapping(visual) and "motion" in visual and
                not (getattr(self._cfg, "see_visuals", False) and getattr(self._cfg, "visual_motion", False))):
            return None
        if payload.get("image") is not None:
            # Python 2 holds unicode at 2-4 bytes per character. Base64 is
            # ASCII: hold bytes, so the byte limit below counts real bytes.
            payload["image"] = _vnf_native_str(payload["image"])
        with self._screenshot_outbox_condition:
            self._screenshot_source_serial += 1
            payload["_shim_instance"] = self._source_id
            payload["_source_lane"] = "screenshot"
            payload.setdefault("_source_id", self._screenshot_source_id)
            payload.setdefault("_source_seq", self._screenshot_source_serial)
            payload.setdefault("_source_ts", _vnf_time_module.time())
            if _vnf_is_mapping(payload.get("visual")):
                visual = _VNF_NATIVE_DICT_TYPE(payload["visual"])
                self._visual_source_serial = getattr(self, "_visual_source_serial", 0) + 1
                visual["sequence"] = self._visual_source_serial
                payload["visual"] = visual
            done = _vnf_event()
            result = _VNF_NATIVE_LIST_TYPE((None,))
            item = _VNF_NATIVE_DICT_TYPE({
                "path": path,
                "data": payload,
                "timeout": timeout,
                "done": done,
                "result": result,
                "explicit": explicit,
            })
            if (not wait and self._screenshot_outbox and "visual" not in payload
                    and "visual" not in self._screenshot_outbox[-1]["data"]
                    and not self._screenshot_outbox[-1].get("explicit")):
                replaced = self._screenshot_outbox.pop()
                replaced["done"].set()
            self._screenshot_outbox.append(item)
            if "visual" in payload or _vnf_bi_any(
                    "visual" in entry["data"] for entry in self._screenshot_outbox):
                # Retain intermediate captures when possible. Missing sequence
                # numbers disclose loss at the bridge; never block the game.
                # The byte limit is the only bound. Explicit frames are
                # never evicted. Stream-only frames go first, the newest
                # included; then the oldest automatic visual frame other
                # than the newest, which is always admitted.
                try:
                    limit = int(getattr(self._cfg, "screenshot_outbox_mb", 512)) * 1024 * 1024
                except (TypeError, ValueError):
                    limit = 512 * 1024 * 1024
                while _vnf_bi_sum(len(entry["data"].get("image", ""))
                                  for entry in self._screenshot_outbox) > limit:
                    # Stream-only frames go first, the newest included:
                    # the agent sees only visual ones.
                    automatic = [entry for entry in self._screenshot_outbox
                                 if not entry.get("explicit")]
                    older = [entry for entry in automatic if entry is not item]
                    oldest = _vnf_bi_next((entry for entry in automatic if "visual" not in entry["data"]),
                                          older[0] if older else None)
                    if oldest is None:
                        break
                    self._screenshot_outbox.remove(oldest)
                    oldest["done"].set()
            self._screenshot_outbox_condition.notify()
        if not wait:
            return None
        done.wait()
        return result[0]

    def _queue_post(self, path, data, timeout=2.0, wait=False,
                    cancel_request_id=None, return_item=False, sample=None):
        """Enqueue one source-stamped mutation, optionally awaiting it.

        For ordinary synchronous barriers, ``timeout`` covers both
        queueing and the network attempt. Critical lifecycle events may
        release their caller at that elapsed-time deadline, but remain in
        the ordered lane until the bridge acknowledges their occurrence.
        The private deadline never travels with the epoch source stamp.
        """
        if getattr(self, "_closed", False):
            return None
        payload = _VNF_NATIVE_DICT_TYPE(data)
        if path == "/event" and payload.get("type") == "screenshot":
            return self._queue_screenshot(
                path, payload, timeout=timeout, wait=wait)
        critical_key = None
        if path == "/request":
            # Enrichments reuse the public request id but are distinct
            # ordered occurrences; never mutate an in-flight payload.
            critical_key = ("request", payload.get("id"), _vnf_text(_vnf_uuid_module.uuid4()))
        elif path == "/event":
            if payload.get("type") in self.LIFECYCLE_OCCURRENCES:
                # Two starts/ends may have identical payloads but belong
                # to different runs. Mint once at enqueue, then retain
                # that occurrence unchanged through delivery retries.
                critical_key = (payload["type"], _vnf_text(_vnf_uuid_module.uuid4()))
            elif (payload.get("type") in self.STORY_OCCURRENCES
                    and self._latest_value_type(payload) is None):
                # Story lines are occurrences, including repeated text.
                # Retain their original source stamp across a lost request
                # or reply; bridge source dedupe makes retry safe.
                critical_key = ("story", _vnf_text(_vnf_uuid_module.uuid4()))
            else:
                critical_key = self._critical_event_key(payload)
        elif path == "/reset":
            # A reset is an ordering barrier even if its HTTP reply is
            # lost. Retry this occurrence; source dedupe prevents a
            # second reset after a successful but unacknowledged write.
            critical_key = ("reset", _vnf_text(_vnf_uuid_module.uuid4()))
        policy_name = ("story" if critical_key is not None and critical_key[0] == "story"
                       else "lifecycle" if critical_key is not None
                       # A gap note reports loss: never itself dropped by
                       # the observation budget (the sender's policy too).
                       else "diagnostic" if path == "/event" and payload.get("type") == "delivery_gap"
                       else "observation")
        story_overflow = False
        lifecycle_overflow = False
        sent_receipt = None
        with self._outbox_condition:
            if (getattr(self, "_fast_skipped_lines", 0) and (path in ("/request", "/reset")
                    or payload.get("type") in self.LIFECYCLE_OCCURRENCES + ("game_resumed",)
                    or payload.get("type") in self.STORY_OCCURRENCES
                    and payload.get("type") != "progress_change")):
                # The fast-skip run ended here: its gap goes first.
                count, self._fast_skipped_lines = self._fast_skipped_lines, 0
                tail = self._outbox[-1] if self._outbox else None
                if (tail is not None and not tail["started"] and tail["data"].get("type") == "delivery_gap"
                        and tail["data"].get("reason") == "fast_skip"
                        and tail["data"].get("timeline_serial") == _vnf_runtime.timeline_serial):
                    # Nothing was queued since the last skip note: one note.
                    tail["data"]["count"] += count
                else:
                    self._queue_post("/event", _VNF_NATIVE_DICT_TYPE(
                        type="delivery_gap", reason="fast_skip", count=count,
                        timeline_serial=_vnf_runtime.timeline_serial))
            deadline = _vnf_clock() + _vnf_bi_max(0.0, timeout)
            latest_type = self._latest_value_type(payload)
            if payload.get("type") == "progress_change" and policy_name == "story":
                if sample is not None or len(self._story_event_items) >= self._story_event_limit:
                    # Overflow progress is a state sample. Even if the story
                    # queue drained, a retry must check its original revision
                    # and epoch below before it can follow a newer edge.
                    policy_name, critical_key, latest_type = "observation", None, "progress_change"
                else:
                    # This edge supersedes a held restored progress sample.
                    self._sample_serial += 1
                    self._sample_revisions["progress_change"] = self._sample_serial
            if policy_name == "observation" and latest_type is not None:
                if sample is None:
                    self._sample_serial += 1
                    sample = (self._sample_serial, self._sample_epoch)
                    self._sample_revisions[latest_type] = self._sample_serial
                elif not self._sample_is_current(payload, sample):
                    return None  # A newer sample or a timeline boundary replaced it.
            else:
                sample = None
            retained = (self._story_event_items if policy_name == "story" else self._critical_event_items)
            limit = self._story_event_limit if policy_name == "story" else self._critical_event_limit
            if path == "/request":
                # Reserve publication for the current decision independently
                # of receipt capacity: one in-flight request and one queued
                # latest view. A replacement/enrichment may supersede only
                # an unsent view, never mutate a request being retried.
                for queued in list(self._outbox):
                    if queued["path"] == "/request" and not queued["started"]:
                        queued["cancelled"] = True
                        queued["done"].set()
                        self._outbox.remove(queued)
                        retained.pop(queued["critical_key"], None)
            if policy_name == "story" and len(retained) >= limit:
                # Reserve one bounded diagnostic outside the story budget.
                # Mutate it only while queued, never after its first send.
                _vnf_log("Story outbox full; recording a transcript gap.")
                if self._story_gap_item is not None and not self._story_gap_item["started"]:
                    # A replaceable request or sample between lost rows
                    # cannot consume another reserve. Report the first
                    # loss before that request, never move it beyond it.
                    summary = self._story_gap_item["data"]
                    summary["count"] += 1
                    for field in ("action_id", "timeline_serial", "startup"):
                        if summary.get(field) != payload.get(field):
                            summary.pop(field, None)
                    return None
                story_overflow = True
                payload = self._story_gap_payload(payload, "queue_full")
                policy_name, critical_key = "diagnostic", None
                wait = False  # Never expire a diagnostic with its dropped caller.
            item = None
            if critical_key is not None:
                item = retained.get(critical_key)
            while (item is None
                   and critical_key is not None
                   and path != "/request"
                   and _vnf_bi_sum(1 for key in retained if key[0] != "request") >= limit):
                remaining = deadline - _vnf_clock()
                if (getattr(self, "_closed", False) or remaining <= 0
                        or (not wait and _vnf_threading_module.current_thread() is self._engine_thread)):
                    if getattr(self, "_closed", False):
                        return None
                    # One reserved diagnostic survives receipt congestion.
                    # Coalesce only before its first send; an in-flight
                    # source occurrence must stay immutable across retries.
                    gap = self._lifecycle_gap_item
                    if gap is not None and not gap["started"]:
                        if self._outbox[-1] is not gap:
                            # This summary has no operation/timeline owner.
                            # Keep it after the latest loss, particularly a
                            # reset that would erase an earlier warning.
                            # Its old position was never sent or accepted.
                            self._outbox.remove(gap)
                            self._source_event_serial += 1
                            gap["data"]["_source_seq"] = self._source_event_serial
                            gap["data"]["_source_ts"] = _vnf_time_module.time()
                            self._outbox.append(gap)
                        gap["data"]["count"] += 1
                        return None
                    _vnf_log("Critical bridge outbox full; recording a lifecycle delivery gap.")
                    lifecycle_overflow = True
                    payload = _VNF_NATIVE_DICT_TYPE(type="delivery_gap", reason="critical_queue_full", count=1)
                    path, policy_name, critical_key, wait = "/event", "diagnostic", None, False
                    break
                # Backpressure is preferable to dropping a unique
                # lifecycle event. Command polling cannot outrun this
                # indefinitely because every result passes this gate.
                self._outbox_condition.wait(0.25)
                item = retained.get(critical_key)
            while (item is None
                   and policy_name == "observation"
                   and _vnf_bi_sum(1 for queued in self._outbox
                           if queued.get("delivery_policy") == "observation") >= self._outbox_limit):
                snapshot = payload.get("type") in self.SNAPSHOT_EVENTS
                replaced = None
                if snapshot and not wait:
                    # Only unsent snapshots in this trailing observation
                    # segment can be replaced. Never move a snapshot past
                    # a story/request/receipt boundary or alter a retry.
                    for queued in _vnf_bi_reversed(self._outbox):
                        if queued.get("delivery_policy") != "observation":
                            break
                        if (not queued["started"] and not queued["wait"]
                                and queued["data"].get("type") == payload.get("type")):
                            replaced = queued
                            break
                if replaced is not None:
                    self._outbox.remove(replaced)
                    replaced["cancelled"] = True
                    replaced["done"].set()
                    break
                remaining = deadline - _vnf_clock()
                if remaining <= 0:
                    if snapshot:
                        self._snapshot_republish_needed = True
                    self._retain_republish(payload, sample=sample)
                    _vnf_log(
                        u"Bridge outbox full; dropping {0}.".format(path))
                    return None
                if not wait and _vnf_threading_module.current_thread() is self._engine_thread:
                    if snapshot:
                        self._snapshot_republish_needed = True
                    self._retain_republish(payload, sample=sample)
                    _vnf_log(u"Bridge outbox full; dropping asynchronous {0}.".format(path))
                    return None
                self._outbox_condition.wait(remaining)
            if item is None:
                if sample is not None:
                    # A newer sample supersedes a lost older one.
                    self._republish_events[:] = [row for row in self._republish_events
                                                 if row[2].get("type") != payload.get("type")]
                self._source_event_serial += 1
                payload["_shim_instance"] = self._source_id
                payload["_source_lane"] = "story"
                payload.setdefault("_source_id", self._source_id)
                payload.setdefault("_source_seq", self._source_event_serial)
                payload.setdefault("_source_ts", _vnf_time_module.time())
                done = _vnf_event()
                result = _VNF_NATIVE_LIST_TYPE((None,))
                item = _VNF_NATIVE_DICT_TYPE({
                    "path": path,
                    "data": payload,
                    "timeout": timeout,
                    "done": done,
                    "result": result,
                    "wait": wait,
                    "deadline": deadline,
                    "started": False,
                    "cancelled": False,
                    "critical_key": critical_key,
                    "delivery_policy": policy_name,
                    "sample": sample,
                })
                self._outbox.append(item)
                if critical_key is not None:
                    retained[critical_key] = item
                    if path != "/request":
                        # A retained row (in particular a reset) starts a
                        # new segment. Both retained budgets are bounded.
                        self._story_gap_item = None
                if lifecycle_overflow:
                    self._lifecycle_gap_item = item
                elif story_overflow:
                    self._story_gap_item = item
                notify = getattr(self._outbox_condition, "notify_all", None)
                (notify or self._outbox_condition.notifyAll)()
            else:
                done = item["done"]
                result = item["result"]
                if path == "/event" and payload.get("type") == "command_result":
                    # Same receipt key: an unsent
                    # occurrence carries the newer receipt; once sent, the
                    # nonce cache must replay what the bridge received.
                    if not item["started"]:
                        replacement = _VNF_NATIVE_DICT_TYPE(payload)
                        for key in ("_shim_instance", "_source_lane", "_source_id", "_source_seq", "_source_ts"):
                            if key in item["data"]:
                                replacement[key] = item["data"][key]
                        item["data"] = replacement
                    else:
                        sent_receipt = item["data"]
        if sent_receipt is not None:
            try:
                nonce = sent_receipt.get("nonce")
                def public(row):
                    return dict((key, value) for key, value in row.items()
                                if not _vnf_text(key).startswith("_"))
                # The worker may already have substituted a refusal, or a
                # later phase may have completed while this item was in flight.
                with _vnf_runtime.command_result_lock:
                    cached = _vnf_command_result_cache.get(nonce)
                    if cached is None or public(cached) == public(payload):
                        _vnf_remember_command_result(nonce, sent_receipt)
            except Exception:
                pass
        if story_overflow or lifecycle_overflow:
            return None
        if not wait:
            return item if return_item else None
        remaining = _vnf_bi_max(0.0, deadline - _vnf_clock())
        if remaining:
            done.wait(remaining)
        if not done.is_set():
            with self._outbox_condition:
                if not item["started"] and critical_key is None:
                    item["cancelled"] = True
                    try:
                        self._outbox.remove(item)
                    except ValueError:
                        pass
                    done.set()
                    _notify_all = getattr(
                        self._outbox_condition, "notify_all", None)
                    if _notify_all is None:
                        _notify_all = self._outbox_condition.notifyAll
                    _notify_all()
            # A started urllib operation was given only the remaining
            # deadline as its timeout. Allow it a short scheduling grace,
            # but never let a failed worker wedge the Ren'Py interaction.
            done.wait(0.25)
        if (not done.is_set()
                and (item["started"] or critical_key is not None)):
            return (self.POST_ACCEPTANCE_UNKNOWN, item)
        return result[0]

    def take_snapshot_retry(self):
        """Let the engine resample a rejected snapshot, never replay stale UI.

        Lost state samples (LATEST_VALUE_EVENTS) are queued again here.
        """
        with self._outbox_condition:
            needed = self._snapshot_republish_needed
            self._snapshot_republish_needed = False
            lost = _VNF_NATIVE_LIST_TYPE(self._republish_events)
            del self._republish_events[:]
        for revision, epoch, payload in lost:
            # Admission checks the revision again under the lock.
            self._queue_post("/event", payload, sample=(revision, epoch))
        return needed

    def _latest_value_type(self, payload):
        """The state sample type a payload carries, else None.

        A restored progress row restates the current node after a load
        or rollback; it is a latest value, not an edge told in story order.
        """
        event_type = payload.get("type")
        if event_type in self.LATEST_VALUE_EVENTS or (
                event_type == "progress_change" and payload.get("restored") is True):
            return event_type
        return None

    def _sample_is_current(self, payload, sample):
        """Whether a state sample is still its type's newest, on this timeline (lock held)."""
        return (sample is not None and sample[1] == self._sample_epoch
                and sample[0] == self._sample_revisions.get(payload.get("type")))

    def _retain_republish(self, payload, rejected=False, sample=None):
        """Keep a lost state sample for the republish path (lock held).

        A rejected payload would be rejected again. A sample is kept only
        while it is the newest one admitted for its type on the current
        timeline, however late its delivery failure is processed.
        """
        event_type = payload.get("type")
        if rejected or not self._sample_is_current(payload, sample):
            return
        # The resend keeps the position it was queued at (minted now if it
        # never reached the outbox), so the bridge can tell whether later
        # story overtook it; the flag is only a hint of why it was resent.
        # Source dedup absorbs a resend of an accepted original.
        self._republish_events[:] = [row for row in self._republish_events
                                     if row[2].get("type") != event_type]
        held = _VNF_NATIVE_DICT_TYPE(
            (key, value) for key, value in payload.items()
            if key not in ("_shim_instance", "_source_lane"))
        if held.get("_source_seq") is None:
            self._source_event_serial += 1
            held.update(_source_id=self._source_id, _source_seq=self._source_event_serial,
                        _source_ts=_vnf_time_module.time())
        held["late_delivery"] = "connection"
        self._republish_events.append((sample[0], sample[1], held))
        self._snapshot_republish_needed = True

    def _adopt_predecessor_story(self, previous):
        """Take over the story a restarted runtime never delivered.

        Each row (and a transcript gap, also one mid-send) keeps its source
        stamp, its story position; the bridge's source dedup drops one that
        did arrive. An ending, and the final receipt of a command (the act
        that restarted the game ran), are handed over the same way. The handover
        stops at a reset, load or lifecycle item it cannot deliver: a title
        return or exit row there, story beyond it, or story over the budget
        becomes one runtime_restart gap. Held state samples belong to the
        old timeline and are dropped.
        """
        condition = getattr(previous, "_outbox_condition", None)
        if condition is None:
            return
        with condition:
            # This runtime's own positions must not collide with handed rows.
            self._source_event_serial = int(getattr(previous, "_source_event_serial", 0) or 0)
            # A fast-skip run still unreported continues in this runtime.
            self._fast_skipped_lines = (int(getattr(self, "_fast_skipped_lines", 0) or 0)
                                        + int(getattr(previous, "_fast_skipped_lines", 0) or 0))
            previous._fast_skipped_lines = 0
            items, seen = _VNF_NATIVE_LIST_TYPE(), _VNF_NATIVE_SET_TYPE()
            inflight = getattr(previous, "_outbox_inflight", None)
            for item in (_VNF_NATIVE_LIST_TYPE([inflight] if inflight is not None else [])
                         + _VNF_NATIVE_LIST_TYPE(getattr(previous, "_outbox", ()))
                         + _VNF_NATIVE_LIST_TYPE(getattr(previous, "_story_event_items", {}).values())):
                data = item.get("data") or {}
                if (_vnf_bi_id(item) in seen or item.get("cancelled") or "accepted_result" in item
                        or _vnf_bi_type(data.get("_source_seq")) is not int):
                    continue
                seen.add(_vnf_bi_id(item))
                items.append(item)
                item["cancelled"] = True
            del previous._outbox[:]
            previous._story_event_items.clear()
        items.sort(key=lambda item: item["data"]["_source_seq"])
        carried, lost = _VNF_NATIVE_LIST_TYPE(), _VNF_NATIVE_LIST_TYPE()
        boundary, carried_story = False, 0
        for item in items:
            data = item["data"]
            if data.get("type") == "ending":
                # Told like story: which ending was reached is not inferred
                # again. Source dedup drops one that did arrive.
                (lost if boundary else carried).append(data)
            elif data.get("type") == "command_result":
                if not boundary and data.get("nonce") is not None and not data.get("execution_pending"):
                    carried.append(data)
            elif (item.get("path") == "/reset" or data.get("type") in self.LIFECYCLE_OCCURRENCES
                    or data.get("type") in ("game_resumed", "load_ready")):
                if data.get("type") in ("left_to_title", "process_exiting"):
                    lost.append(data)  # A row the agent would have seen.
                boundary = True  # Never join story across a boundary that is not delivered.
            elif item.get("delivery_policy") == "story" or data.get("type") == "delivery_gap":
                if boundary or carried_story >= self._story_event_limit:
                    lost.append(data)
                else:
                    carried.append(data)
                    carried_story += 1
        gaps = _VNF_NATIVE_LIST_TYPE()
        lost_count = _vnf_bi_sum(self._gap_weight(data) for data in lost)
        if lost_count:
            gaps.append(self._story_gap_payload(lost[0], "runtime_restart", lost_count))
            _vnf_log(u"Restart: {0} undelivered story row(s) could not be handed over; recording a transcript gap.".format(lost_count))
        for data in carried + gaps:
            payload = _VNF_NATIVE_DICT_TYPE(data)
            policy = ("diagnostic" if payload.get("type") == "delivery_gap"
                      else "lifecycle" if payload.get("type") in ("ending", "command_result") else "story")
            if policy == "story":
                payload["late_delivery"] = "restart"  # A hint; the bridge decides lateness.
            payload["_shim_instance"] = self._source_id
            critical_key = (None if policy == "diagnostic" else
                            self._critical_event_key(payload) if payload.get("type") == "command_result" else
                            ("story" if policy == "story" else payload["type"], _vnf_text(_vnf_uuid_module.uuid4())))
            item = _VNF_NATIVE_DICT_TYPE(path="/event", data=payload, timeout=2.0, done=_vnf_event(),
                result=_VNF_NATIVE_LIST_TYPE((None,)), wait=False, deadline=_vnf_clock(),
                started=False, cancelled=False, critical_key=critical_key,
                delivery_policy=policy, sample=None)
            self._outbox.append(item)
            if policy == "story":
                self._story_event_items[critical_key] = item
            elif policy == "lifecycle":
                self._critical_event_items[critical_key] = item

    def drop_republish(self):
        """A timeline boundary: held and in-flight samples describe the old timeline."""
        with self._outbox_condition:
            del self._republish_events[:]
            self._sample_epoch += 1

    def cancel_request_retry(self, request_id):
        """A closed local interaction no longer needs publication."""
        with self._outbox_condition:
            for key, item in list(self._critical_event_items.items()):
                if key[0] == "request" and key[1] == request_id:
                    item["cancelled"] = True
                    item["done"].set()
            notify = getattr(self._outbox_condition, "notify_all", None)
            (notify or self._outbox_condition.notifyAll)()

    def has_pending_critical_events(self):
        """Whether command execution must pause behind a delivery barrier."""
        with self._outbox_condition:
            return self._disabled_drag_terminal is not None or _vnf_bi_any(self.DELIVERY_POLICIES[item.get("delivery_policy", "lifecycle")]["blocks_commands"]
                       for item in self._critical_event_items.values())

    def _critical_event_key(self, event):
        """Return the stable identity for an event that must be retried."""
        event_type = event.get("type")
        if event_type == "load_ready":
            return (event_type, event.get("restore_id"))
        if event_type == "game_resumed" and event.get("reason") == "load":
            return (event_type, event.get("restore_id"))
        if event_type == "game_resumed" and event.get("reason") == "rollback":
            return (event_type, "rollback", event.get("timeline_serial"))
        if event_type in ("choice_resolved", "choice_withdrawn", "input_resolved", "input_blocked"):
            identity = event.get("request_id")
        elif event_type == "game_state" and event.get("click_completed_nonce"):
            return (event_type, event["click_completed_nonce"], "click_rendered")
        elif event_type == "game_state" and event.get("drag_completed_nonce"):
            return (event_type, event["drag_completed_nonce"], "drag_rendered")
        elif event_type == "command_result":
            identity = event.get("nonce")
            if identity is not None and "execution_pending" in event:
                if event.get("operation") == "drag":
                    return (event_type, identity, "drag", event.get("drag_phase"), event.get("outcome"))
                if event.get("observation_unconfirmed") is True and event.get("click_executed") is True:
                    return (event_type, identity, "render_unconfirmed")
                if event.get("navigation_entered"):
                    return (event_type, identity, "navigation_entered")
                return (event_type, identity, "scheduled" if event["execution_pending"] else "executed")
        else:
            return None
        if identity is None:
            return None
        return (event_type, identity)

    def _get(self, path, params=None, timeout=1.0):
        if (not _VNF_HAS_URLLIB or not self._cfg.enabled
                or self._closed):
            return None
        try:
            url = self._url(path)
            if params:
                qs = _vnf_urllib_parse.urlencode(params)
                url = url + "?" + qs
            req = _vnf_urllib_request.Request(
                url, None, self._auth_headers(with_content_type=False))
            resp = _vnf_urllib_request.urlopen(req, timeout=timeout)
            return _vnf_json_module.loads(resp.read().decode("utf-8"))
        except Exception as e:
            if self._retire_slot(int(getattr(e, "code", 0) or 0)):
                return None
            if self._cfg.debug:
                _vnf_tb_module.print_exc()
            return None

    # -- high level API --

    # Context-scoped dedup: tracks dialogue/narration/choice text
    # emitted since the last context change.  Screen_content events
    # have matching texts stripped (buttons always pass through).
    # Unlike TTL-based dedup, this survives long pauses and NVL
    # accumulation — text stays tracked until the scene changes.
    _scene_texts = __import__("collections").OrderedDict()
    _request_caption_texts = set()

    def _remember_scene_text(self, text):
        self._scene_texts.pop(text, None)
        self._scene_texts[text] = None
        while len(self._scene_texts) > 512:
            self._scene_texts.popitem(last=False)

    def _dedup_event(self, event):
        """Dedup layer: strips duplicate text from screen_content events.

        Dialogue, narration, and choice events record their text.
        Screen_content events have matching texts stripped (buttons kept).
        Context changes clear the tracking set.
        All other events pass through unchanged.
        """
        etype = event.get("type", "")
        # Label callbacks can run before the late-init event pipeline.
        if "_vnf_stamp_startup_event" not in globals():
            return event
        event = _vnf_stamp_startup_event(event)
        event = _vnf_restore_event(event)

        # Context change — clear tracked text for fresh scene.
        if etype == "context":
            self._scene_texts.clear()
            self._request_caption_texts.clear()
            return event

        if etype in ("game_started", "game_resumed", "mod_loaded"):
            self._scene_texts.clear()
            self._request_caption_texts.clear()
        elif etype in ("choice_resolved", "choice_withdrawn", "input_resolved"):
            self._request_caption_texts.clear()

        if etype == "dialogue":
            text = (event.get("text") or event.get("what", "")).strip()
            if text:
                self._remember_scene_text(text)
                who = event.get("character") or event.get("who")
                if who:
                    self._remember_scene_text("%s: %s" % (who, text))
            return event

        if etype == "narration":
            text = event.get("text", "").strip()
            if text:
                self._remember_scene_text(text)
            return event

        if etype in ("choice_request", "input_request"):
            for c in event.get("choices", []):
                label = (c if isinstance(c, basestring)
                         else c.get("label", ""))
                if label:
                    self._remember_scene_text(
                        (_vnf_stringify(label) or "").strip())
            for item in event.get("full_items", []):
                label = item.get("label", "")
                if label:
                    self._remember_scene_text(
                        (_vnf_stringify(label) or "").strip())
            return event

        if etype == "screen_content":
            texts = event.get("texts", [])
            if texts:
                filtered = []
                for t in texts:
                    ts = t.strip()
                    if not ts:
                        continue
                    # Captions travel inside choice_request so they cannot
                    # race the menu. Suppress only that exact prompt;
                    # short choices such as "No" must not hide prose.
                    if ts in self._request_caption_texts:
                        continue
                    # Exact match.
                    if ts in self._scene_texts:
                        continue
                    filtered.append(t)
                event = dict(event, texts=filtered)
            return event

        return event

    def _prepare_event(self, event, cache_receipt=True):
        try:
            # Freeze before queueing or caching: a mod can return mutable,
            # non-JSON values. Local encoding errors are not bridge faults.
            event = _vnf_json_module.loads(_vnf_encode_wire(event))
        except (TypeError, ValueError, UnicodeError, OverflowError, RuntimeError):
            if _vnf_is_mapping(event) and event.get("type") == "command_result":
                command, nonce = event.get("command"), event.get("nonce")
                applied = event.get("execution_applied")
                if applied is not True and applied is not False:
                    applied = (True if event.get("success") is True
                               and event.get("execution_pending") is not True else None)
                event = _vnf_receipt("unknown", success=False, execution_pending=False,
                    execution_applied=applied,
                    reason="unserializable_payload",
                    error="The command result could not be encoded. Do not repeat the command without checking its effects.")
                if isinstance(command, basestring):
                    try:
                        _vnf_validate_json_strings(command)
                        event["command"] = command
                    except (UnicodeError, ValueError):
                        pass
                if isinstance(nonce, basestring):
                    try:
                        _vnf_validate_json_strings(nonce)
                        event["nonce"] = nonce
                    except (UnicodeError, ValueError):
                        pass
            else:
                event = dict(type="delivery_gap", reason="unserializable_payload", count=1)
        if not _vnf_is_mapping(event):
            event = dict(type="delivery_gap", reason="unserializable_payload", count=1)
        event = dict(event, timeline_serial=_vnf_runtime.timeline_serial)
        if (event.get("type") in ("dialogue", "narration", "say")
                and "main_menu_context" not in event):
            # Rule D2, stamped once when first emitted, in both directions:
            # the bridge's context event lags the say, so this fact, not
            # the last sampled context, says whether the line is gameplay.
            # (A cached row keeps the stamp it was first sent with.)
            try:
                event["main_menu_context"] = bool(getattr(renpy.store, "main_menu", False))
            except Exception:
                pass  # Advisory; the bridge falls back to its context sample.
        with self._outbox_condition:
            event = self._dedup_event(event)
        remember = globals().get("_vnf_remember_command_result")
        if cache_receipt and callable(remember):
            remember(event.get("nonce"), event)
        return event

    def note_fast_skipped_line(self):
        """Count a line the engine's fast skip passed without showing it."""
        with self._outbox_condition:
            self._fast_skipped_lines += 1

    def push_event(self, event, return_item=False):
        """Push a game event to the bridge (async, non-blocking)."""
        if not self._cfg.enabled:
            return
        item = None
        if return_item:
            # The retrying publisher advances its cache only on admission.
            event = self._prepare_event(event, cache_receipt=False)
            item = self._queue_post("/event", event, wait=False, return_item=True)
            if item is None:
                return None
        else:
            event = self._prepare_event(event)
            self._post_async("/event", event)
        note = globals().get("_vnf_note_story_mark")  # Rewind landings.
        if _vnf_threading_module.current_thread() is self._engine_thread:
            if note is not None:
                note(event)
            if _vnf_event_hooks:
                _vnf_fire_event_hooks(event)
        return item

    def _wait_for_delivery(self, exiting=False):
        """Only process exit may wait for storage/network on the engine thread.

        The outbox is already an ordered barrier. Waiting for its worker
        during load, rollback, requests or receipts adds no ordering proof.
        """
        return exiting or _vnf_threading_module.current_thread() is not self._engine_thread

    def push_event_sync(self, event):
        """Publish an ordered event barrier; background callers may wait."""
        if not self._cfg.enabled:
            return
        event = self._prepare_event(event)
        self._queue_post("/event", event, wait=self._wait_for_delivery())
        note = globals().get("_vnf_note_story_mark")  # Rewind landings.
        if _vnf_threading_module.current_thread() is self._engine_thread:
            if note is not None:
                note(event)
            if _vnf_event_hooks:
                _vnf_fire_event_hooks(event)

    def push_request(self, req_type, req_id=None, **kwargs):
        """Push an interaction request. Returns the request ID.
        If req_id is given, reuses it (for enrichment updates)."""
        if req_id is None:
            req_id = _vnf_uuid_module.uuid4().hex
        event = dict(type=req_type, id=req_id, **kwargs)
        event["logical_request_id"] = (kwargs.get("logical_request_id")
            or kwargs.get("reissue_root_request_id")
            or kwargs.get("reissued_from_request_id") or req_id)
        event["timestamp"] = _vnf_time_module.time()
        event["timeline_serial"] = _vnf_runtime.timeline_serial
        event["interaction_owner"] = _vnf_context_token()
        try:
            # Rule D2 (an age gate, a name prompt), stamped both ways.
            event["main_menu_context"] = bool(getattr(renpy.store, "main_menu", False))
        except Exception:
            pass
        try:
            # Snapshot the same wire representation as event publication,
            # before a mod can mutate it or the retry worker sees it.
            event = _vnf_json_module.loads(_vnf_encode_wire(event))
        except (TypeError, ValueError, UnicodeError, OverflowError, RuntimeError):
            _vnf_log("Interaction request could not be encoded; its publication was refused locally.")
            self.push_event(dict(type="delivery_gap", reason="unserializable_payload", count=1))
            return None
        if req_type == "choice_request":
            captions = set()
            for item in event.get("full_items", []):
                if (_vnf_is_mapping(item)
                        and item.get("is_caption")):
                    label = _vnf_stringify(item.get("label")) or ""
                    if label.strip():
                        captions.add(label.strip())
            self._request_caption_texts = _VNF_NATIVE_SET_TYPE(captions)
        else:
            self._request_caption_texts = _VNF_NATIVE_SET_TYPE()
        # Requests use /request directly, bypassing push_event hooks.
        # A choice-only playthrough is still evidence of gameplay.
        event = _vnf_stamp_startup_event(event)
        _vnf_note_gameplay_event(event)
        _vnf_restore_request(event)
        note = globals().get("_vnf_note_story_mark")  # A decision, for rewind landings.
        if note is not None and _vnf_threading_module.current_thread() is self._engine_thread:
            note(event, request=True)
        # Requests share the event outbox so every preceding narration or
        # state sample reaches the bridge before the decision boundary.
        self._queue_post("/request", event, wait=self._wait_for_delivery())
        # Publication shares the bounded retry/recovery lane. The same
        # item, id and source occurrence survive an uncertain response.
        return req_id

    def poll_command(self):
        """
        Poll the bridge for a pending command.
        Returns the command dict if available, else None.
        """
        data = self._get("/command", timeout=self.command_poll_timeout)
        if data and data.get("command") is not None:
            return data["command"]
        return None

    def notify_process_exiting(self, reason):
        """The process is exiting (quit callback or atexit); death unverified."""
        if getattr(self, "_exit_notified", False):
            return
        self._exit_notified = True
        event = dict(type="process_exiting", reason=reason, timestamp=_vnf_time_module.time())
        # Bounded exit flush also drains earlier receipts.
        self._queue_post("/event", event, timeout=3.0,
            wait=self._wait_for_delivery(True))

    def reset_bridge(self, cause_nonce=None, carry_story=False, keep_history=False):
        """Reset all bridge state (transcript, pending requests, commands).
        Called on mod load to clear stale state from previous game cycles.

        ``carry_story`` keeps the previous cycle's final story lines for
        a game's own utter_restart: an agent may not have read the lines
        shown just before the restart yet. ``keep_history``
        keeps the transcript's story rows across an agent's load, as a
        load from the game's own menu does.
        """
        body = {"cause_nonce": cause_nonce}
        if carry_story:
            body["carry_story"] = True
        if keep_history:
            body["keep_history"] = True
        return self._queue_post("/reset", body, timeout=2.0,
            wait=self._wait_for_delivery())

