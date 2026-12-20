"""
roomsync.hardware.h6076_ble
~~~~~~~~~~~~~~~~~~
Standalone Bluetooth Low Energy (BLE) client for the Govee H6076 RGBIC Floor Lamp.

Protocol source & evidence basis
---------------------------------
Reverse-engineered from community analysis and physical device inspection:
  • Reference integration: teh-hippo/ha-govee-led-ble (GitHub)
  • Physical GATT inspection on model H6076:
      - Service: 00010203-0405-0607-0809-0a0b0c0d1910
      - Write Char: 00010203-0405-0607-0809-0a0b0c0d2b11 (props: write, read, notify, write-without-response)
      - Notify Char: 00010203-0405-0607-0809-0a0b0c0d2b10 (props: read, notify)
      - Encryption Characteristic (00010203-...-2b12) is ABSENT.
  • Advertisement evidence:
      - Manufacturer Data: {34818: b'\\xec\\x00\\x01\\x01\\x01'}
      - Flags = 0x02, Magic = 0x88EC, Pact = 1.01.
      - Bit 0x40 (encryption flag) is 0: Plaintext transport, NO encryption or PIN pairing required.
  • Command Framing:
      - 20-byte packets, byte 0 is header (0x33 for commands, 0xAA for queries/heartbeat),
        byte 19 is XOR checksum of bytes 0–18.
  • Protocol Comparison with H617A:
      - H6076 uses command grammar "H617A" (0x33 0x05 0x15 0x01 segmented format).
      - Plain RGB (0x33 0x05 0x02 ...) is SILENTLY IGNORED by H6076 firmware (empirically confirmed).
      - Geometry: H6076 has exactly 7 addressable segments (physical IC count 14, 2 ICs/segment).
        Whole-device segment mask is 0x007F (low byte 0x7F, high byte 0x00).
        H617A whole-device mask is 0x7FFF (15 segments).
      - Status readback: H6076 responds to 0xAA queries on notification char 0x2B10.
        Segments are read back via domain 0xA5 across two 4-record pages (page 1: segments 1-4,
        page 2: segments 5-7 + 1 unused slot).
      - Idle watchdog: Like H617A, H6076 firmware terminates idle BLE connections after ~10 seconds.
        A periodic heartbeat frame (0xAA 0x01 0x00 ... 0xAB) every 2.0s maintains a persistent link.
"""

from __future__ import annotations

import argparse
from roomsync.hardware.lock import hardware_session
from roomsync.engine.timing_diagnostics import lifecycle, background_scope, ble_write, observed_lock

import asyncio
import logging
import math
import sys
import time
from typing import Optional, Union, Dict, Any, List, Tuple

try:
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError, BleakDeviceNotFoundError

    try:
        from bleak.backends.device import BLEDevice
    except ImportError:  # pragma: no cover
        from bleak import BLEDevice
except ImportError:  # pragma: no cover
    BleakClient = None
    BleakScanner = None
    BleakError = Exception
    BleakDeviceNotFoundError = Exception
    BLEDevice = Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# BLE Characteristic UUIDs
# ---------------------------------------------------------------------------

CHAR_WRITE_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
CHAR_NOTIFY_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

# ---------------------------------------------------------------------------
# Device Constants & Protocol Parameters
# ---------------------------------------------------------------------------

GOVEE_H6076_PREFIXES = ("Govee_H6076", "GVH6076", "H6076")

H6076_SEGMENT_COUNT = 7
H6076_WHOLE_DEVICE_MASK = 0x007F  # 7 segments: bits 0-6

_PACKET_LEN = 20
_CMD_HEADER = 0x33
_QUERY_HEADER = 0xAA

_CMD_POWER = 0x01
_CMD_BRIGHTNESS = 0x04
_CMD_MULTI = 0x05
_MULTI_SUB_STATIC = 0x15
_STATIC_SUB_COLOR = 0x01

CONNECT_TIMEOUT_S = 10.0
WRITE_TIMEOUT_S = 5.0
HEARTBEAT_INTERVAL_S = 2.0
SCAN_TIMEOUT_S = 8.0


# ---------------------------------------------------------------------------
# Packet Construction Helpers
# ---------------------------------------------------------------------------


def _xor_checksum(data: Union[bytes, bytearray, List[int]]) -> int:
    """XOR all bytes and return the result masked to 8 bits."""
    result = 0
    for b in data:
        result ^= b
    return result & 0xFF


def _build_packet(payload: List[int], header: int = _CMD_HEADER) -> bytes:
    """
    Construct a 20-byte Govee packet with the specified header and XOR checksum.
    Payload represents bytes 1 through len(payload). Total body is padded to 19 bytes.
    """
    if len(payload) > 18:
        raise ValueError(f"Payload too long ({len(payload)} bytes, max 18)")
    packet = bytearray([header]) + bytearray(payload)
    packet += bytearray(19 - len(packet))
    packet.append(_xor_checksum(packet))
    return bytes(packet)


