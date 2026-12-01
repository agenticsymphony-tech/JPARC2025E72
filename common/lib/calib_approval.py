"""Final QA approval subject / journal for calib_dispatch (#25).

Process complete → awaiting_final_approval (not auto-approved).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from . import config, qa_session

STATUS_AWAITING = "awaiting_final_approval"
STATUS_APPROVED = "approved"
# Legacy process-complete status; treat as awaiting.
STATUS_FINISHED_LEGACY = "finished"
COMPLETE_STATUSES = frozenset({
    STATUS_AWAITING, STATUS_APPROVED, STATUS_FINISHED_LEGACY,
})


#_____________________________________________________________________________
def approval_journal_path(run: int) -> Path:
    return Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "approval_journal.jsonl"


#_____________________________________________________________________________
def append_approval_journal(run: int, event: dict[str, Any]) -> None:
    path = approval_journal_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(event)
    if "at" not in row:
        from datetime import datetime, timezone
        row["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


#_____________________________________________________________________________
def effective_status(st: Optional[dict[str, Any]]) -> Optional[str]:
    if not st:
        return None
    status = st.get("status")
    if status == STATUS_FINISHED_LEGACY:
        return STATUS_AWAITING
    return status if isinstance(status, str) else None


#_____________________________________________________________________________
def is_process_complete(st: Optional[dict[str, Any]]) -> bool:
    """True when the step chain has run to the end (awaiting or approved)."""
    if not st:
        return False
    if st.get("finished") is True:
        return True
    return effective_status(st) in (STATUS_AWAITING, STATUS_APPROVED, STATUS_FINISHED_LEGACY)


#_____________________________________________________________________________
def latest_step_rows(steps_hist: list) -> list[dict[str, Any]]:
    by_index: dict[int, dict[str, Any]] = {}
    for entry in steps_hist or []:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("index")
        if not isinstance(idx, int):
            continue
        by_index[idx] = {
            "index": idx,
            "step": entry.get("step"),
            "rc": entry.get("rc"),
        }
    return [by_index[i] for i in sorted(by_index)]


#_____________________________________________________________________________
def _param_sha(run: int, category: str, name_prefix: str, suffix: str) -> Optional[str]:
    path = (
        Path(config.PARAM_DIR) / category / config.SUB_DIR
        / f"{name_prefix}_run{int(run):05d}_{suffix}"
    )
    if not path.is_file():
        return None
    return qa_session.file_sha256(path)


#_____________________________________________________________________________
def particle_suffix(st: dict[str, Any]) -> tuple[str, str]:
    """Return (particle_label, param_suffix) from plan/state."""
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    particle = plan.get("calib_particle") or st.get("calib_particle")
    if particle == "kaon" or st.get("kaon") is True or plan.get("kaon") is True:
        return "kaon", "K"
    if particle == "pion":
        return "pion", "Pi"
    return "pion", "Pi"


#_____________________________________________________________________________
def plan_step_names(st: dict[str, Any]) -> set[str]:
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    names: set[str] = set()
    for entry in plan.get("steps") or []:
        if isinstance(entry, dict) and entry.get("name"):
            names.add(str(entry["name"]))
    return names


# Coarse + fine dispatch step names that map to approval families / QA.
_HODO_PLAN_STEPS = frozenset({
    "hodo", "hodo_hdprm", "hodo_t0", "hodo_hdphc", "hodo_hdphc_adopt",
})
_DC_PLAN_STEPS = frozenset({
    "dc_chamber", "dc_resi", "dc_t0", "dc_drift", "dc_ch_resi", "dc_reso",
})
_D5_PLAN_STEPS = frozenset({"d5_align", "d5_pass"})
_KNOWN_PLAN_STEPS = _HODO_PLAN_STEPS | _DC_PLAN_STEPS | _D5_PLAN_STEPS


#_____________________________________________________________________________
def plan_families(st: dict[str, Any]) -> set[str]:
    names = plan_step_names(st)
    families: set[str] = set()
    if names & _HODO_PLAN_STEPS:
        families.add("hodo")
    if names & _DC_PLAN_STEPS:
        families.add("dc")
    if names & _D5_PLAN_STEPS:
        families.add("d5")
    return families


#_____________________________________________________________________________
def unrecognized_plan_steps(st: dict[str, Any]) -> list[str]:
    """Calib-looking step names that approval does not know how to gate."""
    out = []
    for name in sorted(plan_step_names(st)):
        if name in _KNOWN_PLAN_STEPS:
            continue
        # Ignore non-calib placeholders; flag anything else with a calib-ish prefix.
        if name.startswith(("hodo", "dc_", "d5")):
            out.append(name)
    return out


#_____________________________________________________________________________
def plan_coverage_gaps(st: dict[str, Any]) -> list[str]:
    """Human-readable reasons the plan cannot be approved as-is."""
    gaps: list[str] = []
    unknown = unrecognized_plan_steps(st)
    if unknown:
        gaps.append(f"unrecognized plan steps: {unknown}")
    names = plan_step_names(st) & _KNOWN_PLAN_STEPS
    if names and not plan_families(st):
        gaps.append("plan has calib steps but plan_families is empty")
    if names and not required_qa_keys(st):
        gaps.append("plan has calib steps but required_qa_keys is empty")
    return gaps


#_____________________________________________________________________________
def _param_entry(
    run: int,
    category: str,
    name_prefix: str,
    suffix: str,
    *,
    ext: str = "",
    key: str | None = None,
) -> dict[str, Any]:
    path = (
        Path(config.PARAM_DIR) / category / config.SUB_DIR
        / f"{name_prefix}_run{int(run):05d}_{suffix}{ext}"
    )
    missing = not path.is_file()
    return {
        "key": key or f"{category}/{path.name}",
        "name": path.name,
        "path": str(path),
        "sha": None if missing else qa_session.file_sha256(path),
        "missing": missing,
    }


#_____________________________________________________________________________
def _decode_entry(path: Path, key: str) -> dict[str, Any]:
    path = Path(path)
    missing = not path.is_file()
    return {
        "key": key,
        "name": path.name,
        "path": str(path),
        "token": None if missing else qa_session.input_token(path),
        "missing": missing,
    }


#_____________________________________________________________________________
def _dc_chambers_from_plan(st: dict[str, Any]) -> set[str]:
    """Chamber tags needed by dc_* steps (BcIn / BcOut)."""
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    chambers: set[str] = set()
    for entry in plan.get("steps") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("name") not in _DC_PLAN_STEPS:
            continue
        opts = entry.get("opts") if isinstance(entry.get("opts"), dict) else {}
        chambers.add("BcIn" if opts.get("bcin") else "BcOut")
    return chambers


#_____________________________________________________________________________
def _chamber_tag_from_meta(family: str, mode: str, meta: dict[str, Any]) -> str:
    """Chamber tag for QA dedup (dc_qa_slack vocabulary); non-dc -> ''."""
    if family != "dc":
        return ""
    if bool(meta.get("all")) and str(mode) == "reso":
        return "all"
    if bool(meta.get("bcin")):
        return "bcin"
    return "bcout"


#_____________________________________________________________________________
def _qa_key_label(family: str, mode: str, chamber: str = "") -> str:
    if chamber:
        return f"{family}:{mode}:{chamber}"
    return f"{family}:{mode}"


# Matches iterate_hodo_chain: hdprm → t0 → hdphc.
_HODO_MODE_ORDER = ("hdprm", "t0", "hdphc")
_DC_MODE_ORDER = ("t0", "drift", "resi", "reso")
_D5_MODE_ORDER = ("pos_review",)


#_____________________________________________________________________________
def required_qa_keys(st: dict[str, Any]) -> set[tuple[str, str, str]]:
    """Required (family, mode, chamber) from plan steps and skip_* opts."""
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    keys: set[tuple[str, str, str]] = set()
    for entry in plan.get("steps") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        opts = entry.get("opts") if isinstance(entry.get("opts"), dict) else {}
        if name == "hodo":
            if not opts.get("skip_t0"):
                keys.add(("hodo", "t0", ""))
            keys.add(("hodo", "hdprm", ""))
            if not opts.get("skip_hdphc"):
                keys.add(("hodo", "hdphc", ""))
        elif name == "hodo_hdprm":
            keys.add(("hodo", "hdprm", ""))
        elif name == "hodo_t0":
            keys.add(("hodo", "t0", ""))
        elif name in ("hodo_hdphc", "hodo_hdphc_adopt"):
            keys.add(("hodo", "hdphc", ""))
        elif name == "dc_chamber":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            for mode, skip in (
                ("t0", "skip_t0"),
                ("drift", "skip_drift"),
                ("resi", "skip_resi"),
                ("reso", "skip_reso"),
            ):
                if not opts.get(skip):
                    keys.add(("dc", mode, chamber))
        elif name == "dc_resi":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            keys.add(("dc", "resi", chamber))
        elif name == "dc_t0":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            keys.add(("dc", "t0", chamber))
        elif name == "dc_drift":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            keys.add(("dc", "drift", chamber))
        elif name == "dc_ch_resi":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            keys.add(("dc", "resi", chamber))
        elif name == "dc_reso":
            chamber = "bcin" if opts.get("bcin") else "bcout"
            keys.add(("dc", "reso", chamber))
        elif name in ("d5_align", "d5_pass"):
            keys.add(("d5", "pos_review", ""))
    return keys


#_____________________________________________________________________________
def final_qa_keys(
    required_keys: set[tuple[str, str, str]],
) -> set[tuple[str, str, str]]:
    """Chain-final (family, mode, chamber) among required keys."""
    by_group: dict[tuple[str, str], set[str]] = {}
    for family, mode, chamber in required_keys:
        by_group.setdefault((family, chamber), set()).add(mode)
    finals: set[tuple[str, str, str]] = set()
    for (family, chamber), modes in by_group.items():
        if family == "hodo":
            order = _HODO_MODE_ORDER
        elif family == "dc":
            order = _DC_MODE_ORDER
        elif family == "d5":
            order = _D5_MODE_ORDER
        else:
            order = tuple(sorted(modes))
        last = None
        for mode in order:
            if mode in modes:
                last = mode
        if last is not None:
            finals.add((family, last, chamber))
    return finals


#_____________________________________________________________________________
def _decode_key_for_qa(family: str, chamber: str) -> str | None:
    if family == "hodo":
        return "Hodo"
    if family == "dc":
        if chamber == "bcin":
            return "BcIn"
        if chamber == "bcout":
            return "BcOut"
        return None
    if family == "d5":
        return "D5"
    return None


#_____________________________________________________________________________
def _param_snapshots_from_manifest(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Name -> param entry; params_written overrides params (fit_input)."""
    by_name: dict[str, dict[str, Any]] = {}
    for p in data.get("params") or []:
        if isinstance(p, dict) and p.get("name"):
            by_name[str(p["name"])] = p
    for p in data.get("params_written") or []:
        if isinstance(p, dict) and p.get("name"):
            by_name[str(p["name"])] = p
    return by_name


