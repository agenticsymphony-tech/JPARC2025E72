"""Select BTOF and other PHC blocks independently without mixing their vetoes."""
from __future__ import annotations

import copy
import math

from . import phc_quality


def group_definitions(context):
    required = context.get("required_detectors") or []
    groups = {}
    btof = [name for name in ("BHT", "BH2") if name in required]
    if btof:
        groups["BTOF"] = btof
    for name in required:
        if name not in btof:
            groups[name] = [name]
    return groups


def projected_context(context, detectors):
    value = copy.deepcopy(context)
    value["required_detectors"] = list(detectors)
    # BHT and BH2 describe the same BTOF; do not count it twice.
    value["primary_detectors"] = ["BHT"] if "BHT" in detectors else list(detectors)
    return value


def project(score, detectors):
    value = dict(score)
    value["scoring_context"] = projected_context(score.get("scoring_context") or {}, detectors)
    value["per_det"] = {name: score.get("per_det", {}).get(name, {}) for name in detectors}
    value["n_entries"] = sum(item.get("n_entries") or 0 for item in value["per_det"].values())
    widths = [(value["per_det"].get(name, {}).get("global_tof") or {}).get("half68")
              for name in value["scoring_context"]["primary_detectors"]]
    if all(width is not None and math.isfinite(width) for width in widths) and widths:
        value["width"] = sum(widths) / len(widths)
    if score.get("input_integrity") is not None:
        value["input_integrity"] = project(score["input_integrity"], detectors)
        value["input_integrity"].pop("input_integrity", None)
    return value


def compare(journal):
    if not journal:
        return []
    context = journal[0].get("scoring_context") or {}
    if context.get("ftof"):
        return phc_quality.compare(journal)
    definitions = group_definitions(context)
    declared_primary = context.get("primary_detectors") or []
    if not definitions or not declared_primary or any(
            name not in context.get("required_detectors", []) for name in declared_primary):
        return phc_quality.compare(journal)
    evaluated = {}
    for name, detectors in definitions.items():
        projected = [project(entry, detectors) for entry in journal]
        evaluated[name] = phc_quality.compare(projected)
        for original, row in zip(journal, evaluated[name]):
            reasons = list(row["reasons"])
            if original.get("scoring_context") != context:
                reasons.append("particle/detector/scoring policy changed")
            initial = original.get("input_integrity")
            if initial and initial.get("scoring_context") != original.get("scoring_context"):
                reasons.append("initial decode integrity context changed")
            row["reasons"] = list(dict.fromkeys(reasons))
            row["comparable"] = row["comparable"] and not reasons
    primary = "BTOF" if "BTOF" in definitions else next(iter(definitions))
    results = []
    for index in range(len(journal)):
        result = dict(evaluated[primary][index])
        result.update(primary_group=primary, independent_policy=1,
                      groups={name: rows[index] for name, rows in evaluated.items()})
        results.append(result)
    return results


def selection_plan(journal):
    comparisons = compare(journal)
    if not comparisons:
        raise ValueError("empty hdphc journal")
    if "groups" not in comparisons[0]:
        raise ValueError("independent PHC detector definition unavailable")
    if not any(int(entry["round"]) == 0 for entry in journal):
        raise ValueError("independent PHC adoption requires the initial parameter snapshot")
    context = journal[0]["scoring_context"]
    definitions = group_definitions(context)
    primary = comparisons[0]["primary_group"]
    groups = {}
    for name, detectors in definitions.items():
        rows = [row["groups"][name] for row in comparisons]
        selected = phc_quality.select_candidate(rows, projected_context(context, detectors))
        if selected is None and name == primary:
            raise ValueError(f"PHC auto adopt: no comparable {primary} candidate")
        if selected is None and not any(int(row["round"]) == 0 for row in journal):
            raise ValueError(f"{name}: no valid candidate or initial parameter snapshot")
        groups[name] = {"detectors": detectors, "round": selected["round"] if selected else 0,
                        "status": "selected" if selected else "retained_initial_unmeasured",
                        "reasons": [] if selected else rows[-1]["reasons"]}
    return {"schema": 1, "primary_group": primary, "groups": groups}


