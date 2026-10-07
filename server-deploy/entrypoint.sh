#!/usr/bin/env bash
set -euo pipefail
umask 077
: "${ADMIN_PASSWORD:?ADMIN_PASSWORD is required}"
: "${API_KEY:?API_KEY is required}"
if [ "${#ADMIN_PASSWORD}" -lt 16 ] || [ "${#API_KEY}" -lt 32 ]; then
  echo '管理密码至少 16 位，API 密钥至少 32 位' >&2; exit 1
fi
mkdir -p /data/home /data/temp /data/profiles
chown app:app /data /data/home /data/temp /data/profiles
chmod 700 /data
exec gosu app /app/run.sh
