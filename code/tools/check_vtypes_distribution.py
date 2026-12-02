"""Standalone tool for checking SUMO vType distributions against empirical parquet data."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
from scipy import stats


REQUIRED_PARQUET_COLUMNS = {"type", "accel_smooth"}
DEFAULT_ALPHA = 0.05
DEFAULT_ACCEL_THRESHOLD = 0.1


@dataclass(frozen=True)
class SummaryStats:
    n: int
    mean: float
    std: float
    median: float
    q25: float
    q75: float
    min: float
    max: float


@dataclass(frozen=True)
class MetricComparison:
    metric: str
    vtypes: SummaryStats
    empirical: SummaryStats
    ks_statistic: float
    ks_pvalue: float
    cvm_statistic: float
    cvm_pvalue: float
    wasserstein_distance: float
    passed: bool


@dataclass(frozen=True)
class TypeCheckResult:
    vehicle_type: str
    percentage: float
    distribution_id: str
    accel: MetricComparison
    decel: MetricComparison
    passed: bool


@dataclass(frozen=True)
class MixtureMetricComparison:
    metric: str
    vtypes_mean: float
    empirical_mean: float
    weighted_ks_statistic: float
    wasserstein_distance: float


def normalize_distribution_id(vehicle_type: str) -> str:
    """Return the SUMO vTypeDistribution id produced by generate_vtypes.py."""
    return f"hdv_{vehicle_type.lower().replace(' ', '_')}"


def parse_vehicle_type_percentages(vtypes_file: Path) -> dict[str, float]:
    """Extract and validate vehicle_type_percentages from the XML metadata comment."""
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    root = ET.parse(vtypes_file, parser=parser).getroot()

    raw_percentages: str | None = None
    for element in root.iter():
        if element.tag is ET.Comment and element.text:
            for part in element.text.split(";"):
                key, sep, value = part.strip().partition("=")
                if sep and key.strip() == "vehicle_type_percentages":
                    raw_percentages = value.strip()
                    break
        if raw_percentages is not None:
            break

    if not raw_percentages:
        raise ValueError(
            f"Metadata comment with 'vehicle_type_percentages' not found in {vtypes_file}"
        )

    percentages: dict[str, float] = {}
    for item in raw_percentages.split(","):
        entry = item.strip()
        if not entry or "=" not in entry:
            raise ValueError(f"Invalid vehicle_type_percentages entry: {entry!r}")
        vehicle_type, raw_value = entry.rsplit("=", 1)
        vehicle_type = vehicle_type.strip()
        if not vehicle_type:
            raise ValueError(f"Empty vehicle type in vehicle_type_percentages: {entry!r}")
        if vehicle_type in percentages:
            raise ValueError(
                f"Duplicate vehicle type in vehicle_type_percentages: {vehicle_type!r}"
            )
        try:
            percentage = float(raw_value.strip())
        except ValueError as error:
            raise ValueError(
                f"Non-numeric percentage for {vehicle_type!r}: {raw_value!r}"
            ) from error
        if not math.isfinite(percentage) or percentage <= 0.0:
            raise ValueError(
                f"Percentage for {vehicle_type!r} must be positive, got {percentage}"
            )
        percentages[vehicle_type] = percentage

    total = sum(percentages.values())
    if not math.isclose(total, 100.0, abs_tol=1e-6):
        raise ValueError(
            f"vehicle_type_percentages must sum to 100, got {total:g}"
        )
    return percentages


def load_vtypes_distributions(
    vtypes_file: Path,
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Load accel and decel arrays for every vTypeDistribution in the XML."""
    root = ET.parse(vtypes_file).getroot()
    distributions: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    for distribution in root.findall("vTypeDistribution"):
        distribution_id = distribution.get("id")
        if not distribution_id:
            raise ValueError(f"Found vTypeDistribution without id in {vtypes_file}")
        if distribution_id in distributions:
            raise ValueError(
                f"Duplicate vTypeDistribution id '{distribution_id}' in {vtypes_file}"
            )

        vtypes = distribution.findall("vType")
        if not vtypes:
            raise ValueError(
                f"vTypeDistribution '{distribution_id}' has no vType entries"
            )

        accels: list[float] = []
        decels: list[float] = []
        for vtype in vtypes:
            vtype_id = vtype.get("id", "<unnamed>")
            try:
                accel = float(vtype.attrib["accel"])
                decel = float(vtype.attrib["decel"])
            except (KeyError, ValueError) as error:
                raise ValueError(
                    f"vType '{vtype_id}' in '{distribution_id}' must define "
                    "numeric 'accel' and 'decel' attributes"
                ) from error
            accels.append(accel)
            decels.append(decel)

        distributions[distribution_id] = (
            np.asarray(accels, dtype=float),
            np.asarray(decels, dtype=float),
        )

    return distributions


