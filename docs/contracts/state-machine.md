# Update State Machine (`edge-fleet-updater`)

**Scope:** device-side lifecycle for a single update operation identified by `correlation_id`.
**Schemas:** `docs/contracts/schemas/{update-command,status,result}.schema.json`
**ADR:** `docs/adr/0001-topics-qos-retained.md` (topic/QoS/retained/LWT/birth decisions).

## `Idle` amendment (applied)

This document uses `Idle` for the birth/no-op state. `Idle` was added to the
`status.state` enum alongside this document, per ADR-0001's amendment
(`docs/contracts/schemas/status.schema.json`, example
`docs/contracts/examples/status-idle.valid.json`). `Offline` exists in the
schema but is **LWT-only** (broker-originated) — never device-published.

## States

| State | Kind | Published by | Meaning |
|---|---|---|---|
| `Idle` | quiescent (amendment) | device | Online, no operation in flight. Used for retained birth status when no durable operation exists. |
| `Accepted` | active | device | Command passed prechecks; operation persisted; work will proceed. |
| `Downloading` | active | device | Fetching/verifying artifact (APT download or offline bundle copy/verify). |
| `Installing` | active | device | Applying package/bundle to system (point of no easy return). |
| `Verifying` | active | device | Post-install health/version verification before declaring success. |
| `Done` | terminal | device | Target version installed and verified. |
| `Failed` | terminal | device | Operation failed and previous version was **not** restored (or no change was made). |
| `RolledBack` | terminal | device | Operation failed after a change began and previous version was restored. |
| `Rejected` | terminal (pre/post-accept guard) | device | Command refused; no state transition of an in-flight operation. |
| `Offline` | observational | broker LWT only | Device disconnected unexpectedly (retained LWT). Not a device-published transition. |

## Mermaid

```mermaid
stateDiagram-v2
    [*] --> Idle: boot / first connect\n(no durable op)
    [*] --> Accepted: boot reconcile\n(durable op: accepted)
    [*] --> Downloading: boot reconcile
    [*] --> Installing: boot reconcile
    [*] --> Verifying: boot reconcile

    Idle --> Accepted: cmd/update received\nprechecks pass
    Idle --> Rejected: cmd/update received\nprecheck fails

    Accepted --> Downloading: begin fetch
    Accepted --> Failed: internal error before change

    Downloading --> Installing: artifact fetched +\nchecksum/GPG/bundle_sha256 verified
    Downloading --> Failed: download/verify failed\n(no install started)
    Downloading --> Rejected: deadline_at passed\n(before install)

    Installing --> Verifying: install applied
    Installing --> Failed: install failed\n(rollback not possible)
    Installing --> RolledBack: install failed\n(previous version restored)

    Verifying --> Done: verification passed
    Verifying --> RolledBack: verification failed\n(rollback performed)
    Verifying --> Failed: verification failed\n(rollback failed)

    Done --> Idle: operation closed\n(next birth baseline)
    Failed --> Idle: operation closed
    RolledBack --> Idle: operation closed
    Rejected --> Idle: no operation state change

    note right of Idle
      Device-published birth status:
      state=Idle, correlation_id=null
      (or re-publish persisted active/terminal
      state for in-flight operation).
    end note

    note left of Rejected
      Also used for: duplicate correlation_id
      (re-publish cached state, no transition),
      in-flight conflict, unsupported schema,
      deadline exceeded.
      Publishes status + result (outcome=rejected).
    end note
```

> `Offline` is not a diagram transition: it is a retained broker LWT on the status topic (`state=Offline`, `correlation_id=null`). On reconnect the device overwrites it with a birth status (`Idle` or persisted operation state).

## Transition table

