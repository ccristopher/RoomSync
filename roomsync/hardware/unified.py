"""
roomsync.hardware.unified
~~~~~~~~~~~~~~~~
Unified lighting abstraction for RoomSync.

Provides a clean, minimal interface for controlling multiple heterogeneous
lighting devices (UDP LAN, BLE GATT Request, BLE GATT Command) simultaneously.

Reuses existing verified device drivers without rewriting their protocols:
  - GoveeLanDevice (roomsync.hardware.govee_lan)
  - GoveeBleDevice (roomsync.hardware.govee_ble)
  - ZenggeProjectorDevice (roomsync.hardware.zengge_ble)
"""

from __future__ import annotations

from roomsync.engine.timing_diagnostics import command

import asyncio
from dataclasses import dataclass
import logging
import time
from typing import Any, Optional, Protocol, runtime_checkable, Union

try:
    from bleak.backends.device import BLEDevice
except ImportError:
    BLEDevice = Any  # type: ignore

from roomsync.hardware.govee_lan import GoveeLanDevice
from roomsync.hardware.govee_ble import GoveeBleDevice
from roomsync.hardware.zengge_ble import ZenggeProjectorDevice
from roomsync.hardware.h6076_ble import H6076BleDevice

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass
class DeviceUpdateResult:
    """Result of a single color or brightness update dispatch to a device."""

    device_name: str
    short_name: str
    transport: str
    color: tuple[int, int, int]
    success: bool
    latency_ms: float
    error: Optional[str] = None
    status: str = "transmitted"  # "transmitted", "confirmed", "failed"
    confirmed: Optional[bool] = None  # None = unverified/fire-and-forget, True = verified, False = failed
    brightness: Optional[int] = None


# ---------------------------------------------------------------------------
# Unified Light Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class UnifiedLight(Protocol):
    """Protocol representing an RGB lighting device in RoomSync."""

    name: str
    short_name: str
    device_id: str
    transport: str
    is_connected: bool

    async def connect(self) -> float:
        """Establish connection. Returns connect latency in ms."""
        ...

    async def disconnect(self) -> float:
        """Cleanly disconnect. Returns disconnect latency in ms."""
        ...

    async def turn_on(self) -> float:
        """Power the device on."""
        ...

    async def turn_off(self) -> float:
        """Power the device off."""
        ...

    async def set_color(self, r: int, g: int, b: int) -> float:
        """
        Set static RGB color (0-255 per channel).
        Returns command dispatch/completion latency in ms.
        """
        ...

    async def set_brightness(self, level: int) -> float:
        """
        Set brightness level (0-100%).
        Returns command dispatch/completion latency in ms.
        """
        ...


# ---------------------------------------------------------------------------
# Device Adapters
# ---------------------------------------------------------------------------


