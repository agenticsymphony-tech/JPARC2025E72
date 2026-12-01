"""Post existing DC (BLC) QA PDFs to the run's Slack thread (no merge).

Filenames match BLC_TDC / BLC_DRFT / BLC_residual / BLC_pull:
  runXXXXX_BLC{1|2}_{TDC|DRIFT|residual|pull}_{S}.pdf
BcIn -> BLC1, BcOut -> BLC2. reso --all posts both.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config
from .local_notify_config import load_slack_config
from . import qa_session, slack_notify

MODES = ("t0", "drift", "resi", "reso")
_TAG = {
    "t0": "TDC",
    "drift": "DRIFT",
    "resi": "residual",
    "reso": "pull",
}


#_____________________________________________________________________________
def particle_suffix(kaon: bool) -> str:
    return "K" if kaon else "Pi"


#_____________________________________________________________________________
def param_path(run: int, mode: str, *, kaon: bool = False) -> Path:
    """Per-run DC param path touched by this mode (fit input / written)."""
    suffix = particle_suffix(kaon)
    if mode == "t0":
        return (
            config.PARAM_DIR / "DCTDC" / config.SUB_DIR
            / f"DCTdcParam_run{run:05d}_{suffix}"
        )
    if mode == "drift":
        return (
            config.PARAM_DIR / "DCDRFT" / config.SUB_DIR
            / f"DCDriftParam_run{run:05d}_{suffix}.root"
        )
    if mode in ("resi", "reso"):
        return (
            config.PARAM_DIR / "DCGEO" / config.SUB_DIR
            / f"DCGeomParam_run{run:05d}_{suffix}"
        )
    raise ValueError(f"unsupported dc mode for param path: {mode!r}")


#_____________________________________________________________________________
def blc_ids(bcin: bool = False, all_chambers: bool = False) -> list[str]:
    if all_chambers:
        return ["1", "2"]
    return ["1" if bcin else "2"]


#_____________________________________________________________________________
def pdf_name(run: int, blc: str, mode: str, kaon: bool) -> str:
    if mode not in _TAG:
        raise ValueError(f"unsupported mode {mode!r}")
    return f"run{run:05d}_BLC{blc}_{_TAG[mode]}_{particle_suffix(kaon)}.pdf"


#_____________________________________________________________________________
def source_paths(
    run: int,
    mode: str,
    *,
    kaon: bool = False,
    bcin: bool = False,
    all_chambers: bool = False,
) -> list[Path]:
    if mode not in MODES:
        raise ValueError(f"unsupported mode {mode!r}")
    if all_chambers and mode != "reso":
        all_chambers = False
    base = Path(config.OUTPUT_DIR) / "img" / f"run{run:05d}"
    return [
        base / pdf_name(run, blc, mode, kaon)
        for blc in blc_ids(bcin=bcin, all_chambers=all_chambers)
    ]


#_____________________________________________________________________________
def post_dc_qa(
    run: int,
    mode: str,
    *,
    kaon: bool = False,
    bcin: bool = False,
    all_chambers: bool = False,
    config_path: Path | None = None,
    dry_run: bool = False,
    manifest: dict[str, Any] | None = None,
    pdf_paths: list[Path] | None = None,
) -> tuple[bool, str]:
    """Post chamber QA PDF(s) for (run, mode). Missing PDF -> failure message."""
    if mode not in MODES:
        return False, f"unsupported mode {mode!r}"
    paths = list(pdf_paths) if pdf_paths is not None else source_paths(
        run, mode, kaon=kaon, bcin=bcin, all_chambers=all_chambers,
    )
    missing = [p.name for p in paths if not p.is_file()]
    if missing and not dry_run:
        return False, f"missing PDF(s): {', '.join(missing)}"

    suffix = particle_suffix(kaon)
    chamber = "all" if all_chambers and mode == "reso" else ("bcin" if bcin else "bcout")
    mode_key = f"dc_{mode}_{chamber}"
    notes = []
    automatic = bool(((manifest or {}).get("meta") or {}).get("auto"))
    for path in paths:
        caption = f"run{run:05d} dc {mode} {path.name}"
        manifest_meta = (manifest or {}).get("meta") or {}
        if manifest_meta.get("input_invalid"):
            caption += "\n【入力不正】driftの入力が空または無効です。定数は更新していません。窓と入力補正を確認し、decodeからやり直してください。"
        elif manifest_meta.get("qa_only"):
            caption += "\n【QA-only】既存decodeのQA再生成です。較正パラメータは書き換えていません。"
        fit_rc = manifest_meta.get("fit_rc")
        if fit_rc == 2 and mode in ("resi", "reso"):
            caption += (
                f"\n【反復途中】未収束のため decode → 同じ {mode} を自動反復します。"
                + ("auto運転のため承認操作は不要です。" if automatic
                   else f"この PDF に承認ボタンはありません。{mode} 段階終了時に承認・確認ボタンを表示します。")
            )
        elif fit_rc == 3:
            caption += "\n【要確認】自動反復を停止します。後続の確認メッセージから判断してください。"
        elif fit_rc == 0:
            caption += ("\n【段階の計算完了】auto運転のため承認操作は不要です。"
                        if automatic else "\n【段階の計算完了】後続の承認メッセージで確認してください。")
        ok, msg = slack_notify.post_pdf(
            run,
            mode_key,
            path,
            caption,
            particle_suffix=suffix,
            config_path=config_path,
            dry_run=dry_run,
            manifest=manifest,
        )
        if not ok:
            return False, msg
        notes.append(msg)
    return True, "; ".join(notes)


#_____________________________________________________________________________
def try_post_after_dcprm(
    run: int,
    mode: str,
    *,
    kaon: bool = False,
    bcin: bool = False,
    all_chambers: bool = False,
    session: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Seal QA manifest first (Slack-independent), then best-effort Slack post."""
    manifest = None
    sealed = None
    if session is not None:
        ok, msg, hashes = qa_session.verify_sources(session)
        if not ok:
            return False, f"QA seal skipped (verify failed): {msg}"
        paths = [Path(p) for p in session["expected"]]
        sealed = qa_session.seal_outputs(session, paths)
        if mode in ("resi", "reso"):
            from . import dcgeo_scope

            session.setdefault("meta", {})["dcgeo_scope"] = (
                dcgeo_scope.manifest_scope(param_path(run, mode, kaon=kaon))
            )
        if not (session.get("meta") or {}).get("qa_only"):
            qa_session.attach_params(
                session, [param_path(run, mode, kaon=kaon)], role="written",
            )
        manifest_path = qa_session.write_manifest(
            session, source_hashes=hashes, output_pdfs=sealed,
        )
        manifest = qa_session.load_manifest(manifest_path)
    _, status = load_slack_config()
    if status in ("missing", "disabled"):
        return True, f"slack skip: {status}"
    return post_dc_qa(
        run, mode, kaon=kaon, bcin=bcin, all_chambers=all_chambers, dry_run=False,
        manifest=manifest, pdf_paths=sealed,
    )