#_____________________________________________________________________________
def _latest_qa_manifests(
    run: int,
    particle: str,
    families: set[str],
    *,
    required_keys: set[tuple[str, str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Latest qa_manifest per (family, mode, chamber); required keys drive missing."""
    root = qa_session.manifest_dir(int(run))
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    if root.is_dir():
        for path in sorted(root.glob("*.json")):
            try:
                data = qa_session.load_manifest(path)
            except (OSError, ValueError, TypeError):
                continue
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            family = str(meta.get("family") or "")
            if family not in families:
                continue
            meta_particle = meta.get("particle")
            if meta_particle is not None and str(meta_particle) != particle:
                continue
            mode = str(meta.get("mode") or data.get("label") or "unknown")
            chamber = _chamber_tag_from_meta(family, mode, meta)
            key = (family, mode, chamber)
            prev = by_key.get(key)
            finished = str(data.get("finished_at") or "")
            if prev is None or finished >= str(prev.get("finished_at") or ""):
                param_rows = [
                    {
                        "name": p.get("name"),
                        "sha": p.get("sha"),
                        "role": p.get("role"),
                    }
                    for p in (data.get("params") or [])
                    if isinstance(p, dict)
                ]
                written_rows = [
                    {
                        "name": p.get("name"),
                        "sha": p.get("sha"),
                        "role": p.get("role") or "written",
                    }
                    for p in (data.get("params_written") or [])
                    if isinstance(p, dict)
                ]
                dcgeo_scope = meta.get("dcgeo_scope")
                if family == "dc" and mode in ("resi", "reso"):
                    scope_chamber = {"bcin": "BcIn", "bcout": "BcOut"}.get(chamber)
                    scoped_rows = (dcgeo_scope or {}).get("chambers", {})
                    dcgeo_scope = (
                        {"schema": dcgeo_scope.get("schema"),
                         "chamber": scoped_rows.get(scope_chamber)}
                        if scope_chamber and scoped_rows.get(scope_chamber)
                        else None
                    )
                    if dcgeo_scope is not None:
                        for param_rows_for_scope in (param_rows, written_rows):
                            for param_row in param_rows_for_scope:
                                if str(param_row.get("name") or "").startswith("DCGeomParam_"):
                                    param_row["sha"] = dcgeo_scope["chamber"]["sha256"]
                row = {
                    "family": family,
                    "mode": mode,
                    "chamber": chamber,
                    "exec_id": data.get("exec_id"),
                    "manifest": path.name,
                    "finished_at": data.get("finished_at"),
                    "input_token": data.get("input_token"),
                    "output_shas": [
                        {"name": o.get("name"), "sha": o.get("sha")}
                        for o in (data.get("outputs") or [])
                        if isinstance(o, dict)
                    ],
                    "param_shas": param_rows,
                    "params_written": written_rows,
                }
                if meta.get("hodo_group") is not None:
                    row["hodo_group"] = meta["hodo_group"]
                if meta.get("hodo_group_scope") is not None:
                    row["hodo_group_scope"] = meta["hodo_group_scope"]
                if dcgeo_scope is not None:
                    row["dcgeo_scope"] = dcgeo_scope
                by_key[key] = row
    req = set(required_keys or ())
    rows: list[dict[str, Any]] = []
    for key in sorted(by_key):
        row = dict(by_key[key])
        row["required"] = key in req
        rows.append(row)
    missing: list[str] = []
    for family, mode, chamber in sorted(req):
        if (family, mode, chamber) not in by_key:
            missing.append(f"qa_manifest:{_qa_key_label(family, mode, chamber)}")
    return rows, missing


#_____________________________________________________________________________
def _qa_correspondence_missing(
    run: int,
    particle: str,
    rows: list[dict[str, Any]],
    params: list[dict[str, Any]],
    decodes: list[dict[str, Any]],
    *,
    final_keys: set[tuple[str, str, str]] | None = None,
    hodo_group_scope: dict[str, Any] | None = None,
) -> list[str]:
    """Sealed for all required rows; token/param vs current only for final rows."""
    missing: list[str] = []
    finals = set(final_keys or ())
    decode_by_key = {str(d.get("key")): d for d in decodes}
    param_by_name = {str(p.get("name")): p for p in params if p.get("name")}
    for row in rows:
        family = str(row.get("family") or "")
        mode = str(row.get("mode") or "")
        chamber = str(row.get("chamber") or "")
        key = (family, mode, chamber)
        is_final = key in finals
        row["final"] = bool(is_final)
        if not row.get("required"):
            row["checks_ok"] = True
            row["sealed"] = []
            continue
        label = _qa_key_label(family, mode, chamber)
        man_name = row.get("manifest")
        man_path = qa_session.manifest_dir(int(run)) / str(man_name)
        try:
            data = qa_session.load_manifest(man_path)
        except (OSError, ValueError, TypeError):
            missing.append(f"qa_manifest:{label}")
            row["checks_ok"] = False
            row["sealed"] = []
            continue
        ok, _msg, sealed_paths = qa_session.resolve_sealed_outputs(
            data, run=int(run), mode=mode, particle=particle,
        )
        if not ok:
            missing.append(f"qa_sealed:{label}")
            row["checks_ok"] = False
            row["sealed"] = []
            continue
        row["sealed"] = [
            {
                "name": p.name,
                "path": str(p),
                "sha": qa_session.file_sha256(p),
                "exec_id": data.get("exec_id"),
            }
            for p in sealed_paths
        ]
        if not is_final:
            # History QA: sealed integrity only (stage decode/param may differ).
            row["checks_ok"] = True
            continue
        tok = data.get("input_token")
        if not tok:
            missing.append(f"qa_input:{label}")
            row["checks_ok"] = False
            continue
        dec_key = _decode_key_for_qa(family, chamber)
        dec = decode_by_key.get(dec_key) if dec_key else None
        if dec is None or dec.get("token") != tok:
            missing.append(f"qa_input:{label}")
            row["checks_ok"] = False
            continue
        if family == "hodo" and hodo_group_scope is not None:
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            if (meta.get("hodo_group") != hodo_group_scope["name"]
                    or meta.get("hodo_group_scope") != hodo_group_scope):
                missing.append(f"qa_group_scope:{label}")
                row["checks_ok"] = False
                continue
        snaps = _param_snapshots_from_manifest(data)
        if not snaps:
            missing.append(f"qa_param:{label}")
            row["checks_ok"] = False
            continue
        param_bad = False
        for name, snap in snaps.items():
            cur = param_by_name.get(name)
            if (
                family == "dc" and mode in ("resi", "reso")
                and name.startswith("DCGeomParam_") and cur is not None
            ):
                scope = cur.get("scope")
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                declared = meta.get("dcgeo_scope") or {}
                qa_chamber = {"bcin": "BcIn", "bcout": "BcOut"}.get(chamber)
                if scope is None and declared.get("schema") == 1 and qa_chamber:
                    # A coordinator binds the full geometry, while each chamber
                    # QA certifies only that chamber's rows. D5 remains full-file.
                    from . import dcgeo_scope
                    try:
                        scope = dcgeo_scope.for_chamber(cur["path"], qa_chamber)
                    except (OSError, ValueError, KeyError):
                        missing.append(f"qa_param:{label}:{name}")
                        param_bad = True
                        break
                if scope is None:
                    if cur.get("sha") != snap.get("sha"):
                        missing.append(f"qa_param:{label}:{name}")
                        param_bad = True
                        break
                    continue
                observed = (declared.get("chambers", {}).get(scope["chamber"]))
                if observed != {
                    "row_count": scope["row_count"],
                    "sha256": scope["sha256"],
                }:
                    missing.append(f"qa_param:{label}:{name}")
                    param_bad = True
                    break
                continue
            if cur is None or cur.get("sha") != snap.get("sha"):
                missing.append(f"qa_param:{label}:{name}")
                param_bad = True
                break
        if param_bad:
            row["checks_ok"] = False
            continue
        row["checks_ok"] = True
    return missing


#_____________________________________________________________________________
def build_subject(run: int, st: dict[str, Any]) -> dict[str, Any]:
    """Snapshot of the version under final review (plan-gated params/decode/QA)."""
    particle, suffix = particle_suffix(st)
    families = plan_families(st)
    run_i = int(run)
    run_tag = f"run{run_i:05d}"
    req_keys = required_qa_keys(st)
    fin_keys = final_qa_keys(req_keys)
    req_modes = {mode for _fam, mode, _ch in req_keys}

    params: list[dict[str, Any]] = []
    decodes: list[dict[str, Any]] = []
    missing: list[str] = list(plan_coverage_gaps(st))

    hodo_group_config = None
    hodo_group_scope = None
    if "hodo" in families:
        if "t0" in req_modes or "hdprm" in req_modes:
            entry = _param_entry(run_i, "HDPRM", "HodoParam", suffix, key="HDPRM")
            params.append(entry)
            if entry["missing"]:
                missing.append(f"param:{entry['key']}")
        if "hdphc" in req_modes:
            entry = _param_entry(run_i, "HDPHC", "HodoPHCParam", suffix, key="HDPHC")
            params.append(entry)
            if entry["missing"]:
                missing.append(f"param:{entry['key']}")
        from . import hodo_group

        default_hodo_root = Path(config.DATA_DIR) / f"{run_tag}_Hodo.root"
        plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
        hodo_root, hodo_group_config = hodo_group.resolve_plan_representative_input(
            run_i, default_hodo_root, plan.get("steps") or [],
        )
        if hodo_group_config is not None:
            hodo_group_scope = hodo_group.approval_scope(hodo_group_config)
        dec = _decode_entry(hodo_root, "Hodo")
        decodes.append(dec)
        if dec["missing"]:
            missing.append("decode:Hodo")

    if "dc" in families:
        if "t0" in req_modes:
            entry = _param_entry(run_i, "DCTDC", "DCTdcParam", suffix, key="DCTDC")
            params.append(entry)
            if entry["missing"]:
                missing.append(f"param:{entry['key']}")
        if "drift" in req_modes:
            entry = _param_entry(
                run_i, "DCDRFT", "DCDriftParam", suffix, ext=".root", key="DCDRFT",
            )
            params.append(entry)
            if entry["missing"]:
                missing.append(f"param:{entry['key']}")
        if "resi" in req_modes or "reso" in req_modes:
            entry = _param_entry(run_i, "DCGEO", "DCGeomParam", suffix, key="DCGEO")
            chambers = _dc_chambers_from_plan(st) or {"BcOut"}
            if not entry["missing"] and "d5" not in families and len(chambers) == 1:
                from . import dcgeo_scope

                chamber = next(iter(chambers))
                entry["scope"] = dcgeo_scope.for_chamber(entry["path"], chamber)
                entry["sha"] = entry["scope"]["sha256"]
            params.append(entry)
            if entry["missing"]:
                missing.append(f"param:{entry['key']}")
        chambers = _dc_chambers_from_plan(st) or {"BcOut"}
        for chamber in sorted(chambers):
            path = Path(config.DATA_DIR) / f"{run_tag}_{chamber}.root"
            dec = _decode_entry(path, chamber)
            decodes.append(dec)
            if dec["missing"]:
                missing.append(f"decode:{chamber}")

    if "d5" in families:
        geo = _param_entry(run_i, "DCGEO", "DCGeomParam", suffix, key="DCGEO")
        existing_geo = next((row for row in params if row.get("key") == "DCGEO"), None)
        if existing_geo is not None and "scope" in existing_geo:
            existing_geo["sha"] = geo["sha"]
            existing_geo.pop("scope", None)
        if not any(p.get("key") == "DCGEO" for p in params):
            params.append(geo)
            if geo["missing"]:
                missing.append("param:DCGEO")
        d5_normal = (
            Path(config.DECODE_DIR) / run_tag / f"{run_tag}_D5_{suffix}.root"
        )
        d5_ref = (
            Path(config.SCRATCH_DIR) / run_tag
            / f"{run_tag}_D5_{suffix}_bc1reso.root"
        )
        for key, path in (("D5", d5_normal), ("D5_ref", d5_ref)):
            dec = _decode_entry(path, key)
            decodes.append(dec)
            if dec["missing"]:
                missing.append(f"decode:{key}")

    from . import hodo_group
    summary = hodo_group.hdphc_summary_path(run_i, hodo_group_config)
    hdphc_summary_sha = (
        qa_session.file_sha256(summary) if summary.is_file() else None
    )
    if ("hodo", "hdphc", "") in req_keys and hdphc_summary_sha is None:
        missing.append("hdphc_summary")

    qa_manifests, qa_missing = _latest_qa_manifests(
        run_i, particle, families, required_keys=req_keys,
    )
    qa_manifests = [row for row in qa_manifests if row.get("required") is True]
    missing.extend(qa_missing)
    missing.extend(
        _qa_correspondence_missing(
            run_i, particle, qa_manifests, params, decodes,
            final_keys=fin_keys, hodo_group_scope=hodo_group_scope,
        )
    )

    from . import channel_flags
    open_flags = [
        row for row in channel_flags.open_needs_review(run)
        if not row.get("family") or row.get("family") in families
    ]
    subject = {
        "plan": st.get("plan"),
        "steps": latest_step_rows(st.get("steps") or []),
        "hold": st.get("hold") if isinstance(st.get("hold"), dict) else None,
        "unverified": list(st.get("unverified") or []),
        "open_channel_flags": [
            {
                "mode": r.get("mode"),
                "det": r.get("det"),
                "channel": r.get("channel"),
            }
            for r in open_flags
        ],
        "families": sorted(families),
        "particle": particle,
        "suffix": suffix,
        "params": params,
        "decodes": decodes,
        "qa_manifests": qa_manifests,
        "qa_required": [
            {"family": f, "mode": m, "chamber": c}
            for f, m, c in sorted(req_keys)
        ],
        "qa_final": [
            {"family": f, "mode": m, "chamber": c}
            for f, m, c in sorted(fin_keys)
        ],
        "missing": missing,
    }
    if "d5" in families and st.get("d5_review_generation"):
        subject["d5_review_generation"] = str(st["d5_review_generation"])
    if hodo_group_scope is not None:
        subject["hodo_group_scope"] = hodo_group_scope
    if "hodo" in families:
        subject["hdphc_summary_sha"] = hdphc_summary_sha
        subject["hdphc_param_sha"] = _param_sha(
            run_i, "HDPHC", "HodoPHCParam", suffix,
        )
        subject["hdprm_param_sha"] = _param_sha(
            run_i, "HDPRM", "HodoParam", suffix,
        )
    return subject


#_____________________________________________________________________________
def subject_missing(subject: dict[str, Any]) -> list[str]:
    rows = subject.get("missing") or []
    return [str(x) for x in rows]


#_____________________________________________________________________________
def subject_sha(subject: dict[str, Any]) -> str:
    blob = json.dumps(subject, sort_keys=True, separators=(",", ":"))
    return qa_session.sha256_hex(blob, n=16)


#_____________________________________________________________________________
def _approval_comparison_subject(subject: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy metadata outside the explicit approval scope."""
    result = dict(subject)
    rows = result.get("qa_manifests")
    if isinstance(rows, list):
        result["qa_manifests"] = [
            row for row in rows
            if not (isinstance(row, dict) and row.get("required") is False)
        ]
    if "hodo" not in set(result.get("families") or []):
        for key in (
            "hdphc_summary_sha", "hdphc_param_sha", "hdprm_param_sha",
        ):
            result.pop(key, None)
    return _legacy_bcin_scope_comparison(result)


#_____________________________________________________________________________
def _legacy_bcin_scope_comparison(subject: dict[str, Any]) -> dict[str, Any]:
    """Compare the former BcOut selection bug using the pinned BcIn QA evidence."""
    if set(subject.get("families") or []) != {"dc"}:
        return subject
    if _dc_chambers_from_plan(subject) != {"BcIn"}:
        return subject
    finals = {
        (row.get("family"), row.get("mode"), row.get("chamber"))
        for row in subject.get("qa_final") or [] if isinstance(row, dict)
    }
    evidence = [
        row for row in subject.get("qa_manifests") or []
        if isinstance(row, dict) and row.get("required") is True
        and row.get("final") is True and row.get("checks_ok") is True
        and row.get("family") == "dc" and row.get("chamber") == "bcin"
        and row.get("mode") in ("resi", "reso")
        and (row.get("family"), row.get("mode"), row.get("chamber")) in finals
    ]
    if len(evidence) != 1:
        return subject
    qa = evidence[0]
    metadata = qa.get("dcgeo_scope") or {}
    if not isinstance(metadata, dict):
        return subject
    scope = metadata.get("chamber") or {}
    if (not isinstance(scope, dict) or metadata.get("schema") != 1
            or type(scope.get("row_count")) is not int or scope["row_count"] < 1
            or not re.fullmatch(r"[0-9a-f]{64}", str(scope.get("sha256") or ""))):
        return subject
    params = []
    changed = False
    for entry in subject.get("params") or []:
        if not isinstance(entry, dict):
            return subject
        old_scope = entry.get("scope") or {}
        if not isinstance(old_scope, dict):
            return subject
        snapshots = qa.get("params_written") or qa.get("param_shas") or []
        bound = any(
            row.get("name") == entry.get("name") and row.get("sha") == scope["sha256"]
            for row in snapshots if isinstance(row, dict)
        )
        if (entry.get("key") == "DCGEO" and old_scope.get("chamber") == "BcOut"
                and entry.get("sha") == old_scope.get("sha256") and bound):
            entry = dict(entry, sha=scope["sha256"],
                         scope={"chamber": "BcIn", **scope})
            changed = True
        params.append(entry)
    return dict(subject, params=params) if changed else subject


#_____________________________________________________________________________
def approval_subject_matches(
    approval: dict[str, Any], current_subject: dict[str, Any],
) -> bool:
    """Match current or integrity-verified legacy approval content."""
    pinned = str(approval.get("subject_sha") or "")
    if not pinned:
        return False
    if pinned == subject_sha(current_subject):
        return True
    saved = approval.get("subject")
    if not isinstance(saved, dict) or subject_sha(saved) != pinned:
        return False
    return _approval_comparison_subject(saved) == _approval_comparison_subject(current_subject)


#_____________________________________________________________________________
def approval_summary(st: Optional[dict[str, Any]]) -> str:
    if not st:
        return "approval=none"
    status = effective_status(st)
    bits = [f"status={status}"]
    approval = st.get("approval") if isinstance(st.get("approval"), dict) else None
    if approval:
        sha = approval.get("subject_sha") or ""
        bits.append(f"approval.sha={sha[:8]}… via={approval.get('via')!r}")
    elif status == STATUS_AWAITING:
        bits.append("approval=pending")
    else:
        bits.append("approval=none")
    return " ".join(bits)


#_____________________________________________________________________________
def reconcile_stale_approval(run: int) -> bool:
    """Drop approved → awaiting when approval.subject_sha != current subject."""
    path = dispatch_state_path(run)
    if not path.is_file():
        return False
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(st, dict):
        return False
    if effective_status(st) != STATUS_APPROVED:
        return False
    approval = st.get("approval") if isinstance(st.get("approval"), dict) else {}
    current_subject = build_subject(int(run), st)
    if approval_subject_matches(approval, current_subject):
        return False
    return invalidate_approval(int(run), "subject_sha_changed")


#_____________________________________________________________________________
def invalidate_approval(run: int, reason: str) -> bool:
    """If process-complete and approved, drop to awaiting. Return True if changed."""
    from datetime import datetime, timezone

    path = (
        Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
        / "calib_dispatch_state.json"
    )
    if not path.is_file():
        return False
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(st, dict) or not is_process_complete(st):
        return False
    if effective_status(st) != STATUS_APPROVED and not st.get("approval"):
        # Already awaiting (or legacy finished without approval).
        if effective_status(st) == STATUS_FINISHED_LEGACY:
            st["status"] = STATUS_AWAITING
            st["updated_at"] = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            path.write_text(
                json.dumps(st, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )
            return True
        return False
    st["status"] = STATUS_AWAITING
    st["finished"] = True
    st.pop("approval", None)
    st["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    append_approval_journal(run, {
        "event": "invalidate",
        "reason": reason,
    })
    return True


#_____________________________________________________________________________
def awaiting_stage_summary(
    run: int,
    st: dict[str, Any] | None = None,
    *,
    reason_max: int = 80,
) -> str:
    """Human summary: plan, last step/rc, latest substage, check reason."""
    from . import calib_anomaly, calib_progress

    st = st if isinstance(st, dict) else {}
    plan = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    names = []
    for entry in plan.get("steps") or []:
        if isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]))
    plan_s = "[" + ", ".join(names) + "]" if names else "[?]"
    last_step = st.get("step") or "?"
    last_rc = st.get("rc")
    rc_s = str(last_rc) if last_rc is not None else "?"
    bits = [f"plan={plan_s}", f"last={last_step}", f"rc={rc_s}"]
    if st.get("d5_repeat_round"):
        bits.append(f"D5追加反復={int(st['d5_repeat_round'])}回目")
    sub = calib_progress.latest_substage(int(run))
    if isinstance(sub, dict) and sub.get("stage"):
        bits.append(f"stage={sub.get('stage')}")
        if sub.get("rc") is not None and sub.get("rc") != last_rc:
            bits.append(f"stage_rc={sub.get('rc')}")
    reason = calib_anomaly.read_check_reason(int(run))
    if reason:
        clipped = reason if len(reason) <= reason_max else reason[: reason_max - 1] + "…"
        bits.append(f"({clipped})")
    return " ".join(bits)


