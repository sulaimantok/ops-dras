#!/usr/bin/env bash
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

mv -- "$tmp_file" "$target"
tmp_file=""

find "$backup_dir" -type f -name 'ops-dras-*.sql.gz' -mtime "+$retention_days" -delete
echo "$target"
