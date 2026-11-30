"""Explicit reuse of approved DC/D5 parameters, with verifiable target configs."""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import Path

import yaml
from . import calib_approval, calib_runlist, config, input_check, qa_session
from .calib_state_io import write_json
from .dcgeo_calibration_lock import lock_runs

LANES = ("bcin", "bcout", "d5")


def record_path(run):
    return Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "calibration_reference.json"


def _validate(document, run):
    if not isinstance(document, dict) or document.get("schema") != 1:
        raise ValueError("invalid calibration reference schema")
    if type(document.get("run")) is not int or document["run"] < 1 or document["run"] != int(run):
        raise ValueError("reference target run mismatch")
    source = document.get("source_run")
    if type(source) is not int or source < 1 or source == run:
        raise ValueError("invalid calibration reference source")
    if document.get("lanes") != list(LANES):
        raise ValueError("reference requires BcIn, BcOut and D5 together")
    if document.get("particle") not in ("kaon", "pion"):
        raise ValueError("invalid reference particle")
    momentum = document.get("momentum")
    if type(momentum) not in (float, int) or not math.isfinite(momentum) or momentum <= 0:
        raise ValueError("invalid reference momentum")
    if document.get("status") not in ("planned", "prepared"):
        raise ValueError("invalid reference status")
    return document


def write_plan(run, source_run, *, particle, momentum):
    run = int(run)
    document = _validate({"schema": 1, "run": run, "source_run": int(source_run),
        "lanes": list(LANES), "particle": particle, "momentum": momentum,
        "status": "planned"}, run)
    path = record_path(run)
    if list((path.parent / "lanes").glob("*/calib_dispatch_state.json")):
        raise ValueError("target has its own calibration lane; do not replace it")
    if path.exists():
        old = _validate(json.loads(path.read_text()), run)
        if any(old[key] != document[key] for key in ("source_run", "particle", "momentum", "lanes")):
            raise ValueError("a different reference plan already exists")
        return old
    write_json(path, document)
    return document


def source_subjects(document):
    """Require current human approvals; never reconcile, approve or resume."""
    source = document["source_run"]
    directory = Path(config.OUTPUT_DIR) / "calib" / f"run{source:05d}" / "lanes"
    for path in directory.glob("*/calib_dispatch_state.json"):
        state = json.loads(path.read_text())
        if state.get("status") in ("running", "held"):
            raise ValueError(f"source run{source:05d} has an active or held lane")
    pins = {}
    for lane in LANES:
        path = directory / lane / "calib_dispatch_state.json"
        before = path.read_bytes()
        state = json.loads(before)
        if (state.get("status") != "approved" or not calib_approval.is_process_complete(state)
                or (state.get("approval") or {}).get("via") not in ("slack", "web", "cli")
                or not (state.get("approval") or {}).get("at")):
            raise ValueError(f"run{source:05d} [{lane}] requires manual approval")
        subject = calib_approval.build_subject(source, state)
        if (subject.get("particle") != document["particle"]
                or calib_approval.subject_missing(subject) or subject.get("unverified")
                or subject.get("open_channel_flags") or not subject.get("families")):
            raise ValueError(f"run{source:05d} [{lane}] QA is not current")
        if not calib_approval.approval_subject_matches(state.get("approval") or {}, subject):
            raise ValueError(f"run{source:05d} [{lane}] approval differs from current input")
        pin = calib_approval.subject_sha(subject)
        if before != path.read_bytes() or pin != calib_approval.subject_sha(calib_approval.build_subject(source, state)):
            raise ValueError("reference source changed during verification")
        pins[lane] = pin
    return pins


