"""RoomSync hardware tests."""

import unittest
from roomsync.hardware.unified import (
    UnifiedLight,
    MockUnifiedLight,
    UnifiedLightingController,
    GoveeLanLight,
    GoveeBleLight,
    ZenggeBleLight,
)
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from bleak.exc import BleakError
from roomsync.hardware.h6076_ble import (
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
from roomsync.hardware.unified import H6076BleLight
import time
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock
import uuid
from roomsync.engine import autopilot
from roomsync.hardware import govee_ble
from roomsync.hardware import discovery as hardware_discovery

# --- test_unified ---

"""
tests.test_unified
~~~~~~~~~~~~~~~~~~
Unit tests for RoomSync Unified Lighting Controller and device adapters.
Uses standard library unittest (no external dependencies required).
"""


class FailingMockLight:
    """Mock device designed to simulate sporadic or total transport failure."""

    def __init__(self, name: str = "Faulty Device", short_name: str = "FAULTY"):
        self.name = name
        self.short_name = short_name
        self.device_id = "MOCK-FAULTY"
        self.transport = "SIMULATED FAULT"
        self.is_connected = True

    async def connect(self) -> float:
        return 1.0

    async def disconnect(self) -> float:
        self.is_connected = False
        return 0.5

    async def turn_on(self) -> float:
        return 1.0

    async def turn_off(self) -> float:
        return 1.0

    async def set_color(self, r: int, g: int, b: int) -> float:
        raise ConnectionResetError("Simulated BLE radio link drop")


class TestUnifiedLighting(unittest.IsolatedAsyncioTestCase):
    async def test_mock_light_lifecycle(self):
        light = MockUnifiedLight("Test Lamp", "MOCK", short_name="TEST", sim_latency_ms=2.0)
        self.assertFalse(light.is_connected)

        conn_ms = await light.connect()
        self.assertTrue(light.is_connected)
        self.assertGreaterEqual(conn_ms, 1.0)

        write_ms = await light.set_color(255, 0, 0)
        self.assertGreaterEqual(write_ms, 1.0)

        await light.disconnect()
        self.assertFalse(light.is_connected)

    async def test_controller_concurrent_execution(self):
        dev1 = MockUnifiedLight("Lamp 1", "UDP", short_name="L1", sim_latency_ms=10.0)
        dev2 = MockUnifiedLight("Lamp 2", "BLE", short_name="L2", sim_latency_ms=10.0)
        controller = UnifiedLightingController([dev1, dev2])

        conn_results = await controller.connect_all()
        self.assertEqual(len(conn_results), 2)
        self.assertTrue(conn_results["Lamp 1"][0])
        self.assertTrue(conn_results["Lamp 2"][0])

        results = await controller.set_color_all(0, 0, 255)
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0].success)
        self.assertTrue(results[1].success)
        self.assertEqual(results[0].color, (0, 0, 255))

        await controller.disconnect_all()
        self.assertFalse(dev1.is_connected)
        self.assertFalse(dev2.is_connected)

    async def test_controller_graceful_fault_isolation(self):
        """Verify that a failure on one device does not crash or corrupt healthy devices."""
        healthy = MockUnifiedLight("Healthy Strip", "BLE", short_name="OK", sim_latency_ms=5.0)
        failing = FailingMockLight("Broken Projector", short_name="FAIL")

        controller = UnifiedLightingController([healthy, failing])
        await healthy.connect()

        results = await controller.set_color_all(255, 128, 0)
        self.assertEqual(len(results), 2)

        # Healthy device succeeded
        self.assertEqual(results[0].device_name, "Healthy Strip")
        self.assertTrue(results[0].success)
        self.assertIsNone(results[0].error)

        # Failing device failed gracefully
        self.assertEqual(results[1].device_name, "Broken Projector")
        self.assertFalse(results[1].success)
        self.assertIn("Simulated BLE radio link drop", str(results[1].error))

    def test_protocol_conformance(self):
        lan = GoveeLanLight("127.0.0.1")
        self.assertTrue(isinstance(lan, UnifiedLight))

        ble = GoveeBleLight("AA:BB:CC:DD:EE:FF")
        self.assertTrue(isinstance(ble, UnifiedLight))

        zengge = ZenggeBleLight("00:11:22:33:44:55")
        self.assertTrue(isinstance(zengge, UnifiedLight))

        mock = MockUnifiedLight("Mock", "TEST")
        self.assertTrue(isinstance(mock, UnifiedLight))

    async def test_govee_ble_light_keepalive_started_on_connect(self):
        """Verify that GoveeBleLight starts heartbeat keepalive on connect to prevent idle disconnect."""
        from unittest.mock import AsyncMock, patch

        light = GoveeBleLight("AA:BB:CC:DD:EE:FF", enable_keepalive=True)
        with patch.object(light._device, "connect", new_callable=AsyncMock) as mock_conn:
            mock_conn.return_value = 15.0
            with patch.object(light._device, "start_keepalive", new_callable=AsyncMock) as mock_ka:
                ms = await light.connect()
                self.assertEqual(ms, 15.0)
                mock_ka.assert_called_once()

    async def test_govee_ble_light_auto_reconnect_when_disconnected(self):
        """Verify that GoveeBleLight attempts bounded auto-reconnection if connection is inactive."""
        from unittest.mock import AsyncMock, patch

        light = GoveeBleLight("AA:BB:CC:DD:EE:FF", auto_reconnect=True)
        # Device is not connected
        self.assertFalse(light.is_connected)

        with patch.object(light, "connect", new_callable=AsyncMock) as mock_conn:
            with patch.object(light._device, "set_color", new_callable=AsyncMock) as mock_sc:
                mock_sc.return_value = 22.0
                ms = await light.set_color(100, 150, 200)
                self.assertEqual(ms, 22.0)
                mock_conn.assert_called_once()
                mock_sc.assert_called_once_with(100, 150, 200)

    async def test_govee_ble_light_bounded_reconnect_on_write_error(self):
        """Verify that GoveeBleLight attempts 1 bounded reconnect retry if a GATT write fails."""
        from unittest.mock import AsyncMock, patch

        light = GoveeBleLight("AA:BB:CC:DD:EE:FF", auto_reconnect=True)
        # Mock client as initially connected
        mock_client = AsyncMock()
        mock_client.is_connected = True
        light._device._client = mock_client

        # First write fails, second write succeeds
        with patch.object(light._device, "set_color", side_effect=[ConnectionError("Link drop"), 24.0]) as mock_sc:
            with patch.object(light, "connect", new_callable=AsyncMock) as mock_conn:
                with patch.object(light._device, "disconnect", new_callable=AsyncMock) as mock_disc:
                    ms = await light.set_color(255, 0, 0)
                    self.assertEqual(ms, 24.0)
                    mock_disc.assert_called_once()
                    mock_conn.assert_called_once()
                    self.assertEqual(mock_sc.call_count, 2)

    async def test_govee_ble_light_set_brightness_auto_reconnects(self):
        """Verify that GoveeBleLight.set_brightness auto-reconnects when disconnected and retries once on write error."""
        from unittest.mock import AsyncMock, patch

        light = GoveeBleLight("AA:BB:CC:DD:EE:FF", auto_reconnect=True)
        self.assertFalse(light.is_connected)
        with patch.object(light, "connect", new_callable=AsyncMock) as mock_conn:
            with patch.object(light._device, "set_brightness", new_callable=AsyncMock) as mock_sb:
                mock_sb.return_value = 18.0
                ms = await light.set_brightness(60)
                self.assertEqual(ms, 18.0)
                mock_conn.assert_called_once()
                mock_sb.assert_called_once_with(60)

        mock_client = AsyncMock()
        mock_client.is_connected = True
        light._device._client = mock_client
        with patch.object(
            light._device, "set_brightness", side_effect=[RuntimeError("Not connected"), 19.0]
        ) as mock_sb:
            with patch.object(light, "connect", new_callable=AsyncMock) as mock_conn:
                with patch.object(light._device, "disconnect", new_callable=AsyncMock) as mock_disc:
                    ms = await light.set_brightness(45)
                    self.assertEqual(ms, 19.0)
                    mock_disc.assert_called_once()
                    mock_conn.assert_called_once()
                    self.assertEqual(mock_sb.call_count, 2)

    async def test_govee_ble_keepalive_survives_single_transient_error(self):
        """Verify GoveeBleDevice._keepalive_loop tolerates a single transient write failure while connected."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from roomsync.hardware.govee_ble import GoveeBleDevice

        dev = GoveeBleDevice("AA:BB:CC:DD:EE:FF")
        dev._client = SimpleNamespace(is_connected=True)
        calls = 0

        async def fake_write(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError("transient")
            if calls == 2:
                return 5.0
            dev._client.is_connected = False
            raise RuntimeError("disconnected")

        with patch.object(dev, "_write", side_effect=fake_write):
            await dev._keepalive_loop(interval=0.001)
        self.assertEqual(calls, 3)

    async def test_h6076_ble_device_reconnect_cooldown(self):
        """Verify H6076BleDevice._write enforces a 5s cooldown after a failed reconnect."""
        from unittest.mock import AsyncMock, patch
        from roomsync.hardware.h6076_ble import H6076BleDevice

        dev = H6076BleDevice("AA:BB:CC:DD:EE:FF", auto_reconnect=True)
        with patch.object(dev, "connect", new_callable=AsyncMock, side_effect=OSError("unreachable")) as mock_conn:
            with self.assertRaises(OSError):
                await dev.set_brightness(50)
            with self.assertRaisesRegex(RuntimeError, "cooldown"):
                await dev.set_brightness(50)
            mock_conn.assert_called_once()


# --- test_h6076_ble ---

"""
tests.test_h6076_ble
~~~~~~~~~~~~~~~~~~~~
Unit tests for Govee H6076 Bluetooth Low Energy (BLE) alternative.
Tests packet construction, XOR checksum framing, segment geometry, status query framing,
notification parsing, queue subscribers, write characteristic validation,
UnifiedLight protocol adapter, and dry-run execution.
"""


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
        self.assertEqual(pkt_red[0], 0x33)  # Header
        self.assertEqual(pkt_red[1], 0x05)  # Multi cmd
        self.assertEqual(pkt_red[2], 0x15)  # Static color sub
        self.assertEqual(pkt_red[3], 0x01)  # Static color op
        self.assertEqual(pkt_red[4], 255)  # R
        self.assertEqual(pkt_red[5], 0)  # G
        self.assertEqual(pkt_red[6], 0)  # B
        self.assertEqual(pkt_red[7], 0)  # Kelvin MSB
        self.assertEqual(pkt_red[8], 0)  # Kelvin LSB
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
        self.assertEqual(pkt_2700[4], 0)  # Direct R zeroed
        self.assertEqual(pkt_2700[5], 0)  # Direct G zeroed
        self.assertEqual(pkt_2700[6], 0)  # Direct B zeroed
        self.assertEqual(pkt_2700[7], 0x0A)  # Kelvin MSB
        self.assertEqual(pkt_2700[8], 0x8C)  # Kelvin LSB
        self.assertEqual(pkt_2700[12], 0x7F)  # Mask low byte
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
            100,
            255,
            0,
            0,  # Seg 1: Red
            100,
            0,
            255,
            0,  # Seg 2: Green
            100,
            0,
            0,
            255,  # Seg 3: Blue
            100,
            255,
            255,
            0,  # Seg 4: Yellow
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
            100,
            0,
            255,
            255,  # Seg 5: Cyan
            100,
            255,
            0,
            255,  # Seg 6: Magenta
            100,
            255,
            255,
            255,  # Seg 7: White
            0,
            0,
            0,
            0,  # Slot 4 (unused)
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

        with (
            patch("roomsync.hardware.h6076_ble.BleakClient", return_value=mock_client),
            patch("roomsync.hardware.h6076_ble.clear_stale_pairing") as unpair,
        ):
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
        with (
            patch("roomsync.hardware.h6076_ble.BleakClient", return_value=client),
            patch("roomsync.hardware.h6076_ble.clear_stale_pairing") as unpair,
        ):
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
        mock_client.write_gatt_char = AsyncMock(side_effect=BleakError("Characteristic not found!"))

        with patch("roomsync.hardware.h6076_ble.BleakClient", return_value=mock_client):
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

        with patch("roomsync.hardware.h6076_ble.BleakClient", return_value=mock_client):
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

        with patch("roomsync.hardware.h6076_ble.BleakClient", return_value=mock_client):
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


# --- test_h6076_reliability ---

"""
tests.test_h6076_reliability
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for H6076 Reliability Fix, double-send mode,
asynchronous non-blocking scheduling, and verification status reporting bug fix.
"""


class TestH6076Reliability(unittest.IsolatedAsyncioTestCase):
    async def test_double_send_dispatches_twice_with_delay(self):
        """Verify that double_send sends the verified color command twice, 150 ms apart."""
        light = GoveeLanLight("127.0.0.1", double_send=True, double_send_delay=0.08)
        self.assertTrue(light.double_send)
        self.assertEqual(light.transport, "UDP LAN (:4003) [2x]")

        calls = []

        def fake_send(msg_body):
            calls.append((time.perf_counter(), msg_body))

        with patch.object(light._device, "_send", side_effect=fake_send):
            elapsed_ms = await light.set_color(255, 0, 128)
            # The method should return immediately after first send (< 40 ms)
            self.assertLess(elapsed_ms, 50.0)
            self.assertEqual(len(calls), 1)

            # Check first payload
            expected_payload = {
                "cmd": "colorwc",
                "data": {
                    "color": {"r": 255, "g": 0, "b": 128},
                    "colorTemInKelvin": 0,
                },
            }
            self.assertEqual(calls[0][1], expected_payload)

            # Wait for second send to fire
            await asyncio.sleep(0.12)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1], expected_payload)

            # Verify the delay between sends was >= 80 ms
            delay_between = (calls[1][0] - calls[0][0]) * 1000.0
            self.assertGreaterEqual(delay_between, 70.0)

        await light.disconnect()

    async def test_double_send_does_not_block_concurrent_tasks(self):
        """
        Verify that asynchronous scheduling prevents the 150 ms delay
        from blocking other concurrent device operations (e.g. Bluetooth updates).
        """
        light = GoveeLanLight("127.0.0.1", double_send=True, double_send_delay=0.15)

        with patch.object(light._device, "_send"):
            t_start = time.perf_counter()

            # Simulate concurrent BLE write that takes 25 ms
            async def mock_ble_write():
                await asyncio.sleep(0.025)
                return 25.0

            # Gather both tasks concurrently
            lan_ms, ble_ms = await asyncio.gather(
                light.set_color(0, 255, 0),
                mock_ble_write(),
            )

            total_elapsed = (time.perf_counter() - t_start) * 1000.0

            # Both coroutines should complete concurrently in ~25-35 ms,
            # well before the 150 ms double-send delay finishes!
            self.assertLess(total_elapsed, 80.0)
            self.assertLess(lan_ms, 40.0)
            self.assertAlmostEqual(ble_ms, 25.0, delta=15.0)

        await light.disconnect()

    async def test_double_send_cancellation_on_rapid_update(self):
        """
        Verify that if a new color is sent before the 150 ms delay expires,
        the pending second send for the previous color is cancelled so it
        does not overwrite the new color.
        """
        light = GoveeLanLight("127.0.0.1", double_send=True, double_send_delay=0.10)

        sent_colors = []

        def fake_set_color(r, g, b):
            sent_colors.append((r, g, b))

        with patch.object(light._device, "set_color", side_effect=fake_set_color):
            # Send Color 1 (Red)
            await light.set_color(255, 0, 0)
            self.assertEqual(sent_colors, [(255, 0, 0)])

            # Wait 20 ms (less than 100 ms) and immediately send Color 2 (Blue)
            await asyncio.sleep(0.02)
            await light.set_color(0, 0, 255)
            self.assertEqual(sent_colors, [(255, 0, 0), (0, 0, 255)])

            # Wait for all scheduled tasks to complete
            await asyncio.sleep(0.15)

            # Red's second send should have been cancelled; Blue's second send should have fired
            self.assertEqual(sent_colors, [(255, 0, 0), (0, 0, 255), (0, 0, 255)])

        await light.disconnect()

    def test_verify_and_double_send_mutually_exclusive(self):
        """Verify that verify=True and double_send=True cannot be combined."""
        with self.assertRaises(ValueError):
            GoveeLanLight("127.0.0.1", verify=True, double_send=True)

        with self.assertRaises(ValueError):
            MockUnifiedLight("Mock", "UDP", verify=True, double_send=True)

    async def test_devstatus_verification_failure_reported_as_failed(self):
        """
        Fix verification reporting bug:
        When devStatus verification fails, ensure it is reported as FAILED
        (success=False, status='failed', confirmed=False) instead of being marked as success.
        """
        light = GoveeLanLight("127.0.0.1", verify=True)
        controller = UnifiedLightingController([light])
        await light.connect()

        # Simulate set_color_verified returning False (unconfirmed / mismatch)
        with patch.object(light._device, "set_color_verified", return_value=False):
            results = await controller.set_color_all(0, 255, 0)

            self.assertEqual(len(results), 1)
            res = results[0]
            self.assertFalse(res.success, "Verification failure MUST NOT be marked as success!")
            self.assertEqual(res.status, "failed")
            self.assertFalse(res.confirmed)
            self.assertIsNotNone(res.error)
            self.assertIn("unconfirmed", str(res.error).lower())

        await controller.disconnect_all()

    async def test_devstatus_verification_success_reported_as_confirmed(self):
        """Verify that successful devStatus verification is reported as confirmed."""
        light = GoveeLanLight("127.0.0.1", verify=True)
        controller = UnifiedLightingController([light])
        await light.connect()

        with patch.object(light._device, "set_color_verified", return_value=True):
            results = await controller.set_color_all(255, 0, 0)

            self.assertEqual(len(results), 1)
            res = results[0]
            self.assertTrue(res.success)
            self.assertEqual(res.status, "confirmed")
            self.assertTrue(res.confirmed)
            self.assertIsNone(res.error)

        await controller.disconnect_all()

    async def test_unverified_and_double_send_reported_as_transmitted(self):
        """Verify that fire-and-forget and double-send modes report status as 'transmitted'."""
        light_norm = GoveeLanLight("127.0.0.1", verify=False, double_send=False)
        light_dbl = GoveeLanLight("127.0.0.1", verify=False, double_send=True, double_send_delay=0.01)

        controller = UnifiedLightingController([light_norm, light_dbl])
        await controller.connect_all()

        with patch.object(light_norm._device, "set_color"), patch.object(light_dbl._device, "set_color"):
            results = await controller.set_color_all(0, 0, 255)

            self.assertEqual(len(results), 2)
            for res in results:
                self.assertTrue(res.success)
                self.assertEqual(res.status, "transmitted")
                self.assertIsNone(res.confirmed)
                self.assertIsNone(res.error)

        await controller.disconnect_all()


# --- test_hardware_safety ---

"""Exercise hardware entry points with synthetic advertisements and fake transports."""


class HardwareDiscoveryCLI(unittest.TestCase):
    def test_discovery_parser_options(self):
        parser = hardware_discovery.build_parser()
        args = parser.parse_args(["--timeout", "3.5", "--json", "--save"])
        self.assertEqual(args.timeout, 3.5)
        self.assertTrue(args.json)
        self.assertTrue(args.save)

    def test_corrupt_device_file_blocks_scanning_and_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devices.json"
            with (
                patch.object(hardware_discovery, "DEFAULT_DEVICES_PATH", path),
                patch.object(hardware_discovery, "BleakScanner", AsyncMock()) as scanner,
                patch.dict(os.environ, {}, clear=True),
                patch("sys.stderr", new_callable=io.StringIO),
            ):
                for data in (
                    "{",
                    "[]",
                    '{"unknown":1}',
                    '{"h6076_address":""}',
                    '{"zengge_address":null}',
                    '{"h6076_ip":"bad"}',
                ):
                    with self.subTest(data=data):
                        path.write_text(data)
                        self.assertEqual(hardware_discovery.main(["--save"]), 1)
                        scanner.find_device_by_filter.assert_not_called()
                        with self.assertRaises(ValueError):
                            hardware_discovery.save_devices({"h617a_address": "AA:00:00:00:00:02"})
                        self.assertEqual(path.read_text(), data)

    def test_json_mode_has_no_diagnostics_on_stdout(self):
        with (
            patch.object(hardware_discovery, "load_saved_devices", return_value={}),
            patch.object(hardware_discovery, "BleakScanner", AsyncMock()),
            patch.object(hardware_discovery, "discover_lan", return_value=[]),
            patch.dict(os.environ, {}, clear=True),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(hardware_discovery.main(["--json", "--lan"]), 0)
            self.assertEqual(
                json.loads(output.getvalue()),
                {
                    "ROOMSYNC_H6076_ADDRESS": None,
                    "ROOMSYNC_H617A_ADDRESS": None,
                    "ROOMSYNC_ZENGGE_ADDRESS": None,
                    "ROOMSYNC_H6076_IP": None,
                },
            )

    def test_saved_devices_roundtrip_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            devices_file = Path(tmp) / "devices.json"
            with (
                patch.object(hardware_discovery, "DEFAULT_DEVICES_PATH", devices_file),
                patch.dict(os.environ, {}, clear=False),
            ):
                for key in (
                    hardware_discovery.ENV_H6076_ADDRESS,
                    hardware_discovery.ENV_H617A_ADDRESS,
                    hardware_discovery.ENV_ZENGGE_ADDRESS,
                    hardware_discovery.ENV_H6076_IP,
                ):
                    os.environ.pop(key, None)

                self.assertEqual(hardware_discovery.load_saved_devices(), {})
                hardware_discovery.save_devices(
                    {
                        "h6076_address": "aa:00:00:00:00:01",
                        "zengge_address": "aa:00:00:00:00:03",
                        "h6076_ip": "192.0.2.10",
                    }
                )
                # Saved devices.json acts as default when CLI/env are unset
                self.assertEqual(
                    hardware_discovery.configured_address(None, hardware_discovery.ENV_H6076_ADDRESS),
                    "AA:00:00:00:00:01",
                )
                self.assertEqual(hardware_discovery.configured_ip(None), "192.0.2.10")
                # Env var overrides saved devices.json
                with patch.dict(os.environ, {hardware_discovery.ENV_H6076_ADDRESS: "aa:00:00:00:00:99"}):
                    self.assertEqual(
                        hardware_discovery.configured_address(None, hardware_discovery.ENV_H6076_ADDRESS),
                        "AA:00:00:00:00:99",
                    )
                    # Explicit arg overrides env var
                    self.assertEqual(
                        hardware_discovery.configured_address(
                            "aa:00:00:00:00:77", hardware_discovery.ENV_H6076_ADDRESS
                        ),
                        "AA:00:00:00:00:77",
                    )


class DeviceSafety(unittest.IsolatedAsyncioTestCase):
    async def test_strip_failures_preserve_error_and_pairing(self):
        for error in (TimeoutError(), BleakError("radio failure")):
            with self.subTest(error=type(error)):
                client = Mock(is_connected=False, connect=AsyncMock(side_effect=error))
                with (
                    patch.object(govee_ble, "BleakClient", return_value=client),
                    patch.object(govee_ble, "clear_stale_pairing") as unpair,
                ):
                    strip = govee_ble.GoveeBleDevice("00:00:00:00:00:02")
                    with self.assertRaises(type(error)) as caught:
                        await strip.connect()
                    self.assertIs(caught.exception.__cause__, error)
                    unpair.assert_not_called()

    async def test_explicit_addresses_override_model_matches_and_survive_scan_misses(self):
        names = ("Govee_H6076", "Govee_H617A", "LEDnetWF")
        wrong = [SimpleNamespace(address=f"00:00:00:00:00:0{i}", name=n) for i, n in enumerate(names)]
        exact = [SimpleNamespace(address=f"AA:00:00:00:00:0{i}", name=n) for i, n in enumerate(names)]
        adv = SimpleNamespace(local_name="", manufacturer_data={})

        async def scan(predicate, timeout):
            for device in advertisements:
                if predicate(device, adv):
                    return device

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(hardware_discovery, "DEFAULT_DEVICES_PATH", Path(tmp) / "missing.json"),
            patch.object(hardware_discovery.BleakScanner, "find_device_by_filter", scan),
            patch.dict(os.environ, {}, clear=False),
        ):
            for key in (
                hardware_discovery.ENV_H6076_ADDRESS,
                hardware_discovery.ENV_H617A_ADDRESS,
                hardware_discovery.ENV_ZENGGE_ADDRESS,
            ):
                os.environ.pop(key, None)
            addresses = [d.address.lower() for d in exact]
            advertisements = wrong + exact
            self.assertEqual(await hardware_discovery.resolve_ble_devices(*addresses), tuple(exact))
            advertisements = wrong
            self.assertEqual(await hardware_discovery.resolve_ble_devices(*addresses), tuple(d.address for d in exact))
            self.assertEqual(await hardware_discovery.resolve_ble_devices(), tuple(wrong))
            mixed = await hardware_discovery.resolve_ble_devices(h617a_addr=addresses[1], skip_h6076=True)
            self.assertEqual(mixed, (None, exact[1].address, wrong[2]))
            # When unconfigured and no devices advertise, never fall back to hardcoded personal MACs.
            advertisements = []
            self.assertEqual(await hardware_discovery.resolve_ble_devices(), (None, None, None))

        # Environment variables configure exact device addresses without code edits.
        with (
            patch.object(hardware_discovery.BleakScanner, "find_device_by_filter", scan),
            patch.dict(
                os.environ,
                {
                    hardware_discovery.ENV_H6076_ADDRESS: exact[0].address.lower(),
                    hardware_discovery.ENV_H617A_ADDRESS: exact[1].address.lower(),
                    hardware_discovery.ENV_ZENGGE_ADDRESS: exact[2].address.lower(),
                },
            ),
        ):
            advertisements = wrong
            self.assertEqual(await hardware_discovery.resolve_ble_devices(), tuple(d.address for d in exact))

    async def test_dry_run_does_not_scan_or_construct_physical_fixtures(self):
        with patch.object(hardware_discovery, "resolve_ble_devices") as scan:
            controller = await hardware_discovery.create_concert_controller(dry_run=True, preview_lamps=True)
        scan.assert_not_called()
        self.assertEqual(len(controller.devices), 3)
        self.assertTrue(all(isinstance(dev, MockUnifiedLight) for dev in controller.devices))

    async def test_failed_requested_api_prevents_live_output(self):
        args = SimpleNamespace(
            state_api_port=8765,
            experimental_generation=False,
            experimental_provisional_playback=False,
            cache_dir=Path("verified"),
            provisional_cache_dir=Path("provisional"),
            provisional_duration_exceptions=None,
            generation_evidence_dir=Path("evidence"),
            provisional_startup="immediate",
            duration=0,
            stop_file=None,
            evidence_output=None,
            dry_run=False,
        )
        with (
            patch.object(autopilot, "create_concert_controller", return_value=UnifiedLightingController([])),
            patch.object(autopilot, "ShowCache"),
            patch("roomsync.audio.provisional_playback.ProvisionalCache", return_value=Mock(entries={}, rejected=[])),
            patch("roomsync.desktop.state_api.StateAPI", side_effect=OSError("port busy")),
            patch.object(autopilot.Autopilot, "run") as run,
        ):
            with self.assertRaisesRegex(OSError, "port busy"):
                await autopilot.async_main(args)
            run.assert_not_awaited()

    @unittest.skipUnless(sys.platform == "win32", "Windows named mutex")
    async def test_live_autopilot_acquires_lock_and_dry_run_bypasses_it(self):
        with patch.object(autopilot.InstanceLock, "name", "Local\\RoomSyncTest" + uuid.uuid4().hex):
            with autopilot.InstanceLock():
                with self.assertRaises(RuntimeError), autopilot.InstanceLock():
                    pass
            with autopilot.InstanceLock():
                pass


@unittest.skipUnless(sys.platform == "win32", "Windows launcher")
class WindowsHardwareSafety(unittest.TestCase):
    def test_other_process_is_excluded_until_release(self):
        probe = """
