"""Load and validate policy.toml into a frozen tree.

A parse or validation error raises PolicyError. The CLI turns that into exit
code 2 with nothing written, so a bad policy never publishes a route.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

ROUTE_VARIABLES = {
    "linux": (
        "RUNTIME_ROUTE_LINUX_1",
        "RUNTIME_ROUTE_LINUX_2",
        "RUNTIME_ROUTE_LINUX_3",
    ),
    "windows": ("RUNTIME_ROUTE_WINDOWS_1", "RUNTIME_ROUTE_WINDOWS_2"),
    "macos": ("RUNTIME_ROUTE_MACOS_1", "RUNTIME_ROUTE_MACOS_2"),
}
FAMILIES = tuple(ROUTE_VARIABLES)
PROVIDERS = ("github", "blacksmith", "archbox")
# Each tick stores a timestamp and one read result per provider in RUNTIME_STATE.
# Keep the largest read history well under the state's 40,000-byte limit.
MAX_READ_FAILURES = 256


class PolicyError(Exception):
    """policy.toml is missing a key, or carries a value the allocator rejects."""


@dataclass(frozen=True)
class Provider:
    name: str
    hosted: bool
    live: bool


@dataclass(frozen=True)
class Family:
    name: str
    capable: tuple[str, ...]
    route_slots: int
    default_label: str
    labels: Mapping[str, str]


@dataclass(frozen=True)
class Margins:
    floor_native_units: float
    peak_window_minutes: int
    peak_lookback_days: int
    stale_multiplier: float


@dataclass(frozen=True)
class Capacity:
    archbox_min_idle_runners: int
    max_start_latency_s: float


@dataclass(frozen=True)
class Circuit:
    trip_infra_failures: int
    trip_window_minutes: int
    trip_read_failures: int
    open_epochs: int


@dataclass(frozen=True)
class Repos:
    org: str
    scan: str
    personal_owner: str
    personal: tuple[str, ...]


@dataclass(frozen=True)
class LedgerPolicy:
    overlap_minutes: int
    safety_seconds: int
    commit_heartbeat_minutes: int
    exclude_repos: tuple[str, ...]


@dataclass(frozen=True)
class Reconciliation:
    hour_utc: int
    drift_alert_fraction: float


@dataclass(frozen=True)
class Policy:
    epoch_minutes: int
    route_expiry_epochs: int
    band_percentage_points: float
    tiebreak: tuple[str, ...]
    slack: float
    reserves: Mapping[str, float]
    margins: Margins
    capacity: Capacity
    circuit: Circuit
    allowances: Mapping[str, float]
    providers: Mapping[str, Provider]
    families: Mapping[str, Family]
    repos: Repos
    ledger: LedgerPolicy
    watchdog_max_state_age_epochs: int
    native_rates: tuple[tuple[str, float], ...]
    normalized_rates: tuple[tuple[str, float], ...]
    github_os_multiplier: Mapping[str, float]
    reconciliation: Reconciliation
    rescue_enabled: bool
    rescue_max_queue_minutes: int

    def allowance(self, provider: str) -> float | None:
        """Native allowance that routing may spend, or None for no allowance.

        GitHub's routed work lives in organization repositories, so the org
        pool is the one routing can overspend. The personal pool is tracked for
        reconciliation only (E7: the two pools are separate).
        """
        if provider == "github":
            return self.allowances["github_org_native_minutes"]
        if provider == "blacksmith":
            return self.allowances["blacksmith_native_minutes"]
        return None

    def is_live(self, provider: str) -> bool:
        return self.providers[provider].live


def _req(table: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in table:
        raise PolicyError(f"{where}: missing key {key!r}")
    return table[key]


def _strings(table: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    values = _req(table, key, where)
    if not isinstance(values, list) or not all(
        isinstance(v, str) and v.strip() for v in values
    ):
        raise PolicyError(f"{where}: {key} must be a list of non-empty strings")
    return tuple(values)


def _family(entry: Mapping[str, Any], name: str) -> Family:
    where = f"[families.{name}]"
    capable = _strings(entry, "capable", where)
    if not capable or len(set(capable)) != len(capable):
        raise PolicyError(
            f"{where}: capable must be a non-empty list of unique providers"
        )
    unknown = set(capable) - set(PROVIDERS)
    if unknown:
        raise PolicyError(f"[families.{name}]: unknown providers {sorted(unknown)}")
    labels = _req(entry, "labels", where)
    if not isinstance(labels, Mapping) or not all(
        isinstance(value, str) and value.strip() for value in labels.values()
    ):
        raise PolicyError(f"{where}: labels must map providers to non-empty strings")
    default = _req(entry, "default_label", where)
    if not isinstance(default, str) or not default.strip():
        raise PolicyError(f"{where}: default_label must be a non-empty string")
    missing = set(capable) - set(labels)
    if missing:
        raise PolicyError(f"[families.{name}.labels]: no label for {sorted(missing)}")
    slots = _req(entry, "route_slots", where)
    expected = len(ROUTE_VARIABLES[name])
    if type(slots) is not int or slots != expected:
        raise PolicyError(f"[families.{name}]: route_slots must equal {expected}")
    return Family(
        name=name,
        capable=capable,
        route_slots=slots,
        default_label=default,
        labels=MappingProxyType(dict(labels)),
    )


def _boolean(table: Mapping[str, Any], key: str, where: str) -> bool:
    value = _req(table, key, where)
    if not isinstance(value, bool):
        raise PolicyError(f"{where}: {key} must be a boolean")
    return value


def _integer(
    table: Mapping[str, Any],
    key: str,
    where: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = _req(table, key, where)
    if type(value) is not int:
        raise PolicyError(f"{where}: {key} must be an integer")
    if minimum is not None and value < minimum:
        raise PolicyError(f"{where}: {key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise PolicyError(f"{where}: {key} must be at most {maximum}")
    return value


def _number(table: Mapping[str, Any], key: str, where: str) -> float:
    value = _req(table, key, where)
    if type(value) not in (int, float):
        raise PolicyError(f"{where}: {key} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise PolicyError(f"{where}: {key} must be finite") from exc
    if not math.isfinite(number):
        raise PolicyError(f"{where}: {key} must be finite")
    return number


def _fraction(table: Mapping[str, Any], key: str, where: str) -> float:
    value = _number(table, key, where)
    if not 0.0 <= value < 1.0:
        raise PolicyError(f"{where}: {key} must be a fraction in [0, 1)")
    return value


def _rate_table(table: Mapping[str, Any], where: str) -> tuple[tuple[str, float], ...]:
    rows: list[tuple[str, float]] = []
    for pattern in table:
        rate = _number(table, pattern, where)
        if rate < 0:
            raise PolicyError(f"{where}: rate for {pattern!r} must be >= 0")
        rows.append((pattern, rate))
    if not rows:
        raise PolicyError(f"{where}: empty rate table")
    return tuple(rows)


def load_policy(path: str | Path) -> Policy:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PolicyError(f"policy file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise PolicyError(f"{path}: {exc}") from exc
    return parse_policy(raw, str(path))


def parse_policy(raw: Mapping[str, Any], where: str = "policy") -> Policy:
    epoch = _req(raw, "epoch", where)
    allocation = _req(raw, "allocation", where)
    pacing = _req(raw, "pacing", where)
    reserves_raw = _req(raw, "reserves", where)
    margins_raw = _req(raw, "margins", where)
    capacity_raw = _req(raw, "capacity", where)
    circuit_raw = _req(raw, "circuit", where)
    allowances_raw = _req(raw, "allowances", where)
    providers_raw = _req(raw, "providers", where)
    families_raw = _req(raw, "families", where)
    repos_raw = _req(raw, "repos", where)
    ledger_raw = _req(raw, "ledger", where)
    watchdog_raw = _req(raw, "watchdog", where)
    norm_raw = _req(raw, "normalization", where)
    recon_raw = _req(raw, "reconciliation", where)
    rescue_raw = _req(raw, "rescue", where)

    tiebreak = _strings(allocation, "tiebreak", "[allocation]")
    if len(tiebreak) != len(PROVIDERS) or set(tiebreak) != set(PROVIDERS):
        raise PolicyError(
            f"[allocation]: tiebreak must name {PROVIDERS} exactly once, got {tiebreak}"
        )

    providers: dict[str, Provider] = {}
    for name in PROVIDERS:
        entry = _req(providers_raw, name, "[providers]")
        providers[name] = Provider(
            name=name,
            hosted=_boolean(entry, "hosted", f"[providers.{name}]"),
            live=_boolean(entry, "live", f"[providers.{name}]"),
        )

    reserves: dict[str, float] = {}
    for name in ("github", "blacksmith"):
        reserves[name] = _fraction(reserves_raw, name, "[reserves]")
    reserves["archbox"] = 0.0

    families = {
        name: _family(_req(families_raw, name, "[families]"), name) for name in FAMILIES
    }

    if "archbox" not in families["linux"].labels and any(
        "archbox" in family.capable for family in families.values()
    ):
        raise PolicyError("[families.linux.labels]: missing archbox inventory label")

    scan = str(_req(repos_raw, "scan", "[repos]"))
    if scan != "all":
        raise PolicyError(f"[repos]: scan must be 'all', got {scan!r}")

    return Policy(
        epoch_minutes=_integer(epoch, "minutes", "[epoch]", minimum=1),
        route_expiry_epochs=_integer(
            epoch, "route_expiry_epochs", "[epoch]", minimum=1
        ),
        band_percentage_points=_number(
            allocation, "band_percentage_points", "[allocation]"
        ),
        tiebreak=tiebreak,
        slack=_fraction(pacing, "slack", "[pacing]"),
        reserves=MappingProxyType(reserves),
        margins=Margins(
            floor_native_units=_number(margins_raw, "floor_native_units", "[margins]"),
            peak_window_minutes=_integer(
                margins_raw, "peak_window_minutes", "[margins]"
            ),
            peak_lookback_days=_integer(margins_raw, "peak_lookback_days", "[margins]"),
            stale_multiplier=_number(margins_raw, "stale_multiplier", "[margins]"),
        ),
        capacity=Capacity(
            archbox_min_idle_runners=_integer(
                capacity_raw, "archbox_min_idle_runners", "[capacity]"
            ),
            max_start_latency_s=_number(
                capacity_raw, "max_start_latency_s", "[capacity]"
            ),
        ),
        circuit=Circuit(
            trip_infra_failures=_integer(
                circuit_raw, "trip_infra_failures", "[circuit]", minimum=1
            ),
            trip_window_minutes=_integer(
                circuit_raw, "trip_window_minutes", "[circuit]"
            ),
            trip_read_failures=_integer(
                circuit_raw,
                "trip_read_failures",
                "[circuit]",
                minimum=1,
                maximum=MAX_READ_FAILURES,
            ),
            open_epochs=_integer(circuit_raw, "open_epochs", "[circuit]"),
        ),
        allowances=MappingProxyType(
            {
                key: _number(allowances_raw, key, "[allowances]")
                for key in (
                    "github_org_native_minutes",
                    "github_personal_native_minutes",
                    "blacksmith_native_minutes",
                )
            }
        ),
        providers=MappingProxyType(providers),
        families=MappingProxyType(families),
        repos=Repos(
            org=str(_req(repos_raw, "org", "[repos]")),
            scan=scan,
            personal_owner=str(_req(repos_raw, "personal_owner", "[repos]")),
            personal=_strings(repos_raw, "personal", "[repos]"),
        ),
        ledger=LedgerPolicy(
            overlap_minutes=_integer(
                ledger_raw, "overlap_minutes", "[ledger]", minimum=0
            ),
            safety_seconds=_integer(
                ledger_raw, "safety_seconds", "[ledger]", minimum=0
            ),
            commit_heartbeat_minutes=_integer(
                ledger_raw, "commit_heartbeat_minutes", "[ledger]", minimum=0
            ),
            exclude_repos=_strings(ledger_raw, "exclude_repos", "[ledger]"),
        ),
        watchdog_max_state_age_epochs=_integer(
            watchdog_raw, "max_state_age_epochs", "[watchdog]"
        ),
        native_rates=_rate_table(
            _req(norm_raw, "native", "[normalization]"), "[normalization.native]"
        ),
        normalized_rates=_rate_table(
            _req(norm_raw, "normalized", "[normalization]"),
            "[normalization.normalized]",
        ),
        github_os_multiplier=MappingProxyType(
            {
                family: _number(
                    _req(norm_raw, "github_os_multiplier", "[normalization]"),
                    family,
                    "[normalization.github_os_multiplier]",
                )
                for family in FAMILIES
            }
        ),
        reconciliation=Reconciliation(
            hour_utc=_integer(
                recon_raw, "hour_utc", "[reconciliation]", minimum=0, maximum=23
            ),
            drift_alert_fraction=_fraction(
                recon_raw,
                "drift_alert_fraction",
                "[reconciliation]",
            ),
        ),
        rescue_enabled=_boolean(rescue_raw, "enabled", "[rescue]"),
        rescue_max_queue_minutes=_integer(rescue_raw, "max_queue_minutes", "[rescue]"),
    )
