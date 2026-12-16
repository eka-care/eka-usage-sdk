# eka-usage-sdk (Python)

Non-blocking SDK for pushing usage metrics to Kafka.

One client per process, many workspaces per client.

## Install

```bash
pip install git+https://github.com/eka-care/eka-usage-sdk.git#subdirectory=sdks/python
```

## Configure

Kafka connection and tuning come from environment variables:

| Env var                      | Default | Kafka key          |
| ---------------------------- | ------- | ------------------ |
| `EKA_KAFKA_BROKERS`          | —       | `bootstrap.servers` |
| `EKA_KAFKA_LINGER_MS`        | `50`    | `linger.ms`         |
| `EKA_KAFKA_BATCH_SIZE`       | `65536` | `batch.size`        |
| `EKA_KAFKA_COMPRESSION_TYPE` | `lz4`   | `compression.type`  |
| `EKA_KAFKA_ACKS`             | `1`     | `acks`              |
| `EKA_KAFKA_RETRIES`          | `5`     | `retries`           |

`EKA_KAFKA_BROKERS` is required unless you pass `kafka_brokers=` to the constructor.

### Flexprice (optional)

Agent `input_token` / `output_token` events with `status="ok"` are also sent to
Flexprice from a background thread, together with any `cache_write_5m_tokens`,
`cache_write_1h_tokens` and `cache_read_tokens` found in their `metadata`
(see `docs/metric-types.md`), when these are set:

| Env var                  | Notes                                     |
| ------------------------ | ----------------------------------------- |
| `EKA_FLEXPRICE_ENABLED`  | `true` to turn on                         |
| `EKA_FLEXPRICE_API_KEY`  | Flexprice API key                         |
| `EKA_ENV`                | `prod` or `dev`; picks jugaad (`jugaad.eka.care` / `jugaad.dev.eka.care`), which creates the Flexprice customer and subscription |

All are optional; with any of them missing the SDK stays Kafka-only. A
workspace's events are only sent after jugaad has set up its customer and
subscription.
See `docs/metric-types.md` for details.

## Usage

```python
from eka_usage import EkaClient

client = EkaClient(
    service_name="scribe-api",
    on_error=lambda e, ctx: print("sdk err", e),
)

# workspace_id is per-call — one client serves all tenants
client.record("ws_123", "ekascribe", "transcription_minute", quantity=8.2)

# with unit_cost and error status (metadata becomes the error log)
client.record("ws_123", "api", "api_error", status="error",
              metadata={"error": "upstream timeout", "endpoint": "/v1/records"})

# billing tags from the request JWT — is_billable=1 only for api-key callers
client.record("ws_123", "comms", "whatsapp", idp="api-key", c_id="ak_a3f2b9c1")

client.shutdown()
```

Or as a context manager:

```python
with EkaClient(service_name="svc") as c:
    c.record("ws_123", "api", "api_call", unit_cost=0.05)
```

## Tests

```bash
pip install -e ".[dev]"
pytest
```