#_____________________________________________________________________________
def awaiting_lane_stage(run: int, st: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return the lane and final stage labels shown in approval prompts."""
    state = st if isinstance(st, dict) else {}
    step = str(state.get("step") or "")
    opts = state.get("opts") if isinstance(state.get("opts"), dict) else {}
    if not step:
        history = state.get("steps") if isinstance(state.get("steps"), list) else []
        if history and isinstance(history[-1], dict):
            step = str(history[-1].get("step") or "")
            if not opts and isinstance(history[-1].get("opts"), dict):
                opts = history[-1]["opts"]
    if not step:
        plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
        planned_steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
        if planned_steps and isinstance(planned_steps[-1], dict):
            step = str(planned_steps[-1].get("name") or "")
            if not opts and isinstance(planned_steps[-1].get("opts"), dict):
                opts = planned_steps[-1]["opts"]

    lane = str(state.get("lane") or state.get("lane_id") or "").lower()
    if lane not in {"bcin", "bcout", "hodo", "d5"}:
        if step.startswith("hodo"):
            lane = "hodo"
        elif step.startswith("d5"):
            lane = "d5"
        elif step.startswith("dc"):
            lane = "bcin" if opts.get("bcin") else "bcout"
        else:
            lane = "unknown"
    lane_label = {"bcin": "BcIn", "bcout": "BcOut", "hodo": "Hodo", "d5": "D5"}.get(
        lane, "レーン不明",
    )
    return lane_label, stage_title(step, opts) if step else "段階不明"


#_____________________________________________________________________________
def awaiting_title(run: int, st: dict[str, Any] | None = None) -> str:
    lane, stage = awaiting_lane_stage(run, st)
    return f"run{int(run):05d} {lane} {stage}"


#_____________________________________________________________________________
def can_repeat_d5_final(st: dict[str, Any] | None) -> bool:
    """Only a completed D5 alignment review can request another alignment pass."""
    state = st if isinstance(st, dict) else {}
    return (
        effective_status(state) == STATUS_AWAITING
        and is_process_complete(state)
        and str(state.get("step") or "") in _D5_PLAN_STEPS
    )


#_____________________________________________________________________________
def awaiting_action_blocks(
    run: int, sha: str, st: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Block Kit approval controls identify the run, lane, and final stage."""
    run_s = str(int(run))
    scope = awaiting_title(int(run), st)
    detail = awaiting_stage_summary(int(run), st)
    lane_key = {"BcIn": "bcin", "BcOut": "bcout", "Hodo": "hodo", "D5": "d5"}.get(
        awaiting_lane_stage(int(run), st)[0], "",
    )
    step_for_target = str((st or {}).get("step") or "")
    target_opts = dict((st or {}).get("opts") or {})
    if st:
        target_opts["kaon"] = particle_suffix(st)[1] == "K"
    detail += "\n" + parameter_target_summary(lane_key, step_for_target, target_opts)
    repeat_d5 = can_repeat_d5_final(st)
    approve_label = f"{scope} 承認して完了" if repeat_d5 else f"{scope} 承認"
    revoke_label = f"{scope} 承認取消"
    approve_confirm = {
        "title": {"type": "plain_text", "text": f"{scope} を最終承認"},
        "text": {"type": "mrkdwn", "text": f"{scope}について、最後のQAを確認したうえで最終承認しますか？"},
        "confirm": {"type": "plain_text", "text": "最終承認"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    revoke_confirm = {
        "title": {"type": "plain_text", "text": f"{scope} の承認を取消"},
        "text": {"type": "mrkdwn", "text": f"{scope}の最終承認を取り消しますか？"},
        "confirm": {"type": "plain_text", "text": "承認を取消"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"*{scope}｜最終承認待ち*\n"
                    f"{detail}\n"
                    "この対象の較正処理は終了しました。最後のQAを確認してから選んでください。"
                ),
            },
        },
        {
            "type": "actions",
            "block_id": f"calib_awaiting_{run_s}",
            "elements": [
                {
                    "type": "button",
                    "action_id": "calib_approve_run",
                    "text": {"type": "plain_text", "text": approve_label},
                    "style": "primary",
                    "confirm": approve_confirm,
                    # Pin the viewed subject version: run:subject_sha
                    "value": f"{run_s}:{sha}",
                },
                {
                    "type": "button",
                    "action_id": "calib_revoke_run",
                    "text": {"type": "plain_text", "text": revoke_label},
                    "confirm": revoke_confirm,
                    "value": f"{run_s}:{sha}",
                },
            ],
        },
    ]

    if repeat_d5:
        blocks[0]["text"]["text"] += (
            "\n承認して完了するか、現在の定数から位置合わせをもう1回実行するかを選んでください。"
        )
        blocks[1]["elements"][1] = {
            "type": "button",
            "action_id": "calib_d5_again",
            "text": {"type": "plain_text", "text": f"{scope} 再度iter"},
            "value": f"{run_s}:{sha}",
            "confirm": {
                "title": {"type": "plain_text", "text": f"{scope} を再度iter"},
                "text": {"type": "mrkdwn", "text": (
                    "このQAの最終承認は行わず、最後のD5位置合わせを現在の定数から再実行します。"
                    "新しいQAを確認した後、改めて手動で承認してください。"
                )},
                "confirm": {"type": "plain_text", "text": "再度iter"},
                "deny": {"type": "plain_text", "text": "戻る"},
            },
        }
    return blocks


#_____________________________________________________________________________
def stage_title(step: str, opts=None) -> str:
    opts = opts or {}
    labels = {"hodo_hdprm": "Hodo ADC/TDC", "hodo_t0": "Hodo 時間オフセット",
              "hodo_hdphc": "Hodo PHC", "hodo_hdphc_adopt": "PHC 最良ラウンドの採用",
              "dc_t0": "DC TDC窓", "dc_drift": "DC drift補正",
              "dc_ch_resi": "DC residual補正", "dc_resi": "DC residual補正",
              "dc_reso": "DC 分解能補正", "d5_pass": "D5 位置合わせ"}
    title = labels.get(step, step)
    if step == "dc_reso" and opts.get("qa_only"):
        title = "DC 最終QAの再確認（定数更新なし）"
    if opts.get("hdphc_round"):
        title += f" 第{opts['hdphc_round']}ラウンド"
    if step == "d5_pass" and opts.get("pass"):
        title += f" 第{opts['pass']}周回"
    return title


#_____________________________________________________________________________
def gate_context(run: int, step: str, index: int, *, lane="") -> str:
    """Show the stage, matching PDF receipt, and what Proceed will do."""
    from . import calib_lanes
    lane = lane or calib_lanes.active_lane()
    if not lane:
        lane = "hodo" if step.startswith("hodo") else ("d5" if step.startswith("d5") else "")
    directory = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}"
    path = directory / "lanes" / lane / "calib_dispatch_state.json" if lane else directory / "calib_dispatch_state.json"
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}
    matching = state.get("step") == step and state.get("index") == index
    opts = dict(state.get("opts") or {}) if matching else {}
    plan_state = state.get("plan") or {}
    if matching and any(key in plan_state or key in state
                        for key in ("kaon", "calib_particle")):
        opts["kaon"] = particle_suffix(state)[1] == "K"
    lines = [f"*run{run:05d}* [{lane or 'calib'}] *{stage_title(step, opts)}*",
             parameter_target_summary(lane, step, opts)]
    plan = (state.get("plan") or {}).get("steps") or []
    following = plan[index + 1] if matching and index + 1 < len(plan) else None
    if step == "hodo_hdphc":
        from . import hodo_hdphc_rounds
        journal = hodo_hdphc_rounds.load_journal(run)
        progress = hodo_hdphc_rounds.adaptive_progress(
            journal, patience=opts.get("hdphc_patience", 3),
            max_rounds=max((int((item.get("opts") or {}).get("hdphc_round", 0)) for item in plan), default=10) or 10,
        )
        if journal and journal[-1].get("ok") and hodo_hdphc_rounds.width_ok(journal[-1].get("width")):
            completed_round = int(journal[-1]["round"])
            current_round = opts.get("hdphc_round")
            label = ("今回の参考幅" if current_round == completed_round
                     else f"直近完了の第{completed_round}ラウンドの参考幅")
            lines.append(f"{label}（全有効segment）: {journal[-1]['width']:.4f}")
        if progress["comparisons"]:
            latest_comparison = progress["comparisons"][-1]
            lines.append(f"比較対象 {latest_comparison['required_segments']} / "
                         f"欠損 {latest_comparison['missing_segments']} / "
                         f"統計減 {latest_comparison['statistics_decreased']} / "
                         f"範囲外増 {latest_comparison['flow_increased']}")
            if latest_comparison.get("quality"):
                from . import phc_quality
                lines.append("*全体TOFの評価（ns、幅はhalf68）*")
                lines.extend(phc_quality.summary_lines(latest_comparison))
                allowed = len(latest_comparison.get("allowed_flow_changes", []))
                if allowed:
                    lines.append(f"許容内の微小な軸外移動: {allowed}ヒストグラム（総hit数は不変）")
            if latest_comparison.get("warnings"):
                label = "BTOF側: " if latest_comparison.get("primary_group") == "BTOF" else ""
                lines.append(label + "小さな裾・軸外変化あり（中心ピークを主判定、詳細はsummary）")
            if not latest_comparison["comparable"]:
                lines.append("*候補比較: 要確認（自動採用の対象外）*")
                lines.extend("• " + reason for reason in latest_comparison["reasons"][:3])
                lines.append("詳細: hdphc_rounds/summary.txt と comparison.json")
            else:
                lines.append(f"固定したsegmentでの比較幅: {latest_comparison['width']:.4f}")
        if progress["best_round"] is not None:
            lines.append(f"比較可能な候補の最良幅: {progress['best_width']:.4f}（{hodo_hdphc_rounds.round_label(progress['best_round'])}） / 改善なし {progress['without_improvement']}回")
        if progress["finished"]:
            if progress["reason"] == "no_improvement":
                lines.append(
                    f"安定判定: 比較可能な候補で改善なし {progress['without_improvement']}回。"
                    "最良値を採用するか、PHCを1回追加して再判定できます。"
                )
            else:
                lines.append(
                    f"上限 {progress['completed']}回に到達しました。安定条件は未達です。"
                    "QAを確認し、最良値の採用または追加反復を判断してください。"
                )
            if not (isinstance(following, dict) and following.get("name") == "hodo_hdphc"):
                following = {"name": "hodo_hdphc_adopt"}
    if step == "d5_pass" and (directory / "d5_converged.txt").is_file():
        following = None
    if isinstance(following, dict):
        lines.append("次へ進むと: " + stage_title(str(following.get("name") or "?"), following.get("opts")))
    elif matching:
        lines.append("次へ進むと: このレーンの処理を終了し、最終QA確認へ進みます。")
    modes = {"hodo_hdprm": ["hdprm"], "hodo_t0": ["t0"],
             "hodo_hdphc": ["hdphc"], "hodo_hdphc_adopt": ["hdphc"],
             "d5_pass": ["d5_pos_review", "d5_plane_resi_qa"]}.get(step, [])
    if step.startswith("dc_"):
        suffix = "bcin" if lane == "bcin" else "bcout"
        mode = {"dc_ch_resi": "resi", "dc_resi": "resi"}.get(step, step.removeprefix("dc_"))
        modes = [f"dc_{mode}_{suffix}"]
    try:
        posts = json.loads((directory / "slack_thread.json").read_text()).get("posts") or {}
    except (OSError, ValueError):
        posts = {}
    receipts = [post for post in posts.values() if isinstance(post, dict) and post.get("mode") in modes]
    reason = str((state.get("hold") or {}).get("reason") or "")
    if not matching or any(marker in reason for marker in ("stale_input:", "phc_round_missing:", "beam_selection_mismatch:", "phc_input_changed:")):
        receipts = []
    if "qa_delivery_failed:" in reason:
        pinned = re.search(r"\bqa_exec_id=([A-Za-z0-9_]+)", reason)
        receipts = [post for post in receipts if pinned and post.get("exec_id") == pinned[1]]
    for post in receipts:
        result = str(post.get("exec_id") or "").split("_")[-1]
        lines.append(f"対象PDF: `{post.get('pdf', '?')}`" + (f"（結果ID: {result}）" if result else ""))
    return "\n".join(lines)


