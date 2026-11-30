#!/usr/bin/env python3
"""Hodoscope calibration: fit, then write the params (update_param.py).

Usage: run_hodo.py <run...> {hdprm,t0,hdphc,htof} [--kaon] [--ftof] [--debug] [--force]
                   [--skip-qa] [--qa-only] [--adopted-round K]
  hdprm  <det>_HDPRM for the detector set of lib/config.py HODO_DETECTORS -> HDPRM
  t0     T0_Offset -> HDPRM (BH2 T0 offsets)
  hdphc  <det>_PHC for the detector set -> HDPHC
  htof   HTOF_Calib (TDC, ADC, PHC in one pass) -> HDPRM and HDPHC
Input: DATA_DIR/runXXXXX_Hodo.root (create_runlist.py --hodo); htof also DATA_DIR/runXXXXX_TPCHelixHTOF.root.
Runs are processed one by one, except htof, which merges the runs and labels the result with the
first run. For htof, --force also allows a TPCHelixHTOF older than that run's Hodo (logged as a warning).
Exit code: worst over runs (and htofprm/htofphc); 0 OK, 4 skip/debug, 3 check, 2 not converged, 1 fail.
"""
import json
import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import (  # noqa: E402
    config,
    hodo_group,
    hodo_qa_pdf,
    phc_range_gate,
    qa_session,
    runner,
    slack_notify,
)


#_____________________________________________________________________________
def hodo_param_path(run, mode, suffix):
    """Per-run Hodo param path written by update_param for this mode."""
    if mode in ("hdprm", "t0"):
        return (
            config.PARAM_DIR / "HDPRM" / config.SUB_DIR
            / f"HodoParam_run{run:05d}_{suffix}"
        )
    if mode == "hdphc":
        return (
            config.PARAM_DIR / "HDPHC" / config.SUB_DIR
            / f"HodoPHCParam_run{run:05d}_{suffix}"
        )
    raise ValueError(f"unsupported hodo mode for param path: {mode!r}")


#_____________________________________________________________________________
def _notify_phc_ask_after_pdf(run, manifest=None):
    if manifest and manifest.get("exec_id"):
        ok_ask, ask_msg = phc_range_gate.notify_pending_phc_ask(run, qa_exec_id=manifest["exec_id"])
    else:
        ok_ask, ask_msg = phc_range_gate.notify_pending_phc_ask(run)
    if not ok_ask:
        runner.warn(f"PHC range Slack note failed: {ask_msg}")
    elif ask_msg not in ("no phc ask pending",) and not str(ask_msg).startswith(
        "slack skip:"
    ):
        runner.info(f"PHC range ask: {ask_msg}")


