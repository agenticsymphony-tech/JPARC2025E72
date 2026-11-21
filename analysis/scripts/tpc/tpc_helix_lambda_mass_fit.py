#!/usr/bin/env python3
"""``lambda_mass`` ヒストグラムに Gauss + 線形背景をフィットし、シグナル yield を出す。

縦軸は **counts / bin**。連続モデルは **counts / (GeV/c^2)**（密度）とし、
フィット・描画では ``density * bin_width`` をビン内容と比較する。

  N_signal = area = ∫ (Gauss の密度) dx   [events]

``area`` をビン内容と素直に比べると、ピーク高さ ~800 に対して area ~10 のように
**counts×GeV/c^2** になってしまう（次元の取り違え）。

依存: pip install uproot awkward matplotlib lmfit
使い方: python3 tpc_helix_lambda_mass_fit.py path/to/file.root
"""

from __future__ import annotations

import math
import os
import sys

import awkward as ak
import matplotlib.pyplot as plt
import numpy as np
import uproot
from lmfit import Model

# --- 必要なら編集（tpc_helix_lambda_mass.py と揃える） ---
TREE = "tpc"
BINS = 400
XMIN, XMAX = 1.05, 1.25  # GeV/c^2
FIT_XMIN, FIT_XMAX = 1.09, 1.12  # フィット範囲 [GeV/c^2]
# ---------------------------------------------------------


def gauss_density(x, area, center, sigma):
    """Gauss 密度 [counts / (GeV/c^2)]。area = ∫密度 dx [events]。"""
    amp = area / (sigma * np.sqrt(2.0 * np.pi))
    return amp * np.exp(-0.5 * ((x - center) / sigma) ** 2)


def linear_density(x, center, slope, intercept):
    """線形背景密度 [counts / (GeV/c^2)]。intercept は x=center での密度。"""
    return intercept + slope * (x - center)


def gauss_plus_linear_density(x, area, center, sigma, slope, intercept):
    return gauss_density(x, area, center, sigma) + linear_density(
        x, center, slope, intercept
    )


def gauss_plus_linear_bin(x, bin_width, area, center, sigma, slope, intercept):
    """ビンあたりの期待値 [counts / bin]。"""
    return gauss_plus_linear_density(x, area, center, sigma, slope, intercept) * bin_width


def gaussian_window_fraction(
    center: float, sigma: float, xmin: float, xmax: float
) -> float:
    """Gaussian area fraction inside [xmin, xmax]."""
    if not np.isfinite([center, sigma, xmin, xmax]).all() or sigma <= 0 or xmax <= xmin:
        return float("nan")
    scale = np.sqrt(2.0) * sigma
    return 0.5 * (
        math.erf((xmax - center) / scale)
        - math.erf((xmin - center) / scale)
    )


def gaussian_yield_in_window(
    area: float, center: float, sigma: float, xmin: float, xmax: float
) -> float:
    """Gaussian yield inside [xmin, xmax], in events."""
    fraction = gaussian_window_fraction(center, sigma, xmin, xmax)
    if not np.isfinite(area) or not np.isfinite(fraction):
        return float("nan")
    return float(area * fraction)


def reliable_covariance(fit_result):
    """Return lmfit's named covariance only when the fit and errors are valid."""
    if not getattr(fit_result, "success", False):
        return None
    if not getattr(fit_result, "errorbars", False):
        return None
    covariance = getattr(fit_result, "covar", None)
    var_names = getattr(fit_result, "var_names", None)
    if covariance is None or not var_names or len(set(var_names)) != len(var_names):
        return None
    covariance = np.asarray(covariance, dtype=np.float64)
    if covariance.shape != (len(var_names), len(var_names)):
        return None
    if not np.isfinite(covariance).all():
        return None
    if not np.allclose(covariance, covariance.T, rtol=1e-8, atol=0.0):
        return None
    return 0.5 * (covariance + covariance.T), tuple(var_names)


def parameter_stderr_from_cov(fit_result, param_name: str) -> float | None:
    covariance_info = reliable_covariance(fit_result)
    if covariance_info is None:
        return None
    covariance, var_names = covariance_info
    if param_name not in var_names:
        return None
    variance = float(covariance[var_names.index(param_name), var_names.index(param_name)])
    if not np.isfinite(variance) or variance < 0:
        return None
    return float(np.sqrt(variance))


