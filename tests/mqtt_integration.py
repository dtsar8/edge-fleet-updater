#!/usr/bin/env python3
"""MQTT smoke test for the stage-2.3 agent against a real broker.

Runs the real MqttTransport + AgentCore in a thread, then acts as the
fleet operator with a second paho client: subscribes to status/result,
publishes a valid update command, and asserts the birth (Idle) status,
the Accepted..Done status progression, and the terminal succeeded result
— plus that the final Done status arrives RETAINED (a fresh subscriber
receiving it immediately is the retained-delivery proof).

Env: EDGE_FLEET_MQTT_HOST (required), EDGE_FLEET_MQTT_PORT (default 1883).
Exit 0 = PASS, 1 = FAIL. Run via `make test-agent-mqtt`.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import paho.mqtt.client as mqtt  # noqa: E402

from agent.core import AgentConfig, AgentCore, SimulatedExecutor  # noqa: E402
from agent.mqtt_transport import MqttTransport  # noqa: E402

DEVICE_ID = "edge-sim-01"
HOST = os.environ.get("EDGE_FLEET_MQTT_HOST", "")
PORT = int(os.environ.get("EDGE_FLEET_MQTT_PORT", "1883"))
TIMEOUT = 20.0


def fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


class Recorder:
    def __init__(self):
        self.statuses: list[dict] = []
        self.results: list[dict] = []
        self.retained_states: list[str] = []
        self.lock = threading.Lock()

    def on_status(self, payload: dict, retained: bool) -> None:
        with self.lock:
            self.statuses.append(payload)
            if retained:
                self.retained_states.append(payload.get("state", "?"))

    def on_result(self, payload: dict) -> None:
        with self.lock:
            self.results.append(payload)

    def states(self) -> list[str]:
        with self.lock:
            return [s.get("state", "?") for s in self.statuses]


def wait_for(predicate, what: str, recorder: Recorder) -> None:
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    fail(f"timed out waiting for {what}; statuses={recorder.states()} results={len(recorder.results)}")


def main() -> None:
    if not HOST:
        fail("EDGE_FLEET_MQTT_HOST is required")

    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="edge-fleet-agent-test-"))
    config = AgentConfig(
        device_id=DEVICE_ID,
        state_path=tmp / "agent-state.json",
        schemas_dir=ROOT / "docs" / "contracts" / "schemas",
        supported_major=1,
        min_free_bytes=1,
        production_flag_path=None,
    )
    transport = MqttTransport(host=HOST, port=PORT, device_id=DEVICE_ID)
    core = AgentCore(
        config,
        publisher=transport,
        executor=SimulatedExecutor(delay_s=0.0),
        installed_version_provider=lambda pkg: "1.3.0",
        disk_free_bytes_provider=lambda path: 1 << 30,
    )
    agent_thread = threading.Thread(
        target=transport.connect_and_run, args=(core,), daemon=True, name="agent-transport"
    )
    agent_thread.start()

    recorder = Recorder()
    operator = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    operator.on_message = lambda c, u, m: _on_message(recorder, m)  # noqa: E731
    operator.connect(HOST, PORT, keepalive=30)
    operator.loop_start()
    operator.subscribe(f"fleet/v1/{DEVICE_ID}/status", qos=1)
    operator.subscribe(f"fleet/v1/{DEVICE_ID}/result", qos=1)

    wait_for(lambda: "Idle" in recorder.states(), "birth Idle status", recorder)
    print("birth Idle status received: confirmed")

    cmd = json.loads((ROOT / "docs" / "contracts" / "examples" / "update-command.valid.json").read_text())
    # The example's deadline_at is a fixed date; a past deadline is correctly rejected by the agent.
    # Move it one hour ahead so the smoke test does not expire with the calendar.
    from datetime import datetime, timedelta, timezone
    cmd["target"]["deadline_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    operator.publish(
        f"fleet/v1/{DEVICE_ID}/cmd/update", json.dumps(cmd), qos=1, retain=False
    ).wait_for_publish(timeout=5)

    wait_for(lambda: len(recorder.results) >= 1, "terminal result", recorder)
    states = recorder.states()
    print(f"status progression: {states}")
    for expected in ("Accepted", "Downloading", "Installing", "Verifying", "Done"):
        if expected not in states:
            fail(f"status progression missing {expected}: {states}")
    result = recorder.results[0]
    if result.get("outcome") != "succeeded" or result.get("correlation_id") != cmd["correlation_id"]:
        fail(f"unexpected result: {result}")
    print("command -> Done + succeeded result over real MQTT: confirmed")

    # Retained proof: a brand-new subscriber must immediately get Done.
    fresh = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    retained_got: list[str] = []
    fresh.on_message = lambda c, u, m: retained_got.append(m.payload.decode())  # noqa: E731
    fresh.connect(HOST, PORT, keepalive=30)
    fresh.loop_start()
    fresh.subscribe(f"fleet/v1/{DEVICE_ID}/status", qos=1)
    deadline = time.time() + 10
    while time.time() < deadline and not retained_got:
        time.sleep(0.1)
    fresh.loop_stop()
    fresh.disconnect()
    if not retained_got:
        fail("no retained status delivered to a fresh subscriber")
    retained_payload = json.loads(retained_got[0])
    if retained_payload.get("state") != "Done":
        fail(f"retained status is not Done: {retained_payload.get('state')}")
    print("retained Done status delivered to fresh subscriber: confirmed")

    operator.loop_stop()
    operator.disconnect()
    print("PASS mqtt integration")


def _on_message(recorder: Recorder, message) -> None:
    try:
        payload = json.loads(message.payload.decode())
    except Exception:
        return
    if message.topic.endswith("/status"):
        recorder.on_status(payload, retained=bool(getattr(message, "retain", 0)))
    elif message.topic.endswith("/result"):
        recorder.on_result(payload)


if __name__ == "__main__":
    main()
