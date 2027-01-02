#!/bin/sh
set -eu

target=${1:-.env}

if [ -e "$target" ] || [ -L "$target" ]; then
  printf 'Refusing to overwrite existing %s.\n' "$target" >&2
  exit 1
fi

rand_hex() {
  bytes=$1
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$bytes" | tr -d '\r\n'
  elif [ -r /dev/urandom ] && command -v od >/dev/null 2>&1; then
    LC_ALL=C dd if=/dev/urandom bs=1 count="$bytes" 2>/dev/null | od -An -tx1 | tr -d ' \t\r\n'
  else
    printf 'Unable to generate random bytes: install openssl or provide /dev/urandom and od.\n' >&2
    exit 1
  fi
}

rand_fernet_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand 32 | openssl base64 -A | tr '+/' '-_' | tr -d '\r\n'
  elif [ -r /dev/urandom ] && command -v base64 >/dev/null 2>&1; then
    dd if=/dev/urandom bs=1 count=32 2>/dev/null | base64 | tr -d '\r\n' | tr '+/' '-_'
  else
    printf 'Unable to generate Fernet key: install openssl or provide /dev/urandom and base64.\n' >&2
    exit 1
  fi
}

secret_key=$(rand_hex 32)
postgres_password=$(rand_hex 24)
admin_password=$(rand_hex 16)
cluster_credentials_key=$(rand_fernet_key)

if [ "${#secret_key}" -ne 64 ] || [ "${#postgres_password}" -ne 48 ] || [ "${#admin_password}" -ne 32 ] || [ "${#cluster_credentials_key}" -ne 44 ]; then
  printf 'Secret generation failed length validation; %s was not created.\n' "$target" >&2
  exit 1
fi

# Create with mode 0600 atomically (noclobber refuses existing files and symlinks).
created_target=0
cleanup_partial() {
  rc=$?
  trap - EXIT HUP INT TERM
  if [ "$created_target" -eq 1 ]; then
    exec 3>&- 2>/dev/null || true
    rm -f -- "$target"
  fi
  # ksh93 enters EXIT trap with rc=0 on failed exec redirection; any trap firing here is an error.
  if [ "$rc" -eq 0 ]; then
    rc=1
  fi
  exit "$rc"
}

umask 077
set -C
trap cleanup_partial EXIT
trap 'exit 1' HUP INT TERM

exec 3>"$target"
created_target=1
printf '%s\n' \
  '# Image tag used by docker-compose.quickstart.yml' \
  'OPS_DRAS_IMAGE_TAG=0.4.0' \
  '' \
  '# Flask' \
  "SECRET_KEY=${secret_key}" \
  '' \
  '# PostgreSQL' \
  'POSTGRES_DB=ops_dras' \
  'POSTGRES_USER=ops_dras' \
  "POSTGRES_PASSWORD=${postgres_password}" \
  '' \
  '# Fernet key for encrypting stored OpenStack cluster credentials' \
  "CLUSTER_CREDENTIALS_KEY=${cluster_credentials_key}" \
  '' \
  '# Keep 1 for HTTPS. Set to 0 only for local HTTP testing on localhost.' \
  'SESSION_COOKIE_SECURE=1' \
  'SESSION_LIFETIME_HOURS=8' \
  '' \
  '# Initial admin account created on first boot' \
  'DEFAULT_ADMIN_USERNAME=admin' \
  "DEFAULT_ADMIN_PASSWORD=${admin_password}" \
  '' \
  '# OpenStack call and login defaults' \
  'OPENSTACK_TIMEOUT=30' \
  'BACKUP_POLL_INTERVAL=5' \
  'BACKUP_POLL_TIMEOUT=1800' \
  'RESTORE_POLL_TIMEOUT=7200' \
  'TASK_MAX_ATTEMPTS=3' \
  'TASK_RETRY_BASE_SECONDS=5' \
  'WORKER_POLL_INTERVAL=2' \
  'LOGIN_RATE_LIMIT_ATTEMPTS=5' \
  'LOGIN_RATE_LIMIT_WINDOW=300' \
  'REQUIRE_HTTPS_AUTH_URL=1' \
  '' \
  '# Optional: host path to a PEM CA bundle for docker-compose.ca.yml' \
  '# OPENSTACK_CA_BUNDLE_HOST_PATH=/absolute/path/to/openstack-ca-bundle.crt' \
  '' \
  '# Behind a reverse proxy, set the exact proxy peer IP(s). See docs/deployment.md.' \
  '# TRUSTED_PROXIES=' \
  >&3
exec 3>&-
chmod 600 "$target"
created_target=0
trap - EXIT HUP INT TERM

printf 'Created %s (mode 0600).\n' "$target"
printf 'Read DEFAULT_ADMIN_USERNAME and DEFAULT_ADMIN_PASSWORD from %s before signing in.\n' "$target"