#_____________________________________________________________________________
def step_can_repeat_resi(step: str, opts: dict[str, Any] | None = None) -> bool:
    """Whether a step can safely offer a residual-only repeat action."""
    step_s = str(step or "")
    step_opts = opts if isinstance(opts, dict) else {}
    if step_s in ("dc_resi", "dc_ch_resi"):
        return True
    return step_s == "dc_chamber" and not step_opts.get("skip_resi")


#_____________________________________________________________________________
def parameter_target_summary(lane: str, step: str, opts=None) -> str:
    """Name the calibration parameter family affected by this stage."""
    lane = str(lane or "").lower()
    suffix = "K" if (opts or {}).get("kaon") else "Pi"
    if lane in ("bcin", "bcout") and step == "dc_reso" and (opts or {}).get("qa_only"):
        chamber = "BLC1" if lane == "bcin" else "BLC2"
        return f"確認対象: DCGEO/DCGeomParam_runXXXXX_{suffix}（{chamber}、定数更新なし）"
    if lane == "hodo":
        target = {
            "hodo_hdprm": f"HDPRM/HodoParam_runXXXXX_{suffix}",
            "hodo_t0": f"HDPRM/HodoParam_runXXXXX_{suffix}（BH2 T0行）",
            "hodo_hdphc": f"HDPHC/HodoPHCParam_runXXXXX_{suffix}",
        }.get(step)
    elif lane in ("bcin", "bcout"):
        chamber = "BLC1" if lane == "bcin" else "BLC2"
        target = {
            "dc_t0": f"DCTDC/DCTdcParam_runXXXXX_{suffix}",
            "dc_drift": f"DCDRFT/DCDriftParam_runXXXXX_{suffix}.root",
            "dc_ch_resi": f"DCGEO/DCGeomParam_runXXXXX_{suffix}（{chamber} Ofs）",
            "dc_resi": f"DCGEO/DCGeomParam_runXXXXX_{suffix}（{chamber} Ofs）",
            "dc_reso": f"DCGEO/DCGeomParam_runXXXXX_{suffix}（{chamber} Res）",
        }.get(step)
    elif lane == "d5":
        target = f"DCGEO/DCGeomParam_runXXXXX_{suffix}（BLC1位置補正）"
    else:
        target = None
    return f"更新対象: {target}" if target else "更新対象: sessionで指定された較正パラメータ"


