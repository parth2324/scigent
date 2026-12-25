#!/usr/bin/env bash
# Prove a PostgreSQL prefix is relocatable and has a working pgvector:
# copy it to a fresh temp path, initdb, start on a free TCP port, CREATE EXTENSION vector,
# run a vector query, stop.   Usage: selftest_postgres.sh <PREFIX>
set -euo pipefail
SRC="${1:?usage: $0 <PREFIX>}"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
cp -R "$SRC" "$T/moved-pgsql"
B="$T/moved-pgsql/bin"
PORT="${SELFTEST_PG_PORT:-55499}"
"$B/initdb" -D "$T/data" -U postgres --auth=trust --encoding=UTF8 --no-locale --no-instructions >/dev/null
"$B/pg_ctl" -D "$T/data" -l "$T/pg.log" -w \
  -o "-c port=$PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=" start
trap '"$B/pg_ctl" -D "$T/data" -m fast -w stop >/dev/null 2>&1 || true; rm -rf "$T"' EXIT
"$B/psql" -h 127.0.0.1 -p "$PORT" -U postgres -d postgres -v ON_ERROR_STOP=1 -qAt <<'SQL'
CREATE EXTENSION vector;
SELECT 'pgvector ' || extversion FROM pg_extension WHERE extname = 'vector';
SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector;
SQL
"$B/pg_ctl" -D "$T/data" -m fast -w stop >/dev/null
echo "selftest ok: relocated prefix runs, pgvector works"
