"""
tests.test_unified
~~~~~~~~~~~~~~~~~~
Unit tests for RoomSync Unified Lighting Controller and device adapters.
Uses standard library unittest (no external dependencies required).
"""

import unittest

from roomsync.unified import (
    UnifiedLight,
    MockUnifiedLight,
    UnifiedLightingController,
    GoveeLanLight,
    GoveeBleLight,
    ZenggeBleLight,
)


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
        with patch.object(light._device, "set_brightness", side_effect=[RuntimeError("Not connected"), 19.0]) as mock_sb:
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
        from roomsync.govee_ble import GoveeBleDevice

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
        from roomsync.h6076_ble import H6076BleDevice

        dev = H6076BleDevice("AA:BB:CC:DD:EE:FF", auto_reconnect=True)
        with patch.object(dev, "connect", new_callable=AsyncMock, side_effect=OSError("unreachable")) as mock_conn:
            with self.assertRaises(OSError):
                await dev.set_brightness(50)
            with self.assertRaisesRegex(RuntimeError, "cooldown"):
                await dev.set_brightness(50)
            mock_conn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
