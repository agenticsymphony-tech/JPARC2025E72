"""Maintain a read-only calibration summary in each existing Slack parent message."""
from __future__ import annotations

import atexit
import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import calib_approval, config, slack_notify
from .calib_state_io import locked_path

POLL_SECONDS = 30.0
LANES = ("hodo", "bcin", "bcout", "d5")
LABELS = {"hodo": "Hodo", "bcin": "BcIn / BLC1", "bcout": "BcOut / BLC2", "d5": "D5"}
_stop = None


#_____________________________________________________________________________
def read_object(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


#_____________________________________________________________________________
def phase_of(state):
    status = calib_approval.effective_status(state)
    hold = state.get("hold") or {}
    if state.get("approval_mode") == "auto":
        if status == "done":
            return "auto_done", "✅ 自動処理完了（承認不要）"
        if status in ("held", "stopped", "failed"):
            return "stopped", "❌ 自動処理失敗（ログ参照）"
    if status == "approved":
        return "approved", "✅ 承認済み"
    if status == "awaiting_final_approval":
        return "awaiting", "☑ レーン最終承認待ち"
    if status == "done":
        return "complete", "✅ 較正完了"
    if status == "held":
        if hold.get("decision") == "stop":
            return "stopped", "⏸ 停止中（ユーザー操作）"
        if hold.get("decision") in ("continue", "refit"):
            return "running", "▶ 再開要求を受け付け済み"
        if state.get("rc") == 3 or hold.get("source") == "exit_check":
            return "check", "⚠ 要確認・停止中"
        return "waiting", "🟡 確認待ち"
    if status == "running":
        if state.get("stop_requested"):
            return "running", "▶ 停止要求中（現在の処理終了待ち）"
        return "running", "▶ 実行中"
    if status in ("stopped", "failed"):
        if state.get("rc") == 1:
            return "stopped", "❌ エラーで停止"
        return "stopped", "⏸ 停止中"
    return "pending", "開始待ち" if status else "状態記録なし"


#_____________________________________________________________________________
def overall_phase(phases):
    if not phases:
        return "状態記録なし"
    if "auto_done" in phases and all(p in ("auto_done", "approved") for p in phases):
        return "✅ 自動処理完了（承認不要）"
    if "complete" in phases and all(p in ("complete", "approved") for p in phases):
        return "✅ 較正完了"
    if all(p == "approved" for p in phases):
        return "✅ 承認済み"
    if "check" in phases:
        return "⚠ 要確認あり" + ("・ほかのレーンは実行中" if "running" in phases else "")
    if "awaiting_cancelled" in phases:
        return "⏸ 中止・ユーザー相談待ち"
    if "waiting" in phases:
        return "🟡 確認待ちあり" + ("・ほかのレーンは実行中" if "running" in phases else "")
    if "running" in phases:
        return "▶ 実行中" + ("・停止中のレーンあり" if "stopped" in phases else "")
    if "stopped" in phases:
        return "⏸ 停止中" + ("・処理完了のレーンあり" if "awaiting" in phases else "")
    if "awaiting" in phases and all(p in ("awaiting", "approved") for p in phases):
        return "☑ 処理完了・最終承認待ち"
    return "開始待ち"


#_____________________________________________________________________________
def progress_tail(directory):
    """Bound I/O even when a long calibration has a large journal."""
    try:
        with (directory / "progress.jsonl").open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 65536))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


