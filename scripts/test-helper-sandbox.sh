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
#   2. The two real units start from their rendered text, socket-activated the
#      way they run on a node: each `.socket` unit binds its path with
#      SocketMode/SocketUser/SocketGroup, and the helper takes the descriptor,
#      so this exercises the real bind (a chown the units could not make would
#      fail here). Restarting one unit leaves the other's socket in place and
#      answering, and a caller that can reach the socket but is not the agent's
#      uid is refused by SO_PEERCRED.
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
AGENT_GROUP="$(id -gn)"
INSTALLED=/usr/local/lib/spark-pulse/spark-pulse-helper
UNITS=(spark-pulse-helper.service spark-pulse-actions.service spark-pulse-caches.service)
SOCKET_UNITS=(spark-pulse-helper.socket spark-pulse-actions.socket spark-pulse-caches.socket)
SOCKETS=(/run/spark-pulse-helper/helper.sock /run/spark-pulse-actions/actions.sock /run/spark-pulse-caches/caches.sock)

if [ -n "${HELPER_BINARY:-}" ]; then
  BUILT="$HELPER_BINARY"
else
  (cd "$ROOT/helper" && cargo build --locked --quiet)
  BUILT="$ROOT/helper/target/debug/spark-pulse-helper"
fi

# The units hide /home and /tmp, so the binary runs from a system path.
sudo install -D -m 0755 "$BUILT" "$INSTALLED"

# Stand-ins for the hardware a runner lacks, so an action that needs a ConnectX
# port and NetworkManager (ConfigureFabricPort) really runs its dry run under the
# unit's sandbox instead of being skipped. They live in a system path because the
# units hide /home and /tmp. The fake `nmcli` answers nothing and appends what it
# was asked to a log, which the harness reads back (the helper swallows a child's
# stderr, and the log directory is the only path the dry-run unit may write).
STUBS=/usr/local/lib/spark-pulse-test
sudo install -d "$STUBS/bin" "$STUBS/log" "$STUBS/infiniband/rocep1s0f1/device/net/enp1s0f1np1"
sudo tee "$STUBS/bin/nmcli" >/dev/null <<FAKE
#!/bin/sh
echo "\$*" >> $STUBS/log/argv
exit 0
FAKE
sudo chmod 0755 "$STUBS/bin/nmcli"

# Set only if this script put `nobody` in the agent's group, so cleanup never
# removes a membership that was already there.
ADDED_NOBODY=0
# A helper config this script did not write is put back, not deleted.
HELPER_TOML=/etc/spark-pulse/helper.toml
HELPER_TOML_BACKUP=""
if [ -e "$HELPER_TOML" ]; then
  HELPER_TOML_BACKUP="$(mktemp)"
  sudo cp -p "$HELPER_TOML" "$HELPER_TOML_BACKUP"
fi
# What this script makes on a runner that lacked it, so cleanup puts back
# exactly that and nothing else.
CREATED_PWD_LOCK=0
CREATED_DOCKER_GROUP=0
CREATED_CACHE_DIR=0
CACHE_OWNER_BEFORE=""
RUN_DIRS=(/run/spark-pulse-helper /run/spark-pulse-actions /run/spark-pulse-caches)

cleanup() {
  if [ "$ADDED_NOBODY" = 1 ]; then sudo gpasswd -d nobody "$AGENT_GROUP" >/dev/null 2>&1 || true; fi
  sudo systemctl stop "${SOCKET_UNITS[@]}" "${UNITS[@]}" 2>/dev/null || true
  for unit in "${UNITS[@]}" "${SOCKET_UNITS[@]}"; do sudo rm -f "/etc/systemd/system/$unit"; done
  sudo rm -f "$INSTALLED"
  if [ "$CREATED_PWD_LOCK" = 1 ]; then sudo rm -f /etc/.pwd.lock; fi
  if [ "$CREATED_DOCKER_GROUP" = 1 ]; then sudo groupdel docker >/dev/null 2>&1 || true; fi
  if [ "$CREATED_CACHE_DIR" = 1 ]; then
    sudo rmdir "$AGENT_HOME/.cache" 2>/dev/null || true
  elif [ -n "$CACHE_OWNER_BEFORE" ]; then
    sudo chown "$CACHE_OWNER_BEFORE" "$AGENT_HOME/.cache" 2>/dev/null || true
  fi
  if [ -n "$HELPER_TOML_BACKUP" ]; then
    sudo cp -p "$HELPER_TOML_BACKUP" "$HELPER_TOML" && rm -f "$HELPER_TOML_BACKUP"
  else
    sudo rm -f "$HELPER_TOML"
  fi
  sudo rm -rf "$STUBS"
  sudo rm -rf "${RUN_DIRS[@]}"
  sudo systemctl daemon-reload || true
}
trap cleanup EXIT