def _artifact(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha": qa_session.file_sha256(path)}


def _conf_for_runlist(path, run):
    document = yaml.safe_load(path.read_text())
    rows = document.get("RUN") or {}
    if len(rows) != 1 or not next(iter(rows)).startswith(f"run{run:05d}_"):
        raise ValueError("reference runlist has an unexpected run scope")
    options = dict(document.get("DEFAULT") or {}, **next(iter(rows.values())))
    workdir = Path(document.get("WORKDIR") or config.ANALYZER_DIR).expanduser()
    path = Path(options["conf"]).expanduser()
    return path if path.is_absolute() else workdir / path



def _configuration_paths(document):
    """Verify live bindings as well as hashes, including complete evidence."""
    run, source = document["run"], document["source_run"]
    suffix = "K" if document["particle"] == "kaon" else "Pi"
    required = set()
    expected = {
        key: Path(config.PARAM_DIR) / key / config.SUB_DIR / name
        for key, name in {
            "DCTDC": f"DCTdcParam_run{source:05d}_{suffix}",
            "DCDRFT": f"DCDriftParam_run{source:05d}_{suffix}.root",
            "DCGEO": f"DCGeomParam_run{source:05d}_{suffix}",
        }.items()
    }
    source_matrix = Path(config.PARAM_DIR) / "TM" / config.SUB_DIR / f"D5TransferMatrix_run{source:05d}"
    target_matrix = source_matrix.with_name(f"D5TransferMatrix_run{run:05d}")
    required.update(path.resolve() for path in (*expected.values(), source_matrix, target_matrix))
    if source_matrix.read_bytes() != target_matrix.read_bytes():
        raise ValueError("reference transfer matrices differ")
    for lane in LANES:
        runlist = Path(config.ANALYZER_DIR) / "runmanager/runlist" / config.SUB_DIR / f"{lane}_run{run:05d}.yml"
        conf = _conf_for_runlist(runlist, run)
        params = input_check.read_conf_params(conf, keys=("DCTDC", "DCDRFT", "DCGEO", "USER", "D5MTX"))
        if any(params.get(key, Path("/missing")).resolve() != value.resolve() for key, value in expected.items()):
            raise ValueError("reference configuration does not use approved source parameters")
        if lane == "d5" and params.get("D5MTX", Path("/missing")).resolve() != target_matrix.resolve():
            raise ValueError("reference D5 configuration changed")
        required.update([runlist.resolve(), conf.resolve()])
        if "USER" not in params:
            raise ValueError("reference configuration lacks UserParam")
        required.add(params["USER"].resolve())
    return required


def prepare(run):
    """Create reference runlists only after approval; retain source parameters."""
    path = record_path(run)
    document = _validate(json.loads(path.read_text()), int(run))
    source = document["source_run"]
    with lock_runs((run, source)):
        target_lanes = path.parent / "lanes"
        if list(target_lanes.glob("*/calib_dispatch_state.json")):
            raise ValueError("target has its own calibration lane; do not replace it")
        pins = source_subjects(document)
        suffix = "K" if document["particle"] == "kaon" else "Pi"
        expected = {
            key: Path(config.PARAM_DIR) / key / config.SUB_DIR / name
            for key, name in {
                "DCTDC": f"DCTdcParam_run{source:05d}_{suffix}",
                "DCDRFT": f"DCDriftParam_run{source:05d}_{suffix}.root",
                "DCGEO": f"DCGeomParam_run{source:05d}_{suffix}",
            }.items()
        }
        artifacts = [_artifact(parameter) for parameter in expected.values()]
        source_matrix = Path(config.PARAM_DIR) / "TM" / config.SUB_DIR / f"D5TransferMatrix_run{source:05d}"
        target_matrix = source_matrix.with_name(f"D5TransferMatrix_run{run:05d}")
        # Never silently replace an existing independently tuned matrix.
        matrix_bytes = source_matrix.read_bytes()
        if target_matrix.exists() and target_matrix.read_bytes() != matrix_bytes:
            raise ValueError("target D5 matrix differs from the approved source")
        if not target_matrix.exists():
            target_matrix.parent.mkdir(parents=True, exist_ok=True)
            with target_matrix.open("xb") as stream:
                stream.write(matrix_bytes)
        artifacts.extend([_artifact(source_matrix), _artifact(target_matrix)])
        for lane in LANES:
            args = {"ref": source}
            if lane == "d5":
                args["mom"] = document["momentum"]
            calib_runlist.run_create_runlist("--"+lane, run,
                suffix if lane == "d5" else suffix+"_resi", **args)
            runlist = Path(config.ANALYZER_DIR) / "runmanager/runlist" / config.SUB_DIR / f"{lane}_run{run:05d}.yml"
            conf = _conf_for_runlist(runlist, run)
            parameters = input_check.read_conf_params(conf, keys=("DCTDC", "DCDRFT", "DCGEO", "USER", "D5MTX"))
            if any(parameters.get(key, Path("/missing")).resolve() != value.resolve()
                   for key, value in expected.items()):
                raise ValueError(f"{lane} fell back to non-reference parameters")
            if lane == "d5" and parameters.get("D5MTX", Path("/missing")).resolve() != target_matrix.resolve():
                raise ValueError("D5 conf does not use the verified target matrix")
            artifacts.extend([_artifact(runlist), _artifact(conf)])
            artifacts.extend(_artifact(parameters[key]) for key in ("USER",) if key in parameters)
        if target_matrix.read_bytes() != matrix_bytes:
            raise ValueError("D5 reference matrix changed during generation")
        if source_subjects(document) != pins:
            raise ValueError("source approval changed while preparing reference configs")
        if any(qa_session.file_sha256(Path(row["path"])) != row["sha"] for row in artifacts):
            raise ValueError("reference inputs changed during configuration")
        if not _configuration_paths(document) <= {Path(row["path"]).resolve() for row in artifacts}:
            raise ValueError("reference configuration evidence is incomplete")
        document.update(status="prepared", source_subjects=pins, artifacts=artifacts)
        from datetime import datetime, timezone
        document["prepared_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_json(path, document)
        return document


def snapshot_lanes(run, folder):
    """Virtual ledger entries distinguish borrowed values from independent fits."""
    path = Path(folder) / "calibration_reference.json"
    if not path.is_file():
        return {}
    try:
        document = _validate(json.loads(path.read_text()), int(run))
    except (OSError, ValueError, TypeError):
        return {lane: {"status": "unknown", "raw_status": "reference",
            "label": "参照設定を読めない・要確認", "approval": "検証不能・要確認",
            "error": "invalid_reference", "process_complete": False}
            for lane in LANES}
    source = document["source_run"]
    prepared = document["status"] == "prepared"
    valid = False
    if prepared:
        try:
            if source_subjects(document) != document.get("source_subjects"):
                raise ValueError("source approval changed")
            artifacts = document.get("artifacts")
            if not artifacts or any(qa_session.file_sha256(Path(row["path"])) != row["sha"] for row in artifacts):
                raise ValueError("reference configuration or parameter changed")
            recorded_paths = {Path(row["path"]).resolve() for row in artifacts}
            if not _configuration_paths(document) <= recorded_paths:
                raise ValueError("reference configuration evidence is incomplete")
            valid = True
        except (OSError, ValueError, KeyError, TypeError):
            pass
    label = (f"承認済み値を参照（run{source:05d}）" if valid else
             f"参照値の版不一致・要確認（run{source:05d}）" if prepared else
             f"参照元の承認・設定待ち（run{source:05d}）")
    return {lane: {"status": "approved" if prepared else "pending", "raw_status": "reference",
        "label": label, "step": lane+"_reference", "particle": document["particle"],
        "approval": "照合済み" if valid else "版不一致・要確認" if prepared else "未承認",
        "process_complete": valid, "completed_at": document.get("prepared_at") if valid else None,
        "updated_at": document.get("prepared_at"), "scope": [lane+"_reference"],
        "reference_run": source, "version": "reference:"+hashlib.sha256(path.read_bytes()).hexdigest()[:16],
        "missing": [] if not prepared or valid else ["reference_inputs"], "unverified": []}
        for lane in LANES}
