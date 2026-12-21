"""Staged fleet rollout controller.

Publishes MQTT update-command payloads to device batches (canary -> wave -> full),
subscribes to result topics, tracks outcomes, and stops the next wave if the
error rate exceeds a configured threshold.

Topics (ADR-0001 / agent/core.py conventions):
- Command publish:  fleet/v1/{device_id}/cmd/update   (QoS 1)
- Result subscribe: fleet/v1/{device_id}/result        (QoS 1, wildcard fleet/v1/+/result)
"""
from __future__ import annotations

import enum
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    """Format a tz-aware UTC datetime as ISO-8601 with Z suffix."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RolloutOutcome(enum.Enum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"
    TIMEOUT = "timeout"


# Result schema (docs/contracts/schemas/result.schema.json) uses "succeeded";
# the rollout controller reports "done" internally. Map both defensively.
_OUTCOME_MAP = {
    "succeeded": RolloutOutcome.DONE,
    "done": RolloutOutcome.DONE,
    "failed": RolloutOutcome.FAILED,
    "rolled_back": RolloutOutcome.ROLLED_BACK,
    "rejected": RolloutOutcome.FAILED,
    "timeout": RolloutOutcome.TIMEOUT,
}


@dataclass
class RolloutConfig:
    package: str  # e.g. "edge-fleet-demo-pkg"
    version: str  # target version
    architecture: str = "all"
    source: dict = field(default_factory=lambda: {"type": "apt"})
    deadline_at: str = ""  # ISO8601; auto-filled to now+1h if empty
    waves: list[float] = field(default_factory=lambda: [0.05, 0.25, 1.0])  # fractions of total fleet
    error_threshold: float = 0.20  # stop next wave if failures/total > this
    wave_pause_s: float = 5.0  # wait between waves
    result_timeout_s: float = 120.0  # per-wave timeout waiting for all results


@dataclass
class DeviceResult:
    device_id: str
    outcome: RolloutOutcome
    error_code: str | None = None
    correlation_id: str | None = None


@dataclass
class WaveReport:
    wave_index: int
    device_ids: list[str]
    results: list[DeviceResult]
    error_rate: float
    stopped_next_wave: bool  # whether this wave's error rate triggered stop


@dataclass
class RolloutReport:
    config: RolloutConfig
    total_devices: int
    waves: list[WaveReport]
    stopped_early: bool
    summary: dict[str, int]  # {"done":N, "failed":N, "rolled_back":N, "timeout":N, "pending":N}

    def print_table(self) -> None:
        """ASCII table: device_id | wave | outcome | error_code | correlation_id."""
        headers = ["device_id", "wave", "outcome", "error_code", "correlation_id"]
        rows: list[list[str]] = []
        for wave in self.waves:
            for r in wave.results:
                rows.append([
                    r.device_id,
                    str(wave.wave_index),
                    r.outcome.value,
                    r.error_code or "",
                    r.correlation_id or "",
                ])

        widths = [len(h) for h in headers]
        for row in rows:
            for i, cell in enumerate(row):
                widths[i] = max(widths[i], len(cell))

        def fmt_row(row: list[str]) -> str:
            return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

        sep = "-+-".join("-" * w for w in widths)
        print(fmt_row(headers))
        print(sep)
        for row in rows:
            print(fmt_row(row))


def _extract_device_id_from_result_topic(topic: str) -> str | None:
    """Extract device_id from 'fleet/v1/{device_id}/result'. Returns None if no match."""
    parts = topic.split("/")
    # Expected: ["fleet", "v1", "<device_id>", "result"]
    if len(parts) == 4 and parts[0] == "fleet" and parts[1] == "v1" and parts[3] == "result" and parts[2]:
        return parts[2]
    return None


def _split_waves(device_ids: list[str], fractions: list[float]) -> list[list[str]]:
    """Split device_ids into cumulative-fraction waves.

    For each fraction, compute cumulative target count = ceil(fraction * total),
    clamped to [previous, total], then slice. This guarantees at least 1 device
    per wave when fraction*total > 0 (ceil) and that the final wave reaches total
    when the last fraction is 1.0. Empty waves (no progress) are skipped.
    """
    total = len(device_ids)
    if total == 0:
        return []
    waves: list[list[str]] = []
    prev = 0
    for frac in fractions:
        # Cumulative count on TOTAL fleet size.
        target = int(math.ceil(frac * total))
        if target < prev:
            target = prev
        if target > total:
            target = total
        # Ensure at least 1 device per wave when there are devices remaining.
        if target == prev and prev < total:
            target = prev + 1
        if target > prev:
            waves.append(list(device_ids[prev:target]))
            prev = target
        if prev >= total:
            break
    # If fractions didn't reach the end, put the remainder in a final wave.
    if prev < total:
        waves.append(list(device_ids[prev:]))
    return waves


class RolloutController:
    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        device_ids: list[str],
        config: RolloutConfig,
        *,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.device_ids = list(device_ids)
        self.config = config
        self.username = username
        self.password = password

        # Thread-safety: paho loop_start() delivers callbacks on a background
        # thread. All mutable state touched by on_message and by run() is guarded
        # by self._lock. self._cond is used to wake run() when a wave result arrives.
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._expected: dict[str, str] = {}  # correlation_id -> device_id (current wave)
        self._wave_results: dict[str, DeviceResult] = {}  # device_id -> result (current wave)
        self._connected = threading.Event()
        self._subscribed = threading.Event()  # set when broker confirms the result subscription

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        # paho 2.x passes a ReasonCode; it compares equal to 0 on success.
        if reason_code == 0:
            logger.info("Connected to MQTT broker %s:%s", self.broker_host, self.broker_port)
            self._connected.set()
        else:
            logger.error("MQTT connect failed with reason=%s", reason_code)

    def _on_subscribe(self, client: mqtt.Client, userdata: Any, mid: int, *args: Any) -> None:
        logger.info("Subscription confirmed (mid=%s)", mid)
        self._subscribed.set()

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        topic = getattr(msg, "topic", "")
        device_id = _extract_device_id_from_result_topic(topic)
        if device_id is None:
            return

        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception as e:
            logger.warning("Ignoring malformed result payload on %s: %s", topic, e)
            return

        if not isinstance(payload, dict):
            logger.warning("Ignoring non-object result payload on %s", topic)
            return

        correlation_id = payload.get("correlation_id")
        outcome_raw = payload.get("outcome")
        error_code = payload.get("error_code")

        if not isinstance(correlation_id, str) or not correlation_id:
            logger.warning("Ignoring result without correlation_id on %s", topic)
            return

        outcome = _OUTCOME_MAP.get(str(outcome_raw), RolloutOutcome.FAILED)
        if str(outcome_raw) not in _OUTCOME_MAP:
            logger.warning("Unknown outcome %r for device %s; treating as failed", outcome_raw, device_id)

        with self._lock:
            expected_device = self._expected.get(correlation_id)
            if expected_device is None:
                # Not for the current wave (stale/foreign/duplicate correlation_id).
                return
            if expected_device != device_id:
                logger.warning(
                    "Result device_id mismatch: topic/device=%s payload correlation maps to %s; ignoring",
                    device_id,
                    expected_device,
                )
                return
            if device_id in self._wave_results:
                # Duplicate result for same device in this wave; keep first.
                return
            self._wave_results[device_id] = DeviceResult(
                device_id=device_id,
                outcome=outcome,
                error_code=error_code if isinstance(error_code, str) else None,
                correlation_id=correlation_id,
            )
            logger.info("Result received: device=%s outcome=%s correlation_id=%s", device_id, outcome.value, correlation_id)
            self._cond.notify_all()

    def _build_command(self, device_id: str, correlation_id: str, issued_at: str, deadline_at: str) -> dict:
        """Build update command payload.

        Matches the shape requested by the rollout design. Note: the on-wire schema
        (docs/contracts/schemas/update-command.schema.json) requires schema_version
        as "MAJOR.MINOR" string and a "command":"update" field; we include both for
        schema compatibility while keeping the requested fields.
        """
        return {
            "schema_version": "1.0",
            "command": "update",
            "correlation_id": correlation_id,
            "device_id": device_id,
            "issued_at": issued_at,
            "target": {
                "package": self.config.package,
                "version": self.config.version,
                "architecture": self.config.architecture,
                "source": dict(self.config.source),
                "deadline_at": deadline_at,
            },
        }

    def _publish_command(self, client: mqtt.Client, device_id: str, payload: dict) -> None:
        topic = f"fleet/v1/{device_id}/cmd/update"
        body = json.dumps(payload, separators=(",", ":"), sort_keys=False)
        info = client.publish(topic, payload=body, qos=1, retain=False)
        # Wait for publish to be queued/sent; raises on error in paho.
        info.wait_for_publish(timeout=10)
        logger.info("Published update command to %s correlation_id=%s", topic, payload.get("correlation_id"))

    def _wait_for_wave(self, expected_device_ids: list[str], timeout_s: float) -> dict[str, DeviceResult]:
        """Block until all expected devices reported or timeout elapses. Returns results snapshot."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._lock:
            while True:
                all_done = all(did in self._wave_results for did in expected_device_ids)
                if all_done:
                    return dict(self._wave_results)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return dict(self._wave_results)
                # Wait in small increments so we respect the overall deadline.
                self._cond.wait(timeout=min(remaining, 1.0))

    def run(self) -> RolloutReport:
        """Run staged rollout. Blocking; returns after all waves or early stop."""
        if not self.device_ids:
            return RolloutReport(
                config=self.config,
                total_devices=0,
                waves=[],
                stopped_early=False,
                summary={"done": 0, "failed": 0, "rolled_back": 0, "timeout": 0, "pending": 0},
            )

        deadline_at = self.config.deadline_at
        if not deadline_at:
            deadline_at = _iso_utc(_now_utc() + timedelta(hours=1))

        waves = _split_waves(self.device_ids, self.config.waves)
        logger.info(
            "Rollout plan: %d devices in %d waves (fractions=%s)",
            len(self.device_ids),
            len(waves),
            self.config.waves,
        )
        for i, w in enumerate(waves):
            logger.info("  wave %d: %d devices", i, len(w))

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"rollout-{uuid.uuid4()}", protocol=mqtt.MQTTv311)
        client.on_connect = self._on_connect
        client.on_subscribe = self._on_subscribe
        client.on_message = self._on_message
        if self.username is not None:
            client.username_pw_set(self.username, self.password)

        client.connect(self.broker_host, self.broker_port, keepalive=60)
        client.loop_start()
        # Wait briefly for connection so subscribe/publish don't race badly.
        self._connected.wait(timeout=10)

        wave_reports: list[WaveReport] = []
        stopped_early = False
        try:
            client.subscribe("fleet/v1/+/result", qos=1)
            logger.info("Subscribed to fleet/v1/+/result (QoS 1)")
            # Wait for SUBACK before sending commands so no result is missed.
            if not self._subscribed.wait(timeout=10):
                raise RuntimeError("Timed out waiting for subscription confirmation (SUBACK)")

            for wave_index, wave_devices in enumerate(waves):
                if stopped_early:
                    break

                logger.info("Starting wave %d/%d with %d device(s)", wave_index + 1, len(waves), len(wave_devices))
                issued_at = _iso_utc(_now_utc())

                # Prepare per-device correlation IDs and reset wave state.
                wave_corr: dict[str, str] = {}
                for device_id in wave_devices:
                    wave_corr[str(uuid.uuid4())] = device_id

                with self._lock:
                    self._expected = dict(wave_corr)
                    self._wave_results = {}

                # Publish commands for this wave.
                for correlation_id, device_id in wave_corr.items():
                    payload = self._build_command(device_id, correlation_id, issued_at, deadline_at)
                    try:
                        self._publish_command(client, device_id, payload)
                    except Exception as e:
                        # Publish failure: record as failed immediately for this device.
                        logger.error("Failed to publish command to %s: %s", device_id, e)
                        with self._lock:
                            self._wave_results[device_id] = DeviceResult(
                                device_id=device_id,
                                outcome=RolloutOutcome.FAILED,
                                error_code="PUBLISH_FAILED",
                                correlation_id=correlation_id,
                            )
                            self._cond.notify_all()

                # Collect results for the wave.
                collected = self._wait_for_wave(wave_devices, self.config.result_timeout_s)

                # Build per-device results, marking missing as TIMEOUT.
                results: list[DeviceResult] = []
                # Keep stable order matching wave_devices.
                corr_by_device = {did: cid for cid, did in wave_corr.items()}
                for device_id in wave_devices:
                    r = collected.get(device_id)
                    if r is None:
                        r = DeviceResult(
                            device_id=device_id,
                            outcome=RolloutOutcome.TIMEOUT,
                            error_code="TIMEOUT",
                            correlation_id=corr_by_device.get(device_id),
                        )
                    results.append(r)

                failures = sum(
                    1 for r in results
                    if r.outcome in (RolloutOutcome.FAILED, RolloutOutcome.ROLLED_BACK, RolloutOutcome.TIMEOUT)
                )
                error_rate = (failures / len(wave_devices)) if wave_devices else 0.0
                has_more_waves = wave_index < (len(waves) - 1)
                stop_next = error_rate > self.config.error_threshold and has_more_waves
                if stop_next:
                    stopped_early = True
                    logger.warning(
                        "Wave %d error rate %.2f%% exceeds threshold %.2f%%; stopping rollout",
                        wave_index,
                        error_rate * 100,
                        self.config.error_threshold * 100,
                    )

                wave_reports.append(
                    WaveReport(
                        wave_index=wave_index,
                        device_ids=list(wave_devices),
                        results=results,
                        error_rate=error_rate,
                        stopped_next_wave=stop_next,
                    )
                )

                # Pause between waves (but not after last or if stopped early).
                if has_more_waves and not stopped_early and self.config.wave_pause_s > 0:
                    logger.info("Pausing %.1fs before next wave", self.config.wave_pause_s)
                    time.sleep(self.config.wave_pause_s)

        finally:
            try:
                client.loop_stop()
            except Exception:
                pass
            try:
                client.disconnect()
            except Exception:
                pass

        # Devices in waves never executed (due to early stop) are reported as pending.
        executed_devices = {did for wr in wave_reports for did in wr.device_ids}
        pending_devices = [did for did in self.device_ids if did not in executed_devices]
        if pending_devices:
            # Represent pending devices as a synthetic final wave report for visibility.
            wave_reports.append(
                WaveReport(
                    wave_index=len(wave_reports),
                    device_ids=pending_devices,
                    results=[
                        DeviceResult(device_id=did, outcome=RolloutOutcome.PENDING)
                        for did in pending_devices
                    ],
                    error_rate=0.0,
                    stopped_next_wave=False,
                )
            )

        summary = {"done": 0, "failed": 0, "rolled_back": 0, "timeout": 0, "pending": 0}
        for wr in wave_reports:
            for r in wr.results:
                summary[r.outcome.value] = summary.get(r.outcome.value, 0) + 1

        return RolloutReport(
            config=self.config,
            total_devices=len(self.device_ids),
            waves=wave_reports,
            stopped_early=stopped_early,
            summary=summary,
        )


