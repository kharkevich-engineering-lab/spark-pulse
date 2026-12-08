#!/bin/sh
# spark-pulse join installer (#311).
#
# Put this node's agent on the machine you run it on, enrol it with a join
# token, and start it as a user unit. No SSH, no control-plane login.
#
# You do not write this command: the control plane prints it, with the hash of
# this script and of every agent bundle it ships. Nothing fetched over plain
# HTTP is trusted by anything but those hashes, and the token is never put on
# an argument line or sent to the web port:
#
#   * the script is checked against its hash before it runs (`sha256sum -c`
#     in the command that fetched it);
#   * the agent bundle is checked against --bundle-sha256 before it is
#     unpacked, and the script refuses a platform the command carries no hash
#     for;
#   * the token comes from the environment (SPARK_PULSE_JOIN_TOKEN, invisible
#     to ps), goes to a 0600 file, and is spent by the agent on the enrolment
#     listener, over TLS, after the agent has checked the cluster's CA against
#     --pin.
#
# Run as the user the agent should run as, not as root.

set -eu

NAME=spark-pulse-agent
UNIT="$NAME.service"
SENTINEL_USER=SPARKPULSE_AGENT_USER

die() {
    printf 'spark-pulse join: %s\n' "$*" >&2
    exit 1
}

say() {
    printf 'spark-pulse join: %s\n' "$*"
}

usage() {
    cat <<'EOF'
usage: SPARK_PULSE_JOIN_TOKEN=<token> sh install.sh
         --control HOST:PORT[,HOST:PORT...]
         --enroll-target HOST:PORT[,HOST:PORT...]
         --pin <ca pin>
         --web http://HOST:PORT
         --bundle-sha256 TARGET=SHA256[,TARGET=SHA256...]
         [--sudoers] [--helper]
EOF
}

CONTROL=
ENROLL=
PIN=
WEB=
BUNDLE_SHAS=
SUDOERS=0
HELPER=0

while [ $# -gt 0 ]; do
    case "$1" in
        --control) [ $# -ge 2 ] || die "--control needs a value"; CONTROL=$2; shift 2 ;;
        --enroll-target) [ $# -ge 2 ] || die "--enroll-target needs a value"; ENROLL=$2; shift 2 ;;
        --pin) [ $# -ge 2 ] || die "--pin needs a value"; PIN=$2; shift 2 ;;
        --web) [ $# -ge 2 ] || die "--web needs a value"; WEB=$2; shift 2 ;;
        --bundle-sha256) [ $# -ge 2 ] || die "--bundle-sha256 needs a value"; BUNDLE_SHAS=$2; shift 2 ;;
        --sudoers) SUDOERS=1; shift ;;
        --helper) HELPER=1; shift ;;
        --token|--token=*) die "the token is read from SPARK_PULSE_JOIN_TOKEN, never from an argument (an argument is visible in ps)" ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

[ -n "${SPARK_PULSE_JOIN_TOKEN:-}" ] || die "SPARK_PULSE_JOIN_TOKEN is not set"
[ -n "$CONTROL" ] || die "--control is required"
[ -n "$ENROLL" ] || die "--enroll-target is required"
[ -n "$PIN" ] || die "--pin is required: there is no way to skip verifying the cluster"
[ -n "$WEB" ] || die "--web is required"
[ -n "$BUNDLE_SHAS" ] || die "--bundle-sha256 is required: the bundle is trusted only by its hash"

# Everything that reaches sed, the unit or a path is checked against a narrow
# set first, so a value cannot become a second directive.
case "$CONTROL$ENROLL" in
    *[!]A-Za-z0-9._:,[-]*) die "--control and --enroll-target take host:port addresses, comma separated" ;;
esac
case "$WEB" in
    http://*|https://*) ;;
    *) die "--web is a http:// or https:// URL" ;;
esac
case "$WEB" in
    *[!]A-Za-z0-9._:/[-]*) die "--web holds characters a control plane address does not" ;;
