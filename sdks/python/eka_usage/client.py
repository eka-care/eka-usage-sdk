import json
import os
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from .constants import (
    DEFAULT_ACKS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_COMPRESSION_TYPE,
    DEFAULT_LINGER_MS,
    DEFAULT_RETRIES,
    ENV_KAFKA_ACKS,
    ENV_KAFKA_BATCH_SIZE,
    ENV_KAFKA_BROKERS,
    ENV_KAFKA_COMPRESSION_TYPE,
    ENV_KAFKA_LINGER_MS,
    ENV_KAFKA_RETRIES,
    ENV_FLEXPRICE_API_KEY,
    ENV_FLEXPRICE_ENABLED,
    ENV_EKA_ENV,
    FLEXPRICE_CACHE_METADATA_KEYS,
    FLEXPRICE_METRIC_TYPES,
    FLEXPRICE_TOKEN_METRIC_TYPES,
    FLEXPRICE_PRODUCT,
    JUGAAD_BASE_URLS,
    SDK_LANGUAGE,
    SDK_VERSION,
    USAGE_TOPIC,
)
from .flexprice import FlexpriceForwarder, Transport
from .validation import ValidationError, validate_usage


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(v) if v else default


def _env_bool(name: str) -> Optional[bool]:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


def _kafka_config_from_env(service_name: str) -> Dict[str, Any]:
    return {
        "linger.ms": _env_int(ENV_KAFKA_LINGER_MS, DEFAULT_LINGER_MS),
        "batch.size": _env_int(ENV_KAFKA_BATCH_SIZE, DEFAULT_BATCH_SIZE),
        "compression.type": os.environ.get(ENV_KAFKA_COMPRESSION_TYPE, DEFAULT_COMPRESSION_TYPE),
        "acks": os.environ.get(ENV_KAFKA_ACKS, DEFAULT_ACKS),
        "retries": _env_int(ENV_KAFKA_RETRIES, DEFAULT_RETRIES),
        "enable.idempotence": False,
        "client.id": f"eka-usage-sdk-py/{service_name}",
    }


