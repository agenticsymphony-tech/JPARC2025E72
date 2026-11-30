#!/usr/bin/env python3
"""Hodo calibration chain: create_runlist → decode → fit → recreate runlist …

Usage: iterate_hodo_chain.py <run> [--kaon] [--ftof] [--force] [--dry-run]
                             [--skip-t0] [--skip-hdphc] [--hdphc-iter N]
                             [--adopt auto|K] [--skip-hdphc-adopt] [--local]
                             [--assume-window] [--skip-window-bootstrap]
                             [--only hdprm|t0|hdphc|hdphc-adopt]
                             [--hdphc-round I]

Full order (wiki Hodoscope-Calibration / TDC-Window):
  0) if TDC window unset: create_runlist --hodo RUN 0 → decode → EXIT_CHECK
  1) create_runlist {Pi|K}_hdprm → decode → run_hodo hdprm
  2) create_runlist {Pi|K}_t0    → decode → run_hodo t0
  3) create_runlist {Pi|K}_hdphc → hdphc×N (fit→decode) → adopt → decode → qa-only

Does not run htof. Does not roll back hdprm/t0.
"""
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import (  # noqa: E402
    calib_runlist,
    config,
    decode_run,
    hodo_btof_monitor,
    hodo_group,
    hodo_hdphc_rounds,
    hodo_qa_pdf,
    runner,
)

SCRIPT_DIR = Path(__file__).resolve().parent
RUN_HODO = SCRIPT_DIR / "run_hodo.py"
MYRUN = config.ANALYZER_DIR / "runmanager" / "myrun.py"
OK_DRIVER = (runner.EXIT_OK, runner.EXIT_FAIL, runner.EXIT_NOT_CONVERGED,
             runner.EXIT_CHECK, runner.EXIT_SKIP)
ACTIVE_GROUP = None
ACTIVE_STAGE = "starting"


#_____________________________________________________________________________
def hodo_cmd(
    run, mode, kaon, ftof, force, skip_qa=False, qa_only=False, adopted_round=None,
    hdphc_round=None, hdphc_rounds=None, input_root=None, group_name=None,
):
    parts = ["python3", str(RUN_HODO), str(run), mode]
    if kaon:
        parts.append("--kaon")
    if ftof:
        parts.append("--ftof")
    if force:
        parts.append("--force")
    if input_root is not None:
        parts += ["--input-root", str(input_root), "--group-name", str(group_name)]
    if hdphc_round is not None:
        parts.append(f"--hdphc-round {int(hdphc_round)}")
    if hdphc_rounds is not None:
        parts.append(f"--hdphc-rounds {int(hdphc_rounds)}")
    if skip_qa:
        parts.append("--skip-qa")
    if qa_only:
        parts.append("--qa-only")
        if adopted_round is not None:
            parts.append(f"--adopted-round {int(adopted_round)}")
    return " ".join(parts)


#_____________________________________________________________________________
def note_hodo_substage(run, stage, *, rc=None, status="done"):
    from common.lib import calib_progress
    calib_progress.note_substage(
        run, "hodo", stage, rc=rc, status=status,
    )


#_____________________________________________________________________________
def run_hodo_ok(run, cmd, label):
    rc, _ = runner.sh(cmd, ok=OK_DRIVER)
    runner.info(f"run_hodo {label} exit={rc}")
    if rc != runner.EXIT_OK:
        note_hodo_substage(run, label, rc=rc, status="stopped")
        runner.warn(f"stopping after {label} (rc={rc})")
        sys.exit(rc)
    note_hodo_substage(run, label, rc=rc, status="done")


#_____________________________________________________________________________
def group_input_path(a):
    if getattr(a, "group", None):
        return hodo_group.input_path(a.group["name"], a.group["representative_run"])
    return hodo_btof_monitor.hodo_root(a.run)