class GoveeLanLight:
    """
    Adapter for Govee H6076 floor lamp via local UDP LAN broadcast.
    Uses non-blocking fire-and-forget UDP (timeout=0) dispatched in a worker thread.
    Optionally supports devStatus verification and bounded retry, or
    double-send reliability mode (sending the command twice, 150 ms apart).
    """

    def __init__(
        self,
        ip: str,
        name: str = "Govee H6076 Floor Lamp",
        short_name: str = "H6076",
        timeout: float = 0.0,
        verify: bool = False,
        double_send: bool = False,
        double_send_delay: float = 0.15,
    ) -> None:
        if verify and double_send:
            raise ValueError("Cannot combine verify=True and double_send=True in initial comparison testing.")
        self.ip = ip
        self.name = name
        self.short_name = short_name
        self.device_id = ip
        self.transport = "UDP LAN (:4003) [2x]" if double_send else "UDP LAN (:4003)"
        self.timeout = timeout
        self.verify = verify
        self.double_send = double_send
        self.double_send_delay = double_send_delay
        self._device = GoveeLanDevice(ip=ip, timeout=timeout)
        self.is_connected = False
        self._pending_double_send: Optional[asyncio.Task] = None

    async def connect(self) -> float:
        t0 = time.perf_counter()
        # UDP LAN is connectionless; mark as connected immediately
        self.is_connected = True
        return (time.perf_counter() - t0) * 1000.0

    async def disconnect(self) -> float:
        self.is_connected = False
        if self._pending_double_send and not self._pending_double_send.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._pending_double_send), timeout=self.double_send_delay + 0.05)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                self._pending_double_send.cancel()
            self._pending_double_send = None
        self._device.close()
        return 0.0

    async def flush_double_send(self, timeout: Optional[float] = None) -> None:
        """Wait for any pending double-send second packet to complete."""
        if self._pending_double_send and not self._pending_double_send.done():
            to = timeout if timeout is not None else (self.double_send_delay + 0.05)
            try:
                await asyncio.wait_for(asyncio.shield(self._pending_double_send), timeout=to)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass

    async def turn_on(self) -> float:
        t0 = time.perf_counter()
        await asyncio.to_thread(self._device.turn_on)
        return (time.perf_counter() - t0) * 1000.0

    async def turn_off(self) -> float:
        t0 = time.perf_counter()
        await asyncio.to_thread(self._device.turn_off)
        return (time.perf_counter() - t0) * 1000.0

    async def set_color(self, r: int, g: int, b: int) -> float:
        t0 = time.perf_counter()
        if self.verify:
            ok = await asyncio.to_thread(self._device.set_color_verified, r, g, b)
            if not ok:
                logger.warning("[%s] Color unconfirmed after bounded retry: RGB(%d,%d,%d)", self.short_name, r, g, b)
                raise RuntimeError(f"H6076 color verification failed: RGB({r},{g},{b}) unconfirmed by devStatus")
            latency = (time.perf_counter() - t0) * 1000.0
            logger.info("[%s] Verified color confirmed: RGB(%d,%d,%d) in %.2f ms", self.short_name, r, g, b, latency)
            return latency

        if self.double_send:
            # Cancel any pending second-send task from an earlier rapid update
            if self._pending_double_send and not self._pending_double_send.done():
                logger.info("[%s] Cancelling pending double-send task from earlier update.", self.short_name)
                self._pending_double_send.cancel()

            # First send: immediate dispatch
            await asyncio.to_thread(self._device.set_color, r, g, b)
            latency = (time.perf_counter() - t0) * 1000.0
            logger.info(
                "[%s] Packet 1/2 transmitted: RGB(%d,%d,%d) -> %s:4003 (dispatch: %.2f ms)",
                self.short_name,
                r,
                g,
                b,
                self.ip,
                latency,
            )

            # Second send: asynchronously scheduled 150 ms apart without blocking event loop or other devices
            async def _second_send_task():
                t_sched = time.perf_counter()
                try:
                    await asyncio.sleep(self.double_send_delay)
                    t_send_start = time.perf_counter()
                    await asyncio.to_thread(self._device.set_color, r, g, b)
                    t_send_ms = (time.perf_counter() - t_send_start) * 1000.0
                    actual_delay_ms = (time.perf_counter() - t_sched) * 1000.0
                    logger.info(
                        "[%s] Packet 2/2 transmitted: RGB(%d,%d,%d) -> %s:4003 (delay: %.1f ms, dispatch: %.2f ms)",
                        self.short_name,
                        r,
                        g,
                        b,
                        self.ip,
                        actual_delay_ms,
                        t_send_ms,
                    )
                except asyncio.CancelledError:
                    logger.info("[%s] Packet 2/2 CANCELLED before transmission.", self.short_name)
                    raise
                except Exception as exc:
                    logger.warning("[%s] Packet 2/2 FAILED: %s", self.short_name, exc)

            self._pending_double_send = asyncio.create_task(_second_send_task())
            return latency

        await asyncio.to_thread(self._device.set_color, r, g, b)
        latency = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "[%s] Single packet transmitted: RGB(%d,%d,%d) -> %s:4003 (dispatch: %.2f ms)",
            self.short_name,
            r,
            g,
            b,
            self.ip,
            latency,
        )
        return latency

    async def set_brightness(self, level: int) -> float:
        t0 = time.perf_counter()
        lvl = max(0, min(100, int(level)))
        await asyncio.to_thread(self._device.set_brightness, lvl)
        latency = (time.perf_counter() - t0) * 1000.0
        logger.info(
            "[%s] Brightness packet transmitted: %d%% -> %s:4003 (dispatch: %.2f ms)",
            self.short_name,
            lvl,
            self.ip,
            latency,
        )
        return latency


