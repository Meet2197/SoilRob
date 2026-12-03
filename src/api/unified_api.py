import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
import yaml

from src.fusion.fusion_engine import FusionEngine
from src.ui.haip_dashboard import scheduler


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
BASE_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = BASE_DIR / "config" / "sites.yaml"

DASHBOARD_LANES = [
    {
        "name": "Inject — Site A/B/C",
        "status": "partial",
        "items": [
            {"name": "Timer / trigger", "status": "done", "detail": "Thermal and HSI pollers run on configured intervals."},
            {"name": "Poll FLIR AX8", "status": "done", "detail": "Thermal poller supports HTTP and Modbus TCP."},
            {"name": "Read LiDAR CAN 0x123/0x124", "status": "todo", "detail": "No LiDAR adapter or CAN frame reader is present in this repository."},
            {"name": "Trigger BlackBullet V2 scan", "status": "done", "detail": "HSI poller triggers captures and records acknowledgements."},
            {"name": "Thermal / HSI frame events", "status": "done", "detail": "Adapters pass readings to the fusion engine through callbacks."},
        ],
    },
    {
        "name": "Short-Term API per site",
        "status": "partial",
        "items": [
            {"name": "POST /ingest/thermal/{site_id}", "status": "todo", "detail": "No HTTP thermal ingestion route is registered."},
            {"name": "POST /ingest/lidar/{site_id}", "status": "todo", "detail": "No HTTP LiDAR ingestion route is registered."},
            {"name": "POST /ingest/hsi/{site_id}", "status": "todo", "detail": "No HTTP HSI ingestion route is registered."},
            {"name": "Per-site short-term buffer", "status": "partial", "detail": "Thermal and HSI records are persisted to per-site JSON folders; there is no shared ingest API."},
        ],
    },
    {
        "name": "Sync & QA — Automated",
        "status": "partial",
        "items": [
            {"name": "Match timestamps", "status": "done", "detail": "Stored thermal/HSI records are paired within the configured tolerance."},
            {"name": "Emit unmatched on timeout", "status": "partial", "detail": "Stored sync archives unmatched rows; live buffering has no timeout/flush path."},
            {"name": "Run QA protocol", "status": "partial", "detail": "Live fused pairs run QA; stored trial synchronization does not run the QA pipeline."},
            {"name": "Flag and quarantine failures", "status": "done", "detail": "Failed live fused records are retained in the quarantine buffer."},
        ],
    },
    {
        "name": "Cross-Site Semantic Alignment",
        "status": "partial",
        "items": [
            {"name": "Map fields to canonical schema", "status": "done", "detail": "Site-specific thermal and HSI field names are harmonized."},
            {"name": "Convert units", "status": "done", "detail": "Fahrenheit and Kelvin temperature fields are converted to Celsius."},
            {"name": "Reproject to common CRS", "status": "todo", "detail": "CRS values are validated but coordinates are not transformed."},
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

    for site_id in sites_config:
        archive_path = archive_dir / site_id / "fused_records.csv"
        rows = _read_csv(archive_path)
        fused_rows = [row for row in rows if _is_true(row.get("fused"))]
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
        "fused_count": 0,
        "quarantine_count": 0,
        "qa_report_count": 0,
        "qa_pass_count": 0,
    }
    if active_engine is not None:
        with active_engine.lock:
            live.update({
                "thermal_buffer_count": sum(len(records) for records in active_engine.thermal_buffer.values()),
                "hsi_buffer_count": sum(len(records) for records in active_engine.hsi_buffer.values()),
                "fused_count": len(active_engine.fused_buffer),
                "quarantine_count": len(active_engine.quarantine_buffer),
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
        },
        "sites": sites,
        "samples": sample_rows[:20],
        "live": live,
    }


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
        "fused_record_count": len(
            active_engine.fused_buffer
        ),
        "quarantine_record_count": len(
            active_engine.quarantine_buffer
        ),
        "qa_report_count": len(
            active_engine.qa_reports
        ),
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
