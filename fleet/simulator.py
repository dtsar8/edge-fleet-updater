"""Fleet simulator for staged rollout demo (stage 2.5).

Spawns N in-process virtual devices sharing one real Mosquitto broker.
Each device wraps an AgentCore + MqttTransport + SimulatedExecutor.
Stdlib + agent package + paho-mqtt only (no asyncio, no docker SDK).
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
import tempfile
import time
from pathlib import Path

import paho.mqtt.client as mqtt

from agent.core import AgentConfig, AgentCore, SimulatedExecutor
from agent.mqtt_transport import MqttTransport

log = logging.getLogger(__name__)

DEVICE_ID_PREFIX = "edge-sim"


class VirtualDevice:
    """Wraps one AgentCore + MqttTransport + SimulatedExecutor per device.

    Each device gets a unique ``device_id = edge-sim-{n:02d}`` (zero-padded).
    State lives under a tmp-dir per device.  Executor ``fail_at`` and ``delay_s``
    are configurable per device.
    """

    def __init__(
        self,
        *,
        device_index: int,
        broker_host: str,
        broker_port: int,
        tmpdir: Path,
        fail_at: str | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.device_id = f"{DEVICE_ID_PREFIX}-{device_index:02d}"
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.tmpdir = tmpdir
        self.fail_at = fail_at
        self.delay_s = delay_s

        # Per-device state path
        state_path = tmpdir / "agent-state.json"

        config = AgentConfig(
            device_id=self.device_id,
            state_path=state_path,
        )

        executor = SimulatedExecutor(delay_s=delay_s, fail_at=fail_at)

        self.core = AgentCore(
            config,
            publisher=None,          # will be set to the transport below
            executor=executor,
            installed_version_provider=lambda pkg: "1.3.0",
            disk_free_bytes_provider=lambda path: 1 << 30,
        )

        self.transport = MqttTransport(
            host=broker_host,
            port=broker_port,
            device_id=self.device_id,
            username=None,
            password=None,
            keepalive=30,
        )

        # The AgentCore publisher delegates to the transport's MQTT publish.
        self.core.publisher = self.transport

    def start(self) -> threading.Thread:
        """Connect the transport in a daemon thread.  Returns the thread.

        The thread runs ``transport.connect_and_run(core)`` which blocks,
        connects to the broker, subscribes to commands, and calls
        ``core.startup_reconcile()`` on connect (which births an ``Idle``
        status payload).
        """
        thread = threading.Thread(
            target=self.transport.connect_and_run,
            args=(self.core,),
            daemon=True,
            name=f"agent-transport-{self.device_id}",
        )
        thread.start()
        return thread


class FleetSimulator:
    """Manages a fleet of VirtualDevice instances for staged rollout demo.

    ``__init__`` creates N devices, ``start`` launches all transport threads,
    ``stop`` disconnects and cleans up, and the context manager bridges the two.
    """

    def __init__(
        self,
        *,
        broker_host: str = "127.0.0.1",
        broker_port: int = 1883,
        n_devices: int = 10,
        device_configs: list[dict] | None = None,
        base_tmpdir: str | Path | None = None,
    ) -> None:
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.n_devices = n_devices

        # Auto-create base tmpdir
        if base_tmpdir is None:
            self.base_tmpdir = Path(tempfile.mkdtemp(prefix="edge-fleet-sim-"))
        else:
            self.base_tmpdir = Path(base_tmpdir)
            self.base_tmpdir.mkdir(parents=True, exist_ok=True)

        # Build per-device VirtualDevices
        self.device_configs = device_configs or []
        self.virtual_devices: list[VirtualDevice] = []
        self._threads: list[threading.Thread] = []

        for i in range(n_devices):
            cfg = {}
            if self.device_configs and i < len(self.device_configs):
                cfg = self.device_configs[i]

            fail_at = cfg.get("fail_at", None)
            delay_s = cfg.get("delay_s", 0.0)

            dev_tmpdir = self.base_tmpdir / f"device_{i:02d}"
            dev_tmpdir.mkdir(parents=True, exist_ok=True)

            vdev = VirtualDevice(
                device_index=i,
                broker_host=broker_host,
                broker_port=broker_port,
                tmpdir=dev_tmpdir,
                fail_at=fail_at,
                delay_s=delay_s,
            )
            self.virtual_devices.append(vdev)

    def start(self) -> None:
        """Start all device transports in separate daemon threads."""

        self._threads = []
        for vdev in self.virtual_devices:
            t = vdev.start()
            self._threads.append(t)

    def stop(self) -> None:
        """Disconnect all transports, join threads with timeout=5, rm tmpdir tree."""

        # Disconnect all transports. Disable paho's reconnect first so
        # loop_forever() exits cleanly after disconnect() and doesn't
        # reconnect to the broker before our join completes — otherwise
        # a restarted broker (next test class) would be contaminated by
        # stale daemon threads with the same client_ids.
        for vdev in self.virtual_devices:
            transport = vdev.transport
            client = getattr(transport, "_client", None) or getattr(transport, "client", None)
            if client is not None:
                try:
                    # reconnect_delay_set(0,0) is not supported; _reconnect_delay is an
                    # internal attribute. The clean way is to flag the client not to
                    # reconnect: set an impossible delay so it never fires.
                    client.reconnect_delay_set(min_delay=0, max_delay=0)
                except Exception:
                    pass
            if hasattr(transport, "disconnect") and callable(getattr(transport, "disconnect", None)):
                try:
                    transport.disconnect()
                except Exception:
                    pass
            else:
                try:
                    (client or transport.client).disconnect()
                except Exception:
                    pass

        # Join threads; after a clean disconnect paho's loop_forever() exits.
        for t in self._threads:
            t.join(timeout=5)

        # Remove the entire tmpdir tree
        shutil.rmtree(self.base_tmpdir, ignore_errors=True)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *args):
        self.stop()
        return False

    # ------------------------------------------------------------------
    # device_ids
    # ------------------------------------------------------------------
    def device_ids(self) -> list[str]:
        """Return the full list of zero-padded device IDs (``edge-sim-01`` ...)."""
        return [vdev.device_id for vdev in self.virtual_devices]

    # ------------------------------------------------------------------
    # wait_all_idle
    # ------------------------------------------------------------------
    def wait_all_idle(self, timeout_s: float = 15.0) -> bool:
        """Poll until every device has published a retained ``Idle`` status.

        Subscribes to ``fleet/v1/{device_id}/status`` (the topic used by
        ``MqttTransport``) and waits until each device's most recent retained
        status payload has ``state == "Idle"``.

        Returns ``True`` if all devices are idle within *timeout_s* seconds,
        otherwise ``False``.
        """
        idle_set: set[str] = set()
        deadline = time.time() + timeout_s

        # Create a subscriber client
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

        # Track which device_id this callback concerns via a closure.
        callback_idle_set: set[str] = idle_set

        def on_message(_client, _userdata, message) -> None:  # type: ignore[override]
            try:
                payload = json.loads(message.payload.decode())
            except Exception:
                return

            # Parse device_id from topic fleet/v1/{device_id}/status
            topic = getattr(message, "topic", "")
            parts = topic.split("/")
            # topic format: fleet / v1 / edge-sim-01 / status
            if len(parts) >= 4 and parts[0] == "fleet" and parts[2]:
                did = parts[2]
                state = payload.get("state")
                if state == "Idle":
                    # Message is retained (QoS 1 retained), so we record it.
                    callback_idle_set.add(did)

        client.on_message = on_message

        # Connect to the broker
        try:
            client.connect(self.broker_host, self.broker_port, keepalive=30)
        except Exception:
            client.loop_stop()
            client.disconnect()
            return False

        client.loop_start()

        # Subscribe to each device's status topic
        for did in self.device_ids():
            topic = f"fleet/v1/{did}/status"
            client.subscribe(topic, qos=1)

        # Polling loop
        while time.time() < deadline:
            if len(idle_set) == self.n_devices:
                client.loop_stop()
                client.disconnect()
                return True
            time.sleep(0.1)

        # Timeout
        client.loop_stop()
        client.disconnect()
        return False

    # ------------------------------------------------------------------
# Module-level main() for quick local sanity run
# ------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Fleet simulator quick sanity run")
    parser.add_argument("--broker", default="127.0.0.1", help="MQTT broker host")
    parser.add_argument("--port", type=int, default=1883, help="MQTT broker port")
    parser.add_argument("--n", type=int, default=5, help="Number of virtual devices")
    args = parser.parse_args()

    with FleetSimulator(broker_host=args.broker, broker_port=args.port, n_devices=args.n) as sim:
        ok = sim.wait_all_idle(30.0)
        print(f"all idle: {ok}, devices: {sim.device_ids()}")
        time.sleep(2)
    print("done")