
"""Channel identities and histogram names for explicit Hodo fit review."""
from __future__ import annotations

import re
from . import config

DETECTOR_QUANTITIES = {
    "BH2": ("mip", "tdc"),
    "BHT": ("tot", "tdc"),
    "BAC": ("pedestal", "tdc"),
    "KVC": ("pedestal", "tdc"),
    "T1": ("mip", "tdc"),
    "CVC": ("mip", "tdc"),
    "SAC3": ("mip", "tdc"),
    "SFV": ("tdc",),
}
QUANTITY_LABELS = {"mip": "ADC MIP", "pedestal": "ADC pedestal",
                   "tdc": "TDC", "tot": "ToT"}
BINARY_NAME = "HODO_FIT_PREVIEW"


def validate_target(detector, quantity):
    detector = str(detector).upper()
    if detector not in DETECTOR_QUANTITIES or quantity not in DETECTOR_QUANTITIES[detector]:
        raise ValueError("この検出器・較正項目は対応していません")
    return detector, quantity


def channels(detector, quantity):
    detector, quantity = validate_target(detector, quantity)
    if detector == "BAC" and quantity == "tdc":
        return [(4, "U")]
    sides = ("A", "B", "C", "D", "S") if detector == "KVC" and quantity == "pedestal" else (
        ("S",) if detector == "KVC" else ("U", "D") if config.DETECTOR_N_UD_LIST[detector] == 2 else ("U",)
    )
    count = config.NUM_OF_CH[detector] + (1 if detector == "BAC" else 0)
    return [(segment, side) for segment in range(count) for side in sides]


def key(detector, segment, side, quantity):
    detector, quantity = validate_target(detector, quantity)
    segment, side = int(segment), str(side).upper()
    if (segment, side) not in channels(detector, quantity):
        raise ValueError("チャンネルが検出器の範囲外です")
    stem = f"{detector.lower()}-{segment}-{side.lower()}"
    return stem if detector == "BH2" and quantity == "mip" else stem + "-" + quantity


def parse_key(value):
    value = str(value)
    legacy = re.fullmatch(r"bh2-(\d+)-(u|d)", value)
    match = re.fullmatch(r"([a-z0-9]+)-(\d+)-([a-z])-(mip|pedestal|tdc|tot)", value)
    if legacy:
        detector, segment, side, quantity = "BH2", int(legacy[1]), legacy[2].upper(), "mip"
    elif match:
        detector, segment, side, quantity = match[1].upper(), int(match[2]), match[3].upper(), match[4]
    else:
        raise ValueError("Hodoのチャンネル指定が不正です")
    if key(detector, segment, side, quantity) != value:
        raise ValueError("Hodoチャンネルは正規の表記で指定してください")
    return detector, segment, side, quantity


def histogram(detector, segment, side, quantity):
    detector, quantity = validate_target(detector, quantity)
    if quantity == "tot":
        return f"{detector}_Hit_TOT_seg{segment}{side}"
    component = side.lower() if detector == "KVC" and side != "S" else side
    return f"{detector}_{'TDC' if quantity == 'tdc' else 'ADC'}_seg{segment}{component}"


def label(value):
    detector, segment, side, quantity = parse_key(value)
    return f"{detector} seg{segment} {side} · {QUANTITY_LABELS[quantity]}"


def parameter_count(quantity):
    return 3 if quantity == "tdc" else 4


def units(quantity):
    return "TDC channel" if quantity == "tdc" else "ToT" if quantity == "tot" else "ADC channel"


def review_flag_key(row):
    """Return only a known auto-QA flag's exact editable channel."""
    if row.get("family") != "hodo" or row.get("mode") != "hdprm" or row.get("source") != "auto":
        return None
    detector = str(row.get("det") or "").upper()
    channel = str(row.get("channel") or "")
    if detector == "BAC" and channel == "BAC:tdc_sum":
        return key("BAC", 4, "U", "tdc")
    match = re.fullmatch(r"(BAC|KVC):seg(\d+):(tdc|adc)", channel)
    if not match or match[1] != detector:
        generic = re.fullmatch(r"([A-Z0-9]+):seg(\d+):([A-Z]):(mip|pedestal|tdc|tot)", channel)
        if generic and generic[1] == detector:
            try:
                return key(detector, int(generic[2]), generic[3], generic[4])
            except ValueError:
                pass
        return None
    quantity = "tdc" if match[3] == "tdc" else "pedestal"
    if detector == "KVC" and quantity != "tdc":
        return None
    return key(detector, int(match[2]), "S" if detector == "KVC" else "U", quantity)



def flag_label(detector, segment, side, quantity):
    if detector == "BAC" and quantity == "tdc":
        return "BAC:tdc_sum"
    if detector == "BAC" and quantity == "pedestal":
        return f"BAC:seg{segment}:adc"
    if detector == "KVC" and quantity == "tdc":
        return f"KVC:seg{segment}:tdc"
    return f"{detector}:seg{segment}:{side}:{quantity}"


def manual_fit_failures(run, detector, particle, tree):
    """A requested manual update must be valid in the new production result."""
    from . import fit_overrides
    settings = fit_overrides.load(run).get("fit", {}).get(detector, {}).get("hdprm", {})
    failures = []
    row_by_segment = {int(value): index for index, value in enumerate(tree["ch"])}
    for channel, entry in settings.items():
        try:
            det, segment, side, quantity = parse_key(channel)
        except ValueError:
            continue
        if det != detector or particle not in entry.get(quantity+"_fit", {}):
            continue
        row = 0 if detector == "BAC" and quantity == "tdc" else row_by_segment.get(segment)
        index = ("ABCDS".index(side) if detector == "KVC" and quantity == "pedestal"
                 else 0 if detector == "KVC" or config.DETECTOR_N_UD_LIST[detector] == 1
                 else ("U", "D").index(side))
        prefix = ("tdc" if quantity == "tdc" else "tot" if quantity == "tot"
                  else "adc_p0" if detector == "KVC" else "adc_ped" if quantity == "pedestal" else "adc_mip")
        valid = False
        if row is not None:
            try:
                valid = bool(tree[prefix+"_fit_valid"][row][index])
                method = tree[prefix+"_fit_method"][row][index]
                method = method.decode() if isinstance(method, bytes) else str(method)
                valid = valid and bool(method) and method not in ("invalid", "seed_fallback")
                if detector in ("BAC", "KVC") and quantity == "tdc":
                    valid = valid and bool(tree["tdc_ok"][row])
                if detector == "BAC" and quantity == "pedestal":
                    valid = valid and bool(tree["adc_ok"][row])
            except (KeyError, IndexError, TypeError, ValueError):
                valid = False
        if not valid:
            failures.append(flag_label(detector, segment, side, quantity))
    return failures
