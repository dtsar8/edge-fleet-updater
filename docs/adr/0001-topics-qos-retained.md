# ADR-0001: MQTT Topics, QoS, Retained Messages, and Session Semantics

- **Status:** Accepted (clean-room portfolio demo, `edge-fleet-updater`)
- **Date:** 2026-12-16
- **Deciders:** Fleet platform / device agent owners
- **Related contracts:** `docs/contracts/schemas/{update-command,status,result}.schema.json`, `docs/contracts/state-machine.md`

## `Idle` amendment (applied)

The initial schema draft defined the `state` enum as `Accepted | Downloading | Installing | Verifying | Done | Failed | RolledBack | Rejected | Offline`. This ADR adds a **contract amendment**, applied in the same change as this ADR: `Idle` (device-published only) is added to the `state` enum in `status.schema.json` (`docs/contracts/schemas/status.schema.json`), with a validated example (`docs/contracts/examples/status-idle.valid.json`).

**Why:** On (re)connect the device must publish a retained birth status so the broker/dashboard does not show a stale `Offline` LWT after the device is actually online. With the original enum there was no honest "online, no operation in flight" state: `Done`/`Rejected` would imply a past operation, and publishing `Offline` from the device would contradict reality. `Idle` makes birth semantics explicit and machine-readable.

## Context

`edge-fleet-updater` manages self-updates of Linux edge gateways in machinery manufacturing (Maschinenbau). A fleet backend/operator publishes an update command over MQTT; the device downloads a package from our own signed APT repo (online) or a USB/local offline bundle (air-gapped), applies it, and reports progress/result over MQTT with a `correlation_id`. The demo runs entirely on a laptop: Docker Compose (Mosquitto, APT repo, N simulated devices, operator CLI). The contract must be safe under at-least-once delivery, reconnects, broker restarts, and operator mistakes (stale/replayed commands).

## Decision

### 1. Topic hierarchy (v1-prefixed, per-device)

**Chosen:** hierarchical topics, versioned by prefix.

| Topic | Direction | Purpose |
|---|---|---|
| `fleet/v1/{device_id}/cmd/update` | broker -> device | Update command (payload = `update-command` schema) |
| `fleet/v1/{device_id}/status` | device -> broker | Progress/state updates (payload = `status` schema) |
| `fleet/v1/{device_id}/result` | device -> broker | Terminal outcome (payload = `result` schema) |

`device_id` is a slug matching `^[a-z0-9][a-z0-9-]{2,62}$` (e.g. `edge-sim-01`).

**Comparison:**

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| **Hierarchical `fleet/v1/{device}/...` (chosen)** | Natural ACL boundary (`fleet/v1/edge-sim-01/#` per device); backend wildcard `fleet/v1/+/status` and `fleet/v1/+/result` for fleet view; version segment enables `v2` coexistence; readable in logs/dumps | Slightly longer topic strings; wildcard fan-in needs backend capacity planning | **Choose** |
| Flat topics (`cmd-edge-sim-01`, `status-edge-sim-01`) | Short | No wildcard fleet subscription without topic-name parsing; ACLs become pattern-fragile; no clean version boundary | Reject |
| Shared command topic + `$share` consumer group | Load distribution for worker pools | Devices are *addressed* endpoints, not interchangeable workers; a device must receive only its own command; `$share` is wrong semantics | Reject |
| MQTT v5 properties for routing (no device in topic) | Metadata-rich | Brokers/ACLs route/filter on topics; properties are not a substitute for authorization boundaries; harder to debug with `mosquitto_sub` | Reject (use v5 properties as *supplements*, not routing) |

### 2. QoS