#_____________________________________________________________________________
def after_qa_merge(run, mode, args, rc, session=None, root_path=None):
    """Merge detector QA PDFs; incomplete book raises the run to EXIT_CHECK.

    hdphc prepends the BTOF histogram to detector PHC QA, including under
    --skip-qa. Other modes still skip merge when --skip-qa is set. When a PHC
    range ask is pending, post Custom/Go after the PDF.
    """
    phc_ask = mode == "hdphc" and phc_range_gate.pending_phc_ask(run)
    if session is not None and session.get("meta", {}).get("phc_adoption_verified") is False:
        from common.lib import calib_anomaly
        calib_anomaly.remember_check_reason(run, "phc_adoption_score_mismatch: combined decode not verified")
        if rc != runner.EXIT_FAIL:
            rc = runner.EXIT_CHECK
    if session is not None:
        session.setdefault("meta", {})["fit_rc"] = rc
    if getattr(args, "skip_qa", False) and mode != "hdphc":
        return rc
    if mode not in hodo_qa_pdf.MERGE_MODES:
        if phc_ask:
            _notify_phc_ask_after_pdf(run)
        return rc
    from common.lib import hodo_selection, hodo_btof_monitor
    suffix = "K" if args.kaon else "Pi"
    if session is not None and hodo_selection.selection(run, suffix):
        session["meta"].update(hodo_selection.metadata(run, suffix))
        cover = hodo_selection.cover_pdf(
            run, suffix, mode, root_path or hodo_btof_monitor.hodo_root(run),
        )
        session["meta"].setdefault("extra_qa_paths", []).insert(0, str(cover))
    ok, message, out = hodo_qa_pdf.merge(
        run, mode, kaon=args.kaon, ftof=args.ftof, dry_run=False, session=session,
        root_path=root_path,
    )
    if ok:
        runner.info(message)
        manifest = None
        post_pdf = out
        if session is not None and out is not None:
            _ok, _msg, hashes = qa_session.verify_sources(session)
            sealed = qa_session.seal_outputs(session, [out])
            suffix = "K" if args.kaon else "Pi"
            if not getattr(args, "qa_only", False):
                qa_session.attach_params(
                    session, [hodo_param_path(run, mode, suffix)], role="written",
                )
            manifest_path = qa_session.write_manifest(
                session, source_hashes=hashes, output_pdfs=sealed,
            )
            manifest = qa_session.load_manifest(manifest_path)
            post_pdf = sealed[0]
            runner.info(f"QA manifest: {manifest_path}")
        posted, post_msg = slack_notify.try_post_hodo_after_merge(
            run, mode, kaon=args.kaon, ftof=args.ftof, pdf_path=post_pdf,
            manifest=manifest,
        )
        if not posted:
            from common.lib import calib_anomaly
            calib_anomaly.remember_check_reason(
                run, f"qa_delivery_failed: {post_msg}; qa_exec_id={(manifest or {}).get('exec_id', '')}",
            )
            runner.warn(f"Slack QA post failed: {post_msg}")
            if rc != runner.EXIT_FAIL:
                rc = runner.EXIT_CHECK
        elif not post_msg.startswith("slack skip:"):
            runner.info(post_msg)
        partial_qa = (session.get("meta") or {}).get("partial_qa") if session else None
        if posted and isinstance(partial_qa, dict):
            from common.lib import calib_anomaly
            omitted = ", ".join(partial_qa.get("omitted") or [])
            calib_anomaly.remember_check_reason(
                run, f"hodo_partial_qa: omitted {omitted}",
            )
            runner.warn(f"Hodo QA is partial; omitted: {omitted}")
            if rc in (runner.EXIT_OK, runner.EXIT_SKIP, runner.EXIT_NOT_CONVERGED):
                rc = runner.EXIT_CHECK
        if phc_ask and posted and not isinstance(partial_qa, dict):
            _notify_phc_ask_after_pdf(run, manifest)
        return rc
    from common.lib import calib_anomaly
    calib_anomaly.remember_check_reason(run, f"qa_delivery_failed: QA PDF merge failed: {message}")
    runner.warn(f"QA PDF merge failed: {message}")
    suffix = "K" if args.kaon else "Pi"
    ok_n, nmsg = slack_notify.try_notify_failure(
        run,
        f"hodo_merge_{mode}_{suffix}",
        f"[CHECK] run{run:05d} hodo {mode} QA PDF merge failed: {message}",
    )
    if not ok_n:
        runner.warn(f"Slack failure notify failed: {nmsg}")
    elif nmsg.startswith("notified"):
        runner.info(nmsg)
    if rc in (runner.EXIT_OK, runner.EXIT_SKIP, runner.EXIT_NOT_CONVERGED):
        return runner.EXIT_CHECK
    return rc


#_____________________________________________________________________________
def phc_round_metadata(run, args):
    """Round labels from explicit iterator flags or the active dispatch plan."""
    from common.lib import calib_lanes

    round_i = getattr(args, "hdphc_round", None)
    total = getattr(args, "hdphc_rounds", None)
    lane = calib_lanes.active_lane()
    if lane:
        state_path = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}" / "lanes" / lane / "calib_dispatch_state.json"
        try:
            state = json.loads(state_path.read_text())
        except (OSError, ValueError):
            state = {}
        if state.get("step") == "hodo_hdphc":
            round_i = (state.get("opts") or {}).get("hdphc_round", round_i)
        rounds = [
            (step.get("opts") or {}).get("hdphc_round")
            for step in (state.get("plan") or {}).get("steps", [])
            if step.get("name") == "hodo_hdphc"
        ]
        rounds = [value for value in rounds if isinstance(value, int) and value > 0]
        if rounds and not getattr(args, "qa_only", False):
            total = max(rounds)
    metadata = {}
    if round_i is not None:
        metadata["hdphc_round"] = int(round_i)
    if total is not None:
        metadata["hdphc_rounds"] = int(total)
    return metadata


