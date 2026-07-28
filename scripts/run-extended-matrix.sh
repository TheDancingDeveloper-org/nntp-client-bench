#!/usr/bin/env bash
# Long, sequential mock-NNTP comparison matrix.
# Each invocation of run.sh fully tears down the active client before moving on.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p logs

run_matrix_point() {
  local label=$1
  local size=$2
  local memory_limit=$3
  local started result log
  started=$(date -u +%Y%m%d_%H%M%S)
  log="logs/${label}_${started}.log"
  echo "==> ${label}: ${size}; client memory limit=${memory_limit}"
  set +e
  ./run.sh \
    --scenarios raw --size "$size" --rounds 1 --connections 8 \
    --timeout 7200 --ready-timeout 300 --memory-limit "$memory_limit" 2>&1 | tee "$log"
  local status=${PIPESTATUS[0]}
  set -e
  result=$(sed -n 's/^Results: //p' "$log" | tail -n 1)
  if [[ -z "$result" ]]; then
    echo "No result artifact found for ${label}" >&2
    return 1
  fi
  python3 render_report.py "$result"
  if (( status != 0 )); then
    echo "${label} completed with failed or timed-out legs; retaining its artifact and continuing." >&2
  fi
  return "$status"
}

failed=0
run_matrix_point full_1g 1GiB 0 || failed=1
run_matrix_point full_5g 5GiB 0 || failed=1
run_matrix_point full_20g 20GiB 0 || failed=1
run_matrix_point lowmem_5g 5GiB "${LOW_MEMORY_LIMIT:-512MiB}" || failed=1
exit "$failed"
