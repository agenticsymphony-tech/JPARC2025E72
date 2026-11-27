#!/usr/bin/env python3
"""Write the fit results of run_hodo.py / run_dcprm.py into the per-run param files.

Usage: update_param.py <run> {K,Pi} <ptype> [--bcin|--bcout|--all] [--separate] [--ftof]
  hdprm, t0, hdphc   hodoscopes (detector set of lib/config.py HODO_DETECTORS; --ftof the FTOF set)
  htofprm, htofphc   HTOF_Calib -> HDPRM / HDPHC
  dctdc              BLC_TDC -> DCTDC
  residual           BLC_residual -> DCGEO Ofs (the correction is added to the current Ofs)
  resolution         BLC_pull -> DCGEO Res: Res_new = p * mean(Res in group) for every layer of the group
                     (default one group per chamber, --separate a and b, --all BLC1+BLC2 with p averaged)
Chamber: --bcout (default) or --bcin.
Fit outputs: OUTPUT_DIR/root/runXXXXX/runXXXXX_<det>[_<kind>]_<S>.root. A fit output older than its decode
stops everything (exit 1). A missing hodo output is skipped (its rows keep their values); a missing DC
output stops (exit 1).
residual and resolution judge each group (calib_convergence.py) and write only the groups still moving;
exit codes (lib/runner.py): 0 calib OK (converged or non-iterative write), 1 fail, 2 written (iterate),
3 settled / check, 4 skip (no results).
"""
import math
import os
import re
import sys
from pathlib import Path

import numpy as np
from termcolor import colored

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import calib_anomaly, calib_auto, config, runner  # noqa: E402
from common.lib.param import ParamFile, exclusive_param_lock  # noqa: E402
import calib_convergence as conv  # noqa: E402
import phc_conf  # noqa: E402
import update_dctdc  # noqa: E402
import update_hdprm  # noqa: E402
import update_phc  # noqa: E402
import update_residual  # noqa: E402

CATEGORIES = {
    "hdprm":      {"dir": "HDPRM", "tpl": "HodoParam_e72_example",    "prefix": "HodoParam",    "key_len": 5, "start_col": 5},
    "htofprm":    {"dir": "HDPRM", "tpl": "HodoParam_e72_example",    "prefix": "HodoParam",    "key_len": 5, "start_col": 5},
    "t0":         {"dir": "HDPRM", "tpl": "HodoParam_e72_example",    "prefix": "HodoParam",    "key_len": 5, "start_col": 5},
    "hdphc":      {"dir": "HDPHC", "tpl": "HodoPHCParam_e72_example", "prefix": "HodoPHCParam", "key_len": 4, "start_col": 4},
    "htofphc":    {"dir": "HDPHC", "tpl": "HodoPHCParam_e72_example", "prefix": "HodoPHCParam", "key_len": 4, "start_col": 4},
    "dctdc":      {"dir": "DCTDC", "tpl": "DCTdcParam_e72_example",   "prefix": "DCTdcParam",   "key_len": 3, "start_col": 3},
    # DCGEO columns (0-based): Id Name X Y Z TA RA1 RA2 L Res(9) ... Ofs(12)
    "residual":   {"dir": "DCGEO", "tpl": "DCGeomParam_e72_example",  "prefix": "DCGeomParam",  "key_len": 1, "start_col": 12},
    "resolution": {"dir": "DCGEO", "tpl": "DCGeomParam_e72_example",  "prefix": "DCGeomParam",  "key_len": 1, "start_col": 9},
}

RESI_IMPROVE = 0.8     # a residual pass improves when the largest correction shrinks below this fraction
RES_CONV = 0.05        # resolution converged when |p - 1| is below this
RES_STABLE_DP = 0.01   # a resolution pass does not change p when |dp| is below this

RES_GROUPS = {  # DCGEO Ids of each Res group
    "BLC1": range(1, 17), "BLC1a": range(1, 9), "BLC1b": range(9, 17),
    "BLC2": range(1001, 1017), "BLC2a": range(1001, 1009), "BLC2b": range(1009, 1017),
    "ALL": [*range(1, 17), *range(1001, 1017)],
}


def parse_args():
    p = runner.Parser(__doc__)
    p.add_argument("run", type=int)
    p.add_argument("suffix", help="K or Pi")
    p.add_argument("ptype", choices=list(CATEGORIES))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--bcout", action="store_true", help="BcOut (default)")
    g.add_argument("--bcin", action="store_true", help="BcIn")
    g.add_argument("--all", action="store_true", help="resolution only: one Res for BLC1+BLC2")
    p.add_argument("--separate", action="store_true", help="resolution only: one Res each for a and b")
    p.add_argument("--ftof", action="store_true", help="hdprm/hdphc: the FTOF detector set")
    a = p.parse_args()
    if a.suffix not in ("K", "Pi"):
        runner.fail(f"suffix should be K or Pi, not {a.suffix}")
    if a.ftof and a.ptype not in ("hdprm", "hdphc", "t0"):
        runner.fail("--ftof is for hdprm/hdphc only")
    if (a.all or a.separate) and a.ptype != "resolution":
        runner.fail("--all and --separate are for resolution only")
    a.chamber = "BcIn" if a.bcin else "BcOut"
    a.blc = "BLC1" if a.bcin else "BLC2"
    return a


# -- fit outputs -----------------------------------------------------------------
def fit_output(run, det, kind, suffix):
    name = "_".join(x for x in (f"run{run:05d}", det, kind, suffix) if x) + ".root"
    return config.OUTPUT_DIR / "root" / f"run{run:05d}" / name