#_____________________________________________________________________________
def fit_and_update(run, suffix, args, mode, bin_suffix):
    """Fit every detector of the set of `mode`, then write that mode's params."""
    qa_only = bool(getattr(args, "qa_only", False))
    if qa_only and mode != "hdphc":
        runner.fail("--qa-only is only for hdphc")
    if qa_only and getattr(args, "skip_qa", False):
        runner.fail("--qa-only cannot be combined with --skip-qa")
    dets = config.hodo_detectors(mode, args.ftof)
    bins = runner.require_bins(*[f"{d}_{bin_suffix}" for d in dets])
    root = runner.input_root(run, "Hodo", suffix, args.force)
    from common.lib import beam_selection, hodo_btof_monitor, hodo_selection
    hodo_selection.require_sources(run, suffix, mode, root, args.ftof)
    if hodo_selection.selection(run, suffix):
        runner.info(f"Hodo input=All (no beam PID selection), output parameter={suffix}")
    if beam_selection.requirement(run, suffix) is not None:
        runlist = config.ANALYZER_DIR / "runmanager/runlist" / config.SUB_DIR / f"hodo_run{run:05d}.yml"
        beam_selection.require(run, suffix, root,
                               parameter_files=hodo_btof_monitor.parameters_from_runlist(runlist))
    meta = {
        "family": "hodo",
        "mode": mode,
        "particle": "kaon" if args.kaon else "pion",
        "ftof": bool(args.ftof),
        "qa_kind": "post_adopt" if qa_only else "fit",
    }
    group = getattr(args, "hodo_group", None)
    if group is not None:
        from common.lib import hodo_group

        meta.update(hodo_group.qa_metadata(group))
    meta.update(hodo_selection.metadata(run, suffix))
    if mode == "hdphc":
        meta.update(phc_round_metadata(run, args))
    adopted = getattr(args, "adopted_round", None)
    if adopted is not None:
        meta["adopted_round"] = int(adopted)
        meta["phc_adoption"] = "retained_initial" if adopted == 0 else "updated"
        from common.lib import hodo_hdphc_rounds, phc_quality
        comparisons = hodo_hdphc_rounds.compare_candidates(hodo_hdphc_rounds.load_journal(run))
        selected_quality = next((row for row in comparisons if row["round"] == int(adopted)), None)
        if selected_quality is not None:
            meta["phc_quality_lines"] = phc_quality.summary_lines(selected_quality)
            meta["phc_quality_warnings"] = selected_quality.get("warnings", [])
        validation_path = hodo_hdphc_rounds.rounds_dir(run) / "adoption_validation.json"
        if validation_path.is_file():
            import json
            validation = json.loads(validation_path.read_text())
            parameter = hodo_hdphc_rounds.hdphc_param_path(run, suffix)
            if (validation.get("decision") == "independent"
                    and validation.get("param_sha") == qa_session.file_sha256(parameter)):
                from common.lib import phc_independent
                meta["phc_adoption"] = "independent"
                meta["phc_adopted_groups"] = validation["groups"]
                meta["phc_adoption_lines"] = phc_independent.selection_lines(validation["groups"])
                verified = (validation.get("matches") is True
                            and validation.get("decoded_input_token") == qa_session.input_token(root))
                meta["phc_adoption_verified"] = verified
                meta["phc_quality_lines"] = (phc_quality.summary_lines(validation["final_comparison"])
                                             if verified else ["組合せ後のROOT照合は未確認です。"])
                meta["phc_quality_warnings"] = validation["final_comparison"].get("warnings", []) if verified else []
                cover = hodo_qa_pdf.img_dir(run) / f"run{run:05d}_phc_adoption_{suffix}.pdf"
                phc_independent.adoption_cover_pdf(validation, cover, verified=verified)
                meta.setdefault("extra_qa_paths", []).append(str(cover))
    session = qa_session.begin(
        run,
        f"hodo_{mode}",
        hodo_qa_pdf.source_paths(run, mode, args.kaon, args.ftof),
        input_path=root,
        meta=meta,
    )
    qa_session.attach_params(
        session, [hodo_param_path(run, mode, suffix)], role="fit_input",
    )
    shared_before = None
    if mode == "hdphc" and not qa_only:
        from common.lib import phc_shared
        shared_before = qa_session.snapshot_hash(phc_shared.report_path(run, suffix))
    runner.step(f"run{run:05d}: {bin_suffix} fit for {dets}")
    import os
    from common.lib import fit_overrides
    flat = fit_overrides.write_flat_mip_left(run)
    os.environ["E72_FIT_OVERRIDE"] = str(flat)
    os.environ["E72_MIP_FIT_OVERRIDE"] = str(fit_overrides.write_flat_mip_fit(run))
    os.environ["E72_HDPRM_FIT_OVERRIDE"] = str(fit_overrides.write_flat_hdprm_fit(run))
    fit_codes = []
    for b in bins:
        try:
            runner.sh(f"{b} {root} {suffix}", env=hodo_selection.environment(run, suffix, detector=Path(b).name.split("_")[0]))
            fit_codes.append(runner.EXIT_OK)
        except SystemExit as error:
            fit_code = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
            fit_codes.append(fit_code)
            runner.warn(f"{b} fit stopped with exit={fit_code}; continuing to collect available QA")
    fit_rc = runner.worst(fit_codes)
    if fit_rc != runner.EXIT_OK:
        return after_qa_merge(run, mode, args, fit_rc, session=session, root_path=root)
    if qa_only:
        runner.info("--qa-only: params not written")
        rc = runner.EXIT_OK
    else:
        try:
            rc = runner.update_param(
                run, suffix, mode, *(["--ftof"] if args.ftof else []), debug=args.debug
            )
        except SystemExit as error:
            rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
            runner.warn(f"{mode} parameter update stopped with exit={rc}; attempting the available QA")
    if mode == "hdphc" and not qa_only:
        import json
        report_file = phc_shared.report_path(run, suffix)
        current_hash = qa_session.snapshot_hash(report_file)
        if current_hash is not None and current_hash != shared_before:
            report = json.loads(report_file.read_text())
            if report.get("input_token") != session["input_token"]:
                rc = runner.EXIT_CHECK
                runner.warn("shared PHC report does not match this decode; attempting the available QA")
            else:
                session["meta"]["phc_shared"] = report
    return after_qa_merge(run, mode, args, rc, session=session, root_path=root)