class H6076BleLight:
    """
    Adapter for Govee H6076 floor lamp via Bluetooth LE.
    Uses verified segmented 20-byte framing (whole-device mask 0x007F)
    and acknowledged GATT Write Requests (response=True).
    Supports persistent heartbeat keep-alive to prevent firmware idle-disconnect,
    and single bounded automatic reconnection if the connection drops.
    """

    def __init__(
        self,
        target: Union[str, BLEDevice],
        name: str = "Govee H6076 Floor Lamp (BLE)",
        short_name: str = "H6076-BLE",
        connect_timeout: float = 10.0,
        enable_keepalive: bool = True,
        auto_reconnect: bool = True,
        enable_notifications: bool = False,
    ) -> None:
        self.name = name
        self.short_name = short_name
        self.transport = "BLE GATT Req (Ack)"
        self.connect_timeout = connect_timeout
        self.enable_keepalive = enable_keepalive
        self.auto_reconnect = auto_reconnect
        self.enable_notifications = enable_notifications
        self._device = H6076BleDevice(
            target=target,
            connect_timeout=connect_timeout,
            enable_keepalive=enable_keepalive,
            auto_reconnect=auto_reconnect,
            enable_notifications=enable_notifications,
        )
        self.device_id = self._device.address

    @property
    def device(self) -> H6076BleDevice:
        """Underlying H6076 BLE driver instance."""
        return self._device

    @property
    def is_connected(self) -> bool:
        return self._device.is_connected

    async def connect(self) -> float:
        return await self._device.connect()

    async def disconnect(self) -> float:
        return await self._device.disconnect()

    async def turn_on(self) -> float:
        return await self._device.turn_on()

    async def turn_off(self) -> float:
        return await self._device.turn_off()

    async def set_color(self, r: int, g: int, b: int) -> float:
        return await self._device.set_color(r, g, b)

    async def set_color_mask(self, r: int, g: int, b: int, mask: int) -> float:
        """Set color targeting specific segment mask (e.g. 0x007F for all 7 segments)."""
        return await self._device.set_color(r, g, b, mask=mask)

    async def set_segment_color(self, segment: int, r: int, g: int, b: int) -> float:
        """Set color on a single 1-based segment index (1 to 7)."""
        return await self._device.set_color(r, g, b, mask=(1 << (segment - 1)))

    async def set_segments_color(self, segments: list[int], r: int, g: int, b: int) -> float:
        """Set color across a specific list of 1-based segment indices."""
        mask = sum(1 << (s - 1) for s in segments if 1 <= s <= 7)
        return await self._device.set_color(r, g, b, mask=mask)

    async def set_brightness(self, level: int) -> float:
        return await self._device.set_brightness(level)