def _summarize(values: np.ndarray) -> SummaryStats:
    return SummaryStats(
        n=int(values.size),
        mean=float(np.mean(values)),
        std=float(np.std(values, ddof=1)) if values.size > 1 else 0.0,
        median=float(np.median(values)),
        q25=float(np.quantile(values, 0.25)),
        q75=float(np.quantile(values, 0.75)),
        min=float(np.min(values)),
        max=float(np.max(values)),
    )


def _compare_metric(
    metric: str,
    vtypes_values: np.ndarray,
    empirical_values: np.ndarray,
    alpha: float,
) -> MetricComparison:
    ks = stats.ks_2samp(vtypes_values, empirical_values)
    cvm = stats.cramervonmises_2samp(vtypes_values, empirical_values)
    wasserstein = float(stats.wasserstein_distance(vtypes_values, empirical_values))
    passed = bool(ks.pvalue >= alpha and cvm.pvalue >= alpha)
    return MetricComparison(
        metric=metric,
        vtypes=_summarize(vtypes_values),
        empirical=_summarize(empirical_values),
        ks_statistic=float(ks.statistic),
        ks_pvalue=float(ks.pvalue),
        cvm_statistic=float(cvm.statistic),
        cvm_pvalue=float(cvm.pvalue),
        wasserstein_distance=wasserstein,
        passed=passed,
    )


def _weighted_ks_statistic(
    values_a: np.ndarray,
    weights_a: np.ndarray,
    values_b: np.ndarray,
    weights_b: np.ndarray,
) -> float:
    """Compute exact two-sample Kolmogorov-Smirnov distance for weighted samples."""
    order_a = np.argsort(values_a)
    sorted_a = values_a[order_a]
    cdf_a = np.cumsum(weights_a[order_a]) / np.sum(weights_a)

    order_b = np.argsort(values_b)
    sorted_b = values_b[order_b]
    cdf_b = np.cumsum(weights_b[order_b]) / np.sum(weights_b)

    grid = np.union1d(sorted_a, sorted_b)
    idx_a = np.searchsorted(sorted_a, grid, side="right") - 1
    idx_b = np.searchsorted(sorted_b, grid, side="right") - 1
    fa = np.where(idx_a >= 0, cdf_a[np.maximum(idx_a, 0)], 0.0)
    fb = np.where(idx_b >= 0, cdf_b[np.maximum(idx_b, 0)], 0.0)
    return float(np.max(np.abs(fa - fb)))


def _compare_weighted_mixture(
    metric: str,
    vtypes_by_type: dict[str, np.ndarray],
    empirical_by_type: dict[str, np.ndarray],
    percentages: dict[str, float],
) -> MixtureMetricComparison:
    v_parts: list[np.ndarray] = []
    v_weights: list[np.ndarray] = []
    e_parts: list[np.ndarray] = []
    e_weights: list[np.ndarray] = []

    for vehicle_type, percentage in percentages.items():
        weight = percentage / 100.0
        v_arr = vtypes_by_type[vehicle_type]
        e_arr = empirical_by_type[vehicle_type]
        v_parts.append(v_arr)
        v_weights.append(np.full(v_arr.size, weight / v_arr.size, dtype=float))
        e_parts.append(e_arr)
        e_weights.append(np.full(e_arr.size, weight / e_arr.size, dtype=float))

    v_all = np.concatenate(v_parts)
    v_w = np.concatenate(v_weights)
    e_all = np.concatenate(e_parts)
    e_w = np.concatenate(e_weights)

    return MixtureMetricComparison(
        metric=metric,
        vtypes_mean=float(np.average(v_all, weights=v_w)),
        empirical_mean=float(np.average(e_all, weights=e_w)),
        weighted_ks_statistic=_weighted_ks_statistic(v_all, v_w, e_all, e_w),
        wasserstein_distance=float(stats.wasserstein_distance(v_all, e_all, v_w, e_w)),
    )