# Whatever fails, say what systemd and the helper logged.
diagnose() {
  echo "--- systemd status and journal ---" >&2
  sudo systemctl status --no-pager "${SOCKET_UNITS[@]}" "${UNITS[@]}" >&2 || true
  sudo journalctl --no-pager -n 100 -u 'spark-pulse-*' >&2 || true
}
set -E
trap diagnose ERR

failures=0

# The repair actions act for the agent's user, which the helper learns from its
# config (#265): the dry runs read it the way the units do.
sudo mkdir -p /etc/spark-pulse
"$PYTHON" -c '
import sys
from spark_pulse.agent.bootstrap import render_helper_config
print(render_helper_config(int(sys.argv[1])), end="")
' "$AGENT_UID" | sudo tee /etc/spark-pulse/helper.toml >/dev/null

# The group repair takes the shadow tools' lock file and may not create it; the
# tools make it on first use, a fresh runner may not have run them yet.
if [ ! -e /etc/.pwd.lock ]; then sudo touch /etc/.pwd.lock; CREATED_PWD_LOCK=1; fi
# What the repair actions act on, made where a runner lacks it: a docker group,
# and the agent's ~/.cache (the only part of its home the unit may see).
if ! getent group docker >/dev/null; then sudo groupadd docker; CREATED_DOCKER_GROUP=1; fi
if [ -d "$AGENT_HOME/.cache" ]; then
  CACHE_OWNER_BEFORE="$(stat -c '%u:%g' "$AGENT_HOME/.cache")"
else
  sudo mkdir "$AGENT_HOME/.cache"
  CREATED_CACHE_DIR=1
fi
sudo chown "$AGENT_UID" "$AGENT_HOME/.cache"

echo "== dry-run of every registered action under its unit's sandbox"
mapfile -t ACTIONS < <("$INSTALLED" list-actions --json | "$PYTHON" -c '
import json, sys
for row in json.load(sys.stdin):
    if row["registered"] and row["platform"] != "DARWIN":
        print(row["name"], row["unit"])
')
for entry in "${ACTIONS[@]}"; do
  name="${entry% *}"
  unit_kind="${entry#* }"
  case "$unit_kind" in
    SERVE) unit=spark-pulse-helper.service ;;
    ACTIONS) unit=spark-pulse-actions.service ;;
    CACHES) unit=spark-pulse-caches.service ;;
    *) echo "FAIL $name: hosted by $unit_kind, which has no unit of its own"; failures=$((failures + 1)); continue ;;
  esac
  mapfile -t PROPERTIES < <("$PYTHON" -c '
import sys
from spark_pulse.agent.bootstrap import helper_unit_properties
print("\n".join(helper_unit_properties(sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4])))
' "$unit" "$AGENT_HOME" "$AGENT_UID" "$AGENT_GROUP")
  args=(-p "ReadWritePaths=$STUBS/log")
  for property in "${PROPERTIES[@]}"; do args+=(-p "$property"); done
  sudo rm -f "$STUBS/log/argv"
  rc=0
  out="$(sudo systemd-run --wait --pipe --collect --quiet "${args[@]}" "$INSTALLED" dry-run "$name" \
    --infiniband-dir "$STUBS/infiniband" --nmcli "$STUBS/bin/nmcli" 2>&1)" || rc=$?
  [ -n "$out" ] && echo "$out" | sed 's/^/     /'
  if [ "$rc" = 0 ]; then
    echo "ok   $name ($unit)"
    if [ "$name" = ConfigureFabricPort ]; then
      # It ran, read-only: the one listing, and nothing that changes a profile.
      asked="$(sudo cat "$STUBS/log/argv" 2>/dev/null || true)"
      echo "$asked" | sed 's/^/     nmcli was asked: /'
      if ! grep -q "^-t -e no -f NAME,UUID,DEVICE" <<<"$asked" \
        || grep -Eq "connection (add|modify|up|down)" <<<"$asked"; then
        echo "FAIL $name: its dry run did not do exactly one read-only listing"
        failures=$((failures + 1))
      fi
    fi
  elif [ "$rc" = 3 ]; then
    # This runner cannot run the action at all (no ConnectX, no NetworkManager),
    # so its sandbox was not exercised: record one dry-run on a Spark instead.
    echo "skip $name ($unit): not runnable on this host"
  else
    echo "FAIL $name: its dry run needs something $unit does not grant"
    failures=$((failures + 1))
  fi
done

# The dry runs' transient units leave their runtime directories behind; the real
# units start from a clean /run.
sudo rm -rf "${RUN_DIRS[@]}"

