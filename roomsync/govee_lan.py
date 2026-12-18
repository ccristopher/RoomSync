"""
roomsync.govee_lan
~~~~~~~~~~~~~~~~~~
Low-level UDP client for Govee's LAN Control protocol.

Protocol reference (community-documented):
  Discovery : multicast UDP → 239.255.255.250:4001  (listen on :4002)
  Control   : unicast  UDP → <device-ip>:4003

Command payloads are JSON objects with the shape:
  {"msg": {"cmd": "<command>", "data": {...}}}

Notes on warm-white for H6076:
  The `colorwc` command (not the simpler `colorTem`) is what the community
  and govee2mqtt use for combined colour+temperature packets.  The H6076
  hardware colour-temperature range is 2700 K – 6500 K; values outside that
  range may be silently ignored by the firmware.
  *** This has NOT been verified on real hardware — confirm during your test. ***
"""

import json
import logging
import socket
import time
from typing import Optional

logger = logging.getLogger(__name__)

# --- Protocol constants -------------------------------------------------------

DISCOVERY_MCAST_GROUP = "239.255.255.250"
DISCOVERY_SEND_PORT   = 4001   # device listens here
DISCOVERY_RECV_PORT   = 4002   # we listen here for device replies
CONTROL_PORT          = 4003   # device listens here for commands

DISCOVERY_TIMEOUT_S   = 5      # seconds to wait for scan replies
CONTROL_TIMEOUT_S     = 3      # seconds to wait for a control ACK (optional)

# Scan payload (broadcast)
_SCAN_MSG = json.dumps({
    "msg": {
        "cmd": "scan",
        "data": {"account_topic": "top"}
    }
}).encode()


# --- Discovery ----------------------------------------------------------------

def discover(timeout: float = DISCOVERY_TIMEOUT_S) -> list[dict]:
    """
    Multicast a scan packet and collect all Govee LAN devices that respond
    within *timeout* seconds.

    Returns a list of dicts, each with keys:
      ip, device (MAC), sku, bleVersion, wifiVersion
    Raises RuntimeError with a diagnostic message if the socket cannot be
    bound (e.g. firewall block or port already in use).
    """
    # Receive socket — bind to the feedback port before we send the scan so we
    # don't miss fast responders.
    recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        recv_sock.bind(("", DISCOVERY_RECV_PORT))
    except OSError as exc:
        recv_sock.close()
        raise RuntimeError(
            f"Cannot bind UDP port {DISCOVERY_RECV_PORT} for discovery replies.\n"
            f"  Cause : {exc}\n"
            f"  Likely: another process is using port {DISCOVERY_RECV_PORT}, "
            f"or the Windows Firewall is blocking inbound UDP on that port.\n"
            f"  Fix   : close conflicting apps, or add a Windows Firewall "
            f"inbound rule for UDP port {DISCOVERY_RECV_PORT}."
        ) from exc

    # Send socket — multicast to the Govee discovery group
    send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    send_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)

    try:
        send_sock.sendto(_SCAN_MSG, (DISCOVERY_MCAST_GROUP, DISCOVERY_SEND_PORT))
    except OSError as exc:
        send_sock.close()
        recv_sock.close()
        raise RuntimeError(
            f"Cannot send multicast discovery packet.\n"
            f"  Cause : {exc}\n"
            f"  Likely: no active network interface, or the multicast route is "
            f"blocked.\n"
            f"  Fix   : ensure your PC and the lamp are on the same subnet, "
            f"and that multicast is not blocked by a router or VPN."
        ) from exc
    finally:
        send_sock.close()

    # Collect replies
    recv_sock.settimeout(timeout)
    devices: list[dict] = []
    try:
        while True:
            raw, addr = recv_sock.recvfrom(4096)
            try:
                msg = json.loads(raw.decode())
                data = msg["msg"]["data"]
                # Normalise: some firmwares put the IP in data, some only in addr
                if "ip" not in data:
                    data["ip"] = addr[0]
                devices.append(data)
            except (KeyError, json.JSONDecodeError):
                pass  # Ignore malformed or unrelated packets
    except socket.timeout:
        pass
    finally:
        recv_sock.close()

    return devices


# --- Control ------------------------------------------------------------------

