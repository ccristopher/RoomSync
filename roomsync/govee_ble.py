"""
roomsync.govee_ble
~~~~~~~~~~~~~~~~~~
BLE client for the Govee H617A RGBIC LED strip.

Protocol source / evidence basis
---------------------------------
The H617A uses Govee's standard 20-byte BLE command framing.
The following information is derived from community reverse-engineering:

  • algrym/govee-ble-h617a (GitHub) — scene-mapping & connection hardening
  • rnodern/govee-h617a-ble (GitHub) — power/color packet captures from
    iOS/Android app BLE traffic
  • Home Assistant community thread: Govee BLE local control (multiple
    contributors, 2022-2024) — characteristic UUIDs, checksum algorithm,
    segmented color format, heartbeat interval

STATUS OF EACH ITEM
  ✓ Verified by multiple independent sources (community captures + HA thread)
  ⚠ Assumed — plausible from related models, NOT yet confirmed on this unit

CHARACTERISTIC UUIDs
  Write : 00010203-0405-0607-0809-0a0b0c0d2b11  ✓ (multiple sources)
  Notify: 00010203-0405-0607-0809-0a0b0c0d2b10  ✓ (read-back / optional)

PACKET FORMAT (all commands)
  Byte  0    : 0x33  — fixed command header               ✓
  Byte  1    : opcode                                      ✓
  Bytes 2–18 : payload, zero-padded                        ✓
  Byte 19    : XOR checksum of bytes 0–18                  ✓

POWER ON/OFF (opcode 0x01)
  On  = [0x33, 0x01, 0x01, 0x00 × 16, 0x33]              ✓
  Off = [0x33, 0x01, 0x00, 0x00 × 16, 0x32]              ✓

BRIGHTNESS (opcode 0x04)
  [0x33, 0x04, level, 0x00 × 16, checksum]
  level: 0x00 (0%) – 0x64 (100%)                          ✓

COLOR — SEGMENTED FORMAT (opcodes 0x05 / sub 0x15)
  Plain RGB  (33 05 02 R G B …) is IGNORED by H617A firmware.
  Required format:
    33 05 15 01 R G B 00 00 00 00 00 FF 7F 00 00 00 00 00 [XOR]
  Bytes 12-13 are the little-endian mask: FF 7F selects all 15 segments.
  Jaano/govee_lights implements subset masks in this same packet. Subset
  operation has been validated on the local H617A and is enabled by default.
  rnodern/govee-h617a-ble demonstrates a separate multipart DIY path;
  that upload protocol is not implemented by RoomSync V6F.1.

HEARTBEAT (keep-alive)
  Frame: aa 01 00 … 00 ab
  H617A drops the BLE connection after ~10 s of inactivity.
  Send every ~2 s to maintain a persistent session.        ✓ (HA thread)

WRITE TYPE
  response=True (acknowledged Write Request) is recommended over
  Write Without Response for reliability on Windows BLE stack.  ⚠ assumption

Windows note
  On Windows, Bleak may represent the device address as a GUID string
  (e.g. "{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}") rather than a colon-
  separated MAC. BleakScanner.discover() returns BLEDevice objects whose
  .address field is always correct for the current platform.
"""

from __future__ import annotations

from roomsync.timing_diagnostics import lifecycle, background_scope, ble_write

import asyncio
import logging
import sys
import time
from typing import Optional

# ---------------------------------------------------------------------------
# Optional import — fail with a clear message if bleak is not installed
# ---------------------------------------------------------------------------
try:
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError
    try:
        from bleak.backends.device import BLEDevice
    except ImportError:  # pragma: no cover
        from bleak import BLEDevice
except ImportError:  # pragma: no cover
    raise ImportError(
        "The 'bleak' package is required for Govee H617A Bluetooth control.\n"
        "Install it with:  py -m pip install bleak\n"
        "Then re-run this script."
    )

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# BLE characteristic UUIDs
# ---------------------------------------------------------------------------

CHAR_WRITE_UUID  = "00010203-0405-0607-0809-0a0b0c0d2b11"
CHAR_NOTIFY_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

_PACKET_LEN      = 20          # every command frame is exactly 20 bytes
_CMD_HEADER      = 0x33        # fixed first byte of every control packet
_CMD_POWER       = 0x01
_CMD_BRIGHTNESS  = 0x04
_CMD_COLOR       = 0x05
_COLOR_SUB_MODE  = 0x15        # segmented RGBIC color sub-mode