def _save_comparison_plot(
    plot_dir: Path,
    result: TypeCheckResult,
    vtypes_accel: np.ndarray,
    empirical_accel: np.ndarray,
    vtypes_decel: np.ndarray,
    empirical_decel: np.ndarray,
) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plot_dir.mkdir(parents=True, exist_ok=True)
    figure, axes = plt.subplots(2, 2, figsize=(12, 8), layout="constrained")
    pairs = [
        ("Acceleration (m/s²)", vtypes_accel, empirical_accel, result.accel, axes[0]),
        ("Deceleration (m/s²)", vtypes_decel, empirical_decel, result.decel, axes[1]),
    ]

    for label, v_vals, e_vals, comparison, (ax_hist, ax_ecdf) in pairs:
        upper = float(max(np.quantile(e_vals, 0.995), np.max(v_vals)))
        bins = np.linspace(0.0, upper, 40)

        ax_hist.hist(
            e_vals,
            bins=bins,
            density=True,
            alpha=0.45,
            label=f"Empirical (n={comparison.empirical.n:,})",
        )
        ax_hist.hist(
            v_vals,
            bins=bins,
            density=True,
            alpha=0.55,
            label=f"vTypes (n={comparison.vtypes.n})",
        )
        ax_hist.set_title(f"{result.vehicle_type} — {label} density")
        ax_hist.set_xlabel(label)
        ax_hist.set_ylabel("Density")
        ax_hist.legend()
        ax_hist.grid(alpha=0.25)

        e_sorted = np.sort(e_vals)
        e_cdf = np.arange(1, e_sorted.size + 1) / e_sorted.size
        v_sorted = np.sort(v_vals)
        v_cdf = np.arange(1, v_sorted.size + 1) / v_sorted.size

        ax_ecdf.plot(e_sorted, e_cdf, label="Empirical ECDF", linewidth=1.8)
        ax_ecdf.step(v_sorted, v_cdf, where="post", label="vTypes ECDF", linewidth=1.8)
        status = "PASS" if comparison.passed else "FAIL"
        ax_ecdf.set_title(
            f"{result.vehicle_type} — {label} ECDF [{status}]\n"
            f"KS={comparison.ks_statistic:.3f} (p={comparison.ks_pvalue:.3g}), "
            f"CvM p={comparison.cvm_pvalue:.3g}, W1={comparison.wasserstein_distance:.3f}"
        )
        ax_ecdf.set_xlabel(label)
        ax_ecdf.set_ylabel("Cumulative probability")
        ax_ecdf.set_xlim(0.0, upper)
        ax_ecdf.legend()
        ax_ecdf.grid(alpha=0.25)

    output_path = plot_dir / f"distribution_{result.distribution_id}.svg"
    figure.savefig(output_path, metadata={"Date": None})
    plt.close(figure)
    return output_path


