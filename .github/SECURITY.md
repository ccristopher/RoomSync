# Security Policy

## Security boundaries

- The State API (`roomsync/desktop/state_api.py`) binds only to `127.0.0.1`, validates `Host`, `Origin`, and `X-RoomSync-Intent`, and requires a per-process bearer token on mutating requests.
- WASAPI loopback audio stays in RAM and is never written to disk as raw PCM. Capture stops when generation is turned off and no active sync needs it.
- Detailed acquisition logs are opt-in (`--generation-evidence-dir`), and local filesystem paths are stripped from State API responses.
- RoomSync does not download model weights or executable code at runtime.
- Live hardware sessions hold a shared Windows named mutex (`roomsync/hardware/lock.py`), respect explicit device address overrides, and never unpair Bluetooth devices on error.

## Reporting a vulnerability

Please do not open a public issue with exploit details or private logs. Report vulnerabilities privately through **GitHub Security Advisories** ("Report a vulnerability" in the repository's **Security** tab), or contact the maintainer directly. Include a short description, the affected files or endpoints, reproduction steps, and expected impact.

Reports are reviewed on a best-effort basis.