#_____________________________________________________________________________
def stage_prepare_and_decode(run, kaon, stage, *, local, dry_run, group=None):
    """Prepare Hodo inputs and return the representative runlist."""
    suffix = calib_runlist.hodo_suffix(kaon, stage)
    runs = group["runs"] if group else [run]
    setup_order = (hodo_group.parameter_setup_order(group)
                   if group else [(run, None)])
    runlists = []
    for member_run, reference_run in setup_order:
        calib_runlist.run_create_runlist(
            "--hodo", member_run, suffix, ref=reference_run, dry_run=dry_run,
        )
        runlist = calib_runlist.hodo_runlist_path(member_run)
        runlists.append(runlist)
        if dry_run:
            decode_run.run_decode(runlist, dry_run=True, local=local)
        else:
            if not runlist.is_file():
                runner.fail(f"hodo runlist missing after create_runlist: {runlist}")
            decode_run.run_decode(runlist, local=local)
    if group:
        sources = [hodo_btof_monitor.hodo_root(member_run) for member_run in runs]
        if dry_run:
            output = hodo_group.input_path(group["name"], group["representative_run"])
            print(f"[dry-run] hadd -f {output} " + " ".join(str(path) for path in sources))
        else:
            try:
                merged = hodo_group.merge_inputs(group, sources)
            except (FileNotFoundError, RuntimeError, ValueError) as error:
                runner.fail(f"Hodo group merge failed: {error}")
            runner.info(f"Hodo group input: {merged} ({len(sources)} run(s))")
    return calib_runlist.hodo_runlist_path(run)


#_____________________________________________________________________________
def parse_args():
    p = runner.Parser(__doc__)
    p.add_argument("run", type=int)
    p.add_argument("--kaon", action="store_true", help="K param suffix")
    p.add_argument("--ftof", action="store_true",
                   help="passed to run_hodo hdprm/hdphc (FTOF detector set)")
    p.add_argument("--force", action="store_true", help="passed through to run_hodo")
    p.add_argument("--dry-run", action="store_true", help="print commands only")
    p.add_argument("--skip-t0", action="store_true", help="omit t0 stage")
    p.add_argument("--skip-hdphc", action="store_true",
                   help="omit hdphc loop and adopt")
    p.add_argument("--hdphc-iter", type=int, default=hodo_hdphc_rounds.DEFAULT_MAX_ROUNDS,
                   help="maximum hdphc→decode rounds (default 10)")
    p.add_argument("--hdphc-patience", type=int, default=hodo_hdphc_rounds.DEFAULT_PATIENCE,
                   help="stop after this many comparable rounds without material improvement (default 3)")
    p.add_argument("--allow-finished-round", action="store_true",
                   help="run one explicitly requested PHC round after the stability gate")
    p.add_argument("--adopt", default="auto",
                   help="auto (best comparable peak), 0 (initial correction), or a round index to keep")
    p.add_argument("--skip-hdphc-adopt", action="store_true",
                   help="leave the last hdphc write as-is (no restore/final decode)")
    p.add_argument("--local", action="store_true",
                   help="myrun --local (default: bsub)")
    p.add_argument("--assume-window", action="store_true",
                   help="skip TDC window gate (windows already set)")
    p.add_argument("--skip-window-bootstrap", action="store_true",
                   help="do not run create_runlist 0 / decode for window setup")
    p.add_argument(
        "--only", default=None,
        choices=("hdprm", "t0", "hdphc", "hdphc-adopt"),
        help="run a single stage (for fine-grained dispatch step_gate)",
    )
    p.add_argument("--group-config", type=Path, default=None,
                   help="caliblist YAML with HODO_GROUP; run must be its representative")
    p.add_argument(
        "--hdphc-round", type=int, default=None,
        help="with --only hdphc: 1-based round index (required)",
    )
    return p.parse_args()


#_____________________________________________________________________________
def ensure_window_or_exit(a):
    ready, upath, detail = calib_runlist.tdc_windows_ready(a.run)
    if a.assume_window:
        ready = True
        detail = "assumed via --assume-window"
    runner.info(f"TDC window: ready={ready} ({detail}); UserParam={upath}")
    if ready:
        return
    if a.dry_run:
        runner.step("iterate_hodo_chain dry-run (window unset)")
        if not a.skip_window_bootstrap:
            stage_prepare_and_decode(
                a.run, a.kaon, "0", local=a.local, dry_run=True, group=a.group,
            )
        calib_runlist.announce_tdc_window(a.run)
        print("[dry-run] would stop with EXIT_CHECK until windows are set")
        sys.exit(runner.EXIT_OK)
    if not a.skip_window_bootstrap:
        stage_prepare_and_decode(
            a.run, a.kaon, "0", local=a.local, dry_run=False, group=a.group,
        )
    calib_runlist.announce_tdc_window(a.run)
    sys.exit(runner.EXIT_CHECK)


