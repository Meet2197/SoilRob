import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
import yaml

from src.fusion.fusion_engine import FusionEngine
from src.ui.haip_dashboard import scheduler
from src.adapters.sensor_status import get_statuses


# ============================================================
# FastAPI application
# ============================================================

app = FastAPI(
    title="SoilRob Fusion API",
    description="Multi-sensor soil data fusion and quality-assurance API",
    version="1.0.0",
)


# ============================================================
# Shared FusionEngine instance
# ============================================================

# Injected by main.py:
#
#     unified_api.engine = engine
#
engine: FusionEngine | None = None


# ============================================================
# Helper functions
# ============================================================

def get_engine() -> FusionEngine:
    """
    Return the active FusionEngine.

    Raises HTTP 503 if the application has not been
    initialized by main.py yet.
    """

    if engine is None:
        raise HTTPException(
            status_code=503,
            detail="FusionEngine is not initialized",
        )

    return engine


def json_safe(value: Any) -> Any:
    """
    Convert common pandas / NumPy values into JSON-safe values.
    """

    if value is None:
        return None

    # pandas / NumPy scalar values
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, TypeError):
            pass

    # dictionaries
    if isinstance(value, dict):
        return {
            str(key): json_safe(val)
            for key, val in value.items()
        }

    # lists / tuples
    if isinstance(value, (list, tuple)):
        return [
            json_safe(item)
            for item in value
        ]

    return value


# ============================================================
# HAIP-style UI + image scheduling
# ============================================================

UI_PATH = Path(__file__).resolve().parents[2] / "ui" / "haip_dashboard.html"
DASHBOARD_PATH = Path(__file__).resolve().parents[2] / "ui" / "data_fusion_dashboard.html"
SENSOR_MONITOR_PATH = Path(__file__).resolve().parents[2] / "ui" / "sensor_monitor_dashboard.html"
BASE_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = BASE_DIR / "config" / "sites.yaml"

DASHBOARD_LANES = [
    {
        "name": "Inject — Site A/B/C",
        "status": "partial",
        "items": [
            {"name": "Timer / trigger", "status": "done", "detail": "Thermal and HSI pollers run on configured intervals."},
            {"name": "Poll FLIR AX8", "status": "done", "detail": "Thermal poller supports HTTP and Modbus TCP."},
            {"name": "Read LiDAR CAN 0x123/0x124", "status": "todo", "detail": "A verified CAN channel and payload layout are not configured, so hardware polling remains blocked."},
            {"name": "Trigger BlackBullet V2 scan", "status": "done", "detail": "HSI poller triggers captures and records acknowledgements."},
            {"name": "Thermal / HSI frame events", "status": "done", "detail": "Adapters pass readings to the fusion engine through callbacks."},
        ],
    },
    {
        "name": "Short-Term API per site",
        "status": "done",
        "items": [
            {"name": "POST /ingest/thermal/{site_id}", "status": "done", "detail": "Validates and stores a timestamped thermal reading."},
            {"name": "POST /ingest/lidar/{site_id}", "status": "done", "detail": "Accepts timestamped CAN-decoded LiDAR payloads into a per-site buffer."},
            {"name": "POST /ingest/hsi/{site_id}", "status": "done", "detail": "Validates and stores a timestamped HSI capture record."},
            {"name": "Per-site short-term buffer", "status": "done", "detail": "Readings are persisted to per-site JSON folders and held in bounded in-memory buffers."},
        ],
    },
    {
        "name": "Sync & QA — Automated",
        "status": "done",
        "items": [
            {"name": "Match timestamps", "status": "done", "detail": "Stored thermal/HSI records are paired within the configured tolerance."},
            {"name": "Emit unmatched on timeout", "status": "done", "detail": "A timeout worker emits expired live records; stored sync archives unmatched rows."},
            {"name": "Run QA protocol", "status": "done", "detail": "Live and stored matched pairs run QA and persist reports with trial archives."},
            {"name": "Flag and quarantine failures", "status": "done", "detail": "Failed live fused records are retained in the quarantine buffer."},
        ],
    },
    {
        "name": "Cross-Site Semantic Alignment",
        "status": "done",
        "items": [
            {"name": "Map fields to canonical schema", "status": "done", "detail": "Site-specific thermal and HSI field names are harmonized."},
            {"name": "Convert units", "status": "done", "detail": "Fahrenheit and Kelvin temperature fields are converted to Celsius."},
            {"name": "Reproject to common CRS", "status": "done", "detail": "Coordinates are transformed to fusion.common_crs when source and target CRS differ."},
        ],
    },
    {
        "name": "Unified API / Publish",
        "status": "done",
        "items": [
            {"name": "Build FusedRecord", "status": "done", "detail": "Matched thermal/HSI values are combined into a fused record."},
            {"name": "Store fused records", "status": "done", "detail": "Live results are buffered and stored-sync results are archived as JSON/CSV."},
            {"name": "Expose fused and QA endpoints", "status": "done", "detail": "Latest, history, and QA summary routes use the BPMN endpoint names."},
            {"name": "Consumer dashboard", "status": "done", "detail": "This page presents trial archives and implementation gaps."},
        ],
    },
]


