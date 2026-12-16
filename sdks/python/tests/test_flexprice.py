import json
import threading

import pytest

from eka_usage import EkaClient
from eka_usage.flexprice import FlexpriceForwarder
from tests.mock_producer import MockProducer

BASE = "https://api.cloud.flexprice.io/v1"  # fixed in the SDK
JUGAAD = "https://jugaad.dev.eka.care"
JUGAAD_URL = JUGAAD + "/onboarding/api/v1/flexprice/metering-customer/"


class FakeFlexprice:
    """In-memory stand-in for jugaad's metering-customer API + Flexprice events."""

    def __init__(self, provisioned=None):
        self.provisioned = set(provisioned or ())  # workspaces jugaad has set up
        self.events = []
        self.calls = []
        self.lock = threading.Lock()
        self.fail = {}  # (method, url_prefix) -> status to return once
        self.jugaad_status = 200  # set != 200 to keep jugaad failing
        self.log = []  # ("setup_ok", ws) / ("bulk", ws) in call order

    def __call__(self, method, url, headers, body):
        with self.lock:
            self.calls.append((method, url, headers, body))
            for (m, prefix), status in list(self.fail.items()):
                if m == method and url.startswith(prefix):
                    del self.fail[(m, prefix)]
                    return status, {"error": "injected"}
            if url == JUGAAD_URL:
                assert method == "POST"
                assert "x-api-key" not in headers  # never leak the Flexprice key to jugaad
                if self.jugaad_status != 200:
                    return self.jugaad_status, {"error": "down"}
                ws = json.loads(headers["jwt-payload"])["b-id"]
                self.provisioned.add(ws)
                self.log.append(("setup_ok", ws))
                return 200, {"status": "success", "data": {"external_customer_id": ws}}
            assert url.startswith(BASE), url
            assert headers["x-api-key"] == "key"
            if method == "POST" and url == BASE + "/events/bulk":
                self.events.extend(body["events"])
                self.log.extend(("bulk", e["external_customer_id"]) for e in body["events"])
                return 202, {"message": "ok"}
        raise AssertionError(f"unexpected call {method} {url}")

    def urls(self):
        return [(m, u) for m, u, _, _ in self.calls]

    def jugaad_calls(self):
        return [c for c in self.calls if c[1] == JUGAAD_URL]


def make_client(fake, **kwargs):
    mp = MockProducer()
    opts = dict(
        service_name="agent-svc",
        producer=mp,
        flexprice_enabled=True,
        flexprice_api_key="key",
        environment="dev",
        flexprice_transport=fake,
    )
    opts.update(kwargs)
    return EkaClient(**opts), mp


@pytest.fixture(autouse=True)
def _clear_flexprice_env(monkeypatch):
    for k in (
        "EKA_FLEXPRICE_ENABLED",
        "EKA_FLEXPRICE_API_KEY",
        "EKA_ENV",
    ):
        monkeypatch.delenv(k, raising=False)


def test_new_cache_metric_types_are_valid():
    fake = FakeFlexprice()
    errors = []
    client, mp = make_client(fake, on_error=lambda e, c: errors.append(e))
    for mt in ("cache_write_5m_token", "cache_write_1h_token", "cache_read_token"):
        client.record("ws_1", "agent", mt, quantity=10)
    client.shutdown()
    assert errors == []
    assert len(mp.produced) == 3


def test_provisions_workspace_via_jugaad_then_ingests():
    fake = FakeFlexprice()
    client, mp = make_client(fake)
    client.record("ws_1", "agent", "input_token", quantity=1200)
    client.record("ws_1", "agent", "output_token", quantity=300)
    client.shutdown()

    assert len(mp.produced) == 2  # Kafka path unchanged
    jc = fake.jugaad_calls()
    assert len(jc) == 1
    assert json.loads(jc[0][2]["jwt-payload"]) == {"b-id": "ws_1"}

    # setup happens before ingest
    urls = fake.urls()
    assert urls.index(("POST", JUGAAD_URL)) < urls.index(("POST", BASE + "/events/bulk"))
    # the SDK never touches Flexprice customers/subscriptions itself
    assert all(u in (JUGAAD_URL, BASE + "/events/bulk") for _, u in urls)
    assert _bulk_after_successful_setup(fake, "ws_1")

    assert len(fake.events) == 2
    evt = fake.events[0]
    assert evt["event_name"] == "agent_usage"
    assert evt["external_customer_id"] == "ws_1"
    assert evt["source"] == "agent-svc"
    assert evt["properties"] == {
        "metric_type": "input_token",
        "quantity": 1200.0,
        "service_name": "agent-svc",
    }
    assert evt["timestamp"].endswith("Z")
    assert evt["event_id"]


