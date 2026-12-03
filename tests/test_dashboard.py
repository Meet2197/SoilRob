import csv
import tempfile
import unittest
from pathlib import Path

from src.api.unified_api import _build_dashboard_data, app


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
                    fieldnames=("site_id", "record_id", "sensor_type", "timestamp_utc", "temperature_c", "fused", "time_delta_s", "crs"),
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

            payload = _build_dashboard_data(
                {
                    "sites": {"site_A": {}, "site_B": {}},
                    "fusion": {"archive_dir": "data/fused_archive"},
                },
                None,
                base,
            )

        self.assertEqual(payload["summary"]["lane_count"], 5)
        self.assertEqual(payload["summary"]["completed_lanes"], 1)
        self.assertEqual(payload["summary"]["remaining_lanes"], 4)
        self.assertEqual(payload["summary"]["archive_rows"], 3)
        self.assertEqual(payload["summary"]["matched_count"], 1)
        self.assertEqual(payload["summary"]["unmatched_count"], 2)
        self.assertEqual(payload["summary"]["image_qa_count"], 2)
        self.assertEqual(payload["summary"]["image_qa_pass_count"], 1)
        self.assertEqual(payload["summary"]["sensor_qa_count"], 1)
        self.assertEqual(payload["summary"]["sensor_qa_pass_count"], 1)
        self.assertEqual(len(payload["samples"]), 3)
        self.assertEqual(payload["sites"][0]["latest_temperature_c"], 23.5)
        self.assertFalse(payload["live"]["available"])
        self.assertEqual(payload["sites"][1]["archive_rows"], 0)

    def test_bpmn_api_aliases_are_registered(self):
        routes = {route.path for route in app.routes}
        self.assertTrue({
            "/ui/dashboard",
            "/dashboard/data",
            "/fused/latest",
            "/fused/history",
            "/qa/summary",
        }.issubset(routes))


if __name__ == "__main__":
    unittest.main()
