"""Pass history and the per-group decision of iterated calibrations (DC resi/reso, D5 pos).

One text file per run, chamber (or ALL), mode and particle in OUTPUT_DIR/calib/runXXXXX/:
  dc_<BLC1|BLC2|ALL>_<resi|reso>_<K|Pi>.txt (update_param.py), d5_pos_<K|Pi>.txt (run_d5.py)
one line per pass and group: time, group, measured value, state[, details].

States (lib/runner.py exit codes; several groups or runs give the worst,
  settled/check > written > skip > converged):
  converged  within the criterion; nothing written (0)
  settled    outside the criterion but not getting better over SETTLE_PASSES passes; nothing
             written, a person looks (3)
  written    params written; decode again and run once more (2)
  skipped    same apply already reflected in param; nothing written this pass (4)
  pending    apply planned (before write); not an exit state; not counted in settle history

`written` must be recorded only after a successful param write. Record `pending` first with
before=/after= content hashes, then write, then `written`. Idempotency uses apply_key
(input decode token + correction content hash), not fit ROOT mtime.
`previous_values` ignores pending so one apply is one measurement for settle.
"""
import datetime
import hashlib
import json
import math
import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))
from common.lib import config, runner  # noqa: E402

CONVERGED, SETTLED, WRITTEN, SKIPPED, PENDING = (
    "converged", "settled", "written", "skipped", "pending",
)
SETTLE_PASSES = 3
EXIT_CODE = {
    CONVERGED: runner.EXIT_OK,
    WRITTEN: runner.EXIT_NOT_CONVERGED,
    SETTLED: runner.EXIT_CHECK,
    SKIPPED: runner.EXIT_SKIP,
}

RESI_CONV_MM_BY_BLC = {"BLC1": 0.005, "BLC2": 0.005}
DC_CH_RESI_MIN_WRITES = 3
RESIDUAL_MINIMUM_WRITE_STEPS = frozenset({"dc_ch_resi", "d5_align"})


#_____________________________________________________________________________
def residual_threshold_mm(blc):
    """Convergence threshold in mm for the two BLC chambers."""
    try:
        return RESI_CONV_MM_BY_BLC[str(blc)]
    except KeyError:
        raise ValueError(f"unknown residual chamber: {blc!r}") from None


#_____________________________________________________________________________
def residual_minimum_write_required(step, pass_number):
    """Whether dc_ch_resi must write this converged residual pass."""
    try:
        pass_number = int(pass_number)
    except (TypeError, ValueError):
        return False
    return (str(step) in RESIDUAL_MINIMUM_WRITE_STEPS
            and 1 <= pass_number <= DC_CH_RESI_MIN_WRITES)


#_____________________________________________________________________________
def enforce_residual_minimum_writes(state, step, pass_number):
    """Keep an in-range dc_ch_resi correction writable for its first passes."""
    if state == CONVERGED and residual_minimum_write_required(step, pass_number):
        return WRITTEN
    return state


