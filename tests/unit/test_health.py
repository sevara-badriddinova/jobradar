from datetime import UTC, datetime, timedelta

import httpx
import pytest

from jobradar.health import CloudHealth, backup_diagnosis, check, diagnosis, worker_diagnosis
from jobradar.telegram import TelegramError

NOW = datetime(2026, 10, 14, 14, tzinfo=UTC)


def test_backup_requires_recent_complete_verified_archive():
    good = dict(completed_at=NOW.isoformat(), archive_verified=True, bytes=1234)
    assert backup_diagnosis(good, NOW) is None
    assert backup_diagnosis(good, NOW+timedelta(hours=37))
    assert backup_diagnosis({}, NOW)
    assert backup_diagnosis({**good, "archive_verified": False}, NOW)
    assert backup_diagnosis({**good, "completed_at": "invalid"}, NOW)
    assert backup_diagnosis({**good, "bytes": 0}, NOW)


def execution(minutes=1, success=True, complete=True):
    return dict(createTime=(NOW-timedelta(minutes=minutes+1)).isoformat(), taskCount=1,
                succeededCount=int(success), **({"completionTime": (NOW-timedelta(minutes=minutes)).isoformat()} if complete else {}))


def test_detects_failures_missing_runs_and_overlaps_without_progress():
    assert diagnosis([execution(i, False) for i in (1, 6, 11)], NOW, last_progress=(NOW-timedelta(minutes=12)).isoformat())
    assert diagnosis([], NOW)
    assert diagnosis([execution()], NOW)  # skip exits cannot fake a heartbeat
    assert diagnosis([execution(1, complete=False)], NOW)
    assert diagnosis([execution()], NOW, last_progress=(NOW-timedelta(minutes=31)).isoformat())
    assert diagnosis([execution()], NOW, last_progress=(NOW-timedelta(minutes=1)).isoformat()) is None
    assert diagnosis([execution(i, False) for i in (1, 6, 11)], NOW,
                     last_progress=(NOW-timedelta(minutes=1)).isoformat()) is None  # isolated board errors


class FakeCloud:
    def __init__(self):
        self.state, self.generation, self.runs, self.heartbeat = {}, "0", [], None
        self.conflict = False

    def read(self):
        return dict(self.state), self.generation

    def write(self, state, generation):
        if self.conflict or generation != self.generation:
            return None
        self.state, self.generation = dict(state), str(int(generation)+1)
        return self.generation

    def executions(self):
        return self.runs

    def progress(self):
        return self.heartbeat


class FakeTelegram:
    def __init__(self, error=None):
        self.messages, self.error = [], error

    def send_message(self, chat, body, **kwargs):
        if self.error:
            raise self.error
        self.messages.append(body)


def test_one_outage_and_one_recovery_across_repeated_checks():
    cloud, tg = FakeCloud(), FakeTelegram()
    for _ in range(3):
        assert check(cloud, tg, "42", now=NOW) == 0
    assert len(tg.messages) == 1 and "needs attention" in tg.messages[0]
    cloud.runs, cloud.heartbeat = [execution()], NOW.isoformat()
    for _ in range(3):
        check(cloud, tg, "42", now=NOW)
    assert len(tg.messages) == 2 and "recovered" in tg.messages[1]


def test_healthy_baseline_and_concurrent_claim_are_quiet():
    cloud, tg = FakeCloud(), FakeTelegram()
    cloud.runs, cloud.heartbeat = [execution()], NOW.isoformat()
    check(cloud, tg, "42", now=NOW)
    assert not tg.messages
    cloud.heartbeat, cloud.conflict = None, True
    check(cloud, tg, "42", now=NOW)
    assert not tg.messages


@pytest.mark.parametrize("uncertain", [False, True])
def test_delivery_failure_retries_only_when_definitely_not_delivered(uncertain):
    cloud, tg = FakeCloud(), FakeTelegram(TelegramError("failure", maybe_delivered=uncertain))
    assert check(cloud, tg, "42", now=NOW) == 1
    tg.error = None
    check(cloud, tg, "42", now=NOW)
    assert len(tg.messages) == (0 if uncertain else 1)


