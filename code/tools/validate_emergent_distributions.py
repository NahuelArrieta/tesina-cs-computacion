"""Standalone CLI tool for validating emergent SUMO trajectory kinematics against pNEUMA."""

from __future__ import annotations

import argparse
from array import array
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
from scipy import stats
from scipy.signal import savgol_filter


REQUIRED_PARQUET_COLUMNS = {"type", "accel_smooth"}
DEFAULT_ACCEL_THRESHOLD = 0.10
DEFAULT_OUTLIER_THRESHOLD = 9.0
DEFAULT_SAVGOL_WINDOW_S = 1.0  # Matches pNEUMA EDA: 25 frames * 0.04 s = 1.0 s
DEFAULT_SAVGOL_POLYORDER = 1
DEFAULT_HARD_BRAKE_THRESHOLD = 4.5
MAX_KDE_SAMPLES = 20_000
MAX_ECDF_PLOT_POINTS = 2_000
KMH_TO_MPS = 1.0 / 3.6
PLAUSIBILITY_NOTE = (
    "Note: Emergent kinematic distributions depend on network topology, traffic signal "
    "control, and demand regime; therefore, KS, CvM, and W1 serve as physical "
    "plausibility diagnostics rather than strict pass/fail gates."
)


@dataclass(frozen=True)
class SummaryStats:
    n: int
    mean: float
    std: float
    median: float
    q25: float
    q75: float
    iqr: float
    min: float
    max: float


@dataclass(frozen=True)
class MetricComparison:
    metric: str
    unit: str
    simulated: SummaryStats
    empirical: SummaryStats
    ks_statistic: float
    ks_pvalue: float
    cvm_statistic: float
    cvm_pvalue: float
    wasserstein_distance: float
    std_ratio: float


@dataclass(frozen=True)
class TrajectoryExtractionResult:
    times_by_vehicle: dict[str, array]
    speeds_by_vehicle: dict[str, array]
    types_by_vehicle: dict[str, str | None]
    has_type_attribute: bool
    observed_sumo_types: dict[str, int]
    total_vehicles_seen: int
    excluded_vehicles: int
    filtered_out_vehicles: int
    type_filter_applied_to_sumo: bool
    warnings: list[str]


@dataclass(frozen=True)
class KinematicsResult:
    accel: np.ndarray
    decel: np.ndarray
    speed: np.ndarray
    nominal_dt: float
    savgol_window_samples: int
    savgol_window_s: float
    vehicles_processed: int
    short_segments_unsmoothed: int
    total_kinematic_frames: int
    outliers_removed: int
    outlier_fraction: float
    sim_hard_brake_count: int
    sim_hard_brake_fraction: float


def normalize_distribution_id(vehicle_type: str) -> str:
    """Return the SUMO vTypeDistribution id produced by generate_vtypes.py."""
    return f"hdv_{vehicle_type.lower().replace(' ', '_')}"


def _matches_empirical_vehicle_type(sumo_type: str, empirical_types: list[str]) -> bool:
    """Check whether a SUMO vType id corresponds to any requested pNEUMA vehicle type."""
    lowered = sumo_type.lower()
    for vehicle_type in empirical_types:
        vt_lower = vehicle_type.lower()
        dist_id = normalize_distribution_id(vehicle_type)
        if (
            lowered == vt_lower
            or lowered == dist_id
            or lowered.startswith(f"{dist_id}_")
        ):
            return True
    return False


def _matches_sumo_type_prefixes(sumo_type: str, prefixes: list[str]) -> bool:
    """Check whether a SUMO vType id matches any explicit prefix filter."""
    for prefix in prefixes:
        if prefix == "*" or sumo_type == prefix or sumo_type.startswith(prefix):
            return True
    return False