def test_one_jugaad_call_per_workspace():
    fake = FakeFlexprice()
    client, _ = make_client(fake)
    for ws in ("ws_1", "ws_2", "ws_1", "ws_2"):
        client.record(ws, "agent", "input_token", quantity=1)
    client.shutdown()
    assert sorted(json.loads(c[2]["jwt-payload"])["b-id"] for c in fake.jugaad_calls()) == ["ws_1", "ws_2"]


def test_workspace_setup_is_cached_across_batches():
    fake = FakeFlexprice()
    fwd = FlexpriceForwarder("key", JUGAAD, transport=fake, flush_interval=0.05)
    fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:00.000Z")
    for _ in range(100):
        if fake.events:
            break
        threading.Event().wait(0.02)
    fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:01.000Z")
    fwd.shutdown()
    assert len(fake.jugaad_calls()) == 1
    assert len(fake.events) == 2


def test_only_ok_agent_token_metrics_are_forwarded():
    fake = FakeFlexprice()
    client, mp = make_client(fake)
    client.record("ws_1", "agent", "input_token", quantity=10, status="error")
    client.record("ws_1", "agent", "tool_call")
    client.record("ws_1", "api", "api_call")
    client.record("ws_1", "agent", "output_token", quantity=7, idp="saas")  # idp irrelevant
    client.shutdown()
    assert len(mp.produced) == 4
    assert [e["properties"]["metric_type"] for e in fake.events] == ["output_token"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"flexprice_enabled": False},
        {"flexprice_api_key": None},
        {"environment": None},
    ],
)
def test_disabled_or_missing_config_is_silent(kwargs):
    fake = FakeFlexprice()
    errors = []
    client, mp = make_client(fake, on_error=lambda e, c: errors.append(e), **kwargs)
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert fake.calls == []
    assert errors == []
    assert len(mp.produced) == 1


def test_no_flexprice_args_or_env_behaves_like_before():
    mp = MockProducer()
    errors = []
    client = EkaClient(service_name="svc", producer=mp, on_error=lambda e, c: errors.append(e))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert client._flexprice is None
    assert errors == []
    assert len(mp.produced) == 1


def test_config_from_env(monkeypatch):
    fake = FakeFlexprice()
    monkeypatch.setenv("EKA_FLEXPRICE_ENABLED", "true")
    monkeypatch.setenv("EKA_FLEXPRICE_API_KEY", "key")
    monkeypatch.setenv("EKA_ENV", "dev")
    mp = MockProducer()
    client = EkaClient(service_name="svc", producer=mp, flexprice_transport=fake)
    client.record("ws_9", "agent", "input_token", quantity=3)
    client.shutdown()
    assert len(fake.events) == 1
    assert "ws_9" in fake.provisioned


def _bulk_after_successful_setup(fake, ws):
    """Every event for ws was sent after jugaad confirmed ws."""
    setup_done = False
    for kind, w in fake.log:
        if w != ws:
            continue
        if kind == "setup_ok":
            setup_done = True
        elif not setup_done:
            return False
    return True


def test_events_are_held_while_jugaad_fails_and_dropped_on_shutdown():
    fake = FakeFlexprice()
    fake.jugaad_status = 404  # e.g. unknown business
    errors = []
    client, _ = make_client(fake, on_error=lambda e, c: errors.append((str(e), c)))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.record("ws_1", "agent", "output_token", quantity=2)
    client.shutdown()
    assert fake.events == []  # nothing sent without a customer
    assert any(c.get("phase") == "flexprice_setup" for _, c in errors)
    dropped = [c for msg, c in errors if "not set up by shutdown" in msg]
    assert dropped == [{"phase": "flexprice_setup", "workspace_id": "ws_1", "dropped": 2}]