class GoveeBleLight:
    """
    Adapter for Govee H617A LED strip via Bluetooth LE.
    Uses verified segmented 20-byte framing and acknowledged GATT Write Requests (response=True).
    Supports persistent heartbeat keep-alive to prevent firmware idle-disconnect,
    and single bounded automatic reconnection if the connection drops.
    """

    def __init__(
        self,
        target: Union[str, BLEDevice],
        name: str = "Govee H617A LED Strip",
        short_name: str = "H617A",
        connect_timeout: float = 10.0,
        enable_keepalive: bool = True,
        auto_reconnect: bool = True,
        segment_control_enabled: bool = True,
    ) -> None:
        self.name = name
        self.short_name = short_name
        self.transport = "BLE GATT Req (Ack)"
        self.connect_timeout = connect_timeout
        self.enable_keepalive = enable_keepalive
        self.auto_reconnect = auto_reconnect
        self._last_reconnect_attempt: float = 0.0
        self.segment_control_enabled = segment_control_enabled
        self._device = GoveeBleDevice(target, segment_control_enabled=segment_control_enabled)
        self.device_id = self._device.address

    @property
    def device(self) -> GoveeBleDevice:
        """Underlying Govee BLE driver instance."""
        return self._device

    @property
    def is_connected(self) -> bool:
        return self._device._client is not None and self._device._client.is_connected

    async def connect(self) -> float:
        ms = await self._device.connect(timeout=self.connect_timeout)
        if self.enable_keepalive:
            await self._device.start_keepalive()
            logger.debug("[%s] Heartbeat keep-alive started.", self.short_name)
        return ms

    async def disconnect(self) -> float:
        return await self._device.disconnect()

    async def turn_on(self) -> float:
        return await self._device.turn_on()

    async def turn_off(self) -> float:
        return await self._device.turn_off()

    async def _write_with_reconnect(self, call, label: str) -> float:
        """Execute a device write with bounded auto-reconnect and 5s cooldown."""
        if not self.is_connected:
            now = time.perf_counter()
            if self.auto_reconnect and (now - self._last_reconnect_attempt) > 5.0:
                self._last_reconnect_attempt = now
                logger.info(
                    "[%s] BLE connection inactive (is_connected=False); attempting bounded auto-reconnection...",
                    self.short_name,
                )
                try:
                    await self.connect()
                    logger.info("[%s] BLE auto-reconnection successful.", self.short_name)
                except Exception as exc:
                    logger.warning("[%s] BLE auto-reconnection failed: %s", self.short_name, exc)
                    raise RuntimeError(f"BLE disconnected and auto-reconnect failed: {exc}") from exc
            else:
                raise RuntimeError("Device not connected (reconnect cooldown active)")

        try:
            ms = await call()
            logger.info("[%s] GATT write ACK: %s in %.2f ms", self.short_name, label, ms)
            return ms
        except Exception as exc:
            if self.auto_reconnect:
                logger.info(
                    "[%s] GATT write error (%s); attempting 1 bounded reconnect retry...",
                    self.short_name,
                    exc,
                )
                self._last_reconnect_attempt = time.perf_counter()
                try:
                    await self._device.disconnect()
                    await self.connect()
                    retry_ms = await call()
                    logger.info("[%s] Reconnect retry successful: %s in %.2f ms", self.short_name, label, retry_ms)
                    return retry_ms
                except Exception as retry_exc:
                    logger.warning("[%s] Reconnect retry failed: %s", self.short_name, retry_exc)
                    raise RuntimeError(f"GATT write failed and reconnect retry failed: {retry_exc}") from retry_exc
            raise

    async def set_color(self, r: int, g: int, b: int) -> float:
        return await self._write_with_reconnect(
            lambda: self._device.set_color(r, g, b),
            f"RGB({r},{g},{b})",
        )

    async def set_color_mask(self, r: int, g: int, b: int, mask: int) -> float:
        if not self.segment_control_enabled:
            return await self.set_color(r, g, b)  # Original whole-strip fallback.
        # Do not reconnect/replay a segment command outside its lease.
        return await self._device.set_color_mask(r, g, b, mask)

    async def set_brightness(self, level: int) -> float:
        return await self._write_with_reconnect(
            lambda: self._device.set_brightness(level),
            f"brightness({level}%)",
        )


