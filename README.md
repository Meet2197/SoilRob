# Data Fusion — Multi-Sensor Data Fusion Platform

**Thermal (FLIR AX8) + LiDAR (KRONOS) + Hyperspectral (HAIP BlackBullet V2) fusion, QA, cross-site semantic alignment, and unified API for the Data Fusion project.**

---

## Table of Contents

1. [Overview](#overview)
2. [System Architecture (BPMN)](#system-architecture-bpmn)
3. [Repository Structure](#repository-structure)
4. [File-by-File Description](#file-by-file-description)
5. [Setup &amp; Installation](#setup--installation)
6. [Configuration](#configuration)
7. [Running the Platform](#running-the-platform)
8. [QA Protocol](#qa-protocol)
9. [Cross-Site Semantic Alignment](#cross-site-semantic-alignment)
10. [API Reference](#api-reference)
11. [Docker Deployment](#docker-deployment)
12. [Troubleshooting](#troubleshooting)
13. [Contributing](#contributing)

---

## Overview

Data Fusion ingests data from three heterogeneous sensor modalities deployed across **three field sites**:

| Modality               | Hardware            | Interface                        |
| ---------------------- | ------------------- | -------------------------------- |
| Thermal imaging        | FLIR AX8            | Network (IP, MQTT bridge)        |
| LiDAR (soil roughness) | KRONOS LiDAR        | CAN bus (250 kBit, Intel format) |
| Hyperspectral imaging  | HAIP BlackBullet V2 | TCP/IP API (port 7892)           |

This repository combines:

- **Existing production adapters** (`FLIR/`, `HAIP_blackbucketV2/`, `KRONOS_LiDAR/`, `backend/`) — real, hardware-tested integrations.
- **The repository-root fusion platform** (`main.py`, `src/`, and `config/`) — performs time synchronization, automated QA, cross-site semantic harmonization, and exposes a unified REST API for downstream consumers (dashboards, ML pipelines, databases).

The fusion layer **wraps** the existing adapters rather than replacing them.

---

## System Architecture (BPMN)

```mermaid
flowchart TB

subgraph POOL[Pool: Data Fusion Multi-Site Sensor Fusion]

subgraph L1[Lane: Inject — Site A/B/C]
  A1([Start: Timer/Trigger]) --> A2[Task: Poll Thermal Cam - FLIR AX8]
  A1 --> A3[Task: Read LiDAR CAN frames - 0x123/0x124]
  A1 --> A6[Task: Trigger HSI scan - BlackBullet V2]
  A2 --> A4[/Event: Thermal frame ready/]
  A3 --> A5[/Event: LiDAR frame ready/]
  A6 --> A7[/Event: HSI frame ready/]
end

subgraph L2[Lane: Short-Term API per site]
  A4 --> B1[Task: POST /ingest/thermal/site]
  A5 --> B2[Task: POST /ingest/lidar/site]
  A7 --> B4[Task: POST /ingest/hsi/site]
  B1 --> B3[(Short-term buffer)]
  B2 --> B3
  B4 --> B3
end

subgraph L3[Lane: Sync & QA - Automated]
  B3 --> C1{Gateway: Timestamps match?}
  C1 -->|Yes| C2[Task: Time-align records]
  C1 -->|No, timeout| C3[Task: Emit unmatched record]
  C2 --> C4[Task: Run QA Protocol]
  C3 --> C4
  C4 --> C5{Gateway: QA Pass?}
  C5 -->|Fail| C6[Task: Flag + quarantine]
  C5 -->|Pass| C7[Task: Continue to alignment]
end

subgraph L4[Lane: Cross-Site Semantic Alignment]
  C7 --> D1[Task: Map field names to canonical schema]
  D1 --> D2[Task: Convert units]
  D2 --> D3[Task: Reproject to common CRS]
end

subgraph L5[Lane: Unified API / Publish]
  D3 --> E1[Task: Build FusedRecord]
  E1 --> E2[(Fused store)]
  E2 --> E3[Task: Expose GET /fused/latest, /fused/history, /qa/summary]
  E3 --> E4([End: Consumers - Dashboard/ML/DB])
end

C6 --> E3

end
```

---

## Repository Structure

```
Data_platform/
├── README.md
├── main.py
├── pyproject.toml
├── requirements.txt
├── config/
│   └── sites.yaml
├── src/
│   ├── adapters/
│   │   ├── thermal_adapter.py
│   │   ├── hsi_adapter.py
│   │   ├── synchronized_acquisition.py
│   │   └── sensor_status.py
│   ├── api/
│   │   └── unified_api.py
│   ├── fusion/
│   │   └── fusion_engine.py
│   ├── qa/
│   └── semantic/
├── tests/
└── ui/
    ├── data_fusion_dashboard.html
    ├── haip_dashboard.html
    └── sensor_monitor_dashboard.html
```

---

## File-by-File Description

### Root level

| File               | Purpose                                                                                                  |
| ------------------ | -------------------------------------------------------------------------------------------------------- |
| `.gitignore`     | Excludes virtual environments,`__pycache__`, `.env`, and other build artifacts from version control. |
| `pyproject.toml` | Project metadata and dependencies used by `uv sync`.                                                   |
| `README.md`      | Project documentation (this file).                                                                       |

### `FLIR/` — Thermal camera integration

| File               | Purpose                                                                                                                                                   |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FLIR AX.py`     | Core driver/interface for the FLIR AX8 thermal camera — handles connection, spot temperature readings, and image mode switching (Thermal / Thermal MSX). |
| `MQTT_BRIDGE.py` | Publishes thermal camera readings to an MQTT broker for real-time streaming to other services (e.g., dashboards, the fusion engine).                      |
| `soil_rob.py`    | Data Fusion-specific integration logic tying the FLIR camera into the robot's onboard data pipeline (capture triggers, GPS timestamp matching).           |

### `HAIP_blackbucketV2/` — Hyperspectral camera integration

| File                | Purpose                                                                                                                                                                                                                                                                                                                                            |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Black_Bucket.py` | Python class wrapping the HAIP BlackBullet V2 TCP/IP API (port 7892) — handles serial number/version queries, gain/exposure settings, HSI image triggering, and file download (`.img`, `.hdr`, `.tif`, `.png`). Based on the 16-byte command packet protocol (`sensor`, `getset`, `b_code`, `value1`, `value2`, `timestamp`). |

### `KRONOS_LiDAR/` — LiDAR integration

| File                | Purpose                                                                                                                                                                           |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CAN_bus`         | CAN interface configuration/helper for connecting to the LiDAR over SocketCAN (250 kBit, Intel/little-endian format).                                                             |
| `kronos_lidar.py` | Decodes LiDAR CAN frames — Control message (`0x123`: mode, opening angle) and Status message (`0x124`: mode, opening angle, error code, warning code, roughness parameters). |

### `backend/` — Existing production API

| File                 | Purpose                                                                                                    |
| -------------------- | ---------------------------------------------------------------------------------------------------------- |
| `main.py`          | Existing backend API entry point serving Data Fusion sensor data prior to the fusion platform integration. |
| `requirements.txt` | Python dependencies for the existing backend service.                                                      |

### Fusion platform — repository-root modules

| File                                         | Purpose                                                                                                                                                                                                                              |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `main.py`                                  | Entry point that loads `config/sites.yaml`, starts thermal/HSI acquisition per site, wires them into the `FusionEngine`, and launches the unified FastAPI server via `uvicorn`. **Run this file to start the platform.** |
| `pyproject.toml` / `requirements.txt`    | Root project dependencies and environment metadata.                                                                                                                                                                                  |
| `config/sites.yaml`                        | Central configuration: per-site IPs/CAN channels, native CRS, fusion time tolerance, QA thresholds, and API host/port.                                                                                                               |
| `.vscode/launch.json`                      | VS Code debug configuration — press `F5` to run `main.py` directly.                                                                                                                                                             |
| `.vscode/settings.json`                    | VS Code workspace settings (Python analysis paths, `PYTHONPATH`).                                                                                                                                                                  |
| `src/adapters/thermal_adapter.py`          | FLIR AX8 poller supporting HTTP spot readings or optional Modbus TCP temperature readings; forwards sensor data to the fusion engine.                                                                                                |
| `src/adapters/synchronized_acquisition.py` | Coordinates thermal and HSI acquisitions on one shared schedule per site.                                                                                                                                                            |
| `src/adapters/sensor_status.py`            | Keeps the in-process connection, acquisition, and last-capture status shown by the sensor monitor.                                                                                                                                   |
| `src/adapters/lidar_adapter.py`            | Threaded poller that reads LiDAR CAN status frames (wraps/calls into`KRONOS_LiDAR/kronos_lidar.py`) and decodes them per the datasheet protocol.                                                                                   |
| `src/adapters/hsi_adapter.py`              | HAIP BlackBullet TCP adapter for triggering HSI captures and ingesting capture metadata.                                                                                                                                             |
| `src/qa/qa_protocol.py`                    | Automated QA checks:**completeness**, **outlier detection** (IQR/z-score), **CRS validation**, **temporal consistency**. Runs automatically on every fused record.                                           |
| `src/semantic/alignment.py`                | Cross-site semantic harmonization: maps each site's raw field names to a canonical schema, converts units (°F→°C, mm→cm, K→°C), and documents each site's native sampling protocol.                                            |
| `src/fusion/fusion_engine.py`              | Core engine: buffers per-site thermal/LiDAR/HSI readings, time-aligns them within a configurable tolerance, runs the QA pipeline, and stores passed records in the fused buffer (failed records go to quarantine).                   |
| `src/api/unified_api.py`                   | FastAPI app exposing ingestion/fusion APIs, trial and sensor-monitor dashboards, live sensor status, and image-serving endpoints.                                                                                                    |
| `ui/sensor_monitor_dashboard.html`         | Browser dashboard for thermal/HSI operational status and selectable captured-image previews.                                                                                                                                         |

---

## Setup & Installation

### Prerequisites

- Python 3.10+
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Git
- VS Code (recommended)

### Set up with uv

From the repository root, install the project dependencies and create the `.venv` environment:

```bash
uv sync
```

To run a command in the managed environment without activating it:

```bash
uv run python main.py
```

The project dependencies are declared in `pyproject.toml`; `uv sync` creates or updates `uv.lock`
with the resolved versions.
The `.devcontainer/devcontainer.json` configuration can also open the project in a container with
uv and the Python/Pylance extensions ready to use.

---

## Configuration

Edit `config/sites.yaml` to match your real deployment:

```yaml
sites:
  site_A:
    crs_native: "EPSG:4326"
    thermal:
      ip: "192.168.1.20"
      port: 80
      poll_hz: 1
      # For Modbus TCP instead of HTTP:
      # protocol: "modbus_tcp"  # change port above to 502
      # modbus_register_address: 1018
      # modbus_unit_id: 1
  # site_B, site_C follow the same pattern
  # LiDAR hardware polling needs a verified CAN adapter/channel and frame layout.

fusion:
  synchronized_acquisition: true
  acquisition_interval_s: 10.0
  time_tolerance_s: 1.0
  unmatched_timeout_s: 3.0
  pair_override_max_delta_s: 35.0
  common_crs: "EPSG:4326"
  buffer_size: 5000

qa:
  completeness_threshold: 0.95
  outlier_method: "iqr"
  outlier_k: 1.5
  max_temporal_gap_s: 5.0
  expected_crs: "EPSG:4326"

api:
  host: "0.0.0.0"
  port: 8000
```

> Update the IP addresses to match your FLIR AX8 network configuration, and the CAN channel names to match your actual SocketCAN/USB-CAN interfaces per site.

When both thermal and HSI acquisition are enabled for a site, the default
`fusion.synchronized_acquisition: true` setting runs them through one coordinator.
`fusion.acquisition_interval_s` controls their shared cadence (10 seconds in the
checked-in configuration). The coordinator supplies both adapters with the same
scheduled UTC timestamp and capture ID, starts their acquisition requests
concurrently, then waits for both requests before scheduling the next cycle.
Per-sensor `acquisition_interval_s` values do not override the shared interval.
The sensor timestamps therefore represent the common scheduled trigger time; the
devices do not provide a shared hardware clock or guarantee their physical exposures
occur at the exact same instant. Set `synchronized_acquisition: false` to use each
adapter's independent polling loop instead.

Thermal polling uses HTTP by default. To use the AX8 Modbus TCP interface, set
`thermal.protocol` to `modbus_tcp` and `thermal.port` to `502`. The poller reads eight
holding registers starting at `modbus_register_address` (default `1018`), decodes the
spot/minimum/maximum/average float32 temperatures, and sends them through the same fusion
pipeline. Use `modbus_unit_id` to override the default unit ID (`1`). The Modbus path
requires the project dependencies installed with `uv sync`.

For the FLIR AX8 HTTP API, the spot reading uses
`/api/spot/1.json?pretty=true&tempunit=F` and the `valueT` field; samples are accepted
only when `valueValid` is `"="`. Configure
`image_endpoint: "/api/image/current?imgformat=JPEG"` with `image_dir` to save a
current JPEG snapshot for each accepted thermal reading. The image path is recorded
with the raw sensor data and included in the synchronized CSV.

HAIP dashboard preview images are saved under both `data/haip_ui/<site>/<mode>/` and
`output/<site>/<mode>/`. These are generated preview images, not captured images from the
physical camera.

---

## Running the Platform

### Option 1 — VS Code (recommended)

1. Open the repository root in VS Code (or reopen it in the Dev Container).
2. The workspace uses the `.venv` interpreter created by `uv sync`.
3. Press **F5** (uses `.vscode/launch.json`).
4. The unified API starts at `http://localhost:8000`.

### Option 2 — Command line

```bash
uv run python main.py
```

### Verify it's running

```bash
curl http://localhost:8000/health
curl http://localhost:8000/fused/latest
curl http://localhost:8000/qa/summary
```

### Sensor monitoring dashboard

Open `http://localhost:8000/ui/sensor-monitor` to view the live thermal and HSI
status. The dashboard has **Live Sensors**, **Captured Images**, and **Sensor
Details** tabs. It refreshes status and the image list every two seconds; use the
image filter to choose thermal or HSI images, then select an image to preview it.
The trial/archive dashboard remains available at
`http://localhost:8000/ui/dashboard`.

The monitor's connection and working indicators are derived from acquisition
results in the running process, not from an independent network health probe.
Status becomes stale/disconnected after 30 seconds without an update. The
“Taking Data” indicator reflects an active scheduled acquisition cycle.
After a process restart, live status and capture counts start fresh.

The image list scans the configured sensor `image_dir` and `temporary_dir` paths,
plus project-local HAIP preview and thermal evaluation folders. Only image files
with supported common extensions are listed, and the API returns at most 200 files
from those folders. HAIP raw `.img` captures are not listed or browser-previewable;
export them to a browser-supported format such as JPEG or PNG to see them here.

### Running the existing backend separately (if still needed)

```bash
cd backend
python main.py
```

---

## QA Protocol

Image exports from FLIR or HAIP BlackBullet Studio can be converted to an auditable CSV. The command scans a directory recursively, records dimensions, channels, pixel statistics, file hash, and a per-image readability QA result:

```powershell
\.venv\Scripts\python.exe -m src.qa.image_pipeline data\images\flir data\qa\flir.csv --sensor-type flir --site-id site_A
\.venv\Scripts\python.exe -m src.qa.image_pipeline data\images\blackbullet data\qa\blackbullet.csv --sensor-type blackbullet --site-id site_A
\.venv\Scripts\python.exe -m src.qa.image_pipeline data\haip_ui\site_A data\qa\hsi_site_A.csv --sensor-type hsi --site-id site_A
```

Supported exports are JPEG, PNG, TIFF, and BMP. Put the original FLIR and BlackBullet Studio exports in the respective input directories; unsupported proprietary raw files are reported separately by the camera vendor export tool and are not silently treated as valid images.

Every fused record automatically passes through four checks in `src/qa/qa_protocol.py`:

| Check                          | Method                                                       | Fail condition                                 |
| ------------------------------ | ------------------------------------------------------------ | ---------------------------------------------- |
| **Completeness**         | Verifies required fields are non-null                        | Any required field missing                     |
| **Outlier detection**    | IQR (default) or z-score against recent history              | Value outside`Q1 - k·IQR` / `Q3 + k·IQR` |
| **CRS validation**       | Compares record CRS against expected CRS via`pyproj`       | CRS mismatch or invalid                        |
| **Temporal consistency** | Compares gap since last record against`max_temporal_gap_s` | Gap exceeds threshold                          |

Records that fail any check are routed to the **quarantine buffer** (accessible via internal engine state) instead of the published fused buffer. All checks and their pass/fail status are logged and retrievable at `GET /qa/summary`.

---

## Cross-Site Semantic Alignment

`src/semantic/alignment.py` maps each site's raw sensor field names and units into one **canonical schema**:

```
record_id, site_id, sensor_type, timestamp_utc,
temperature_c, scan_angle_deg, range_m, roughness_cm,
error_code, warning_code, latitude, longitude,
elevation_m, crs
```

Unit conversions handled automatically:

- Fahrenheit → Celsius
- Kelvin → Celsius
- Millimeters → Centimeters

Each site's native sampling protocol (acquisition mode, frequency) is documented in `SAMPLING_PROTOCOLS` for provenance/traceability.

---

## Data Storage Locations

All storage paths below are relative to the project root. The locations can be changed in `config/sites.yaml`, except for HSI fallback storage and dashboard preview output, which are defined by the application.

| Data                                         | Storage location                                                                          |
| -------------------------------------------- | ----------------------------------------------------------------------------------------- |
| Raw thermal sensor records                   | `data/thermal_temp/<site_id>/`                                                          |
| Raw HSI sensor records                       | `data/hsi_temp/<site_id>/`                                                              |
| Thermal QA export CSV                        | `data/thermal_evaluation/<site_id>/`                                                    |
| Thermal image files                          | Configured `image_dir` (site_A: `C:\Users\SOS\Desktop\Data fusion\FLIR\`)             |
| HSI image files                              | Configured `image_dir` (site_A: `C:\Users\SOS\Desktop\Data fusion\HAIP_BlackBullet\`) |
| Synchronized thermal and HSI records         | `data/fused_archive/<site_id>/fused_records.json`                                       |
| Tabular synchronized thermal and HSI records | `data/fused_archive/<site_id>/fused_records.csv`                                        |
| HSI dashboard preview images                 | `data/haip_ui/<site_id>/<mode>/`                                                        |
| HSI dashboard output images                  | `output/<site_id>/<mode>/`                                                              |

Thermal and HSI records use the `temporary_dir` configured for each sensor and site in
`config/sites.yaml`. A record's local `image_path`, when provided, is copied to the
matching sensor image folder and that saved path is exported. Each sensor can override
its default folder with `image_dir`. Dashboard preview images are generated examples,
not captured images from either physical camera. HAIP `.img` files are preserved as-is;
an adjacent `.hdr` file is copied alongside the image when present.

For `site_A`, sensor images are stored separately under
`C:\Users\SOS\Desktop\Data fusion\FLIR\` and
`C:\Users\SOS\Desktop\Data fusion\HAIP_BlackBullet\`. HAIP line-scan exports are read
from `C:\Users\SOS\Desktop\line scan trail\`; matching filenames containing the
poller's `capture_id` are copied into the HAIP output folder during synchronization.

The synchronized archive is produced by `POST /api/fusion/synchronize/{site_id}`. The project pairs each thermal record once with an HSI record whose timestamp is within `fusion.time_tolerance_s` (default: 1 second), then writes fused JSON/CSV and `qa_summary.json` to `fusion.archive_dir/<site_id>`. The configured archive root is `data/fused_archive` in `config/sites.yaml`.

The CSV keeps separate thermal and HSI timestamps, record IDs, sensor metadata, image
paths, per-sensor location/CRS, source-record IDs, time difference, and an explicit
`fused` flag. Unmatched records remain in the file with missing fields for the other
sensor; inspect `fused`/`within_tolerance` rather than treating every row as a fused
pair. Explicit historical pair overrides can be configured under
`fusion.pair_overrides.<site_id>` as `thermal_record_id: hsi_record_id`; each override
must be within `pair_override_max_delta_s`. Overrides are marked in the CSV, retain
their actual time delta, and fail sensor-time-alignment QA when outside the normal
`time_tolerance_s`. When configured, the FLIR poller downloads a current JPEG snapshot for each
temperature reading. The HAIP poller records a capture ID after triggering the camera;
its images must be exported into the configured sensor folder with a filename matching
that ID, or supplied as a local `image_path` in the sensor record.

---

## API Reference

| Method   | Endpoint                                               | Description                                                   |
| -------- | ------------------------------------------------------ | ------------------------------------------------------------- |
| `POST` | `/ingest/thermal/{site_id}`                          | Ingest and buffer a timestamped thermal reading               |
| `POST` | `/ingest/hsi/{site_id}`                              | Ingest and buffer a timestamped HSI capture                   |
| `POST` | `/ingest/lidar/{site_id}`                            | Store a timestamped decoded LiDAR payload                     |
| `GET`  | `/ui/dashboard`                                      | Open the workflow readiness and saved-trial dashboard         |
| `GET`  | `/ui/sensor-monitor`                                 | Open the live thermal/HSI status and captured-image dashboard |
| `GET`  | `/dashboard/data`                                    | Read archive, QA-trial, and live-buffer summaries             |
| `GET`  | `/api/sensor-monitor/data`                           | Return current process-local sensor status and image list     |
| `GET`  | `/api/sensor-monitor/image/{sensor_type}/{filename}` | Serve a discovered thermal or HSI image                       |
| `GET`  | `/fused/latest`                                      | Get the most recent fused, QA-passed record                   |
| `GET`  | `/fused/history?n=100`                               | Get the last`n` fused records                               |
| `GET`  | `/qa/summary?n=50`                                   | Get the last`n` QA check reports                            |
| `GET`  | `/health`                                            | Health check                                                  |
| `POST` | `/api/fusion/synchronize/{site_id}`                  | Match stored thermal and HSI records and archive fused JSON   |

The dashboard derives trial totals from the per-site fusion CSVs and QA logs, and
shows the implementation status of each BPMN lane. The remaining incomplete lane
is hardware injection: thermal and HSI pollers are available, but a LiDAR CAN
adapter cannot be configured until its channel and verified frame layout are
provided. The LiDAR POST route accepts already-decoded payloads; it does not read
CAN hardware. Per-site ingest APIs, unmatched-record timeout handling, stored-sync
QA reporting, coordinate reprojection, and fused consumer endpoints are implemented.

Historical fusion reads the configured thermal and HSI `temporary_dir` folders
and writes `fused_records.json`, `fused_records.csv`, and `qa_summary.json` under
`fusion.archive_dir/{site_id}` (default: `data/fused_archive/{site_id}`). Matched
records are paired once each within `fusion.time_tolerance_s`; QA failures are
included in the QA summary and quarantine buffer.

Interactive API docs available at `http://localhost:8000/docs` (Swagger UI, auto-generated by FastAPI).

---

## Docker Deployment

The repository does not currently include a `Dockerfile`; run the service locally
using the setup and run instructions above, or add a deployment definition before
building a container image.

---

## Troubleshooting

| Problem                                         | Cause                                                                | Fix                                                                                                                                                                                |
| ----------------------------------------------- | -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `python-can not installed - skipping`         | Missing CAN library                                                  | `pip install python-can`                                                                                                                                                         |
| CAN bus open failed                             | Wrong channel name or interface not up                               | On Linux:`sudo ip link set can0 up type can bitrate 250000`                                                                                                                      |
| Thermal poller reports HTTP 404                 | The camera is reachable, but the configured API route is unavailable | For a FLIR AX8, use `/api/spot/1.json?pretty=true&tempunit=F` with `temperature_field: valueT`; verify the correct spot ID and firmware.                                       |
| Thermal poller connection timeout               | Camera IP/port is unreachable from this PC                           | Verify the camera's current IP, subnet mask, Ethernet/Wi-Fi route, and port 80; a timeout is not fixed by changing the API path.                                                   |
| Thermal poller reports a Modbus request failure | Modbus TCP connection, register read, or response failed             | Confirm `protocol: modbus_tcp`, the camera IP, port 502, register address, and unit ID; install dependencies with `uv sync`.                                                   |
| HSI serial number could not be read             | HSI TCP endpoint did not return its serial response                  | Verify the configured IP/port 7892 and camera network; the poller now retries serial lookup while running.                                                                         |
| Sensor Monitor shows a sensor as offline        | No successful acquisition status has arrived recently                | Check that acquisition is enabled for both sensors and verify the configured camera IPs, ports, and PC network routes. Status is process-local and becomes stale after 30 seconds. |
| Captured Images tab is empty                    | No supported image files were found in configured scan folders       | Check the sensor `image_dir` and `temporary_dir` values and copy/export captures there. HAIP `.img` raw files need a JPEG/PNG or other browser-readable export for preview.  |
| `git push` rejected (non-fast-forward)        | Remote has commits you don't have locally                            | `git pull --rebase origin main`, resolve conflicts, then push                                                                                                                    |
| Fused records always empty                      | Timestamps not within`time_tolerance_s`                            | Increase tolerance in`sites.yaml` or check sensor clock sync                                                                                                                     |

---

## Contributing

1. Create a feature branch: `git checkout -b feature/your-feature`
2. Make changes inside the relevant root module (`src/...`)
3. Run the tests: `uv run python -m unittest discover -s tests -p "test_*.py"`
4. Start the platform locally: `uv run python main.py`
5. Commit: `git commit -m "Description of change"`
6. Push: `git push origin feature/your-feature`
7. Open a Pull Request against `main`