esac
case "$PIN" in
    *[!A-Za-z0-9+/=]*) die "--pin is a base64 value" ;;
esac

[ "$(id -u)" -ne 0 ] || die "run this as the user the agent should run as, not as root (sudo -u <user> sh ...)"

for tool in curl tar sed uname mktemp systemctl; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is required and was not found"
done

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | sed 's/ .*//'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | sed 's/ .*//'
    else
        die "sha256sum (or shasum) is required to check what was downloaded"
    fi
}

AGENT_USER=$(id -un)
AGENT_GROUP=$(id -gn)
AGENT_UID=$(id -u)
# The home directory is the account's, from the passwd database, never taken
# from the environment: a unit written for another home would run as nobody.
AGENT_HOME=$(getent passwd "$AGENT_USER" 2>/dev/null | cut -d: -f6)
[ -n "$AGENT_HOME" ] || die "no home directory is recorded for $AGENT_USER"
if [ -n "${HOME:-}" ] && [ "$HOME" != "$AGENT_HOME" ]; then
    die "HOME ($HOME) is not $AGENT_USER's home ($AGENT_HOME); run this as the account that will own the agent"
fi
case "$AGENT_USER" in
    *[!A-Za-z0-9_.\$-]*) die "user name $AGENT_USER holds characters this installer will not write into a unit" ;;
esac
case "$AGENT_GROUP" in
    "" | *[!A-Za-z0-9_.\$-]*) die "group name $AGENT_GROUP holds characters this installer will not write into a unit" ;;
esac
case "$AGENT_HOME" in
    /*) ;;
    *) die "HOME is not an absolute path" ;;
esac
case "$AGENT_HOME" in
    *[!A-Za-z0-9._/-]*) die "HOME holds characters this installer will not write into a unit" ;;
esac

# The target this node runs, from the machine and nothing else.
MACHINE=$(uname -m)
case "$MACHINE" in
    aarch64|arm64) TARGET=aarch64-unknown-linux-musl ;;
    x86_64|amd64) TARGET=x86_64-unknown-linux-musl ;;
    *) die "no agent is shipped for $MACHINE" ;;
esac

# The hash this command carries for that target: no hash, no install.
EXPECTED=
OLD_IFS=$IFS
IFS=,
for pair in $BUNDLE_SHAS; do
    case "$pair" in
        "$TARGET"=*) EXPECTED=${pair#*=} ;;
    esac
done
IFS=$OLD_IFS
[ -n "$EXPECTED" ] || die "the command carries no bundle hash for $TARGET; refusing to install an unpinned bundle"
case "$EXPECTED" in
    *[!0-9a-f]*) die "the bundle hash for $TARGET is not a sha256" ;;
esac

WORK=$(mktemp -d)
cleanup() {
    if [ -f "$WORK/token" ]; then
        shred -u "$WORK/token" 2>/dev/null || rm -f "$WORK/token"
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

say "fetching the $TARGET agent bundle"
# A busy control plane answers 429 with a Retry-After: wait that long, three times.
TRIES=0
while :; do
    CODE=$(curl -sS -o "$WORK/bundle.tar.gz" -D "$WORK/bundle.headers" -w '%{http_code}' "$WEB/agent/bundle?platform=$TARGET") || die "could not download the agent bundle from $WEB"
    case "$CODE" in
        200) break ;;
        429)
            TRIES=$((TRIES + 1))
            [ "$TRIES" -le 3 ] || die "the control plane is rationing bundle downloads; try again in a minute"
            WAIT=$(sed -n 's/^[Rr]etry-[Aa]fter: *\([0-9][0-9]*\).*/\1/p' "$WORK/bundle.headers" | head -n 1)
            WAIT=${WAIT:-5}
            [ "$WAIT" -le 60 ] || WAIT=60
            say "the control plane asked us to wait ${WAIT}s before downloading the bundle"
            sleep "$WAIT"
            ;;
        *) die "could not download the agent bundle from $WEB (HTTP $CODE)" ;;
    esac
