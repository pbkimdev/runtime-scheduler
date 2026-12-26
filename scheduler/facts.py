"""One tick's fact collection: the ledger increment, runner inventory, the
previous decision's read outcomes, and the staleness verdict."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import eligibility
from .github import GitHubClient, GitHubError
from .ledger import MonthLedger, build_record, format_ts, parse_ts
from .pacing import month_bounds, month_key
from .policy import PROVIDERS, Policy
from .policy import ROUTE_VARIABLES as ROUTE_VARIABLES

STATE_VARIABLE = "RUNTIME_STATE"

NORMAL = "normal"
DEGRADED = "degraded"
STALE = "stale"


@dataclass
class Facts:
    now: datetime
    month: str
    month_start: datetime
    ledger: MonthLedger
    provider_states: dict[str, eligibility.ProviderState]
    staleness: str
    cursor_age_s: float
    reads: list[dict[str, Any]]
    pressure: dict[str, float | None]
    previous_state: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    repos_scanned: int = 0
    # Bare repository names that GitHub bills for, keyed the way the usage
    # report keys them. Reconciliation needs this to compare like with like.
    private_repos: set[str] = field(default_factory=set)
    runs_scanned: int = 0
    jobs_added: int = 0
    read_failures: dict[str, int] = field(default_factory=dict)
    idle_archbox: int = 0
    scan_ok: bool = True
    previous_ledger: MonthLedger | None = None
    rolling: MonthLedger | None = None

    def save_ledgers(self, directory: Path) -> None:
        if self.previous_ledger and self.previous_ledger.dirty:
            self.previous_ledger.write(directory)
        self.ledger.write(directory)


def staleness_for(cursor_age_s: float, policy: Policy) -> str:
    two_epochs = 2 * policy.epoch_minutes * 60
    if cursor_age_s < two_epochs:
        return NORMAL
    if cursor_age_s <= 24 * 3600:
        return DEGRADED
    return STALE


def read_state(client: GitHubClient, org: str) -> dict[str, Any]:
    try:
        raw = client.get_org_variable(org, STATE_VARIABLE)
    except GitHubError:
        return {}
    return decode_state(raw)


def decode_state(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        state = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return state if isinstance(state, dict) else {}


def state_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _trailing_failures(reads: list[dict[str, Any]], provider: str) -> int:
    count = 0
    for entry in reversed(reads):
        if entry.get(provider) is False:
            count += 1
        else:
            break
    return count


def _enumerate_repos(
    client: GitHubClient, policy: Policy, warnings: list[str]
) -> tuple[list[tuple[str, bool]], bool]:
    """Every repository the org enumeration returns, plus the personal list,
    minus the ones policy excludes. An excluded repository's runs are never
    listed, so it costs no API call either."""
    repos: list[tuple[str, bool]] = []
    excluded = set(policy.ledger.exclude_repos)
    ok = True
    try:
        for repo in client.list_org_repos(policy.repos.org):
            if repo["full_name"] in excluded:
                continue
            repos.append((repo["full_name"], bool(repo.get("private"))))
    except GitHubError as exc:
        ok = False
        warnings.append(f"org repository enumeration failed: {exc}")

    for full_name in policy.repos.personal:
        if full_name in excluded:
            continue
        owner, _, name = full_name.partition("/")
        try:
            meta = client.get_repo(owner, name)
            repos.append((meta["full_name"], bool(meta.get("private"))))
        except GitHubError as exc:
            ok = False
            warnings.append(f"personal repository {full_name} unreadable: {exc}")
    return repos, ok


@dataclass
class ScanResult:
    jobs_added: int = 0
    runs_scanned: int = 0
    oldest_inflight: datetime | None = None
    ok: bool = True


def _scan_repos(
    client: GitHubClient,
    policy: Policy,
    ledger: MonthLedger,
    repos: list[tuple[str, bool]],
    scan_from: datetime,
    previous: MonthLedger | None,
    warnings: list[str],
) -> ScanResult:
    result = ScanResult()
    for full_name, private in repos:
        owner, _, name = full_name.partition("/")
        try:
            runs = client.list_runs(owner, name, format_ts(scan_from))
        except GitHubError as exc:
            result.ok = False
            warnings.append(f"run listing failed for {full_name}: {exc}")
            continue
        for run in runs:
            result.runs_scanned += 1
            _note_inflight(run, result)
            try:
                jobs = client.list_jobs(owner, name, int(run["id"]))
            except GitHubError as exc:
                result.ok = False
                warnings.append(
                    f"job listing failed for {full_name} run {run['id']}: {exc}"
                )
                continue
            for job in jobs:
                record = build_record(
                    job=job,
                    run=run,
                    repo_full_name=full_name,
                    private=private,
                    policy=policy,
                    warnings=warnings,
                )
                if record is None:
                    continue
                key = month_key(record.completed)
                target = ledger if key == ledger.month else previous
                if target is not None and key == target.month and target.add(record):
                    result.jobs_added += 1
    return result


def _note_inflight(run: dict[str, Any], result: ScanResult) -> None:
    if run.get("status") == "completed":
        return
    created = parse_ts(run.get("created_at"))
    if created is None:
        return
    if result.oldest_inflight is None or created < result.oldest_inflight:
        result.oldest_inflight = created


def _idle_archbox_runners(
    client: GitHubClient, policy: Policy, warnings: list[str]
) -> tuple[int, bool]:
    if not any("archbox" in family.capable for family in policy.families.values()):
        return 0, True
    idle = 0
    archbox_label = policy.families["linux"].labels["archbox"]
    try:
        for runner in client.list_org_runners(policy.repos.org):
            labels = {entry.get("name") for entry in runner.get("labels", [])}
            if (
                runner.get("status") == "online"
                and not runner.get("busy")
                and archbox_label in labels
            ):
                idle += 1
    except GitHubError as exc:
        warnings.append(f"runner inventory unreadable: {exc}")
        return 0, False
    return idle, True


def build_provider_states(
    ledger: MonthLedger,
    policy: Policy,
    now: datetime,
    *,
    staleness: str,
    read_failures: dict[str, int],
    idle_archbox: int,
    pressure: dict[str, float | None],
    rolling: MonthLedger | None = None,
) -> dict[str, eligibility.ProviderState]:
    rolling = rolling or ledger
    drift = ledger.drift_alert_active(now)
    states: dict[str, eligibility.ProviderState] = {}
    for provider in PROVIDERS:
        states[provider] = eligibility.ProviderState(
            provider=provider,
            live=policy.is_live(provider),
            hosted=policy.providers[provider].hosted,
            circuit=eligibility.circuit_state(
                now,
                rolling.infra_times(provider),
                policy,
            ),
            read_failures=read_failures[provider],
            idle_runners=idle_archbox if provider == "archbox" else None,
            median_latency_s=pressure[provider],
            budget=eligibility.budget_for(
                provider,
                used=ledger.native_used(provider, owner=policy.repos.org),
                peak30=rolling.peak30(
                    provider,
                    now,
                    policy.margins.peak_window_minutes,
                    policy.margins.peak_lookback_days,
                ),
                now=now,
                policy=policy,
                stale=staleness in (DEGRADED, STALE),
                drift=drift,
            ),
        )
    return states


def refresh_budgets(facts: Facts, policy: Policy) -> None:
    """Rebuild the budgets after reconciliation, so a tick that fires a drift
    alert routes under the doubled margin it just asked for rather than leaving
    the doubling to the next tick."""
    facts.provider_states = build_provider_states(
        facts.ledger,
        policy,
        facts.now,
        staleness=facts.staleness,
        read_failures=facts.read_failures,
        idle_archbox=facts.idle_archbox,
        pressure=facts.pressure,
        rolling=facts.rolling,
    )


def _rollover(
    directory: Path | str,
    ledger: MonthLedger,
    now: datetime,
    warnings: list[str],
) -> tuple[datetime, MonthLedger | None]:
    start = month_bounds(now)[0]
    cursor = parse_ts(ledger.cursor) or start
    prior = start - timedelta(days=1)
    key = month_key(prior)
    try:
        if not MonthLedger.path_for(directory, key).exists():
            return cursor, None
        previous = MonthLedger.load(directory, key, month_bounds(prior)[0])
        last = state_time(previous.cursor)
        if not last or not month_bounds(prior)[0] <= last <= start:
            raise ValueError("invalid prior cursor")
        if previous.drift_alert_active(now) and not ledger.drift_alert_active(now):
            ledger.drift_alert_until = previous.drift_alert_until
    except (OSError, ValueError, TypeError, KeyError):
        warnings.append("previous ledger unreadable, keeping the rollover cursor")
        return cursor, None
    return (last if cursor == start else cursor), previous


def _rolling_ledger(
    directory: Path | str,
    now: datetime,
    policy: Policy,
    ledger: MonthLedger,
    previous: MonthLedger | None,
    warnings: list[str],
) -> tuple[MonthLedger, bool]:
    # Calendar months reset spending. Latency, peak and circuit windows can span them.
    cutoff = month_key(now - timedelta(days=policy.margins.peak_lookback_days))
    before = month_key(month_bounds(now)[0] - timedelta(days=1))
    jobs = previous.jobs.copy() if previous else {}
    complete = True
    if cutoff < before:
        for path in Path(directory).glob("????-??.json"):
            if cutoff <= path.stem < before:
                try:
                    start = datetime.fromisoformat(path.stem + "-01T00:00:00Z")
                    jobs.update(MonthLedger.load(directory, path.stem, start).jobs)
                except (OSError, ValueError, TypeError, KeyError):
                    complete = False
                    warnings.append(f"lookback ledger {path.stem} unreadable")
    if not jobs:
        return ledger, complete
    jobs.update(ledger.jobs)
    return MonthLedger(month=ledger.month, cursor=ledger.cursor, jobs=jobs), complete


def _read_window(raw: object, threshold: int) -> list[dict]:
    if not isinstance(raw, list) or threshold == 1:
        return []
    rows = []
    for item in raw[1 - threshold :]:
        if not isinstance(item, dict):
            rows.clear()
            continue
        tick = state_time(item.get("tick"))
        if tick is None or any(type(item.get(p)) is not bool for p in PROVIDERS):
            rows.clear()
            continue
        rows.append({"tick": format_ts(tick), **{p: item[p] for p in PROVIDERS}})
    return rows


def collect_facts(
    now: datetime,
    policy: Policy,
    client: GitHubClient,
    ledger_dir: Path | str,
) -> Facts:
    now = now.astimezone(UTC)
    month_start, _ = month_bounds(now)
    month = month_key(now)
    ledger = MonthLedger.load(ledger_dir, month, month_start)
    warnings: list[str] = []

    previous_state = read_state(client, policy.repos.org)
    # A tick that found jobs publishes before Git has committed them. If its
    # push fails, the next scan must restart from the on-disk cursor.
    published = state_time(previous_state.get("cursor"))
    if (
        ledger.loaded_digest is not None
        and previous_state.get("cursor_base") == ledger.loaded_digest
        and previous_state.get("dry_run") is False
        and type(previous_state.get("jobs_added")) is int
        and previous_state["jobs_added"] == 0
        and published is not None
        and published <= now
    ):
        ledger.adopt_cursor(format_ts(published), month_start)

    overlap = timedelta(minutes=policy.ledger.overlap_minutes)
    cursor, previous = _rollover(ledger_dir, ledger, now, warnings)
    rollover_ok = not warnings
    scan_from = cursor - overlap

    repos, repo_read_ok = _enumerate_repos(client, policy, warnings)
    scan = _scan_repos(client, policy, ledger, repos, scan_from, previous, warnings)
    rolling, lookback_ok = _rolling_ledger(
        ledger_dir, now, policy, ledger, previous, warnings
    )
    repo_read_ok = repo_read_ok and scan.ok and rollover_ok and lookback_ok

    if repo_read_ok:
        ledger.advance_cursor(
            policy.ledger.safety_seconds,
            scanned_through=now,
            oldest_inflight=scan.oldest_inflight,
        )

    idle_archbox, runners_ok = _idle_archbox_runners(client, policy, warnings)

    cursor_now = parse_ts(ledger.cursor) or month_start
    if scan.oldest_inflight is not None and scan.oldest_inflight < month_start:
        cursor_now = min(cursor_now, scan.oldest_inflight)
    if not repo_read_ok:
        cursor_now = min(cursor, cursor_now)
    cursor_age_s = max(0.0, (now - cursor_now).total_seconds())
    staleness = staleness_for(cursor_age_s, policy)

    reads = _read_window(previous_state.get("reads"), policy.circuit.trip_read_failures)
    reads.append(
        {
            "tick": format_ts(now),
            "github": repo_read_ok,
            # Blacksmith has no per-tick read; its usage comes from the daily
            # `bs usage` reconciliation, so a tick never marks it failed.
            "blacksmith": True,
            "archbox": runners_ok,
        }
    )
    read_failures = {
        provider: _trailing_failures(reads, provider) for provider in PROVIDERS
    }

    pressure = {
        provider: rolling.median_latency_s(
            provider, now, policy.margins.peak_window_minutes
        )
        for provider in PROVIDERS
    }
    provider_states = build_provider_states(
        ledger,
        policy,
        now,
        staleness=staleness,
        read_failures=read_failures,
        idle_archbox=idle_archbox,
        pressure=pressure,
        rolling=rolling,
    )

    return Facts(
        now=now,
        month=month,
        month_start=month_start,
        ledger=ledger,
        previous_ledger=previous,
        rolling=rolling,
        provider_states=provider_states,
        staleness=staleness,
        cursor_age_s=cursor_age_s,
        reads=reads,
        pressure=pressure,
        previous_state=previous_state,
        warnings=warnings,
        repos_scanned=len(repos),
        private_repos={
            full_name.split("/", 1)[1]
            for full_name, private in repos
            if private
            and full_name.casefold().startswith(f"{policy.repos.org.casefold()}/")
        },
        runs_scanned=scan.runs_scanned,
        jobs_added=scan.jobs_added,
        read_failures=read_failures,
        idle_archbox=idle_archbox,
        scan_ok=repo_read_ok and runners_ok,
    )