class GoveeLanDevice:
    """
    Thin UDP client for a single Govee LAN-control device.

    Parameters
    ----------
    ip      : Local IP address of the device (e.g. "192.0.2.10")
    timeout : Seconds to wait for a command ACK (set to 0 to fire-and-forget)
    """

    def __init__(self, ip: str, timeout: float = CONTROL_TIMEOUT_S):
        self.ip = ip
        self.timeout = timeout
        self._send_sock: Optional[socket.socket] = None

    def close(self) -> None:
        """Close persistent sockets if open."""
        if self._send_sock is not None:
            try:
                self._send_sock.close()
            except OSError:
                pass
            self._send_sock = None

    def __enter__(self) -> "GoveeLanDevice":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Public command methods
    # ------------------------------------------------------------------

    def turn_on(self) -> None:
        """Power the lamp on."""
        self._send({"cmd": "turn", "data": {"value": 1}})

    def turn_off(self) -> None:
        """Power the lamp off."""
        self._send({"cmd": "turn", "data": {"value": 0}})

    def set_brightness(self, level: int) -> None:
        """Set brightness 0–100."""
        if not 0 <= level <= 100:
            raise ValueError(f"Brightness must be 0–100, got {level}")
        self._send({"cmd": "brightness", "data": {"value": level}})

    def set_color(self, r: int, g: int, b: int) -> None:
        """Set RGB colour (0–255 per channel)."""
        for name, val in (("r", r), ("g", g), ("b", b)):
            if not 0 <= val <= 255:
                raise ValueError(f"Channel '{name}' must be 0–255, got {val}")
        self._send({
            "cmd": "colorwc",
            "data": {
                "color": {"r": r, "g": g, "b": b},
                "colorTemInKelvin": 0,
            },
        })

    def set_color_temp(self, kelvin: int) -> None:
        """
        Set warm/cool white by colour temperature (Kelvin).

        Uses the `colorwc` command with an RGB of (0,0,0), which is the
        pattern used by govee2mqtt and the Home Assistant integration.
        H6076 hardware range: 2700 K – 6500 K.

        *** Unverified on real hardware — please confirm during your test. ***
        """
        if not 2700 <= kelvin <= 6500:
            raise ValueError(
                f"Kelvin must be 2700–6500 for H6076, got {kelvin}. "
                f"Values outside this range may be silently ignored."
            )
        self._send({
            "cmd": "colorwc",
            "data": {
                "color": {"r": 0, "g": 0, "b": 0},
                "colorTemInKelvin": kelvin
            }
        })

    # ------------------------------------------------------------------
    # Internal helpers & Diagnostics
    # ------------------------------------------------------------------

    def _send(self, msg_body: dict) -> Optional[dict]:
        """
        Encode and send one UDP command.
        Uses a persistent sending socket to avoid recreating sockets on every call.
        If timeout > 0 tries to receive an ACK; on timeout returns None.
        """
        payload = json.dumps({"msg": msg_body}).encode()

        if self._send_sock is None or self._send_sock.fileno() == -1:
            self._send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        try:
            self._send_sock.sendto(payload, (self.ip, CONTROL_PORT))
        except OSError as exc:
            self.close()
            raise RuntimeError(
                f"Failed to send command to {self.ip}:{CONTROL_PORT}.\n"
                f"  Cause : {exc}\n"
                f"  Likely: device IP wrong, device offline, or Windows Firewall "
                f"blocking outbound UDP on port {CONTROL_PORT}."
            ) from exc

        if self.timeout <= 0:
            return None

        self._send_sock.settimeout(self.timeout)
        try:
            raw, _ = self._send_sock.recvfrom(4096)
            return json.loads(raw.decode())
        except socket.timeout:
            return None   # ACKs are optional; command likely sent successfully
        except json.JSONDecodeError:
            return None

    def get_status(self, timeout: float = 1.0) -> Optional[dict]:
        """
        Query device status (power, brightness, color, kelvin) via 'devStatus' command.

        The device responds with its current state parameters over UDP to port 4002.
        Binds port 4002 on demand and closes immediately upon reply or timeout
        to avoid port conflicts with discovery or other processes.

        Returns a dictionary of status data (e.g., {"onOff": 1, "brightness": 100,
        "color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0})
        or None if no response was received.
        """
        req_payload = json.dumps({"msg": {"cmd": "devStatus", "data": {}}}).encode()

        recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            recv_sock.bind(("", DISCOVERY_RECV_PORT))
        except OSError as exc:
            recv_sock.close()
            logger.warning("Could not bind port %d for devStatus: %s", DISCOVERY_RECV_PORT, exc)
            return None

        try:
            recv_sock.sendto(req_payload, (self.ip, CONTROL_PORT))

            deadline = time.perf_counter() + timeout
            while True:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return None
                recv_sock.settimeout(remaining)
                try:
                    raw, addr = recv_sock.recvfrom(4096)
                    if addr[0] != self.ip:
                        continue
                    parsed = json.loads(raw.decode())
                    msg = parsed.get("msg", {})
                    if msg.get("cmd") == "devStatus":
                        return msg.get("data")
                except (socket.timeout, json.JSONDecodeError):
                    return None
        finally:
            recv_sock.close()

    def set_color_verified(
        self,
        r: int,
        g: int,
        b: int,
        settle_delay: float = 0.12,
        verify_timeout: float = 0.4,
        max_retries: int = 1,
    ) -> bool:
        """
        Set RGB color with delayed 'devStatus' verification and bounded retry.

        Parameters
        ----------
        r, g, b : Color channels (0-255)
        settle_delay : Seconds to wait for device MCU register update before querying status
        verify_timeout : Timeout in seconds for devStatus UDP query
        max_retries : Maximum number of retransmissions if color is unverified

        Returns
        -------
        True if reported color matches target RGB, False otherwise.
        """
        target = {"r": r, "g": g, "b": b}
        for attempt in range(max_retries + 1):
            self.set_color(r, g, b)
            if settle_delay > 0:
                time.sleep(settle_delay)
            st = self.get_status(timeout=verify_timeout)
            if st and st.get("color") == target:
                return True
        return False
