IMAGE_REPO_TEST := edge-fleet-updater:repo-test

.PHONY: demo test-contracts test-agent test-agent-mqtt test-rollback test-fleet-rollout test-fleet-status test-fleet-operator test-fleet-campaign test-mqtt-tls-acl lint gitleaks repo offline-bundle test-repo-trust test-offline-bundle clean

## Validate docs/contracts examples against the JSON Schemas
## (needs: python3 + jsonschema — Debian/Ubuntu: apt install python3-jsonschema)
test-contracts:
	python3 tools/validate_contracts.py

## Device-agent core unit tests (duplicate command, invalid schema, no disk
## space, deadline, single-flight, crash + reboot reconcile, rollback).
## Runs in a throwaway python container; jsonschema is pip-installed there.
test-agent:
	docker run --rm -v "$(CURDIR):/repo" -w /repo python:3.12-slim bash -c "pip install -q jsonschema paho-mqtt && python3 -m unittest discover -s tests -p 'test_*.py' -v"

## Real-broker MQTT smoke: throwaway Mosquitto + in-process agent transport
## (birth Idle -> command -> Accepted..Done -> succeeded result, retained
## Done status). Broker and network are always cleaned up afterwards.
test-agent-mqtt:
	bash scripts/test-agent-mqtt.sh

## Real-install rollback proof: install demo 1.0.0, update to broken 1.1.0,
## health check fails -> automatic rollback to 1.0.0 (fully offline, file:// repo).
test-rollback:
	docker build -f Dockerfile.repo-test -t $(IMAGE_REPO_TEST) .
	docker run --rm --network none -v "$(CURDIR):/repo" -w /repo $(IMAGE_REPO_TEST) bash tests/rollback-lifecycle.sh

## Staged fleet rollout: 10-device in-process sim, canary -> wave -> full,
## stops on error threshold (happy path + error-threshold stop + wave-split unit).
test-fleet-rollout:
	bash scripts/test-fleet-rollout.sh

## Fleet status monitor: snapshot + wait_devices + rollout capture (stage 2.6).
test-fleet-status:
	bash scripts/test-fleet-status.sh

## Fleet operator: monitor + rollout combined (stage 2.7).
test-fleet-operator:
	bash scripts/test-fleet-operator.sh

## Campaign journal + resume/retry (stage 2.8).
test-fleet-campaign:
	bash scripts/test-fleet-campaign.sh

## MQTT mutual TLS + per-device ACL (security stage).
test-mqtt-tls-acl:
	bash scripts/test-mqtt-tls-acl.sh

## Shellcheck every script (dockerized, no local install needed)
lint:
	docker run --rm -v "$(CURDIR):/repo" -w /repo koalaman/shellcheck:stable scripts/*.sh tests/*.sh

## Scan for committed secrets (DoD: no private keys in the repo)
gitleaks:
	docker run --rm -v "$(CURDIR):/repo" -w /repo zricethezav/gitleaks:latest detect --source . --no-git -v

## Build the signed demo APT repo (fresh ephemeral GPG key every run)
repo:
	docker build -f Dockerfile.repo-test -t $(IMAGE_REPO_TEST) .
	docker run --rm -v "$(CURDIR):/repo" -w /repo $(IMAGE_REPO_TEST) bash scripts/build-signed-repo.sh

## Package the signed repo into a single offline-delivery bundle (needs: make repo)
offline-bundle: repo
	docker run --rm -v "$(CURDIR):/repo" -w /repo $(IMAGE_REPO_TEST) bash scripts/make-offline-bundle.sh

## Build -> serve -> trust/reject lifecycle (correct key installs; wrong key
## and a tampered .deb are both rejected). Runs fully offline (loopback only).
test-repo-trust:
	docker build -f Dockerfile.repo-test -t $(IMAGE_REPO_TEST) .
	docker run --rm --network none -v "$(CURDIR):/repo" -w /repo $(IMAGE_REPO_TEST) bash tests/repo-trust-lifecycle.sh

## Build the offline bundle, then install the demo package from it with
## --network none (no network at all) in a separate container.
test-offline-bundle: offline-bundle
	docker run --rm --network none -v "$(CURDIR):/repo" -w /repo $(IMAGE_REPO_TEST) bash tests/offline-bundle-lifecycle.sh

clean:
	rm -rf dist
	docker rmi -f $(IMAGE_REPO_TEST) 2>/dev/null || true

## Demo: broker + 10 simulated devices + one staged rollout (compose.yaml, exits with the rollout).
demo:
	docker compose -f compose.yaml up --abort-on-container-exit --exit-code-from rollout
	docker compose -f compose.yaml down -v
