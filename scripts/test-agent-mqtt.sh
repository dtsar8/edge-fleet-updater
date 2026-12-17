#!/usr/bin/env bash
# MQTT integration smoke (stage 2.3): start a throwaway Mosquitto broker on a
# private docker network, run tests/mqtt_integration.py (real agent transport
# + core, in-process) against it, always clean up. See Makefile test-agent-mqtt.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NET="edge-fleet-test-net"
BROKER="edge-fleet-test-broker"

cleanup() {
  docker rm -f "$BROKER" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create "$NET" >/dev/null
docker run -d --name "$BROKER" --network "$NET" --network-alias broker \
  -v "$ROOT/tests/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
  eclipse-mosquitto:2 >/dev/null

# Wait until the broker answers on the docker network.
for _ in $(seq 1 30); do
  docker run --rm --network "$NET" python:3.12-slim python3 -c \
    "import socket,sys; socket.create_connection(('broker',1883),timeout=2)" 2>/dev/null && break
  sleep 1
done

docker run --rm --network "$NET" -v "$ROOT:/repo" -w /repo \
  -e EDGE_FLEET_MQTT_HOST=broker \
  python:3.12-slim bash -c "pip install -q jsonschema paho-mqtt && python3 tests/mqtt_integration.py"
