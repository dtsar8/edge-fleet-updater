"""Campaign journal + retry policy tests (stage 2.8).

All tests are local (tempfile): atomic JSONL writes, replay, campaign
filtering/attempt counters, retry policy, and the operator's target
selection (resume / retry-failed) without a broker.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from fleet.campaign import CampaignRecord, CampaignJournal
    from fleet.retry import RetryPolicy, RETRYABLE_OUTCOMES, is_retryable
    from fleet.rollout import RolloutConfig
    from fleet.operator import FleetOperator
    FLEET_MODULES_PRESENT = True
except ImportError:
    FLEET_MODULES_PRESENT = False


def _record(cid: str, device: str, outcome: str, attempt: int = 1,
            correlation_id: str | None = None, error_code: str | None = None) -> CampaignRecord:
    return CampaignRecord(
        campaign_id=cid, device_id=device, correlation_id=correlation_id,
        attempt=attempt, outcome=outcome, error_code=error_code,
    )


@unittest.skipUnless(FLEET_MODULES_PRESENT, "fleet modules not importable")
class TestCampaignJournal(unittest.TestCase):
    def test_append_and_replay(self):
        with tempfile.TemporaryDirectory() as d:
            journal = CampaignJournal(os.path.join(d, "campaign.jsonl"))
            journal.append(_record("c1", "d1", "done", correlation_id="corr1"))
            journal.append(_record("c1", "d2", "failed", error_code="EFAIL"))
            records = journal.records()
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0].campaign_id, "c1")
            self.assertEqual(records[0].device_id, "d1")
            self.assertEqual(records[0].correlation_id, "corr1")
            self.assertEqual(records[1].outcome, "failed")
            self.assertEqual(records[1].error_code, "EFAIL")
            self.assertEqual(len(journal.for_campaign("c1")), 2)
            self.assertEqual(journal.for_campaign("other"), [])

    def test_completed_attempts_and_last_outcomes(self):
        with tempfile.TemporaryDirectory() as d:
            journal = CampaignJournal(os.path.join(d, "c.jsonl"))
            journal.append(_record("c1", "d1", "done", 1))
            journal.append(_record("c1", "d2", "failed", 1))
            journal.append(_record("c1", "d2", "done", 2))
            self.assertEqual(journal.completed_devices("c1"), {"d1", "d2"})
            self.assertEqual(journal.attempts("c1"), {"d1": 1, "d2": 2})
            self.assertEqual(journal.last_outcomes("c1"), {"d1": "done", "d2": "done"})

    def test_atomic_write_jsonl_no_partial_lines(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.jsonl")
            journal = CampaignJournal(path)
            for i in range(5):
                journal.append(_record("c1", f"d{i}", "done", i + 1))
            with open(path) as f:
                lines = [line for line in f if line.strip()]
            self.assertEqual(len(lines), 5)
            for line in lines:
                data = json.loads(line)  # each line is complete JSON
                self.assertEqual(data["campaign_id"], "c1")
            self.assertFalse(any(name.startswith(".campaign-") for name in os.listdir(d)),
                             "temp files must be removed after atomic write")

    def test_other_campaign_isolated(self):
        with tempfile.TemporaryDirectory() as d:
            journal = CampaignJournal(os.path.join(d, "c.jsonl"))
            journal.append(_record("c1", "d1", "done"))
            journal.append(_record("c2", "d2", "done"))
            self.assertEqual(journal.completed_devices("c1"), {"d1"})
            self.assertEqual(journal.completed_devices("c2"), {"d2"})


@unittest.skipUnless(FLEET_MODULES_PRESENT, "fleet modules not importable")
class TestRetryPolicy(unittest.TestCase):
    def test_retryable_outcomes(self):
        for outcome in ("failed", "rolled_back", "timeout"):
            self.assertTrue(is_retryable(outcome), outcome)
        for outcome in ("done", "pending", "unknown"):
            self.assertFalse(is_retryable(outcome), outcome)

    def test_policy_defaults_and_validation(self):
        p = RetryPolicy()
        self.assertEqual(p.max_attempts, 2)
        self.assertEqual(p.backoff_s, 1.0)
        self.assertEqual(RETRYABLE_OUTCOMES, {"failed", "rolled_back", "timeout"})
        with self.assertRaises(ValueError):
            RetryPolicy(max_attempts=0)
        with self.assertRaises(ValueError):
            RetryPolicy(backoff_s=-1)


@unittest.skipUnless(FLEET_MODULES_PRESENT, "fleet modules not importable")
class TestOperatorTargetSelection(unittest.TestCase):
    def _operator(self, journal, **kwargs):
        cfg = RolloutConfig(
            package="p", version="1.0.0", source={"type": "apt"},
            waves=[1.0], result_timeout_s=1,
        )
        return FleetOperator(
            "127.0.0.1", 1883, ["d1", "d2", "d3"], cfg,
            live_print=False, journal=journal, campaign_id="c1", **kwargs,
        )

    def test_no_journal_targets_all(self):
        op = self._operator(None)
        self.assertEqual(op._target_devices(), ["d1", "d2", "d3"])

    def test_resume_skips_done(self):
        with tempfile.TemporaryDirectory() as d:
            journal = CampaignJournal(os.path.join(d, "c.jsonl"))
            journal.append(_record("c1", "d1", "done"))
            journal.append(_record("c1", "d2", "failed"))
            op = self._operator(journal, resume=True)
            self.assertEqual(op._target_devices(), ["d2", "d3"])

    def test_retry_failed_only_retryable(self):
        with tempfile.TemporaryDirectory() as d:
            journal = CampaignJournal(os.path.join(d, "c.jsonl"))
            journal.append(_record("c1", "d1", "done"))
            journal.append(_record("c1", "d2", "rolled_back"))
            journal.append(_record("c1", "d3", "done"))
            op = self._operator(journal, retry_failed=True)
            self.assertEqual(op._target_devices(), ["d2"])


if __name__ == "__main__":
    unittest.main()