done
ACTUAL=$(sha256_of "$WORK/bundle.tar.gz")
[ "$ACTUAL" = "$EXPECTED" ] || die "the agent bundle does not match the hash in your command (got $ACTUAL); nothing was unpacked or run"

mkdir "$WORK/unpacked"
tar -xzf "$WORK/bundle.tar.gz" -C "$WORK/unpacked" || die "the agent bundle did not unpack"
for needed in bin/spark-pulse-agent "units/$UNIT.in" BUNDLE.json; do
    [ -f "$WORK/unpacked/$needed" ] || die "the agent bundle is missing $needed"
done

VERSION=$(sed -n 's/.*"version": *"\([A-Za-z0-9._+-]*\)".*/\1/p' "$WORK/unpacked/BUNDLE.json" | head -n 1)
[ -n "$VERSION" ] || die "the agent bundle names no version"
RELEASE="$VERSION-$(printf '%s' "$EXPECTED" | cut -c1-12)"

ROOT="$AGENT_HOME/.local/share/spark-pulse/agent"
IDENTITY="$AGENT_HOME/.local/share/spark-pulse/agent-identity"
UNIT_DIR="$AGENT_HOME/.config/systemd/user"

# The bundle's agent, run from where it was unpacked: nothing is installed or
# repointed until the identity question below is settled and enrolment worked.
NEW_AGENT="$WORK/unpacked/bin/spark-pulse-agent"
chmod 0755 "$NEW_AGENT"
"$NEW_AGENT" --help >/dev/null 2>&1 || die "the agent does not run on this machine ($MACHINE)"

# The token: from the environment into a 0600 file, then out of the
# environment. The agent reads the file; nothing puts it in an argument.
umask 077
printf '%s\n' "$SPARK_PULSE_JOIN_TOKEN" >"$WORK/token"
unset SPARK_PULSE_JOIN_TOKEN

# A node that already holds an identity (an earlier run got this far and a later
# step failed, or the node was denied or removed since) is asked about it
# before anything is skipped: only an identity this control plane accepts, or
# is waiting on, is kept. One it denied or does not know is moved aside and the
# new token enrols the node again.
ENROLLED=0
# --sudoers and --helper write under /etc through sudo: find out it works
# before the token is spent, not after.
if [ "$SUDOERS" -eq 1 ] || [ "$HELPER" -eq 1 ]; then
    SUDO_OK=1
    if ! command -v sudo >/dev/null 2>&1; then
        SUDO_OK=0
        SUDO_WHY="sudo is not installed"
    elif ! sudo -n true 2>/dev/null; then
        if [ -t 0 ] && sudo -v; then
            :
        else
            SUDO_OK=0
            SUDO_WHY="sudo needs a password and there is no terminal to ask on"
        fi
    fi
    if [ "$SUDO_OK" -eq 0 ]; then
        # The helper cannot be installed without root: stop before the token
        # is spent. The doctor's sudoers rules are optional: carry on without.
        [ "$HELPER" -eq 0 ] || die "--helper needs sudo ($SUDO_WHY); drop the flag or fix sudo (nothing was enrolled)"
        say "warning: $SUDO_WHY; skipping the sudoers drop-ins (the doctor's repairs will not work until they are installed)"
        SUDOERS=0
    fi
