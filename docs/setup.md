# Set up RoomSync

Install RoomSync on Windows 10 or 11 x64 using **`RoomSyncSetup.exe`** from the [latest release](https://github.com/ccristopher/RoomSync/releases/latest). Open **RoomSync Demo** from the Start menu whenever you want to try the controls without hardware.

- [Connect Cider](#connect-cider)
- [Connect your lights](#connect-your-lights)
- [Automatically generate a show](#automatically-generate-a-show)
- [Running from source](#running-from-source)

## Connect Cider

1. Start [Cider](https://cider.sh/).
2. In **Cider -> Settings -> Connectivity**, grant **RoomSync** Playback permission. Also grant Audio for automatic show generation. Library is optional and enables animated cover lookup.
3. Open **RoomSync** from the Start menu. Play a song and check that RoomSync shows its title and playback progress.

For guided authorization from PowerShell (add `--library` for animated covers):

```powershell
& "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.audio.cider_compat --authorize
```

Approve the permission dialog in Cider and restart RoomSync. RoomSync reads its grant from Cider's local configuration. For manual setup, set `CIDER_API_TOKEN` (and optionally `CIDER_AUDIO_TOKEN`) in the shell you launch RoomSync from. Keep credentials out of Git.

## Connect your lights

1. Power on your fixtures, enable Bluetooth, and connect the H6076 and your PC to the same network if using LAN.
2. In PowerShell, discover fixtures and save their addresses:

   ```powershell
   & "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.hardware.discovery --lan --save
   ```

3. Restart RoomSync and check fixture status in the desktop app.

Discovery writes `~/.roomsync/devices.json`. For manual overrides, set `ROOMSYNC_H6076_ADDRESS`, `ROOMSYNC_H617A_ADDRESS`, `ROOMSYNC_ZENGGE_ADDRESS`, or `ROOMSYNC_H6076_IP`. The H6076 supports 7 color segments and the H617A supports 15.

## Automatically generate a show

1. Make sure **Beat This!** is installed. If setup was skipped or interrupted, run **Set up RoomSync Beat This!** from the Start menu. Audio captured for analysis stays in RAM and is never saved to disk.
2. In Cider, turn off **Automix**, **Crossfade**, and **crossfade on skip**. Cider 4.1.0.11126 reports some handoffs as crossfades; RoomSync uses the Audio grant and verifies those settings to interpret transitions safely.
3. Enable **Autopilot** in RoomSync. Play an uncached track from the beginning without seeking. Once Autopilot reports **Show ready**, replaying the track uses the saved show.

## Verifying the installer

GitHub attaches a native SHA-256 digest to every release asset on the Releases page and API. Compare your download in PowerShell:

```powershell
Get-FileHash .\RoomSyncSetup.exe -Algorithm SHA256
```

## Running from source

Developers and advanced users can build and run RoomSync directly from source without the installer. See [`.github/CONTRIBUTING.md`](../.github/CONTRIBUTING.md) for setup, optional ML environment instructions, and checks.
