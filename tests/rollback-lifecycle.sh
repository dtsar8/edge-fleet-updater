#!/usr/bin/env bash
# Stage 2.4 rollback lifecycle: build a signed APT repo containing demo
# packages 1.0.0 (NOTE "healthy") and 1.1.0 (NOTE "broken"), install 1.0.0
# from it, then run tests/rollback_driver.py: the driver targets 1.1.0,
# the install of the broken 1.1.0 succeeds but the health check fails,
# core must roll back to 1.0.0. Fully offline (file:// repo only).
# Run inside the repo-test container (make test-rollback).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

WORK="$(mktemp -d)"
# GNUPGHOME deliberately lives OUTSIDE the (possibly bind-mounted) repo tree:
# same reason as scripts/build-signed-repo.sh -- bind-mounted paths report
# every file as owned by a fixed uid regardless of the real uid, which makes
# gpg-agent refuse to start ("unsafe ownership").
GNUPGHOME="$WORK/gnupg"
cleanup() {
  gpgconf --kill gpg-agent 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$GNUPGHOME"
chmod 700 "$GNUPGHOME"
export GNUPGHOME

echo "== generate ephemeral signing key (test-only, this run only)"
# %no-protection: no passphrase/pinentry, so this runs unattended in CI
# with no TTY (same pattern as scripts/build-signed-repo.sh).
cat > "$GNUPGHOME/keyparams" <<'EOF'
%no-protection
Key-Type: RSA
Key-Length: 4096
Key-Usage: sign
Name-Real: Edge Fleet Updater Test Signing Key
Name-Comment: ephemeral, CI-only, never committed
Name-Email: ci@example.internal
Expire-Date: 0
%commit
EOF
gpg --batch --generate-key "$GNUPGHOME/keyparams"
KEYID="$(gpg --list-secret-keys --with-colons | awk -F: '/^sec/ {print $5; exit}')"
if [ -z "$KEYID" ]; then
  echo "FAIL: could not determine the generated key's ID" >&2
  exit 1
fi
echo "ephemeral keyid: $KEYID"

echo "== build demo debs (1.0.0 = healthy NOTE, 1.1.0 = broken NOTE)"
cp -a demo-package "$WORK/pkg100"
# Marker lives under /usr/share/<pkg>/, NOT /usr/share/doc/<pkg>/: docker
# images exclude /usr/share/doc/* at dpkg level (path-exclude in the base
# image's dpkg config), so a doc-dir marker never reaches the system.
mkdir -p "$WORK/pkg100/usr/share/edge-fleet-demo-pkg"
printf 'healthy\n' > "$WORK/pkg100/usr/share/edge-fleet-demo-pkg/NOTE"
if ! grep -qx healthy "$WORK/pkg100/usr/share/edge-fleet-demo-pkg/NOTE"; then
  echo "FAIL: v1.0.0 NOTE must contain exactly 'healthy'" >&2
  exit 1
fi
dpkg-deb --build --root-owner-group "$WORK/pkg100" "$WORK/edge-fleet-demo-pkg_1.0.0_all.deb"

cp -a demo-package "$WORK/pkg110"
sed -i 's/^Version: 1\.0\.0$/Version: 1.1.0/' "$WORK/pkg110/DEBIAN/control"
mkdir -p "$WORK/pkg110/usr/share/edge-fleet-demo-pkg"
printf 'broken\n' > "$WORK/pkg110/usr/share/edge-fleet-demo-pkg/NOTE"
if ! grep -qx broken "$WORK/pkg110/usr/share/edge-fleet-demo-pkg/NOTE"; then
  echo "FAIL: v1.1.0 NOTE must contain 'broken'" >&2
  exit 1
fi
dpkg-deb --build --root-owner-group "$WORK/pkg110" "$WORK/edge-fleet-demo-pkg_1.1.0_all.deb"

V100="$(dpkg-deb -f "$WORK/edge-fleet-demo-pkg_1.0.0_all.deb" Version)"
V110="$(dpkg-deb -f "$WORK/edge-fleet-demo-pkg_1.1.0_all.deb" Version)"
if [ "$V100" != "1.0.0" ] || [ "$V110" != "1.1.0" ]; then
  echo "FAIL: built deb versions wrong: $V100 / $V110" >&2
  exit 1
fi

echo "== build reprepro repo (one distribution per version: reprepro keeps"
echo "   only the newest version per distribution, so 1.0.0 and 1.1.0 each get"
echo "   their own distribution; the client subscribes to both suites, which"
echo "   is what keeps the previous version installable for rollback)"
mkdir -p "$WORK/repo/conf"
cat > "$WORK/repo/conf/distributions" <<EOF
Codename: bookworm-v100
Architectures: amd64 arm64
Components: main
Description: edge-fleet-updater demo repo, package version 1.0.0
SignWith: $KEYID

Codename: bookworm-v110
Architectures: amd64 arm64
Components: main
Description: edge-fleet-updater demo repo, package version 1.1.0
SignWith: $KEYID
EOF
reprepro -b "$WORK/repo" includedeb bookworm-v100 "$WORK/edge-fleet-demo-pkg_1.0.0_all.deb"
reprepro -b "$WORK/repo" includedeb bookworm-v110 "$WORK/edge-fleet-demo-pkg_1.1.0_all.deb"
reprepro -b "$WORK/repo" list bookworm-v100 edge-fleet-demo-pkg
reprepro -b "$WORK/repo" list bookworm-v110 edge-fleet-demo-pkg
gpg --armor --export "$KEYID" > "$WORK/repo/edge-fleet-signing-key.asc"

# apt's file:// methods run under the unprivileged _apt user: $WORK must be
# world-traversable (same gotcha as tests/offline-bundle-lifecycle.sh).
chmod -R o+rX "$WORK"

echo "== client apt source (deb822, file:// repo)"
mkdir -p /etc/apt/sources.list.d
cat > /etc/apt/sources.list.d/edge-fleet-updater.sources <<EOF
Types: deb
URIs: file://$WORK/repo
Suites: bookworm-v100 bookworm-v110
Components: main
Signed-By: $WORK/repo/edge-fleet-signing-key.asc
EOF
rm -rf /var/lib/apt/lists/*
apt-get update -o Dir::Etc::sourcelist="sources.list.d/edge-fleet-updater.sources" -o Dir::Etc::sourceparts="-" >/tmp/rollback-apt-update.log 2>&1 \
  || { echo "FAIL: apt-get update with the file:// repo should succeed" >&2; cat /tmp/rollback-apt-update.log >&2; exit 1; }

echo "== install demo 1.0.0 from the signed repo"
apt-get install -y --no-install-recommends edge-fleet-demo-pkg=1.0.0 >/tmp/rollback-apt-install.log 2>&1 \
  || { echo "FAIL: apt-get install edge-fleet-demo-pkg=1.0.0 should succeed" >&2; cat /tmp/rollback-apt-install.log >&2; exit 1; }
VER="$(dpkg-query -W -f='${Version}' edge-fleet-demo-pkg 2>/dev/null || true)"
if [ "$VER" != "1.0.0" ]; then
  echo "FAIL: installed version is '$VER', expected 1.0.0" >&2
  exit 1
fi
if ! grep -qx healthy /usr/share/edge-fleet-demo-pkg/NOTE; then
  echo "FAIL: installed package NOTE is not 'healthy'" >&2
  exit 1
fi
echo "demo 1.0.0 installed (version + NOTE healthy)"

echo "== run rollback driver (targets broken 1.1.0; verify fails; rollback to 1.0.0)"
python3 tests/rollback_driver.py "$WORK/repo"

echo "== confirm rollback actually restored 1.0.0"
VER="$(dpkg-query -W -f='${Version}' edge-fleet-demo-pkg 2>/dev/null || true)"
if [ "$VER" != "1.0.0" ]; then
  echo "FAIL: after rollback expected version 1.0.0, got '$VER'" >&2
  exit 1
fi
if ! grep -qx healthy /usr/share/edge-fleet-demo-pkg/NOTE; then
  echo "FAIL: after rollback NOTE is not 'healthy'" >&2
  exit 1
fi
echo "PASS rollback lifecycle"