class EkaClient:
    def __init__(
        self,
        service_name: str,
        kafka_brokers: Optional[str] = None,
        kafka_config: Optional[Dict[str, Any]] = None,
        on_error: Optional[Callable[[Exception, Optional[Dict[str, Any]]], None]] = None,
        debug: bool = False,
        producer: Any = None,
        flexprice_enabled: Optional[bool] = None,
        flexprice_api_key: Optional[str] = None,
        environment: Optional[str] = None,
        flexprice_transport: Optional[Transport] = None,
    ) -> None:
        if not service_name:
            raise ValueError("service_name required")

        self.service_name = service_name
        self.on_error = on_error
        self.debug = debug
        self.hostname = socket.gethostname()

        self._closed = False
        self._lock = threading.Lock()

        if producer is not None:
            self._producer = producer
        else:
            from confluent_kafka import Producer

            brokers = kafka_brokers or os.environ.get(ENV_KAFKA_BROKERS, "")
            if not brokers:
                raise ValueError(
                    f"kafka brokers not configured (pass kafka_brokers or set {ENV_KAFKA_BROKERS})"
                )
            cfg = _kafka_config_from_env(service_name)
            cfg["bootstrap.servers"] = brokers
            if kafka_config:
                cfg.update(kafka_config)
            self._producer = Producer(cfg)

        self._flexprice = self._init_flexprice(
            flexprice_enabled,
            flexprice_api_key,
            environment,
            flexprice_transport,
        )

        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="eka-usage-sdk-poll", daemon=True
        )
        self._poll_thread.start()

    def record(
        self,
        workspace_id: str,
        product: str,
        metric_type: str,
        quantity: float = 1.0,
        status: str = "ok",
        unit_cost: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        idp: Optional[str] = None,
        c_id: Optional[str] = None,
    ) -> None:
        try:
            if not workspace_id:
                raise ValidationError("workspace_id required")
            validate_usage(product, metric_type, quantity, status)
            meta_json = json.dumps(metadata or {}, default=str)
            event = {
                "workspace_id": workspace_id,
                "service_name": self.service_name,
                "product": product,
                "metric_type": metric_type,
                "quantity": float(quantity),
                "unit_cost": float(unit_cost) if unit_cost is not None else None,
                "status": status,
                "is_billable": 1 if (status == "ok" and idp == "api-key") else 0,
                "c_id": c_id or "",
                "metadata": meta_json,
                "sdk_language": SDK_LANGUAGE,
                "sdk_version": SDK_VERSION,
                "hostname": self.hostname,
                "ts": _utc_now_iso(),
            }
            self._produce(USAGE_TOPIC, workspace_id, event)
            self._forward_to_flexprice(
                workspace_id, product, metric_type, quantity, status, event["ts"], metadata
            )
        except Exception as e:
            self._handle_error(e, {"workspace_id": workspace_id, "product": product, "metric_type": metric_type})

    def _init_flexprice(
        self,
        enabled: Optional[bool],
        api_key: Optional[str],
        environment: Optional[str],
        transport: Optional[Transport],
    ) -> Optional[FlexpriceForwarder]:
        """Build the Flexprice forwarder, or return None when it is not configured.

        Flexprice is opt-in: it runs only when enabled is true, the API key is
        set and the environment is "prod" or "dev". The Flexprice URL is fixed
        in the SDK.
        The environment picks the jugaad that sets up the workspace's customer
        (events are only sent once it has). Missing config never raises; the SDK keeps
        working Kafka-only.
        """
        if enabled is None:
            enabled = _env_bool(ENV_FLEXPRICE_ENABLED)
        api_key = api_key or os.environ.get(ENV_FLEXPRICE_API_KEY) or None
        environment = (environment or os.environ.get(ENV_EKA_ENV) or "").strip().lower()
        if not enabled:
            return None
        if not api_key or not environment:
            if self.debug:
                print(
                    "[eka-usage-sdk] flexprice enabled but not started: needs "
                    f"{ENV_FLEXPRICE_API_KEY} and {ENV_EKA_ENV}"
                )
            return None
        jugaad_base_url = JUGAAD_BASE_URLS.get(environment)
        if jugaad_base_url is None:
            # a typo here must not silently send dev usage to prod or vice versa
            self._handle_error(
                ValueError(
                    f"{ENV_EKA_ENV}={environment!r} is not one of {sorted(JUGAAD_BASE_URLS)}; "
                    "flexprice disabled"
                ),
                {"phase": "flexprice_init"},
            )
            return None
        try:
            return FlexpriceForwarder(
                api_key=api_key,
                jugaad_base_url=jugaad_base_url,
                on_error=self.on_error,
                debug=self.debug,
                transport=transport,
            )
        except Exception as e:
            self._handle_error(e, {"phase": "flexprice_init"})
            return None

    def _forward_to_flexprice(
        self,
        workspace_id: str,
        product: str,
        metric_type: str,
        quantity: float,
        status: str,
        ts: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        if (
            self._flexprice is None
            or status != "ok"
            or product != FLEXPRICE_PRODUCT
            or metric_type not in FLEXPRICE_METRIC_TYPES
        ):
            return
        try:
            self._flexprice.enqueue(workspace_id, metric_type, quantity, self.service_name, ts)
        except Exception as e:
            self._handle_error(e, {"phase": "flexprice_enqueue", "workspace_id": workspace_id})
            return
        if metric_type in FLEXPRICE_TOKEN_METRIC_TYPES and metadata:
            self._forward_cache_tokens(workspace_id, metadata, ts)

    def _forward_cache_tokens(self, workspace_id: str, metadata: Dict[str, Any], ts: str) -> None:
        """Send cache token counts carried in an input/output_token event's metadata.

        Each key is optional; absent or zero values are skipped. A value that is
        not a non-negative number is reported via on_error and skipped, without
        affecting the other keys or the token event itself.
        """
        if not isinstance(metadata, dict):
            return
        for key, cache_metric in FLEXPRICE_CACHE_METADATA_KEYS.items():
            if key not in metadata or metadata[key] is None:
                continue
            raw = metadata[key]
            try:
                if isinstance(raw, bool):
                    raise ValueError("boolean")
                qty = float(raw)
                if qty != qty or qty < 0 or qty == float("inf"):
                    raise ValueError("not a finite non-negative number")
            except (TypeError, ValueError) as e:
                self._handle_error(
                    ValidationError(f"metadata[{key!r}]={raw!r} is not a valid token count ({e})"),
                    {"phase": "flexprice_metadata", "workspace_id": workspace_id, "key": key},
                )
                continue
            if qty == 0:
                continue
            try:
                self._flexprice.enqueue(workspace_id, cache_metric, qty, self.service_name, ts)
            except Exception as e:
                self._handle_error(e, {"phase": "flexprice_enqueue", "workspace_id": workspace_id})

    def _produce(self, topic: str, partition_key: str, event: Dict[str, Any]) -> None:
        payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
        try:
            self._producer.produce(
                topic=topic,
                key=partition_key.encode("utf-8"),
                value=payload,
                on_delivery=self._on_delivery,
            )
        except BufferError as e:
            self._handle_error(e, {"topic": topic, "reason": "local_queue_full"})
        except Exception as e:
            self._handle_error(e, {"topic": topic})

    def _on_delivery(self, err: Any, msg: Any) -> None:
        if err is not None:
            self._handle_error(Exception(str(err)), {"topic": getattr(msg, "topic", lambda: None)()})
        elif self.debug:
            try:
                print(f"[eka-usage-sdk] delivered to {msg.topic()}[{msg.partition()}]@{msg.offset()}")
            except Exception:
                pass

    def _poll_loop(self) -> None:
        while not self._closed:
            try:
                self._producer.poll(0.1)
            except Exception:
                time.sleep(0.1)

    def _handle_error(self, exc: Exception, ctx: Optional[Dict[str, Any]]) -> None:
        if self.debug:
            print(f"[eka-usage-sdk] error: {exc} ctx={ctx}")
        if self.on_error is not None:
            try:
                self.on_error(exc, ctx)
            except Exception:
                pass

    def shutdown(self, timeout: float = 10.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._producer.flush(timeout)
        except Exception as e:
            self._handle_error(e, {"phase": "shutdown_flush"})
        if self._flexprice is not None:
            try:
                self._flexprice.shutdown(timeout)
            except Exception as e:
                self._handle_error(e, {"phase": "shutdown_flexprice"})

    def __enter__(self) -> "EkaClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown()
