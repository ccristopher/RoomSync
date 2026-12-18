"""
roomsync.zengge_ble
~~~~~~~~~~~~~~~~~~~
BLE client for ZENGGE / LEDnetWF sunset projector lamps (product 0x27 / Ctrl_Mini_RGBW).

Protocol source & reverse-engineering basis
-------------------------------------------
This implementation is based on the verified protocol reverse-engineering in:
  • 8none1/lednetwf_ble (GitHub Home Assistant custom component)
  • Specifically release v2.0.1-beta15, PR #104, and DISCOVERIES.md:
    "0x3B colour: bytes 7-9 are a delay, and BLE v5 Ctrl_Mini_RGBW ignores 0x31"

Key Protocol Discoveries for Product 0x27 (Ctrl_Mini_RGBW, BLE v5+):
  1. IDENTIFICATION:
     - Advertised name follows long-form convention: "LEDnetWF" + generation (2 hex)
       + product_id (4 hex) + MAC suffix (6 hex), e.g. "LEDnetWF02002742D916" -> 0x0027.
     - Advertisement Manufacturer Data (Format B, 27 bytes):
       Byte 0    : Status (sta)
       Byte 1    : BLE version (>= 5 for modern firmware)
       Bytes 2-7 : MAC address (big-endian)
       Bytes 8-9 : Product ID (0x0027 for Ctrl_Mini_RGBW sunset projector)
       Byte 10   : Firmware version (e.g. 0x14 = 20)
       Byte 11   : LED version (e.g. 0x01) -> together string "14.01"
       Byte 14   : Power state (0x23 = ON, 0x24 = OFF)
       Byte 15   : Mode type (0x61 = static color/white)
       Byte 16   : Sub-mode (0x16 on product 0x27 fw 14.01)
       Byte 17   : Constant 0x0F
       Bytes 18-20: Active RGB color (R, G, B)
       Byte 21   : White level / brightness
       Byte 24   : Color mode flag (0xF0 = RGB mode, 0x0F = white mode)

  2. TRANSPORT FRAMING:
     - GATT Service: 0000ffff-0000-1000-8000-00805f9b34fb
     - Write Characteristic: 0000ff01-0000-1000-8000-00805f9b34fb
     - Notify Characteristic: 0000ff02-0000-1000-8000-00805f9b34fb
     - Packet Transport Header (8 bytes):
       Byte 0: Header flags (0x00)
       Byte 1: Sequence number (0-255; incremented per packet, repeated seq numbers may be dropped)
       Bytes 2-3: Frag control (0x80, 0x00 = complete unfragmented frame)
       Bytes 4-5: Total payload length (big-endian, e.g. 0x00, 0x0D for 13-byte raw command)
       Byte 6: Payload length + 1 (e.g. 0x0E)
       Byte 7: Command family ID (0x0B = control command without response, 0x0A = state query)
       Bytes 8..: Raw payload + 1-byte raw checksum (sum(raw_bytes) & 0xFF)

  3. COMMANDS:
     - Power Control (0x3B):
       Raw payload (12 bytes + checksum = 13 bytes):
       [0x3B, mode, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x32, 0x00, 0x00, checksum]
       mode: 0x23 (ON), 0x24 (OFF)
       Wrapped packet length: 21 bytes.

     - Color & Brightness Control (0x3B 0xA1, unified v2 format):
       Legacy 0x31 command format is IGNORED by BLE v5 product 0x27 firmware.
       Color must be converted from RGB to HSV (H: 0-360, S: 0-100, V: 0-100).
       Hue & Saturation packed: packed = (h << 7) | s; hs_hi = packed >> 8, hs_lo = packed & 0xFF.
       CRITICAL: Bytes 7-9 are a 24-bit big-endian DELAY in milliseconds!
       Sending RGB in bytes 7-9 caused blue to arrive after 255 ms, green after 65 s,
       and red after hours. ZEROS must be sent for instant updates!
       Raw payload (12 bytes + checksum = 13 bytes):
       [0x3B, 0xA1, hs_hi, hs_lo, brightness_0_100, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, checksum]
       Wrapped packet length: 21 bytes.

     - Standalone Brightness (0x3B 0x01):
       [0x3B, 0x01, 0x00, 0x00, bright_pct, 0x00, bright_pct, 0x00, 0x00, 0x00, 0x00, 0x00, checksum]
       Wrapped packet length: 21 bytes.

     - White Mode (0x3B 0xB1):
       The sunset projector has a single cool white channel. All CCT mapped to it.
       [0x3B, 0xB1, 0x00, 0x00, 0x00, 0x00, bright_pct, 0x00, 0x00, 0x00, 0x00, 0x00, checksum]
       Wrapped packet length: 21 bytes.
"""