def test_gcs_generation_preconditions_and_no_database_access():
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.host == "metadata.google.internal":
            assert request.headers["Metadata-Flavor"] == "Google"
            return httpx.Response(200, json={"access_token": "test-token"})
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.method == "POST":
            assert request.url.params["ifGenerationMatch"] == "0"
            return httpx.Response(412)
        return httpx.Response(404)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        cloud = CloudHealth(client, "p", "r", "j", "b")
        assert cloud.read() == ({}, "0")
        assert cloud.write({"status": "down"}, "0") is None
    assert len(requests) == 3


def test_vm_watchdog_does_not_read_retired_cloud_run_executions():
    cloud, tg = FakeCloud(), FakeTelegram()
    cloud.heartbeat = NOW.isoformat()
    cloud.executions = lambda: pytest.fail("retired Cloud Run must not be queried")
    assert check(cloud, tg, "42", now=NOW) == 0
    assert not tg.messages


def test_stage_health_distinguishes_budget_idle_maintenance_and_real_failures():
    runtime = dict(checked_at=NOW.timestamp(), state="running", matching_budget_paused=True,
                   stages={"match-0": {"alive": True, "stalled": False, "state": "budget_paused"}})
    assert worker_diagnosis({"runtime": runtime}, NOW) is None
    runtime["stages"]["match-0"]["state"] = "maintenance"
    assert worker_diagnosis({"runtime": runtime}, NOW) is None
    runtime["stages"]["match-0"]["stalled"] = True
    assert worker_diagnosis({"runtime": runtime}, NOW)
    runtime["stages"]["match-0"]["stalled"] = False
    runtime["notify_fail_streak"] = 3
    assert "delivery" in worker_diagnosis({"runtime": runtime}, NOW)


def test_rejected_api_key_is_reported_by_name():
    runtime = dict(checked_at=NOW.timestamp(), state="running", matching_auth_paused=True,
                   stages={"match-0": {"alive": True, "stalled": False, "state": "auth_paused"}})
    assert "rejecting the API key" in worker_diagnosis({"runtime": runtime}, NOW)
    runtime["matching_auth_paused"] = False
    assert worker_diagnosis({"runtime": runtime}, NOW) is None


class HungCloud(FakeCloud):
    def __init__(self, host_at, progress_at):
        super().__init__()
        self.host_state = {"at": host_at.isoformat()} if host_at else {}
        self.heartbeat = {"completed_at": progress_at.isoformat()}
        self.resets, self.reset_error = [], None

    def host(self):
        return self.host_state

    def reset_vm(self, vm):
        if self.reset_error:
            raise self.reset_error
        self.resets.append(vm)


def test_hung_vm_is_reset_once_per_hour_with_one_message_each():
    old = NOW - timedelta(minutes=25)
    cloud, tg = HungCloud(old, old), FakeTelegram()
    for minutes in (0, 5, 55):
        check(cloud, tg, "42", now=NOW + timedelta(minutes=minutes), vm="us-east1-b/jobradar-vm")
    assert cloud.resets == ["us-east1-b/jobradar-vm"]
    assert len(tg.messages) == 1 and "reset just now" in tg.messages[0]
    check(cloud, tg, "42", now=NOW + timedelta(minutes=60), vm="us-east1-b/jobradar-vm")
    assert len(cloud.resets) == 2 and len(tg.messages) == 2


def test_no_reset_when_either_heartbeat_is_fresh_or_feature_is_off():
    old = NOW - timedelta(minutes=25)
    for cloud, vm in ((HungCloud(old, NOW), "z/vm"),          # host timer broken, app alive
                      (HungCloud(NOW, old), "z/vm"),          # app paused (backup), host alive
                      (HungCloud(None, old), "z/vm"),         # host timer not deployed yet
                      (HungCloud(old, old), None)):           # JOBRADAR_RESET_VM unset
        check(cloud, FakeTelegram(), "42", now=NOW, vm=vm)
        assert cloud.resets == []


def test_failed_reset_and_failed_alert_keep_the_cooldown():
    old = NOW - timedelta(minutes=25)
    cloud = HungCloud(old, old)
    cloud.reset_error = httpx.ConnectError("down")
    tg = FakeTelegram(TelegramError("no", maybe_delivered=False))
    check(cloud, tg, "42", now=NOW, vm="z/vm")
    assert cloud.state["reset_at"] == NOW.isoformat()
    cloud.reset_error, tg.error = None, None
    check(cloud, tg, "42", now=NOW + timedelta(minutes=5), vm="z/vm")
    assert cloud.resets == [] and "reset failed" not in tg.messages[0]
