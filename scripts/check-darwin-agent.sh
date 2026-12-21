#!/usr/bin/env bash
# Fail when a macOS agent binary is not what a Mac node needs.
#
#   scripts/check-darwin-agent.sh <binary>
#
# It must be arm64, validly signed (arm64 macOS refuses to run unsigned code),
# and link only what every Mac has: a Homebrew library would load on the machine
# that built it and nowhere else. With REQUIRE_TEAM_ID set it must also carry
# that team's Developer ID signature with the hardened runtime, which is what a
# release ships.
set -euo pipefail

BINARY="${1:?usage: check-darwin-agent.sh <binary>}"
fail() { echo "check-darwin-agent: $*" >&2; exit 1; }

[[ -f "$BINARY" ]] || fail "$BINARY does not exist"
[[ "$(lipo -archs "$BINARY")" == "arm64" ]] || fail "$BINARY is not an arm64 binary"

libraries="$(otool -L "$BINARY" | tail -n +2 | awk '{print $1}')"
[[ -n "$libraries" ]] || fail "otool names no library for $BINARY"
while read -r library; do
  case "$library" in
    /usr/lib/* | /System/Library/*) ;;
    *) fail "links $library, which is not part of macOS" ;;
  esac
done <<<"$libraries"

codesign --verify --strict "$BINARY" || fail "$BINARY has no valid signature"
if [[ -n "${REQUIRE_TEAM_ID:-}" ]]; then
  requirement="anchor apple generic and certificate leaf[subject.OU] = \"$REQUIRE_TEAM_ID\" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
  codesign --verify --strict -R="$requirement" "$BINARY" ||
    fail "$BINARY is not signed with the Developer ID of team $REQUIRE_TEAM_ID"
  details="$(codesign -dv "$BINARY" 2>&1)"
  grep -q "flags=.*runtime" <<<"$details" || fail "$BINARY is signed without the hardened runtime"
fi
echo "check-darwin-agent: $BINARY is fine"
