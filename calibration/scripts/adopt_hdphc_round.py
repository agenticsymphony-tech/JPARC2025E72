#!/usr/bin/env python3
"""Restore an hdphc round snapshot to the live HDPHC param (manual override).

Usage: adopt_hdphc_round.py <run> <round> [--kaon] [--decode] [--hodo-runlist PATH]

Round directories come from iterate_hodo_chain (OUTPUT_DIR/calib/runXXXXX/hdphc_rounds/).
"""
import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import (  # noqa: E402
    calib_approval,
    calib_runlist,
    config,
    decode_run,
    hodo_btof_monitor,
    hodo_group,
    hodo_hdphc_rounds,
    runner,
)

RUNLIST_DIR = config.ANALYZER_DIR / "runmanager" / "runlist"


#_____________________________________________________________________________
def group_for_run(run, group_config=None):
    if group_config is None:
        return hodo_group.group_for_representative_run(run)
    group = hodo_group.load_group(group_config)
    if group is None or group["representative_run"] != int(run):
        runner.fail(f"run{int(run):05d} is not the representative in {group_config}")
    return group


#_____________________________________________________________________________
def decode_after_restore(run, suffix, runlist=None, group=None):
    if group:
        if runlist is not None:
            runner.fail("--hodo-runlist cannot select only one member of a Hodo group")
        for member_run, reference_run in hodo_group.parameter_setup_order(group):
            calib_runlist.run_create_runlist(
                "--hodo", member_run, suffix, ref=reference_run,
            )
            member_list = calib_runlist.hodo_runlist_path(member_run)
            if not member_list.is_file():
                runner.fail(f"hodo runlist not found: {member_list}")
            decode_run.run_decode(member_list)
        sources = [hodo_btof_monitor.hodo_root(member_run) for member_run in group["runs"]]
        merged = hodo_group.merge_inputs(group, sources)
        runner.info(f"Hodo group input refreshed: {merged}")
        return merged

    if runlist is not None:
        path = Path(runlist).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
    else:
        path = RUNLIST_DIR / config.SUB_DIR / f"hodo_run{int(run):05d}.yml"
    if not path.is_file():
        runner.fail(f"hodo runlist not found: {path}")
    decode_run.run_decode(path)
    return path


#_____________________________________________________________________________
def main():
    p = runner.Parser(__doc__)
    p.add_argument("run", type=int)
    p.add_argument("round", type=int, help="1-based round index from journal")
    p.add_argument("--kaon", action="store_true")
    p.add_argument("--decode", action="store_true",
                   help="re-decode Hodo after restoring the param")
    p.add_argument("--hodo-runlist", type=Path, default=None)
    p.add_argument("--group-config", type=Path, default=None,
                   help="HODO_GROUP caliblist used for the representative run")
    a = p.parse_args()
    if a.run < 1 or a.round < 1:
        runner.fail("run and round must be >= 1")
    suffix = "K" if a.kaon else "Pi"
    group = group_for_run(a.run, a.group_config)
    if group:
        os.environ["E72_HODO_GROUP_NAME"] = group["name"]
        try:
            created_params = hodo_group.prepare_group_user_params(group)
        except (OSError, TypeError, ValueError) as error:
            runner.fail(f"Hodo group UserParam preparation failed: {error}")
        runner.info(
            f"Hodo group {group['name']}: prepared {len(created_params)} missing "
            f"run-specific UserParam file(s)"
        )
    journal = hodo_hdphc_rounds.load_journal(a.run)
    rounds = {int(e["round"]) for e in journal}
    if a.round not in rounds:
        runner.fail(f"round {a.round} not in journal {sorted(rounds)}")
    dest = hodo_hdphc_rounds.restore_round(a.run, a.round, suffix)
    hodo_hdphc_rounds.write_summary(a.run, adopted=a.round)
    runner.info(f"restored {dest.name} from round_{a.round:02d}")
    if calib_approval.invalidate_approval(
        a.run, f"adopt_hdphc_round {a.round}",
    ):
        runner.info(
            f"run{a.run:05d}: final approval cleared after hdphc adopt "
            f"(awaiting re-approval)"
        )
    if a.decode:
        decode_after_restore(a.run, suffix, a.hodo_runlist, group)
    sys.exit(runner.EXIT_OK)


if __name__ == "__main__":
    main()
