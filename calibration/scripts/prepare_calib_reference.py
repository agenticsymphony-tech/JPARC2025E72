#!/usr/bin/env python3
"""Configure verified DC/D5 reference reuse without fitting or approving a run."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.lib import calib_reference, runner

def main():
    parser = runner.Parser(__doc__)
    parser.add_argument("run", type=int)
    parser.add_argument("--source", type=int, required=True)
    parser.add_argument("--kaon", action="store_true")
    parser.add_argument("--momentum", type=float, required=True)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    try:
        calib_reference.write_plan(args.run, args.source,
            particle="kaon" if args.kaon else "pion", momentum=args.momentum)
        if not args.plan_only:
            calib_reference.prepare(args.run)
    except (OSError, ValueError) as error:
        runner.fail(str(error))
    import calib_dispatch as dispatch
    dispatch.sync_run_ledger(args.run)
    runner.info(f"run{args.run:05d}: reference run{args.source:05d} "
                + ("planned; waiting for verified approval" if args.plan_only else "configured and verified"))

if __name__ == "__main__":
    main()
