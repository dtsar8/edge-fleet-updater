"""MQTT transport for the edge fleet device agent (stage 2.3).

Publishes device status/result and receives update commands over MQTT.
This module is transport-only: state machine logic lives in agent.core.

Topics (per ADR-0001 / contracts):
  - status: fleet/v1/{device_id}/status  (QoS 1, retained)
  - result: fleet/v1/{device_id}/result  (QoS 1, not retained)
  - cmd:    fleet/v1/{device_id}/cmd/update (QoS 1, subscribed)

paho-mqtt is required at runtime (not imported at py_compile-only time in
production images it is installed as a dependency; see repo packaging).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

try:
    import paho.mqtt.client as mqtt  # type: ignore
except ImportError as exc:  # pragma: no cover - runtime dependency guard
    raise ImportError(
        "paho-mqtt is required for agent.mqtt_transport. "
        "Install it with 'python3 -m pip install paho-mqtt' (or the distro package)."
    ) from exc

log = logging.getLogger(__name__)

# paho-mqtt v2 exposes CallbackAPIVersion; v1 does not.
_CallbackAPIVersion = getattr(mqtt, "CallbackAPIVersion", None)
_MQTTv5 = getattr(mqtt, "MQTTv5", None)
_MQTTv311 = getattr(mqtt, "MQTTv311", None)

# Optional MQTTv5 properties (paho-mqtt v2).
try:
    from paho.mqtt.properties import Properties  # type: ignore
    from paho.mqtt.packettypes import PacketTypes  # type: ignore
except Exception:  # pragma: no cover - v1 / no-props builds
    Properties = None  # type: ignore[assignment]
    PacketTypes = None  # type: ignore[assignment]


def _utc_now_z() -> str:
    """Return current UTC time as RFC3339/ISO-8601 string with trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MqttTransport:
    """MQTT transport binding an AgentCore to the fleet command/status topics.

    The transport owns connection lifecycle, LWT, subscription, and JSON
    (de)serialization on the wire. It delegates all command handling and
    state decisions to the core.
    """

    def __init__(
        self,
        host: str,
        port: int = 1883,
        device_id: str = "",
        username: Optional[str] = None,
        password: Optional[str] = None,
        keepalive: int = 60,
    ) -> None:
        if not host:
            raise ValueError("host is required")
        if not device_id:
            raise ValueError("device_id is required")
        self.host = host
        self.port = int(port)
        self.device_id = device_id
        self.username = username
        self.password = password
        self.keepalive = int(keepalive)

        self._status_topic = f"fleet/v1/{self.device_id}/status"
        self._result_topic = f"fleet/v1/{self.device_id}/result"
        self._cmd_topic = f"fleet/v1/{self.device_id}/cmd/update"
        self._client: Optional[mqtt.Client] = None
        self._core: Any = None

    # --- Public publisher API (used by AgentCore as `publisher`) ---

    def publish_status(self, payload: dict) -> None:
        """Publish a status payload (QoS 1, retained)."""
        self._publish(self._status_topic, payload, qos=1, retain=True)

    def publish_result(self, payload: dict) -> None:
        """Publish a terminal result payload (QoS 1, not retained)."""
        self._publish(self._result_topic, payload, qos=1, retain=False)

    def _publish(self, topic: str, payload: dict, *, qos: int, retain: bool) -> None:
        client = self._require_client()
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        info = client.publish(topic=topic, payload=data, qos=qos, retain=retain)
        # paho returns MQTTMessageInfo; raise on obvious immediate errors.
        rc = getattr(info, "rc", None)
        if rc is not None and rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"publish failed for {topic}: rc={rc}")
        log.info("published topic=%s qos=%s retain=%s bytes=%s", topic, qos, retain, len(data))

    def _require_client(self) -> mqtt.Client:
        if self._client is None:
            raise RuntimeError("MQTT client is not connected; call connect_and_run() first")
        return self._client

    # --- LWT ---

    def _build_lwt_payload(self) -> dict:
        """Build a status-schema-shaped Offline payload for the broker LWT.

        The LWT is broker-originated on unexpected disconnect. It must conform to
        the status schema (additionalProperties=false) and uses correlation_id=null
        and state=Offline per ADR-0001.
        """
        return {
            "schema_version": "1.0",
            "correlation_id": None,
            "device_id": self.device_id,
            "state": "Offline",
            "reported_at": _utc_now_z(),
            "current_version": None,
            "target_version": None,
            "detail": "lwt: unexpected disconnect",
        }

    # --- Client construction / connection ---

    def _build_client(self) -> mqtt.Client:
        """Build a paho client preferring MQTTv5 (v2 API), falling back to v3.1.1.

        The v5 path uses clean_start=False and SessionExpiryInterval=86400 so the
        broker can resume a session after a short disconnect. The v3.1.1 fallback
        uses clean_session=False for the same effect.
        """
        # Prefer paho-mqtt v2 callback API + MQTTv5.
        if _CallbackAPIVersion is not None and _MQTTv5 is not None:
            try:
                cbv = _CallbackAPIVersion.VERSION2
                client = mqtt.Client(
                    callback_api_version=cbv,
                    client_id=self.device_id,
                    protocol=_MQTTv5,
                )
                client._ef_v5 = True  # type: ignore[attr-defined]
                log.info("using paho-mqtt v2 API with MQTTv5")
                return client
            except (AttributeError, TypeError, ValueError) as exc:
                log.warning("MQTTv5 client construction failed, falling back to v3.1.1: %s", exc)

        # Fallback: MQTT v3.1.1. Support both v2 (CallbackAPIVersion present) and v1.
        try:
            if _CallbackAPIVersion is not None:
                cbv = _CallbackAPIVersion.VERSION2
                if _MQTTv311 is not None:
                    client = mqtt.Client(
                        callback_api_version=cbv,
                        client_id=self.device_id,
                        protocol=_MQTTv311,
                    )
                else:
                    client = mqtt.Client(callback_api_version=cbv, client_id=self.device_id)
            else:
                # paho-mqtt v1 API
                client = mqtt.Client(client_id=self.device_id, clean_session=False)
            client._ef_v5 = False  # type: ignore[attr-defined]
            log.info("using paho-mqtt MQTTv3.1.1 client")
            return client
        except TypeError:
            # Very old v1 signature without clean_session kwarg in this position.
            client = mqtt.Client(self.device_id)
            client._ef_v5 = False  # type: ignore[attr-defined]
            log.info("using paho-mqtt MQTTv3.1.1 client (legacy constructor)")
            return client

    def connect_and_run(self, core: Any) -> None:
        """Connect to the broker and run the MQTT network loop forever.

        This is blocking. It:
        - configures LWT (Offline, retained) before connect,
        - subscribes to the device command topic on connect,
        - triggers core.startup_reconcile() after subscribe (so birth/persisted
          status publish happens after the subscription is in place),
        - dispatches incoming command payloads to core.handle_raw().
        """
        self._core = core
        client = self._build_client()
        self._client = client

        if self.username:
            client.username_pw_set(self.username, self.password or None)

        # LWT must be configured before connect.
        lwt_payload = json.dumps(self._build_lwt_payload(), separators=(",", ":"), ensure_ascii=False)
        will_set_kwargs: dict[str, Any] = {
            "topic": self._status_topic,
            "payload": lwt_payload,
            "qos": 1,
            "retain": True,
        }
        # paho-mqtt v2 allows MQTTv5 properties on will; not required.
        if getattr(client, "_ef_v5", False) and Properties is not None and PacketTypes is not None:
            try:
                will_props = Properties(PacketTypes.WILL)
                # Message expiry is not required, but harmless to omit; keep minimal.
                will_set_kwargs["properties"] = will_props
            except Exception:
                will_set_kwargs.pop("properties", None)
        client.will_set(**will_set_kwargs)
        log.info("configured LWT topic=%s retain=True qos=1", self._status_topic)

        client.on_connect = self._on_connect
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect

        if hasattr(client, "reconnect_delay_set"):
            try:
                client.reconnect_delay_set(min_delay=1, max_delay=30)
            except Exception:
                pass

        connect_kwargs: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "keepalive": self.keepalive,
        }

        # Session persistence: clean_start=False (MQTTv5 / paho v2) or
        # clean_session=False (MQTTv3.1.1 v1). The prompt requires trying v5
        # with clean_start=False + SessionExpiryInterval=86400.
        if getattr(client, "_ef_v5", False):
            connect_kwargs["clean_start"] = False
            if Properties is not None and PacketTypes is not None:
                try:
                    props = Properties(PacketTypes.CONNECT)
                    props.SessionExpiryInterval = 86400
                    connect_kwargs["properties"] = props
                except Exception as exc:
                    log.warning("could not set MQTTv5 CONNECT properties: %s", exc)
        else:
            # paho v2 accepts clean_start for v3 too; v1 constructor already
            # set clean_session=False where possible. Pass clean_start when
            # supported to be explicit.
            try:
                connect_kwargs["clean_start"] = False
            except Exception:
                pass

        log.info(
            "connecting to MQTT broker host=%s port=%s device_id=%s keepalive=%s",
            self.host,
            self.port,
            self.device_id,
            self.keepalive,
        )
        try:
            client.connect(**connect_kwargs)
        except TypeError:
            # Older paho versions may not accept clean_start/properties kwargs.
            connect_kwargs.pop("properties", None)
            connect_kwargs.pop("clean_start", None)
            client.connect(**connect_kwargs)

        # Blocking loop; paho handles reconnects after reconnect_delay_set.
        client.loop_forever()

    # --- Callbacks ---

    def _on_connect(self, client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        """Subscribe then reconcile on (re)connect.

        Subscription happens before core.startup_reconcile() so command messages
        are not missed/raced around the birth publish.
        """
        rc = reason_code
        # paho v2 ReasonCode may compare to 0 / has .is_failure; v1 gives int.
        is_failure = False
        if hasattr(rc, "is_failure"):
            is_failure = bool(rc.is_failure)
        else:
            try:
                is_failure = int(rc) != 0
            except Exception:
                is_failure = rc not in (0, None)

        if is_failure:
            log.error("MQTT connect failed: reason_code=%r", rc)
            return

        log.info("MQTT connected: reason_code=%r flags=%r", rc, flags)
        try:
            result, mid = client.subscribe(self._cmd_topic, qos=1)
            if result != mqtt.MQTT_ERR_SUCCESS:
                log.error("subscribe failed topic=%s result=%s", self._cmd_topic, result)
            else:
                log.info("subscribed topic=%s qos=1 mid=%s", self._cmd_topic, mid)
        except Exception:
            log.exception("exception while subscribing to %s", self._cmd_topic)
            return

        # Birth / persisted-state publish happens after subscribe.
        try:
            if self._core is None:
                log.error("core is not set; cannot reconcile")
                return
            self._core.startup_reconcile()
        except Exception:
            # Never crash the callback thread; log and keep connection alive.
            log.exception("startup_reconcile failed")

    def _on_message(self, client: mqtt.Client, userdata: Any, message: Any) -> None:
        """Dispatch a raw command message to the core.

        Exceptions are caught and logged; they must never escape into paho's
        callback/loop thread.
        """
        topic = getattr(message, "topic", "")
        payload = getattr(message, "payload", b"")
        log.info("received message topic=%s bytes=%s", topic, len(payload) if payload else 0)
        try:
            if self._core is None:
                log.error("core is not set; dropping message")
                return
            self._core.handle_raw(payload)
        except Exception:
            log.exception("unhandled error handling MQTT message on %s", topic)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any) -> None:
        """Log disconnects; paho's loop_forever handles reconnection."""
        # v2: (client, userdata, disconnect_flags, reason_code, properties)
        # v1: (client, userdata, rc)
        reason = args[-2] if len(args) >= 2 else (args[0] if args else None)
        log.warning("MQTT disconnected: reason=%r", reason)