class ZenggeBleLight:
    """
    Adapter for ZENGGE Sunset Projector (product 0x27) via Bluetooth LE.
    Uses unified 0x3B 0xA1 protocol with zero-delay bytes and Write Without Response (response=False).
    """

    def __init__(
        self,
        target: Union[str, BLEDevice],
        name: str = "ZENGGE Sunset Projector",
        short_name: str = "ZENGGE",
        connect_timeout: float = 10.0,
        write_with_response: bool = False,
    ) -> None:
        self.name = name
        self.short_name = short_name
        self.transport = "BLE GATT Cmd (No-Ack)"
        self.connect_timeout = connect_timeout
        self._device = ZenggeProjectorDevice(
            target=target,
            connect_timeout=connect_timeout,
            write_with_response=write_with_response,
        )
        self.device_id = self._device._address
        self._current_brightness: int = 100

    @property
    def current_brightness(self) -> int:
        """Current cached brightness level (0-100%)."""
        return self._current_brightness

    @current_brightness.setter
    def current_brightness(self, value: int) -> None:
        self._current_brightness = max(0, min(100, int(value)))

    @property
    def device(self) -> ZenggeProjectorDevice:
        """Underlying ZENGGE projector driver instance."""
        return self._device

    @property
    def is_connected(self) -> bool:
        return self._device.is_connected

    async def connect(self) -> float:
        t0 = time.perf_counter()
        await self._device.connect()
        return (time.perf_counter() - t0) * 1000.0

    async def disconnect(self) -> float:
        t0 = time.perf_counter()
        await self._device.disconnect()
        return (time.perf_counter() - t0) * 1000.0

    async def turn_on(self) -> float:
        return await self._device.turn_on()

    async def turn_off(self) -> float:
        return await self._device.turn_off()

    async def set_color(self, r: int, g: int, b: int, brightness: Optional[int] = None) -> float:
        """
        Set color with persistent or explicit brightness.

        ZENGGE's 0x3B 0xA1 protocol packet directly embeds brightness in byte 4.
        Using the cached or explicit brightness avoids clashing with standalone brightness commands.
        """
        if brightness is not None:
            self._current_brightness = max(0, min(100, int(brightness)))
        return await self._device.set_color(r, g, b, brightness=self._current_brightness)

    async def set_brightness(self, level: int) -> float:
        self._current_brightness = max(0, min(100, int(level)))
        return await self._device.set_brightness(self._current_brightness)


