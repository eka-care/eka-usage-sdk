import json
import threading

import pytest

from eka_usage import EkaClient
from eka_usage.flexprice import FlexpriceForwarder
from tests.mock_producer import MockProducer

BASE = "https://flexprice.test/v1"
JUGAAD = "https://jugaad.test"
JUGAAD_URL = JUGAAD + "/onboarding/api/v1/flexprice/metering-customer/"


class FakeFlexprice:
    """In-memory stand-in for jugaad's metering-customer API + Flexprice events."""

    def __init__(self, provisioned=None):
        self.provisioned = set(provisioned or ())  # workspaces jugaad has set up
        self.events = []
        self.calls = []
        self.lock = threading.Lock()
        self.fail = {}  # (method, url_prefix) -> status to return once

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
                ws = json.loads(headers["jwt-payload"])["b-id"]
                self.provisioned.add(ws)
                return 200, {"status": "success", "data": {"external_customer_id": ws}}
            assert url.startswith(BASE), url
            assert headers["x-api-key"] == "key"
            if method == "POST" and url == BASE + "/events/bulk":
                self.events.extend(body["events"])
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
        flexprice_base_url=BASE,
        jugaad_base_url=JUGAAD,
        flexprice_transport=fake,
    )
    opts.update(kwargs)
    return EkaClient(**opts), mp


@pytest.fixture(autouse=True)
def _clear_flexprice_env(monkeypatch):
    for k in (
        "EKA_FLEXPRICE_ENABLED",
        "EKA_FLEXPRICE_API_KEY",
        "EKA_FLEXPRICE_BASE_URL",
        "EKA_JUGAAD_BASE_URL",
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
    fwd = FlexpriceForwarder("key", BASE, JUGAAD, transport=fake, flush_interval=0.05)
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
        {"flexprice_base_url": None},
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
    monkeypatch.setenv("EKA_FLEXPRICE_BASE_URL", BASE)
    monkeypatch.setenv("EKA_JUGAAD_BASE_URL", JUGAAD)
    mp = MockProducer()
    client = EkaClient(service_name="svc", producer=mp, flexprice_transport=fake)
    client.record("ws_9", "agent", "input_token", quantity=3)
    client.shutdown()
    assert len(fake.events) == 1
    assert "ws_9" in fake.provisioned


def test_without_jugaad_url_events_are_still_sent():
    fake = FakeFlexprice()
    client, _ = make_client(fake, jugaad_base_url=None)
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert fake.jugaad_calls() == []
    assert len(fake.events) == 1


def test_jugaad_failure_reports_error_but_still_ingests():
    fake = FakeFlexprice()
    fake.fail[("POST", JUGAAD_URL)] = 404  # e.g. unknown business
    errors = []
    client, _ = make_client(fake, on_error=lambda e, c: errors.append((e, c)))
    client.record("ws_1", "agent", "input_token", quantity=1)
    client.shutdown()
    assert any(c and c.get("phase") == "flexprice_setup" for _, c in errors)
    assert len(fake.events) == 1


def test_failed_setup_is_retried_after_cooldown():
    fake = FakeFlexprice()
    fake.fail[("POST", JUGAAD_URL)] = 503
    fwd = FlexpriceForwarder(
        "key", BASE, JUGAAD, transport=fake, flush_interval=0.02, setup_retry_s=0.05,
        on_error=lambda e, c: None,
    )
    fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:00.000Z")
    threading.Event().wait(0.2)
    fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:01.000Z")
    fwd.shutdown()
    assert len(fake.jugaad_calls()) == 2
    assert "ws_1" in fake.provisioned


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
        "key", BASE, JUGAAD, transport=blocked, max_queue=2,
        on_error=lambda e, c: errors.append(str(e)), flush_interval=0.01,
    )
    for _ in range(20):
        fwd.enqueue("ws_1", "input_token", 1, "svc", "2026-12-16T00:00:00.000Z")
    gate.set()
    fwd.shutdown()
    assert any("queue full" in e for e in errors)
