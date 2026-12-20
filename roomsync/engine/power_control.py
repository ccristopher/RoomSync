"""Power transitions called only by Autopilot's existing render producer."""

import asyncio
import time


class StaleOutput(RuntimeError):
    pass


def scale_brightness(authored, master):
    """Integer percent, nearest integer with half values rounded upward."""
    return (max(0, min(100, int(authored))) * master + 50) // 100


class PowerGate:
    def __init__(self, owner):
        self.owner = owner
        self.enabled = True  # Preserve startup: no implicit ON packets.
        self.revision = 0
        self.devices = {}
        self.request_id = None

    @property
    def phase(self):
        states = [
            r["status"]
            for name, r in self.devices.items()
            if any(
                d.device.name == name and d.output_key not in self.owner.disconnected_fixtures
                for d in self.owner.lease.devices
            )
        ]
        if not states:
            return "unchanged" if self.revision == 0 else "completed"
        if any(s in ("pending", "awaiting_scene") for s in states):
            return "pending"
        if any(s in ("failed", "unsupported") for s in states):
            return "partial_failure" if "completed" in states else "failed"
        return "completed"

    def snapshot(self):
        return dict(
            policy="on" if self.enabled else "off",
            revision=self.revision,
            request_id=self.request_id,
            dispatch=self.phase,
            physically_verified=None,
            fixtures=[
                dict(
                    id=d.output_key,
                    name=d.device.name,
                    **self.devices.get(
                        d.device.name,
                        dict(status="unchanged", error=None, native_dispatch_returned=False, physically_verified=None),
                    ),
                )
                for d in self.owner.lease.devices
            ],
        )

    def accept(self, value, request_id):
        enabled = value == "on"
        retry = self.phase in ("failed", "partial_failure")
        if self.revision and enabled == self.enabled and not retry:
            return
        changed = enabled != self.enabled or self.revision == 0
        self.enabled = enabled
        self.revision += 1
        self.request_id = request_id
        self.owner.epoch += 1
        self.owner._last_ambient = -float("inf")
        for device in self.owner.lease.devices:
            previous = self.devices.get(device.device.name)
            if not changed and previous and previous["status"] == "completed":
                continue
            staged = bool(not changed and enabled and previous and previous["native_dispatch_returned"])
            self.devices[device.device.name] = dict(
                status="awaiting_scene" if staged else "pending",
                error=None,
                native_dispatch_returned=staged,
                physically_verified=None,
            )

    @staticmethod
    def _supports_native_power(device):
        return (
            not getattr(device.device, "double_send", False)
            and callable(getattr(device.device, "turn_off", None))
            and callable(getattr(device.device, "turn_on", None))
            and callable(getattr(device.device, "set_brightness", None))
        )

    def allows(self, device):
        record = self.devices.get(device.device.name)
        return (
            device.output_key not in self.owner.disconnected_fixtures
            and self.enabled
            and (record is None or record["status"] == "completed")
            and getattr(device, "master_state", "on") == "on"
        )

    @property
    def restoring(self):
        return self.enabled and any(
            r["status"] in ("pending", "awaiting_scene")
            and any(
                d.device.name == name and d.output_key not in self.owner.disconnected_fixtures
                for d in self.owner.lease.devices
            )
            for name, r in self.devices.items()
        )

    @property
    def master_restoring(self):
        return (
            self.enabled
            and self.owner.master_brightness > 0
            and any(
                getattr(d, "master_state", "on") != "on" and d.output_key not in self.owner.disconnected_fixtures
                for d in self.owner.lease.devices
            )
        )

    async def before_render(self):
        if not self.enabled:
            await asyncio.gather(*(self._advance(device) for device in self.owner.lease.devices))

    async def after_render(self):
        if self.enabled and (self.owner.observed or self.owner.master_brightness == 0):
            await asyncio.gather(*(self._advance(device) for device in self.owner.lease.devices))

    async def _advance(self, device):
        if device.output_key in self.owner.disconnected_fixtures:
            return
        record = self.devices.get(device.device.name)
        if not record or record["status"] not in ("pending", "awaiting_scene"):
            return
        method = "turn_on" if self.enabled else "turn_off"
        # LAN double-send can cancel a task whose to_thread color packet is
        # already running. Joining its current task cannot prove old writes
        # drained. Do not claim a safe native power transition for that adapter.
        if getattr(device.device, "double_send", False):
            record.update(status="unsupported", error="deferred_adapter_output_not_power_safe")
            return
        if not callable(getattr(device.device, method, None)) or (
            self.enabled and not callable(getattr(device.device, "set_brightness", None))
        ):
            record.update(status="unsupported", error="native_power_or_safe_restore_unsupported")
            return
        epoch, revision = self.owner.epoch, self.revision
        try:
            if not self.enabled:
                await device.power_write("turn_off", (), epoch, revision)
                device.master_state = "on"
                record.update(status="completed", native_dispatch_returned=True, error=None)
            elif self.owner.master_brightness == 0:
                if record["status"] == "awaiting_scene":
                    await device.power_write("set_brightness", (0,), epoch, revision)
                    await device.power_write("turn_off", (), epoch, revision)
                device.master_state = "off"
                device.sent_level = 0
                self.owner.output_brightness[device.output_key] = 0
                record.update(status="completed", native_dispatch_returned=True, error=None)
            elif record["status"] == "pending":
                # Native ON may reveal firmware's remembered scene. Set minimum
                # brightness first and retain it throughout current-scene staging.
                await device.power_write("set_brightness", (0,), epoch, revision)
                await device.power_write("turn_on", (), epoch, revision)
                record.update(status="awaiting_scene", native_dispatch_returned=True, error=None)
                # A subsequent render evaluates the clock AFTER these awaits.
            else:
                outcome = await self._stage_and_restore(device, epoch, revision)
                if outcome == "unavailable":
                    record.update(status="failed", error="current_scene_unavailable")
                    return
                if outcome == "stale_guard":
                    return  # A musical boundary crossed; stage a fresh frame at zero.
                record.update(status="completed", error=None)
        except StaleOutput:
            # Metadata changed during an await. Keep the gate closed and retry
            # from the next fresh render, without replaying a completed ON.
            pass
        except Exception as exc:
            record.update(status="failed", error=type(exc).__name__)

    async def _stage_and_restore(self, device, epoch, revision):
        key = device.output_key
        color = self.owner.scene_colors.get(key)
        if color is None:
            return "unavailable"
        guard = self.owner.power_scene_guard()
        await device.power_write("set_brightness", (0,), epoch, revision)
        if device.segments:
            grouped = {}
            for segment, rgb in device.segments.items():
                grouped[rgb] = grouped.get(rgb, 0) | (1 << segment)
            for rgb, mask in grouped.items():
                await device.power_write("set_color_mask", (*rgb, mask), epoch, revision)
        else:
            await device.power_write("set_color", tuple(color), epoch, revision)
        if guard != self.owner.power_scene_guard():
            return "stale_guard"
        raw = self.owner.scene_brightness.get(key, device.authored_level if device.authored_level is not None else 100)
        await device.power_write("set_brightness", (self.owner.output_level(key, raw),), epoch, revision)
        device.authored_level = raw
        self.owner.authored_brightness[key] = raw
        if device.segments:
            self.owner.output_colors[key] = self.owner.output_color(key, color)
        self.owner._color_changed.pop(key, None)
        return "completed"

    async def sync_master_output(self, immediate=False, now=None):
        """Enforce native power-off at 0% master brightness and flash-free wake above 0%."""
        if not self.enabled:
            return
        now = time.perf_counter() if now is None else now
        await asyncio.gather(
            *(self._sync_master_device(d, immediate=immediate, now=now) for d in self.owner.lease.devices)
        )

    async def _sync_master_device(self, device, *, immediate=False, now=0.0):
        key = device.output_key
        if key in self.owner.disconnected_fixtures or not self._supports_native_power(device):
            return
        record = self.devices.get(device.device.name)
        if record is not None and record["status"] != "completed":
            return
        if not getattr(device.device, "is_connected", False) and not getattr(device.device, "auto_reconnect", False):
            return
        epoch, revision = self.owner.epoch, self.revision
        if self.owner.master_brightness == 0:
            if device.master_state == "off" or device.sent_level != 0:
                return
            if not immediate and now - device.last_master_power_attempt < 0.5:
                return
            device.last_master_power_attempt = now
            try:
                if device.master_state == "awaiting_scene":
                    await device.power_write("set_brightness", (0,), epoch, revision)
                await device.power_write("turn_off", (), epoch, revision)
                device.master_state = "off"
            except (StaleOutput, Exception):
                pass
            return

        if device.master_state == "on":
            return
        if not self.owner.observed or self.owner.scene_colors.get(key) is None:
            return
        just_woke = False
        if device.master_state == "off":
            if not immediate and now - device.last_master_power_attempt < 0.5:
                return
            device.last_master_power_attempt = now
            try:
                await device.power_write("set_brightness", (0,), epoch, revision)
                await device.power_write("turn_on", (), epoch, revision)
                device.master_state = "awaiting_scene"
                just_woke = True
            except (StaleOutput, Exception):
                return
        if device.master_state == "awaiting_scene":
            if not just_woke and not immediate and now - device.last_master_power_attempt < 0.5:
                return
            device.last_master_power_attempt = now
            try:
                if await self._stage_and_restore(device, epoch, revision) == "completed":
                    device.master_state = "on"
            except (StaleOutput, Exception):
                pass
