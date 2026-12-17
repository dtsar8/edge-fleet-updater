"""Entry point for the edge fleet device agent (stage 2.3, simulated executor).

Run from the repo root as:
    python3 -m agent.main

When installed by the package, systemd runs with:
    PYTHONPATH=/usr/lib/edge-fleet-updater
    WorkingDirectory=/usr/lib/edge-fleet-updater
    ExecStart=/usr/bin/python3 -m agent.main

Environment variables (see config/edge-fleet-agent.conf for the shipped template):
  EDGE_FLEET_DEVICE_ID        (required) stable device identifier
  EDGE_FLEET_MQTT_HOST        broker hostname (default: mqtt.example.internal)
  EDGE_FLEET_MQTT_PORT        broker port (default: 1883)
  EDGE_FLEET_MQTT_USERNAME    optional MQTT username (empty = unset)
  EDGE_FLEET_MQTT_PASSWORD    optional MQTT password (empty = unset)
  EDGE_FLEET_STATE_PATH       agent state file (default: /var/lib/edge-fleet-updater/agent-state.json)
  EDGE_FLEET_PRODUCTION_FLAG  production flag path (default: /run/edge-fleet-updater/in-production)
  EDGE_FLEET_MIN_FREE_BYTES   precheck free-bytes floor (default: 52428800)
  EDGE_FLEET_SIM_DELAY_S      simulated executor per-phase delay seconds (default: 0)
  EDGE_FLEET_SIM_FAIL_AT      simulated failure phase: download|install|verify or empty
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from agent.core import AgentConfig, AgentCore, SimulatedExecutor
from agent.mqtt_transport import MqttTransport

log = logging.getLogger("edge-fleet-agent")


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    return value


def _require_env(name: str) -> str:
    value = _env(name).strip()
    if not value:
        print(f"error: {name} is required and must be non-empty", file=sys.stderr)
        raise SystemExit(2)
    return value


def _optional_env(name: str) -> str | None:
    value = _env(name).strip()
    return value or None


def _int_env(name: str, default: int) -> int:
    raw = _env(name).strip()
    if not raw:
        return default
    try:
        return int(raw, 10)
    except ValueError as exc:
        print(f"error: {name} must be an integer: {raw!r}", file=sys.stderr)
        raise SystemExit(2) from exc


def _float_env(name: str, default: float) -> float:
    raw = _env(name).strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        print(f"error: {name} must be a number: {raw!r}", file=sys.stderr)
        raise SystemExit(2) from exc


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    device_id = _require_env("EDGE_FLEET_DEVICE_ID")
    mqtt_host = _env("EDGE_FLEET_MQTT_HOST", "mqtt.example.internal").strip() or "mqtt.example.internal"
    mqtt_port = _int_env("EDGE_FLEET_MQTT_PORT", 1883)
    mqtt_username = _optional_env("EDGE_FLEET_MQTT_USERNAME")
    mqtt_password = _optional_env("EDGE_FLEET_MQTT_PASSWORD")
    state_path = _env("EDGE_FLEET_STATE_PATH", "/var/lib/edge-fleet-updater/agent-state.json").strip() or "/var/lib/edge-fleet-updater/agent-state.json"
    production_flag_raw = _env("EDGE_FLEET_PRODUCTION_FLAG", "/run/edge-fleet-updater/in-production").strip()
    min_free_bytes = _int_env("EDGE_FLEET_MIN_FREE_BYTES", 52_428_800)
    sim_delay_s = _float_env("EDGE_FLEET_SIM_DELAY_S", 0.0)
    sim_fail_at = _optional_env("EDGE_FLEET_SIM_FAIL_AT")

    production_flag_path = Path(production_flag_raw) if production_flag_raw else None

    log.info(
        "starting edge-fleet-agent device_id=%s mqtt_host=%s mqtt_port=%s state_path=%s "
        "production_flag=%s min_free_bytes=%s sim_delay_s=%s sim_fail_at=%s",
        device_id,
        mqtt_host,
        mqtt_port,
        state_path,
        production_flag_path,
        min_free_bytes,
        sim_delay_s,
        sim_fail_at,
    )

    config = AgentConfig(
        device_id=device_id,
        state_path=Path(state_path),
        supported_major=1,
        min_free_bytes=min_free_bytes,
        production_flag_path=production_flag_path,
    )

    executor = SimulatedExecutor(delay_s=sim_delay_s, fail_at=sim_fail_at or None)
    transport = MqttTransport(
        host=mqtt_host,
        port=mqtt_port,
        device_id=device_id,
        username=mqtt_username,
        password=mqtt_password,
        keepalive=60,
    )
    core = AgentCore(
        config,
        publisher=transport,
        executor=executor,
    )

    transport.connect_and_run(core)


if __name__ == "__main__":
    main()
