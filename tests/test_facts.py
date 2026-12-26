from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from scheduler import facts as facts_mod
from scheduler.github import GitHubError
from scheduler.ledger import MonthLedger
from tests.conftest import at, make_record


@pytest.mark.parametrize(
    ("age_s", "expected"),
    [
        (0, facts_mod.NORMAL),
        (29 * 60, facts_mod.NORMAL),
        (30 * 60, facts_mod.DEGRADED),
        (23 * 3600, facts_mod.DEGRADED),
        (24 * 3600, facts_mod.DEGRADED),
        (24 * 3600 + 1, facts_mod.STALE),
    ],
)
def test_staleness_thresholds(policy, age_s, expected):
    assert facts_mod.staleness_for(age_s, policy) == expected


def test_trailing_read_failures_are_consecutive_only():
    reads = [
        {"github": False, "archbox": True},
        {"github": True, "archbox": False},
    ]
    assert facts_mod._trailing_failures(reads, "github") == 0
    assert facts_mod._trailing_failures(reads, "archbox") == 1
    reads = [{"github": False}, {"github": False}]
    assert facts_mod._trailing_failures(reads, "github") == 2


class FakeClient:
    """Enough of the REST surface for one tick, with the scan window recorded."""

    def __init__(self, *, state=None, repos=None, fail_repos=False):
        self.state = state
        self.repos = repos if repos is not None else []
        self.fail_repos = fail_repos
        self.created_since: list[str] = []
        self.listed: list[str] = []

    def get_org_variable(self, org, name):
        return None if self.state is None else json.dumps(self.state)

    def list_org_repos(self, org):
        if self.fail_repos:
            raise GitHubError(500, "/orgs", "boom")
        return self.repos

    def get_repo(self, owner, repo):
        raise AssertionError("no personal repositories in these fixtures")

    def list_runs(self, owner, repo, created_since):
        self.created_since.append(created_since)
        self.listed.append(f"{owner}/{repo}")
        return []

    def list_jobs(self, owner, repo, run_id):
        return []

    def list_org_runners(self, org):
        return []


def _collect(policy, tmp_path, client, now="2026-09-11T18:00:00Z"):
    return facts_mod.collect_facts(at(now), policy, client, tmp_path)


def _write_ledger(tmp_path, cursor):
    MonthLedger(month="2026-09", cursor=cursor).write(tmp_path)


def test_a_clean_scan_of_a_quiet_org_reports_normal_staleness(policy, tmp_path):
    """A tick whose scan succeeded is fresh by definition: the cursor is old
    because nothing ran, not because the accounting fell behind."""
    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    facts = _collect(policy, tmp_path, FakeClient())
    assert facts.staleness == facts_mod.NORMAL
    assert facts.cursor_age_s == 60.0
    assert facts.scan_ok is True


def test_a_failed_scan_keeps_the_cursor_and_its_real_age(policy, tmp_path):
    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    facts = _collect(policy, tmp_path, FakeClient(fail_repos=True))
    assert facts.ledger.cursor == "2026-09-11T12:00:00Z"
    assert facts.cursor_age_s == 6 * 3600
    assert facts.staleness == facts_mod.DEGRADED
    assert facts.scan_ok is False


def test_a_published_state_cursor_overrides_an_older_ledger_file(policy, tmp_path):
    """The state is written every tick; the file only on the heartbeat. Without
    this a publish-mode allocator would rescan back to the file's cursor."""
    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    client = FakeClient(
        state={
            "cursor": "2026-09-11T17:30:00Z",
            "dry_run": False,
            "jobs_added": 0,
            "cursor_base": sha256((tmp_path / "2026-09.json").read_bytes()).hexdigest(),
        },
        repos=[{"full_name": "pbkimdev/mantra", "private": True}],
    )
    _collect(policy, tmp_path, client)
    # 17:30 minus the 60-minute overlap, not 12:00 minus it.
    assert client.created_since == ["2026-09-11T16:30:00Z"]