def _ingest_record(sensor_type: str, site_id: str, payload: dict) -> dict:
    active_engine = get_engine()
    site_cfg = active_engine.config.get("sites", {}).get(site_id)
    if site_cfg is None:
        raise HTTPException(status_code=404, detail=f"Unknown site: {site_id}")
    if not payload:
        raise HTTPException(status_code=422, detail="A non-empty JSON object is required")
    timestamp = payload.get("timestamp_utc")
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        raise HTTPException(status_code=422, detail="timestamp_utc must be a finite number")
    try:
        timestamp = float(timestamp)
    except (OverflowError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="timestamp_utc must be a finite number") from exc
    if not math.isfinite(timestamp):
        raise HTTPException(status_code=422, detail="timestamp_utc must be a finite number")
    payload = {**payload, "timestamp_utc": timestamp}

    crs = site_cfg.get("crs_native", "EPSG:4326")
    if sensor_type == "thermal":
        active_engine.add_thermal(site_id, payload, crs)
        store = active_engine.thermal_buffer
    elif sensor_type == "hsi":
        active_engine.add_hsi(site_id, payload, crs)
        store = active_engine.hsi_buffer
    else:
        active_engine.add_lidar(site_id, payload, crs)
        store = active_engine.lidar_buffer
    with active_engine.lock:
        buffered_count = len(store.get(site_id, ()))
    return {
        "status": "accepted",
        "site_id": site_id,
        "sensor_type": sensor_type,
        "buffered_count": buffered_count,
    }


@app.post("/ingest/thermal/{site_id}", status_code=202)
def ingest_thermal(site_id: str, payload: dict):
    return _ingest_record("thermal", site_id, payload)


@app.post("/ingest/hsi/{site_id}", status_code=202)
def ingest_hsi(site_id: str, payload: dict):
    return _ingest_record("hsi", site_id, payload)


