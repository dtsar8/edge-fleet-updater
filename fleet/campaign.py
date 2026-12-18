"""Append-only campaign journal for rollout recovery (stage 2.8).

A campaign records one JSON line per device outcome. The journal is the
durable answer to "which devices already completed this campaign?" so an
operator can resume after a CLI crash without re-commanding Done devices.
Uses stdlib only; writes are atomic (temp file in the same directory +
fsync + os.replace + parent-dir fsync).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


def _iso_utc() -> str:
    """Current UTC time as ISO-8601 with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class CampaignRecord:
    """One journal line: a device outcome within a campaign."""

    campaign_id: str
    device_id: str
    correlation_id: str | None = None
    attempt: int = 1
    outcome: str = "pending"
    error_code: str | None = None
    updated_at: str = field(default_factory=_iso_utc)


class CampaignJournal:
    """Atomic append-only JSONL journal of campaign records."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, record: CampaignRecord) -> None:
        """Append *record* atomically; fsync the file and its parent dir."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as f:
                lines = [line for line in f.read().splitlines() if line.strip()]
        lines.append(json.dumps(asdict(record), sort_keys=True))

        fd, tmp_name = tempfile.mkstemp(prefix=".campaign-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
            dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def records(self) -> list[CampaignRecord]:
        """Replay all records; skip blank or malformed lines with a warning."""
        if not self.path.exists():
            return []
        known = {f.name for f in fields(CampaignRecord)}
        result: list[CampaignRecord] = []
        with self.path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if not isinstance(data, dict):
                        raise ValueError("record is not a dict")
                    result.append(CampaignRecord(**{k: v for k, v in data.items() if k in known}))
                except Exception as exc:
                    log.warning("Skipping malformed journal line %d: %s", lineno, exc)
        return result

    def for_campaign(self, campaign_id: str) -> list[CampaignRecord]:
        return [r for r in self.records() if r.campaign_id == campaign_id]

    def completed_devices(self, campaign_id: str) -> set[str]:
        """Devices with a terminal successful outcome in this campaign."""
        return {r.device_id for r in self.for_campaign(campaign_id) if r.outcome == "done"}

    def attempts(self, campaign_id: str) -> dict[str, int]:
        """Highest attempt number seen per device in this campaign."""
        result: dict[str, int] = {}
        for r in self.for_campaign(campaign_id):
            result[r.device_id] = max(result.get(r.device_id, 0), r.attempt)
        return result

    def last_outcomes(self, campaign_id: str) -> dict[str, str]:
        """Most recent outcome per device (last journal line wins)."""
        result: dict[str, str] = {}
        for r in self.for_campaign(campaign_id):
            result[r.device_id] = r.outcome
        return result


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Inspect a fleet campaign journal")
    p.add_argument("--journal", required=True, help="Path to the JSONL journal")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="Print all records as JSON lines")
    group.add_argument("--show", metavar="CAMPAIGN_ID", help="Print records for one campaign")
    return p


def main() -> None:
    args = _build_arg_parser().parse_args()
    journal = CampaignJournal(args.journal)
    records = journal.records() if args.list else journal.for_campaign(args.show)
    for record in records:
        print(json.dumps(asdict(record), sort_keys=True))


if __name__ == "__main__":
    main()
