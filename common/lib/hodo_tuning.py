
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
    locks = fit_overrides.calib_lock_keys(run, detector)
    failures = []
    row_by_segment = {int(value): index for index, value in enumerate(tree["ch"])}
    for channel, entry in settings.items():
        try:
            det, segment, side, quantity = parse_key(channel)
        except ValueError:
            continue
        if det != detector or particle not in entry.get(quantity+"_fit", {}):
            continue
        if parameter_key(channel) in locks:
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


def t0_fit_failures(run, particle, tree):
    """Required T0 fits must succeed before any T0 constants can be adopted."""
    from . import fit_overrides
    settings = fit_overrides.load(run).get("fit", {}).get("BH2", {}).get("t0", {})
    required = set()
    for channel, entry in settings.items():
        match = re.fullmatch(r"bh2-(\d+)-t0", channel)
        if match and particle in entry.get("gaussian_fit", {}):
            required.add(int(match[1]))
    channels = list(tree.get("ch", []))
    for index, segment in enumerate(channels):
        if "fit_required" in tree and bool(tree["fit_required"][index]):
            required.add(int(segment))
    by_segment = {int(segment): index for index, segment in enumerate(channels)}
    locks = fit_overrides.calib_lock_keys(run, "BH2", "t0")
    failures = []
    for segment in sorted(required):
        if parameter_key(f"bh2-{segment}-t0", "t0") in locks:
            continue
        index = by_segment.get(segment)
        valid = False
        if index is not None:
            try:
                method = tree["method"][index]
                method = method.decode() if isinstance(method, bytes) else str(method)
                valid = (bool(tree["valid"][index]) and bool(tree["success"][index])
                         and method == "gaussian")
            except (KeyError, IndexError, TypeError, ValueError):
                pass
        if not valid:
            failures.append(f"BH2:seg{segment}:T0")
    return failures


def parameter_key(channel, mode="hdprm"):
    """Exact HodoParam row affected by one supported manual channel."""
    if mode == "t0":
        match = re.fullmatch(r"bh2-(\d+)-t0", str(channel))
        if not match or not 0 <= int(match[1]) < config.NUM_OF_CH["BH2"]:
            raise ValueError("BH2 T0 channel is invalid")
        return f"{config.DETECTOR_I_LIST['BH2']}-0-{int(match[1])}-1-2"
    detector, segment, side, quantity = parse_key(channel)
    position = "ABCDS".index(side) if detector == "KVC" else ("U", "D").index(side)
    if detector == "KVC" and quantity == "tdc":
        position = 4
    kind = 1 if quantity == "tdc" else 0
    return f"{config.DETECTOR_I_LIST[detector]}-0-{segment}-{kind}-{position}"


def manual_targets(run, detector, particle, mode="hdprm"):
    from . import fit_overrides
    entries = fit_overrides.load(run).get("fit", {}).get(detector, {}).get(mode, {})
    targets = {}
    for channel, entry in entries.items():
        if mode == "t0":
            field = "gaussian_fit"
        else:
            # The older left-edge tuner stores entries without model parameters.
            if not any(kind in entry for kind in ("mip_fit", "tdc_fit", "pedestal_fit", "tot_fit")):
                continue
            det, _segment, _side, quantity = parse_key(channel)
            if det != detector:
                continue
            field = quantity+"_fit"
        if particle in entry.get(field, {}):
            targets[channel] = parameter_key(channel, mode)
    return targets


def missing_manual_updates(run, detector, particle, data, mode="hdprm"):
    """Requested unlocked refits must produce writable rows; explicit locks win."""
    from . import fit_overrides
    locks = fit_overrides.calib_lock_keys(run, detector, mode)
    failures = []
    for channel, row_key in manual_targets(run, detector, particle, mode).items():
        if row_key in data or row_key in locks:
            continue
        if mode == "t0":
            segment = int(channel.split("-")[1])
            failures.append(f"BH2:seg{segment}:T0")
        else:
            failures.append(flag_label(*parse_key(channel)))
    return failures