def decode(run, tag):
    group_input = os.environ.get("E72_HODO_GROUP_INPUT_ROOT") if tag == "Hodo" else None
    return Path(group_input) if group_input else config.DATA_DIR / f"run{run:05d}_{tag}.root"


def fresh_outputs(run, items, inputs, required=False):
    """{label: path} of items = [(label, det, kind, suffix)]. Stops if one is older than the newest input
    decode, or missing when required; a missing optional one is skipped with a warning."""
    t_input = max((p.resolve().stat().st_mtime for p in inputs if p.exists()), default=0.0)
    found, problems = {}, []
    for label, det, kind, suffix in items:
        path = fit_output(run, det, kind, suffix)
        if not path.exists():
            if required:
                problems.append(f"{label}: no fit output {path.name}")
            else:
                runner.warn(f"{label}: no fit output ({path.name}); its rows keep their current values")
        elif path.stat().st_mtime < t_input:
            problems.append(f"{label}: {path.name} is older than the decode (fit again)")
        else:
            if kind in ("HDPRM", "PHC") or det == "T0_Offset":
                from common.lib import hodo_selection
                try:
                    hodo_selection.require_fit(path, run, suffix)
                except ValueError as error:
                    problems.append(str(error))
                    continue
            found[label] = path
    if problems:
        runner.fail("nothing written:\n  " + "\n  ".join(problems))
    return found


def ok(label, n, note=""):
    print(f"  - {label}: [{colored('OK', 'green', attrs=['bold'])}] {n} entries found{note}")


# -- hodoscopes --------------------------------------------------------------------
def _hdprm_channels_cleared_by_user(run, det, labels):
    """True only when every anomalous channel has an explicit human clear record."""
    from common.lib import channel_flags

    if not labels:
        return False
    latest = channel_flags.latest_by_channel(run)
    return all(
        (row := latest.get(("hdprm", det, str(label)))) is not None
        and row.get("family") == "hodo"
        and row.get("source") == "human"
        and row.get("status") == "cleared"
        and row.get("resolution") != "refit"
        for label in labels
    )


def _hdprm_skip_anomaly(a, det, path):
    """Refuse write when BAC/KVC skip ratio is high; return reason or None."""
    import uproot
    tree = uproot.open(str(path))["tree"].arrays(library="np")
    if det == "BAC":
        bad, total, labels = calib_anomaly.bac_skip_counts(tree)
        family = "hdprm/BAC"
    elif det == "KVC":
        bad, total, labels = calib_anomaly.kvc_skip_counts(tree)
        family = "hdprm/KVC"
    else:
        return None
    # Explicitly retained rows are outside this stage's fit-quality population.
    from common.lib import hodo_tuning, fit_overrides
    locks = fit_overrides.calib_lock_keys(a.run, det)
    if locks:
        eligible = ([f"BAC:seg{int(ch)}:adc" for ch in tree["ch"]] if det == "BAC" and "adc_ok" in tree else [])
        if "tdc_ok" in tree:
            eligible += (["BAC:tdc_sum"] if det == "BAC" else [f"KVC:seg{int(ch)}:tdc" for ch in tree["ch"]])
        retained = {label for label in eligible
                    if hodo_tuning.parameter_key(hodo_tuning.review_flag_key(dict(family="hodo", mode="hdprm", source="auto", det=det, channel=label))) in locks}
        labels = [label for label in labels if label not in retained]
        bad, total = len(labels), total-len(retained)
    reason = calib_anomaly.decide_ratio(
        family, bad, total, calib_anomaly.HDPRM_SKIP_RATIO, labels,
    )
    if reason and calib_auto.enabled():
        calib_auto.note(a.run, "hdprm_skipped_channels", det=det, bad=bad, total=total, labels=labels)
        runner.warn(f"auto {reason}; valid fits only, skipped channels retain existing parameters")
        return None
    if reason and _hdprm_channels_cleared_by_user(a.run, det, labels):
        runner.warn(
            f"user-cleared {reason}; valid fits only, skipped channels retain existing parameters"
        )
        return None
    if reason:
        calib_anomaly.remember_check_reason(a.run, reason)
        calib_anomaly.dump_candidates(
            a.run,
            calib_anomaly.candidates_payload("hodo", "hdprm", det, labels, reason),
        )
    return reason


def collect_hdprm(a, pf):
    dets = config.hodo_detectors("hdprm", a.ftof)
    found = fresh_outputs(a.run, [(d, d, "HDPRM", a.suffix) for d in dets], [decode(a.run, "Hodo")])
    data = {}
    for det, path in found.items():
        from common.lib import hodo_tuning
        import uproot
        with uproot.open(path) as output:
            failed = hodo_tuning.manual_fit_failures(
                a.run, det, a.suffix, output["tree"].arrays(library="np"),
            )
        if failed:
            reason = "write_blocked: manual HDPRM fit not adopted: "+", ".join(failed)
            calib_anomaly.remember_check_reason(a.run, reason)
            calib_anomaly.dump_candidates(
                a.run, calib_anomaly.candidates_payload("hodo", "hdprm", det, failed, reason),
            )
            return {}, [conv.SETTLED]
        if _hdprm_skip_anomaly(a, det, path):
            return {}, [conv.SETTLED]
        d = update_hdprm.make_dictdata(str(path), det, run=a.run)
        missing = hodo_tuning.missing_manual_updates(a.run, det, a.suffix, d)
        if missing:
            reason = "write_blocked: manual HDPRM row omitted by fit quality or calibration lock: "+", ".join(missing)
            calib_anomaly.remember_check_reason(a.run, reason)
            calib_anomaly.dump_candidates(
                a.run, calib_anomaly.candidates_payload("hodo", "hdprm", det, missing, reason),
            )
            return {}, [conv.SETTLED]
        data.update(d)
        ok(f"{det:<6}", len(d))
    return data, []