def build_power_packet(on: bool) -> bytes:
    """Build 20-byte power command packet (opcode 0x01)."""
    return _build_packet([_CMD_POWER, 0x01 if on else 0x00])


def build_brightness_packet(level: int) -> bytes:
    """Build 20-byte brightness command packet (opcode 0x04, level 0-100)."""
    if not 0 <= level <= 100:
        raise ValueError(f"Brightness level must be 0–100, got {level}")
    return _build_packet([_CMD_BRIGHTNESS, level])


def build_color_packet(
    r: int,
    g: int,
    b: int,
    mask: int = H6076_WHOLE_DEVICE_MASK,
) -> bytes:
    """
    Build 20-byte segmented RGB color packet for H6076.

    Layout:
      Byte  0: 0x33 (header)
      Byte  1: 0x05 (multi command)
      Byte  2: 0x15 (static color mode)
      Byte  3: 0x01 (static color sub-operation)
      Byte  4: Red
      Byte  5: Green
      Byte  6: Blue
      Bytes 7-8: Kelvin (0x00 0x00 for RGB)
      Bytes 9-11: Preview RGB (0x00 0x00 0x00)
      Byte 12: Mask Low Byte (0x7F for whole device)
      Byte 13: Mask High Byte (0x00 for whole device)
      Bytes 14-18: Zero padding
      Byte 19: XOR Checksum
    """
    for name, val in (("r", r), ("g", g), ("b", b)):
        if not 0 <= val <= 255:
            raise ValueError(f"Channel '{name}' must be 0–255, got {val}")

    mask_low = mask & 0xFF
    mask_high = (mask >> 8) & 0xFF

    payload = [
        _CMD_MULTI,
        _MULTI_SUB_STATIC,
        _STATIC_SUB_COLOR,
        r,
        g,
        b,
        0x00,
        0x00,  # Kelvin
        0x00,
        0x00,
        0x00,  # Preview RGB
        mask_low,
        mask_high,
    ]
    return _build_packet(payload)


def build_segment_color_packet(
    segments: List[int],
    r: int,
    g: int,
    b: int,
) -> bytes:
    """
    Build color packet targeting specific 1-based segment indices (1 to 7).
    """
    mask = 0
    for seg in segments:
        if not 1 <= seg <= H6076_SEGMENT_COUNT:
            raise ValueError(f"Segment index {seg} out of valid range (1–{H6076_SEGMENT_COUNT})")
        mask |= 1 << (seg - 1)
    return build_color_packet(r, g, b, mask=mask)


def build_color_temp_packet(
    kelvin: int,
    mask: int = H6076_WHOLE_DEVICE_MASK,
) -> bytes:
    """
    Build 20-byte color temperature packet (Kelvin 2700K - 6500K).
    """
    if not 2700 <= kelvin <= 6500:
        raise ValueError(f"Kelvin must be 2700–6500 for H6076, got {kelvin}")

    k_high = (kelvin >> 8) & 0xFF
    k_low = kelvin & 0xFF
    mask_low = mask & 0xFF
    mask_high = (mask >> 8) & 0xFF

    payload = [
        _CMD_MULTI,
        _MULTI_SUB_STATIC,
        _STATIC_SUB_COLOR,
        0x00,
        0x00,
        0x00,  # direct RGB zeroed in Kelvin mode
        k_high,
        k_low,
        0x00,
        0x00,
        0x00,
        mask_low,
        mask_high,
    ]
    return _build_packet(payload)


def build_heartbeat_packet() -> bytes:
    """
    20-byte keep-alive packet sent every ~2.0s to maintain persistent connection.
    Header 0xAA, opcode 0x01, XOR checksum 0xAB.
    """
    return _build_packet([0x01], header=_QUERY_HEADER)


def build_status_query(domain: int, param: int = 0) -> bytes:
    """
    Build a 20-byte status query packet with header 0xAA.

    Domains:
      0x01: Power status
      0x04: Master Brightness (0-100%)
      0x05: Mode (0x15=static, 0x04=scene, 0x0A=diy, 0x0F=music)
      0xA5: Segment page (param=1 for segments 1-4, param=2 for segments 5-7)
    """
    return _build_packet([domain, param], header=_QUERY_HEADER)


# ---------------------------------------------------------------------------
# Notification Parsing Helpers
# ---------------------------------------------------------------------------


