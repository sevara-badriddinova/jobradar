#!/bin/bash
# Runs inside Cloud Build (gcr.io/cloud-builders/docker) from the packaged release
# directory: Cloud Shell's own docker pull from Artifact Registry stalls (Dec 1, 2026).
#   bash cloudbuild-release.sh BASE_IMAGE_DIGEST_REF NEW_TAG
# Always exits 0 after writing build-status, so the next step can upload the
# evidence and logs; cloudshell-release.sh decides from build-status.
set -uo pipefail
base=$1 tag=$2
status=1
trap 'echo "$status" > build-status; exit 0' EXIT
set -e

# 1. The live image must hold exactly PRODUCTION_SOURCE (ref-manifest.txt from Cloud Shell).
docker pull -q "$base" >/dev/null
cid=$(docker create "$base")
mkdir -p /tmp/base-src
docker cp "$cid:/app/.venv/lib/python3.12/site-packages/jobradar" /tmp/base-src/ >/dev/null
docker rm "$cid" >/dev/null
(cd /tmp/base-src && find jobradar \( -name '*.py' -o -name '*.mako' \) | LC_ALL=C sort | xargs sha256sum) > base-manifest.txt
if ! diff base-manifest.txt ref-manifest.txt > source-diff.txt; then
  echo "STOP: production image differs from PRODUCTION_SOURCE"; head -20 source-diff.txt; status=3; exit
fi
echo "OK: production image source matches PRODUCTION_SOURCE"

# 2. Overlay build and push; the test runs against the pushed digest.
docker build -q -f reliability.Dockerfile --build-arg "BASE_IMAGE=$base" -t "$tag" .
docker push "$tag" >/dev/null
ref=$(docker inspect -f '{{index .RepoDigests 0}}' "$tag")
echo "$ref" > candidate

# 3. The same Linux/PostgreSQL 16 gate as before, under production memory limits.
docker pull -q mirror.gcr.io/library/postgres:16-bookworm >/dev/null
docker tag mirror.gcr.io/library/postgres:16-bookworm postgres:16-bookworm
if bash test-reliability.sh "$ref" > test-output.txt 2>&1; then
  status=0
else
  tail -40 test-output.txt; status=2
fi