@app.post("/ingest/lidar/{site_id}", status_code=202)
def ingest_lidar(site_id: str, payload: dict):
    return _ingest_record("lidar", site_id, payload)


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _is_true(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes"}


def _optional_bool(value: Any) -> bool | None:
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    return None


def _build_dashboard_data(config: dict, active_engine: FusionEngine | None, base_dir: Path) -> dict:
    sites_config = config.get("sites", {})
    archive_value = config.get("fusion", {}).get("archive_dir", "data/fused_archive")
    archive_dir = Path(archive_value)
    if not archive_dir.is_absolute():
        archive_dir = base_dir / archive_dir

    sites = []
    sample_rows = []
    image_qa_count = 0
    image_qa_pass_count = 0
    sensor_qa_count = 0
    sensor_qa_pass_count = 0
    sync_qa_count = 0
    sync_qa_pass_count = 0
    capture_runs = []

    for site_id in sites_config:
        archive_path = archive_dir / site_id / "fused_records.csv"
        rows = _read_csv(archive_path)
        fused_rows = [row for row in rows if _is_true(row.get("fused"))]
        sync_qa_rows = [
            row for row in rows
            if row.get("qa_pass", "").strip().lower() in {"true", "false", "1", "0"}
        ]
        sync_qa_count += len(sync_qa_rows)
        sync_qa_pass_count += sum(int(_is_true(row.get("qa_pass"))) for row in sync_qa_rows)
        timestamps = [
            value for value in (_number(row.get("timestamp_utc")) for row in rows)
            if value is not None
        ]
        temperature_readings = [
            (timestamp, temperature)
            for row in rows
            if (timestamp := _number(row.get("timestamp_utc"))) is not None
            and (temperature := _number(row.get("temperature_c"))) is not None
        ]
        sites.append({
            "site_id": site_id,
            "archive_rows": len(rows),
            "matched_count": len(fused_rows),
            "unmatched_count": len(rows) - len(fused_rows),
            "qa_pass_count": sum(int(_is_true(row.get("qa_pass"))) for row in sync_qa_rows),
            "qa_report_count": len(sync_qa_rows),
            "latest_timestamp": max(timestamps) if timestamps else None,
            "latest_temperature_c": (
                max(temperature_readings, key=lambda reading: reading[0])[1]
                if temperature_readings else None
            ),
            "archive_present": archive_path.is_file(),
        })

        for row in rows:
            sample_rows.append({
                "site_id": site_id,
                "record_id": row.get("record_id") or "",
                "sensor_type": row.get("sensor_type") or "",
                "timestamp_utc": _number(row.get("timestamp_utc")),
                "temperature_c": _number(row.get("temperature_c")),
                "time_delta_s": _number(row.get("time_delta_s")),
                "fused": _is_true(row.get("fused")),
                "within_tolerance": _is_true(row.get("within_tolerance")),
                "pairing_override": _is_true(row.get("pairing_override")),
                "qa_pass": _optional_bool(row.get("qa_pass")),
                "crs": row.get("crs") or "",
            })

        for qa_path in (base_dir / "data" / "qa").glob(f"*_{site_id}.csv"):
            for row in _read_csv(qa_path):
                if "qa_pass" in row:
                    image_qa_count += 1
                    image_qa_pass_count += int(_is_true(row.get("qa_pass")))

        for sensor_type in ("thermal", "hsi"):
            qa_path = (
                base_dir / "data" / f"{sensor_type}_evaluation" / site_id
                / f"{site_id}_{sensor_type}_qa_log.csv"
            )
            for row in _read_csv(qa_path):
                if "qa_pass" in row:
                    sensor_qa_count += 1
                    sensor_qa_pass_count += int(_is_true(row.get("qa_pass")))

        manifest_path = base_dir / "data" / "capture_trials" / site_id / "latest.json"
        if manifest_path.is_file():
            with manifest_path.open("r", encoding="utf-8") as file:
                manifest = json.load(file)
            if not isinstance(manifest, dict) or not isinstance(manifest.get("started_at"), str):
                raise ValueError(f"Invalid capture manifest: {manifest_path}")
            capture_runs.append(manifest)

    latest_capture = max(capture_runs, key=lambda run: run["started_at"]) if capture_runs else None

    sample_rows.sort(
        key=lambda row: row["timestamp_utc"] if row["timestamp_utc"] is not None else float("-inf"),
        reverse=True,
    )
    archive_rows = sum(site["archive_rows"] for site in sites)
    matched_count = sum(site["matched_count"] for site in sites)

    live = {
        "available": active_engine is not None,
        "thermal_buffer_count": 0,
        "hsi_buffer_count": 0,
        "lidar_buffer_count": 0,
        "fused_count": 0,
        "quarantine_count": 0,
        "unmatched_count": 0,
        "qa_report_count": 0,
        "qa_pass_count": 0,
    }
    if active_engine is not None:
        with active_engine.lock:
            live.update({
                "thermal_buffer_count": sum(len(records) for records in active_engine.thermal_buffer.values()),
                "hsi_buffer_count": sum(len(records) for records in active_engine.hsi_buffer.values()),
                "lidar_buffer_count": sum(len(records) for records in active_engine.lidar_buffer.values()),
                "fused_count": len(active_engine.fused_buffer),
                "quarantine_count": len(active_engine.quarantine_buffer),
                "unmatched_count": len(active_engine.unmatched_buffer),
                "qa_report_count": len(active_engine.qa_reports),
                "qa_pass_count": sum(
                    int(bool(report.get("overall_pass")))
                    for report in active_engine.qa_reports
                ),
            })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "lanes": DASHBOARD_LANES,
        "summary": {
            "lane_count": len(DASHBOARD_LANES),
            "completed_lanes": sum(lane["status"] == "done" for lane in DASHBOARD_LANES),
            "remaining_lanes": sum(lane["status"] != "done" for lane in DASHBOARD_LANES),
            "archive_rows": archive_rows,
            "matched_count": matched_count,
            "unmatched_count": archive_rows - matched_count,
            "match_rate_percent": round(matched_count * 100 / archive_rows, 1) if archive_rows else 0,
            "image_qa_count": image_qa_count,
            "image_qa_pass_count": image_qa_pass_count,
            "sensor_qa_count": sensor_qa_count,
            "sensor_qa_pass_count": sensor_qa_pass_count,
            "sync_qa_count": sync_qa_count,
            "sync_qa_pass_count": sync_qa_pass_count,
        },
        "sites": sites,
        "samples": sample_rows[:20],
        "latest_capture": latest_capture,
        "live": live,
    }


