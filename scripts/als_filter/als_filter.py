# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from typing import Any, Dict, Iterable, List, Sequence, Tuple


import numpy as np
import pandas as pd


_DTD_CACHE: Dict[int, np.ndarray] = {}
_PENALTY_CACHE: Dict[Tuple[int, float, float, float, float], np.ndarray] = {}


# Duplicated verbatim in als_filter, band_pass_filter, spike_analysis,
# pearson_matrix, mutual_information, connectivity_graph and src/viewers.py
# (select_active copies the metadata part); scripts run in isolated namespaces,
# so keep the copies in sync.
#
# A signal column names a feature (metric) and a neuron number. The order is
# detected automatically, and these forms are accepted:
#   mean_7, 7_mean, Mean 7, cell-7, dF_F0_7  separator "_", " " or "-"
#   Mean(7), Mean[7]                         ImageJ measurements by ROI number
#   Mean7, IntDen12                          ImageJ/Fiji Multi Measure
#   7                                        bare neuron number (metric "signal")
# The feature must hold a non-digit character. When a name reads both ways
# (e.g. "7_ch_2"), the order used by the rest of the file wins. "." is not a
# separator, because pandas renames duplicate headers to "Mean.1", "Mean.2".
# Metric names are matched case-insensitively and reported with their first
# spelling. Metadata columns (frame, time_s, Slice, "Unnamed: 0", ...) are
# ignored.

_METADATA_COLUMNS = {"", "slice", "frame", "time", "time_s", "time (s)", "t", "timestamp", "index"}
_UNNAMED_COLUMN = re.compile(r"unnamed: [0-9]+")
_FEATURE = r"(.*[^0-9_\s-].*?)"
_FEATURE_NEURON = re.compile(_FEATURE + r"[_\s-]+([0-9]+)")
_NEURON_FEATURE = re.compile(r"([0-9]+)[_\s-]+" + _FEATURE)
_BRACKETED = re.compile(_FEATURE + r"\s*[\(\[]([0-9]+)[\)\]]")
_NO_SEPARATOR = re.compile(r"([A-Za-z%]+)([0-9]+)")


def _column_name(column) -> str:
    return str(column).replace(chr(0xFEFF), "").strip()


def _is_metadata_column(column) -> bool:
    name = _column_name(column).lower()
    return name in _METADATA_COLUMNS or _UNNAMED_COLUMN.fullmatch(name) is not None


def _column_readings(column) -> List[Tuple[str, int, str]]:
    """Every (metric, neuron, order) reading of a column name; [] if none."""
    name = _column_name(column)
    if _is_metadata_column(name):
        return []
    if name.isascii() and name.isdigit():
        return [("signal", int(name), "")]
    readings = []
    m = _FEATURE_NEURON.fullmatch(name)
    if m:
        readings.append((m.group(1), int(m.group(2)), "feature_neuron"))
    m = _NEURON_FEATURE.fullmatch(name)
    if m:
        readings.append((m.group(2), int(m.group(1)), "neuron_feature"))
    if not readings:
        m = _BRACKETED.fullmatch(name) or _NO_SEPARATOR.fullmatch(name)
        if m:
            readings.append((m.group(1), int(m.group(2)), "feature_neuron"))
    return readings


def detect_signal_columns(columns) -> Tuple[Dict[str, Tuple[str, int]], List[str]]:
    """Split *columns* into signal columns and unrecognised ones.

    Returns ``(signals, skipped)``: ``signals`` maps each signal column to
    ``(metric, neuron)`` in column order; ``skipped`` lists the columns that are
    neither signals nor metadata.
    """
    readings = {col: _column_readings(col) for col in columns}
    votes = Counter(r[0][2] for r in readings.values() if len(r) == 1)
    order = "neuron_feature" if votes["neuron_feature"] > votes["feature_neuron"] else "feature_neuron"

    signals: Dict[str, Tuple[str, int]] = {}
    skipped: List[str] = []
    spelling: Dict[str, str] = {}
    for col, options in readings.items():
        if not options:
            if not _is_metadata_column(col):
                skipped.append(str(col))
            continue
        metric, neuron, _ = next((o for o in options if o[2] == order), options[0])
        signals[col] = (spelling.setdefault(metric.lower(), metric), neuron)
    return signals, skipped


