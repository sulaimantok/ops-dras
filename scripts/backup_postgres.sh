#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi
set -euo pipefail

project_dir=${1:-/home/ubuntu/ops-dras}
backup_dir=${2:-$project_dir/backups}
retention_days=${BACKUP_RETENTION_DAYS:-14}

if [[ ! "$retention_days" =~ ^[0-9]+$ ]]; then
  echo "error: BACKUP_RETENTION_DAYS must be a non-negative integer" >&2
  exit 1
fi

mkdir -p -- "$backup_dir"
cd -- "$project_dir"

timestamp=$(date +%Y%m%d-%H%M%S)
target="$backup_dir/ops-dras-$timestamp.sql.gz"
tmp_file=$(mktemp "${target}.tmp.XXXXXX")

cleanup() {
  if [[ -n "${tmp_file:-}" && -e "$tmp_file" ]]; then
    rm -f -- "$tmp_file"
  fi
}
trap cleanup EXIT

set +e
docker compose exec -T postgres pg_dump \
  -U "${POSTGRES_USER:-ops_dras}" "${POSTGRES_DB:-ops_dras}" | gzip > "$tmp_file"
pipeline_status=$?
set -e

if (( pipeline_status != 0 )); then
  echo "error: pg_dump pipeline failed with exit code $pipeline_status; existing backups were not pruned" >&2
  exit "$pipeline_status"
fi

if [[ ! -s "$tmp_file" ]]; then
  echo "error: backup archive is empty; existing backups were not pruned" >&2
  exit 1
fi

if ! gzip -t -- "$tmp_file"; then
  echo "error: backup archive failed gzip integrity check; existing backups were not pruned" >&2
  exit 1
fi

if ! decompressed_bytes=$(gzip -dc -- "$tmp_file" | wc -c); then
  echo "error: failed to decompress backup archive for verification; existing backups were not pruned" >&2
  exit 1
fi

if (( decompressed_bytes == 0 )); then
  echo "error: decompressed SQL payload is empty; existing backups were not pruned" >&2
  exit 1
fi

if [[ -e "$target" || -L "$target" ]]; then
  echo "error: backup target already exists: $target; existing backups were not overwritten or pruned" >&2
  exit 1
fi

if ln_err=$(LC_ALL=C ln -- "$tmp_file" "$target" 2>&1); then
  rm -f -- "$tmp_file"
  tmp_file=""
elif [[ -e "$target" || -L "$target" || "$ln_err" == *"File exists"* ]]; then
  echo "error: backup target already exists: $target; existing backups were not overwritten or pruned" >&2
  exit 1
elif [[ "$ln_err" == *"not supported"* || "$ln_err" == *"Operation not permitted"* || "$ln_err" == *"Function not implemented"* ]]; then
  mv -- "$tmp_file" "$target"
  tmp_file=""
else
  echo "error: failed to finalize backup at $target: $ln_err; existing backups were not pruned" >&2
  exit 1
fi

if ! find -H "$backup_dir" -maxdepth 1 -type f \
  -name 'ops-dras-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9].sql.gz' \
  -mtime "+$retention_days" -delete; then
  echo "warning: backup saved and verified at $target, but pruning old backups failed" >&2
  exit 1
fi

echo "$target"
