#!/usr/bin/env bash
set -euo pipefail

KEEP_PAUSED=0
ENABLE_CLEANER=0
ARG=""
for tok in "$@"; do
  case "$tok" in
    --keep-collectors-paused)
      KEEP_PAUSED=1
      ;;
    --enable-cleaner)
      ENABLE_CLEANER=1
      ;;
    --*)
      echo "unknown flag: $tok" >&2
      echo "usage: $0 [--keep-collectors-paused] [--enable-cleaner] <release-sha-or-dir>" >&2
      exit 2
      ;;
    *)
      if [[ -n "$ARG" ]]; then
        echo "usage: $0 [--keep-collectors-paused] [--enable-cleaner] <release-sha-or-dir>" >&2
        exit 2
      fi
      ARG="$tok"
      ;;
  esac
done

if [[ -z "$ARG" ]]; then
  echo "usage: $0 [--keep-collectors-paused] <release-sha-or-dir>" >&2
  exit 2
fi

if [[ -f /etc/miaoqia/collectors.paused ]]; then
  KEEP_PAUSED=1
fi

BASE_DIR="/opt/miaoqia-data-plane"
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

# Normalize copied-venv Python shebangs to the stable `current` symlink (skip symlinks/binaries) and clear stale bytecode.
for f in "${TARGET}"/venv/bin/*; do
  [[ -f "$f" && ! -L "$f" ]] || continue
  head -c 2 "$f" 2>/dev/null | grep -q '^#!' || continue
  sed -i -E "1s|^#!${BASE_DIR}/releases/[^/]+/venv/bin/(python[0-9.]*)$|#!${BASE_DIR}/current/venv/bin/\1|" "$f"
done
find "${TARGET}/venv/lib" -path "*/site-packages/miaoqia/*" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
LEFTOVER_SHEBANG=0
for f in "${TARGET}"/venv/bin/*; do
  [[ -f "$f" && ! -L "$f" ]] || continue
  head -c 2 "$f" 2>/dev/null | grep -q '^#!' || continue
  if head -n 1 "$f" | grep -q '/releases/'; then
    echo "FAIL: leftover release-pinned shebang in $f" >&2
    LEFTOVER_SHEBANG=1
  fi
done
if [[ "$LEFTOVER_SHEBANG" -ne 0 ]]; then
  exit 1
fi
echo "ZERO_LEFTOVER_SHEBANGS target=${TARGET}"

# Stop batch cleaner unit/timer cleanly before swapping symlinks so no job runs on stale code.
systemctl stop miaoqia-data-cleaner.timer 2>/dev/null || true
systemctl stop miaoqia-data-cleaner.service 2>/dev/null || true
systemctl stop miaoqia-data-cleaner-sol.service 2>/dev/null || true

TMP_LINK="${BASE_DIR}/.current.tmp.$$"
ln -sfn "$TARGET" "$TMP_LINK"
mv -Tf "$TMP_LINK" "${BASE_DIR}/current"
echo "switched ${BASE_DIR}/current -> $(readlink -f "${BASE_DIR}/current")"

CORE_UNITS=(
  "miaoqia-dev-data@acq-admin.service"
  "miaoqia-dev-data@data-api.service"
  "miaoqia-dev-data@data-consumer.service"
  "miaoqia-dev-data@outbox-relay.service"
  "miaoqia-dev-data@public-search-consumer.service"
  "miaoqia-public-search-export.service"
  "miaoqia-public-search-workflow-worker.service"
  "miaoqia-public-search-api.service"
  "miaoqia-platform-consumer.service"
  "miaoqia-platform-api.service"
)
COLLECTOR_UNITS=(
  "miaoqia-dev-data@acq-scheduler.service"
  "miaoqia-dev-data@acq-fetcher.service"
)

for unit in "${CORE_UNITS[@]}"; do
  echo "restarting ${unit}..."
  systemctl restart "$unit"
  if [[ "$unit" == "miaoqia-public-search-export.service" ]]; then
    echo "waiting for ${unit} readiness..."
    for _ in 1 2 3 4 5; do
      if systemctl is-active --quiet "$unit"; then
        sleep 1
        break
      fi
      sleep 1
    done
    sleep 2
  fi
done

if [[ "$KEEP_PAUSED" -eq 1 ]]; then
  echo "COLLECTORS_KEPT_PAUSED=1"
  systemctl stop miaoqia-dev-data@acq-scheduler.service 2>/dev/null || true
  systemctl stop miaoqia-dev-data@acq-fetcher.service 2>/dev/null || true
  systemctl stop miaoqia-data-cleaner.timer 2>/dev/null || true
  VERIFY_UNITS=("${CORE_UNITS[@]}")
else
  for unit in "${COLLECTOR_UNITS[@]}"; do
    echo "restarting ${unit}..."
    systemctl restart "$unit"
  done
  if [[ "$ENABLE_CLEANER" -eq 1 ]]; then
    systemctl start miaoqia-data-cleaner.timer 2>/dev/null || true
  else
    systemctl stop miaoqia-data-cleaner.timer 2>/dev/null || true
  fi
  VERIFY_UNITS=("${CORE_UNITS[@]}" "${COLLECTOR_UNITS[@]}")
fi

EXPECTED_CWD="${TARGET}/src"
FAILED=0
for unit in "${VERIFY_UNITS[@]}"; do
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
  cmdline="$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null || true)"
  if [[ "$cmdline" == *"${BASE_DIR}/releases/"* && "$cmdline" != *"${TARGET}"* ]]; then
    echo "FAIL: ${unit} pid=${pid} cmdline references wrong release: ${cmdline}" >&2
    FAILED=1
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
