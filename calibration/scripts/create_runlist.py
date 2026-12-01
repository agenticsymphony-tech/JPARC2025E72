#!/usr/bin/env python3
"""Create analyzer conf / runlist / symlink (hodo, DC, D5, D5G4, TPCHit).

Shares Mode-table + multi-run + scratch-batch philosophy with dst_create_runlist.py.
"""

import argparse
import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent.parent
sys.path.append(str(project_root))

from common.lib import calib_runlist, config, hodo_group
from common.lib.param import backup_file

SCRATCH_RUNLIST_DIR = "scratch"
BEAM_GEANT4_DIR = Path("/group/had/sks/Users/sryuta/BeamE72Geant4")

TPCHIT_CONF_TEMPLATE = "analyzer_e72_tpchit_example.conf"
TPCHIT_USER = config.PARAM_DIR / "USER" / "UserParam_e72_tpc_0"
TPCHIT_HDPRM = config.PARAM_DIR / "HDPRM" / "HodoParam_02293"

TpcRunRe = re.compile(r"^tpc_run(\d{5})\.root$")
RunTpcRe = re.compile(r"^run(\d{5})_TPC\.root$")
IrregularTpcRe = re.compile(r"^tpc_run(\d{5})_.+\.root$")
RunLinkRe = re.compile(r"^(run\d{5})_(Hodo|BcOut|BcIn|D5)\.root$")
MiscRunRe = re.compile(r"^(run\d{5})_.+\.root$")

HODO_SUFFIXES = {"0", "Pi_hdprm", "K_hdprm", "Pi_t0", "K_t0", "Pi_hdphc", "K_hdphc"}
DC_SUFFIXES = {"0", "Pi_tdc", "K_tdc", "Pi_drift", "K_drift", "Pi_resi", "K_resi"}
D5_SUFFIXES = {"Pi", "K"}
FINAL_SUFFIXES = {"hdphc", "resi"}

MODES = {
    "hodo": {
        "cli": "--hodo",
        "mode_label": "hodo",
        "root_prefix": "Hodo",
        "yml_prefix": "hodo",
        "bin": "./bin/Hodoscope",
        "unit": 50000,
        "option": "",
        "allowed_suffixes": HODO_SUFFIXES,
        "suffix_help": "0, Pi/K_hdprm, Pi/K_t0, Pi/K_hdphc",
        "needs_mom": False,
        "runs_only": False,
        "tpl_yml": "myexample.yml",
        "with_option": True,
    },
    "bcin": {
        "cli": "--bcin",
        "mode_label": "bcin",
        "root_prefix": "BcIn",
        "yml_prefix": "bcin",
        "bin": "./bin/BcInTracking",
        "unit": 25000,
        "option": "-n 2",
        "allowed_suffixes": DC_SUFFIXES,
        "suffix_help": "0, Pi/K_tdc, Pi/K_drift, Pi/K_resi",
        "needs_mom": False,
        "runs_only": False,
        "tpl_yml": "myexample.yml",
        "with_option": True,
    },
    "bcout": {
        "cli": "--bcout",
        "mode_label": "bcout",
        "root_prefix": "BcOut",
        "yml_prefix": "bcout",
        "bin": "./bin/BcOutTracking",
        "unit": 50000,
        "option": "-n 2",
        "allowed_suffixes": DC_SUFFIXES,
        "suffix_help": "0, Pi/K_tdc, Pi/K_drift, Pi/K_resi",
        "needs_mom": False,
        "runs_only": False,
        "tpl_yml": "myexample.yml",
        "with_option": True,
    },
    "d5": {
        "cli": "--d5",
        "mode_label": "d5",
        "root_prefix": "D5",
        "yml_prefix": "d5",
        "bin": "./bin/D5Tracking",
        "unit": 20000,
        "option": "-n 2",
        "allowed_suffixes": D5_SUFFIXES,
        "suffix_help": "Pi, K",
        "needs_mom": True,
        "runs_only": False,
        "tpl_yml": "myexample.yml",
        "with_option": True,
    },
    "d5g4": {
        "cli": "--d5g4",
        "mode_label": "d5",
        "root_prefix": "D5G4",
        "yml_prefix": "d5g4",
        "bin": "./bin/D5BeamMan",
        "unit": 20000,
        "option": "-n 2",
        "allowed_suffixes": None,
        "suffix_help": None,
        "needs_mom": True,
        "runs_only": True,
        "param_suffix_head": "K",
        "tpl_yml": "myexample.yml",
        "with_option": True,
    },
    "tpchit": {
        "cli": "--tpchit",
        "mode_label": "tpchit",
        "root_prefix": "TPC",
        "yml_prefix": "tpchit",
        "bin": "./bin/TPCHit",
        "unit": 500,
        "option": "",
        "allowed_suffixes": None,
        "suffix_help": None,
        "needs_mom": False,
        "runs_only": True,
        "tpl_yml": "tpchit_example.yml",
        "with_option": False,
    },
}

