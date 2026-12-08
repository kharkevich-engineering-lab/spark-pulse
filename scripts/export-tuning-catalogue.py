#!/usr/bin/env python3
"""Export the node-tuning catalogue for the privileged helper (#308).

`spark_pulse/agent/node_tuning.py` is the one catalogue; the helper embeds its
command lists from `helper/catalogue/tunings.json` (see `helper/build.rs`) and
holds no second copy. Run it like `scripts/generate-proto.sh` after changing
`node_tuning.py`:

    python scripts/export-tuning-catalogue.py          # rewrite the file
    python scripts/export-tuning-catalogue.py --check  # fail when it is stale
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from spark_pulse.agent import node_tuning  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = ROOT / node_tuning.CATALOGUE_JSON_PATH
    fresh = node_tuning.catalogue_json()
    if args.check:
        if not target.exists() or target.read_text() != fresh:
            print(f"{target} is stale: run scripts/export-tuning-catalogue.py")
            return 1
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(fresh)
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
