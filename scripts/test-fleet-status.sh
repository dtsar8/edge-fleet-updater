#!/usr/bin/env bash
# Fleet status monitor tests (stage 2.6): throwaway Mosquitto container on
# port 1885 (distinct from rollout tests' 1884), Python container, clean up.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NET="edge-fleet-status-net"
BROKER="edge-fleet-status-broker"
TEST_TIMEOUT=120
TMP_CONF=""

cleanup() {
  docker rm -f "$BROKER" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  [ -n "$TMP_CONF" ] && rm -f "$TMP_CONF" || true
}
trap cleanup EXIT

docker network create "$NET" >/dev/null

TMP_CONF="$(mktemp)"
printf 'listener 1885\nallow_anonymous true\n' >"$TMP_CONF"

docker run -d --name "$BROKER" --network "$NET" --network-alias broker \
  -p 1885:1885 \
  -v "$TMP_CONF:/mosquitto/config/mosquitto.conf:ro" \
  eclipse-mosquitto:2 >/dev/null

BROKER_READY=0
for _ in $(seq 1 30); do
  if docker run --rm --network "$NET" python:3.12-slim python3 -c \
    "import socket; socket.create_connection(('broker', 1885), timeout=2)" 2>/dev/null; then
    BROKER_READY=1
    break
  fi
  sleep 1
done
if [ "$BROKER_READY" -ne 1 ]; then
  echo "test-fleet-status: Mosquitto broker did not start on port 1885" >&2
  exit 1
fi

if ! timeout --signal=TERM "$TEST_TIMEOUT" \
  docker run --rm --network "$NET" -v "$ROOT:/repo" -w /repo \
  -e EDGE_FLEET_STATUS_MQTT_HOST=broker \
  -e EDGE_FLEET_STATUS_MQTT_PORT=1885 \
  python:3.12-slim bash -c "pip install -q jsonschema paho-mqtt && python3 -m unittest tests.test_fleet_status -v"; then
  echo "test-fleet-status: tests failed or exceeded ${TEST_TIMEOUT}s" >&2
  exit 1
fi