#_____________________________________________________________________________
def run_hdprm_stage(a):
    global ACTIVE_STAGE
    ACTIVE_STAGE = "hdprm"
    stage_prepare_and_decode(a.run, a.kaon, "hdprm", local=a.local, dry_run=False, group=a.group)
    run_hodo_ok(
        a.run, hodo_cmd(a.run, "hdprm", a.kaon, a.ftof, a.force,
                 input_root=group_input_path(a) if a.group else None,
                 group_name=a.group["name"] if a.group else None), "hdprm",
    )


#_____________________________________________________________________________
def run_t0_stage(a):
    global ACTIVE_STAGE
    ACTIVE_STAGE = "t0"
    stage_prepare_and_decode(a.run, a.kaon, "t0", local=a.local, dry_run=False, group=a.group)
    run_hodo_ok(
        a.run, hodo_cmd(a.run, "t0", a.kaon, a.ftof, a.force,
                 input_root=group_input_path(a) if a.group else None,
                 group_name=a.group["name"] if a.group else None), "t0",
    )


#_____________________________________________________________________________
def run_hdphc_one_round(a, round_i, *, clear_journal):
    global ACTIVE_STAGE
    ACTIVE_STAGE = f"hdphc_round_{round_i}"
    suffix = "K" if a.kaon else "Pi"
    if clear_journal:
        import os
        saved = hodo_hdphc_rounds.load_journal(a.run)
        retry_initial = (os.environ.get("E72_CALIB_STEP_RETRY") == "1"
                         and getattr(a, "only", None) == "hdphc" and saved
                         and saved[0]["round"] == 0
                         and (saved[0].get("scoring_context") or {}).get("version") == 3)
        if retry_initial:
            hodo_hdphc_rounds.restore_round(a.run, 0, suffix)
            runner.info("PHC first-round retry: restored the original initial correction")
        else:
            hodo_hdphc_rounds.clear_rounds(a.run)
    journal = hodo_hdphc_rounds.load_journal(a.run)
    prior = [entry for entry in journal if int(entry["round"]) < round_i]
    if hodo_hdphc_rounds.finish_requested(a.run, prior):
        runner.info(f"PHC iterations finished by user; round {round_i} skipped before best-round adoption")
        return runner.EXIT_SKIP
    progress = hodo_hdphc_rounds.adaptive_progress(
        prior, patience=getattr(a, "hdphc_patience", 3),
        max_rounds=getattr(a, "hdphc_iter", 10),
    )
    valid = {int(entry["round"]) for entry in prior
             if entry.get("ok") and hodo_hdphc_rounds.width_ok(entry.get("width"))}
    missing = sorted(set(range(1, round_i)) - valid)
    if missing and not progress["finished"]:
        from common.lib import calib_anomaly
        calib_anomaly.remember_check_reason(
            a.run, f"phc_round_missing: round {missing[0]} has no completed update/score",
        )
        runner.warn(f"PHC round {missing[0]} must finish before round {round_i}")
        sys.exit(runner.EXIT_CHECK)
    if progress["finished"] and not getattr(a, "allow_finished_round", False):
        runner.info(f"PHC series complete ({progress['reason']}); round {round_i} not run")
        return runner.EXIT_SKIP
    if getattr(a, "allow_finished_round", False):
        runner.info(f"PHC one-more-round request accepted; running round {round_i}")
    started = time.monotonic()
    runlist = stage_prepare_and_decode(
        a.run, a.kaon, "hdphc", local=a.local, dry_run=False, group=a.group,
    )
    prepared = time.monotonic()
    hodo_path = group_input_path(a)
    input_integrity = None
    scoring_options = {}
    if prior:
        context = prior[0].get("scoring_context") or {}
        version = context.get("version", 1)
        scoring_options["scoring_version"] = version
        if version in (2, 3) and context.get("quality_policy") is not None:
            scoring_options["quality_policy"] = context["quality_policy"]
    else:
        initial = hodo_btof_monitor.initial_candidate(
            a.run, particle_suffix=suffix, ftof=a.ftof, root_path=hodo_path,
            parameter_files=hodo_btof_monitor.parameters_from_runlist(runlist))
        input_integrity = initial.get("input_integrity")
        initial_context = initial.get("scoring_context") or {}
        if (initial_context.get("beam_selection") or {}).get("ok") is False:
            from common.lib import beam_selection
            beam_selection.require(a.run, suffix, hodo_path,
                                   parameter_files=hodo_btof_monitor.parameters_from_runlist(runlist))
        if initial_context.get("version") == 3 and (
                not all((initial_context.get("fixed_parameters") or {}).get(name) for name in ("HDPRM", "USER"))
                or any(not value.get("time_validity") for value in initial.get("per_det", {}).values())):
            from common.lib import calib_anomaly
            reason = "phc_input_integrity_unavailable: cannot verify decoded times/ADC/USER before updating"
            calib_anomaly.remember_check_reason(a.run, reason)
            runner.warn(reason)
            sys.exit(runner.EXIT_CHECK)
        scoring_options["scoring_version"] = 3
        if initial.get("ok") and initial.get("scoring_context", {}).get("version") == 3:
            hodo_hdphc_rounds.snapshot_round(a.run, 0, suffix, initial, input_path=hodo_path)
            runner.info("PHC: saved initial correction for best-candidate comparison")
    if scoring_options.get("scoring_version") == 3:
        scoring_options["parameter_files"] = hodo_btof_monitor.parameters_from_runlist(runlist)
        if prior:
            from common.lib import phc_quality, calib_anomaly
            current_input = hodo_btof_monitor.initial_candidate(
                a.run, particle_suffix=suffix, ftof=a.ftof, root_path=hodo_path,
                parameter_files=scoring_options["parameter_files"])
            initial_input = phc_quality.stable_input(prior[0])
            prepared_input = phc_quality.stable_input(current_input)
            if prepared_input != initial_input:
                original_parameters = initial_input.get("scoring_context", {}).get("fixed_parameters", {})
                current_parameters = prepared_input.get("scoring_context", {}).get("fixed_parameters", {})
                changed_parameters = sorted(name for name in original_parameters.keys() | current_parameters.keys()
                                            if original_parameters.get(name) != current_parameters.get(name))
                changed_detectors = sorted(name for name in initial_input["per_det"].keys() | prepared_input["per_det"].keys()
                                           if initial_input["per_det"].get(name) != prepared_input["per_det"].get(name))
                reason = ("phc_input_changed: ADC/TDC/USER or raw hit population changed; "
                          f"parameters={','.join(changed_parameters) or 'unchanged'}, "
                          f"detectors={','.join(changed_detectors) or 'unchanged'}; restart the PHC series")
                calib_anomaly.remember_check_reason(a.run, reason)
                runner.warn(reason)
                sys.exit(runner.EXIT_CHECK)
    runner.step(f"iterate_hodo_chain hdphc {round_i}")
    run_hodo_ok(
        a.run,
        hodo_cmd(
            a.run, "hdphc", a.kaon, a.ftof, a.force, skip_qa=True,
            hdphc_round=round_i, hdphc_rounds=getattr(a, "hdphc_iter", 10),
            input_root=hodo_path if a.group else None,
            group_name=a.group["name"] if a.group else None,
        ),
        f"hdphc[{round_i}]",
    )
    fitted = time.monotonic()
    if a.group:
        stage_prepare_and_decode(a.run, a.kaon, "hdphc", local=a.local, dry_run=False, group=a.group)
    else:
        decode_run.run_decode(runlist, local=a.local)
    decoded = time.monotonic()
    score = hodo_btof_monitor.score_btof(
        a.run, particle_suffix=suffix, ftof=a.ftof, root_path=hodo_path, **scoring_options,
    )
    if input_integrity is not None and score.get("scoring_context", {}).get("version") in (2, 3):
        score["input_integrity"] = input_integrity
    score["timings"] = {"prepare_decode_seconds": prepared-started, "fit_update_seconds": fitted-prepared,
                        "evaluation_decode_seconds": decoded-fitted, "score_seconds": time.monotonic()-decoded}
    entry = hodo_hdphc_rounds.snapshot_round(
        a.run, round_i, suffix, score, input_path=hodo_path,
        qa_paths=hodo_qa_pdf.source_paths(a.run, "hdphc", a.kaon, a.ftof),
    )
    wtxt = (
        f"{float(entry['width']):.4f}"
        if hodo_hdphc_rounds.width_ok(entry.get("width"))
        else "nan"
    )
    runner.info(
        f"hdphc round {round_i}: width={wtxt} n_entries={entry.get('n_entries')} "
        f"ok={entry.get('ok')}"
    )
    if not entry.get("ok") or not hodo_hdphc_rounds.width_ok(entry.get("width")):
        from common.lib import calib_anomaly
        calib_anomaly.remember_check_reason(a.run, "phc_score_invalid: no finite TOF width after update")
        sys.exit(runner.EXIT_CHECK)
    progress = hodo_hdphc_rounds.adaptive_progress(
        hodo_hdphc_rounds.load_journal(a.run),
        patience=getattr(a, "hdphc_patience", 3), max_rounds=getattr(a, "hdphc_iter", 10),
    )
    hodo_hdphc_rounds.write_summary(a.run)
    latest = progress["comparisons"][-1]
    if not latest["comparable"]:
        runner.warn(f"PHC round {round_i}: REVIEW; excluded from auto adoption; "
                    + "; ".join(latest["reasons"][:3]))
    best_text = f"{progress['best_width']:.4f}" if progress["best_width"] is not None else "unavailable"
    runner.info(
        f"PHC best=round {progress['best_round']} width={best_text}; "
        f"rounds without improvement={progress['without_improvement']}/"
        f"{getattr(a, 'hdphc_patience', 3)}"
    )
    return runner.EXIT_OK


