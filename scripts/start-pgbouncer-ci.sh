#!/bin/sh
# Start PgBouncer (transaction mode) in front of the job's PostgreSQL for the
# topology-integration job, and print its URL on stdout once it answers.
# Prints nothing and exits 0 when it does not come up in time; the job sets
# SPARK_PULSE_REQUIRE_PGBOUNCER, so the tests that need it then fail the job
# (locally, without that variable, they skip). It never hangs: 120s to start
# and 30s of probes at most.
set -u
if ! timeout 120 docker run -d --name pgbouncer --network host \
    -e DB_HOST=127.0.0.1 -e DB_PORT=5432 -e DB_NAME=spark_pulse \
    -e DB_USER=pulse -e DB_PASSWORD=pulse \
    -e LISTEN_PORT=6432 -e LISTEN_ADDR=127.0.0.1 \
    -e AUTH_TYPE=plain -e POOL_MODE=transaction \
    -e MAX_CLIENT_CONN=100 -e DEFAULT_POOL_SIZE=10 \
    edoburu/pgbouncer:v1.26.1-p0 >&2; then
  echo "pgbouncer did not start; its tests will skip" >&2
  exit 0
fi
url="postgresql+psycopg://pulse:pulse@127.0.0.1:6432/spark_pulse"
i=0
while [ "$i" -lt 30 ]; do
  if python - "$url" >&2 <<'PY'
import sys
from sqlalchemy import create_engine, text
with create_engine(sys.argv[1], connect_args={"connect_timeout": 2}).connect() as c:
    c.execute(text("select 1"))
PY
  then
    echo "$url"
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done
docker logs pgbouncer >&2 2>&1 || true
echo "pgbouncer never answered; its tests will skip" >&2
exit 0
