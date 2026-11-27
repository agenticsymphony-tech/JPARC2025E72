"""Thin wrappers so Slack (or other UIs) can drive calib_dispatch safely.

No arbitrary shell: defined ops only against a run's session YAML (or
extra_hdphc_iter for hdphc-again).
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from . import config
from .calib_state_io import locked_path, write_json
from .slack_bot_ensure import ensure_slack_bot  # noqa: F401  (re-export)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DISPATCH_SCRIPT = PROJECT_ROOT / "calibration" / "scripts" / "calib_dispatch.py"
EXTRA_HDPHC_SCRIPT = PROJECT_ROOT / "calibration" / "scripts" / "extra_hdphc_iter.py"
OPS = (
    "status", "stop", "resume", "approve", "revoke",
    "hold", "decide", "hdphc-again", "flag", "clear",
    "proceed", "retry", "resi-again", "gate-stop",
    "phc-go", "phc-range", "phc-finish", "d5-again",
)
DECIDE_ACTIONS = ("refit", "continue", "resi-again")
DEDUP_SECONDS = 5
USAGE = (
    "usage: /calib status|stop|resume|approve|revoke|hdphc-again <run> | "
    "hold <run> <reason...> | decide <run> refit|continue|resi-again | "
    "proceed|retry|resi-again|gate-stop|phc-finish <run> | "
    "d5-again <run:subject_sha> | "
    "phc-range <run> <det> <first> <last> | phc-go <run> | "
    "flag <run> <mode> <det> <channel> <reason...> | "
    "clear <run> <mode> <det> <channel>"
)


#_____________________________________________________________________________
def session_yml(run: int) -> Path:
    return Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "calib_session.yml"


#_____________________________________________________________________________
def ops_state_path(run: int) -> Path:
    return Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "slack_bot_ops.json"


#_____________________________________________________________________________
def resume_log_path(run: int) -> Path:
    return Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "slack_bot_resume.log"


#_____________________________________________________________________________
def hdphc_again_log_path(run: int) -> Path:
    return (
        Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
        / "slack_bot_hdphc_again.log"
    )


#_____________________________________________________________________________
def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#_____________________________________________________________________________
def parse_calib_text(
    text: str,
) -> tuple[Optional[str], Optional[int], str, dict[str, Any]]:
    """Parse slash text. Returns (op, run, error, extras).

    extras may include reason (hold) or action (decide).
    """
    parts = (text or "").strip().split()
    if not parts:
        return None, None, USAGE, {}
    op = parts[0].lower()
    if op not in OPS:
        return None, None, f"unsupported op {parts[0]!r}; {USAGE}", {}

    if op == "hold":
        if len(parts) < 3:
            return None, None, "usage: /calib hold <run> <reason...>", {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        reason = " ".join(parts[2:]).strip()
        if not reason:
            return None, None, "hold requires a non-empty reason", {}
        return op, run, "", {"reason": reason}

    if op == "decide":
        if len(parts) != 3:
            return None, None, "usage: /calib decide <run> refit|continue|resi-again", {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        action = parts[2].lower()
        if action not in DECIDE_ACTIONS:
            return None, None, f"decide action must be refit|continue|resi-again, got {parts[2]!r}", {}
        return op, run, "", {"action": action}

    if op == "flag":
        if len(parts) < 6:
            return None, None, (
                "usage: /calib flag <run> <mode> <det> <channel> <reason...>"
            ), {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        reason = " ".join(parts[5:]).strip()
        if not reason:
            return None, None, "flag requires a non-empty reason", {}
        return op, run, "", {
            "mode": parts[2],
            "det": parts[3],
            "channel": parts[4],
            "reason": reason,
        }

    if op == "clear":
        if len(parts) != 5:
            return None, None, (
                "usage: /calib clear <run> <mode> <det> <channel>"
            ), {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        return op, run, "", {
            "mode": parts[2],
            "det": parts[3],
            "channel": parts[4],
        }

    if op == "phc-go":
        if len(parts) != 2:
            return None, None, "usage: /calib phc-go <run>", {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        return op, run, "", {}

    if op == "phc-range":
        if len(parts) != 5:
            return None, None, (
                "usage: /calib phc-range <run> <det> <first> <last>"
            ), {}
        try:
            run = int(parts[1])
        except ValueError:
            return None, None, f"run must be an integer, got {parts[1]!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        try:
            first = int(parts[3])
            last = int(parts[4])
        except ValueError:
            return None, None, "first/last must be integers", {}
        if first > last:
            return None, None, f"first ({first}) > last ({last})", {}
        return op, run, "", {
            "det": parts[2],
            "first": first,
            "last": last,
        }

    if len(parts) != 2:
        return None, None, USAGE, {}
    token = parts[1]
    extras: dict[str, Any] = {}
    if op in ("approve", "revoke", "d5-again") and ":" in token:
        run_s, sha = token.split(":", 1)
        try:
            run = int(run_s)
        except ValueError:
            return None, None, f"run must be an integer, got {run_s!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        sha = sha.strip()
        if not sha:
            return None, None, f"{op} subject_sha after ':' must be non-empty", {}
        extras["subject_sha"] = sha
        return op, run, "", extras
    if op in ("proceed", "retry", "resi-again", "gate-stop", "phc-finish") and ":" in token:
        run_s, hold_id = token.split(":", 1)
        try:
            run = int(run_s)
        except ValueError:
            return None, None, f"run must be an integer, got {run_s!r}", {}
        if run < 1:
            return None, None, "run must be >= 1", {}
        hold_id = hold_id.strip()
        if not hold_id:
            return None, None, (
                f"{op} hold_id after ':' must be non-empty"
            )
        extras["hold_id"] = hold_id
        return op, run, "", extras
    try:
        run = int(token)
    except ValueError:
        return None, None, f"run must be an integer, got {token!r}", {}
    if run < 1:
        return None, None, "run must be >= 1", {}
    return op, run, "", extras


#_____________________________________________________________________________
def user_channel_allowed(
    bot_cfg: dict[str, Any], user_id: str, channel_id: str,
) -> bool:
    users = bot_cfg.get("allowed_user_ids") or []
    channels = bot_cfg.get("allowed_channel_ids") or []
    return user_id in users and channel_id in channels


#_____________________________________________________________________________
def check_dedup(
    run: int, op: str, user_id: str, *, window_s: int = DEDUP_SECONDS, request_key: str = "",
) -> tuple[bool, str]:
    """Return (is_duplicate, message)."""
    path = ops_state_path(run)
    if not path.is_file():
        return False, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, ""
    if not isinstance(data, dict):
        return False, ""
    if data.get("op") != op or data.get("user_id") != user_id or data.get("request_key", "") != request_key:
        return False, ""
    try:
        last = float(data.get("epoch") or 0)
    except (TypeError, ValueError):
        return False, ""
    if time.time() - last > window_s:
        return False, ""
    return True, f"dedup: {op} run{run:05d} within {window_s}s (ignored)"


#_____________________________________________________________________________
def record_op(run: int, op: str, user_id: str, *, request_key: str = "") -> None:
    path = ops_state_path(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "op": op,
        "user_id": user_id,
        "request_key": request_key,
        "epoch": time.time(),
        "at": _utc_now(),
    }
    with locked_path(path):
        write_json(path, payload)


#_____________________________________________________________________________
def session_wants_kaon(run: int) -> bool:
    path = session_yml(run)
    if not path.is_file():
        return False
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return False
    if not isinstance(doc, dict):
        return False
    if doc.get("kaon") is True:
        return True
    particle = str(doc.get("calib_particle") or "").lower()
    return particle == "kaon"


#_____________________________________________________________________________
def _spawn_background(cmd: list[str], log_path: Path, label: str, run: int) -> tuple[bool, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        log_file = log_path.open("a", encoding="utf-8")
    except OSError as exc:
        return False, f"cannot open {label} log: {type(exc).__name__}"
    try:
        log_file.write(f"\n--- {label} {_utc_now()} ---\n")
        log_file.flush()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            return False, f"{label} spawn failed: {type(exc).__name__}"
    finally:
        log_file.close()
    return True, (
        f"{label} started run{run:05d} pid={proc.pid}; "
        f"follow {log_path.name}"
    )


#_____________________________________________________________________________
def _phc_refit_after_conf(
    run: int,
    *,
    background_resume: bool,
    timeout_s: float,
    user_id: Optional[str],
) -> tuple[bool, str]:
    """decide refit after phc_conf was updated; resume only if no waiter."""
    targets = []
    for path in _dispatch_state_candidates(run):
        state = _read_state_file(path) or {}
        hold = state.get("hold") or {}
        if (state.get("status") == "held"
                and hold.get("step") in ("hodo", "hodo_hdphc")
                and hold.get("source") == "exit_check"):
            targets.append(hold)
    if len(targets) != 1 or not targets[0].get("id"):
        return False, "PHC refit requires exactly one held Hodo PHC step"
    return run_dispatch(
        "retry", run, hold_id=targets[0]["id"],
        background_resume=background_resume,
        timeout_s=timeout_s, user_id=user_id,
    )


#_____________________________________________________________________________
def apply_phc_range(
    run: int,
    det: str,
    first: int,
    last: int,
    *,
    user_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Write one hand range and refresh the Slack ask message (no auto-refit)."""
    from . import phc_range_gate

    _ = user_id
    proposal = phc_range_gate.read_proposal(run)
    suffix = "Pi"
    if proposal and str(proposal.get("suffix") or "") in ("Pi", "K"):
        suffix = str(proposal["suffix"])
    elif session_wants_kaon(run):
        suffix = "K"
    try:
        key = phc_range_gate.upsert_phc_conf(
            run, suffix, det, first, last,
        )
    except ValueError as error:
        return False, str(error)
    rows = []
    if proposal and isinstance(proposal.get("proposals"), list):
        rows = [r for r in proposal["proposals"] if isinstance(r, dict)]
    ok_upd, upd_msg = phc_range_gate.update_phc_ask_slack(run)
    upd_note = upd_msg if ok_upd else f"slack update: {upd_msg}"
    if not rows:
        return True, (
            f"wrote {key} (no open proposal; {upd_note}; "
            f"/calib phc-go {int(run)} when ready)"
        )
    missing = phc_range_gate.missing_proposal_dets(run, suffix, rows)
    if missing:
        return True, (
            f"wrote {key}; still need: {', '.join(missing)} "
            f"({upd_note}; then /calib phc-go {int(run)})"
        )
    return True, (
        f"wrote {key}; all proposal dets set ({upd_note}). "
        f"Press Go or /calib phc-go {int(run)}"
    )


