#!/bin/bash
# Cloud Shell side of the reliability release (docs/28, docs/29). From a full
# (not shallow) clone of the release branch, in this order:
#   bash deploy/vm/cloudshell-release.sh check    # VM == live-baseline; records the live image
#   bash deploy/vm/cloudshell-release.sh build    # Cloud Build: image == production source, overlay, push, test
#   bash deploy/vm/cloudshell-release.sh apply    # copy to the VM, run the guarded apply (rolls back on failure)
#   bash deploy/vm/cloudshell-release.sh verify   # services, status files, scoring, budget
#   bash deploy/vm/cloudshell-release.sh watchdog # after verify: watchdog on the new image, resets a hung VM
# State lives in ~/jobradar-release. Nothing here prints a secret.
set -euo pipefail
PROJECT=jobradar-510801 ZONE=us-east1-b VM=jobradar-vm
REGISTRY=us-east1-docker.pkg.dev
REPO=$REGISTRY/$PROJECT/jobradar/worker
ANTHROPIC_VERSION=${ANTHROPIC_VERSION:-3}
SRC=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
STATE=$HOME/jobradar-release
BASELINE=(compose.yaml compose.workers.yaml cloud_io.py compact-jobs.sh)
mkdir -p "$STATE"

on_vm() {  # stdin: a script run as root on the VM; arguments become $1, $2, ...
  gcloud compute ssh "$VM" --zone "$ZONE" --project "$PROJECT" --tunnel-through-iap --quiet \
    --command "sudo bash -s -- $*"
}

check() {
  local live base ref cid
  live=$(on_vm <<'VM'
cd /opt/jobradar
sha256sum compose.yaml compose.workers.yaml cloud_io.py compact-jobs.sh
echo "image $(sed -n 's/^JOBRADAR_IMAGE=//p' .env)"
echo "units workers=$(systemctl is-active jobradar-workers) backup=$(systemctl is-active jobradar-backup.service) poll=$(systemctl is-active jobradar-poll.timer)"
VM
)
  echo "$live"
  if diff <(grep -E '^[0-9a-f]{64} ' <<<"$live") \
          <(cd "$SRC/deploy/vm/live-baseline" && sha256sum "${BASELINE[@]}"); then
    echo "OK: VM host files match deploy/vm/live-baseline"
  else
    echo "STOP: VM host files differ from deploy/vm/live-baseline"; exit 1
  fi
  base=$(sed -n 's/^image //p' <<<"$live")
  [[ "$base" == *@sha256:* ]] || { echo "STOP: live image is not a digest: $base"; exit 1; }
  echo "$base" > "$STATE/base-image"
  echo "OK: live image recorded; build checks its source in Cloud Build"
}

build() {
  # Cloud Shell's docker pull from Artifact Registry stalls, so the image work runs in Cloud Build.
  local base stamp rel ref src_ref results
  base=$(cat "$STATE/base-image")
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  rel=$STATE/release-$stamp
  results=gs://$PROJECT-jobradar-builds/release-$stamp
  python3 "$SRC/deploy/vm/package-reliability.py" "$rel"
  cat "$rel/OVERLAY"
  src_ref=$(sed -n 's/^PRODUCTION_SOURCE = "\([0-9a-f]*\)".*/\1/p' "$SRC/deploy/vm/package-reliability.py")
  rm -rf "$STATE/ref-src"; mkdir -p "$STATE/ref-src"
  git -C "$SRC" archive "$src_ref" src/jobradar | tar -x -C "$STATE/ref-src"
  (cd "$STATE/ref-src/src" && find jobradar \( -name '*.py' -o -name '*.mako' \) | LC_ALL=C sort | xargs sha256sum) \
    > "$rel/ref-manifest.txt"
  echo "Cloud Build: source check, overlay build, full suite (PostgreSQL 16, 384 MiB worker / 256 MiB database)..."
  gcloud builds submit "$rel" --project "$PROJECT" --config "$SRC/deploy/vm/cloudbuild-release.yaml" \
    --substitutions "_BASE=$base,_TAG=$REPO:reliability-$stamp,_RESULTS=$results" \
    --service-account "projects/$PROJECT/serviceAccounts/jobradar-builder@$PROJECT.iam.gserviceaccount.com" \
    --gcs-source-staging-dir "gs://$PROJECT-jobradar-builds/source" --suppress-logs --quiet ||
    { echo "STOP: Cloud Build failed; see its log in the Cloud console"; exit 1; }
  gcloud storage cp -q "$results/*" "$rel/"
  case "$(cat "$rel/build-status" 2>/dev/null)" in
    0) ;;
    3) head -20 "$rel/source-diff.txt"; echo "STOP: production image differs from $src_ref"; exit 1 ;;
    2) tail -40 "$rel/test-output.txt"; echo "STOP: candidate failed its tests; nothing was deployed"; exit 1 ;;
    *) echo "STOP: Cloud Build step failed before testing; see its log in the Cloud console"; exit 1 ;;
  esac
  grep -E '[0-9]+ passed' "$rel/test-output.txt" | tail -1
  ref=$(cat "$rel/candidate")
  [[ $(sed -n '4p' "$rel/linux-pg16-tests-passed.txt") == "$ref" ]] || { echo "STOP: evidence is not for $ref"; exit 1; }
  echo "$ref" > "$STATE/candidate"
  echo "$rel" > "$STATE/release-dir"
  echo "OK: candidate ready: $ref"
}

