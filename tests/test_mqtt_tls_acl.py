"""MQTT TLS + per-device ACL tests (roadmap stage 2.6).

Requires the throwaway Mosquitto from scripts/test-mqtt-tls-acl.sh:
TLS on port 8883, `require_certificate true`,
`use_identity_as_username true`, and an ACL granting each device read
access to its own cmd topic and write access to its own status/result
topics only. Certificates are generated fresh by the script; none are
committed to the repository.

Env: EDGE_FLEET_TLS_HOST (default 127.0.0.1), EDGE_FLEET_TLS_PORT
(default 8883), EDGE_FLEET_TLS_CERTS (path to the generated cert dir).
"""
import os
import ssl
import sys
import threading
import time
import unittest
from pathlib import Path

import paho.mqtt.client as mqtt

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HOST = os.environ.get("EDGE_FLEET_TLS_HOST", "127.0.0.1")
PORT = int(os.environ.get("EDGE_FLEET_TLS_PORT", "8883"))
CERTS = Path(os.environ.get("EDGE_FLEET_TLS_CERTS", "/tmp/edge-fleet-tls-certs"))


class TlsClient:
    """Small paho wrapper capturing connect/SUBACK/messages with events."""

    def __init__(self, client_id: str, cert_name: str | None = None) -> None:
        self.client_id = client_id
        self.connected = threading.Event()
        self.rc: int | None = None
        self.subacks: list[int] = []
        self.messages: list[tuple[str, bytes]] = []
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv311)
        self._client.on_connect = self._on_connect
        self._client.on_subscribe = self._on_subscribe
        self._client.on_message = self._on_message
        self._client.tls_set(
            ca_certs=str(CERTS / "ca.crt"),
            certfile=str(CERTS / f"{cert_name}.crt") if cert_name else None,
            keyfile=str(CERTS / f"{cert_name}.key") if cert_name else None,
            cert_reqs=ssl.CERT_REQUIRED,
        )

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        self.rc = 0 if rc == 0 else 1
        if self.rc == 0:
            self.connected.set()

    def _on_subscribe(self, client, userdata, mid, granted_qos, properties=None):
        self.subacks.extend(int(getattr(q, "value", q)) for q in granted_qos)

    def _on_message(self, client, userdata, msg):
        self.messages.append((msg.topic, msg.payload))

    def start(self, timeout: float = 5.0) -> bool:
        try:
            self._client.connect(HOST, PORT, keepalive=30)
            self._client.loop_start()
        except Exception:
            try:
                self._client.disconnect()
            except Exception:
                pass
            return False
        return self.connected.wait(timeout)

    def subscribe(self, topic: str, timeout: float = 3.0) -> int | None:
        before = len(self.subacks)
        self._client.subscribe(topic, qos=1)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.subacks) > before:
                return self.subacks[before]
            time.sleep(0.02)
        return None

    def publish(self, topic: str, payload: str) -> None:
        self._client.publish(topic, payload, qos=1)

    def stop(self) -> None:
        self._client.loop_stop()
        try:
            self._client.disconnect()
        except Exception:
            pass


class TestMqttTlsAcl(unittest.TestCase):
    def _client(self, name: str, cert: str | None = None) -> TlsClient:
        c = TlsClient(name, cert if cert is not None else name)
        self.assertTrue(c.start(), f"client {name} did not connect via TLS")
        self.addCleanup(c.stop)
        return c

    @unittest.skipUnless((CERTS / "ca.crt").exists(),
                         "TLS certs not generated (run scripts/test-mqtt-tls-acl.sh)")
    def test_own_topic_read_allowed(self):
        c = self._client("edge-sim-01")
        qos = c.subscribe("fleet/v1/edge-sim-01/cmd/update")
        self.assertEqual(qos, 1, "own cmd topic must be readable")

    @unittest.skipUnless((CERTS / "ca.crt").exists(),
                         "TLS certs not generated (run scripts/test-mqtt-tls-acl.sh)")
    def test_other_topic_read_denied(self):
        # Mosquitto 2 grants the SUBACK but silently filters messages that
        # the ACL forbids (MQTT 3.1.1 behaviour), so verify on delivery.
        c = self._client("edge-sim-01")
        self.assertIsNotNone(c.subscribe("fleet/v1/edge-sim-02/cmd/update"))
        monitor = self._client("monitor")
        monitor.publish("fleet/v1/edge-sim-02/cmd/update", "secret")
        time.sleep(0.5)
        self.assertEqual(c.messages, [],
                         "another device's cmd messages must not be delivered")

    @unittest.skipUnless((CERTS / "ca.crt").exists(),
                         "TLS certs not generated (run scripts/test-mqtt-tls-acl.sh)")
    def test_wrong_identity_cannot_read_other_device(self):
        c = self._client("edge-sim-02")
        self.assertIsNotNone(c.subscribe("fleet/v1/edge-sim-01/cmd/update"))
        monitor = self._client("monitor")
        monitor.publish("fleet/v1/edge-sim-01/cmd/update", "secret")
        time.sleep(0.5)
        self.assertEqual(c.messages, [],
                         "CN edge-sim-02 must not receive edge-sim-01 commands")

    @unittest.skipUnless((CERTS / "ca.crt").exists(),
                         "TLS certs not generated (run scripts/test-mqtt-tls-acl.sh)")
    def test_write_acl_enforced(self):
        monitor = self._client("monitor")
        self.assertEqual(monitor.subscribe("fleet/v1/#"), 1)
        device = self._client("edge-sim-01")
        device.publish("fleet/v1/edge-sim-01/status", "own")
        device.publish("fleet/v1/edge-sim-02/status", "foreign")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            topics = [t for t, _ in monitor.messages]
            if "fleet/v1/edge-sim-01/status" in topics:
                break
            time.sleep(0.05)
        self.assertIn("fleet/v1/edge-sim-01/status", [t for t, _ in monitor.messages])
        self.assertNotIn("fleet/v1/edge-sim-02/status", [t for t, _ in monitor.messages],
                         "device must not be able to publish another device's status")

    @unittest.skipUnless((CERTS / "ca.crt").exists(),
                         "TLS certs not generated (run scripts/test-mqtt-tls-acl.sh)")
    def test_client_without_certificate_rejected(self):
        c = TlsClient("no-cert", cert_name=None)
        self.assertFalse(c.start(timeout=4.0),
                         "broker must reject a client without a certificate")


if __name__ == "__main__":
    unittest.main()