def get_metrics_and_indices(df: pd.DataFrame) -> Tuple[List[str], List[int]]:
    signals, _ = detect_signal_columns(df.columns)
    metrics = {metric for metric, _ in signals.values()}
    indices = {idx for _, idx in signals.values()}
    return sorted(metrics), sorted(indices)


def parse_metrics_param(metrics_param: str | None, available_metrics: Sequence[str]) -> List[str]:
    if not metrics_param:
        return list(available_metrics)

    requested = [m.strip() for m in metrics_param.split(",") if m.strip()]
    if not requested:
        return list(available_metrics)

    available_by_lower = {m.lower(): m for m in available_metrics}
    invalid = [m for m in requested if m.lower() not in available_by_lower]
    if invalid:
        raise ValueError(
            "Metric(s) not found in the CSV: "
            + ", ".join(invalid)
            + ". Available metrics: "
            + ", ".join(available_metrics)
        )

    # Preserve user order while resolving to the canonical metric spelling in the CSV.
    return [available_by_lower[m.lower()] for m in requested]


def build_target_columns(df: pd.DataFrame, selected_metrics: Iterable[str]) -> List[str]:
    metric_set = set(selected_metrics)
    signals, _ = detect_signal_columns(df.columns)
    target_cols = [col for col, (metric, _) in signals.items() if metric in metric_set]
    if not target_cols:
        raise ValueError("No columns found for the selected metrics.")
    return target_cols


def _build_dtd(length: int) -> np.ndarray:
    # Same dense formulation used in the notebook.
    d = np.diff(np.eye(length), 2, axis=0)
    return d.T @ d


def _build_lam_array(
    length: int,
    lam: float,
    lam_factor: float,
    rampup_fraction: float,
    rampdown_fraction: float,
) -> np.ndarray:
    rampup_len = max(1, int(rampup_fraction * length))
    rampdown_len = max(1, int(rampdown_fraction * length))
    middle_len = max(0, length - rampup_len - rampdown_len)

    lam_rampup = np.linspace(lam * lam_factor, lam, rampup_len)
    lam_middle = np.full(middle_len, lam)
    lam_rampdown = np.linspace(lam, lam * lam_factor, rampdown_len)
    lam_array = np.concatenate([lam_rampup, lam_middle, lam_rampdown])

    if lam_array.shape[0] != length:
        lam_array = lam_array[:length]
        if lam_array.shape[0] < length:
            lam_array = np.pad(lam_array, (0, length - lam_array.shape[0]), mode="edge")

    return lam_array


def _get_penalty_matrix(
    length: int,
    lam: float,
    lam_factor: float,
    rampup_fraction: float,
    rampdown_fraction: float,
) -> np.ndarray:
    key = (
        length,
        round(lam, 12),
        round(lam_factor, 12),
        round(rampup_fraction, 12),
        round(rampdown_fraction, 12),
    )
    if key in _PENALTY_CACHE:
        return _PENALTY_CACHE[key]

    if length in _DTD_CACHE:
        dtd = _DTD_CACHE[length]
    else:
        dtd = _build_dtd(length)
        _DTD_CACHE[length] = dtd

    lam_array = _build_lam_array(length, lam, lam_factor, rampup_fraction, rampdown_fraction)
    penalty = lam_array[:, None] * dtd
    _PENALTY_CACHE[key] = penalty
    return penalty


def als_baseline_adaptive(
    y: np.ndarray,
    *,
    lam: float,
    p: float,
    niter: int,
    lam_factor: float,
    rampup_fraction: float,
    rampdown_fraction: float,
    penalty_matrix: np.ndarray | None = None,
) -> np.ndarray:
    length = y.shape[0]
    if length < 3:
        return y.copy()

    w = np.ones(length, dtype=float)
    if penalty_matrix is None:
        penalty_matrix = _get_penalty_matrix(
            length,
            lam,
            lam_factor,
            rampup_fraction,
            rampdown_fraction,
        )

    for _ in range(niter):
        z_matrix = penalty_matrix.copy()
        z_matrix.flat[:: length + 1] += w
        z = np.linalg.solve(z_matrix, w * y)
        w = p * (y > z) + (1 - p) * (y < z)

    return z


