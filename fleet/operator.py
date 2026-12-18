"""Fleet operator combining status monitor and rollout controller.

Stage 2.7 — operator CLI that combines FleetStatusMonitor + RolloutController
into one workflow.

Topics (ADR-0001 / agent/core.py conventions):
- Command publish:  fleet/v1/{device_id}/cmd/update   (QoS 1)
- Result subscribe: fleet/v1/{device_id}/result        (QoS 1, wildcard fleet/v1/+/result)
- Status subscribe: fleet/v1/+/status                 (retained, QoS 1)
"""

from __future__ import annotations

import argparse
import logging
import threading
import sys
import uuid
from dataclasses import dataclass
from typing import Dict

from fleet.status import FleetStatusMonitor, DeviceStatus
from fleet.rollout import RolloutConfig, RolloutController, RolloutReport
from fleet.campaign import CampaignJournal, CampaignRecord
from fleet.retry import RetryPolicy, RETRYABLE_OUTCOMES

log = logging.getLogger(__name__)


@dataclass
class OperatorResult:
    report: RolloutReport
    final_status: dict[str, DeviceStatus]
    success: bool  # True iff not report.stopped_early and all devices Done


class FleetOperator:
    """Combined fleet operator that monitors status and runs a staged rollout."""

    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        device_ids: list[str],
        config: RolloutConfig,
        *,
        username: str | None = None,
        password: str | None = None,
        live_print: bool = True,
        refresh_s: float = 2.0,
        journal: CampaignJournal | None = None,
        campaign_id: str | None = None,
        resume: bool = False,
        retry_failed: bool = False,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.device_ids = list(device_ids)
        self.config = config
        self.username = username
        self.password = password
        self.live_print = live_print
        self.refresh_s = refresh_s
        self.journal = journal
        self.campaign_id = campaign_id or uuid.uuid4().hex
        self.resume = resume
        self.retry_failed = retry_failed
        self.retry_policy = retry_policy or RetryPolicy()

    def _target_devices(self) -> list[str]:
        """Select devices for this run from the journal (stage 2.8)."""
        if self.journal is None:
            return list(self.device_ids)
        completed = self.journal.completed_devices(self.campaign_id)
        last = self.journal.last_outcomes(self.campaign_id)
        if self.resume:
            return [d for d in self.device_ids if d not in completed]
        if self.retry_failed:
            return [d for d in self.device_ids
                    if last.get(d) in RETRYABLE_OUTCOMES]
        return list(self.device_ids)

    def run(self) -> OperatorResult:
        # ── 0. Select target devices (journal resume / retry) ───────────────
        target = self._target_devices()
        if not target:
            log.info("No devices to roll out for campaign %s", self.campaign_id)
            empty = RolloutReport(
                config=self.config,
                total_devices=0,
                waves=[],
                stopped_early=False,
                summary={"done": 0, "failed": 0, "rolled_back": 0, "timeout": 0, "pending": 0},
            )
            return OperatorResult(report=empty, final_status={}, success=True)

        # ── 1. Start FleetStatusMonitor ───────────────────────────────────────
        monitor = FleetStatusMonitor(
            self.broker_host,
            self.broker_port,
            self.device_ids,
            username=self.username,
            password=self.password,
        )
        monitor.start()

        # ── 2. Wait for all device_ids to appear in monitor (retained Idle status)
        all_appeared = monitor.wait_devices(target, timeout_s=15.0)
        if not all_appeared:
            log.warning(
                "Not all devices appeared in monitor within 15s (some may be offline)"
            )

        # ── 3. If live_print: start background thread calling monitor.watch()
        #    with _print_live() callback.
        live_print_thread: threading.Thread | None = None
        if self.live_print:

            def _print_live(snapshot: Dict[str, DeviceStatus]) -> None:
                """Callback: clear screen, print table, print footer."""
                print("\033[2J\033[H", end="")
                monitor.print_table()
                print("Rollout in progress...", file=sys.stderr)

            live_print_thread = threading.Thread(
                target=monitor.watch,
                args=(_print_live,),
                kwargs={"poll_s": self.refresh_s},
                daemon=True,
            )
            live_print_thread.start()

        # ── 4. Run RolloutController — blocks until rollout complete
        report = RolloutController(
            self.broker_host,
            self.broker_port,
            target,
            self.config,
            username=self.username,
            password=self.password,
        ).run()

        # ── 5. Append every device outcome to the campaign journal
        if self.journal is not None:
            for wave in report.waves:
                for result in wave.results:
                    attempt = self.journal.attempts(self.campaign_id).get(result.device_id, 0) + 1
                    self.journal.append(CampaignRecord(
                        campaign_id=self.campaign_id,
                        device_id=result.device_id,
                        correlation_id=result.correlation_id,
                        attempt=attempt,
                        outcome=result.outcome.value,
                        error_code=result.error_code,
                    ))

        # ── 6. Stop FleetStatusMonitor
        monitor.stop()

        # Wait for the live_print thread to terminate
        if live_print_thread is not None:
            live_print_thread.join(timeout=10)

        # ── 7. Take final snapshot
        final_status = monitor.snapshot()

        # ── 8. If live_print: print final table + RolloutReport summary
        if self.live_print:
            print("\033[2J\033[H", end="")
            monitor.print_table()
            print(f"\nRollout Summary: {report.summary}")
            if report.stopped_early:
                print(
                    "WARNING: rollout stopped early due to error threshold",
                    file=sys.stderr,
                )

        # ── 9. Return OperatorResult
        all_done = all(
            did in final_status and final_status[did].state == "Done"
            for did in target
        )
        success = not report.stopped_early and all_done
        return OperatorResult(report=report, final_status=final_status, success=success)


