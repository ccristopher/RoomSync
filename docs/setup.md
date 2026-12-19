# Set up RoomSync

Install RoomSync on Windows 10 or 11 x64 from the [latest release](https://github.com/ccristopher/RoomSync/releases/latest). Open **RoomSync Demo** from the Start menu whenever you want to try the controls without hardware.

- [Connect Cider](#connect-cider)
- [Connect your lights](#connect-your-lights)
- [Automatically generate a show](#automatically-generate-a-show)
- [Advanced wheel installation](#advanced-wheel-installation)

## Connect Cider

1. Start [Cider](https://cider.sh/).
2. In **Cider → Settings → Connectivity**, grant **RoomSync** Playback permission. Also grant Audio for automatic show generation. Library is optional and enables animated cover lookup.
3. Open **RoomSync** from the Start menu. Play a song and check that RoomSync shows its title and playback progress.

For advanced authorization, run the following in PowerShell after installing. Add `--library` to include animated covers, review the permission dialog in Cider, and restart RoomSync after approving.

```powershell
& "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.cider_transition_compat --authorize
```

RoomSync can discover its grant from Cider’s local configuration. For manual setup, set `CIDER_API_TOKEN` in the shell you launch RoomSync from. Use `CIDER_AUDIO_TOKEN` for a separate Playback + Audio grant. Keep credentials out of Git.

## Connect your lights

1. Power on your fixtures, enable Bluetooth, and connect the H6076 and your PC to the same network if you use LAN.
2. In PowerShell, discover fixtures and save their addresses.

   ```powershell
   & "$env:LOCALAPPDATA\Programs\RoomSync\runtime\python.exe" -m roomsync.hardware_discovery --lan --save
   ```

3. Restart RoomSync and check the fixture status in the desktop app.

Device discovery writes `~/.roomsync/devices.json`. If discovery reports that the file is invalid, repair it or move it aside and try again. For manual overrides, use `ROOMSYNC_H6076_ADDRESS`, `ROOMSYNC_H617A_ADDRESS`, or `ROOMSYNC_ZENGGE_ADDRESS`. Set `ROOMSYNC_H6076_IP` to override the H6076 LAN address. The H6076 and H617A support seven and fifteen color segments respectively.

## Automatically generate a show

1. Make sure Beat This! is set up. If setup was skipped or interrupted, open **Set up RoomSync Beat This!** from the Start menu. It installs the model once. The app analyzes captured audio on your PC, and raw audio is never saved to disk.
2. In Cider, turn off **Automix**, **Crossfade**, and **crossfade on skip**. Cider 4.1.0.11126 reports some handoffs as crossfades. RoomSync uses the Audio grant and verifies the settings to interpret those events. Other Cider versions can play existing shows, but RoomSync may reject new captures at ambiguous transitions.
3. Enable **Autopilot** in RoomSync. Play a track with no saved show from the start and let it play through without seeking. Check the Autopilot status for **Show ready**. Play the track again to verify that RoomSync uses the saved show.

## Advanced wheel installation

Download the wheel from the latest release. With Python 3.12 or newer, open PowerShell in the download folder and run:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install .\roomsync-0.1.1-py3-none-any.whl
.\.venv\Scripts\roomsync-desktop.exe --dry-run
```

For live playback, launch `roomsync-desktop.exe` without `--dry-run`. Add `--simulator` to open the companion simulator. Substitute `.\.venv\Scripts\python.exe` for the installer Python path in the setup commands above.

For live automatic generation, install the wheel with its ML extra into that same environment.

```powershell
.\.venv\Scripts\python.exe -m pip install ".\roomsync-0.1.1-py3-none-any.whl[ml]"
```

Download the [official Beat This! checkpoint](https://cloud.cp.jku.at/public.php/dav/files/7ik4RrBKTS273gp/final0.ckpt) and place it at `~/.cache/torch/hub/checkpoints/beat_this-final0.ckpt`. The v0.1.1 model SHA-256 is `8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331`. The wheel includes both the desktop console and the simulator frontend.
