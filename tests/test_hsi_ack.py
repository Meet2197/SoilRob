import struct
import unittest
from unittest.mock import patch

from src.adapters.hsi_adapter import HSIPoller


class HsiAckValidationTests(unittest.TestCase):
    def test_acquire_accepts_shared_synchronized_timestamp(self):
        received = []
        poller = HSIPoller(
            "site_A",
            "camera",
            7892,
            1.0,
            10000,
            callback=lambda site_id, reading: received.append((site_id, reading)),
        )
        poller._serial_number = "3014-00005"

        with patch.object(poller, "_trigger_hsi_image", return_value=True):
            reading = poller.acquire(1796290000.123, "site_A_shared_capture")

        self.assertEqual(reading["timestamp_utc"], 1796290000.123)
        self.assertEqual(reading["capture_id"], "site_A_shared_capture")
        self.assertEqual(received[0][1], reading)

    def test_direct_haip_16_byte_trigger_ack_is_accepted(self):
        packet = struct.pack("<bbhIIi", 1, 0, 8, 0, 0, 123456789)
        self.assertTrue(HSIPoller._is_successful_ack_packet(packet))

    def test_live_haip_direct_trigger_ack_is_accepted(self):
        packet = bytes.fromhex("00000800020000000000000000000000")
        self.assertTrue(HSIPoller._is_successful_ack_packet(packet))

    def test_trigger_ack_packet_is_accepted(self):
        packet = struct.pack("<i", 16) + struct.pack("<bbhIIi", 1, 0, 8, 0, 0, 123456789)
        self.assertTrue(HSIPoller._is_successful_ack_packet(packet))

    def test_trigger_ack_packet_rejects_non_trigger_response(self):
        packet = struct.pack("<i", 16) + struct.pack("<bbhIIi", 1, 0, 3, 0, 0, 123456789)
        self.assertFalse(HSIPoller._is_successful_ack_packet(packet))

    def test_trigger_ack_packet_rejects_invalid_length(self):
        self.assertFalse(HSIPoller._is_successful_ack_packet(b"short"))


if __name__ == "__main__":
    unittest.main()
