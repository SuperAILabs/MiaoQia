#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 <release-sha-or-dir>" >&2
  exit 2
fi

BASE_DIR="/opt/miaoqia-data-plane"
ARG="$1"
if [[ "$ARG" = /* ]]; then
  TARGET="$ARG"
else
  TARGET="${BASE_DIR}/releases/${ARG}"
fi
TARGET="$(readlink -f "$TARGET")"

for sub in bin venv src; do
  if [[ ! -d "${TARGET}/${sub}" ]]; then
    echo "missing required release directory: ${TARGET}/${sub}" >&2
    exit 1
  fi
done

# Stop batch cleaner unit/timer cleanly before swapping symlinks so no job runs on stale code.
systemctl stop miaoqia-data-cleaner.timer 2>/dev/null || true
systemctl stop miaoqia-data-cleaner.service 2>/dev/null || true
systemctl stop miaoqia-data-cleaner-sol.service 2>/dev/null || true

TMP_LINK="${BASE_DIR}/.current.tmp.$$"
ln -sfn "$TARGET" "$TMP_LINK"
mv -Tf "$TMP_LINK" "${BASE_DIR}/current"
echo "switched ${BASE_DIR}/current -> $(readlink -f "${BASE_DIR}/current")"

UNITS=(
  "miaoqia-dev-data@acq-admin.service"
  "miaoqia-dev-data@data-api.service"
  "miaoqia-dev-data@data-consumer.service"
  "miaoqia-dev-data@outbox-relay.service"
  "miaoqia-dev-data@public-search-consumer.service"
  "miaoqia-dev-data@acq-scheduler.service"
  "miaoqia-dev-data@acq-fetcher.service"
  "miaoqia-public-search-export.service"
  "miaoqia-public-search-workflow-worker.service"
  "miaoqia-public-search-api.service"
  "miaoqia-platform-consumer.service"
  "miaoqia-platform-api.service"
)

for unit in "${UNITS[@]}"; do
  echo "restarting ${unit}..."
  systemctl restart "$unit"
done

systemctl start miaoqia-data-cleaner.timer 2>/dev/null || true

EXPECTED_CWD="${TARGET}/src"
FAILED=0
for unit in "${UNITS[@]}"; do
  state="$(systemctl is-active "$unit" || true)"
  if [[ "$state" != "active" ]]; then
    echo "FAIL: ${unit} state=${state}" >&2
    FAILED=1
    continue
  fi
  pid="$(systemctl show -p MainPID --value "$unit")"
  if [[ -z "$pid" || "$pid" == "0" ]]; then
    echo "FAIL: ${unit} has no MainPID" >&2
    FAILED=1
    continue
  fi
  exe="$(readlink "/proc/${pid}/exe" 2>/dev/null || true)"
  cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)"
  if [[ "$exe" == *"(deleted)"* ]]; then
    echo "FAIL: ${unit} pid=${pid} running deleted binary: ${exe}" >&2
    FAILED=1
  fi
  if [[ "$cwd" != "$EXPECTED_CWD" ]]; then
    echo "FAIL: ${unit} pid=${pid} cwd=${cwd}, expected=${EXPECTED_CWD}" >&2
    FAILED=1
  fi
  if grep -q '(deleted)' "/proc/${pid}/maps" 2>/dev/null; then
    if grep '(deleted)' "/proc/${pid}/maps" | grep -qvE '/dev/|/tmp/|/memfd:|\[aio\]'; then
      echo "FAIL: ${unit} pid=${pid} has deleted mapped library/binary" >&2
      FAILED=1
    fi
  fi
done

failed_units="$(systemctl list-units 'miaoqia-*' --state=failed --no-legend --no-pager || true)"
if [[ -n "$failed_units" ]]; then
  echo "FAIL: failed miaoqia units present:" >&2
  echo "$failed_units" >&2
  FAILED=1
fi

if [[ "$FAILED" -ne 0 ]]; then
  exit 1
fi
echo "ALL_UNITS_VERIFIED target=${TARGET}"
