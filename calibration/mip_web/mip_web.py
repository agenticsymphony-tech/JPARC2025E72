#!/usr/bin/env python3
"""BH2 ADC MIP and T0 tuning over a localhost SSH tunnel."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import uproot

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT))
from common.lib import calib_lanes, channel_flags, config, fit_overrides, hodo_group, hodo_selection, hodo_tuning  # noqa: E402
from common.lib.calib_state_io import locked_path, write_json  # noqa: E402

HERE = Path(__file__).resolve().parent
BINARY = PROJECT / "bin" / "BH2_MIP_PREVIEW"
T0_BINARY = PROJECT / "bin" / "T0_OFFSET_PREVIEW"
PLOTLY = Path(np.__file__).parents[1] / "plotly/package_data/plotly.min.js"


def read_json(path, default=None):
    if not path.exists():
        return copy.deepcopy(default)
    return json.loads(path.read_text())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


class App:
    def __init__(self, run, particle="Pi", mode="hdprm"):
        if mode not in ("hdprm", "t0"):
            raise ValueError("unknown Hodo tuning mode")
        self.run, self.particle, self.mode = int(run), particle, mode
        self.detector = "BH2"
        self.quantity = "t0" if mode == "t0" else "mip"
        self.parameter_count = 3 if mode == "t0" else 4
        self.unit = "ns" if mode == "t0" else "ADC channel"
        self.allowed_functions = ["gaussian"] if mode == "t0" else ["mean", "auto", "gaussian", "landau"]
        self.expected_step = "hodo_t0" if mode == "t0" else "hodo_hdprm"
        self.stage_label = "T0 offset" if mode == "t0" else "HDPRM"
        self.binary = T0_BINARY if mode == "t0" else BINARY
        self.override_key = "gaussian_fit" if mode == "t0" else "mip_fit"
        self.validate_settings = fit_overrides.validate_t0_fit if mode == "t0" else fit_overrides.validate_mip_fit
        self.base = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}"
        self.work = Path(config.WORK_DIR) / "mip_web" / f"run{run:05d}" / particle
        if mode == "t0":
            self.work = self.work / "t0"
        self.work.mkdir(parents=True, exist_ok=True)
        self.staging_path = self.base / f"{'t0' if mode == 't0' else 'mip'}_web_{particle}.json"
        default_root = Path(config.DATA_DIR) / f"run{run:05d}_Hodo.root"
        self.root, self.hodo_group = hodo_group.resolve_representative_input(run, default_root)
        self.lock = threading.RLock()
        self.preview_lock = threading.Lock()
        self.cache = {}
        self.token = secrets.token_urlsafe(32)

    def target_app(self, key):
        return self

    def targets(self):
        return [{"detector": self.detector, "quantity": self.quantity, "ready": True,
                 "label": "BH2 T0 offset" if self.mode == "t0" else "BH2 ADC MIP"}]

    def channel_label(self, key):
        segment, side = self.channel(key)
        return f"BH2 seg{segment} {side}"

    def bounds(self, key):
        if self.mode != "t0":
            return [0., 4096.]
        segment, side = self.channel(key)
        with uproot.open(self.fit_input()) as source:
            edges = source[self.histogram_name(segment, side)].axis().edges()
        used = (len(edges)-1)//3*3
        return [float(edges[0]), float(edges[used])]

    def write_blockers(self, doc):
        blockers = []
        for key in doc["staged"]:
            target = self.target_app(key)
            row_key = hodo_tuning.parameter_key(key, self.mode)
            if row_key in fit_overrides.calib_lock_keys(self.run, target.detector, self.mode):
                blockers.append(target.channel_label(key)+"（較正値を固定中）")
        return blockers

    def clear_reviewed_flags(self, doc):
        return None

    def fingerprint(self):
        resolved = self.root.resolve(strict=True)
        stat = resolved.stat()
        param = Path(config.PARAM_DIR)
        sources = [fit_overrides.overrides_path(self.run),
                   param / "HDPRM" / config.SUB_DIR / f"HodoParam_run{self.run:05d}_{self.particle}",
                   param / "HDPHC" / config.SUB_DIR / f"HodoPHCParam_run{self.run:05d}_{self.particle}",
                   param / "USER" / config.SUB_DIR / f"UserParam_run{self.run:05d}", self.binary,
                   PROJECT / "common/include/params.h", hodo_selection.SELECTIONS]
        fit_root = self.fit_output()
        fit_stat = fit_root.stat() if fit_root.is_file() else None
        record = [str(resolved), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                  [(str(path), digest(path)) for path in sources],
                  [fit_stat.st_size, fit_stat.st_mtime_ns] if fit_stat else None]
        return hashlib.sha256(json.dumps(record).encode()).hexdigest()

    def channel(self, key):
        match = re.fullmatch(r"bh2-(\d+)-(t0)" if self.mode == "t0" else r"bh2-(\d+)-(u|d)", str(key))
        if not match or not 0 <= int(match[1]) < config.NUM_OF_CH["BH2"]:
            raise ValueError("BH2 channel is invalid")
        return int(match[1]), match[2].upper()

    def document(self):
        current = self.fingerprint()
        doc = read_json(self.staging_path, {"fingerprint": current, "staged": {}, "receipts": {}, "revision": 0})
        job = doc.get("job") or {}
        if job.get("status") == "running":
            try:
                state = read_json(Path(job["state_path"]))
                if not isinstance(state, dict) or state.get("status") not in (
                        "running", "held", "failed", "stopped", "awaiting_final_approval", "approved"):
                    raise ValueError("状態ファイルが無いか、形式が不正です")
                hold = state.get("hold")
                if hold is None:
                    hold = {}
                if not isinstance(hold, dict):
                    raise ValueError("確認待ちの記録が不正です")
            except (OSError, ValueError, TypeError):
                state, hold = {}, {}
                first_error = "state_error_at" not in job
                job.setdefault("state_error_at", time.time())
                job["message"] = "較正の状態を読み取れません。復旧を待っています。自動で再実行はしません"
                if time.time()-job["state_error_at"] > 120:
                    job.update(status="failed", message="較正の状態を120秒以上確認できません。設定・ログとworkerを確認してください。再実行や承認はしていません")
                if first_error:
                    write_json(self.staging_path, doc)
            else:
                if job.pop("state_error_at", None) is not None:
                    job["message"] = "状態の取得が復旧しました。再実行の完了と新しいQAを待っています"
                    write_json(self.staging_path, doc)
                owner = (state.get("worker") or job.get("worker")) if state.get("status") == "running" else (
                    state.get("gate_waiter_owner") or job.get("worker") if hold.get("decision") == "refit" else None)
                process = calib_lanes.process_status(owner)
                heartbeat = calib_lanes.heartbeat_status(owner) if process == "unknown" else "unknown"
                if process == "dead" or heartbeat == "stopped":
                    job.update(status="failed", message="較正workerの終了を検出しました。子処理が残る可能性があるため自動で再実行しません。Slackとログで停止状態を確認してください")
                elif heartbeat in ("unconfirmed", "stale"):
                    first_error = "heartbeat_error_at" not in job
                    job.setdefault("heartbeat_error_at", time.time())
                    job["message"] = "別ノードの較正workerの生存記録を取得できません。復旧を待っています。自動で再実行はしません"
                    if heartbeat == "stale" or time.time()-job["heartbeat_error_at"] > 120:
                        job.update(status="failed", message="別ノードの較正workerの生存記録を120秒以上確認できません。通信・ログと実プロセスを確認してください。終了とは断定せず、自動再実行もしません")
                    if first_error:
                        write_json(self.staging_path, doc)
                elif job.pop("heartbeat_error_at", None) is not None:
                    job["message"] = "生存記録の取得が復旧しました。再実行の完了と新しいQAを待っています"
                    write_json(self.staging_path, doc)
                if state.get("status") == "held" and hold.get("decision") == "stop":
                    job.update(status="failed", message="再実行は停止操作で止まりました。設定とSlackの状態を確認してください")
            if job["status"] == "running" and state.get("status") == "held" and hold.get("id") != job["hold_id"]:
                job["status"] = "done" if hold.get("step") == self.expected_step and hold.get("rc") == 0 else "failed"
                job["message"] = "再実行完了・Slackの新しいQAを確認してください" if job["status"] == "done" else "再実行が確認待ちで停止しました。Slackとログを確認してください"
            elif job["status"] == "running" and state.get("status") in ("failed", "stopped", "awaiting_final_approval", "approved") and hold.get("id") != job["hold_id"]:
                job["status"] = "done" if (state.get("status") in ("awaiting_final_approval", "approved")
                                                  and state.get("step") == self.expected_step
                                                  and state.get("last_rc", state.get("rc")) == 0) else "failed"
                job["message"] = "校正段階が終了しました。SlackでQAを確認してください" if job["status"] == "done" else "再実行が停止しました。Slackとログを確認してください"
            if (job["status"] == "running" and state.get("status") in ("held", "stopped")
                    and hold.get("id") == job["hold_id"]
                    and time.time() - job.get("started_at", time.time()) > 120):
                saved = job.get("settings_saved", True)
                job.update(status="failed", message=("設定は保存済みですが、" if saved else "設定の保存完了と")+
                           "再実行の開始を確認できません。Slackと再開ログを確認してください")
            if job["status"] == "done" and App.write_blockers(self, doc):
                job.update(status="failed", message="再実行中に対象の較正値が固定されました。変更の反映を確認できないため、固定設定とSlackのQAを確認してください")
            if job["status"] != "running":
                retain = (job["status"] == "failed" and job.get("phase") == "saving"
                          and not job.get("settings_saved") and doc["fingerprint"] == current)
                doc["fingerprint"] = current
                if not retain:
                    doc["staged"], doc["receipts"] = {}, {}
                doc["revision"] = doc.get("revision", 0) + 1
                self.cache.clear()
                write_json(self.staging_path, doc)
        if doc["fingerprint"] != current and job.get("status") != "running":
            had_staged = bool(doc.get("staged"))
            doc.update(fingerprint=current, staged={}, receipts={}, revision=doc.get("revision", 0) + 1)
            doc["notice"] = "元のデータまたは設定が変わったため、以前の仮保存を破棄しました" if had_staged else "元のデータまたは設定が変わったため、結果を更新しました"
            self.cache.clear()
            write_json(self.staging_path, doc)
        return doc

    def gate(self):
        lane_path = self.base / "lanes/hodo/calib_dispatch_state.json"
        paths = [lane_path] if lane_path.is_file() else [self.base / "calib_dispatch_state.json"]
        for path in paths:
            state = read_json(path, {})
            if not isinstance(state, dict) or (state.get("hold") is not None and not isinstance(state["hold"], dict)):
                raise ValueError("較正の状態ファイルが不正です。ログと保存状態を確認してください")
            hold = state.get("hold") or {}
            held = state.get("status") == "held" and hold.get("step") == self.expected_step and not hold.get("decision")
            final_review = (state.get("status") == "awaiting_final_approval" and state.get("step") == self.expected_step
                            and state.get("finished") is True and state.get("rc") == 0
                            and type(state.get("index")) is int and state["index"] >= 0)
            if held or final_review:
                import yaml
                session_path = path.parent / "session.yml" if path == lane_path else self.base / "calib_session.yml"
                if not session_path.is_file():
                    session_path = self.base / "calib_session.yml"
                session = yaml.safe_load(session_path.read_text()) or {}
                if not isinstance(session, dict):
                    raise ValueError("較正セッションの形式が不正です")
                if session.get("auto") or state.get("approval_mode") == "auto":
                    raise ValueError("自動進行のセッションではWriteできません。承認待ちを有効にしてください")
                from common.lib import calib_approval
                if final_review and calib_approval.effective_status(state) != calib_approval.STATUS_AWAITING:
                    raise ValueError("承認済みの結果は最終承認待ちに戻してから修正してください")
                _, suffix = calib_approval.particle_suffix(state)
                if suffix != self.particle:
                    raise ValueError("表示中の粒子と校正セッションが異なります")
                if final_review:
                    signature = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
                    hold = {"id": "final_review:"+signature, "source": "final_review", "step": self.expected_step,
                            "index": state["index"], "rc": 0}
                return path, state, hold
        raise ValueError(f"Writeは{self.stage_label}（{self.expected_step}）の確認待ちから行ってください。現在は閲覧・調整・仮保存のみ可能です")

    def public(self, doc):
        try:
            _, _, hold = self.gate()
            gate = {"hold_id": hold["id"], "reason": (f"最終承認待ちです。Writeすると{self.stage_label}だけを再実行し、新しいQAの確認へ戻ります"
                                                      if hold.get("source") == "final_review" else "")}
        except (ValueError, OSError) as error:
            gate = {"hold_id": None, "reason": str(error)}
        return {"run": self.run, "particle": self.particle, "mode": self.mode,
                "detector": self.detector, "quantity": self.quantity, "title": self.stage_label,
                "parameter_count": self.parameter_count, "units": self.unit,
                "allowed_functions": self.allowed_functions, "targets": self.targets(),
                "channel_keys": self.channel_keys(),
                "hodo_group": self.hodo_group["name"] if self.hodo_group else None,
                "hodo_group_runs": list(self.hodo_group["runs"]) if self.hodo_group else [],
                "input_root": str(self.root), "fit_root": str(self.fit_output()),
                "override_path": str(fit_overrides.overrides_path(self.run)),
                "input_selection": hodo_selection.histogram_particle(self.run, self.particle),
                "fingerprint": doc["fingerprint"],
                "revision": doc["revision"], "staged": doc["staged"], "notice": doc.get("notice", ""),
                "job": doc.get("job"), "gate": gate}

    def state(self):
        with self.lock, locked_path(self.staging_path):
            return self.public(self.document())

    def require_current(self, request, doc):
        if (doc.get("job") or {}).get("status") == "running":
            raise ValueError("再実行中は閲覧・編集・Writeを停止しています")
        if request.get("fingerprint") != doc["fingerprint"]:
            raise ValueError("元のデータや設定が変わりました。一覧を読み直してください")

    def execute_preview(self, key, settings=None, curve_only=False):
        segment, side = self.channel(key)
        identifier = secrets.token_hex(12)
        output = self.work / f"{identifier}.json"
        settings_path = self.work / f"{identifier}.txt"
        command = [str(self.binary), str(self.fit_input().resolve()), self.particle, str(segment), side, str(output)]
        if settings is not None:
            settings_path.write_text((fit_overrides.t0_fit_line if self.mode == "t0" else fit_overrides.mip_fit_line)(key, self.particle, settings) + "\n")
            # The preview uses the same particle-qualified key as the production reader.
            if curve_only and settings["function"] != "mean":
                command = [str(self.binary), "--curve", str(settings_path), f"{key}:{self.particle}", str(output)]
            else:
                command += [str(settings_path)]
        environment = hodo_selection.environment(self.run, self.particle)
        environment["E72_FIT_OVERRIDE"] = str(fit_overrides.flat_override_path(self.run))
        try:
            with self.preview_lock:
                result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=90)
            if result.returncode:
                raise RuntimeError("Fit処理に失敗: " + (result.stderr or result.stdout)[-1000:])
            return read_json(output)
        finally:
            output.unlink(missing_ok=True)
            settings_path.unlink(missing_ok=True)

    def fit_output(self):
        kind = "T0_Offset" if self.mode == "t0" else "BH2_HDPRM"
        return Path(config.OUTPUT_DIR) / "root" / f"run{self.run:05d}" / f"run{self.run:05d}_{kind}_{self.particle}.root"

    def histogram_name(self, segment, side):
        base = f"T0_seg{segment}_TimeOffset" if self.mode == "t0" else f"BH2_ADC_seg{segment}{side}"
        return hodo_selection.histogram_name(base, self.run, self.particle)

    def channel_keys(self):
        return [f"bh2-{segment}-{side}" for segment in range(config.NUM_OF_CH["BH2"])
                for side in (("t0",) if self.mode == "t0" else ("u", "d"))]

    def fit_input(self):
        output = self.fit_output()
        if not output.is_file():
            raise ValueError(f"{self.stage_label}のFit結果がありません。先に当該段階を実行してください")
        with uproot.open(output) as source:
            required = [self.histogram_name(*self.channel(key)) for key in self.channel_keys()]
            if any(name not in source for name in required):
                raise ValueError(f"この{self.stage_label}結果には元の{'T0' if self.mode == 't0' else 'ADC'}ヒストグラムが保存されていません。当該段階を再実行してから開いてください")
        return output

    def overview(self, request):
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            offset = int(request.get("page", 0)) * 12
            keys = self.channel_keys()
            if offset < 0 or offset >= len(keys):
                raise ValueError("page is invalid")
            with uproot.open(self.fit_input()) as source:
                channels = []
                for key in keys[offset:offset+12]:
                    segment, side = self.channel(key)
                    name = self.histogram_name(segment, side)
                    counts, edges = source[name].to_numpy()
                    if not np.all(np.isfinite(counts)):
                        raise ValueError(f"nonfinite histogram: {name}")
                    rebin = 3 if self.mode == "t0" else 2
                    used = len(counts)//rebin*rebin
                    counts = counts[:used].reshape(-1, rebin).sum(axis=1)
                    edges = edges[:used+1:rebin]
                    channels.append({"key": key, "label": f"BH2 seg{segment} {side}",
                                     "x": ((edges[:-1] + edges[1:])/2).tolist(), "counts": counts.tolist(), "edges": edges.tolist(),
                                     "bounds": [float(edges[0]), float(edges[-1])],
                                     "automatic": self.automatic(key, doc["fingerprint"])})
            self.require_current(request, self.document())
            return {**self.public(doc), "channels": channels, "pages": (len(keys)+11)//12}

    def invalid_snapshot(self, key, parameters, bounds, function):
        """Keep a bad saved fit editable, without drawing or adopting an invented fit."""
        segment, side = self.channel(key)
        with uproot.open(self.fit_input()) as source:
            counts, edges = source[self.histogram_name(segment, side)].to_numpy()
        rebin = 3 if self.mode == "t0" else 2
        upper = float(edges[len(counts)//rebin*rebin])
        lower = float(edges[0])
        span = upper-lower
        selected = list(bounds) if len(bounds) == 2 and np.all(np.isfinite(bounds)) and bounds[0] < bounds[1] else [lower, upper]
        selected = [max(lower, selected[0]), min(upper, selected[1])]
        if selected[0] >= selected[1]:
            selected = [lower, upper]
        centers = .5*(edges[:-1]+edges[1:])
        peak = float(centers[int(np.argmax(counts))])
        size = 3 if self.mode == "t0" else 4
        seeds = [max(1., float(np.max(counts))*span*.1), peak, max(float(edges[1]-edges[0]), span*.05), 0.][:size]
        for index, value in enumerate(parameters[:size]):
            if np.isfinite(value) and (index not in (0, 2) or value > 0.) and (index != 3 or value >= 0.):
                seeds[index] = float(value)
        seeds[1] = min(selected[1], max(selected[0], seeds[1]))
        return {"parameters": seeds, "range": selected, "function": function if function in ("gaussian", "landau", "mean") else "gaussian",
                "status": -2, "covariance": -1, "ndf": 0, "success": False, "curve": [], "unusable": True,
                "origin": "前回Fitの保存値が不正です。曲線は表示せず、調整用の初期値だけを用意しました。Fitまたは集計を実行してください"}

    def automatic(self, key, fingerprint):
        cache_key = (fingerprint, key)
        if cache_key not in self.cache:
            fit_root = self.fit_output()
            snapshot = None
            if fit_root.is_file():
                hodo_selection.require_fit(fit_root, self.run, self.particle)
                with uproot.open(fit_root) as output:
                    tree_name = "t0_fit" if self.mode == "t0" else "mip_fit"
                    if tree_name in output:
                        segment, side = self.channel(key)
                        columns = output[tree_name].arrays(library="np")
                        for index, row_seg in enumerate(columns["seg"]):
                            if row_seg == segment and (self.mode == "t0" or columns["side"][index] == (0 if side == "U" else 1)):
                                parameters = columns["parameters"][index].tolist()
                                bounds = columns["range"][index].tolist()
                                function = "gaussian" if self.mode == "t0" else str(columns["function"][index])
                                usable = (len(parameters) == (3 if self.mode == "t0" else 4)
                                          and np.all(np.isfinite(parameters+bounds)) and bounds[0] < bounds[1]
                                          and parameters[0] > 0 and parameters[2] > 0
                                          and function in ("gaussian", "landau", "mean")
                                          and (len(parameters) == 3 or parameters[3] >= 0.))
                                if usable:
                                    snapshot = {"parameters": parameters, "range": bounds, "function": function,
                                                "success": bool(columns["success"][index]), "status": int(columns["status"][index]),
                                                "covariance": int(columns["covariance"][index]), "ndf": int(columns["ndf"][index]),
                                                "origin": "前回実行の統計値（平均）" if function == "mean" else "前回実行のFit結果"}
                                    if "statistics" in columns and bool(columns["statistics_valid"][index]):
                                        values = columns["statistics"][index].tolist()
                                        snapshot["statistics"] = {"valid": True, "window": values[:2], "range": values[2:4],
                                            **dict(zip(("mean", "median", "window_median", "entries", "selected_entries", "error"), values[4:]))}
                                        if function == "mean":
                                            snapshot["range"] = snapshot["statistics"]["range"]
                                    elif snapshot["status"] < 0:
                                        snapshot["origin"] = ("Fit未実施（低統計）。初期値を調整してFitしてください" if self.mode == "t0"
                                                              else "Fit未実施（低統計）。詳細な統計値の表示にはHDPRMの再実行が必要です")
                                    if snapshot["status"] >= 0 and not snapshot["success"]:
                                        snapshot["origin"] = "前回の結果は不合格です。範囲と初期値を調整してFitしてください"
                                    curve_settings = {"parameters": parameters, "range": bounds,
                                                      "function": function, "range_mode": "fixed"}
                                    snapshot["curve"] = (self.execute_preview(key, curve_settings, curve_only=True)["curve"]
                                                         if snapshot["success"] and snapshot["status"] >= 0 and function != "mean" else [])
                                else:
                                    snapshot = self.invalid_snapshot(key, parameters, bounds, function)
                                break
            if snapshot is None:
                raise ValueError(f"保存済みの{self.stage_label} Fit結果を読み出せません。当該段階を再実行してから開いてください")
            self.cache[cache_key] = snapshot
        return copy.deepcopy(self.cache[cache_key])

    def edit(self, request):
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            key = request["key"]
            target = self.target_app(key)
            target.channel(key)
            result = target.automatic(key, doc["fingerprint"])
            entry = fit_overrides.load(self.run).get("fit", {}).get(target.detector, {}).get(self.mode, {}).get(key, {})
            committed = entry.get(target.override_key, {}).get(self.particle)
            automatic = target.initial_settings(result)
            initial = doc["staged"].get(key, {}).get("settings") or committed or automatic
            self.require_current(request, self.document())
            return {**self.public(doc), "automatic": result, "initial": initial,
                    "baseline": committed or automatic, "automatic_initial": automatic,
                    "automatic_note": result["origin"]}

    def initial_settings(self, result):
        return {"parameters": result["parameters"], "range": result["range"],
                "function": "gaussian" if self.mode == "t0" else "mean" if result["function"] == "mean" else "auto", "range_mode": "auto"}

    def fit(self, request, curve_only=False):
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            key = request["key"]
            target = self.target_app(key)
            target.channel(key)
            settings = target.validate_settings(request["settings"])
            bounds = target.bounds(key)
            if not bounds[0] <= settings["range"][0] < settings["range"][1] <= bounds[1]:
                raise ValueError(f"範囲はヒストグラム内（{bounds[0]}〜{bounds[1]} {target.unit}）で指定してください")
            if curve_only:
                effective = dict(settings)
                if effective["function"] == "auto":
                    effective["function"] = request.get("auto_function", "gaussian")
                result = target.execute_preview(key, effective, curve_only=True)
                self.require_current(request, self.document())
                return result
            result = target.execute_preview(key, settings)
            if settings["function"] == "mean" and not (result.get("statistics") or {}).get("valid"):
                result["success"] = False
            self.require_current(request, self.document())
            if result["success"]:
                settings["parameters"] = result["parameters"]
                settings["range"] = result["range"]
                receipt = secrets.token_hex(16)
                doc["receipts"][receipt] = {"key": key, "settings": settings, "result": result}
                # Keep only the most recent successful fit for this channel.
                doc["receipts"] = {token: row for token, row in doc["receipts"].items()
                                   if row["key"] != key or token == receipt}
                write_json(self.staging_path, doc)
                result["receipt"] = receipt
                result["settings"] = settings
            return result

    def stage(self, request):
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            key = request["key"]
            self.target_app(key).channel(key)
            if request.get("remove"):
                doc["staged"].pop(key, None)
            else:
                receipt = doc["receipts"].get(request.get("receipt"))
                if not receipt or receipt["key"] != key:
                    raise ValueError("成功したFitまたは有効な集計を実行してから仮保存してください")
                doc["staged"][key] = copy.deepcopy(receipt)
            doc["revision"] += 1
            write_json(self.staging_path, doc)
            return self.public(doc)

    def review(self, request):
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            rows = []
            for key, row in doc["staged"].items():
                target = self.target_app(key)
                entry = fit_overrides.load(self.run).get("fit", {}).get(target.detector, {}).get(self.mode, {}).get(key, {})
                before = entry.get(target.override_key, {}).get(self.particle)
                if before is None:
                    automatic = target.automatic(key, doc["fingerprint"])
                    before = target.initial_settings(automatic)
                after = row["settings"]
                changes = []
                for field in ("function", "range_mode", "range", "parameters"):
                    if before[field] != after[field]:
                        if isinstance(after[field], list):
                            for index, (old, new) in enumerate(zip(before[field], after[field])):
                                if old != new:
                                    label = f"p{index}" if field == "parameters" else ("下限", "上限")[index]
                                    changes.append([label, old, new])
                        else:
                            changes.append([field, before[field], after[field]])
                rows.append({"key": key, "label": target.channel_label(key), "detector": target.detector,
                             "quantity": target.quantity, "changes": changes, "statistics": row["result"].get("statistics")})
            return {**self.public(doc), "rows": rows, "write_blockers": self.write_blockers(doc)}

    def reopen_final_review(self, path, state, context):
        """An explicit Write reopens this unapproved final stage for refitting."""
        if context.get("source") != "final_review":
            return context
        sys.path.insert(0, str(PROJECT / "calibration/scripts"))
        import calib_dispatch
        hold = calib_dispatch.make_hold("web_refit_review", f"Web Write: refit {self.stage_label} before final approval",
                                        self.expected_step, state["index"], 0)
        lane = path.parent.name if path.parent.parent.name == "lanes" else ""
        if lane:
            hold["lane"] = lane
        reopened = copy.deepcopy(state)
        reopened.update(status="held", finished=False, hold=hold, gate_waiter=False,
                        hold_requested=False, stop_requested=False, updated_at=calib_dispatch.utc_now())
        reopened.pop("gate_waiter_pid", None)
        reopened.pop("gate_waiter_owner", None)
        write_json(path, reopened)
        calib_dispatch.append_hold_journal(self.run, {"event": "web_refit_review", "at": hold["at"],
            "hold_id": hold["id"], "step": self.expected_step, "index": state["index"], "lane": lane,
            "source": hold["source"], "reason": hold["reason"], "final_review_id": context["id"]})
        calib_dispatch.append_progress(self.run, "web_refit_review", step=self.expected_step,
                                       index=state["index"], status="held", hold_source="web_refit_review")
        return hold

    def write(self, request):
        # Keep settings and the replay receipt under the same cross-session lock.
        with self.lock, locked_path(self.staging_path), locked_path(fit_overrides.overrides_path(self.run)), locked_path(channel_flags.flags_path(self.run)):
            doc = self.document()
            self.require_current(request, doc)
            if request.get("revision") != doc["revision"] or not doc["staged"]:
                raise ValueError("仮保存が変更されました。確認画面を開き直してください")
            state_path, state, hold = self.gate()
            with locked_path(state_path):
                latest = read_json(state_path, {})
                if latest != state:
                    raise ValueError("承認待ちの状態が変わりました。確認画面を開き直してください")
                if request.get("hold_id") != hold["id"]:
                    raise ValueError("承認待ちの対象が変わりました。確認画面を開き直してください")
                blockers = self.write_blockers(doc)
                if blockers:
                    raise ValueError("Writeできない項目（未調整または較正値の固定）: "+", ".join(blockers))
                overrides = read_json(fit_overrides.overrides_path(self.run), fit_overrides.empty_doc())
                for key, row in doc["staged"].items():
                    target_app = self.target_app(key)
                    target_app.channel(key)
                    channels = overrides.setdefault("fit", {}).setdefault(target_app.detector, {}).setdefault(self.mode, {})
                    channels.setdefault(key, {}).setdefault(target_app.override_key, {})[self.particle] = target_app.validate_settings(row["settings"])
                target = fit_overrides.overrides_path(self.run)
                if target.exists():
                    backup = self.work / (time.strftime("overrides_%Y%m%dT%H%M%S_") + secrets.token_hex(4) + ".json")
                    shutil.copy2(target, backup)
                doc["job"] = {"status": "running", "hold_id": hold["id"], "state_path": str(state_path),
                              "started_at": time.time(), "phase": "saving", "settings_saved": False,
                              "worker": calib_lanes.waiter_identity(state, self.run),
                              "message": "設定の保存と対象段階の再実行を準備しています"}
                write_json(self.staging_path, doc)
                # The receipt survives a Web crash even between saving settings and launching.
                from common.lib import calib_ops
                try:
                    fit_overrides.save(self.run, overrides)
                    doc["job"]["settings_saved"] = True
                    self.clear_reviewed_flags(doc)
                    doc["job"].update(phase="launching",
                                      message=f"{self.stage_label}を再実行中。完了後にSlackの新しいQAで確認待ちになります")
                    write_json(self.staging_path, doc)
                    hold = self.reopen_final_review(state_path, state, hold)
                    doc["job"]["hold_id"] = hold["id"]
                    write_json(self.staging_path, doc)
                    accepted, message = calib_ops.run_dispatch("retry", self.run, hold_id=hold["id"], background_resume=True)
                    if not accepted:
                        raise RuntimeError(message)
                except BaseException as error:
                    prefix = "設定は保存済み。" if doc["job"]["settings_saved"] else "設定の保存完了を確認できません。"
                    doc["job"].update(status="failed", message=f"{prefix}再実行の開始に失敗: {error}")
                    doc["fingerprint"] = self.fingerprint()
                    write_json(self.staging_path, doc)
                return self.public(doc)





class HodoApp(App):
    """One detector view over a shared, source-bound HDPRM review document."""
    def __init__(self, run, particle="Pi", detector="BH2", quantity="mip"):
        detector, quantity = hodo_tuning.validate_target(detector, quantity)
        super().__init__(run, particle, "hdprm")
        self.detector, self.quantity = detector, quantity
        self.generic_channel = (detector, quantity) != ("BH2", "mip")
        self.parameter_count = hodo_tuning.parameter_count(quantity)
        self.unit = hodo_tuning.units(quantity)
        self.stage_label = detector+" "+hodo_tuning.QUANTITY_LABELS[quantity]
        self.override_key = quantity+"_fit"
        self.allowed_functions = (["gaussian"] if quantity == "tdc" else
                                  ["gaussian", "landau", "mean"] if self.generic_channel and quantity == "mip" else
                                  ["gaussian", "landau"] if self.generic_channel else
                                  ["mean", "auto", "gaussian", "landau"])
        self.binary = PROJECT/"bin"/hodo_tuning.BINARY_NAME if self.generic_channel else BINARY
        self.validate_settings = (lambda settings: fit_overrides.validate_hdprm_fit(settings, quantity)) if self.generic_channel else fit_overrides.validate_mip_fit
        self.work = self.work/detector/quantity
        self.work.mkdir(parents=True, exist_ok=True)
        self.peers = {}

    def target_app(self, key):
        detector, _segment, _side, quantity = hodo_tuning.parse_key(key)
        if (detector, quantity) == (self.detector, self.quantity):
            return self
        identity = detector, quantity
        if identity not in self.peers:
            peer = HodoApp(self.run, self.particle, detector, quantity)
            peer.preview_lock = self.preview_lock
            self.peers[identity] = peer
        return self.peers[identity]

    def channel(self, key):
        detector, segment, side, quantity = hodo_tuning.parse_key(key)
        if (detector, quantity) != (self.detector, self.quantity):
            raise ValueError("表示中の検出器・較正項目とチャンネルが異なります")
        return segment, side

    def channel_keys(self):
        return [hodo_tuning.key(self.detector, segment, side, self.quantity)
                for segment, side in hodo_tuning.channels(self.detector, self.quantity)]

    def channel_label(self, key):
        return hodo_tuning.label(key)

    def fit_output(self):
        return Path(config.OUTPUT_DIR)/"root"/f"run{self.run:05d}"/f"run{self.run:05d}_{self.detector}_HDPRM_{self.particle}.root"

    def histogram_name(self, segment, side):
        name = hodo_tuning.histogram(self.detector, segment, side, self.quantity)
        # Cherenkov pedestals and TDC use the same all-event source as production.
        return (name if self.detector in ("BAC", "KVC") else name+"_"+self.particle
                if self.detector in ("SAC3", "SFV") else hodo_selection.histogram_name(name, self.run, self.particle))

    def fingerprint(self):
        resolved = self.root.resolve(strict=True)
        stat = resolved.stat()
        param = Path(config.PARAM_DIR)
        paths = [fit_overrides.overrides_path(self.run),
                 param/"HDPRM"/config.SUB_DIR/f"HodoParam_run{self.run:05d}_{self.particle}",
                 param/"HDPHC"/config.SUB_DIR/f"HodoPHCParam_run{self.run:05d}_{self.particle}",
                 param/"USER"/config.SUB_DIR/f"UserParam_run{self.run:05d}",
                 BINARY, PROJECT/"bin"/hodo_tuning.BINARY_NAME,
                 PROJECT/"common/include/params.h", hodo_selection.SELECTIONS]
        results = []
        for detector in hodo_tuning.DETECTOR_QUANTITIES:
            f = Path(config.OUTPUT_DIR)/"root"/f"run{self.run:05d}"/f"run{self.run:05d}_{detector}_HDPRM_{self.particle}.root"
            st = f.stat() if f.is_file() else None
            results.append([str(f), st.st_size, st.st_mtime_ns] if st else [str(f), None])
        record = [str(resolved), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                  [(str(path), digest(path)) for path in paths], results]
        return hashlib.sha256(json.dumps(record).encode()).hexdigest()

    def public(self, doc):
        data = super().public(doc)
        if self.detector in ("BAC", "KVC"):
            data["input_selection"] = "All"
        return data

    def targets(self):
        folder = Path(config.OUTPUT_DIR)/"root"/f"run{self.run:05d}"
        return [{"detector": detector, "quantity": quantity,
                 "label": detector+" "+hodo_tuning.QUANTITY_LABELS[quantity],
                 "ready": (folder/f"run{self.run:05d}_{detector}_HDPRM_{self.particle}.root").is_file()}
                for detector, quantities in hodo_tuning.DETECTOR_QUANTITIES.items() for quantity in quantities]

    def fit_input(self):
        if not self.generic_channel:
            return super().fit_input()
        result = self.fit_output()
        if not result.is_file():
            raise ValueError(f"{self.detector}の保存済み較正結果がありません")
        hodo_selection.require_fit(result, self.run, self.particle)
        source = self.root.resolve(strict=True)
        stamp = source.stat()
        token = f"{self.root.name}:{stamp.st_size}:{stamp.st_mtime_ns}"
        manifests = []
        for path in (self.base/"qa_manifests").glob("*.json"):
            data = read_json(path, {})
            meta = data.get("meta") or {}
            if (meta.get("family") == "hodo" and meta.get("mode") == "hdprm"
                    and meta.get("particle") == ("kaon" if self.particle == "K" else "pion")):
                manifests.append(data)
        latest = max(manifests, key=lambda row: str(row.get("finished_at") or ""), default=None)
        if not latest or latest.get("input_token") != token:
            raise ValueError("保存済みHDPRM QAと現在のHodo入力が一致しません。較正を再実行してから手直ししてください")
        if self.hodo_group is not None:
            expected = hodo_group.approval_scope(self.hodo_group)
            if (latest.get("meta") or {}).get("hodo_group_scope") != expected:
                raise ValueError("保存済みQAのHodoグループ対象が異なります")
        if result.stat().st_mtime_ns < stamp.st_mtime_ns:
            raise ValueError("保存済みfit結果よりHodo入力が新しくなっています")
        with uproot.open(source) as root:
            if any(self.histogram_name(segment, side) not in root
                   for segment, side in hodo_tuning.channels(self.detector, self.quantity)):
                raise ValueError(f"{self.detector} {self.quantity}の元ヒストグラムがありません")
        return source

    def bounds(self, key):
        if not self.generic_channel:
            return super().bounds(key)
        segment, side = self.channel(key)
        with uproot.open(self.fit_input()) as root:
            edges = root[self.histogram_name(segment, side)].axis().edges()
        return [float(edges[0]), float(edges[-1])]

    def execute_preview(self, key, settings=None, curve_only=False):
        if not self.generic_channel:
            return super().execute_preview(key, settings, curve_only)
        segment, side = self.channel(key)
        identifier = secrets.token_hex(12)
        output, settings_path = self.work/f"{identifier}.json", self.work/f"{identifier}.txt"
        command = [str(self.binary), str(self.fit_input()), self.particle, self.detector,
                   str(segment), side, self.quantity, str(output)]
        if settings is not None:
            settings_path.write_text(fit_overrides.hdprm_fit_line(key, self.particle, settings)+"\n")
            if curve_only and settings["function"] != "mean":
                command = [str(self.binary), "--curve", str(settings_path), key+":"+self.particle,
                           str(output), self.quantity]
            else:
                command.append(str(settings_path))
        environment = hodo_selection.environment(self.run, self.particle, detector=self.detector)
        override = fit_overrides.flat_hdprm_fit_path(self.run)
        if override.is_file():
            environment["E72_HDPRM_FIT_OVERRIDE"] = str(override)
        else:
            environment.pop("E72_HDPRM_FIT_OVERRIDE", None)
        try:
            with self.preview_lock:
                proc = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=90)
            if proc.returncode:
                raise ValueError("Fit処理に失敗: "+(proc.stderr or proc.stdout)[-1200:])
            result = read_json(output)
            if not isinstance(result, dict):
                raise ValueError("Fit結果を読み取れませんでした")
            return result
        finally:
            output.unlink(missing_ok=True)
            settings_path.unlink(missing_ok=True)

    def automatic(self, key, fingerprint):
        if not self.generic_channel:
            return super().automatic(key, fingerprint)
        cache_key = fingerprint, key
        if cache_key not in self.cache:
            committed = (fit_overrides.load(self.run).get("fit", {}).get(self.detector, {})
                         .get("hdprm", {}).get(key, {}).get(self.override_key, {}).get(self.particle))
            result = self.execute_preview(key, committed)
            # Replay the actual committed model, or the original auto fit, on the QA input.
            result["origin"] = ("保存済みQAと同じ入力・手直し条件で再fitした表示（パラメータ更新なし）" if committed else
                                "保存済みQAと同じ入力に自動fitを適用した表示（パラメータ更新なし）")
            if result.get("function") == "moments":
                result["origin"] += "。従来処理は低統計のため平均・標準偏差による推定です（Gaussian Fitではありません）"
            if result.get("function") == "mode":
                result["origin"] += "。従来処理は平滑化した分布の最頻値を使っています（Fitではありません）"
            if not result.get("success"):
                result["curve"] = []
                result["origin"] += "。ピーク未確定です。範囲と初期値を調整してFitしてください"
            parameters, bounds = result.get("parameters"), result.get("range")
            if (not isinstance(parameters, list) or len(parameters) != self.parameter_count
                    or not np.all(np.isfinite(parameters)) or parameters[0] <= 0 or parameters[2] <= 0):
                segment, side = self.channel(key)
                with uproot.open(self.fit_input()) as root:
                    values, edges = root[self.histogram_name(segment, side)].to_numpy()
                width = max(float(edges[1]-edges[0]), (float(edges[-1])-float(edges[0]))*.01)
                center = float((edges[:-1]+edges[1:])[int(np.argmax(values))]/2.)
                result["parameters"] = [max(1., float(np.max(values))*width), center, width]+([0.] if self.parameter_count == 4 else [])
                result.update(success=False, curve=[], status=-2, covariance=-1, ndf=0, unusable=True)
            if not isinstance(bounds, list) or len(bounds) != 2 or not np.all(np.isfinite(bounds)) or bounds[0] >= bounds[1]:
                result["range"] = self.bounds(key)
            result.setdefault("function", "gaussian")
            self.cache[cache_key] = result
        return copy.deepcopy(self.cache[cache_key])

    def initial_settings(self, result):
        if not self.generic_channel:
            return super().initial_settings(result)
        return {"parameters": result["parameters"], "range": result["range"],
                "function": result["function"] if result["function"] in self.allowed_functions else "gaussian",
                "range_mode": "fixed"}

    def overview(self, request):
        if not self.generic_channel:
            return super().overview(request)
        with self.lock, locked_path(self.staging_path):
            doc = self.document()
            self.require_current(request, doc)
            page = int(request.get("page", 0))
            keys = self.channel_keys()
            offset = page*12
            if offset < 0 or offset >= len(keys):
                raise ValueError("page is invalid")
            flags = {hodo_tuning.review_flag_key(row): row
                     for row in channel_flags.open_needs_review(self.run, mode="hdprm")}
            channels = []
            with uproot.open(self.fit_input()) as source:
                for key in keys[offset:offset+12]:
                    segment, side = self.channel(key)
                    counts, edges = source[self.histogram_name(segment, side)].to_numpy()
                    if not np.all(np.isfinite(counts)):
                        raise ValueError("ヒストグラムに有限でない値があります")
                    automatic = self.automatic(key, doc["fingerprint"])
                    rebin = automatic.get("rebin", 1)
                    if isinstance(rebin, bool) or not isinstance(rebin, int) or not 1 <= rebin <= len(counts):
                        raise ValueError("Fit結果のrebinが不正です")
                    used = len(counts)//rebin*rebin
                    counts = counts[:used].reshape(-1, rebin).sum(axis=1)
                    edges = edges[:used+1:rebin]
                    channels.append({"key": key, "label": self.channel_label(key),
                                     "x": (.5*(edges[:-1]+edges[1:])).tolist(), "counts": counts.tolist(), "edges": edges.tolist(),
                                     "bounds": [float(edges[0]), float(edges[-1])],
                                     "needs_review": key in flags,
                                     "review_reason": (flags.get(key) or {}).get("reason", ""),
                                     "automatic": automatic})
            self.require_current(request, self.document())
            return {**self.public(doc), "channels": channels, "pages": (len(keys)+11)//12}

    def flags_to_resolve(self, doc):
        rows, unresolved = [], []
        for flag in channel_flags.open_needs_review(self.run, mode="hdprm"):
            key = hodo_tuning.review_flag_key(flag)
            staged = doc["staged"].get(key) if key else None
            if not staged or not (staged.get("result") or {}).get("success"):
                unresolved.append(str(flag.get("channel") or flag.get("det") or "?"))
            else:
                rows.append(flag)
        return rows, unresolved

    def write_blockers(self, doc):
        return super().write_blockers(doc)+self.flags_to_resolve(doc)[1]

    def clear_reviewed_flags(self, doc):
        rows, unresolved = self.flags_to_resolve(doc)
        if unresolved:
            raise ValueError("未調整の要確認チャンネル: "+", ".join(unresolved))
        for flag in rows:
            channel_flags.clear_channel(
                self.run, mode="hdprm", det=flag["det"], channel=flag["channel"],
                reason="Web Write: successful manual fit on the reviewed QA input",
                resolution="refit",
            )

class Portal:
    """Keep independent run/particle/stage workspaces behind one localhost endpoint."""
    def __init__(self, default_run=None, default_particle=None):
        self.default_run = default_run
        self.default_particle = default_particle
        self.applications = {}
        self.result_headers = {}
        self.lock = threading.Lock()
        self.preview_lock = threading.Lock()

    def available(self):
        rows = []
        folder = Path(config.OUTPUT_DIR) / "root"
        pattern = re.compile(r"run(\d{5})_(BH2_HDPRM|T0_Offset)_(Pi|K)\.root")
        for path in folder.glob("run*/run*.root"):
            match = pattern.fullmatch(path.name)
            if not match or path.parent.name != "run"+match[1]:
                continue
            run = int(match[1])
            default_root = Path(config.DATA_DIR) / f"run{run:05d}_Hodo.root"
            input_root, group = hodo_group.resolve_representative_input(run, default_root)
            if not input_root.is_file():
                continue
            mode = "t0" if match[2] == "T0_Offset" else "hdprm"
            try:
                stat = path.stat()
                stamp = (str(path), stat.st_mtime_ns, stat.st_size)
                with self.lock:
                    readiness = self.result_headers.get(stamp)
                if readiness is None:
                    particle = match[3]
                    required = ([hodo_selection.histogram_name(f"T0_seg{segment}_TimeOffset", run, particle) for segment in range(config.NUM_OF_CH["BH2"])]
                                if mode == "t0" else [hodo_selection.histogram_name(f"BH2_ADC_seg{segment}{side}", run, particle)
                                    for segment in range(config.NUM_OF_CH["BH2"]) for side in ("U", "D")])
                    with uproot.open(path) as source:
                        ready = all(name in source for name in required)
                    readiness = (ready, "" if ready else "元ヒストグラムなし・当該段階の再実行が必要")
                    with self.lock:
                        self.result_headers[stamp] = readiness
            except (OSError, ValueError):
                readiness = (False, "結果ファイルを読み取れません")
            rows.append({"run": run, "particle": match[3], "mode": mode,
                         "hodo_group": group["name"] if group else None,
                         "hodo_group_runs": list(group["runs"]) if group else [],
                         "input_selection": hodo_selection.histogram_particle(run, match[3]),
                         "ready": readiness[0], "reason": readiness[1]})
        generic_pattern = re.compile(r"run(\d{5})_([A-Z0-9]+)_HDPRM_(Pi|K)\.root")
        for path in folder.glob("run*/run*.root"):
            match = generic_pattern.fullmatch(path.name)
            if not match or match[2] not in hodo_tuning.DETECTOR_QUANTITIES or match[2] == "BH2":
                continue
            run, detector, particle = int(match[1]), match[2], match[3]
            if path.parent.name != "run"+match[1]:
                continue
            default_root = Path(config.DATA_DIR)/f"run{run:05d}_Hodo.root"
            input_root, group = hodo_group.resolve_representative_input(run, default_root)
            if not input_root.is_file():
                continue
            quantity = hodo_tuning.DETECTOR_QUANTITIES[detector][0]
            rows.append({"run": run, "particle": particle, "mode": "hdprm",
                         "detector": detector, "quantity": quantity,
                         "target_label": detector+" HDPRM",
                         "hodo_group": group["name"] if group else None,
                         "hodo_group_runs": list(group["runs"]) if group else [],
                         "input_selection": "All" if detector in ("BAC", "KVC") else hodo_selection.histogram_particle(run, particle),
                         "ready": (PROJECT/"bin"/hodo_tuning.BINARY_NAME).is_file(),
                         "reason": "" if (PROJECT/"bin"/hodo_tuning.BINARY_NAME).is_file() else "Hodo fit previewのビルドが必要"})
        for row in rows:
            row.setdefault("detector", "BH2")
            row.setdefault("quantity", "t0" if row["mode"] == "t0" else "mip")
            row.setdefault("target_label", "BH2 T0 offset" if row["mode"] == "t0" else "BH2 HDPRM")
        return sorted(rows, key=lambda row: (-row["run"], row["particle"], row["mode"], row["detector"]))

    def infer_particle(self, run, mode, detector="BH2"):
        base = Path(config.OUTPUT_DIR) / "calib" / f"run{run:05d}"
        lane = base / "lanes/hodo/calib_dispatch_state.json"
        state = read_json(lane if lane.is_file() else base / "calib_dispatch_state.json", {})
        plan = state.get("plan") or {}
        if state.get("calib_particle") in ("pion", "kaon") or plan.get("calib_particle") in ("pion", "kaon") or state.get("kaon") is True or plan.get("kaon") is True:
            from common.lib.calib_approval import particle_suffix
            return particle_suffix(state)[1]
        kind = "T0_Offset" if mode == "t0" else detector+"_HDPRM"
        choices = [particle for particle in ("Pi", "K") if
                   (Path(config.OUTPUT_DIR) / "root" / f"run{run:05d}" / f"run{run:05d}_{kind}_{particle}.root").is_file()]
        if len(choices) == 1:
            return choices[0]
        if self.default_particle and run == self.default_run:
            return self.default_particle
        if len(choices) > 1:
            raise ValueError("PiとKの結果があります。入口の一覧から粒子を選んでください")
        raise ValueError("この段階の保存済みFit結果がありません。先に較正を実行してください")

    def resolve(self, query):
        if any(len(query.get(key, [])) > 1 for key in ("run", "mode", "particle", "detector", "quantity")):
            raise ValueError("対象の指定が重複しています")
        value = query.get("run", [str(self.default_run) if self.default_run is not None else ""])[0]
        if not re.fullmatch(r"\d{1,5}", value):
            raise ValueError("対象runを一覧またはSlackのリンクから選んでください")
        run = int(value)
        mode = query.get("mode", ["hdprm"])[0]
        if mode not in ("hdprm", "t0"):
            raise ValueError("unknown Hodo tuning mode")
        default_root = Path(config.DATA_DIR) / f"run{run:05d}_Hodo.root"
        input_root, group = hodo_group.resolve_representative_input(run, default_root)
        if not input_root.is_file():
            label = "Hodo group ROOT" if group else "Hodo decode"
            raise ValueError(f"run{run:05d}の{label}がありません: {input_root}")
        detector = query.get("detector", ["BH2"])[0].upper()
        quantity = query.get("quantity", [None])[0]
        if mode == "t0":
            if detector != "BH2" or quantity not in (None, "t0"):
                raise ValueError("時間オフセット段階はBH2を選んでください")
            quantity = "t0"
        else:
            quantity = quantity or hodo_tuning.DETECTOR_QUANTITIES.get(detector, ("",))[0]
            hodo_tuning.validate_target(detector, quantity)
        particle = query.get("particle", [None])[0] or self.infer_particle(run, mode, detector)
        if particle not in ("Pi", "K"):
            raise ValueError("粒子はPiまたはKを選んでください")
        key = (run, particle, mode, detector, quantity)
        with self.lock:
            if key not in self.applications:
                app = HodoApp(run, particle, detector, quantity) if mode == "hdprm" else App(run, particle, mode)
                app.preview_lock = self.preview_lock
                self.applications[key] = app
            app = self.applications[key]
        # Keep the browser token, but bind cached workspaces to the current group input.
        with app.lock:
            app.root, app.hodo_group = input_root, group
        return app


def handler(app=None, t0_app=None, portal=None):
    applications = {"hdprm": app}
    if t0_app is not None:
        applications["t0"] = t0_app
    class Handler(BaseHTTPRequestHandler):
        def send(self, payload, content_type="application/json", status=200):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # A lost reply never repeats the already completed operation.
                return

        def valid_host(self):
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("localhost", "127.0.0.1"):
                self.send({"error": "localhost access only"}, status=403)
                return False
            return True

        def application(self):
            query = parse_qs(urlparse(self.path).query)
            if portal is not None:
                return portal.resolve(query)
            mode = query.get("mode", ["hdprm"])[0]
            if mode not in applications:
                raise ValueError("unknown Hodo tuning mode")
            return applications[mode]

        def do_GET(self):
            if not self.valid_host():
                return
            try:
                path = urlparse(self.path).path
                query = parse_qs(urlparse(self.path).query)
                if portal is not None and path == "/portal-health":
                    self.send({"service": "e72_calib_portal", "version": 1, "features": ["detector_review"]})
                    return
                if portal is not None and path == "/runs":
                    self.send({"runs": portal.available()})
                    return
                if portal is not None and path == "/" and "run" not in query:
                    self.send((HERE / "calib_portal.html").read_bytes(), "text/html; charset=utf-8")
                    return
                if path == "/plotly.min.js":
                    self.send(PLOTLY.read_bytes(), "application/javascript")
                    return
                try:
                    app = self.application()
                except (ValueError, OSError) as error:
                    if portal is not None and path == "/":
                        import html
                        page = (HERE / "calib_portal.html").read_text().replace("__ERROR__", html.escape(str(error)), 1)
                        self.send(page.encode(), "text/html; charset=utf-8")
                        return
                    raise
                if urlparse(self.path).path == "/state":
                    self.send(app.state())
                elif urlparse(self.path).path == "/":
                    page = (HERE / "mip_web.html").read_text().replace("__TOKEN__", app.token).replace("__RUN__", str(app.run)).replace("__PARTICLE__", app.particle).replace("__DETECTOR__", app.detector).replace("__QUANTITY__", app.quantity)
                    self.send(page.encode(), "text/html; charset=utf-8")
                else:
                    self.send({"error": "not found"}, status=404)
            except Exception as error:
                self.send({"error": str(error)}, status=409)

        def do_POST(self):
            if not self.valid_host():
                return
            try:
                app = self.application()
                if self.headers.get("X-MIP-Token") != app.token:
                    self.send({"error": "invalid session"}, status=403)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if size < 1 or size > 65536:
                    raise ValueError("invalid request size")
                request = json.loads(self.rfile.read(size))
                methods = {"/overview": app.overview, "/edit": app.edit, "/fit": app.fit,
                           "/curve": lambda req: app.fit(req, curve_only=True),
                           "/stage": app.stage, "/review": app.review, "/write": app.write}
                method = methods.get(urlparse(self.path).path)
                if method is None:
                    self.send({"error": "not found"}, status=404)
                    return
                self.send(method(request))
            except Exception as error:
                self.send({"error": str(error)}, status=409)

        def log_message(self, *args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=int, nargs="?")
    parser.add_argument("--kaon", action="store_true")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    if args.run is not None and not 0 <= args.run <= 99999:
        parser.error("run must be 0–99999")
    if not BINARY.is_file():
        parser.error("build BH2_MIP_PREVIEW with CMake first")
    if not T0_BINARY.is_file():
        parser.error("build T0_OFFSET_PREVIEW with CMake first")
    portal = Portal(args.run, "K" if args.kaon else None)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(portal=portal))
    query = f"?run={args.run}" if args.run is not None else ""
    if args.kaon:
        query += ("&" if query else "?") + "particle=K"
    print(f"Calibration review / conda {sys.executable}", flush=True)
    print(f"open http://localhost:{args.port}/{query}  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