#_____________________________________________________________________________
def summary_text(run):
    directory = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}"
    parent = read_object(directory / "calib_dispatch_state.json")
    states = {lane: read_object(directory / "lanes" / lane / "calib_dispatch_state.json") for lane in LANES}
    states = {lane: state for lane, state in states.items() if state}
    # Actual lane records take precedence over a coordinator's cached status map.
    for lane, status in (parent.get("lanes") or {}).items():
        if lane in LANES and lane not in states:
            states[lane] = {"status": status}
    if not states and parent:
        states = {"calib": parent}
    global_approved = (parent.get("status") == "approved" and bool(states)
                       and all(phase_of(state)[0] in ("awaiting", "approved") for state in states.values()))
    phases = []
    lines = []
    stamps = [str(parent["updated_at"])] if global_approved and parent.get("updated_at") else []
    latest = {}
    for row in progress_tail(directory):
        if row.get("event") == "substage":
            latest[row.get("lane") or "calib"] = row
    for lane in (*LANES, "calib"):
        state = states.get(lane)
        if not state:
            continue
        phase, label = phase_of(state)
        if phase == "awaiting":
            try:
                subject = calib_approval.build_subject(run, state)
                subject_sha = calib_approval.subject_sha(subject)
                action = (slack_notify.load_state(run).get("failures") or {}).get(
                    f"awaiting_final_approval:{subject_sha[:8]}",
                )
                if "【中止】" in str((action or {}).get("text") or ""):
                    phase = "awaiting_cancelled"
                    label = "⏸ 処理完了・承認投稿を中止（再開相談待ち）"
            except (OSError, ValueError, TypeError, KeyError):
                pass
        if global_approved:
            phase, label = "approved", "✅ 承認済み"
        phases.append(phase)
        title = calib_approval.stage_title(str(state.get("step") or ""), state.get("opts"))
        if lane == "d5" and phase in ("awaiting", "approved", "stopped"):
            try:
                marker = (directory / "d5_converged.txt").read_text().strip()
                count = int(marker.removeprefix("pass="))
                title = f"第{count}周回で収束"
            except (OSError, ValueError):
                pass
        line = f"*{LABELS.get(lane, '較正')}*：{label}" + (f"｜{title}" if title else "")
        row = latest.get(lane)
        if phase == "running" and row and str(row.get("at") or "") >= str(state.get("updated_at") or ""):
            stage = str(row.get("stage") or "")
            if stage:
                prefix = stage.split("[", 1)[0]
                detail = {"ref": "基準の準備", "pos": "位置補正", "bcin_resi": "BLC1 residual補正",
                          "resi": "residual補正", "reso": "分解能補正", "hdprm": "ADC/TDC補正",
                          "hdphc": "PHC更新", "t0": "時間補正"}.get(prefix, prefix)
                iteration = re.search(r"(?:pass=|\[)(\d+)", stage)
                if iteration:
                    detail += f"・反復{iteration[1]}"
                line += f"（直近: {detail}）"
            if row.get("at"):
                stamps.append(str(row["at"]))
        if phase == "check":
            reason = str((state.get("hold") or {}).get("reason") or "")
            explanations = {"stale_input:": "入力の再decodeが必要", "qa_delivery_failed:": "QAの生成・送信を確認",
                            "write_blocked:": "更新の保留理由を確認", "phc_round_missing:": "前ラウンドの評価が未完了",
                            "phc_range_proposal:": "PHCの使用範囲を確認", "phc_no_update:": "有効なPHC更新なし",
                            "phc_score_invalid:": "PHCの幅評価が未完了"}
            for marker, explanation in explanations.items():
                if marker in reason:
                    line += f" — {explanation}"
                    break
        lines.append(line)
        if state.get("updated_at"):
            stamps.append(str(state["updated_at"]))
    overall = (
        "✅ 較正完了"
        if parent.get("mode") == "lane_coordinator" and parent.get("status") == "done"
        else overall_phase(phases)
    )
    heading = f"*E72 Calibration · run{run:05d}* — {overall}"
    lines.insert(0, heading)
    if any(p in ("waiting", "check", "awaiting") for p in phases):
        action_notes = [
            note for key, note in (slack_notify.load_state(run).get("failures") or {}).items()
            if key.startswith(("awaiting_final_approval:", "step_gate:", "exit_check:", "phc_range_ask"))
        ]
        terminal_markers = ("【中止】", "【承認済み", "【停止・再開・置き換えにより無効】",
                            "【状態更新・再実行により無効】", "【状態を照合できず無効】", "【置き換え済み")
        if action_notes and all(any(marker in str(note.get("text") or "") for marker in terminal_markers)
                                for note in action_notes):
            lines.append("今回の承認・確認投稿は中止済みです。再開はユーザーと相談してから行います。")
        else:
            lines.append("操作は、このスレッド内の対応する最新の確認メッセージから行ってください。")
    if stamps:
        stamp = max(stamps)
        try:
            stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(
                timezone(timedelta(hours=9))).strftime("%m/%d %H:%M JST")
        except ValueError:
            pass
        lines.append(f"状態の最終更新: {stamp}")
    return "\n".join(lines)


