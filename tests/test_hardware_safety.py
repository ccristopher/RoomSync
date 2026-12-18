"""Exercise hardware entry points with synthetic advertisements and fake transports."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid

from bleak.exc import BleakError

from roomsync import autopilot, govee_ble, hardware_discovery
from roomsync.unified import MockUnifiedLight, UnifiedLightingController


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
                for data in ('{', '[]', '{"unknown":1}', '{"h6076_address":""}',
                             '{"zengge_address":null}', '{"h6076_ip":"bad"}'):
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
            self.assertEqual(json.loads(output.getvalue()), {
                "ROOMSYNC_H6076_ADDRESS": None, "ROOMSYNC_H617A_ADDRESS": None,
                "ROOMSYNC_ZENGGE_ADDRESS": None, "ROOMSYNC_H6076_IP": None,
            })

    def test_saved_devices_roundtrip_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            devices_file = Path(tmp) / "devices.json"
            with patch.object(hardware_discovery, "DEFAULT_DEVICES_PATH", devices_file), \
                    patch.dict(os.environ, {}, clear=False):
                for key in (hardware_discovery.ENV_H6076_ADDRESS, hardware_discovery.ENV_H617A_ADDRESS,
                            hardware_discovery.ENV_ZENGGE_ADDRESS, hardware_discovery.ENV_H6076_IP):
                    os.environ.pop(key, None)

                self.assertEqual(hardware_discovery.load_saved_devices(), {})
                hardware_discovery.save_devices({
                    "h6076_address": "aa:00:00:00:00:01",
                    "zengge_address": "aa:00:00:00:00:03",
                    "h6076_ip": "192.0.2.10",
                })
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
                        hardware_discovery.configured_address("aa:00:00:00:00:77", hardware_discovery.ENV_H6076_ADDRESS),
                        "AA:00:00:00:00:77",
                    )


class DeviceSafety(unittest.IsolatedAsyncioTestCase):
    async def test_strip_failures_preserve_error_and_pairing(self):
        for error in (TimeoutError(), BleakError("radio failure")):
            with self.subTest(error=type(error)):
                client = Mock(is_connected=False, connect=AsyncMock(side_effect=error))
                with patch.object(govee_ble, "BleakClient", return_value=client), \
                        patch.object(govee_ble, "clear_stale_pairing") as unpair:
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

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(hardware_discovery, "DEFAULT_DEVICES_PATH", Path(tmp) / "missing.json"), \
                patch.object(hardware_discovery.BleakScanner, "find_device_by_filter", scan), \
                patch.dict(os.environ, {}, clear=False):
            for key in (hardware_discovery.ENV_H6076_ADDRESS, hardware_discovery.ENV_H617A_ADDRESS,
                        hardware_discovery.ENV_ZENGGE_ADDRESS):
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
        with patch.object(hardware_discovery.BleakScanner, "find_device_by_filter", scan), \
                patch.dict(os.environ, {
                    hardware_discovery.ENV_H6076_ADDRESS: exact[0].address.lower(),
                    hardware_discovery.ENV_H617A_ADDRESS: exact[1].address.lower(),
                    hardware_discovery.ENV_ZENGGE_ADDRESS: exact[2].address.lower(),
                }):
            advertisements = wrong
            self.assertEqual(await hardware_discovery.resolve_ble_devices(), tuple(d.address for d in exact))

    async def test_dry_run_does_not_scan_or_construct_physical_fixtures(self):
        with patch.object(hardware_discovery, "resolve_ble_devices") as scan:
            controller = await hardware_discovery.create_concert_controller(dry_run=True, preview_lamps=True)
        scan.assert_not_called()
        self.assertEqual(len(controller.devices), 3)
        self.assertTrue(all(isinstance(dev, MockUnifiedLight) for dev in controller.devices))

    async def test_failed_requested_api_prevents_live_output(self):
        args = SimpleNamespace(state_api_port=8765, experimental_generation=False,
            experimental_provisional_playback=False, cache_dir=Path("verified"),
            provisional_cache_dir=Path("provisional"), provisional_duration_exceptions=None,
            generation_evidence_dir=Path("evidence"), provisional_startup="immediate",
            duration=0, stop_file=None, evidence_output=None, dry_run=False)
        with patch.object(autopilot, "create_concert_controller", return_value=UnifiedLightingController([])), \
                patch.object(autopilot, "ShowCache"), \
                patch("roomsync.provisional_playback.ProvisionalCache", return_value=Mock(entries={}, rejected=[])), \
                patch("roomsync.state_api.StateAPI", side_effect=OSError("port busy")), \
                patch.object(autopilot.Autopilot, "run") as run:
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
from roomsync.hardware_lock import InstanceLock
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
                cwd=Path(__file__).resolve().parents[1], text=True, timeout=10).strip()

        with patch.object(autopilot.InstanceLock, "name", "Local\\RoomSyncTest" + uuid.uuid4().hex):
            with autopilot.InstanceLock():
                self.assertEqual(other_process(), "busy")
            self.assertEqual(other_process(), "acquired")

    def test_only_explicit_live_strip_allows_physical_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = "RoomSync-Preview.cmd"
            shutil.copyfile(Path(__file__).resolve().parents[1] / launcher, root / launcher)
            (root / "RoomSync.cmd").write_text("@echo lamps=%ROOMSYNC_PREVIEW_LAMPS% args=%*\n")
            env = dict(os.environ, USERPROFILE=tmp, ROOMSYNC_PREVIEW_LAMPS="")
            def invoke(*args):
                return subprocess.check_output(["cmd.exe", "/d", "/c", launcher, *args],
                                               cwd=root, env=env, text=True)
            self.assertIn("--dry-run", invoke())
            mixed = invoke("--live-strip")
            self.assertIn("lamps=1", mixed)
            self.assertNotIn("--dry-run", mixed)