CONNECT_TIMEOUT_S    = 10.0    # seconds to wait for initial BLE connection
WRITE_TIMEOUT_S      = 5.0     # seconds to wait for an acknowledged write
HEARTBEAT_INTERVAL_S = 2.0     # keep-alive period to prevent firmware disconnect
H617A_SEGMENT_COUNT = 15
H617A_WHOLE_DEVICE_MASK = 0x7FFF

SCAN_TIMEOUT_S       = 8.0     # seconds for BleakScanner discovery pass

# The device advertises itself with this name prefix (case-sensitive)
GOVEE_NAME_PREFIXES = ("Govee_H617A", "GVH617A", "Govee H617A")


# ---------------------------------------------------------------------------
# Packet construction helpers
# ---------------------------------------------------------------------------

def _xor_checksum(data: list[int]) -> int:
    """XOR all bytes and return the result masked to 8 bits."""
    result = 0
    for b in data:
        result ^= b
    return result & 0xFF


def _build_packet(payload: list[int]) -> bytes:
    """
    Pad *payload* to 19 bytes and append an XOR checksum for byte 20.

    Parameters
    ----------
    payload : list of ints, length ≤ 19, representing bytes 0–18.

    Returns
    -------
    bytes of length 20.
    """
    if len(payload) > 19:
        raise ValueError(f"Payload too long ({len(payload)} > 19 bytes before checksum)")
    padded = list(payload) + [0x00] * (19 - len(payload))
    checksum = _xor_checksum(padded)
    return bytes(padded + [checksum])


def build_power_packet(on: bool) -> bytes:
    """20-byte power on/off command packet."""
    state = 0x01 if on else 0x00
    return _build_packet([_CMD_HEADER, _CMD_POWER, state])


def build_brightness_packet(level: int) -> bytes:
    """
    20-byte brightness command packet.

    Parameters
    ----------
    level : int, 0–100 (percentage).
    """
    if not 0 <= level <= 100:
        raise ValueError(f"Brightness must be 0–100, got {level}")
    return _build_packet([_CMD_HEADER, _CMD_BRIGHTNESS, level])


def build_color_packet(r: int, g: int, b: int) -> bytes:
    """
    20-byte segmented RGB color command packet (H617A-specific format).

    Uses the mandatory 0x15 sub-mode and 0xFF 0x7F trailer required by
    the H617A firmware. Plain RGB (33 05 02 R G B) is silently ignored.

    Parameters
    ----------
    r, g, b : int, 0–255 each.
    """
    for name, val in (("r", r), ("g", g), ("b", b)):
        if not 0 <= val <= 255:
            raise ValueError(f"Channel '{name}' must be 0–255, got {val}")

    # Verified packet structure (community captures):
    #   [0] 0x33  header
    #   [1] 0x05  color opcode
    #   [2] 0x15  segmented sub-mode
    #   [3] 0x01  static color command subtype
    #   [4] R
    #   [5] G
    #   [6] B
    #   [7-11] 0x00 padding
    #   [12] 0xFF  \ whole-strip mask (low byte) — device drops packet without these
    #   [13] 0x7F  / high byte
    #   [14-18] 0x00 padding
    #   [19] XOR checksum
    payload = [
        _CMD_HEADER,
        _CMD_COLOR,
        _COLOR_SUB_MODE,
        0x01,       # static color subtype
        r, g, b,
        0x00, 0x00, 0x00, 0x00, 0x00,
        0xFF, 0x7F,  # whole-strip mask
        0x00, 0x00, 0x00, 0x00, 0x00,
    ]
    return _build_packet(payload)


def build_segment_color_packet(r: int, g: int, b: int, mask: int) -> bytes:
    """H617A mask layout from Jaano/govee_lights.

    Bit 0 selects logical segment 1; bits 0..14 are valid. This is the
    ordinary 33 05 15 frame with its little-endian mask at bytes 12..13,
    not the separate multipart DIY protocol. Enabled in the main build.
    """
    if type(mask) is not int or not 1 <= mask <= H617A_WHOLE_DEVICE_MASK:
        raise ValueError('H617A mask must be an integer in 1..0x7FFF')
    if any(type(c) is not int or not 0 <= c <= 255 for c in (r,g,b)):
        raise ValueError('H617A RGB channels must be integers in 0..255')
    data=list(build_color_packet(r,g,b)[:19])
    data[12:14]=[mask & 255,mask >> 8]
    return _build_packet(data)


