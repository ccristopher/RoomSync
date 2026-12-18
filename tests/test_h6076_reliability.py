"""
tests.test_h6076_reliability
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Unit tests for Milestone 6C: H6076 Reliability Fix, double-send mode,
asynchronous non-blocking scheduling, and verification status reporting bug fix.
"""

import asyncio
import time
import unittest
from unittest.mock import patch

from roomsync.unified import (
    GoveeLanLight,
    MockUnifiedLight,
    UnifiedLightingController,
)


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


if __name__ == "__main__":
    unittest.main()
