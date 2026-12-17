"""Entry point for the edge fleet device agent (stage 2.4).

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
  EDGE_FLEET_EXECUTOR         executor: simulated|apt (default: simulated).
                              simulated = no real install (dev/test). apt = REAL apt install/rollback
                              and requires provisioned apt source/key + privilege setup (see unit/docs).
  EDGE_FLEET_HEALTH_CMD       optional shell command run after verify (and after rollback) in apt mode
  EDGE_FLEET_HEALTH_TIMEOUT_S health command timeout seconds (default: 30)
  EDGE_FLEET_REPO_KEY_PATH    path to repo signing public key (required for apt mode when repository_url is used)
  EDGE_FLEET_BUNDLE_DIR       directory containing offline bundle + MANIFEST.sha256 (apt mode, offline_bundle source)
  EDGE_FLEET_SIM_DELAY_S      simulated executor per-phase delay seconds (default: 0, simulated mode only)
  EDGE_FLEET_SIM_FAIL_AT      simulated failure phase: download|install|verify or empty (simulated mode only)
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from agent.core import AgentConfig, AgentCore, SimulatedExecutor
from agent.mqtt_transport import MqttTransport
from agent.real_executor import AptExecutor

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
    executor_name = (_env("EDGE_FLEET_EXECUTOR", "simulated").strip() or "simulated").lower()
    health_cmd = _optional_env("EDGE_FLEET_HEALTH_CMD")
    health_timeout_s = _float_env("EDGE_FLEET_HEALTH_TIMEOUT_S", 30.0)
    repo_key_path = _optional_env("EDGE_FLEET_REPO_KEY_PATH")
    bundle_dir = _optional_env("EDGE_FLEET_BUNDLE_DIR")

    if executor_name not in ("simulated", "apt"):
        print(
            f"error: EDGE_FLEET_EXECUTOR must be 'simulated' or 'apt', got {executor_name!r}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    production_flag_path = Path(production_flag_raw) if production_flag_raw else None

    log.info(
        "starting edge-fleet-agent device_id=%s mqtt_host=%s mqtt_port=%s state_path=%s "
        "production_flag=%s min_free_bytes=%s executor=%s health_cmd=%s health_timeout_s=%s "
        "repo_key_path=%s bundle_dir=%s sim_delay_s=%s sim_fail_at=%s",
        device_id,
        mqtt_host,
        mqtt_port,
        state_path,
        production_flag_path,
        min_free_bytes,
        executor_name,
        bool(health_cmd),
        health_timeout_s,
        repo_key_path,
        bundle_dir,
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

    if executor_name == "apt":
        executor = AptExecutor(
            health_command=health_cmd,
            health_timeout_s=health_timeout_s,
            repo_key_path=repo_key_path,
            bundle_dir=bundle_dir,
            apt_suites=_env("EDGE_FLEET_APT_SUITES", "bookworm").strip() or "bookworm",
        )
    else:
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