echo "== both units start, and restarting one leaves the other answering"
sudo mkdir -p /etc/spark-pulse
# The units and the helper's config come from the one uid.
"$PYTHON" - "$AGENT_UID" "$AGENT_HOME" "$AGENT_GROUP" <<'PY'
import subprocess, sys
from spark_pulse.agent.bootstrap import render_helper_config, render_helper_units
uid, home, group = int(sys.argv[1]), sys.argv[2], sys.argv[3]
files = {"/etc/spark-pulse/helper.toml": render_helper_config(uid)}
for name, text in render_helper_units(uid, group, home).items():
    files[f"/etc/systemd/system/{name}"] = text
for path, text in files.items():
    subprocess.run(["sudo", "tee", path], input=text.encode(),
                   stdout=subprocess.DEVNULL, check=True)
PY
sudo chmod 0644 /etc/spark-pulse/helper.toml
sudo systemctl daemon-reload
if ! sudo systemctl start "${SOCKET_UNITS[@]}"; then
  sudo systemctl status --no-pager "${SOCKET_UNITS[@]}" "${UNITS[@]}" || true
  sudo journalctl --no-pager -n 80 -u 'spark-pulse-*' || true
  exit 1
fi

wait_for_socket() {
  for _ in $(seq 1 50); do
    [ -S "$1" ] && "$INSTALLED" hello "$1" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  return 1
}

# The first connection activates each service.
for index in 0 1 2; do
  wait_for_socket "${SOCKETS[$index]}" || { echo "FAIL ${SOCKET_UNITS[$index]} did not answer Hello"; failures=$((failures + 1)); }
  if [ "$(stat -c '%a %U %G' "${SOCKETS[$index]}")" != "660 root $AGENT_GROUP" ]; then
    echo "FAIL ${SOCKETS[$index]} is $(stat -c '%a %U %G' "${SOCKETS[$index]}"), not 660 root $AGENT_GROUP"
    failures=$((failures + 1))
  fi
done
for index in 0 1 2; do
  other=$(((index + 1) % 3))
  # A socket unit cannot start while its service runs ("already active,
  # refusing"), so restarting the pair is stop both, start the socket.
  sudo systemctl stop "${SOCKET_UNITS[$index]}" "${UNITS[$index]}"
  sudo systemctl start "${SOCKET_UNITS[$index]}"
  if ! { [ -S "${SOCKETS[$other]}" ] && "$INSTALLED" hello "${SOCKETS[$other]}" >/dev/null; }; then
    echo "FAIL restarting ${SOCKET_UNITS[$index]} took ${SOCKET_UNITS[$other]}'s socket with it"
    failures=$((failures + 1))
  fi
  wait_for_socket "${SOCKETS[$index]}" || { echo "FAIL ${SOCKET_UNITS[$index]} did not come back"; failures=$((failures + 1)); }
  sudo systemctl restart "${UNITS[$index]}"
  if ! { [ -S "${SOCKETS[$other]}" ] && "$INSTALLED" hello "${SOCKETS[$other]}" >/dev/null; }; then
    echo "FAIL restarting ${UNITS[$index]} took ${SOCKET_UNITS[$other]}'s socket with it"
    failures=$((failures + 1))
  fi
  wait_for_socket "${SOCKETS[$index]}" || { echo "FAIL ${UNITS[$index]} did not come back"; failures=$((failures + 1)); }
  echo "ok   restarted ${SOCKET_UNITS[$index]} and ${UNITS[$index]}; the other kept answering"
done

# A uid that can reach the socket (it is put in the agent's group, so the mode
# does not stop it) but is not the agent's: SO_PEERCRED must be what refuses it.
if ! id -nG nobody | tr ' ' '\n' | grep -qx "$AGENT_GROUP"; then
  sudo usermod -aG "$AGENT_GROUP" nobody
  ADDED_NOBODY=1
fi
output="$(sudo -u nobody "$INSTALLED" hello "${SOCKETS[0]}" 2>&1 || true)"
case "$output" in
  *"closed the connection"*) echo "ok   a foreign uid with socket access was closed without a reply" ;;
  *) echo "FAIL a foreign uid was not refused by the peer check: $output"; failures=$((failures + 1)) ;;
esac
if [ "$ADDED_NOBODY" = 1 ]; then
  sudo gpasswd -d nobody "$AGENT_GROUP" >/dev/null
  ADDED_NOBODY=0
fi

if [ "$failures" -ne 0 ]; then
  echo "test-helper-sandbox: $failures failure(s)" >&2
  exit 1
fi
echo "test-helper-sandbox: ok"