def test_held_events_are_sent_once_jugaad_recovers():
    fake = FakeFlexprice()
    fake.jugaad_status = 503
    fwd = FlexpriceForwarder(
        "key", JUGAAD, transport=fake, flush_interval=0.02, setup_retry_s=0.05,
        on_error=lambda e, c: None,
    )
    fwd.enqueue("ws_1", "input_token", 5, "svc", "2026-12-16T00:00:00.000Z")
    fwd.enqueue("ws_1", "output_token", 6, "svc", "2026-12-16T00:00:00.100Z")
    threading.Event().wait(0.2)
    assert fake.events == []  # still held
    assert len(fake.jugaad_calls()) >= 2  # retried after the cool-down, without new events

    fake.jugaad_status = 200
    for _ in range(100):
        if fake.events:
            break
        threading.Event().wait(0.02)
    fwd.shutdown()
    assert [e["properties"]["quantity"] for e in fake.events] == [5.0, 6.0]  # order kept
    assert _bulk_after_successful_setup(fake, "ws_1")


def test_one_failing_workspace_does_not_hold_back_others():
    fake = FakeFlexprice()
    real = fake.__call__

    def transport(method, url, headers, body):
        if url == JUGAAD_URL and json.loads(headers["jwt-payload"])["b-id"] == "ws_bad":
            return 404, {"error": "unknown business"}
        return real(method, url, headers, body)

    client, _ = make_client(transport, on_error=lambda e, c: None)
    client.record("ws_bad", "agent", "input_token", quantity=1)
    client.record("ws_ok", "agent", "input_token", quantity=2)
    client.shutdown()
    assert [e["external_customer_id"] for e in fake.events] == ["ws_ok"]


def test_held_events_are_capped_per_workspace():
    fake = FakeFlexprice()
    fake.jugaad_status = 503
    errors = []
    fwd = FlexpriceForwarder(
        "key", JUGAAD, transport=fake, flush_interval=0.01,
        setup_retry_s=60, max_pending_per_workspace=3,
        on_error=lambda e, c: errors.append(str(e)),
    )
    for i in range(5):
        fwd.enqueue("ws_1", "input_token", i, "svc", "2026-12-16T00:00:00.000Z")
    threading.Event().wait(0.1)
    fake.jugaad_status = 200  # recovers in time for the shutdown retry
    fwd.shutdown()
    assert sum("oldest dropped" in e for e in errors) == 2
    assert [e["properties"]["quantity"] for e in fake.events] == [2.0, 3.0, 4.0]  # newest kept


def test_prod_environment_calls_prod_jugaad():
    calls = []

    def transport(method, url, headers, body):
        calls.append(url)
        return (200, {}) if "jugaad" in url else (202, {})

    client, _ = make_client(transport, environment="PROD")
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert calls[0] == "https://jugaad.eka.care/onboarding/api/v1/flexprice/metering-customer/"


def test_unknown_environment_disables_flexprice_and_reports():
    fake = FakeFlexprice()
    errors = []
    client, mp = make_client(fake, environment="staging", on_error=lambda e, c: errors.append(str(e)))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert client._flexprice is None
    assert fake.calls == []
    assert len(mp.produced) == 1  # Kafka unaffected
    assert any("EKA_ENV" in e for e in errors)


def test_forwarder_requires_jugaad_url():
    with pytest.raises(ValueError):
        FlexpriceForwarder("key", "", transport=FakeFlexprice())


def test_ingest_retries_on_5xx():
    fake = FakeFlexprice()
    fake.fail[("POST", BASE + "/events/bulk")] = 503
    errors = []
    client, _ = make_client(fake, on_error=lambda e, c: errors.append(e))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert errors == []
    assert len(fake.events) == 1


def test_ingest_gives_up_on_4xx_and_reports():
    fake = FakeFlexprice()
    fake.fail[("POST", BASE + "/events/bulk")] = 400
    errors = []
    client, _ = make_client(fake, on_error=lambda e, c: errors.append(c))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert any(c.get("phase") == "flexprice_ingest" for c in errors)
    assert fake.events == []


def test_record_does_not_block_on_slow_flexprice():
    import time

    gate = threading.Event()
    fake = FakeFlexprice()

    def slow(method, url, headers, body):
        gate.wait(2)
        return fake(method, url, headers, body)

    client, _ = make_client(slow)
    start = time.monotonic()
    for _ in range(50):
        client.record("ws_1", "agent", "input_token", quantity=1)
    elapsed = time.monotonic() - start
    gate.set()
    client.shutdown()
    assert elapsed < 0.5
    assert len(fake.events) == 50