def build_heartbeat_packet() -> bytes:
    """
    20-byte keep-alive packet.

    The H617A disconnects after ~10 s of idle BLE activity.
    Send this every ~2 s to maintain a persistent connection.
    Header is 0xAA (not 0x33), checksum = 0xAA ^ 0x01 = 0xAB.
    """
    return _build_packet([0xAA, 0x01])


# ---------------------------------------------------------------------------
# Device discovery
# ---------------------------------------------------------------------------

async def discover_h617a(
    timeout: float = SCAN_TIMEOUT_S,
) -> list[tuple[str, str]]:
    """
    Scan for nearby Govee H617A devices via BLE advertisement.

    Returns
    -------
    list of (address, name) tuples for devices whose advertised name
    starts with a known H617A prefix.  Empty list if none found.

    Notes
    -----
    On Windows, *address* may be a GUID string rather than a colon-MAC.
    Pass it directly to GoveeBleDevice or BleakClient — both accept it.
    """
    logger.debug("Starting BLE scan (%.1f s)…", timeout)
    found: list[tuple[str, str]] = []
    devices = await BleakScanner.discover(timeout=timeout)
    for dev in devices:
        name = dev.name or ""
        logger.debug("  BLE device: %s  [%s]", name, dev.address)
        if any(name.startswith(prefix) for prefix in GOVEE_NAME_PREFIXES):
            found.append((dev.address, name))
    return found


async def find_h617a_device(
    address: Optional[str] = None,
    timeout: float = SCAN_TIMEOUT_S,
) -> tuple[Optional[BLEDevice], float]:
    """
    Search for an H617A device and return (BLEDevice, elapsed_ms).

    Stops scanning immediately upon detecting the target device, avoiding
    the full scan timeout penalty of ``discover()``.

    Parameters
    ----------
    address : BLE address/GUID string to find, or None to match by name prefix.
    timeout : Maximum scan duration in seconds.

    Returns
    -------
    tuple of (BLEDevice or None, elapsed_ms).
    """
    t0 = time.perf_counter()
    device: Optional[BLEDevice] = None

    if address:
        addr_clean = address.strip().lower()

        def match_addr(dev: BLEDevice, _adv=None, *args, **kwargs) -> bool:
            return dev.address.lower() == addr_clean

        device = await BleakScanner.find_device_by_filter(match_addr, timeout=timeout)
    else:

        def match_name(dev: BLEDevice, _adv=None, *args, **kwargs) -> bool:
            name = dev.name or ""
            return any(name.startswith(p) for p in GOVEE_NAME_PREFIXES)

        device = await BleakScanner.find_device_by_filter(match_name, timeout=timeout)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return device, elapsed_ms


async def clear_stale_pairing(address: str) -> bool:
    """Explicit repair only. This removes an existing Windows pairing."""
    if sys.platform != "win32":
        return False
    try:
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        clean_addr = address.replace(":", "").replace("-", "").strip()
        addr_int = int(clean_addr, 16)
        ble_dev = await BluetoothLEDevice.from_bluetooth_address_async(addr_int)
        if ble_dev and hasattr(ble_dev, "device_information"):
            di = ble_dev.device_information
            if di.pairing and di.pairing.is_paired:
                logger.warning(
                    "[H617A BLE] Removing Windows pairing for %s...",
                    address,
                )
                res = await di.pairing.unpair_async()
                logger.info("[H617A BLE] Unpair result: %s", res.status)
                return True
    except Exception as exc:
        logger.debug("[H617A BLE] clear_stale_pairing check note: %s", exc)
    return False


# ---------------------------------------------------------------------------
# Device client
# ---------------------------------------------------------------------------