from __future__ import annotations

from roomsync.timing_diagnostics import lifecycle, ble_write

import asyncio
import colorsys
import logging
import time
from typing import Optional, Tuple, Dict, Any, List

try:
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError
    try:
        from bleak.backends.device import BLEDevice
    except ImportError:  # pragma: no cover
        from bleak import BLEDevice
except ImportError:  # pragma: no cover
    raise ImportError(
        "The 'bleak' package is required for ZENGGE Bluetooth Low Energy control.\n"
        "Install it with:  py -m pip install bleak\n"
        "Then re-run this script."
    )

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# GATT UUIDs & Constants
# ---------------------------------------------------------------------------

SERVICE_UUID             = "0000ffff-0000-1000-8000-00805f9b34fb"
CHAR_WRITE_UUID          = "0000ff01-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY_UUID         = "0000ff02-0000-1000-8000-00805f9b34fb"

# Verified Target Hardware Family
ZENGGE_NAME_PREFIX       = "LEDnetWF"
PRODUCT_ID_CTRL_MINI_RGBW = 0x0027  # 39 decimal
MIN_SUPPORTED_BLE_VERSION = 5       # Product 0x27 uses unified 0x3B commands on BLE v5+

# Timeouts
DEFAULT_SCAN_TIMEOUT_S   = 5.0
DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_WRITE_TIMEOUT_S  = 5.0

# ---------------------------------------------------------------------------
# Packet Math & Checksum
# ---------------------------------------------------------------------------

def calculate_checksum(data: bytes | bytearray) -> int:
    """Calculate 8-bit sum checksum (sum of all bytes & 0xFF)."""
    return sum(data) & 0xFF


def wrap_command(raw_payload: bytes | bytearray, cmd_family: int = 0x0B, seq: int = 0) -> bytearray:
    """
    Wrap a raw command payload in the 8-byte ZENGGE transport layer format.

    Header layout (8 bytes):
      - Byte 0: Header flags (0x00: version 0, unfragmented)
      - Byte 1: Sequence number (0-255)
      - Bytes 2-3: Frag control (0x80, 0x00: complete single frame)
      - Bytes 4-5: Total payload length (big-endian)
      - Byte 6: Payload length + 1
      - Byte 7: cmdId (0x0A = query/response expected, 0x0B = command without response)
    Followed by raw_payload (including the 1-byte raw checksum).
    """
    payload_len = len(raw_payload)
    packet = bytearray(8 + payload_len)
    packet[0] = 0x00
    packet[1] = seq & 0xFF
    packet[2] = 0x80
    packet[3] = 0x00
    packet[4] = (payload_len >> 8) & 0xFF
    packet[5] = payload_len & 0xFF
    packet[6] = (payload_len + 1) & 0xFF
    packet[7] = cmd_family & 0xFF
    packet[8:] = raw_payload
    return packet


def rgb_to_hsv(r: int, g: int, b: int) -> Tuple[int, int, int]:
    """Convert RGB (0-255) to HSV (hue 0-360, sat 0-100, val 0-100)."""
    r_f = max(0, min(255, r)) / 255.0
    g_f = max(0, min(255, g)) / 255.0
    b_f = max(0, min(255, b)) / 255.0
    h, s, v = colorsys.rgb_to_hsv(r_f, g_f, b_f)
    return (int(round(h * 360)), int(round(s * 100)), int(round(v * 100)))


