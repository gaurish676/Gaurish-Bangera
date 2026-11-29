"""Single-station physical bounds, rail spikes, flatlines, and nighttime GHI checks."""

from __future__ import annotations

import math
import statistics
from datetime import timedelta

from checker.models import Flag, StationData, TS_FORMAT, WeatherRow

PHYSICAL_BOUNDS: dict[str, tuple[float, float]] = {
    "temp_c": (-50.0, 60.0),
    "rh_pct": (0.0, 100.0),
    "pressure_hpa": (500.0, 1100.0),
    "wind_kmh": (0.0, 250.0),
    "wind_dir_deg": (0.0, 360.0),
    "rain_mm": (0.0, 100.0),
    "ghi_wm2": (0.0, 1400.0),
}

FLATLINE_EXCLUDED_CHANNELS = {"rain_mm", "ghi_wm2"}


def _peer_median(
    ts_str: str,
    channel: str,
    sid: str,
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
) -> float | None:
    """Compute median value of a channel across other stations at ts_str."""
    vals: list[float] = []
    for other_sid, row_map in aligned_by_sid.items():
        if other_sid == sid:
            continue
        row = row_map.get(ts_str)
        if row is None:
            continue
        val = row.values.get(channel, math.nan)
        if not math.isnan(val):
            vals.append(val)
    return statistics.median(vals) if len(vals) >= 2 else None


def check_spikes(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
) -> tuple[list[Flag], set[tuple[str, str, str]]]:
    """Detect isolated single-step sensor rail spikes (guarding boundary indices)."""
    sid = station.meta.station_id
    flags: list[Flag] = []
    flagged_points: set[tuple[str, str, str]] = set()
    n = len(aligned_rows)
    if n < 2:
        return flags, flagged_points

    for ch in ("temp_c", "pressure_hpa"):
        if ch not in station.channels:
            continue
        jump_thresh = 20.0 if ch == "temp_c" else 15.0
        neighbor_tol = 6.0 if ch == "temp_c" else 5.0
        peer_thresh = 15.0 if ch == "temp_c" else 12.0

        vals = [r.values.get(ch, math.nan) for r in aligned_rows]
        for i in range(n):
            v = vals[i]
            if math.isnan(v):
                continue

            ts_str = aligned_rows[i].timestamp_utc
            p_med = _peer_median(ts_str, ch, sid, aligned_by_sid)

            is_spike = False
            if i == 0:
                v_next = vals[1]
                if not math.isnan(v_next) and abs(v - v_next) > jump_thresh:
                    if p_med is not None and abs(v - p_med) > peer_thresh:
                        is_spike = True
            elif i == n - 1:
                v_prev = vals[n - 2]
                if not math.isnan(v_prev) and abs(v - v_prev) > jump_thresh:
                    if p_med is not None and abs(v - p_med) > peer_thresh:
                        is_spike = True
            else:
                v_prev = vals[i - 1]
                v_next = vals[i + 1]
                if (
                    not math.isnan(v_prev)
                    and not math.isnan(v_next)
                    and abs(v - v_prev) > jump_thresh
                    and abs(v - v_next) > jump_thresh
                    and abs(v_prev - v_next) < neighbor_tol
                ):
                    if p_med is None or abs(v - p_med) > peer_thresh:
                        is_spike = True

            if is_spike:
                peer_note = f", peer median {p_med:.1f}" if p_med is not None else ""
                flags.append(
                    Flag(
                        station_id=sid,
                        channel=ch,
                        start_utc=ts_str,
                        end_utc=ts_str,
                        issue="Sensor rail spike",
                        action="exclude",
                        note=(
                            f"Isolated {ch} reading of {v:.1f} diverges sharply from "
                            f"adjacent intervals{peer_note}; exclude sentinel fault value."
                        ),
                    )
                )
                flagged_points.add((sid, ch, ts_str))

    return flags, flagged_points