#_____________________________________________________________________________
def _resendable_qa(run: int, hold_id: str, reason: str, step: str):
    match = re.search(r"\bqa_exec_id=([A-Za-z0-9_]+)", str(reason or ""))
    if not match or not hold_id:
        return None
    from . import qa_delivery
    ok, _message, _state, _lane, bundle = qa_delivery.held_qa_resend(
        int(run), str(hold_id), match[1],
    )
    if not ok or bundle is None:
        return None
    manifest, paths = bundle
    return match[1], manifest, paths


def step_gate_action_blocks(
    run: int, step: str, index: int, hold_id: str = "", opts=None,
    *, lane: str = "",
) -> list[dict[str, Any]]:
    """Block Kit Proceed / Refit / Stop after a successful dispatch step."""
    run_s = str(int(run))
    step_s = str(step or "?")
    hold_s = str(hold_id or "").strip()
    value = f"{run_s}:{hold_s}" if hold_s else run_s
    if step_s == "hodo_hdphc":
        if (opts or {}).get("_hdphc_more_rounds"):
            proceed_text = "もう1回だけ回して再判定"
        else:
            proceed_text = "最良値を採用して次へ"
    else:
        proceed_text = "次へ進む"
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    gate_context(int(run), step_s, int(index), lane=lane)
                    + "\n【確認待ち】更新・評価が完了しました。対象PDFを確認して操作を選んでください。"
                ),
            },
        },
        {
            "type": "actions",
            "block_id": f"calib_step_gate_{run_s}_{int(index)}",
            "elements": [
                {
                    "type": "button",
                    "action_id": "calib_step_proceed",
                    "text": {"type": "plain_text", "text": proceed_text},
                    "style": "primary",
                    "value": value,
                },
                {
                    "type": "button",
                    "action_id": "calib_step_refit",
                    "text": {
                        "type": "plain_text",
                        "text": (
                            "もう一周位置合わせ"
                            if step_s == "d5_pass" else "手直ししてやり直し"
                        ),
                    },
                    "value": value,
                },
                {
                    "type": "button",
                    "action_id": "calib_step_stop",
                    "text": {"type": "plain_text", "text": "一時停止"},
                    "style": "danger",
                    "value": value,
                },
            ],
        },
    ]
    if step_can_repeat_resi(step_s, opts):
        blocks[1]["elements"].insert(2, {
            "type": "button",
            "action_id": "calib_step_resi_again",
            "text": {"type": "plain_text", "text": "resiからもう一回"},
            "value": value,
        })
    if step_s == "hodo_hdphc":
        blocks[1]["elements"].insert(1, {
            "type": "button", "action_id": "calib_phc_finish",
            "text": {"type": "plain_text", "text": "最良値を採用して終了"},
            "value": value,
        })
    if step_s in ("hodo_hdprm", "hodo_t0"):
        blocks.append(mip_web_link_block(int(run), mode="t0" if step_s == "hodo_t0" else "hdprm"))
    return blocks