def pack_hue_saturation(h: int, s: int) -> Tuple[int, int]:
    """
    Pack hue (0-360) and saturation (0-100) into two bytes:
      packed = (hue << 7) | sat
      hs_hi = packed >> 8
      hs_lo = packed & 0xFF
    """
    h_clamped = max(0, min(360, h)) % 360
    s_clamped = max(0, min(100, s))
    packed = (h_clamped << 7) | s_clamped
    return ((packed >> 8) & 0xFF, packed & 0xFF)


# ---------------------------------------------------------------------------
# Command Builders (Product 0x27 / BLE v5+ Unified Protocol)
# ---------------------------------------------------------------------------

def build_power_command(turn_on: bool, seq: int = 0) -> bytearray:
    """
    Build power on/off command using unified 0x3B format.

    Format (13 raw bytes):
      [0x3B, mode, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x32, 0x00, 0x00, checksum]
      mode: 0x23 = ON, 0x24 = OFF
    """
    mode = 0x23 if turn_on else 0x24
    raw_cmd = bytearray([
        0x3B, mode,
        0x00, 0x00, 0x00,  # HSV placeholder
        0x00, 0x00,        # Params
        0x00, 0x00, 0x32,  # Transition time (50ms)
        0x00, 0x00
    ])
    raw_cmd.append(calculate_checksum(raw_cmd))
    return wrap_command(raw_cmd, cmd_family=0x0B, seq=seq)


def build_color_command(
    r: int,
    g: int,
    b: int,
    brightness: int = 100,
    delay_ms: int = 0,
    seq: int = 0
) -> bytearray:
    """
    Build unified-protocol colour command (0x3B 0xA1) for Product 0x27 on BLE v5+.

    CRITICAL DISCOVERY:
      Bytes 7-9 are a 24-bit big-endian delay in milliseconds.
      Legacy Symphony builders sent duplicate RGB here, which caused:
        - Blue (0x0000FF) -> 255 ms delay
        - Green (0x00FF00) -> ~65.5 s delay
        - Red (0xFF0000) -> ~4.6 hours delay
      Delay MUST be 0 (0x00, 0x00, 0x00) for instant responsive updates.

    Brightness: 0-100 (percentage). Firmware stores color pre-scaled by brightness.
    """
    h, s, _ = rgb_to_hsv(r, g, b)
    hs_hi, hs_lo = pack_hue_saturation(h, s)
    bright_clamped = max(0, min(100, brightness))
    delay_clamped = max(0, min(int(delay_ms), 0xFFFFFF))

    raw_cmd = bytearray([
        0x3B,                       # Command opcode
        0xA1,                       # Mode: solid color
        hs_hi, hs_lo,               # Packed hue + saturation
        bright_clamped & 0xFF,      # Brightness (0-100)
        0x00, 0x00,                 # Params
        (delay_clamped >> 16) & 0xFF,
        (delay_clamped >> 8) & 0xFF,
        delay_clamped & 0xFF,       # Delay in ms (must be 0 for live control)
        0x00, 0x00                  # Gradient (0 for instant)
    ])
    raw_cmd.append(calculate_checksum(raw_cmd))
    return wrap_command(raw_cmd, cmd_family=0x0B, seq=seq)


def build_brightness_command(brightness_pct: int, seq: int = 0) -> bytearray:
    """
    Build standalone brightness command using unified 0x3B 0x01 format.
    Brightness is 0-100 (percentage).
    """
    b_val = max(0, min(100, brightness_pct))
    raw_cmd = bytearray([
        0x3B, 0x01,
        0x00, 0x00,
        b_val & 0xFF,
        0x00,
        b_val & 0xFF,
        0x00, 0x00, 0x00,  # Delay (24-bit big-endian)
        0x00, 0x00          # Gradient (16-bit big-endian)
    ])
    raw_cmd.append(calculate_checksum(raw_cmd))
    return wrap_command(raw_cmd, cmd_family=0x0B, seq=seq)