def collect_t0(a, pf):
    found = fresh_outputs(a.run, [("T0_Offset", "T0_Offset", "", a.suffix)], [decode(a.run, "Hodo")])
    if "T0_Offset" not in found:
        return {}, []
    from common.lib import hodo_tuning
    import uproot
    with uproot.open(found["T0_Offset"]) as output:
        fit_tree = output["t0_fit"].arrays(library="np") if "t0_fit" in output else {}
        failed = hodo_tuning.t0_fit_failures(a.run, a.suffix, fit_tree)
    if failed:
        calib_anomaly.remember_check_reason(
            a.run, "write_blocked: required T0 fit not adopted: "+", ".join(failed),
        )
        return {}, [conv.SETTLED]
    data = update_hdprm.make_t0_offset_dictdata(str(found["T0_Offset"]))
    data = update_hdprm._drop_locked(a.run, "BH2", data, mode="t0")
    missing = hodo_tuning.missing_manual_updates(a.run, "BH2", a.suffix, data, mode="t0")
    if missing:
        calib_anomaly.remember_check_reason(
            a.run, "write_blocked: manual T0 row omitted by fit quality or calibration lock: "+", ".join(missing),
        )
        return {}, [conv.SETTLED]
    ok("T0_Offset ", len(data))
    return data, []


def htof_inputs(run):
    return [decode(run, "Hodo"), decode(run, "TPCHelixHTOF")]


def collect_htofprm(a, pf):
    """HTOF TDC (all events, suffix-independent) and ADC (pion-tagged MIP) from HTOF_Calib."""
    found = fresh_outputs(a.run, [("HTOF TDC", "HTOF", "HDPRM", "All"), ("HTOF ADC", "HTOF", "ADC", a.suffix)],
                          htof_inputs(a.run))
    data = {}
    if "HTOF TDC" in found:
        d = update_hdprm.make_dictdata(str(found["HTOF TDC"]), "HTOF")
        data.update(d)
        ok("HTOF TDC", len(d))
    if "HTOF ADC" in found:
        path = str(found["HTOF ADC"])
        flags = update_hdprm.htof_adc_quality_report(path)
        for seg, side, flag, mip in flags:
            runner.warn(f"HTOF ADC seg{seg}{side}: fit-quality flag {flag}, MIP {mip:.1f} (written anyway)")
        n_flag, labels = calib_anomaly.htof_adc_flag_counts(flags)
        # 34 segs x 3 sides is the usual HTOF layout; fall back to flagged-only total.
        total_sides = max(34 * 3, n_flag)
        reason = calib_anomaly.decide_ratio(
            "htofprm/ADC", n_flag, total_sides, calib_anomaly.HTOF_FLAG_RATIO, labels,
        )
        if reason:
            calib_anomaly.remember_check_reason(a.run, reason)
            calib_anomaly.dump_candidates(
                a.run,
                calib_anomaly.candidates_payload(
                    "hodo", "htofprm", "HTOF", labels, reason,
                ),
            )
            return {}, [conv.SETTLED]
        d = update_hdprm.make_htofprm_dictdata(path)
        d = update_hdprm._drop_locked(a.run, "HTOF", d, mode="htofprm")
        data.update(d)
        ok("HTOF ADC", len(d))
    return data, []


def phc_range(a, det):
    """Hand range of phc_conf.py; None = automatic choice in update_phc (HTOF: every segment)."""
    from common.lib import phc_range_gate
    rng = phc_range_gate.read_hand_range(a.run, a.suffix, det)
    if rng is None:
        rng = phc_range_gate.session_range(a.run, a.suffix, det)
    return [-np.inf, np.inf] if rng is None and det == "HTOF" else rng


def htof_phc_report(path):
    lim, off = update_hdprm.htof_phc_quality_report(path)
    for seg, side, p0, p1 in lim:
        runner.warn(f"HTOF seg{seg}{side}: PHC at fit limit (p0 {p0:.3f}, p1 {p1:.3f}), written anyway")
    for seg, n in off:
        print(colored(f"      HTOF seg{seg}: absolute TOF offset NOT applied (only {n} pion entries); "
                      "TOF of this segment is off", "red"))


