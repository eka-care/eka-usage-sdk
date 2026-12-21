#!/bin/sh
# Starts Bento with FLEXPRICE_API_KEY taken from the JSON secret.
#
# The chart puts the whole AWS secret prod/flexprice-collector/all into
# FLEXPRICE_SECRETS, as stored: {"FLEXPRICE_API_KEY":"..."}. Bento substitutes
# env vars as plain text and can't read a JSON field, so this reads the key out
# and exports it before starting Bento. Arguments are passed on to Bento:
#   /entrypoint.sh -c /bento.yaml          (the default CMD)
#   /entrypoint.sh -c /replay-dlq.yaml     (DLQ replay)
# If FLEXPRICE_API_KEY is already set (a local run), it is used as is.
set -eu

if [ -z "${FLEXPRICE_API_KEY:-}" ]; then
  if [ -z "${FLEXPRICE_SECRETS:-}" ]; then
    echo "entrypoint: neither FLEXPRICE_API_KEY nor FLEXPRICE_SECRETS is set" >&2
    exit 1
  fi
  # One "FLEXPRICE_API_KEY": "<value>" pair; the JSON may be on one line or several.
  FLEXPRICE_API_KEY=$(printf '%s\n' "$FLEXPRICE_SECRETS" |
    sed -n 's/.*"FLEXPRICE_API_KEY"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' |
    sed -n '1p')
  if [ -z "$FLEXPRICE_API_KEY" ]; then
    echo "entrypoint: FLEXPRICE_SECRETS has no non-empty \"FLEXPRICE_API_KEY\" string field" >&2
    exit 1
  fi
  export FLEXPRICE_API_KEY
fi
unset FLEXPRICE_SECRETS 2>/dev/null || true

exec /app/bento-flexprice "$@"