#_____________________________________________________________________________
def summary_blocks(run, text):
    """Use Slack's layout blocks instead of a dense paragraph."""
    lines = text.splitlines()
    overall = lines[0].split(" — ", 1)[-1] if lines else "状態記録なし"
    fields = {}
    context = []
    for line in lines[1:]:
        if line.startswith("*") and "*：" in line:
            name, content = line[1:].split("*：", 1)
            content, _, reason = content.partition(" — ")
            phase, _, stage = content.partition("｜")
            phase = phase.replace("処理完了・最終承認待ち", "最終承認待ち").replace("停止中（ユーザー操作）", "停止（ユーザー）")
            fields[name] = f"*{name}:* {phase}" + (f"｜{stage}" if stage else "")
            if reason:
                context.append(f"{name}: {reason}")
        elif line.startswith("状態の最終更新:"):
            context.append(line.replace("状態の最終更新:", "状態更新:"))
        elif line.startswith("操作は"):
            context.append("操作はスレッド内の最新の確認メッセージから。")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"run{run:05d} · 校正状況"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*全体*　{overall}"}},
        {"type": "divider"},
    ]
    if fields:
        ordered = [fields.pop(name) for name in ("Hodo", "BcIn / BLC1", "BcOut / BLC2", "D5") if name in fields]
        ordered.extend(fields.values())
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(ordered)}})
    if context:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(context)}]})
    return blocks


#_____________________________________________________________________________
def parent_layout(run, text):
    blocks = summary_blocks(run, text)
    heading, attachments, context = [], [], []
    for block in blocks:
        body = (block.get("text") or {}).get("text", "")
        if block.get("type") == "section" and any(body.startswith(f"*{name}:") for name in (*LABELS.values(), "較正")):
            for row in body.splitlines():
                attachments.append({"color": slack_notify.status_color(row),
                                    "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": row}}]})
        elif block.get("type") == "context":
            context.append(block)
        else:
            heading.append(block)
    if context:
        if attachments:
            attachments[-1]["blocks"].extend(context)
        else:
            heading.extend(context)
    return {"blocks": heading, "attachments": attachments}


#_____________________________________________________________________________
def refresh_review_colors(run):
    """Restyle only still-active holds, including gates from older workers."""
    directory = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}"
    for path in [directory / "calib_dispatch_state.json", *sorted(directory.glob("lanes/*/calib_dispatch_state.json"))]:
        if not path.is_file():
            continue
        with locked_path(path):
            state = read_object(path)
            hold = state.get("hold") or {}
            if state.get("status") != "held" or hold.get("decision") is not None:
                continue
            source, hold_id = hold.get("source"), hold.get("id")
            if not hold_id or source not in ("step_gate", "exit_check"):
                continue
            notes = slack_notify.load_state(run).get("failures") or {}
            keys = [key for key in notes if key.endswith(":" + str(hold_id))]
            if "phc_range_proposal:" in str(hold.get("reason") or ""):
                from . import phc_range_gate
                keys = [phc_range_gate.ask_slack_key(run)]
            for key in keys:
                note = notes.get(key) or {}
                if not note.get("ts") or note.get("color_layout") == 2:
                    continue
                if key.startswith("phc_range_ask"):
                    proposal = phc_range_gate.read_proposal(run) or {}
                    blocks = phc_range_gate.phc_range_action_blocks(run, proposal.get("proposals") or [])
                elif source == "step_gate":
                    blocks = calib_approval.step_gate_action_blocks(run, hold["step"], hold["index"], str(hold_id))
                    blocks[0]["text"]["text"] = note.get("text") or blocks[0]["text"]["text"]
                else:
                    blocks = calib_approval.exit_check_action_blocks(
                        run, hold["step"], hold["index"], str(hold_id),
                        lane=str(hold.get("lane") or ""), reason=str(hold.get("reason") or ""),
                    )
                ok, message = slack_notify.update_failure_message(run, key, note["text"], blocks=blocks)
                if not ok:
                    print(f"[Warning] Slack review color run{run:05d}: {message}", flush=True)


