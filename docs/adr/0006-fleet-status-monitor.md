# ADR-0006: Fleet status monitor

Status: accepted (stage 2.6)
Date: 2026-12-18

## Context

Stage 2.5 delivered the staged rollout controller (ADR-0005), which
publishes commands and collects terminal results during a rollout. The
fleet still had no operator-facing view of device state outside a
rollout: there was no way to see a live snapshot of all device states
without running a full rollout. Status messages are published retained
(ADR-0001), so a subscriber receives the last known state for each
device immediately on connect; result messages carry the terminal
`error_code` for the current operation. A lightweight monitor can
combine these two streams into an in-memory view that answers "what is
the fleet doing right now?" without changing the MQTT contract.

## Decision

### Decision 1: single paho client, two subscriptions

**Chosen:** one MQTT client per `FleetStatusMonitor` instance
subscribes to `fleet/v1/+/status` (retained, QoS 1) and
`fleet/v1/+/result` (QoS 1).

**Why:** one client keeps connection handling, lifecycle, and locking
simple; the two topic filters cover the full device view (current state
plus terminal error) with no extra broker round trips.

### Decision 2: in-memory snapshot under threading.Lock + Condition

**Chosen:** the monitor maintains `dict[device_id, DeviceStatus]`
guarded by a `threading.Lock` wrapped in a `threading.Condition`.
`snapshot()` returns an O(n) copy under the lock; `watch()` and
`wait_devices()` block on `Condition.wait()` rather than busy-polling.

**Why:** the monitor is I/O-bound on MQTT callbacks and the state is
small (one record per device). A lock+condition gives correct
synchronization with no extra dependency and no polling overhead.

### Decision 3: optional device_ids filter

**Chosen:** the monitor accepts an optional `device_ids` filter. When
set, status and result messages for devices outside the filter are
ignored.

**Why:** retained status messages from co-tenant tests or other
devices on the same broker would otherwise pollute the snapshot and
confuse operators watching a specific rollout set.

### Decision 4: correlation_id guard on result application

**Chosen:** a result message updates `error_code` only when its
`correlation_id` matches the `correlation_id` of the current status
record for that device.

**Why:** retained or late result messages from a previous operation
must not overwrite the error state of a newer operation. The guard
keeps the snapshot consistent with the device's current correlation.

## Consequences

- `snapshot()` is an O(n) copy under the lock; callers get a stable
  view without holding the monitor lock.
- `watch()` uses `Condition.wait()` (not busy-poll), so idle monitors
  do not consume CPU.
- Colour output requires an `isatty()` check so piped or logged output
  stays clean (no ANSI escape sequences in non-TTY sinks).
- The monitor is read-only: it never publishes commands and does not
  change device state.

## Alternatives considered

- **Polling**: rejected — adds latency, wastes bandwidth, and
  duplicates information already delivered by retained/QoS 1 messages.
- **asyncio**: rejected — adds dependency and runtime complexity for a
  small I/O-bound monitor that fits the existing threading model.
- **One client per device**: rejected — O(n) connections and O(n)
  reconnect/lifecycle handling for no functional benefit.
