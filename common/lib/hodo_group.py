"""Configuration and local state for grouped Hodoscope calibration."""
from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import config
from .calib_state_io import locked_path, write_json


#_____________________________________________________________________________
def group_name(config_path) -> str:
    """Return the group identifier from the caliblist filename."""
    name = Path(config_path).stem
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError(f"invalid Hodo group filename stem: {name!r}")
    return name


#_____________________________________________________________________________
def load_group(config_path) -> dict[str, Any] | None:
    """Read and validate the optional HODO_GROUP block in a caliblist YAML."""
    path = Path(config_path).expanduser()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise ValueError(f"caliblist read failed: {path}: {type(error).__name__}") from error
    if not isinstance(document, dict):
        raise ValueError(f"caliblist root must be a mapping: {path}")
    raw = document.get("HODO_GROUP")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("HODO_GROUP must be a mapping")
    allowed = {"runs", "representative_run", "calib_particle", "hdphc_iter"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError("unknown HODO_GROUP keys: " + ", ".join(sorted(unknown)))

    raw_runs = raw.get("runs")
    if not isinstance(raw_runs, list) or not raw_runs:
        raise ValueError("HODO_GROUP.runs must be a non-empty list")
    if any(type(run) is not int or run < 1 for run in raw_runs):
        raise ValueError("HODO_GROUP.runs must contain positive integer run numbers")
    runs = list(raw_runs)
    if len(runs) != len(set(runs)):
        raise ValueError("HODO_GROUP.runs contains duplicate run numbers")

    representative_run = raw.get("representative_run")
    if type(representative_run) is not int or representative_run not in runs:
        raise ValueError("HODO_GROUP.representative_run must be a member of runs")

    particle = str(raw.get("calib_particle", "")).strip().lower()
    particles = {"pi": "pion", "pion": "pion", "k": "kaon", "kaon": "kaon"}
    if particle not in particles:
        raise ValueError("HODO_GROUP.calib_particle must be pion or kaon")
    hdphc_iter = raw.get("hdphc_iter", 10)
    if type(hdphc_iter) is not int or hdphc_iter < 1:
        raise ValueError("HODO_GROUP.hdphc_iter must be a positive integer")

    return {
        "name": group_name(path),
        "config_path": str(path.resolve()),
        "runs": runs,
        "representative_run": representative_run,
        "calib_particle": particles[particle],
        "hdphc_iter": hdphc_iter,
    }


#_____________________________________________________________________________
def group_for_representative_run(run: int, config_dir=None) -> dict[str, Any] | None:
    """Find the unique configured Hodo group represented by `run`."""
    if config_dir is None:
        config_dir = Path(__file__).resolve().parents[2] / "calibration" / "caliblist"
    config_dir = Path(config_dir)
    matches = []
    for path in sorted(config_dir.glob("*.yml")):
        group = load_group(path)
        if group and group["representative_run"] == int(run):
            matches.append(group)
    if len(matches) > 1:
        names = ", ".join(group["name"] for group in matches)
        raise ValueError(f"run{int(run):05d} represents multiple Hodo groups: {names}")
    return matches[0] if matches else None


#_____________________________________________________________________________
def resolve_representative_input(run: int, default_path, config_dir=None):
    """Return (input ROOT, group) for a representative run or its ordinary file."""
    group = group_for_representative_run(run, config_dir=config_dir)
    if group:
        return input_path(group["name"], group["representative_run"]), group
    return Path(default_path), None


#_____________________________________________________________________________
def group_dir(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
        raise ValueError(f"invalid Hodo group name: {name!r}")
    return Path(config.OUTPUT_DIR) / "calib" / "hodo_groups" / str(name)


#_____________________________________________________________________________
def status_path(name: str) -> Path:
    return group_dir(name) / "status.json"


#_____________________________________________________________________________
def input_path(name: str, representative_run: int) -> Path:
    """Merged Hodo ROOT for the group; large trees stay on the scratch filesystem."""
    return (Path(config.SCRATCH_DIR) / "hodo_groups" / str(name)
            / f"run{int(representative_run):05d}_Hodo.root")


#_____________________________________________________________________________
def merge_inputs(group: dict[str, Any], inputs: list[Path]) -> Path:
    """Merge the member Hodo ROOT files atomically into the group's scratch area."""
    if len(inputs) != len(group["runs"]):
        raise ValueError("one Hodo input is required for every group member")
    paths = [Path(path).resolve() for path in inputs]
    missing = [path for path in paths if not path.is_file() or path.stat().st_size == 0]
    if missing:
        raise FileNotFoundError("missing or empty Hodo inputs: " + ", ".join(map(str, missing)))
    output = input_path(group["name"], group["representative_run"])
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + f".{os.getpid()}.partial")
    try:
        result = subprocess.run(
            ["hadd", "-f", str(partial), *map(str, paths)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0 or not partial.is_file() or partial.stat().st_size == 0:
            message = (result.stderr or result.stdout or "hadd produced no output").strip()
            raise RuntimeError(f"Hodo group merge failed (rc={result.returncode}): {message[-500:]}")
        os.replace(partial, output)
    finally:
        if partial.exists():
            partial.unlink()
    return output


#_____________________________________________________________________________
def slack_state_path(name: str) -> Path:
    return group_dir(name) / "slack_thread.json"


#_____________________________________________________________________________
def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#_____________________________________________________________________________
def load_status(name: str) -> dict[str, Any]:
    path = status_path(name)
    if not path.is_file():
        return {}
    try:
        import json
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


#_____________________________________________________________________________
def save_status(name: str, status: dict[str, Any]) -> bool:
    path = status_path(name)
    try:
        with locked_path(path):
            previous = load_status(name)
            merged = dict(previous)
            merged.update(status)
            merged.setdefault("schema", 1)
            merged["updated_at"] = _utc_now()
            write_json(path, merged)
        return True
    except OSError:
        return False
