"""Centralized BLE and LAN hardware discovery without machine-specific defaults.

Device addresses and LAN IPs are configured explicitly via CLI arguments or
optional environment variables (`ROOMSYNC_H6076_ADDRESS`,
`ROOMSYNC_H617A_ADDRESS`, `ROOMSYNC_ZENGGE_ADDRESS`, `ROOMSYNC_H6076_IP`).
When an address is configured, discovery requires an exact address match and
never falls back to an unrelated device advertising a similar model prefix.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Callable
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

try:
    from bleak import BleakScanner
    from bleak.backends.device import BLEDevice
except ImportError:  # pragma: no cover - optional in non-BLE environments
    BleakScanner = None  # type: ignore[assignment]
    BLEDevice = Any  # type: ignore[misc,assignment]

from roomsync.hardware.govee_ble import GOVEE_NAME_PREFIXES
from roomsync.hardware.govee_lan import discover as discover_lan
from roomsync.hardware.h6076_ble import GOVEE_H6076_PREFIXES
from roomsync.hardware.zengge_ble import (
    PRODUCT_ID_CTRL_MINI_RGBW,
    ZENGGE_NAME_PREFIX,
    parse_zengge_manufacturer_data,
)

logger = logging.getLogger(__name__)

ENV_H6076_ADDRESS = "ROOMSYNC_H6076_ADDRESS"
ENV_H617A_ADDRESS = "ROOMSYNC_H617A_ADDRESS"
ENV_ZENGGE_ADDRESS = "ROOMSYNC_ZENGGE_ADDRESS"
ENV_H6076_IP = "ROOMSYNC_H6076_IP"

DEFAULT_DEVICES_PATH = Path.home() / ".roomsync" / "devices.json"
_ENV_TO_DEVICE_KEY = {
    ENV_H6076_ADDRESS: "h6076_address",
    ENV_H617A_ADDRESS: "h617a_address",
    ENV_ZENGGE_ADDRESS: "zengge_address",
    ENV_H6076_IP: "h6076_ip",
}


def load_saved_devices(path: Path | None = None) -> dict[str, str]:
    """Load optional locally saved fixture addresses from ~/.roomsync/devices.json."""
    target = DEFAULT_DEVICES_PATH if path is None else Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {target}. Repair it before discovery.") from exc
    return _validate_devices(raw)


def _validate_devices(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw).difference(_ENV_TO_DEVICE_KEY.values()):
        raise ValueError("Invalid devices.json structure or unknown fixture key")
    cleaned = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise ValueError(f"Expected a string for {key}")
        value = value.strip()
        if key.endswith("_address"):
            if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", value):
                raise ValueError(f"Invalid Bluetooth address for {key}")
            cleaned[key] = value.upper()
        else:
            cleaned[key] = str(IPv4Address(value))
    return cleaned


def save_devices(devices: dict[str, str | None], path: Path | None = None) -> Path:
    """Atomically merge and persist non-empty fixture addresses to ~/.roomsync/devices.json."""
    target = DEFAULT_DEVICES_PATH if path is None else Path(path)
    merged = load_saved_devices(target)
    for key in _ENV_TO_DEVICE_KEY.values():
        val = devices.get(key)
        if isinstance(val, str) and val.strip():
            merged[key] = val.strip().upper() if key.endswith("_address") else val.strip()
    merged = _validate_devices(merged)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".devices-", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(merged, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
        os.replace(tmp_path, target)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def configured_address(explicit: str | None, env_var: str) -> str | None:
    """Return normalized uppercase BLE address from CLI arg, env var, or saved devices.json."""
    raw = explicit if explicit is not None else os.environ.get(env_var)
    if not raw or not raw.strip():
        device_key = _ENV_TO_DEVICE_KEY.get(env_var)
        raw = load_saved_devices().get(device_key) if device_key else None
    if not raw or not raw.strip():
        return None
    return raw.strip().upper()


def configured_ip(explicit: str | None, env_var: str = ENV_H6076_IP) -> str | None:
    """Return trimmed LAN IP from CLI arg, env var, or saved devices.json."""
    raw = explicit if explicit is not None else os.environ.get(env_var)
    if not raw or not raw.strip():
        device_key = _ENV_TO_DEVICE_KEY.get(env_var)
        raw = load_saved_devices().get(device_key) if device_key else None
    if not raw or not raw.strip():
        return None
    return raw.strip()


async def resolve_h6076_lan_ip(
    explicit_ip: str | None = None,
    *,
    timeout: float = 2.5,
    lan_discover: Callable[..., Any] | None = None,
) -> str | None:
    """Resolve H6076 LAN IP from explicit config or strict SKU='H6076' UDP discovery."""
    target_ip = configured_ip(explicit_ip)
    if target_ip is not None:
        return target_ip

    discover_fn = lan_discover or discover_lan
    print("[INIT] Scanning local network for Govee H6076 LAN lamp (UDP 4001/4002)...", file=sys.stderr)
    try:
        lan_devices = await asyncio.to_thread(discover_fn, timeout=timeout)
    except Exception as exc:
        logger.warning("LAN discovery error: %s", exc)
        return None

    for dev in lan_devices or ():
        if dev.get("sku") == "H6076" and dev.get("ip"):
            found_ip = str(dev["ip"]).strip()
            print(f"       Found Govee LAN Device: H6076 at IP {found_ip}", file=sys.stderr)
            return found_ip

    print("       [WARN] No Govee LAN lamp responded within timeout.", file=sys.stderr)
    return None


async def resolve_ble_devices(
    h6076_addr: str | None = None,
    h617a_addr: str | None = None,
    zengge_addr: str | None = None,
    *,
    skip_h6076: bool = False,
    skip_h617a: bool = False,
    skip_zengge: bool = False,
    scan_timeout: float = 4.0,
    scanner: Any = None,
    scan_when_configured: bool = True,
) -> tuple[
    str | BLEDevice | None,
    str | BLEDevice | None,
    str | BLEDevice | None,
]:
    """Resolve H6076, H617A, and ZENGGE BLE targets with strict exact-address priority."""
    target_h6076 = None if skip_h6076 else configured_address(h6076_addr, ENV_H6076_ADDRESS)
    target_h617a = None if skip_h617a else configured_address(h617a_addr, ENV_H617A_ADDRESS)
    target_zengge = None if skip_zengge else configured_address(zengge_addr, ENV_ZENGGE_ADDRESS)

    need_h6076 = not skip_h6076 and (scan_when_configured or target_h6076 is None)
    need_h617a = not skip_h617a and (scan_when_configured or target_h617a is None)
    need_zengge = not skip_zengge and (scan_when_configured or target_zengge is None)

    active_scanner = BleakScanner if scanner is None else scanner
    if not (need_h6076 or need_h617a or need_zengge) or active_scanner is None:
        return target_h6076, target_h617a, target_zengge

    print(
        f"\n[SCAN] Scanning BLE advertisements for lighting fixtures (timeout={scan_timeout:.1f}s)...", file=sys.stderr
    )
    found_h6076: BLEDevice | None = None
    found_h617a: BLEDevice | None = None
    found_zengge: BLEDevice | None = None

    def _filter(device: BLEDevice, adv: Any) -> bool:
        nonlocal found_h6076, found_h617a, found_zengge
        addr = device.address.upper()
        name = device.name or getattr(adv, "local_name", None) or ""

        if need_h6076 and found_h6076 is None:
            if target_h6076 is not None:
                if addr == target_h6076:
                    found_h6076 = device
            elif any(name.startswith(p) for p in GOVEE_H6076_PREFIXES):
                found_h6076 = device

        if need_h617a and found_h617a is None:
            if target_h617a is not None:
                if addr == target_h617a:
                    found_h617a = device
            elif any(name.startswith(p) for p in GOVEE_NAME_PREFIXES):
                found_h617a = device

        if need_zengge and found_zengge is None:
            if target_zengge is not None:
                if addr == target_zengge:
                    found_zengge = device
            else:
                manu = (
                    parse_zengge_manufacturer_data(adv.manufacturer_data) if hasattr(adv, "manufacturer_data") else None
                )
                is_lednet = name.upper().startswith(ZENGGE_NAME_PREFIX.upper())
                is_pid = bool(manu and manu.get("product_id") == PRODUCT_ID_CTRL_MINI_RGBW)
                if is_lednet or is_pid:
                    found_zengge = device

        rem_h6076 = need_h6076 and found_h6076 is None
        rem_h617a = need_h617a and found_h617a is None
        rem_zengge = need_zengge and found_zengge is None
        return not (rem_h6076 or rem_h617a or rem_zengge)

    try:
        await active_scanner.find_device_by_filter(_filter, timeout=scan_timeout)
    except Exception as exc:
        logger.debug("BLE scan completed with note: %s", exc)

    resolved_h6076 = found_h6076 or target_h6076
    resolved_h617a = found_h617a or target_h617a
    resolved_zengge = found_zengge or target_zengge

    for label, needed, found, target in (
        ("Govee H6076 BLE", need_h6076, found_h6076, target_h6076),
        ("Govee H617A BLE", need_h617a, found_h617a, target_h617a),
        ("ZENGGE Sunset BLE", need_zengge, found_zengge, target_zengge),
    ):
        if not needed:
            continue
        if found is not None:
            print(f"  * Found {label}: {found.name} [{found.address}]", file=sys.stderr)
        elif target is not None:
            print(f"  * {label}: Using configured address [{target}]", file=sys.stderr)
        else:
            print(f"  * {label}: Not detected during BLE scan", file=sys.stderr)

    return resolved_h6076, resolved_h617a, resolved_zengge


async def create_concert_controller(
    dry_run: bool = False,
    h6076_transport: str = "ble",
    h6076_address: str | None = None,
    h617a_address: str | None = None,
    zengge_address: str | None = None,
    h6076_ip: str | None = None,
    scan_timeout: float = 4.0,
    connect_timeout: float = 10.0,
    h617a_segments: bool = True,
    preview_lamps: bool = False,
) -> Any:
    """Construct UnifiedLightingController for the three RoomSync lighting fixtures.

    In dry-run mode, uses MockUnifiedLight adapters without contacting hardware.
    In live mode, resolves BLE/LAN targets via centralized exact-address discovery.
    """
    from roomsync.hardware.unified import MockUnifiedLight, UnifiedLightingController

    if dry_run:
        lamp = MockUnifiedLight("Govee H6076 Floor Lamp", "SIM-BLE", short_name="H6076", sim_latency_ms=24.5)
        strip = MockUnifiedLight("Govee H617A LED Strip", "SIM-BLE", short_name="H617A", sim_latency_ms=26.2)
        strip.segment_control_enabled = h617a_segments
        proj = MockUnifiedLight("ZENGGE Sunset Projector", "SIM-BLE", short_name="ZENGGE", sim_latency_ms=1.8)
        return UnifiedLightingController([lamp, strip, proj])

    lights = []
    is_lan = h6076_transport.lower() == "lan"

    if is_lan and not preview_lamps:
        from roomsync.hardware.unified import GoveeLanLight

        ip = await resolve_h6076_lan_ip(h6076_ip)
        if ip:
            lights.append(GoveeLanLight(ip=ip, name="Govee H6076 Floor Lamp", short_name="H6076", double_send=True))

    res_h6076, res_h617a, res_zengge = await resolve_ble_devices(
        h6076_addr=h6076_address,
        h617a_addr=h617a_address,
        zengge_addr=zengge_address,
        skip_h6076=is_lan or preview_lamps,
        scan_timeout=scan_timeout,
    )

    if preview_lamps:
        lamp = MockUnifiedLight("Govee H6076 Floor Lamp (Simulated)", "UI", short_name="H6076", sim_latency_ms=0)
        lamp.preview_segments = True
        lights.append(lamp)
    elif not is_lan and res_h6076:
        from roomsync.hardware.unified import H6076BleLight

        lights.append(
            H6076BleLight(
                target=res_h6076,
                name="Govee H6076 Floor Lamp (BLE)",
                short_name="H6076-BLE",
                connect_timeout=connect_timeout,
                enable_keepalive=True,
                auto_reconnect=True,
                enable_notifications=True,
            )
        )

    if res_h617a:
        from roomsync.hardware.unified import GoveeBleLight

        lights.append(
            GoveeBleLight(
                target=res_h617a,
                name="Govee H617A LED Strip",
                short_name="H617A",
                connect_timeout=connect_timeout,
                enable_keepalive=True,
                auto_reconnect=True,
                segment_control_enabled=h617a_segments,
            )
        )

    if preview_lamps:
        lights.append(
            MockUnifiedLight("ZENGGE Sunset Projector (Simulated)", "UI", short_name="ZENGGE", sim_latency_ms=0)
        )
    elif res_zengge:
        from roomsync.hardware.unified import ZenggeBleLight

        lights.append(
            ZenggeBleLight(
                target=res_zengge,
                name="ZENGGE Sunset Projector",
                short_name="ZENGGE",
                connect_timeout=connect_timeout,
                write_with_response=False,
            )
        )

    return UnifiedLightingController(lights)


def build_parser():
    """Build argument parser for the RoomSync hardware discovery CLI."""
    import argparse

    parser = argparse.ArgumentParser(description="Discover RoomSync BLE and Govee LAN lighting fixtures.")
    parser.add_argument("--timeout", type=float, default=5.0, help="BLE scan timeout in seconds (default: 5.0)")
    parser.add_argument(
        "--lan", action="store_true", help="Also probe local subnet for Govee H6076 LAN lamp (UDP 4001/4002)"
    )
    parser.add_argument(
        "--save", action="store_true", help="Save discovered fixture addresses to ~/.roomsync/devices.json"
    )
    parser.add_argument("--json", action="store_true", help="Output discovered device addresses as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Scan local BLE and LAN networks and print discovered RoomSync fixtures."""
    args = build_parser().parse_args(argv)

    async def _scan() -> None:
        h6076, h617a, zengge = await resolve_ble_devices(scan_timeout=args.timeout)
        ip = await resolve_h6076_lan_ip(timeout=min(args.timeout, 3.0)) if args.lan else None
        payload = {
            ENV_H6076_ADDRESS: getattr(h6076, "address", h6076),
            ENV_H617A_ADDRESS: getattr(h617a, "address", h617a),
            ENV_ZENGGE_ADDRESS: getattr(zengge, "address", zengge),
        }
        if args.lan:
            payload[ENV_H6076_IP] = ip
        if args.save:
            saved_path = save_devices(
                {
                    "h6076_address": payload[ENV_H6076_ADDRESS],
                    "h617a_address": payload[ENV_H617A_ADDRESS],
                    "zengge_address": payload[ENV_ZENGGE_ADDRESS],
                    "h6076_ip": payload.get(ENV_H6076_IP),
                }
            )
            if not args.json:
                print(f"\nSaved discovered fixtures to {saved_path}")
        if args.json:
            print(json.dumps(payload, indent=2))
            return
        print("\nEnvironment variables (optional — override saved devices):")
        for env_name, val in payload.items():
            print(f"  {env_name}={val or '<not found>'}")

    try:
        asyncio.run(_scan())
    except (ValueError, OSError) as exc:
        print(f"Discovery failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
