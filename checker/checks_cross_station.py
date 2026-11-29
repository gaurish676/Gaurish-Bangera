"""Cross-station comparison checks for pressure, wind, rain, and shield heating."""

from __future__ import annotations

import math
import statistics
from datetime import timedelta

from checker.models import Flag, StationData, TS_FORMAT, WeatherRow


def _mad(vals: list[float]) -> float:
    """Scaled median absolute deviation (Gaussian-consistent)."""
    if len(vals) < 3:
        return 0.0
    med = statistics.median(vals)
    return 1.4826 * statistics.median(abs(v - med) for v in vals)


def _peer_values(
    ts_str: str,
    channel: str,
    sid: str,
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    excluded_points: set[tuple[str, str, str]],
) -> list[float]:
    """Collect valid peer values at ts_str excluding known faulted points."""
    vals: list[float] = []
    for other_sid, row_map in aligned_by_sid.items():
        if other_sid == sid:
            continue
        if (other_sid, channel, ts_str) in excluded_points:
            continue
        row = row_map.get(ts_str)
        if row is None:
            continue
        val = row.values.get(channel, math.nan)
        if not math.isnan(val):
            vals.append(val)
    return vals


def check_pressure_step_offset(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    excluded_points: set[tuple[str, str, str]],
) -> list[Flag]:
    """Detect sustained barometric step offsets using station-centered peer anomalies."""
    if "pressure_hpa" not in station.channels:
        return []

    sid = station.meta.station_id
    interval_min = max(1, station.meta.logger_interval_min)
    min_side = max(72, round(720 / interval_min))

    # Center each station by its median pressure so elevation differences cannot shift peer medians
    station_baselines: dict[str, float] = {}
    for osid, row_map in aligned_by_sid.items():
        pvals = [
            r.values.get("pressure_hpa", math.nan)
            for ts_s, r in row_map.items()
            if (osid, "pressure_hpa", ts_s) not in excluded_points
            and not math.isnan(r.values.get("pressure_hpa", math.nan))
        ]
        if pvals:
            station_baselines[osid] = statistics.median(pvals)

    if sid not in station_baselines:
        return []
    own_base = station_baselines[sid]

    series: list[tuple[WeatherRow, float]] = []
    for row in aligned_rows:
        ts_str = row.timestamp_utc
        if (sid, "pressure_hpa", ts_str) in excluded_points:
            continue
        p = row.values.get("pressure_hpa", math.nan)
        if math.isnan(p):
            continue
        peer_anoms: list[float] = []
        for osid, row_map in aligned_by_sid.items():
            if osid == sid or osid not in station_baselines:
                continue
            if (osid, "pressure_hpa", ts_str) in excluded_points:
                continue
            orow = row_map.get(ts_str)
            if orow is None:
                continue
            op = orow.values.get("pressure_hpa", math.nan)
            if not math.isnan(op):
                peer_anoms.append(op - station_baselines[osid])
        if len(peer_anoms) >= 3:
            series.append((row, (p - own_base) - statistics.median(peer_anoms)))

    n = len(series)
    if n < 2 * min_side:
        return []

    # O(N) prefix sums to find best split quickly, then verify with robust MAD
    resids = [r for _, r in series]
    pref_sum = [0.0] * (n + 1)
    pref_sq = [0.0] * (n + 1)
    for i, val in enumerate(resids):
        pref_sum[i + 1] = pref_sum[i] + val
        pref_sq[i + 1] = pref_sq[i] + val * val

    best_snr = 0.0
    best_idx = -1
    for k in range(min_side, n - min_side + 1):
        m_pre = pref_sum[k] / k
        m_post = (pref_sum[n] - pref_sum[k]) / (n - k)
        delta = m_post - m_pre
        if abs(delta) < 2.5:
            continue
        var_pre = max(0.0, pref_sq[k] / k - m_pre * m_pre)
        var_post = max(0.0, (pref_sq[n] - pref_sq[k]) / (n - k) - m_post * m_post)
        scale = max(math.sqrt(var_pre), math.sqrt(var_post), 0.5)
        snr = abs(delta) / scale
        if snr >= 4.0 and snr > best_snr:
            best_snr = snr
            best_idx = k

    if best_idx < 0:
        return []

    pre = resids[:best_idx]
    post = resids[best_idx:]
    med_pre = statistics.median(pre)
    med_post = statistics.median(post)
    delta = med_post - med_pre
    mad_scale = max(_mad(pre), _mad(post), 0.5)
    if abs(delta) < 2.5 or (abs(delta) / mad_scale) < 4.0:
        return []

    # Refine exact changepoint within +/-36 intervals of coarse split
    lo = max(1, best_idx - 36)
    hi = min(n - 6, best_idx + 36)
    exact_idx = best_idx
    for k in range(lo, hi + 1):
        ahead = resids[k : k + 6]
        if (
            abs(resids[k] - med_pre) > 0.5 * abs(delta)
            and all(abs(x - med_post) < abs(x - med_pre) for x in ahead)
        ):
            exact_idx = k
            break

    pre_mean = statistics.mean(resids[:exact_idx])
    post_mean = statistics.mean(resids[exact_idx:])
    exact_delta = post_mean - pre_mean
    sign_op = "Subtract" if exact_delta > 0 else "Add"

    return [
        Flag(
            station_id=sid,
            channel="pressure_hpa",
            start_utc=series[exact_idx][0].timestamp_utc,
            end_utc=aligned_rows[-1].timestamp_utc,
            issue="Uncalibrated barometer step offset",
            action="correct",
            note=(
                f"Pressure residual vs. centered peers shifted by {exact_delta:+.2f} hPa at "
                f"{series[exact_idx][0].timestamp_utc}; {sign_op.lower()} "
                f"{abs(exact_delta):.2f} hPa from this timestamp onward."
            ),
        )
    ]


