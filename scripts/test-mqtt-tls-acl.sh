#!/usr/bin/env bash
# MQTT TLS + per-device ACL test (roadmap stage 2.6): generate a throwaway
# CA/server/client certificates, start Mosquitto with mutual TLS and ACLs on
# a private network, run tests/test_mqtt_tls_acl.py, always clean up.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NET="edge-fleet-tls-net"
BROKER="edge-fleet-tls-broker"
CERT_DIR="$(mktemp -d /tmp/edge-fleet-tls-XXXXXX)"
TEST_TIMEOUT=120

cleanup() {
  docker rm -f "$BROKER" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$CERT_DIR"
}
trap cleanup EXIT

# Test-only PKI: fresh CA and keys on every run, never committed.
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "$CERT_DIR/ca.key" -out "$CERT_DIR/ca.crt" \
  -subj "/CN=edge-fleet-test-ca" >/dev/null 2>&1

openssl req -newkey rsa:2048 -nodes \
  -keyout "$CERT_DIR/server.key" -out "$CERT_DIR/server.csr" \
  -subj "/CN=broker" >/dev/null 2>&1
printf 'subjectAltName=DNS:broker\nextendedKeyUsage=serverAuth\n' >"$CERT_DIR/server.ext"
openssl x509 -req -in "$CERT_DIR/server.csr" \
  -CA "$CERT_DIR/ca.crt" -CAkey "$CERT_DIR/ca.key" -CAcreateserial \
  -out "$CERT_DIR/server.crt" -days 1 -extfile "$CERT_DIR/server.ext" >/dev/null 2>&1

for name in edge-sim-01 edge-sim-02 monitor; do
  openssl req -newkey rsa:2048 -nodes \
    -keyout "$CERT_DIR/$name.key" -out "$CERT_DIR/$name.csr" \
    -subj "/CN=$name" >/dev/null 2>&1
  printf 'extendedKeyUsage=clientAuth\n' >"$CERT_DIR/$name.ext"
  openssl x509 -req -in "$CERT_DIR/$name.csr" \
    -CA "$CERT_DIR/ca.crt" -CAkey "$CERT_DIR/ca.key" -CAcreateserial \
    -out "$CERT_DIR/$name.crt" -days 1 -extfile "$CERT_DIR/$name.ext" >/dev/null 2>&1
done

# Mosquitto reads certs as its own user; test keys are world-readable here
# because they exist only for the duration of this script.
chmod -R a+rX "$CERT_DIR"

cat >"$CERT_DIR/mosquitto.conf" <<'CONF'
listener 8883 0.0.0.0
cafile /mosquitto/config/ca.crt
certfile /mosquitto/config/server.crt
keyfile /mosquitto/config/server.key
require_certificate true
use_identity_as_username true
allow_anonymous false
acl_file /mosquitto/config/acl
CONF

cat >"$CERT_DIR/acl" <<'ACL'
user edge-sim-01
topic read fleet/v1/edge-sim-01/cmd/#
topic write fleet/v1/edge-sim-01/status
topic write fleet/v1/edge-sim-01/result

user edge-sim-02
topic read fleet/v1/edge-sim-02/cmd/#
topic write fleet/v1/edge-sim-02/status
topic write fleet/v1/edge-sim-02/result

user monitor
topic read fleet/v1/#
topic write fleet/v1/#
ACL

docker network create "$NET" >/dev/null
docker run -d --name "$BROKER" --network "$NET" --network-alias broker \
  -p 8883:8883 \
  -v "$CERT_DIR:/mosquitto/config:ro" \
  eclipse-mosquitto:2 >/dev/null

for _ in $(seq 1 30); do
  if docker run --rm --network "$NET" python:3.12-slim python3 -c \
    "import socket; socket.create_connection(('broker', 8883), timeout=2)" 2>/dev/null; then
    break
  fi
  sleep 1
done

if ! timeout --signal=TERM "$TEST_TIMEOUT" \
  docker run --rm --network "$NET" -v "$ROOT:/repo:ro" \
  -v "$CERT_DIR:/certs:ro" -w /repo \
  -e EDGE_FLEET_TLS_HOST=broker \
  -e EDGE_FLEET_TLS_PORT=8883 \
  -e EDGE_FLEET_TLS_CERTS=/certs \
  python:3.12-slim bash -c "pip install -q paho-mqtt && python3 -m unittest tests.test_mqtt_tls_acl -v"; then
  echo "test-mqtt-tls-acl: TLS/ACL tests failed or exceeded ${TEST_TIMEOUT}s" >&2
  exit 1
fi