| From | Event / Guard | To | Publish |
|---|---|---|---|
| (none/boot) | No durable operation state | `Idle` | `status` (retained, `correlation_id=null`, `state=Idle`, detail "online, no operation") |
| (none/boot) | Durable in-flight operation exists (reboot/crash recovery) | persisted state (`Accepted`/`Downloading`/`Installing`/`Verifying`) | `status` (retained, same `correlation_id`) then reconcile (resume verify or roll back per phase) |
| `Idle` / terminal-baseline | `cmd/update` received; `schema_version` major supported; `device_id` matches; `deadline_at` not passed; no maintenance window active; sufficient disk; machine not "in production" (deployment signal); not already on target version; no operation in flight | `Accepted` | `status` (`state=Accepted`, same `correlation_id`) |
| `Idle` | `cmd/update` received; `deadline_at` already passed | `Rejected` | `status` + `result` (`outcome=rejected`, `error_code=DEADLINE_EXCEEDED`, detail "deadline passed before accept") |
| `Idle` | `cmd/update` received; maintenance window active / low disk / machine in production / unsupported source / invalid target | `Rejected` | `status` + `result` (`outcome=rejected`, `error_code=PRECHECK_FAILED`, detail names failing guard) |
| `Idle` | `cmd/update` received; device already on target version | `Rejected` | `status` + `result` (`outcome=rejected`, `error_code=PRECHECK_FAILED`, detail "already at target version") |
| `Idle` | `cmd/update` received; unknown/unsupported `schema_version` major | `Rejected` | `status` + `result` (`outcome=rejected`, `error_code=PRECHECK_FAILED`, detail "unsupported schema major") |
| any active (`Accepted`..`Verifying`) | `cmd/update` received with **same `correlation_id`** (QoS 1 redelivery / reconnect) | *(no change)* | re-publish current `status` (and cached `result` if terminal already reached); **do not re-run** |
| any active (`Accepted`..`Verifying`) | `cmd/update` received with **different `correlation_id`** while operation in flight (single-flight) | *(no change to in-flight op)* | `status` + `result` for the *new* correlation (`outcome=rejected`, `error_code=PRECHECK_FAILED`, detail "update already in progress") |
| `Accepted` | Operation persisted, fetch starting | `Downloading` | `status` (`state=Downloading`) |
| `Downloading` | Artifact downloaded; checksum/GPG signature (APT) or `bundle_sha256` (offline bundle) verified | `Installing` | `status` (`state=Installing`) |
| `Downloading` | Download error / checksum mismatch / GPG or bundle signature verification failure; no install started | `Failed` | `status` (`state=Failed`) + `result` (`outcome=failed`, `error_code=DOWNLOAD_FAILED` — see ADR-0002; `VERIFY_FAILED` is reserved for the post-install `Verifying` phase) |
| `Downloading` | `deadline_at` passed before install begins | `Rejected` | `status` (`state=Rejected`) + `result` (`outcome=rejected`, `error_code=DEADLINE_EXCEEDED`) |
| `Installing` | Package/bundle applied successfully | `Verifying` | `status` (`state=Verifying`) |
| `Installing` | Install failed; previous version restored | `RolledBack` | `status` (`state=RolledBack`) + `result` (`outcome=rolled_back`, `error_code=INSTALL_FAILED`) |
| `Installing` | Install failed; rollback not possible/failed or no safe restore point | `Failed` | `status` (`state=Failed`) + `result` (`outcome=failed`, `error_code=INSTALL_FAILED` or `ROLLBACK_FAILED`) |
| `Verifying` | Post-install health/version checks pass | `Done` | `status` (`state=Done`) + `result` (`outcome=succeeded`) |
| `Verifying` | Verification failed; rollback performed, previous version restored | `RolledBack` | `status` (`state=RolledBack`) + `result` (`outcome=rolled_back`, `error_code=VERIFY_FAILED`) |
| `Verifying` | Verification failed; rollback attempted but failed | `Failed` | `status` (`state=Failed`) + `result` (`outcome=failed`, `error_code=ROLLBACK_FAILED`) |
| `Installing`/`Verifying` | Device reboot/power loss mid-phase | reconcile on boot (same `correlation_id`) | re-publish persisted `status`; then resume verify or execute rollback per persisted markers; publish terminal `status` + `result` with same `correlation_id` |
| any | Unexpected internal error not mapped above | `Failed` | `status` (`state=Failed`) + `result` (`outcome=failed`, `error_code=UNKNOWN`) |

## Precheck guards (evaluated before `Accepted`)

All are evaluated on command receipt, before persisting an `Accepted` operation:

1. **Schema/identity:** `schema_version` major supported; `device_id` matches this device. Fail => `Rejected` / `PRECHECK_FAILED`.
2. **Deadline:** `deadline_at` is in the future (at evaluation time). Fail => `Rejected` / `DEADLINE_EXCEEDED`.
3. **Maintenance window:** no active maintenance window (deployment config/calendar). Fail => `Rejected` / `PRECHECK_FAILED`.
4. **Resources:** sufficient disk (and any other deployment-defined resource floor). Fail => `Rejected` / `PRECHECK_FAILED`.
5. **Machine state:** machine not "in production" / no blocking production signal (deployment-defined signal). Fail => `Rejected` / `PRECHECK_FAILED`.
6. **Version:** not already on target version. Fail => `Rejected` / `PRECHECK_FAILED`, detail `"already at target version"`.
7. **Single-flight:** no other operation in flight. Fail => `Rejected` / `PRECHECK_FAILED`, detail `"update already in progress"` (reported against the *new* correlation).

## Terminal states and correlation closure

| Terminal state | `status` published | `result` published | `result.outcome` | Notes |
|---|---:|---:|---|---|
| `Done` | yes (retained) | yes (not retained) | `succeeded` | Target version active and verified. |
| `RolledBack` | yes (retained) | yes (not retained) | `rolled_back` | Change was attempted but previous version restored. |
| `Failed` | yes (retained) | yes (not retained) | `failed` | No safe restore or no change; operator attention required. |
| `Rejected` | yes (retained) | yes (not retained) | `rejected` | Command refused. **Result is published** so the backend can close correlation (including duplicates/conflicts/deadline). |

**Rule:** every command that is accepted into processing reaches exactly one terminal `result` for its `correlation_id` (duplicates re-publish the same terminal result). Every rejected command also produces a terminal `result` for its own `correlation_id` so the backend correlation closes deterministically.

## Timeouts

Timeouts are **deployment configuration**, not contract constants (they depend on package size, link, and hardware). The contract requires only that:

- Each active phase (`Downloading`, `Installing`, `Verifying`) has a configured timeout.
- A phase timeout is surfaced as `Failed` with the phase-appropriate `error_code` (`DOWNLOAD_FAILED`, `INSTALL_FAILED`, or `VERIFY_FAILED`) and detail `"timeout"`.
- `deadline_at` is an absolute end-to-end bound from the command payload; it overrides phase timeouts (deadline wins).
- Timeout/rollback handling must persist state before side effects so reboot reconciliation is deterministic.

## Invariants

- `correlation_id` is the idempotency key; duplicates never cause a second install.
- `Offline` is broker-LWT only; device birth publishes `Idle` or persisted operation state.
- `status` is retained (last known); `result` is not retained (terminal event, backend-persisted).
- State transitions are durable: write-ahead/persist before acknowledging a phase transition that matters for recovery.
- A device never publishes a state outside the schema enum; unknown major schema is rejected, not guessed.
