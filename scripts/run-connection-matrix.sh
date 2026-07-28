#!/usr/bin/env bash
# Run the standard connection-limit matrix as distinct, retained benchmark legs.
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_root"

exec ./run.sh \
  --connection-limits 8,20,50,100 \
  --scenarios "${SCENARIOS:-raw,queue}" \
  --size "${SIZE:-512MiB}" \
  --rounds "${ROUNDS:-1}" \
  --api-transport "${API_TRANSPORT:-network}" \
  "$@"
