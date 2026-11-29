"""Loaders for stations.csv, data/*.csv, and gps/*.nmea."""

from __future__ import annotations

import csv
import math
import statistics
from datetime import datetime
from pathlib import Path

from checker.models import GpsFix, StationData, StationMeta, TS_FORMAT, WeatherRow


def verify_nmea_checksum(sentence: str) -> bool:
    """Return True if an NMEA 0183 sentence passes its XOR checksum."""
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, cs = sentence[1:].split("*", 1)
    if len(cs) < 2:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(cs[:2], 16)
    except ValueError:
        return False


def _parse_nmea_coord(raw: str, hemi: str) -> float | None:
    """Convert NMEA DDMM.MMMM / DDDMM.MMMM coordinate + hemisphere to decimal degrees."""
    if not raw or "." not in raw or hemi not in ("N", "S", "E", "W"):
        return None
    dot = raw.index(".")
    deg_len = dot - 2
    if deg_len <= 0:
        return None
    try:
        deg = float(raw[:deg_len])
        mins = float(raw[deg_len:])
    except ValueError:
        return None
    coord = deg + mins / 60.0
    if hemi in ("S", "W"):
        coord = -coord
    return coord


def _parse_logger_ts(raw: str) -> datetime:
    """Parse logger timestamp with or without seconds."""
    text = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", TS_FORMAT):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized logger timestamp format: {raw!r}")


def parse_nmea_line(line: str) -> GpsFix | None:
    """Parse one `logger_ts,NMEA_sentence` line into a GpsFix."""
    stripped = line.strip()
    if not stripped or "," not in stripped:
        return None
    logger_ts_raw, sentence = stripped.split(",", 1)
    sentence = sentence.strip()
    logger_ts = _parse_logger_ts(logger_ts_raw)
    checksum_ok = verify_nmea_checksum(sentence)
    fields = sentence.split("*")[0].split(",")
    stype = fields[0]

    if stype == "$GPRMC":
        tstr = fields[1] if len(fields) > 1 else ""
        status = fields[2] if len(fields) > 2 else ""
        lat = _parse_nmea_coord(fields[3], fields[4]) if len(fields) > 4 else None
        lon = _parse_nmea_coord(fields[5], fields[6]) if len(fields) > 6 else None
        dstr = fields[9] if len(fields) > 9 else ""
        gps_utc: datetime | None = None
        if len(tstr) >= 6 and len(dstr) == 6:
            try:
                gps_utc = datetime.strptime(dstr + tstr[:6], "%d%m%y%H%M%S")
            except ValueError:
                gps_utc = None
        valid = checksum_ok and status == "A" and lat is not None and lon is not None
        return GpsFix(
            logger_ts=logger_ts,
            sentence_type=stype,
            checksum_ok=checksum_ok,
            valid=valid,
            gps_utc=gps_utc,
            lat=lat,
            lon=lon,
            alt_m=None,
        )

    if stype == "$GPGGA":
        lat = _parse_nmea_coord(fields[2], fields[3]) if len(fields) > 3 else None
        lon = _parse_nmea_coord(fields[4], fields[5]) if len(fields) > 5 else None
        fix_q = fields[6] if len(fields) > 6 else "0"
        alt_m: float | None = None
        if len(fields) > 9 and fields[9]:
            try:
                alt_m = float(fields[9])
            except ValueError:
                alt_m = None
        valid = checksum_ok and fix_q not in ("", "0") and lat is not None and lon is not None
        return GpsFix(
            logger_ts=logger_ts,
            sentence_type=stype,
            checksum_ok=checksum_ok,
            valid=valid,
            gps_utc=None,
            lat=lat,
            lon=lon,
            alt_m=alt_m,
        )

    return GpsFix(
        logger_ts=logger_ts,
        sentence_type=stype,
        checksum_ok=checksum_ok,
        valid=False,
        gps_utc=None,
        lat=None,
        lon=None,
        alt_m=None,
    )


def _infer_interval_minutes(rows: list[WeatherRow], default: int = 10) -> int:
    """Infer logging cadence in minutes from consecutive positive timestamp diffs."""
    diffs = []
    for i in range(1, len(rows)):
        dt = (rows[i].ts - rows[i - 1].ts).total_seconds() / 60.0
        if dt > 0:
            diffs.append(round(dt))
    return int(statistics.median(diffs)) if diffs else default


def load_data_pack(pack_dir: Path) -> dict[str, StationData]:
    """Load all stations, weather CSVs, and NMEA GPS logs from a data pack directory."""
    stations_csv = pack_dir / "stations.csv"
    if not stations_csv.is_file():
        raise FileNotFoundError(f"Missing stations.csv in {pack_dir}")

    result: dict[str, StationData] = {}
    with stations_csv.open(newline="", encoding="utf-8") as f:
        for raw_meta in csv.DictReader(f):
            sid = raw_meta["station_id"].strip()
            data_path = pack_dir / "data" / f"{sid}.csv"
            if not data_path.is_file():
                raise FileNotFoundError(f"Missing data file {data_path}")

            rows: list[WeatherRow] = []
            channels: list[str] = []
            with data_path.open(newline="", encoding="utf-8") as df:
                reader = csv.DictReader(df)
                if reader.fieldnames is None:
                    raise ValueError(f"Empty CSV header in {data_path}")
                channels = [c for c in reader.fieldnames if c != "timestamp_utc"]
                for idx, raw_row in enumerate(reader):
                    ts_str = raw_row["timestamp_utc"].strip()
                    ts = datetime.strptime(ts_str, TS_FORMAT)
                    vals: dict[str, float] = {}
                    for ch in channels:
                        raw_val = raw_row[ch].strip()
                        try:
                            vals[ch] = float(raw_val) if raw_val != "" else math.nan
                        except ValueError:
                            vals[ch] = math.nan
                    rows.append(
                        WeatherRow(
                            row_index=idx,
                            timestamp_utc=ts_str,
                            ts=ts,
                            values=vals,
                        )
                    )

            raw_interval = raw_meta.get("logger_interval_min", "").strip()
            interval_min = (
                int(float(raw_interval))
                if raw_interval
                else _infer_interval_minutes(rows)
            )

            meta = StationMeta(
                station_id=sid,
                name=raw_meta.get("name", sid).strip(),
                lat=float(raw_meta["lat"]),
                lon=float(raw_meta["lon"]),
                elevation_m=float(raw_meta["elevation_m"]),
                installed=raw_meta.get("installed", "").strip(),
                logger_interval_min=interval_min,
            )

            gps_fixes: list[GpsFix] = []
            gps_path = pack_dir / "gps" / f"{sid}.nmea"
            if gps_path.is_file():
                with gps_path.open(encoding="utf-8") as gf:
                    for line in gf:
                        parsed = parse_nmea_line(line)
                        if parsed is not None:
                            gps_fixes.append(parsed)

            result[sid] = StationData(
                meta=meta,
                rows=rows,
                gps_fixes=gps_fixes,
                channels=channels,
            )

    return result