def test_a_dry_run_state_cursor_is_not_authority(policy, tmp_path):
    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    client = FakeClient(
        state={
            "cursor_base": sha256((tmp_path / "2026-09.json").read_bytes()).hexdigest(),
            "cursor": "2026-09-11T17:30:00Z",
            "dry_run": True,
            "jobs_added": 0,
        },
        repos=[{"full_name": "pbkimdev/mantra", "private": True}],
    )
    _collect(policy, tmp_path, client)
    assert client.created_since == ["2026-09-11T11:00:00Z"]


def test_the_state_cursor_never_rewinds_the_ledger(policy, tmp_path):
    _write_ledger(tmp_path, "2026-09-11T17:00:00Z")
    client = FakeClient(
        state={
            "cursor_base": sha256((tmp_path / "2026-09.json").read_bytes()).hexdigest(),
            "cursor": "2026-09-11T09:00:00Z",
            "dry_run": False,
            "jobs_added": 0,
        },
        repos=[{"full_name": "pbkimdev/mantra", "private": True}],
    )
    _collect(policy, tmp_path, client)
    assert client.created_since == ["2026-09-11T16:00:00Z"]


def test_an_excluded_repository_is_never_listed(policy, tmp_path):
    """The scheduler's own jobs are public (native 0) and never routed, so they
    move no budget and no share. Scanning them would only make every tick see
    the previous tick's allocate job and force a ledger commit."""
    assert "pbkimdev/runtime-scheduler" in policy.ledger.exclude_repos
    _write_ledger(tmp_path, "2026-09-11T17:50:00Z")
    client = FakeClient(
        repos=[
            {"full_name": "pbkimdev/mantra", "private": True},
            {"full_name": "pbkimdev/runtime-scheduler", "private": False},
        ]
    )
    facts = _collect(policy, tmp_path, client)
    assert client.listed == ["pbkimdev/mantra"]
    assert facts.repos_scanned == 1


@pytest.mark.parametrize(
    "state",
    [[1], {"reads": [None]}, {"reads": 3}, {"dry_run": False, "cursor": "invalid"}],
)
def test_invalid_state_fields_do_not_block_a_fresh_scan(policy, tmp_path, state):
    client = FakeClient(
        state=state, repos=[{"full_name": "pbkimdev/fixture", "private": True}]
    )
    facts = _collect(policy, tmp_path, client)
    assert client.created_since == ["2026-08-31T23:00:00Z"]
    assert facts.scan_ok
    assert len(facts.reads) == 1


def test_a_partial_scan_preserves_the_cursor_and_keeps_successful_jobs(
    policy, tmp_path
):
    class PartialClient(FakeClient):
        def list_runs(self, owner, repo, created_since):
            if repo == "down":
                raise GitHubError(500, "/runs", "offline")
            return [{"id": 7, "status": "completed", "event": "push"}]

        def list_jobs(self, owner, repo, run_id):
            return [
                {
                    "id": 9,
                    "name": "build",
                    "labels": ["ubuntu-latest"],
                    "started_at": "2026-09-11T17:50:00Z",
                    "completed_at": "2026-09-11T17:51:00Z",
                }
            ]

    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    client = PartialClient(
        repos=[
            {"full_name": f"{policy.repos.org}/{name}", "private": True}
            for name in ("up", "down")
        ]
    )
    facts = _collect(policy, tmp_path, client)
    assert not facts.scan_ok
    assert facts.jobs_added == 1
    assert facts.ledger.cursor == "2026-09-11T12:00:00Z"
    assert facts.staleness == facts_mod.DEGRADED


@pytest.mark.parametrize("added", [1, None, False, 0.0])
def test_uncommitted_jobs_do_not_skip_the_missing_ledger_interval(
    policy, tmp_path, added
):
    _write_ledger(tmp_path, "2026-09-11T12:00:00Z")
    client = FakeClient(
        state={
            "cursor_base": sha256((tmp_path / "2026-09.json").read_bytes()).hexdigest(),
            "cursor": "2026-09-11T17:30:00Z",
            "dry_run": False,
            "jobs_added": added,
        },
        repos=[{"full_name": f"{policy.repos.org}/example", "private": True}],
    )
    _collect(policy, tmp_path, client)
    assert client.created_since == ["2026-09-11T11:00:00Z"]