def build_white_command(brightness_pct: int = 100, seq: int = 0) -> bytearray:
    """
    Build white channel command using unified 0x3B 0xB1 format.
    The sunset lamp has a single cool white channel; 0% temperature activates it.
    """
    b_val = max(0, min(100, brightness_pct))
    raw_cmd = bytearray([
        0x3B, 0xB1,
        0x00, 0x00,
        0x00,
        0x00,
        b_val & 0xFF,
        0x00, 0x00, 0x00,
        0x00, 0x00
    ])
    raw_cmd.append(calculate_checksum(raw_cmd))
    return wrap_command(raw_cmd, cmd_family=0x0B, seq=seq)


def build_state_query(seq: int = 0) -> bytearray:
    """
    Build state query command (0x81).
    Response arrives on NOTIFY characteristic (0x0000ff02).
    """
    raw_cmd = bytearray([0x81, 0x8A, 0x8B])
    raw_cmd.append(calculate_checksum(raw_cmd))
    return wrap_command(raw_cmd, cmd_family=0x0A, seq=seq)


# ---------------------------------------------------------------------------
# Advertisement Decoding & Compatibility Check
# ---------------------------------------------------------------------------

def parse_zengge_manufacturer_data(manu_data: Dict[int, bytes]) -> Optional[Dict[str, Any]]:
    """
    Parse ZENGGE / LEDnetWF Format B advertisement manufacturer data.

    Format B layout (typically 27 bytes total):
      Byte 0    : sta (status byte)
      Byte 1    : ble_version (e.g. 5)
      Bytes 2-7 : MAC address (big-endian)
      Bytes 8-9 : product_id (big-endian 16-bit, e.g. 0x0027)
      Byte 10   : firmware_ver (hex encoded, e.g. 0x14 = 20)
      Byte 11   : led_version (hex encoded, e.g. 0x01)
      Byte 12   : check_key_flag
      Byte 13   : firmware_flag
      Byte 14   : power_state (0x23 = ON, 0x24 = OFF)
      Byte 15   : mode_type (0x61 = static color/white)
      Byte 16   : sub_mode (0x16 on product 0x27 fw 14.01)
      Bytes 18-20: RGB (R, G, B)
      Byte 21   : white level (0-255)
      Byte 24   : color mode flag (0xF0 = RGB, 0x0F = white)
    """
    if not manu_data:
        return None

    # Scan for a Format B payload (at least 12 bytes, matching Zengge layout)
    for company_id, data in manu_data.items():
        if len(data) < 12:
            continue

        ble_version = data[1]
        product_id = (data[8] << 8) | data[9]
        mac_address = ":".join(f"{b:02X}" for b in data[2:8])
        firmware_ver = data[10]
        led_version = data[11]
        fw_version_str = f"{firmware_ver:02X}.{led_version:02X}"

        power_state = None
        color_mode = None
        rgb = None
        white_level = None

        if ble_version >= 5 and len(data) > 14:
            if data[14] == 0x23:
                power_state = True
            elif data[14] == 0x24:
                power_state = False

        if ble_version >= 5 and len(data) >= 25:
            flag = data[24]
            if flag == 0xF0:
                color_mode = "rgb"
                rgb = (data[18], data[19], data[20])
            elif flag == 0x0F:
                color_mode = "white"
                white_level = data[21]

        return {
            "company_id": company_id,
            "product_id": product_id,
            "product_id_hex": f"0x{product_id:04X}",
            "ble_version": ble_version,
            "firmware_version": fw_version_str,
            "mac_address": mac_address,
            "power_state": power_state,
            "color_mode": color_mode,
            "rgb": rgb,
            "white_level": white_level,
            "raw_len": len(data),
            "raw_hex": data.hex(" ").upper(),
        }

    return None


