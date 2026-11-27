"""Calib dispatch lane split (hodo / bcout / bcin / d5)."""
from __future__ import annotations

import os
import socket
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any, Optional

LANE_HODO = "hodo"
LANE_BCOUT = "bcout"
LANE_BCIN = "bcin"
LANE_D5 = "d5"
LANE_ORDER = (LANE_HODO, LANE_BCOUT, LANE_BCIN, LANE_D5)
LANE_ENV = "E72_CALIB_LANE"
# Only in-process work conflicts with a new start of the same lane.
RUNNING_STATUSES = frozenset({"running"})
HELD_STATUSES = frozenset({"held"})
# Legacy alias: treat as "blocks --force restart", not attach/resume.
BUSY_STATUSES = frozenset({"running", "held"})
# Process-complete states used for lane reuse; these do not grant D5 approval.
COMPLETE_FOR_DEPS_STATUSES = frozenset({
    "done",
    "awaiting_final_approval",
    "approved",
    "finished",
})
# Attach only starts lanes with no prior status in this set.
ATTACH_BLOCKED_STATUSES = frozenset({
    "running", "held", "stopped", "done", "failed",
    "awaiting_final_approval", "approved", "finished",
})
# Coordinator local map: no more child process for this lane.
COORD_TERMINAL_STATUSES = frozenset({
    "done", "failed", "stopped", "held",
})

HODO_NAMES = frozenset({
    "hodo", "hodo_hdprm", "hodo_t0", "hodo_hdphc", "hodo_hdphc_adopt",
})
DC_NAMES = frozenset({
    "dc_chamber", "dc_t0", "dc_drift", "dc_ch_resi", "dc_reso", "dc_resi",
})
D5_NAMES = frozenset({"d5_align", "d5_pass"})


#_____________________________________________________________________________
def active_lane() -> Optional[str]:
    """Lane id from env (lane worker), or None for coordinator / legacy."""
    text = str(os.environ.get(LANE_ENV) or "").strip()
    return text or None


#_____________________________________________________________________________
def step_name_opts(raw) -> tuple[str, dict[str, Any]]:
    if isinstance(raw, str):
        return raw, {}
    if isinstance(raw, dict) and len(raw) == 1:
        name, opts = next(iter(raw.items()))
        return str(name), dict(opts or {})
    return "?", {}


#_____________________________________________________________________________
def lane_of_step(raw) -> Optional[str]:
    """Map one session/dispatch step to a lane id."""
    name, opts = step_name_opts(raw)
    if name in HODO_NAMES:
        return LANE_HODO
    if name in D5_NAMES:
        return LANE_D5
    if name in DC_NAMES:
        if opts.get("bcin"):
            return LANE_BCIN
        return LANE_BCOUT
    return None


#_____________________________________________________________________________
def split_steps_by_lane(steps: list) -> dict[str, list]:
    """Preserve order within each lane; omit empty lanes."""
    out: dict[str, list] = {lane: [] for lane in LANE_ORDER}
    for raw in steps:
        lane = lane_of_step(raw)
        if lane is None:
            continue
        out[lane].append(raw)
    return {lane: rows for lane, rows in out.items() if rows}


#_____________________________________________________________________________
def lane_complete_for_deps(status: Optional[str]) -> bool:
    """True when lane work is complete for attach skip / prior-lane reuse.

    This does not mean the lane is approved for D5. In particular,
    awaiting_final_approval must not satisfy the D5 start gate.
    """
    return str(status or "") in COMPLETE_FOR_DEPS_STATUSES


#_____________________________________________________________________________
def normalize_status_for_deps(status: Optional[str]) -> str:
    """Map disk status to coordinator-facing value used in deps checks."""
    text = str(status or "")
    if lane_complete_for_deps(text):
        return "done"
    return text