#_____________________________________________________________________________
def residual_resume_validation(progress_rows, lane, blc, history_lines):
    """Validate that the latest completed fine resi pass meets current policy."""
    threshold_mm = residual_threshold_mm(blc)
    lane_rows = [
        row for row in progress_rows
        if isinstance(row, dict)
        and row.get("event") == "substage"
        and row.get("step") == "dc_ch_resi"
        and row.get("lane") == lane
    ]
    if not lane_rows:
        return False, "no lane-specific dc_ch_resi progress record"

    def pass_number(row):
        match = re.fullmatch(r"resi\[pass=(\d+)\]", str(row.get("stage") or ""))
        return int(match.group(1)) if match else None

    terminal = lane_rows[-1]
    if (terminal.get("status") != "done" or terminal.get("rc") != 0
            or pass_number(terminal) is None):
        return False, "latest dc_ch_resi progress is not a successful completion"

    latest_start = None
    for index in range(len(lane_rows) - 1, -1, -1):
        if pass_number(lane_rows[index]) == 1:
            latest_start = index
            break
    if latest_start is None:
        return False, "completed pass sequence does not include pass 1"

    attempt = lane_rows[latest_start:]
    numbers = [pass_number(row) for row in attempt]
    last_pass = pass_number(terminal)
    if numbers != list(range(1, last_pass + 1)):
        return False, "latest dc_ch_resi pass sequence is incomplete"
    written_passes = sum(row.get("rc") == 2 for row in attempt[:-1])
    if written_passes < DC_CH_RESI_MIN_WRITES:
        return False, (
            f"latest dc_ch_resi completed with {written_passes} written pass(es); "
            f"current minimum is {DC_CH_RESI_MIN_WRITES}"
        )

    latest_measurement = None
    for line in history_lines:
        fields = line.split("\t") if "\t" in line else line.split()
        if len(fields) >= 4 and fields[1] == blc:
            latest_measurement = fields
    if latest_measurement is None:
        return False, f"no {blc} residual measurement record"
    try:
        final_correction_mm = float(latest_measurement[2])
    except (TypeError, ValueError):
        return False, f"invalid {blc} residual measurement value"
    if (latest_measurement[3] != CONVERGED or not math.isfinite(final_correction_mm)
            or abs(final_correction_mm) >= threshold_mm):
        return False, (
            f"latest {blc} residual record is not converged within "
            f"{threshold_mm * 1e3:.0f} um"
        )
    return True, (
        f"{written_passes} written pass(es), final {blc} correction "
        f"{final_correction_mm * 1e3:.3g} um < {threshold_mm * 1e3:.0f} um"
    )


#_____________________________________________________________________________
def history_path(run, group, mode, suffix):
    chamber = "ALL" if group == "ALL" else group[:4]
    return config.OUTPUT_DIR / "calib" / f"run{run:05d}" / f"dc_{chamber}_{mode}_{suffix}.txt"


#_____________________________________________________________________________
def previous_values(path, group):
    """Values of `group` measured since its last converged pass, oldest first.

    Journal `pending` lines are ignored; only completed pass states count toward settle.
    """
    values = []
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        f = line.split("\t") if "\t" in line else line.split()
        if len(f) >= 4 and f[1] == group:
            if f[3] == PENDING:
                continue
            values = [] if f[3] == CONVERGED else values + [float(f[2])]
    return values


#_____________________________________________________________________________
def decide(value, within, previous, not_better):
    """State of this pass; not_better(a, b) says pass b did not improve on pass a."""
    if within:
        return CONVERGED
    recent = previous[-(SETTLE_PASSES - 1):] + [value]
    if len(recent) == SETTLE_PASSES and all(not_better(a, b) for a, b in zip(recent, recent[1:])):
        return SETTLED
    return WRITTEN


#_____________________________________________________________________________
def decide_at(path, group, value, within, not_better):
    """Return the state for this pass without appending to the history file."""
    return decide(value, within, previous_values(path, group), not_better)


#_____________________________________________________________________________
def decide_pass(run, group, mode, suffix, value, within, not_better):
    """decide_at() on the DC history file of this run, group, mode and particle."""
    return decide_at(history_path(run, group, mode, suffix), group, value, within, not_better)


#_____________________________________________________________________________
def sha256_hex(data, n=16):
    """Short hex digest of bytes or str."""
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()[:n]


#_____________________________________________________________________________
def file_sha256(path, n=16):
    path = Path(path)
    return sha256_hex(path.read_bytes(), n=n)


#_____________________________________________________________________________
def input_token(path):
    """Id of an input ROOT (name + size + mtime_ns); stable across refit of the same decode."""
    path = Path(path)
    st = path.stat()
    return f"{path.name}:{st.st_size}:{st.st_mtime_ns}"


#_____________________________________________________________________________
def corr_token(mapping):
    """Hash of the numeric correction payload about to be applied."""
    payload = json.dumps(mapping, sort_keys=True, separators=(",", ":"), default=str)
    return sha256_hex(payload)


#_____________________________________________________________________________
def make_apply_key(input_tok, corr_tok):
    return f"input={input_tok}+corr={corr_tok}"


#_____________________________________________________________________________
def fit_token(path):
    """Legacy id of a fit ROOT (name + mtime_ns); for logs only, not apply checks."""
    path = Path(path)
    return f"{path.name}:{path.stat().st_mtime_ns}"


