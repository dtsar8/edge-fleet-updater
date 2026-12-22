# Highlights

Selected results across the three public projects, each with the method behind it.

## edge-fleet-updater

1. **Staged rollout that stops itself.** The controller rolls out in waves
   (canary, then growing fractions) and stops the next wave when the error
   rate exceeds the configured threshold. Method: blast radius is reduced
   wave by wave instead of updating the whole fleet at once; the same
   mechanism is exercised by an automated error-threshold test.
2. **Idempotent updates by correlation_id.** Duplicate QoS-1 deliveries are
   recognised and never re-run an update. Method: the operation identity
   lives in the payload, not in transport-level deduplication.
3. **Signed delivery with negative tests.** A signed APT repository and an
   offline bundle reject wrong keys and tampered packages, and the bundle
   installs with `--network none`. Method: trust is anchored in `Signed-By`
   and detached signatures, and the failure cases are tested, not only the
   happy path.
4. **One-command demo.** `make demo` starts a broker, 10 simulated devices
   and one staged rollout; the recorded session finishes with 10/10 devices
   updated (`docs/demo/fleet-demo.cast`).

## ab-guard

5. **Deny beats stamp.** Even a valid guard stamp does not override the
   policy deny-list in the apt hook. Method: fail-closed precedence —
   prohibition outranks permission.
6. **Fixed root wrappers instead of sudo on the script.** Operators can run
   two named wrappers (rollback, resume) but cannot pass arguments, commands
   or health checks of their own. Method: attack surface is reduced to named
   operations with fixed behaviour; the systemd service runs unprivileged.
7. **A/B slots with verified rollback.** An update goes to the inactive slot,
   passes a health check, and only then becomes current; a failed check rolls
   back automatically. The same tests pass on a PC container and on Jetson.

## FB (Jetson Orin Nano)

8. **Measured accuracy and speed.** Fine-tuned model: TensorRT FP16 runs at
   26.6 fps end-to-end (1.31x PyTorch) at -0.47 pp mAP50-95; hybrid ball
   fallback on device reaches 34.7 fps in MAXN mode (3.12 fps/W).
9. **Measured false-positive rate.** Visual audit of sampled detections:
   PC hybrid precision 88.9 % (32 TP / 4 FP), on-device TRT precision
   91.2 % (31 TP / 3 FP). Method: save crops and annotated frames, label
   them, and report precision instead of a detection count.

## Working method

- Verification gates before every commit: tests first, then commit; secrets
  scanning (gitleaks) and shellcheck in CI; SBOM (Syft) and vulnerability
  scan (Trivy) attached to releases.
- Clean-room documentation: generic device names, documentation addresses,
  no operational data in public repositories.
