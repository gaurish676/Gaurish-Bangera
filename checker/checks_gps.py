"""GPS metadata coordinate and logger-clock offset checks."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

from checker.models import Flag, GpsFix, StationData, TS_FORMAT


@dataclass(frozen=True)
class ClockShiftSegment:
    """Detected logger clock offset applied to a contiguous slice of CSV rows."""

    start_row_idx: int
    end_row_idx: int
    correction_min: int


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 coordinates."""
    r_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r_km * math.asin(math.sqrt(a))


def check_gps_metadata(station: StationData) -> list[Flag]:
    """Verify station metadata coordinates and overall GPS receiver health."""
    if not station.gps_fixes or not station.rows:
        return []

    sid = station.meta.station_id
    start_utc = station.rows[0].timestamp_utc
    end_utc = station.rows[-1].timestamp_utc
    flags: list[Flag] = []

    total = len(station.gps_fixes)
    bad_cs = sum(1 for fix in station.gps_fixes if not fix.checksum_ok)
    valid_coords = [
        (fix.lat, fix.lon)
        for fix in station.gps_fixes
        if fix.valid and fix.lat is not None and fix.lon is not None
    ]

    if not valid_coords:
        flags.append(
            Flag(
                station_id=sid,
                channel="metadata",
                start_utc=start_utc,
                end_utc=end_utc,
                issue="No valid GPS fixes",
                action="exclude",
                note=(
                    f"None of the {total} NMEA records provided a valid position fix; "
                    "station coordinates and clock cannot be verified."
                ),
            )
        )
        return flags

    if bad_cs / total > 0.10:
        flags.append(
            Flag(
                station_id=sid,
                channel="metadata",
                start_utc=start_utc,
                end_utc=end_utc,
                issue="High NMEA checksum failure rate",
                action="exclude",
                note=(
                    f"{bad_cs} of {total} NMEA sentences ({bad_cs / total:.1%}) failed "
                    "checksum verification, indicating degraded GPS serial link."
                ),
            )
        )

    med_lat = statistics.median(lat for lat, _ in valid_coords)
    med_lon = statistics.median(lon for _, lon in valid_coords)
    dist_km = haversine_km(station.meta.lat, station.meta.lon, med_lat, med_lon)
    if dist_km > 1.0:
        flags.append(
            Flag(
                station_id=sid,
                channel="metadata",
                start_utc=start_utc,
                end_utc=end_utc,
                issue="Wrong coordinates in stations.csv",
                action="correct",
                note=(
                    f"Replace stations.csv coordinates ({station.meta.lat:.4f}, "
                    f"{station.meta.lon:.4f}) with median valid GPS fix "
                    f"({med_lat:.4f}, {med_lon:.4f}), correcting a {dist_km:.1f} km error."
                ),
            )
        )

    return flags


def _find_gps_offset_runs(fixes: list[GpsFix]) -> list[tuple[datetime, datetime, int, bool, bool]]:
    """Return contiguous runs of non-zero logger-vs-GPS clock offsets.

    Each tuple is (start_logger_ts, end_logger_ts, correction_min, starts_at_first_fix, ends_at_last_fix).
    """
    timed: list[tuple[datetime, int]] = []
    for fix in fixes:
        if fix.checksum_ok and fix.gps_utc is not None:
            diff_min = round((fix.logger_ts - fix.gps_utc).total_seconds() / 60.0)
            timed.append((fix.logger_ts, diff_min))

    if not timed:
        return []

    runs: list[tuple[datetime, datetime, int, bool, bool]] = []
    i = 0
    while i < len(timed):
        if abs(timed[i][1]) < 2:
            i += 1
            continue
        anchor = timed[i][1]
        j = i + 1
        while j < len(timed) and abs(timed[j][1] - anchor) <= 2:
            j += 1
        if j - i >= 3:
            med_offset = round(statistics.median(timed[k][1] for k in range(i, j)))
            correction_min = -med_offset
            runs.append(
                (
                    timed[i][0],
                    timed[j - 1][0],
                    correction_min,
                    i == 0,
                    j == len(timed),
                )
            )
        i = j
    return runs