def _parse_devices_arg(devices_arg: str) -> list[str]:
    """Parse --devices: 'edge-sim-01,edge-sim-02' or 'edge-sim-01..20'."""
    if ".." in devices_arg:
        a, b = devices_arg.split("..", 1)
        prefix_a = "".join(c for c in a if not c.isdigit())
        prefix_b = "".join(c for c in b if not c.isdigit())
        # Use the non-digit prefix from the left side; right side may be just a number.
        prefix = prefix_a
        digits_a = "".join(c for c in a if c.isdigit())
        digits_b = "".join(c for c in b if c.isdigit())
        if not digits_a or not digits_b:
            raise ValueError(f"Invalid device range: {devices_arg!r}")
        start, end = int(digits_a), int(digits_b)
        width = max(len(digits_a), 2)
        # If right side included a prefix and it differs, still honor numeric range.
        if prefix_b and prefix_b != prefix_a:
            # e.g. edge-sim-01..edge-sim-20
            prefix = prefix_a or prefix_b
        if end < start:
            raise ValueError(f"Invalid device range (end < start): {devices_arg!r}")
        return [f"{prefix}{i:0{width}d}" for i in range(start, end + 1)]
    return [d.strip() for d in devices_arg.split(",") if d.strip()]


if __name__ == "__main__":
    import argparse
    import logging as _logging

    _logging.basicConfig(level=_logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Staged fleet rollout operator CLI")
    p.add_argument("--broker", default="127.0.0.1")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--devices", required=True, help="comma-separated device_ids or edge-sim-01..20")
    p.add_argument("--package", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--waves", default="0.05,0.25,1.0", help="comma-separated wave fractions")
    p.add_argument("--error-threshold", type=float, default=0.20)
    p.add_argument("--wave-pause", type=float, default=5.0)
    p.add_argument("--result-timeout", type=float, default=120.0)
    p.add_argument("--source-type", default="apt")
    p.add_argument("--repository-url", default=None, help="APT repository URL (required by the update-command schema for apt)")
    args = p.parse_args()

    device_ids = _parse_devices_arg(args.devices)
    cfg = RolloutConfig(
        package=args.package,
        version=args.version,
        source={"type": args.source_type, **({"repository_url": args.repository_url} if args.repository_url else {})},
        waves=[float(w) for w in args.waves.split(",")],
        error_threshold=args.error_threshold,
        wave_pause_s=args.wave_pause,
        result_timeout_s=args.result_timeout,
    )
    report = RolloutController(args.broker, args.port, device_ids, cfg).run()
    report.print_table()
    print(f"\nSummary: {report.summary}")
    if report.stopped_early:
        print("WARNING: rollout stopped early due to error threshold")
        raise SystemExit(1)