def collect_phc(a, dets, inputs, *, previous_rows=None):
    """Fit outputs → HDPHC/HTOFPHC rows, or SETTLED with a full-set range ask.

    On unused-seg anomaly (no hand range), or hand ranges present but not yet
    session-confirmed (Go), do not write params. Build an ask for every
    detector in `dets` (current conf + optional suggest). Slack notify is
    deferred to run_hodo after the QA PDF (hdphc); HTOF-only notifies here.
    """
    from common.lib import phc_range_gate, phc_shared, qa_session

    found = fresh_outputs(a.run, [(d, d, "PHC", a.suffix) for d in dets], inputs)
    data = {}
    by_det = {}
    shared_reports = []
    def save_shared(decision):
        if shared_reports:
            import time
            if decision == "rows_prepared" and previous_rows is not None:
                try:
                    reference = phc_shared.preserve_bh2_reference(data, previous_rows, shared_reports)
                except RuntimeError as error:
                    runner.fail(f"{error}; nothing written")
                if reference:
                    if reference.get("status") == "retained":
                        runner.warn("BH2: no reliable two-sided clock reference; previous parameters retained")
                    else:
                        print(f"      BH2 reference seg{reference['segment']} at 1 MIP retained; common shift {reference['common_shift_ns']:+.4f} ns")
            phc_shared.write_report(a.run, a.suffix, {
                "version": 1, "run": int(a.run), "suffix": a.suffix,
                "created_at_ns": time.time_ns(), "decision": decision,
                "input_token": qa_session.input_token(inputs[0]),
                "source_root": str(inputs[0].resolve()), "detectors": shared_reports,
            })
    anomaly_triggered = False
    range_confirmed = phc_range_gate.is_range_confirmed(a.run, suffix=a.suffix)
    automatic = calib_auto.enabled()
    for det, path in found.items():
        hand_rng = phc_range_gate.read_hand_range(a.run, a.suffix, det)
        rng = hand_rng
        if rng is None:
            rng = phc_range_gate.session_range(a.run, a.suffix, det)
        if rng is None and det == "HTOF":
            rng = [-np.inf, np.inf]
        try:
            if det in phc_shared.SUPPORTED:
                shared_report = {}
                d, not_used = update_phc.make_dictdata(
                    str(path), det, good_ch_range=rng, source_root=inputs[0],
                    suffix=a.suffix, report=shared_report, run=a.run)
                if shared_report:
                    if hand_rng is None and rng is not None:
                        shared_report["range_origin"] = "session_automatic"
                    shared_report["fit_input_token"] = qa_session.input_token(path)
                    shared_reports.append(shared_report)
                    print("      " + phc_shared.summary_line(shared_report))
            else:
                d, not_used = update_phc.make_dictdata(str(path), det, good_ch_range=rng)
        except (RuntimeError, OSError, ValueError) as e:
            runner.fail(f"{det}: {e}; nothing written")
        cur_f = cur_l = None
        if hand_rng is not None:
            cur_f, cur_l = int(hand_rng[0]), int(hand_rng[1])
        # Hand range: outside segs are intentional; do not treat as PHC anomaly.
        # Unconfirmed + needs_range_ask → confirm ask (session restart / re-run).
        if hand_rng is not None:
            if range_confirmed or automatic or not phc_range_gate.needs_range_ask(det):
                if automatic:
                    calib_auto.note(a.run, "phc_range", det=det, selection="configured", first=cur_f, last=cur_l)
                data.update(d)
                by_det[det] = {
                    "det": det,
                    "anomaly": False,
                    "bad": len(not_used),
                    "total": None,
                    "labels": [],
                    "current_first": cur_f,
                    "current_last": cur_l,
                    "first": cur_f,
                    "last": cur_l,
                }
                ok(
                    f"{det:<6}", len(d),
                    f" (hand range {hand_rng}; fallback needed for {not_used})",
                )
                if det == "HTOF":
                    htof_phc_report(str(path))
                continue
            anomaly_triggered = True
            by_det[det] = {
                "det": det,
                "anomaly": False,
                "bad": len(not_used),
                "total": None,
                "labels": [],
                "current_first": cur_f,
                "current_last": cur_l,
                "first": cur_f,
                "last": cur_l,
            }
            ok(
                f"{det:<6}", 0,
                f" (hand range {hand_rng}; awaiting session confirm)",
            )
            continue
        if range_confirmed and phc_range_gate.session_range(a.run, a.suffix, det) is not None:
            data.update(d)
            by_det[det] = {"det": det, "anomaly": False, "first": rng[0], "last": rng[1]}
            ok(f"{det:<6}", len(d), f" (session automatic range {rng}; config unchanged)")
            continue
        import uproot
        tree = uproot.open(str(path))["tree"].arrays(library="np")
        ch_list = [int(c) for c in tree["ch"]]
        n_seg = len(ch_list)
        bad, total, labels = calib_anomaly.phc_bad_counts(not_used, n_seg)
        reason = calib_anomaly.decide_ratio(
            f"phc/{det}", bad, total, calib_anomaly.PHC_BAD_RATIO, labels,
        )
        proposed = phc_range_gate.propose_from_good(ch_list, not_used)
        if det in phc_shared.SUPPORTED and shared_report:
            individual = [row["segment"] for row in shared_report["channels"] if row["mode"] == "individual"]
            proposed = (min(individual), max(individual)) if individual else None
        sug_f = sug_l = None
        if proposed is not None:
            sug_f, sug_l = proposed
        if reason and automatic and phc_range_gate.needs_range_ask(det):
            if proposed is None:
                runner.fail(f"auto PHC {det}: no valid segment range; no parameters written")
            if det in phc_shared.SUPPORTED:
                selected, unused = d, not_used
            else:
                selected, unused = update_phc.make_dictdata(str(path), det, good_ch_range=list(proposed))
            if not selected or not all(math.isfinite(float(value)) for row in selected.values() for value in row):
                runner.fail(f"auto PHC {det}: no finite usable fits; no parameters written")
            data.update(selected)
            calib_auto.note(a.run, "phc_range", det=det, selection="valid_fit_span",
                            first=int(proposed[0]), last=int(proposed[1]), skipped=[int(ch) for ch in unused])
            ok(f"{det:<6}", len(selected), f" (auto source range {proposed}; individual/shared decisions recorded)")
            continue
        if reason:
            if not phc_range_gate.needs_range_ask(det):
                # e.g. T1 (1 seg): unused ratio cannot be fixed by a hand range.
                data.update(d)
                by_det[det] = {
                    "det": det,
                    "anomaly": False,
                    "bad": bad,
                    "total": total,
                    "labels": labels[:32],
                    "current_first": cur_f,
                    "current_last": cur_l,
                    "first": sug_f,
                    "last": sug_l,
                }
                ok(
                    f"{det:<6}", len(d),
                    f" (automatic; range-ask skip; unused {not_used})",
                )
                continue
            anomaly_triggered = True
            by_det[det] = {
                "det": det,
                "anomaly": True,
                "bad": bad,
                "total": total,
                "labels": labels[:32],
                "current_first": cur_f,
                "current_last": cur_l,
                "first": sug_f,
                "last": sug_l,
            }
            continue
        data.update(d)
        by_det[det] = {
            "det": det,
            "anomaly": False,
            "bad": bad,
            "total": total,
            "labels": [],
            "current_first": cur_f,
            "current_last": cur_l,
            "first": sug_f,
            "last": sug_l,
        }
        ok(f"{det:<6}", len(d), f" (automatic; fallback needed for {not_used})")
        if det == "HTOF":
            htof_phc_report(str(path))
    if not anomaly_triggered:
        save_shared("rows_prepared")
        return data, []

    # Full-set ask: hdphc/htofphc set minus single-seg skips (T1).
    ask_dets = [d for d in dets if phc_range_gate.needs_range_ask(d)]
    proposals = []
    for det in ask_dets:
        if det in by_det:
            proposals.append(by_det[det])
            continue
        hand_rng = phc_range_gate.read_hand_range(a.run, a.suffix, det)
        cur_f = cur_l = None
        if hand_rng is not None:
            cur_f, cur_l = int(hand_rng[0]), int(hand_rng[1])
        proposals.append({
            "det": det,
            "anomaly": False,
            "bad": None,
            "total": None,
            "labels": [],
            "current_first": cur_f,
            "current_last": cur_l,
            "first": cur_f,
            "last": cur_l,
        })
    if not proposals:
        save_shared("rows_prepared")
        return data, []
    payload = {
        "run": int(a.run),
        "suffix": str(a.suffix),
        "ftof": bool(getattr(a, "ftof", False)),
        "proposals": proposals,
    }
    for proposal in proposals:
        details = next((r for r in shared_reports if r["detector"] == proposal["det"]), None)
        if details is not None:
            proposal["shared_summary"] = phc_shared.summary_line(details)
    save_shared("range_confirmation_pending")
    phc_range_gate.write_proposal(a.run, payload)
    dets_s = ",".join(str(p["det"]) for p in proposals)
    ranges_s = "; ".join(
        (
            f"{p['det']}[{p['first']},{p['last']}]"
            if p.get("first") is not None and p.get("last") is not None
            else f"{p['det']}[?]"
        )
        for p in proposals
    )
    calib_anomaly.remember_check_reason(
        a.run,
        f"phc_range_proposal: {dets_s} -> {ranges_s}",
    )
    for p in proposals:
        if not p.get("anomaly"):
            continue
        calib_anomaly.dump_candidates(
            a.run,
            calib_anomaly.candidates_payload(
                "hodo", "hdphc", p["det"], p.get("labels") or [],
                (
                    f"phc_range_proposal:{p['det']}"
                    f"[{p.get('first')},{p.get('last')}]"
                ),
            ),
        )
    # HTOF-only path has no run_hodo after_qa_merge; notify here.
    if list(dets) == ["HTOF"]:
        ok_slack, slack_msg = phc_range_gate.notify_phc_range_slack(
            a.run, proposals,
        )
        if not ok_slack:
            runner.warn(f"PHC range Slack note failed: {slack_msg}")
    # No parameter update until the displayed choice is approved and refitted.
    return {}, [conv.SETTLED]


