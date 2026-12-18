# Contributing to RoomSync

Thank you for your interest in contributing to RoomSync.

## Hardware-Free Development

You do not need physical lights, Cider, or an ML environment to develop and test RoomSync. Every automated test mocks hardware transports and playback clocks.

- **Never actuate real hardware in automated tests.** Use `MockUnifiedLight`, mocked `BleakClient` / `BleakScanner` transports, and `SimulatedClock`.
- **Keep `roomsync/show_model.py` dependency-free.** Core timeline data structures must not import BLE/LAN drivers or runtime orchestration modules.
- **Maintain hardware safety guarantees:**
  - Live hardware sessions must hold the shared `InstanceLock` (`roomsync/hardware_lock.py`).
  - Explicit fixture addresses (`ROOMSYNC_*_ADDRESS`, `ROOMSYNC_H6076_IP`) must take precedence over model-name discovery.
  - Connection error recovery must never automatically unpair Bluetooth devices.
- **Preserve privacy and hygiene:**
  - Never commit personal MAC addresses, private LAN IPs, local user-home paths, generated `reports/`, `.tmp/`, or screenshot captures.
  - Audio captured via WASAPI loopback must remain in RAM and never be written to disk as raw PCM.
- **Respect reduced motion in UI changes:** Any change to frontend transitions, layout shifts, or music-reactive visuals must work cleanly under both normal motion and `prefers-reduced-motion: reduce` / `?reduceMotion`.

## Local Setup

```powershell
# Python environment
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -c constraints.txt

# Frontend environment
cd design/instrument-web-prototype
pnpm install --frozen-lockfile
cd ../..
```

## Running Checks Before Opening a Pull Request

```powershell
# Python lint, compilation and unit tests
.\.venv\Scripts\python.exe -m ruff check roomsync tests setup.py
.\.venv\Scripts\python.exe -m compileall -q roomsync tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"

# Frontend type-check, tests, and build
cd design/instrument-web-prototype
pnpm exec tsc --noEmit --noUnusedLocals --noUnusedParameters
pnpm test
pnpm run build
```

If you modify `roomsync/simulator_web/app.js`, also verify syntax:

```powershell
node --check roomsync/simulator_web/app.js
```

## Pull Request Checklist

1. Keep pull requests focused on one change or subsystem.
2. Add or update unit tests covering bug fixes and new behavior.
3. Verify all Python and frontend checks pass locally without physical hardware.
4. Update relevant documentation in `README.md` or `docs/` when behavior or CLI flags change.

## Reporting Security Issues

Please follow [SECURITY.md](SECURITY.md) rather than opening a public issue for security or privacy vulnerabilities.

## License

By contributing to RoomSync, you agree that your contributions will be licensed under the **GNU General Public License v3.0** ([LICENSE](LICENSE)).
