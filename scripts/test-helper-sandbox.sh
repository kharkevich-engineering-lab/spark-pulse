#!/usr/bin/env bash
# Run every registered helper action's `dry-run` under the sandboxing of the unit
# that hosts it, and restart each unit in turn (#248).
#
# This runs on a CI runner VM (a container has no systemd as PID 1) with
# passwordless sudo. Two things are proved:
#
#   1. Each action's `dry_run` succeeds under `systemd-run -p <the rendered
#      properties of its unit>`. An action that needs a capability or a write
#      path its unit does not grant fails here, not on a node. The loop is over
#      `spark-pulse-helper list-actions --json`, so an action added later is
#      covered with no line of its own beyond implementing `dry_run`.
#   2. The two real units start from their rendered text, and restarting one
#      leaves the other's socket in place and answering: each has its own
#      RuntimeDirectory, and systemd removes a unit's when it stops.
#
# The runner is not DGX OS: polkit and D-Bus behaviour differ, so an action that
# reaches D-Bus also needs one manual `dry-run` under the real units on a Spark.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
[ -x "$ROOT/.venv/bin/python" ] && PYTHON="$ROOT/.venv/bin/python"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

AGENT_HOME="${AGENT_HOME:-$HOME}"
AGENT_USER="$(id -un)"
AGENT_UID="$(id -u)"
INSTALLED=/usr/local/lib/spark-pulse/spark-pulse-helper
UNITS=(spark-pulse-helper.service spark-pulse-actions.service)
SOCKETS=(/run/spark-pulse-helper/helper.sock /run/spark-pulse-actions/actions.sock)

if [ -n "${HELPER_BINARY:-}" ]; then
  BUILT="$HELPER_BINARY"
else
  (cd "$ROOT/helper" && cargo build --locked --quiet)
  BUILT="$ROOT/helper/target/debug/spark-pulse-helper"
fi

# The units hide /home and /tmp, so the binary runs from a system path.
sudo install -D -m 0755 "$BUILT" "$INSTALLED"

cleanup() {
  sudo systemctl stop "${UNITS[@]}" 2>/dev/null || true
  for unit in "${UNITS[@]}"; do sudo rm -f "/etc/systemd/system/$unit"; done
  sudo rm -f /etc/spark-pulse/helper.toml "$INSTALLED"
  sudo systemctl daemon-reload || true
}
trap cleanup EXIT

failures=0

echo "== dry-run of every registered action under its unit's sandbox"
mapfile -t ACTIONS < <("$INSTALLED" list-actions --json | "$PYTHON" -c '
import json, sys
for row in json.load(sys.stdin):
    if row["registered"]:
        print(row["name"], row["unit"])
')
for entry in "${ACTIONS[@]}"; do
  name="${entry% *}"
  unit_kind="${entry#* }"
  case "$unit_kind" in
    SERVE) unit=spark-pulse-helper.service ;;
    ACTIONS) unit=spark-pulse-actions.service ;;
    *) echo "FAIL $name: hosted by $unit_kind, which has no unit of its own"; failures=$((failures + 1)); continue ;;
  esac
  mapfile -t PROPERTIES < <("$PYTHON" -c '
import sys
from spark_pulse.agent.bootstrap import helper_unit_properties
print("\n".join(helper_unit_properties(sys.argv[1], sys.argv[2], sys.argv[3])))
' "$unit" "$AGENT_HOME" "$AGENT_USER")
  args=()
  for property in "${PROPERTIES[@]}"; do args+=(-p "$property"); done
  if sudo systemd-run --wait --pipe --collect --quiet "${args[@]}" "$INSTALLED" dry-run "$name"; then
    echo "ok   $name ($unit)"
  else
    echo "FAIL $name: its dry run needs something $unit does not grant"
    failures=$((failures + 1))
  fi
done

echo "== both units start, and restarting one leaves the other answering"
sudo mkdir -p /etc/spark-pulse
printf 'agent_uid = %s\n' "$AGENT_UID" | sudo tee /etc/spark-pulse/helper.toml >/dev/null
sudo chmod 0644 /etc/spark-pulse/helper.toml
"$PYTHON" - "$AGENT_USER" "$AGENT_UID" "$AGENT_HOME" <<'PY'
import subprocess, sys
from spark_pulse.agent.bootstrap import render_helper_units
user, uid, home = sys.argv[1], int(sys.argv[2]), sys.argv[3]
for name, text in render_helper_units(user, uid, home).items():
    subprocess.run(["sudo", "tee", f"/etc/systemd/system/{name}"], input=text.encode(),
                   stdout=subprocess.DEVNULL, check=True)
PY
sudo systemctl daemon-reload
sudo systemctl start "${UNITS[@]}"

wait_for_socket() {
  for _ in $(seq 1 50); do
    [ -S "$1" ] && "$INSTALLED" hello "$1" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  return 1
}

for index in 0 1; do
  wait_for_socket "${SOCKETS[$index]}" || { echo "FAIL ${UNITS[$index]} did not answer Hello"; failures=$((failures + 1)); }
done
for index in 0 1; do
  other=$((1 - index))
  sudo systemctl restart "${UNITS[$index]}"
  if ! { [ -S "${SOCKETS[$other]}" ] && "$INSTALLED" hello "${SOCKETS[$other]}" >/dev/null; }; then
    echo "FAIL restarting ${UNITS[$index]} took ${UNITS[$other]}'s socket with it"
    failures=$((failures + 1))
  fi
  wait_for_socket "${SOCKETS[$index]}" || { echo "FAIL ${UNITS[$index]} did not come back"; failures=$((failures + 1)); }
  echo "ok   restarted ${UNITS[$index]}; ${UNITS[$other]} kept answering"
done

# A caller that is not the agent is closed with no reply.
if sudo -u nobody "$INSTALLED" hello "${SOCKETS[0]}" >/dev/null 2>&1; then
  echo "FAIL a foreign uid got an answer"
  failures=$((failures + 1))
fi

if [ "$failures" -ne 0 ]; then
  echo "test-helper-sandbox: $failures failure(s)" >&2
  exit 1
fi
echo "test-helper-sandbox: ok"