def collect_hdphc(a, pf):
    return collect_phc(a, config.hodo_detectors("hdphc", a.ftof), [decode(a.run, "Hodo")],
                       previous_rows=pf.get_data_dict(key_len=4))


def collect_htofphc(a, pf):
    return collect_phc(a, ["HTOF"], htof_inputs(a.run))


# -- DC ----------------------------------------------------------------------------
def collect_dctdc(a, pf):
    path = fresh_outputs(a.run, [(a.blc, a.blc, "TDC", a.suffix)], [decode(a.run, a.chamber)], required=True)[a.blc]
    data = update_dctdc.make_dictdata(str(path))
    ok(f"{a.chamber} TDC", len(data))
    return data, []


def report_residual(corr, sigma, state, threshold_mm, minimum_write_pass=None):
    c = np.array(list(corr.values()))
    print(colored("\n>>> Convergence Report (Residual) <<<", "white", attrs=["bold"]))
    print(f"  - Correction (RMS):     {np.sqrt(np.mean(c ** 2)):.4f} mm")
    print(f"  - Maximum Correction:   {np.max(np.abs(c)):.4f} mm")
    print(f"  - Average Resolution:   {np.mean(list(sigma.values())):.4f} mm")
    status = {
        conv.CONVERGED: (f"[CONVERGED] (every |correction| < {threshold_mm * 1e3:.0f} um); not written", "green"),
        conv.SETTLED: (f"[SETTLED] max correction not shrinking over {conv.SETTLE_PASSES} passes; "
                       "not written, look at the residual PDF", "red"),
        conv.WRITTEN: ("[IN PROGRESS] written; decode again and run resi again", "yellow"),
    }[state]
    if minimum_write_pass is not None:
        status = (
            f"[IN PROGRESS] minimum residual writes: "
            f"{minimum_write_pass}/{conv.DC_CH_RESI_MIN_WRITES}; writing then decoding again",
            "yellow",
        )
    print(colored(f"  - Status: {status[0]}\n", status[1], attrs=["bold"]))


