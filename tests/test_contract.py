from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scheduler.contract import check

CONTROL_JOBS = {
    "a": "failure",
    "b": "failure",
    "c": "success",
    "guard_a": "skipped",
    "witness_a": "success",
    "witness_b": "success",
}


class ProbeClient:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.list_reads = 0
        self.run_reads: list[int] = []
        self.job_reads: list[int] = []
        self.title = "E4a probe"
        self.jobs = dict(CONTROL_JOBS)

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def dispatch_workflow(
        self, owner: str, repo: str, workflow: str, ref: str, **details: Any
    ) -> None:
        assert (owner, repo, workflow, ref) == (
            "example",
            "project",
            "contract-probe.yml",
            "main",
        )
        dispatch_id = details.get("inputs", {}).get("dispatch_id")
        if dispatch_id:
            self.title = f"E4a probe {dispatch_id}"

    def list_workflow_runs(
        self, owner: str, repo: str, workflow: str
    ) -> list[dict[str, Any]]:
        self.list_reads += 1
        earlier = {
            "id": 1,
            "event": "workflow_dispatch",
            "display_title": "E4a probe another-dispatch",
            "created_at": self.now.isoformat(),
            "status": "completed",
        }
        if self.list_reads == 1:
            return [earlier]
        return [
            earlier,
            {**earlier, "id": 2, "display_title": self.title, "status": "in_progress"},
        ]

    def get_run(self, owner: str, repo: str, run_id: int) -> dict[str, Any]:
        self.run_reads.append(run_id)
        return {
            "id": run_id,
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://example.test/probe/2",
        }

    def list_jobs(self, owner: str, repo: str, run_id: int) -> list[dict[str, str]]:
        self.job_reads.append(run_id)
        return [
            {"name": name, "conclusion": state} for name, state in self.jobs.items()
        ]


def test_waits_for_its_dispatch_then_polls_that_run() -> None:
    client = ProbeClient()
    result = check(
        client, "example", "project", now=lambda: client.now, sleep=client.sleep
    )
    assert result.ok
    assert result.run_id == 2
    assert client.list_reads == 2
    assert client.run_reads == client.job_reads == [2]


@pytest.mark.parametrize(("job", "conclusion"), [("b", "success"), ("c", "failure")])
def test_probe_controls_must_match(job: str, conclusion: str) -> None:
    client = ProbeClient()
    client.jobs[job] = conclusion
    result = check(
        client, "example", "project", now=lambda: client.now, sleep=client.sleep
    )
    assert not result.ok
    assert result.mismatches == [
        f"{job}: expected {CONTROL_JOBS[job]}, observed {conclusion}"
    ]


def test_probe_reports_the_discovered_run_on_timeout() -> None:
    client = ProbeClient()
    result = check(
        client,
        "example",
        "project",
        timeout_s=2,
        poll_s=1,
        now=lambda: client.now,
        sleep=client.sleep,
    )
    assert not result.ok
    assert result.run_id == 2
    assert "did not finish" in result.message
    assert client.job_reads == []