#_____________________________________________________________________________
def apply_phc_go(
    run: int,
    *,
    background_resume: bool = True,
    timeout_s: float = 30.0,
    user_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Refit using manual ranges first, otherwise this session's displayed proposal."""
    from . import phc_range_gate

    proposal = phc_range_gate.read_proposal(run)
    if not proposal:
        return False, f"no {phc_range_gate.PROPOSAL_NAME} for run{int(run):05d}"
    suffix = str(proposal.get("suffix") or "")
    if suffix not in ("Pi", "K"):
        return False, f"proposal suffix must be Pi|K, got {suffix!r}"
    rows = proposal.get("proposals") or []
    if not isinstance(rows, list) or not rows:
        return False, "proposal has no detectors"
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return False, "proposal has no valid detectors"
    ranges, missing = {}, []
    for row in rows:
        det = str(row.get("det") or "")
        try:
            hand = phc_range_gate.read_hand_range(run, suffix, det)
        except (OSError, ValueError) as error:
            return False, f"invalid PHC configuration: {error}"
        first, last = row.get("first"), row.get("last")
        if hand is not None:
            ranges[det] = list(hand)
        elif type(first) is int and type(last) is int and 0 <= first <= last < config.NUM_OF_CH.get(det, 0):
            ranges[det] = [first, last]
        else:
            missing.append(det)
    if missing:
        phc_range_gate.update_phc_ask_slack(run)
        return False, (
            f"ranges still missing for: {', '.join(missing)} "
            f"(Custom / /calib phc-range {int(run)} <det> <first> <last>)"
        )
    # Clear ask + mark session-confirmed so later iters skip range UI;
    # restart / round1 clear drops confirmed so a re-run asks again.
    was_confirmed = phc_range_gate.is_range_confirmed(run)
    previous_confirmation = (
        phc_range_gate.confirmed_path(run).read_text()
        if phc_range_gate.confirmed_path(run).is_file() else None
    )
    phc_range_gate.clear_proposal(run)
    phc_range_gate.set_range_confirmed(run, suffix=suffix, ranges=ranges)
    from . import channel_flags
    detectors = {str(row.get("det") or "") for row in rows}
    resolved_flags = [
        row for row in channel_flags.open_needs_review(run, mode="hdphc")
        if row.get("source") == "auto" and row.get("det") in detectors
        and str(row.get("reason") or "").startswith("phc_range_proposal:")
    ]
    for row in resolved_flags:
        channel_flags.clear_channel(
            run, mode="hdphc", det=row["det"], channel=row["channel"],
            reason="PHC range confirmed by Go",
        )
    ok, msg = _phc_refit_after_conf(
        run,
        background_resume=background_resume,
        timeout_s=timeout_s,
        user_id=user_id,
    )
    if not ok:
        for row in resolved_flags:
            channel_flags.append_flag(
                run, family=row["family"], mode=row["mode"], det=row["det"],
                channel=row["channel"], source=row["source"],
                reason=row["reason"], status=row["status"],
            )
        phc_range_gate.write_proposal(run, proposal)
        if previous_confirmation is not None:
            phc_range_gate.confirmed_path(run).write_text(previous_confirmation)
        elif not was_confirmed:
            phc_range_gate.clear_range_confirmed(run)
    return ok, f"phc-go; {msg}"


#_____________________________________________________________________________
def apply_phc_finish(run, *, hold_id, user_id=None, background_resume=True, timeout_s=30.0):
    """Finish iterations at a successful PHC gate, then run the existing adopt/QA stage."""
    from . import hodo_hdphc_rounds
    if not hold_id:
        return False, "終了するPHCの確認ボタンを指定してください。"
    path, state = _find_held_state(run, hold_id)
    if path is None or state is None:
        return False, "このPHC確認は既に無効です。最新の確認メッセージを使ってください。"
    with locked_path(path):
        state = _read_state_file(path) or {}
        hold = state.get("hold") or {}
        if (state.get("status") != "held" or hold.get("id") != hold_id
                or state.get("step") != "hodo_hdphc" or state.get("rc") != 0
                or hold.get("source") != "step_gate"):
            return False, "更新・幅評価が完了したPHCラウンドだけ、採用して終了できます。"
        try:
            journal = hodo_hdphc_rounds.load_journal(run)
            if not journal or int(journal[-1]["round"]) != int((state.get("opts") or {}).get("hdphc_round", 0)):
                return False, "現在ラウンドの評価記録を確認できません。"
            record = hodo_hdphc_rounds.request_finish(run, hold_id=hold_id, user_id=user_id)
        except (ValueError, KeyError, OSError) as exc:
            return False, str(exc)
        sys.path.insert(0, str(DISPATCH_SCRIPT.parent))
        import calib_dispatch as cd
        cd.apply_decide(run, "continue", hold_id=hold_id, user_id=user_id,
                        note="User finished PHC iterations; adopt the best scored round and generate QA")
        cd.append_hold_journal(run, {"event": "phc_finish_requested", "lane": "hodo", **record})
        waiter = bool(state.get("gate_waiter"))
    if waiter:
        return True, f"第{record['completed_round']}回で反復を終了し、第{record['best_round']}回を採用してQAを作成します。"
    ok, message = run_dispatch("resume", run, lane=(path.parent.name if path.parent.parent.name == "lanes" else None),
                               background_resume=background_resume, timeout_s=timeout_s, user_id=user_id)
    return ok, f"最良値の採用・QAへ再開: {message}"


#_____________________________________________________________________________
def run_dispatch(
    command: str,
    run: int,
    *,
    background_resume: bool = True,
    timeout_s: float = 30.0,
    user_id: Optional[str] = None,
    reason: Optional[str] = None,
    action: Optional[str] = None,
    mode: Optional[str] = None,
    det: Optional[str] = None,
    channel: Optional[str] = None,
    subject_sha: Optional[str] = None,
    first: Optional[int] = None,
    last: Optional[int] = None,
    hold_id: Optional[str] = None,
    lane: Optional[str] = None,
) -> tuple[bool, str]:
    """Run a defined calib op for the run's session YAML (or extra hdphc)."""
    if command not in OPS:
        return False, f"unsupported command {command!r}"
    yml = session_yml(run)
    if not yml.is_file():
        return False, (
            f"no session YAML for run{run:05d}: {yml.name} "
            f"(run calib_session.py init first)"
        )

    if command == "d5-again":
        if not subject_sha:
            return False, "d5-again requires the latest final-QA button (run:subject_sha)"
        try:
            sys.path.insert(0, str(DISPATCH_SCRIPT.parent))
            import calib_dispatch as cd
            _, resume_cfg = cd.load_config(yml)
            state, repeat_lane = cd.apply_d5_again(
                run, subject_sha, user_id=user_id, resume_cfg=resume_cfg,
            )
        except SystemExit as exc:
            return False, (
                f"d5-again refused (exit={exc.code}); verify the saved session/plan "
                "and use the latest final QA"
            )
        except Exception as exc:
            return False, f"d5-again failed: {type(exc).__name__}: {exc}"
        ok, message = run_dispatch(
            "resume", run, background_resume=background_resume,
            timeout_s=timeout_s, user_id=user_id, lane=repeat_lane or None,
        )
        prefix = f"D5追加反復{state.get('d5_repeat_round', 1)}回目"
        if not ok:
            return False, (
                f"{prefix}を準備しましたが再開できませんでした: {message}。"
                "停止状態から明示的にresumeしてください。最終承認はしていません。"
            )
        return True, (
            f"{prefix}を開始します。現在の定数から最後の位置合わせを再実行し、"
            f"新しいQAで改めて手動承認を待ちます。{message}"
        )

    if command == "phc-finish":
        return apply_phc_finish(run, hold_id=hold_id, user_id=user_id,
                                background_resume=background_resume, timeout_s=timeout_s)

    if command == "phc-go":
        return apply_phc_go(
            run,
            background_resume=background_resume,
            timeout_s=timeout_s,
            user_id=user_id,
        )

    if command == "phc-range":
        if not det or first is None or last is None:
            return False, "phc-range requires det first last"
        return apply_phc_range(
            run, str(det), int(first), int(last),
            user_id=user_id,
        )

    if command == "hdphc-again":
        if not EXTRA_HDPHC_SCRIPT.is_file():
            return False, f"missing script: {EXTRA_HDPHC_SCRIPT}"
        cmd = [sys.executable, str(EXTRA_HDPHC_SCRIPT), str(run)]
        if session_wants_kaon(run):
            cmd.append("--kaon")
        if background_resume:
            return _spawn_background(
                cmd, hdphc_again_log_path(run), "hdphc-again", run,
            )
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return False, f"hdphc-again timed out after {timeout_s:.0f}s"
        except OSError as exc:
            return False, f"hdphc-again failed: {type(exc).__name__}"
        text = ((result.stdout or "") + (result.stderr or "")).strip()
        if len(text) > 1800:
            text = "…\n" + text[-1800:]
        if not text:
            text = f"hdphc-again exit={result.returncode}"
        return result.returncode == 0, text

    if not DISPATCH_SCRIPT.is_file():
        return False, f"missing dispatcher: {DISPATCH_SCRIPT}"
    dispatch_cmd = {
        "flag": "flag-channel",
        "clear": "clear-channel",
    }.get(command, command)
    cmd = [sys.executable, str(DISPATCH_SCRIPT), dispatch_cmd, str(yml)]
    if command == "resume" and lane:
        cmd += ["--lane", lane]
    if command == "decide" and user_id:
        cmd += ["--user-id", user_id]
    if command in ("approve", "revoke"):
        if command == "approve":
            cmd += ["--via", "slack"]
            if user_id:
                cmd += ["--user-id", str(user_id)]
        if subject_sha:
            cmd += ["--subject-sha", str(subject_sha)]
    if command == "hold":
        if not reason or not str(reason).strip():
            return False, "hold requires a reason"
        cmd += ["--reason", str(reason).strip()]
    if command == "decide":
        if action not in DECIDE_ACTIONS:
            return False, f"decide requires action refit|continue|resi-again, got {action!r}"
        cmd += ["--action", str(action)]
    if command in ("flag", "clear"):
        if not mode or not det or not channel:
            return False, f"{command} requires mode det channel"
        cmd += ["--mode", str(mode), "--det", str(det), "--channel", str(channel)]
        if command == "flag":
            if not reason or not str(reason).strip():
                return False, "flag requires a reason"
            cmd += ["--reason", str(reason).strip()]
        elif reason:
            cmd += ["--reason", str(reason).strip()]

    if command in ("proceed", "retry", "resi-again", "gate-stop"):
        ok_gate, msg_gate = _require_matching_hold(run, hold_id)
        if not ok_gate:
            return False, msg_gate

    if command == "resi-again":
        path_h, st = _find_held_state(run, hold_id)
        hold = (st or {}).get("hold") or {}
        opts = (st or {}).get("opts") or {}
        from . import calib_approval
        if (not path_h
                or not calib_approval.step_can_repeat_resi(hold.get("step"), opts)):
            return False, "resi-again is available only at a resi-capable step gate"
        if hold.get("source") != "step_gate" or not (st or {}).get("gate_waiter"):
            return False, "resi-again requires the active in-process step gate"
        try:
            sys.path.insert(0, str(DISPATCH_SCRIPT.parent))
            import calib_dispatch as cd  # noqa: WPS433
            cd.apply_decide(
                run, "resi-again", note="", hold_id=hold_id, user_id=user_id,
            )
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if code != 0:
                return False, f"resi-again: decide exited {code}"
        except Exception as exc:
            return False, f"resi-again: {type(exc).__name__}: {exc}"
        return True, (
            "resi-again accepted; the active waiter will decode and repeat "
            "calibration from resi onward"
        )

    if command in ("proceed", "retry"):
        action = "continue" if command == "proceed" else "refit"
        path_h, st = _find_held_state(run, hold_id)
        if st is None:
            # Legacy: top-level held without hold_id.
            st = _read_dispatch_state(run)
            path_h = (
                Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
                / "calib_dispatch_state.json"
            )
        waiter = bool(
            isinstance(st, dict)
            and st.get("gate_waiter")
            and isinstance(st.get("hold"), dict)
        )
        if action == "continue":
            from . import calib_approval
            blocked_reason = calib_approval.continue_block_reason(run, (st or {}).get("hold") or {})
            if blocked_reason:
                return False, blocked_reason
        # Prefer in-process decide so lane state files are updated by hold_id.
        decided = None
        try:
            sys.path.insert(0, str(DISPATCH_SCRIPT.parent))
            import calib_dispatch as cd  # noqa: WPS433
            decided = cd.apply_decide(
                run, action, note="", hold_id=hold_id, user_id=user_id,
            )
            if isinstance(decided, dict):
                waiter = bool(decided.get("gate_waiter"))
            ok_d, msg_d = True, f"decide {action}"
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            ok_d, msg_d = code == 0, f"decide exited {code}"
        except Exception as exc:
            ok_d, msg_d = False, f"{type(exc).__name__}: {exc}"
        if not ok_d:
            return False, f"{command}: decide {action} failed: {msg_d}"
        if waiter:
            from . import calib_lanes
            if calib_lanes.process_status((decided or st).get("gate_waiter_owner")) == "unknown":
                return True, (
                    f"{command}: decide {action} recorded; worker location/liveness is unverified; "
                    "waiting for a state update (no resume). Check the log if it does not start."
                )
            return True, (
                f"{command}: decide {action}; "
                f"in-process waiter will continue (no resume)"
            )
        ok_r, msg_r = run_dispatch(
            "resume", run,
            background_resume=background_resume,
            timeout_s=timeout_s,
            user_id=user_id,
            lane=(path_h.parent.name if path_h is not None
                  and path_h.parent.parent.name == "lanes" else None),
        )
        if not ok_r:
            return False, f"{command}: decide {action} ok; resume failed: {msg_r}"
        return True, f"{command}: decide {action}; {msg_r}"

    if command == "gate-stop":
        path_h, st = _find_held_state(run, hold_id)
        if not isinstance(st, dict) or path_h is None:
            return False, f"no held dispatch state for run{run:05d}"
        with locked_path(path_h):
            st = _read_state_file(path_h) or {}
            if st.get("status") != "held" or (hold_id and
                    (st.get("hold") or {}).get("id") != hold_id):
                return False, "hold changed before gate-stop"
            hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
            source = hold.get("source")
            if source not in ("step_gate", "exit_check"):
                return False, (
                    f"gate-stop requires hold.source=step_gate|exit_check, "
                    f"got {source!r}"
                )
            hold = dict(hold)
            hold["decision"] = "stop"
            hold["decided_at"] = _utc_now()
            hold["user_id"] = user_id
            st["hold"] = hold
            st["updated_at"] = _utc_now()
            _write_state_file(path_h, st)
            return True, (
                f"stopped at {source} "
                f"(step={hold.get('step')} index={hold.get('index')} "
                f"lane={hold.get('lane')}). "
                f"Hand-fix then /calib retry {run} or "
                f"/calib decide {run} refit|continue"
            )

    if command == "resume" and background_resume:
        return _spawn_background(cmd, resume_log_path(run), "resume", run)

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, f"{command} timed out after {timeout_s:.0f}s"
    except OSError as exc:
        return False, f"{command} failed: {type(exc).__name__}"
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    if command == "status":
        summary = _status_summary_line(run)
        if summary:
            text = (summary + "\n" + text) if text else summary
    if len(text) > 1800:
        text = "…\n" + text[-1800:]
    if not text:
        text = f"{command} exit={result.returncode}"
    return result.returncode == 0, text


#_____________________________________________________________________________
def _dispatch_state_candidates(run: int) -> list[Path]:
    base = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
    out = [base / "calib_dispatch_state.json"]
    lanes = base / "lanes"
    if lanes.is_dir():
        out.extend(sorted(lanes.glob("*/calib_dispatch_state.json")))
    return out


#_____________________________________________________________________________
def _read_state_file(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


#_____________________________________________________________________________
def _read_dispatch_state(run: int) -> Optional[dict[str, Any]]:
    return _read_state_file(
        Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
        / "calib_dispatch_state.json"
    )


#_____________________________________________________________________________
def _find_held_state(
    run: int, hold_id: Optional[str] = None,
) -> tuple[Optional[Path], Optional[dict[str, Any]]]:
    """Find a held dispatch state (top-level or lane), optionally by hold.id."""
    hold_id = str(hold_id or "").strip()
    held: list[tuple[Path, dict[str, Any]]] = []
    for path in _dispatch_state_candidates(run):
        st = _read_state_file(path)
        if not st or st.get("status") != "held":
            continue
        hold = st.get("hold") if isinstance(st.get("hold"), dict) else {}
        if hold_id and str(hold.get("id") or "") != hold_id:
            continue
        if hold_id:
            return path, st
        held.append((path, st))
    if not hold_id and len(held) == 1:
        return held[0]
    if not hold_id and len(held) > 1:
        return None, None
    return None, None


#_____________________________________________________________________________
def _require_matching_hold(
    run: int, hold_id: Optional[str],
) -> tuple[bool, str]:
    """When hold_id is set, require a held state (lane or top) with that id."""
    if not hold_id:
        return True, ""
    path, st = _find_held_state(run, hold_id)
    if not isinstance(st, dict) or path is None:
        return False, (
            "stale step gate (hold id mismatch or not held); "
            "use the latest Slack message"
        )
    return True, ""


#_____________________________________________________________________________
def _write_state_file(path: Path, st: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, st)


#_____________________________________________________________________________
def _status_summary_line(run: int) -> str:
    """Prefix Slack status with hold + approval summary from dispatch state."""
    from . import calib_approval

    path = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "calib_dispatch_state.json"
    if not path.is_file():
        return ""
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(st, dict):
        return ""
    calib_approval.reconcile_stale_approval(int(run))
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        st = {}
    if not isinstance(st, dict):
        return ""
    hold = st.get("hold") if isinstance(st.get("hold"), dict) else None
    bits = [
        f"status={calib_approval.effective_status(st) or st.get('status')}",
        f"hold_requested={bool(st.get('hold_requested'))}",
    ]
    if hold:
        bits.append(
            f"hold.source={hold.get('source')} "
            f"decision={hold.get('decision')!r} "
            f"reason={hold.get('reason')!r}"
        )
    else:
        bits.append("hold=none")
    bits.append(calib_approval.approval_summary(st))
    return " ".join(bits)
