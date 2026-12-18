"""
tests.test_h6076_ble
~~~~~~~~~~~~~~~~~~~~
Unit tests for Milestone 7C: Govee H6076 Bluetooth Low Energy (BLE) alternative.
Tests packet construction, XOR checksum framing, segment geometry, status query framing,
notification parsing, queue subscribers, write characteristic validation,
UnifiedLight protocol adapter, and dry-run execution.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.exc import BleakError

from roomsync.h6076_ble import (
    H6076_WHOLE_DEVICE_MASK,
    _xor_checksum,
    build_power_packet,
    build_brightness_packet,
    build_color_packet,
    build_segment_color_packet,
    build_color_temp_packet,
    build_heartbeat_packet,
    build_status_query,
    parse_status_frame,
    H6076BleDevice,
)
from roomsync.unified import H6076BleLight, UnifiedLight, UnifiedLightingController


class TestH6076BleProtocol(unittest.TestCase):
    """Test low-level packet framing and mathematical invariants."""

    def test_xor_checksum(self):
        # Header 0xAA, Opcode 0x01, 17 zeros -> 0xAA ^ 0x01 = 0xAB
        data = [0xAA, 0x01] + [0] * 17
        self.assertEqual(_xor_checksum(data), 0xAB)

        # Power ON: 0x33 ^ 0x01 ^ 0x01 = 0x33
        data_power_on = [0x33, 0x01, 0x01] + [0] * 16
        self.assertEqual(_xor_checksum(data_power_on), 0x33)

        # Power OFF: 0x33 ^ 0x01 ^ 0x00 = 0x32
        data_power_off = [0x33, 0x01, 0x00] + [0] * 16
        self.assertEqual(_xor_checksum(data_power_off), 0x32)

    def test_power_packets(self):
        pkt_on = build_power_packet(True)
        self.assertEqual(len(pkt_on), 20)
        self.assertEqual(pkt_on[0], 0x33)
        self.assertEqual(pkt_on[1], 0x01)
        self.assertEqual(pkt_on[2], 0x01)
        self.assertEqual(pkt_on[19], 0x33)

        pkt_off = build_power_packet(False)
        self.assertEqual(len(pkt_off), 20)
        self.assertEqual(pkt_off[0], 0x33)
        self.assertEqual(pkt_off[1], 0x01)
        self.assertEqual(pkt_off[2], 0x00)
        self.assertEqual(pkt_off[19], 0x32)

    def test_brightness_packets(self):
        pkt_100 = build_brightness_packet(100)
        self.assertEqual(len(pkt_100), 20)
        self.assertEqual(pkt_100[0], 0x33)
        self.assertEqual(pkt_100[1], 0x04)
        self.assertEqual(pkt_100[2], 100)
        # Checksum: 0x33 ^ 0x04 ^ 100 (0x64) = 0x37 ^ 0x64 = 0x53
        self.assertEqual(pkt_100[19], 0x33 ^ 0x04 ^ 100)

        pkt_0 = build_brightness_packet(0)
        self.assertEqual(pkt_0[2], 0)
        self.assertEqual(pkt_0[19], 0x33 ^ 0x04 ^ 0)

        # Invalid brightness levels
        with self.assertRaises(ValueError):
            build_brightness_packet(-1)
        with self.assertRaises(ValueError):
            build_brightness_packet(101)

    def test_color_packet_framing_and_mask(self):
        # Red with whole-device mask (0x007F)
        pkt_red = build_color_packet(255, 0, 0, mask=H6076_WHOLE_DEVICE_MASK)
        self.assertEqual(len(pkt_red), 20)
        self.assertEqual(pkt_red[0], 0x33)   # Header
        self.assertEqual(pkt_red[1], 0x05)   # Multi cmd
        self.assertEqual(pkt_red[2], 0x15)   # Static color sub
        self.assertEqual(pkt_red[3], 0x01)   # Static color op
        self.assertEqual(pkt_red[4], 255)    # R
        self.assertEqual(pkt_red[5], 0)      # G
        self.assertEqual(pkt_red[6], 0)      # B
        self.assertEqual(pkt_red[7], 0)      # Kelvin MSB
        self.assertEqual(pkt_red[8], 0)      # Kelvin LSB
        self.assertEqual(pkt_red[12], 0x7F)  # Mask low byte (bits 0-6)
        self.assertEqual(pkt_red[13], 0x00)  # Mask high byte
        self.assertEqual(_xor_checksum(pkt_red[:19]), pkt_red[19])

        # Validate channel boundary checks
        with self.assertRaises(ValueError):
            build_color_packet(256, 0, 0)
        with self.assertRaises(ValueError):
            build_color_packet(0, -1, 0)

    def test_segment_color_packet(self):
        # Target segment 1 only -> mask bit 0 = 0x01
        pkt_seg1 = build_segment_color_packet([1], 0, 255, 0)
        self.assertEqual(pkt_seg1[12], 0x01)
        self.assertEqual(pkt_seg1[13], 0x00)

        # Target segments 1, 2, 7 -> bits 0, 1, 6 = 1 + 2 + 64 = 67 (0x43)
        pkt_multi = build_segment_color_packet([1, 2, 7], 0, 0, 255)
        self.assertEqual(pkt_multi[12], 0x43)
        self.assertEqual(pkt_multi[13], 0x00)

        # Invalid segment index
        with self.assertRaises(ValueError):
            build_segment_color_packet([0], 255, 255, 255)
        with self.assertRaises(ValueError):
            build_segment_color_packet([8], 255, 255, 255)

    def test_color_temp_packet(self):
        # 2700K: 0x0A8C -> MSB 0x0A, LSB 0x8C
        pkt_2700 = build_color_temp_packet(2700)
        self.assertEqual(len(pkt_2700), 20)
        self.assertEqual(pkt_2700[4], 0)     # Direct R zeroed
        self.assertEqual(pkt_2700[5], 0)     # Direct G zeroed
        self.assertEqual(pkt_2700[6], 0)     # Direct B zeroed
        self.assertEqual(pkt_2700[7], 0x0A)  # Kelvin MSB
        self.assertEqual(pkt_2700[8], 0x8C)  # Kelvin LSB
        self.assertEqual(pkt_2700[12], 0x7F) # Mask low byte
        self.assertEqual(_xor_checksum(pkt_2700[:19]), pkt_2700[19])

        # Kelvin range boundaries
        with self.assertRaises(ValueError):
            build_color_temp_packet(2699)
        with self.assertRaises(ValueError):
            build_color_temp_packet(6501)

    def test_heartbeat_packet(self):
        pkt_hb = build_heartbeat_packet()
        self.assertEqual(len(pkt_hb), 20)
        self.assertEqual(pkt_hb[0], 0xAA)
        self.assertEqual(pkt_hb[1], 0x01)
        self.assertEqual(pkt_hb[19], 0xAB)

    def test_status_queries(self):
        q_pwr = build_status_query(0x01)
        self.assertEqual(q_pwr[0], 0xAA)
        self.assertEqual(q_pwr[1], 0x01)

        q_seg2 = build_status_query(0xA5, 2)
        self.assertEqual(q_seg2[0], 0xAA)
        self.assertEqual(q_seg2[1], 0xA5)
        self.assertEqual(q_seg2[2], 0x02)


class TestH6076NotificationParsing(unittest.TestCase):
    """Test parsing of incoming 20-byte notification frames."""

    def test_parse_power_notification(self):
        frame_on = bytearray([0xAA, 0x01, 0x01] + [0] * 16)
        frame_on.append(_xor_checksum(frame_on))
        st_on = parse_status_frame(bytes(frame_on))
        self.assertIsNotNone(st_on)
        self.assertEqual(st_on["type"], "power")
        self.assertEqual(st_on["power"], "ON")
        self.assertTrue(st_on["is_on"])

        frame_off = bytearray([0xAA, 0x01, 0x00] + [0] * 16)
        frame_off.append(_xor_checksum(frame_off))
        st_off = parse_status_frame(bytes(frame_off))
        self.assertIsNotNone(st_off)
        self.assertEqual(st_off["power"], "OFF")
        self.assertFalse(st_off["is_on"])

    def test_parse_brightness_notification(self):
        frame = bytearray([0xAA, 0x04, 85] + [0] * 16)
        frame.append(_xor_checksum(frame))
        st = parse_status_frame(bytes(frame))
        self.assertIsNotNone(st)
        self.assertEqual(st["type"], "brightness")
        self.assertEqual(st["brightness"], 85)

    def test_parse_mode_notification(self):
        frame_static = bytearray([0xAA, 0x05, 0x15] + [0] * 16)
        frame_static.append(_xor_checksum(frame_static))
        st = parse_status_frame(bytes(frame_static))
        self.assertIsNotNone(st)
        self.assertEqual(st["mode"], "STATIC_COLOR")

    def test_parse_command_ack_notification(self):
        # 0x33 0x05 0x00 ... (color command ACK)
        frame_ack = bytearray([0x33, 0x05, 0x00] + [0] * 16)
        frame_ack.append(_xor_checksum(frame_ack))
        st_ack = parse_status_frame(bytes(frame_ack))
        self.assertIsNotNone(st_ack)
        self.assertEqual(st_ack["type"], "command_ack")
        self.assertEqual(st_ack["opcode"], 0x05)
        self.assertEqual(st_ack["status"], 0x00)

    def test_parse_segment_page_notification(self):
        # Page 1 (Segments 1-4)
        body = [
            100, 255, 0, 0,    # Seg 1: Red
            100, 0, 255, 0,    # Seg 2: Green
            100, 0, 0, 255,    # Seg 3: Blue
            100, 255, 255, 0,  # Seg 4: Yellow
        ]
        frame_p1 = bytearray([0xAA, 0xA5, 0x01] + body)
        frame_p1.append(_xor_checksum(frame_p1))
        st = parse_status_frame(bytes(frame_p1))
        self.assertIsNotNone(st)
        self.assertEqual(st["page"], 1)
        segs = st["segments"]
        self.assertEqual(len(segs), 4)
        self.assertEqual(segs[1]["rgb"], (255, 0, 0))
        self.assertEqual(segs[2]["rgb"], (0, 255, 0))
        self.assertEqual(segs[3]["rgb"], (0, 0, 255))
        self.assertEqual(segs[4]["rgb"], (255, 255, 0))

        # Page 2 (Segments 5-7 + slot 4 unused)
        body_p2 = [
            100, 0, 255, 255,  # Seg 5: Cyan
            100, 255, 0, 255,  # Seg 6: Magenta
            100, 255, 255, 255,# Seg 7: White
            0, 0, 0, 0,        # Slot 4 (unused)
        ]
        frame_p2 = bytearray([0xAA, 0xA5, 0x02] + body_p2)
        frame_p2.append(_xor_checksum(frame_p2))
        st_p2 = parse_status_frame(bytes(frame_p2))
        self.assertIsNotNone(st_p2)
        self.assertEqual(len(st_p2["segments"]), 3)
        self.assertEqual(st_p2["segments"][5]["rgb"], (0, 255, 255))
        self.assertEqual(st_p2["segments"][6]["rgb"], (255, 0, 255))
        self.assertEqual(st_p2["segments"][7]["rgb"], (255, 255, 255))

    def test_corrupted_frame_rejected(self):
        # Invalid checksum
        bad_cs = bytes([0xAA, 0x01, 0x01] + [0] * 16 + [0x00])
        self.assertIsNone(parse_status_frame(bad_cs))

        # Truncated length
        short_frame = bytes([0xAA, 0x01, 0x01])
        self.assertIsNone(parse_status_frame(short_frame))


class TestH6076DeviceLifecycle(unittest.IsolatedAsyncioTestCase):
    """Test H6076BleDevice connection lifecycle, queues, and characteristic validation."""

    async def test_notify_subscribers_queue_handling(self):
        dev = H6076BleDevice("02:00:00:00:00:01")
        self.assertEqual(len(dev._notify_subscribers), 0)

        q = dev.register_notification_queue()
        self.assertEqual(len(dev._notify_subscribers), 1)

        # Simulate incoming notification
        frame_on = bytearray([0xAA, 0x01, 0x01] + [0] * 16)
        frame_on.append(_xor_checksum(frame_on))
        dev._on_notification(None, frame_on)

        # Verify queue received parsed notification without raising AttributeError
        item = await asyncio.wait_for(q.get(), timeout=0.1)
        self.assertEqual(item.get("type"), "power")
        self.assertEqual(item.get("power"), "ON")

        dev.unregister_notification_queue(q)
        self.assertEqual(len(dev._notify_subscribers), 0)

    async def test_connect_raises_when_write_characteristic_missing(self):
        dev = H6076BleDevice("02:00:00:00:00:01")

        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        # Characteristic missing from services
        mock_client.services.get_characteristic.return_value = None

        with patch("roomsync.h6076_ble.BleakClient", return_value=mock_client), \
                patch("roomsync.h6076_ble.clear_stale_pairing") as unpair:
            with self.assertRaises(BleakError) as ctx:
                await dev.connect()
            unpair.assert_not_called()
            self.assertEqual(mock_client.connect.await_count, 2)
            self.assertIn("not found", str(ctx.exception).lower())
            self.assertFalse(dev._write_char_available)

    async def test_unreachable_write_retries_without_unpairing(self):
        dev = H6076BleDevice("00:00:00:00:00:01", enable_keepalive=False)
        client = MagicMock(is_connected=True)
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.write_gatt_char = AsyncMock(side_effect=[BleakError("unreachable"), None])
        with patch("roomsync.h6076_ble.BleakClient", return_value=client), \
                patch("roomsync.h6076_ble.clear_stale_pairing") as unpair:
            await dev.connect()
            await dev.turn_on()
            await dev.disconnect()
            unpair.assert_not_called()
            self.assertEqual(client.connect.await_count, 2)
            self.assertEqual(client.write_gatt_char.await_count, 2)

    async def test_write_fails_immediately_when_characteristic_missing(self):
        dev = H6076BleDevice("02:00:00:00:00:01", auto_reconnect=True)

        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.services.get_characteristic.return_value = MagicMock()
        # write raises characteristic not found
        mock_client.write_gatt_char = AsyncMock(
            side_effect=BleakError("Characteristic not found!")
        )

        with patch("roomsync.h6076_ble.BleakClient", return_value=mock_client):
            await dev.connect()
            with self.assertRaises(BleakError) as ctx:
                await dev.turn_on()
            self.assertIn("characteristic", str(ctx.exception).lower())


class TestH6076BleLightAdapter(unittest.IsolatedAsyncioTestCase):
    """Test H6076BleLight conformance to UnifiedLight protocol."""

    async def test_protocol_conformance(self):
        adapter = H6076BleLight(
            target="02:00:00:00:00:01",
            name="Test Floor Lamp",
            short_name="H6076-TEST",
        )
        self.assertIsInstance(adapter, UnifiedLight)
        self.assertEqual(adapter.short_name, "H6076-TEST")
        self.assertEqual(adapter.transport, "BLE GATT Req (Ack)")
        self.assertEqual(adapter.device_id, "02:00:00:00:00:01")
        self.assertFalse(adapter.is_connected)

    async def test_adapter_operations_with_mock_client(self):
        adapter = H6076BleLight("02:00:00:00:00:01")

        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        mock_client.services.get_characteristic.return_value = MagicMock()

        with patch("roomsync.h6076_ble.BleakClient", return_value=mock_client):
            conn_ms = await adapter.connect()
            self.assertGreater(conn_ms, 0.0)
            self.assertTrue(adapter.is_connected)

            on_ms = await adapter.turn_on()
            self.assertGreaterEqual(on_ms, 0.0)
            mock_client.write_gatt_char.assert_called()

            color_ms = await adapter.set_color(255, 0, 0)
            self.assertGreaterEqual(color_ms, 0.0)

            off_ms = await adapter.turn_off()
            self.assertGreaterEqual(off_ms, 0.0)

            disc_ms = await adapter.disconnect()
            self.assertGreaterEqual(disc_ms, 0.0)

    async def test_unified_controller_with_h6076_ble(self):
        """Verify H6076BleLight seamlessly integrates into UnifiedLightingController."""
        adapter = H6076BleLight("02:00:00:00:00:01")

        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.connect = AsyncMock()
        mock_client.disconnect = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()
        mock_client.services.get_characteristic.return_value = MagicMock()

        with patch("roomsync.h6076_ble.BleakClient", return_value=mock_client):
            controller = UnifiedLightingController([adapter])
            res_conn = await controller.connect_all()
            self.assertTrue(res_conn[adapter.name][0])

            results = await controller.set_color_all(0, 255, 128)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].success)
            self.assertEqual(results[0].short_name, "H6076-BLE")
            self.assertEqual(results[0].transport, "BLE GATT Req (Ack)")

            await controller.disconnect_all()
            self.assertFalse(adapter.is_connected)


if __name__ == "__main__":
    unittest.main()
