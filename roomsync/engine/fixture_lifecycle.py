"""Isolated hardware fixture connection lifecycle manager for Autopilot.

Separates startup connection retries, per-fixture cancellation, non-blocking
manual connect/disconnect commands, and shutdown draining from Autopilot's
playback orchestration and render loop.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Dict, Tuple


class FixtureConnectionManager:
    """Manages startup and user-requested fixture transport lifecycle transitions."""

    def __init__(self, owner: Any) -> None:
        self.owner = owner
        self.startup_tasks: Dict[str, asyncio.Task] = {}
        self.active_tasks: Dict[str, Tuple[asyncio.Task, Any, dict, Any]] = {}

    async def _change_connection(self, device: Any, connected: bool, startup: Any) -> None:
        # Drain even a driver that finishes connecting after cancellation.
        if startup is not None:
            await asyncio.gather(startup, return_exceptions=True)
        action = device.connect if connected else device.disconnect
        await asyncio.wait_for(action(), 20)
        if device.is_connected != connected:
            raise RuntimeError("Device did not connect" if connected else "Device did not disconnect")

    def _record_receipt(self, request: dict, future: Any, reason: Any) -> None:
        result = dict(
            request_id=request["request_id"],
            fixture=request["fixture"],
            connected=request["connected"],
            status="rejected" if reason else "acknowledged",
            reason=reason,
        )
        self.owner.mode_commands.append(result)
        future.set_result(result)

    def _finish_completed(self) -> None:
        # Only the render producer can re-enable physical output.
        owner = self.owner
        for key, (task, light, request, future) in list(self.active_tasks.items()):
            if not task.done():
                continue
            del self.active_tasks[key]
            reason = None
            if owner.closed or task.cancelled():
                reason = "engine_stopped" if owner.closed else "connection_cancelled"
            elif (exc := task.exception()) is not None:
                reason = f"connection_failed: {type(exc).__name__}: {exc}"
            elif request["connected"] and not any(r["fixture"] == key for r, _ in owner.pending_connections):
                # Never emit a frame between a connect and an already queued disconnect.
                owner.disconnected_fixtures.discard(key)
                light.sent_level = None
                light.master_state = "on"
                light.last_master_power_attempt = -math.inf
                owner._last_ambient = -math.inf
                dark = owner.power_gate.enabled and owner.master_brightness == 0
                owner.power_gate.devices[light.device.name] = dict(
                    status="completed" if dark else "pending",
                    error=None,
                    native_dispatch_returned=dark,
                    physically_verified=None,
                )
            self._record_receipt(request, future, reason)

    async def apply_commands(self) -> None:
        """Gate the affected fixture between frames while its transport changes."""
        owner = self.owner
        if owner.closed and self.active_tasks:
            tasks = [item[0] for item in self.active_tasks.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self._finish_completed()
        started = []
        for _ in range(len(owner.pending_connections)):
            request, future = owner.pending_connections.popleft()
            key = request["fixture"]
            if key in self.active_tasks:
                owner.pending_connections.append((request, future))
                continue
            light = next((d for d in owner.lease.devices if d.output_key == key), None)
            reason = "engine_stopped" if owner.closed else "unknown_fixture" if light is None else None
            if reason is None and getattr(light.device, "double_send", False):
                reason = "deferred_adapter_output_not_connection_safe"
            if reason:
                self._record_receipt(request, future, reason)
                continue
            owner.disconnected_fixtures.add(key)
            startup = self.startup_tasks.pop(key, None)
            if startup is not None:
                startup.cancel()
            task = asyncio.create_task(self._change_connection(light.device, request["connected"], startup))
            self.active_tasks[key] = (task, light, request, future)
            started.append(task)
        if started:
            # Allow fast operations to settle this frame. A slow BLE operation
            # must not prevent power or output changes on the other fixtures.
            await asyncio.wait(started, timeout=0.01)
            self._finish_completed()

    async def connect_startup(self) -> None:
        """Connect all leased fixtures concurrently without blocking peers or manual overrides."""
        owner = self.owner
        owner.hardware = {}

        async def _connect_one(light: Any) -> None:
            dev = light.device
            t0 = time.perf_counter()
            for attempt in range(2):
                try:
                    ms = await dev.connect()
                    if light.output_key not in self.startup_tasks:
                        return  # A manual operation now owns this adapter.
                    owner.hardware[dev.name] = (True, ms, None)
                    owner.disconnected_fixtures.discard(light.output_key)
                    light.sent_level = None
                    owner._last_ambient = -math.inf
                    return
                except Exception as exc:
                    if light.output_key not in self.startup_tasks:
                        return
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    is_ble_fast_miss = (
                        attempt == 0
                        and not owner.closed
                        and elapsed < 3000.0
                        and isinstance(getattr(dev, "device_id", None), str)
                        and ":" in dev.device_id
                        and (
                            "bleak" in type(exc).__name__.lower()
                            or "ble" in str(exc).lower()
                            or "not found" in str(exc).lower()
                        )
                    )
                    if is_ble_fast_miss:
                        await asyncio.sleep(0.8)
                        continue
                    owner.hardware[dev.name] = (False, elapsed, str(exc))
                    owner.disconnected_fixtures.add(light.output_key)
                    return

        for light in owner.lease.devices:
            # A driver may report connected before its setup is complete.
            owner.disconnected_fixtures.add(light.output_key)
            self.startup_tasks[light.output_key] = asyncio.create_task(_connect_one(light))
        try:
            # Cancelling one fixture for a manual request must leave its peers running.
            results = await asyncio.gather(*self.startup_tasks.values(), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    raise result
        except BaseException:
            if owner.closed:
                # run() drains manual operations before disconnecting all fixtures.
                raise
            for light in owner.lease.devices:
                if getattr(light.device, "is_connected", False):
                    try:
                        await light.device.disconnect()
                    except Exception:
                        pass
            raise
        finally:
            self.startup_tasks.clear()