def parse_status_frame(data: bytes) -> Optional[Dict[str, Any]]:
    """
    Parse an incoming 20-byte notification frame from characteristic 0x2B10.
    Handles 0xAA query response frames and 0x33 command acknowledgement frames.
    Returns parsed dictionary or None if frame is malformed.
    """
    if len(data) != _PACKET_LEN:
        return None
    if _xor_checksum(data[:19]) != data[19]:
        logger.warning("Notification checksum mismatch: %s", data.hex())
        return None

    header = data[0]

    # Command ACK frame (0x33)
    if header == _CMD_HEADER:
        return {
            "type": "command_ack",
            "opcode": data[1],
            "status": data[2],
        }

    # Query response frame (0xAA)
    if header != _QUERY_HEADER:
        return None

    domain = data[1]
    result: Dict[str, Any] = {"domain": domain}

    if domain == 0x01:
        # Power
        result["type"] = "power"
        result["power"] = "ON" if data[2] == 1 else "OFF"
        result["is_on"] = bool(data[2] == 1)
        return result

    elif domain == 0x04:
        # Brightness
        result["type"] = "brightness"
        result["brightness"] = int(data[2])
        return result

    elif domain == 0x05:
        # Color mode
        result["type"] = "mode"
        mode_val = data[2]
        mode_names = {
            0x15: "STATIC_COLOR",
            0x04: "SCENE",
            0x0A: "DIY",
            0x0F: "MUSIC",
        }
        result["mode_raw"] = mode_val
        result["mode"] = mode_names.get(mode_val, f"UNKNOWN_{mode_val:#04x}")
        return result

    elif domain == 0xA5:
        # Segment page
        result["type"] = "segments"
        page = data[2]
        result["page"] = page
        segments: Dict[int, Dict[str, Any]] = {}
        for s in range(4):
            seg_idx = (page - 1) * 4 + s + 1
            if seg_idx <= H6076_SEGMENT_COUNT:
                offset = 3 + s * 4
                bri = data[offset]
                r = data[offset + 1]
                g = data[offset + 2]
                b = data[offset + 3]
                segments[seg_idx] = {
                    "brightness": bri,
                    "rgb": (r, g, b),
                }
        result["segments"] = segments
        return result

    return result


# ---------------------------------------------------------------------------
# Device Discovery
# ---------------------------------------------------------------------------


async def discover_h6076(
    timeout: float = SCAN_TIMEOUT_S,
) -> List[Tuple[str, str]]:
    """
    Scan for nearby Govee H6076 devices via BLE advertisement.
    Returns list of (address, local_name) tuples.
    """
    if BleakScanner is None:
        raise RuntimeError("Bleak package is not available.")

    logger.debug("Starting H6076 BLE discovery (%.1f s)...", timeout)
    found: List[Tuple[str, str]] = []
    devices = await BleakScanner.discover(timeout=timeout)
    for dev in devices:
        name = dev.name or ""
        if any(name.startswith(p) for p in GOVEE_H6076_PREFIXES):
            found.append((dev.address, name))
    return found


async def find_h6076_device(
    address: Optional[str] = None,
    timeout: float = SCAN_TIMEOUT_S,
) -> Tuple[Optional[BLEDevice], float]:
    """
    Find an H6076 device by address or name filter, terminating scan immediately upon discovery.
    Returns (BLEDevice or None, scan_duration_ms).
    """
    if BleakScanner is None:
        raise RuntimeError("Bleak package is not available.")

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
            return any(name.startswith(p) for p in GOVEE_H6076_PREFIXES)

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
                    "[H6076 BLE] Removing Windows pairing for %s...",
                    address,
                )
                res = await di.pairing.unpair_async()
                logger.info("[H6076 BLE] Unpair result: %s", res.status)
                return True
    except Exception as exc:
        logger.debug("[H6076 BLE] clear_stale_pairing check note: %s", exc)
    return False


# ---------------------------------------------------------------------------
# H6076 BLE Device Controller
# ---------------------------------------------------------------------------