def check_vtypes_distribution(
    vtypes_file: Path,
    parquet_file: Path,
    *,
    alpha: float = DEFAULT_ALPHA,
    accel_threshold: float = DEFAULT_ACCEL_THRESHOLD,
    plot_dir: Path | None = None,
) -> dict[str, object]:
    """Compare SUMO vTypes distributions against an empirical parquet dataset."""
    if not 0.0 < alpha < 1.0:
        raise ValueError(f"alpha must be between 0 and 1, got {alpha}")
    if accel_threshold < 0.0:
        raise ValueError(
            f"accel_threshold must be non-negative, got {accel_threshold}"
        )
    if not vtypes_file.is_file():
        raise FileNotFoundError(f"VTypes XML file not found: {vtypes_file}")
    if not parquet_file.is_file():
        raise FileNotFoundError(f"Empirical parquet file not found: {parquet_file}")

    percentages = parse_vehicle_type_percentages(vtypes_file)
    distributions = load_vtypes_distributions(vtypes_file)

    expected_ids = {
        vehicle_type: normalize_distribution_id(vehicle_type)
        for vehicle_type in percentages
    }
    missing_in_xml = [
        f"{vehicle_type} ({dist_id})"
        for vehicle_type, dist_id in expected_ids.items()
        if dist_id not in distributions
    ]
    extra_in_xml = sorted(set(distributions.keys()) - set(expected_ids.values()))

    dataframe = pd.read_parquet(parquet_file)
    missing_columns = REQUIRED_PARQUET_COLUMNS - set(dataframe.columns)
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise ValueError(f"Parquet file is missing required columns: {missing}")

    parquet_types = set(dataframe["type"].dropna().unique())
    missing_in_parquet = [
        vehicle_type
        for vehicle_type in percentages
        if vehicle_type not in parquet_types
    ]

    type_errors: list[str] = []
    if missing_in_xml:
        type_errors.append(
            "Types in vehicle_type_percentages missing from XML distributions: "
            + ", ".join(missing_in_xml)
        )
    if extra_in_xml:
        type_errors.append(
            "Unexpected vTypeDistribution ids in XML not listed in "
            "vehicle_type_percentages: " + ", ".join(extra_in_xml)
        )
    if missing_in_parquet:
        type_errors.append(
            "Types in vehicle_type_percentages missing from parquet 'type' column: "
            + ", ".join(missing_in_parquet)
        )
    if type_errors:
        raise ValueError("; ".join(type_errors))

    results: list[TypeCheckResult] = []
    vtypes_accel_by_type: dict[str, np.ndarray] = {}
    vtypes_decel_by_type: dict[str, np.ndarray] = {}
    empirical_accel_by_type: dict[str, np.ndarray] = {}
    empirical_decel_by_type: dict[str, np.ndarray] = {}
    plots: list[str] = []

    for vehicle_type, percentage in percentages.items():
        dist_id = expected_ids[vehicle_type]
        v_accel, v_decel = distributions[dist_id]

        type_df = dataframe.loc[dataframe["type"].eq(vehicle_type), "accel_smooth"].dropna()
        emp_accel = type_df.loc[type_df > accel_threshold].to_numpy(dtype=float)
        emp_decel = type_df.loc[type_df < -accel_threshold].abs().to_numpy(dtype=float)

        if emp_accel.size == 0:
            raise ValueError(
                f"Parquet has no acceleration samples (> {accel_threshold}) "
                f"for type '{vehicle_type}'"
            )
        if emp_decel.size == 0:
            raise ValueError(
                f"Parquet has no deceleration samples (< -{accel_threshold}) "
                f"for type '{vehicle_type}'"
            )

        accel_cmp = _compare_metric("accel", v_accel, emp_accel, alpha)
        decel_cmp = _compare_metric("decel", v_decel, emp_decel, alpha)
        type_result = TypeCheckResult(
            vehicle_type=vehicle_type,
            percentage=percentage,
            distribution_id=dist_id,
            accel=accel_cmp,
            decel=decel_cmp,
            passed=accel_cmp.passed and decel_cmp.passed,
        )
        results.append(type_result)

        vtypes_accel_by_type[vehicle_type] = v_accel
        vtypes_decel_by_type[vehicle_type] = v_decel
        empirical_accel_by_type[vehicle_type] = emp_accel
        empirical_decel_by_type[vehicle_type] = emp_decel

        if plot_dir is not None:
            plot_path = _save_comparison_plot(
                plot_dir,
                type_result,
                v_accel,
                emp_accel,
                v_decel,
                emp_decel,
            )
            plots.append(str(plot_path))

    mixture: dict[str, object] | None = None
    if len(percentages) > 1:
        mixture = {
            "accel": asdict(
                _compare_weighted_mixture(
                    "accel", vtypes_accel_by_type, empirical_accel_by_type, percentages
                )
            ),
            "decel": asdict(
                _compare_weighted_mixture(
                    "decel", vtypes_decel_by_type, empirical_decel_by_type, percentages
                )
            ),
        }

    overall_passed = all(item.passed for item in results)
    return {
        "vtypes_file": str(vtypes_file),
        "parquet_file": str(parquet_file),
        "alpha": alpha,
        "accel_threshold": accel_threshold,
        "vehicle_type_percentages": percentages,
        "passed": overall_passed,
        "types": [asdict(item) for item in results],
        "mixture": mixture,
        "plots": plots,
    }