@app.on_event("startup")
def initialize_engine_from_archives():
    global engine
    if engine is not None:
        return
    if not CONFIG_PATH.is_file():
        raise FileNotFoundError(f"Configuration file not found: {CONFIG_PATH}")
    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file)
    except yaml.YAMLError as exc:
        raise RuntimeError(f"Invalid dashboard configuration: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("sites"), dict):
        raise ValueError("Dashboard configuration must include a sites mapping")

    active_engine = FusionEngine(config)
    active_engine.start_unmatched_timeout_worker()
    for site_id in config["sites"]:
        active_engine.synchronize_stored_data(site_id)
    engine = active_engine


@app.on_event("shutdown")
def stop_engine_timeout_worker():
    if engine is not None:
        engine.stop_unmatched_timeout_worker()


@app.get("/ui/dashboard", response_class=FileResponse)
def data_fusion_dashboard():
    if not DASHBOARD_PATH.is_file():
        raise HTTPException(status_code=404, detail="Data fusion dashboard not found")
    return FileResponse(DASHBOARD_PATH)


@app.get("/dashboard/data")
def data_fusion_dashboard_data():
    if engine is not None:
        config = engine.config
    else:
        if not CONFIG_PATH.is_file():
            raise HTTPException(status_code=500, detail="Dashboard configuration not found")
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as file:
                config = yaml.safe_load(file)
        except yaml.YAMLError as exc:
            raise HTTPException(status_code=500, detail=f"Invalid dashboard configuration: {exc}") from exc
        if not isinstance(config, dict):
            raise HTTPException(status_code=500, detail="Dashboard configuration must be a YAML mapping")
    return _build_dashboard_data(config, engine, BASE_DIR)


@app.get("/ui/sensor-monitor", response_class=FileResponse)
def sensor_monitor_dashboard():
    if not SENSOR_MONITOR_PATH.is_file():
        raise HTTPException(status_code=404, detail="Sensor monitor dashboard not found")
    return FileResponse(SENSOR_MONITOR_PATH)


def _sensor_image_directories(config: dict) -> list[tuple[str, Path]]:
    directories: list[tuple[str, Path]] = []
    for site_id, site_cfg in config.get("sites", {}).items():
        for sensor_type in ("thermal", "hsi"):
            sensor_cfg = site_cfg.get(sensor_type, {})
            for key in ("image_dir", "temporary_dir"):
                configured = sensor_cfg.get(key)
                if configured:
                    directories.append((sensor_type, Path(configured)))
    directories.extend([
        ("thermal", BASE_DIR / "data" / "thermal_temp"),
        ("hsi", BASE_DIR / "data" / "hsi_temp"),
        ("hsi", BASE_DIR / "data" / "haip_ui"),
        ("thermal", BASE_DIR / "data" / "thermal_evaluation"),
    ])
    return directories


@app.get("/api/sensor-monitor/data")
def sensor_monitor_data():
    if engine is not None:
        config = engine.config
    else:
        if not CONFIG_PATH.is_file():
            return {"status": "ok", "sensors": get_statuses(), "images": []}
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file)

    images: list[dict[str, Any]] = []
    allowed_extensions = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
    seen: set[str] = set()
    for sensor_type, directory in _sensor_image_directories(config):
        if not directory.exists():
            continue
        for image_path in sorted(
            directory.rglob("*"),
            key=lambda path: path.stat().st_mtime if path.is_file() else 0,
            reverse=True,
        ):
            if not image_path.is_file() or image_path.suffix.lower() not in allowed_extensions:
                continue
            absolute = str(image_path.resolve())
            if absolute in seen:
                continue
            seen.add(absolute)
            relative_name = image_path.name
            try:
                modified = datetime.fromtimestamp(
                    image_path.stat().st_mtime,
                    timezone.utc,
                ).isoformat()
            except OSError:
                modified = None
            images.append({
                "sensor_type": sensor_type,
                "filename": relative_name,
                "path": str(image_path),
                "url": f"/api/sensor-monitor/image/{sensor_type}/{relative_name}",
                "modified_at": modified,
            })

    return {
        "status": "ok",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "interval_s": float(config.get("fusion", {}).get("acquisition_interval_s", 10.0)),
        "sensors": get_statuses(),
        "images": images[:200],
    }


