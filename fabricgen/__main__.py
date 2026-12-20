"""CLI: python -m fabricgen [--config fabric.yml] [--check]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import model as fabric_model
from .render import ROOT, render_all, stale, write


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fabricgen", description=__doc__)
    ap.add_argument("--config", default=str(ROOT / "fabric.yml"))
    ap.add_argument("--out", default=str(ROOT), help="output root (default: repo root)")
    ap.add_argument("--check", action="store_true",
                    help="do not write; exit 1 if generated files are out of date")
    args = ap.parse_args(argv)

    try:
        m = fabric_model.build(fabric_model.load(args.config))
    except fabric_model.FabricError as e:
        print(f"fabric.yml is invalid: {e}", file=sys.stderr)
        return 2

    files = render_all(m)
    out = Path(args.out)
    if args.check:
        bad = stale(files, out)
        if bad:
            print("Out of date (run `python -m fabricgen`):\n  " + "\n  ".join(bad))
            return 1
        print(f"OK: {len(files)} generated files are up to date")
        return 0

    write(files, out)
    print(f"Rendered {len(files)} files for {len(m['routers'])} routers and "
          f"{len(m['hosts'])} hosts into {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
