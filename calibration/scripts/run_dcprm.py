#!/usr/bin/env python3
"""BC (BLC) drift chamber calibration: fit, then write the params.

Usage: run_dcprm.py <run...> {t0,drift,resi,reso} [--bcout|--bcin|--all] [--separate] [--kaon] [--debug] [--qa-only] [--force]
  t0     BLC_TDC -> DCTDC (update_param.py dctdc)
  drift  BLC_DRFT -> DCDRFT (BLC_DRFT writes param/DCDRFT/<sub>/DCDriftParam_runXXXXX_<S>.root itself)
  resi   BLC_residual -> DCGEO Ofs (update_param.py residual)
  reso   BLC_pull: exclusive pull width p -> common Res_new = p * mean(Res in group) in DCGEO
         (default one Res for a+b; --separate one each for a and b; --all one for BLC1+BLC2).
         Iterate: decode BcIn/BcOut -> reso -> decode.
Chamber: BcOut by default, --bcin for BcIn. Input: DATA_DIR/runXXXXX_<BcIn|BcOut>.root (create_runlist.py).
Runs are processed one by one. resi and reso judge convergence (calibration/scripts/calib_convergence.py);
the exit code is the worst of the runs: 3 check/settled over 2 written (decode again) over 4 skip
(--debug / no results) over 0 converged; 1 failed.
"""
import sys
from contextlib import nullcontext
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib.param import exclusive_param_lock  # noqa: E402
from common.lib.dcgeo_calibration_lock import lock_runs  # noqa: E402
from common.lib import (  # noqa: E402
    calib_approval,
    calib_auto,
    config,
    dc_qa_slack,
    qa_session,
    runner,
    slack_notify,
)


def chamber(args):
    return "BcIn" if args.bcin else "BcOut"


def chamber_flag(args):
    return "--bcin" if args.bcin else "--bcout"


#_____________________________________________________________________________
def _dc_session(run, suffix, args, mode, input_path):
    session = qa_session.begin(
        run,
        f"dc_{mode}",
        dc_qa_slack.source_paths(
            run,
            mode,
            kaon=args.kaon,
            bcin=args.bcin,
            all_chambers=bool(getattr(args, "all", False)),
        ),
        input_path=input_path,
        meta={
            "family": "dc",
            "auto": calib_auto.enabled(),
            "mode": mode,
            "particle": "kaon" if args.kaon else "pion",
            "bcin": bool(args.bcin),
            "all": bool(getattr(args, "all", False)),
        },
    )
    qa_session.attach_params(
        session,
        [dc_qa_slack.param_path(run, mode, kaon=args.kaon)],
        role="fit_input",
    )
    return session


#_____________________________________________________________________________
def after_qa_slack(run, mode, args, rc, session=None):
    """Post chamber QA PDFs; failed delivery requires human review."""
    if session is not None:
        session.setdefault("meta", {})["fit_rc"] = rc
    posted, post_msg = dc_qa_slack.try_post_after_dcprm(
        run,
        mode,
        kaon=args.kaon,
        bcin=args.bcin,
        all_chambers=bool(getattr(args, "all", False)),
        session=session,
    )
    if not posted:
        from common.lib import calib_anomaly
        calib_anomaly.remember_check_reason(
            run, ("drift_input_invalid: DCDRFT not updated; "
                  if ((session or {}).get("meta") or {}).get("input_invalid") else "")
            + f"qa_delivery_failed: {post_msg}; qa_exec_id={(session or {}).get('exec_id', '')}",
        )
        runner.warn(f"Slack QA post failed: {post_msg}")
        if rc != runner.EXIT_FAIL:
            rc = runner.EXIT_CHECK
    elif not post_msg.startswith("slack skip:"):
        runner.info(post_msg)
    if rc in (runner.EXIT_CHECK, runner.EXIT_FAIL):
        suffix = "K" if args.kaon else "Pi"
        chamber = "all" if getattr(args, "all", False) else ("bcin" if args.bcin else "bcout")
        status = "CHECK" if rc == runner.EXIT_CHECK else "FAILED"
        ok_n, nmsg = slack_notify.try_notify_failure(
            run,
            f"dc_{mode}_{chamber}_{suffix}",
            f"[{status}] run{run:05d} dc {mode} ({chamber}) exit={rc} — available QA PDF was posted first when present",
        )
        if not ok_n:
            runner.warn(f"Slack failure notify failed: {nmsg}")
        elif nmsg.startswith("notified"):
            runner.info(nmsg)
    return rc


def fit_and_update(run, suffix, args, exe_name, ptype, mode):
    """One chamber: run exe_name on its decode, then update_param.py ptype for that chamber."""
    (exe,) = runner.require_bins(exe_name)
    root = runner.input_root(run, chamber(args), suffix, args.force)
    session = _dc_session(run, suffix, args, mode, root)
    runner.step(f"run{run:05d}: {exe_name} ({chamber(args)})")
    try:
        runner.sh(f"{exe} {root} {suffix}")
        rc = runner.update_param(run, suffix, ptype, chamber_flag(args), debug=args.debug)
    except SystemExit as error:
        rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
        runner.warn(f"{exe_name} stage stopped with exit={rc}; attempting the available QA")
    return after_qa_slack(run, mode, args, rc, session=session)