class MockUnifiedLight:
    """
    Simulated lighting device for offline verification, dry runs, and unit tests.
    """

    def __init__(
        self,
        name: str,
        transport: str,
        short_name: Optional[str] = None,
        sim_latency_ms: float = 5.0,
        verify: bool = False,
        double_send: bool = False,
        double_send_delay: float = 0.15,
        fail_verify: bool = False,
        auto_reconnect: bool = False,
    ) -> None:
        if verify and double_send:
            raise ValueError("Cannot combine verify=True and double_send=True in initial comparison testing.")
        self.name = name
        self.short_name = short_name or name.split()[0]
        self.device_id = f"MOCK-{name.replace(' ', '_').upper()}"
        self.transport = f"SIMULATED ({transport})"
        self.sim_latency_ms = sim_latency_ms
        self.verify = verify
        self.double_send = double_send
        self.double_send_delay = double_send_delay
        self.fail_verify = fail_verify
        self.auto_reconnect = auto_reconnect
        self.is_connected = False
        self.send_count = 0
        self.last_color: tuple[int, int, int] = (0, 0, 0)
        self.current_brightness: int = 100
        self.last_brightness: int = 100
        self.last_segment_colors: dict[int, tuple[int, int, int]] = {s: (0, 0, 0) for s in range(1, 8)}
        self.last_color_masks: list[tuple[int, int, int, int]] = []
        self._pending_double_send: Optional[asyncio.Task] = None

    async def connect(self) -> float:
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        self.is_connected = True
        return self.sim_latency_ms

    async def disconnect(self) -> float:
        self.is_connected = False
        if self._pending_double_send and not self._pending_double_send.done():
            self._pending_double_send.cancel()
            self._pending_double_send = None
        await asyncio.sleep(0.001)
        return 1.0

    async def turn_on(self) -> float:
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        return self.sim_latency_ms

    async def turn_off(self) -> float:
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        return self.sim_latency_ms

    async def set_color(self, r: int, g: int, b: int, brightness: Optional[int] = None) -> float:
        self.last_color = (r, g, b)
        if brightness is not None:
            self.current_brightness = max(0, min(100, int(brightness)))
            self.last_brightness = self.current_brightness
        for s in range(1, 16 if getattr(self, "segment_control_enabled", False) else 8):
            self.last_segment_colors[s] = (r, g, b)
        if self.verify:
            await asyncio.sleep(self.sim_latency_ms / 1000.0)
            if self.fail_verify:
                raise RuntimeError(f"{self.name} color verification failed: RGB({r},{g},{b}) unconfirmed by devStatus")
            return self.sim_latency_ms

        if self.double_send:
            if self._pending_double_send and not self._pending_double_send.done():
                self._pending_double_send.cancel()

            self.send_count += 1
            await asyncio.sleep(self.sim_latency_ms / 1000.0)

            async def _second_send_task():
                try:
                    await asyncio.sleep(self.double_send_delay)
                    self.send_count += 1
                except asyncio.CancelledError:
                    pass

            self._pending_double_send = asyncio.create_task(_second_send_task())
            return self.sim_latency_ms

        self.send_count += 1
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        return self.sim_latency_ms

    async def set_color_mask(self, r: int, g: int, b: int, mask: int) -> float:
        """Set simulated color on specific segment mask bits."""
        self.last_color = (r, g, b)
        for s in range(1, 16 if getattr(self, "segment_control_enabled", False) else 8):
            if mask & (1 << (s - 1)):
                self.last_segment_colors[s] = (r, g, b)
        self.last_color_masks.append((r, g, b, mask))
        self.send_count += 1
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        return self.sim_latency_ms

    async def set_segment_color(self, segment: int, r: int, g: int, b: int) -> float:
        """Set simulated color on a single 1-based segment."""
        return await self.set_color_mask(r, g, b, 1 << (segment - 1))

    async def set_segments_color(self, segments: list[int], r: int, g: int, b: int) -> float:
        """Set simulated color on a list of 1-based segments."""
        mask = sum(1 << (s - 1) for s in segments if 1 <= s <= 7)
        return await self.set_color_mask(r, g, b, mask)

    async def set_brightness(self, level: int) -> float:
        self.last_brightness = max(0, min(100, int(level)))
        self.send_count += 1
        await asyncio.sleep(self.sim_latency_ms / 1000.0)
        return self.sim_latency_ms


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


