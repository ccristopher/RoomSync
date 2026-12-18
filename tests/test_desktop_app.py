"""Desktop packaging, static StateAPI hosting, and preference persistence tests."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import urllib.error
import urllib.request

from roomsync.autopilot import Autopilot, async_main
from roomsync.desktop import DesktopSupervisor, _is_pid_in_tree, install_launchers
from roomsync.preferences import (
    load_preferences,
    save_preferences,
    snapshot_autopilot_preferences,
)
from roomsync.state_api import DEFAULT_STATIC_DIR, StateAPI
from roomsync.unified import MockUnifiedLight, UnifiedLightingController


class _DummyCache:
    imported = 0
    rejected = 0

    def get(self, identity):
        return None

    def import_existing(self, directories):
        return None


class StateAPIStaticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.dist = root / 'dist'
        (self.dist / 'assets').mkdir(parents=True)
        (self.dist / 'index.html').write_text('<!doctype html><html><body>RoomSync</body></html>', encoding='utf-8')
        (self.dist / 'assets' / 'app.js').write_text('console.log("ok");', encoding='utf-8')
        (root / 'secret.txt').write_text('outside-dist', encoding='utf-8')

        self.owner = Autopilot(
            UnifiedLightingController([MockUnifiedLight('Lamp', 'SIM', short_name='H6076')]),
            _DummyCache(),
        )
        self.api = StateAPI(0, static_dir=self.dist)
        await self.api.publish(self.owner)
        self.api.thread.start()
        self.base = f'http://127.0.0.1:{self.api.server.server_port}'

    async def asyncTearDown(self):
        await asyncio.to_thread(self.api.close)

    def _get(self, path: str, host: str | None = None):
        headers = {'Host': host} if host else {}
        req = urllib.request.Request(self.base + path, headers=headers, method='GET')
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, dict(exc.headers), exc.read()

    async def test_serves_static_bundle_and_blocks_traversal(self):
        status, headers, body = await asyncio.to_thread(self._get, '/')
        self.assertEqual(status, 200)
        self.assertIn('text/html', headers.get('Content-Type', ''))
        self.assertEqual(headers.get('Cache-Control'), 'no-store')
        self.assertIn(b'RoomSync', body)

        status, headers, body = await asyncio.to_thread(self._get, '/assets/app.js')
        self.assertEqual(status, 200)
        self.assertIn('javascript', headers.get('Content-Type', ''))
        self.assertEqual(body, b'console.log("ok");')

        status, _, _ = await asyncio.to_thread(self._get, '/?runtime=live')
        self.assertEqual(status, 200)

        for escape in ('/../secret.txt', '/..%2Fsecret.txt', '/assets/../../secret.txt', '/api/v1/unknown'):
            status, _, _ = await asyncio.to_thread(self._get, escape)
            self.assertEqual(status, 404, f'Expected 404 for {escape}')

        status, _, _ = await asyncio.to_thread(self._get, '/', 'evil.example:8765')
        self.assertEqual(status, 403)

        status, _, body = await asyncio.to_thread(self._get, '/api/v1/state')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['schema_version'], 1)


class PreferencesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.prefs_path = self.root / 'preferences.json'

    def test_load_validation_and_corrupt_resilience(self):
        self.assertEqual(load_preferences(self.prefs_path), {})
        self.prefs_path.write_text('{not valid json', encoding='utf-8')
        self.assertEqual(load_preferences(self.prefs_path), {})

        self.prefs_path.write_text(
            json.dumps(
                {
                    'autopilot': True,
                    'selected_mode': 'invalid-mode',
                    'chill': 'yes',
                    'master_brightness': 150,
                    'fixture_trims': {'h6076': 42, 'unknown': 50, 'zengge': -1},
                    'fixture_color_locks': {'h617a': [10, 20, 30], 'h6076': [300, 0, 0]},
                }
            ),
            encoding='utf-8',
        )
        loaded = load_preferences(self.prefs_path)
        self.assertEqual(
            loaded,
            {
                'autopilot': True,
                'fixture_trims': {'h6076': 42},
                'fixture_color_locks': {'h617a': [10, 20, 30]},
            },
        )

    def test_save_and_round_trip(self):
        payload = {
            'autopilot': True,
            'selected_mode': 'album-art',
            'chill': True,
            'master_brightness': 64,
            'fixture_trims': {'h6076': 80, 'h617a': 55},
            'fixture_color_locks': {'h6076': [255, 100, 20], 'zengge': None},
        }
        self.assertTrue(save_preferences(self.prefs_path, payload))
        self.assertEqual(load_preferences(self.prefs_path), payload)

    async def test_autopilot_persists_control_changes_and_restores_on_startup(self):
        controller = UnifiedLightingController(
            [
                MockUnifiedLight('Lamp', 'SIM', short_name='H6076'),
                MockUnifiedLight('Strip', 'SIM', short_name='H617A'),
            ]
        )
        generation = Mock(enabled=False)
        generation.set_enabled = lambda value: setattr(generation, 'enabled', bool(value))
        runner = Autopilot(
            controller,
            _DummyCache(),
            automatic_generation=generation,
            preferences_file=self.prefs_path,
        )

        async def send(intent_payload):
            future = Future()
            runner.pending_mode_commands.append((intent_payload, future))
            await runner.render_step()
            res = future.result()
            self.assertEqual(res['status'], 'acknowledged')

        await send({'request_id': '1', 'intent': 'set-autopilot', 'autopilot': True})
        await send({'request_id': '2', 'intent': 'select-mode', 'mode': 'album-art'})
        await send({'request_id': '3', 'intent': 'set-chill', 'chill': True})
        await send({'request_id': '4', 'intent': 'set-master', 'master_brightness': 55})
        await send({'request_id': '5', 'intent': 'set-fixture-trim', 'fixture': 'h6076', 'trim': 70})
        await send({'request_id': '6', 'intent': 'set-fixture-color', 'fixture': 'h617a', 'color_lock': [12, 34, 56]})

        saved = load_preferences(self.prefs_path)
        self.assertTrue(saved['autopilot'])
        self.assertEqual(saved['selected_mode'], 'album-art')
        self.assertTrue(saved['chill'])
        self.assertEqual(saved['master_brightness'], 55)
        self.assertEqual(saved['fixture_trims'], {'h6076': 70})
        self.assertEqual(saved['fixture_color_locks'], {'h617a': [12, 34, 56]})

        # Verify async_main restores saved preferences on startup.
        observed = []

        async def fake_run(owner, **kwargs):
            observed.append(snapshot_autopilot_preferences(owner))

        args = SimpleNamespace(
            state_api_port=0,
            experimental_provisional_playback=False,
            experimental_generation=False,
            preferences_file=self.prefs_path,
            cache_dir=self.root / 'verified',
            provisional_cache_dir=self.root / 'approximate-v1',
            json_status=True,
            dry_run=True,
            provisional_duration_exceptions=None,
            generation_evidence_dir=self.root / 'receipts',
            evidence_output=None,
            provisional_startup='immediate',
            duration=0,
            stop_file=None,
        )
        provisional_cache = Mock(entries={}, rejected=[])
        api = Mock()
        api.publish = AsyncMock()
        api.thread = Mock()
        with (
            patch('roomsync.autopilot.create_concert_controller', new=AsyncMock(return_value=controller)),
            patch('roomsync.autopilot.ShowCache', return_value=_DummyCache()),
            patch('roomsync.provisional_playback.ProvisionalCache', return_value=provisional_cache),
            patch('roomsync.state_api.StateAPI', return_value=api),
            patch('roomsync.autopilot.Autopilot.run', new=fake_run),
        ):
            await async_main(args)

        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0], saved)


class DesktopSupervisorTests(unittest.TestCase):
    def test_build_command_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sup = DesktopSupervisor(
                port=8765,
                dry_run=True,
                preferences_file=root / 'prefs.json',
                stop_file=root / 'stop.flag',
                log_file=root / 'desktop.log',
                python_exe=Path(sys.executable),
            )
            cmd = sup.build_command()
            self.assertIn('--state-api-port', cmd)
            self.assertIn('8765', cmd)
            self.assertIn('--dry-run', cmd)
            self.assertIn('--preferences-file', cmd)
            self.assertIn('--stop-file', cmd)

    def test_supervisor_real_dry_run_lifecycle_and_clean_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefs_path = root / 'prefs.json'
            log_path = root / 'desktop.log'
            sup = DesktopSupervisor(
                port=0,
                dry_run=True,
                preferences_file=prefs_path,
                log_file=log_path,
            )
            try:
                proc = sup.start()
                snapshot = sup.wait_until_ready(timeout_s=15.0)
                self.assertTrue(_is_pid_in_tree(proc.pid, snapshot['session']['pid']))
                self.assertEqual(snapshot['schema_version'], 1)
                url = f'http://127.0.0.1:{sup.port}/'
                # Python-only CI runs the supervisor before the separate Vite build.
                if (DEFAULT_STATIC_DIR / 'index.html').is_file():
                    with urllib.request.urlopen(url, timeout=2) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn('RoomSync', resp.read().decode('utf-8'))
                else:
                    with self.assertRaises(urllib.error.HTTPError) as missing:
                        urllib.request.urlopen(url, timeout=2)
                    self.assertEqual(missing.exception.code, 404)
            finally:
                rc = sup.stop(timeout_s=8.0)
            self.assertEqual(rc, 0)
            self.assertFalse(sup.stop_file.exists())

    def test_install_launchers_writes_repo_scripts_and_shortcut_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            desktop = root / 'desktop'
            (repo / 'roomsync').mkdir(parents=True)
            (repo / 'roomsync' / 'roomsync.ico').write_bytes(b'ico')
            with patch('roomsync.desktop.subprocess.run') as run_mock, \
                    patch('roomsync.desktop._set_shortcut_app_id') as set_app_id:
                created = install_launchers(desktop_dir=desktop, repo_dir=repo)
            if sys.platform == 'win32':
                set_app_id.assert_called_once_with(desktop / 'RoomSync.lnk')
            self.assertIn('roomsync.ico,0', run_mock.call_args.args[0][-1])
            self.assertTrue(created['vbs'].is_file())
            self.assertTrue(created['cmd'].is_file())
            self.assertIn('pythonw.exe', created['vbs'].read_text(encoding='utf-8'))
            self.assertIn('-m roomsync.desktop', created['cmd'].read_text(encoding='utf-8'))
            self.assertEqual(run_mock.call_count, 1)


if __name__ == '__main__':
    unittest.main()