def check_flatlines(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
) -> tuple[list[Flag], set[tuple[str, str]]]:
    """Detect prolonged constant/stuck sensor readings."""
    sid = station.meta.station_id
    interval_min = max(1, station.meta.logger_interval_min)
    flags: list[Flag] = []
    flatline_windows: set[tuple[str, str]] = set()
    n = len(aligned_rows)
    if n == 0:
        return flags, flatline_windows

    for ch in station.channels:
        if ch in FLATLINE_EXCLUDED_CHANNELS:
            continue
        if ch in ("temp_c", "pressure_hpa"):
            min_run = max(18, round(180 / interval_min))
        else:
            min_run = max(36, round(360 / interval_min))

        run_start = 0
        for i in range(1, n + 1):
            same = (
                i < n
                and not math.isnan(aligned_rows[i].values.get(ch, math.nan))
                and aligned_rows[i].values.get(ch) == aligned_rows[run_start].values.get(ch)
                and (aligned_rows[i].ts - aligned_rows[i - 1].ts).total_seconds() / 60.0 <= interval_min * 1.5
            )
            if not same:
                run_len = i - run_start
                val = aligned_rows[run_start].values.get(ch, math.nan)
                if run_len >= min_run and not math.isnan(val):
                    accept = True
                    if ch == "rh_pct":
                        temps = [
                            aligned_rows[k].values.get("temp_c", math.nan)
                            for k in range(run_start, i)
                            if not math.isnan(aligned_rows[k].values.get("temp_c", math.nan))
                        ]
                        if len(temps) >= 2 and (max(temps) - min(temps)) <= 2.0:
                            accept = False
                    elif ch == "wind_kmh" and val == 0.0:
                        peer_winds = [
                            pm
                            for k in range(run_start, i)
                            if (pm := _peer_median(aligned_rows[k].timestamp_utc, "wind_kmh", sid, aligned_by_sid)) is not None
                        ]
                        if peer_winds and statistics.median(peer_winds) < 5.0:
                            accept = False
                    elif ch == "wind_dir_deg":
                        winds = [
                            aligned_rows[k].values.get("wind_kmh", math.nan)
                            for k in range(run_start, i)
                            if not math.isnan(aligned_rows[k].values.get("wind_kmh", math.nan))
                        ]
                        if winds and statistics.median(winds) < 2.0:
                            accept = False

                    if accept:
                        hours = run_len * interval_min / 60.0
                        flags.append(
                            Flag(
                                station_id=sid,
                                channel=ch,
                                start_utc=aligned_rows[run_start].timestamp_utc,
                                end_utc=aligned_rows[i - 1].timestamp_utc,
                                issue="Frozen sensor flatline",
                                action="exclude",
                                note=(
                                    f"{ch} remained stuck at exactly {val:.1f} for {run_len} "
                                    f"consecutive intervals ({hours:.1f} hours); exclude flatlined window."
                                ),
                            )
                        )
                        for k in range(run_start, i):
                            flatline_windows.add((ch, aligned_rows[k].timestamp_utc))
                run_start = i

    return flags, flatline_windows