def _format_report(report: dict[str, object]) -> str:
    percentages: dict[str, float] = report["vehicle_type_percentages"]  # type: ignore[assignment]
    alpha: float = report["alpha"]  # type: ignore[assignment]
    threshold: float = report["accel_threshold"]  # type: ignore[assignment]
    pct_summary = ", ".join(f"{k}={v:g}%" for k, v in percentages.items())

    lines = [
        f"VTypes file:   {report['vtypes_file']}",
        f"Parquet file:  {report['parquet_file']}",
        f"Vehicle types: {pct_summary}",
        f"Parameters:    alpha={alpha:g}, accel_threshold={threshold:g} m/s²",
        "",
    ]

    for item in report["types"]:  # type: ignore[attr-defined]
        type_status = "PASS" if item["passed"] else "FAIL"
        lines.append(
            f"[{type_status}] {item['vehicle_type']} ({item['percentage']:g}%, "
            f"distribution='{item['distribution_id']}')"
        )
        for key in ("accel", "decel"):
            cmp = item[key]
            v = cmp["vtypes"]
            e = cmp["empirical"]
            metric_status = "PASS" if cmp["passed"] else "FAIL"
            lines.append(f"  {key} [{metric_status}]:")
            lines.append(
                f"    vTypes    (n={v['n']:>6}): "
                f"mean={v['mean']:.3f}, std={v['std']:.3f}, "
                f"median={v['median']:.3f}, IQR=[{v['q25']:.3f}, {v['q75']:.3f}], "
                f"range=[{v['min']:.3f}, {v['max']:.3f}]"
            )
            lines.append(
                f"    Empirical (n={e['n']:>6}): "
                f"mean={e['mean']:.3f}, std={e['std']:.3f}, "
                f"median={e['median']:.3f}, IQR=[{e['q25']:.3f}, {e['q75']:.3f}], "
                f"range=[{e['min']:.3f}, {e['max']:.3f}]"
            )
            lines.append(
                f"    Tests: KS D={cmp['ks_statistic']:.4f} (p={cmp['ks_pvalue']:.4g}), "
                f"CvM T={cmp['cvm_statistic']:.4f} (p={cmp['cvm_pvalue']:.4g}), "
                f"Wasserstein={cmp['wasserstein_distance']:.4f} m/s²"
            )
        lines.append("")

    mixture = report.get("mixture")
    if isinstance(mixture, dict):
        lines.append("Weighted fleet mixture (using vehicle_type_percentages):")
        for key in ("accel", "decel"):
            mix = mixture[key]
            lines.append(
                f"  {key}: vTypes mean={mix['vtypes_mean']:.3f}, "
                f"empirical mean={mix['empirical_mean']:.3f}, "
                f"weighted KS={mix['weighted_ks_statistic']:.4f}, "
                f"Wasserstein={mix['wasserstein_distance']:.4f} m/s²"
            )
        lines.append("")

    plots = report.get("plots") or []
    if plots:
        lines.append("Saved plots:")
        for plot_path in plots:
            lines.append(f"  - {plot_path}")
        lines.append("")

    verdict = "PASS" if report["passed"] else "FAIL"
    lines.append(f"Overall result: {verdict}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Check whether SUMO vType distributions match an empirical "
            ".parquet dataset for all types in vehicle_type_percentages"
        )
    )
    parser.add_argument("vtypes_xml", type=Path, help="Path to vtypes .add.xml file")
    parser.add_argument(
        "empirical_parquet",
        type=Path,
        help="Path to empirical .parquet file (e.g. pneuma_empirical.parquet)",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=DEFAULT_ALPHA,
        help=f"Significance level for KS and CvM tests (default: {DEFAULT_ALPHA})",
    )
    parser.add_argument(
        "--accel-threshold",
        type=float,
        default=DEFAULT_ACCEL_THRESHOLD,
        help=(
            "Deadband threshold (m/s²) to split accel_smooth into acceleration "
            f"(> threshold) and deceleration (< -threshold) (default: {DEFAULT_ACCEL_THRESHOLD})"
        ),
    )
    parser.add_argument(
        "--plot-dir",
        type=Path,
        default=None,
        help="Optional directory to save ECDF and density comparison SVG plots",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print results as JSON instead of a formatted report",
    )
    args = parser.parse_args()

    try:
        report = check_vtypes_distribution(
            args.vtypes_xml.resolve(),
            args.empirical_parquet.resolve(),
            alpha=args.alpha,
            accel_threshold=args.accel_threshold,
            plot_dir=args.plot_dir.resolve() if args.plot_dir is not None else None,
        )
    except (FileNotFoundError, ValueError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        raise SystemExit(2) from error

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_report(report))

    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