class H6076BleDevice:
    """
    Client for controlling a Govee H6076 Floor Lamp over Bluetooth Low Energy.
    """

    def __init__(
        self,
        target: Union[str, BLEDevice],
        connect_timeout: float = CONNECT_TIMEOUT_S,
        write_timeout: float = WRITE_TIMEOUT_S,
        write_with_response: bool = True,
        enable_keepalive: bool = True,
        auto_reconnect: bool = True,
        enable_notifications: bool = False,
    ) -> None:
        self.target = target
        self.address = target.address if hasattr(target, "address") else str(target)
        self.connect_timeout = connect_timeout
        self.write_timeout = write_timeout
        self.write_with_response = write_with_response
        self.enable_keepalive = enable_keepalive
        self.auto_reconnect = auto_reconnect
        self.enable_notifications = enable_notifications

        self._client: Optional[BleakClient] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._latest_state: Dict[str, Any] = {}
        self._notify_active = False
        self._notify_subscribers: List[asyncio.Queue] = []
        self._write_char_available: bool = False
        self._last_reconnect_attempt: float = 0.0

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def register_notification_queue(self) -> asyncio.Queue:
        """Register an asyncio.Queue to receive incoming parsed notification frames."""
        q: asyncio.Queue = asyncio.Queue()
        self._notify_subscribers.append(q)
        return q

    def unregister_notification_queue(self, q: asyncio.Queue) -> None:
        """Unregister a notification queue."""
        if q in self._notify_subscribers:
            self._notify_subscribers.remove(q)

    @lifecycle("connect")
    async def connect(self) -> float:
        """Establish BLE connection, verify write characteristic, start keepalive, and return connection latency in ms."""
        if self._client is not None and self._client.is_connected and self._write_char_available:
            return 0.0

        if BleakClient is None:
            raise RuntimeError("Bleak package is not available.")

        # If previous client exists, cleanly disconnect it first
        if self._client is not None:
            await self.disconnect()

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                t0 = time.perf_counter()
                logger.info("[H6076 BLE] Connecting to %s (attempt %d)...", self.address, attempt + 1)
                # On attempt 2, toggle cached mode in case uncached timed out on WinRT
                current_winrt = {"use_cached_services": (attempt == 1)}
                self._client = BleakClient(
                    self.target,
                    timeout=self.connect_timeout,
                    winrt=current_winrt,
                )
                await self._client.connect()

                # Settling delay for Windows WinRT GATT service resolution
                await asyncio.sleep(0.2)

                # Confirm connection is active on Windows WinRT
                if not self._client.is_connected:
                    for _ in range(8):
                        await asyncio.sleep(0.1)
                        if self._client.is_connected:
                            break

                if not self._client.is_connected:
                    raise BleakError(f"Connection to {self.address} failed to reach active state.")

                # Confirm write characteristic exists
                char = self._client.services.get_characteristic(CHAR_WRITE_UUID)
                if char is None:
                    svcs_dump = [(str(s.uuid), [str(c.uuid) for c in s.characteristics]) for s in self._client.services]
                    logger.warning(
                        "[H6076 BLE] Characteristic %s not found on attempt %d. Discovered services: %s",
                        CHAR_WRITE_UUID,
                        attempt + 1,
                        svcs_dump,
                    )
                    self._write_char_available = False
                    await self.disconnect()
                    raise BleakError(
                        f"GATT write characteristic {CHAR_WRITE_UUID} not found on {self.address}. Discovered services: {svcs_dump}"
                    )
                self._write_char_available = True

                if self.enable_notifications:
                    notify_char = self._client.services.get_characteristic(CHAR_NOTIFY_UUID)
                    if notify_char is not None:
                        subscribed = False
                        for n_att in range(3):
                            try:
                                await self._client.start_notify(CHAR_NOTIFY_UUID, self._on_notification)
                                self._notify_active = True
                                subscribed = True
                                break
                            except Exception as exc:
                                if n_att < 2:
                                    await asyncio.sleep(0.15)
                                else:
                                    logger.warning("[H6076 BLE] Could not subscribe to notifications: %s", exc)
                        if not subscribed:
                            self._notify_active = False
                    else:
                        logger.warning("[H6076 BLE] GATT notify characteristic %s not found.", CHAR_NOTIFY_UUID)
                        self._notify_active = False

                if self.enable_keepalive:
                    self.start_keepalive()

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                logger.info("[H6076 BLE] Connected to %s in %.1f ms", self.address, elapsed_ms)
                return elapsed_ms

            except BleakError as b_exc:
                last_exc = b_exc
                self._write_char_available = False
                await self.disconnect()
                if attempt == 0:
                    logger.warning(
                        "[H6076 BLE] Attempt 1 failed (%s: %s); retrying in 0.5s...", type(b_exc).__name__, b_exc
                    )
                    await asyncio.sleep(0.5)
            except Exception as exc:
                last_exc = exc
                self._write_char_available = False
                await self.disconnect()
                if attempt == 0:
                    logger.warning(
                        "[H6076 BLE] Attempt 1 failed (%s: %s); retrying in 0.5s...", type(exc).__name__, exc
                    )
                    await asyncio.sleep(0.5)

        if last_exc:
            raise last_exc
        raise BleakError(f"Failed to connect to {self.address}")

    @lifecycle("disconnect")
    async def disconnect(self) -> float:
        """Stop keepalive, unsubscribe notifications, and cleanly disconnect."""
        self.stop_keepalive()
        self._write_char_available = False
        t0 = time.perf_counter()
        if self._client is not None:
            try:
                if self._client.is_connected:
                    if self._notify_active:
                        try:
                            await self._client.stop_notify(CHAR_NOTIFY_UUID)
                        except Exception:
                            pass
                        self._notify_active = False
                    await self._client.disconnect()
                    # Settling delay for Windows WinRT BLE session teardown
                    await asyncio.sleep(0.2)
            except Exception as exc:
                logger.warning("[H6076 BLE] Error during disconnect: %s", exc)
            finally:
                self._client = None
        return (time.perf_counter() - t0) * 1000.0

    def start_keepalive(self) -> None:
        """Start background heartbeat loop to prevent ~10s firmware idle disconnect."""
        if self._keepalive_task is not None and not self._keepalive_task.done():
            return

        async def _keepalive_loop():
            hb_pkt = build_heartbeat_packet()
            logger.debug("[H6076 BLE] Heartbeat loop started (%.1fs interval)", HEARTBEAT_INTERVAL_S)
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL_S)
                if not self.is_connected or not self._write_char_available:
                    break
                try:
                    with background_scope(device="H6076-BLE", operation="heartbeat"):
                        async with observed_lock(self._lock):
                            if self._client and self._client.is_connected and self._write_char_available:
                                await ble_write(
                                    self,
                                    self._client,
                                    CHAR_WRITE_UUID,
                                    hb_pkt,
                                    response=self.write_with_response,
                                )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("[H6076 BLE] Heartbeat write error: %s", exc)
                    break

        self._keepalive_task = asyncio.create_task(_keepalive_loop())

    def stop_keepalive(self) -> None:
        """Cancel heartbeat loop."""
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None

    def _on_notification(self, sender: Any, data: bytearray) -> None:
        """Handle incoming GATT notifications from 0x2B10."""
        parsed = parse_status_frame(bytes(data))
        if parsed is not None:
            t = parsed.get("type")
            if t == "power":
                self._latest_state["power"] = parsed.get("power")
                self._latest_state["is_on"] = parsed.get("is_on")
            elif t == "brightness":
                self._latest_state["brightness"] = parsed.get("brightness")
            elif t == "mode":
                self._latest_state["mode"] = parsed.get("mode")
            elif t == "segments":
                self._latest_state.setdefault("segments", {}).update(parsed.get("segments", {}))

            for q in list(self._notify_subscribers):
                try:
                    q.put_nowait(parsed)
                except asyncio.QueueFull:
                    pass

    async def _write(self, packet: bytes) -> float:
        """Write a packet to CHAR_WRITE_UUID and return write completion latency in ms."""
        if not self.is_connected or not self._write_char_available:
            now = time.perf_counter()
            if self.auto_reconnect and (now - self._last_reconnect_attempt) > 5.0:
                self._last_reconnect_attempt = now
                logger.info("[H6076 BLE] Connection not active; establishing connection...")
                await self.connect()
            elif self.auto_reconnect:
                raise RuntimeError(f"H6076 BLE device {self.address} not connected (reconnect cooldown active).")
            else:
                raise RuntimeError(f"H6076 BLE device {self.address} is not connected.")

        async with observed_lock(self._lock):
            t0 = time.perf_counter()
            try:
                await ble_write(
                    self,
                    self._client,
                    CHAR_WRITE_UUID,
                    packet,
                    response=self.write_with_response,
                )
                return (time.perf_counter() - t0) * 1000.0
            except BleakError as exc:
                exc_str = str(exc).lower()
                # If characteristic is missing, do NOT treat it as a routine radio drop retry
                if "not found" in exc_str or "characteristic" in exc_str:
                    self._write_char_available = False
                    raise
                if self.auto_reconnect:
                    logger.warning("[H6076 BLE] GATT write failed (%s); attempting 1 bounded reconnect retry...", exc)
                    self._last_reconnect_attempt = time.perf_counter()
                    try:
                        await self.disconnect()
                        await asyncio.sleep(0.2)
                        await self.connect()
                        t_retry = time.perf_counter()
                        await ble_write(
                            self,
                            self._client,
                            CHAR_WRITE_UUID,
                            packet,
                            response=self.write_with_response,
                        )
                        return (time.perf_counter() - t_retry) * 1000.0
                    except Exception as retry_exc:
                        raise RuntimeError(f"GATT write failed and reconnect retry failed: {retry_exc}") from retry_exc
                raise

    async def turn_on(self) -> float:
        """Send power ON command. Returns write latency in ms."""
        return await self._write(build_power_packet(True))

    async def turn_off(self) -> float:
        """Send power OFF command. Returns write latency in ms."""
        return await self._write(build_power_packet(False))

    async def set_brightness(self, level: int) -> float:
        """Send brightness command (0-100%). Returns write latency in ms."""
        return await self._write(build_brightness_packet(level))

    async def set_color(
        self,
        r: int,
        g: int,
        b: int,
        mask: int = H6076_WHOLE_DEVICE_MASK,
    ) -> float:
        """Send static RGB color command. Returns write latency in ms."""
        return await self._write(build_color_packet(r, g, b, mask=mask))

    async def set_segments_color(
        self,
        segments: List[int],
        r: int,
        g: int,
        b: int,
    ) -> float:
        """Send color command targeting specific 1-based segment indices (1 to 7)."""
        return await self._write(build_segment_color_packet(segments, r, g, b))

    async def set_color_temp(
        self,
        kelvin: int,
        mask: int = H6076_WHOLE_DEVICE_MASK,
    ) -> float:
        """Send color temperature command (2700K - 6500K). Returns write latency in ms."""
        return await self._write(build_color_temp_packet(kelvin, mask=mask))

    async def get_status(self, timeout: float = 1.5) -> Dict[str, Any]:
        """
        Query device power, brightness, mode, and segment RGB states via BLE queries.
        Uses queue-based notification reception with bounded wait.
        """
        if not self.is_connected or not self._write_char_available:
            self.enable_notifications = True
            await self.connect()

        need_stop_notify = False
        if not self._notify_active and self._client:
            try:
                await self._client.start_notify(CHAR_NOTIFY_UUID, self._on_notification)
                self._notify_active = True
                need_stop_notify = True
                await asyncio.sleep(0.08)
            except Exception as exc:
                logger.warning("[H6076 BLE] Could not start notifications for get_status: %s", exc)
                return dict(self._latest_state)

        q = self.register_notification_queue()
        try:
            queries = [
                (0x01, 0),  # power
                (0x04, 0),  # brightness
                (0x05, 0),  # mode
                (0xA5, 1),  # segment page 1 (segments 1-4)
                (0xA5, 2),  # segment page 2 (segments 5-7)
            ]

            for domain, param in queries:
                pkt = build_status_query(domain, param)
                await self._write(pkt)
                await asyncio.sleep(0.04)

            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(q.get(), timeout=min(remaining, 0.2))
                    segs = self._latest_state.get("segments", {})
                    if (
                        "power" in self._latest_state
                        and "brightness" in self._latest_state
                        and len(segs) >= H6076_SEGMENT_COUNT
                    ):
                        break
                except asyncio.TimeoutError:
                    pass

            return dict(self._latest_state)
        finally:
            self.unregister_notification_queue(q)
            if need_stop_notify and self._client and self._client.is_connected:
                try:
                    await self._client.stop_notify(CHAR_NOTIFY_UUID)
                except Exception:
                    pass
                self._notify_active = False

    async def __aenter__(self) -> "H6076BleDevice":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.disconnect()


