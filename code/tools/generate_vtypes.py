"""Standalone tool for generating SUMO human-driver vehicle type distributions."""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd


REQUIRED_COLUMNS = {
    "type",
    "accel_smooth",
}
DEFAULT_NUM_VTYPES = 50
DEFAULT_ACCEL_THRESHOLD = 0.1
MINIMUM_SUMO_VALUE = 0.01
VEHICLE_LENGTH = "4.5"
MINIMUM_GAP = "2.5"
REACTION_TIME = "1.2"
KRAUSS_SIGMA = "0.5"


def _sample_empirical(
    empirical_values: np.ndarray,
    num_vtypes: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Draw a stratified inverse-CDF sample preserving the empirical distribution."""
    quantiles = (np.arange(num_vtypes) + rng.random(num_vtypes)) / num_vtypes
    samples = np.quantile(empirical_values, quantiles)
    samples = np.clip(samples, MINIMUM_SUMO_VALUE, None)
    return rng.permutation(samples)


def generate_vtypes(
    input_file: Path,
    output_file: Path,
    vehicle_type_percentages: dict[str, float],
    seed: int = 42,
    accel_threshold: float = DEFAULT_ACCEL_THRESHOLD,
    num_vtypes: int = DEFAULT_NUM_VTYPES,
) -> None:
    """Create SUMO vehicle type distributions sampled from an empirical parquet file."""
    if seed < 0:
        raise ValueError("seed must be non-negative")
    if accel_threshold < 0.0:
        raise ValueError("accel_threshold must be non-negative")
    if num_vtypes <= 0:
        raise ValueError("num_vtypes must be positive")
    if not vehicle_type_percentages or not math.isclose(
        sum(vehicle_type_percentages.values()), 100.0
    ):
        raise ValueError("vehicle_type_percentages must sum to 100")
    if any(percentage <= 0 for percentage in vehicle_type_percentages.values()):
        raise ValueError("vehicle_type_percentages must contain positive values")

    dataframe = pd.read_parquet(input_file)
    missing_columns = REQUIRED_COLUMNS - set(dataframe.columns)
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise ValueError(f"Parquet file is missing required columns: {missing}")

    rng = np.random.default_rng(seed)
    root = ET.Element("additional")
    input_parquet_text = str(input_file.resolve())
    try:
        input_parquet_text = str(input_file.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        pass
    percentage_text = ", ".join(
        f"{vehicle_type}={percentage:g}"
        for vehicle_type, percentage in vehicle_type_percentages.items()
    )
    root.append(
        ET.Comment(
            f"generated_by=generate_vtypes.py; "
            f"seed={seed}; "
            f"num_vtypes={num_vtypes}; "
            f"input_parquet={input_parquet_text}; "
            f"accel_threshold={accel_threshold:g}; "
            f"vehicle_type_percentages={percentage_text}"
        )
    )
    for vehicle_type in vehicle_type_percentages:
        type_accel = dataframe.loc[
            dataframe["type"].eq(vehicle_type), "accel_smooth"
        ].dropna()
        if type_accel.empty:
            raise ValueError(
                f"Parquet contains no rows with type == '{vehicle_type}'"
            )

        try:
            numeric_accel = type_accel.to_numpy(dtype=float)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"{vehicle_type} rows contain non-numeric values in 'accel_smooth'"
            ) from error

        finite_accel = numeric_accel[np.isfinite(numeric_accel)]
        empirical_accel = finite_accel[finite_accel > accel_threshold]
        empirical_decel = np.abs(finite_accel[finite_accel < -accel_threshold])

        if empirical_accel.size == 0:
            raise ValueError(
                f"Parquet has no acceleration samples (> {accel_threshold:g}) "
                f"for type '{vehicle_type}'"
            )
        if empirical_decel.size == 0:
            raise ValueError(
                f"Parquet has no deceleration samples (< -{accel_threshold:g}) "
                f"for type '{vehicle_type}'"
            )

        accel_samples = _sample_empirical(empirical_accel, num_vtypes, rng)
        decel_samples = _sample_empirical(empirical_decel, num_vtypes, rng)

        distribution_id = f"hdv_{vehicle_type.lower().replace(' ', '_')}"
        distribution = ET.SubElement(
            root, "vTypeDistribution", {"id": distribution_id}
        )
        for index, (accel, decel) in enumerate(zip(accel_samples, decel_samples)):
            ET.SubElement(
                distribution,
                "vType",
                {
                    "id": f"{distribution_id}_{index}",
                    "accel": f"{accel:.2f}",
                    "decel": f"{decel:.2f}",
                    "length": VEHICLE_LENGTH,
                    "minGap": MINIMUM_GAP,
                    "tau": REACTION_TIME,
                    "sigma": KRAUSS_SIGMA,
                },
            )

    tree = ET.ElementTree(root)
    ET.indent(tree, space="    ")

    output_file.parent.mkdir(parents=True, exist_ok=True)
    tree.write(output_file, encoding="utf-8", xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Generate SUMO human-driver vehicle type distributions from an "
            "empirical .parquet dataset"
        )
    )
    parser.add_argument("input_parquet", type=Path)
    parser.add_argument("output_xml", type=Path)
    parser.add_argument(
        "--vehicle-type",
        action="append",
        default=[],
        metavar="TYPE=PERCENTAGE",
        help="Vehicle type and percentage; repeat for each type",
    )
    parser.add_argument("--seed", type=int, default=42)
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
        "--num-vtypes",
        "--samples",
        dest="num_vtypes",
        type=int,
        default=DEFAULT_NUM_VTYPES,
        help=f"Number of vType samples per distribution (default: {DEFAULT_NUM_VTYPES})",
    )
    args = parser.parse_args()

    if not args.vehicle_type:
        parser.error("at least one --vehicle-type TYPE=PERCENTAGE is required")

    input_parquet = args.input_parquet.resolve()
    output_xml = args.output_xml.resolve()
    percentages: dict[str, float] = {}
    for item in args.vehicle_type:
        if "=" not in item:
            parser.error(f"invalid vehicle type percentage: {item}")
        vehicle_type, percentage = item.rsplit("=", 1)
        if not vehicle_type:
            parser.error(f"invalid vehicle type percentage: {item}")
        try:
            percentages[vehicle_type] = float(percentage)
        except ValueError:
            parser.error(f"invalid vehicle type percentage: {item}")

    generate_vtypes(
        input_parquet,
        output_xml,
        percentages,
        seed=args.seed,
        accel_threshold=args.accel_threshold,
        num_vtypes=args.num_vtypes,
    )


if __name__ == "__main__":
    main()
