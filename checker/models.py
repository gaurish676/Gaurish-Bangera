"""Core data structures for weather station records, GPS fixes, and flags."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TS_FORMAT = "%Y-%m-%d %H:%M"

VALID_ACTIONS = ("exclude", "correct", "keep")


@dataclass(frozen=True)
class StationMeta:
    """Metadata for a single station from stations.csv."""

    station_id: str
    name: str
    lat: float
    lon: float
    elevation_m: float
    installed: str
    logger_interval_min: int


@dataclass(frozen=True)
class WeatherRow:
    """Single weather observation row preserving original file order."""

    row_index: int
    timestamp_utc: str
    ts: datetime
    values: dict[str, float]


@dataclass(frozen=True)
class GpsFix:
    """Parsed NMEA 0183 sentence paired with logger timestamp."""

    logger_ts: datetime
    sentence_type: str
    checksum_ok: bool
    valid: bool
    gps_utc: datetime | None
    lat: float | None
    lon: float | None
    alt_m: float | None


@dataclass
class StationData:
    """All loaded metadata, raw CSV rows, and GPS NMEA records for a station."""

    meta: StationMeta
    rows: list[WeatherRow]
    gps_fixes: list[GpsFix]
    channels: list[str]


@dataclass(frozen=True)
class Flag:
    """One quality-control flag row conforming to flags.csv schema."""

    station_id: str
    channel: str
    start_utc: str
    end_utc: str
    issue: str
    action: str
    note: str

    def as_row(self) -> list[str]:
        """Return fields ordered for flags.csv serialization."""
        return [
            self.station_id,
            self.channel,
            self.start_utc,
            self.end_utc,
            self.issue,
            self.action,
            self.note,
        ]