def check_wind_scaling_shift(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    excluded_points: set[tuple[str, str, str]],
) -> tuple[list[Flag], bool]:
    """Detect sustained multiplicative wind-speed calibration shifts (e.g., m/s vs km/h)."""
    if "wind_kmh" not in station.channels:
        return [], False

    sid = station.meta.station_id
    windy_pts: list[tuple[int, WeatherRow, float, float]] = []
    all_pairs: list[tuple[WeatherRow, float, float]] = []

    for row in aligned_rows:
        if (sid, "wind_kmh", row.timestamp_utc) in excluded_points:
            continue
        w = row.values.get("wind_kmh", math.nan)
        peers = _peer_values(row.timestamp_utc, "wind_kmh", sid, aligned_by_sid, excluded_points)
        if math.isnan(w) or len(peers) < 3:
            continue
        p_med = statistics.median(peers)
        all_pairs.append((row, w, p_med))
        if p_med >= 5.0:
            windy_pts.append((len(all_pairs) - 1, row, w, p_med))

    min_windy = max(144, len(windy_pts) // 8)
    if len(windy_pts) < 2 * min_windy:
        return [], False

    # O(N) prefix sums over windy samples
    nw = len(windy_pts)
    pref_w = [0.0] * (nw + 1)
    pref_m = [0.0] * (nw + 1)
    for i, (_, _, w, m) in enumerate(windy_pts):
        pref_w[i + 1] = pref_w[i] + w
        pref_m[i + 1] = pref_m[i] + m

    best_ratio_change = 0.0
    best_w_idx = -1
    best_r_pre = 1.0
    best_r_post = 1.0

    for wi in range(min_windy, nw - min_windy + 1, 4):
        r_pre = pref_w[wi] / max(pref_m[wi], 1e-6)
        r_post = (pref_w[nw] - pref_w[wi]) / max(pref_m[nw] - pref_m[wi], 1e-6)
        tail_start = wi + max(24, (nw - wi) // 2)
        r_tail = (pref_w[nw] - pref_w[tail_start]) / max(pref_m[nw] - pref_m[tail_start], 1e-6)

        if r_pre <= 0.05 or r_post <= 0.05:
            continue
        fold = max(r_pre / r_post, r_post / r_pre)
        tail_consistent = (r_pre > r_post and r_tail < 0.65 * r_pre) or (
            r_post > r_pre and r_tail > 1.5 * r_pre
        )
        if fold >= 2.0 and tail_consistent and fold > best_ratio_change:
            best_ratio_change = fold
            best_w_idx = wi
            best_r_pre = r_pre
            best_r_post = r_post

    if best_w_idx < 0:
        return [], False

    # O(N) log-ratio CUSUM refinement around coarse split
    approx_pair_idx = windy_pts[best_w_idx][0]
    lo = max(1, approx_pair_idx - 108)
    hi = min(len(all_pairs) - 1, approx_pair_idx + 108)
    direction = 1.0 if best_r_pre > best_r_post else -1.0
    mid_log = 0.5 * (math.log(max(best_r_pre, 0.05)) + math.log(max(best_r_post, 0.05)))

    cusum = 0.0
    best_cusum = -1e18
    exact_pair_idx = approx_pair_idx
    for k in range(lo, hi + 1):
        _, w, m = all_pairs[k]
        cusum += (math.log((w + 0.5) / (m + 0.5)) - mid_log) * direction
        if cusum > best_cusum:
            best_cusum = cusum
            exact_pair_idx = k + 1 if k + 1 < len(all_pairs) else k

    split_ts = all_pairs[exact_pair_idx][0].ts
    pre_w = [x for x in windy_pts if x[1].ts < split_ts]
    post_w = [x for x in windy_pts if x[1].ts >= split_ts]
    r_pre = sum(x[2] for x in pre_w) / max(sum(x[3] for x in pre_w), 1e-6)
    r_post = sum(x[2] for x in post_w) / max(sum(x[3] for x in post_w), 1e-6)
    factor = r_pre / max(r_post, 1e-6)

    if 3.06 <= factor <= 4.14:
        corr_note = (
            f"Multiply wind_kmh by 3.6 from {split_ts.strftime(TS_FORMAT)} onward "
            f"(sensor ratio vs. peers dropped from {r_pre:.2f} to {r_post:.2f}, "
            f"consistent with m/s logged as km/h)."
        )
    else:
        corr_note = (
            f"Multiply wind_kmh by {factor:.2f} from {split_ts.strftime(TS_FORMAT)} onward "
            f"(sensor ratio vs. peers shifted from {r_pre:.2f} to {r_post:.2f})."
        )

    return [
        Flag(
            station_id=sid,
            channel="wind_kmh",
            start_utc=split_ts.strftime(TS_FORMAT),
            end_utc=aligned_rows[-1].timestamp_utc,
            issue="Wind sensor scaling shift",
            action="correct",
            note=corr_note,
        )
    ], True


def check_rain_clog_and_dump(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    excluded_points: set[tuple[str, str, str]],
) -> list[Flag]:
    """Detect clogged rain funnels during storms and artificial cleanout dumps."""
    if "rain_mm" not in station.channels or not aligned_rows:
        return []

    sid = station.meta.station_id
    flags: list[Flag] = []
    n = len(aligned_rows)

    # 1. Artificial cleanout dump spikes (isolated multi-mm bursts when peers are dry)
    dump_indices: list[int] = []
    for idx, row in enumerate(aligned_rows):
        rain = row.values.get("rain_mm", math.nan)
        if math.isnan(rain) or rain < 5.0:
            continue
        dry_peers = 0
        active_peers = 0
        for other_sid, row_map in aligned_by_sid.items():
            if other_sid == sid:
                continue
            window_sum = 0.0
            has_any = False
            for off_min in range(-180, 181, station.meta.logger_interval_min):
                t_key = (row.ts + timedelta(minutes=off_min)).strftime(TS_FORMAT)
                orow = row_map.get(t_key)
                if orow is not None and not math.isnan(orow.values.get("rain_mm", math.nan)):
                    has_any = True
                    window_sum += orow.values["rain_mm"]
            if has_any:
                active_peers += 1
                if window_sum == 0.0:
                    dry_peers += 1
        if active_peers >= 3 and (dry_peers / active_peers) >= 0.75:
            dump_indices.append(idx)

    dump_ranges: list[tuple[int, int]] = []
    if dump_indices:
        rs = dump_indices[0]
        prev = dump_indices[0]
        for idx in dump_indices[1:] + [-1]:
            if idx == -1 or idx - prev > 2:
                total_dump = sum(aligned_rows[k].values["rain_mm"] for k in range(rs, prev + 1))
                dump_ranges.append((rs, prev))
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="rain_mm",
                        start_utc=aligned_rows[rs].timestamp_utc,
                        end_utc=aligned_rows[prev].timestamp_utc,
                        issue="Artificial rain gauge cleanout spike",
                        action="exclude",
                        note=(
                            f"Logged {total_dump:.1f} mm over {prev - rs + 1} interval(s) while "
                            ">=75% of peer stations recorded 0.0 mm within +/-3 hours; exclude."
                        ),
                    )
                )
                rs = idx
            prev = idx

    # 2. Clogged funnel: zero-rain run where >=75% of peers logged >=10 mm
    dry_start: int | None = None
    dry_runs: list[tuple[int, int]] = []
    for idx, row in enumerate(aligned_rows):
        rain = row.values.get("rain_mm", math.nan)
        if rain == 0.0:
            if dry_start is None:
                dry_start = idx
        else:
            if dry_start is not None:
                dry_runs.append((dry_start, idx - 1))
                dry_start = None
    if dry_start is not None:
        dry_runs.append((dry_start, n - 1))

    for ds, de in dry_runs:
        dur_hours = (aligned_rows[de].ts - aligned_rows[ds].ts).total_seconds() / 3600.0
        if dur_hours < 24.0:
            continue

        # Identify which intervals inside [ds, de] had substantial network rain
        storm_indices: list[int] = []
        peer_totals: dict[str, float] = {
            osid: 0.0 for osid in aligned_by_sid if osid != sid
        }
        for k in range(ds, de + 1):
            ts_str = aligned_rows[k].timestamp_utc
            raining_peers = 0
            for osid in peer_totals:
                orow = aligned_by_sid[osid].get(ts_str)
                if orow is not None:
                    rval = orow.values.get("rain_mm", 0.0)
                    if not math.isnan(rval):
                        peer_totals[osid] += rval
                        if rval > 0.0:
                            raining_peers += 1
            if raining_peers >= 2:
                storm_indices.append(k)

        if not storm_indices:
            continue

        # Look specifically at the main storm block (>=10 mm peers)
        wet_peers = sum(1 for tot in peer_totals.values() if tot >= 10.0)
        med_peer_tot = statistics.median(peer_totals.values()) if peer_totals else 0.0
        if len(peer_totals) >= 3 and (wet_peers / len(peer_totals)) >= 0.75 and med_peer_tot >= 15.0:
            # Trim start to midnight of the main multi-station storm onset inside the dry window
            # Find first index where 24h trailing peer median exceeds 2.0 mm
            storm_start_idx = storm_indices[0]
            for k in storm_indices:
                t_k = aligned_rows[k].ts
                # sum peer rain in [k, k + 24h]
                win_sums = []
                for osid in peer_totals:
                    s_24 = 0.0
                    for m in range(k, min(de + 1, k + round(1440 / max(1, station.meta.logger_interval_min)))):
                        orow = aligned_by_sid[osid].get(aligned_rows[m].timestamp_utc)
                        if orow is not None and not math.isnan(orow.values.get("rain_mm", math.nan)):
                            s_24 += orow.values["rain_mm"]
                    win_sums.append(s_24)
                if statistics.median(win_sums) >= 5.0:
                    day_start_str = t_k.strftime("%Y-%m-%d 00:00")
                    storm_start_idx = next(
                        (m for m in range(ds, k + 1) if aligned_rows[m].timestamp_utc >= day_start_str),
                        k,
                    )
                    break

            # End right at de (which ends just before cleanout dump if followed by one)
            flags.append(
                Flag(
                    station_id=sid,
                    channel="rain_mm",
                    start_utc=aligned_rows[storm_start_idx].timestamp_utc,
                    end_utc=aligned_rows[de].timestamp_utc,
                    issue="Clogged rain funnel missed storm",
                    action="exclude",
                    note=(
                        f"Station recorded 0.0 mm from {aligned_rows[storm_start_idx].timestamp_utc} "
                        f"to {aligned_rows[de].timestamp_utc} while {wet_peers}/{len(peer_totals)} peers "
                        f"averaged {med_peer_tot:.1f} mm median; exclude unrecorded storm period."
                    ),
                )
            )

    return flags