fi
BACKUP=""
if [ -f "$IDENTITY/identity.json" ] && [ -f "$IDENTITY/node.crt" ] && [ -f "$IDENTITY/node.key" ] && [ -f "$IDENTITY/ca.pem" ]; then
    HELD_PIN=$(sed -n 's/.*"trust_bundle_pin": *"\([^"]*\)".*/\1/p' "$IDENTITY/identity.json" | head -n 1)
    if [ -n "$HELD_PIN" ] && [ "$HELD_PIN" != "$PIN" ]; then
        die "this node is enrolled to another control plane; remove $IDENTITY to join this one"
    fi
    STANDING=$("$NEW_AGENT" --check-identity --control "$CONTROL" --dir "$IDENTITY" 2>"$WORK/standing.err") || STANDING=error
    case "$STANDING" in
        accepted|awaiting)
            say "this node is already enrolled here ($STANDING); finishing the install. The new token was not used and is still live until it expires: revoke it from Join a node if you do not need it."
            ENROLLED=1
            ;;
        unknown|denied|expired|none)
            BACKUP="$IDENTITY.$(date +%Y%m%d%H%M%S).bak"
            mv "$IDENTITY" "$BACKUP" || die "could not move the old identity aside"
            say "the control plane no longer accepts this node's identity ($STANDING); moved it to $BACKUP and enrolling again"
            ;;
        *)
            die "could not ask the control plane whether this node's identity is still good ($STANDING $(tr '\n' ' ' <"$WORK/standing.err")); run the same command again once it is reachable"
            ;;
    esac
fi

if [ "$ENROLLED" -eq 1 ]; then
    NODE_ID=$(sed -n 's/.*"node_id": *"\([^"]*\)".*/\1/p' "$IDENTITY/identity.json" | head -n 1)
    NODE_ID=${NODE_ID:-existing}
else
    mkdir -p "$IDENTITY"
    chmod 0700 "$IDENTITY"
    say "enrolling with $ENROLL"
    if ! NODE_ID=$("$NEW_AGENT" --enroll-only \
        --control "$CONTROL" \
        --enroll-target "$ENROLL" \
        --token-file "$WORK/token" \
        --pin "$PIN" \
        --dir "$IDENTITY"); then
        if [ -n "$BACKUP" ]; then
            # Nothing is lost on a refusal: the identity moved aside goes back.
            rm -rf "$IDENTITY"
            mv "$BACKUP" "$IDENTITY" && say "restored the previous identity from $BACKUP"
        fi
        die "the agent could not enrol (its error is above); nothing was started"
    fi
fi

# Enrolled: now the release is laid out as the SSH installer lays it out (the
# whole bundle, extracted into <root>/<version>-<digest12>) and made current.
mkdir -p "$ROOT/$RELEASE" "$UNIT_DIR"
chmod 0755 "$ROOT/$RELEASE"
(umask 022; tar -xzf "$WORK/bundle.tar.gz" -C "$ROOT/$RELEASE") || die "the agent bundle did not unpack into $ROOT/$RELEASE"
ln -sfn "$RELEASE" "$ROOT/current"

sed \
    -e "s|@AGENT_USER@|$AGENT_USER|g" \
    -e "s|@AGENT_UID@|$AGENT_UID|g" \
    -e "s|@AGENT_HOME@|$AGENT_HOME|g" \
    -e "s|@CONTROL@|$CONTROL|g" \
    "$WORK/unpacked/units/$UNIT.in" >"$UNIT_DIR/$UNIT"
chmod 0644 "$UNIT_DIR/$UNIT"

if [ "$SUDOERS" -eq 1 ]; then
    for kind in nmcli tuning memory; do
        template="$WORK/unpacked/sudoers/$kind.in"
        [ -f "$template" ] || die "the agent bundle carries no sudoers drop-in for $kind"
        staged="$WORK/sudoers-$kind"
        sed -e "s|$SENTINEL_USER|$AGENT_USER|g" "$template" >"$staged"
        sudo visudo -cf "$staged" >/dev/null || die "the $kind sudoers drop-in did not parse"
        sudo install -m 0440 -o root -g root "$staged" "/etc/sudoers.d/spark-pulse-agent-$kind"
        say "installed /etc/sudoers.d/spark-pulse-agent-$kind"
    done
fi