def check_physical_bounds_and_rh(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    skip_points: set[tuple[str, str, str]],
) -> list[Flag]:
    """Detect out-of-bounds values and saturated RH>100% regimes."""
    sid = station.meta.station_id
    flags: list[Flag] = []
    n = len(aligned_rows)
    if n == 0:
        return flags

    # 1. Smart grouping for rh_pct > 100 or < 0 (e.g. wetted/saturated sensor plateau)
    rh_handled: set[int] = set()
    if "rh_pct" in station.channels:
        rh_vals = [r.values.get("rh_pct", math.nan) for r in aligned_rows]
        i = 0
        while i < n:
            val = rh_vals[i]
            if math.isnan(val) or (0.0 <= val <= 100.0):
                i += 1
                continue

            # Expand across contiguous >100% or >=99% saturated plateau
            start = i
            while start > 0:
                prev_v = rh_vals[start - 1]
                if math.isnan(prev_v) or prev_v < 99.0:
                    break
                start -= 1

            end = i
            while end + 1 < n:
                next_v = rh_vals[end + 1]
                if math.isnan(next_v) or next_v < 99.0:
                    break
                end += 1

            seg_vals = [rh_vals[k] for k in range(start, end + 1) if not math.isnan(rh_vals[k])]
            over_100 = sum(1 for v in seg_vals if v > 100.0 or v < 0.0)
            for k in range(start, end + 1):
                rh_handled.add(k)

            flags.append(
                Flag(
                    station_id=sid,
                    channel="rh_pct",
                    start_utc=aligned_rows[start].timestamp_utc,
                    end_utc=aligned_rows[end].timestamp_utc,
                    issue="Saturated out-of-range humidity",
                    action="exclude",
                    note=(
                        f"rh_pct stayed in {min(seg_vals):.1f}%–{max(seg_vals):.1f}% across "
                        f"{end - start + 1} intervals ({over_100} exceeding 100% max); exclude sensor fault."
                    ),
                )
            )
            i = end + 1

    # 2. Generic physical bounds on remaining channels
    for ch in station.channels:
        if ch not in PHYSICAL_BOUNDS:
            continue
        lo, hi = PHYSICAL_BOUNDS[ch]
        bad_indices: list[int] = []
        for idx, row in enumerate(aligned_rows):
            if ch == "rh_pct" and idx in rh_handled:
                continue
            if (sid, ch, row.timestamp_utc) in skip_points:
                continue
            val = row.values.get(ch, math.nan)
            if math.isnan(val) or val < lo or val > hi:
                bad_indices.append(idx)

        if not bad_indices:
            continue
        run_start = bad_indices[0]
        prev_idx = bad_indices[0]
        for idx in bad_indices[1:] + [-1]:
            if idx != prev_idx + 1:
                vals = [aligned_rows[k].values.get(ch, math.nan) for k in range(run_start, prev_idx + 1)]
                flags.append(
                    Flag(
                        station_id=sid,
                        channel=ch,
                        start_utc=aligned_rows[run_start].timestamp_utc,
                        end_utc=aligned_rows[prev_idx].timestamp_utc,
                        issue=f"Out-of-bounds {ch}",
                        action="exclude",
                        note=(
                            f"{ch} breached physical limits [{lo:g}, {hi:g}] across "
                            f"{prev_idx - run_start + 1} interval(s) (sample {vals[0]:.2f}); exclude."
                        ),
                    )
                )
                run_start = idx
            prev_idx = idx

    return flags


def check_nighttime_ghi(
    station: StationData,
    aligned_rows: list[WeatherRow],
) -> list[Flag]:
    """Flag unexplained elevated solar irradiance during astronomical night."""
    if "ghi_wm2" not in station.channels or not aligned_rows:
        return []

    sid = station.meta.station_id
    solar_noon_utc = (12.0 - station.meta.lon / 15.0) % 24.0
    night_bad: list[int] = []

    for idx, row in enumerate(aligned_rows):
        ghi = row.values.get("ghi_wm2", math.nan)
        if math.isnan(ghi) or ghi <= 20.0:
            continue
        hr = row.ts.hour + row.ts.minute / 60.0
        delta_hr = abs(hr - solar_noon_utc)
        delta_hr = min(delta_hr, 24.0 - delta_hr)
        if delta_hr > 7.5:
            night_bad.append(idx)

    if len(night_bad) < 3:
        return []

    flags: list[Flag] = []
    run_start = night_bad[0]
    prev_idx = night_bad[0]
    run_indices = [night_bad[0]]
    for idx in night_bad[1:] + [-1]:
        if idx != -1 and (aligned_rows[idx].ts - aligned_rows[prev_idx].ts) <= timedelta(hours=18):
            run_indices.append(idx)
            prev_idx = idx
            continue
        if len(run_indices) >= 3:
            peak = max(aligned_rows[k].values["ghi_wm2"] for k in run_indices)
            flags.append(
                Flag(
                    station_id=sid,
                    channel="ghi_wm2",
                    start_utc=aligned_rows[run_start].timestamp_utc,
                    end_utc=aligned_rows[prev_idx].timestamp_utc,
                    issue="Non-zero nighttime irradiance",
                    action="exclude",
                    note=(
                        f"{len(run_indices)} readings exceeded 20 W/m2 (up to {peak:.0f} W/m2) "
                        "during astronomical night without an active GPS clock offset."
                    ),
                )
            )
        if idx != -1:
            run_start = idx
            prev_idx = idx
            run_indices = [idx]

    return flags