@app.get("/api/sensor-monitor/image/{sensor_type}/{filename}")
def sensor_monitor_image(sensor_type: str, filename: str):
    if sensor_type not in {"thermal", "hsi"}:
        raise HTTPException(status_code=404, detail="Unknown sensor type")

    if engine is not None:
        config = engine.config
    elif CONFIG_PATH.is_file():
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file)
    else:
        config = {}

    for configured_sensor, directory in _sensor_image_directories(config):
        if configured_sensor != sensor_type or not directory.exists():
            continue
        candidate = directory.rglob(filename)
        for image_path in candidate:
            if image_path.is_file():
                return FileResponse(image_path)
    raise HTTPException(status_code=404, detail="Image not found")


@app.get("/ui/haip", response_class=FileResponse)
def haip_ui():
    if not UI_PATH.exists():
        raise HTTPException(status_code=404, detail="HAIP UI not found")
    return FileResponse(UI_PATH)


@app.post("/api/haip/schedule")
def start_haip_schedule(payload: dict):
    site_id = str(payload.get("site_id", "site_A"))
    mode = str(payload.get("capture_mode", "snapshot"))
    interval_s = float(payload.get("interval_s", 30.0))
    exposure_us = int(payload.get("exposure_us", 7000))
    gain = float(payload.get("gain", 10.0))
    scheduler.start(site_id=site_id, mode=mode, interval_s=interval_s, exposure_us=exposure_us, gain=gain)
    return {
        "status": "ok",
        "site_id": site_id,
        "capture_mode": mode,
        "interval_s": interval_s,
        "exposure_us": exposure_us,
        "gain": gain,
    }


@app.post("/api/haip/stop")
def stop_haip_schedule(payload: dict | None = None):
    site_id = str((payload or {}).get("site_id", "site_A"))
    mode = str((payload or {}).get("capture_mode", "snapshot"))
    scheduler.stop(site_id=site_id, mode=mode)
    return {"status": "stopped", "site_id": site_id, "capture_mode": mode}