if [ "$HELPER" -eq 1 ]; then
    # keep_helper_switch CONF FILE: carry an explicit `allow_unsigned_updates =
    # false` of the node's CONF into the freshly rendered FILE. A CONF that
    # exists and cannot be read is a stop, not "no switch", and so is a value
    # that is neither true nor false: never a silent `true`. (The binary is
    # installed before the config, so a failed swap never leaves an old helper
    # facing a config it was not written for.)
    keep_helper_switch() {
        # Through sudo, as everything else here: a 0600 file or a directory the
        # operator cannot traverse must neither read as "no switch" nor stop a join.
        sudo test -e "$1" || sudo test -L "$1" || return 0
        existing=$(sudo cat "$1") || die "cannot read $1 to keep its allow_unsigned_updates setting"
        key_line=$(printf '%s\n' "$existing" | grep -E '^[[:space:]]*allow_unsigned_updates[[:space:]]*=' | tail -n 1 || true)
        [ -n "$key_line" ] || return 0
        if printf '%s\n' "$key_line" | grep -Eq '^[[:space:]]*allow_unsigned_updates[[:space:]]*=[[:space:]]*false[[:space:]]*(#.*)?$'; then
            sed -E 's/^([[:space:]]*allow_unsigned_updates[[:space:]]*=[[:space:]]*)true[[:space:]]*(#.*)?$/\1false/' "$2" >"$2.kept"
            mv "$2.kept" "$2"
        elif ! printf '%s\n' "$key_line" | grep -Eq '^[[:space:]]*allow_unsigned_updates[[:space:]]*=[[:space:]]*true[[:space:]]*(#.*)?$'; then
            die "$1 has an allow_unsigned_updates line that is neither true nor false: fix it, then run this again"
        fi
    }
    # The privileged helper's units, as the SSH installer writes them (the
    # bundle carries them rendered with stand-ins for the agent's uid, group
    # and home). Needs root: every step below goes through sudo.
    helper_bin="$WORK/unpacked/bin/spark-pulse-helper"
    [ -f "$helper_bin" ] || die "the agent bundle carries no helper for $TARGET"
    HELPER_SHA=$(sed -n 's/.*"helper_sha256": *"\([0-9a-f]*\)".*/\1/p' "$WORK/unpacked/BUNDLE.json" | head -n 1)
    [ -n "$HELPER_SHA" ] || die "the agent bundle names no helper digest"
    [ "$(sha256_of "$helper_bin")" = "$HELPER_SHA" ] || die "the helper does not match the digest the bundle names"
    HELPER_VERSION=$(sed -n 's/.*"helper_version": *"\([A-Za-z0-9._+-]*\)".*/\1/p' "$WORK/unpacked/BUNDLE.json" | head -n 1)
    HELPER_DIR=/usr/local/lib/spark-pulse
    versioned="spark-pulse-helper-$(printf '%s' "$HELPER_SHA" | cut -c1-12)"
    mkdir "$WORK/helper"
    # Every unit the bundle carries (the helper's, the actions' and the caches'
    # today), not a list written here: a unit added to the bundle is installed.
    [ -f "$WORK/unpacked/helper/helper.toml.in" ] || die "the agent bundle is missing helper/helper.toml.in"
    HELPER_UNIT_FILES=""
    HELPER_SOCKETS=""
    HELPER_SERVICES=""
    for template in "$WORK"/unpacked/helper/*.service.in "$WORK"/unpacked/helper/*.socket.in; do
        [ -f "$template" ] || continue
        unit=$(basename "$template" .in)
        HELPER_UNIT_FILES="$HELPER_UNIT_FILES $unit"
        case "$unit" in
            *.socket) HELPER_SOCKETS="$HELPER_SOCKETS $unit" ;;
            *.service) HELPER_SERVICES="$HELPER_SERVICES $unit" ;;
        esac
    done
    [ -n "$HELPER_SOCKETS" ] || die "the agent bundle carries no helper units"
    for name in helper.toml $HELPER_UNIT_FILES; do
        [ -f "$WORK/unpacked/helper/$name.in" ] || die "the agent bundle is missing helper/$name.in"
        sed \
            -e "s|4294967294|$AGENT_UID|g" \
            -e "s|SPARKPULSE_AGENT_GROUP|$AGENT_GROUP|g" \
            -e "s|/SPARKPULSE_AGENT_HOME|$AGENT_HOME|g" \
            "$WORK/unpacked/helper/$name.in" >"$WORK/helper/$name"
    done
    # Root's switch for unsigned updates is written `true` by every install for
    # now (#356), but a node whose root set it to `false` keeps it so.
    keep_helper_switch /etc/spark-pulse/helper.toml "$WORK/helper/helper.toml"
    if grep -Eq '^[[:space:]]*allow_unsigned_updates[[:space:]]*=[[:space:]]*true' "$WORK/helper/helper.toml"; then
        say "helper updates are unsigned until release signing lands; set allow_unsigned_updates = false in /etc/spark-pulse/helper.toml to require a reinstall instead"
    fi
    if [ -n "$HELPER_VERSION" ]; then
        printf '%s\n' "$HELPER_VERSION" >"$WORK/helper/helper.version"
    fi
    sudo install -d -m 0755 -o root -g root "$HELPER_DIR" /etc/spark-pulse
    sudo install -m 0755 -o root -g root "$helper_bin" "$HELPER_DIR/$versioned"
    sudo ln -sfn "$versioned" "$HELPER_DIR/spark-pulse-helper.new"
    sudo mv -T "$HELPER_DIR/spark-pulse-helper.new" "$HELPER_DIR/spark-pulse-helper"
    sudo install -m 0644 -o root -g root "$WORK/helper/helper.toml" /etc/spark-pulse/helper.toml
    if [ -f "$WORK/helper/helper.version" ]; then
        sudo install -m 0644 -o root -g root "$WORK/helper/helper.version" /etc/spark-pulse/helper.version
    fi
    for unit in $HELPER_UNIT_FILES; do
        sudo install -m 0644 -o root -g root "$WORK/helper/$unit" "/etc/systemd/system/$unit"
    done
    sudo install -d -m 0755 -o root -g root /var/lib/spark-pulse
    sudo install -d -m 0700 -o "$AGENT_USER" -g "$AGENT_GROUP" /var/lib/spark-pulse/helper-stage
    sudo systemctl daemon-reload
    # shellcheck disable=SC2086 # the lists are unit names, split on purpose
    sudo systemctl enable --now $HELPER_SOCKETS
    # shellcheck disable=SC2086
    sudo systemctl stop $HELPER_SERVICES
    # A service restarted beside its socket starts without the inherited fd and
    # cannot bind; stopped, the next connection activates it with the fd.
    # shellcheck disable=SC2086
    sudo systemctl restart $HELPER_SOCKETS
    for sock in /run/spark-pulse-helper/helper.sock /run/spark-pulse-actions/actions.sock /run/spark-pulse-caches/caches.sock; do
        sudo "$HELPER_DIR/spark-pulse-helper" hello "$sock" >/dev/null || die "the helper did not answer on $sock"
    done
    say "installed the privileged helper"
fi

XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$AGENT_UID}
export XDG_RUNTIME_DIR
if command -v loginctl >/dev/null 2>&1; then
    loginctl enable-linger "$AGENT_USER" 2>/dev/null || say "could not enable lingering; the agent will stop when you log out"
fi
# Lingering starts the user's systemd instance; give its bus a moment.
WAITED=0
while [ ! -S "$XDG_RUNTIME_DIR/bus" ] && [ "$WAITED" -lt "${SPARK_PULSE_JOIN_BUS_WAIT:-30}" ]; do
    sleep 1
    WAITED=$((WAITED + 1))
done
[ -S "$XDG_RUNTIME_DIR/bus" ] || die "your user systemd session is not up yet ($XDG_RUNTIME_DIR/bus); this node is enrolled, so run the same command again to finish the install"
systemctl --user daemon-reload
systemctl --user enable "$UNIT" >/dev/null 2>&1 || die "could not enable $UNIT"
systemctl --user restart "$UNIT" || die "could not start $UNIT"

say "enrolled as $NODE_ID and started $UNIT"
say "the node connects once admitted (immediately if the command was preapproved)"
