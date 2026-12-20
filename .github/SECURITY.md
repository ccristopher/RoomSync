# Security Policy

## Security & Privacy Model

RoomSync is a local desktop lighting orchestration engine designed around the following boundaries:

- **Loopback-only control API:** The State API (`roomsync/desktop/state_api.py`) binds exclusively to `127.0.0.1`, validates `Host`, `Origin`, and `X-RoomSync-Intent` headers, and requires a per-process bearer capability token for mutating control endpoints.
- **In-memory audio processing:** WASAPI process loopback audio used for content synchronization and opt-in provisional show generation stays in RAM and is never written to disk as raw PCM. Audio capture stops automatically when generation is disabled and no active playback sync requires it.
- **Opt-in diagnostics:** Detailed acquisition receipts are disabled by default (`--generation-evidence-dir` is opt-in), and local filesystem paths are redacted from State API generation status responses.
- **Offline model integrity:** RoomSync never downloads ML model weights or external code at runtime.
- **Hardware isolation:** Live hardware sessions acquire a shared Windows named mutex (`roomsync/hardware/lock.py`), enforce explicit device address matching when configured, and never automatically unpair Bluetooth devices on connection errors.

## Reporting a Vulnerability

If you discover a security or privacy issue (for example, unauthorized cross-origin access to the loopback State API, unintended filesystem exposure, unsafe device actuation, or privacy leaks):

1. **Do not open a public GitHub issue** with exploit details or private diagnostic logs.
2. Report the issue privately via **GitHub Security Advisories** ("Report a vulnerability" in the repository's **Security** tab), or contact the repository maintainer directly.
3. Include a clear description of the issue, affected files or endpoints, reproduction steps, and potential impact.

Reports will be reviewed and addressed on a best-effort basis.