class UnifiedLightingController:
    """
    Coordinates simultaneous control across multiple lighting devices.

    Dispatches commands concurrently using asyncio.gather without allowing
    individual device failures to abort or crash the overall synchronization session.
    """

    def __init__(self, devices: Optional[list[UnifiedLight]] = None) -> None:
        self.devices: list[UnifiedLight] = list(devices) if devices else []

    def add_device(self, device: UnifiedLight) -> None:
        """Register a lighting device with the controller."""
        self.devices.append(device)

    async def connect_all(self) -> dict[str, tuple[bool, float, Optional[str]]]:
        """
        Connect to all registered devices concurrently.

        Returns
        -------
        dict mapping device_name -> (success: bool, elapsed_ms: float, error_message: Optional[str])
        """

        async def _connect_device(dev: UnifiedLight) -> tuple[str, bool, float, Optional[str]]:
            t0 = time.perf_counter()
            try:
                ms = await dev.connect()
                return dev.name, True, ms, None
            except Exception as exc:
                elapsed = (time.perf_counter() - t0) * 1000.0
                logger.error("Failed to connect %s: %s", dev.name, exc)
                return dev.name, False, elapsed, str(exc)

        tasks = [_connect_device(d) for d in self.devices]
        try:
            results = await asyncio.gather(*tasks)
            return {name: (ok, ms, err) for name, ok, ms, err in results}
        except BaseException:
            # If interrupted (e.g. KeyboardInterrupt or asyncio.CancelledError),
            # cleanly disconnect any device that did establish a connection to avoid
            # leaving hanging WinRT COM sessions or locking the Bluetooth controller.
            for dev in self.devices:
                if getattr(dev, "is_connected", False):
                    try:
                        await dev.disconnect()
                    except Exception:
                        pass
            raise

    async def turn_on_all(self) -> dict[str, tuple[bool, float, Optional[str]]]:
        """Turn on all connected devices concurrently."""

        async def _turn_on(dev: UnifiedLight) -> tuple[str, bool, float, Optional[str]]:
            if not dev.is_connected:
                return dev.name, False, 0.0, "Not connected"
            t0 = time.perf_counter()
            try:
                ms = await dev.turn_on()
                return dev.name, True, ms, None
            except Exception as exc:
                elapsed = (time.perf_counter() - t0) * 1000.0
                return dev.name, False, elapsed, str(exc)

        tasks = [_turn_on(d) for d in self.devices]
        results = await asyncio.gather(*tasks)
        return {name: (ok, ms, err) for name, ok, ms, err in results}

    @staticmethod
    def match_device(dev: UnifiedLight, key: str) -> bool:
        """
        Check if a device matches a key (e.g. 'h6076', 'h617a', 'zengge', 'all').
        Matches case-insensitively against short_name, name, or device_id.
        """
        k = key.strip().lower()
        if k in ("all", "*"):
            return True
        sn = dev.short_name.lower()
        name = dev.name.lower()
        did = dev.device_id.lower()
        return k == sn or k in sn or k in name or k == did

    def get_device(self, key: str) -> Optional[UnifiedLight]:
        """Find the first registered device matching key ('h6076', 'h617a', 'zengge', etc.)."""
        for dev in self.devices:
            if self.match_device(dev, key):
                return dev
        return None

    @command("color")
    async def _update_device_color(self, dev: UnifiedLight, r: int, g: int, b: int) -> DeviceUpdateResult:
        is_verified = getattr(dev, "verify", False)
        if (
            not dev.is_connected
            and not getattr(dev, "auto_reconnect", False)
            and not getattr(dev, "virtual_output", False)
        ):
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(r, g, b),
                success=False,
                latency_ms=0.0,
                error="Device not connected",
                status="failed",
                confirmed=False if is_verified else None,
            )

        t0 = time.perf_counter()
        try:
            ms = await dev.set_color(r, g, b)
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(r, g, b),
                success=True,
                latency_ms=ms,
                error=None,
                status="confirmed" if is_verified else "transmitted",
                confirmed=True if is_verified else None,
            )
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            logger.warning("Error updating %s to RGB(%d,%d,%d): %s", dev.name, r, g, b, exc)
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(r, g, b),
                success=False,
                latency_ms=elapsed,
                error=str(exc),
                status="failed",
                confirmed=False if is_verified else None,
            )

    @command("brightness")
    async def _update_device_brightness(self, dev: UnifiedLight, level: int) -> DeviceUpdateResult:
        is_verified = getattr(dev, "verify", False)
        lvl = max(0, min(100, int(level)))
        if (
            not dev.is_connected
            and not getattr(dev, "auto_reconnect", False)
            and not getattr(dev, "virtual_output", False)
        ):
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(0, 0, 0),
                success=False,
                latency_ms=0.0,
                error="Device not connected",
                status="failed",
                confirmed=False if is_verified else None,
                brightness=lvl,
            )

        t0 = time.perf_counter()
        try:
            if hasattr(dev, "set_brightness"):
                ms = await dev.set_brightness(lvl)
            else:
                ms = 0.0
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(0, 0, 0),
                success=True,
                latency_ms=ms,
                error=None,
                status="transmitted",
                confirmed=None,
                brightness=lvl,
            )
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            logger.warning("Error updating brightness for %s to %d%%: %s", dev.name, lvl, exc)
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(0, 0, 0),
                success=False,
                latency_ms=elapsed,
                error=str(exc),
                status="failed",
                confirmed=False if is_verified else None,
                brightness=lvl,
            )

    async def set_color_all(self, r: int, g: int, b: int) -> list[DeviceUpdateResult]:
        """
        Dispatch RGB color update to all devices concurrently.

        Uses asyncio.gather with per-device error isolation so that failure on
        one device (e.g. dropped packet or disconnect) does not block or fail
        commands sent to other devices.
        """
        tasks = [self._update_device_color(d, r, g, b) for d in self.devices]
        return list(await asyncio.gather(*tasks))

    async def set_colors(
        self,
        device_colors: dict[str, tuple[int, int, int]],
    ) -> list[DeviceUpdateResult]:
        """
        Dispatch specific RGB colors to targeted devices concurrently.

        Parameters
        ----------
        device_colors : dict mapping device key (e.g. "h6076", "h617a", "zengge", or "all")
                        to (r, g, b) tuple.

        Returns
        -------
        list of DeviceUpdateResult for each targeted device.
        """
        tasks = []
        for dev in self.devices:
            matched_color = None
            # Specific keys first
            for key, col in device_colors.items():
                if key.strip().lower() not in ("all", "*") and self.match_device(dev, key):
                    matched_color = col
                    break
            # Fallback to 'all' if no specific match
            if matched_color is None:
                for key, col in device_colors.items():
                    if key.strip().lower() in ("all", "*"):
                        matched_color = col
                        break

            if matched_color is not None:
                r, g, b = matched_color
                tasks.append(self._update_device_color(dev, r, g, b))

        if not tasks:
            return []
        return list(await asyncio.gather(*tasks))

    @command("mask")
    async def set_device_color_mask(
        self,
        device_key: str,
        r: int,
        g: int,
        b: int,
        mask: int,
    ) -> Optional[DeviceUpdateResult]:
        """
        Dispatch a masked RGB color update to a specific device if supported (e.g. H6076).
        Falls back to standard whole-device set_color if the device does not support masks.
        """
        dev = self.get_device(device_key)
        if not dev:
            return None
        t0 = time.perf_counter()
        try:
            if hasattr(dev, "set_color_mask"):
                ms = await dev.set_color_mask(r, g, b, mask)
            else:
                ms = await dev.set_color(r, g, b)
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(r, g, b),
                success=True,
                latency_ms=ms,
            )
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return DeviceUpdateResult(
                device_name=dev.name,
                short_name=dev.short_name,
                transport=dev.transport,
                color=(r, g, b),
                success=False,
                latency_ms=elapsed,
                error=str(exc),
            )

    async def set_brightness_dict(
        self,
        device_levels: dict[str, int],
    ) -> list[DeviceUpdateResult]:
        """
        Dispatch specific brightness levels to targeted devices concurrently.
        """
        tasks = []
        for dev in self.devices:
            matched_level = None
            for key, lvl in device_levels.items():
                if key.strip().lower() not in ("all", "*") and self.match_device(dev, key):
                    matched_level = lvl
                    break
            if matched_level is None:
                for key, lvl in device_levels.items():
                    if key.strip().lower() in ("all", "*"):
                        matched_level = lvl
                        break

            if matched_level is not None:
                tasks.append(self._update_device_brightness(dev, matched_level))

        if not tasks:
            return []
        return list(await asyncio.gather(*tasks))

    async def set_brightness_all(self, level: int) -> list[DeviceUpdateResult]:
        """Set brightness on all registered devices concurrently."""
        tasks = [self._update_device_brightness(d, level) for d in self.devices]
        return list(await asyncio.gather(*tasks))

    async def disconnect_all(self) -> dict[str, tuple[bool, float]]:
        """Disconnect all devices concurrently."""

        async def _disconnect_device(dev: UnifiedLight) -> tuple[str, bool, float]:
            t0 = time.perf_counter()
            try:
                ms = await dev.disconnect()
                return dev.name, True, ms
            except Exception as exc:
                elapsed = (time.perf_counter() - t0) * 1000.0
                logger.warning("Error disconnecting %s: %s", dev.name, exc)
                return dev.name, False, elapsed

        tasks = [_disconnect_device(d) for d in self.devices]
        results = await asyncio.gather(*tasks)
        return {name: (ok, ms) for name, ok, ms in results}