def _ols_slope(xs: list[float], ys: list[float]) -> float:
    """Simple OLS slope dy/dx."""
    if len(xs) < 10:
        return 0.0
    mx = statistics.mean(xs)
    my = statistics.mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 1e-9:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def check_radiation_shield_bias(
    station: StationData,
    aligned_rows: list[WeatherRow],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    excluded_points: set[tuple[str, str, str]],
) -> list[Flag]:
    """Detect progressive daytime GHI-coupled warm bias (impaired radiation shield)."""
    if not {"temp_c", "ghi_wm2", "wind_kmh"}.issubset(station.channels) or not aligned_rows:
        return []

    sid = station.meta.station_id
    daily: dict[str, dict[str, list[float]]] = {}
    samples: list[tuple[str, float, float, float]] = []  # (day, ghi_kw, wind, t_res)

    for row in aligned_rows:
        ts_str = row.timestamp_utc
        if (sid, "temp_c", ts_str) in excluded_points:
            continue
        t_val = row.values.get("temp_c", math.nan)
        ghi = row.values.get("ghi_wm2", math.nan)
        wind = row.values.get("wind_kmh", math.nan)
        peers = _peer_values(ts_str, "temp_c", sid, aligned_by_sid, excluded_points)
        if math.isnan(t_val) or math.isnan(ghi) or math.isnan(wind) or len(peers) < 3:
            continue
        res = t_val - statistics.median(peers)
        day = ts_str[:10]
        samples.append((day, ghi / 1000.0, wind, res))
        bucket = daily.setdefault(day, {"night": [], "sunny": [], "sunny_calm": []})
        if ghi < 50.0:
            bucket["night"].append(res)
        elif ghi > 600.0:
            bucket["sunny"].append(res)
            if wind < 8.0:
                bucket["sunny_calm"].append(res)

    days = sorted(daily)
    if len(days) < 21:
        return []

    base_days = set(days[:10])
    late_days = set(days[-10:])

    base_pts = [(g, r) for d, g, _, r in samples if d in base_days]
    late_pts = [(g, r) for d, g, _, r in samples if d in late_days]
    base_slope = _ols_slope([g for g, _ in base_pts], [r for _, r in base_pts])
    late_slope = _ols_slope([g for g, _ in late_pts], [r for _, r in late_pts])

    base_night = [r for d, g, _, r in samples if d in base_days and g < 0.05]
    base_sunny = [r for d, g, w, r in samples if d in base_days and g > 0.6 and w < 8.0]
    late_night = [r for d, g, _, r in samples if d in late_days and g < 0.05]
    late_sunny = [r for d, g, w, r in samples if d in late_days and g > 0.6 and w < 8.0]

    if not (base_night and base_sunny and late_night and late_sunny):
        return []

    base_gap = statistics.mean(base_sunny) - statistics.mean(base_night)
    late_gap = statistics.mean(late_sunny) - statistics.mean(late_night)

    if (late_slope - base_slope) < 2.0 or late_slope < 3.0 or (late_gap - base_gap) < 1.8:
        return []

    # Pinpoint onset day after baseline where rolling 5-day sunny-night gap turns persistently >= base_gap + 0.8
    daily_gap: list[tuple[str, float]] = []
    for d in days:
        if daily[d]["sunny"] and daily[d]["night"]:
            daily_gap.append((d, statistics.mean(daily[d]["sunny"]) - statistics.mean(daily[d]["night"])))

    onset_day = days[len(days) // 3]
    for idx in range(len(daily_gap) - 4):
        d, g_val = daily_gap[idx]
        if d <= sorted(base_days)[-1]:
            continue
        fwd_mean = statistics.mean(daily_gap[j][1] for j in range(idx, idx + 5))
        if g_val >= base_gap + 0.8 and fwd_mean >= base_gap + 1.0:
            onset_day = d
            break

    return [
        Flag(
            station_id=sid,
            channel="temp_c",
            start_utc=f"{onset_day} 00:00",
            end_utc=aligned_rows[-1].timestamp_utc,
            issue="Daytime radiation shield heating bias",
            action="exclude",
            note=(
                f"Daytime temperature slope vs. GHI jumped from {base_slope:+.2f} to "
                f"{late_slope:+.2f} C/(kW/m2) (sunny low-wind residual {statistics.mean(late_sunny):+.2f} C "
                f"vs. night {statistics.mean(late_night):+.2f} C); exclude biased daytime highs."
            ),
        )
    ]


def check_unusual_real_winds(
    stations: dict[str, StationData],
    aligned_map: dict[str, list[WeatherRow]],
    aligned_by_sid: dict[str, dict[str, WeatherRow]],
    wind_fault_sids: set[str],
    excluded_points: set[tuple[str, str, str]],
) -> list[Flag]:
    """Emit `keep` flags for verified high-elevation ridge winds and regional gusts."""
    if not stations:
        return []

    elevs = [s.meta.elevation_m for s in stations.values()]
    med_elev = statistics.median(elevs)
    flags: list[Flag] = []

    for sid, st in sorted(stations.items()):
        if sid in wind_fault_sids or "wind_kmh" not in st.channels:
            continue
        rows = aligned_map[sid]
        if not rows:
            continue

        winds = [
            (r.timestamp_utc, r.values.get("wind_kmh", math.nan), r.ts)
            for r in rows
            if not math.isnan(r.values.get("wind_kmh", math.nan))
        ]
        high_winds = [(ts_s, w, ts) for ts_s, w, ts in winds if w >= 45.0]
        if not high_winds:
            continue

        if st.meta.elevation_m >= med_elev + 500.0 and len(high_winds) >= 5:
            max_w = max(w for _, w, _ in high_winds)
            flags.append(
                Flag(
                    station_id=sid,
                    channel="wind_kmh",
                    start_utc=rows[0].timestamp_utc,
                    end_utc=rows[-1].timestamp_utc,
                    issue="High-elevation ridge winds",
                    action="keep",
                    note=(
                        f"Station sits at {st.meta.elevation_m:.0f} m ({st.meta.elevation_m - med_elev:+.0f} m "
                        f"above network median); {len(high_winds)} intervals >=45 km/h (peak {max_w:.1f} km/h) "
                        "reflect real mountain ridge exposure."
                    ),
                )
            )
            continue

        # Check for extreme isolated synoptic gusts corroborated by peers
        for i in range(1, len(rows) - 1):
            w = rows[i].values.get("wind_kmh", math.nan)
            w_prev = rows[i - 1].values.get("wind_kmh", math.nan)
            w_next = rows[i + 1].values.get("wind_kmh", math.nan)
            if math.isnan(w) or w < 55.0:
                continue
            if (not math.isnan(w_prev) and w - w_prev >= 20.0) or (
                not math.isnan(w_next) and w - w_next >= 20.0
            ):
                # Count peers >= 30 km/h within +/-1 hour
                corroborating = 0
                for osid, omap in aligned_by_sid.items():
                    if osid == sid or osid in wind_fault_sids:
                        continue
                    peer_max = 0.0
                    for off in range(-60, 61, max(1, st.meta.logger_interval_min)):
                        tk = (rows[i].ts + timedelta(minutes=off)).strftime(TS_FORMAT)
                        orow = omap.get(tk)
                        if orow is not None:
                            ow = orow.values.get("wind_kmh", 0.0)
                            if not math.isnan(ow):
                                peer_max = max(peer_max, ow)
                    if peer_max >= 30.0:
                        corroborating += 1
                if corroborating >= 2:
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="wind_kmh",
                            start_utc=rows[i].timestamp_utc,
                            end_utc=rows[i].timestamp_utc,
                            issue="Real regional storm wind gust",
                            action="keep",
                            note=(
                                f"Peak gust of {w:.1f} km/h is corroborated by {corroborating} peer "
                                "stations exceeding 30 km/h within +/-1 hour during a regional storm."
                            ),
                        )
                    )

    return flags