| Message | QoS | Retained | Rationale |
|---|---|---:|---:|
| `cmd/update` | **1** | **false** | At-least-once is required: QoS 0 can silently lose an update command (the operator thinks "sent", device never acts). QoS 1 duplicates are safe because `correlation_id` is an idempotency key (see §7). QoS 2 gives exactly-once handshake but adds latency, broker state, and head-of-line blocking; it does not remove the need for application-level idempotency (reconnects/reboots still happen outside the QoS2 session). |
| `status` | **1** | **true** | Progress must not be lost silently; QoS 1 fits. Retained so dashboards/brokers expose last known state immediately, including for long-offline devices (see §3). |
| `result` | **1** | **false** | Terminal outcome must not be lost silently. Not retained because it is a one-time event consumed by the backend; durable record is the backend store keyed by `correlation_id` (see §3, §8). |

### 3. Retained messages

- **`cmd/update` — NOT retained.** A retained command would be delivered to every future subscriber/reconnect of that topic filter, re-executing an hours-old operator intent. It creates duplicate storms and makes "cancel by not re-sending" impossible. Command freshness is enforced by MQTT v5 *Message Expiry Interval* (second line of defence, broker drops expired queued/retained-less messages) **and** `deadline_at` in the payload (authoritative, enforced by device).
- **`status` — retained = true.** The broker holds the last known device state. A dashboard or operator CLI subscribing after the fact sees current state immediately, including `Offline` (LWT) for disconnected devices. Consumers must treat retained status as *last known*, not ground truth; `reported_at` decides freshness (§8).
- **`result` — NOT retained.** A retained terminal result would resurrect ancient outcomes after reconnect and confuse correlation consumers. The backend persists results by `correlation_id`; MQTT is the transport, not the system of record.

### 4. Last Will and Testament (LWT) and birth

- **LWT (device configures on connect):** Will topic = `fleet/v1/{device_id}/status`, retained = true, QoS 1, payload = `status` schema with `state=Offline`, `correlation_id=null`, `reported_at` = broker/session-connect time source as available (device sets at connect-config time; value is "last seen before disconnect" in practice), `detail` = `"lwt: unexpected disconnect"`. `Offline` is **broker/LWT-originated only**; a device MUST NOT publish `state=Offline` as a normal status.
- **Birth (device publishes immediately after successful connect):** retained = true, QoS 1 on the same status topic. The device publishes its **persisted last state** for an in-flight or last-known operation with the same `correlation_id` (so a reboot mid-update is visible and reconcilable). If no operation has ever run or no durable state exists, the device publishes `state=Idle`, `correlation_id=null`, `detail="online, no operation"`. This overwrites the retained `Offline` LWT from a previous unclean disconnect.
- **Reboot mid-update:** device persists operation state (`correlation_id`, phase, target) durably before/through transitions. On boot it reconciles (resume verify or roll back per state machine) and publishes status/result with the **same `correlation_id`**.

### 5. Persistent sessions

- **Chosen:** `clean_start=false` (MQTT v5) / persistent session, with `Session Expiry Interval` > typical outage window (deployment config; e.g. 24h). Device subscribes to `fleet/v1/{device_id}/cmd/update` at QoS 1.
- **Effect:** commands issued while the device is briefly offline are queued by the broker and delivered on reconnect (QoS 1 session state).
- **Trade-off:** a queued command may be stale by the time the device reconnects. Mitigations (layered, both required):
  1. MQTT v5 **Message Expiry Interval** on commands (broker discards expired messages before delivery).
  2. `deadline_at` in the command payload (device rejects with `Rejected`/`DEADLINE_EXCEEDED` when past deadline — authoritative, works even without v5 expiry).
  3. `correlation_id` dedup prevents re-execution of already-handled operations.
  4. Device prechecks (maintenance window, low disk, machine in production, already on target version) may reject after delivery.

### 6. Security baseline (full design: stage 2.2)

