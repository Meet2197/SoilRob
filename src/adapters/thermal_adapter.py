import threading
import logging
import math
import inspect
import requests
import struct
from datetime import datetime, timezone
from pathlib import Path

from src.adapters.sensor_status import update_status

logger = logging.getLogger(__name__)

IMAGE_CONTENT_TYPES = {"image/jpeg": ".jpg", "jpeg": ".jpg"}


class ThermalPoller(threading.Thread):
    def __init__(
        self,
        site_id: str,
        ip: str,
        port: int,
        poll_hz: float,
        callback,
        endpoint: str = "/api/spot/1.json?pretty=true&tempunit=F",
        temperature_field: str = "valueT",
        validity_field: str | None = None,
        validity_value: str = "=",
        timeout_s: float = 2.0,
        protocol: str = "http",
        modbus_register_address: int = 1018,
        modbus_unit_id: int = 1,
        image_endpoint: str | None = None,
        image_dir: str | Path | None = None,
        image_timeout_s: float = 10.0,
    ):
        super().__init__(daemon=True)
        if protocol not in {"http", "modbus_tcp"}:
            raise ValueError(f"Unsupported thermal protocol: {protocol!r}")
        if image_endpoint and not image_dir:
            raise ValueError("image_dir is required when image_endpoint is configured")
        self.site_id = site_id
        self.ip = ip
        self.port = port
        self.base_url = f"http://{ip}:{port}"
        self.endpoint = "/" + endpoint.lstrip("/")
        self.image_endpoint = (
            "/" + image_endpoint.lstrip("/") if image_endpoint else None
        )
        self.image_dir = Path(image_dir) if image_dir else None
        self.temperature_field = temperature_field
        self.validity_field = validity_field
        self.validity_value = validity_value
        self.timeout_s = timeout_s
        self.image_timeout_s = image_timeout_s
        self.protocol = protocol
        self.modbus_register_address = modbus_register_address
        self.modbus_unit_id = modbus_unit_id
        self.interval = 1.0 / max(poll_hz, 0.1)
        self.callback = callback
        self._stop_event = threading.Event()
        self._offline = False
        self._failure_count = 0

    def _read_spot_temperature(
        self,
        timestamp_utc: float | None = None,
        capture_id: str | None = None,
    ) -> dict | None:
        if self.protocol == "modbus_tcp":
            return self._read_modbus_temperature()

        url = f"{self.base_url}{self.endpoint}"
        try:
            resp = requests.get(url, timeout=self.timeout_s)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("response must be a JSON object")
            if (
                self.validity_field
                and data.get(self.validity_field) != self.validity_value
            ):
                logger.warning(
                    "[ThermalPoller:%s] skipping invalid spot reading: %s=%r",
                    self.site_id,
                    self.validity_field,
                    data.get(self.validity_field),
                )
                return None
            temperature = data.get(self.temperature_field)
            if temperature is None:
                raise ValueError(
                    f"response does not contain configured field "
                    f"{self.temperature_field!r}"
                )
            if isinstance(temperature, bool):
                raise ValueError("temperature value must be numeric")
            temperature = float(temperature)
            if not math.isfinite(temperature):
                raise ValueError("temperature value must be finite")
            if self._offline:
                logger.info("[ThermalPoller:%s] camera connection restored", self.site_id)
            self._offline = False
            self._failure_count = 0
            timestamp = (
                float(timestamp_utc)
                if timestamp_utc is not None
                else datetime.now(timezone.utc).timestamp()
            )
            capture_id = capture_id or f"{self.site_id}_{int(timestamp * 1000)}"
            reading = {
                "temp_f": temperature,
                "timestamp_utc": timestamp,
                "capture_id": capture_id,
            }
            image_path = self._save_current_image(capture_id)
            if image_path is not None:
                reading["image_path"] = image_path
            return reading
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 404:
                self._record_failure(
                    f"endpoint not found (HTTP 404) at {url}; camera responded, "
                    "check thermal.spot_endpoint against the camera API"
                )
            else:
                self._record_failure(f"HTTP request failed for {url}: {exc}")
            return None
        except requests.RequestException as exc:
            self._record_failure(f"camera request failed for {url}: {exc}")
            return None
        except (TypeError, ValueError) as exc:
            self._record_failure(f"invalid response from {url}: {exc}")
            return None

    def _save_current_image(self, capture_id: str) -> str | None:
        if self.image_endpoint is None or self.image_dir is None:
            return None

        url = f"{self.base_url}{self.image_endpoint}"
        try:
            response = requests.get(url, timeout=self.image_timeout_s)
            response.raise_for_status()
            content_type = (
                response.headers.get("Content-Type", "")
                .split(";", maxsplit=1)[0]
                .strip()
                .lower()
            )
            suffix = IMAGE_CONTENT_TYPES.get(content_type)
            if suffix is None:
                raise ValueError(
                    f"unsupported image content type {content_type!r}"
                )
            if not response.content.startswith(b"\xff\xd8"):
                raise ValueError("camera image response is not a valid JPEG")

            self.image_dir.mkdir(parents=True, exist_ok=True)
            image_path = self.image_dir / f"{capture_id}{suffix}"
            image_path.write_bytes(response.content)
            return str(image_path)
        except (requests.RequestException, OSError, ValueError) as exc:
            logger.warning(
                "[ThermalPoller:%s] current image capture failed at %s: %s",
                self.site_id,
                url,
                exc,
            )
            return None

    @staticmethod
    def _decode_modbus_float(registers: list[int]) -> float:
        if len(registers) != 2 or any(not 0 <= value <= 0xFFFF for value in registers):
            raise ValueError("temperature must be encoded in two 16-bit registers")
        raw = (registers[1] << 16) | registers[0]
        return struct.unpack(">f", struct.pack(">I", raw))[0]

    def _read_modbus_temperature(
        self,
        timestamp_utc: float | None = None,
        capture_id: str | None = None,
    ) -> dict | None:
        from pymodbus.client import ModbusTcpClient
        from pymodbus.exceptions import ModbusException

        client = ModbusTcpClient(self.ip, port=self.port, timeout=self.timeout_s)
        try:
            if not client.connect():
                raise ConnectionError(f"could not connect to {self.ip}:{self.port}")

            read_registers = client.read_holding_registers
            parameters = inspect.signature(read_registers).parameters
            args = [self.modbus_register_address]
            kwargs = {}
            if "count" in parameters:
                kwargs["count"] = 8
            else:
                args.append(8)

            for unit_parameter in ("device_id", "slave", "unit"):
                if unit_parameter in parameters:
                    kwargs[unit_parameter] = self.modbus_unit_id
                    break

            response = read_registers(*args, **kwargs)
            if (
                response is None
                or not hasattr(response, "isError")
                or response.isError()
                or not hasattr(response, "registers")
            ):
                raise ValueError("camera returned a Modbus error response")
            registers = response.registers
            if len(registers) < 8:
                raise ValueError(
                    f"expected 8 temperature registers, received {len(registers)}"
                )

            temperatures = [
                self._decode_modbus_float(registers[index:index + 2])
                for index in range(0, 8, 2)
            ]
            if not all(math.isfinite(value) for value in temperatures):
                raise ValueError("camera returned a non-finite temperature")

            spot, box_min, box_max, box_avg = temperatures
            if not -10.0 <= spot <= 200.0:
                swapped = [
                    self._decode_modbus_float(registers[index:index + 2][::-1])
                    for index in range(0, 8, 2)
                ]
                if not all(math.isfinite(value) for value in swapped):
                    raise ValueError("camera returned a non-finite temperature")
                spot, box_min, box_max, box_avg = swapped
            if not -10.0 <= spot <= 200.0:
                raise ValueError(f"spot temperature is outside valid range: {spot}")

            if self._offline:
                logger.info("[ThermalPoller:%s] camera connection restored", self.site_id)
            self._offline = False
            self._failure_count = 0
            timestamp = (
                float(timestamp_utc)
                if timestamp_utc is not None
                else datetime.now(timezone.utc).timestamp()
            )
            capture_id = capture_id or f"{self.site_id}_{int(timestamp * 1000)}"
            return {
                "thermal_temperature": spot,
                "box1_min_c": box_min,
                "box1_max_c": box_max,
                "box1_avg_c": box_avg,
                "timestamp_utc": timestamp,
                "capture_id": capture_id,
            }
        except (ModbusException, OSError, TypeError, ValueError, struct.error) as exc:
            self._record_failure(f"Modbus request failed for {self.ip}:{self.port}: {exc}")
            return None
        finally:
            client.close()

    def _record_failure(self, reason: str) -> None:
        self._failure_count += 1
        if not self._offline:
            logger.warning("[ThermalPoller:%s] %s", self.site_id, reason)
            self._offline = True
        elif self._failure_count == 10:
            logger.warning(
                "[ThermalPoller:%s] still failing after %d attempts: %s",
                self.site_id,
                self._failure_count,
                reason,
            )

    def run(self):
        while not self._stop_event.is_set():
            reading = self._read_spot_temperature()
            if reading:
                self.callback(self.site_id, reading)
            retry_interval = min(self.interval * (2 ** min(self._failure_count, 5)), 60.0)
            self._stop_event.wait(retry_interval)

    def stop(self):
        self._stop_event.set()

    def acquire(
        self,
        timestamp_utc: float,
        capture_id: str,
    ) -> dict | None:
        """Acquire one reading using the coordinator's shared timestamp."""
        if self.protocol == "modbus_tcp":
            reading = self._read_modbus_temperature(timestamp_utc, capture_id)
        else:
            reading = self._read_spot_temperature(timestamp_utc, capture_id)
        if reading:
            update_status(
                self.site_id,
                "thermal",
                connected=True,
                working=True,
                taking_data=False,
                last_capture_timestamp=timestamp_utc,
                detail="Thermal reading captured",
            )
            self.callback(self.site_id, reading)
        else:
            update_status(
                self.site_id,
                "thermal",
                connected=not self._offline,
                working=False,
                taking_data=False,
                detail="Thermal acquisition failed",
            )
        return reading