def test_month_rollover_keeps_an_older_unfinished_run(policy, tmp_path):
    class Rollover(FakeClient):
        def list_runs(self, owner, repo, created_since):
            created = "2026-09-30T20:30:00Z"
            if created_since > created:
                return []
            return [
                {"id": 1, "created_at": created, "status": "completed", "event": "push"}
            ]

        def list_jobs(self, owner, repo, run_id):
            return [
                {
                    "id": 1,
                    "started_at": "2026-09-30T20:30:00Z",
                    "completed_at": "2026-10-01T00:03:00Z",
                    "labels": ["ubuntu-latest"],
                },
                {
                    "id": 2,
                    "started_at": "2026-09-30T20:30:00Z",
                    "completed_at": "2026-09-30T23:55:00Z",
                    "labels": ["ubuntu-latest"],
                },
            ]

    _write_ledger(tmp_path, "2026-09-30T20:29:00Z")
    client = Rollover(
        repos=[{"full_name": f"{policy.repos.org}/example", "private": True}]
    )
    facts = _collect(policy, tmp_path, client, now="2026-10-01T00:15:00Z")
    assert list(facts.ledger.jobs) == ["1:1:1"]
    assert facts.jobs_added == 2
    facts.save_ledgers(tmp_path)
    prior = MonthLedger.load(tmp_path, "2026-09", at("2026-09-01T00:00:00Z"))
    assert list(prior.jobs) == ["1:1:2"]
    assert (
        _collect(policy, tmp_path, client, now="2026-10-01T00:30:00Z").jobs_added == 0
    )


def test_bad_prior_ledger_does_not_hide_rollover_scan_failure(policy, tmp_path):
    (tmp_path / "2026-09.json").write_text("{")
    client = FakeClient(
        repos=[{"full_name": f"{policy.repos.org}/example", "private": True}]
    )
    facts = _collect(policy, tmp_path, client, now="2026-10-01T00:15:00Z")
    assert client.created_since == ["2026-09-30T23:00:00Z"]
    assert not facts.scan_ok
    assert facts.warnings
    assert facts.ledger.cursor == "2026-10-01T00:00:00Z"


@pytest.mark.parametrize("restored", [False, True])
def test_foreign_cursor_cannot_skip_unseen_jobs(policy, tmp_path, restored):
    if restored:
        _write_ledger(tmp_path, "2026-09-10T10:00:00Z")
    client = FakeClient(
        repos=[{"full_name": "pbkimdev/fixture", "private": True}],
        state={
            "cursor": "2026-09-11T17:30:00Z",
            "jobs_added": 0,
            "dry_run": False,
            "cursor_base": "other",
        },
    )
    _collect(policy, tmp_path, client)
    assert client.created_since == [
        "2026-09-10T09:00:00Z" if restored else "2026-08-31T23:00:00Z"
    ]


def test_month_boundary_retains_protection_without_carrying_spend(policy, tmp_path):
    stamp = "2026-09-30T23:55:00Z"
    prior = MonthLedger(
        month="2026-09", cursor=stamp, drift_alert_until="2026-10-01T23:45:00Z"
    )
    for key in ("a", "b", "c"):
        prior.add(make_record(key=key, completed_at=stamp, infra=True, native=42))
    prior.write(tmp_path)
    for tick in ("2026-10-01T00:05:00Z", "2026-10-01T00:20:00Z"):
        facts = _collect(policy, tmp_path, FakeClient(), now=tick)
        assert facts.ledger.drift_alert_active(at(tick))
        assert facts.ledger.native_used("github") == 0
        assert facts.provider_states["github"].circuit == "open"
        facts_mod.refresh_budgets(facts, policy)
        assert facts.provider_states["github"].circuit == "open"
        facts.ledger.write(tmp_path)


@pytest.mark.parametrize("threshold", [1, 3, 5])
def test_consecutive_failure_window_follows_policy(policy, tmp_path, threshold):
    policy = replace(
        policy, circuit=replace(policy.circuit, trip_read_failures=threshold)
    )
    client = FakeClient(fail_repos=True)
    for n in range(1, threshold + 2):
        facts = _collect(policy, tmp_path, client, now=f"2026-09-11T18:{n:02d}:00Z")
        assert len(facts.reads) == min(n, threshold)
        assert facts.read_failures["github"] == min(n, threshold)
        client.state = {"reads": facts.reads}
    client.fail_repos = False
    recovered = _collect(policy, tmp_path, client, now="2026-09-11T18:10:00Z")
    assert recovered.read_failures["github"] == 0


