"""Validate and resend an already sealed calibration QA result."""
from __future__ import annotations

import re
from pathlib import Path

from . import config, d5_qa_slack, dc_qa_slack, hodo_qa_pdf, qa_session, slack_notify


def manifest_for_resend(run: int, exec_id: str, *, step: str = ""):
    """Return a verified manifest and its immutable PDFs for one held stage."""
    exec_id = str(exec_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_]+", exec_id):
        return False, "invalid QA result id", None, []
    path = qa_session.manifest_dir(run) / f"{exec_id}.json"
    try:
        manifest = qa_session.load_manifest(path)
    except (OSError, ValueError, TypeError) as error:
        return False, f"QA manifest unavailable: {type(error).__name__}", None, []
    try:
        manifest_run = int(manifest.get("run", -1))
    except (TypeError, ValueError):
        return False, "QA manifest run/result id mismatch", None, []
    if manifest.get("exec_id") != exec_id or manifest_run != int(run):
        return False, "QA manifest run/result id mismatch", None, []

    meta = manifest.get("meta") or {}
    family = str(meta.get("family") or "")
    mode = str(meta.get("mode") or "")
    expected = {
        "dc_t0": ("dc", "t0"),
        "dc_drift": ("dc", "drift"),
        "dc_resi": ("dc", "resi"),
        "dc_ch_resi": ("dc", "resi"),
        "dc_reso": ("dc", "reso"),
        "hodo_hdprm": ("hodo", "hdprm"),
        "hodo_t0": ("hodo", "t0"),
        "hodo_hdphc": ("hodo", "hdphc"),
    }.get(str(step or ""))
    if expected and (family, mode) != expected:
        return False, "QA manifest does not match the held calibration stage", None, []
    if str(step or "").startswith("d5") and family != "d5":
        return False, "QA manifest does not match the held D5 stage", None, []
    if family not in {"dc", "hodo", "d5"}:
        return False, "unsupported QA manifest family", None, []

    outputs = manifest.get("outputs") or []
    if not outputs or any(
        not isinstance(row, dict)
        or not re.fullmatch(r"[0-9a-f]{16,64}", str(row.get("sha") or ""))
        for row in outputs
    ):
        return False, "QA manifest has no sealed PDF checksum", None, []
    ok, message, paths = qa_session.resolve_sealed_outputs(manifest, run=run)
    if not ok:
        return False, message, None, []
    seal_root = (qa_session.manifest_dir(run) / exec_id).resolve()
    for output, output_path in zip(outputs, paths):
        if output_path.resolve().parent != seal_root or output_path.name != output.get("name"):
            return False, "QA PDF is outside the sealed result directory", None, []
    return True, "ok", manifest, paths


def post_sealed_qa(run: int, manifest: dict, paths: list[Path]):
    """Post only the PDFs in the verified manifest; never rerun fit/decode."""
    meta = manifest.get("meta") or {}
    family = meta.get("family")
    mode = str(meta.get("mode") or "")
    kaon = meta.get("particle") == "kaon"
    if family == "dc":
        return dc_qa_slack.post_dc_qa(
            run, mode, kaon=kaon, bcin=bool(meta.get("bcin")),
            all_chambers=bool(meta.get("all")), manifest=manifest, pdf_paths=paths,
        )
    if family == "hodo":
        if mode not in hodo_qa_pdf.MERGE_MODES or len(paths) != 1:
            return False, "grouped Hodo resend expects one merged QA PDF"
        return slack_notify.post_hodo_qa(
            run, mode, kaon=kaon, ftof=bool(meta.get("ftof")),
            pdf_path=paths[0], manifest=manifest,
        )
    if family == "d5":
        if mode not in d5_qa_slack.KINDS or len(paths) != 1:
            return False, "D5 resend expects one sealed stage QA PDF"
        return d5_qa_slack.post_d5_qa(
            run, mode, kaon=kaon, manifest=manifest, pdf_path=paths[0],
        )
    return False, "unsupported QA manifest family"


def held_qa_resend(run: int, hold_id: str, exec_id: str):
    """Validate the live held lane before posting its exact QA result again."""
    import json

    base = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
    for path in [base / "calib_dispatch_state.json", *sorted((base / "lanes").glob("*/calib_dispatch_state.json"))]:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        hold = state.get("hold") if isinstance(state.get("hold"), dict) else {}
        if state.get("status") != "held" or str(hold.get("id") or "") != str(hold_id):
            continue
        if f"qa_exec_id={exec_id}" not in str(hold.get("reason") or ""):
            return False, "QA result does not match the active hold", None, None, None
        ok, message, manifest, paths = manifest_for_resend(run, exec_id, step=str(hold.get("step") or ""))
        if not ok:
            return False, message, None, None, None
        lane = str(hold.get("lane") or (path.parent.name if path.parent.name != base.name else ""))
        return True, "ok", state, lane, (manifest, paths)
    return False, "the calibration hold has changed; use the latest review message", None, None, None
