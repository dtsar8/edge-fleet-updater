#!/usr/bin/env bash
# Staged rollout tests (stage 2.5): throwaway Mosquitto container on port
# 1884, run tests/test_fleet_rollout.py in a python container, clean up.
# Pattern: same as scripts/test-agent-mqtt.sh (docker run, no docker compose).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NET="edge-fleet-rollout-net"
BROKER="edge-fleet-rollout-broker"
TEST_TIMEOUT=120
TMP_CONF=""

cleanup() {
  docker rm -f "$BROKER" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  if [ -n "$TMP_CONF" ]; then
    rm -f "$TMP_CONF"
  fi
}
trap cleanup EXIT

docker network create "$NET" >/dev/null

# tests/mosquitto.conf binds 1883; this conf binds 1884 (the test's default).
TMP_CONF="$(mktemp)"
printf 'listener 1884\nallow_anonymous true\n' >"$TMP_CONF"

docker run -d --name "$BROKER" --network "$NET" --network-alias broker \
  -p 1884:1884 \
  -v "$TMP_CONF:/mosquitto/config/mosquitto.conf:ro" \
  eclipse-mosquitto:2 >/dev/null

# Wait until the broker answers on the docker network.
BROKER_READY=0
for _ in $(seq 1 30); do
  if docker run --rm --network "$NET" python:3.12-slim python3 -c \
    "import socket; socket.create_connection(('broker', 1884), timeout=2)" 2>/dev/null; then
    BROKER_READY=1
    break
  fi
  sleep 1
done
if [ "$BROKER_READY" -ne 1 ]; then
  echo "test-fleet-rollout: Mosquitto broker did not start on port 1884" >&2
  exit 1
fi

# Run the rollout tests in a python container. The test connects to the
# broker via EDGE_FLEET_MQTT_HOST=broker, EDGE_FLEET_MQTT_PORT=1884.
# Timeout guard: kill the test container and fail if it takes > 120s.
if ! timeout --signal=TERM "$TEST_TIMEOUT" \
  docker run --rm --network "$NET" -v "$ROOT:/repo" -w /repo \
  -e EDGE_FLEET_MQTT_HOST=broker \
  -e EDGE_FLEET_MQTT_PORT=1884 \
  python:3.12-slim bash -c "pip install -q jsonschema paho-mqtt && python3 -m unittest tests.test_fleet_rollout -v"; then
  echo "test-fleet-rollout: tests failed or exceeded ${TEST_TIMEOUT}s" >&2
  exit 1
fi