def parse_device_name_product_id(name: Optional[str]) -> Optional[int]:
    """Extract product ID from 20-character LEDnetWF name: LEDnetWF02002742D916 -> 0x0027."""
    if not name:
        return None
    name_upper = name.upper()
    if name_upper.startswith("LEDNETWF") and len(name) == 20:
        try:
            return int(name[10:14], 16)
        except ValueError:
            return None
    return None


def verify_projector_compatibility(
    name: Optional[str],
    manu_parsed: Optional[Dict[str, Any]]
) -> Tuple[bool, str]:
    """
    Strict protocol compatibility confirmation.

    Checks:
      1. Product ID is 0x0027 (Ctrl_Mini_RGBW sunset projector).
      2. BLE version is >= 5 (required for unified 0x3B command set).
    """
    if manu_parsed:
        pid = manu_parsed.get("product_id")
        ble_ver = manu_parsed.get("ble_version")

        if pid != PRODUCT_ID_CTRL_MINI_RGBW:
            return (
                False,
                f"Incompatible Product ID: {manu_parsed.get('product_id_hex')} "
                f"(expected 0x{PRODUCT_ID_CTRL_MINI_RGBW:04X} Ctrl_Mini_RGBW)"
            )
        if ble_ver is None or ble_ver < MIN_SUPPORTED_BLE_VERSION:
            return (
                False,
                f"Incompatible BLE Version: {ble_ver} "
                f"(expected >= {MIN_SUPPORTED_BLE_VERSION} for unified 0x3B commands)"
            )
        return (
            True,
            f"Verified Product {manu_parsed.get('product_id_hex')} on BLE v{ble_ver} "
            f"(FW {manu_parsed.get('firmware_version')})"
        )

    # Fallback to name inspection if manufacturer data was not captured
    pid_name = parse_device_name_product_id(name)
    if pid_name == PRODUCT_ID_CTRL_MINI_RGBW:
        return (
            False,
            f"Device name indicates Product 0x{pid_name:04X}, but manufacturer data "
            "could not be captured to confirm BLE version >= 5. Further scan required."
        )

    return (False, f"Device name '{name}' does not match supported ZENGGE sunset projector.")


# ---------------------------------------------------------------------------
# Discovery Helpers
# ---------------------------------------------------------------------------

async def discover_sunset_projectors(timeout: float = DEFAULT_SCAN_TIMEOUT_S) -> List[Dict[str, Any]]:
    """Scan for all advertising ZENGGE devices and report their parsed metadata."""
    logger.debug("Scanning for ZENGGE BLE devices (timeout=%.1f s)...", timeout)
    discovered: List[Dict[str, Any]] = []

    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for ble_device, adv_data in devices.values():
        name = ble_device.name or adv_data.local_name or ""
        parsed_manu = parse_zengge_manufacturer_data(adv_data.manufacturer_data)
        is_lednet = name.upper().startswith(ZENGGE_NAME_PREFIX.upper())
        has_pid = parsed_manu and parsed_manu.get("product_id") == PRODUCT_ID_CTRL_MINI_RGBW

        if is_lednet or has_pid:
            compatible, reason = verify_projector_compatibility(name, parsed_manu)
            discovered.append({
                "address": ble_device.address,
                "name": name,
                "rssi": adv_data.rssi,
                "device": ble_device,
                "manu": parsed_manu,
                "compatible": compatible,
                "reason": reason,
            })

    return discovered