#_____________________________________________________________________________
def run_hdphc_independent_adopt_stage(a, journal):
    """Hold the BTOF choice fixed while testing other blocks with its BH2 clock."""
    import copy
    from common.lib import phc_independent, qa_session
    from common.lib.calib_state_io import write_json
    suffix = "K" if a.kaon else "Pi"
    target = phc_independent.selection_plan(journal)
    primary = target["primary_group"]
    plan = copy.deepcopy(target)
    for name, group in plan["groups"].items():
        if name != primary and group["round"] != 0:
            group.update(round=0, status="retained_initial_reference")
    context = journal[0]["scoring_context"]
    hodo_path = group_input_path(a)
    runlist = None

    def decode(selected):
        nonlocal runlist
        phc_independent.restore(a.run, suffix, journal, selected)
        runlist = stage_prepare_and_decode(
            a.run, a.kaon, "hdphc", local=a.local, dry_run=False,
            group=getattr(a, "group", None),
        )
        return hodo_btof_monitor.score_btof(
            a.run, particle_suffix=suffix, ftof=a.ftof, root_path=hodo_path,
            scoring_version=3, quality_policy=context["quality_policy"],
            parameter_files=hodo_btof_monitor.parameters_from_runlist(runlist),
        )

    baseline = decode(plan)
    actual = baseline
    differences = phc_independent.validate_primary(journal, plan, actual)
    secondary = {}
    requested = [name for name, group in target["groups"].items()
                 if name != primary and group["round"] != 0]
    if requested and not differences:
        plan = copy.deepcopy(target)
        actual = decode(plan)
        differences = phc_independent.validate_primary(journal, plan, actual)
        if not differences:
            rejected = []
            for name in requested:
                check = phc_independent.secondary_quality(
                    baseline, actual, plan["groups"][name]["detectors"])
                secondary[name] = check
                if not check["accepted"]:
                    rejected.append(name)
                    plan["groups"][name].update(
                        round=0, status="retained_initial_after_reference_check",
                        reasons=check["comparison"]["reasons"] or [check["reason"]],
                    )
            if rejected:
                # One bounded fallback. Never change/reject the primary because
                # a secondary correction fails with the adopted BH2 clock.
                actual = decode(plan)
                differences = phc_independent.validate_primary(journal, plan, actual)
                for name in requested:
                    if name not in rejected:
                        check = phc_independent.secondary_quality(
                            baseline, actual, plan["groups"][name]["detectors"])
                        secondary[name] = check
                        if not check["accepted"]:
                            differences.append(f"{name}: accepted secondary changed during fallback decode")
    chosen = plan["groups"][primary]["round"]
    final_score = dict(actual, round=chosen)
    final_comparison = phc_independent.compare([journal[0], final_score])[-1]
    record = {
        "round": chosen, "groups": plan, "matches": not differences,
        "differences": differences, "decision": "independent",
        "param_sha": qa_session.file_sha256(hodo_hdphc_rounds.hdphc_param_path(a.run, suffix)),
        "secondary_reference_checks": secondary, "final_comparison": final_comparison,
        "runlist": str(runlist),
        "decoded_input_token": qa_session.input_token(hodo_path) if hodo_path.is_file() else None,
        "decoded": actual,
    }
    write_json(hodo_hdphc_rounds.rounds_dir(a.run) / "adoption_validation.json", record)
    hodo_hdphc_rounds.write_summary(a.run, adopted_groups=plan)
    for line in phc_independent.selection_lines(plan):
        runner.info("PHC " + line)
    run_hodo_ok(
        a.run,
        hodo_cmd(a.run, "hdphc", a.kaon, a.ftof, a.force, qa_only=True,
                 adopted_round=chosen,
                 hdphc_rounds=max(int(entry["round"]) for entry in journal) or None,
                 input_root=hodo_path if getattr(a, "group", None) else None,
                 group_name=a.group["name"] if getattr(a, "group", None) else None),
        "hdphc[qa-only independent adoption]",
    )
    if differences:
        from common.lib import calib_anomaly
        reason = "phc_adoption_score_mismatch: " + "; ".join(differences)
        calib_anomaly.remember_check_reason(a.run, reason)
        runner.warn(reason)
        sys.exit(runner.EXIT_CHECK)
    runner.info("done: independent PHC adoption; BTOF replay and fixed raw inputs verified")