def parse_fcd_trajectories(
    fcd_file: Path,
    *,
    vehicle_types: list[str] | None = None,
    sumo_type_prefixes: list[str] | None = None,
    exclude_ids: set[str] | None = None,
) -> TrajectoryExtractionResult:
    """Stream-parse per-vehicle (time, speed, type) trajectories from a SUMO FCD XML."""
    if not fcd_file.is_file():
        raise FileNotFoundError(f"SUMO FCD XML file not found: {fcd_file}")

    excluded = exclude_ids or set()
    requested_types = [vt.strip() for vt in (vehicle_types or []) if vt.strip()]
    requested_prefixes = [p.strip() for p in (sumo_type_prefixes or []) if p.strip()]

    times_by_vehicle: dict[str, array] = {}
    speeds_by_vehicle: dict[str, array] = {}
    types_by_vehicle: dict[str, str | None] = {}
    observed_sumo_types: dict[str, int] = {}
    seen_vehicle_ids: set[str] = set()
    excluded_vehicle_ids: set[str] = set()
    filtered_out_vehicle_ids: set[str] = set()
    has_type_attribute = False
    has_timestep = False

    root: ET.Element | None = None
    try:
        context = ET.iterparse(fcd_file, events=("start", "end"))
        for event, elem in context:
            if event == "start":
                if root is None:
                    root = elem
                continue

            if elem.tag != "timestep":
                continue

            has_timestep = True
            raw_time = elem.get("time")
            if raw_time is None:
                raise ValueError(f"Found <timestep> without 'time' attribute in {fcd_file}")
            try:
                step_time = float(raw_time)
            except ValueError as error:
                raise ValueError(
                    f"Non-numeric timestep time {raw_time!r} in {fcd_file}"
                ) from error

            for child in elem:
                if child.tag != "vehicle":
                    continue

                veh_id = child.get("id")
                raw_speed = child.get("speed")
                if not veh_id or raw_speed is None:
                    raise ValueError(
                        f"Found <vehicle> missing 'id' or 'speed' at time={step_time} in {fcd_file}"
                    )
                try:
                    speed = float(raw_speed)
                except ValueError as error:
                    raise ValueError(
                        f"Non-numeric speed {raw_speed!r} for vehicle '{veh_id}' "
                        f"at time={step_time} in {fcd_file}"
                    ) from error

                veh_type = child.get("type")
                if veh_type is not None:
                    has_type_attribute = True

                is_new_vehicle = veh_id not in seen_vehicle_ids
                if is_new_vehicle:
                    seen_vehicle_ids.add(veh_id)
                    if veh_type is not None:
                        observed_sumo_types[veh_type] = (
                            observed_sumo_types.get(veh_type, 0) + 1
                        )

                if veh_id in excluded:
                    excluded_vehicle_ids.add(veh_id)
                    continue

                # Apply SUMO-side type filter immediately during streaming to save memory.
                if veh_type is not None:
                    if requested_prefixes:
                        if not _matches_sumo_type_prefixes(veh_type, requested_prefixes):
                            filtered_out_vehicle_ids.add(veh_id)
                            continue
                    elif requested_types:
                        if not _matches_empirical_vehicle_type(veh_type, requested_types):
                            filtered_out_vehicle_ids.add(veh_id)
                            continue

                if veh_id not in times_by_vehicle:
                    times_by_vehicle[veh_id] = array("d")
                    speeds_by_vehicle[veh_id] = array("d")
                    types_by_vehicle[veh_id] = veh_type

                times_by_vehicle[veh_id].append(step_time)
                speeds_by_vehicle[veh_id].append(speed)

            elem.clear()
            if root is not None:
                root.clear()
    except ET.ParseError as error:
        raise ValueError(f"Failed to parse SUMO FCD XML {fcd_file}: {error}") from error

    if not has_timestep:
        raise ValueError(f"No <timestep> elements found in FCD XML: {fcd_file}")
    if not seen_vehicle_ids:
        raise ValueError(f"No <vehicle> elements found in FCD XML: {fcd_file}")

    warnings: list[str] = []
    type_filter_applied_to_sumo = False

    if requested_prefixes and not has_type_attribute:
        raise ValueError(
            "FCD XML does not contain 'type' attributes on <vehicle> elements; "
            "cannot apply --sumo-type-prefix filter"
        )

    if has_type_attribute and (requested_prefixes or requested_types):
        type_filter_applied_to_sumo = True
        if not times_by_vehicle:
            observed_list = ", ".join(sorted(observed_sumo_types))
            raise ValueError(
                "No simulated vehicles matched the requested type filter. "
                f"Observed SUMO types in FCD: {observed_list}. "
                "Use --sumo-type-prefix to match custom SUMO vType ids "
                "(or --sumo-type-prefix '*' to include all simulated vehicles)."
            )
    elif requested_types and not has_type_attribute:
        warnings.append(
            "FCD XML contains no 'type' attribute on <vehicle> elements; "
            "all simulated vehicles were included while the empirical dataset was "
            f"filtered to: {', '.join(requested_types)}."
        )

    if not times_by_vehicle:
        raise ValueError(
            f"No simulated trajectories remain after filtering in {fcd_file}"
        )

    return TrajectoryExtractionResult(
        times_by_vehicle=times_by_vehicle,
        speeds_by_vehicle=speeds_by_vehicle,
        types_by_vehicle=types_by_vehicle,
        has_type_attribute=has_type_attribute,
        observed_sumo_types=observed_sumo_types,
        total_vehicles_seen=len(seen_vehicle_ids),
        excluded_vehicles=len(excluded_vehicle_ids),
        filtered_out_vehicles=len(filtered_out_vehicle_ids),
        type_filter_applied_to_sumo=type_filter_applied_to_sumo,
        warnings=warnings,
    )


def _estimate_nominal_dt(times_by_vehicle: dict[str, array]) -> float:
    """Estimate nominal simulation timestep dt (seconds) as median positive delta-t."""
    dt_chunks: list[np.ndarray] = []
    for raw_times in times_by_vehicle.values():
        if len(raw_times) < 2:
            continue
        t = np.frombuffer(raw_times, dtype=np.float64)
        if not np.all(t[1:] >= t[:-1]):
            t = np.sort(t)
        diffs = np.diff(t)
        positive = diffs[diffs > 0.0]
        if positive.size > 0:
            dt_chunks.append(positive)

    if not dt_chunks:
        raise ValueError(
            "Cannot compute accelerations: no vehicle trajectory has at least two "
            "distinct timestamps."
        )

    all_dts = np.concatenate(dt_chunks)
    nominal_dt = round(float(np.median(all_dts)), 9)
    if not math.isfinite(nominal_dt) or nominal_dt <= 0.0:
        raise ValueError(f"Invalid nominal timestep inferred from FCD: {nominal_dt}")
    return nominal_dt


