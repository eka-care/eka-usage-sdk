"""Background forwarder that mirrors agent token usage to Flexprice.

Design
------
* ``enqueue`` is O(1) and never blocks: it puts the event on a bounded
  in-memory queue (dropping + reporting via ``on_error`` when full).
* A single daemon thread drains the queue in batches. For every new workspace it
  first calls jugaad (``POST /onboarding/api/v1/flexprice/metering-customer/``).
  Jugaad creates the Flexprice customer (``external_id = workspace_id``) and
  its agent-metering subscription. The SDK knows no plan ids.
* No event is sent for a workspace until jugaad has confirmed its customer and
  subscription: Flexprice does not count usage that arrives before them. Until
  then the workspace's events are held in memory (at most
  ``max_pending_per_workspace``; the oldest are dropped and reported past that)
  and setup is retried after a cool-down. Confirmed workspaces are cached for
  the life of the process, and their events go to ``POST /events/bulk``.
* On shutdown setup is tried once more for workspaces still waiting; events
  that still cannot be sent are dropped and reported.
* All HTTP goes through an injectable ``transport`` so tests never hit the
  network. The default transport uses only the standard library.
"""

import json
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from .constants import (
    FLEXPRICE_BASE_URL,
    FLEXPRICE_BATCH_SIZE,
    FLEXPRICE_EVENT_NAME,
    FLEXPRICE_FLUSH_INTERVAL_S,
    FLEXPRICE_HTTP_TIMEOUT_S,
    FLEXPRICE_MAX_PENDING_PER_WORKSPACE,
    FLEXPRICE_MAX_QUEUE,
    FLEXPRICE_SETUP_RETRY_S,
    JUGAAD_METERING_CUSTOMER_PATH,
    SDK_VERSION,
)

# (method, url, headers, json_body) -> (status_code, parsed_json_or_None)
Transport = Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Tuple[int, Any]]

_RETRYABLE = (429, 500, 502, 503, 504)


class FlexpriceError(Exception):
    pass


def _urllib_transport(timeout: float) -> Transport:
    def send(method: str, url: str, headers: Dict[str, str], body: Optional[Dict[str, Any]]):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read() or b""
            status = e.code
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return status, parsed

    return send


