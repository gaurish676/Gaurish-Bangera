"""Timestamp continuity, duplicate-block detection, and in-memory alignment."""

from __future__ import annotations

from datetime import timedelta

from checker.checks_gps import ClockShiftSegment
from checker.models import Flag, StationData, TS_FORMAT, WeatherRow


def _apply_clock_shifts(
    rows: list[WeatherRow],
    shifts: list[ClockShiftSegment],
) -> list[WeatherRow]:
    """Return rows with detected GPS clock shifts applied in-memory."""
    if not shifts:
        return list(rows)

    adjusted: list[WeatherRow] = []
    for row in rows:
        corr_min = 0
        for seg in shifts:
            if seg.start_row_idx <= row.row_index <= seg.end_row_idx:
                corr_min = seg.correction_min
                break
        if corr_min != 0:
            new_ts = row.ts + timedelta(minutes=corr_min)
            adjusted.append(
                WeatherRow(
                    row_index=row.row_index,
                    timestamp_utc=new_ts.strftime(TS_FORMAT),
                    ts=new_ts,
                    values=row.values,
                )
            )
        else:
            adjusted.append(row)
    return adjusted


def align_and_check_timestamps(
    station: StationData,
    shifts: list[ClockShiftSegment],
) -> tuple[list[Flag], list[WeatherRow]]:
    """Detect non-clock-shift duplicate rows and missing outages; return clean sorted rows."""
    sid = station.meta.station_id
    interval_min = station.meta.logger_interval_min
    shifted = _apply_clock_shifts(station.rows, shifts)

    seen_ts: set[str] = set()
    unique_rows: list[WeatherRow] = []
    dup_rows: list[WeatherRow] = []

    for row in shifted:
        if row.timestamp_utc in seen_ts:
            dup_rows.append(row)
        else:
            seen_ts.add(row.timestamp_utc)
            unique_rows.append(row)

    flags: list[Flag] = []

    # Group contiguous duplicate blocks in file order
    if dup_rows:
        run_start = 0
        for i in range(1, len(dup_rows) + 1):
            contiguous = (
                i < len(dup_rows)
                and dup_rows[i].row_index == dup_rows[i - 1].row_index + 1
                and (dup_rows[i].ts - dup_rows[i - 1].ts).total_seconds() / 60.0 == interval_min
            )
            if not contiguous:
                seg = dup_rows[run_start:i]
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="all",
                        start_utc=seg[0].timestamp_utc,
                        end_utc=seg[-1].timestamp_utc,
                        issue="Duplicate day rows appended",
                        action="correct",
                        note=(
                            f"Deduplicate by keeping the first chronological occurrence of each "
                            f"timestamp_utc and dropping the {len(seg)} trailing duplicate rows "
                            f"(rows {seg[0].row_index}–{seg[-1].row_index})."
                        ),
                    )
                )
                run_start = i

    aligned = sorted(unique_rows, key=lambda r: r.ts)

    for i in range(1, len(aligned)):
        dt_min = (aligned[i].ts - aligned[i - 1].ts).total_seconds() / 60.0
        if dt_min >= 3 * interval_min:
            n_missing = round(dt_min / interval_min) - 1
            gap_start = aligned[i - 1].ts + timedelta(minutes=interval_min)
            gap_end = aligned[i].ts - timedelta(minutes=interval_min)
            hours = n_missing * interval_min / 60.0
            flags.append(
                Flag(
                    station_id=sid,
                    channel="all",
                    start_utc=gap_start.strftime(TS_FORMAT),
                    end_utc=gap_end.strftime(TS_FORMAT),
                    issue="Missing data outage",
                    action="exclude",
                    note=(
                        f"No logger or GPS records across {n_missing} missing {interval_min}-min "
                        f"intervals ({hours:.1f} hours); mark outage window as unavailable."
                    ),
                )
            )

    return flags, aligned