async def find_sunset_projector(
    timeout: float = DEFAULT_SCAN_TIMEOUT_S,
    address: Optional[str] = None
) -> Tuple[BLEDevice, Dict[str, Any]]:
    """
    Locate the target sunset projector immediately on first advertisement.

    Terminates scan instantly upon packet detection rather than waiting full timeout.
    """
    found_device: Optional[BLEDevice] = None
    found_adv: Optional[Any] = None

    def _filter(d: BLEDevice, adv: Any) -> bool:
        nonlocal found_device, found_adv
        if address and d.address.upper() != address.upper():
            return False

        name = d.name or adv.local_name or ""
        parsed_manu = parse_zengge_manufacturer_data(adv.manufacturer_data)
        is_lednet = name.upper().startswith(ZENGGE_NAME_PREFIX.upper())
        is_pid = parsed_manu and parsed_manu.get("product_id") == PRODUCT_ID_CTRL_MINI_RGBW

        if is_lednet or is_pid or (address and d.address.upper() == address.upper()):
            found_device = d
            if parsed_manu:
                found_adv = adv
                return True
            # Keep looking for an advertisement packet that includes manufacturer data
            if found_adv is None:
                found_adv = adv
            return False
        return False

    device = await BleakScanner.find_device_by_filter(_filter, timeout=timeout)
    if not device:
        # Fallback: if we found the device but timed out waiting for manu data, use what we have
        if found_device is not None:
            device = found_device
        else:
            target_str = f"address '{address}'" if address else "a ZENGGE sunset projector"
            raise BleakError(
                f"Could not find {target_str} within {timeout:.1f} s.\n"
                "Ensure the projector is powered on, nearby, and not paired to the ZENGGE phone app."
            )

    parsed_manu = parse_zengge_manufacturer_data(found_adv.manufacturer_data) if found_adv else None
    name = device.name or (found_adv.local_name if found_adv else "")
    compatible, reason = verify_projector_compatibility(name, parsed_manu)

    info = {
        "address": device.address,
        "name": name,
        "rssi": getattr(found_adv, "rssi", None),
        "manu": parsed_manu,
        "compatible": compatible,
        "reason": reason,
    }
    return device, info


# ---------------------------------------------------------------------------
# Device Controller
# ---------------------------------------------------------------------------