class GoveeBleDevice:
    """
    Async BLE client for a single Govee H617A LED strip.

    Supports either a BLE address string or an already-discovered BLEDevice
    object to avoid redundant BLE scans. Includes high-resolution timing
    instrumentation for connection, disconnection, and GATT writes.

    Parameters
    ----------
    target : BLE address string (colon-MAC or Windows GUID) OR a BLEDevice object.
    """

    def __init__(self, target: str | BLEDevice, *, segment_control_enabled: bool = True) -> None:
        if isinstance(target, str):
            self.address: str = target
            self._target: str | BLEDevice = target
        else:
            self.address = target.address
            self._target = target
        self.segment_control_enabled = segment_control_enabled
        self._client: Optional[BleakClient] = None
        self._keepalive_task: Optional[asyncio.Task] = None

        # Timing instrumentation (in milliseconds)
        self.connect_time_ms: float = 0.0
        self.disconnect_time_ms: float = 0.0
        self.last_write_time_ms: float = 0.0
        self.write_history: list[tuple[str, float]] = []

    # ------------------------------------------------------------------
    # Context manager — connect / disconnect automatically
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "GoveeBleDevice":
        await self.connect()
        return self

    async def __aexit__(self, *_) -> None:
        await self.disconnect()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    @lifecycle("connect")
    async def connect(self, timeout: float = CONNECT_TIMEOUT_S) -> float:
        """
        Establish a BLE connection to the H617A.

        Returns
        -------
        float: Connection setup duration in milliseconds.

        Raises
        ------
        BleakError   if the device cannot be connected within *timeout* s.
        TimeoutError if asyncio.wait_for cancels the attempt.
        """
        if self._client and self._client.is_connected:
            logger.debug("Already connected to %s", self.address)
            return 0.0

        logger.info("Connecting to H617A at %s…", self.address)
        winrt_kwargs = {"use_cached_services": True}
        self._client = BleakClient(self._target, winrt=winrt_kwargs)
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(self._client.connect(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await self._safe_disconnect()
            raise TimeoutError(
                f"BLE connection to {self.address} timed out after {timeout:.0f} s.\n"
                "  • Confirm the strip is powered on and within ~10 m of your PC.\n"
                "  • Ensure Windows Bluetooth is enabled (Settings → Bluetooth).\n"
                "  • Try pairing the device first via Windows Bluetooth settings."
            ) from exc
        except BleakError as exc:
            await self._safe_disconnect()
            raise BleakError(
                f"BLE connection to {self.address} failed: {exc}\n"
                "  • The device may already be connected to another host (phone/app).\n"
                "  • Close the Govee Home app on all phones before running this script.\n"
                "  • On Windows, try 'Remove device' in BT settings and re-pair."
            ) from exc
        finally:
            self.connect_time_ms = (time.perf_counter() - t0) * 1000.0

        logger.info("Connected to %s in %.2f ms", self.address, self.connect_time_ms)
        return self.connect_time_ms

    @lifecycle("disconnect")
    async def disconnect(self) -> float:
        """
        Cleanly disconnect from the H617A and cancel any keep-alive task.

        Returns
        -------
        float: Disconnection duration in milliseconds.
        """
        await self.stop_keepalive()
        t0 = time.perf_counter()
        try:
            await self._safe_disconnect()
        finally:
            self.disconnect_time_ms = (time.perf_counter() - t0) * 1000.0
        logger.info("Disconnected from %s in %.2f ms", self.address, self.disconnect_time_ms)
        return self.disconnect_time_ms

    async def _safe_disconnect(self) -> None:
        if self._client:
            try:
                if self._client.is_connected:
                    await self._client.disconnect()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Disconnect error (ignored): %s", exc)
            finally:
                self._client = None

    # ------------------------------------------------------------------
    # GATT property inspection
    # ------------------------------------------------------------------

    def get_characteristic_properties(self, uuid: str = CHAR_WRITE_UUID) -> list[str]:
        """
        Return the supported GATT properties for the specified characteristic UUID.

        Raises RuntimeError if not connected.
        """
        if not self._client or not self._client.is_connected:
            raise RuntimeError("Not connected. Call connect() before inspecting properties.")
        if not self._client.services:
            return []
        char = self._client.services.get_characteristic(uuid)
        if not char:
            return []
        return list(char.properties)

    # ------------------------------------------------------------------
    # Public command methods
    # ------------------------------------------------------------------

    async def turn_on(self) -> float:
        """Power the strip on. Returns write time in ms."""
        pkt = build_power_packet(True)
        logger.debug("turn_on → %s", pkt.hex())
        return await self._write(pkt, label="turn_on")

    async def turn_off(self) -> float:
        """Power the strip off. Returns write time in ms."""
        pkt = build_power_packet(False)
        logger.debug("turn_off → %s", pkt.hex())
        return await self._write(pkt, label="turn_off")

    async def set_brightness(self, level: int) -> float:
        """
        Set brightness. Returns write time in ms.

        Parameters
        ----------
        level : 0–100 (percentage).
        """
        pkt = build_brightness_packet(level)
        logger.debug("set_brightness(%d) → %s", level, pkt.hex())
        return await self._write(pkt, label=f"brightness_{level}")

    async def set_color(self, r: int, g: int, b: int) -> float:
        """
        Set a static RGB color across all segments. Returns write time in ms.

        Parameters
        ----------
        r, g, b : 0–255 each.
        """
        pkt = build_color_packet(r, g, b)
        logger.debug("set_color(%d, %d, %d) → %s", r, g, b, pkt.hex())
        return await self._write(pkt, label=f"color_{r}_{g}_{b}")

    async def set_color_mask(self, r: int, g: int, b: int, mask: int) -> float:
        """One acknowledged write on the existing connection; no retry/upload."""
        if not self.segment_control_enabled:
            raise RuntimeError('H617A segment control is disabled')
        return await self._write(build_segment_color_packet(r,g,b,mask), label=f'segment_mask_{mask:04x}')

    # ------------------------------------------------------------------
    # Keep-alive (long-session use only)
    # ------------------------------------------------------------------

    async def start_keepalive(self, interval: float = HEARTBEAT_INTERVAL_S) -> None:
        """
        Begin sending heartbeat packets to prevent firmware idle-disconnect.

        Call this after ``connect()`` if you plan to hold the connection
        open between commands.  ``disconnect()`` cancels the task automatically.
        """
        if self._keepalive_task and not self._keepalive_task.done():
            return  # Already running
        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(interval), name="govee_ble_keepalive"
        )

    async def stop_keepalive(self) -> None:
        """Cancel the keep-alive loop if running."""
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
        self._keepalive_task = None

    async def _keepalive_loop(self, interval: float) -> None:
        pkt = build_heartbeat_packet()
        consecutive_failures = 0
        while True:
            await asyncio.sleep(interval)
            try:
                with background_scope(device="H617A", operation="heartbeat"):
                    await self._write(pkt, response=False, label="heartbeat")
                consecutive_failures = 0
                logger.debug("heartbeat sent")
            except Exception as exc:  # noqa: BLE001
                consecutive_failures += 1
                logger.warning("Heartbeat failed (%d): %s", consecutive_failures, exc)
                if not self._client or not self._client.is_connected or consecutive_failures >= 3:
                    break

    # ------------------------------------------------------------------
    # Internal write helper
    # ------------------------------------------------------------------

    async def _write(
        self,
        packet: bytes,
        response: bool = True,
        timeout: float = WRITE_TIMEOUT_S,
        label: str = "",
    ) -> float:
        """
        Write *packet* to the GATT write characteristic.

        Uses response=True (acknowledged Write Request) by default,
        which is more reliable on Windows' BLE stack than Write Without
        Response.  Heartbeat packets use response=False for low overhead.

        Returns
        -------
        float: Duration of the write in milliseconds.

        Raises
        ------
        RuntimeError  if not connected before writing.
        BleakError    on BLE-level write failures.
        TimeoutError  if the write is not acknowledged within *timeout* s.
        """
        if not self._client or not self._client.is_connected:
            raise RuntimeError(
                "Not connected. Call connect() or use the async context manager."
            )
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(
                ble_write(self, self._client,
                    CHAR_WRITE_UUID, packet, response=response
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"Write to {CHAR_WRITE_UUID} timed out after {timeout:.0f} s.\n"
                "  • The device may have disconnected (check LED blink pattern).\n"
                "  • Try reconnecting."
            ) from exc
        finally:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            self.last_write_time_ms = duration_ms
            tag = label or packet[:2].hex()
            self.write_history.append((tag, duration_ms))

        logger.debug(
            "Write '%s' completed in %.2f ms (response=%s)",
            tag, duration_ms, response
        )
        return duration_ms
