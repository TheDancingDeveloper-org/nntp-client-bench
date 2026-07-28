#!/usr/bin/env bash
# Fast, sequential mock-NNTP comparison matrix for iterative work.
# Deliberately excludes the 20 GiB and capped-memory legs.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p logs

run_matrix_point() {
  local label=$1
  local size=$2
  local started result log
  started=$(date -u +%Y%m%d_%H%M%S)
  log="logs/${label}_${started}.log"
  echo "==> ${label}: ${size}"
  set +e
  ./run.sh \
    --scenarios raw --size "$size" --rounds 1 --connections 8 \
    --timeout 7200 --ready-timeout 300 --memory-limit 0 \
    --api-transport "${API_TRANSPORT:-network}" 2>&1 | tee "$log"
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
run_matrix_point full_1g 1GiB || failed=1
run_matrix_point full_5g 5GiB || failed=1
exit "$failed"
