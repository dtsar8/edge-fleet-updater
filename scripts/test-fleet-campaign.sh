#!/usr/bin/env bash
# Campaign journal + retry policy tests (stage 2.8): no broker needed;
# throwaway Python container, run unittest, clean up.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_TIMEOUT=120

if ! timeout --signal=TERM "$TEST_TIMEOUT" \
  docker run --rm -v "$ROOT:/repo" -w /repo \
  python:3.12-slim bash -c "pip install -q jsonschema paho-mqtt && python3 -m unittest tests.test_fleet_campaign -v"; then
  echo "test-fleet-campaign: tests failed or exceeded ${TEST_TIMEOUT}s" >&2
  exit 1
fi
