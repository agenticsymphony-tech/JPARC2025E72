"""Serialize calibration stages that share one run's mutable DCGEO file."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path

from . import config
from .calib_state_io import locked_path

LOCKED_RUNS_ENV = "E72_DCGEO_LOCKED_RUNS"


def lock_path(run, *, output_dir=None):
    """Return the shared workflow lock path for a run's DCGEO parameter."""
    root = Path(output_dir) if output_dir is not None else Path(config.OUTPUT_DIR)
    return root / "calib" / f"run{int(run):05d}" / "dcgeo_calibration"


@contextmanager
def lock_runs(runs, *, output_dir=None):
    """Hold run locks in numeric order and mark them for child processes."""
    run_numbers = sorted({int(run) for run in runs})
    previous = os.environ.get(LOCKED_RUNS_ENV)
    inherited = set(previous.split(",")) if previous else set()
    requested = {str(run) for run in run_numbers}
    missing = requested - inherited
    with ExitStack() as stack:
        for run in sorted(map(int, missing)):
            stack.enter_context(locked_path(lock_path(run, output_dir=output_dir)))
        os.environ[LOCKED_RUNS_ENV] = ",".join(sorted(inherited | requested, key=int))
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(LOCKED_RUNS_ENV, None)
            else:
                os.environ[LOCKED_RUNS_ENV] = previous


@contextmanager
def lock_run(run, *, output_dir=None):
    """Hold the DCGEO workflow lock unless an enclosing stage already owns it."""
    run = int(run)
    inherited = os.environ.get(LOCKED_RUNS_ENV, "").split(",")
    if str(run) in inherited:
        yield
        return
    with lock_runs((run,), output_dir=output_dir):
        yield


def serialized(function):
    """Protect a run-first callable for its full decode/fit/update sequence."""
    from functools import wraps

    @wraps(function)
    def wrapped(run, *args, **kwargs):
        with lock_run(run):
            return function(run, *args, **kwargs)

    return wrapped