PARAM_DEFS = {
    "USER:":   {"dir": "USER",   "prefix": "UserParam_run",        "tpl": "UserParam_e72_example"},
    "HDPRM:":  {"dir": "HDPRM",  "prefix": "HodoParam_run",        "tpl": "HodoParam_e72_example"},
    "HDPHC:":  {"dir": "HDPHC",  "prefix": "HodoPHCParam_run",     "tpl": "HodoPHCParam_e72_example"},
    "DCTDC:":  {"dir": "DCTDC",  "prefix": "DCTdcParam_run",       "tpl": "DCTdcParam_e72_example"},
    "DCDRFT:": {"dir": "DCDRFT", "prefix": "DCDriftParam_run",     "tpl": "DCDriftParam_e72_example.root"},
    "DCGEO:":  {"dir": "DCGEO",  "prefix": "DCGeomParam_run",      "tpl": "DCGeomParam_e72_example"},
    "D5MTX:":  {"dir": "TM",     "prefix": "D5TransferMatrix_run", "tpl": "D5TransferMatrix_example.param"},
}
NOSUFFIX_KEYS = {"USER:", "D5MTX:"}


def colored(text, color):
    codes = {"green": "32", "cyan": "36", "yellow": "33", "red": "31"}
    return f"\033[{codes.get(color, '0')}m{text}\033[0m"