#_____________________________________________________________________________
def refresh_parent(run, *, config_path=None):
    """Update only the existing parent. Never create a thread or change calibration."""
    path = slack_notify.state_path(run)
    with locked_path(path.with_name("slack_parent_status.json")):
        text = summary_text(run)
        layout = parent_layout(run, text)
        signature = hashlib.sha256(json.dumps({"text": text, **layout}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        cfg, status = slack_notify.load_slack_config(config_path)
        if status in ("missing", "disabled"):
            return True, f"slack skip: {status}"
        if status != "ok" or cfg is None:
            return False, f"slack config: {status}"
        with locked_path(path):
            state = slack_notify.load_state(run)
            ts = state.get("thread_ts")
            channel = state.get("channel_id")
            if not ts or channel != cfg["channel_id"]:
                return True, "skip: no existing thread in current channel"
            previous = state.get("header_status") or {}
            if (previous.get("signature"), previous.get("thread_ts"), previous.get("channel_id")) == (signature, ts, channel):
                return True, "unchanged"
        # Keep the per-run state lock free, but serialize every outbound API write.
        with slack_notify.outbound_transaction():
            ok, _, message = slack_notify._api("chat.update", cfg["token"], {
                "channel": channel, "ts": ts, "text": text,
                **layout,
            })
        if not ok:
            return False, message
        with locked_path(path):
            current = slack_notify.load_state(run)
            if current.get("thread_ts") != ts or current.get("channel_id") != channel:
                return True, "thread changed during update; next cycle will refresh it"
            current["header_status"] = {"signature": signature, "thread_ts": ts, "channel_id": channel,
                                        "text": text, "updated_at": datetime.now(timezone.utc).isoformat()}
            if not slack_notify.save_state(run, current):
                return False, "header status save failed"
        return True, "updated"


#_____________________________________________________________________________
def start_status_loop(*, config_path=None, interval_s=POLL_SECONDS):
    """One daemon in the cluster bot also observes already-running dispatchers."""
    global _stop
    if _stop is not None:
        return _stop
    stop = threading.Event()
    _stop = stop

    def refresh():
        while not stop.is_set():
            base = Path(config.OUTPUT_DIR) / "calib"
            for path in sorted(base.glob("run*/slack_thread.json")):
                if stop.is_set():
                    return
                try:
                    run = int(path.parent.name.removeprefix("run"))
                    ok, message = refresh_parent(run, config_path=config_path)
                    refresh_review_colors(run)
                    actions_ok, actions_message = refresh_stale_action_messages(run)
                    if not ok:
                        print(f"[Warning] Slack status run{run:05d}: {message}", flush=True)
                    if not actions_ok:
                        print(f"[Warning] Slack actions run{run:05d}: {actions_message}", flush=True)
                    if message != "unchanged" and not message.startswith(("skip:", "slack skip:")):
                        stop.wait(1.3)
                except Exception as exc:
                    print(f"[Warning] Slack status: {type(exc).__name__}", flush=True)
            stop.wait(interval_s)

    threading.Thread(target=refresh, name="calib-slack-status", daemon=True).start()
    atexit.register(stop.set)
    return stop


def _dispatch_states(run):
    directory = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}"
    parent = read_object(directory / "calib_dispatch_state.json")
    rows = [("", parent)] if parent else []
    for lane in LANES:
        state = read_object(directory / "lanes" / lane / "calib_dispatch_state.json")
        if state:
            rows.append((lane, state))
    return parent, rows


#_____________________________________________________________________________
def _action_status(run, key, parent, states):
    if key.startswith("awaiting_final_approval:"):
        short_sha = key.split(":", 1)[1]
        matches = []
        for lane, state in states:
            if not calib_approval.is_process_complete(state):
                continue
            try:
                subject = calib_approval.build_subject(int(run), state)
                subject_sha = calib_approval.subject_sha(subject)
            except (OSError, ValueError, TypeError, KeyError):
                continue
            if subject_sha.startswith(short_sha):
                matches.append((lane, state))
        if any(
            not lane and state.get("mode") == "lane_coordinator"
            for lane, state in matches
        ):
            return "全体承認は不要・各レーンで承認"
        lane_states = [state for lane, state in states if lane]
        global_approved = (
            parent.get("status") == "approved" and lane_states
            and all(calib_approval.effective_status(state) in
                    ("awaiting_final_approval", "approved", "finished")
                    for state in lane_states)
        )
        if global_approved or any(
                calib_approval.effective_status(state) == "approved"
                for _lane, state in matches):
            return "承認済み"
        if len(matches) == 1 and calib_approval.effective_status(matches[0][1]) == "awaiting_final_approval":
            return None
        return "状態更新・再実行により無効"

    if key.startswith(("step_gate:", "exit_check:")):
        parts = key.split(":")
        expected_source = "step_gate" if parts[0] == "step_gate" else "exit_check"
        try:
            index = int(parts[1])
            step = parts[2]
        except (IndexError, ValueError):
            return "状態を照合できず無効"
        lane = ""
        if expected_source == "step_gate" and len(parts) >= 5 and parts[3] in LANES:
            lane = parts[3]
            hold_id = parts[4]
        else:
            hold_id = parts[3] if len(parts) >= 4 else ""
        for state_lane, state in states:
            if lane and state_lane != lane:
                continue
            hold = state.get("hold") or {}
            actual_id = str(hold.get("id") or "noid")
            actual_step = str(hold.get("step") or state.get("step") or "")
            actual_index = hold.get("index", state.get("index"))
            if (state.get("status") == "held" and hold.get("source") == expected_source
                    and hold.get("decision") is None and actual_id == hold_id
                    and actual_step == step and actual_index == index):
                return None
        return "停止・再開・置き換えにより無効"

    if key.startswith("phc_range_ask"):
        try:
            from . import phc_range_gate
            pending = phc_range_gate.pending_phc_ask(int(run))
        except (OSError, ValueError, TypeError):
            pending = False
        live_hold = any(
            state.get("status") == "held"
            and (state.get("hold") or {}).get("decision") is None
            and "phc_range_proposal" in str((state.get("hold") or {}).get("reason") or "")
            for _lane, state in states
        )
        return None if pending and live_hold else "PHC確認が終了・置き換え済み"
    return None


#_____________________________________________________________________________
def _archived_action_status(run, key):
    if key.startswith("awaiting_final_approval:"):
        short_sha = key.split(":", 1)[1]
        journal = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "approval_journal.jsonl"
        try:
            latest = None
            for line in journal.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if (row.get("event") in ("approve", "revoke", "invalidate")
                        and str(row.get("subject_sha") or "").startswith(short_sha)):
                    latest = row
            if latest and latest.get("event") == "approve":
                return "承認済み（記録あり）・旧スレッドの操作は終了"
            if latest and latest.get("event") in ("revoke", "invalidate"):
                return "再実行のため承認無効・旧スレッドの操作は終了"
        except (OSError, ValueError):
            pass
    if key.startswith(("step_gate:", "exit_check:")):
        parts = key.split(":")
        hold_id = parts[-1] if len(parts) > 3 else ""
        journal = Path(config.OUTPUT_DIR) / "calib" / f"run{int(run):05d}" / "hold_journal.jsonl"
        try:
            for line in journal.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if row.get("event") == "decide" and str(row.get("hold_id") or "noid") == hold_id:
                    action = row.get("action") or "操作"
                    label = {"continue": "再開", "refit": "再計算",
                             "resi-again": "resiから再実行", "stop": "停止"}.get(action, "操作")
                    return f"{label}済み・旧スレッドの操作は終了"
        except (OSError, ValueError):
            pass
    return "置き換え済み・旧スレッドの操作は終了"


#_____________________________________________________________________________
def _refresh_current_approval_posts(run, parent, states, failures):
    """Replace stale approval subjects with a fresh, still-pending review post."""
    lane_rows = [(lane, state) for lane, state in states if lane]
    candidates = lane_rows or ([('', parent)] if parent else [])
    updated = []
    errors = []
    for lane, state in candidates:
        if calib_approval.effective_status(state) != calib_approval.STATUS_AWAITING:
            continue
        if not calib_approval.is_process_complete(state):
            continue
        subject = calib_approval.build_subject(int(run), state)
        if calib_approval.subject_missing(subject):
            continue
        from . import calib_anomaly
        check_reason = calib_anomaly.read_check_reason(int(run))
        if "qa_delivery_failed" in check_reason:
            continue
        subject_sha = calib_approval.subject_sha(subject)
        key = f"awaiting_final_approval:{subject_sha[:8]}"
        previous = failures.get(key)
        previous_text = str(previous.get("text") or "") if isinstance(previous, dict) else ""
        if any(marker in previous_text for marker in (
            "【中止】", "【置き換え済み", "【承認済み", "【停止・再開", "【状態更新",
        )):
            continue
        ok, message = calib_approval.notify_awaiting_slack(
            int(run), subject_sha, state,
        )
        if not ok:
            errors.append(message)
            continue
        if message.startswith(("updated failure", "notified failure")):
            calib_approval.append_approval_journal(int(run), {
                "event": "approval_post_refreshed",
                "subject_sha": subject_sha,
                "lane": lane or None,
                "reason": "run_lane_stage_context",
            })
            updated.append(message)
    return updated, errors


#_____________________________________________________________________________
def refresh_stale_action_messages(run):
    """Remove buttons from confirmations whose dispatch state is no longer active."""
    state = slack_notify.load_state(int(run))
    if not state:
        return True, "no Slack state"
    parent, dispatch_states = _dispatch_states(run)
    updated = []
    errors = []
    active_failures = state.get("failures") or {}
    for key, note in active_failures.items():
        if not isinstance(note, dict) or not isinstance(key, str):
            continue
        if not key.startswith(("awaiting_final_approval:", "step_gate:", "exit_check:", "phc_range_ask")):
            continue
        if any(marker in str(note.get("text") or "") for marker in
               ("【承認済み", "【中止】", "【停止・再開・置き換えにより無効】", "【状態更新・再実行により無効】", "【状態を照合できず無効】", "【置き換え済み")):
            continue
        terminal = _action_status(run, key, parent, dispatch_states)
        if terminal is None:
            continue
        text = f"*run{int(run):05d}* 【{terminal}】\nこの確認は現在の較正状態と一致しないため、操作ボタンを削除しました。最新のレーン状態を確認してください。"
        ok, message = slack_notify.try_update_failure_message(int(run), key, text)
        (updated if ok else errors).append(message)

    refreshed, refresh_errors = _refresh_current_approval_posts(
        int(run), parent, dispatch_states, active_failures,
    )
    updated.extend(refreshed)
    errors.extend(refresh_errors)

    for history_index, entry in enumerate(state.get("history") or []):
        if not isinstance(entry, dict):
            continue
        for key, note in (entry.get("failures") or {}).items():
            if not isinstance(note, dict) or not isinstance(key, str):
                continue
            if not key.startswith(("awaiting_final_approval:", "step_gate:", "exit_check:", "phc_range_ask")):
                continue
            if any(marker in str(note.get("text") or "") for marker in
                   ("【承認済み", "【中止】", "【停止・再開", "【状態更新", "【置き換え済み")):
                continue
            terminal = _archived_action_status(run, key)
            text = f"*run{int(run):05d}* 【{terminal}】\nこの旧スレッドの操作ボタンを削除しました。最新の較正スレッドを参照してください。"
            ok, message = slack_notify.try_update_archived_failure_message(
                int(run), history_index, key, text,
            )
            (updated if ok else errors).append(message)

    if errors:
        return False, "; ".join(errors)
    return True, "; ".join(updated) if updated else "unchanged"