def do_t0(run, suffix, args):
    return fit_and_update(run, suffix, args, "BLC_TDC", "dctdc", "t0")


def do_resi(run, suffix, args):
    return fit_and_update(run, suffix, args, "BLC_residual", "residual", "resi")


def do_drift(run, suffix, args):
    """BLC_DRFT writes the DCDRFT ROOT param itself; back it up first."""
    (exe,) = runner.require_bins("BLC_DRFT")
    root = runner.input_root(run, chamber(args), suffix, args.force)
    session = _dc_session(run, suffix, args, "drift", root)
    blocked, reason = (False, "")
    if not args.debug:
        blocked, reason = calib_approval.write_blocked(run, mode="drift")
    drift_path = dc_qa_slack.param_path(run, "drift", kaon=args.kaon)
    rc = runner.EXIT_SKIP if args.debug else runner.EXIT_OK
    fit_failed = False
    with (exclusive_param_lock(drift_path) if not args.debug else nullcontext()):
        if not args.debug:
            blocked, reason = calib_approval.write_blocked(run, mode="drift")
            if blocked:
                runner.warn(f"drift param write blocked: {reason}; running fit in debug mode for QA")
                rc = runner.EXIT_CHECK
                fit_failed = True
            else:
                runner.backup_file(drift_path)
        runner.step(f"run{run:05d}: BLC_DRFT ({chamber(args)})" + (" QA-only" if fit_failed else ""))
        command = f"{exe} {root} {suffix}"
        if args.debug or fit_failed:
            command += " --debug"
        try:
            runner.sh(command)
        except SystemExit as error:
            rc = runner.EXIT_CHECK if fit_failed else (
                error.code if isinstance(error.code, int) else runner.EXIT_FAIL
            )
            if error.code == runner.EXIT_CHECK:
                from common.lib import calib_anomaly
                calib_anomaly.remember_check_reason(
                    run, "drift_input_invalid: empty or invalid plane input; DCDRFT not updated",
                )
                session.setdefault("meta", {}).update(qa_only=True, input_invalid=True)
            runner.warn(f"BLC_DRFT fit stopped with exit={error.code}; attempting the available QA")
        if not args.debug and not fit_failed and rc == runner.EXIT_OK:
            from common.lib import calib_anomaly
            drift_reason = calib_anomaly.drift_graph_anomaly(drift_path)
            if drift_reason:
                calib_anomaly.remember_check_reason(run, drift_reason)
                rc = runner.EXIT_CHECK
    return after_qa_slack(run, "drift", args, rc, session=session)


def do_reso(run, suffix, args):
    (exe,) = runner.require_bins("BLC_pull")
    dets = ["BcIn", "BcOut"] if args.all else [chamber(args)]
    roots = [runner.input_root(run, d, suffix, args.force) for d in dets]
    session = _dc_session(run, suffix, args, "reso", roots[0])
    rc = runner.EXIT_OK
    for d, root in zip(dets, roots):
        runner.step(f"run{run:05d}: BLC_pull ({d})")
        try:
            runner.sh(f"{exe} {root} {suffix}")
        except SystemExit as error:
            rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
            runner.warn(f"BLC_pull ({d}) stopped with exit={rc}; attempting the available QA")
            break
    qa_only = bool(getattr(args, "qa_only", False))
    if qa_only:
        session.setdefault("meta", {})["qa_only"] = True
    if rc == runner.EXIT_OK and not qa_only:
        opts = ["--all" if args.all else chamber_flag(args)] + (["--separate"] if args.separate else [])
        try:
            rc = runner.update_param(run, suffix, "resolution", *opts, debug=args.debug)
        except SystemExit as error:
            rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
            runner.warn(f"resolution update stopped with exit={rc}; attempting the available QA")
    return after_qa_slack(run, "reso", args, rc, session=session)


MODES = {"t0": do_t0, "drift": do_drift, "resi": do_resi, "reso": do_reso}


def main():
    parser = runner.base_parser(__doc__, list(MODES))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--bcout", action="store_true", help="BcOut (default)")
    group.add_argument("--bcin", action="store_true", help="BcIn")
    group.add_argument("--all", action="store_true",
                       help="reso only: one common Res for BLC1+BLC2 (p = mean of both); with --separate: 4 groups")
    parser.add_argument("--separate", action="store_true",
                        help="reso only: common Res per a/b (default one Res for a+b)")
    parser.add_argument("--qa-only", action="store_true",
                        help="reso only: regenerate pull QA from the existing decode; never write parameters")
    args = parser.parse_args()
    if (args.all or args.separate or args.qa_only) and args.mode != "reso":
        runner.fail("--all, --separate, and --qa-only are for mode reso only")
    if args.qa_only and args.debug:
        runner.fail("--qa-only and --debug are separate modes; do not combine them")
    suffix = runner.suffix_of(args)
    runner.info(f"mode {args.mode}, suffix {suffix}, " + ("BcIn+BcOut" if args.all else chamber(args))
                + (", --debug (no param written)" if args.debug else "")
                + (", --qa-only (no param write)" if args.qa_only else ""))
    codes = {}
    for run in args.runs:
        with lock_runs((run,)):
            codes[run] = MODES[args.mode](run, suffix, args)
    runner.info(f"done: {args.mode}; exit code per run {codes}")
    sys.exit(runner.worst(codes.values()))


if __name__ == "__main__":
    main()