def collect_residual(a, pf):
    """New Ofs = current Ofs + correction (BLC_residual, relative to plane U1a).

    Returns (data, states, pending_records). Journal pending/written is recorded around the write.
    """
    threshold_mm = conv.residual_threshold_mm(a.blc)
    try:
        residual_pass = int(os.environ.get("E72_CALIB_RESIDUAL_PASS", ""))
    except ValueError:
        residual_pass = None
    residual_step = os.environ.get("E72_CALIB_STEP", "")
    minimum_write_pass = (
        residual_pass
        if conv.residual_minimum_write_required(residual_step, residual_pass)
        else None
    )
    decode_path = decode(a.run, a.chamber)
    path = fresh_outputs(a.run, [(a.blc, a.blc, "residual", a.suffix)], [decode_path],
                         required=True)[a.blc]
    try:
        fit = update_residual.make_dictdata(str(path), input_path=decode_path)
    except update_residual.ResidualFitInvalid as exc:
        hist = conv.history_path(a.run, a.blc, "resi", a.suffix)
        reason = f"residual invalid {a.blc}: {exc}"
        calib_anomaly.remember_check_reason(a.run, reason)
        runner.warn(reason)
        conv.record(hist, a.blc, threshold_mm * 10, conv.SETTLED, str(exc))
        return {}, [conv.SETTLED], []
    current = pf.get_data_dict(key_len=1)
    col = CATEGORIES["residual"]["start_col"] - 1
    missing = sorted(k for k in fit if k not in current)
    if not fit or missing:
        runner.fail(f"{path.name}: no planes, or Ids not in the DCGEO: {missing}")
    corr = {k: float(v[0]) for k, v in fit.items()}
    if not all(math.isfinite(c) for c in corr.values()):
        hist = conv.history_path(a.run, a.blc, "resi", a.suffix)
        reason = f"residual invalid {a.blc}: non-finite corrections"
        calib_anomaly.remember_check_reason(a.run, reason)
        runner.warn(reason)
        conv.record(hist, a.blc, threshold_mm * 10, conv.SETTLED, reason)
        return {}, [conv.SETTLED], []
    ok(f"{a.chamber} Residuals", len(corr), " (Additive Update)")
    max_corr = max(abs(c) for c in corr.values())
    hist = conv.history_path(a.run, a.blc, "resi", a.suffix)
    apply_key = conv.make_apply_key(conv.input_token(decode_path), conv.corr_token(corr))
    state = conv.decide_at(hist, a.blc, max_corr, max_corr < threshold_mm,
                           lambda prev, new: new > RESI_IMPROVE * prev)
    forced_minimum_write_pass = None
    if state == conv.CONVERGED:
        state = conv.enforce_residual_minimum_writes(
            state, residual_step, residual_pass,
        )
        if state == conv.WRITTEN:
            forced_minimum_write_pass = minimum_write_pass
    report_residual(
        corr, {k: float(v[1]) for k, v in fit.items()}, state, threshold_mm,
        minimum_write_pass=forced_minimum_write_pass,
    )
    if state == conv.WRITTEN:
        st = conv.apply_status(hist, a.blc, apply_key, pf.path)
        if st == conv.APPLY_DONE:
            runner.warn(f"{a.blc} resi: same decode+correction already applied; not writing again "
                        "(decode and refit before another residual pass)")
            return {}, [conv.SKIPPED], []
        if st == conv.APPLY_MISMATCH:
            runner.fail(
                f"{a.blc} resi: param content matches neither before nor after hash for this apply "
                f"(apply={apply_key}); inspect {hist} and {pf.path}"
            )
    if state in (conv.CONVERGED, conv.SETTLED):
        conv.record(hist, a.blc, max_corr, state, conv.details_with_apply(apply_key))
        if state == conv.SETTLED:
            calib_anomaly.remember_check_reason(
                a.run,
                f"residual SETTLED {a.blc}: max_corr={max_corr:.4f} mm "
                f"(not shrinking over {conv.SETTLE_PASSES} passes)",
            )
        return {}, [state], []
    if state != conv.WRITTEN:
        return {}, [state], []
    pending = [{"path": hist, "group": a.blc, "value": max_corr, "state": conv.WRITTEN,
                "apply_key": apply_key}]
    return {k: [float(current[k][col]) + c] for k, c in corr.items()}, [state], pending


def read_pull(path, need_ab):
    """pull_sigma, mean_chi2 (and pull_sigma_a/b) of a BLC_pull output.

    Optional pull_fit_ok / pull_fit_ok_a / pull_fit_ok_b are included when present
    (older ROOT files without them remain valid).
    """
    import uproot
    required = ["pull_sigma", "mean_chi2"] + (["pull_sigma_a", "pull_sigma_b"] if need_ab else [])
    optional = ["pull_fit_ok"] + (["pull_fit_ok_a", "pull_fit_ok_b"] if need_ab else [])
    f = uproot.open(str(path))
    tree = f["tree"] if "tree" in f else None
    missing = [b for b in required if tree is None or b not in tree.keys()]
    if missing:
        runner.fail(f"{path.name}: no {missing} (rebuild BLC_pull and fit again)")
    have_opt = [b for b in optional if b in tree.keys()]
    arr = tree.arrays(required + have_opt, library="np")
    if len(arr["pull_sigma"]) < 1:
        runner.fail(f"{path.name}: empty tree")
    out = {b: float(arr[b][0]) for b in required}
    for b in have_opt:
        out[b] = int(arr[b][0])
    return out


