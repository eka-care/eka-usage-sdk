#!/usr/bin/env python3
"""One-shot Flexprice setup for agent token metering.

Creates (idempotently, matched by lookup_key / feature_id):
  * 5 metered features, each with a meter on event ``agent_usage`` that sums
    ``properties.quantity`` filtered by ``properties.metric_type``
  * 5 entitlements on the AGENT_METERING plan with daily usage reset

The plan itself (``AGENT_METERING``) and its ₹0 base price already exist and
were created through the Flexprice MCP.

Usage:
  FLEXPRICE_API_KEY=... FLEXPRICE_BASE_URL=https://api.cloud.flexprice.io/v1 \\
    python3 infra/flexprice_setup.py --plan-id plan_... [--dry-run]

Only the standard library is used.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

EVENT_NAME = "agent_usage"

# metric_type -> daily usage limit
ENTITLEMENTS = {
    "input_token": 10_000,
    "output_token": 100_000,
    "cache_write_5m_token": 5_000,
    "cache_write_1h_token": 5_000,
    "cache_read_token": 5_000,
}


def call(base, key, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={"x-api-key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode("utf-8", "replace")


def feature_payload(metric_type):
    return {
        "name": f"Agent {metric_type.replace('_', ' ')}",
        "lookup_key": f"agent_{metric_type}",
        "type": "metered",
        "unit_singular": "token",
        "unit_plural": "tokens",
        "metadata": {"source": "eka-usage-sdk", "metric_type": metric_type},
        "meter": {
            "name": f"agent_{metric_type}",
            "event_name": EVENT_NAME,
            "aggregation": {"type": "SUM", "field": "quantity"},
            "filters": [{"key": "metric_type", "values": [metric_type]}],
            "reset_usage": "BILLING_PERIOD",
        },
    }


def entitlement_payload(plan_id, feature_id, limit):
    return {
        "plan_id": plan_id,
        "entity_type": "PLAN",
        "entity_id": plan_id,
        "feature_id": feature_id,
        "feature_type": "metered",
        "is_enabled": True,
        "usage_limit": limit,
        "usage_reset_period": "DAILY",
        "is_soft_limit": True,
    }


def items(body):
    if isinstance(body, dict):
        return body.get("items") or []
    return body if isinstance(body, list) else []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan-id", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    key = os.environ.get("FLEXPRICE_API_KEY")
    base = os.environ.get("FLEXPRICE_BASE_URL")
    if args.dry_run:
        for mt, limit in ENTITLEMENTS.items():
            print("POST /features", json.dumps(feature_payload(mt), indent=2))
            print("POST /entitlements", json.dumps(entitlement_payload(args.plan_id, "<feature_id>", limit), indent=2))
        return 0
    if not key or not base:
        print("set FLEXPRICE_API_KEY and FLEXPRICE_BASE_URL", file=sys.stderr)
        return 2

    status, body = call(base, key, "GET", "/features?limit=500")
    if status != 200:
        print(f"list features failed: {status} {body}", file=sys.stderr)
        return 1
    existing = {f.get("lookup_key"): f for f in items(body)}

    status, body = call(base, key, "GET", f"/plans/{args.plan_id}/entitlements")
    if status != 200:
        print(f"list plan entitlements failed: {status} {body}", file=sys.stderr)
        return 1
    entitled = {e.get("feature_id") for e in items(body)}

    for mt, limit in ENTITLEMENTS.items():
        payload = feature_payload(mt)
        feat = existing.get(payload["lookup_key"])
        if feat:
            print(f"= feature {payload['lookup_key']} exists ({feat['id']})")
        else:
            status, feat = call(base, key, "POST", "/features", payload)
            if status not in (200, 201):
                print(f"! create feature {mt} failed: {status} {feat}", file=sys.stderr)
                return 1
            print(f"+ feature {payload['lookup_key']} ({feat['id']}, meter {feat.get('meter_id')})")

        if feat["id"] in entitled:
            print(f"= entitlement for {mt} exists")
            continue
        status, ent = call(base, key, "POST", "/entitlements", entitlement_payload(args.plan_id, feat["id"], limit))
        if status not in (200, 201):
            print(f"! create entitlement {mt} failed: {status} {ent}", file=sys.stderr)
            return 1
        print(f"+ entitlement {mt}: {limit}/day ({ent.get('id')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