def selection_lines(plan):
    lines = []
    for name, group in plan["groups"].items():
        round_i = group["round"]
        label = "更新前の値を維持" if round_i == 0 else f"第{round_i}ラウンド"
        if group["status"] == "retained_initial_unmeasured":
            label += "（評価できる幅なし）"
        elif group["status"] == "retained_initial_after_reference_check":
            label += "（採用したBH2基準では安全な改善なし）"
        lines.append(f"{name}: {label}")
    return lines


def parameter_rows(text):
    rows = {}
    for number, line in enumerate(text.splitlines(keepends=True)):
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        try:
            cid, plane, segment, side, kind, count = map(int, fields[:6])
            values = list(map(float, fields[6:]))
        except (ValueError, TypeError) as error:
            raise ValueError(f"invalid PHC row at line {number + 1}") from error
        if count != len(values) or count < 0 or not all(math.isfinite(v) for v in values):
            raise ValueError(f"invalid PHC parameters at line {number + 1}")
        key = (cid, plane, segment, side)
        if key in rows:
            raise ValueError(f"duplicate PHC channel {key}")
        rows[key] = (number, line)
    return rows


def compose_parameters(initial, sources, plan):
    """Use the initial file as the template; replace only selected detector rows."""
    from . import config
    lines = initial.splitlines(keepends=True)
    template = parameter_rows(initial)
    used = set()
    for group in plan["groups"].values():
        source = parameter_rows(sources[group["round"]])
        for detector in group["detectors"]:
            if detector not in config.DETECTOR_I_LIST:
                raise ValueError(f"unknown PHC detector {detector}")
            cid = config.DETECTOR_I_LIST[detector]
            if cid in used:
                raise ValueError(f"overlapping PHC groups for {detector}")
            used.add(cid)
            expected = {key for key in template if key[0] == cid}
            current = {key for key in source if key[0] == cid}
            if not expected or expected != current:
                raise ValueError(f"{detector}: parameter channel set differs from initial snapshot")
            for key in expected:
                index = template[key][0]
                replacement = source[key][1]
                lines[index] = replacement if replacement.endswith("\n") else replacement + "\n"
    return "".join(lines)


def prepare_parameters(run, suffix, journal, plan):
    """Verify every selected snapshot/report before making any live change."""
    import json
    from . import hodo_hdphc_rounds as rounds, qa_session
    records = {int(row["round"]): row for row in journal}
    requested = {0, *(int(group["round"]) for group in plan["groups"].values())}
    sources, shared = {}, {}
    for round_i in requested:
        entry = records[round_i]
        folder = rounds.round_dir(run, round_i)
        file = folder / entry["param_file"]
        if not file.is_file() or qa_session.file_sha256(file) != entry.get("param_sha"):
            raise ValueError(f"round {round_i} parameter snapshot does not match its journal")
        sources[round_i] = file.read_text()
        record = entry.get("shared_phc")
        if record:
            file = folder / record["name"]
            if not file.is_file() or qa_session.file_sha256(file) != record.get("sha"):
                raise ValueError("shared PHC report snapshot does not match its journal")
            report = json.loads(file.read_text())
            if report.get("param_sha") != entry["param_sha"]:
                raise ValueError("shared PHC report has a different parameter hash")
            shared[round_i] = report
    content = compose_parameters(sources[0], sources, plan)
    detectors = []
    for group in plan["groups"].values():
        detectors.extend(copy.deepcopy(item) for item in shared.get(group["round"], {}).get("detectors", [])
                         if item.get("detector") in group["detectors"])
    return content, {"run": int(run), "suffix": suffix, "decision": "written",
                     "detectors": detectors, "independent_groups": copy.deepcopy(plan)}