#_____________________________________________________________________________
def run_hdphc_adopt_stage(a):
    global ACTIVE_STAGE
    ACTIVE_STAGE = "hdphc_adopt"
    suffix = "K" if a.kaon else "Pi"
    journal = hodo_hdphc_rounds.load_journal(a.run)
    if journal:
        hodo_hdphc_rounds.write_summary(a.run)
    try:
        adopt = "auto" if hodo_hdphc_rounds.finish_requested(a.run, journal) else a.adopt
        chosen = hodo_hdphc_rounds.pick_round(journal, adopt)
        if adopt == "auto" and (journal[0].get("scoring_context") or {}).get("version") == 3:
            from common.lib import phc_independent
            if (not journal[0]["scoring_context"].get("ftof")
                    and len(phc_independent.group_definitions(journal[0]["scoring_context"])) > 1):
                return run_hdphc_independent_adopt_stage(a, journal)
    except ValueError as exc:
        if journal and adopt == "auto" and not any(
                row["comparable"] for row in hodo_hdphc_rounds.compare_candidates(journal)):
            from common.lib import calib_anomaly
            reason = "phc_no_comparable_candidate: " + str(exc)
            calib_anomaly.remember_check_reason(a.run, reason)
            runner.warn(reason)
            run_hodo_ok(
                a.run, hodo_cmd(a.run, "hdphc", a.kaon, a.ftof, a.force, qa_only=True,
                               hdphc_round=max(int(entry["round"]) for entry in journal),
                               hdphc_rounds=max(int(entry["round"]) for entry in journal),
                               input_root=group_input_path(a) if a.group else None,
                               group_name=a.group["name"] if a.group else None),
                "hdphc[qa-only no comparable candidate]",
            )
            sys.exit(runner.EXIT_CHECK)
        runner.fail(str(exc))
    comparison = next(row for row in hodo_hdphc_rounds.compare_candidates(journal) if row["round"] == chosen)
    if not comparison["comparable"]:
        runner.warn("Explicit manual PHC adoption requires review: " + "; ".join(comparison["reasons"][:3]))
    runner.info("PHC: retaining initial correction (no material peak improvement)" if chosen == 0
                else f"adopting hdphc round {chosen}")
    hodo_hdphc_rounds.restore_round(a.run, chosen, suffix)
    runlist = stage_prepare_and_decode(
        a.run, a.kaon, "hdphc", local=a.local, dry_run=False, group=a.group,
    )
    hodo_path = group_input_path(a)
    expected = next(entry for entry in journal if int(entry["round"]) == chosen)
    context = expected.get("scoring_context") or {}
    scoring_options = {"scoring_version": context.get("version", 1)}
    if context.get("version") in (2, 3):
        scoring_options["quality_policy"] = context.get("quality_policy")
    if context.get("version") == 3:
        scoring_options["parameter_files"] = hodo_btof_monitor.parameters_from_runlist(runlist)
    actual = hodo_btof_monitor.score_btof(a.run, particle_suffix=suffix, ftof=a.ftof,
                                        root_path=hodo_path, **scoring_options)
    differences = hodo_hdphc_rounds.score_differences(expected, actual)
    from common.lib.calib_state_io import write_json
    write_json(hodo_hdphc_rounds.rounds_dir(a.run) / "adoption_validation.json",
               {"round": chosen, "matches": not differences, "differences": differences,
                "decision": "retained_initial" if chosen == 0 else "updated",
                "warnings": comparison.get("warnings", []),
                "runlist": str(runlist),
                "decoded_input_token": hodo_hdphc_rounds.qa_session.input_token(hodo_path) if hodo_path.is_file() else None,
                "recorded": expected, "decoded": actual})
    hodo_hdphc_rounds.write_summary(a.run, adopted=chosen)
    run_hodo_ok(
        a.run,
        hodo_cmd(
            a.run, "hdphc", a.kaon, a.ftof, a.force,
            qa_only=True, adopted_round=chosen,
            hdphc_rounds=max(int(entry["round"]) for entry in journal) or None,
            input_root=hodo_path if a.group else None,
            group_name=a.group["name"] if a.group else None,
        ),
        f"hdphc[qa-only adopt={chosen}]",
    )
    if differences:
        from common.lib import calib_anomaly
        reason = "phc_adoption_score_mismatch: " + "; ".join(differences)
        calib_anomaly.remember_check_reason(a.run, reason)
        runner.warn(reason)
        sys.exit(runner.EXIT_CHECK)
    runner.info(f"done: hdphc {hodo_hdphc_rounds.round_label(chosen)}; fresh decode score verified")


