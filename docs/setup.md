# Setup

Download `RoomSyncSetup.exe` from the [latest release](https://github.com/ccristopher/RoomSync/releases/latest) on Windows 10 or 11 x64. You can open **RoomSync Demo** from the Start menu at any time to explore the UI with virtual lights.

- [Connect Cider](#connect-cider)
- [Connect your lights](#connect-your-lights)
- [Generate shows automatically](#generate-shows-automatically)
- [Verify the installer](#verify-the-installer)
- [Running from source](#running-from-source)

## Connect Cider

1. Start [Cider](https://cider.sh/).
2. Open **Settings -> Connectivity** and grant **RoomSync** Playback permission. Grant Audio as well if you want automatic show generation. Library permission is optional and enables animated artwork.
3. Launch **RoomSync** from the Start menu, play a song, and confirm the track title and progress appear.

If you prefer the guided CLI authorization flow (add `--library` for animated covers):

```powershell
& "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.audio.cider_compat --authorize
```

Approve the prompt in Cider and restart RoomSync. By default RoomSync reads the grant from Cider's local config. You can also pass `CIDER_API_TOKEN` (and optionally `CIDER_AUDIO_TOKEN`) in your environment. Do not commit tokens to Git.

## Connect your lights

1. Turn on your lights, enable Bluetooth, and keep the H6076 on the same LAN as your PC if you plan to use UDP control.
2. Scan and save your fixture addresses:

   ```powershell
   & "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.hardware.discovery --lan --save
   ```

3. Restart RoomSync and check the fixture cards in the app.

Discovery saves addresses to `~/.roomsync/devices.json`. To override them manually, set `ROOMSYNC_H6076_ADDRESS`, `ROOMSYNC_H617A_ADDRESS`, `ROOMSYNC_ZENGGE_ADDRESS`, or `ROOMSYNC_H6076_IP`. The H6076 has 7 addressable color segments and the H617A has 15.

## Generate shows automatically

1. Confirm Beat This! is installed. If setup skipped it, run **Set up RoomSync Beat This!** from the Start menu. Audio analyzed for show generation stays in RAM and is never written to disk.
2. In Cider, turn off **Automix**, **Crossfade**, and **crossfade on skip**. Cider 4.1.0.11126 reports some track handoffs as crossfades, so RoomSync checks those settings with the Audio grant before accepting a recording.
3. Turn on **Autopilot** and play an uncached track from the start without seeking. When Autopilot reports **Show ready**, future plays reuse the saved show.

## Verify the installer

GitHub computes a SHA-256 digest for every release asset and displays it on the Releases page and API. Compare your download in PowerShell:

```powershell
Get-FileHash .\RoomSyncSetup.exe -Algorithm SHA256
```

## Running from source

See [.github/CONTRIBUTING.md](../.github/CONTRIBUTING.md) if you want to run RoomSync from a checkout, build the UI, or set up the optional ML environment.