def test_queue_full_drops_and_reports():
    gate = threading.Event()
    fake = FakeFlexprice()

    def blocked(method, url, headers, body):
        gate.wait(2)
        return fake(method, url, headers, body)

    errors = []
    fwd = FlexpriceForwarder(
        "key", JUGAAD, transport=blocked, max_queue=2,
        on_error=lambda e, c: errors.append(str(e)), flush_interval=0.01,
    )
    for _ in range(20):
        fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:00.000Z")
    gate.set()
    fwd.shutdown()
    assert any("queue full" in e for e in errors)


# ------------------------------------------------ cache tokens in metadata


def _sent(fake):
    return sorted((e["properties"]["metric_type"], e["properties"]["quantity"]) for e in fake.events)


def test_cache_tokens_in_metadata_are_sent_as_their_own_metrics():
    fake = FakeFlexprice()
    client, mp = make_client(fake)
    meta = {
        "session_id": "s1",
        "msg_id": "m1",
        "cache_write_5m_tokens": 250,
        "cache_write_1h_tokens": 4000,
        "cache_read_tokens": 200,
    }
    client.record("ws_1", "agent", "input_token", quantity=1200, metadata=meta)
    client.shutdown()
    assert len(mp.produced) == 1  # Kafka still gets one event, metadata untouched
    assert _sent(fake) == [
        ("cache_read_token", 200.0),
        ("cache_write_1h_token", 4000.0),
        ("cache_write_5m_token", 250.0),
        ("input_token", 1200.0),
    ]
    # same timestamp as the token event they came with
    assert len({e["timestamp"] for e in fake.events}) == 1


def test_cache_tokens_also_read_from_output_token_metadata():
    fake = FakeFlexprice()
    client, _ = make_client(fake)
    client.record("ws_1", "agent", "input_token", quantity=10, metadata={"session_id": "s1"})
    client.record("ws_1", "agent", "output_token", quantity=5, metadata={"cache_read_tokens": 70})
    client.shutdown()
    assert _sent(fake) == [("cache_read_token", 70.0), ("input_token", 10.0), ("output_token", 5.0)]


def test_missing_zero_or_null_cache_keys_send_nothing_extra():
    fake = FakeFlexprice()
    client, _ = make_client(fake)
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.record("ws_1", "agent", "input_token", quantity=2, metadata={"session_id": "s1"})
    client.record(
        "ws_1", "agent", "output_token", quantity=3,
        metadata={"cache_read_tokens": 0, "cache_write_5m_tokens": None},
    )
    client.shutdown()
    assert _sent(fake) == [("input_token", 1.0), ("input_token", 2.0), ("output_token", 3.0)]


def test_numeric_string_cache_value_is_accepted():
    fake = FakeFlexprice()
    client, _ = make_client(fake)
    client.record("ws_1", "agent", "input_token", quantity=1, metadata={"cache_write_1h_tokens": "300"})
    client.shutdown()
    assert ("cache_write_1h_token", 300.0) in _sent(fake)


@pytest.mark.parametrize("bad", ["abc", -5, True, [1], float("nan")])
def test_invalid_cache_value_is_reported_and_skipped(bad):
    fake = FakeFlexprice()
    errors = []
    client, mp = make_client(fake, on_error=lambda e, c: errors.append(c))
    client.record(
        "ws_1", "agent", "input_token", quantity=1,
        metadata={"cache_read_tokens": bad, "cache_write_5m_tokens": 40},
    )
    client.shutdown()
    assert len(mp.produced) == 1
    assert _sent(fake) == [("cache_write_5m_token", 40.0), ("input_token", 1.0)]  # others unaffected
    assert [c["key"] for c in errors if c and c.get("phase") == "flexprice_metadata"] == ["cache_read_tokens"]


def test_cache_metadata_ignored_on_error_status_and_other_metrics():
    fake = FakeFlexprice()
    client, _ = make_client(fake)
    meta = {"cache_read_tokens": 99}
    client.record("ws_1", "agent", "input_token", quantity=1, status="error", metadata=meta)
    client.record("ws_1", "agent", "tool_call", metadata=meta)
    client.shutdown()
    assert fake.events == []