def _resolve_savgol_window(
    nominal_dt: float,
    *,
    savgol_window_samples: int | None,
    savgol_window_s: float,
    polyorder: int,
) -> int:
    """Determine odd Savitzky-Golay window length in samples (1 means no smoothing)."""
    if polyorder < 0:
        raise ValueError(f"savgol_polyorder must be non-negative, got {polyorder}")

    if savgol_window_samples is not None:
        if savgol_window_samples in (0, 1):
            return 1
        if savgol_window_samples < 3 or savgol_window_samples % 2 == 0:
            raise ValueError(
                "savgol_window must be 0, 1 (disable smoothing), or an odd integer >= 3; "
                f"got {savgol_window_samples}"
            )
        if savgol_window_samples <= polyorder:
            raise ValueError(
                f"savgol_window ({savgol_window_samples}) must exceed "
                f"savgol_polyorder ({polyorder})"
            )
        return savgol_window_samples

    if savgol_window_s <= 0.0:
        return 1

    raw_samples = int(round(savgol_window_s / nominal_dt))
    if raw_samples < 3:
        return 1
    window = raw_samples if raw_samples % 2 == 1 else raw_samples + 1
    if window <= polyorder:
        window = polyorder + 1 if (polyorder + 1) % 2 == 1 else polyorder + 2
    return window


