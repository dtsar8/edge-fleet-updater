# ADR-0007: Campaign journal and resume/retry

Status: accepted (stage 2.8)
Date: 2026-12-18

## Context

Stage 2.7 delivered `FleetOperator`, which combines the live status monitor
and the staged rollout controller. If the operator CLI crashes or is
interrupted mid-rollout, there is no durable record of which devices already
reached a terminal state. Simply re-running the CLI would re-command devices
that are already `Done`, breaking the `correlation_id` idempotency contract
and potentially reinstalling packages unnecessarily. Operators also need a
bounded way to retry only failed devices instead of the whole fleet.

## Decision

### Decision 1: append-only JSONL journal with atomic writes

**Chosen:** `fleet/campaign.py` provides `CampaignJournal`, which appends one
JSON line per device outcome (`CampaignRecord`: `campaign_id`, `device_id`,
`correlation_id`, `attempt`, `outcome`, `error_code`, `updated_at`). Writes
use a temp file in the same directory, `fsync`, `os.replace` and a parent
directory `fsync` so a crash cannot leave a half-written record. The CLI
`python3 -m fleet.campaign --journal PATH --list|--show CAMPAIGN_ID` inspects
the journal.

**Why:** a plain file needs no database dependency, is human-readable, and
append-only semantics make crash recovery deterministic.

### Decision 2: journal-driven resume and retry

**Chosen:** `FleetOperator` accepts `--campaign-id`, `--journal`, `--resume`
and `--retry-failed`. Resume targets devices not yet `Done` in the journal;
retry targets only devices whose last outcome is `failed`, `rolled_back` or
`timeout` (`fleet/retry.py`, `RETRYABLE_OUTCOMES`). `RetryPolicy(max_attempts,
backoff_s)` bounds the number of attempts.

**Why:** skipping completed devices preserves idempotency; retrying only
failed devices avoids unnecessary fleet churn.

### Decision 3: correlation_id idempotency key

**Chosen:** every journal record carries the operation's `correlation_id`,
which remains the idempotency key end to end. The journal never changes the
identity of an operation.

**Why:** the device agent and rollout controller already use correlation_id
to reject duplicates; the operator must not weaken that contract.

## Consequences

- Journal replay is O(n) in the number of records; fleets are small (tens of
  devices), so this is acceptable.
- The journal is append-only: records are never rewritten or deleted. A new
  campaign uses a new `campaign_id`.
- Journal records capture rollout results; the operator's final status
  snapshot remains the live MQTT view.
- `--resume`/`--retry-failed` require `--journal`; otherwise the CLI errors.

## Alternatives considered

- **In-memory state**: rejected — lost on CLI crash, the exact problem to fix.
- **Full database (SQLite)**: rejected — extra dependency and schema for a
  small append-only event log.
- **Re-command all devices on retry**: rejected — breaks correlation_id
  idempotency and causes redundant updates.