#_____________________________________________________________________________
def mip_web_link_block(run: int, mode="hdprm") -> dict[str, Any]:
    label = "BH2 T0 offset" if mode == "t0" else "Hodo ADC/TDC（検出器を選択）"
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": (
        f"{label}: <http://localhost:8767/?run={run}&mode={mode}|Webで手直し> · "
        "PCで先に `~/calib.sh` を起動し、このリンクを開いてください"
    )}]}


#_____________________________________________________________________________
def channel_review_context(run: int, mode: str) -> dict[str, Any]:
    """Name the channel review needed before another fit can write parameters."""
    from . import channel_flags
    rows = channel_flags.open_needs_review(run, mode=mode)
    labels = [str(row.get("channel") or row.get("det") or "?") for row in rows]
    label_text = ", ".join(labels[:12])
    if len(labels) > 12:
        label_text += f"（ほか{len(labels) - 12}件）"
    label_text = label_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = ("要確認チャンネル: " + label_text + "\n" if label_text else "")
    text += ("要確認フラグを確認・解除してから再実行してください。"
             "再実行だけではフラグは解除されません。"
             "決定できないチャンネルは、既存値を保持するか手直しするかの判断が必要です。")
    if mode == "hdprm":
        from . import hodo_tuning
        links = []
        for row in rows:
            key = hodo_tuning.review_flag_key(row)
            if not key:
                continue
            detector, _segment, _side, quantity = hodo_tuning.parse_key(key)
            query = f"run={run}&mode=hdprm&detector={detector}&quantity={quantity}&channel={key}"
            links.append(f"<http://localhost:8767/?{query}|{hodo_tuning.label(key)}>")
        if links:
            text += ("\n手直し: " + " · ".join(links[:12])
                     + "\nPCで先に ~/calib.sh を起動してください。"
                       "試fitに成功した条件を仮保存し、Writeで再実行します。新しいQAは改めて承認してください。")
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


