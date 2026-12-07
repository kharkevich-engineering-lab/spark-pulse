#!/usr/bin/env bash
# Fail when a helper binary is not what the helper has to be.
#
#   scripts/check-helper-binary.sh <binary>
#
# The helper is a glibc binary that must run on DGX OS (Ubuntu 24.04) and later,
# so it may use no GLIBC_ symbol version above 2.35 (Ubuntu 22.04's floor), and
# it must not link NVML or libbpf: NVML is `dlopen`ed at run time, because the
# driver ships it and a NEEDED entry would stop the helper starting on a node
# with no GPU driver. OBJDUMP overrides the objdump used.
set -euo pipefail

FLOOR_MAJOR=2
FLOOR_MINOR=35
BINARY="${1:?usage: check-helper-binary.sh <binary>}"
OBJDUMP="${OBJDUMP:-objdump}"

if [[ ! -f "$BINARY" ]]; then
  echo "check-helper-binary: $BINARY does not exist" >&2
  exit 1
fi

failed=0

# objdump on its own, so its failure (a foreign architecture, a static binary
# with no dynamic section) fails the check instead of reading as "no symbols".
if ! symbols="$("$OBJDUMP" -T "$BINARY")"; then
  echo "check-helper-binary: objdump -T failed on $BINARY" >&2
  exit 1
fi
versions="$(printf '%s\n' "$symbols" | grep -o 'GLIBC_[0-9][0-9.]*' | sed 's/^GLIBC_//' | sort -u || true)"
if [[ -z "$versions" ]]; then
  echo "check-helper-binary: no GLIBC_ versions in $BINARY; it is not a dynamically linked glibc binary" >&2
  exit 1
fi
for version in $versions; do
  major="${version%%.*}"
  rest="${version#*.}"
  minor="${rest%%.*}"
  if (( major > FLOOR_MAJOR || (major == FLOOR_MAJOR && minor > FLOOR_MINOR) )); then
    echo "check-helper-binary: needs GLIBC_$version, above the GLIBC_$FLOOR_MAJOR.$FLOOR_MINOR floor" >&2
    failed=1
  fi
done

if ! headers="$("$OBJDUMP" -p "$BINARY")"; then
  echo "check-helper-binary: objdump -p failed on $BINARY" >&2
  exit 1
fi
needed="$(printf '%s\n' "$headers" | awk '$1 == "NEEDED" {print $2}')"
for lib in $needed; do
  case "$lib" in
    libnvidia-ml*|libbpf*)
      echo "check-helper-binary: links $lib; it must be dlopen()ed, never a NEEDED entry" >&2
      failed=1
      ;;
  esac
done

if (( failed )); then exit 1; fi
echo "check-helper-binary: ok ($BINARY: glibc <= $FLOOR_MAJOR.$FLOOR_MINOR, no libnvidia-ml or libbpf)"