def _pull_fit_ok_combined(pulls, key="pull_fit_ok"):
    """None if no file has the flag; else 1 only when every present flag is non-zero."""
    flags = [v[key] for v in pulls.values() if key in v]
    if not flags:
        return None
    return 1 if all(f != 0 for f in flags) else 0


def pull_groups(a):
    """[(group, p, mean_chi2, fit_ok)] of the Res groups chosen by --all / --separate.

    fit_ok is None when the ROOT has no pull_fit_ok branch (legacy); else 0/1.
    """
    blcs, tags = (["BLC1", "BLC2"], ["BcIn", "BcOut"]) if a.all else ([a.blc], [a.chamber])
    found = fresh_outputs(a.run, [(b, b, "pull", a.suffix) for b in blcs], [decode(a.run, t) for t in tags],
                          required=True)
    pulls = {b: read_pull(found[b], a.separate) for b in blcs}
    for b, v in pulls.items():
        ab = f" p_a={v['pull_sigma_a']:.4f} p_b={v['pull_sigma_b']:.4f}" if a.separate else ""
        runner.info(f"{b}: p={v['pull_sigma']:.4f}{ab} mean_chi2={v['mean_chi2']:.4f}")
    if a.separate:
        return [(f"{b}{s}", pulls[b][f"pull_sigma_{s}"], pulls[b]["mean_chi2"],
                 pulls[b].get(f"pull_fit_ok_{s}"))
                for b in blcs for s in "ab"]
    if a.all:
        return [("ALL", float(np.mean([v["pull_sigma"] for v in pulls.values()])),
                 float(np.mean([v["mean_chi2"] for v in pulls.values()])),
                 _pull_fit_ok_combined(pulls))]
    return [(a.blc, pulls[a.blc]["pull_sigma"], pulls[a.blc]["mean_chi2"],
             pulls[a.blc].get("pull_fit_ok"))]


def pull_width_ok(p, fit_ok):
    """True when p can be used to scale DCGEO Res."""
    if fit_ok == 0:
        return False
    return math.isfinite(p) and p > 0


def report_resolution(group, p, chi2, state, r0, res_new, invalid=False):
    print(colored(f"\n>>> Convergence Report (Resolution / exclusive Pull) ({group}) <<<", "white", attrs=["bold"]))
    p_txt = f"{p:.4f}" if math.isfinite(p) else str(p)
    print(f"  - pull σ (p):           {p_txt}  (target ≈ 1)")
    chi2_txt = f"{chi2:.4f}" if math.isfinite(chi2) else str(chi2)
    print(f"  - mean χ²_ν (monitor):  {chi2_txt}")
    if r0 is not None:
        print(f"  - R0 / Res_new:         {r0:.6g} -> {res_new:.6g} mm")
    if invalid:
        print(colored("  - Status: [CHECK] invalid pull σ "
                      "(not finite, <=0, or pull_fit_ok=0); DCGEO not written\n",
                      "red", attrs=["bold"]))
        return
    status = {
        conv.CONVERGED: (f"[CONVERGED] (|p-1|={abs(p - 1):.4f} < {RES_CONV}); not written", "green"),
        conv.SETTLED: (f"[SETTLED] p not changing over {conv.SETTLE_PASSES} passes but |p-1| >= {RES_CONV}; "
                       "not written, look at the pull PDF", "red"),
        conv.WRITTEN: (f"[IN PROGRESS] (|p-1|={abs(p - 1):.4f}) written; decode again and run reso again", "yellow"),
    }[state]
    print(colored(f"  - Status: {status[0]}\n", status[1], attrs=["bold"]))


def resolution_apply_key(hist, group, decode_tok, p):
    """Identify a measured scale, independently of the Res values it updates.

    Old journals hashed the resulting Res, so they cannot safely identify a
    retry after a write. Require a new decode for those inputs during migration.
    """
    prefix = conv.make_apply_key(decode_tok, "")
    if hist.exists():
        for line in hist.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) < 5 or fields[1] != group or fields[3] not in (conv.PENDING, conv.WRITTEN):
                continue
            for detail in fields[4].split():
                if detail.startswith("apply=" + prefix) and not detail.startswith("apply=" + prefix + "reso-v2:"):
                    runner.fail(f"{group} reso: legacy apply journal for this decode; "
                                "decode again before applying resolution (do not delete the journal)")
    corr = {"group": group, "ids": list(RES_GROUPS[group]), "p": p}
    return conv.make_apply_key(decode_tok, "reso-v2:" + conv.corr_token(corr))