def test_org_reconciliation_excludes_private_personal_names(policy, tmp_path):
    class Personal(FakeClient):
        def get_repo(self, owner, repo):
            return {"full_name": f"{owner}/{repo}", "private": True}

    policy = replace(policy, repos=replace(policy.repos, personal=("other/tools",)))
    client = Personal(
        repos=[
            {"full_name": f"{policy.repos.org.upper()}/shared", "private": True},
            {"full_name": f"{policy.repos.org}/tools", "private": False},
        ]
    )
    facts = _collect(policy, tmp_path, client)
    assert facts.private_repos == {"shared"}
    assert "other/tools" in client.listed


def test_older_unreadable_lookback_month_prevents_cursor_advance(policy, tmp_path):
    policy = replace(policy, margins=replace(policy.margins, peak_lookback_days=60))
    (tmp_path / "2026-07.json").write_text("{")
    _write_ledger(tmp_path, "2026-09-10T02:00:00Z")
    facts = _collect(policy, tmp_path, FakeClient())
    assert facts.staleness == facts_mod.STALE
    assert facts.ledger.cursor == "2026-09-10T02:00:00Z"
    assert facts.read_failures["github"] == 1
    assert any("2026-07" in s for s in facts.warnings)


def test_rollover_counts_age_of_a_still_running_job(policy, tmp_path):
    class Running(FakeClient):
        def list_runs(self, owner, repo, created_since):
            return [
                {"id": 1, "created_at": "2026-09-29T21:00:00Z", "status": "in_progress"}
            ]

    _write_ledger(tmp_path, "2026-09-29T20:59:00Z")
    client = Running(
        repos=[{"full_name": f"{policy.repos.org}/example", "private": True}]
    )
    facts = _collect(policy, tmp_path, client, now="2026-10-01T00:05:00Z")
    assert facts.staleness == facts_mod.STALE
    assert facts.ledger.cursor == "2026-10-01T00:00:00Z"


def test_no_archbox_inventory_without_recipient(policy, tmp_path):
    linux = policy.families["linux"]
    families = dict(policy.families)
    families["linux"] = replace(
        linux,
        capable=("github", "blacksmith"),
        labels={"github": "g", "blacksmith": "b"},
    )
    client = FakeClient()

    def unexpected(*args):
        raise AssertionError("unused inventory")

    client.list_org_runners = unexpected
    facts = _collect(replace(policy, families=families), tmp_path, client)
    assert facts.idle_archbox == 0 and facts.scan_ok


def test_month_boundary_does_not_reset_unread_age(policy, tmp_path):
    _write_ledger(tmp_path, "2026-09-28T17:00:00Z")
    facts = _collect(
        policy, tmp_path, FakeClient(fail_repos=True), now="2026-10-01T00:05:00Z"
    )
    assert facts.staleness == facts_mod.STALE


def test_rolling_windows_span_months_without_carrying_spend(policy, tmp_path):
    prior = MonthLedger(month="2026-09", cursor="2026-09-30T23:55:00Z")
    prior.add(
        make_record(
            key="a",
            started_at="2026-09-30T23:50:00Z",
            completed_at="2026-09-30T23:54:00Z",
            native=108,
            latency_s=321,
        )
    )
    prior.write(tmp_path)
    facts = _collect(policy, tmp_path, FakeClient(), now="2026-10-01T00:05:00Z")
    assert facts.pressure["github"] == 321
    assert facts.provider_states["github"].budget.margin == 108
    assert facts.provider_states["github"].budget.used == 0
    facts.ledger.write(tmp_path)
    facts = _collect(policy, tmp_path, FakeClient(), now="2026-10-03T00:05:00Z")
    assert facts.pressure["github"] is None
    assert facts.provider_states["github"].budget.margin == 108
