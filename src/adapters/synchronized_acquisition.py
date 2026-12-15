import logging
import threading
import time
from datetime import datetime, timezone

from src.adapters.sensor_status import set_acquisition_phase, update_status

logger = logging.getLogger(__name__)


class SynchronizedAcquisitionPoller(threading.Thread):
    """Triggers thermal and HSI acquisitions concurrently at a fixed UTC cadence."""

    def __init__(
        self,
        site_id: str,
        thermal_poller,
        hsi_poller,
        interval_s: float,
    ):
        super().__init__(daemon=True)
        self.site_id = site_id
        self.thermal_poller = thermal_poller
        self.hsi_poller = hsi_poller
        self.interval_s = max(float(interval_s), 0.1)
        self._stop_event = threading.Event()

    def run(self):
        if hasattr(self.hsi_poller, "prepare"):
            self.hsi_poller.prepare()

        self._run_cycle()

        while not self._stop_event.is_set():
            now = datetime.now(timezone.utc).timestamp()
            next_tick = (
                (now // self.interval_s) + 1
            ) * self.interval_s
            delay = max(0.0, next_tick - now)
            if self._stop_event.wait(delay):
                break
            if not self._stop_event.is_set():
                self._run_cycle()

    def _run_cycle(self):
        timestamp_utc = datetime.now(timezone.utc).timestamp()
        capture_id = f"{self.site_id}_{int(timestamp_utc * 1000)}"
        update_status(
            self.site_id,
            "thermal",
            connected=True,
            working=True,
            taking_data=True,
        )
        update_status(
            self.site_id,
            "hsi",
            connected=True,
            working=True,
            taking_data=True,
        )
        threads = [
            threading.Thread(
                target=self._safe_acquire,
                args=(self.thermal_poller, timestamp_utc, capture_id),
                daemon=True,
            ),
            threading.Thread(
                target=self._safe_acquire,
                args=(self.hsi_poller, timestamp_utc, capture_id),
                daemon=True,
            ),
        ]

        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        set_acquisition_phase(self.site_id, "thermal", False)
        set_acquisition_phase(self.site_id, "hsi", False)

    def _safe_acquire(self, poller, timestamp_utc: float, capture_id: str):
        try:
            poller.acquire(timestamp_utc, capture_id)
        except Exception as exc:
            logger.exception(
                "[SynchronizedAcquisition:%s] %s acquisition failed: %s",
                self.site_id,
                type(poller).__name__,
                exc,
            )

    def stop(self):
        self._stop_event.set()
