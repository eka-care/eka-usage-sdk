# flexprice-collector

Reads usage records from the `eka.usage.events` Kafka topic and sends token
usage to Flexprice, as the metered features of the Free and Pro plans. It runs
the Flexprice Bento collector (`ghcr.io/flexprice/bento-collector`, version pinned
in the `Dockerfile`; upgrade by changing `COLLECTOR_TAG` there) with the pipeline in `collector.yaml`. It runs in prod only:
cluster `eka-prod`, namespace `eka-prod`, ArgoCD app `flexprice-collector`.
The API key belongs to the Flexprice **PreProduction** environment, where the
plans, features and customers (`external_id` = Business.ekaid) are.

## What is sent

| `product` | `metric_type` | Flexprice `event_name` | `tokens` |
|---|---|---|---|
| `mr_ai` | `mr_page_processed` | `medical_document_parsing.used` | `total_input_tokens` + `total_output_tokens` from `metadata` |
| `agent` | `input_token`, `output_token` | `ask_ai.used` | `quantity` |

Each Flexprice feature's meter is the SUM of the `tokens` property, reset daily
at midnight IST by the plan entitlements (Free 5,000, Pro 10,000; soft limits:
Flexprice sends a webhook and our app does the blocking). Scribe
(`scribe.used`) and Doc Assist (`doc_assist.used`) aren't sent yet: their
producers don't report tokens.

A record is sent only when all of these hold:

- `status` is `ok` (`is_billable` is not used: Free/Pro tokens count all usage);
- `product:metric_type` is in the table above;
- `workspace_id` is set, and is in `FLEXPRICE_ALLOWED_BUSINESS_IDS` when that is a list;
- `tokens` is greater than 0.

Each record becomes this Flexprice event:

| Flexprice field | Value |
|---|---|
| `event_id` | `<topic>-<partition>-<offset>`, so a record read twice is counted once |
| `event_name` | from the table above |
| `external_customer_id` | `workspace_id` (Business.ekaid) |
| `timestamp` | the record's `ts` |
| `source` | `flexprice-collector` |
| `properties` | `tokens` (number), `metric_type`, `service_name`; Medical Document Parsing adds `input_tokens`, `output_tokens`, `task` (`rec.srp`, `rec.pii`) and `document_id`; Ask AI adds `token_type` (`input` / `output`) |

To send a new kind of usage, add its `product:metric_type` to `event_names` in
`collector.yaml`. Create its feature in Flexprice first (meter: SUM of `tokens`),
then deploy.

## Configuration

Settings that aren't secret are in `prod-argocd/flexprice-collector/values/prod-values.yaml`,
under `extraenv`:

- `KAFKA_BROKERS`
- `KAFKA_TOPIC`
- `KAFKA_CONSUMER_GROUP`
- `FLEXPRICE_API_HOST`
- `FLEXPRICE_ALLOWED_BUSINESS_IDS`
- `FLEXPRICE_DLQ_TOPIC`
- `FLEXPRICE_RETRY_FOR`
- `LOG_LEVEL`

The Flexprice API key is in AWS Secrets Manager at `prod/flexprice-collector/all`,
stored as JSON like the other apps' secrets:

```json
{"FLEXPRICE_API_KEY": "<PreProduction Flexprice API key>"}
```

The chart puts the whole secret value into the `FLEXPRICE_SECRETS` env var.
`entrypoint.sh` reads `FLEXPRICE_API_KEY` out of it and then starts Bento; it
stops with an error if the field is missing. A secret change reaches the pods
within 10 minutes (ExternalSecret refresh), and is used after they restart.

## Dead-letter queue

The collector retries a failed send to Flexprice for `FLEXPRICE_RETRY_FOR`
(5 minutes by default), backing off up to 30 seconds between tries. After that
it writes the events to the Kafka topic `eka.usage.events.flexprice.dlq`,
keyed by `event_id`, and moves on. Without this, one batch that Flexprice never
accepts (a 400, or a wrong key) would be retried forever and block all metering
behind it.

Each DLQ record looks like this:

```json
{"event": { ...the Flexprice event, with its original event_id... },
 "error": "message failed to reach a target destination",
 "failed_at": "2026-12-21T07:22:45Z"}
```

`error` is generic. The real cause is in the collector logs at `failed_at`,
together with the line `sent to DLQ <event_id> ...`. If the DLQ write fails too,
Bento keeps retrying it and doesn't commit the Kafka offset, so no event is
skipped without being stored somewhere.

The topic must exist before the first deploy. It's in `infra/create-topics.sh`:
1 partition, 7 days retention, so a DLQ message must be fixed and replayed
within 7 days. Set an alert on the topic having messages.

**Replaying the DLQ:**

1. Fix the cause: the key, the event format, or a missing customer.
2. Run `replay-dlq.yaml`. It is in the same image, at `/replay-dlq.yaml`:
   `kubectl -n eka-prod exec -it deploy/flexprice-collector -- /entrypoint.sh -c /replay-dlq.yaml`.
   Go through `/entrypoint.sh`, not `/app/bento-flexprice`: the entrypoint reads the API key out of the secret.
3. Stop it when consumer group `flexprice-collector-dlq-replay` has lag 0.

Events keep their original `event_id`, so events Flexprice already has are
de-duplicated.

## Deploy

```bash
git tag prod-flexprice-collector-1.0.0 && git push origin prod-flexprice-collector-1.0.0
```

`.github/workflows/prod-flexprice-collector-cd.yaml` then:

1. builds the image;
2. pushes it to the prod ECR repo `flexprice-collector`;
3. sends a dispatch to `prod-argocd`, which updates the image tag and syncs the app.

The first time the consumer group `flexprice-collector` starts, it reads from
the newest offset. Records produced before the first deploy are not sent.

## Check that events reach Flexprice

1. **The pods are running.** https://argocd.eka.care/applications/flexprice-collector
   should be Healthy. Or run:
   `kubectl -n eka-prod get pods -l app=flexprice-collector`
2. **The collector logs.** Each batch logs one line:
   `kubectl -n eka-prod logs deploy/flexprice-collector | grep -E "Bulk batch|error|level=error"`
   - `Bulk batch accepted successfully: N events processed` means Flexprice accepted the batch.
   - Errors with 401/403 mean the API key is wrong for that environment.
   - Errors with 400 mean Flexprice rejected the event body.
   - `sent to DLQ` means a batch failed for the whole retry window and went to the DLQ.
   - To log every forwarded event, set `LOG_LEVEL=DEBUG` in the values and sync.
3. **The DLQ topic.** `eka.usage.events.flexprice.dlq` should stay empty.
   If it has messages, they show what failed.
4. **The Kafka consumer group.** Group `flexprice-collector` on topic
   `eka.usage.events` should have lag near 0. Check it in Kafka UI
   (https://kafka.orbi.health), on the consumer groups page of the prod cluster.
5. **Flexprice itself.** These are in the Flexprice environment that the key belongs to:
   - Under Events (raw events), filter by source `flexprice-collector` or by a business's
     `external_customer_id`. The event ids look like `eka.usage.events-0-<offset>`.
   - The customer's usage page shows the Medical Document Parsing and Ask AI
     features going up.
   - The API: Flexprice's "list raw events" endpoint (or the Flexprice MCP tool
     `list-raw-events`), filtered by `source: flexprice-collector`.
6. **Metrics.** The pod serves Prometheus metrics on port 4195, at `/metrics`.
   Look at `output_sent` (events sent) and `output_error`. To check from a laptop:
   `kubectl -n eka-prod port-forward deploy/flexprice-collector 4195:4195`, then
   `curl -s localhost:4195/metrics | grep -E "output_(sent|error)"`

## Known limits

- Flexprice's bulk API rejects a whole request when one event is bad, so a
  single bad event sends its whole batch (up to 100 events) to the DLQ.
- Events for a business that isn't a customer in Flexprice are still stored. They
  only count once a customer with that `external_customer_id` exists.
- The topic has 1 partition. Of the 2 replicas, one consumes and one stands by.