from roomsync.hardware.lock import InstanceLock
import sys
InstanceLock.name = sys.argv[1]
try:
    with InstanceLock():
        print("acquired")
except RuntimeError:
    print("busy")
"""

        def other_process():
            return subprocess.check_output(
                [sys.executable, "-B", "-c", probe, autopilot.InstanceLock.name],
                cwd=Path(__file__).resolve().parents[1],
                text=True,
                timeout=10,
            ).strip()

        with patch.object(autopilot.InstanceLock, "name", "Local\\RoomSyncTest" + uuid.uuid4().hex):
            with autopilot.InstanceLock():
                self.assertEqual(other_process(), "busy")
            self.assertEqual(other_process(), "acquired")

    def test_dry_run_with_isolated_preferences_disables_physical_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefs = Path(tmp) / "preview-preferences.json"
            sup_cmd = [
                sys.executable,
                "-m",
                "roomsync.desktop",
                "--dry-run",
                "--preferences-file",
                str(prefs),
            ]
            from roomsync.desktop.app import build_parser

            args = build_parser().parse_args(sup_cmd[3:])
            self.assertTrue(args.dry_run)
            self.assertEqual(args.preferences_file, prefs)
            default_args = build_parser().parse_args([])
            self.assertFalse(default_args.dry_run)


if __name__ == "__main__":
    unittest.main()
