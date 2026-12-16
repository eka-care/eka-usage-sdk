# Valid products, metric types, and statuses

This list is the authoritative contract between SDKs and the consumer side.
Adding a product or metric type requires a change in all three SDKs
(`sdks/python/eka_usage/constants.py`, `sdks/typescript/src/constants.ts`,
`sdks/go/ekausage/constants.go`).

## Products and metric types

| Product     | Metric types                                                              |
|-------------|---------------------------------------------------------------------------|
| `ekascribe` | `transcription_minute`, `transcription_session`                           |
| `mr_ai`     | `mr_record_upload`, `mr_page_processed`                                   |
| `agent`     | `chat_session`, `tool_call`, `input_token`, `output_token`, `message`, `cache_write_5m_token`, `cache_write_1h_token`, `cache_read_token` |
| `api`       | `api_call`, `api_error`                                                   |
| `webhooks`  | `webhook_push`, `webhook_delivery_failed`                                 |
| `emr_tools` | `tool_call`                                                              |
| `clinical_tools` | `tool_call`                                                         |
| `comms`     | `sms`, `whatsapp`, `email`                                                |
| `abdm`      | `abha`, `linking`, `data_transfer`                                        |

There is no dedicated error metric type. A failed tool call (or any failed
outcome) is recorded as its normal metric type with `status="error"` — the
error is picked up from `status`, not from a separate `*_error` metric.

## Flexprice metering (Python SDK only, opt-in)

Agent token usage is also sent to [Flexprice](https://flexprice.io), alongside
Kafka rather than instead of it. This is exploratory: Flexprice is used for
metering and entitlement alerts only, not for billing.

**What is sent:** `product="agent"`, `status="ok"` (any `idp`), and
`metric_type` `input_token` or `output_token`. All other events stay on Kafka only.

Cache tokens are not separate `record()` calls. They come in the `metadata` of
the `input_token` or `output_token` event, each key optional, and each becomes
its own Flexprice metric with the same timestamp:

| `metadata` key          | Flexprice `metric_type` |
| ----------------------- | ----------------------- |
| `cache_write_5m_tokens` | `cache_write_5m_token`  |
| `cache_write_1h_tokens` | `cache_write_1h_token`  |
| `cache_read_tokens`     | `cache_read_token`      |

```python
client.record(ws, "agent", "input_token", quantity=1200, metadata={
    "session_id": "s1", "msg_id": "m1",
    "cache_write_5m_tokens": 250, "cache_write_1h_tokens": 4000, "cache_read_tokens": 200,
})
```

Put each call's cache values on one event only (input or output), or they
are counted twice. Missing, `null` or `0` values are skipped; a value that is
not a non-negative number is reported through `on_error`
(`phase="flexprice_metadata"`) and skipped. Kafka receives the event with its
metadata unchanged. Recording `cache_*_token` as a `metric_type` directly still
works.

**How:** `record()` writes to Kafka as before, then puts a copy on an
in-memory queue and returns. A background thread:

1. on the first event for a workspace, calls jugaad
   `POST {jugaad}/onboarding/api/v1/flexprice/metering-customer/`, where jugaad
   is `https://jugaad.eka.care` for `EKA_ENV=prod` and
   `https://jugaad.dev.eka.care` for `EKA_ENV=dev`,
   with header `jwt-payload: {"b-id": "<workspace_id>"}`. Jugaad creates the
   Flexprice customer (`external_id` = `name` = `workspace_id`) and its
   subscription to the agent-metering plan. This call is idempotent. Jugaad
   owns the plan id, so services using the SDK don't need it. A workspace is
   called for once per process.
2. holds a workspace's events until jugaad answers 200. Flexprice does not
   count usage that arrives before the customer and subscription exist, so
   nothing is sent before that. While jugaad fails the call is retried every
   60 s; up to 5 000 events per workspace are held, and past that the oldest
   are dropped and reported. On `shutdown()` setup is tried once more, and
   events still held are dropped and reported. Other workspaces are not
   affected.
3. sends events in batches (up to 100, or every 1 s) to `POST /events/bulk`
   as event `agent_usage` with properties `metric_type`, `quantity` and
   `service_name`. It retries up to 3 times on 429/5xx.

Failures never reach the caller. They go to `on_error`, with `ctx["phase"]`
set to `flexprice_setup`, `flexprice_ingest`, etc. If the queue is full
(10 000 events), new events are dropped and reported.

| Env var                  | Default | Notes                                       |
| ------------------------ | ------- | ------------------------------------------- |
| `EKA_FLEXPRICE_ENABLED`  | unset   | `true`/`1` to turn on                       |
| `EKA_FLEXPRICE_API_KEY`  | unset   | Flexprice environment API key               |
| `EKA_ENV`                | unset   | `prod` or `dev`: picks which jugaad to call  |

Flexprice is active only when `ENABLED` is true, the key is set and
`EKA_ENV` is `prod` or `dev`. The Flexprice URL
(`https://api.cloud.flexprice.io/v1`) is fixed in the SDK; the key decides
the Flexprice environment. Any other `EKA_ENV` value is reported through
`on_error` and keeps Flexprice off. With any of them missing the SDK runs
Kafka-only, silently,
so upgrading without setting them changes nothing. The same settings are
available as constructor args (`flexprice_enabled`, `flexprice_api_key`,
`environment`).

Flexprice objects (sandbox `EkaTest`): plan `AGENT_METERING`, five metered
features and meters on `agent_usage`, and five daily-reset soft-limit
entitlements: input 10K, output 100K, each cache metric 5K. See
`infra/flexprice_setup.py`.

## Statuses

`ok` — successful outcome.
`error` — failed outcome. Metadata JSON serves as the error log.

The SDK enforces these values. Invalid inputs do not crash the caller — they
are routed to `on_error` and never sent to Kafka.

## Billing classification (`is_billable`, `c_id`)

`is_billable` (`0`/`1`) tells the downstream reconciler whether to deduct credit
for the event. It is `1` only when the outcome succeeded **and** the caller is an
API key:

```
is_billable = 1  iff  status == "ok"  and  idp == "api-key"
```

`idp` and `c_id` come from the request JWT (`idp` and `c-id` claims). The calling
service extracts them and passes them per call — the SDK does no token parsing.
`idp` is never written to the event; only the derived `is_billable` is. `c_id`
(API key identifier) is copied verbatim for per-API-key analytics and does not
affect billing; it defaults to `""`.

> The ClickHouse `is_billable` column defaults to `1` and `c_id` to `''`. That
> default only applies to rows inserted **without** these fields — i.e. when a
> producer bypasses this SDK. Events emitted through the SDK always carry both
> fields explicitly (no-caller-context events emit `is_billable=0`, `c_id=""`).

## Message schema (`eka.usage.events`)

```json
{
  "workspace_id": "ws_123",
  "service_name": "scribe-api",
  "product": "ekascribe",
  "metric_type": "transcription_minute",
  "quantity": 8.2,
  "unit_cost": null,
  "status": "ok",
  "is_billable": 1,
  "c_id": "ak_a3f2b9c1",
  "metadata": "{\"patient_id\":\"p_abc\"}",
  "sdk_language": "python",
  "sdk_version": "0.2.0",
  "hostname": "scribe-api-7b9c",
  "ts": "2026-04-16T09:12:33.481Z"
}
```

`metadata` is always a JSON-encoded string, not a nested object. This keeps the
ClickHouse schema stable when callers attach arbitrary fields.

`unit_cost` is nullable — omit it when cost is computed downstream.