#_____________________________________________________________________________
def continue_block_reason(run: int, hold: dict[str, Any]) -> str:
    """Require a completed fit and the matching sealed PDF delivery before Proceed."""
    reason = str(hold.get("reason") or "")
    if "drift_input_invalid:" in reason:
        return "driftの入力が空または無効なため、定数は更新していません。窓・入力補正を確認し、Refitでdecodeから再実行してください。"
    if "write_blocked:" in reason:
        return "パラメータ更新が保留されています。要確認項目を解決して Refit してください。"
    if "phc_round_missing:" in reason:
        return "前ラウンドの更新・幅評価が未完了です。未完了ラウンドから再実行してください。"
    if "phc_input_changed:" in reason or "phc_input_integrity_unavailable:" in reason:
        return "PHCの入力条件を確認できず、今回の更新・幅評価は未実施です。原因を解消して同じラウンドを再実行してください。実設定を変更した場合はPHC系列の再開始が必要です。"
    if "phc_adoption_score_mismatch:" in reason or "phc_no_comparable_candidate:" in reason:
        return "採用後のBTOFの再現、または採用できる候補を確認できません。原因を解消して採用段階を再実行してください。"
    if "phc_no_update:" in reason or "phc_score_invalid:" in reason:
        return "PHC の更新または幅評価が未完了です。設定を確認して Refit してください。"
    if "stale_input:" in reason:
        return "fit 未実行のため続行できません。Refit で decode から再実行してください。"
    if "qa_delivery_failed:" not in reason:
        return ""
    missing = "今回の QA PDF の送信成功を確認できません。--manifest で再送するか Refit してください。"
    match = re.search(r"\bqa_exec_id=([A-Za-z0-9_]+)", reason)
    if match is None:
        return missing
    exec_id = match[1]
    try:
        manifest = qa_session.load_manifest(qa_session.manifest_dir(run) / f"{exec_id}.json")
        if manifest.get("exec_id") != exec_id or manifest.get("run") != int(run):
            return missing
        outputs = manifest.get("outputs") or []
        if not outputs:
            return missing
        from . import slack_notify
        posts = slack_notify.load_state(run).get("posts") or {}
        for output in outputs:
            path = Path(output["path"])
            digest = output["sha"]
            if not digest or qa_session.file_sha256(path) != digest:
                return missing
            if not any(
                isinstance(post, dict) and post.get("exec_id") == exec_id
                and post.get("pdf") == output["name"] and post.get("pdf_sha") == digest
                for post in posts.values()
            ):
                return missing
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return missing
    return ""


#_____________________________________________________________________________
def exit_check_detail(reason: str) -> str:
    """Explain missing QA when the fit stopped before producing its PDF."""
    detail = str(reason or "reason unavailable")[:1200]
    detail = detail.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if "stale_input:" in reason:
        detail += "\n入力が古いため fit 未実行・今回の QA PDF は未生成です。次へ進む操作は無効です。Refit で decode から再実行してください。"
    elif "qa_delivery_failed:" in reason:
        detail += "\n【QA図の投稿失敗】PDFの作成またはSlackへの投稿を再試行しても確認できませんでした。QAを確認できるまでボタンは表示しません。パラメータ更新済みの場合があるため、再送と再計算を区別してください。"
    return detail


#_____________________________________________________________________________
def exit_check_action_blocks(
    run: int, step: str, index: int, hold_id: str = "",
    *, lane: str = "", reason: str = "",
) -> list[dict[str, Any]]:
    """Block Kit review with the reason and explicit meaning of Proceed."""
    run_s = str(int(run))
    step_s = str(step or "?")
    hold_s = str(hold_id or "").strip()
    value = f"{run_s}:{hold_s}" if hold_s else run_s
    lane_label = f"[{lane}] " if lane else ""
    detail = exit_check_detail(reason)
    if step_s == "d5_pass":
        detail += (
            "\nこの周回は要確認として記録したまま次の周回へ進めます。"
            "最後の周回なら最終QAに移ります。承認・収束扱いにはしません。"
        )
    section = {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                gate_context(int(run), step_s, int(index), lane=lane)
                + f"\n【要確認・停止中】\n{detail}"
                + ("\n次へ進む操作はありません。原因を解決して『手直ししてやり直し』を選んでください。"
                   if continue_block_reason(int(run), {"reason": reason}) else "")
            ),
        },
    }
    if "qa_delivery_failed:" in reason:
        resend = _resendable_qa(int(run), hold_s, reason, step_s)
        if not resend:
            return [section]
        exec_id, _manifest, _paths = resend
        scope = f"run{run_s} {lane or 'calib'} {stage_title(step_s)}"
        section["text"]["text"] += (
            "\n封印済みPDFだけを再送します。再decode・fit・パラメータ更新はしません。"
            "届いた後に、次へ進むか手直しする操作を別に表示します。"
        )
        return [section, {
            "type": "actions",
            "block_id": f"calib_qa_resend_{run_s}_{int(index)}",
            "elements": [{
                "type": "button",
                "action_id": "calib_qa_resend",
                "text": {"type": "plain_text", "text": f"{scope[:45]} QA PDF再送"},
                "value": f"{run_s}:{hold_s}:{exec_id}",
                "confirm": {
                    "title": {"type": "plain_text", "text": f"{scope[:70]} QAを再送"},
                    "text": {"type": "mrkdwn", "text": f"結果ID `{exec_id}` の封印済みPDFを再投稿します。較正処理やパラメータは変更しません。"},
                    "confirm": {"type": "plain_text", "text": "PDFだけ再送"},
                    "deny": {"type": "plain_text", "text": "戻る"},
                },
            }],
        }]

    blocks = [
        section,
        {
            "type": "actions",
            "block_id": f"calib_exit_check_{run_s}_{int(index)}",
            "elements": [
                {
                    "type": "button",
                    "action_id": "calib_step_proceed",
                    "text": {"type": "plain_text", "text": (
                        "要確認を残して次へ" if step_s == "d5_pass"
                        else "この段階を省略して次へ"
                    )},
                    "style": "primary",
                    "value": value,
                },
                {
                    "type": "button",
                    "action_id": "calib_step_refit",
                    "text": {"type": "plain_text", "text": (
                        "この周回を再実行" if step_s == "d5_pass"
                        else "手直ししてやり直し"
                    )},
                    "value": value,
                },
                {
                    "type": "button",
                    "action_id": "calib_step_stop",
                    "text": {"type": "plain_text", "text": "一時停止"},
                    "style": "danger",
                    "value": value,
                },
            ],
        },
    ]

    if continue_block_reason(int(run), {"reason": reason}):
        blocks[1]["elements"].pop(0)
    if step_s in ("hodo_hdprm", "hodo_t0"):
        mode = "t0" if step_s == "hodo_t0" else "hdprm"
        if "write_blocked:" in reason and "channel needs_review" in reason:
            blocks.append(channel_review_context(int(run), mode))
        else:
            blocks.append(mip_web_link_block(int(run), mode=mode))
    return blocks


#_____________________________________________________________________________
def _phc_range_ui_active(run: int, reason: str) -> bool:
    """True only when a live PHC ask proposal exists (not a stale reason string)."""
    if not (
        reason.startswith("phc_range_proposal")
        or "phc_range_proposal:" in reason
    ):
        return False
    from . import phc_range_gate

    return phc_range_gate.pending_phc_ask(int(run))


#_____________________________________________________________________________
def notify_exit_check_slack(
    run: int, hold: dict[str, Any] | None,
) -> tuple[bool, str]:
    """Notify EXIT_CHECK hold; skip if PHC range UI already posted."""
    from . import slack_notify

    hold = hold if isinstance(hold, dict) else {}
    reason = str(hold.get("reason") or "")
    if _phc_range_ui_active(int(run), reason):
        # Dedicated Custom / Go already notified; waiter still runs.
        return True, "slack skip: phc_range_proposal already notified"
    step_s = str(hold.get("step") or "?")
    index = hold.get("index")
    index_i = int(index) if isinstance(index, int) else 0
    hold_s = str(hold.get("id") or "").strip()
    lane = str(hold.get("lane") or "")
    lane_label = f"[{lane}] " if lane else ""
    text = (
        f"run{int(run):05d}: EXIT_CHECK after {lane_label}step {step_s}.\n"
        f"{exit_check_detail(reason)}\n"
        f"/calib decide {int(run)} refit"
        + ("" if continue_block_reason(int(run), hold) else "|continue")
    )
    key = f"exit_check:{index_i}:{step_s}"
    key = f"{key}:{hold_s}" if hold_s else f"{key}:noid"
    return slack_notify.try_notify_failure(
        int(run),
        key,
        text,
        blocks=exit_check_action_blocks(
            int(run), step_s, index_i, hold_id=hold_s, lane=lane, reason=reason,
        ),
    )


