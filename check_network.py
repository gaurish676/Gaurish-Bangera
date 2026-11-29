"""CLI entrypoint for the Ridgeline weather network quality checker."""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from checker.checks_cross_station import (
    check_pressure_step_offset,
    check_radiation_shield_bias,
    check_rain_clog_and_dump,
    check_unusual_real_winds,
    check_wind_scaling_shift,
)
from checker.checks_gps import check_gps_clock_shifts, check_gps_metadata
from checker.checks_single_station import (
    check_flatlines,
    check_nighttime_ghi,
    check_physical_bounds_and_rh,
    check_spikes,
)
from checker.checks_timestamps import align_and_check_timestamps
from checker.io_loader import load_data_pack
from checker.models import Flag, WeatherRow

CSV_HEADER = [
    "station_id",
    "channel",
    "start_utc",
    "end_utc",
    "issue",
    "action",
    "note",
]


def run_checks(pack_dir: Path) -> list[Flag]:
    """Run all quality-control checks against a data pack directory."""
    stations = load_data_pack(pack_dir)
    all_flags: list[Flag] = []
    aligned_map: dict[str, list[WeatherRow]] = {}
    aligned_by_sid: dict[str, dict[str, WeatherRow]] = {}

    # Stage 1: GPS metadata, clock offsets, and timestamp continuity
    for sid, st in sorted(stations.items()):
        all_flags.extend(check_gps_metadata(st))
        clock_flags, shifts = check_gps_clock_shifts(st)
        all_flags.extend(clock_flags)
        ts_flags, aligned = align_and_check_timestamps(st, shifts)
        all_flags.extend(ts_flags)
        aligned_map[sid] = aligned
        aligned_by_sid[sid] = {r.timestamp_utc: r for r in aligned}

    # Stage 2: Single-station physics, spikes, flatlines, nighttime GHI
    excluded_points: set[tuple[str, str, str]] = set()
    for sid, st in sorted(stations.items()):
        aligned = aligned_map[sid]
        spike_flags, spike_pts = check_spikes(st, aligned, aligned_by_sid)
        all_flags.extend(spike_flags)
        excluded_points.update(spike_pts)

        flat_flags, flat_pts = check_flatlines(st, aligned, aligned_by_sid)
        all_flags.extend(flat_flags)
        for ch, ts_str in flat_pts:
            excluded_points.add((sid, ch, ts_str))

        all_flags.extend(
            check_physical_bounds_and_rh(st, aligned, aligned_by_sid, spike_pts)
        )
        all_flags.extend(check_nighttime_ghi(st, aligned))

    # Stage 3: Cross-station offsets, scaling shifts, rain clogs, shield bias, and real events
    wind_fault_sids: set[str] = set()
    for sid, st in sorted(stations.items()):
        aligned = aligned_map[sid]
        all_flags.extend(
            check_pressure_step_offset(st, aligned, aligned_by_sid, excluded_points)
        )
        w_flags, has_wind_fault = check_wind_scaling_shift(
            st, aligned, aligned_by_sid, excluded_points
        )
        all_flags.extend(w_flags)
        if has_wind_fault:
            wind_fault_sids.add(sid)

        all_flags.extend(
            check_rain_clog_and_dump(st, aligned, aligned_by_sid, excluded_points)
        )
        all_flags.extend(
            check_radiation_shield_bias(st, aligned, aligned_by_sid, excluded_points)
        )

    all_flags.extend(
        check_unusual_real_winds(
            stations, aligned_map, aligned_by_sid, wind_fault_sids, excluded_points
        )
    )

    all_flags.sort(key=lambda f: (f.station_id, f.start_utc, f.channel, f.issue))
    return all_flags


def write_flags_csv(flags: list[Flag], output_path: Path) -> None:
    """Serialize flags to CSV with the required schema."""
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        for flag in flags:
            writer.writerow(flag.as_row())


def main(argv: list[str] | None = None) -> int:
    """Parse CLI args, run quality checks, and write flags.csv."""
    parser = argparse.ArgumentParser(
        description="Check a Ridgeline-format weather data pack and write flags.csv."
    )
    parser.add_argument(
        "pack_folder",
        type=Path,
        help="Path to the data pack directory containing stations.csv, data/, and gps/.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("flags.csv"),
        help="Output CSV path (default: flags.csv in current working directory).",
    )
    args = parser.parse_args(argv)

    flags = run_checks(args.pack_folder)
    write_flags_csv(flags, args.output)
    print(f"Wrote {len(flags)} flag(s) to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