#_____________________________________________________________________________
def do_hdprm(run, suffix, args):
    return fit_and_update(run, suffix, args, "hdprm", "HDPRM")


#_____________________________________________________________________________
def do_hdphc(run, suffix, args):
    return fit_and_update(run, suffix, args, "hdphc", "PHC")


#_____________________________________________________________________________
def do_t0(run, suffix, args):
    (exe,) = runner.require_bins("T0_Offset")
    root = runner.input_root(run, "Hodo", suffix, args.force)
    from common.lib import beam_selection, hodo_btof_monitor, hodo_selection
    hodo_selection.require_sources(run, suffix, "t0", root, False)
    if hodo_selection.selection(run, suffix):
        runner.info(f"Hodo input=All (no beam PID selection), output parameter={suffix}")
    if beam_selection.requirement(run, suffix) is not None:
        runlist = config.ANALYZER_DIR / "runmanager/runlist" / config.SUB_DIR / f"hodo_run{run:05d}.yml"
        beam_selection.require(run, suffix, root,
                               parameter_files=hodo_btof_monitor.parameters_from_runlist(runlist))
    session = qa_session.begin(
        run,
        "hodo_t0",
        hodo_qa_pdf.source_paths(run, "t0", args.kaon, False),
        input_path=root,
        meta={
            "family": "hodo",
            "mode": "t0",
            "particle": "kaon" if args.kaon else "pion",
            "ftof": False,
            **(hodo_group.qa_metadata(args.hodo_group)
               if getattr(args, "hodo_group", None) is not None else {}),
        },
    )
    qa_session.attach_params(
        session, [hodo_param_path(run, "t0", suffix)], role="fit_input",
    )
    runner.step(f"run{run:05d}: T0_Offset")
    import os
    from common.lib import fit_overrides
    overrides = fit_overrides.write_flat_t0_fit(run)
    try:
        runner.sh(f"{exe} {root} {suffix}", env={**hodo_selection.environment(run, suffix), "E72_T0_FIT_OVERRIDE": str(overrides)})
    except SystemExit as error:
        rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
        runner.warn(f"T0_Offset fit stopped with exit={rc}; attempting the available QA")
        return after_qa_merge(run, "t0", args, rc, session=session, root_path=root)
    try:
        rc = runner.update_param(run, suffix, "t0", debug=args.debug)
    except SystemExit as error:
        rc = error.code if isinstance(error.code, int) else runner.EXIT_FAIL
        runner.warn(f"T0 parameter update stopped with exit={rc}; attempting the available QA")
    return after_qa_merge(run, "t0", args, rc, session=session, root_path=root)