def gaussian_yield_stderr_from_cov(
    fit_result, xmin: float, xmax: float
) -> float | None:
    """Propagate the full fit covariance to area * window fraction."""
    covariance_info = reliable_covariance(fit_result)
    if covariance_info is None:
        return None
    covariance, var_names = covariance_info
    required = ("area", "center", "sigma")
    if any(name not in var_names for name in required):
        return None

    values = fit_result.best_values
    area = float(values["area"])
    center = float(values["center"])
    sigma = float(values["sigma"])
    fraction = gaussian_window_fraction(center, sigma, xmin, xmax)
    if not np.isfinite([area, center, sigma, fraction]).all() or sigma <= 0:
        return None

    z_low = (xmin - center) / (np.sqrt(2.0) * sigma)
    z_high = (xmax - center) / (np.sqrt(2.0) * sigma)
    exp_low = np.exp(-(z_low**2))
    exp_high = np.exp(-(z_high**2))
    fraction_dcenter = (exp_low - exp_high) / (np.sqrt(2.0 * np.pi) * sigma)
    fraction_dsigma = (
        (xmin - center) * exp_low - (xmax - center) * exp_high
    ) / (np.sqrt(2.0 * np.pi) * sigma**2)
    gradient = np.zeros(len(var_names), dtype=np.float64)
    gradient[var_names.index("area")] = fraction
    gradient[var_names.index("center")] = area * fraction_dcenter
    gradient[var_names.index("sigma")] = area * fraction_dsigma

    variance = float(gradient @ covariance @ gradient)
    if not np.isfinite(variance) or variance < 0:
        return None
    return float(np.sqrt(variance))


def format_stderr(stderr: float | None) -> str:
    if stderr is None or not np.isfinite(stderr):
        return "unavailable"
    return f"{stderr:.1f}"


