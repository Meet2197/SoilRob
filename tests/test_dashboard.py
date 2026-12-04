import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
from src.api.unified_api import _build_dashboard_data, _ingest_record, app
from src.fusion.fusion_engine import FusionEngine
from src.semantic.alignment import harmonize


class DashboardTests(unittest.TestCase):
    def test_dashboard_summarizes_archives_and_qa_trials(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            archive_dir = base / "data" / "fused_archive" / "site_A"
            archive_dir.mkdir(parents=True)
            archive_path = archive_dir / "fused_records.csv"
            with archive_path.open("w", encoding="utf-8", newline="") as file:
                writer = csv.DictWriter(
                    file,
                    fieldnames=("site_id", "record_id", "sensor_type", "timestamp_utc", "temperature_c", "fused", "time_delta_s", "within_tolerance", "pairing_override", "qa_pass", "crs"),
                )
                writer.writeheader()
                writer.writerow({
                    "site_id": "site_A",
                    "record_id": "thermal-1",
                    "sensor_type": "thermal",
                    "timestamp_utc": "100",
                    "temperature_c": "22.5",
                    "fused": "False",
                    "crs": "EPSG:4326",
                })
                writer.writerow({
                    "site_id": "site_A",
                    "record_id": "fused-1",
                    "sensor_type": "fused_thermal_hsi",
                    "timestamp_utc": "101",
                    "temperature_c": "23.5",
                    "fused": "True",
                    "time_delta_s": "0.5",
                    "within_tolerance": "False",
                    "pairing_override": "True",
                    "qa_pass": "False",
                    "crs": "EPSG:4326",
                })
                writer.writerow({
                    "site_id": "site_A",
                    "record_id": "hsi-2",
                    "sensor_type": "hsi",
                    "timestamp_utc": "102",
                    "fused": "False",
                    "crs": "EPSG:4326",
                })

            qa_dir = base / "data" / "qa"
            qa_dir.mkdir(parents=True)
            (qa_dir / "hsi_site_A.csv").write_text(
                "site_id,qa_pass\nsite_A,True\nsite_A,False\n",
                encoding="utf-8",
            )
            evaluation_dir = base / "data" / "hsi_evaluation" / "site_A"
            evaluation_dir.mkdir(parents=True)
            (evaluation_dir / "site_A_hsi_qa_log.csv").write_text(
                "site_id,qa_pass\nsite_A,True\n",
                encoding="utf-8",
            )
            manifest_dir = base / "data" / "capture_trials" / "site_A"
            manifest_dir.mkdir(parents=True)
            (manifest_dir / "latest.json").write_text(
                json.dumps({
                    "site_id": "site_A",
                    "started_at": "2026-12-03T10:00:00+01:00",
                    "finished_at": "2026-12-03T10:10:00+01:00",
                    "duration_seconds": 600,
                    "thermal_count": 60,
                    "hsi_count": 8,
                }),
                encoding="utf-8",
            )

            payload = _build_dashboard_data(
                {
                    "sites": {"site_A": {}, "site_B": {}},
                    "fusion": {"archive_dir": "data/fused_archive"},
                },
                None,
                base,
            )

        self.assertEqual(payload["summary"]["lane_count"], 5)
        self.assertEqual(payload["summary"]["completed_lanes"], 4)
        self.assertEqual(payload["summary"]["remaining_lanes"], 1)
        self.assertEqual(payload["summary"]["archive_rows"], 3)
        self.assertEqual(payload["summary"]["matched_count"], 1)
        self.assertEqual(payload["summary"]["unmatched_count"], 2)
        self.assertEqual(payload["summary"]["image_qa_count"], 2)
        self.assertEqual(payload["summary"]["image_qa_pass_count"], 1)
        self.assertEqual(payload["summary"]["sensor_qa_count"], 1)
        self.assertEqual(payload["summary"]["sensor_qa_pass_count"], 1)
        self.assertEqual(payload["latest_capture"]["thermal_count"], 60)
        self.assertEqual(len(payload["samples"]), 3)
        fused_sample = next(
            sample for sample in payload["samples"]
            if sample["record_id"] == "fused-1"
        )
        self.assertTrue(fused_sample["fused"])
        self.assertFalse(fused_sample["within_tolerance"])
        self.assertTrue(fused_sample["pairing_override"])
        self.assertFalse(fused_sample["qa_pass"])
        self.assertEqual(payload["sites"][0]["latest_temperature_c"], 23.5)
        self.assertFalse(payload["live"]["available"])
        self.assertEqual(payload["sites"][1]["archive_rows"], 0)

    def test_bpmn_api_aliases_are_registered(self):
        routes = {route.path for route in app.routes}
        self.assertTrue({
            "/ui/dashboard",
            "/dashboard/data",
            "/ingest/thermal/{site_id}",
            "/ingest/hsi/{site_id}",
            "/ingest/lidar/{site_id}",
            "/fused/latest",
            "/fused/history",
            "/qa/summary",
        }.issubset(routes))

    def test_ingest_endpoint_persists_lidar_payload_and_checks_timestamp(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            engine = FusionEngine({
                "fusion": {"time_tolerance_s": 1.0, "buffer_size": 10},
                "sites": {
                    "site_A": {
                        "crs_native": "EPSG:4326",
                        "lidar": {
                            "temporary_dir": str(base / "lidar"),
                            "evaluation_dir": str(base / "lidar_qa"),
                            "image_dir": str(base / "lidar_images"),
                        },
                    }
                },
            })
            with patch("src.api.unified_api.engine", engine):
                result = _ingest_record(
                    "lidar",
                    "site_A",
                    {"timestamp_utc": 100.0, "can_id": 0x123, "data": [1, 2, 3]},
                )
                with self.assertRaises(HTTPException) as error:
                    _ingest_record("lidar", "site_A", {"timestamp_utc": "invalid"})

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["buffered_count"], 1)
        self.assertEqual(error.exception.status_code, 422)

    def test_harmonize_reprojects_coordinates_to_requested_crs(self):
        record = harmonize(
            {"timestamp_utc": 1.0, "latitude": 1.0, "longitude": 1.0},
            "site_A",
            "thermal",
            "EPSG:4326",
            "EPSG:3857",
        )

        self.assertEqual(record["crs"], "EPSG:3857")
        self.assertAlmostEqual(record["longitude"], 111319.49, places=1)
        self.assertAlmostEqual(record["latitude"], 111325.14, places=1)


if __name__ == "__main__":
    unittest.main()