class ZenggeProjectorDevice:
    """
    Async client for ZENGGE Sunset Projector (product 0x27 / Ctrl_Mini_RGBW).

    Provides safe connection management, verified protocol validation,
    and power/color control commands.
    """

    def __init__(
        self,
        target: str | BLEDevice,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_S,
        write_timeout: float = DEFAULT_WRITE_TIMEOUT_S,
        write_with_response: bool = False,
    ) -> None:
        if isinstance(target, BLEDevice):
            self._address = target.address
            self._ble_device: Optional[BLEDevice] = target
        else:
            self._address = target
            self._ble_device = None

        self._connect_timeout = connect_timeout
        self._write_timeout = write_timeout
        self._write_with_response = write_with_response
        self._client: Optional[BleakClient] = None
        self._seq = 0

        # Timing metrics
        self.connect_time_ms: float = 0.0
        self.disconnect_time_ms: float = 0.0
        self.last_write_time_ms: float = 0.0

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @lifecycle("connect")
    async def connect(self) -> None:
        """Connect to the projector with timing and characteristic validation."""
        if self.is_connected:
            return

        target_obj = self._ble_device if self._ble_device is not None else self._address
        logger.debug("Connecting to %s (timeout=%.1f s)...", self._address, self._connect_timeout)

        t0 = time.perf_counter()
        try:
            winrt_kwargs = {"use_cached_services": False}
            self._client = BleakClient(target_obj, timeout=self._connect_timeout, winrt=winrt_kwargs)
            await self._client.connect()
            self.connect_time_ms = (time.perf_counter() - t0) * 1000.0
            logger.debug("Connected to %s in %.1f ms", self._address, self.connect_time_ms)
        except Exception as exc:
            self._client = None
            raise BleakError(
                f"Failed to connect to {self._address} after "
                f"{(time.perf_counter() - t0) * 1000.0:.0f} ms: {exc}\n"
                "Troubleshooting:\n"
                "  • Check that the projector is powered on and within Bluetooth range.\n"
                "  • Ensure the ZENGGE mobile app is completely closed (not holding the BLE lock).\n"
                "  • Check Windows Bluetooth settings to ensure the adapter is active."
            ) from exc

    @lifecycle("disconnect")
    async def disconnect(self) -> None:
        """Safely disconnect and release resources."""
        if self._client is not None:
            t0 = time.perf_counter()
            try:
                if self._client.is_connected:
                    await self._client.disconnect()
            except Exception as exc:
                logger.warning("Error during disconnect: %s", exc)
            finally:
                self.disconnect_time_ms = (time.perf_counter() - t0) * 1000.0
                self._client = None

    async def __aenter__(self) -> "ZenggeProjectorDevice":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.disconnect()

    def get_characteristic_properties(self, uuid: str = CHAR_WRITE_UUID) -> List[str]:
        """Inspect GATT properties supported by the specified characteristic."""
        if not self.is_connected or not self._client:
            raise BleakError("Device not connected.")
        char = self._client.services.get_characteristic(uuid)
        if not char:
            raise BleakError(f"Characteristic {uuid} not found in GATT database.")
        return char.properties

    async def _send_packet(self, packet: bytearray) -> float:
        """
        Send a prepared command packet with sequence increment and timing.

        Returns write latency in milliseconds.
        """
        if not self.is_connected or not self._client:
            raise BleakError("Cannot send command: BLE device is not connected.")

        # Update sequence number in transport header (byte 1)
        self._seq = (self._seq + 1) % 256
        packet[1] = self._seq

        pkt_hex = packet.hex(" ").upper()
        logger.debug("Writing to %s: %s (response=%s)", CHAR_WRITE_UUID, pkt_hex, self._write_with_response)

        raw_bytes = bytes(packet)
        t0 = time.perf_counter()
        try:
            await asyncio.wait_for(
                ble_write(self, self._client,
                    CHAR_WRITE_UUID,
                    raw_bytes,
                    response=self._write_with_response
                ),
                timeout=self._write_timeout
            )
        except asyncio.TimeoutError:
            if self._write_with_response:
                logger.debug("Write with response timed out; trying write without response fallback...")
                await asyncio.wait_for(
                    ble_write(self, self._client,
                        CHAR_WRITE_UUID,
                        raw_bytes,
                        response=False
                    ),
                    timeout=self._write_timeout
                )
            else:
                raise BleakError(
                    f"Write to {CHAR_WRITE_UUID} timed out after {self._write_timeout:.1f} s."
                )
        except Exception as exc:
            if self._write_with_response:
                logger.debug("Write with response failed (%s); trying write without response fallback...", exc)
                try:
                    await asyncio.wait_for(
                        ble_write(self, self._client,
                            CHAR_WRITE_UUID,
                            raw_bytes,
                            response=False
                        ),
                        timeout=self._write_timeout
                    )
                except Exception as fallback_exc:
                    raise BleakError(f"GATT write failed on {CHAR_WRITE_UUID}: {fallback_exc}") from fallback_exc
            else:
                raise BleakError(f"GATT write failed on {CHAR_WRITE_UUID}: {exc}") from exc

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.last_write_time_ms = elapsed_ms
        logger.debug("Write completed in %.1f ms", elapsed_ms)
        return elapsed_ms

    async def turn_on(self) -> float:
        """Send power ON command (0x3B 0x23)."""
        packet = build_power_command(turn_on=True, seq=self._seq)
        return await self._send_packet(packet)

    async def turn_off(self) -> float:
        """Send power OFF command (0x3B 0x24)."""
        packet = build_power_command(turn_on=False, seq=self._seq)
        return await self._send_packet(packet)

    async def set_color(self, r: int, g: int, b: int, brightness: int = 100) -> float:
        """
        Set static RGB color with optional brightness (0-100%).

        Uses unified 0x3B 0xA1 format with 0 delay ms.
        """
        packet = build_color_command(r, g, b, brightness=brightness, delay_ms=0, seq=self._seq)
        return await self._send_packet(packet)

    async def set_brightness(self, brightness_pct: int) -> float:
        """Set standalone brightness level (0-100%)."""
        packet = build_brightness_command(brightness_pct, seq=self._seq)
        return await self._send_packet(packet)

    async def set_white(self, brightness_pct: int = 100) -> float:
        """Set white channel brightness (0-100%)."""
        packet = build_white_command(brightness_pct, seq=self._seq)
        return await self._send_packet(packet)
