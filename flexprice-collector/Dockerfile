# Flexprice collector (Bento build by Flexprice) with eka's pipeline config.
# Pinned to a Flexprice release, so a new upstream version never reaches prod
# by itself. To upgrade: read Flexprice's release notes, change the version
# here, run `bento lint` on collector.yaml, deploy and check the logs.
# v1.3.2 was the newest release (and `latest`) on 2026-12-21.
ARG COLLECTOR_TAG=v1.3.2
FROM ghcr.io/flexprice/bento-collector:${COLLECTOR_TAG}

COPY flexprice-collector/collector.yaml /bento.yaml
COPY flexprice-collector/replay-dlq.yaml /replay-dlq.yaml

EXPOSE 4195
CMD ["-c", "/bento.yaml"]