def _split_contiguous_segments(
    times: np.ndarray,
    speeds: np.ndarray,
    nominal_dt: float,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Sort by time, drop duplicate timestamps, and split across teleport/time gaps."""
    if not np.all(times[1:] > times[:-1]):
        order = np.argsort(times, kind="mergesort")
        times = times[order]
        speeds = speeds[order]
        unique_mask = np.empty(times.size, dtype=bool)
        unique_mask[0] = True
        unique_mask[1:] = np.diff(times) > 0.0
        times = times[unique_mask]
        speeds = speeds[unique_mask]

    if times.size < 2:
        return [(times, speeds)]

    gap_threshold = nominal_dt * 1.5
    split_indices = np.flatnonzero(np.diff(times) > gap_threshold) + 1
    if split_indices.size == 0:
        return [(times, speeds)]

    time_segments = np.split(times, split_indices)
    speed_segments = np.split(speeds, split_indices)
    return list(zip(time_segments, speed_segments))


def compute_simulated_kinematics(
    extraction: TrajectoryExtractionResult,
    *,
    accel_threshold: float = DEFAULT_ACCEL_THRESHOLD,
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD,
    savgol_window_s: float = DEFAULT_SAVGOL_WINDOW_S,
    savgol_window_samples: int | None = None,
    savgol_polyorder: int = DEFAULT_SAVGOL_POLYORDER,
    hard_brake_threshold: float = DEFAULT_HARD_BRAKE_THRESHOLD,
) -> KinematicsResult:
    """Compute smoothed longitudinal acceleration & deceleration matching pNEUMA EDA."""
    nominal_dt = _estimate_nominal_dt(extraction.times_by_vehicle)
    window_length = _resolve_savgol_window(
        nominal_dt,
        savgol_window_samples=savgol_window_samples,
        savgol_window_s=savgol_window_s,
        polyorder=savgol_polyorder,
    )

    accel_chunks: list[np.ndarray] = []
    speed_chunks: list[np.ndarray] = []
    short_segments_unsmoothed = 0

    for veh_id, raw_times in extraction.times_by_vehicle.items():
        if len(raw_times) < 2:
            continue
        t_arr = np.frombuffer(raw_times, dtype=np.float64)
        v_arr = np.frombuffer(extraction.speeds_by_vehicle[veh_id], dtype=np.float64)

        for seg_t, seg_v in _split_contiguous_segments(t_arr, v_arr, nominal_dt):
            if seg_t.size < 2:
                continue

            if window_length >= 3:
                if seg_v.size < window_length:
                    # Matches pNeuma_analysis.ipynb: skip Savitzky-Golay for short
                    # trajectories, assigning accel_smooth = 0 and keeping speed.
                    short_segments_unsmoothed += 1
                    speed_chunks.append(seg_v.copy())
                    accel_chunks.append(np.zeros(seg_v.size, dtype=np.float64))
                    continue

                speed_smooth = savgol_filter(
                    seg_v,
                    window_length=window_length,
                    polyorder=savgol_polyorder,
                )
            else:
                speed_smooth = seg_v

            dt_steps = np.diff(seg_t)
            accel_smooth = np.diff(speed_smooth) / dt_steps
            # Drop frame 0 where finite difference is undefined (matches .diff().dropna())
            speed_chunks.append(speed_smooth[1:])
            accel_chunks.append(accel_smooth)

    if not accel_chunks:
        raise ValueError("No valid kinematic samples could be computed from FCD XML.")

    all_accel = np.concatenate(accel_chunks)
    all_speed = np.concatenate(speed_chunks)
    finite_mask = np.isfinite(all_accel) & np.isfinite(all_speed)
    all_accel = all_accel[finite_mask]
    all_speed = all_speed[finite_mask]

    total_frames = int(all_accel.size)
    if total_frames == 0:
        raise ValueError("All computed kinematic samples were non-finite.")

    clean_mask = np.abs(all_accel) <= outlier_threshold
    outliers_removed = int(total_frames - np.count_nonzero(clean_mask))
    outlier_fraction = float(outliers_removed / total_frames)

    clean_accel = all_accel[clean_mask]
    clean_speed = all_speed[clean_mask]

    pos_accel = clean_accel[clean_accel > accel_threshold]
    pos_decel = np.abs(clean_accel[clean_accel < -accel_threshold])

    if pos_accel.size == 0:
        raise ValueError(
            f"Simulated FCD has no acceleration samples (> {accel_threshold:g} m/s²)."
        )
    if pos_decel.size == 0:
        raise ValueError(
            f"Simulated FCD has no deceleration samples (< -{accel_threshold:g} m/s²)."
        )

    hard_brake_count = int(np.count_nonzero(clean_accel <= -hard_brake_threshold))
    hard_brake_fraction = (
        float(hard_brake_count / clean_accel.size) if clean_accel.size > 0 else 0.0
    )

    return KinematicsResult(
        accel=pos_accel,
        decel=pos_decel,
        speed=clean_speed,
        nominal_dt=nominal_dt,
        savgol_window_samples=window_length,
        savgol_window_s=(
            round(float(window_length * nominal_dt), 9) if window_length >= 3 else 0.0
        ),
        vehicles_processed=len(extraction.times_by_vehicle),
        short_segments_unsmoothed=short_segments_unsmoothed,
        total_kinematic_frames=total_frames,
        outliers_removed=outliers_removed,
        outlier_fraction=outlier_fraction,
        sim_hard_brake_count=hard_brake_count,
        sim_hard_brake_fraction=hard_brake_fraction,
    )


def load_empirical_kinematics(
    parquet_file: Path,
    *,
    vehicle_types: list[str] | None = None,
    accel_threshold: float = DEFAULT_ACCEL_THRESHOLD,
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD,
    include_speed: bool = False,
    empirical_speed_unit: str = "kmh",
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, list[str]]:
    """Load and filter empirical accel, decel, and optional speed arrays from parquet."""
    if not parquet_file.is_file():
        raise FileNotFoundError(f"Empirical parquet file not found: {parquet_file}")

    required_cols = set(REQUIRED_PARQUET_COLUMNS)
    if include_speed:
        required_cols.add("speed_smooth")

    dataframe = pd.read_parquet(parquet_file)
    missing_columns = required_cols - set(dataframe.columns)
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise ValueError(f"Parquet file is missing required columns: {missing}")

    available_types = sorted(str(t) for t in dataframe["type"].dropna().unique())
    requested = [vt.strip() for vt in (vehicle_types or []) if vt.strip()]

    if requested:
        # Support exact match first, falling back to case-insensitive match.
        lower_to_exact = {t.lower(): t for t in available_types}
        resolved_types: list[str] = []
        missing_types: list[str] = []
        for vt in requested:
            if vt in available_types:
                resolved_types.append(vt)
            elif vt.lower() in lower_to_exact:
                resolved_types.append(lower_to_exact[vt.lower()])
            else:
                missing_types.append(vt)
        if missing_types:
            raise ValueError(
                "Requested vehicle type(s) not found in parquet 'type' column: "
                f"{', '.join(missing_types)}. Available types: {', '.join(available_types)}"
            )
        subset = dataframe.loc[dataframe["type"].isin(resolved_types)]
        selected_types = resolved_types
    else:
        subset = dataframe
        selected_types = available_types

    accel_series = subset["accel_smooth"].dropna().to_numpy(dtype=np.float64)
    finite_accel = accel_series[np.isfinite(accel_series)]
    clean_accel = finite_accel[np.abs(finite_accel) <= outlier_threshold]

    emp_accel = clean_accel[clean_accel > accel_threshold]
    emp_decel = np.abs(clean_accel[clean_accel < -accel_threshold])

    if emp_accel.size == 0:
        raise ValueError(
            f"Empirical parquet has no acceleration samples (> {accel_threshold:g} m/s²) "
            f"for types: {', '.join(selected_types)}"
        )
    if emp_decel.size == 0:
        raise ValueError(
            f"Empirical parquet has no deceleration samples (< -{accel_threshold:g} m/s²) "
            f"for types: {', '.join(selected_types)}"
        )

    emp_speed: np.ndarray | None = None
    if include_speed:
        speed_series = subset["speed_smooth"].dropna().to_numpy(dtype=np.float64)
        emp_speed = speed_series[np.isfinite(speed_series)]
        if empirical_speed_unit == "kmh":
            emp_speed = emp_speed * KMH_TO_MPS
        elif empirical_speed_unit != "mps":
            raise ValueError(
                f"empirical_speed_unit must be 'kmh' or 'mps', got {empirical_speed_unit!r}"
            )
        if emp_speed.size == 0:
            raise ValueError("Empirical parquet has no finite 'speed_smooth' samples.")

    return emp_accel, emp_decel, emp_speed, selected_types


def _summarize(values: np.ndarray) -> SummaryStats:
    q25 = float(np.quantile(values, 0.25))
    q75 = float(np.quantile(values, 0.75))
    return SummaryStats(
        n=int(values.size),
        mean=float(np.mean(values)),
        std=float(np.std(values, ddof=1)) if values.size > 1 else 0.0,
        median=float(np.median(values)),
        q25=q25,
        q75=q75,
        iqr=float(q75 - q25),
        min=float(np.min(values)),
        max=float(np.max(values)),
    )


def _compare_metric(
    metric: str,
    unit: str,
    sim_values: np.ndarray,
    emp_values: np.ndarray,
) -> MetricComparison:
    ks = stats.ks_2samp(sim_values, emp_values)
    cvm = stats.cramervonmises_2samp(sim_values, emp_values)
    wasserstein = float(stats.wasserstein_distance(sim_values, emp_values))
    sim_stats = _summarize(sim_values)
    emp_stats = _summarize(emp_values)
    std_ratio = float(sim_stats.std / emp_stats.std) if emp_stats.std > 0.0 else float("nan")
    return MetricComparison(
        metric=metric,
        unit=unit,
        simulated=sim_stats,
        empirical=emp_stats,
        ks_statistic=float(ks.statistic),
        ks_pvalue=float(ks.pvalue),
        cvm_statistic=float(cvm.statistic),
        cvm_pvalue=float(cvm.pvalue),
        wasserstein_distance=wasserstein,
        std_ratio=std_ratio,
    )


def _subsample_for_kde(values: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    if values.size <= MAX_KDE_SAMPLES:
        return values
    indices = rng.choice(values.size, size=MAX_KDE_SAMPLES, replace=False)
    return values[indices]


def _ecdf_curve(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    sorted_vals = np.sort(values)
    n = sorted_vals.size
    if n <= MAX_ECDF_PLOT_POINTS:
        cdf = np.arange(1, n + 1, dtype=np.float64) / n
        return sorted_vals, cdf
    idx = np.unique(np.linspace(0, n - 1, MAX_ECDF_PLOT_POINTS, dtype=int))
    cdf = (idx + 1).astype(np.float64) / n
    return sorted_vals[idx], cdf


def _plot_kde_if_valid(
    ax: object,
    values: np.ndarray,
    grid: np.ndarray,
    *,
    color: str,
    label: str,
    rng: np.random.Generator,
) -> None:
    if values.size < 2 or float(np.std(values)) <= 1e-12:
        return
    sample = _subsample_for_kde(values, rng)
    try:
        kde = stats.gaussian_kde(sample)
        ax.plot(grid, kde(grid), color=color, linewidth=2.0, label=label)  # type: ignore[attr-defined]
    except (np.linalg.LinAlgError, ValueError):
        return


def _save_diagnostic_plot(
    plot_out: Path,
    comparisons: list[tuple[str, np.ndarray, np.ndarray, MetricComparison]],
    title_context: str,
) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plot_out.parent.mkdir(parents=True, exist_ok=True)
    num_rows = len(comparisons)
    figure, axes = plt.subplots(
        num_rows,
        2,
        figsize=(13.5, 4.3 * num_rows),
        layout="constrained",
        squeeze=False,
    )

    rng = np.random.default_rng(0)
    emp_color = "#1f77b4"
    sim_color = "#ff7f0e"

    for row_idx, (label, sim_vals, emp_vals, cmp) in enumerate(comparisons):
        ax_hist, ax_ecdf = axes[row_idx]
        lower = float(min(0.0, np.quantile(emp_vals, 0.005), np.quantile(sim_vals, 0.005)))
        upper = float(max(np.quantile(emp_vals, 0.995), np.quantile(sim_vals, 0.995)))
        if upper <= lower:
            upper = lower + 1.0
        bins = np.linspace(lower, upper, 45)
        grid = np.linspace(lower, upper, 250)

        ax_hist.hist(
            emp_vals,
            bins=bins,
            density=True,
            alpha=0.30,
            color=emp_color,
            label=f"Empirical pNEUMA (n={cmp.empirical.n:,})",
        )
        ax_hist.hist(
            sim_vals,
            bins=bins,
            density=True,
            alpha=0.35,
            color=sim_color,
            label=f"Simulated SUMO (n={cmp.simulated.n:,})",
        )
        _plot_kde_if_valid(
            ax_hist, emp_vals, grid, color=emp_color, label="Empirical KDE", rng=rng
        )
        _plot_kde_if_valid(
            ax_hist, sim_vals, grid, color=sim_color, label="Simulated KDE", rng=rng
        )
        ax_hist.set_title(
            f"{label} — Density & KDE\n"
            f"Sim mean={cmp.simulated.mean:.2f} (std={cmp.simulated.std:.2f}) | "
            f"Emp mean={cmp.empirical.mean:.2f} (std={cmp.empirical.std:.2f})",
            fontsize=10.0,
        )
        ax_hist.set_xlabel(label)
        ax_hist.set_ylabel("Density")
        ax_hist.set_xlim(lower, upper)
        ax_hist.legend(fontsize=8.5)
        ax_hist.grid(alpha=0.25)

        e_x, e_cdf = _ecdf_curve(emp_vals)
        s_x, s_cdf = _ecdf_curve(sim_vals)

        ax_ecdf.plot(
            e_x, e_cdf, color=emp_color, linewidth=1.9, label="Empirical (pNEUMA) ECDF"
        )
        ax_ecdf.plot(
            s_x,
            s_cdf,
            color=sim_color,
            linewidth=1.9,
            linestyle="--",
            label="Simulated (SUMO) ECDF",
        )
        ax_ecdf.set_title(
            f"{label} — Empirical CDF\n"
            f"KS={cmp.ks_statistic:.3f} (p={cmp.ks_pvalue:.2g}), "
            f"CvM={cmp.cvm_statistic:.3f} (p={cmp.cvm_pvalue:.2g}), "
            f"W1={cmp.wasserstein_distance:.3f} {cmp.unit}",
            fontsize=10.0,
        )
        ax_ecdf.set_xlabel(label)
        ax_ecdf.set_ylabel("Cumulative probability")
        ax_ecdf.set_xlim(lower, upper)
        ax_ecdf.set_ylim(0.0, 1.02)
        ax_ecdf.legend(fontsize=8.5)
        ax_ecdf.grid(alpha=0.25)

    figure.suptitle(
        f"Emergent Kinematic Validation: Simulated (SUMO) vs. Empirical (pNEUMA) — {title_context}",
        fontsize=12.5,
        fontweight="bold",
    )

    if plot_out.suffix.lower() == ".svg":
        figure.savefig(plot_out, metadata={"Date": None})
    else:
        figure.savefig(plot_out, dpi=150)
    plt.close(figure)
    return plot_out


def validate_emergent_distributions(
    fcd_file: Path,
    parquet_file: Path,
    *,
    vehicle_types: list[str] | None = None,
    sumo_type_prefixes: list[str] | None = None,
    exclude_ids: set[str] | None = None,
    accel_threshold: float = DEFAULT_ACCEL_THRESHOLD,
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD,
    savgol_window_s: float = DEFAULT_SAVGOL_WINDOW_S,
    savgol_window_samples: int | None = None,
    savgol_polyorder: int = DEFAULT_SAVGOL_POLYORDER,
    include_speed: bool = False,
    empirical_speed_unit: str = "kmh",
    plot_out: Path | None = None,
) -> dict[str, object]:
    """Compare emergent SUMO trajectory kinematics against an empirical parquet dataset."""
    if accel_threshold < 0.0:
        raise ValueError(
            f"accel_threshold must be non-negative, got {accel_threshold}"
        )
    if outlier_threshold <= accel_threshold:
        raise ValueError(
            f"outlier_threshold ({outlier_threshold}) must exceed "
            f"accel_threshold ({accel_threshold})"
        )

    extraction = parse_fcd_trajectories(
        fcd_file,
        vehicle_types=vehicle_types,
        sumo_type_prefixes=sumo_type_prefixes,
        exclude_ids=exclude_ids,
    )
    sim = compute_simulated_kinematics(
        extraction,
        accel_threshold=accel_threshold,
        outlier_threshold=outlier_threshold,
        savgol_window_s=savgol_window_s,
        savgol_window_samples=savgol_window_samples,
        savgol_polyorder=savgol_polyorder,
    )
    emp_accel, emp_decel, emp_speed, selected_emp_types = load_empirical_kinematics(
        parquet_file,
        vehicle_types=vehicle_types,
        accel_threshold=accel_threshold,
        outlier_threshold=outlier_threshold,
        include_speed=include_speed,
        empirical_speed_unit=empirical_speed_unit,
    )

    accel_cmp = _compare_metric("accel", "m/s²", sim.accel, emp_accel)
    decel_cmp = _compare_metric("decel", "m/s²", sim.decel, emp_decel)

    metrics_dict: dict[str, object] = {
        "accel": asdict(accel_cmp),
        "decel": asdict(decel_cmp),
    }
    plot_items: list[tuple[str, np.ndarray, np.ndarray, MetricComparison]] = [
        ("Acceleration (m/s²)", sim.accel, emp_accel, accel_cmp),
        ("Deceleration (m/s²)", sim.decel, emp_decel, decel_cmp),
    ]

    if include_speed and emp_speed is not None:
        speed_cmp = _compare_metric("speed", "m/s", sim.speed, emp_speed)
        metrics_dict["speed"] = asdict(speed_cmp)
        plot_items.append(("Speed (m/s)", sim.speed, emp_speed, speed_cmp))

    saved_plot: str | None = None
    if plot_out is not None:
        title_context = (
            ", ".join(selected_emp_types)
            if vehicle_types
            else "All empirical types"
        )
        saved_plot = str(_save_diagnostic_plot(plot_out, plot_items, title_context))

    matched_sumo_types: dict[str, int] = {}
    for veh_type in extraction.types_by_vehicle.values():
        key = veh_type if veh_type is not None else "<untyped>"
        matched_sumo_types[key] = matched_sumo_types.get(key, 0) + 1

    return {
        "fcd_file": str(fcd_file),
        "parquet_file": str(parquet_file),
        "filters": {
            "empirical_vehicle_types": selected_emp_types,
            "requested_vehicle_types": vehicle_types or [],
            "sumo_type_prefixes": sumo_type_prefixes or [],
            "exclude_ids": sorted(exclude_ids) if exclude_ids else [],
            "fcd_has_type_attribute": extraction.has_type_attribute,
            "type_filter_applied_to_sumo": extraction.type_filter_applied_to_sumo,
            "matched_sumo_types": dict(sorted(matched_sumo_types.items())),
        },
        "preprocessing": {
            "nominal_dt_s": sim.nominal_dt,
            "savgol_window_samples": sim.savgol_window_samples,
            "savgol_window_s": sim.savgol_window_s,
            "savgol_polyorder": savgol_polyorder,
            "accel_threshold_mps2": accel_threshold,
            "outlier_threshold_mps2": outlier_threshold,
            "empirical_speed_unit": empirical_speed_unit if include_speed else None,
        },
        "trajectories": {
            "total_vehicles_seen": extraction.total_vehicles_seen,
            "vehicles_analyzed": sim.vehicles_processed,
            "excluded_vehicles": extraction.excluded_vehicles,
            "filtered_out_vehicles": extraction.filtered_out_vehicles,
            "short_segments_unsmoothed": sim.short_segments_unsmoothed,
            "total_kinematic_frames": sim.total_kinematic_frames,
            "outliers_removed": sim.outliers_removed,
            "outlier_fraction": sim.outlier_fraction,
            "hard_brake_threshold_mps2": DEFAULT_HARD_BRAKE_THRESHOLD,
            "sim_hard_brake_count": sim.sim_hard_brake_count,
            "sim_hard_brake_fraction": sim.sim_hard_brake_fraction,
        },
        "metrics": metrics_dict,
        "warnings": extraction.warnings,
        "plot_out": saved_plot,
        "note": PLAUSIBILITY_NOTE,
    }


def _format_report(report: dict[str, object]) -> str:
    filters: dict[str, object] = report["filters"]  # type: ignore[assignment]
    prep: dict[str, object] = report["preprocessing"]  # type: ignore[assignment]
    traj: dict[str, object] = report["trajectories"]  # type: ignore[assignment]
    metrics: dict[str, dict[str, object]] = report["metrics"]  # type: ignore[assignment]
    warnings: list[str] = report["warnings"]  # type: ignore[assignment]

    emp_types_str = ", ".join(filters["empirical_vehicle_types"])  # type: ignore[arg-type]
    matched_sumo: dict[str, int] = filters["matched_sumo_types"]  # type: ignore[assignment]
    if len(matched_sumo) <= 6:
        sumo_types_str = ", ".join(f"{k} ({v})" for k, v in matched_sumo.items())
    else:
        top_items = list(matched_sumo.items())[:5]
        sumo_types_str = (
            ", ".join(f"{k} ({v})" for k, v in top_items)
            + f", ... ({len(matched_sumo)} distinct types)"
        )

    window_samples = int(prep["savgol_window_samples"])  # type: ignore[arg-type]
    if window_samples >= 3:
        savgol_desc = (
            f"Savitzky-Golay(window={window_samples} samples / "
            f"{prep['savgol_window_s']:.2f}s, polyorder={prep['savgol_polyorder']})"
        )
    else:
        savgol_desc = "disabled (raw Δv/Δt)"

    lines = [
        f"FCD XML file:      {report['fcd_file']}",
        f"Empirical parquet: {report['parquet_file']}",
        f"Empirical types:   {emp_types_str}",
        f"SUMO types used:   {sumo_types_str}",
        (
            f"Preprocessing:     dt={prep['nominal_dt_s']:.4g}s, {savgol_desc}, "
            f"maneuver_threshold={prep['accel_threshold_mps2']:g} m/s², "
            f"outlier_cap=±{prep['outlier_threshold_mps2']:g} m/s²"
        ),
        (
            f"Trajectories:      {traj['vehicles_analyzed']:,} / "
            f"{traj['total_vehicles_seen']:,} vehicles analyzed, "
            f"{traj['total_kinematic_frames']:,} kinematic frames, "
            f"outliers removed={traj['outliers_removed']:,} "
            f"({traj['outlier_fraction'] * 100:.2f}%), "
            f"hard-brake (≤ -{traj['hard_brake_threshold_mps2']:g} m/s²)={traj['sim_hard_brake_count']:,} "
            f"({traj['sim_hard_brake_fraction'] * 100:.2f}%)"
        ),
    ]

    if warnings:
        lines.append("")
        for warning in warnings:
            lines.append(f"[WARN] {warning}")

    lines.append("")
    lines.append("Emergent Kinematic Distribution Diagnostics:")

    for key in ("accel", "decel", "speed"):
        if key not in metrics:
            continue
        cmp = metrics[key]
        s: dict[str, float | int] = cmp["simulated"]  # type: ignore[assignment]
        e: dict[str, float | int] = cmp["empirical"]  # type: ignore[assignment]
        unit = cmp["unit"]
        extra_header = ""
        if key == "speed" and prep.get("empirical_speed_unit") == "kmh":
            extra_header = " [empirical km/h converted to m/s]"
        lines.append(f"  {key} ({unit}){extra_header}:")
        lines.append(
            f"    Simulated (n={s['n']:>7,}): "
            f"mean={s['mean']:.3f}, std={s['std']:.3f}, "
            f"median={s['median']:.3f}, IQR=[{s['q25']:.3f}, {s['q75']:.3f}], "
            f"range=[{s['min']:.3f}, {s['max']:.3f}]"
        )
        lines.append(
            f"    Empirical (n={e['n']:>7,}): "
            f"mean={e['mean']:.3f}, std={e['std']:.3f}, "
            f"median={e['median']:.3f}, IQR=[{e['q25']:.3f}, {e['q75']:.3f}], "
            f"range=[{e['min']:.3f}, {e['max']:.3f}]"
        )
        lines.append(
            f"    Tests: KS D={cmp['ks_statistic']:.4f} (p={cmp['ks_pvalue']:.4g}), "
            f"CvM T={cmp['cvm_statistic']:.4f} (p={cmp['cvm_pvalue']:.4g}), "
            f"W1={cmp['wasserstein_distance']:.4f} {unit}, "
            f"std_ratio(sim/emp)={cmp['std_ratio']:.3f}"
        )
        lines.append("")

    plot_out = report.get("plot_out")
    if plot_out:
        lines.append(f"Saved diagnostic plot: {plot_out}")
        lines.append("")

    lines.append(str(report["note"]))
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate emergent kinematic distributions from SUMO FCD trajectories "
            "against an empirical pNEUMA .parquet dataset."
        )
    )
    parser.add_argument(
        "fcd_xml",
        type=Path,
        help="Path to SUMO floating car data (--fcd-output) XML file",
    )
    parser.add_argument(
        "empirical_parquet",
        type=Path,
        help="Path to empirical .parquet file (e.g. code/dataset_analysis/pNeuma/pneuma_empirical.parquet)",
    )
    parser.add_argument(
        "--vehicle-type",
        action="append",
        default=[],
        metavar="TYPE",
        help=(
            "Filter by pNEUMA vehicle class (e.g. 'Car', 'Bus', 'Taxi'); repeatable. "
            "When the FCD XML includes 'type' attributes, automatically matches "
            "corresponding 'hdv_<type>*' or exact SUMO types unless --sumo-type-prefix is set."
        ),
    )
    parser.add_argument(
        "--sumo-type-prefix",
        action="append",
        default=[],
        metavar="PREFIX",
        help=(
            "Explicit SUMO <vehicle type='...'> prefix filter (repeatable; use '*' "
            "to include all simulated types when --vehicle-type filters empirical data)."
        ),
    )
    parser.add_argument(
        "--exclude-id",
        action="append",
        default=[],
        metavar="VEH_ID",
        help="Exclude specific SUMO vehicle IDs (repeatable, e.g. 'veh_bloqueo')",
    )
    parser.add_argument(
        "--accel-threshold",
        "--maneuver-threshold",
        dest="accel_threshold",
        type=float,
        default=DEFAULT_ACCEL_THRESHOLD,
        help=(
            "Deadband threshold (m/s²) separating active acceleration (> threshold) "
            f"and deceleration (< -threshold) (default: {DEFAULT_ACCEL_THRESHOLD:.2f})"
        ),
    )
    parser.add_argument(
        "--outlier-threshold",
        type=float,
        default=DEFAULT_OUTLIER_THRESHOLD,
        help=(
            "Maximum absolute smoothed acceleration (m/s²) retained, matching pNEUMA "
            f"preprocessing (default: {DEFAULT_OUTLIER_THRESHOLD:g})"
        ),
    )
    parser.add_argument(
        "--savgol-window-s",
        type=float,
        default=DEFAULT_SAVGOL_WINDOW_S,
        help=(
            "Physical Savitzky-Golay smoothing window in seconds (default: "
            f"{DEFAULT_SAVGOL_WINDOW_S:g} s, matching pNEUMA 25 frames at 0.04 s). "
            "Set to 0 to disable smoothing."
        ),
    )
    parser.add_argument(
        "--savgol-window",
        type=int,
        default=None,
        help=(
            "Optional explicit Savitzky-Golay window length in samples (odd integer >= 3, "
            "or 0/1 to disable smoothing); overrides --savgol-window-s."
        ),
    )
    parser.add_argument(
        "--savgol-polyorder",
        type=int,
        default=DEFAULT_SAVGOL_POLYORDER,
        help=(
            "Savitzky-Golay polynomial order, matching pNEUMA preprocessing "
            f"(default: {DEFAULT_SAVGOL_POLYORDER})"
        ),
    )
    parser.add_argument(
        "--include-speed",
        action="store_true",
        help="Also compare emergent speed distributions against empirical 'speed_smooth'",
    )
    parser.add_argument(
        "--empirical-speed-unit",
        choices=("kmh", "mps"),
        default="kmh",
        help=(
            "Unit of 'speed_smooth' in the empirical parquet when --include-speed is set; "
            "pNEUMA stores km/h which is converted to m/s (default: kmh)"
        ),
    )
    parser.add_argument(
        "--plot-out",
        type=Path,
        default=None,
        help=(
            "Optional output path for the side-by-side density/KDE and ECDF comparison "
            "figure (e.g. emergent_validation.svg or emergent_validation.png)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print diagnostic report as JSON instead of formatted text",
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    try:
        report = validate_emergent_distributions(
            args.fcd_xml.resolve(),
            args.empirical_parquet.resolve(),
            vehicle_types=args.vehicle_type or None,
            sumo_type_prefixes=args.sumo_type_prefix or None,
            exclude_ids=set(args.exclude_id) if args.exclude_id else None,
            accel_threshold=args.accel_threshold,
            outlier_threshold=args.outlier_threshold,
            savgol_window_s=args.savgol_window_s,
            savgol_window_samples=args.savgol_window,
            savgol_polyorder=args.savgol_polyorder,
            include_speed=args.include_speed,
            empirical_speed_unit=args.empirical_speed_unit,
            plot_out=args.plot_out.resolve() if args.plot_out is not None else None,
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        raise SystemExit(2) from error

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_report(report))


if __name__ == "__main__":
    main()