#_____________________________________________________________________________
def d5_ready(
    lane_status: dict[str, str],
    lane_steps: dict[str, list],
    *,
    automatic: bool = False,
) -> bool:
    """Require approval of both DC lanes before d5 starts.

    In explicit automatic mode, a completed DC lane is accepted because that
    mode intentionally has no human approval step.
    """
    del lane_steps  # D5 always depends on both BcOut and BcIn.
    for lane in (LANE_BCOUT, LANE_BCIN):
        status = str(lane_status.get(lane) or "")
        if status == "approved":
            continue
        if automatic and status == "done":
            continue
        return False
    return True


#_____________________________________________________________________________
def parallel_ready_lanes(lane_steps: dict[str, list]) -> list[str]:
    """Lanes that can start immediately (not d5)."""
    return [lane for lane in (LANE_HODO, LANE_BCOUT, LANE_BCIN) if lane in lane_steps]


#_____________________________________________________________________________
def requested_lanes(steps: list) -> list[str]:
    """Lane ids implied by session/CLI steps, in LANE_ORDER."""
    split = split_steps_by_lane(steps)
    return [lane for lane in LANE_ORDER if lane in split]


#_____________________________________________________________________________
def is_busy_status(status: Optional[str]) -> bool:
    return str(status or "") in BUSY_STATUSES


#_____________________________________________________________________________
def is_running_status(status: Optional[str]) -> bool:
    return str(status or "") in RUNNING_STATUSES


#_____________________________________________________________________________
def is_held_status(status: Optional[str]) -> bool:
    return str(status or "") in HELD_STATUSES


#_____________________________________________________________________________
def busy_lanes(status_map: dict[str, str]) -> set[str]:
    """Lanes that are running or held (blocks full --force restart)."""
    return {
        str(lane)
        for lane, status in (status_map or {}).items()
        if is_busy_status(status)
    }


#_____________________________________________________________________________
def running_lanes(status_map: dict[str, str]) -> set[str]:
    """Lanes currently executing (cannot start/attach the same lane)."""
    return {
        str(lane)
        for lane, status in (status_map or {}).items()
        if is_running_status(status)
    }


#_____________________________________________________________________________
def held_lanes(status_map: dict[str, str]) -> set[str]:
    """Lanes waiting on decide (resume OK while other lanes run)."""
    return {
        str(lane)
        for lane, status in (status_map or {}).items()
        if is_held_status(status)
    }


#_____________________________________________________________________________
def stopped_lanes(status_map: dict[str, str]) -> set[str]:
    return {
        str(lane)
        for lane, status in (status_map or {}).items()
        if str(status or "") == "stopped"
    }


#_____________________________________________________________________________
def free_requested_lanes(
    want: list[str] | set[str], status_map: dict[str, str],
) -> list[str]:
    """Wanted lanes with no prior work (attach candidates).

    Stopped / held / complete / failed lanes need continue/resume, not attach.
    """
    want_set = {str(x) for x in want}
    out = []
    for lane in LANE_ORDER:
        if lane not in want_set:
            continue
        status = str((status_map or {}).get(lane) or "")
        if status in ATTACH_BLOCKED_STATUSES:
            continue
        out.append(lane)
    return out


#_____________________________________________________________________________
def overlap_lanes(want: list[str] | set[str], busy: set[str]) -> list[str]:
    """Busy lanes that the request also wants, in LANE_ORDER."""
    want_set = {str(x) for x in want}
    return [lane for lane in LANE_ORDER if lane in want_set and lane in busy]

#_____________________________________________________________________________
def _process_snapshot(pid):
    """Linux state/start time; distinguish missing processes from unreadable procfs."""
    try:
        fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], fields[19]
    except FileNotFoundError:
        return None
    except (OSError, IndexError):
        raise ValueError("process identity unavailable") from None