- **Transport:** MQTT over TLS; broker requires authenticated clients.
- **Identity:** per-device credentials or client certificates (one identity per `device_id`). No shared fleet-wide device password.
- **Authorization (broker ACLs):** device may **subscribe** only to `fleet/v1/{device_id}/cmd/#` and may **publish** only to `fleet/v1/{device_id}/status` and `fleet/v1/{device_id}/result`. Backend/operator identity may publish commands and subscribe to `fleet/v1/+/status`, `fleet/v1/+/result`.
- **Trust boundary:** MQTT auth/ACLs authenticate the *sender/connection*, not the *software artifact*. Commands are **not trusted by topic alone**. Package authenticity/integrity is enforced by signed APT/GPG (online) or bundle signature/SHA-256 verification (offline) — stage 2.2. A compromised broker credential must not be sufficient to install arbitrary code.
- **Payload hygiene:** devices validate schema, `schema_version`, `device_id` match, and `deadline_at` before acting; unknown fields are ignored only for minor-compatible versions per §7.

### 7. Versioning and idempotency

- **`schema_version`:** `MAJOR.MINOR` string.
  - **Minor** bump: additive optional fields only. Older readers ignore unknown optional fields; newer readers tolerate missing optional fields.
  - **Major** bump: breaking change. Introduce `fleet/v2/...` topics and/or payload major bump with a **dual-publish/dual-subscribe window** during migration. Devices MUST reject unknown major with status `Rejected`, `error_code=PRECHECK_FAILED`, detail `"unsupported schema major"` (never silently ignore).
- **Topic/payload coupling:** topic `v1` carries payload major `1.x`. A major payload bump requires a new topic version.
- **`correlation_id`:** UUID per update operation, generated once by the backend/operator. It is echoed in every `status` and `result` for that operation. It is the **idempotency key**.
  - Device maintains a durable dedup record keyed by `correlation_id` (at least last terminal state + result).
  - Same `correlation_id` received again => **do not re-run**. Re-publish current/cached status/result for that correlation.
  - Different `correlation_id` while an operation is in flight => reject with `Rejected`/`PRECHECK_FAILED`, detail `"update already in progress"` (single-flight rule).

**Worked example (QoS 1 redelivery / reconnect mid-download):**

1. Operator publishes `cmd/update` (`correlation_id=3f3c...`, `deadline_at` in future) QoS 1.
2. Device receives, persists operation, publishes `status=Accepted` (retained), begins download, publishes `status=Downloading`.
3. Network drops before broker receives the device's QoS 1 PUBACK for a status publish, or device disconnects mid-download. Broker may redeliver the command on reconnect (QoS 1 / persistent session).
4. Device reconnects, republishes birth status for the in-flight `correlation_id=3f3c...` (`Downloading` or reconciled state) — same correlation.
5. Device receives the redelivered command with `correlation_id=3f3c...`. Dedup finds existing record: device **does not start a second download**. It re-publishes current status/result for `3f3c...`.
6. Device completes the single operation and publishes terminal `status` + `result` once (re-published on duplicate delivery as needed). Backend correlates by `correlation_id` and sees one logical operation.

### 8. Consequences

- **Backend must store status/result by `correlation_id`** and treat MQTT as at-least-once transport; duplicates are normal.
- **Retained status is "last known", not truth.** Consumers use `reported_at` (and `correlation_id`) for freshness/conflict resolution; a retained `Idle`/`Done` only means "last reported state".
- **Broker state grows with persistent sessions.** Bound with `Session Expiry Interval`, command Message Expiry, and per-client queue limits; monitor broker queue depth.
- **Single-flight simplifies device safety** at the cost of rejecting concurrent commands; operators must wait for terminal result or a deadline/timeout.
- **`Idle` amendment is required** for honest birth semantics; schema and implementation must land together.
- **Clock/UTC discipline:** all timestamps are RFC 3339 `date-time` in UTC; deadline comparison uses device clock (deployment must provide sane time sync; skew is an operational concern noted for stage 2.2).
- **Offline is observational.** Only LWT emits `Offline`; backend should also apply its own staleness heuristic based on `reported_at`.

## References

- MQTT v5: QoS, Retained, Session Expiry, Message Expiry, Will Properties.
- Project contracts: `docs/contracts/state-machine.md`, `docs/contracts/schemas/*.schema.json`.
