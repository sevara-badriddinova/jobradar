"""Independent Cloud Run watchdog. No database, migrations, or Telegram polling.

Run as a separate scheduled job: python -m jobradar.health. Cloud Storage holds
the incident state so failures of Neon cannot disable or reset alert deduplication.
"""

import html
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx

from jobradar.telegram import Telegram, TelegramError
from jobradar.runtime import status_ok

log = logging.getLogger(__name__)
STATE_OBJECT = "incident.json"
HUNG_VM = "The VM stopped responding (no host heartbeat for 20 minutes). The watchdog resets it, at most once an hour."


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def diagnosis(executions, now, *, stale_minutes=30, last_progress=None):
    """Three failed completed runs, or no recent successful completed scan."""
    ordered = sorted(executions, key=lambda e: e["createTime"], reverse=True)
    completed = [e for e in ordered if e.get("completionTime")]
    failed = lambda e: int(e.get("succeededCount", 0)) < int(e.get("taskCount", 1))
    if (len(completed) >= 3 and all(failed(e) for e in completed[:3])
            and (not last_progress or timestamp(last_progress) < timestamp(completed[0]["createTime"]))):
        return "The last three completed scans failed. Job notifications may be interrupted."
    # A successful Cloud Run execution can merely mean an overlap was skipped.
    # Only the worker's end-of-pipeline heartbeat proves the app made progress.
    if not last_progress or now - timestamp(last_progress) > timedelta(minutes=stale_minutes):
        return f"No successful scan has completed in the last {stale_minutes} minutes. The worker or scheduler may be stalled."
    return None


def worker_diagnosis(progress, now):
    # Older cycle heartbeats remain readable during a rolling deployment.
    if not isinstance(progress, dict):
        return diagnosis([], now, last_progress=progress)
    runtime = progress.get("runtime", {})
    if not isinstance(runtime, dict):
        return "Worker health record is invalid; app health is unknown."
    if not status_ok(runtime, now=now.timestamp(), max_age=1800):
        return "Worker health is missing, stale, or a required stage is stopped or stalled."
    if runtime.get("collection_stalled"):
        return "A collection exceeded its execution deadline."
    if runtime.get("listener") is not None:
        listener = runtime["listener"]
        if not 0 <= now.timestamp() - listener.get("checked_at", 0) <= 1800 or listener.get("error"):
            return "Telegram listener is stale or reporting connection errors."
    if runtime.get("notify_fail_streak", 0) >= 3:
        return "Telegram notification delivery is repeatedly failing."
    if runtime.get("matching_auth_paused"):
        return "The AI provider is rejecting the API key; matching is paused with work kept queued."
    if runtime.get("match_fail_streak", 0) >= 3 and not runtime.get("matching_budget_paused"):
        return "AI matching is repeatedly failing."
    if any(s.get("state") == "error" for s in runtime.get("stages", {}).values()):
        return "A pipeline stage is retrying errors; inspect worker logs."
    return None


def vm_hung(host, progress, now, *, stale_minutes=20):
    """True only when both independent VM writers went quiet: the host timer
    (host.json) and the worker heartbeat (progress.json). A missing host.json
    means the host timer is not deployed: never reset on that."""
    def stale(value):
        return now - timestamp(value) > timedelta(minutes=stale_minutes)
    try:
        host_stale = stale(host["at"])
    except (KeyError, TypeError, ValueError):
        return False
    try:
        return host_stale and stale(progress["completed_at"] if isinstance(progress, dict) else progress)
    except (KeyError, TypeError, ValueError, AttributeError):
        return host_stale


def reset_due(previous, now, *, cooldown_minutes=60):
    try:
        return now - timestamp(previous["reset_at"]) >= timedelta(minutes=cooldown_minutes)
    except (KeyError, TypeError, ValueError):
        return True


def backup_diagnosis(backup, now, *, max_age_hours=36):
    try:
        completed = timestamp(backup["completed_at"])
        valid = backup.get("archive_verified") and int(backup.get("bytes", 0)) > 0
        age = now - completed
        if valid and timedelta(0) <= age <= timedelta(hours=max_age_hours):
            return None
    except (KeyError, TypeError, ValueError):
        pass
    return f"No verified database backup completed in the last {max_age_hours} hours. Check the VM backup service."