def _find_csv_time_jump(
    station: StationData,
    target_ts: datetime,
    expected_correction_min: int,
) -> int | None:
    """Locate a CSV timestamp discontinuity matching a GPS clock shift near target_ts."""
    interval_min = station.meta.logger_interval_min
    rows = station.rows
    best_idx: int | None = None
    best_dist = float("inf")

    for i in range(1, len(rows)):
        dt_min = (rows[i].ts - rows[i - 1].ts).total_seconds() / 60.0
        if dt_min == interval_min:
            continue
        # Backward jump when correction is positive (clock jumped back)
        # or forward jump when correction is negative (clock jumped ahead).
        matches_direction = (expected_correction_min > 0 and dt_min <= 0) or (
            expected_correction_min < 0 and dt_min >= 2 * interval_min
        )
        if not matches_direction:
            continue
        dist = abs((rows[i].ts - target_ts).total_seconds())
        if dist <= 7200 and dist < best_dist:
            best_dist = dist
            best_idx = i

    return best_idx


def check_gps_clock_shifts(
    station: StationData,
) -> tuple[list[Flag], list[ClockShiftSegment]]:
    """Detect logger clock offsets against GPS UTC and pinpoint affected CSV rows."""
    if not station.rows or not station.gps_fixes:
        return [], []

    runs = _find_gps_offset_runs(station.gps_fixes)
    if not runs:
        return [], []

    sid = station.meta.station_id
    rows = station.rows
    flags: list[Flag] = []
    segments: list[ClockShiftSegment] = []

    for gps_start, gps_end, corr_min, at_start, at_end in runs:
        jump_idx = None if at_start else _find_csv_time_jump(station, gps_start, corr_min)

        if at_start:
            start_idx = 0
        elif jump_idx is not None:
            start_idx = jump_idx
        else:
            start_idx = next(
                (i for i, r in enumerate(rows) if r.ts >= gps_start - timedelta(hours=1)),
                0,
            )

        if at_end:
            end_idx = len(rows) - 1
        else:
            candidates = [i for i, r in enumerate(rows) if i >= start_idx and r.ts <= gps_end + timedelta(hours=1)]
            end_idx = candidates[-1] if candidates else len(rows) - 1

        segments.append(
            ClockShiftSegment(
                start_row_idx=start_idx,
                end_row_idx=end_idx,
                correction_min=corr_min,
            )
        )

        sign = "+" if corr_min > 0 else ""
        if abs(corr_min) % 60 == 0:
            shift_desc = f"{sign}{corr_min // 60} hours"
        else:
            shift_desc = f"{sign}{corr_min} minutes"

        if jump_idx is not None:
            direction = "backward" if (rows[jump_idx].ts - rows[jump_idx - 1].ts).total_seconds() <= 0 else "forward"
            note = (
                f"GPS $GPRMC shows logger clock offset by {-corr_min // 60:+d}h ({-corr_min} min) "
                f"after a {direction} clock jump at {rows[start_idx].timestamp_utc} (row {start_idx}); "
                f"shift timestamps by {shift_desc} ONLY from the clock jump onward, preserving earlier valid rows."
            )
        elif at_start:
            note = (
                f"GPS $GPRMC shows logger clock offset from the start of the file; "
                f"shift timestamps in this range by {shift_desc} to restore UTC."
            )
        else:
            note = (
                f"GPS $GPRMC shows logger clock offset during {gps_start.strftime(TS_FORMAT)}–"
                f"{gps_end.strftime(TS_FORMAT)}; shift timestamps in this range by {shift_desc} to restore UTC."
            )

        flags.append(
            Flag(
                station_id=sid,
                channel="all",
                start_utc=rows[start_idx].timestamp_utc,
                end_utc=rows[end_idx].timestamp_utc,
                issue="Logger clock offset from UTC",
                action="correct",
                note=note,
            )
        )

    return flags, segments