def set_central_momentum(path, mom):
    mom = float(mom)
    if not math.isfinite(mom) or mom <= 0:
        print(colored(f"Error: CentralMomentum must be finite and > 0, got {mom}", "red"))
        sys.exit(1)
    original = path.read_text()
    lines = original.splitlines(keepends=True)
    found = False
    out = []
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("CentralMomentum:") and not stripped.startswith("#"):
            prefix_ws = line[: len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            out.append(f"{prefix_ws}CentralMomentum: {mom}{newline}")
            found = True
        else:
            out.append(line)
    if not found:
        print(colored(f"Error: CentralMomentum: not found in {path}", "red"))
        sys.exit(1)
    updated = "".join(out)
    if updated != original:
        backup_file(path)
        path.write_text(updated)


def check_cobo_consistency():
    if not TPCHIT_USER.exists() or not TPCHIT_HDPRM.exists():
        print(colored("Warning: TPCHit USER/HDPRM not found; skip CoBo check", "yellow"))
        return

    cobo_min = cobo_max = None
    for line in TPCHIT_USER.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "COBO_TDC":
            cobo_min = float(parts[1])
            cobo_max = float(parts[2])
            break
    if cobo_min is None:
        print(colored("Warning: COBO_TDC not found in UserParam_e72_tpc_0", "yellow"))
        return

    hdprm_offsets = []
    in_cobo = False
    for line in TPCHIT_HDPRM.read_text().splitlines():
        if line.startswith("#COBO"):
            in_cobo = True
            continue
        if in_cobo:
            if line.startswith("#") or not line.strip():
                break
            parts = line.split()
            if len(parts) >= 6:
                hdprm_offsets.append(float(parts[5]))

    if not hdprm_offsets:
        print(colored("Warning: #COBO section not found in HodoParam_02293", "yellow"))
        return

    offset = hdprm_offsets[0]
    if offset < cobo_min or offset > cobo_max:
        print(colored(
            f"Warning: CoBo mismatch — HDPRM offset {offset:.0f} "
            f"outside USER COBO_TDC [{cobo_min:.0f}, {cobo_max:.0f}]",
            "yellow",
        ))
    else:
        print(colored(
            f"CoBo OK: HDPRM offset {offset:.0f} within "
            f"USER COBO_TDC [{cobo_min:.0f}, {cobo_max:.0f}]",
            "green",
        ))


def resolve_actual_file(path: Path) -> Path:
    if path.is_symlink():
        target = path.resolve()
        if target.exists():
            return target
    if path.is_file() and not path.is_symlink():
        return path.resolve()
    return path.resolve()


def ensure_data_symlink(link_path: Path, target: Path):
    """Replace existing symlink or file at link_path with a new symlink."""
    try:
        if link_path.is_symlink() or link_path.exists() or link_path.is_file():
            link_path.unlink()
        os.symlink(target.resolve(), link_path)
    except OSError as e:
        print(colored(f"Warning: Failed to create symlink: {e}", "yellow"))


def migrate_tpchit_root(run_num: int, dry_run: bool = False):
    data_dir = config.DATA_DIR
    decode_dir = config.DECODE_DIR
    run_tag = f"run{run_num:05d}"
    dest_dir = decode_dir / run_tag
    dest_file = dest_dir / f"{run_tag}_TPC.root"
    symlink_path = data_dir / f"{run_tag}_TPC.root"
    legacy_path = data_dir / f"tpc_{run_tag}.root"

    sources = []
    if legacy_path.exists() or legacy_path.is_symlink():
        sources.append(resolve_actual_file(legacy_path))
    if symlink_path.exists() or symlink_path.is_symlink():
        resolved = resolve_actual_file(symlink_path)
        if resolved not in sources:
            sources.append(resolved)

    real_files = [p for p in sources if p.is_file()]
    if len(real_files) > 1:
        print(colored(
            f"[SKIP] run {run_num:05d}: multiple real files — consult manually",
            "yellow",
        ))
        for p in real_files:
            print(f"         {p}")
        return False

    if dest_file.exists() and dest_file.is_file():
        if symlink_path.is_symlink() and symlink_path.resolve() == dest_file.resolve():
            print(colored(f"[OK] run {run_num:05d}: already migrated", "green"))
            return True
        if not real_files:
            print(colored(f"[OK] run {run_num:05d}: dest exists, fixing symlink", "green"))
            if not dry_run:
                dest_dir.mkdir(parents=True, exist_ok=True)
                if symlink_path.exists() or symlink_path.is_symlink():
                    symlink_path.unlink()
                os.symlink(dest_file.resolve(), symlink_path)
                if legacy_path.exists() or legacy_path.is_symlink():
                    legacy_path.unlink()
            return True

    if not real_files:
        print(colored(f"[SKIP] run {run_num:05d}: no source ROOT found", "yellow"))
        return False

    src = real_files[0]
    print(colored(f"[MOVE] run {run_num:05d}: {src.name} -> {dest_file}", "cyan"))
    if dry_run:
        return True

    dest_dir.mkdir(parents=True, exist_ok=True)
    if dest_file.exists() or dest_file.is_symlink():
        dest_file.unlink()
    shutil.move(str(src), str(dest_file))

    for p in (symlink_path, legacy_path):
        if p.exists() or p.is_symlink():
            p.unlink()
    os.symlink(dest_file.resolve(), symlink_path)
    return True


def migrate_all_tpchit_roots(run_nums=None, dry_run: bool = False):
    data_dir = config.DATA_DIR
    consult = []

    for entry in sorted(data_dir.iterdir()):
        if not entry.name.endswith(".root"):
            continue
        m_irreg = IrregularTpcRe.match(entry.name)
        if m_irreg:
            consult.append(entry.name)
            continue

    if consult:
        print(colored("\n--- Irregular filenames (manual review) ---", "yellow"))
        for name in consult:
            print(f"  {name}")

    if run_nums is None:
        run_set = set()
        for entry in data_dir.iterdir():
            m1 = TpcRunRe.match(entry.name)
            m2 = RunTpcRe.match(entry.name)
            if m1:
                run_set.add(int(m1.group(1)))
            elif m2:
                run_set.add(int(m2.group(1)))
        run_nums = sorted(run_set)

    migrated = 0
    for run_num in run_nums:
        if migrate_tpchit_root(run_num, dry_run=dry_run):
            migrated += 1

    print(colored(f"\n[MIGRATE] processed {migrated}/{len(run_nums)} run(s)", "green"))
    return migrated


def find_calibration_final(run_tag: str, kind: str):
    decode_dir = config.DECODE_DIR / run_tag
    if not decode_dir.exists():
        return None
    patterns = {
        "Hodo": f"{run_tag}_Hodo_hdphc_*.root",
        "BcOut": f"{run_tag}_BcOut_resi_*.root",
        "BcIn": f"{run_tag}_BcIn_resi_*.root",
        "D5": f"{run_tag}_D5_*.root",
    }
    cands = sorted(decode_dir.glob(patterns[kind]))
    return cands[0] if cands else None


def move_misc_to_scratch(dry_run: bool = False):
    data_dir = config.DATA_DIR
    scratch = config.SCRATCH_DIR
    moved = 0

    for entry in sorted(data_dir.iterdir()):
        if not entry.is_file() or entry.is_symlink():
            continue
        dest_dir = None
        if IrregularTpcRe.match(entry.name):
            run_tag = f"run{int(IrregularTpcRe.match(entry.name).group(1)):05d}"
            dest_dir = scratch / run_tag
        elif MiscRunRe.match(entry.name) and not RunLinkRe.match(entry.name):
            run_tag = MiscRunRe.match(entry.name).group(1)
            dest_dir = scratch / run_tag
        if dest_dir is None:
            continue

        dest = dest_dir / entry.name
        print(colored(f"[SCRATCH] {entry.name} -> {dest}", "cyan"))
        if dry_run:
            moved += 1
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        shutil.move(str(entry), str(dest))
        moved += 1

    print(colored(f"[SCRATCH] moved {moved} file(s)", "green"))
    return moved


def fix_calibration_symlinks(dry_run: bool = False):
    data_dir = config.DATA_DIR
    fixed = 0

    for link in sorted(data_dir.glob("run*_*.root")):
        if not link.is_symlink():
            continue
        m = RunLinkRe.match(link.name)
        if not m:
            continue
        run_tag, kind = m.group(1), m.group(2)
        final = find_calibration_final(run_tag, kind)
        if final is None:
            continue
        if link.resolve() == final.resolve():
            continue
        if "scratch_root" not in str(link.resolve()) and str(config.DECODE_DIR) in str(link.resolve()):
            continue
        print(colored(f"[LINK] {link.name} -> {final}", "cyan"))
        if not dry_run:
            link.unlink()
            os.symlink(final.resolve(), link)
        fixed += 1

    print(colored(f"[LINK] fixed {fixed} symlink(s)", "green"))
    return fixed


def organize_storage(dry_run: bool = False):
    print(colored("=== Organize group storage ===", "cyan"))
    move_misc_to_scratch(dry_run=dry_run)
    fix_calibration_symlinks(dry_run=dry_run)
    migrate_all_tpchit_roots(run_nums=None, dry_run=dry_run)


def tpchit_era_conf_name(run_num: int) -> str:
    if run_num < 2568:
        return "analyzer_e72_example1.conf"
    if run_num < 3642:
        return "analyzer_e72_example2.conf"
    return "analyzer_e72_example3.conf"


def read_digit_cmap(conf_path: Path):
    digit = cmap = None
    for line in conf_path.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            if parts[0] == "DIGIT:":
                digit = parts[1]
            elif parts[0] == "CMAP:":
                cmap = parts[1]
    if digit is None or cmap is None:
        print(colored(f"Error: DIGIT/CMAP not found in {conf_path}", "red"))
        sys.exit(1)
    return digit, cmap


def resolve_conf_template(conf_dir: Path, name: str) -> Path:
    """Prefer conf/example/<name>, then conf/<name> (param snapshot layout)."""
    candidates = [conf_dir / "example" / name, conf_dir / name]
    for path in candidates:
        if path.is_file():
            return path
    tried = ", ".join(str(p) for p in candidates)
    print(colored(f"Error: conf template not found: {name} (tried {tried})", "red"))
    sys.exit(1)


def resolve_param_template(param_subdir: str, name: str, *, required: bool = False) -> Path:
    """Prefer {dir}/example/<name>, then {dir}/<name>."""
    base = config.PARAM_DIR / param_subdir
    candidates = [base / "example" / name, base / name]
    for path in candidates:
        if path.is_file():
            return path
    if required:
        tried = ", ".join(str(p) for p in candidates)
        print(colored(
            f"Error: param template not found: {name} (tried {tried})",
            "red",
        ))
        sys.exit(1)
    return candidates[0]


def param_template_rel(param_subdir: str, name: str) -> str:
    path = resolve_param_template(param_subdir, name, required=False)
    return "param/" + path.relative_to(config.PARAM_DIR).as_posix()


def ensure_tpchit_conf(run_num: int) -> str:
    conf_dir = config.PARAM_DIR / "conf"
    sub_conf_dir = conf_dir / config.SUB_DIR
    sub_conf_dir.mkdir(parents=True, exist_ok=True)

    target = sub_conf_dir / f"analyzer_run{run_num:05d}_tpchit.conf"
    rel = f"param/conf/{config.SUB_DIR}/{target.name}"
    if target.exists():
        print(colored(f"Keeping existing TPCHit conf: {target}", "cyan"))
        return rel

    tpl_path = resolve_conf_template(conf_dir, TPCHIT_CONF_TEMPLATE)
    era_path = resolve_conf_template(conf_dir, tpchit_era_conf_name(run_num))
    digit, cmap = read_digit_cmap(era_path)

    out_lines = []
    for line in tpl_path.read_text().splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("DIGIT:"):
            prefix = line[: len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            out_lines.append(f"{prefix}DIGIT:\t\t{digit}{newline}")
        elif stripped.startswith("CMAP:"):
            prefix = line[: len(line) - len(stripped)]
            newline = "\n" if line.endswith("\n") else ""
            out_lines.append(f"{prefix}CMAP:\t\t{cmap}{newline}")
        else:
            out_lines.append(line)

    target.write_text("".join(out_lines))
    return rel


def batch_runlist_name(yml_prefix: str, run_nums: list) -> str:
    run_nums = sorted(run_nums)
    if len(run_nums) == 1:
        return f"{yml_prefix}_run{run_nums[0]:05d}.yml"
    return f"{yml_prefix}_{run_nums[0]:05d}-{run_nums[-1]:05d}_{len(run_nums)}runs.yml"


def write_runlist(path: Path, mode: dict, runs_info: list):
    runlist_dir = config.ANALYZER_DIR / "runmanager/runlist"
    tpl_path = runlist_dir / mode["tpl_yml"]
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(tpl_path) as f_tpl:
        tpl_lines = f_tpl.readlines()

    with open(path, "w") as f_out:
        for line in tpl_lines:
            if line.strip() == "RUN:":
                break
            f_out.write(line)
        f_out.write("RUN:\n")
        for run_info in runs_info:
            f_out.write(f"  {run_info['label']}\n")
            f_out.write(f"    bin: {run_info['bin']}\n")
            f_out.write(f"    conf: {run_info['conf']}\n")
            f_out.write(f"    data: {run_info['data']}\n")
            f_out.write(f"    root: {run_info['root']}\n")
            f_out.write(f"    unit: {run_info['unit']}\n")
            if mode.get("with_option"):
                f_out.write(f"    option: {run_info.get('option', '')}\n")


def setup_tpchit_run(run_num: int):
    mode = MODES["tpchit"]
    run_tag = f"run{run_num:05d}"

    (config.OUTPUT_DIR / "root" / run_tag).mkdir(parents=True, exist_ok=True)
    (config.SCRATCH_DIR / run_tag).mkdir(parents=True, exist_ok=True)
    (config.DECODE_DIR / run_tag).mkdir(parents=True, exist_ok=True)

    root_name = f"{run_tag}_TPC.root"
    actual_root_abs = config.DECODE_DIR / run_tag / root_name

    symlink_path = config.DATA_DIR / f"{run_tag}_TPC.root"
    ensure_data_symlink(symlink_path, actual_root_abs)

    runlist_dir = config.ANALYZER_DIR / "runmanager/runlist"
    runlist_target_file = runlist_dir / config.SUB_DIR / f"{mode['yml_prefix']}_{run_tag}.yml"
    conf_rel = ensure_tpchit_conf(run_num)

    run_info = {
        "run_num": run_num,
        "label": f"{run_tag}_tpchit:",
        "bin": mode["bin"],
        "conf": conf_rel,
        "data": f"rawdata/{run_tag}.dat",
        "root": str(actual_root_abs),
        "unit": mode["unit"],
    }

    write_runlist(runlist_target_file, mode, [run_info])

    return runlist_target_file, symlink_path, actual_root_abs, run_info


def param_abs_path(rel_path: str) -> Path:
    if rel_path.startswith("param/"):
        return config.PARAM_DIR / rel_path[len("param/"):]
    return config.PARAM_DIR / rel_path


def read_conf_param_path(conf_path: Path, p_key: str):
    for line in conf_path.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == p_key:
            return parts[1]
    return None


def find_ref_conf(conf_dir: Path, sub_dir: str, param_run: int, mode_label: str, suffix_head: str):
    primary = conf_dir / sub_dir / f"analyzer_run{param_run:05d}_{mode_label}_{suffix_head}.conf"
    if primary.exists():
        return primary, False
    pattern = f"analyzer_run{param_run:05d}_{mode_label}_*.conf"
    cands = sorted((conf_dir / sub_dir).glob(pattern))
    if cands:
        return cands[0], True
    return None, False


def validate_suffixes(mode: dict, suffixes: list):
    allowed = mode["allowed_suffixes"]
    if allowed is None:
        if suffixes:
            print(colored(
                f"Error: {mode['cli']} does not take suffixes; got {suffixes}",
                "red",
            ))
            sys.exit(1)
        return
    if "G4" in suffixes:
        print(colored(
            "Error: suffix G4 is removed; use --d5g4 instead of --d5 G4",
            "red",
        ))
        sys.exit(1)
    diff = set(suffixes) - allowed
    if diff or not suffixes:
        print(colored(
            f"Error: Invalid suffixes {diff or '(empty)'}. Use: {mode['suffix_help']}",
            "red",
        ))
        sys.exit(1)


def seed_run_parameter(target: Path, template: Path):
    """Make decode and calibration updates use the same initial parameter file."""
    from common.lib.param import exclusive_param_lock

    with exclusive_param_lock(target):
        if target.exists():
            return
        descriptor, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=target.parent)
        os.close(descriptor)
        try:
            shutil.copyfile(template, temporary)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def setup_calibration_run(run_num: int, mode: dict, suffixes: list, ref, mom):
    """Setup one run for hodo/bcin/bcout/d5/d5g4. Returns (yml, link, infos)."""
    SUB_DIR = config.SUB_DIR
    param_run = ref if ref is not None else run_num
    use_ref = ref is not None
    mode_key = mode["yml_prefix"]
    mode_label = mode["mode_label"]
    prefix = mode["root_prefix"]
    is_d5g4 = mode_key == "d5g4"
    if mode.get("needs_mom"):
        mom = calib_runlist.resolve_d5_mom(run_num, mom)

    (config.OUTPUT_DIR / "root" / f"run{run_num:05d}").mkdir(parents=True, exist_ok=True)
    (config.SCRATCH_DIR / f"run{run_num:05d}").mkdir(parents=True, exist_ok=True)
    (config.DECODE_DIR / f"run{run_num:05d}").mkdir(parents=True, exist_ok=True)

    for param_type in ["conf", "USER", "HDPRM", "HDPHC", "DCTDC", "DCDRFT", "DCGEO", "TM"]:
        (config.PARAM_DIR / param_type / SUB_DIR).mkdir(parents=True, exist_ok=True)

    conf_dir = config.PARAM_DIR / "conf"

    def resolve_param_rel_path(p_key, suffix_head):
        p_info = PARAM_DEFS[p_key]
        run_for_file = (
            run_num
            if p_key == "D5MTX:" or (mode_key in ("bcin", "bcout") and p_key == "USER:")
            else param_run
        )
        filename = f"{p_info['prefix']}{run_for_file:05d}"
        if p_key not in NOSUFFIX_KEYS:
            filename += f"_{suffix_head}"
        if p_key == "DCDRFT:":
            filename += ".root"

        tier1_rel = f"param/{p_info['dir']}/{SUB_DIR}/{filename}"
        tier1_abs = config.PARAM_DIR / p_info['dir'] / SUB_DIR / filename
        if tier1_abs.exists():
            return tier1_rel

        if p_key == "USER:" and mode_key in ("bcin", "bcout"):
            print(colored(
                f"Error: run{run_num:05d} needs its own UserParam for {mode_label}: "
                f"{tier1_abs}",
                "red",
            ))
            sys.exit(1)

        tier3_rel = param_template_rel(p_info["dir"], p_info["tpl"])

        if p_key == "D5MTX:":
            return tier3_rel

        if use_ref:
            ref_conf, ref_conf_fallback = find_ref_conf(
                conf_dir, SUB_DIR, param_run, mode_label, suffix_head,
            )
            if ref_conf is not None:
                borrowed = read_conf_param_path(ref_conf, p_key)
                if borrowed is not None:
                    borrowed_abs = param_abs_path(borrowed)
                    if borrowed_abs.exists():
                        src_note = ref_conf.name
                        if ref_conf_fallback:
                            src_note += " (fallback conf)"
                        print(colored(
                            f"Warning: --ref {param_run} {filename} not found; "
                            f"using {borrowed} from {src_note}",
                            "yellow",
                        ))
                        return borrowed

            tier3_abs = param_abs_path(tier3_rel)
            if tier3_abs.exists():
                print(colored(
                    f"Warning: --ref {param_run} {filename} not found; "
                    f"using template {tier3_rel}",
                    "yellow",
                ))
                return tier3_rel
            print(colored(f"Error: param not found: {tier3_abs}", "red"))
            sys.exit(1)

        if ((p_key in ("DCGEO:", "DCDRFT:") and mode_key in ("bcin", "bcout"))
                or (p_key == "HDPHC:" and mode_key == "hodo")):
            template = resolve_param_template(p_info["dir"], p_info["tpl"], required=True)
            seed_run_parameter(tier1_abs, template)
            return tier1_rel
        return tier3_rel

    d5_mtx_dest = None
    if mode_label == "d5":
        d5_mtx_src = resolve_param_template(
            "TM", "D5TransferMatrix_example.param", required=True,
        )
        d5_mtx_dest = config.PARAM_DIR / "TM" / SUB_DIR / f"D5TransferMatrix_run{run_num:05d}"
        if not d5_mtx_dest.exists():
            shutil.copy(d5_mtx_src, d5_mtx_dest)
        if mom is not None:
            set_central_momentum(d5_mtx_dest, mom)

    work_suffixes = ["G4"] if is_d5g4 else list(suffixes)
    all_runs_info = []
    symlink_path = None
    g4_symlink_path = None

    for suffix in work_suffixes:
        if is_d5g4:
            param_suffix_head = mode["param_suffix_head"]
            suffix_head = param_suffix_head
            suffix_type = "G4"
            label_suffix = "G4"
        else:
            suffix_head = suffix.split("_")[0]
            suffix_type = suffix.split("_")[1] if "_" in suffix else suffix
            param_suffix_head = suffix_head
            label_suffix = suffix

        is_final = suffix_type in FINAL_SUFFIXES or mode_label == "d5"

        conf_target_file = (
            conf_dir / SUB_DIR
            / f"analyzer_run{run_num:05d}_{mode_label}_{param_suffix_head}.conf"
        )
        if not conf_target_file.exists():
            if run_num < 2568:
                example_base = "analyzer_e72_example1.conf"
            elif run_num < 3642:
                example_base = "analyzer_e72_example2.conf"
            else:
                example_base = "analyzer_e72_example3.conf"
            shutil.copy(resolve_conf_template(conf_dir, example_base), conf_target_file)

        buf = []
        has_d5mtx = False
        with open(conf_target_file) as f:
            for line in f:
                s_list = line.split()
                if len(s_list) > 1 and s_list[0] in PARAM_DEFS:
                    p_key = s_list[0]
                    if p_key == "D5MTX:":
                        has_d5mtx = True
                    s_list[1] = resolve_param_rel_path(p_key, param_suffix_head)
                buf.append(s_list)

        if mode_label == "d5" and not has_d5mtx:
            buf.append(["D5MTX:", resolve_param_rel_path("D5MTX:", param_suffix_head)])

        with open(conf_target_file, mode="w") as f:
            for l in buf:
                f.write(("\t".join(str(item) for item in l) if l else "") + "\n")

        if is_d5g4:
            root_name = f"run{run_num:05d}_D5G4.root"
        elif suffix_head == suffix_type:
            root_name = f"run{run_num:05d}_{prefix}_{suffix_head}.root"
        else:
            root_name = f"run{run_num:05d}_{prefix}_{suffix_type}_{suffix_head}.root"

        out_dir_abs = (config.DECODE_DIR if is_final else config.SCRATCH_DIR) / f"run{run_num:05d}"
        actual_root_abs = out_dir_abs / root_name

        if is_d5g4:
            BEAM_GEANT4_DIR.mkdir(parents=True, exist_ok=True)
            g4_symlink_path = BEAM_GEANT4_DIR / root_name
            ensure_data_symlink(g4_symlink_path, actual_root_abs)
            symlink_path = g4_symlink_path
        else:
            symlink_name = f"run{run_num:05d}_{prefix}.root"
            symlink_path = config.DATA_DIR / symlink_name
            ensure_data_symlink(symlink_path, actual_root_abs)

        all_runs_info.append({
            "run_num": run_num,
            "label": f"run{run_num:05d}_{label_suffix}_{mode_label}:",
            "bin": mode["bin"],
            "conf": f"param/conf/{SUB_DIR}/{conf_target_file.name}",
            "data": f"rawdata/run{run_num:05d}.dat",
            "root": str(actual_root_abs),
            "unit": mode["unit"],
            "option": mode["option"],
        })

    runlist_dir = config.ANALYZER_DIR / "runmanager/runlist"
    runlist_target_file = (
        runlist_dir / SUB_DIR / f"{mode['yml_prefix']}_run{run_num:05d}.yml"
    )
    write_runlist(runlist_target_file, mode, all_runs_info)

    display_prefix = "D5G4" if is_d5g4 else prefix
    print(colored(
        f"\n[SUCCESS] Setup for Run {run_num} "
        f"{['G4'] if is_d5g4 else suffixes} ({display_prefix})",
        "green",
    ))
    print(f"  - Params from: run{param_run:05d}" + (" (--ref)" if use_ref else ""))
    print(f"  - Binary: {mode['bin']}")
    if d5_mtx_dest is not None:
        print(f"  - D5MTX: {d5_mtx_dest}")
        if mom is not None:
            print(f"  - CentralMomentum: {mom} GeV/c")
    if g4_symlink_path is not None:
        print(f"  - G4 Link: {g4_symlink_path}")
    else:
        print(f"  - Stable Link: {symlink_path}")

    print(colored("\n--- Config File Content ---", "cyan"))
    sample_suffix_head = (
        mode.get("param_suffix_head")
        if is_d5g4
        else suffixes[0].split("_")[0]
    )
    conf_file = (
        config.PARAM_DIR / "conf" / SUB_DIR
        / f"analyzer_run{run_num:05d}_{mode_label}_{sample_suffix_head}.conf"
    )
    print(colored(f"File: {conf_file.relative_to(config.ANALYZER_DIR)}", "yellow"))
    with open(conf_file) as f:
        print(f.read())

    print(colored("--- Runlist File Content ---", "cyan"))
    print(colored(f"File: {runlist_target_file.relative_to(config.ANALYZER_DIR)}", "yellow"))
    with open(runlist_target_file) as f:
        print(f.read())
    print("-" * 60)

    return runlist_target_file, symlink_path, all_runs_info


def resolve_mode(args):
    if args.tpchit:
        return MODES["tpchit"]
    if args.d5g4:
        return MODES["d5g4"]
    if args.d5:
        return MODES["d5"]
    if args.bcin:
        return MODES["bcin"]
    if args.bcout:
        return MODES["bcout"]
    if args.hodo:
        return MODES["hodo"]
    # default: hodo (same as before when no mode flag)
    return MODES["hodo"]


def parse_runs_and_suffixes(mode: dict, positional: list):
    """Split positional args into run_nums and suffixes.

    Tokens in allowed_suffixes (e.g. "0") are suffixes first.
    Digits with value >= 1 are run numbers; "0" is never a run.
    """
    run_nums = []
    suffixes = []
    allowed = mode.get("allowed_suffixes") or set()
    for x in positional:
        if x in allowed:
            suffixes.append(x)
        elif x.isdigit() and int(x) >= 1:
            run_nums.append(int(x))
        else:
            # non-digits, or "0" when not in allowed (e.g. --d5)
            suffixes.append(x)

    if mode["runs_only"]:
        if suffixes:
            print(colored(
                f"Error: {mode['cli']} takes run numbers only; got {suffixes}",
                "red",
            ))
            sys.exit(1)
    else:
        validate_suffixes(mode, suffixes)

    return sorted(set(run_nums)), suffixes


def main():
    parser = argparse.ArgumentParser(
        prog="create_runlist",
        description=(
            "Create analyzer .conf and .yml runlist files "
            "(Mode-table + multi-run + scratch batch, like dst_create_runlist)."
        ),
    )
    parser.add_argument(
        "positional",
        type=str,
        nargs="*",
        help="Run number(s) and/or suffixes (digits>=1=runs; \"0\" is a suffix, not a run)",
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument("--hodo", action="store_true", help="Hodoscope calibration (default)")
    group.add_argument("--bcout", action="store_true", help="BcOut calibration")
    group.add_argument("--bcin", action="store_true", help="BcIn calibration")
    group.add_argument("--d5", action="store_true", help="D5Tracking (suffix Pi/K)")
    group.add_argument("--d5g4", action="store_true", help="D5BeamMan / Geant4 BeamMan profile")
    group.add_argument("--tpchit", action="store_true", help="TPCHit decode")
    parser.add_argument("--ref", type=int, default=None, help="Use calibrated params from this run")
    parser.add_argument("--mom", type=float, default=None, help="D5 central momentum in GeV/c")
    parser.add_argument(
        "--migrate", action="store_true",
        help="Migrate existing tpc_run*.root files to root/runNNNNN/runNNNNN_TPC.root",
    )
    parser.add_argument(
        "--organize", action="store_true",
        help="Move irregular files to scratch and fix calibration symlinks",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show actions without moving files")

    args = parser.parse_args()

    if args.organize:
        organize_storage(dry_run=args.dry_run)
        return

    mode = resolve_mode(args)

    if args.mom is not None and not mode["needs_mom"]:
        print(colored("Error: --mom is only valid with --d5 or --d5g4", "red"))
        sys.exit(1)
    if args.mom is not None and (not math.isfinite(args.mom) or args.mom <= 0):
        print(colored("Error: --mom must be finite and > 0", "red"))
        sys.exit(1)

    if args.migrate and mode["yml_prefix"] != "tpchit":
        print(colored("Error: --migrate requires --tpchit", "red"))
        sys.exit(1)

    run_nums, suffixes = parse_runs_and_suffixes(mode, args.positional)
    if mode["yml_prefix"] == "hodo" and args.ref is not None and not args.dry_run:
        try:
            group = hodo_group.group_for_representative_run(args.ref)
            if group is not None and set(run_nums).intersection(group["runs"]):
                created_params = hodo_group.prepare_group_user_params(group)
                print(
                    f"[HODO_GROUP] prepared {len(created_params)} missing "
                    "run-specific UserParam file(s)"
                )
        except (OSError, TypeError, ValueError) as error:
            print(colored(f"Error: Hodo group UserParam preparation failed: {error}", "red"))
            sys.exit(1)

    if mode["yml_prefix"] == "tpchit":
        check_cobo_consistency()
        if args.migrate:
            migrate_all_tpchit_roots(run_nums or None, dry_run=args.dry_run)
            if args.dry_run:
                return
        if not run_nums and not args.migrate:
            print(colored("Error: --tpchit requires at least one run number", "red"))
            sys.exit(1)
        if not run_nums:
            return

        all_run_infos = []
        for run_num in run_nums:
            yml, link, root, run_info = setup_tpchit_run(run_num)
            all_run_infos.append(run_info)
            era = tpchit_era_conf_name(run_num)
            print(colored(f"\n[SUCCESS] TPCHit setup for run {run_num:05d}", "green"))
            print(f"  - Conf: {run_info['conf']} (DIGIT/CMAP from {era})")
            print(f"  - Root: {root}")
            print(f"  - Link: {link}")
            print(colored(f"  - Runlist: {yml.relative_to(config.ANALYZER_DIR)}", "cyan"))
            print(colored("\n--- Runlist File Content ---", "cyan"))
            with open(yml) as f:
                print(f.read())

        if len(all_run_infos) > 1:
            runlist_dir = config.ANALYZER_DIR / "runmanager/runlist"
            batch_name = batch_runlist_name(mode["yml_prefix"], run_nums)
            batch_yml = runlist_dir / SCRATCH_RUNLIST_DIR / batch_name
            write_runlist(batch_yml, mode, all_run_infos)
            print(colored(
                f"\n[BATCH] Combined runlist for parallel decode ({len(all_run_infos)} runs)",
                "green",
            ))
            print(colored(f"  - {batch_yml.relative_to(config.ANALYZER_DIR)}", "cyan"))
            print(colored("\n--- Batch Runlist File Content ---", "cyan"))
            with open(batch_yml) as f:
                print(f.read())
        return

    if not run_nums:
        print(colored("Error: at least one run number is required", "red"))
        sys.exit(1)

    all_infos = []
    for run_num in run_nums:
        _yml, _link, infos = setup_calibration_run(
            run_num, mode, suffixes, args.ref, args.mom,
        )
        all_infos.extend(infos)

    if len(run_nums) > 1:
        runlist_dir = config.ANALYZER_DIR / "runmanager/runlist"
        batch_name = batch_runlist_name(mode["yml_prefix"], run_nums)
        batch_yml = runlist_dir / SCRATCH_RUNLIST_DIR / batch_name
        write_runlist(batch_yml, mode, all_infos)
        print(colored(
            f"\n[BATCH] Combined runlist ({len(run_nums)} runs, {len(all_infos)} entries)",
            "green",
        ))
        print(colored(f"  - {batch_yml.relative_to(config.ANALYZER_DIR)}", "cyan"))
        print(colored("\n--- Batch Runlist File Content ---", "cyan"))
        with open(batch_yml) as f:
            print(f.read())


if __name__ == "__main__":
    main()
