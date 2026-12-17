# ADR-0005: Staged rollout

Status: accepted (stage 2.5)
Date: 2026-12-17

## Context

Stage 2.4 delivered the real apt executor per device and the real
rollback semantics (ADR-0004, ADR-0002). The fleet still had no rollout
capability: there was no way to stage a new package version across the
fleet before declaring it done. The rollout must be a *staged* rollout
(canary -> wave -> full) with an automatic stop mechanism when the
failure rate is too high, and it must reuse the existing per-device MQTT
contract (ADR-0001) without protocol changes: commands on
`fleet/v1/{device_id}/cmd/update`, statuses on
`fleet/v1/{device_id}/status`, terminal results on
`fleet/v1/{device_id}/result`, with `correlation_id` as the idempotency
key.

## Decision

### Decision 1: wave fractions, not fixed counts

**Chosen:** the operator specifies waves as fractions of the total fleet
size (e.g. `[0.05, 0.25, 1.0]`). Counts are computed with `math.ceil` on
the cumulative fractions, with a minimum of 1 device per wave.

**Why:** the fleet size changes (devices added/removed) without
breaking the rollout config; the same fractions keep their meaning.

### Decision 2: correlation_id per device per rollout, not per rollout

Each device gets its own correlation_id (uuid4), not one correlation_id
per rollout. The correlation_id identifies a unique operation on a
device (ADR-0001 §7); two devices in the same rollout have different
operations, and the dedup/idempotency logic in AgentCore requires the
correlation to be unique per operation.

### Decision 3: the error threshold stops the NEXT wave

A wave's results are collected; if `error_rate > error_threshold`, the
next wave is not started. The current wave's devices are not rolled
back here — per-device rollback is done by AgentCore automatically on
verify failure (ADR-0002/0004). The fleet operator gets a report with
per-device outcomes and must decide whether to push a hotfix.

### Decision 4: the fleet simulator uses in-process SimulatedExecutors

The simulator (`fleet/simulator.py`) spawns in-process simulated
devices (SimulatedExecutor) and shares one Mosquitto broker with the
rollout controller. It is a test/demo tool, not shipped to production.
Production devices use real AptExecutors (stage 2.4). The simulator
allows testing wave logic, the error threshold, and report generation
without real hardware.

## Consequences

- A device that never responds within `result_timeout_s` gets the
  `timeout` outcome (RolloutOutcome.TIMEOUT) and counts as a failure
  for the wave's error rate.
- No retry: a failed or timed-out device is not retried within the
  same rollout; the operator must push a hotfix or re-run the rollout.
- No partial-wave recovery: when the error threshold stops the rollout,
  the remaining devices of the next wave are not started at all, and a
  partially executed wave is not re-run.
- Wave fractions round up (ceil on the cumulative fractions), so the
  last wave may overlap the previous boundary: a device id can appear
  in more than one wave's device list; the controller must not send
  duplicate commands for the same device within one rollout.