class CloudHealth:
    def __init__(self, client, project, region, job, bucket, state_object=STATE_OBJECT):
        self.client, self.bucket = client, bucket
        self.state_object = state_object
        self.parent = f"projects/{project}/locations/{region}/jobs/{job}"
        response = client.get("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                              headers={"Metadata-Flavor": "Google"}, timeout=5)
        response.raise_for_status()
        self.headers = {"Authorization": "Bearer " + response.json()["access_token"]}

    def executions(self):
        response = self.client.get(f"https://run.googleapis.com/v2/{self.parent}/executions",
                                   params={"pageSize": 20}, headers=self.headers)
        response.raise_for_status()
        return response.json().get("executions", [])

    def read(self, *, state_object=None):
        name = state_object or self.state_object
        url = f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{quote(name, safe='')}"
        meta = self.client.get(url, headers=self.headers)
        if meta.status_code == 404:
            return {}, "0"
        meta.raise_for_status()
        generation = meta.json()["generation"]
        response = self.client.get(url, params={"alt": "media", "generation": generation}, headers=self.headers)
        response.raise_for_status()
        return response.json(), generation

    def write(self, state, generation):
        response = self.client.post(f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o",
            params={"uploadType": "media", "name": self.state_object, "ifGenerationMatch": generation},
            headers={**self.headers, "Content-Type": "application/json"}, content=json.dumps(state))
        if response.status_code == 412:
            return None  # another monitor claimed this incident
        response.raise_for_status()
        return response.json()["generation"]

    def progress(self):
        value = self.read(state_object="progress.json")[0]
        return value if "runtime" in value else value.get("completed_at")

    def host(self):
        return self.read(state_object="host.json")[0]

    def reset_vm(self, vm):
        """vm is "ZONE/NAME". A hard reset, like pressing the power button."""
        zone, name = vm.split("/")
        project = self.parent.split("/")[1]
        response = self.client.post(f"https://compute.googleapis.com/compute/v1/projects/{project}"
                                    f"/zones/{zone}/instances/{name}/reset", headers=self.headers)
        response.raise_for_status()


def record_progress(runtime=None):
    """Optional cloud heartbeat, called only after every requested stage finishes."""
    if not os.environ.get("JOBRADAR_HEALTH_BUCKET"):
        return
    with httpx.Client(timeout=15) as client:
        cloud = CloudHealth(client, os.environ["GOOGLE_CLOUD_PROJECT"],
            os.environ.get("JOBRADAR_REGION", "us-east1"),
            os.environ.get("JOBRADAR_POLL_JOB", "jobradar-poll"), os.environ["JOBRADAR_HEALTH_BUCKET"],
            state_object="progress.json")
        _, generation = cloud.read()
        cloud.write({"completed_at": datetime.now(UTC).isoformat(),
                     **({"runtime": runtime} if runtime is not None else {})}, generation)


def check(cloud, tg, chat_id, *, now=None, check_backups=False, vm=None):
    now = now or datetime.now(UTC)
    previous, generation = cloud.read()
    reset = False
    try:
        # The VM owns the pipeline. Retired Cloud Run executions are neither a
        # prerequisite for monitoring nor evidence of current VM health.
        progress = cloud.progress()
        if vm and vm_hung(cloud.host(), progress, now):
            # A hung VM never restarts itself; app stalls are the VM recovery timer's job.
            reason, reset = HUNG_VM, reset_due(previous, now)
        else:
            reason = worker_diagnosis(progress, now)
            if check_backups:
                backup_reason = backup_diagnosis(cloud.read(state_object="backup.json")[0], now)
                reason = " ".join(r for r in (reason, backup_reason) if r) or None
    except httpx.HTTPError:
        # A broken observation API must not be reported as healthy.
        reason = "The health monitor cannot read scan status from Google Cloud. App health is unknown."
    state = {"status": "down" if reason else "healthy", "reason": reason,
             "checked_at": now.isoformat(),
             **({"reset_at": now.isoformat()} if reset else
                {"reset_at": previous["reset_at"]} if "reset_at" in previous else {})}
    if not reset and previous.get("status") == state["status"] and previous.get("reason") == reason:
        log.info("health unchanged: %s", state["status"])
        return 0
    # Commit the claim before Telegram I/O. Conditional writes prevent duplicate
    # messages from overlapping monitor executions, without consulting Neon.
    claimed = cloud.write(state, generation)
    if claimed is None:
        return 0  # another monitor claimed this incident (and any reset)
    if reset:
        try:
            cloud.reset_vm(vm)
            reason += " It was reset just now."
        except httpx.HTTPError as exc:
            log.error("VM reset failed: %s", type(exc).__name__)
            reason += " The automatic reset failed; reset it in the Cloud console."
    if not previous and not reason:
        return 0  # establishing a healthy baseline is quiet
    body = ("🚨 <b>JobRadar needs attention</b>\n" + html.escape(reason) +
            "\nThis check runs independently of the job database. I’ll notify you when scans recover."
            if reason else "✅ <b>JobRadar recovered</b>\nThe scan pipeline and configured backup checks are healthy again.")
    try:
        tg.send_message(chat_id, body, max_attempts=1, http_timeout=10)
    except TelegramError as exc:
        if not exc.maybe_delivered:
            # Definite failure: retry the message next check, but keep the reset cooldown.
            cloud.write({**previous, **{k: state[k] for k in ("reset_at",) if k in state}}, claimed)
        # Unknown delivery stays claimed: never spam on a lost HTTP response.
        log.error("health alert delivery failed (%s); delivery uncertain=%s", type(exc).__name__, exc.maybe_delivered)
        return 1
    log.info("health transition delivered: %s", state["status"])
    return 0


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        with httpx.Client(timeout=15) as client:
            cloud = CloudHealth(client, os.environ["GOOGLE_CLOUD_PROJECT"],
                os.environ.get("JOBRADAR_REGION", "us-east1"),
                os.environ.get("JOBRADAR_POLL_JOB", "jobradar-poll"), os.environ["JOBRADAR_HEALTH_BUCKET"])
            return check(cloud, Telegram(os.environ["TELEGRAM_BOT_TOKEN"], client), os.environ["TELEGRAM_CHAT_ID"],
                         check_backups=os.environ.get("JOBRADAR_CHECK_BACKUPS") == "1",
                         vm=os.environ.get("JOBRADAR_RESET_VM"))
    except Exception as exc:
        # Never log tokens, connection strings, HTTP headers, or raw responses.
        log.error("health monitor failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