@app.get("/api/haip/latest")
def latest_haip_images():
    return {"status": "ok", "images": scheduler.latest_images()}


@app.post("/api/fusion/synchronize/{site_id}")
def synchronize_stored_data(site_id: str):
    active_engine = get_engine()
    try:
        result = active_engine.synchronize_stored_data(site_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", **result}


# ============================================================
# Root
# ============================================================

@app.get("/")
def root():
    """
    Basic API information.
    """

    return {
        "name": "SoilRob Fusion API",
        "version": app.version,
        "status": "running",
        "engine_initialized": engine is not None,
    }


# ============================================================
# Health
# ============================================================

@app.get("/health")
def health():
    """
    Application health status.
    """

    active_engine = engine is not None

    return {
        "status": "ok" if active_engine else "degraded",
        "engine_initialized": active_engine,
    }


# ============================================================
# Latest fused record
# ============================================================

@app.get("/fused/latest")
@app.get("/latest")
def latest():
    """
    Return the most recent QA-approved fused record.
    """

    active_engine = get_engine()

    record = active_engine.latest()

    if record is None:
        return {
            "status": "no_data",
            "record": None,
        }

    return {
        "status": "ok",
        "record": json_safe(record),
    }


# ============================================================
# Fusion history
# ============================================================

@app.get("/fused/history")
@app.get("/history")
def history(
    n: int = Query(
        default=100,
        ge=1,
        le=10000,
        description="Number of recent fused records to return",
    )
):
    """
    Return recent QA-approved fused records.
    """

    active_engine = get_engine()

    records = active_engine.history(n)

    return {
        "status": "ok",
        "count": len(records),
        "records": json_safe(records),
    }


# ============================================================
# QA reports
# ============================================================

@app.get("/qa/summary")
@app.get("/qa")
def qa_summary(
    n: int = Query(
        default=50,
        ge=1,
        le=10000,
        description="Number of recent QA reports to return",
    )
):
    """
    Return recent quality-assurance reports.
    """

    active_engine = get_engine()

    reports = active_engine.qa_summary(n)

    return {
        "status": "ok",
        "count": len(reports),
        "reports": json_safe(reports),
    }


# ============================================================
# API status / statistics
# ============================================================

@app.get("/status")
def status():
    """
    Return a compact operational status of the fusion system.
    """

    active_engine = get_engine()

    latest_record = active_engine.latest()
    history_records = active_engine.history(1)
    qa_reports = active_engine.qa_summary(1)

    return {
        "status": "running",
        "engine_initialized": True,
        "has_fused_data": latest_record is not None,
        "fused_record_count": len(active_engine.fused_buffer),
        "quarantine_record_count": len(active_engine.quarantine_buffer),
        "unmatched_record_count": len(active_engine.unmatched_buffer),
        "thermal_buffer_count": sum(len(records) for records in active_engine.thermal_buffer.values()),
        "hsi_buffer_count": sum(len(records) for records in active_engine.hsi_buffer.values()),
        "lidar_buffer_count": sum(len(records) for records in active_engine.lidar_buffer.values()),
        "qa_report_count": len(active_engine.qa_reports),
        "latest_timestamp": (
            latest_record.get("timestamp_utc")
            if latest_record
            else None
        ),
        "latest_qa_report": (
            json_safe(qa_reports[-1])
            if qa_reports
            else None
        ),
    }


# ============================================================
# Quarantine records
# ============================================================

@app.get("/quarantine")
def quarantine(
    n: int = Query(
        default=50,
        ge=1,
        le=10000,
        description="Number of recent quarantined records to return",
    )
):
    """
    Return records that failed QA validation.
    """

    active_engine = get_engine()

    records = list(active_engine.quarantine_buffer)[-n:]

    return {
        "status": "ok",
        "count": len(records),
        "records": json_safe(records),
    }
