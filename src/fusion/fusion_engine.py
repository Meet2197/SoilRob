import json
import logging
import math
import shutil
import threading
import time
from collections import deque
from pathlib import Path
import pandas as pd
from src.qa.qa_protocol import run_qa_pipeline
from src.semantic.alignment import harmonize


logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parents[2]

FUSED_CSV_COLUMNS = (
    "site_id",
    "record_id",
    "sensor_type",
    "timestamp_utc",
    "thermal_timestamp_utc",
    "thermal_record_id",
    "temperature_c",
    "thermal_min_c",
    "thermal_max_c",
    "thermal_avg_c",
    "capture_id",
    "thermal_image_path",
    "thermal_latitude",
    "thermal_longitude",
    "thermal_elevation_m",
    "thermal_crs",
    "hsi_timestamp_utc",
    "hsi_record_id",
    "hsi_gain",
    "hsi_exposure_us",
    "hsi_serial_number",
    "hsi_capture_id",
    "hsi_image_path",
    "hsi_latitude",
    "hsi_longitude",
    "hsi_elevation_m",
    "hsi_crs",
    "latitude",
    "longitude",
    "elevation_m",
    "crs",
    "source_records",
    "time_delta_s",
    "within_tolerance",
    "pairing_override",
    "fused",
    "qa_pass",
)
IMAGE_FILE_SUFFIXES = {
    ".bmp",
    ".hdr",
    ".img",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
}


