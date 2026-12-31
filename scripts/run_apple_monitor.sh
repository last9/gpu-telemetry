#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${REPO_ROOT}/.env"

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
else
  echo "Missing ${ENV_FILE}. Create it with OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS, and OTEL_EXPORTER_OTLP_TIMEOUT." >&2
  exit 1
fi

if [[ -z "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" ]]; then
  echo "OTEL_EXPORTER_OTLP_ENDPOINT is empty in ${ENV_FILE}." >&2
  exit 1
fi

# Strip any trailing slash so l9gpu appends /v1/metrics and /v1/logs cleanly
export OTEL_EXPORTER_OTLP_ENDPOINT="${OTEL_EXPORTER_OTLP_ENDPOINT%/}"

CLUSTER="${L9GPU_CLUSTER:-local-mac}"
LOG_DIR="${L9GPU_LOG_DIR:-/tmp/l9gpu-logs}"

exec "${REPO_ROOT}/.venv/bin/l9gpu" apple_monitor \
  --sink otel \
  --cluster "${CLUSTER}" \
  --log-folder "${LOG_DIR}" \
  "$@"
