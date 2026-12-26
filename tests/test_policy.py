from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from scheduler import cli
from scheduler.policy import PolicyError, parse_policy
from tests.conftest import ROOT, _raw_policy


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("epoch", "minutes", "invalid"),
        ("epoch", "minutes", 1.5),
        ("epoch", "minutes", True),
        ("epoch", "route_expiry_epochs", "3"),
        ("epoch", "route_expiry_epochs", 0),
        ("ledger", "safety_seconds", -1),
        ("ledger", "overlap_minutes", -1),
        ("ledger", "commit_heartbeat_minutes", -1),
        ("ledger", "exclude_repos", "org/repo"),
        ("repos", "personal", "owner/repo"),
        ("repos", "personal", [1]),
        ("allocation", "tiebreak", ["github", "github", "archbox", "blacksmith"]),
        ("allocation", "tiebreak", [[], "archbox", "blacksmith"]),
        ("families.linux", "labels", 42),
        ("families.linux", "labels", {"archbox": 1, "blacksmith": "b", "github": "g"}),
        ("families.linux", "default_label", "  "),
        ("reconciliation", "hour_utc", -1),
        ("reconciliation", "hour_utc", 24),
        ("margins", "peak_window_minutes", 1.5),
        ("capacity", "archbox_min_idle_runners", False),
        ("circuit", "open_epochs", False),
        ("ledger", "safety_seconds", 1.5),
        ("watchdog", "max_state_age_epochs", "1"),
        ("reconciliation", "hour_utc", False),
        ("rescue", "max_queue_minutes", 1.5),
        ("rescue", "enabled", "false"),
        ("allocation", "band_percentage_points", "10"),
        ("allowances", "github_org_native_minutes", float("nan")),
        ("capacity", "max_start_latency_s", float("inf")),
        ("normalization.github_os_multiplier", "linux", False),
        ("normalization.github_os_multiplier", "macos", 10**400),
        ("pacing", "slack", False),
        ("reserves", "github", False),
        ("reconciliation", "drift_alert_fraction", False),
    ],
)
def test_malformed_policy_names_its_field(section: str, key: str, value: Any) -> None:
    raw = _raw_policy()
    entry = raw
    for part in section.split("."):
        entry = entry[part]
    entry[key] = value

    with pytest.raises(
        PolicyError, match=rf"\[{re.escape(section)}\].*{re.escape(key)}"
    ):
        parse_policy(raw)


@pytest.mark.parametrize("table", ["native", "normalized"])
@pytest.mark.parametrize("rate", [float("nan"), float("inf"), True, -1])
def test_rate_must_be_finite_and_nonnegative(table: str, rate: float) -> None:
    raw = _raw_policy()
    raw["normalization"][table]["synthetic-*"] = rate

    with pytest.raises(PolicyError, match=rf"\[normalization\.{table}\].*synthetic-\*"):
        parse_policy(raw)


@pytest.mark.parametrize("threshold", [0, -1])
@pytest.mark.parametrize("key", ["trip_infra_failures", "trip_read_failures"])
def test_trip_thresholds_must_be_positive(key: str, threshold: int) -> None:
    raw = _raw_policy()
    raw["circuit"][key] = threshold

    with pytest.raises(PolicyError, match=rf"\[circuit\].*{key}"):
        parse_policy(raw)


def test_read_trip_threshold_cannot_overfill_state() -> None:
    raw = _raw_policy()
    raw["circuit"]["trip_read_failures"] = 257

    with pytest.raises(PolicyError, match=r"\[circuit\].*trip_read_failures.*256"):
        parse_policy(raw)


@pytest.mark.parametrize("enabled", [True, False])
def test_valid_controls_keep_their_values(enabled: bool) -> None:
    raw = _raw_policy()
    raw["rescue"]["enabled"] = enabled
    raw["circuit"]["trip_infra_failures"] = 1
    raw["circuit"]["trip_read_failures"] = 1

    policy = parse_policy(raw)

    assert policy.rescue_enabled is enabled
    assert policy.circuit.trip_infra_failures == 1
    assert policy.circuit.trip_read_failures == 1
    assert dict(policy.native_rates)["archbox-*"] == 0


def test_archbox_inventory_label_is_optional_when_unused() -> None:
    raw = _raw_policy()
    linux = raw["families"]["linux"]
    linux["capable"].remove("archbox")
    del linux["labels"]["archbox"]

    assert "archbox" not in parse_policy(raw).families["linux"].labels

    raw["families"]["windows"]["capable"].append("archbox")
    raw["families"]["windows"]["labels"]["archbox"] = "archbox-windows"
    with pytest.raises(PolicyError, match=r"\[families\.linux\.labels\].*archbox"):
        parse_policy(raw)


def test_bad_numeric_setting_stops_before_api_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_policy = tmp_path / "policy.toml"
    policy = (ROOT / "policy.toml").read_text(encoding="utf-8")
    bad_policy.write_text(
        re.sub(r"(?m)^minutes\s*=.*$", 'minutes = "invalid"', policy, count=1),
        encoding="utf-8",
    )

    def unexpected_client() -> None:
        pytest.fail("invalid policy reached the API client")

    monkeypatch.setattr(cli, "_client", unexpected_client)
    assert cli.main(["allocate", "--policy", str(bad_policy)]) == 2
    assert "[epoch]" in capsys.readouterr().err