#_____________________________________________________________________________
def htof_dst(run, force=False):
    """DstTPCHelixHTOF output of the run (dE/dx-tagged helix x HTOF match); it must follow the Hodo decode."""
    dst = config.DATA_DIR / f"run{run:05d}_TPCHelixHTOF.root"
    if not dst.exists():
        runner.fail(f"{dst} not found (dst_create_runlist.py {run} --tpchelixhtof, then run the job)")
    hodo = config.DATA_DIR / f"run{run:05d}_Hodo.root"
    if hodo.exists() and dst.resolve().stat().st_mtime < hodo.resolve().stat().st_mtime:
        msg = (f"{dst.name} is older than {hodo.name}; regenerate it after the Hodo re-decode")
        if not force:
            runner.fail(f"{msg} (use --force to run anyway)")
        runner.warn(f"--force: allowing stale DST ({msg})")
    runner.info(f"input: {dst}")
    return dst


#_____________________________________________________________________________
def do_htof(runs, suffix, args):
    """HTOF_Calib on all runs merged; params labeled with the first run."""
    if args.kaon:
        runner.fail("htof supports Pi only (TPC dE/dx pion tag); --kaon is not implemented")
    if args.ftof:
        runner.warn("--ftof does not apply to htof; ignored")
    (exe,) = runner.require_bins("HTOF_Calib")
    pairs = [(runner.input_root(r, "Hodo", suffix, args.force), htof_dst(r, args.force)) for r in runs]
    if len(runs) > 1:
        runner.info(f"merging {len(runs)} runs; results/params labeled with run {runs[0]:05d}")
    runner.step("HTOF_Calib")
    runner.sh(f"{exe} " + " ".join(f"{h} {d}" for h, d in pairs))
    rc_prm = runner.update_param(runs[0], suffix, "htofprm", debug=args.debug)
    rc_phc = runner.update_param(runs[0], suffix, "htofphc", debug=args.debug)
    return runner.worst([rc_prm, rc_phc])


PER_RUN = {"hdprm": do_hdprm, "t0": do_t0, "hdphc": do_hdphc}


