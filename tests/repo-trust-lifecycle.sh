#!/usr/bin/env bash
# Signed APT repo trust lifecycle: build -> client trusts the real key and
# installs -> client trusts a DIFFERENT key (rejected) -> a tampered .deb on
# an otherwise-trusted repo (rejected by hash mismatch). Run inside a plain
# Debian container (no systemd needed) by `make test-repo-trust`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== build the signed repo (fresh ephemeral key)"
bash scripts/build-signed-repo.sh >/tmp/build-repo.log 2>&1 || { cat /tmp/build-repo.log; exit 1; }

echo "== serve the repo over plain HTTP on loopback"
(cd dist/repo && exec python3 -m http.server 8000 --bind 127.0.0.1 >/tmp/httpd.log 2>&1) &
HTTPD_PID=$!
trap 'kill "$HTTPD_PID" 2>/dev/null || true' EXIT
for _ in $(seq 1 20); do
  curl -sf http://127.0.0.1:8000/dists/bookworm/InRelease >/dev/null && break
  sleep 0.5
done

echo "== phase 1: client trusts the real signing key -> update + install succeed"
cat > /etc/apt/sources.list.d/edge-fleet.sources <<EOF
Types: deb
URIs: http://127.0.0.1:8000
Suites: bookworm
Components: main
Signed-By: $ROOT/dist/repo/edge-fleet-signing-key.asc
EOF
apt-get update -o Dir::Etc::sourcelist="sources.list.d/edge-fleet.sources" -o Dir::Etc::sourceparts="-" -o APT::Get::List-Cleanup="0" >/tmp/apt-update-1.log 2>&1 \
  || { echo "FAIL: apt-get update with the correct key should succeed" >&2; cat /tmp/apt-update-1.log >&2; exit 1; }
apt-get install -y --no-install-recommends edge-fleet-demo-pkg >/tmp/apt-install-1.log 2>&1 \
  || { echo "FAIL: apt-get install from the correctly-signed, trusted repo should succeed" >&2; cat /tmp/apt-install-1.log >&2; exit 1; }
dpkg -s edge-fleet-demo-pkg >/dev/null
echo "install from correctly-signed/trusted repo: confirmed"
apt-get remove -y --purge edge-fleet-demo-pkg >/dev/null

# Clear cached (phase-1, genuinely-trusted) index files so a verification
# failure below can't silently fall back to stale-but-valid cached data.
rm -rf /var/lib/apt/lists/*

echo "== negative 1: client trusts a DIFFERENT (wrong) key -> update must fail"
WRONG_GNUPGHOME="$(mktemp -d)"
trap 'rm -rf "$WRONG_GNUPGHOME"' EXIT
cat > "$WRONG_GNUPGHOME/keyparams" <<'EOF'
%no-protection
Key-Type: RSA
Key-Length: 2048
Key-Usage: sign
Name-Real: Wrong Key (never used to sign anything)
Name-Email: wrong@example.internal
Expire-Date: 0
%commit
EOF
GNUPGHOME="$WRONG_GNUPGHOME" gpg --batch --generate-key "$WRONG_GNUPGHOME/keyparams" >/dev/null 2>&1
WRONG_KEYID="$(GNUPGHOME="$WRONG_GNUPGHOME" gpg --list-secret-keys --with-colons | awk -F: '/^sec/ {print $5; exit}')"
GNUPGHOME="$WRONG_GNUPGHOME" gpg --armor --export "$WRONG_KEYID" > /tmp/wrong-key.asc
rm -rf "$WRONG_GNUPGHOME"

cat > /etc/apt/sources.list.d/edge-fleet.sources <<EOF
Types: deb
URIs: http://127.0.0.1:8000
Suites: bookworm
Components: main
Signed-By: /tmp/wrong-key.asc
EOF
# apt-get update treats a failed signature as a WARNING (W:) and still
# exits 0 ("old indices used instead") unless *every* source fails and
# --error-on=any is passed — verified empirically, not assumed. The
# authoritative evidence is the NO_PUBKEY/verification-failure line itself,
# confirmed by apt-get install then failing to find the package at all
# (no index was ever trusted/downloaded for it).
apt-get update -o Dir::Etc::sourcelist="sources.list.d/edge-fleet.sources" -o Dir::Etc::sourceparts="-" >/tmp/apt-update-wrongkey.log 2>&1 || true
grep -qi "NO_PUBKEY\|not signed\|no key\|invalid signature\|cannot be authenticated\|couldn't be verified" /tmp/apt-update-wrongkey.log \
  || { echo "FAIL: rejection reason not recognised, inspect /tmp/apt-update-wrongkey.log" >&2; cat /tmp/apt-update-wrongkey.log >&2; exit 1; }
apt-get install -y --no-install-recommends edge-fleet-demo-pkg >/tmp/apt-install-wrongkey.log 2>&1 && {
  echo "FAIL: apt-get install must not find a package whose repo index was never trusted" >&2
  cat /tmp/apt-install-wrongkey.log >&2
  exit 1
}
echo "wrong-key repo rejected: confirmed (index not trusted, package not installable)"

echo "== negative 2: correct key, but the .deb on disk has been tampered with after signing"
cat > /etc/apt/sources.list.d/edge-fleet.sources <<EOF
Types: deb
URIs: http://127.0.0.1:8000
Suites: bookworm
Components: main
Signed-By: $ROOT/dist/repo/edge-fleet-signing-key.asc
EOF
apt-get update -o Dir::Etc::sourcelist="sources.list.d/edge-fleet.sources" -o Dir::Etc::sourceparts="-" >/tmp/apt-update-2.log 2>&1 \
  || { echo "FAIL: apt-get update with the correct key should still succeed before tampering" >&2; cat /tmp/apt-update-2.log >&2; exit 1; }

DEB_ON_DISK="$(find dist/repo/pool -name 'edge-fleet-demo-pkg_*.deb' | head -n1)"
printf 'X' | dd of="$DEB_ON_DISK" bs=1 seek=100 count=1 conv=notrunc status=none
echo "tampered 1 byte in $DEB_ON_DISK (indices/signature on disk are now stale, as a real MITM swap would be)"

apt-get install -y --no-install-recommends edge-fleet-demo-pkg >/tmp/apt-install-tampered.log 2>&1 && {
  echo "FAIL: apt-get install must reject a .deb whose bytes no longer match the signed Packages hash" >&2
  cat /tmp/apt-install-tampered.log >&2
  exit 1
}
grep -qi "hash sum mismatch\|size mismatch\|could not be fetched\|unable to fetch" /tmp/apt-install-tampered.log \
  || { echo "FAIL: rejection reason not recognised, inspect /tmp/apt-install-tampered.log" >&2; cat /tmp/apt-install-tampered.log >&2; exit 1; }
echo "tampered .deb (bytes don't match signed hash) rejected: confirmed"

echo "PASS repo-trust lifecycle"
