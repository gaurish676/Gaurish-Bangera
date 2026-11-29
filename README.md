# Ridgeline Weather Network Quality Checker

Automated, zero-hardcoding quality-control checker for the Ridgeline Schools Weather Network data pack (`stations.csv`, `data/*.csv`, `gps/*.nmea`), using Python 3.10 standard library only.

Gaurish Bangera
nnm23cs078@nmamit.in
Video: https://drive.google.com/drive/folders/1rdGrCr5cZkMsZTfHs1QbmAmVTzXtYE84?usp=drive_link
Run: python3 check_network.py <pack_folder>


## How to Run

```bash
# Run from repo root; writes flags.csv to current working directory
python3 check_network.py "../ridgeline_data_pack (2)"

# Run unit and unseen synthetic pack generalization tests
pytest -v
```

## What Each Check Does

1. **GPS Metadata & Clock Checks (`checker/checks_gps.py`)**: Verifies NMEA `$GPRMC`/`$GPGGA` XOR checksums, checks `stations.csv` coordinates against median valid GPS fixes (`> 1.0 km`), and detects sustained logger-vs-GPS UTC clock offsets (supporting backward/forward jumps and offsets from row 0).
2. **Timestamp Integrity (`checker/checks_timestamps.py`)**: Applies detected GPS clock shifts in-memory, detects trailing/non-clock-shift duplicate blocks (`action=correct`), and flags missing interval outages (`action=exclude`).
3. **Single-Station Physics (`checker/checks_single_station.py`)**: Flags isolated sensor rail spikes (with boundary-row guards), prolonged frozen/constant sensor flatlines, physical bound violations (grouping saturated `rh_pct > 100%` plateaus), and unexplained nighttime irradiance (`ghi_wm2 > 20` when not explained by a clock shift).
4. **Cross-Station Comparisons (`checker/checks_cross_station.py`)**:
   - **Barometer step offset**: Detects sustained jumps relative to station-centered peer pressure medians (`MAD`/SNR check).
   - **Wind scaling shift**: Detects multiplicative calibration shifts (e.g. `m/s` logged as `km/h`) and refines exact transition via log-ratio CUSUM.
   - **Rain funnel clog & cleanout spike**: Flags multi-day `0.0 mm` gaps during network-wide storms (`>= 75%` peers wet) and isolated spikes while peers are dry.
   - **Radiation shield heating bias**: Detects increasing GHI-correlated daytime warm bias relative to peers while nights stay near normal.
   - **Unusual-but-real (`keep`)**: Preserves verified high-elevation ridge winds and peer-corroborated regional storm gusts.

## Key Assumptions

- Stations share a regional synoptic climate so cross-station peer medians (`>= 3` active peers) isolate single-station instrument faults from real weather.
- Logger cadence is read dynamically from `stations.csv` (`logger_interval_min`, falling back to median timestamp delta).
- Minor NMEA checksum noise (`<= 10%`, e.g., `2.6%` at `S02` with intact fixes) is treated as a watch item rather than a `flags.csv` exclusion.
- The checker never reads `maintenance_log.md`; all fault start/end timestamps are inferred strictly from sensor and GPS signals.

## What We Did Not Get To

- Automatic generation of a cleaned/corrected CSV export directory alongside `flags.csv` (currently corrections are applied in-memory for cross-station checks and documented in `flags.csv`).
- Elevation-adjusted lapse-rate modeling for temperature cross-station checks (station-centering or peer medians work well here, though complex terrain inversions could need lapse-rate terms at larger scale).
- Automated snow-cover detection on pyranometers (not triggered in this pack, where `S01` maintained clear daytime GHI peaks).