def bleach_correct_and_smooth(
    y: np.ndarray,
    *,
    baseline_offset: float,
    baseline_lam: float,
    baseline_p: float,
    baseline_niter: int,
    baseline_lam_factor: float,
    baseline_rampup: float,
    baseline_rampdown: float,
    smooth_lam: float,
    smooth_p: float,
    smooth_niter: int,
    baseline_penalty: np.ndarray | None = None,
    smooth_penalty: np.ndarray | None = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    # Lift the raw signal before estimating the baseline. Because the ALS
    # baseline is shift-invariant, the offset cancels in (y - baseline) and
    # survives only in the denominator, keeping it away from zero without
    # altering the corrected trace elsewhere.
    if baseline_offset:
        y = y + baseline_offset

    baseline = als_baseline_adaptive(
        y,
        lam=baseline_lam,
        p=baseline_p,
        niter=baseline_niter,
        lam_factor=baseline_lam_factor,
        rampup_fraction=baseline_rampup,
        rampdown_fraction=baseline_rampdown,
        penalty_matrix=baseline_penalty,
    )

    eps = np.finfo(float).eps
    corrected = (y - baseline) / np.maximum(np.abs(baseline), eps)

    # Follow notebook logic: second ALS pass over corrected trace,
    # taking its baseline as the final smoothed signal.
    smoothed = als_baseline_adaptive(
        corrected,
        lam=smooth_lam,
        p=smooth_p,
        niter=smooth_niter,
        lam_factor=1.0,
        rampup_fraction=0.0,
        rampdown_fraction=0.0,
        penalty_matrix=smooth_penalty,
    )

    # The offset is an internal trick to stabilize the division; undo it on the
    # reported baseline so it represents the original signal and overlays on the
    # raw trace (in the preview and the saved baseline CSV). The corrected and
    # smoothed traces are offset-invariant and need no adjustment.
    if baseline_offset:
        baseline = baseline - baseline_offset

    return baseline, corrected, smoothed


def main(params: Dict[str, Any]) -> Dict[str, Any]:
    input_csv = os.path.abspath(os.path.normpath(params["input_csv"]))
    output_dir = os.path.abspath(os.path.normpath(params["output_dir"]))
    progress_every = max(1, int(params.get("progress_every", 25)))

    baseline_offset = float(params.get("baseline_offset", 0.0))
    baseline_lam = float(params.get("baseline_lam", 1e5))
    baseline_p = float(params.get("baseline_p", 0.01))
    baseline_niter = int(params.get("baseline_niter", 10))
    baseline_lam_factor = float(params.get("baseline_lam_factor", 1e-3))
    baseline_rampup = float(params.get("baseline_rampup_fraction", 0.2))
    baseline_rampdown = float(params.get("baseline_rampdown_fraction", 0.2))

    smooth_lam = float(params.get("smooth_lam", 1e1))
    smooth_p = float(params.get("smooth_p", 0.5))
    smooth_niter = int(params.get("smooth_niter", 10))

    if not os.path.isfile(input_csv):
        raise FileNotFoundError(f"input_csv not found: {input_csv}")
    os.makedirs(output_dir, exist_ok=True)

    print(f"Loading CSV: {input_csv}")
    df = pd.read_csv(input_csv)
    print(f"CSV loaded: {df.shape[0]} rows x {df.shape[1]} columns")
    signal_columns, skipped_columns = detect_signal_columns(df.columns)
    if skipped_columns:
        print(
            "Skipping unsupported columns (no signal pattern): "
            + ", ".join(skipped_columns)
        )
    if not signal_columns:
        raise ValueError("No signal columns found in the input CSV.")

    available_metrics, _ = get_metrics_and_indices(df)
    selected_metrics = parse_metrics_param(params.get("metrics"), available_metrics)
    target_columns = build_target_columns(df, selected_metrics)

    print(f"Available metrics: {', '.join(available_metrics)}")
    print(f"Selected metrics: {', '.join(selected_metrics)}")
    print(f"Columns to process: {len(target_columns)}")
    print("Starting bleaching correction...")

    process_start = time.time()
    series_len = len(df.index)
    target_count = len(target_columns)

    # Only the final smoothed trace is saved; the baseline and corrected stages
    # are computed internally but not written out.
    smoothed_matrix = np.empty((series_len, target_count), dtype=float)
    smoothed_matrix.fill(np.nan)

    baseline_penalty = _get_penalty_matrix(
        series_len,
        baseline_lam,
        baseline_lam_factor,
        baseline_rampup,
        baseline_rampdown,
    )
    smooth_penalty = _get_penalty_matrix(
        series_len,
        smooth_lam,
        1.0,
        0.0,
        0.0,
    )
    nan_all_count = 0
    nan_partial_count = 0

    for idx, (col_idx, column) in enumerate(enumerate(target_columns), start=1):
        if idx == 1 or idx % progress_every == 0 or idx == len(target_columns):
            elapsed = time.time() - process_start
            avg_per_col = elapsed / idx
            remaining = max(0, len(target_columns) - idx)
            remaining_minutes = (avg_per_col * remaining) / 60.0
            elapsed_minutes = elapsed / 60.0
            percent = 100.0 * idx / len(target_columns)
            print(
                f"\rProgress: {percent:.2f}% | "
                f"Elapsed: {elapsed_minutes:.1f} min | "
                f"Remaining: {remaining_minutes:.1f} min",
                end="",
                flush=True,
            )

        y = pd.to_numeric(df[column], errors="coerce").to_numpy(dtype=float)
        nan_mask = np.isnan(y)
        if nan_mask.all():
            nan_all_count += 1
            smoothed_matrix[:, col_idx] = np.nan
            continue

        if nan_mask.any():
            nan_partial_count += 1
            valid_idx = np.flatnonzero(~nan_mask)
            y[nan_mask] = np.interp(np.flatnonzero(nan_mask), valid_idx, y[valid_idx])

        _baseline, _corrected, smoothed = bleach_correct_and_smooth(
            y,
            baseline_offset=baseline_offset,
            baseline_lam=baseline_lam,
            baseline_p=baseline_p,
            baseline_niter=baseline_niter,
            baseline_lam_factor=baseline_lam_factor,
            baseline_rampup=baseline_rampup,
            baseline_rampdown=baseline_rampdown,
            smooth_lam=smooth_lam,
            smooth_p=smooth_p,
            smooth_niter=smooth_niter,
            baseline_penalty=baseline_penalty,
            smooth_penalty=smooth_penalty,
        )

        smoothed_matrix[:, col_idx] = smoothed

    # Close the in-place progress line.
    print()

    smoothed_df = df.copy()
    smoothed_df.loc[:, target_columns] = smoothed_matrix

    stem = os.path.splitext(os.path.basename(input_csv))[0]
    smoothed_csv = os.path.join(output_dir, f"{stem}_als.csv")
    print("Saving results to CSV...")

    smoothed_df.to_csv(smoothed_csv, index=False)
    total_elapsed = time.time() - process_start

    print(f"Smoothed CSV saved to: {smoothed_csv}")
    if nan_all_count or nan_partial_count:
        print(
            f"NaN summary: {nan_all_count} columns with only NaN, "
            f"{nan_partial_count} columns with interpolated NaN."
        )
    print(f"Total processing time: {total_elapsed:.1f}s")

    print(f"OUTPUT:smoothed_csv={smoothed_csv}")

    return {
        "smoothed_csv": smoothed_csv,
    }


def preview(sample: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """Run the ALS correction on a single trace for interactive calibration.

    Pure and headless — no file I/O, no plotting. The app's Filter-preview tab
    feeds one (already-decimated) trace and the current parameter values, then
    overlays the returned series so the user can tune the knobs against real
    data. It reuses the same core as ``main()`` so the preview matches the batch
    result.

    Parameters
    ----------
    sample : dict
        ``{"y": <1-D array-like>}`` — a single fluorescence trace.
    params : dict
        Same parameter keys read by ``main()``.

    Returns
    -------
    dict
        ``{"baseline", "corrected", "smoothed"}`` — each a list the length of
        the input trace. Returns ``{}`` when the trace is too short to process.
    """
    y = np.asarray(sample.get("y"), dtype=float).ravel()
    nan_mask = np.isnan(y)
    if nan_mask.all() or y.shape[0] < 3:
        return {}
    if nan_mask.any():
        valid_idx = np.flatnonzero(~nan_mask)
        y[nan_mask] = np.interp(np.flatnonzero(nan_mask), valid_idx, y[valid_idx])

    baseline, corrected, smoothed = bleach_correct_and_smooth(
        y,
        baseline_offset=float(params.get("baseline_offset", 0.0)),
        baseline_lam=float(params.get("baseline_lam", 1e5)),
        baseline_p=float(params.get("baseline_p", 0.01)),
        baseline_niter=int(params.get("baseline_niter", 10)),
        baseline_lam_factor=float(params.get("baseline_lam_factor", 1e-3)),
        baseline_rampup=float(params.get("baseline_rampup_fraction", 0.2)),
        baseline_rampdown=float(params.get("baseline_rampdown_fraction", 0.2)),
        smooth_lam=float(params.get("smooth_lam", 1e1)),
        smooth_p=float(params.get("smooth_p", 0.5)),
        smooth_niter=int(params.get("smooth_niter", 10)),
    )

    return {
        "baseline": baseline.tolist(),
        "corrected": corrected.tolist(),
        "smoothed": smoothed.tolist(),
    }


# run() is the canonical entry point called by the app's script runner.
# main() is kept as an alias for backward compatibility and CLI use.
run = main


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Removes bleaching with ALS and applies a final ALS smoothing."
    )
    parser.add_argument("--nc_params", type=str)
    parser.add_argument("--nc_output", type=str)
    parser.add_argument("--params_json", type=str)

    parser.add_argument("--input_csv", type=str)
    parser.add_argument("--output_dir", type=str)
    parser.add_argument("--metrics", type=str, default="")

    parser.add_argument("--baseline_offset", type=float, default=0.0)
    parser.add_argument("--baseline_lam", type=float, default=1e5)
    parser.add_argument("--baseline_p", type=float, default=0.01)
    parser.add_argument("--baseline_niter", type=int, default=10)
    parser.add_argument("--baseline_lam_factor", type=float, default=1e-3)
    parser.add_argument("--baseline_rampup_fraction", type=float, default=0.2)
    parser.add_argument("--baseline_rampdown_fraction", type=float, default=0.2)

    parser.add_argument("--smooth_lam", type=float, default=1e1)
    parser.add_argument("--smooth_p", type=float, default=0.5)
    parser.add_argument("--smooth_niter", type=int, default=10)
    parser.add_argument("--progress_every", type=int, default=25)

    args = parser.parse_args()

    if args.nc_params:
        try:
            with open(args.nc_params, "r", encoding="utf-8") as f:
                params = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"ERROR: could not read --nc_params: {exc}", file=sys.stderr)
            sys.exit(1)
        params.pop("_context", None)
    elif args.params_json:
        try:
            params = json.loads(args.params_json)
        except json.JSONDecodeError as exc:
            print(f"ERROR: invalid JSON in --params_json: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        if not args.input_csv or not args.output_dir:
            parser.error("--input_csv and --output_dir are required")

        params = {
            "input_csv": args.input_csv,
            "output_dir": args.output_dir,
            "metrics": args.metrics,
            "baseline_offset": args.baseline_offset,
            "baseline_lam": args.baseline_lam,
            "baseline_p": args.baseline_p,
            "baseline_niter": args.baseline_niter,
            "baseline_lam_factor": args.baseline_lam_factor,
            "baseline_rampup_fraction": args.baseline_rampup_fraction,
            "baseline_rampdown_fraction": args.baseline_rampdown_fraction,
            "smooth_lam": args.smooth_lam,
            "smooth_p": args.smooth_p,
            "smooth_niter": args.smooth_niter,
            "progress_every": args.progress_every,
        }

    try:
        outputs = main(params)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.nc_output:
        try:
            with open(args.nc_output, "w", encoding="utf-8") as f:
                json.dump(outputs or {}, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            print(f"ERROR: could not write --nc_output: {exc}", file=sys.stderr)
            sys.exit(1)