#_____________________________________________________________________________
def notify_held_slack(
    run: int, hold: dict[str, Any] | None,
) -> tuple[bool, str]:
    """Thread note when dispatch enters held (manual hold, etc.).

    Skips step_gate / exit_check (buttoned notifies) and live phc_range ask.
    """
    from . import slack_notify

    hold = hold if isinstance(hold, dict) else {}
    source = str(hold.get("source") or "hold")
    if source == "step_gate":
        return True, "slack skip: step_gate uses notify_step_gate_slack"
    if source == "exit_check":
        return True, "slack skip: exit_check uses notify_exit_check_slack"
    reason = str(hold.get("reason") or "")
    if _phc_range_ui_active(int(run), reason):
        return True, "slack skip: phc_range_proposal already notified"
    step_s = str(hold.get("step") or "?")
    index = hold.get("index")
    index_s = str(int(index)) if isinstance(index, int) else "?"
    text = (
        f"run{int(run):05d}: held after step {step_s} "
        f"(source={source}, index={index_s}): {reason or '(no reason)'}. "
        f"/calib decide {int(run)} refit|continue "
        f"(in-process waiter continues; else resume)"
    )
    return slack_notify.try_notify_failure(
        int(run),
        f"held:{source}:{index_s}:{step_s}",
        text,
    )


#_____________________________________________________________________________
def notify_stopped_slack(
    run: int, step: str, index: int, rc: int, *, detail: str = "",
) -> tuple[bool, str]:
    """Thread note when a dispatch step stops the chain (non-CHECK failure)."""
    from . import slack_notify

    step_s = str(step or "?")
    extra = f": {detail}" if detail else ""
    text = (
        f"run{int(run):05d}: stopped after step {step_s} "
        f"(index={int(index)}, rc={int(rc)}){extra}. "
        f"/calib resume {int(run)} after fix, or /calib status {int(run)}"
    )
    return slack_notify.try_notify_failure(
        int(run),
        f"stopped:{int(index)}:{step_s}:rc{int(rc)}",
        text,
    )


#_____________________________________________________________________________
def notify_step_gate_slack(
    run: int, step: str, index: int, *, hold_id: str | None = None, opts=None,
) -> tuple[bool, str]:
    """Thread note with next-step Proceed/Refit/Stop buttons."""
    from . import calib_lanes, slack_notify

    step_s = str(step or "?")
    hold_s = str(hold_id or "").strip()
    lane = calib_lanes.active_lane()
    key = f"step_gate:{int(index)}:{step_s}"
    if lane:
        key = f"{key}:{lane}"
    if hold_s:
        key = f"{key}:{hold_s}"
    else:
        # Without hold_id, repeats of the same step/index can be deduped.
        key = f"{key}:noid"
    blocks = step_gate_action_blocks(
        int(run), step_s, int(index), hold_id=hold_s, opts=opts,
        lane=calib_lanes.active_lane(),
    )
    text = blocks[0]["text"]["text"]
    return slack_notify.try_notify_failure(
        int(run),
        key,
        text,
        blocks=blocks,
    )


#_____________________________________________________________________________
def missing_slack_qa_deliveries(
    run: int,
    subject: dict[str, Any],
    *,
    pdf_index: dict[str, Any] | None = None,
) -> list[str]:
    """Return sealed final-QA PDFs not recorded as uploaded to this run thread."""
    from . import final_qa_index, slack_notify

    index = pdf_index or final_qa_index.index_from_subject(int(run), subject)
    expected = index.get("pdfs") or []
    if not expected:
        return ["最終QA PDF（対象ファイルなし）"]

    posts = slack_notify.load_state(int(run)).get("posts") or {}
    missing = []
    for item in expected:
        name = str(item.get("name") or "")
        exec_id = str(item.get("exec_id") or "")
        sha = str(item.get("sha") or "")
        delivered = any(
            isinstance(post, dict)
            and post.get("pdf") == name
            and str(post.get("exec_id") or "") == exec_id
            and str(post.get("pdf_sha") or "") == sha
            for post in posts.values()
        ) if isinstance(posts, dict) else False
        if not delivered:
            missing.append(name or "最終QA PDF（名前なし）")
    return missing


#_____________________________________________________________________________
def ensure_slack_qa_deliveries(
    run: int,
    subject: dict[str, Any],
    *,
    pdf_index: dict[str, Any] | None = None,
) -> list[str]:
    """Retry missing sealed QA uploads, then return any still unconfirmed."""
    from . import final_qa_index

    index = pdf_index or final_qa_index.index_from_subject(int(run), subject)
    missing = missing_slack_qa_deliveries(
        int(run), subject, pdf_index=index,
    )
    if not missing:
        return []

    missing_names = set(missing)
    exec_ids = {
        str(item.get("exec_id") or "")
        for item in index.get("pdfs") or []
        if str(item.get("name") or "") in missing_names
        and item.get("exec_id")
    }
    if not exec_ids:
        return missing

    from . import qa_delivery
    for exec_id in sorted(exec_ids):
        ok, _message, manifest, paths = qa_delivery.manifest_for_resend(
            int(run), exec_id,
        )
        if ok and manifest is not None:
            qa_delivery.post_sealed_qa(int(run), manifest, paths)

    return missing_slack_qa_deliveries(
        int(run), subject, pdf_index=index,
    )


#_____________________________________________________________________________
def notify_awaiting_slack(
    run: int,
    sha: str,
    st: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Short thread note that final approval is needed (with Block Kit buttons)."""
    from . import final_qa_index, slack_notify

    short = (sha or "")[:8]
    missing_delivery = []
    revalidated_pending = False
    if isinstance(st, dict):
        subject = build_subject(int(run), st)
        pdf_index = final_qa_index.index_from_subject(int(run), subject)
        n_pdf = pdf_index.get("n_pdf", 0)
        missing_delivery = ensure_slack_qa_deliveries(
            int(run), subject, pdf_index=pdf_index,
        )
        revalidated_pending = (
            effective_status(st) == STATUS_AWAITING and is_process_complete(st)
            and not subject_missing(subject) and subject_sha(subject) == sha
            and not missing_delivery
        )
    else:
        n_pdf = final_qa_index.index_summary(int(run)).get("n_pdf", 0)
    detail = awaiting_stage_summary(int(run), st)
    scope = awaiting_title(int(run), st)
    key = f"awaiting_final_approval:{short}"
    if missing_delivery:
        text = (
            f"*{scope}｜QA図の投稿失敗・最終承認停止*\n"
            f"{detail}\n"
            f"Slackへの投稿を確認できないPDF: {', '.join(missing_delivery)}。"
            "QA PDFを再送してから承認してください。"
        )
        blocks = None
    else:
        text = (
            f"*{scope}｜最終承認待ち*\n"
            f"{detail}\n"
            f"subject_sha={short}… QA PDF={n_pdf}件。"
            f"/calib approve {int(run)}  (Web: final_approval_web port 8766)"
        )
        blocks = awaiting_action_blocks(int(run), sha, st)
    previous = (slack_notify.load_state(int(run)).get("failures") or {}).get(key)
    previous_text = str(previous.get("text") or "") if isinstance(previous, dict) else ""
    terminal_markers = ("【中止】", "【置き換え済み", "【承認済み", "【停止・再開")
    invalid_markers = ("【状態更新・再実行により無効】", "【状態を照合できず無効】")
    terminal = any(marker in previous_text for marker in terminal_markers)
    invalid = any(marker in previous_text for marker in invalid_markers)
    if terminal or (invalid and not revalidated_pending):
        return True, f"terminal approval post preserved: {key}"
    if previous_text == text:
        if blocks is not None:
            # Re-send identical approval content through the action-aware path.
            # The Slack message may have lost its Block Kit controls.
            return slack_notify.try_notify_failure(
                int(run), key, text, blocks=blocks,
            )
        return True, f"dedup: {key}"
    if isinstance(previous, dict):
        return slack_notify.try_update_failure_message(
            int(run), key, text, blocks=blocks,
        )
    return slack_notify.try_notify_failure(int(run), key, text, blocks=blocks)


#_____________________________________________________________________________
def dispatch_state_path(run: int) -> Path:
    return (
        Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
        / "calib_dispatch_state.json"
    )


#_____________________________________________________________________________
def write_blocked(run: int, mode: str | None = None) -> tuple[bool, str]:
    """True if param writes must be refused due to hold or open channel flags.

    Blocks when status=held or hold_requested. Optional mode also blocks when
    channel_flags has open needs_review for that mode (or any mode if mode is
    None). Missing/unreadable state does not block. awaiting_final_approval /
    approved do not block by themselves.
    """
    path = dispatch_state_path(run)
    if path.is_file():
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            st = None
        if isinstance(st, dict):
            if st.get("hold_requested") is True:
                reason = st.get("hold_reason") or "hold_requested"
                return True, f"hold_requested ({reason})"
            if st.get("status") == "held":
                hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
                reason = hold.get("reason") or "held"
                return True, f"status=held ({reason})"
    from . import channel_flags
    return channel_flags.write_blocked_by_flags(run, mode=mode)
