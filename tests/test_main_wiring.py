#!/usr/bin/env python3
"""Wiring test for agent.main: env -> AgentConfig -> AgentCore must work
with the shipped defaults (in particular schemas_dir must resolve to a real
directory — regression test for the schemas_dir=None crash where main.py
passed None and overrode AgentConfig's default, crashing on the first
schema load at startup birth).

The MQTT transport is faked: connect_and_run records the core it was given
and calls startup_reconcile() exactly as MqttTransport._on_connect does.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent.main as main_module


class FakeTransport:
    instances: list["FakeTransport"] = []

    def __init__(self, host, port=1883, device_id=None, username=None, password=None, keepalive=60):
        self.host = host
        self.port = port
        self.device_id = device_id
        self.statuses: list[dict] = []
        self.results: list[dict] = []
        self.core = None
        FakeTransport.instances.append(self)

    def publish_status(self, payload):
        self.statuses.append(payload)

    def publish_result(self, payload):
        self.results.append(payload)

    def connect_and_run(self, core):
        self.core = core
        core.startup_reconcile()


class TestMainWiring(unittest.TestCase):
    def test_main_builds_working_core_and_publishes_birth(self):
        FakeTransport.instances.clear()
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "agent-state.json")
            env = {
                "EDGE_FLEET_DEVICE_ID": "edge-sim-01",
                "EDGE_FLEET_STATE_PATH": state_path,
                "EDGE_FLEET_MQTT_HOST": "mqtt.example.internal",
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(main_module, "MqttTransport", FakeTransport):
                main_module.main()

            self.assertEqual(len(FakeTransport.instances), 1)
            transport = FakeTransport.instances[0]
            self.assertIsNotNone(transport.core)
            self.assertEqual(transport.device_id, "edge-sim-01")

            config = transport.core.config
            self.assertTrue(Path(config.schemas_dir).is_dir())
            self.assertTrue((Path(config.schemas_dir) / "update-command.schema.json").is_file())
            self.assertEqual(Path(config.state_path), Path(state_path))

            self.assertEqual(len(transport.statuses), 1)
            self.assertEqual(transport.statuses[0]["state"], "Idle")
            self.assertIsNone(transport.statuses[0]["correlation_id"])


if __name__ == "__main__":
    unittest.main()
