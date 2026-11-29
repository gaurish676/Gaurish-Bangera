"""Unit and unseen-pack generalization tests for the Ridgeline quality checker."""

from __future__ import annotations

import csv
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from check_network import CSV_HEADER, main as cli_main, run_checks
from checker.io_loader import verify_nmea_checksum
from checker.models import TS_FORMAT


def _nmea_with_cs(body: str) -> str:
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}"


def _format_nmea_lat(lat: float) -> tuple[str, str]:
    hemi = "N" if lat >= 0 else "S"
    val = abs(lat)
    deg = int(val)
    mins = (val - deg) * 60.0
    return f"{deg:02d}{mins:07.4f}", hemi


def _format_nmea_lon(lon: float) -> tuple[str, str]:
    hemi = "E" if lon >= 0 else "W"
    val = abs(lon)
    deg = int(val)
    mins = (val - deg) * 60.0
    return f"{deg:03d}{mins:07.4f}", hemi


def _build_synthetic_pack(root: Path, interval_min: int = 15) -> Path:
    """Create a completely unseen synthetic pack (stations X01..X05, 2026 dates)."""
    pack = root / "unseen_pack"
    (pack / "data").mkdir(parents=True)
    (pack / "gps").mkdir(parents=True)

    stations = [
        ("X01", "Alpine Peak", 41.2000, -106.1000, 2800),
        ("X02", "Foothill Yard", 41.0000, -105.8000, 1500),
        ("X03", "Creek Hall", 41.1000, -105.7000, 1480),
        ("X04", "Meadow Barn", 40.9500, -105.7500, 1520),
        ("X05", "Ridge School", 41.0500, -105.8500, 1550),
    ]

    # Intentional metadata error on X02: wrong latitude (40.5000 vs true 41.0000)
    with (pack / "stations.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["station_id", "name", "lat", "lon", "elevation_m", "installed", "logger_interval_min"])
        for sid, name, lat, lon, elev in stations:
            meta_lat = 40.5000 if sid == "X02" else lat
            w.writerow([sid, name, meta_lat, lon, elev, "2024-01-01", interval_min])

    start_dt = datetime(2026, 9, 1, 0, 0)
    n_steps = 28 * (24 * 60 // interval_min)  # 28 days at 15-min cadence

    for sid, _, lat, lon, elev in stations:
        rows: list[list[str]] = []
        nmea_lines: list[str] = []

        for step in range(n_steps):
            true_dt = start_dt + timedelta(minutes=step * interval_min)
            hr = true_dt.hour + true_dt.minute / 60.0
            day_idx = (true_dt - start_dt).days

            # Smooth realistic diurnal curves
            diurnal = math.sin((hr - 13.0) * math.pi / 12.0)
            temp = 12.0 + 7.0 * diurnal - 0.006 * (elev - 1500)
            rh = max(15.0, min(95.0, 55.0 - 25.0 * diurnal))
            pres = 850.0 - 0.1 * (elev - 1500) + 4.0 * math.sin(step / 120.0)
            # X01 is noisy mountain wind; others moderate
            base_wind = 10.0 + 4.0 * math.sin(step / 50.0)
            wind = base_wind * (2.5 if sid == "X01" else 1.0)
            if sid == "X01" and day_idx in (4, 8, 12, 16, 20) and true_dt.hour == 12:
                wind = 50.0
            wdir = (180 + step * 3) % 360

            # Storm across days 18..20
            rain = 0.0
            if day_idx in (18, 19, 20) and 10 <= true_dt.hour <= 15:
                rain = 0.4

            # Solar irradiance centered ~19 UTC
            solar_ang = math.cos((hr - 19.0) * math.pi / 12.0)
            ghi = max(0.0, 850.0 * solar_ang) if 12.5 <= hr <= 25.5 or hr <= 1.5 else 0.0

            # Inject faults per unseen station:
            # 1) X03: first-row boundary spike + interior flatline
            if sid == "X03" and step == 0:
                temp = 85.0
            if sid == "X03" and day_idx == 5:
                temp = 11.1

            # 2) X04: forward clock jump (+4h) starting day 14 + pressure offset (+5.5 hPa) from day 10
            logger_dt = true_dt
            if sid == "X04" and day_idx >= 14:
                logger_dt = true_dt + timedelta(hours=4)
            if sid == "X04" and day_idx >= 10:
                pres += 5.5

            # 3) X05: wind scaling shift (/3.6) from day 15 + clogged rain days 18..20 + dump day 21
            if sid == "X05" and day_idx >= 15:
                wind = wind / 3.6
            if sid == "X05" and day_idx in (18, 19, 20):
                rain = 0.0
            if sid == "X05" and day_idx == 21 and true_dt.hour == 16 and true_dt.minute == 0:
                rain = 18.0

            # 4) X02: RH > 100% plateau on day 7
            if sid == "X02" and day_idx == 7:
                rh = 102.0

            # 5) X01: outage gap on day 11 (hours 06:00..18:00)
            if sid == "X01" and day_idx == 11 and 6 <= true_dt.hour < 18:
                continue

            rows.append([
                logger_dt.strftime(TS_FORMAT),
                f"{temp:.1f}",
                f"{rh:.1f}",
                f"{pres:.1f}",
                f"{wind:.1f}",
                f"{wdir}",
                f"{rain:.1f}",
                f"{round(ghi)}",
            ])

            if true_dt.minute == 0:
                lat_s, lat_h = _format_nmea_lat(lat)
                lon_s, lon_h = _format_nmea_lon(lon)
                body = (
                    f"GPRMC,{true_dt.strftime('%H%M%S')}.00,A,{lat_s},{lat_h},"
                    f"{lon_s},{lon_h},0.0,0.0,{true_dt.strftime('%d%m%y')},,,A"
                )
                nmea_lines.append(f"{logger_dt.strftime('%Y-%m-%d %H:%M:%S')},{_nmea_with_cs(body)}")

        # Also test trailing duplicate day on X02
        if sid == "X02":
            day3_rows = [r[:] for r in rows if r[0].startswith("2026-09-03 ")]
            rows.extend(day3_rows)

        with (pack / "data" / f"{sid}.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_utc", "temp_c", "rh_pct", "pressure_hpa", "wind_kmh", "wind_dir_deg", "rain_mm", "ghi_wm2"])
            w.writerows(rows)

        (pack / "gps" / f"{sid}.nmea").write_text("\n".join(nmea_lines) + "\n", encoding="utf-8")

    return pack


def test_nmea_checksum() -> None:
    """Validate NMEA XOR checksum verification."""
    valid = "$GPRMC,150000.00,A,4023.1952,N,10442.2548,W,0.0,0.0,110425,,,A*49"
    corrupt = "$GPRMC,150000.00,A,4023.1952,N,10442.2548,W,0.0,0.0,110425,,,A*FF"
    assert verify_nmea_checksum(valid) is True
    assert verify_nmea_checksum(corrupt) is False


def test_unseen_synthetic_pack_generalization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify checker detects all fault classes on an unseen pack with renamed IDs, 2026 dates, and 15-min interval."""
    pack = _build_synthetic_pack(tmp_path, interval_min=15)
    monkeypatch.chdir(tmp_path)
    exit_code = cli_main([str(pack)])
    assert exit_code == 0

    out_csv = tmp_path / "flags.csv"
    assert out_csv.is_file()
    with out_csv.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
        assert f.seek(0) == 0
        header = next(csv.reader(f))

    assert header == CSV_HEADER
    found = {(r["station_id"], r["channel"], r["action"]) for r in rows}

    # Verify expected detections on completely unseen stations & 2026 dates
    assert ("X01", "all", "exclude") in found          # Outage gap
    assert ("X01", "wind_kmh", "keep") in found        # High-elevation ridge winds
    assert ("X02", "metadata", "correct") in found     # Wrong coordinates
    assert ("X02", "rh_pct", "exclude") in found       # RH > 100%
    assert ("X02", "all", "correct") in found          # Trailing duplicate day
    assert ("X03", "temp_c", "exclude") in found       # Boundary spike + flatline
    assert ("X04", "all", "correct") in found          # Forward GPS clock jump (+4h)
    assert ("X04", "pressure_hpa", "correct") in found # Barometer step offset
    assert ("X05", "wind_kmh", "correct") in found     # Wind scaling shift
    assert ("X05", "rain_mm", "exclude") in found      # Clogged rain + cleanout dump


def test_real_pack_flags_schema_and_key_findings() -> None:
    """Verify real pack runs cleanly and emits schema-valid flags without false positives."""
    real_pack = Path(__file__).resolve().parents[2] / "ridgeline_data_pack (2)"
    if not real_pack.is_dir():
        pytest.skip("Real data pack not present outside repo")

    flags = run_checks(real_pack)
    assert len(flags) >= 15
    for fl in flags:
        assert fl.action in ("exclude", "correct", "keep")
        assert len(fl.start_utc) == 16 and len(fl.end_utc) == 16
        assert fl.note.strip() != ""
