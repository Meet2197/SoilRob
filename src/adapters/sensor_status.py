import threading
import time
from typing import Any


_lock = threading.Lock()
_statuses: dict[str, dict[str, Any]] = {}


def update_status(
    site_id: str,
    sensor_type: str,
    *,
    connected: bool,
    working: bool,
    taking_data: bool,
    last_capture_timestamp: float | None = None,
    capture_count: int | None = None,
    detail: str = "",
) -> None:
    key = f"{site_id}:{sensor_type}"
    with _lock:
        previous = _statuses.get(key, {})
        now = time.time()
        count = capture_count
        if count is None:
            count = int(previous.get("capture_count", 0))
            if last_capture_timestamp is not None:
                count += 1
        _statuses[key] = {
            "site_id": site_id,
            "sensor_type": sensor_type,
            "connected": connected,
            "working": working,
            "taking_data": taking_data,
            "last_capture_timestamp": last_capture_timestamp,
            "capture_count": count,
            "detail": detail,
            "updated_at": now,
        }


def set_acquisition_phase(
    site_id: str,
    sensor_type: str,
    taking_data: bool,
) -> None:
    key = f"{site_id}:{sensor_type}"
    with _lock:
        if key in _statuses:
            _statuses[key]["taking_data"] = taking_data
            _statuses[key]["updated_at"] = time.time()


def get_statuses() -> list[dict[str, Any]]:
    with _lock:
        result = [dict(value) for value in _statuses.values()]
    now = time.time()
    for item in result:
        updated_at = float(item.get("updated_at", 0))
        if item["taking_data"] and now - updated_at > 5:
            item["taking_data"] = False
        if now - updated_at > 30:
            item["connected"] = False
            item["working"] = False
    return result