def process_identity(run=None):
    """Bind a dispatcher to a host and Linux process lifetime, not just a reused PID."""
    identity = {"host": socket.gethostname().split(".")[0], "pid": os.getpid()}
    if run is not None:
        identity["heartbeat"] = str(worker_heartbeat_path(run))
    try:
        snapshot = _process_snapshot(identity["pid"])
        if snapshot is not None:
            identity["start_ticks"] = snapshot[1]
        identity["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except (OSError, ValueError):
        pass
    return identity


def process_status(identity):
    """Return alive/dead/unknown; never infer that a remote worker died."""
    if not isinstance(identity, dict):
        return "unknown"
    host = identity.get("host")
    if not isinstance(host, str) or host.split(".")[0] != socket.gethostname().split(".")[0]:
        return "unknown"
    pid = identity.get("pid")
    ticks = identity.get("start_ticks")
    if type(pid) is not int or pid <= 0 or not str(ticks or "").isdigit():
        return "unknown"
    try:
        boot = identity.get("boot_id")
        if boot and boot != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
            return "dead"
        snapshot = _process_snapshot(pid)
    except (OSError, ValueError):
        return "unknown"
    if snapshot is None or snapshot[0] in ("Z", "X") or snapshot[1] != str(ticks):
        return "dead"
    return "alive"

#_____________________________________________________________________________
def worker_heartbeat_path(run):
    from . import config
    path = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
    if active_lane():
        path = path / "lanes" / active_lane()
    return path / "worker_heartbeat.json"


def heartbeat_status(identity, *, max_age=120.):
    """Shared heartbeat can show remote activity/loss; loss never proves process death."""
    import json
    from . import config
    if not isinstance(identity, dict) or not identity.get("heartbeat"):
        return "unknown"
    try:
        path = Path(identity["heartbeat"])
        if not path.resolve().is_relative_to((Path(config.OUTPUT_DIR)/"calib").resolve()):
            return "unknown"
        record = json.loads(path.read_text())
        if record.get("owner") != identity:
            return "unconfirmed"
        if record.get("status") == "stopped":
            return "stopped"
        age = time.time()-float(record["epoch"])
        if record.get("status") != "active":
            return "unconfirmed"
        if age > max_age:
            return "stale"
        return "active" if -30. <= age else "unconfirmed"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "unconfirmed"


def with_worker_heartbeat(function):
    """Keep a worker observable on shared storage while decode/fit/gate blocks."""
    @wraps(function)
    def wrapped(cfg, dry_run, *args, **kwargs):
        if dry_run:
            return function(cfg, dry_run, *args, **kwargs)
        from .calib_state_io import write_json
        owner = process_identity(cfg["run"])
        path = Path(owner["heartbeat"])
        stop = threading.Event()
        def publish(status):
            write_json(path, {"owner": owner, "status": status, "epoch": time.time()})
        def pulse():
            while not stop.wait(10.):
                try:
                    publish("active")
                except OSError:
                    # A lost storage connection is reported by the reader's age check.
                    pass
        publish("active")
        thread = threading.Thread(target=pulse, daemon=True)
        thread.start()
        try:
            return function(cfg, dry_run, *args, **kwargs)
        finally:
            stop.set()
            thread.join(timeout=2.)
            if not thread.is_alive():
                try:
                    publish("stopped")
                except OSError:
                    pass
    return wrapped

#_____________________________________________________________________________
def waiter_identity(state, run):
    """Recognize an older local waiter only when its command matches this run."""
    owner = state.get("gate_waiter_owner")
    if isinstance(owner, dict):
        return owner
    pid = state.get("gate_waiter_pid")
    if not state.get("gate_waiter") or type(pid) is not int or pid <= 0:
        return None
    try:
        arguments = (Path("/proc")/str(pid)/"cmdline").read_bytes().decode().split("\0")
        if len(arguments) < 3 or not arguments[1].endswith("/calib_dispatch.py"):
            return None
        if not any(f"run{int(run):05d}" in Path(arg).parts for arg in arguments[2:] if arg):
            return None
        snapshot = _process_snapshot(pid)
        if snapshot is None or snapshot[0] in ("Z", "X"):
            return None
        owner = process_identity()
        owner.update(pid=pid, start_ticks=snapshot[1])
        return owner
    except (OSError, ValueError):
        return None