def restore(run, suffix, journal, plan):
    import os
    import tempfile
    from . import hodo_hdphc_rounds as rounds, phc_shared, qa_session
    from .calib_state_io import write_json
    from .param import exclusive_param_lock
    content, report = prepare_parameters(run, suffix, journal, plan)
    dest = rounds.hdphc_param_path(run, suffix)
    write_json(rounds.rounds_dir(run) / "adoption_validation.json",
               {"groups": plan, "matches": None, "status": "pending_decode"})
    with exclusive_param_lock(dest):
        descriptor, temporary = tempfile.mkstemp(prefix=dest.name + ".", dir=dest.parent)
        try:
            with os.fdopen(descriptor, "w") as out:
                out.write(content)
            os.chmod(temporary, dest.stat().st_mode)
            os.replace(temporary, dest)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        report["param_sha"] = qa_session.file_sha256(dest)
        phc_shared.write_report(run, suffix, report)
    return dest


def validate_primary(journal, plan, actual):
    """Require exact primary replay and unchanged raw inputs for the combined file."""
    from . import hodo_hdphc_rounds as rounds
    primary = plan["groups"][plan["primary_group"]]
    source = next(row for row in journal if int(row["round"]) == primary["round"])
    expected = project(source, primary["detectors"])
    decoded = project(actual, primary["detectors"])
    differences = rounds.score_differences(expected, decoded)
    if phc_quality.stable_input(journal[0]) != phc_quality.stable_input(actual):
        differences.append("fixed decode inputs or raw hit population changed")
    return differences


def secondary_quality(baseline, updated, detectors):
    """Re-evaluate an update with the SAME adopted BH2 clock, never an old clock."""
    first = project(baseline, detectors)
    first.update(round=0, ok=True)
    first["input_integrity"] = phc_quality.integrity_from_score(first)
    second = project(updated, detectors)
    second["round"] = 1
    rows = phc_quality.compare([first, second])
    chosen = phc_quality.select_candidate(rows, first["scoring_context"])
    return {"accepted": chosen is not None and chosen["round"] == 1,
            "comparison": rows[-1],
            "reason": "updated" if chosen is not None and chosen["round"] == 1
                      else "no_safe_material_gain_with_adopted_reference"}


def adoption_cover_pdf(record, output, *, verified=True):
    """Explain the applied blocks before the diagnostic refit pages."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from pathlib import Path
    plan = record["groups"]
    lines = ["PHC adoption by system -- BTOF first",
             "BHT and BH2 are one BTOF calibration block; other blocks are separate.",
             "Primary replay and unchanged raw population: " + ("PASS" if verified else "NOT VERIFIED"),
             "", "Applied parameter blocks:"]
    for name, group in plan["groups"].items():
        label = "initial correction" if group["round"] == 0 else f"round {group['round']}"
        explanation = {
            "selected": "evaluated candidate",
            "retained_initial_unmeasured": "no evaluable width; previous correction retained",
            "retained_initial_reference": "previous correction retained",
            "retained_initial_after_reference_check": "no safe gain with the adopted BH2 reference",
        }.get(group["status"], "review")
        lines.append(f"  {name}: {label} ({explanation})")
    lines += ["", "The following fit curves are diagnostic refits, not the applied coefficients."]
    if verified:
        lines += ["", "Metrics from the final combined decode (ns):"]
        for name, comparison in record["final_comparison"]["groups"].items():
            lines.append(f"  {name}: " + ("comparable" if comparison["comparable"] else "review / retained"))
            for detector, details in comparison["quality"].items():
                current = details.get("current") or {}
                def number(value):
                    return f"{value:.4f}" if value is not None else "unmeasured"
                lines.append(f"    {detector}: median {number(current.get('median'))}; "
                             f"half68 {number(current.get('half68'))}")
    fig, ax = plt.subplots(figsize=(11.7, 8.3))
    ax.axis("off")
    ax.text(.03, .97, "\n".join(lines), transform=ax.transAxes, va="top", fontsize=11)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output)
    plt.close(fig)
    return output