#_____________________________________________________________________________
def main():
    global ACTIVE_GROUP, ACTIVE_STAGE
    a = parse_args()
    a.group = None
    if a.group_config is not None:
        try:
            a.group = hodo_group.load_group(a.group_config)
        except (OSError, ValueError, TypeError) as error:
            runner.fail(f"invalid HODO_GROUP: {error}")
        if a.group is None:
            runner.fail(f"no HODO_GROUP in {a.group_config}")
        if a.run != a.group["representative_run"]:
            runner.fail("group mode requires the HODO_GROUP representative run")
        a.kaon = a.group["calib_particle"] == "kaon"
        a.hdphc_iter = a.group["hdphc_iter"]
        import os
        os.environ["E72_HODO_GROUP_NAME"] = a.group["name"]
        if not a.dry_run:
            try:
                created_params = hodo_group.prepare_group_user_params(a.group)
            except (OSError, TypeError, ValueError) as error:
                runner.fail(f"Hodo group UserParam preparation failed: {error}")
            runner.info(
                f"Hodo group {a.group['name']}: prepared {len(created_params)} missing "
                f"run-specific UserParam file(s)"
            )
            ACTIVE_GROUP = a.group
            ACTIVE_STAGE = "starting"
            hodo_group.save_status(a.group["name"], {
                "name": a.group["name"], "runs": a.group["runs"],
                "representative_run": a.group["representative_run"],
                "calib_particle": a.group["calib_particle"], "status": "running",
                "stage": ACTIVE_STAGE, "config_path": a.group["config_path"],
            })
    if a.hdphc_patience < 1:
        runner.fail("--hdphc-patience must be >= 1")
    if a.hdphc_iter < 1 and not a.skip_hdphc and a.only is None:
        runner.fail("--hdphc-iter must be >= 1")
    if a.adopt != "auto":
        try:
            k = int(a.adopt)
        except ValueError:
            runner.fail("--adopt must be 'auto' or a nonnegative integer")
        if k < 0:
            runner.fail("--adopt round must be >= 0")
    if a.only == "hdphc":
        if a.hdphc_round is None or a.hdphc_round < 1:
            runner.fail("--only hdphc requires --hdphc-round >= 1")

    if not MYRUN.is_file() and not a.dry_run:
        runner.fail(f"myrun not found: {MYRUN}")
    if not RUN_HODO.is_file():
        runner.fail(f"run_hodo not found: {RUN_HODO}")

    suffix = "K" if a.kaon else "Pi"
    n_hdphc = 0 if a.skip_hdphc else a.hdphc_iter
    only_s = f" only={a.only}" if a.only else ""
    runner.info(
        f"iterate_hodo_chain run={a.run:05d} hdphc_iter={n_hdphc} adopt={a.adopt}"
        + only_s
        + (" --kaon" if a.kaon else "")
        + (" --ftof" if a.ftof else "")
        + (" --skip-t0" if a.skip_t0 else "")
        + (" --skip-hdphc" if a.skip_hdphc else "")
        + (" --local" if a.local else "")
        + (" --assume-window" if a.assume_window else "")
        + (" dry-run" if a.dry_run else "")
    )
    runner.info(
        "chain includes create_runlist per stage "
        "(UserParam / conf / runlist → decode → fit)"
    )

    ensure_window_or_exit(a)

    if a.only is not None:
        if a.dry_run:
            runner.info(f"[dry-run] --only {a.only}")
            sys.exit(runner.EXIT_OK)
        if a.only == "hdprm":
            run_hdprm_stage(a)
        elif a.only == "t0":
            run_t0_stage(a)
        elif a.only == "hdphc":
            rc = run_hdphc_one_round(
                a, int(a.hdphc_round),
                clear_journal=(int(a.hdphc_round) == 1),
            )
            sys.exit(rc)
        elif a.only == "hdphc-adopt":
            run_hdphc_adopt_stage(a)
        sys.exit(runner.EXIT_OK)

    if a.dry_run:
        runner.step("iterate_hodo_chain dry-run")
        stage_prepare_and_decode(a.run, a.kaon, "hdprm", local=a.local, dry_run=True, group=a.group)
        print(f"[dry-run] {hodo_cmd(a.run, 'hdprm', a.kaon, a.ftof, a.force, input_root=group_input_path(a) if a.group else None, group_name=a.group['name'] if a.group else None)}")
        if not a.skip_t0:
            stage_prepare_and_decode(a.run, a.kaon, "t0", local=a.local, dry_run=True, group=a.group)
            print(f"[dry-run] {hodo_cmd(a.run, 't0', a.kaon, a.ftof, a.force, input_root=group_input_path(a) if a.group else None, group_name=a.group['name'] if a.group else None)}")
        if n_hdphc:
            stage_prepare_and_decode(
                a.run, a.kaon, "hdphc", local=a.local, dry_run=True, group=a.group,
            )
            for i in range(1, n_hdphc + 1):
                print(
                    f"[dry-run] ({i}/{n_hdphc}) "
                    f"{hodo_cmd(a.run, 'hdphc', a.kaon, a.ftof, a.force, skip_qa=True, input_root=group_input_path(a) if a.group else None, group_name=a.group['name'] if a.group else None)}"
                )
                if a.group:
                    print("[dry-run] decode all HODO_GROUP runs with shared params, hadd, score merged ROOT, snapshot")
                else:
                    print("[dry-run] myrun decode + score_btof + snapshot")
            if not a.skip_hdphc_adopt:
                print(
                    f"[dry-run] adopt {a.adopt} → restore HDPHC + decode + "
                    f"run_hodo hdphc --qa-only"
                )
        sys.exit(runner.EXIT_OK)

    run_hdprm_stage(a)
    if not a.skip_t0:
        run_t0_stage(a)
    if a.skip_hdphc:
        runner.info("done: skipped hdphc")
        sys.exit(runner.EXIT_OK)

    for i in range(1, n_hdphc + 1):
        if run_hdphc_one_round(a, i, clear_journal=(i == 1)) == runner.EXIT_SKIP:
            break

    if a.skip_hdphc_adopt:
        hodo_hdphc_rounds.write_summary(a.run)
        runner.info("done: hdphc rounds recorded; adopt skipped")
        sys.exit(runner.EXIT_OK)

    run_hdphc_adopt_stage(a)
    sys.exit(runner.EXIT_OK)


def finalize_group_status(exit_code, error=None):
    if not ACTIVE_GROUP:
        return
    if error is not None:
        status = "failed"
    elif exit_code == runner.EXIT_CHECK:
        status = "held"
    elif exit_code in (runner.EXIT_OK, runner.EXIT_SKIP):
        status = "running" if ACTIVE_STAGE != "hdphc_adopt" and ACTIVE_STAGE != "starting" else "done"
    else:
        status = "failed"
    payload = {"status": status, "stage": ACTIVE_STAGE, "exit_code": int(exit_code)}
    if error is not None:
        payload["error"] = str(error)
    hodo_group.save_status(ACTIVE_GROUP["name"], payload)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else runner.EXIT_FAIL
        finalize_group_status(code)
        raise
    except Exception as exc:
        finalize_group_status(runner.EXIT_FAIL, error=exc)
        raise
