"""Live fleet status monitor for the MQTT fleet updater.

Reads device status and result messages from MQTT and maintains an
in-memory table of ``DeviceStatus`` per device. Designed as a stdlib +
paho-mqtt only component (no asyncio, no curses).

Topics subscribed (QoS 1):
  - fleet/v1/+/status      (retained) – immediate snapshot of fleet state
  - fleet/v1/+/result      (QoS 1)    – error_code / correlation_id updates
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, asdict
from typing import Callable, Dict, List, Optional

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

# ── colour helpers ──────────────────────────────────────────────────────

_COLourMap: dict[str, int] = {
    "Done": 32,        # green
    "Failed": 31,      # red
    "RolledBack": 31,  # red
    "Offline": 31,     # red
    "Accepted": 33,    # yellow
    "Downloading": 33, # yellow
    "Installing": 33,  # yellow
    "Verifying": 33,   # yellow
    "Rejected": 39,    # default/grey
    "Idle": 39,        # default/grey
}


def _col(code: int) -> str:
    return f"\033[{code}m"


def _reset() -> str:
    return "\033[0m"


def _coloured_state(state: str, file) -> str:
    """Return state string possibly ANSI-coloured for the given file/stream."""
    if not (hasattr(file, "isatty") and file.isatty()):
        return state
    code = _COLourMap.get(state, 39)
    return f"{_col(code)}{state}{_reset()}"


# ── data model ──────────────────────────────────────────────────────────

_DEVICE_STATE_ORDER = [
    "Idle",
    "Accepted",
    "Downloading",
    "Installing",
    "Verifying",
    "Done",
    "Failed",
    "RolledBack",
    "Rejected",
    "Offline",
]


@dataclass
class DeviceStatus:
    device_id: str
    state: str                      # Idle/Accepted/Downloading/Installing/Verifying/Done/Failed/RolledBack/Rejected/Offline
    from_version: Optional[str] = None   # installed version before the current op
    to_version: Optional[str] = None     # target version (from status.target.version)
    correlation_id: Optional[str] = None
    error_code: Optional[str] = None
    updated_at: Optional[str] = None     # ISO8601 timestamp from status payload
    detail: Optional[str] = None         # human-readable detail if any


# ── fleet status monitor ────────────────────────────────────────────────

class FleetStatusMonitor:
    """Monitor fleet device status over MQTT using a single paho client.

    Parameters
    ----------
    broker_host: str
        MQTT broker hostname.
    broker_port: int
        MQTT broker port.
    device_ids: list[str] | None
        Device IDs to track. If None, auto-discover from retained messages
        on ``fleet/v1/+/status``.
    username: str | None, default None
        Optional MQTT username.
    password: str | None, default None
        Optional MQTT password.
    """

    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        device_ids: Optional[List[str]] = None,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        self.broker_host = broker_host
        self.broker_port = int(broker_port)
        self._username = username
        self._password = password
        # If device_ids is given, we only track those; we still subscribe
        # fleet/v1/+/status to get retained snapshots.
        self._requested_device_ids: Optional[List[str]] = (
            device_ids if device_ids else None
        )
        # The device IDs we are actually tracking (populated after connect).
        self._device_ids: Optional[set[str]] = None  # type: ignore[assignment]

        # Status table: device_id -> DeviceStatus, guarded by self._lock.
        self._table: Dict[str, DeviceStatus] = {}

        # threading primitives
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._running = False

        # paho client
        self._client: Optional[mqtt.Client] = None

        # topic filter re – matches fleet/v1/<device_id>/status and fleet/v1/<device_id>/result
        self._status_re = re.compile(r"^fleet/v1/([^/]+)/status$")
        self._result_re = re.compile(r"^fleet/v1/([^/]+)/result$")

    # ── lifecycle ──────────────────────────────────────────────────────

    def start(self) -> None:
        """Connect to the broker and start the paho network loop in a background thread."""
        if self._running:
            return
        self._running = True
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if self._username:
            client.username_pw_set(self._username, self._password or None)
        client.on_connect = self._on_connect
        client.on_message = self._on_message

        try:
            client.connect(self.broker_host, self.broker_port, keepalive=60)
        except Exception as exc:
            log.error("MQTT connect failed: %s", exc)
            self._running = False
            return

        client.loop_start()
        self._client = client

        # Subscribe after connect (retained status gives us immediate snapshot).
        try:
            client.subscribe("fleet/v1/+/status", qos=1)
            client.subscribe("fleet/v1/+/result", qos=1)
            log.info("Subscribed to fleet/v1/+/status and fleet/v1/+/result (QoS 1)")
        except Exception:
            log.exception("Failed to subscribe to fleet topics")

    def stop(self) -> None:
        """Stop the monitor: stop the paho loop and disconnect."""
        self._running = False
        if self._client is not None:
            try:
                self._client.loop_stop()
            except Exception:
                pass
            try:
                self._client.disconnect()
            except Exception:
                pass
            self._client = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
        return False

    # ── callbacks ──────────────────────────────────────────────────────

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        is_ok = False
        if hasattr(reason_code, "is_failure"):
            is_ok = not reason_code.is_failure
        else:
            try:
                is_ok = int(reason_code) == 0
            except Exception:
                is_ok = reason_code == 0
        if is_ok:
            log.info("MQTT connected OK: %s:%s", self.broker_host, self.broker_port)
        else:
            log.error("MQTT connect failed: reason_code=%r", reason_code)

        # Subscribe on (re)connect.
        try:
            client.subscribe("fleet/v1/+/status", qos=1)
            client.subscribe("fleet/v1/+/result", qos=1)
            log.info("Subscribed to fleet/v1/+/status and fleet/v1/+/result (QoS 1)")
        except Exception:
            log.exception("Failed to subscribe on reconnect")

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        topic = getattr(msg, "topic", "")
        payload_bytes = getattr(msg, "payload", b"")

        # Determine topic type and extract device_id.
        m = self._status_re.match(topic)
        if m:
            device_id = m.group(1)
            self._handle_status(device_id, payload_bytes)
            return

        m = self._result_re.match(topic)
        if m:
            device_id = m.group(1)
            self._handle_result(device_id, payload_bytes)
            return

        # Unknown topic – ignore.

    # ── status payload handling ────────────────────────────────────────

    def _handle_status(self, device_id: str, payload_bytes: bytes) -> None:
        """Parse a status payload and update the internal table."""
        if self._requested_device_ids is not None and device_id not in self._requested_device_ids:
            return
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except Exception as exc:
            log.warning("Failed to parse status payload for %s: %s", device_id, exc)
            return

        if not isinstance(payload, dict):
            log.warning("Status payload is not a dict for %s", device_id)
            return

        # Extract fields per the status schema.
        state = payload.get("state")
        correlation_id = payload.get("correlation_id")
        from_version = payload.get("from_version")
        to_version = payload.get("target", {}).get("version") if isinstance(payload.get("target"), dict) else None
        updated_at = payload.get("updated_at")
        detail = payload.get("detail")

        new_status = DeviceStatus(
            device_id=device_id,
            state=state if state else "Idle",
            from_version=from_version if isinstance(from_version, str) else None,
            to_version=to_version if isinstance(to_version, str) else None,
            correlation_id=correlation_id if isinstance(correlation_id, str) else None,
            error_code=None,  # status does not carry error_code
            updated_at=updated_at if isinstance(updated_at, str) else None,
            detail=detail if isinstance(detail, str) else None,
        )

        with self._lock:
            self._table[device_id] = new_status
            self._cond.notify_all()
        log.debug("Updated status for device %s: state=%s", device_id, state)

    # ── result payload handling ────────────────────────────────────────

    def _handle_result(self, device_id: str, payload_bytes: bytes) -> None:
        """Parse a result payload and update error_code on the matching device.

        A result is only applied if its ``correlation_id`` matches the
        *current* status's ``correlation_id`` – this prevents a stale result
        from overwriting a newer operation.
        """
        if self._requested_device_ids is not None and device_id not in self._requested_device_ids:
            return
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except Exception as exc:
            log.warning("Failed to parse result payload for %s: %s", device_id, exc)
            return

        if not isinstance(payload, dict):
            log.warning("Result payload is not a dict for %s", device_id)
            return

        correlation_id = payload.get("correlation_id")
        error_code = payload.get("error_code")

        if not isinstance(correlation_id, str):
            log.warning("Result %s has no valid correlation_id; ignoring", device_id)
            return

        with self._lock:
            status = self._table.get(device_id)
            if status is None:
                log.debug("Result for unknown device %s; ignoring", device_id)
                return
            # correlation_id must match the *current* status's correlation_id.
            if status.correlation_id != correlation_id:
                log.debug(
                    "Result correlation_id %s mismatch with status %s (current: %s); ignoring",
                    correlation_id,
                    device_id,
                    status.correlation_id,
                )
                return
            # Update error_code on the existing status entry.
            status.error_code = error_code if isinstance(error_code, str) else None
            # Also notify waiters that the status changed.
            self._cond.notify_all()
        log.debug("Updated error_code for device %s: %s", device_id, error_code)

    # ── public API ─────────────────────────────────────────────────────

    def snapshot(self) -> Dict[str, DeviceStatus]:
        """Return a copy of the current status table under lock."""
        with self._lock:
            return dict(self._table)

    def watch(self, callback: Callable[[Dict[str, DeviceStatus]], None], *, poll_s: float = 0.5) -> None:
        """Blocking loop; wakes on condition notify or poll_s timeout.

        Calls *callback* with a snapshot each time it wakes. Returns when
        ``_running`` becomes False.
        """
        while self._running:
            with self._lock:
                # Wait either until notified or poll_s timeout.
                self._cond.wait(timeout=poll_s)
            if not self._running:
                break
            callback(self.snapshot())

    def wait_devices(self, device_ids: List[str], timeout_s: float = 15.0) -> bool:
        """Wait until all *device_ids* have appeared in the table (any state).

        Returns True if all appeared within *timeout_s* seconds, False otherwise.
        """
        deadline = time.monotonic() + max(0.0, timeout_s)
        need = set(device_ids)
        if not need:
            return True

        with self._lock:
            have = {did for did in self._table if did in need}
            if not need - have:
                # All already present before we even wait.
                return True

        while self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            with self._lock:
                have = {did for did in self._table if did in need}
                if not need - have:
                    return True
                # Wait with short timeout so we can check _running.
                self._cond.wait(timeout=min(remaining, 5.0))
        return False

    # ── ASCII table ────────────────────────────────────────────────────

    def print_table(self, *, file=sys.stdout) -> None:
        """Print an ASCII table of device status to *file* (default stdout).

        Columns: device_id | state | from→to | correlation_id[:8] | updated_at
        Sorted by device_id. ANSI colour applied when file is a TTY.
        """
        with self._lock:
            entries = list(self._table.values())

        # Sort by device_id.
        entries.sort(key=lambda e: e.device_id)

        # Build rows.
        rows: list[list[str]] = []
        for e in entries:
            from_v = e.from_version or ""
            to_v = e.to_version or ""
            corr = (e.correlation_id or "")[:8]
            updated = e.updated_at or ""
            state_col = _coloured_state(e.state, file)
            rows.append([
                e.device_id,
                state_col,
                f"{from_v}→{to_v}",
                corr,
                updated,
            ])

        # Determine column widths.
        if not rows:
            widths = [12, 12, 12, 12, 24]
        else:
            widths = [max(len(r[i]) for r in rows) for i in range(5)]

        def fmt_row(row: list[str]) -> str:
            return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

        sep = "-+-".join("-" * w for w in widths)

        # Header (uncoloured).
        header = fmt_row(["device_id", "state", "from→to", "corr_id", "updated_at"])
        file.write(header + "\n")
        file.write(sep + "\n")
        for row in rows:
            file.write(fmt_row(row) + "\n")

    # ── __main__ hook ──────────────────────────────────────────────────

    @staticmethod
    def _build_arg_parser() -> argparse.ArgumentParser:
        p = argparse.ArgumentParser(description="Live fleet status view")
        p.add_argument("--broker", default="127.0.0.1")
        p.add_argument("--port", type=int, default=1883)
        p.add_argument("--devices", default="", help="comma-separated device_ids to filter; empty=auto-discover")
        p.add_argument("--once", action="store_true", help="print snapshot once and exit (useful for scripting)")
        p.add_argument("--json", action="store_true", help="output JSON (once) instead of ASCII table")
        p.add_argument("--interval", type=float, default=1.0, help="refresh interval in seconds (watch mode)")
        return p

    def _run_cli(self, args: argparse.Namespace) -> None:
        """Execute the CLI behaviour described in the spec."""
        device_ids: Optional[List[str]] = (
            [d.strip() for d in args.devices.split(",") if d.strip()] if args.devices else None
        )
        with FleetStatusMonitor(args.broker, args.port, device_ids) as mon:
            time.sleep(1.5)  # let retained messages arrive

            if args.once or args.json:
                snap = mon.snapshot()
                if args.json:
                    import dataclasses  # noqa: PLC0415 – stdlib, imported inside per spec
                    print(json.dumps({k: asdict(v) for k, v in snap.items()}, indent=2))
                else:
                    mon.print_table()
            else:
                # Watch mode.
                stop = threading.Event()
                signal.signal(signal.SIGINT, lambda *_: stop.set())
                signal.signal(signal.SIGTERM, lambda *_: stop.set())

                while not stop.is_set():
                    print("\033[2J\033[H", end="")  # clear screen
                    mon.print_table()
                    stop.wait(args.interval)


# ── __main__ ───────────────────────────────────────────────────────────

def main_cli() -> None:
    """Entry point for `python3 -m fleet.status` or `python3 fleet/status.py`."""
    args = FleetStatusMonitor._build_arg_parser().parse_args()
    mon = FleetStatusMonitor(args.broker, args.port, args.devices or None)
    mon._run_cli(args)


if __name__ == "__main__":
    main_cli()