#_____________________________________________________________________________
def configure_group_input(args):
    """Use the stable merged ROOT when a single representative run is selected."""
    args.hodo_group = None
    if args.input_root is None and args.group_name:
        runner.fail("--group-name requires --input-root")
    if args.input_root is None and args.mode != "htof" and len(args.runs) == 1:
        default_root = config.DATA_DIR / f"run{args.runs[0]:05d}_Hodo.root"
        root, group = hodo_group.resolve_representative_input(args.runs[0], default_root)
        if group:
            args.input_root = root
            args.group_name = group["name"]
    if args.input_root is not None:
        if args.mode == "htof" or len(args.runs) != 1 or not args.group_name:
            runner.fail("--input-root requires one representative run, --group-name, and a non-htof mode")
        if not args.input_root.is_file():
            runner.fail(f"group input ROOT not found: {args.input_root}")
        try:
            group = hodo_group.group_for_name(args.group_name)
        except (OSError, TypeError, ValueError) as error:
            runner.fail(f"invalid Hodo group {args.group_name}: {error}")
        if group is None:
            runner.fail(f"Hodo group config not found for {args.group_name}")
        if group["representative_run"] != args.runs[0]:
            runner.fail(
                f"group input requires representative run {group['representative_run']}, "
                f"got {args.runs[0]}"
            )
        args.hodo_group = group
        try:
            created_params = hodo_group.prepare_group_user_params(group)
        except (OSError, TypeError, ValueError) as error:
            runner.fail(f"Hodo group UserParam preparation failed: {error}")
        runner.info(
            f"Hodo group {group['name']}: prepared {len(created_params)} missing "
            f"run-specific UserParam file(s)"
        )
        os.environ["E72_HODO_GROUP_INPUT_ROOT"] = str(args.input_root.resolve())
        os.environ["E72_HODO_GROUP_NAME"] = str(args.group_name)


#_____________________________________________________________________________
def main():
    parser = runner.base_parser(__doc__, ["hdprm", "t0", "hdphc", "htof"])
    parser.add_argument("--ftof", action="store_true",
                        help="hdprm/hdphc: the FTOF detector set instead of the default one "
                             f"(lib/config.py HODO_DETECTORS: {config.HODO_DETECTORS}); t0 is unchanged")
    parser.add_argument("--skip-qa", action="store_true",
                        help="skip QA PDF merge/Slack (for intermediate hdphc iterations)")
    parser.add_argument("--qa-only", action="store_true",
                        help="hdphc: re-fit and merge QA without writing params "
                             "(post-adopt final QA)")
    parser.add_argument("--hdphc-round", type=int, default=None,
                        help="hdphc: current round for QA captions")
    parser.add_argument("--hdphc-rounds", type=int, default=None,
                        help="hdphc: planned round count for QA captions")
    parser.add_argument("--adopted-round", type=int, default=None,
                        help="with --qa-only: hdphc round; 0 means retain initial correction")
    parser.add_argument("--input-root", type=Path, default=None,
                        help="use a merged Hodo ROOT for a group fit (single representative run only)")
    parser.add_argument("--group-name", default=None,
                        help="HODO_GROUP name associated with --input-root")
    args = parser.parse_args()
    for name in ("hdphc_round", "hdphc_rounds"):
        value = getattr(args, name)
        if value is not None and (value < 1 or args.mode != "hdphc"):
            runner.fail(f"--{name.replace('_', '-')} requires hdphc and a positive value")
    if args.qa_only and args.mode != "hdphc":
        runner.fail("--qa-only is only for hdphc")
    if args.qa_only and args.skip_qa:
        runner.fail("--qa-only cannot be combined with --skip-qa")
    if args.adopted_round is not None and args.adopted_round < 0:
        runner.fail("--adopted-round must be >= 0")
    if args.adopted_round is not None and not args.qa_only:
        runner.fail("--adopted-round requires --qa-only")
    configure_group_input(args)
    suffix = runner.suffix_of(args)
    runner.info(f"mode {args.mode}, suffix {suffix}" + (", FTOF set" if args.ftof else "")
                + (", --debug (no param written)" if args.debug else "")
                + (", --qa-only" if args.qa_only else ""))
    codes = []
    if args.mode == "htof":
        codes.append(do_htof(args.runs, suffix, args))
    else:
        for run in args.runs:
            codes.append(PER_RUN[args.mode](run, suffix, args))
    final = runner.worst(codes) if codes else runner.EXIT_OK
    runner.info(f"done: {args.mode} for {' '.join(map(str, args.runs))} exit={final}")
    sys.exit(final)


if __name__ == "__main__":
    main()