def integrate_linear_in_window(
    center: float, slope: float, intercept: float, xmin: float, xmax: float
) -> float:
    """線形背景密度を [xmin, xmax] で積分 → events。"""
    width = xmax - xmin
    moment = 0.5 * ((xmax - center) ** 2 - (xmin - center) ** 2)
    return intercept * width + slope * moment


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} path/to/file.root")

    rootfile = sys.argv[1]

    with uproot.open(rootfile) as src:
        if TREE not in src:
            sys.exit(f"error: tree {TREE!r} not in {rootfile!r}")
        tree = src[TREE]
        if "lambda_mass" not in tree:
            sys.exit(
                "error: branch 'lambda_mass' missing "
                "(EnableReconstructLambda ビルドの ROOT を使う)"
            )
        jagged = tree["lambda_mass"].array(library="ak")

    flat = ak.flatten(jagged, axis=None)
    if len(flat) == 0:
        sys.exit("error: no lambda_mass entries")

    masses = np.asarray(ak.to_numpy(flat), dtype=np.float64)

    counts, edges = np.histogram(masses, bins=BINS, range=(XMIN, XMAX))
    centers = 0.5 * (edges[:-1] + edges[1:])
    bin_width = float(edges[1] - edges[0])

    fit_mask = (centers >= FIT_XMIN) & (centers <= FIT_XMAX)
    x_fit = centers[fit_mask]
    y_fit = counts[fit_mask].astype(np.float64)
    yerr = np.sqrt(np.maximum(y_fit, 1.0))

    # フィット窓内のデータ（S+B）生カウント
    n_data_bins = float(np.sum(y_fit))
    n_data_entries = int(np.count_nonzero((masses >= FIT_XMIN) & (masses <= FIT_XMAX)))

    model = Model(gauss_plus_linear_bin)
    peak_i = int(np.argmax(y_fit))
    params = model.make_params(
        area=float(np.sum(y_fit) * 0.3),
        center=float(x_fit[peak_i]),
        sigma=0.002,
        slope=0.0,
        intercept=float(np.median(y_fit) / bin_width),
        bin_width=bin_width,
    )
    params["bin_width"].set(vary=False)
    params["center"].set(value=1.115, min=FIT_XMIN, max=FIT_XMAX)
    params["sigma"].set(min=bin_width, max=0.02)
    params["area"].set(min=0)

    result = model.fit(y_fit, params, x=x_fit, weights=1.0 / yerr)

    p = result.best_values
    yield_full = p["area"]
    yield_full_err = parameter_stderr_from_cov(result, "area")
    s_fit = gaussian_yield_in_window(
        p["area"], p["center"], p["sigma"], FIT_XMIN, FIT_XMAX
    )
    s_fit_err = gaussian_yield_stderr_from_cov(result, FIT_XMIN, FIT_XMAX)
    b_fit = integrate_linear_in_window(
        p["center"], p["slope"], p["intercept"], FIT_XMIN, FIT_XMAX
    )

    peak_density = yield_full / (p["sigma"] * np.sqrt(2.0 * np.pi))
    peak_counts_pred = peak_density * bin_width

    sn_ratio = s_fit / b_fit if b_fit > 0 else float("nan")
    significance_b = s_fit / np.sqrt(b_fit) if b_fit > 0 else float("nan")
    significance_tot = (
        s_fit / np.sqrt(n_data_bins) if n_data_bins > 0 else float("nan")
    )

    print(f"bin width: {bin_width:.6f} GeV/c^2")
    print(f"fit range: [{FIT_XMIN}, {FIT_XMAX}] GeV/c^2")
    if reliable_covariance(result) is not None:
        print(result.fit_report())
    else:
        print("fit uncertainties: unavailable (fit failed or covariance unavailable)")
        print(f"fit success: {result.success}; message: {result.message}")
        print("best-fit parameter values:")
        for name, value in p.items():
            print(f"  {name}: {value}")
    print()
    print("--- counts in fit window (data) ---")
    print(f"  N_data (sum of histogram bins):  {n_data_bins:.0f} +/- {np.sqrt(n_data_bins):.1f}")
    print(f"  N_data (entries in mass range):  {n_data_entries}")
    print()
    print("--- signal / background (from fit, in window) ---")
    print(f"  S (Gaussian integral):           {s_fit:.1f} +/- {format_stderr(s_fit_err)}")
    print(f"  B (linear background integral):  {b_fit:.1f}")
    print(f"  S + B (fit):                     {s_fit + b_fit:.1f}  (cf. N_data {n_data_bins:.0f})")
    print(
        f"  yield (full Gaussian, area par): {yield_full:.1f} +/- {format_stderr(yield_full_err)}"
    )
    print(
        f"  peak (predicted): {peak_counts_pred:.1f} counts/bin "
        f"  [density {peak_density:.0f} counts/(GeV/c^2)]"
    )
    print()
    print("--- S/N ---")
    print(f"  S/B:              {sn_ratio:.3f}")
    print(f"  S/sqrt(B):        {significance_b:.2f}")
    print(f"  S/sqrt(S+B):      {significance_tot:.2f}  (S+B = N_data)")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    img_path = os.path.join(script_dir, "../../results/img/lambda_mass_fit.png")
    os.makedirs(os.path.dirname(img_path), exist_ok=True)

    fig, ax = plt.subplots(figsize=(8, 6))
    ax.stairs(counts, edges, color="k", linewidth=1.0, label="data")
    x_draw = np.linspace(FIT_XMIN, FIT_XMAX, 400)
    y_total = gauss_plus_linear_bin(
        x_draw, bin_width, p["area"], p["center"], p["sigma"], p["slope"], p["intercept"]
    )
    y_gauss = gauss_density(x_draw, p["area"], p["center"], p["sigma"]) * bin_width
    y_linear = linear_density(x_draw, p["center"], p["slope"], p["intercept"]) * bin_width
    ax.plot(x_draw, y_total, "r-", lw=2, label="gauss + linear")
    ax.plot(x_draw, y_gauss, "b--", lw=1.5, label="Gaussian")
    ax.plot(x_draw, y_linear, "g--", lw=1.5, label="linear")
    ax.axvspan(FIT_XMIN, FIT_XMAX, color="r", alpha=0.08)
    ax.set_xlabel(r"$M(p\pi^-)$ [GeV/$c^2$]")
    ax.set_ylabel("Counts / bin")
    ax.set_xlim(1.07, 1.23)
    ax.legend(fontsize=12)
    fig.tight_layout()
    fig.savefig(img_path, dpi=200, bbox_inches="tight")
    print(f"\nsaved: {img_path}")
    plt.show()


if __name__ == "__main__":
    main()