apply() {
  local ref base rel name
  ref=$(cat "$STATE/candidate"); base=$(cat "$STATE/base-image"); rel=$(cat "$STATE/release-dir")
  name=$(basename "$rel")
  tar -C "$(dirname "$rel")" -czf "$STATE/$name.tgz" "$name"
  gcloud compute scp "$STATE/$name.tgz" "$VM:/tmp/$name.tgz" --zone "$ZONE" --project "$PROJECT" \
    --tunnel-through-iap --quiet
  on_vm "$ref" "$base" "$ANTHROPIC_VERSION" "$name" <<'VM'
set -euo pipefail
ref=$1 base=$2 version=$3 name=$4
install -d -m 700 /opt/jobradar/releases
tar -xzf "/tmp/$name.tgz" -C /opt/jobradar/releases
rm -f "/tmp/$name.tgz"
curl -fsS -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])' \
  | docker login -u oauth2accesstoken --password-stdin us-east1-docker.pkg.dev >/dev/null
docker pull -q "$ref" >/dev/null
cd "/opt/jobradar/releases/$name"
bash apply-reliability.sh "$ref" "$base" "$version"
VM
}

verify() {
  on_vm <<'VM'
cd /opt/jobradar
echo "image $(sed -n 's/^JOBRADAR_IMAGE=//p' .env)"
echo "anthropic secret version $(cat anthropic-secret-version 2>/dev/null || echo unset)"
echo "budget lines in runtime.env: $(grep -c '^JOBRADAR_AI_DAILY_BUDGET_USD=' runtime.env)"
for u in jobradar-workers jobradar-recovery.timer jobradar-backup.timer jobradar-poll.timer; do
  echo "$u $(systemctl is-active "$u")"
done
docker compose ps --format '{{.Service}} {{.State}} {{.Status}}'
python3 - <<'PY'
import json, time
for name in ("worker", "listener"):
    try:
        s = json.load(open(f"/run/jobradar/status/{name}.json"))
        print(f"{name} status: {s.get('state', 'ok')}, {time.time() - s.get('checked_at', 0):.0f}s old, error={s.get('error')}")
    except Exception as exc:
        print(f"{name} status: missing ({type(exc).__name__})")
PY
journalctl -u jobradar-workers --since '-20min' --no-pager -o cat \
  | grep -E 'api.anthropic.com|rejected the credentials| ERROR ' | tail -4
journalctl -u jobradar-workers --since '-20min' --no-pager -o cat \
  | grep 'jobradar.worker: metrics' | tail -1 | grep -o '"ai": {[^}]*}' || echo "no metrics line yet (the first takes ~6 min)"
VM
}

watchdog() {
  # Lets the existing Cloud Run watchdog reset this one VM (no other compute rights).
  local ref runtime=jobradar-runtime@$PROJECT.iam.gserviceaccount.com
  ref=$(cat "$STATE/candidate")
  gcloud iam roles describe jobradarVmReset --project "$PROJECT" >/dev/null 2>&1 ||
    gcloud iam roles create jobradarVmReset --project "$PROJECT" --title='JobRadar VM reset' \
      --permissions=compute.instances.reset --stage=GA --quiet
  gcloud compute instances add-iam-policy-binding "$VM" --zone "$ZONE" --project "$PROJECT" \
    --member "serviceAccount:$runtime" --role "projects/$PROJECT/roles/jobradarVmReset" --quiet >/dev/null
  gcloud run jobs update jobradar-health --region us-east1 --project "$PROJECT" --image "$ref" \
    --update-env-vars "JOBRADAR_RESET_VM=$ZONE/$VM" --quiet
  gcloud run jobs execute jobradar-health --region us-east1 --project "$PROJECT" --wait --quiet
  gcloud storage cat "gs://$PROJECT-jobradar-health/host.json"; echo
  echo "Watchdog updated. It resets $VM only when host.json and progress.json are both 20+ minutes old."
}

case "${1:-}" in
  check|build|apply|verify|watchdog) "$1" ;;
  *) echo "usage: $0 check|build|apply|verify|watchdog"; exit 2 ;;
esac