#_____________________________________________________________________________
def _detail_map(details):
    out = {}
    for part in details.split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


#_____________________________________________________________________________
def details_with_apply(apply_key, before=None, after=None, extra=""):
    """Build details: optional extra, apply=..., optional before=/after=."""
    parts = []
    if extra:
        parts.append(extra.strip())
    parts.append(f"apply={apply_key}")
    if before is not None:
        parts.append(f"before={before}")
    if after is not None:
        parts.append(f"after={after}")
    return " ".join(parts)


#_____________________________________________________________________________
def details_with_fit(fit_tok, param_path=None, extra=""):
    """Legacy details helper (fit= / param_mtime=). Prefer details_with_apply for new writes."""
    parts = []
    if extra:
        parts.append(extra.strip())
    parts.append(f"fit={fit_tok}")
    if param_path is not None and Path(param_path).exists():
        parts.append(f"param_mtime={Path(param_path).stat().st_mtime_ns}")
    return " ".join(parts)


APPLY_DONE = "done"
APPLY_NEEDED = "needed"
APPLY_MISMATCH = "mismatch"


#_____________________________________________________________________________
def apply_status(hist_path, group, apply_key, param_path):
    """How param_path relates to the newest journal entry for apply_key.

    Returns APPLY_DONE, APPLY_NEEDED, or APPLY_MISMATCH (content matches neither
    before nor after hashes — do not treat as successfully applied).
    """
    hist_path = Path(hist_path)
    param_path = Path(param_path)
    if not hist_path.exists() or not param_path.exists():
        return APPLY_NEEDED
    current = file_sha256(param_path)
    for line in reversed(hist_path.read_text().splitlines()):
        if not line.strip():
            continue
        fields = line.split("\t") if "\t" in line else line.split()
        if len(fields) < 4 or fields[1] != group:
            continue
        state = fields[3]
        details = fields[4] if len(fields) > 4 else ""
        dm = _detail_map(details)
        if dm.get("apply") == apply_key:
            before = dm.get("before")
            after = dm.get("after")
            if state == WRITTEN and after is not None:
                if after == current:
                    return APPLY_DONE
                if before is not None and before == current:
                    return APPLY_NEEDED
                return APPLY_MISMATCH
            if state == PENDING:
                if before is not None and before == current:
                    return APPLY_NEEDED
                if after is not None and after == current:
                    return APPLY_DONE
                return APPLY_MISMATCH
            if state == WRITTEN and after is None and before is not None:
                if before == current:
                    return APPLY_NEEDED
                return APPLY_MISMATCH
            continue
        if dm.get("fit") != apply_key or state != WRITTEN:
            continue
        if "param_mtime" not in dm:
            return APPLY_DONE
        try:
            pm = int(dm["param_mtime"])
        except ValueError:
            return APPLY_DONE
        return (
            APPLY_DONE if param_path.stat().st_mtime_ns >= pm else APPLY_NEEDED
        )
    return APPLY_NEEDED


#_____________________________________________________________________________
def already_applied(hist_path, group, apply_key, param_path):
    """True only when apply_status is APPLY_DONE."""
    return apply_status(hist_path, group, apply_key, param_path) == APPLY_DONE


#_____________________________________________________________________________
def record(path, group, value, state, details=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%dT%H:%M:%S}\t{group}\t{value:.6g}\t{state}"
                + (f"\t{details}" if details else "") + "\n")


#_____________________________________________________________________________
def judge_at(path, group, value, within, not_better, details=""):
    """Decide the state without recording (details ignored; kept for call-site compatibility)."""
    del details
    return decide_at(path, group, value, within, not_better)


#_____________________________________________________________________________
def judge(run, group, mode, suffix, value, within, not_better):
    """Decide on the DC history path without recording."""
    return decide_pass(run, group, mode, suffix, value, within, not_better)


#_____________________________________________________________________________
def exit_code(states):
    """Exit code of several groups (runner.worst; 0 when there are none)."""
    return runner.worst(EXIT_CODE[s] for s in states if s in EXIT_CODE)