# ---------------------------------------------------------------------------
# CLI & Standalone Benchmark Routine
# ---------------------------------------------------------------------------

PRESET_COLORS: Dict[str, Tuple[int, int, int]] = {
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "magenta": (255, 0, 255),
    "orange": (255, 128, 0),
    "purple": (128, 0, 255),
    "white": (255, 255, 255),
    "warm_white": (255, 180, 100),
}

BENCHMARK_CYCLE: List[Tuple[str, int, int, int]] = [
    ("Red", 255, 0, 0),
    ("Green", 0, 255, 0),
    ("Blue", 0, 0, 255),
    ("Yellow", 255, 255, 0),
    ("Cyan", 0, 255, 255),
    ("Magenta", 255, 0, 255),
] * 3  # exactly 18 changes


async def run_cycle_benchmark(
    device: H6076BleDevice,
    count: int = 18,
    interval: float = 0.4,
    verify_readback: bool = True,
) -> int:
    """Execute sustained N-step color benchmark measuring write latencies and hardware status."""
    print("=" * 80)
    print(f"RoomSync — Govee H6076 BLE Sustained Color Benchmark ({count} steps)")
    print("=" * 80)
    print(f"Target address    : {device.address}")
    print(f"GATT Write UUID   : {CHAR_WRITE_UUID}")
    print(f"Segment mask      : {H6076_WHOLE_DEVICE_MASK:#06x} ({H6076_SEGMENT_COUNT} segments)")
    print(f"Step interval     : {interval:.2f} s")
    print(f"Readback verify   : {'Enabled (via 0xA5 query)' if verify_readback else 'Disabled'}")
    print("-" * 80)

    # Enable notifications for state readback during benchmark
    device.enable_notifications = True

    t_conn_start = time.perf_counter()
    await device.connect()
    t_conn_ms = (time.perf_counter() - t_conn_start) * 1000.0
    print(f"[SETUP] Connected in {t_conn_ms:.1f} ms with active keepalive & notifications.")

    q = device.register_notification_queue()

    palette = (BENCHMARK_CYCLE * math.ceil(count / len(BENCHMARK_CYCLE)))[:count]
    ack_latencies: List[float] = []
    ack_count = 0
    confirmed_matches = 0
    confirmed_mismatches = 0
    unverified_count = 0

    print()
    print(
        f"{'Step':<8} {'Color':<9} {'Target RGB':<18} {'Write ACK':<12} {'Reported Seg 1 RGB':<22} {'Readback State'}"
    )
    print("-" * 80)

    try:
        for i, (name, r, g, b) in enumerate(palette, 1):
            target_rgb = (r, g, b)
            # Drain any prior notification frames from queue before sending new command
            while not q.empty():
                try:
                    q.get_nowait()
                except Exception:
                    break

            try:
                write_ms = await device.set_color(r, g, b)
                ack_latencies.append(write_ms)
                ack_count += 1
                ack_str = f"{write_ms:6.1f} ms"
            except Exception as exc:
                ack_str = "FAILED"
                print(
                    f"Step {i:2d}/{count}  {name:<9} RGB({r:3d},{g:3d},{b:3d})    {ack_str:<12} {'-':<22} WRITE_ERROR ({exc})"
                )
                continue

            reported_str = "-"
            readback_status = "NOT REQUESTED"

            if verify_readback:
                # Query segment page 1
                q_pkt = build_status_query(0xA5, 1)
                await device._write(q_pkt)

                # Await segment notification frame with bounded timeout (350 ms)
                deadline = asyncio.get_event_loop().time() + 0.35
                rep_rgb = None
                while asyncio.get_event_loop().time() < deadline:
                    remaining = deadline - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        frame = await asyncio.wait_for(q.get(), timeout=remaining)
                        if frame.get("type") == "segments" and 1 in frame.get("segments", {}):
                            rep_rgb = frame["segments"][1].get("rgb")
                            break
                    except asyncio.TimeoutError:
                        break

                if rep_rgb is not None:
                    reported_str = f"RGB({rep_rgb[0]:3d},{rep_rgb[1]:3d},{rep_rgb[2]:3d})"
                    if rep_rgb == target_rgb:
                        readback_status = "CONFIRMED MATCH"
                        confirmed_matches += 1
                    else:
                        readback_status = "CONFIRMED MISMATCH"
                        confirmed_mismatches += 1
                else:
                    reported_str = "[TIMEOUT]"
                    readback_status = "NO READBACK"
                    unverified_count += 1
            else:
                readback_status = "ACK ONLY"

            print(
                f"Step {i:2d}/{count}  {name:<9} RGB({r:3d},{g:3d},{b:3d})    {ack_str:<12} {reported_str:<22} {readback_status}"
            )
            if interval > 0:
                await asyncio.sleep(interval)
    finally:
        device.unregister_notification_queue(q)
        t_disc_start = time.perf_counter()
        await device.disconnect()
        t_disc_ms = (time.perf_counter() - t_disc_start) * 1000.0

    print("-" * 80)
    print("BENCHMARK PERFORMANCE & VERIFICATION SUMMARY:")
    print(f"  GATT Acknowledged Writes  : {ack_count} / {count} ({(ack_count / count) * 100:.1f}%)")
    if verify_readback:
        print(f"  Confirmed Hardware Matches: {confirmed_matches} / {count} ({(confirmed_matches / count) * 100:.1f}%)")
        print(f"  Confirmed State Mismatches: {confirmed_mismatches} / {count}")
        print(f"  Readback Timeouts/Unavail : {unverified_count} / {count}")
    if ack_latencies:
        mean_lat = sum(ack_latencies) / len(ack_latencies)
        variance = sum((x - mean_lat) ** 2 for x in ack_latencies) / len(ack_latencies)
        std_dev = math.sqrt(variance)
        print(f"  Min Write ACK Latency     : {min(ack_latencies):.2f} ms")
        print(f"  Mean Write ACK Latency    : {mean_lat:.2f} ms")
        print(f"  Max Write ACK Latency     : {max(ack_latencies):.2f} ms")
        print(f"  StdDev ACK Latency        : {std_dev:.2f} ms")
    print(f"  Teardown Duration         : {t_disc_ms:.1f} ms")
    print("=" * 80)
    success = (ack_count == count) and (not verify_readback or confirmed_matches == count)
    return 0 if success else 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Standalone Bluetooth Low Energy (BLE) control for Govee H6076 Floor Lamp."
    )
    parser.add_argument(
        "--address", type=str, default=None, help="H6076 BLE MAC address or GUID (auto-discovered if omitted)."
    )
    parser.add_argument("--discover", action="store_true", help="Scan for nearby H6076 BLE devices and exit.")
    parser.add_argument(
        "--inspect", action="store_true", help="Connect and dump all GATT services and characteristics."
    )
    parser.add_argument(
        "--status", action="store_true", help="Connect and read power, brightness, mode, and segment state."
    )
    parser.add_argument("--power", choices=["on", "off"], help="Turn lamp on or off.")
    parser.add_argument("--brightness", type=int, metavar="0-100", help="Set brightness percentage.")
    parser.add_argument(
        "--color",
        nargs="+",
        metavar="VAL",
        help="Set RGB color: either preset name (red, blue) or 3 integers (255 0 0).",
    )
    parser.add_argument(
        "--kelvin", type=int, metavar="2700-6500", help="Set warm/cool white color temperature in Kelvin."
    )
    parser.add_argument(
        "--cycle",
        type=int,
        nargs="?",
        const=18,
        default=None,
        metavar="N",
        help="Run sustained N-step color benchmark (default: 18).",
    )
    parser.add_argument(
        "--interval", type=float, default=0.4, metavar="SEC", help="Interval between benchmark steps (default: 0.4s)."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Simulate device operations without touching physical Bluetooth."
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose debug logging.")

    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(format="%(levelname)s: %(message)s", level=level)

    if args.dry_run:
        print("[DRY-RUN] Simulating H6076 BLE proof of concept operations...")
        if args.discover:
            print("Found 1 simulated device:\n  AA:BB:CC:DD:EE:01  Govee_H6076_SIM (RSSI: -58)")
            return
        if args.status:
            print("H6076 Confirmed Hardware State [SIMULATED]:\n  Power: ON\n  Brightness: 100%\n  Mode: STATIC_COLOR")
            return
        if args.cycle:
            print(f"[DRY-RUN] Simulating {args.cycle} color changes over BLE GATT...")
            for i in range(1, args.cycle + 1):
                print(
                    f"Step {i:2d}/{args.cycle}  Color     RGB(255,  0,  0)      25.0 ms    RGB(255,  0,  0)     CONFIRMED MATCH [SIMULATED]"
                )
            print("[DRY-RUN] Benchmark simulation completed successfully.")
            return
        print("[DRY-RUN] Operation completed successfully.")
        return

    async def _async_main():
        if args.discover:
            print(f"Scanning for Govee H6076 devices ({SCAN_TIMEOUT_S}s timeout)...")
            devs = await discover_h6076()
            if not devs:
                print("No H6076 devices found in range.")
                return 1
            print(f"Found {len(devs)} H6076 device(s):")
            for addr, name in devs:
                print(f"  {addr}  {name}")
            return 0

        target_dev = args.address
        if not target_dev:
            print("Resolving H6076 device via BLE scan...")
            dev_obj, scan_ms = await find_h6076_device(timeout=SCAN_TIMEOUT_S)
            if not dev_obj:
                print(f"[ERROR] Could not find any H6076 lamp advertising within {SCAN_TIMEOUT_S}s.", file=sys.stderr)
                return 1
            target_dev = dev_obj
            print(f"Found H6076 at {dev_obj.address} ({dev_obj.name}) in {scan_ms:.1f} ms.")

        device = H6076BleDevice(target_dev)

        if args.inspect:
            print(f"Inspecting GATT profile on {device.address}...")
            async with BleakClient(device.target, timeout=15.0) as client:
                for svc in client.services:
                    print(f"Service: {svc.uuid} ({svc.description})")
                    for char in svc.characteristics:
                        print(f"  Char: {char.uuid} ({char.description}) - Props: {char.properties}")
            return 0

        if args.cycle is not None:
            return await run_cycle_benchmark(device, count=args.cycle, interval=args.interval)

        if args.status:
            print(f"Querying status from {device.address}...")
            st = await device.get_status()
            print("H6076 Confirmed Hardware State:")
            print(f"  Power      : {st.get('power', 'Unknown')}")
            print(f"  Brightness : {st.get('brightness', 'Unknown')}%")
            print(f"  Mode       : {st.get('mode', 'Unknown')}")
            segs = st.get("segments", {})
            if segs:
                print(f"  Segments ({len(segs)}):")
                for s_idx in sorted(segs.keys()):
                    s_info = segs[s_idx]
                    bri = s_info.get("brightness", 0)
                    rgb = s_info.get("rgb", (0, 0, 0))
                    print(f"    Segment {s_idx}: Bri={bri:3d}% RGB=({rgb[0]:3d},{rgb[1]:3d},{rgb[2]:3d})")
            else:
                print("  Segments   : (No segment data returned from readback)")
            await device.disconnect()
            return 0

        # Execute single operations
        await device.connect()
        try:
            if args.power:
                if args.power == "on":
                    ms = await device.turn_on()
                    print(f"Power ON command completed in {ms:.1f} ms.")
                else:
                    ms = await device.turn_off()
                    print(f"Power OFF command completed in {ms:.1f} ms.")

            if args.brightness is not None:
                ms = await device.set_brightness(args.brightness)
                print(f"Brightness {args.brightness}% command completed in {ms:.1f} ms.")

            if args.kelvin is not None:
                ms = await device.set_color_temp(args.kelvin)
                print(f"Color temperature {args.kelvin}K command completed in {ms:.1f} ms.")

            if args.color:
                if len(args.color) == 1 and args.color[0].lower() in PRESET_COLORS:
                    r, g, b = PRESET_COLORS[args.color[0].lower()]
                elif len(args.color) == 3:
                    r, g, b = (int(args.color[0]), int(args.color[1]), int(args.color[2]))
                else:
                    print(
                        f"Invalid color specification: {args.color}. Use preset name or 3 integers 0-255.",
                        file=sys.stderr,
                    )
                    return 1
                ms = await device.set_color(r, g, b)
                print(f"Color RGB({r},{g},{b}) command completed in {ms:.1f} ms.")
        finally:
            await device.disconnect()
        return 0

    with hardware_session(live=not args.discover):
        code = asyncio.run(_async_main())
    sys.exit(code)


if __name__ == "__main__":
    main()
