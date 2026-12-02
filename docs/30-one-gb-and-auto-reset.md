# Staying on the free 1 GB VM: tighter memory and automatic reset — December 1, 2026

Status: **in the repo, not deployed.** Ships with the docs/28 + docs/29 release.

## Why

Between about Nov 28 and Dec 1 the e2-micro (969 MiB) froze and needed a manual
`gcloud compute instances reset`. The container limits added up to 896 MiB
(worker 512, PostgreSQL 256, listener 128), each with as much again in swap, on
top of the OS and Docker. Under load the host swapped to pd-standard until even
the heartbeat stopped. Google never restarts a VM that is hung but still RUNNING.

The VM was resized to e2-small (2 GB, ≈ $12/month) on Dec 1. This change makes
the free e2-micro dependable instead, so the VM can go back to it.

## Change

- **Worker memory** (`compose.workers.yaml`): 384 MiB, no swap (was 512 + 512 swap);
  collection concurrency 1 (was 2). Measured peak is ~320 MiB with a 78 MB board.
  Total caps are 768 MiB, leaving ~200 MiB for the host. An over-limit worker is
  killed and restarted by systemd/recovery instead of dragging the VM into swap.
  The release test (`test-reliability.sh`) and `tests/load/vm_limits.py` use the
  same 384 MiB limit.
- **Host heartbeat**: `jobradar-heartbeat.timer` runs `cloud_io.py heartbeat` every
  5 minutes, writing `host.json` to the health bucket. It needs no Docker or app.
  `apply-reliability.sh` enables it after a successful apply.
- **Automatic reset** (`jobradar.health`, Cloud Run `jobradar-health`): with
  `JOBRADAR_RESET_VM=us-east1-b/jobradar-vm`, the watchdog resets the VM when
  **both** `host.json` and `progress.json` are more than 20 minutes old, at most
  once per 60 minutes, and sends one Telegram message per reset. A fresh host
  heartbeat (e.g. workers paused for a backup) or a fresh worker heartbeat (e.g.
  the host timer broke) prevents a reset. A missing `host.json` never resets.
  The runtime service account gets only `compute.instances.reset`, on this VM.

## Deploy

After `check`, `build`, `apply`, `verify` (docs/29):

```sh
bash deploy/vm/cloudshell-release.sh watchdog
```

Then, back to the free machine (about 2 minutes of downtime; PostgreSQL and the
workers start on boot):

```sh
gcloud compute instances stop jobradar-vm --zone us-east1-b
gcloud compute instances set-machine-type jobradar-vm --zone us-east1-b --machine-type e2-micro
gcloud compute instances start jobradar-vm --zone us-east1-b
```

Watch the first day: `journalctl -u jobradar-workers | grep -i oom`, and
`docker stats --no-stream`. Repeated worker OOM kills mean 384 MiB is too tight
for some board; lower `--byte-budget-mb` before raising the limit.
