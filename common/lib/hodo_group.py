"""Configuration and local state for grouped Hodoscope calibration."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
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
def resolve_plan_representative_input(run: int, default_path, plan_steps):
    """Resolve the Hodo input using the group explicitly named by the plan."""
    group_configs = set()
    hodo_steps = {
        "hodo", "hodo_hdprm", "hodo_t0", "hodo_hdphc",
        "hodo_hdphc_adopt",
    }
    for row in plan_steps or []:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        opts = row.get("opts") if isinstance(row.get("opts"), dict) else {}
        if name in hodo_steps and opts.get("group_config"):
            group_configs.add(str(opts["group_config"]))
    if len(group_configs) > 1:
        raise ValueError(
            "Hodo plan names multiple group configurations: "
            + ", ".join(sorted(group_configs))
        )
    if group_configs:
        group_path = Path(next(iter(group_configs))).expanduser()
        group = load_group(group_path)
        if group is None:
            raise ValueError(f"Hodo group configuration has no HODO_GROUP: {group_path}")
        if int(group["representative_run"]) != int(run):
            raise ValueError(
                f"run{int(run):05d} is not representative of Hodo group "
                f"{group['name']} (representative {group['representative_run']:05d})"
            )
        return input_path(group["name"], group["representative_run"]), group
    return resolve_representative_input(run, default_path)


#_____________________________________________________________________________
def approval_scope(group: dict[str, Any]) -> dict[str, Any]:
    """Stable Hodo group settings that define the approved calibration scope."""
    return {
        "name": str(group["name"]),
        "representative_run": int(group["representative_run"]),
        "runs": [int(run) for run in group["runs"]],
        "calib_particle": str(group["calib_particle"]),
        "hdphc_iter": int(group["hdphc_iter"]),
    }


#_____________________________________________________________________________
def qa_metadata(group: dict[str, Any]) -> dict[str, Any]:
    """Return the group identity attached to every Hodo QA manifest."""
    scope = approval_scope(group)
    return {"hodo_group": scope["name"], "hodo_group_scope": scope}


#_____________________________________________________________________________
def hdphc_summary_path(run: int, group: dict[str, Any] | None = None) -> Path:
    """Return the single authoritative PHC-round summary path."""
    if group is not None:
        return group_dir(group["name"]) / "hdphc_rounds" / "summary.txt"
    return (Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
            / "hdphc_rounds" / "summary.txt")


#_____________________________________________________________________________
def parameter_setup_order(group: dict[str, Any]) -> list[tuple[int, int | None]]:
    """Initialize the representative first, then point members to its params."""
    runs = group["runs"]
    representative = group["representative_run"]
    if representative not in runs:
        raise ValueError("HODO_GROUP.representative_run must be a member of runs")
    return [(representative, None)] + [
        (run, representative) for run in runs if run != representative
    ]


def _copy_user_param_if_missing(source: Path, target: Path) -> bool:
    """Publish a complete per-run UserParam without replacing an existing file."""
    if target.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copy2(source, temporary)
        if target.is_file():
            return False
        os.replace(temporary, target)
        return True
    finally:
        temporary.unlink(missing_ok=True)


#_____________________________________________________________________________
def prepare_group_user_params(group: dict[str, Any]) -> list[Path]:
    """Ensure each group member has its own run-named UserParam file.

    The representative is seeded from the standard example when absent.
    Missing member files are copied from the representative; existing member
    files are preserved. Legacy top-level run files are copied into the
    canonical e72 directory without changing their contents.
    """
    from . import beam_run_condition as brc

    runs = group["runs"]
    representative = int(group["representative_run"])
    if representative not in runs:
        raise ValueError("HODO_GROUP.representative_run must be a member of runs")

    user_dir = config.PARAM_DIR / "USER" / config.SUB_DIR
    template_candidates = (
        config.PARAM_DIR / "USER" / "example" / "UserParam_e72_example",
        config.PARAM_DIR / "USER" / "UserParam_e72_example",
    )

    def canonical_path(run: int) -> Path:
        return user_dir / f"UserParam_run{run:05d}"

    created = []
    representative_path = canonical_path(representative)
    if not representative_path.is_file():
        template = next((path for path in template_candidates if path.is_file()), None)
        if template is None:
            raise FileNotFoundError(
                "UserParam example not found: "
                + ", ".join(str(path) for path in template_candidates)
            )
        legacy = next(
            (path for path in brc.user_param_paths(representative)
             if path.is_file() and path != representative_path),
            None,
        )
        source = legacy or template
        if _copy_user_param_if_missing(source, representative_path):
            created.append(representative_path)

    if not representative_path.is_file():
        raise FileNotFoundError(
            f"representative UserParam was not created: {representative_path}"
        )

    from . import calib_runlist

    representative_windows = calib_runlist.parse_tdc_windows(representative_path)
    required_window_keys = calib_runlist.HODO_TDC_KEYS
    missing_rep_keys = [
        key for key in required_window_keys if key not in representative_windows
    ]
    if missing_rep_keys:
        raise ValueError(
            f"representative UserParam {representative_path} is missing Hodo TDC "
            f"keys: {missing_rep_keys}"
        )

    conflicts = []
    for run in runs:
        run = int(run)
        if run == representative:
            continue
        existing = next(
            (path for path in brc.user_param_paths(run) if path.is_file()),
            None,
        )
        if existing is None:
            continue
        member_windows = calib_runlist.parse_tdc_windows(existing)
        differing_keys = [
            key for key in required_window_keys
            if member_windows.get(key) != representative_windows[key]
        ]
        if differing_keys:
            conflicts.append(
                f"run{run:05d} ({existing.name}): {differing_keys}"
            )
    if conflicts:
        raise ValueError(
            f"existing group member Hodo windows differ from representative "
            f"run{representative:05d}: " + "; ".join(conflicts)
        )

    for run in runs:
        run = int(run)
        if run == representative:
            continue
        target = canonical_path(run)
        if target.is_file():
            continue
        legacy = next(
            (path for path in brc.user_param_paths(run)
             if path.is_file() and path != target),
            None,
        )
        source = legacy or representative_path
        if _copy_user_param_if_missing(source, target):
            created.append(target)
        if not target.is_file():
            raise FileNotFoundError(f"group member UserParam was not created: {target}")

    return created


#_____________________________________________________________________________
def group_for_run(run: int, config_dir=None) -> dict[str, Any] | None:
    """Find the unique Hodo group containing `run`."""
    if config_dir is None:
        config_dir = Path(__file__).resolve().parents[2] / "calibration" / "caliblist"
    matches = []
    for path in sorted(Path(config_dir).glob("*.yml")):
        group = load_group(path)
        if group and int(run) in group["runs"]:
            matches.append(group)
    if len(matches) > 1:
        names = ", ".join(group["name"] for group in matches)
        raise ValueError(f"run{int(run):05d} belongs to multiple Hodo groups: {names}")
    return matches[0] if matches else None


#_____________________________________________________________________________
def group_for_name(name: str, config_dir=None) -> dict[str, Any] | None:
    """Find a Hodo group by its caliblist filename stem."""
    if config_dir is None:
        config_dir = Path(__file__).resolve().parents[2] / "calibration" / "caliblist"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
        raise ValueError(f"invalid Hodo group name: {name!r}")
    path = Path(config_dir) / f"{name}.yml"
    group = load_group(path) if path.is_file() else None
    if group is not None and group["name"] != str(name):
        raise ValueError(f"Hodo group name mismatch in {path}")
    return group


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
