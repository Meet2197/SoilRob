import tempfile
import time
import unittest
from pathlib import Path

from src.fusion.fusion_engine import FusionEngine


class LiveFusionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        base = Path(self.tempdir.name)
        self.engine = FusionEngine({
            "fusion": {
                "time_tolerance_s": 1.0,
                "unmatched_timeout_s": 0.02,
                "buffer_size": 20,
                "archive_dir": str(base / "archive"),
                "common_crs": "EPSG:4326",
            },
            "sites": {
                "site_A": {
                    "crs_native": "EPSG:4326",
                    "thermal": {
                        "temporary_dir": str(base / "thermal"),
                        "evaluation_dir": str(base / "thermal_qa"),
                        "qa": {
                            "min_temperature_c": -40,
                            "max_temperature_c": 150,
                        },
                    },
                    "hsi": {
                        "temporary_dir": str(base / "hsi"),
                        "evaluation_dir": str(base / "hsi_qa"),
                    },
                },
            },
        })

    def tearDown(self):
        self.engine.stop_unmatched_timeout_worker()
        self.tempdir.cleanup()

    def test_live_matching_emits_out_of_tolerance_records_and_qa_checks_pairs(self):
        self.engine.add_thermal(
            "site_A",
            {"timestamp_utc": 100.0, "temp_f": 68.0},
        )
        self.engine.add_hsi(
            "site_A",
            {"timestamp_utc": 102.0, "serial_number": "BB-1"},
        )

        self.assertEqual(len(self.engine.unmatched_buffer), 1)
        self.assertEqual(
            self.engine.unmatched_buffer[0]["reason"],
            "outside_timestamp_tolerance",
        )

        self.engine.add_thermal(
            "site_A",
            {"timestamp_utc": 103.0, "temp_f": 68.0},
        )

        self.assertEqual(len(self.engine.fused_buffer), 1)
        self.assertEqual(len(self.engine.qa_reports), 1)
        self.assertTrue(self.engine.qa_reports[0]["overall_pass"])

    def test_timeout_worker_emits_sensor_record_when_counterpart_never_arrives(self):
        self.engine.add_thermal(
            "site_A",
            {"timestamp_utc": time.time(), "temp_f": 68.0},
        )
        self.engine.start_unmatched_timeout_worker(interval_s=0.01)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self.engine.lock:
                if self.engine.unmatched_buffer:
                    break
            time.sleep(0.01)
        self.engine.stop_unmatched_timeout_worker()

        self.assertEqual(len(self.engine.thermal_buffer["site_A"]), 0)
        self.assertEqual(len(self.engine.unmatched_buffer), 1)
        self.assertEqual(
            self.engine.unmatched_buffer[0]["reason"],
            "timestamp_match_timeout",
        )


if __name__ == "__main__":
    unittest.main()
