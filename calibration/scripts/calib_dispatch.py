#!/usr/bin/env python3
"""Dispatch Hodo / DC / D5 iterate scripts from one YAML (see wiki Calibration-Automation).

Usage:
  calib_dispatch.py start  <config.yml> [--dry-run]
  calib_dispatch.py status <config.yml>
  calib_dispatch.py stop   <config.yml>
  calib_dispatch.py hold   <config.yml> --reason TEXT
  calib_dispatch.py decide <config.yml> --action refit|continue|resi-again [--note TEXT]
  calib_dispatch.py approve <config.yml> [--note TEXT] [--via cli|slack] [--user-id ID]
  calib_dispatch.py revoke  <config.yml> [--reason TEXT]
  calib_dispatch.py resume <config.yml> [--dry-run]

Steps (coarse / --auto): hodo | dc_resi | dc_chamber | d5_align
  Fine (default gates): hodo_hdprm|hodo_t0|hodo_hdphc|hodo_hdphc_adopt |
    dc_t0|dc_drift|dc_ch_resi|dc_reso | d5_pass
  Optional per-step: allow_skip: true  (continue after EXIT_SKIP)
  auto: true skips Slack step_gate between steps
State: OUTPUT_DIR/calib/runXXXXX/calib_dispatch_state.json
  status=running at step start, stopped on chain halt or stop request,
  held on EXIT_CHECK or manual hold (needs decide before resume),
  awaiting_final_approval when all steps done (not auto-approved),
  approved after human approve.
  stop sets stop_requested; hold sets hold_requested (or immediate held);
  start/resume honor them between steps (no kill).
  resume requires status=stopped (not held / awaiting / approved).
Continue on exit 0; EXIT_SKIP (4) stops unless that step has allow_skip: true.
EXIT_CHECK (3) becomes held (not a silent resume).
Final exit code is runner.worst of executed step codes (so a skip is not erased by a later 0).
Config: unknown top-level / step keys rejected; kaon/force/step flags are YAML bool only.
  Session YAML from calib_session.py is accepted (calib_particle, momentum_*, …).
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import calib_approval, calib_lanes, calib_yaml_io, config, hodo_group, runner  # noqa: E402
from common.lib.calib_state_io import locked_path, write_json  # noqa: E402
import calib_session as cs  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent
KNOWN_STEPS = (
    "hodo", "hodo_hdprm", "hodo_t0", "hodo_hdphc", "hodo_hdphc_adopt",
    "dc_resi", "dc_chamber", "dc_t0", "dc_drift", "dc_ch_resi", "dc_reso",
    "d5_align", "d5_pass",
)
KNOWN_TOP_KEYS = frozenset({
    "run", "kaon", "calib_particle", "force", "max_iter", "steps", "local",
    "auto",
    "target", "momentum_gev_c", "momentum_source",
    "beam_particle", "beam_particle_source", "charge", "charge_source",
    "created_at", "table_updated",
})
SESSION_META_KEYS = (
    "calib_particle", "target", "momentum_gev_c", "momentum_source",
    "beam_particle", "beam_particle_source", "charge", "charge_source",
)
HODO_FINE = frozenset({
    "hodo_hdprm", "hodo_t0", "hodo_hdphc", "hodo_hdphc_adopt",
})
DC_CHAMBER_FINE = frozenset({
    "dc_t0", "dc_drift", "dc_ch_resi", "dc_reso",
})
# Options that apply to a given step (allow_skip is common).
STEP_OPTS = {
    "hodo": frozenset({
        "skip_t0", "skip_hdphc", "ftof", "allow_skip", "hdphc_iter", "hdphc_patience", "adopt",
        "group_config",
    }),
    "hodo_hdprm": frozenset({"ftof", "allow_skip", "group_config"}),
    "hodo_t0": frozenset({"ftof", "allow_skip", "group_config"}),
    "hodo_hdphc": frozenset({"ftof", "allow_skip", "hdphc_round", "hdphc_patience", "group_config"}),
    "hodo_hdphc_adopt": frozenset({"ftof", "allow_skip", "adopt", "group_config"}),
    "dc_resi": frozenset({"bcin", "allow_skip"}),
    "dc_chamber": frozenset({
        "bcin", "allow_skip", "skip_t0", "skip_drift", "skip_resi", "skip_reso",
        "separate",
    }),
    "dc_t0": frozenset({"bcin", "allow_skip", "separate"}),
    "dc_drift": frozenset({"bcin", "allow_skip", "separate"}),
    "dc_ch_resi": frozenset({"bcin", "allow_skip", "separate"}),
    "dc_reso": frozenset({"bcin", "allow_skip", "separate", "qa_only"}),
    "d5_align": frozenset({"allow_skip"}),
    "d5_pass": frozenset({"allow_skip", "pass"}),
}
BOOL_STEP_OPTS = frozenset({
    "bcin", "skip_t0", "skip_hdphc", "skip_drift", "skip_resi", "skip_reso",
    "ftof", "allow_skip", "separate", "qa_only",
})
MAX_ITER_MIN = 1
MAX_ITER_MAX = 100
RUN_MIN = 1
DECIDE_ACTIONS = ("refit", "continue", "resi-again")
STEP_SCRIPT = {
    "hodo": "iterate_hodo_chain.py",
    "hodo_hdprm": "iterate_hodo_chain.py",
    "hodo_t0": "iterate_hodo_chain.py",
    "hodo_hdphc": "iterate_hodo_chain.py",
    "hodo_hdphc_adopt": "iterate_hodo_chain.py",
    "dc_resi": "iterate_dc_resi.py",
    "dc_chamber": "iterate_dc_chamber.py",
    "dc_t0": "iterate_dc_chamber.py",
    "dc_drift": "iterate_dc_chamber.py",
    "dc_ch_resi": "iterate_dc_chamber.py",
    "dc_reso": "iterate_dc_chamber.py",
    "d5_align": "iterate_d5_align.py",
    "d5_pass": "iterate_d5_align.py",
}
HODO_ONLY = {
    "hodo_hdprm": "hdprm",
    "hodo_t0": "t0",
    "hodo_hdphc": "hdphc",
    "hodo_hdphc_adopt": "hdphc-adopt",
}
DC_ONLY = {
    "dc_t0": "t0",
    "dc_drift": "drift",
    "dc_ch_resi": "resi",
    "dc_reso": "reso",
}


#_____________________________________________________________________________
def run_calib_dir(run):
    return config.OUTPUT_DIR / "calib" / f"run{int(run):05d}"


#_____________________________________________________________________________
def lanes_dir(run):
    return run_calib_dir(run) / "lanes"


#_____________________________________________________________________________
def state_path(run, *, lane=None):
    """Dispatch state JSON.

    lane=None → use E72_CALIB_LANE when set, else top-level.
    lane='' → force top-level parent/aggregate state.
    lane='hodo'|… → that lane's state.
    """
    base = run_calib_dir(run)
    if lane is None:
        lane = calib_lanes.active_lane()
    if lane:
        return base / "lanes" / str(lane) / "calib_dispatch_state.json"
    return base / "calib_dispatch_state.json"


#_____________________________________________________________________________
def iter_lane_state_paths(run):
    root = lanes_dir(run)
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/calib_dispatch_state.json") if p.is_file())


#_____________________________________________________________________________
def collect_lane_statuses(run):
    """Map lane -> status from top-level coordinator and per-lane state files.

    Per-lane files win over the coordinator map for the same lane.
    """
    out = {}
    top = read_state_file(state_path(run, lane=""))
    if isinstance(top, dict):
        lanes = top.get("lanes")
        if isinstance(lanes, dict):
            for lane, status in lanes.items():
                out[str(lane)] = str(status)
        # Legacy single-process top state without lanes map.
        if top.get("mode") != "lane_coordinator" and top.get("status"):
            # Infer from plan/step when possible; else leave to lane files.
            pass
    for path in iter_lane_state_paths(run):
        lane = path.parent.name
        st = read_state_file(path)
        if isinstance(st, dict) and st.get("status"):
            out[str(lane)] = str(st.get("status"))
    return out


#_____________________________________________________________________________
def read_state_file(path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        runner.warn(f"state file unreadable: {path} ({exc})")
        return None
    return data if isinstance(data, dict) else None


#_____________________________________________________________________________
def find_state_path_for_hold(run, hold_id):
    """Locate top-level or lane state whose hold.id matches."""
    hold_id = str(hold_id or "").strip()
    if not hold_id:
        return None
    candidates = [state_path(run, lane="")] + iter_lane_state_paths(run)
    for path in candidates:
        st = read_state_file(path)
        if not st or st.get("status") != "held":
            continue
        hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
        if str(hold.get("id") or "") == hold_id:
            return path
    return None


#_____________________________________________________________________________
def broadcast_flag(run, key, value=True, **extra):
    """Set a cooperative flag on top-level and every lane state."""
    paths = [state_path(run, lane="")] + iter_lane_state_paths(run)
    for path in paths:
        with locked_path(path):
            st = read_state_file(path)
            if not st:
                continue
            if calib_approval.is_process_complete(st):
                continue
            st[key] = value
            for ek, ev in extra.items():
                st[ek] = ev
            st["updated_at"] = utc_now()
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json(path, st)


#_____________________________________________________________________________
def hold_journal_path(run):
    return config.OUTPUT_DIR / "calib" / f"run{run:05d}" / "hold_journal.jsonl"


#_____________________________________________________________________________
def progress_path(run):
    from common.lib import calib_progress
    return calib_progress.progress_path(run)


#_____________________________________________________________________________
def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#_____________________________________________________________________________
def require_bool(value, where):
    """Accept only a YAML bool (not a string or int)."""
    if not isinstance(value, bool):
        runner.fail(f"{where}: must be a YAML bool, got {value!r}")
    return value


#_____________________________________________________________________________
def require_int(value, where, lo, hi):
    """Accept an int in [lo, hi] (reject bool; YAML bool is a subclass of int)."""
    if isinstance(value, bool) or not isinstance(value, int):
        runner.fail(f"{where}: must be an int, got {value!r}")
    if value < lo or value > hi:
        runner.fail(f"{where}: must be in [{lo}, {hi}], got {value}")
    return value


#_____________________________________________________________________________
def load_config(path):
    path = Path(path).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        runner.fail(f"config not found: {path}")
    try:
        doc = calib_yaml_io.read_yaml_retry(path, require_mapping=True)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        runner.fail(f"cannot read config YAML: {path}: {exc}")
    if not isinstance(doc, dict):
        runner.fail(f"config must be a mapping: {path}")
    unknown = sorted(set(doc) - KNOWN_TOP_KEYS)
    if unknown:
        runner.fail(f"config unknown key(s): {unknown}")
    if "run" not in doc:
        runner.fail("config missing required key: run")
    run = require_int(doc["run"], "config run", RUN_MIN, 10**9)
    steps = doc.get("steps")
    if not isinstance(steps, list) or not steps:
        runner.fail("config steps must be a non-empty list")
    kaon = False
    calib_particle = None
    if "calib_particle" in doc:
        calib_particle = str(doc["calib_particle"]).lower()
        if calib_particle not in ("pion", "kaon"):
            runner.fail(f"config calib_particle must be pion|kaon, got {doc['calib_particle']!r}")
        kaon = calib_particle == "kaon"
    if "kaon" in doc:
        kaon_flag = require_bool(doc["kaon"], "config kaon")
        if calib_particle is not None and kaon_flag != kaon:
            runner.fail("config kaon disagrees with calib_particle")
        if calib_particle is None:
            kaon = kaon_flag
            calib_particle = "kaon" if kaon else "pion"
    if calib_particle is None:
        calib_particle = "kaon" if kaon else "pion"
    force = False
    if "force" in doc:
        force = require_bool(doc["force"], "config force")
    local = False
    if "local" in doc:
        local = require_bool(doc["local"], "config local")
    auto = False
    if "auto" in doc:
        auto = require_bool(doc["auto"], "config auto")
    max_iter = 10
    if "max_iter" in doc:
        max_iter = require_int(doc["max_iter"], "config max_iter", MAX_ITER_MIN, MAX_ITER_MAX)
    meta = {key: doc.get(key) for key in SESSION_META_KEYS if key in doc}
    meta["calib_particle"] = calib_particle
    return path, {
        "run": run,
        "kaon": kaon,
        "force": force,
        "local": local,
        "auto": auto,
        "max_iter": max_iter,
        "steps": steps,
        "session": meta,
        "momentum_gev_c": doc.get("momentum_gev_c"),
    }


#_____________________________________________________________________________
def normalize_step(raw, index):
    """Return (name, opts dict) for a YAML step entry."""
    if isinstance(raw, str):
        name, opts = raw, {}
    elif isinstance(raw, dict) and len(raw) == 1:
        name, opts = next(iter(raw.items()))
        if opts is None:
            opts = {}
        if not isinstance(opts, dict):
            runner.fail(f"steps[{index}]: options must be a mapping, got {type(opts).__name__}")
    else:
        runner.fail(f"steps[{index}]: expected string or single-key mapping, got {raw!r}")
    if name not in KNOWN_STEPS:
        runner.fail(f"steps[{index}]: unknown step {name!r} (known: {', '.join(KNOWN_STEPS)})")
    allowed = STEP_OPTS[name]
    unknown = sorted(set(opts) - allowed)
    if unknown:
        runner.fail(
            f"steps[{index}] ({name}): option(s) not allowed here: {unknown} "
            f"(allowed: {sorted(allowed)})"
        )
    for key, value in opts.items():
        if key in BOOL_STEP_OPTS:
            require_bool(value, f"steps[{index}].{key}")
        if key in ("hdphc_iter", "hdphc_patience"):
            require_int(value, f"steps[{index}].{key}", MAX_ITER_MIN, MAX_ITER_MAX)
        if key in ("hdphc_round", "pass"):
            require_int(value, f"steps[{index}].{key}", MAX_ITER_MIN, MAX_ITER_MAX)
        if key == "adopt":
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                runner.fail(
                    f"steps[{index}].adopt: must be 'auto' or a positive int, got {value!r}"
                )
            if isinstance(value, str) and value != "auto":
                try:
                    value = int(value)
                except ValueError:
                    runner.fail(
                        f"steps[{index}].adopt: must be 'auto' or a positive int, got {value!r}"
                    )
            if isinstance(value, int) and value < 1:
                runner.fail(f"steps[{index}].adopt: round must be >= 1, got {value}")
            opts[key] = value
    if name == "hodo_hdphc" and "hdphc_round" not in opts:
        runner.fail(f"steps[{index}] (hodo_hdphc): hdphc_round is required")
    if name == "d5_pass" and "pass" not in opts:
        runner.fail(f"steps[{index}] (d5_pass): pass is required")
    return name, opts


# Downstream dependencies for unverified cascade (#24 Phase D).
# Keys are logical families; values are families they invalidate when changed.
CASCADE_DEPENDENTS = {
    "hodo": ("dc_chamber", "dc_resi", "d5_align"),
    "dc_chamber": ("d5_align",),
    "dc_resi": ("d5_align",),
    "d5_align": (),
}


#_____________________________________________________________________________
def step_family(name):
    if name in HODO_FINE or name == "hodo":
        return "hodo"
    if name in DC_CHAMBER_FINE or name == "dc_chamber":
        return "dc_chamber"
    if name == "dc_resi":
        return "dc_resi"
    if name in ("d5_align", "d5_pass"):
        return "d5_align"
    if name in CASCADE_DEPENDENTS:
        return name
    return name


#_____________________________________________________________________________
def dependent_indices(cfg_steps, changed_index):
    """Indices after changed_index whose step family depends on the changed step."""
    if changed_index < 0 or changed_index >= len(cfg_steps):
        return []
    changed_name, _ = normalize_step(cfg_steps[changed_index], changed_index)
    deps = set(CASCADE_DEPENDENTS.get(step_family(changed_name), ()))
    if not deps:
        return []
    out = []
    for j in range(changed_index + 1, len(cfg_steps)):
        name, _ = normalize_step(cfg_steps[j], j)
        if step_family(name) in deps:
            out.append(j)
    return out


#_____________________________________________________________________________
def mark_unverified(payload, cfg_steps, changed_index, reason):
    """Add dependent step indices to payload['unverified']."""
    payload = dict(payload)
    cur = set(int(i) for i in (payload.get("unverified") or []) if isinstance(i, int))
    added = dependent_indices(cfg_steps, changed_index)
    cur.update(added)
    payload["unverified"] = sorted(cur)
    if added:
        append_hold_journal(payload.get("run") or 0, {
            "event": "cascade_invalidate",
            "changed_index": changed_index,
            "unverified": added,
            "reason": reason,
            "at": utc_now(),
        })
    return payload


#_____________________________________________________________________________
def clear_unverified_through(payload, completed_index):
    """Drop unverified marks for indices <= completed_index."""
    payload = dict(payload)
    cur = [int(i) for i in (payload.get("unverified") or []) if isinstance(i, int)]
    payload["unverified"] = [i for i in cur if i > completed_index]
    return payload


#_____________________________________________________________________________
def should_continue(rc, opts):
    """True if the dispatch chain should proceed to the next step."""
    if rc == runner.EXIT_OK:
        return True
    if rc == runner.EXIT_SKIP and opts.get("allow_skip") is True:
        return True
    return False


#_____________________________________________________________________________
def d5_converged_path(run):
    return (
        Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
        / "d5_converged.txt"
    )


#_____________________________________________________________________________
def _planned_step(raw, index):
    """Normalize either a YAML step or a serialized plan step."""
    if isinstance(raw, dict) and isinstance(raw.get("name"), str):
        return raw["name"], dict(raw.get("opts") or {})
    return normalize_step(raw, index)


#_____________________________________________________________________________
def hodo_phc_progress(run, opts, steps):
    """Return the adaptive PHC decision for the completed series."""
    from common.lib import hodo_hdphc_rounds

    journal = hodo_hdphc_rounds.load_journal(run)
    max_rounds = max(
        (int(_planned_step(raw, index)[1].get("hdphc_round", 0))
         for index, raw in enumerate(steps)
         if _planned_step(raw, index)[0] == "hodo_hdphc"),
        default=10,
    ) or 10
    return hodo_hdphc_rounds.adaptive_progress(
        journal,
        patience=int((opts or {}).get("hdphc_patience", 3)),
        max_rounds=max_rounds,
    )


#_____________________________________________________________________________
def next_hodo_phc_round(steps, current_round):
    """Return the next planned PHC round, if the plan has one."""
    later_rounds = [
        int(_planned_step(raw, index)[1].get("hdphc_round", 0))
        for index, raw in enumerate(steps)
        if _planned_step(raw, index)[0] == "hodo_hdphc"
        and int(_planned_step(raw, index)[1].get("hdphc_round", 0)) > int(current_round)
    ]
    return min(later_rounds) if later_rounds else None


#_____________________________________________________________________________
def should_gate_after_step(
    run, name, rc, *, has_next, automatic,
    hodo_phc_finished=False, force_hodo_phc_review=False,
):
    """Wait for review after convergence, not after every PHC round."""
    if rc != runner.EXIT_OK or automatic:
        return False
    if name == "d5_pass":
        # The final QA already offers approve/iterate; avoid a second review
        # gate immediately before it. Earlier convergence gates stay intact.
        return has_next and d5_converged_path(run).is_file()
    if name == "hodo_hdphc":
        return has_next and (hodo_phc_finished or force_hodo_phc_review)
    return has_next


#_____________________________________________________________________________
def step_cmd(name, opts, cfg, dry_run):
    run = cfg["run"]
    parts = ["python3", str(SCRIPT_DIR / STEP_SCRIPT[name]), str(run)]

    if name == "dc_resi":
        if opts.get("bcin"):
            parts.append("--bcin")
        else:
            parts.append("--bcout")
        parts += ["--max-iter", str(cfg["max_iter"])]
    elif name == "dc_chamber" or name in DC_CHAMBER_FINE:
        if opts.get("bcin"):
            parts.append("--bcin")
        else:
            parts.append("--bcout")
        parts += ["--max-iter", str(cfg["max_iter"])]
        if opts.get("separate"):
            parts.append("--separate")
        if name == "dc_reso" and opts.get("qa_only"):
            parts.append("--qa-only")
        if name in DC_ONLY:
            parts += ["--only", DC_ONLY[name]]
        else:
            if opts.get("skip_t0"):
                parts.append("--skip-t0")
            if opts.get("skip_drift"):
                parts.append("--skip-drift")
            if opts.get("skip_resi"):
                parts.append("--skip-resi")
            if opts.get("skip_reso"):
                parts.append("--skip-reso")
    elif name in ("d5_align", "d5_pass"):
        parts += ["--max-iter", str(cfg["max_iter"])]
        mom = cfg.get("momentum_gev_c")
        if mom is None and isinstance(cfg.get("session"), dict):
            mom = cfg["session"].get("momentum_gev_c")
        if mom is not None:
            parts += ["--mom", str(mom)]
        if name == "d5_pass":
            parts += ["--only-pass", str(opts["pass"])]
    elif name == "hodo" or name in HODO_FINE:
        if name in HODO_ONLY:
            parts += ["--only", HODO_ONLY[name]]
        if name == "hodo_hdphc" and opts.get("allow_finished_round"):
            parts.append("--allow-finished-round")
        if opts.get("group_config"):
            parts += ["--group-config", str(opts["group_config"])]
        if name == "hodo_hdphc":
            parts += ["--hdphc-round", str(opts["hdphc_round"])]
        if name == "hodo_hdphc_adopt" and "adopt" in opts:
            parts += ["--adopt", str(opts["adopt"])]
        if not opts.get("group_config"):
            if opts.get("skip_t0"):
                parts.append("--skip-t0")
            if opts.get("skip_hdphc"):
                parts.append("--skip-hdphc")
            if "hdphc_iter" in opts:
                parts += ["--hdphc-iter", str(opts["hdphc_iter"])]
            if "adopt" in opts:
                parts += ["--adopt", str(opts["adopt"])]
        if name in ("hodo_hdphc", "hodo_hdphc_adopt"):
            rounds = [
                (normalize_step(raw, index)[1]).get("hdphc_round", 0)
                for index, raw in enumerate(cfg.get("steps") or [])
                if normalize_step(raw, index)[0] == "hodo_hdphc"
            ]
            if rounds:
                parts += ["--hdphc-iter", str(max(rounds))]
        if "hdphc_patience" in opts:
            parts += ["--hdphc-patience", str(opts["hdphc_patience"])]
        if opts.get("ftof"):
            parts.append("--ftof")

    kaon_steps = set(STEP_SCRIPT)
    if cfg["kaon"] and name in kaon_steps:
        parts.append("--kaon")
    if cfg["force"]:
        parts.append("--force")
    if cfg.get("local"):
        parts.append("--local")
    if dry_run:
        parts.append("--dry-run")
    return " ".join(parts)


#_____________________________________________________________________________
def write_state(run, payload, *, lane=None):
    path = state_path(run, lane=lane)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, payload)
    return path


#_____________________________________________________________________________
def read_state(run, *, lane=None):
    return read_state_file(state_path(run, lane=lane))


#_____________________________________________________________________________
def append_hold_journal(run, event):
    path = hold_journal_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(event)
    row["at"] = row.get("at") or utc_now()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


#_____________________________________________________________________________
def append_progress(run, event, *, step=None, index=None, rc=None,
                    status=None, hold_source=None, stage=None):
    """Append one human-readable progress line under results/calib/runXXXXX/."""
    from common.lib import calib_progress
    calib_progress.append_progress(
        run, event,
        step=step, index=index, rc=rc, status=status,
        hold_source=hold_source, stage=stage,
    )


#_____________________________________________________________________________
def note_substage(run, step, stage, *, rc=None, status="done"):
    from common.lib import calib_progress
    calib_progress.note_substage(
        run, step, stage, rc=rc, status=status,
    )


#_____________________________________________________________________________
def read_progress_tail(run, n=8):
    """Return the last n progress rows (dicts). Missing file → []."""
    from common.lib import calib_progress
    return calib_progress.read_progress_tail(run, n=n)


#_____________________________________________________________________________
def reset_progress(run):
    """Truncate progress.jsonl for a fresh start (backup previous if present)."""
    path = progress_path(run)
    if path.is_file():
        bak = path.with_suffix(path.suffix + f".bak.{utc_now().replace(':', '')}")
        try:
            path.replace(bak)
        except OSError:
            path.write_text("", encoding="utf-8")
            return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


#_____________________________________________________________________________
def clear_dispatch_state(run):
    """Remove top-level and lane dispatch states so the next start is fresh."""
    path = state_path(run, lane="")
    if path.is_file():
        path.unlink()
    root = lanes_dir(run)
    if root.is_dir():
        shutil.rmtree(root)
    from common.lib import phc_range_gate

    phc_range_gate.clear_phc_ask_state(int(run))
    return path


#_____________________________________________________________________________
def apply_decide(run, action, note="", hold_id=None, user_id=None):
    """Apply decide without exiting. Returns updated state dict."""
    if action not in DECIDE_ACTIONS:
        runner.fail(f"decide action must be one of {DECIDE_ACTIONS}, got {action!r}")
    path = None
    if hold_id:
        path = find_state_path_for_hold(run, hold_id)
        if path is None:
            runner.fail(
                f"run{run:05d}: no held state for hold_id={hold_id!r}"
            )
        st = read_state_file(path)
    else:
        st = read_state(run)
        if st is None or st.get("status") != "held":
            # Fall back to a unique held lane when top-level is not held.
            held_paths = []
            for cand in iter_lane_state_paths(run):
                cand_st = read_state_file(cand)
                if cand_st and cand_st.get("status") == "held":
                    held_paths.append((cand, cand_st))
            if len(held_paths) == 1:
                path, st = held_paths[0]
            elif len(held_paths) > 1:
                runner.fail(
                    f"run{run:05d}: multiple lanes held; "
                    f"pass hold_id from Slack button"
                )
    path = path or state_path(run)
    with locked_path(path):
        st = read_state_file(path)
        if st is None:
            runner.fail(f"run{run:05d}: not started; cannot decide")
        if st.get("status") != "held":
            runner.fail(
                f"run{run:05d}: status={st.get('status')!r} "
                f"(decide requires status=held)"
            )
        hold = st.get("hold")
        if not isinstance(hold, dict):
            runner.fail(f"run{run:05d}: held state missing hold object")
        if hold_id and str(hold.get("id") or "") != str(hold_id):
            runner.fail(f"run{run:05d}: hold changed before decide")
        owner = calib_lanes.waiter_identity(st, run)
        if owner is not None:
            st["gate_waiter_owner"] = owner
        if st.get("gate_waiter") and calib_lanes.process_status(owner) == "dead":
            st.pop("gate_waiter", None)
            st.pop("gate_waiter_pid", None)
            st.pop("gate_waiter_owner", None)
        if action == "resi-again":
            can_repeat_resi = calib_approval.step_can_repeat_resi(
                hold.get("step"), st.get("opts"),
            )
            if (hold.get("source") != "step_gate"
                    or not st.get("gate_waiter") or not can_repeat_resi):
                runner.fail("resi-again requires an active resi-capable step gate")
        if action == "continue":
            blocked_reason = calib_approval.continue_block_reason(run, hold)
            if blocked_reason:
                runner.fail(f"run{run:05d}: {blocked_reason}")
        if action == "continue" and hold.get("step") == "hodo_hdphc":
            from common.lib import hodo_hdphc_rounds
            round_opts = st.get("opts") or {}
            current_round = int(round_opts.get("hdphc_round", 0))
            plan_steps = ((st.get("plan") or {}).get("steps") or [])
            next_round = next_hodo_phc_round(plan_steps, current_round)
            journal = hodo_hdphc_rounds.load_journal(run)
            forced_review = int(st.get("phc_extra_review_round") or 0) == current_round
            finish_requested = hodo_hdphc_rounds.finish_requested(run, journal)
            if (next_round is not None and not finish_requested
                    and (forced_review or hodo_phc_progress(run, round_opts, plan_steps)["finished"])):
                st["phc_extra_review_round"] = next_round
            elif finish_requested:
                st.pop("phc_extra_review_round", None)
        hold = dict(hold)
        hold["decision"] = action
        hold["decided_at"] = utc_now()
        hold["user_id"] = user_id
        if note:
            hold["note"] = note
        st["hold"] = hold
        st["status"] = "stopped"
        st["hold_requested"] = False
        st["stop_requested"] = False
        st["updated_at"] = utc_now()
        write_json(path, st)
        append_hold_journal(run, {
            "event": "decide",
            "action": action,
            "note": note,
            "source": hold.get("source"),
            "reason": hold.get("reason"),
            "step": hold.get("step"),
            "index": hold.get("index"),
            "rc": hold.get("rc"),
            "at": hold["decided_at"],
            "lane": hold.get("lane") or calib_lanes.active_lane(),
            "hold_id": hold.get("id"),
            "user_id": user_id,
        })
        next_status = (
            "stopped" if action == "stop" or not st.get("gate_waiter")
            else "running"
        )
        sync_hodo_group_status(
            run, st, next_status, exit_code=hold.get("rc"),
        )
        append_progress(
            run, "decide",
            step=hold.get("step"), index=hold.get("index"),
            rc=hold.get("rc"), status="stopped", hold_source=hold.get("source"),
        )
        sync_run_ledger(run, st, lane=hold.get("lane"))
        return st


#_____________________________________________________________________________
def make_hold(source, reason, step, index, rc):
    hold = {
        "source": source,
        "reason": reason,
        "step": step,
        "index": index,
        "rc": rc,
        "at": utc_now(),
        "decision": None,
        "id": secrets.token_hex(8),
    }
    lane = calib_lanes.active_lane()
    if lane:
        hold["lane"] = lane
    return hold


GATE_WAIT_POLL_S = 1.0


#_____________________________________________________________________________
def mark_gate_waiter(run, *, waiting=True):
    """Set or clear in-process step_gate waiter flags on dispatch state."""
    path = state_path(run)
    with locked_path(path):
        st = read_state_file(path)
        if st is None:
            return None
        if waiting:
            st["gate_waiter"] = True
            st["gate_waiter_pid"] = os.getpid()
            st["gate_waiter_owner"] = calib_lanes.process_identity(run)
        else:
            st.pop("gate_waiter", None)
            st.pop("gate_waiter_pid", None)
            st.pop("gate_waiter_owner", None)
        st["updated_at"] = utc_now()
        write_json(path, st)
        return st


#_____________________________________________________________________________
def wait_held_decision(run, hold_id, *, poll_s=None, label="gate"):
    """Block until Slack/CLI decide (or gate-stop) for this hold id.

    Returns 'continue' | 'refit' | 'resi-again' | 'stop'.
    Used for step_gate and exit_check in-process waits.
    """
    if poll_s is None:
        try:
            poll_s = float(os.environ.get("CALIB_GATE_WAIT_POLL_S", GATE_WAIT_POLL_S))
        except (TypeError, ValueError):
            poll_s = GATE_WAIT_POLL_S
        if poll_s <= 0:
            poll_s = GATE_WAIT_POLL_S
    from common.lib import slack_bot_ensure

    ok_bot, bot_msg = slack_bot_ensure.ensure_slack_bot(required=True)
    if not ok_bot:
        runner.fail(f"slack bot required for {label}: {bot_msg}")
    runner.info(bot_msg)
    runner.info(
        f"waiting for Slack Proceed / Refit / Stop (or resi-again when available) "
        f"(hold_id={hold_id}; pid={os.getpid()}; "
        f"cluster bot tmux {slack_bot_ensure.TMUX_SESSION} "
        f"via shared heartbeat)"
    )
    mark_gate_waiter(run, waiting=True)
    try:
        while True:
            time.sleep(poll_s)
            st = read_state(run)
            if st is None:
                continue
            hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
            if hold_id and str(hold.get("id") or "") not in ("", str(hold_id)):
                # Replaced by a newer hold; keep waiting on current id only.
                continue
            decision = hold.get("decision")
            if decision in ("continue", "refit", "resi-again", "stop"):
                return decision
            if st.get("status") == "stopped" and decision in ("continue", "refit"):
                return decision
    finally:
        mark_gate_waiter(run, waiting=False)


#_____________________________________________________________________________
def wait_step_gate_decision(run, hold_id, *, poll_s=None):
    """Alias for wait_held_decision (step_gate label)."""
    return wait_held_decision(
        run, hold_id, poll_s=poll_s, label="step_gate",
    )


#_____________________________________________________________________________
def plan_of(cfg):
    """Normalized execution plan used to gate resume against the YAML."""
    steps = []
    for i, raw in enumerate(cfg["steps"]):
        name, opts = normalize_step(raw, i)
        steps.append({"name": name, "opts": {k: opts[k] for k in sorted(opts)}})
    session = cfg.get("session") or {}
    calib_particle = session.get("calib_particle")
    if calib_particle is None:
        calib_particle = "kaon" if cfg["kaon"] else "pion"
    return {
        "calib_particle": str(calib_particle),
        "force": bool(cfg["force"]),
        "kaon": bool(cfg["kaon"]),
        "local": bool(cfg.get("local")),
        "max_iter": int(cfg["max_iter"]),
        "steps": steps,
    }


#_____________________________________________________________________________
def plan_canonical(plan):
    return json.dumps(plan, sort_keys=True, separators=(",", ":"))


#_____________________________________________________________________________
def plans_match(saved, current):
    if not isinstance(saved, dict) or not isinstance(current, dict):
        return False
    return plan_canonical(saved) == plan_canonical(current)


#_____________________________________________________________________________
def require_resume_plan(cfg, st):
    """Fail before any step if state plan is missing or disagrees with cfg."""
    saved = st.get("plan")
    current = plan_of(cfg)
    if saved is None:
        runner.fail(
            f"run{cfg['run']:05d}: state has no plan fingerprint; "
            f"use start (not resume)"
        )
    if isinstance(saved, dict) and "local" not in saved:
        saved = {**saved, "local": False}
    if plans_match(saved, current):
        return
    bits = []
    if saved.get("calib_particle") != current.get("calib_particle") or (
            saved.get("kaon") != current.get("kaon")):
        bits.append(
            f"particle {saved.get('calib_particle')!r}/{saved.get('kaon')!r} -> "
            f"{current.get('calib_particle')!r}/{current.get('kaon')!r}"
        )
    if saved.get("force") != current.get("force"):
        bits.append(f"force {saved.get('force')!r} -> {current.get('force')!r}")
    if saved.get("local") != current.get("local"):
        bits.append(f"local {saved.get('local')!r} -> {current.get('local')!r}")
    if saved.get("max_iter") != current.get("max_iter"):
        bits.append(f"max_iter {saved.get('max_iter')!r} -> {current.get('max_iter')!r}")
    saved_steps = [e.get("name") for e in (saved.get("steps") or [])]
    cur_steps = [e.get("name") for e in (current.get("steps") or [])]
    if saved.get("steps") != current.get("steps"):
        bits.append(f"steps {saved_steps} -> {cur_steps}")
    detail = "; ".join(bits) if bits else "plan JSON differs"
    runner.fail(
        f"run{cfg['run']:05d}: plan mismatch on resume ({detail}); use start"
    )


#_____________________________________________________________________________
def make_payload(run, index, name, opts, rc, finished, steps_hist, status,
                 stop_requested=False, hold_requested=False, hold=None,
                 hold_reason=None, session=None, plan=None, unverified=None,
                 phc_extra_review_round=None):
    payload = {
        "run": run,
        "index": index,
        "step": name,
        "opts": opts,
        "rc": rc,
        "finished": finished,
        "status": status,
        "stop_requested": bool(stop_requested),
        "hold_requested": bool(hold_requested),
        "steps": steps_hist,
        "updated_at": utc_now(),
    }
    if status == "running":
        payload["worker"] = calib_lanes.process_identity(run)
    if hold is not None:
        payload["hold"] = hold
    if hold_reason is not None:
        payload["hold_reason"] = hold_reason
    if plan is not None:
        payload["plan"] = plan
    if unverified is not None:
        payload["unverified"] = list(unverified)
    if phc_extra_review_round is not None:
        payload["phc_extra_review_round"] = int(phc_extra_review_round)
    if name in ("d5_pass", "d5_align"):
        previous = read_state(run) or {}
        for key in ("d5_review_generation", "d5_repeat_round"):
            if previous.get(key) is not None:
                payload[key] = previous[key]
    if session:
        for key in SESSION_META_KEYS:
            if key in session and session[key] is not None:
                payload[key] = session[key]
    return payload


#_____________________________________________________________________________
def stop_requested(run):
    st = read_state(run)
    return bool(st and st.get("stop_requested"))


#_____________________________________________________________________________
def clear_coordinator_stop_request_for_resume(run):
    """Clear a prior stop only after a stopped coordinator is explicitly resumed."""
    path = state_path(run, lane="")
    with locked_path(path):
        state = read_state_file(path)
        if (
            not state
            or state.get("status") != "stopped"
            or state.get("mode") != "lane_coordinator"
        ):
            runner.fail(
                f"run{int(run):05d}: coordinator state changed before resume"
            )
        state["stop_requested"] = False
        state["updated_at"] = utc_now()
        write_json(path, state)


#_____________________________________________________________________________
def hold_requested(run):
    st = read_state(run)
    return bool(st and st.get("hold_requested"))


#_____________________________________________________________________________
def hold_reason_pending(run):
    st = read_state(run)
    if not st:
        return "manual hold"
    reason = st.get("hold_reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return "manual hold"


#_____________________________________________________________________________
def overall_rc(steps_hist, fallback=runner.EXIT_OK):
    """Worst rc of the latest attempt per step index (resume may keep failed tries)."""
    if not steps_hist:
        return fallback
    by_index = {}
    for entry in steps_hist:
        rc = entry["rc"]
        if rc == runner.EXIT_SKIP and (entry.get("opts") or {}).get("allow_skip") is True:
            rc = runner.EXIT_OK
        by_index[entry["index"]] = rc
    return runner.worst([by_index[i] for i in sorted(by_index)])


#_____________________________________________________________________________
def hold_summary(st):
    """One-line hold summary for status / Slack."""
    if not st:
        return "hold=none"
    bits = [
        f"status={st.get('status')}",
        f"hold_requested={bool(st.get('hold_requested'))}",
    ]
    hold = st.get("hold")
    if isinstance(hold, dict):
        bits.append(
            f"hold.source={hold.get('source')} decision={hold.get('decision')!r} "
            f"reason={hold.get('reason')!r}"
        )
    else:
        bits.append("hold=none")
    return " ".join(bits)


#_____________________________________________________________________________
def sync_run_ledger(run, payload=None, *, lane=None):
    """Publish stable calibration transitions to the user's run ledger."""
    ledger_script = SCRIPT_DIR / "sync_run_ledger.py"
    target_runs = {int(run)}
    payload = payload if isinstance(payload, dict) else {}
    inferred_lane = None
    if payload.get("step") and isinstance(payload.get("opts"), dict):
        inferred_lane = calib_lanes.lane_of_step(
            {payload["step"]: payload["opts"]},
        )
    active_lane = lane or inferred_lane or calib_lanes.active_lane()
    if active_lane == calib_lanes.LANE_HODO:
        group_config = None
        opts = payload.get("opts")
        if isinstance(opts, dict):
            group_config = opts.get("group_config")
        if not group_config:
            plan = payload.get("plan")
            plan_steps = plan.get("steps") if isinstance(plan, dict) else []
            for row in plan_steps if isinstance(plan_steps, list) else []:
                if not isinstance(row, dict):
                    continue
                row_opts = row.get("opts")
                if isinstance(row_opts, dict):
                    group_config = row_opts.get("group_config")
                else:
                    for step_opts in row.values():
                        if isinstance(step_opts, dict) and step_opts.get("group_config"):
                            group_config = step_opts["group_config"]
                            break
                if group_config:
                    break
        try:
            group = None
            if group_config:
                group_path = Path(group_config)
                if not group_path.is_absolute():
                    group_path = SCRIPT_DIR.parents[1] / group_path
                group = hodo_group.load_group(group_path)
            else:
                group = hodo_group.group_for_representative_run(int(run))
            if group:
                target_runs.update(int(member) for member in group["runs"])
        except (OSError, TypeError, ValueError, KeyError) as error:
            runner.warn(
                f"run{int(run):05d}: cannot expand Hodo group for run-ledger sync: {error}"
            )
            return False

    command = [
        sys.executable, str(ledger_script), "--write", "--runs",
        ",".join(str(member) for member in sorted(target_runs)),
    ]
    try:
        result = subprocess.run(
            command, cwd=str(SCRIPT_DIR.parents[1]),
            capture_output=True, text=True, timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        runner.warn(
            f"run{int(run):05d}: run-ledger sync failed; calibration state is unchanged: "
            f"{type(error).__name__}"
        )
        return False
    if result.returncode != 0:
        detail = ((result.stdout or "") + (result.stderr or "")).strip()
        runner.warn(
            f"run{int(run):05d}: run-ledger sync exited {result.returncode}; "
            f"calibration state is unchanged: {detail[-600:]}"
        )
        return False
    runner.info(
        f"run{int(run):05d}: run ledger synchronized for "
        + ",".join(f"{member:05d}" for member in sorted(target_runs))
    )
    return True


#_____________________________________________________________________________
def sync_hodo_group_status(run, payload, status, exit_code=None):
    """Keep a grouped Hodo ledger aligned with its dispatch lane state."""
    step = str((payload or {}).get("step") or "")
    if step not in HODO_FINE and step != "hodo":
        return True
    opts = (payload or {}).get("opts")
    group_config = opts.get("group_config") if isinstance(opts, dict) else None
    if not group_config:
        return True

    from common.lib import hodo_group
    try:
        group = hodo_group.load_group(group_config)
    except (OSError, TypeError, ValueError) as error:
        runner.warn(
            f"run{int(run):05d}: cannot sync Hodo group status: {error}"
        )
        return False
    if group is None:
        runner.warn(
            f"run{int(run):05d}: group_config has no HODO_GROUP: {group_config}"
        )
        return False

    stage = step.removeprefix("hodo_") if step.startswith("hodo_") else step
    if stage == "hdphc" and isinstance(opts, dict) and opts.get("hdphc_round"):
        stage = f"hdphc_round_{int(opts['hdphc_round'])}"
    update = {
        "name": group["name"],
        "runs": group["runs"],
        "representative_run": group["representative_run"],
        "calib_particle": group["calib_particle"],
        "config_path": group["config_path"],
        "status": str(status),
        "stage": stage,
        "step": step,
        "error": None if status != "failed" else (payload or {}).get("error"),
        "approval": ((payload or {}).get("approval")
                     if status == "approved" else None),
    }
    if exit_code is not None:
        update["exit_code"] = int(exit_code)
    if not hodo_group.save_status(group["name"], update):
        runner.warn(
            f"run{int(run):05d}: failed to write Hodo group status "
            f"for {group['name']}"
        )
        return False
    return True


#_____________________________________________________________________________
def enter_held(run, payload, hold, event_type, cfg_steps=None):
    payload = dict(payload)
    payload["status"] = "held"
    payload["hold"] = hold
    if hold.get("source") in ("step_gate", "exit_check") and payload.get("approval_mode") != "auto":
        payload["gate_waiter"] = True
        payload["gate_waiter_pid"] = os.getpid()
        payload["gate_waiter_owner"] = calib_lanes.process_identity(run)
    elif payload.get("approval_mode") == "auto":
        payload["gate_waiter"] = False
        payload.pop("gate_waiter_pid", None)
        payload.pop("gate_waiter_owner", None)
    payload["hold_requested"] = False
    payload["stop_requested"] = False
    if "hold_reason" in payload:
        del payload["hold_reason"]
    if cfg_steps is not None and isinstance(hold.get("index"), int):
        payload = mark_unverified(
            payload, cfg_steps, hold["index"], hold.get("reason") or event_type,
        )
    payload["updated_at"] = utc_now()
    append_hold_journal(run, {
        "event": event_type,
        "source": hold.get("source"),
        "hold_id": hold.get("id"),
        "lane": hold.get("lane") or calib_lanes.active_lane(),
        "reason": hold.get("reason"),
        "step": hold.get("step"),
        "index": hold.get("index"),
        "rc": hold.get("rc"),
        "at": hold.get("at"),
        "unverified": payload.get("unverified") or [],
    })
    write_state(run, payload)
    sync_hodo_group_status(
        run, payload, "held", exit_code=payload.get("rc"),
    )
    sync_run_ledger(run, payload)
    return payload


#_____________________________________________________________________________
def mark_awaiting_final(run, payload, *, automatic=False):
    """Write process-complete state and notify Slack (best-effort)."""
    payload = dict(payload)
    payload["finished"] = True
    if automatic:
        from common.lib import calib_auto
        payload.update(status="done", approval_mode="auto", updated_at=utc_now())
        payload.pop("approval", None)
        write_state(run, payload)
        sync_hodo_group_status(
            run, payload, "done", exit_code=payload.get("rc"),
        )
        calib_auto.note(run, "process_complete", lane=calib_lanes.active_lane())
        calib_approval.append_approval_journal(run, {"event": "auto_complete", "via": "auto"})
        sync_run_ledger(run, payload)
        runner.info(f"run{run:05d}: automatic processing complete; no approval required")
        return None
    payload["status"] = calib_approval.STATUS_AWAITING
    payload.pop("approval", None)
    payload["updated_at"] = utc_now()
    # Preserve plan/hold/steps already on payload; ensure subject can be built.
    write_state(run, payload)
    sync_hodo_group_status(
        run, payload, "awaiting_final_approval", exit_code=payload.get("rc"),
    )
    st = read_state(run) or payload
    subject = calib_approval.build_subject(run, st)
    sha = calib_approval.subject_sha(subject)
    calib_approval.append_approval_journal(run, {
        "event": "awaiting",
        "subject_sha": sha,
    })
    sync_run_ledger(run, st)
    ok, msg = calib_approval.notify_awaiting_slack(run, sha, st)
    if not ok:
        runner.warn(f"awaiting Slack note failed: {msg}")
    elif not msg.startswith("slack skip:"):
        runner.info(msg)
    detail = calib_approval.awaiting_stage_summary(run, st)
    runner.info(
        f"run{run:05d}: awaiting final QA approval — {detail} "
        f"(subject_sha={sha[:8]}…)"
    )
    return sha


#_____________________________________________________________________________
def do_status(cfg):
    st = read_state(cfg["run"])
    if st is None:
        runner.info(f"run{cfg['run']:05d}: not started (no {state_path(cfg['run'])})")
        sys.exit(runner.EXIT_OK)
    if calib_approval.reconcile_stale_approval(cfg["run"]):
        st = read_state(cfg["run"]) or st
    mom = st.get("momentum_gev_c")
    mom_src = st.get("momentum_source")
    eff = calib_approval.effective_status(st)
    runner.info(
        f"run{cfg['run']:05d}: last step[{st.get('index')}]={st.get('step')} "
        f"rc={st.get('rc')} status={st.get('status')} effective={eff} "
        f"finished={st.get('finished')} "
        f"stop_requested={st.get('stop_requested')} "
        f"hold_requested={st.get('hold_requested')} "
        f"{hold_summary(st)} "
        f"{calib_approval.approval_summary(st)} "
        f"calib_particle={st.get('calib_particle')} "
        f"momentum={mom} ({mom_src}) updated_at={st.get('updated_at')}"
    )
    print(json.dumps(st, indent=2, sort_keys=True))
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_stop(cfg, *, lane=None):
    lane = str(lane or "").strip()
    if lane:
        if lane not in calib_lanes.LANE_ORDER:
            runner.fail(f"run{cfg['run']:05d}: unknown lane {lane!r}")
        path = state_path(cfg["run"], lane=lane)
        with locked_path(path):
            st = read_state(cfg["run"], lane=lane)
            if st is None:
                runner.fail(f"run{cfg['run']:05d}: lane [{lane}] not started")
            if st.get("status") == "held":
                hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
                if hold.get("source") not in ("step_gate", "exit_check"):
                    runner.fail(
                        f"run{cfg['run']:05d}: lane [{lane}] is held outside "
                        "a stoppable step gate"
                    )
                hold = dict(hold)
                hold.update({
                    "decision": "stop",
                    "decided_at": utc_now(),
                    "user_id": "ops.py stop",
                })
                st.update({
                    "status": "stopped",
                    "hold": hold,
                    "stop_requested": False,
                    "hold_requested": False,
                    "updated_at": utc_now(),
                })
                write_state(cfg["run"], st, lane=lane)
                if lane == calib_lanes.LANE_HODO:
                    sync_hodo_group_status(
                        cfg["run"], st, "stopped", exit_code=st.get("rc"),
                    )
                append_hold_journal(cfg["run"], {
                    "event": "stop_held_lane",
                    "action": "stop",
                    "note": "ops.py stop normalized held lane to stopped",
                    "source": hold.get("source"),
                    "reason": hold.get("reason"),
                    "step": hold.get("step"),
                    "index": hold.get("index"),
                    "rc": hold.get("rc"),
                    "at": hold["decided_at"],
                    "lane": lane,
                    "hold_id": hold.get("id"),
                    "user_id": "ops.py stop",
                })
                stopped_held = True
            elif st.get("status") != "running":
                if lane == calib_lanes.LANE_HODO:
                    sync_hodo_group_status(
                        cfg["run"], st, st.get("status"),
                        exit_code=st.get("rc"),
                    )
                sync_run_ledger(cfg["run"], st, lane=lane)
                runner.warn(
                    f"run{cfg['run']:05d}: lane [{lane}] is {st.get('status')!r}; "
                    "no stop request was needed"
                )
                sys.exit(runner.EXIT_OK)
            else:
                st["stop_requested"] = True
                st["updated_at"] = utc_now()
                write_state(cfg["run"], st, lane=lane)
                stopped_held = False
        previous_lane = os.environ.get(calib_lanes.LANE_ENV)
        os.environ[calib_lanes.LANE_ENV] = lane
        try:
            append_progress(
                cfg["run"], "stopped" if stopped_held else "stop_requested",
                step=st.get("step"), index=st.get("index"), rc=st.get("rc"),
                status="stopped" if stopped_held else "running",
                stage=("held lane normalized to stopped" if stopped_held
                       else "lane-specific stop request"),
            )
        finally:
            if previous_lane is None:
                os.environ.pop(calib_lanes.LANE_ENV, None)
            else:
                os.environ[calib_lanes.LANE_ENV] = previous_lane
        if stopped_held:
            sync_run_ledger(cfg["run"], st, lane=lane)
        runner.info(
            f"run{cfg['run']:05d}: "
            + (f"held lane [{lane}] marked stopped"
               if stopped_held else
               f"stop requested for lane [{lane}] (honored after current step)")
        )
        sys.exit(runner.EXIT_OK)

    st = read_state(cfg["run"], lane="")
    lane_paths = iter_lane_state_paths(cfg["run"])
    if st is None and not lane_paths:
        runner.warn(f"run{cfg['run']:05d}: not started; nothing to stop")
        sys.exit(runner.EXIT_OK)
    if st and calib_approval.is_process_complete(st) and not lane_paths:
        runner.warn(
            f"run{cfg['run']:05d}: process complete "
            f"({calib_approval.effective_status(st)}); stop ignored"
        )
        sys.exit(runner.EXIT_OK)
    broadcast_flag(cfg["run"], "stop_requested", True)
    runner.info(
        f"run{cfg['run']:05d}: stop requested on parent+lanes "
        f"(honored between steps)"
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_hold(cfg, reason):
    reason = (reason or "").strip() or "(unspecified)"
    st = read_state(cfg["run"], lane="")
    lane_paths = iter_lane_state_paths(cfg["run"])
    if st is None and not lane_paths:
        runner.fail(f"run{cfg['run']:05d}: not started; cannot hold")
    if st and calib_approval.is_process_complete(st) and not lane_paths:
        runner.fail(
            f"run{cfg['run']:05d}: process complete "
            f"({calib_approval.effective_status(st)}); cannot hold"
        )
    # Prefer cooperative hold on all running lane/parent states.
    broadcast_flag(cfg["run"], "hold_requested", True, hold_reason=reason)
    runner.info(
        f"run{cfg['run']:05d}: hold requested on parent+lanes "
        f"(honored between steps): {reason}"
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_decide(cfg, action, note, hold_id=None, user_id=None):
    st = apply_decide(
        cfg["run"], action, note=note or "", hold_id=hold_id, user_id=user_id,
    )
    hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
    runner.info(
        f"run{cfg['run']:05d}: decided {action} "
        f"(step={hold.get('step')} index={hold.get('index')}); resume allowed"
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_flag_channel(cfg, family, mode, det, channel, reason):
    from common.lib import channel_flags
    if not mode or not det or not channel:
        runner.fail("flag-channel requires --mode --det --channel")
    if not reason or not str(reason).strip():
        runner.fail("flag-channel requires --reason")
    row = channel_flags.append_flag(
        cfg["run"],
        family=family or "hodo",
        mode=mode,
        det=det,
        channel=channel,
        source="human",
        reason=str(reason).strip(),
        status="needs_review",
    )
    st = read_state(cfg["run"])
    if st is not None and isinstance(st.get("index"), int):
        st = mark_unverified(
            st, cfg["steps"], st["index"], f"flag {mode}/{det}/{channel}",
        )
        st["updated_at"] = utc_now()
        write_state(cfg["run"], st)
    runner.info(
        f"run{cfg['run']:05d}: flagged {row['mode']}/{row['det']}/{row['channel']}"
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_clear_channel(cfg, mode, det, channel, reason):
    from common.lib import channel_flags
    if not mode or not det or not channel:
        runner.fail("clear-channel requires --mode --det --channel")
    row = channel_flags.clear_channel(
        cfg["run"],
        mode=mode,
        det=det,
        channel=channel,
        reason=str(reason or "cleared").strip(),
    )
    runner.info(
        f"run{cfg['run']:05d}: cleared {row['mode']}/{row['det']}/{row['channel']}"
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def resolve_approval_state(run, expected_subject_sha=None):
    """Pick the completed state whose QA subject was presented for approval.

    Returns (state_dict, lane_id) where lane_id='' means top-level. A Slack
    approval carries the subject hash shown in that lane's message; use it to
    select the matching lane even while sibling lanes are still running.
    """
    top = read_state(run, lane="")
    lane_rows = []
    for path in iter_lane_state_paths(run):
        st = read_state_file(path)
        if isinstance(st, dict) and st.get("status"):
            lane_rows.append((path.parent.name, st))

    expected_sha = str(expected_subject_sha or "").strip()
    if expected_sha:
        candidates = ([ ("", top) ] if top else []) + lane_rows
        matches = []
        for lane, state in candidates:
            if not calib_approval.is_process_complete(state):
                continue
            try:
                subject = calib_approval.build_subject(run, state)
                subject_sha = calib_approval.subject_sha(subject)
            except (OSError, ValueError, TypeError, KeyError):
                continue
            approval = state.get("approval") if isinstance(state.get("approval"), dict) else {}
            legacy_match = (
                state.get("status") == calib_approval.STATUS_APPROVED
                and str(approval.get("subject_sha") or "") == expected_sha
                and calib_approval.approval_subject_matches(approval, subject)
            )
            if subject_sha == expected_sha or legacy_match:
                matches.append((state, lane))
        if len(matches) == 1:
            return matches[0]
        return None, ""

    if top and calib_approval.is_process_complete(top):
        return top, ""

    complete_lanes = [
        (name, st) for name, st in lane_rows
        if calib_approval.is_process_complete(st)
    ]
    if len(lane_rows) == 1 and complete_lanes:
        return complete_lanes[0][1], complete_lanes[0][0]
    if top is not None:
        return top, ""
    if len(lane_rows) == 1:
        return lane_rows[0][1], lane_rows[0][0]
    return None, ""


#_____________________________________________________________________________
def apply_d5_again(run, expected_subject_sha, *, user_id=None, resume_cfg=None):
    """Claim one final D5 review for another pass; caller starts only that lane."""
    expected = str(expected_subject_sha or "").strip()
    if not expected:
        runner.fail("d5-again requires the subject_sha from the latest final QA")
    state, lane = resolve_approval_state(run, expected_subject_sha=expected)
    if state is None:
        runner.fail("D5 QA subject changed; use the latest final QA message")
    if lane and lane != "d5":
        runner.fail("d5-again is available only for the D5 final QA")
    path = state_path(run, lane=lane)
    with locked_path(path):
        state = read_state_file(path) or {}
        if not calib_approval.can_repeat_d5_final(state):
            runner.fail("d5-again requires D5 awaiting final approval")
        if lane == "d5" and not calib_lanes.d5_ready(
            collect_lane_statuses(run), {}, automatic=False,
        ):
            runner.fail("D5 iteration requires the current BcOut and BcIn approvals")
        subject = calib_approval.build_subject(run, state)
        if calib_approval.subject_sha(subject) != expected:
            runner.fail("D5 QA subject changed; use the latest final QA message")
        plan_steps = ((state.get("plan") or {}).get("steps") or [])
        index = state.get("index")
        if (not isinstance(index, int) or index != len(plan_steps) - 1
                or index < 0 or not isinstance(plan_steps[index], dict)):
            runner.fail("D5 final QA has no valid final step to repeat")
        row = plan_steps[index]
        if row.get("name") not in ("d5_pass", "d5_align"):
            runner.fail("the final planned step is not D5 alignment")
        if state.get("step") != row.get("name"):
            runner.fail("D5 final QA does not match the saved plan")
        if resume_cfg is not None:
            if int(resume_cfg["run"]) != int(run):
                runner.fail("D5 resume session has a different run number")
            candidate_cfg = cfg_for_lane_resume(resume_cfg, lane)
            require_resume_plan(candidate_cfg, state)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        generation = secrets.token_hex(12)
        archive = path.parent / "d5_repeat_history" / f"{stamp}_{generation}.json"
        write_json(archive, state)
        marker = d5_converged_path(run)
        marker_copy = None
        if marker.is_file():
            marker_copy = archive.with_suffix(".converged.txt")
            shutil.copy2(marker, marker_copy)
            marker.unlink()
        repeat_round = int(state.get("d5_repeat_round") or 0) + 1
        state.update({
            "status": "stopped", "finished": False, "index": index,
            "step": row["name"], "opts": dict(row.get("opts") or {}),
            "rc": runner.EXIT_FAIL, "updated_at": utc_now(),
            "stop_requested": False, "hold_requested": False,
            "d5_review_generation": generation, "d5_repeat_round": repeat_round,
            "d5_repeat_from_subject": expected,
            "d5_repeat_requested_by": user_id,
        })
        state["steps"] = [
            item for item in (state.get("steps") or [])
            if isinstance(item, dict) and isinstance(item.get("index"), int)
            and item["index"] < index
        ]
        state["unverified"] = [
            item for item in (state.get("unverified") or [])
            if isinstance(item, int) and item < index
        ]
        for key in ("hold", "hold_reason", "gate_waiter", "waiter_pid",
                    "gate_waiter_pid", "gate_waiter_owner", "approval", "approval_post"):
            state.pop(key, None)
        try:
            write_state(run, state, lane=lane)
        except BaseException:
            # A failed state transaction must not invalidate the old final QA
            # by removing only its convergence marker.
            if marker_copy is not None and not marker.exists():
                shutil.copy2(marker_copy, marker)
            raise
    calib_approval.append_approval_journal(run, {
        "event": "d5_again", "subject_sha": expected, "lane": lane or None,
        "generation": generation, "round": repeat_round,
        "user_id": user_id, "archive": str(archive), "at": state["updated_at"],
    })
    previous_lane = os.environ.get(calib_lanes.LANE_ENV)
    if lane:
        os.environ[calib_lanes.LANE_ENV] = lane
    try:
        append_progress(
            run, "d5_again", step=state["step"], index=index,
            rc=runner.EXIT_FAIL, status="stopped",
            stage=f"additional iteration {repeat_round}; archive={archive}",
        )
    finally:
        if previous_lane is None:
            os.environ.pop(calib_lanes.LANE_ENV, None)
        else:
            os.environ[calib_lanes.LANE_ENV] = previous_lane
    sync_run_ledger(run, state, lane=lane)
    return state, lane


#_____________________________________________________________________________
def sync_coordinator_completion(run):
    """Mark a lane coordinator done after every participating lane is approved."""
    parent = read_state(run, lane="")
    if not isinstance(parent, dict) or parent.get("mode") != "lane_coordinator":
        return False

    lane_statuses = collect_lane_statuses(run)
    configured_lanes = set((parent.get("lanes") or {}).keys())
    if not configured_lanes:
        return False
    required_statuses = {
        lane: lane_statuses.get(lane) for lane in configured_lanes
    }
    approvals_complete = all(
        status == "approved" for status in required_statuses.values()
    )
    lanes_process_complete = all(
        status in {"approved", "done", "awaiting_final_approval", "finished"}
        for status in required_statuses.values()
    )
    if approvals_complete:
        parent.update(
            status="done", finished=True, rc=runner.EXIT_OK,
            lanes=required_statuses, updated_at=utc_now(),
        )
        parent.pop("approval", None)
        write_state(run, parent, lane="")
        return True
    if lanes_process_complete:
        parent.update(
            status=calib_approval.STATUS_AWAITING, finished=True,
            lanes=required_statuses, updated_at=utc_now(),
        )
        parent.pop("approval", None)
        write_state(run, parent, lane="")
    return False


#_____________________________________________________________________________
def do_approve(cfg, note, via, user_id, expected_subject_sha=None):
    # Serialize the complete check-and-write transaction with D5 repeat and
    # other state operations, including CLI callers outside the Slack ops lock.
    state, lane = resolve_approval_state(
        cfg["run"], expected_subject_sha=expected_subject_sha,
    )
    if state is None:
        return _do_approve_locked(cfg, note, via, user_id, expected_subject_sha)
    with locked_path(state_path(cfg["run"], lane=lane)):
        return _do_approve_locked(cfg, note, via, user_id, expected_subject_sha)


#_____________________________________________________________________________
def _do_approve_locked(cfg, note, via, user_id, expected_subject_sha=None):
    via = via or "cli"
    st, state_lane = resolve_approval_state(
        cfg["run"], expected_subject_sha=expected_subject_sha,
    )
    if st is None:
        if expected_subject_sha:
            runner.fail(
                f"run{cfg['run']:05d}: approval subject changed or no completed lane matches "
                "the viewed approval subject; reload the latest QA message"
            )
        runner.fail(f"run{cfg['run']:05d}: not started; cannot approve")
    if not state_lane and st.get("mode") == "lane_coordinator":
        runner.fail(
            f"run{cfg['run']:05d}: coordinator has no separate final approval; "
            "approve the QA message for each lane"
        )
    steps = (st.get("plan") or {}).get("steps") or []
    raw_steps = [{row["name"]: row.get("opts") or {}} if isinstance(row, dict) and "name" in row else row
                 for row in steps]
    required_lanes = {state_lane} if state_lane else set(calib_lanes.split_steps_by_lane(raw_steps))
    if not required_lanes:
        required_lanes = set((st.get("lanes") or {}).keys())
        inferred = calib_lanes.lane_of_step({st.get("step", "?"): st.get("opts") or {}})
        if inferred:
            required_lanes.add(inferred)
    incomplete = {lane: status for lane, status in collect_lane_statuses(cfg["run"]).items()
                  if lane in required_lanes and not calib_lanes.lane_complete_for_deps(status)}
    if incomplete:
        runner.fail(f"run{cfg['run']:05d}: lane work is not complete: {incomplete}; cannot approve")
    if not calib_approval.is_process_complete(st):
        runner.fail(
            f"run{cfg['run']:05d}: status={st.get('status')!r} "
            f"(approve requires process complete)"
        )
    eff = calib_approval.effective_status(st)
    if eff == calib_approval.STATUS_APPROVED:
        runner.warn(f"run{cfg['run']:05d}: already approved")
        sys.exit(runner.EXIT_OK)
    if eff not in (
        calib_approval.STATUS_AWAITING, calib_approval.STATUS_FINISHED_LEGACY,
    ):
        runner.fail(
            f"run{cfg['run']:05d}: status={eff!r} "
            f"(approve requires awaiting_final_approval)"
        )
    unverified = [
        int(i) for i in (st.get("unverified") or []) if isinstance(i, int)
    ]
    if unverified:
        runner.fail(
            f"run{cfg['run']:05d}: unverified steps remain {unverified}; "
            f"refit/resume dependents before approve"
        )
    from common.lib import channel_flags
    open_flags = []
    if "hodo" in required_lanes:
        open_flags = [
            row for row in channel_flags.open_needs_review(cfg["run"])
            if row.get("family") == "hodo"
        ]
    if open_flags:
        runner.fail(
            f"run{cfg['run']:05d}: {len(open_flags)} channel(s) still "
            f"needs_review; clear-channel before approve"
        )
    subject = calib_approval.build_subject(cfg["run"], st)
    missing = calib_approval.subject_missing(subject)
    if missing:
        runner.fail(
            f"run{cfg['run']:05d}: subject incomplete; "
            f"missing {missing} (finish decode/QA before approve)"
        )
    missing_delivery = calib_approval.missing_slack_qa_deliveries(
        cfg["run"], subject,
    )
    if missing_delivery:
        runner.fail(
            f"run{cfg['run']:05d}: QA PDF upload is not confirmed for "
            f"{missing_delivery}; resend the sealed QA PDF before approval"
        )
    sha = calib_approval.subject_sha(subject)
    expected = (expected_subject_sha or "").strip() or None
    if expected is not None and expected != sha:
        runner.fail(
            f"run{cfg['run']:05d}: subject changed "
            f"(viewed={expected[:8]}… current={sha[:8]}…); "
            f"reload QA and approve again"
        )
    approval = {
        "subject_sha": sha,
        "subject": subject,
        "at": utc_now(),
        "via": via,
    }
    if note:
        approval["note"] = note
    if user_id:
        approval["user_id"] = user_id
    st["approval"] = approval
    st["status"] = calib_approval.STATUS_APPROVED
    st["finished"] = True
    st["updated_at"] = utc_now()
    write_state(cfg["run"], st, lane=state_lane)
    sync_hodo_group_status(
        cfg["run"], st, "approved", exit_code=st.get("rc"),
    )
    calib_approval.append_approval_journal(cfg["run"], {
        "event": "approve",
        "subject_sha": sha,
        "via": via,
        "user_id": user_id,
        "note": note,
        "lane": state_lane or None,
    })
    run_complete = sync_coordinator_completion(cfg["run"])
    sync_run_ledger(cfg["run"], st, lane=state_lane)
    where = f" lane={state_lane}" if state_lane else ""
    runner.info(
        f"run{cfg['run']:05d}: approved{where} "
        f"(subject_sha={sha[:8]}… via={via})"
    )
    if run_complete:
        runner.info(
            f"run{cfg['run']:05d}: all calibration lanes approved; run complete"
        )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_revoke(cfg, reason, expected_subject_sha=None):
    state, lane = resolve_approval_state(
        cfg["run"], expected_subject_sha=expected_subject_sha,
    )
    if state is None:
        return _do_revoke_locked(cfg, reason, expected_subject_sha)
    with locked_path(state_path(cfg["run"], lane=lane)):
        return _do_revoke_locked(cfg, reason, expected_subject_sha)


#_____________________________________________________________________________
def _do_revoke_locked(cfg, reason, expected_subject_sha=None):
    reason = (reason or "manual revoke").strip() or "manual revoke"
    st, state_lane = resolve_approval_state(
        cfg["run"], expected_subject_sha=expected_subject_sha,
    )
    if st is None:
        if expected_subject_sha:
            runner.fail(
                f"run{cfg['run']:05d}: approval subject changed or no completed lane matches "
                "the viewed approval subject; reload the latest QA message"
            )
        runner.fail(f"run{cfg['run']:05d}: not started; cannot revoke")
    if not state_lane and st.get("mode") == "lane_coordinator":
        runner.fail(
            f"run{cfg['run']:05d}: coordinator has no separate approval; "
            "revoke approval on the relevant lane QA message"
        )
    if not calib_approval.is_process_complete(st):
        runner.fail(
            f"run{cfg['run']:05d}: status={st.get('status')!r} "
            f"(revoke requires process complete)"
        )
    if calib_approval.effective_status(st) != calib_approval.STATUS_APPROVED:
        runner.warn(
            f"run{cfg['run']:05d}: not approved "
            f"({calib_approval.effective_status(st)}); nothing to revoke"
        )
        # Normalize legacy finished → awaiting
        if st.get("status") == calib_approval.STATUS_FINISHED_LEGACY:
            st["status"] = calib_approval.STATUS_AWAITING
            st["finished"] = True
            st["updated_at"] = utc_now()
            write_state(cfg["run"], st, lane=state_lane)
        sys.exit(runner.EXIT_OK)
    st["status"] = calib_approval.STATUS_AWAITING
    st["finished"] = True
    st.pop("approval", None)
    st["updated_at"] = utc_now()
    write_state(cfg["run"], st, lane=state_lane)
    calib_approval.append_approval_journal(cfg["run"], {
        "event": "revoke",
        "reason": reason,
        "lane": state_lane or None,
    })
    sync_hodo_group_status(
        cfg["run"], st, "awaiting_final_approval", exit_code=st.get("rc"),
    )
    sync_coordinator_completion(cfg["run"])
    sync_run_ledger(cfg["run"], st, lane=state_lane)
    runner.info(f"run{cfg['run']:05d}: approval revoked ({reason})")
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def do_rewind(
    cfg, lane, target_step, *, target_index=None, confirmed_dead_pid=None,
    reopen_completed=False, expected_subject_sha=None, qa_only=False,
):
    """Archive and rewind a stopped lane, or explicitly reopen pinned final QA."""
    run = int(cfg["run"])
    lane = str(lane or "").strip()
    target_step = str(target_step or "").strip()
    if lane not in calib_lanes.LANE_ORDER:
        runner.fail(f"run{run:05d}: unknown lane {lane!r}")
    if not target_step:
        runner.fail("rewind requires a target step")

    lane_cfg = cfg_for_lane_resume(cfg, lane)
    state = read_state(run, lane=lane)
    if state is None:
        runner.fail(f"run{run:05d}: lane [{lane}] has no state to rewind")
    def completed_reopen_matches(candidate):
        if not reopen_completed:
            return False
        if not candidate or not calib_approval.is_process_complete(candidate):
            runner.fail("reopen-completed requires a completed lane")
        if not expected_subject_sha:
            runner.fail("reopen-completed requires --subject-sha from the current final QA")
        subject = calib_approval.build_subject(run, candidate)
        if calib_approval.subject_sha(subject) != str(expected_subject_sha):
            runner.fail("final QA subject changed; inspect the current lane before reopening")
        return True

    reopening = completed_reopen_matches(state)
    lane_was_stopped = state.get("status") == "stopped"
    dead_pid = None
    if state.get("status") == "running" and state.get("stop_requested") is True:
        if confirmed_dead_pid is None or confirmed_dead_pid <= 1:
            runner.fail(
                f"run{run:05d}: lane [{lane}] is running with a stop request; "
                "verify its worker has exited and pass --dead-pid <pid>"
            )
        try:
            os.kill(confirmed_dead_pid, 0)
        except ProcessLookupError:
            dead_pid = confirmed_dead_pid
        except PermissionError:
            runner.fail(f"cannot verify worker PID {confirmed_dead_pid}: permission denied")
        else:
            runner.fail(f"worker PID {confirmed_dead_pid} is still alive")
    elif not lane_was_stopped and not reopening:
        runner.fail(
            f"run{run:05d}: lane [{lane}] status={state.get('status')!r}; "
            "rewind requires a stopped lane, a confirmed exited worker, "
            "or --reopen-completed with the current --subject-sha"
        )
    require_resume_plan(lane_cfg, state)

    plan_steps = (state.get("plan") or {}).get("steps") or []
    target_indices = [
        index for index, row in enumerate(plan_steps)
        if isinstance(row, dict) and row.get("name") == target_step
    ]
    if target_index is None:
        if len(target_indices) != 1:
            runner.fail(
                f"run{run:05d}: step {target_step!r} occurs {len(target_indices)} "
                f"times in lane [{lane}] plan; specify --index"
            )
        target_index = target_indices[0]
    elif target_index not in target_indices:
        runner.fail(
            f"run{run:05d}: index {target_index} is not a {target_step!r} "
            f"step in lane [{lane}] plan"
        )
    current_index = state.get("index")
    if not isinstance(current_index, int) or current_index < 0:
        runner.fail(f"run{run:05d}: invalid current lane index {current_index!r}")
    if target_index > current_index:
        runner.fail(
            f"run{run:05d}: target {target_step!r} is ahead of stopped index "
            f"{current_index}; rewind cannot advance a lane"
        )

    # Rewinding one lane while another lane is active can race shared parameters.
    top_state = read_state(run, lane="")
    if top_state and top_state.get("status") in ("running", "held"):
        runner.fail(f"run{run:05d}: coordinator is still active")
    if dead_pid is None:
        for other_path in iter_lane_state_paths(run):
            other_lane = other_path.parent.name
            if other_lane == lane:
                continue
            other_state = read_state_file(other_path) or {}
            if other_state.get("status") in ("running", "held"):
                runner.fail(
                    f"run{run:05d}: lane [{other_lane}] is "
                    f"{other_state.get('status') or 'active'}; stop/resolve it first"
                )

    if qa_only and (lane not in ("bcin", "bcout") or target_step != "dc_reso"
                    or target_index != len(plan_steps) - 1):
        runner.fail("QA-only rewind requires the final dc_reso step of BcIn/BcOut")

    path = state_path(run, lane=lane)
    with locked_path(path):
        # Re-read under the state lock so a concurrent resume cannot be overwritten.
        state = read_state(run, lane=lane)
        state_stopped = bool(state and state.get("status") == "stopped")
        state_dead_worker = bool(
            state and state.get("status") == "running"
            and state.get("stop_requested") is True
            and dead_pid is not None
        )
        state_reopening = reopening and completed_reopen_matches(state)
        if not state_stopped and not state_dead_worker and not state_reopening:
            runner.fail(f"run{run:05d}: lane [{lane}] changed while preparing rewind")
        if state_dead_worker:
            try:
                os.kill(dead_pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                runner.fail(f"cannot re-verify worker PID {dead_pid}: permission denied")
            else:
                runner.fail(f"worker PID {dead_pid} became active while preparing rewind")
        session_path = None
        original_session = None
        updated_session = None
        if qa_only:
            import copy
            require_resume_plan(cfg_for_lane_resume(cfg, lane), state)
            session_path = lane_session_path(run, lane)
            if not session_path.is_file():
                runner.fail("QA refresh requires the saved lane session")
            original_session = calib_yaml_io.read_yaml_retry(session_path, require_mapping=True)
            updated_session = copy.deepcopy(original_session)
            name, saved_opts = normalize_step(updated_session["steps"][target_index], target_index)
            if name != "dc_reso":
                runner.fail("saved lane session has a different final step")
            updated_session["steps"][target_index] = {
                "dc_reso": {**saved_opts, "qa_only": True},
            }

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive = path.parent / "rewind_history" / f"{stamp}_{secrets.token_hex(4)}.json"
        write_json(archive, state)
        if qa_only:
            shutil.copy2(session_path, archive.with_suffix(".session.yml"))

        approval = state.get("approval")
        approval_sha = (approval.get("subject_sha")
                        if isinstance(approval, dict) else None)
        previous_step = state.get("step")
        previous_index = current_index
        state["status"] = "stopped"
        state["finished"] = False
        state["step"] = target_step
        state["index"] = target_index
        state["opts"] = dict((plan_steps[target_index] or {}).get("opts") or {})
        state["rc"] = runner.EXIT_FAIL
        state["steps"] = [
            row for row in (state.get("steps") or [])
            if isinstance(row, dict) and isinstance(row.get("index"), int)
            and row["index"] < target_index
        ]
        state["unverified"] = [
            index for index in (state.get("unverified") or [])
            if isinstance(index, int) and index < target_index
        ]
        for key in (
            "hold", "hold_reason", "hold_requested", "stop_requested",
            "gate_waiter", "waiter_pid", "approval", "approval_post",
        ):
            state.pop(key, None)
        state["updated_at"] = utc_now()
        state["last_rewind"] = {
            "from_step": previous_step, "from_index": previous_index,
            "to_step": target_step, "to_index": target_index,
            "archive": str(archive), "at": state["updated_at"],
        }
        if state_reopening:
            state["last_rewind"].update(
                reopened_completed=True, previous_subject_sha=str(expected_subject_sha),
            )
        if qa_only:
            state["opts"]["qa_only"] = True
            state["last_rewind"]["qa_only"] = True
            state["plan"] = dict(state["plan"], steps=[
                dict(row, opts=dict(row.get("opts") or {}, qa_only=True))
                if index == target_index else row
                for index, row in enumerate(state["plan"]["steps"])
            ])
            try:
                calib_yaml_io.write_yaml_atomic(session_path, updated_session)
                _, check_cfg = load_config(session_path)
                require_resume_plan(check_cfg, state)
                write_state(run, state, lane=lane)
            except BaseException:
                calib_yaml_io.write_yaml_atomic(session_path, original_session)
                write_state(run, read_state_file(archive), lane=lane)
                raise
        else:
            write_state(run, state, lane=lane)

    if approval_sha:
        calib_approval.append_approval_journal(run, {
            "event": "revoke", "subject_sha": approval_sha,
            "lane": lane, "reason": f"rewound to {target_step}",
        })
    previous_lane = os.environ.get(calib_lanes.LANE_ENV)
    os.environ[calib_lanes.LANE_ENV] = lane
    try:
        append_progress(
            run, "rewind", step=target_step, index=target_index,
            rc=runner.EXIT_FAIL, status="stopped",
            stage=(f"{previous_step}[{previous_index}] -> "
                   f"{target_step}[{target_index}]; archive={archive}"),
        )
    finally:
        if previous_lane is None:
            os.environ.pop(calib_lanes.LANE_ENV, None)
        else:
            os.environ[calib_lanes.LANE_ENV] = previous_lane

    sync_hodo_group_status(run, state, "stopped", exit_code=state.get("rc"))
    sync_run_ledger(run, state, lane=lane)
    try:
        from common.lib import calib_slack_status
        ok, message = calib_slack_status.refresh_stale_action_messages(run)
        if not ok:
            runner.warn(f"run{run:05d}: old Slack actions may need manual refresh: {message}")
    except Exception as exc:
        runner.warn(f"run{run:05d}: Slack action refresh failed: {exc}")
    runner.info(
        f"run{run:05d}: lane [{lane}] archived at {archive}; "
        f"rewound {previous_step}[{previous_index}] -> {target_step}[{target_index}]. "
        "Resume explicitly with ops.py resume --lane."
    )
    sys.exit(runner.EXIT_OK)


#_____________________________________________________________________________
def resume_start_index(st):
    """Index to run next after a stopped state."""
    index = st.get("index")
    if not isinstance(index, int) or index < 0:
        runner.fail(f"state index invalid for resume: {index!r}")
    opts = st.get("opts") or {}
    if not isinstance(opts, dict):
        opts = {}
    rc = st.get("rc")
    hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
    unverified = [
        int(i) for i in (st.get("unverified") or []) if isinstance(i, int)
    ]
    if hold.get("decision") == "refit":
        return min([index] + unverified)
    if hold.get("decision") == "continue" and not should_continue(rc, opts):
        nxt = index + 1
    elif should_continue(rc, opts):
        nxt = index + 1
    else:
        nxt = index
    if unverified and hold.get("decision") == "continue":
        # Continue past the held step but re-run the earliest stale dependent.
        return min([nxt] + [u for u in unverified if u >= nxt] or [nxt])
    return nxt


#_____________________________________________________________________________
def prepare_group_user_params(cfg, dry_run):
    """Prepare group member UserParams before any lane in that run starts."""
    if dry_run:
        return
    groups = {}
    for index, raw in enumerate(cfg.get("steps") or []):
        name, opts = normalize_step(raw, index)
        group_config = (
            opts.get("group_config")
            if name == "hodo" or name in HODO_FINE
            else None
        )
        if group_config:
            try:
                group = hodo_group.load_group(group_config)
            except (OSError, TypeError, ValueError) as error:
                runner.fail(f"invalid Hodo group config {group_config}: {error}")
            if group is None:
                runner.fail(f"Hodo group config has no HODO_GROUP: {group_config}")
            groups[group["name"]] = group
    run = int(cfg["run"])
    for group in groups.values():
        try:
            created = hodo_group.prepare_group_user_params(group)
        except (OSError, TypeError, ValueError) as error:
            runner.fail(f"run{run:05d}: Hodo group UserParam preparation failed: {error}")
        runner.info(
            f"Hodo group {group['name']}: prepared {len(created)} missing "
            f"run-specific UserParam file(s)"
        )


#_____________________________________________________________________________
@calib_lanes.with_worker_heartbeat
def run_steps(cfg, dry_run, start_index, steps_hist, label):
    """Run cfg steps from start_index; exit via sys.exit."""
    if not dry_run and calib_lanes.active_lane() == calib_lanes.LANE_D5:
        dc_statuses = collect_lane_statuses(int(cfg["run"]))
        if not calib_lanes.d5_ready(
            dc_statuses, {}, automatic=bool(cfg.get("auto")),
        ):
            required = {
                lane: dc_statuses.get(lane)
                for lane in (calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN)
            }
            runner.fail(
                f"run{int(cfg['run']):05d}: D5 lane cannot start before both "
                f"BcOut and BcIn final approvals; current statuses: {required}"
            )
    session = cfg.get("session")
    plan = plan_of(cfg)
    n_steps = len(cfg["steps"])
    if start_index > n_steps:
        runner.fail(f"{label}: start index {start_index} past end ({n_steps} steps)")
    if start_index == n_steps:
        done_rc = overall_rc(steps_hist)
        if not dry_run and steps_hist:
            last = steps_hist[-1]
            prev = read_state(cfg["run"])
            uv = list((prev or {}).get("unverified") or [])
            base = make_payload(
                cfg["run"], last["index"], last["step"], last.get("opts") or {},
                done_rc, True, steps_hist, calib_approval.STATUS_AWAITING,
                session=session, plan=plan, unverified=uv,
            )
            # Carry hold from prior state if present (decide continue path).
            if prev and isinstance(prev.get("hold"), dict):
                base["hold"] = prev["hold"]
            mark_awaiting_final(cfg["run"], base, automatic=bool(cfg.get("auto")))
        runner.info(f"calib_dispatch {label} process complete " + ("(automatic; no approval required)" if cfg.get("auto") else "(awaiting final approval)"))
        sys.exit(done_rc)

    runner.info(
        f"calib_dispatch {label} run={cfg['run']:05d} "
        f"from_step={start_index + 1}/{n_steps}"
        + (" dry-run" if dry_run else "")
    )
    last_rc = runner.EXIT_OK
    last_name = None
    last_opts = {}
    last_index = start_index - 1
    prev0 = read_state(cfg["run"]) if not dry_run else None
    if (prev0 and prev0.get("step") == "d5_pass"
            and prev0.get("index") == start_index
            and (prev0.get("hold") or {}).get("decision") == "refit"):
        # A waiter can be stopped before refit is requested. On resume that
        # request bypasses the in-process refit branch, so clear convergence
        # here as well or iterate_d5_align would skip the requested pass.
        d5_converged_path(cfg["run"]).unlink(missing_ok=True)
    unverified = list((prev0 or {}).get("unverified") or []) if prev0 else []
    phc_extra_review_round = (prev0 or {}).get("phc_extra_review_round")
    stale_retries = {}
    attempted_indices = {row.get("index") for row in ((prev0 or {}).get("steps") or steps_hist)}
    i = start_index
    step_override = None
    while i < n_steps:
        raw = cfg["steps"][i]
        retrying_step = i in attempted_indices
        attempted_indices.add(i)
        if step_override:
            name, opts, command_name, command_opts = step_override
        else:
            name, opts = normalize_step(raw, i)
            command_name = name
            command_opts = opts
        dc_steps = {
            "dc_resi", "dc_chamber", "dc_t0", "dc_drift", "dc_ch_resi", "dc_reso",
        }
        if not dry_run and name in dc_steps:
            run = int(cfg["run"])
            detector = "BcIn" if opts.get("bcin") else "BcOut"
            user_param = config.PARAM_DIR / "USER" / config.SUB_DIR / f"UserParam_run{run:05d}"
            if not user_param.is_file():
                detail = (
                    f"missing run-specific UserParam for {detector}: {user_param}; "
                    "prepare it from the approved run values, review it, then resume"
                )
                stop_history = list(steps_hist) + [
                    {"index": i, "step": name, "opts": opts, "rc": runner.EXIT_FAIL}
                ]
                stopped = make_payload(
                    run, i, name, opts, runner.EXIT_FAIL, False, stop_history, "stopped",
                    session=session, plan=plan, unverified=unverified,
                    hold_reason=detail,
                )
                write_state(run, stopped)
                sync_hodo_group_status(
                    run, stopped, "stopped", exit_code=runner.EXIT_FAIL,
                )
                sync_run_ledger(run, stopped)
                append_progress(
                    run, "step_stop", step=name, index=i, rc=runner.EXIT_FAIL,
                    status="stopped", stage=detail,
                )
                ok_slack, slack_msg = calib_approval.notify_stopped_slack(
                    run, name, i, runner.EXIT_FAIL, detail=detail,
                )
                if not ok_slack:
                    runner.warn(f"stopped Slack note failed: {slack_msg}")
                runner.fail(detail)
        if (name == "hodo_hdphc" and phc_extra_review_round is not None
                and int(opts.get("hdphc_round", 0)) == int(phc_extra_review_round)):
            command_opts = dict(command_opts)
            command_opts["allow_finished_round"] = True
        cmd = step_cmd(command_name, command_opts, cfg, dry_run)
        runner.step(f"calib_dispatch {i + 1}/{n_steps}: {name}")
        if not dry_run:
            running_payload = make_payload(
                cfg["run"], i, name, opts, None, False, list(steps_hist), "running",
                session=session, plan=plan, unverified=unverified,
                phc_extra_review_round=phc_extra_review_round,
            )
            write_state(cfg["run"], running_payload)
            if i == start_index:
                sync_hodo_group_status(cfg["run"], running_payload, "running")
                sync_run_ledger(cfg["run"], running_payload)
        if dry_run:
            print(f"[dry-run] {cmd}")
            rc = runner.EXIT_OK
        else:
            from common.lib import calib_anomaly
            calib_anomaly.last_check_reason_path(cfg["run"]).unlink(missing_ok=True)
            try:
                # Let the dispatcher record every child exit, including signals
                # and shell errors, before stopping the chain.
                rc, _ = runner.sh(
                    cmd, check=False,
                    env={**os.environ, "E72_CALIB_DISPATCH": "1", "E72_CALIB_AUTO": "1" if cfg.get("auto") else "0",
                         "E72_CALIB_STEP_RETRY": "1" if retrying_step else "0"},
                )
            except (KeyboardInterrupt, OSError) as e:
                runner.warn(f"step {name} interrupted: {type(e).__name__}")
                rc = runner.EXIT_FAIL
        last_rc = rc
        last_name = name
        last_opts = opts
        last_index = i
        steps_hist.append({"index": i, "step": name, "opts": opts, "rc": rc})
        runner.info(f"step {name} exit={rc}")
        if not dry_run and rc == runner.EXIT_CHECK:
            detail = calib_anomaly.read_check_reason(cfg["run"])
            # Fine steps regenerate their runlist and decode before fitting.
            retryable = name not in ("hodo", "dc_chamber", "d5_align") or bool(cfg.get("auto"))
            retries = stale_retries.get(i, 0)
            if (detail.startswith("stale_input:") and retryable and retries < 2
                    and not stop_requested(cfg["run"]) and not hold_requested(cfg["run"])):
                stale_retries[i] = retries + 1
                runner.warn(f"{name}: stale input; re-decode and retry ({retries + 1}/2)")
                append_progress(
                    cfg["run"], "stale_input_retry", step=name, index=i,
                    rc=rc, status="running", stage=f"retry={retries + 1}",
                )
                continue
        if should_continue(rc, opts) and not dry_run:
            # Successful step clears its own unverified mark.
            tmp = {"unverified": unverified, "run": cfg["run"]}
            tmp = clear_unverified_through(tmp, i)
            unverified = list(tmp.get("unverified") or [])
        if not should_continue(rc, opts):
            if dry_run:
                runner.warn(f"stopping after step {name} (rc={rc})")
                sys.exit(rc)
            base = make_payload(
                cfg["run"], i, name, opts, rc, False, steps_hist, "stopped",
                session=session, plan=plan, unverified=unverified,
                phc_extra_review_round=phc_extra_review_round,
            )
            if rc != runner.EXIT_CHECK:
                write_state(cfg["run"], base)
                sync_hodo_group_status(
                    cfg["run"], base, "stopped", exit_code=rc,
                )
                sync_run_ledger(cfg["run"], base)
                append_progress(
                    cfg["run"], "step_stop",
                    step=name, index=i, rc=rc, status="stopped",
                )
                ok_slack, slack_msg = calib_approval.notify_stopped_slack(
                    cfg["run"], name, i, rc,
                )
                if not ok_slack:
                    runner.warn(f"stopped Slack note failed: {slack_msg}")
                runner.warn(f"stopping after step {name} (rc={rc})")
                sys.exit(rc)

            if cfg.get("auto"):
                base["approval_mode"] = "auto"
            # EXIT_CHECK: hold and wait in-process (Slack / CLI decide).
            from common.lib import calib_anomaly
            detail = calib_anomaly.read_check_reason(cfg["run"])
            reason = (
                f"step {name} EXIT_CHECK (rc={rc})"
                + (f": {detail}" if detail else "")
            )
            hold = make_hold("exit_check", reason, name, i, rc)
            enter_held(
                cfg["run"], base, hold, "hold", cfg_steps=cfg["steps"],
            )
            append_progress(
                cfg["run"], "exit_check",
                step=name, index=i, rc=rc, status="held",
                hold_source="exit_check",
            )
            if cfg.get("auto"):
                runner.warn(f"auto run{cfg['run']:05d} stopped after {name}: {reason}; no approval wait")
                sys.exit(rc)
            _ensure_slack_bot_for_gates(cfg, dry_run)
            ok_slack, slack_msg = calib_approval.notify_exit_check_slack(
                cfg["run"], hold,
            )
            if not ok_slack:
                runner.warn(f"held Slack note failed: {slack_msg}")
            runner.info(
                f"held after step {name} (exit_check rc={rc}); "
                f"waiting for Slack Proceed / Refit / Stop "
                f"(or ./ops.py decide {cfg['run']} continue|refit)"
            )
            decision = wait_held_decision(
                cfg["run"], hold.get("id"), label="exit_check",
            )
            if decision == "stop":
                runner.info(
                    f"exit_check stop; staying held after {name} (rc={rc})"
                )
                sys.exit(rc)
            if decision == "resi-again":
                runner.info(f"exit_check resi-again; re-running {name}")
                continue
            if decision == "refit":
                if name == "d5_pass" and d5_converged_path(cfg["run"]).is_file():
                    d5_converged_path(cfg["run"]).unlink()
                runner.info(f"exit_check refit; re-running {name}")
                append_progress(
                    cfg["run"], "exit_check_refit",
                    step=name, index=i, rc=rc, status="running",
                    hold_source="exit_check",
                )
                continue
            runner.info(f"exit_check continue; next step after {name}")
            append_progress(
                cfg["run"], "exit_check_continue",
                step=name, index=i, rc=rc, status="running",
                hold_source="exit_check",
            )
            step_override = None
            i += 1
            continue

        # Cooperative hold: honor hold_requested before the next step.
        if not dry_run and i + 1 < n_steps and hold_requested(cfg["run"]):
            reason = hold_reason_pending(cfg["run"])
            hold = make_hold("manual", reason, name, i, rc)
            base = make_payload(
                cfg["run"], i, name, opts, rc, False, steps_hist, "held",
                session=session, plan=plan, unverified=unverified,
                phc_extra_review_round=phc_extra_review_round,
            )
            enter_held(
                cfg["run"], base, hold, "hold", cfg_steps=cfg["steps"],
            )
            append_progress(
                cfg["run"], "hold_requested",
                step=name, index=i, rc=rc, status="held",
                hold_source="manual",
            )
            ok_slack, slack_msg = calib_approval.notify_held_slack(
                cfg["run"], hold,
            )
            if not ok_slack:
                runner.warn(f"held Slack note failed: {slack_msg}")
            runner.warn(f"hold requested after step {name}; chain held: {reason}")
            sys.exit(rc)

        # Cooperative stop: honor stop_requested before the next step.
        if not dry_run and i + 1 < n_steps and stop_requested(cfg["run"]):
            stopped_payload = make_payload(
                cfg["run"], i, name, opts, rc, False, steps_hist, "stopped",
                session=session, plan=plan,
                phc_extra_review_round=phc_extra_review_round,
            )
            write_state(cfg["run"], stopped_payload)
            sync_hodo_group_status(
                cfg["run"], stopped_payload, "stopped", exit_code=rc,
            )
            sync_run_ledger(cfg["run"], stopped_payload)
            append_progress(
                cfg["run"], "stop_requested",
                step=name, index=i, rc=rc, status="stopped",
            )
            ok_slack, slack_msg = calib_approval.notify_stopped_slack(
                cfg["run"], name, i, rc, detail="stop_requested",
            )
            if not ok_slack:
                runner.warn(f"stopped Slack note failed: {slack_msg}")
            runner.warn(f"stop requested after step {name}; chain paused")
            sys.exit(rc)

        # Human review is deferred until a PHC series is stable. One extra
        # round requested at the gate is reviewed immediately afterward.
        phc_progress = None
        if name == "hodo_hdphc" and rc == runner.EXIT_OK and not dry_run:
            phc_progress = hodo_phc_progress(cfg["run"], opts, cfg["steps"])
        force_hodo_phc_review = (
            name == "hodo_hdphc"
            and phc_extra_review_round is not None
            and int(opts.get("hdphc_round", 0)) == int(phc_extra_review_round)
        )
        if should_gate_after_step(
            cfg["run"], name, rc, has_next=i + 1 < n_steps,
            automatic=dry_run or bool(cfg.get("auto")),
            hodo_phc_finished=bool(phc_progress and phc_progress["finished"]),
            force_hodo_phc_review=force_hodo_phc_review,
        ):
            # Refuse the gate if Socket Mode bot cannot be ensured.
            _ensure_slack_bot_for_gates(cfg, dry_run)
            hold = make_hold(
                "step_gate",
                f"step {name} OK; next-step gate",
                name, i, rc,
            )
            base = make_payload(
                cfg["run"], i, name, opts, rc, False, steps_hist, "held",
                session=session, plan=plan, unverified=unverified,
                phc_extra_review_round=phc_extra_review_round,
            )
            # Do not mark_unverified: this step succeeded.
            enter_held(cfg["run"], base, hold, "hold", cfg_steps=None)
            append_progress(
                cfg["run"], "step_gate",
                step=name, index=i, rc=rc, status="held",
                hold_source="step_gate",
            )
            if calib_approval.step_can_repeat_resi(name, opts):
                mark_gate_waiter(cfg["run"], waiting=True)
            gate_opts = dict(opts)
            if name == "hodo_hdphc":
                gate_opts["_hdphc_more_rounds"] = (
                    next_hodo_phc_round(cfg["steps"], opts.get("hdphc_round", 0))
                    is not None
                )
                gate_opts["_hdphc_gate_reason"] = (
                    phc_progress.get("reason") if phc_progress else "extra_round"
                )
            ok_slack, slack_msg = calib_approval.notify_step_gate_slack(
                cfg["run"], name, i, hold_id=hold.get("id"), opts=gate_opts,
            )
            if not ok_slack:
                runner.warn(f"step-gate Slack note failed: {slack_msg}")
            runner.info(
                f"held after step {name} (step_gate); "
                f"waiting for Slack Proceed / Refit / Stop "
                f"(or ./ops.py decide {cfg['run']} continue|refit|resi-again)"
            )
            decision = wait_held_decision(
                cfg["run"], hold.get("id"), label="step_gate",
            )
            if decision == "stop":
                runner.info(
                    f"step_gate stop; staying held after {name} (rc={rc})"
                )
                sys.exit(rc)
            if name == "hodo_hdphc" and decision == "continue":
                decided_state = read_state(cfg["run"]) or {}
                phc_extra_review_round = decided_state.get("phc_extra_review_round")
            if decision == "resi-again":
                runner.info(
                    "step_gate resi-again; re-running calibration from resi onward"
                )
                if name == "dc_chamber":
                    command_opts = dict(opts)
                    command_opts["skip_t0"] = True
                    command_opts["skip_drift"] = True
                    step_override = (name, opts, name, command_opts)
                append_progress(
                    cfg["run"], "step_gate_resi_again",
                    step=name, index=i, rc=rc, status="running",
                    hold_source="step_gate",
                )
                continue
            if decision == "refit":
                if name == "d5_pass":
                    marker = d5_converged_path(cfg["run"])
                    if marker.is_file():
                        marker.unlink()
                        runner.info(
                            "D5 convergence cleared for the requested extra alignment pass"
                        )
                runner.info(f"step_gate refit; re-running {name}")
                append_progress(
                    cfg["run"], "step_gate_refit",
                    step=name, index=i, rc=rc, status="running",
                    hold_source="step_gate",
                )
                continue
            runner.info(f"step_gate continue; next step after {name}")
            append_progress(
                cfg["run"], "step_gate_continue",
                step=name, index=i, rc=rc, status="running",
                hold_source="step_gate",
            )
            step_override = None
        elif (
            not dry_run and name == "d5_pass" and rc == runner.EXIT_OK
            and i + 1 < n_steps and not cfg.get("auto")
            and not d5_converged_path(cfg["run"]).is_file()
        ):
            runner.info(
                "D5 has not converged; proceeding to the next alignment pass without a gate"
            )
        i += 1

    done_rc = overall_rc(steps_hist, fallback=last_rc)
    if not dry_run:
        base = make_payload(
            cfg["run"], last_index, last_name, last_opts, done_rc, True,
            steps_hist, calib_approval.STATUS_AWAITING,
            session=session, plan=plan,
        )
        prev = read_state(cfg["run"])
        if prev and isinstance(prev.get("hold"), dict):
            base["hold"] = prev["hold"]
        mark_awaiting_final(cfg["run"], base, automatic=bool(cfg.get("auto")))
        append_progress(
            cfg["run"], "awaiting_final",
            step=last_name, index=last_index, rc=done_rc,
            status=calib_approval.STATUS_AWAITING,
        )
    runner.info("calib_dispatch process complete " + ("(automatic; no approval required)" if cfg.get("auto") else "(awaiting final approval)"))
    sys.exit(done_rc)


#_____________________________________________________________________________
def _ensure_slack_bot_for_gates(cfg, dry_run):
    """Start cluster Socket Mode bot when interactive gates may be needed."""
    if dry_run or cfg.get("auto"):
        return
    from common.lib import slack_bot_ensure

    ok_bot, bot_msg = slack_bot_ensure.ensure_slack_bot(required=True)
    if not ok_bot:
        runner.fail(f"slack bot required for interactive gates: {bot_msg}")
    runner.info(bot_msg)


#_____________________________________________________________________________
def lane_session_path(run, lane):
    return lanes_dir(run) / str(lane) / "session.yml"


#_____________________________________________________________________________
def cfg_for_lane_resume(cfg, lane):
    """Use the lane plan while inheriting the current session's auto mode.

    Lane steps and physics settings must match the saved worker plan. The
    session-level auto mode is operational and is intentionally not part of
    that plan fingerprint, so a resumed worker must use the current parent
    session's value rather than a stale value copied into lane/session.yml.
    """
    lane = str(lane or "").strip()
    if not lane:
        return cfg
    path = lane_session_path(cfg["run"], lane)
    if not path.is_file():
        return cfg
    _, lane_cfg = load_config(path)
    parent_path = cs.session_path(cfg["run"])
    parent_cfg = cfg
    if parent_path.is_file():
        _, parent_cfg = load_config(parent_path)
    lane_cfg["auto"] = bool(parent_cfg.get("auto", lane_cfg.get("auto", False)))
    return lane_cfg


#_____________________________________________________________________________
def dump_lane_session(cfg, lane, steps) -> Path:
    """Write a minimal session YAML for one lane worker."""
    path = lane_session_path(cfg["run"], lane)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "run": int(cfg["run"]),
        "calib_particle": cfg.get("session", {}).get("calib_particle")
        or ("kaon" if cfg.get("kaon") else "pion"),
        "kaon": bool(cfg.get("kaon")),
        "force": bool(cfg.get("force")),
        "local": bool(cfg.get("local")),
        "auto": bool(cfg.get("auto")),
        "max_iter": int(cfg.get("max_iter") or 10),
        "steps": list(steps),
    }
    for key in SESSION_META_KEYS:
        if key == "calib_particle":
            continue
        val = (cfg.get("session") or {}).get(key)
        if val is not None:
            doc[key] = val
    if cfg.get("momentum_gev_c") is not None and "momentum_gev_c" not in doc:
        doc["momentum_gev_c"] = cfg["momentum_gev_c"]
    return calib_yaml_io.write_yaml_atomic(path, doc)


#_____________________________________________________________________________
def spawn_lane_worker(cfg, lane, steps, dry_run, *, resume=False) -> subprocess.Popen:
    if resume:
        session = lane_session_path(cfg["run"], lane)
        if not session.is_file():
            runner.fail(
                f"run{int(cfg['run']):05d}: lane [{lane}] has no saved "
                f"session to resume: {session}"
            )
        command = "resume"
    else:
        session = dump_lane_session(cfg, lane, steps)
        command = "start"
    cmd = [
        sys.executable,
        str(SCRIPT_DIR / "calib_dispatch.py"),
        command,
        str(session),
    ]
    if dry_run:
        cmd.append("--dry-run")
    env = os.environ.copy()
    env[calib_lanes.LANE_ENV] = lane
    runner.info(f"lane spawn [{lane}] steps={len(steps)} session={session}")
    return subprocess.Popen(
        cmd,
        cwd=str(SCRIPT_DIR.parents[1]),
        env=env,
    )


#_____________________________________________________________________________
def wait_external_dc_done(
    run, session_lane_steps: dict, *, dry_run=False, poll_s=2.0,
    automatic=False,
):
    """Wait until both external DC lanes are approved before starting d5."""
    del session_lane_steps  # D5 always depends on both BcOut and BcIn.
    need = [calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN]
    if dry_run:
        runner.info(f"[dry-run] would wait for approved DC lanes {need}")
        return
    runner.info(
        f"run{int(run):05d}: waiting for DC approval {need} before d5"
    )
    while True:
        if stop_requested(run):
            runner.fail(f"run{int(run):05d}: stop requested while waiting for d5")
        statuses = collect_lane_statuses(run)
        unapprovable = {"failed", "stopped"}
        if automatic:
            unapprovable.add("held")
        else:
            # Manual intermediate review is a normal dependency wait. It must
            # neither approve DC nor discard the pending D5 attachment.
            unapprovable.add("done")
        blockers = {
            lane: statuses.get(lane)
            for lane in need
            if statuses.get(lane) in unapprovable
        }
        if blockers:
            runner.fail(
                f"run{int(run):05d}: DC lane cannot reach approval while "
                f"waiting for d5: {blockers}"
            )
        if calib_lanes.d5_ready(statuses, {}, automatic=automatic):
            runner.info(f"run{int(run):05d}: both DC lanes approved: {need}")
            return
        time.sleep(float(poll_s))


#_____________________________________________________________________________
def _coordinator_outcome_for_lane(run, lane, rc):
    """Map child exit to coordinator lane status (Stop/held ≠ done)."""
    lane_st = read_state(run, lane=lane) or {}
    disk_status = str(lane_st.get("status") or "")
    if disk_status == "held" or calib_lanes.is_held_status(disk_status):
        return "held"
    if disk_status == "stopped":
        return "stopped"
    if disk_status == "failed" or (isinstance(rc, int) and rc != 0):
        return "failed"
    if disk_status in {"awaiting_final_approval", "approved"}:
        return disk_status
    if disk_status == "done":
        return "done"
    if lane_st.get("finished"):
        return "done"
    if isinstance(rc, int) and rc == 0:
        # Worker exited OK but left no complete/held marker — treat as done.
        return "done"
    return "failed"


#_____________________________________________________________________________
def run_lane_coordinator(
    cfg, dry_run, lane_steps: dict, *, prior_lanes=None, resume_lanes=None,
):
    """Run Hodo and DC lanes in parallel; start D5 after both DC approvals."""
    if dry_run:
        codes = []
        for lane in calib_lanes.LANE_ORDER:
            if lane not in lane_steps:
                continue
            if isinstance(prior_lanes, dict) and calib_lanes.lane_complete_for_deps(prior_lanes.get(lane)):
                runner.info(f"[dry-run] lane [{lane}] already complete; skip")
                continue
            lane_cfg = dict(cfg, steps=list(lane_steps[lane]))
            runner.info(f"[dry-run] lane [{lane}] plan ({len(lane_steps[lane])} steps)")
            try:
                run_steps(lane_cfg, True, 0, [], f"dry-run[{lane}]")
            except SystemExit as result:
                codes.append(result.code if isinstance(result.code, int) else runner.EXIT_FAIL)
        runner.info("calib_dispatch dry-run plan complete (no lane workers started)")
        sys.exit(runner.worst(codes))
    run = int(cfg["run"])
    resume_lanes = {str(lane) for lane in (resume_lanes or ())}
    status = {lane: "pending" for lane in lane_steps}
    if isinstance(prior_lanes, dict):
        for lane, lane_st in prior_lanes.items():
            if lane in status and calib_lanes.lane_complete_for_deps(lane_st):
                status[lane] = str(lane_st)
    procs: dict[str, subprocess.Popen] = {}
    hist = []
    stop_request_seen = False
    parent_path = state_path(run, lane="")

    def coordinator_stop_requested():
        nonlocal stop_request_seen
        if stop_requested(run):
            stop_request_seen = True
        return stop_request_seen

    def write_parent_state(payload):
        nonlocal stop_request_seen
        # Serialize with broadcast_flag so a stop request cannot be overwritten.
        with locked_path(parent_path):
            current_parent = read_state_file(parent_path) or {}
            stop_request_seen = (
                stop_request_seen or bool(current_parent.get("stop_requested"))
            )
            saved_payload = dict(payload)
            saved_payload["stop_requested"] = (
                stop_request_seen or bool(saved_payload.get("stop_requested"))
            )
            stop_request_seen = bool(saved_payload["stop_requested"])
            write_state(run, saved_payload, lane="")

    def write_parent():
        merged = dict(collect_lane_statuses(run))
        merged.update(status)
        write_parent_state({
            "run": run,
            "status": "running",
            "finished": False,
            "lanes": merged,
            "mode": "lane_coordinator",
            "updated_at": utc_now(),
            "steps": list(hist),
            "session": cfg.get("session") or {},
            "plan": plan_of(cfg),
        })

    def start_lane(lane):
        with locked_path(parent_path):
            current_parent = read_state_file(parent_path) or {}
            if stop_request_seen or current_parent.get("stop_requested"):
                status[lane] = "stopped"
                should_start = False
            else:
                if lane in resume_lanes:
                    procs[lane] = spawn_lane_worker(
                        cfg, lane, lane_steps[lane], dry_run, resume=True,
                    )
                else:
                    procs[lane] = spawn_lane_worker(
                        cfg, lane, lane_steps[lane], dry_run,
                    )
                status[lane] = "running"
                should_start = True
        write_parent()
        return should_start

    for lane in calib_lanes.parallel_ready_lanes(lane_steps):
        if calib_lanes.lane_complete_for_deps(status.get(lane)):
            continue
        if not start_lane(lane):
            break

    while True:
        for lane, proc in list(procs.items()):
            rc = proc.poll()
            if rc is None:
                continue
            del procs[lane]
            outcome = _coordinator_outcome_for_lane(run, lane, rc)
            status[lane] = outcome
            hist.append({"lane": lane, "rc": rc, "outcome": outcome})
            if outcome == "done":
                runner.info(f"lane done [{lane}] rc={rc}")
            elif outcome in {"awaiting_final_approval", "approved"}:
                runner.info(f"lane {outcome} [{lane}] rc={rc}")
                write_parent()
            elif outcome in ("held", "stopped"):
                runner.info(
                    f"lane {outcome} [{lane}] rc={rc}; "
                    f"not treating as done for D5"
                )
                write_parent()
            else:
                write_parent()
                runner.warn(f"lane failed [{lane}] rc={rc}; stopping coordinator")
                for other, op in list(procs.items()):
                    broadcast_flag(run, "stop_requested", True)
                    try:
                        op.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        op.terminate()
                    status[other] = status.get(other) or "stopped"
                write_parent_state({
                    "run": run,
                    "status": "stopped",
                    "finished": False,
                    "lanes": dict(status),
                    "mode": "lane_coordinator",
                    "stop_requested": coordinator_stop_requested(),
                    "rc": rc,
                    "updated_at": utc_now(),
                    "steps": list(hist),
                    "session": cfg.get("session") or {},
                    "plan": plan_of(cfg),
                })
                sys.exit(rc)

        observed_status = collect_lane_statuses(run)
        for lane in (calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN):
            if status.get(lane) in {"awaiting_final_approval", "done"}:
                disk_status = observed_status.get(lane)
                if disk_status in {
                    "approved", "awaiting_final_approval", "done",
                    "held", "stopped", "failed",
                }:
                    status[lane] = disk_status

        stop_was_requested = coordinator_stop_requested()
        if stop_was_requested:
            for lane, lane_status in list(status.items()):
                if lane_status == "pending":
                    status[lane] = "stopped"

        d5_prerequisite_status = dict(observed_status)
        d5_prerequisite_status.update(status)
        for lane in (calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN):
            if status.get(lane) == "approved":
                d5_prerequisite_status[lane] = "approved"
            elif lane not in status:
                d5_prerequisite_status[lane] = observed_status.get(lane)

        d5_is_ready = calib_lanes.d5_ready(
            d5_prerequisite_status,
            lane_steps,
            automatic=bool(cfg.get("auto")),
        )
        if (
            calib_lanes.LANE_D5 in lane_steps
            and status.get(calib_lanes.LANE_D5) == "pending"
            and d5_is_ready
            and not stop_was_requested
            and calib_lanes.LANE_D5 not in procs
        ):
            if status.get(calib_lanes.LANE_D5) != "done":
                start_lane(calib_lanes.LANE_D5)

        write_parent()
        if not procs:
            process_finished_statuses = calib_lanes.COORD_TERMINAL_STATUSES | {
                "awaiting_final_approval", "approved",
            }
            all_workers_finished = all(
                status.get(lane) in process_finished_statuses
                for lane in lane_steps
            )
            waiting_for_d5_approval = (
                calib_lanes.LANE_D5 in lane_steps
                and status.get(calib_lanes.LANE_D5) == "pending"
                and not d5_is_ready
            )
            if all_workers_finished and not waiting_for_d5_approval:
                break

        if (
            not procs
            and calib_lanes.LANE_D5 in lane_steps
            and status.get(calib_lanes.LANE_D5) == "pending"
            and not d5_is_ready
        ):
            # Keep waiting for human approval; stop only if a DC lane cannot
            # reach approval in this coordinator run.
            unapprovable = {"failed", "held", "stopped"}
            if not cfg.get("auto"):
                unapprovable.add("done")
            blockers = {
                lane: status.get(lane, observed_status.get(lane))
                for lane in (calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN)
                if status.get(lane, observed_status.get(lane)) in unapprovable
            }
            if blockers and not stop_was_requested:
                runner.warn(
                    f"run{run:05d}: d5 prerequisites blocked: {blockers}"
                )
                write_parent_state({
                    "run": run,
                    "status": "stopped",
                    "finished": False,
                    "lanes": dict(status),
                    "mode": "lane_coordinator",
                    "rc": runner.EXIT_FAIL,
                    "updated_at": utc_now(),
                    "steps": list(hist),
                    "reason": f"d5 prerequisites blocked: {blockers}",
                    "session": cfg.get("session") or {},
                    "plan": plan_of(cfg),
                })
                sys.exit(runner.EXIT_FAIL)
        time.sleep(0.5)

    if stop_request_seen:
        worst = runner.worst(
            [e["rc"] for e in hist if isinstance(e.get("rc"), int)]
        ) if hist else runner.EXIT_FAIL
        write_parent_state({
            "run": run,
            "status": "stopped",
            "finished": False,
            "stop_requested": True,
            "lanes": dict(status),
            "mode": "lane_coordinator",
            "rc": worst,
            "reason": "coordinator stop requested",
            "steps": list(hist),
            "updated_at": utc_now(),
            "session": cfg.get("session") or {},
            "plan": plan_of(cfg),
        })
        runner.info("calib_dispatch lane coordinator stopped (stop requested)")
        sys.exit(worst if worst else runner.EXIT_FAIL)

    # Stop/held lanes mean the run did not fully complete — do not await approve.
    incomplete = [
        lane for lane, lane_st in status.items()
        if lane_st in ("held", "stopped", "failed")
    ]
    if incomplete:
        worst = runner.worst(
            [e["rc"] for e in hist if isinstance(e.get("rc"), int)]
        ) if hist else runner.EXIT_FAIL
        write_parent_state({
            "run": run,
            "status": "stopped",
            "finished": False,
            "lanes": dict(status),
            "mode": "lane_coordinator",
            "rc": worst,
            "reason": f"lanes incomplete: {incomplete}",
            "steps": list(hist),
            "updated_at": utc_now(),
            "session": cfg.get("session") or {},
            "plan": plan_of(cfg),
        })
        runner.info(
            f"calib_dispatch lane coordinator stopped "
            f"(incomplete={incomplete})"
        )
        sys.exit(worst if worst else runner.EXIT_FAIL)

    worst = runner.worst([e["rc"] for e in hist]) if hist else runner.EXIT_OK
    final_lane_statuses = dict(status)
    final_lane_statuses.update(collect_lane_statuses(run))
    base = {
        "run": run,
        "index": len(hist) - 1 if hist else -1,
        "step": "lanes",
        "opts": {},
        "rc": worst,
        "finished": True,
        "status": calib_approval.STATUS_AWAITING,
        "lanes": final_lane_statuses,
        "mode": "lane_coordinator",
        "steps": list(hist),
        "updated_at": utc_now(),
        "session": cfg.get("session") or {},
        "plan": plan_of(cfg),
    }
    if not dry_run:
        if cfg.get("auto"):
            mark_awaiting_final(run, base, automatic=True)
        else:
            write_state(run, base, lane="")
            sync_coordinator_completion(run)
    runner.info(
        "calib_dispatch lane coordinator complete "
        + ("(automatic; no approval required)" if cfg.get("auto")
           else "(lane QA approvals only; no aggregate approval)")
    )
    sys.exit(worst)


#_____________________________________________________________________________
def do_attach(cfg, dry_run, want_lanes=None):
    """Start free complementary lanes without clearing busy/held/stopped/done.

    want_lanes: if set, only those CLI-requested lanes are candidates (session
    may already list other lanes from a prior merge).
    """
    prepare_group_user_params(cfg, dry_run)
    run = int(cfg["run"])
    session_lanes = calib_lanes.split_steps_by_lane(cfg["steps"])
    if want_lanes is not None:
        want_set = {str(x) for x in want_lanes}
        session_lanes = {
            lane: steps for lane, steps in session_lanes.items()
            if lane in want_set
        }
    existing = collect_lane_statuses(run)
    to_run = {}
    for lane, steps in session_lanes.items():
        st = existing.get(lane)
        if lane not in calib_lanes.free_requested_lanes([lane], existing):
            if calib_lanes.is_busy_status(st):
                runner.info(f"attach: lane [{lane}] already {st}; leave as-is")
            elif calib_lanes.lane_complete_for_deps(st):
                runner.info(f"attach: lane [{lane}] already complete ({st}); skip")
            else:
                runner.info(
                    f"attach: lane [{lane}] status={st}; "
                    f"skip (use continue/resume)"
                )
            continue
        to_run[lane] = steps
    if not to_run:
        runner.fail(
            f"run{run:05d}: nothing to attach "
            f"(requested={list(session_lanes)}, status={existing})"
        )

    if calib_lanes.LANE_D5 in to_run:
        # Wait only for DC lanes this attach is not starting itself.
        full_lanes = calib_lanes.split_steps_by_lane(cfg["steps"])
        wait_map = {
            lane: full_lanes[lane]
            for lane in (calib_lanes.LANE_BCOUT, calib_lanes.LANE_BCIN)
            if lane in full_lanes and lane not in to_run
        }
        if wait_map:
            wait_external_dc_done(
                run, wait_map, dry_run=dry_run,
                automatic=bool(cfg.get("auto")),
            )

    prior = {
        lane: "done"
        for lane, st in collect_lane_statuses(run).items()
        if calib_lanes.lane_complete_for_deps(st) and lane in to_run
    }
    _ensure_slack_bot_for_gates(cfg, dry_run)
    # Always spawn lane workers (correct per-lane step lists).
    run_lane_coordinator(cfg, dry_run, to_run, prior_lanes=prior)


#_____________________________________________________________________________
def do_start(cfg, dry_run):
    # start always begins at index 0; clear any prior stop/hold/approval via overwrite.
    prepare_group_user_params(cfg, dry_run)
    lane_steps = calib_lanes.split_steps_by_lane(cfg["steps"])
    if calib_lanes.active_lane():
        # Worker process for one lane.
        _ensure_slack_bot_for_gates(cfg, dry_run)
        run_steps(cfg, dry_run, 0, [], f"start[{calib_lanes.active_lane()}]")
        return
    if len(lane_steps) <= 1:
        if len(lane_steps) == 1:
            only = next(iter(lane_steps))
            os.environ[calib_lanes.LANE_ENV] = only
        try:
            _ensure_slack_bot_for_gates(cfg, dry_run)
            run_steps(cfg, dry_run, 0, [], "start")
        finally:
            if len(lane_steps) == 1:
                os.environ.pop(calib_lanes.LANE_ENV, None)
        return
    _ensure_slack_bot_for_gates(cfg, dry_run)
    run_lane_coordinator(cfg, dry_run, lane_steps)


#_____________________________________________________________________________
def validate_residual_before_resume(run, lane_cfg, start_index, *, lane=None):
    """Refuse to skip dc_ch_resi unless current write and threshold evidence exists."""
    preceding_resi = []
    for index, raw in enumerate(lane_cfg.get("steps") or []):
        if index >= start_index:
            break
        name, _ = normalize_step(raw, index)
        if name == "dc_ch_resi":
            preceding_resi.append((index, raw))
    if not preceding_resi:
        return

    _, raw_resi = preceding_resi[-1]
    resolved_lane = lane or calib_lanes.lane_of_step(raw_resi)
    if resolved_lane not in (calib_lanes.LANE_BCIN, calib_lanes.LANE_BCOUT):
        return
    blc = "BLC1" if resolved_lane == calib_lanes.LANE_BCIN else "BLC2"
    particle = str(
        lane_cfg.get("calib_particle")
        or ("kaon" if lane_cfg.get("kaon") else "pion")
    ).lower()
    suffix = "K" if particle in ("k", "kaon") else "Pi"

    from common.lib import calib_progress
    import calib_convergence

    rows = calib_progress.read_progress_tail(int(run), n=1000000)
    history = calib_convergence.history_path(int(run), blc, "resi", suffix)
    history_lines = history.read_text(errors="replace").splitlines() if history.is_file() else []
    valid, reason = calib_convergence.residual_resume_validation(
        rows, resolved_lane, blc, history_lines,
    )
    if valid:
        runner.info(f"run{int(run):05d}: dc_ch_resi resume evidence valid: {reason}")
        return
    runner.fail(
        f"run{int(run):05d}: resume would skip dc_ch_resi, but current residual "
        f"policy is not verified ({reason}); rewind first with: python3 "
        f"calibration/scripts/ops.py rewind {int(run)} --lane {resolved_lane} "
        f"--step dc_ch_resi"
    )


#_____________________________________________________________________________
def do_resume(cfg, dry_run, *, lane=None):
    """Resume stopped dispatch. lane= forces that lane worker state."""
    prepare_group_user_params(cfg, dry_run)
    run = int(cfg["run"])
    lane = str(lane or "").strip() or calib_lanes.active_lane()
    if lane:
        st = read_state(run, lane=lane)
        if st is None:
            runner.fail(f"run{run:05d}: lane [{lane}] not started; cannot resume")
        if st.get("status") == "held":
            runner.fail(
                f"run{run:05d}: lane [{lane}] status=held; "
                f"decide --action refit|continue before resume"
            )
        if st.get("status") != "stopped":
            runner.fail(
                f"run{run:05d}: lane [{lane}] status={st.get('status')!r} "
                f"(resume requires status=stopped)"
            )
        lane_cfg = cfg_for_lane_resume(cfg, lane)
        if st.get("d5_review_generation"):
            lane_cfg = {**lane_cfg, "auto": False}
        require_resume_plan(lane_cfg, st)
        os.environ[calib_lanes.LANE_ENV] = lane
        try:
            start_index = resume_start_index(st)
            validate_residual_before_resume(
                run, lane_cfg, start_index, lane=lane,
            )
            _ensure_slack_bot_for_gates(lane_cfg, dry_run)
            hist = st.get("steps")
            if not isinstance(hist, list):
                hist = []
            run_steps(
                lane_cfg, dry_run, start_index, list(hist), f"resume[{lane}]",
            )
        finally:
            os.environ.pop(calib_lanes.LANE_ENV, None)
        return

    st = read_state(run, lane="")
    if st is None and iter_lane_state_paths(run):
        # Lane-only run (single-lane worker state); resume that lane.
        held_lanes = []
        stopped_lanes = []
        for path in iter_lane_state_paths(run):
            cand = read_state_file(path)
            if not cand:
                continue
            status = cand.get("status")
            if status == "held":
                held_lanes.append(path.parent.name)
            elif status == "stopped":
                stopped_lanes.append(path.parent.name)
        if held_lanes:
            runner.fail(
                f"run{run:05d}: status=held "
                f"(lanes={held_lanes}); "
                f"decide --action refit|continue before resume"
            )
        if len(stopped_lanes) == 1:
            do_resume(cfg, dry_run, lane=stopped_lanes[0])
            return
        if len(stopped_lanes) > 1:
            runner.fail(
                f"run{run:05d}: multiple lanes stopped {stopped_lanes}; "
                f"resume one lane at a time"
            )
    if st is None:
        runner.fail(f"run{run:05d}: not started; cannot resume")
    if st.get("d5_review_generation"):
        cfg = {**cfg, "auto": False}
    if calib_approval.is_process_complete(st):
        runner.fail(
            f"run{run:05d}: process complete "
            f"({calib_approval.effective_status(st)}); cannot resume"
        )
    if st.get("status") == "held":
        runner.fail(
            f"run{run:05d}: status=held; "
            f"decide --action refit|continue before resume"
        )
    if st.get("status") != "stopped":
        runner.fail(
            f"run{run:05d}: status={st.get('status')!r} "
            f"(resume requires status=stopped)"
        )
    if st.get("mode") == "lane_coordinator" and not calib_lanes.active_lane():
        lane_steps = calib_lanes.split_steps_by_lane(cfg["steps"])
        actual = collect_lane_statuses(run)
        if lane_steps and all(
            calib_lanes.lane_complete_for_deps(actual.get(lane)) for lane in lane_steps
        ):
            # A lane resumed externally can finish after its old coordinator stopped.
            base = dict(st)
            base.update({
                "status": calib_approval.STATUS_AWAITING, "finished": True,
                "lanes": {lane: "done" for lane in lane_steps},
                "plan": plan_of(cfg), "session": cfg.get("session") or {},
                "rc": runner.EXIT_OK,
            })
            base.pop("reason", None)
            if not dry_run:
                mark_awaiting_final(run, base, automatic=bool(cfg.get("auto")))
            runner.info(f"run{run:05d}: all lane states complete; awaiting final QA")
            sys.exit(runner.EXIT_OK)
        resume_lanes = set()
        prior_lanes = {}
        for lane in lane_steps:
            lane_state = read_state(run, lane=lane)
            if lane_state is None:
                lane_state_path = state_path(run, lane=lane)
                if lane_state_path.is_file():
                    runner.fail(
                        f"run{run:05d}: lane [{lane}] state exists but is unreadable; "
                        "refusing to infer a fresh start"
                    )
                status = actual.get(lane)
                if status in (None, "", "pending"):
                    # No lane checkpoint and no prior work: start this lane.
                    continue
                if status in {"running", "held"}:
                    runner.fail(
                        f"run{run:05d}: lane [{lane}] is {status} but has no "
                        "readable lane state; refusing a duplicate start"
                    )
                runner.fail(
                    f"run{run:05d}: lane [{lane}] has coordinator status "
                    f"{status!r} without its lane state; refusing to infer a checkpoint"
                )
            lane_status = str(lane_state.get("status") or "")
            if lane_status in {"running", "held"}:
                runner.fail(
                    f"run{run:05d}: lane [{lane}] is {lane_status}; "
                    "resolve that lane before coordinator resume"
                )
            if lane_status == "stopped":
                lane_cfg = cfg_for_lane_resume(cfg, lane)
                require_resume_plan(lane_cfg, lane_state)
                start_index = resume_start_index(lane_state)
                validate_residual_before_resume(
                    run, lane_cfg, start_index, lane=lane,
                )
                resume_lanes.add(lane)
                continue
            if calib_lanes.lane_complete_for_deps(lane_status):
                prior_lanes[lane] = lane_status
                continue
            runner.fail(
                f"run{run:05d}: lane [{lane}] has unsupported resume status "
                f"{lane_status!r}"
            )
        _ensure_slack_bot_for_gates(cfg, dry_run)
        if not dry_run:
            clear_coordinator_stop_request_for_resume(run)
        run_lane_coordinator(
            cfg, dry_run, lane_steps,
            prior_lanes=prior_lanes, resume_lanes=resume_lanes,
        )
        return
    require_resume_plan(cfg, st)
    start_index = resume_start_index(st)
    validate_residual_before_resume(
        run, cfg, start_index, lane=calib_lanes.active_lane(),
    )
    _ensure_slack_bot_for_gates(cfg, dry_run)
    hist = st.get("steps")
    if not isinstance(hist, list):
        hist = []
    run_steps(cfg, dry_run, start_index, list(hist), "resume")


#_____________________________________________________________________________
def parse_args():
    p = runner.Parser(__doc__)
    p.add_argument(
        "command",
        choices=(
            "start", "status", "stop", "hold", "decide",
            "approve", "revoke", "resume",
            "flag-channel", "clear-channel",
        ),
    )
    p.add_argument("config", type=Path, help="YAML config path")
    p.add_argument("--dry-run", action="store_true",
                   help="start/resume: print iterate commands only (no state write)")
    p.add_argument("--reason", default=None,
                   help="hold/revoke/flag-channel: short reason")
    p.add_argument("--action", default=None, choices=DECIDE_ACTIONS,
                   help="decide: refit, continue, or repeat residual calibration")
    p.add_argument("--note", default=None,
                   help="decide/approve: optional note for journal")
    p.add_argument("--via", default="cli", choices=("cli", "slack", "web"),
                   help="approve: how the approval was issued")
    p.add_argument("--lane", choices=calib_lanes.LANE_ORDER, default=None,
                   help="resume: target a single lane")
    p.add_argument("--user-id", default=None,
                   help="approve: Slack user id when --via slack")
    p.add_argument("--subject-sha", default=None,
                   help="approve/revoke: select and pin the viewed subject_sha")
    p.add_argument("--mode", default=None,
                   help="flag-channel/clear-channel: calib mode (e.g. hdprm)")
    p.add_argument("--det", default=None,
                   help="flag-channel/clear-channel: detector name")
    p.add_argument("--channel", default=None,
                   help="flag-channel/clear-channel: channel id")
    p.add_argument("--family", default="hodo",
                   help="flag-channel: family (default hodo)")
    p.add_argument(
        "--hold-id", default=None,
        help="decide: target hold.id when multiple lanes are held",
    )
    return p.parse_args()


#_____________________________________________________________________________
def main():
    runner.warn(
        "prefer ./calib.py <run> to launch and ./ops.py for state "
        "(calib_dispatch is compat)"
    )
    a = parse_args()
    _, cfg = load_config(a.config)
    # Validate all steps up front (fail before running anything).
    for i, raw in enumerate(cfg["steps"]):
        normalize_step(raw, i)
    if a.command == "status":
        if a.dry_run:
            runner.warn("--dry-run ignored for status")
        do_status(cfg)
    if a.command == "stop":
        if a.dry_run:
            runner.warn("--dry-run ignored for stop")
        do_stop(cfg)
    if a.command == "hold":
        if a.dry_run:
            runner.warn("--dry-run ignored for hold")
        do_hold(cfg, a.reason)
    if a.command == "decide":
        if a.dry_run:
            runner.warn("--dry-run ignored for decide")
        if not a.action:
            runner.fail("decide requires --action refit|continue|resi-again")
        do_decide(cfg, a.action, a.note, hold_id=a.hold_id, user_id=a.user_id)
    if a.command == "approve":
        if a.dry_run:
            runner.warn("--dry-run ignored for approve")
        do_approve(cfg, a.note, a.via, a.user_id, a.subject_sha)
    if a.command == "revoke":
        if a.dry_run:
            runner.warn("--dry-run ignored for revoke")
        do_revoke(cfg, a.reason, a.subject_sha)
    if a.command == "flag-channel":
        if a.dry_run:
            runner.warn("--dry-run ignored for flag-channel")
        do_flag_channel(cfg, a.family, a.mode, a.det, a.channel, a.reason)
    if a.command == "clear-channel":
        if a.dry_run:
            runner.warn("--dry-run ignored for clear-channel")
        do_clear_channel(cfg, a.mode, a.det, a.channel, a.reason)
    if a.command == "resume":
        do_resume(cfg, a.dry_run, lane=a.lane)
    do_start(cfg, a.dry_run)


if __name__ == "__main__":
    main()