def _parse_devices_arg(devices_arg: str) -> list[str]:
    """Parse --devices: comma-separated device_ids or @filename for one-id-per-line."""
    if devices_arg.startswith("@"):
        with open(devices_arg[1:]) as f:
            return [line.strip() for line in f if line.strip()]
    return [d.strip() for d in devices_arg.split(",") if d.strip()]


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fleet operator combining status monitor and rollout controller"
    )
    p.add_argument("--broker", default="127.0.0.1", help="MQTT broker host")
    p.add_argument("--port", type=int, default=1883, help="MQTT broker port")
    p.add_argument("--package", required=True, help="Package name to install")
    p.add_argument("--version", required=True, help="Target version string")
    p.add_argument(
        "--source-type",
        default="apt",
        choices=["apt", "bundle"],
        help="Source type: apt or bundle (default: apt)",
    )
    p.add_argument("--source-url", required=True, help="Repository URL or bundle path")
    p.add_argument(
        "--devices",
        required=True,
        help="Comma-separated device_ids or @filename for one-id-per-line",
    )
    p.add_argument(
        "--waves",
        default="1.0",
        help="Comma-separated wave fractions (default: 1.0 single wave)",
    )
    p.add_argument(
        "--error-threshold",
        type=float,
        default=0.3,
        help="Error threshold fraction to stop next wave (default: 0.3)",
    )
    p.add_argument(
        "--result-timeout",
        type=float,
        default=60,
        help="Per-wave result timeout in seconds (default: 60)",
    )
    p.add_argument(
        "--no-live",
        action="store_true",
        default=False,
        help="Disable live status printing",
    )
    p.add_argument(
        "--refresh",
        type=float,
        default=2.0,
        help="Live status refresh interval in seconds (default: 2.0)",
    )
    p.add_argument("--journal", help="Path to the campaign JSONL journal")
    p.add_argument("--campaign-id", help="Campaign ID (default: random uuid4 hex)")
    p.add_argument("--resume", action="store_true",
                   help="Skip devices already done in this campaign")
    p.add_argument("--retry-failed", action="store_true",
                   help="Retry only devices whose last outcome is failed/rolled_back/timeout")
    p.add_argument("--max-attempts", type=int, default=2,
                   help="Maximum attempts per device in a retry policy (default: 2)")
    p.add_argument("--backoff", type=float, default=1.0,
                   help="Backoff seconds between operator runs (default: 1.0)")
    return p


def main() -> None:
    args = _build_arg_parser().parse_args()

    # Parse device IDs (comma-sep or @filename)
    device_ids = _parse_devices_arg(args.devices)

    # Build RolloutConfig.source dict
    if args.source_type == "bundle":
        source = {"type": "bundle", "bundle_path": args.source_url}
    else:
        source = {"type": "apt", "repository_url": args.source_url}

    cfg = RolloutConfig(
        package=args.package,
        version=args.version,
        source=source,
        waves=[float(w) for w in args.waves.split(",")],
        error_threshold=args.error_threshold,
        result_timeout_s=args.result_timeout,
    )

    live_print = not args.no_live

    if (args.resume or args.retry_failed or args.campaign_id) and not args.journal:
        p = _build_arg_parser()
        p.error("--journal is required with --resume/--retry-failed/--campaign-id")

    journal = CampaignJournal(args.journal) if args.journal else None
    retry_policy = RetryPolicy(max_attempts=args.max_attempts, backoff_s=args.backoff)

    operator = FleetOperator(
        broker_host=args.broker,
        broker_port=args.port,
        device_ids=device_ids,
        config=cfg,
        username=None,
        password=None,
        live_print=live_print,
        refresh_s=args.refresh,
        journal=journal,
        campaign_id=args.campaign_id,
        resume=args.resume,
        retry_failed=args.retry_failed,
        retry_policy=retry_policy,
    )

    result = operator.run()

    # Exit code: 0 if success, 1 if stopped_early or any device not Done
    sys.exit(0 if result.success else 1)


if __name__ == "__main__":
    main()