class FlexpriceForwarder:
    def __init__(
        self,
        api_key: str,
        jugaad_base_url: str,
        on_error: Optional[Callable[[Exception, Optional[Dict[str, Any]]], None]] = None,
        debug: bool = False,
        transport: Optional[Transport] = None,
        flush_interval: float = FLEXPRICE_FLUSH_INTERVAL_S,
        batch_size: int = FLEXPRICE_BATCH_SIZE,
        max_queue: int = FLEXPRICE_MAX_QUEUE,
        setup_retry_s: float = FLEXPRICE_SETUP_RETRY_S,
        max_pending_per_workspace: int = FLEXPRICE_MAX_PENDING_PER_WORKSPACE,
        base_url: str = FLEXPRICE_BASE_URL,
    ) -> None:
        if not jugaad_base_url:
            raise ValueError("jugaad_base_url is required: events are only sent once jugaad has set up the customer")
        self._base = base_url.rstrip("/")
        self._headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": f"eka-usage-sdk-py/{SDK_VERSION}",
        }
        self._jugaad_url = jugaad_base_url.rstrip("/") + JUGAAD_METERING_CUSTOMER_PATH
        self._on_error = on_error
        self._debug = debug
        self._send = transport or _urllib_transport(FLEXPRICE_HTTP_TIMEOUT_S)
        self._flush_interval = flush_interval
        self._batch_size = batch_size
        self._setup_retry_s = setup_retry_s
        self._max_pending = max_pending_per_workspace

        self._q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=max_queue)
        self._ready: Set[str] = set()
        self._setup_failed_at: Dict[str, float] = {}
        # events of workspaces jugaad has not confirmed yet, oldest first
        self._pending: Dict[str, Deque[Dict[str, Any]]] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="eka-usage-sdk-flexprice", daemon=True
        )
        self._thread.start()

    # ---------------------------------------------------------------- public

    def enqueue(
        self,
        workspace_id: str,
        metric_type: str,
        quantity: float,
        service_name: str,
        ts: str,
    ) -> None:
        if self._stop.is_set():
            return
        event = {
            "event_id": str(uuid.uuid4()),
            "event_name": FLEXPRICE_EVENT_NAME,
            "external_customer_id": workspace_id,
            "timestamp": ts,
            "source": service_name,
            "properties": {
                "metric_type": metric_type,
                "quantity": float(quantity),
                "service_name": service_name,
            },
        }
        try:
            self._q.put_nowait(event)
        except queue.Full:
            self._report(
                FlexpriceError("flexprice queue full, event dropped"),
                {"workspace_id": workspace_id, "metric_type": metric_type},
            )

    def shutdown(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._thread.join(timeout)

    # ---------------------------------------------------------------- worker

    def _run(self) -> None:
        while True:
            batch = self._collect()
            if batch or self._pending:
                try:
                    self._process(batch)
                except Exception as e:  # never let the worker die
                    self._report(e, {"phase": "flexprice_process"})
            if self._stop.is_set() and self._q.empty():
                self._final_flush()
                return

    def _final_flush(self) -> None:
        if not self._pending:
            return
        try:
            self._process([], force_setup=True)
        except Exception as e:
            self._report(e, {"phase": "flexprice_process"})
        for ws, events in self._pending.items():
            self._report(
                FlexpriceError("flexprice customer not set up by shutdown, events dropped"),
                {"phase": "flexprice_setup", "workspace_id": ws, "dropped": len(events)},
            )
        self._pending.clear()

    def _collect(self) -> List[Dict[str, Any]]:
        batch: List[Dict[str, Any]] = []
        deadline = time.monotonic() + self._flush_interval
        while len(batch) < self._batch_size:
            remaining = deadline - time.monotonic()
            if self._stop.is_set():
                remaining = 0  # draining: take what is already queued
            try:
                if remaining <= 0:
                    batch.append(self._q.get_nowait())
                else:
                    batch.append(self._q.get(timeout=remaining))
            except queue.Empty:
                break
        return batch

    def _process(self, batch: List[Dict[str, Any]], force_setup: bool = False) -> None:
        ready: List[Dict[str, Any]] = []
        for event in batch:
            ws = event["external_customer_id"]
            if ws in self._ready:
                ready.append(event)
            else:
                self._hold(ws, event)
        for ws in list(self._pending):
            if self._ensure_workspace(ws, force=force_setup):
                ready.extend(self._pending.pop(ws))
        for i in range(0, len(ready), self._batch_size):
            self._ingest(ready[i : i + self._batch_size])

    def _hold(self, ws: str, event: Dict[str, Any]) -> None:
        held = self._pending.setdefault(ws, deque())
        if len(held) >= self._max_pending:
            held.popleft()
            self._report(
                FlexpriceError("flexprice customer not set up yet, too many held events; oldest dropped"),
                {"phase": "flexprice_setup", "workspace_id": ws, "dropped": 1},
            )
        held.append(event)

    # ---------------------------------------------------- workspace setup

    def _ensure_workspace(self, ws: str, force: bool = False) -> bool:
        """True once jugaad has confirmed the workspace's customer + subscription."""
        if ws in self._ready:
            return True
        failed_at = self._setup_failed_at.get(ws)
        if (
            not force
            and failed_at is not None
            and time.monotonic() - failed_at < self._setup_retry_s
        ):
            return False
        try:
            self._provision(ws)
        except Exception as e:
            self._setup_failed_at[ws] = time.monotonic()
            self._report(e, {"phase": "flexprice_setup", "workspace_id": ws})
            return False
        self._ready.add(ws)
        self._setup_failed_at.pop(ws, None)
        return True

    def _provision(self, ws: str) -> None:
        """Ask jugaad to create the Flexprice customer and subscription.

        Jugaad owns the plan id and the provisioning rules. The call is
        idempotent, and the jwt-payload header carries the workspace as b-id,
        the same way the gateway does for internal calls.
        """
        headers = {
            "Content-Type": "application/json",
            "User-Agent": self._headers["User-Agent"],
            "jwt-payload": json.dumps({"b-id": ws}),
        }
        status, body = self._send("POST", self._jugaad_url, headers, {})
        if status != 200:
            raise FlexpriceError(f"jugaad metering-customer failed: {status} {body}")

    # ---------------------------------------------------------------- ingest

    def _ingest(self, batch: List[Dict[str, Any]]) -> None:
        last: Tuple[int, Any] = (0, None)
        for attempt in range(3):
            try:
                last = self._request("POST", "/events/bulk", {"events": batch})
            except Exception as e:  # network error / timeout
                last = (0, str(e))
            if 200 <= last[0] < 300:
                if self._debug:
                    print(f"[eka-usage-sdk] flexprice ingested {len(batch)} events")
                return
            if last[0] and last[0] not in _RETRYABLE:
                break
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
        self._report(
            FlexpriceError(f"flexprice ingest failed: {last[0]} {last[1]}"),
            {"phase": "flexprice_ingest", "dropped": len(batch)},
        )

    # ---------------------------------------------------------------- helpers

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None):
        return self._send(method, self._base + path, self._headers, body)

    def _report(self, exc: Exception, ctx: Optional[Dict[str, Any]]) -> None:
        if self._debug:
            print(f"[eka-usage-sdk] flexprice error: {exc} ctx={ctx}")
        if self._on_error is not None:
            try:
                self._on_error(exc, ctx)
            except Exception:
                pass
