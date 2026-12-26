from __future__ import annotations

from dataclasses import dataclass

import pytest

from scheduler import cli
from scheduler.cli import ledger_commit_reason
from scheduler.ledger import MonthLedger
from scheduler.reconcile import STATUS_OK, SourceResult
from tests.conftest import at


@dataclass
class StubFacts:
    ledger: MonthLedger
    jobs_added: int = 0


def facts_for(loaded: str, cursor: str, jobs_added: int = 0) -> StubFacts:
    ledger = MonthLedger(month="2026-09", cursor=loaded)
    ledger.cursor = cursor
    return StubFacts(ledger=ledger, jobs_added=jobs_added)


@pytest.mark.parametrize(
    ("loaded", "cursor", "jobs_added", "results", "expected"),
    [
        # A tick that saw work always commits.
        ("2026-09-11T17:00:00Z", "2026-09-11T17:59:00Z", 3, [], "jobs"),
        # So does one that reconciled, because the ledger gained a comparison.
        (
            "2026-09-11T17:00:00Z",
            "2026-09-11T17:59:00Z",
            0,
            [SourceResult(source="github_org", status=STATUS_OK)],
            "reconciliation",
        ),
        # A quiet tick inside the heartbeat leaves the file alone, so the
        # workflow finds a clean git status and commits nothing.
        ("2026-09-11T17:30:00Z", "2026-09-11T17:59:00Z", 0, [], "none"),
        ("2026-09-11T17:00:00Z", "2026-09-11T18:00:00Z", 0, [], "none"),
        ("2026-09-11T16:59:00Z", "2026-09-11T18:00:00Z", 0, [], "heartbeat"),
    ],
)
def test_ledger_commit_cadence(loaded, cursor, jobs_added, results, expected):
    facts = facts_for(loaded, cursor, jobs_added)
    assert ledger_commit_reason(facts, results, 60) == expected


@pytest.mark.parametrize("field", ["loaded_cursor", "cursor"])
@pytest.mark.parametrize("bad", ["", "invalid", "2026-09-11T17:08:00"])
def test_an_unreadable_cursor_always_commits(field, bad):
    facts = facts_for("2026-09-11T17:00:00Z", "2026-09-11T17:10:00Z")
    setattr(facts.ledger, field, bad)
    assert ledger_commit_reason(facts, [], 60) == "heartbeat"


def test_a_fresh_month_file_records_the_cursor_it_loaded():
    ledger = MonthLedger(month="2026-09", cursor="2026-09-01T00:00:00Z")
    assert ledger.loaded_cursor == "2026-09-01T00:00:00Z"
    ledger.advance_cursor(60, scanned_through=at("2026-09-01T01:00:00Z"))
    assert ledger.cursor == "2026-09-01T00:59:00Z"
    assert ledger.loaded_cursor == "2026-09-01T00:00:00Z"


def test_unwritable_summary_preserves_publish_failure(
    tmp_path, monkeypatch, policy, capsys
):
    from tests.test_facts import FakeClient

    class Client(FakeClient):
        def list_org_variables(self, org):
            return {}

    def fail(*args, **kwargs):
        raise cli.publish_mod.PublishFailed("RUNTIME_STATE", [], OSError("offline"))

    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(cli, "_client", Client)
    monkeypatch.setattr(cli, "load_policy", lambda _: policy)
    monkeypatch.setattr(cli.reconcile_mod, "should_reconcile", lambda *_: False)
    monkeypatch.setattr(cli.publish_mod, "publish", fail)
    args = cli.build_parser().parse_args(["allocate", "--ledger-dir", str(tmp_path)])
    args.now = "2026-09-11T18:00:00Z"
    assert cli.cmd_allocate(args) == cli.EXIT_PUBLISH
    err = capsys.readouterr().err
    assert "offline" in err and "summary" in err