class FusionEngine:
    def __init__(self, config: dict):
        self.config = config
        self.tolerance_s = config["fusion"]["time_tolerance_s"]
        bufsize = config["fusion"]["buffer_size"]
        self.thermal_buffer: dict[str, deque] = {}
        self.hsi_buffer: dict[str, deque] = {}
        self.lidar_buffer: dict[str, deque] = {}
        self.fused_buffer: deque = deque(maxlen=bufsize)
        self.quarantine_buffer: deque = deque(maxlen=bufsize)
        self.unmatched_buffer: deque = deque(maxlen=bufsize)
        self.qa_reports: deque = deque(maxlen=bufsize)
        self._last_ts: dict[str, float] = {}
        self.lock = threading.Lock()
        self.unmatched_timeout_s = float(
            config["fusion"].get(
                "unmatched_timeout_s",
                max(float(self.tolerance_s) * 2, 5.0),
            )
        )
        self._timeout_stop = threading.Event()
        self._timeout_thread: threading.Thread | None = None

    def _buf(self, store: dict, site_id: str) -> deque:
        if site_id not in store:
            store[site_id] = deque(maxlen=self.config["fusion"]["buffer_size"])
        return store[site_id]

    def _harmonize(self, raw: dict, site_id: str, sensor_type: str, crs: str | None = None) -> dict:
        site_cfg = self.config.get("sites", {}).get(site_id, {})
        source_crs = crs or site_cfg.get("crs_native", "EPSG:4326")
        target_crs = self.config.get("fusion", {}).get("common_crs", source_crs)
        return harmonize(raw, site_id, sensor_type, source_crs, target_crs)

    def start_unmatched_timeout_worker(self, interval_s: float = 1.0) -> None:
        if self._timeout_thread is not None and self._timeout_thread.is_alive():
            return
        self._timeout_stop.clear()

        def expire_records() -> None:
            while not self._timeout_stop.wait(interval_s):
                with self.lock:
                    site_ids = set(self.thermal_buffer) | set(self.hsi_buffer)
                    for site_id in site_ids:
                        self._expire_unmatched(site_id, time.time())

        self._timeout_thread = threading.Thread(
            target=expire_records,
            name="fusion-unmatched-timeout",
            daemon=True,
        )
        self._timeout_thread.start()

    def stop_unmatched_timeout_worker(self) -> None:
        self._timeout_stop.set()
        if self._timeout_thread is not None:
            self._timeout_thread.join(timeout=2.0)
            self._timeout_thread = None

    def _expire_unmatched(self, site_id: str, now_utc: float) -> None:
        for sensor_type, store in (
            ("thermal", self.thermal_buffer),
            ("hsi", self.hsi_buffer),
        ):
            buffer = self._buf(store, site_id)
            while buffer and now_utc - buffer[0]["timestamp_utc"] >= self.unmatched_timeout_s:
                record = buffer.popleft()
                self.unmatched_buffer.append({
                    "site_id": site_id,
                    "sensor_type": sensor_type,
                    "timestamp_utc": record["timestamp_utc"],
                    "record": record,
                    "reason": "timestamp_match_timeout",
                })

    def _sensor_dirs(self, site_id: str, sensor_type: str) -> tuple[Path, Path]:
        site_cfg = self.config.get("sites", {}).get(site_id, {})
        sensor_cfg = site_cfg.get(sensor_type, {})
        temp_dir = Path(sensor_cfg.get("temporary_dir", f"data/{sensor_type}_temp/{site_id}"))
        eval_dir = Path(sensor_cfg.get("evaluation_dir", f"data/{sensor_type}_evaluation/{site_id}"))
        try:
            temp_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, PermissionError):
            temp_dir = BASE_DIR / "data" / f"{sensor_type}_temp" / site_id
            temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            eval_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, PermissionError):
            eval_dir = BASE_DIR / "data" / f"{sensor_type}_evaluation" / site_id
            eval_dir.mkdir(parents=True, exist_ok=True)
        return temp_dir, eval_dir

    def _image_dir(self, site_id: str, sensor_type: str) -> Path:
        site_cfg = self.config.get("sites", {}).get(site_id, {})
        sensor_cfg = site_cfg.get(sensor_type, {})
        image_dir = Path(
            sensor_cfg.get("image_dir", f"data/images/{site_id}/{sensor_type}")
        )
        try:
            image_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, PermissionError):
            image_dir = BASE_DIR / "data" / "images" / site_id / sensor_type
            image_dir.mkdir(parents=True, exist_ok=True)
        return image_dir

    def _persist_sensor_image(self, site_id: str, sensor_type: str, raw: dict) -> None:
        image_path = raw.get("image_path")
        if not image_path:
            capture_id = raw.get("capture_id")
            if not capture_id:
                return
            image_dir = self._image_dir(site_id, sensor_type)
            site_cfg = self.config.get("sites", {}).get(site_id, {})
            sensor_cfg = site_cfg.get(sensor_type, {})
            source_dir_value = sensor_cfg.get("image_source_dir")
            source_files = []
            if source_dir_value:
                source_dir = Path(source_dir_value).expanduser()
                if source_dir.is_dir():
                    source_files = [
                        path
                        for path in source_dir.iterdir()
                        if path.is_file()
                        and capture_id in path.name
                        and path.suffix.lower() in IMAGE_FILE_SUFFIXES
                    ]
            for source_file in source_files:
                destination = image_dir / source_file.name
                if source_file.resolve() != destination.resolve():
                    shutil.copy2(source_file, destination)

            primary_image = next(
                (path for path in source_files if path.suffix.lower() == ".img"),
                None,
            )
            if primary_image is None:
                for suffix in (".tif", ".tiff", ".png", ".jpg", ".jpeg", ".bmp"):
                    primary_image = next(
                        (
                            path for path in source_files
                            if path.suffix.lower() == suffix
                        ),
                        None,
                    )
                    if primary_image is not None:
                        break
            if primary_image is not None:
                image_path = str(image_dir / primary_image.name)
                raw["image_path"] = image_path

            for suffix in (".img", ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".bmp"):
                candidate = image_dir / f"{capture_id}{suffix}"
                if not image_path and candidate.is_file():
                    image_path = str(candidate)
                    raw["image_path"] = image_path
                    break
            if not image_path:
                return

        source = Path(str(image_path)).expanduser()
        if not source.is_file():
            if source.suffix.lower() in IMAGE_FILE_SUFFIXES:
                logger.warning(
                    "[%s] %s image file does not exist: %s",
                    site_id,
                    sensor_type,
                    source,
                )
                raw["image_path"] = None
            return

        destination_dir = self._image_dir(site_id, sensor_type)
        image_dir_resolved = destination_dir.resolve()
        if source.resolve().parent == image_dir_resolved:
            destination = source
        else:
            timestamp = raw.get("timestamp_utc") or 0.0
            capture_id = raw.get("capture_id") or int(float(timestamp) * 1000)
            destination = destination_dir / (
                f"{site_id}_{sensor_type}_{capture_id}_{source.name}"
            )
        if source.resolve() != destination.resolve():
            shutil.copy2(source, destination)
        if source.suffix.lower() == ".img":
            header_source = source.with_suffix(".hdr")
            if header_source.is_file():
                header_destination = destination.with_suffix(".hdr")
                if header_source.resolve() != header_destination.resolve():
                    shutil.copy2(header_source, header_destination)
        raw["image_path"] = str(destination)

    def _persist_raw_record(self, site_id: str, sensor_type: str, raw: dict) -> dict:
        persisted = dict(raw)
        self._image_dir(site_id, sensor_type)
        self._persist_sensor_image(site_id, sensor_type, persisted)
        temp_dir, _ = self._sensor_dirs(site_id, sensor_type)
        timestamp = persisted.get("timestamp_utc") or 0.0
        filename = f"{sensor_type}_{int(float(timestamp) * 1000)}.json"
        with (temp_dir / filename).open("w", encoding="utf-8") as handle:
            json.dump(persisted, handle, sort_keys=True, indent=2)
        self.export_site_qa_log(site_id, sensor_type)
        return persisted

    def export_site_qa_log(self, site_id: str, sensor_type: str) -> pd.DataFrame:
        temp_dir, eval_dir = self._sensor_dirs(site_id, sensor_type)
        source_dir = temp_dir
        rows = []
        for json_path in sorted(source_dir.glob("*.json")):
            try:
                with json_path.open("r", encoding="utf-8") as handle:
                    raw = json.load(handle)
            except (json.JSONDecodeError, OSError):
                continue

            timestamp = raw.get("timestamp_utc")
            if raw.get("temperature_c") is not None:
                temp_value = float(raw["temperature_c"])
            elif raw.get("thermal_temperature") is not None:
                temp_value = float(raw["thermal_temperature"])
            elif raw.get("temp_f") is not None:
                temp_value = (float(raw["temp_f"]) - 32.0) * 5.0 / 9.0
            else:
                temp_value = None
            qa_cfg = self.config.get("sites", {}).get(site_id, {}).get(sensor_type, {}).get("qa", {})
            if not qa_cfg:
                qa_cfg = self.config.get("qa", {})

            passed = True
            summary_parts = []
            if temp_value is not None:
                lower = qa_cfg.get("min_temperature_c")
                upper = qa_cfg.get("max_temperature_c")
                if lower is not None and temp_value < lower:
                    passed = False
                    summary_parts.append(f"below min {lower}C")
                if upper is not None and temp_value > upper:
                    passed = False
                    summary_parts.append(f"above max {upper}C")
            if not summary_parts:
                summary_parts.append("within thresholds")

            rows.append({
                "site_id": site_id,
                "sensor_type": sensor_type,
                "timestamp_utc": timestamp,
                "record_id": raw.get("record_id") or json_path.stem,
                "temperature_c": temp_value,
                "qa_pass": passed,
                "qa_summary": "; ".join(summary_parts),
            })

        csv_path = eval_dir / f"{site_id}_{sensor_type}_qa_log.csv"
        eval_dir.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame(rows)
        if not frame.empty:
            frame = frame.sort_values("timestamp_utc")
        frame.to_csv(csv_path, index=False)
        return frame

    def add_thermal(self, site_id: str, raw: dict, crs: str = "EPSG:4326"):
        persisted = self._persist_raw_record(site_id, "thermal", raw)
        rec = self._harmonize(persisted, site_id, "thermal", crs)
        with self.lock:
            self._buf(self.thermal_buffer, site_id).append(rec)
            self._try_fuse(site_id)

    def add_hsi(self, site_id: str, raw: dict, crs: str = "EPSG:4326"):
        persisted = self._persist_raw_record(site_id, "hsi", raw)
        rec = self._harmonize(persisted, site_id, "hsi", crs)
        with self.lock:
            self._buf(self.hsi_buffer, site_id).append(rec)
            self._try_fuse(site_id)

    def add_lidar(self, site_id: str, raw: dict, crs: str = "EPSG:4326") -> None:
        persisted = self._persist_raw_record(site_id, "lidar", raw)
        record = {
            **persisted,
            "site_id": site_id,
            "sensor_type": "lidar",
            "crs": crs,
        }
        with self.lock:
            self._buf(self.lidar_buffer, site_id).append(record)

    def synchronize_stored_data(self, site_id: str) -> dict:
        """Fuse stored thermal and HSI records into the configured archive."""
        site_cfg = self.config.get("sites", {}).get(site_id)
        if site_cfg is None:
            raise ValueError(f"Unknown site: {site_id}")

        thermal_dir, _ = self._sensor_dirs(site_id, "thermal")
        hsi_dir, _ = self._sensor_dirs(site_id, "hsi")
        thermal_image_dir = self._image_dir(site_id, "thermal")
        hsi_image_dir = self._image_dir(site_id, "hsi")

        def load_records(
            source_dir: Path, sensor_type: str
        ) -> list[tuple[float, dict, str]]:
            records = []
            for json_path in sorted(source_dir.glob("*.json")):
                try:
                    with json_path.open("r", encoding="utf-8") as handle:
                        raw = json.load(handle)
                    timestamp = raw.get("timestamp_utc")
                    if isinstance(timestamp, bool):
                        continue
                    timestamp = float(timestamp)
                    if not math.isfinite(timestamp):
                        continue
                except (json.JSONDecodeError, OSError, TypeError, ValueError, AttributeError):
                    continue
                record_id = str(raw.get("record_id") or json_path.stem)
                self._persist_sensor_image(site_id, sensor_type, raw)
                records.append((timestamp, raw, record_id))
            return sorted(records, key=lambda record: record[0])

        thermal_records = load_records(thermal_dir, "thermal")
        hsi_records = load_records(hsi_dir, "hsi")
        crs = site_cfg.get("crs_native", "EPSG:4326")
        tolerance_s = float(self.tolerance_s)
        fusion_config = self.config.get("fusion", {})
        configured_overrides = fusion_config.get("pair_overrides", {}).get(
            site_id, {}
        )
        if not isinstance(configured_overrides, dict):
            raise ValueError(f"Fusion pair_overrides for {site_id} must be a mapping")

        thermal_by_id = {record[2]: record for record in thermal_records}
        hsi_by_id = {record[2]: record for record in hsi_records}
        override_max_delta_s = float(
            fusion_config.get("pair_override_max_delta_s", tolerance_s)
        )
        override_pairs = {}
        reserved_hsi_ids = set()
        for thermal_id, hsi_id in configured_overrides.items():
            if thermal_id not in thermal_by_id:
                logger.warning(
                    "[%s] Ignoring pair override because thermal record is missing: %s",
                    site_id,
                    thermal_id,
                )
                continue
            if hsi_id not in hsi_by_id:
                logger.warning(
                    "[%s] Ignoring pair override because HSI record is missing: %s",
                    site_id,
                    hsi_id,
                )
                continue
            if hsi_id in reserved_hsi_ids:
                raise ValueError(
                    f"Fusion pair override reuses HSI record: {hsi_id}"
                )
            thermal_record = thermal_by_id[thermal_id]
            hsi_record = hsi_by_id[hsi_id]
            time_delta_s = hsi_record[0] - thermal_record[0]
            if abs(time_delta_s) > override_max_delta_s:
                raise ValueError(
                    f"Fusion pair override exceeds {override_max_delta_s}s: "
                    f"{thermal_id} to {hsi_id} ({time_delta_s:.3f}s)"
                )
            override_pairs[thermal_id] = hsi_record
            reserved_hsi_ids.add(hsi_id)

        available_hsi_records = [
            record for record in hsi_records if record[2] not in reserved_hsi_ids
        ]
        fused_records = []
        matched_hsi_records = set()
        hsi_pair_by_thermal_record = {}
        hsi_index = 0

        # Consuming the earliest eligible HSI record gives one-to-one matches
        # while preserving the maximum number of pairs for sorted timestamps.
        for thermal_timestamp, thermal_raw, thermal_id in thermal_records:
            is_override = thermal_id in override_pairs
            if is_override:
                hsi_timestamp, hsi_raw, hsi_id = override_pairs[thermal_id]
            else:
                while (
                    hsi_index < len(available_hsi_records)
                    and available_hsi_records[hsi_index][0]
                    < thermal_timestamp - tolerance_s
                ):
                    hsi_index += 1
                if hsi_index >= len(available_hsi_records):
                    continue

                hsi_timestamp, hsi_raw, hsi_id = available_hsi_records[hsi_index]
                if hsi_timestamp > thermal_timestamp + tolerance_s:
                    continue
                hsi_index += 1

            thermal = self._harmonize(thermal_raw, site_id, "thermal", crs)
            hsi = self._harmonize(hsi_raw, site_id, "hsi", crs)
            fused = {
                **hsi,
                **{
                    field: thermal[field]
                    for field in (
                        "temperature_c",
                        "thermal_min_c",
                        "thermal_max_c",
                        "thermal_avg_c",
                    )
                    if thermal[field] is not None
                },
                "sensor_type": "fused_thermal_hsi",
                "record_id": f"{site_id}_fused_{hsi_timestamp:.6f}",
                "source_records": {"thermal": thermal_id, "hsi": hsi_id},
                "thermal_timestamp_utc": thermal_timestamp,
                "hsi_timestamp_utc": hsi_timestamp,
                "time_delta_s": hsi_timestamp - thermal_timestamp,
                "pairing_override": is_override,
            }
            fused_records.append(fused)
            matched_hsi_records.add(id(hsi_raw))
            hsi_pair_by_thermal_record[id(thermal_raw)] = (
                hsi_timestamp,
                hsi_raw,
                hsi_id,
                is_override,
            )

        stored_qa_reports = []
        qa_by_thermal_id = {}
        for fused in fused_records:
            report = self._qa_and_store(site_id, fused)
            fused["qa_pass"] = report["overall_pass"]
            stored_qa_reports.append(report)
            source_records = fused.get("source_records", {})
            qa_by_thermal_id[source_records.get("thermal")] = report["overall_pass"]

        archive_root = Path(
            self.config.get("fusion", {}).get("archive_dir", "data/fused_archive")
        )
        output_dir = archive_root / site_id
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / "fused_records.json"
        with output_file.open("w", encoding="utf-8") as handle:
            json.dump(fused_records, handle, sort_keys=True, indent=2)
        qa_summary_file = output_dir / "qa_summary.json"
        with qa_summary_file.open("w", encoding="utf-8") as handle:
            json.dump(stored_qa_reports, handle, sort_keys=True, indent=2)

        csv_file = output_dir / "fused_records.csv"
        tabular_rows = []

        for thermal_timestamp, thermal_raw, thermal_id in thermal_records:
            matched_hsi = hsi_pair_by_thermal_record.get(id(thermal_raw))
            hsi_timestamp = matched_hsi[0] if matched_hsi is not None else None
            hsi_raw = matched_hsi[1] if matched_hsi is not None else {}
            hsi_id = matched_hsi[2] if matched_hsi is not None else None
            is_override = matched_hsi[3] if matched_hsi is not None else False
            time_delta_s = (
                hsi_timestamp - thermal_timestamp
                if hsi_timestamp is not None
                else None
            )
            matched = matched_hsi is not None

            thermal_harmonized = self._harmonize(
                thermal_raw, site_id, "thermal", crs
            )
            hsi_harmonized = self._harmonize(
                hsi_raw, site_id, "hsi", crs
            ) if matched_hsi is not None else {}

            tabular_rows.append({
                "site_id": site_id,
                "record_id": thermal_id,
                "sensor_type": "fused_thermal_hsi" if matched else "thermal",
                "timestamp_utc": thermal_timestamp,
                "thermal_timestamp_utc": thermal_timestamp,
                "thermal_record_id": thermal_id,
                "temperature_c": thermal_harmonized.get("temperature_c"),
                "thermal_min_c": thermal_harmonized.get("thermal_min_c"),
                "thermal_max_c": thermal_harmonized.get("thermal_max_c"),
                "thermal_avg_c": thermal_harmonized.get("thermal_avg_c"),
                "capture_id": thermal_raw.get("capture_id"),
                "thermal_image_path": thermal_harmonized.get("thermal_image_path"),
                "thermal_latitude": thermal_harmonized.get("latitude"),
                "thermal_longitude": thermal_harmonized.get("longitude"),
                "thermal_elevation_m": thermal_harmonized.get("elevation_m"),
                "thermal_crs": thermal_harmonized.get("crs"),
                "hsi_timestamp_utc": hsi_timestamp,
                "hsi_record_id": hsi_id,
                "hsi_gain": hsi_harmonized.get("hsi_gain"),
                "hsi_exposure_us": hsi_harmonized.get("hsi_exposure_us"),
                "hsi_serial_number": hsi_harmonized.get("hsi_serial_number"),
                "hsi_image_path": hsi_harmonized.get("hsi_image_path"),
                "hsi_capture_id": hsi_harmonized.get("hsi_capture_id"),
                "hsi_latitude": hsi_harmonized.get("latitude"),
                "hsi_longitude": hsi_harmonized.get("longitude"),
                "hsi_elevation_m": hsi_harmonized.get("elevation_m"),
                "hsi_crs": hsi_harmonized.get("crs"),
                "latitude": thermal_harmonized.get("latitude")
                if thermal_harmonized.get("latitude") is not None
                else hsi_harmonized.get("latitude"),
                "longitude": thermal_harmonized.get("longitude")
                if thermal_harmonized.get("longitude") is not None
                else hsi_harmonized.get("longitude"),
                "elevation_m": thermal_harmonized.get("elevation_m")
                if thermal_harmonized.get("elevation_m") is not None
                else hsi_harmonized.get("elevation_m"),
                "crs": thermal_harmonized.get("crs") or hsi_harmonized.get("crs"),
                "source_records": json.dumps({
                    "thermal": thermal_id,
                    "hsi": hsi_id,
                }, sort_keys=True) if matched else None,
                "time_delta_s": time_delta_s,
                "within_tolerance": (
                    matched and abs(time_delta_s) <= tolerance_s
                ),
                "pairing_override": is_override,
                "fused": matched,
                "qa_pass": qa_by_thermal_id.get(thermal_id) if matched else None,
            })

        for hsi_timestamp, hsi_raw, hsi_id in hsi_records:
            if id(hsi_raw) in matched_hsi_records:
                continue
            hsi_harmonized = self._harmonize(hsi_raw, site_id, "hsi", crs)
            tabular_rows.append({
                "site_id": site_id,
                "record_id": hsi_id,
                "sensor_type": "hsi",
                "timestamp_utc": hsi_timestamp,
                "thermal_timestamp_utc": None,
                "thermal_record_id": None,
                "temperature_c": None,
                "thermal_min_c": None,
                "thermal_max_c": None,
                "thermal_avg_c": None,
                "capture_id": None,
                "thermal_image_path": None,
                "thermal_latitude": None,
                "thermal_longitude": None,
                "thermal_elevation_m": None,
                "thermal_crs": None,
                "hsi_timestamp_utc": hsi_timestamp,
                "hsi_record_id": hsi_id,
                "hsi_gain": hsi_harmonized.get("hsi_gain"),
                "hsi_exposure_us": hsi_harmonized.get("hsi_exposure_us"),
                "hsi_serial_number": hsi_harmonized.get("hsi_serial_number"),
                "hsi_image_path": hsi_harmonized.get("hsi_image_path"),
                "hsi_capture_id": hsi_harmonized.get("hsi_capture_id"),
                "hsi_latitude": hsi_harmonized.get("latitude"),
                "hsi_longitude": hsi_harmonized.get("longitude"),
                "hsi_elevation_m": hsi_harmonized.get("elevation_m"),
                "hsi_crs": hsi_harmonized.get("crs"),
                "latitude": hsi_harmonized.get("latitude"),
                "longitude": hsi_harmonized.get("longitude"),
                "elevation_m": hsi_harmonized.get("elevation_m"),
                "crs": hsi_harmonized.get("crs"),
                "source_records": None,
                "time_delta_s": None,
                "within_tolerance": False,
                "pairing_override": False,
                "fused": False,
                "qa_pass": None,
            })

        pd.DataFrame(tabular_rows, columns=FUSED_CSV_COLUMNS).to_csv(
            csv_file, index=False
        )

        return {
            "site_id": site_id,
            "thermal_count": len(thermal_records),
            "hsi_count": len(hsi_records),
            "matched_count": len(fused_records),
            "unmatched_thermal_count": len(thermal_records) - len(fused_records),
            "unmatched_hsi_count": len(hsi_records) - len(fused_records),
            "output_dir": str(output_dir),
            "output_file": str(output_file),
            "csv_file": str(csv_file),
            "qa_summary_file": str(qa_summary_file),
            "thermal_image_dir": str(thermal_image_dir),
            "hsi_image_dir": str(hsi_image_dir),
        }

    def _try_fuse(self, site_id: str):
        t_buf = self._buf(self.thermal_buffer, site_id)
        h_buf = self._buf(self.hsi_buffer, site_id)
        while t_buf and h_buf:
            thermal = t_buf[0]
            hsi = h_buf[0]
            delta = thermal["timestamp_utc"] - hsi["timestamp_utc"]
            if abs(delta) <= self.tolerance_s:
                t = t_buf.popleft()
                h = h_buf.popleft()
                fused = {
                    **h,
                    **{
                        key: value
                        for key, value in t.items()
                        if key in (
                            "temperature_c",
                            "thermal_min_c",
                            "thermal_max_c",
                            "thermal_avg_c",
                        )
                    },
                }
                fused["sensor_type"] = "fused_thermal_hsi"
                fused["record_id"] = f"{site_id}_fused_{fused['timestamp_utc']}"
                fused["thermal_timestamp_utc"] = t["timestamp_utc"]
                fused["hsi_timestamp_utc"] = h["timestamp_utc"]
                fused["time_delta_s"] = delta
                fused["pairing_override"] = False
                self._qa_and_store(site_id, fused)
            elif delta < 0:
                self.unmatched_buffer.append({
                    "site_id": site_id,
                    "sensor_type": "thermal",
                    "timestamp_utc": thermal["timestamp_utc"],
                    "record": t_buf.popleft(),
                    "reason": "outside_timestamp_tolerance",
                })
            else:
                self.unmatched_buffer.append({
                    "site_id": site_id,
                    "sensor_type": "hsi",
                    "timestamp_utc": hsi["timestamp_utc"],
                    "record": h_buf.popleft(),
                    "reason": "outside_timestamp_tolerance",
                })

    def _qa_and_store(self, site_id: str, fused: dict) -> dict:
        history_df = pd.DataFrame(list(self.fused_buffer)) if self.fused_buffer else pd.DataFrame()
        required = ["timestamp_utc", "temperature_c", "hsi_serial_number", "crs"]
        report = run_qa_pipeline(
            fused, history_df, self.config, self._last_ts.get(site_id),
            required_fields=[f for f in required if f in fused], numeric_field="temperature_c"
        )
        self.qa_reports.append(report)
        self._last_ts[site_id] = fused["timestamp_utc"]

        if report["overall_pass"]:
            self.fused_buffer.append(fused)
        else:
            self.quarantine_buffer.append({"record": fused, "qa": report})
        return report

    def latest(self):
        return self.fused_buffer[-1] if self.fused_buffer else None

    def history(self, n: int = 100):
        return list(self.fused_buffer)[-n:]

    def qa_summary(self, n: int = 50):
        return list(self.qa_reports)[-n:]