def collect_resolution(a, pf):
    """Per group: decide p; if still moving, every layer gets Res_new = p * mean(current Res of the group).

    Returns (data, states, pending_records). Journal pending/written is recorded around the write.
    """
    current = pf.get_data_dict(key_len=1)
    col = CATEGORIES["resolution"]["start_col"] - 1
    data, states, pending = {}, [], []
    tags = ["BcIn", "BcOut"] if a.all else [a.chamber]
    decode_tok = "+".join(conv.input_token(decode(a.run, t)) for t in tags)
    for group, p, chi2, fit_ok in pull_groups(a):
        if not pull_width_ok(p, fit_ok):
            states.append(conv.SETTLED)
            report_resolution(group, p, chi2, conv.SETTLED, None, None, invalid=True)
            calib_anomaly.remember_check_reason(
                a.run,
                f"resolution CHECK {group}: invalid pull σ "
                f"(p={p}, fit_ok={fit_ok})",
            )
            continue
        hist = conv.history_path(a.run, group, "reso", a.suffix)
        state = conv.decide_at(hist, group, p, abs(p - 1.0) < RES_CONV,
                               lambda prev, new: abs(new - prev) < RES_STABLE_DP)
        r0 = res_new = None
        keys = []
        if state == conv.WRITTEN:
            keys = [str(i) for i in RES_GROUPS[group]]
            missing = [k for k in keys if k not in current]
            if missing:
                runner.fail(f"DCGEO has no Ids {missing} of {group}")
            r0 = float(np.mean([float(current[k][col]) for k in keys]))
            res_new = p * r0
        apply_key = resolution_apply_key(hist, group, decode_tok, p)
        report_resolution(group, p, chi2, state, r0, res_new)
        if state == conv.WRITTEN:
            st = conv.apply_status(hist, group, apply_key, pf.path)
            if st == conv.APPLY_DONE:
                runner.warn(f"{group} reso: same decode+correction already applied; not writing again "
                            "(decode and refit before another resolution pass)")
                states.append(conv.SKIPPED)
                continue
            if st == conv.APPLY_MISMATCH:
                runner.fail(
                    f"{group} reso: param content matches neither before nor after hash for this apply "
                    f"(apply={apply_key}); inspect {hist} and {pf.path}"
                )
        if state == conv.WRITTEN:
            data.update({k: [f"{res_new:.6g}"] for k in keys})
            pending.append({"path": hist, "group": group, "value": p, "state": conv.WRITTEN,
                            "apply_key": apply_key})
        elif state in (conv.CONVERGED, conv.SETTLED):
            conv.record(hist, group, p, state, conv.details_with_apply(apply_key))
            if state == conv.SETTLED:
                calib_anomaly.remember_check_reason(
                    a.run,
                    f"resolution SETTLED {group}: p={p:.4f} "
                    f"(not changing over {conv.SETTLE_PASSES} passes)",
                )
        states.append(state)
    return data, states, pending


COLLECT = {
    "hdprm": collect_hdprm, "t0": collect_t0, "htofprm": collect_htofprm,
    "hdphc": collect_hdphc, "htofphc": collect_htofphc,
    "dctdc": collect_dctdc, "residual": collect_residual, "resolution": collect_resolution,
}


def new_param_source(cat, run, suffix):
    """Source for a run without its own param file: the existing param of the nearest run with the same
    suffix, else with the other suffix, else the template. Rows that are not written then keep that run's
    values instead of the template placeholders."""
    pdir = config.PARAM_DIR / cat["dir"] / config.SUB_DIR
    for s in (suffix, "Pi" if suffix == "K" else "K"):
        runs = {}
        for p in pdir.glob(f"{cat['prefix']}_run*_{s}"):
            m = re.fullmatch(rf"{cat['prefix']}_run(\d+)_{s}", p.name)
            if m:
                runs[int(m.group(1))] = p
        if runs:
            return runs[min(runs, key=lambda r: (abs(r - run), r))]
    return config.PARAM_DIR / cat["dir"] / cat["tpl"]


def main():
    a = parse_args()
    cat = CATEGORIES[a.ptype]
    target = config.PARAM_DIR / cat["dir"] / config.SUB_DIR / f"{cat['prefix']}_run{a.run:05d}_{a.suffix}"
    # BcIn/BcOut (and any parallel writers) share this file: hold the lock for
    # the whole load → collect (may add to current rows) → update → write path.
    with exclusive_param_lock(target):
        if not target.exists():
            source = new_param_source(cat, a.run, a.suffix)
            runner.warn(f"{target.name} does not exist; created from {source.name}")
            ParamFile.create_from_template(source, target)
        pf = ParamFile(target)
        print(colored(f"\n>>> Collecting results for {a.ptype} <<<", "cyan"))
        collected = COLLECT[a.ptype](a, pf)
        data, states = collected[0], collected[1]
        pending = collected[2] if len(collected) > 2 else []
        if data:
            missing, duplicates = pf.key_issues(data, key_len=cat["key_len"])
            if missing or duplicates:
                parts = []
                if missing:
                    parts.append(f"missing keys: {missing}")
                if duplicates:
                    parts.append(f"duplicate keys: {duplicates}")
                runner.fail("nothing written (" + "; ".join(parts) + ")")
            before = conv.file_sha256(target)
            n = pf.update(data, key_len=cat["key_len"], start_col=cat["start_col"])
            if n != len(data):
                runner.fail(f"nothing written (updated {n} rows, expected {len(data)})")
            after = conv.sha256_hex(pf.serialized_text())
            for rec in pending:
                key = rec.get("apply_key") or rec.get("fit_token")
                conv.record(
                    rec["path"], rec["group"], rec["value"], conv.PENDING,
                    conv.details_with_apply(key, before=before, after=after),
                )
            pf.write()
            after_disk = conv.file_sha256(target)
            if a.ptype == "hdphc":
                from common.lib import phc_shared
                phc_shared.mark_written(a.run, a.suffix, target)
            for rec in pending:
                key = rec.get("apply_key") or rec.get("fit_token")
                conv.record(
                    rec["path"], rec["group"], rec["value"], conv.WRITTEN,
                    conv.details_with_apply(key, before=before, after=after_disk),
                )
            print(colored(f"\n[SUCCESS] Updated {n} entries total for Run {a.run} {a.suffix}", "green", attrs=["bold"]))
            print(f"File: {target.relative_to(config.ANALYZER_DIR)}\n")
        elif not states:
            runner.warn(f"no results for run {a.run} {a.suffix} {a.ptype}; nothing written")
            sys.exit(runner.EXIT_SKIP)
        sys.exit(conv.exit_code(states))


if __name__ == "__main__":
    main()
