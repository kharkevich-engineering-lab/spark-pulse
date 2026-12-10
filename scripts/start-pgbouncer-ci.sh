#!/bin/sh
# Start PgBouncer (transaction mode) in front of the job's PostgreSQL for the
# topology-integration job, and print its URL on stdout once it answers.
# Prints nothing and exits 0 when it does not come up in time, so the tests
# that need it skip rather than the job hanging or failing on a service.
set -u
dir=$(mktemp -d)
cat >"$dir/pgbouncer.ini" <<'INI'
[databases]
spark_pulse = host=127.0.0.1 port=5432 dbname=spark_pulse user=pulse password=pulse
[pgbouncer]
listen_addr = 127.0.0.1
listen_port = 6432
auth_type = trust
pool_mode = transaction
default_pool_size = 10
max_client_conn = 100
max_prepared_statements = 100
ignore_startup_parameters = extra_float_digits,options
INI
if ! timeout 120 docker run -d --name pgbouncer --network host \
    -v "$dir/pgbouncer.ini:/etc/pgbouncer/pgbouncer.ini:ro" \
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
