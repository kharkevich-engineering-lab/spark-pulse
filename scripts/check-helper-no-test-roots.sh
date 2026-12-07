#!/usr/bin/env bash
# Fail when a release-profile helper contains a test trust root (#299).
#
#   scripts/check-helper-no-test-roots.sh [binary]
#
# Builds the release profile (unless a binary is named), then looks for each
# public key in helper/trust/test-roots.pub in the binary, both as raw bytes
# and as hex text. While helper/trust/roots.pub is absent (until the key
# ceremony, #297) it also asserts the update path says "no trust roots
# compiled in".
set -euo pipefail

cd "$(dirname "$0")/.."
ROOTS=helper/trust/test-roots.pub
BINARY="${1:-}"

if [[ -z "$BINARY" ]]; then
  (cd helper && cargo build --release --locked)
  BINARY=helper/target/release/spark-pulse-helper
fi
[[ -f "$BINARY" ]] || { echo "check-helper-no-test-roots: $BINARY does not exist" >&2; exit 1; }
[[ -f "$ROOTS" ]] || { echo "check-helper-no-test-roots: $ROOTS does not exist" >&2; exit 1; }

python3 - "$BINARY" "$ROOTS" <<'EOF'
import sys

binary = open(sys.argv[1], "rb").read()
keys = []
for line in open(sys.argv[2]):
    line = line.split("#", 1)[0].strip()
    if line:
        keys.append(line.lower())
if len(keys) < 2:
    sys.exit(f"{sys.argv[2]} names fewer than two keys; the check would prove nothing")
for key in keys:
    for form, needle in (("raw", bytes.fromhex(key)), ("hex", key.encode()), ("HEX", key.upper().encode())):
        if needle in binary:
            sys.exit(f"check-helper-no-test-roots: test root {key[:16]}... is in the binary ({form})")
print(f"no test root among {len(keys)} appears in {sys.argv[1]}")
EOF

if [[ ! -f helper/trust/roots.pub ]]; then
  out="$("$BINARY" trust-status)"
  if [[ "$out" != "no trust roots compiled in" ]]; then
    echo "check-helper-no-test-roots: expected 'no trust roots compiled in', got: $out" >&2
    exit 1
  fi
  echo "with roots.pub absent the update path says: $out"
fi
