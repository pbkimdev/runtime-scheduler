"""Exercise the allocator workflow with a disposable Git remote and no network."""

import os
import subprocess
from pathlib import Path

import pytest

from scheduler.cli import build_parser
from tests.conftest import ROOT


def test_default_accounting_stays_outside_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    args = build_parser().parse_args(["allocate"])
    assert Path(args.ledger_dir) == tmp_path / "runtime-scheduler/ledger"
    args = build_parser().parse_args(["allocate", "--ledger-dir", "custom"])
    assert args.ledger_dir == "custom"


def test_workflow_has_no_public_writer():
    workflow = (ROOT / ".github/workflows/allocate.yml").read_text()
    assert "contents: read" in workflow and "contents: write" not in workflow
    assert "persist-credentials: false" in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "run: scripts/allocate.sh" in workflow
    assert "git push" not in workflow and "tee " not in workflow


@pytest.fixture
def accounting(tmp_path):
    remote = tmp_path / "private.git"
    seed = tmp_path / "seed"
    destination = "https://github.com/pbkimdev/runtime-scheduler-ledger.git"
    env = {
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "PATH": f"{tmp_path}:{os.defpath}",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_OUTPUT": str(tmp_path / "public-output"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{remote.as_uri()}.insteadOf",
        "GIT_CONFIG_VALUE_0": destination,
        "GIT_ALLOW_PROTOCOL": "file",
        "MODE": "dry-run",
    }

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, env=env, text=True
        ).strip()

    git("init", "-qb", "main", seed)
    (seed / "ledger").mkdir()
    (seed / "ledger/2026-08.json").write_text("{}")
    git("-C", seed, "add", "ledger")
    git(
        "-C",
        seed,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "seed",
    )
    git("clone", "--bare", "-q", seed, remote)
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/bin/sh
test "$*" = "api repos/pbkimdev/runtime-scheduler-ledger" || exit 8
printf '{"id":%s,"private":%s}\\n' "${REPO_ID:-1512427736}" "${PRIVATE:-true}"
"""
    )
    uv = tmp_path / "uv"
    uv.write_text(
        """#!/bin/sh
set -eu
test "$1 $2 $3 $4 $5" = "run --frozen scheduler allocate --ledger-dir"
test -e "$6/2026-08.json"
echo "$*" > "$RUNNER_TEMP/args"
echo synthetic-private-detail
echo synthetic-private-detail >&2
if test -n "${GITHUB_STEP_SUMMARY:-}"; then
  echo synthetic-private-detail >> "$GITHUB_STEP_SUMMARY"
fi
echo synthetic-private-detail > "$6/2026-09.json"
echo synthetic-private-detail > "$6/other.txt"
if test -z "${OMIT:-}"; then
  echo "ledger_changed=${CHANGED:-true}" >> "$GITHUB_OUTPUT"
fi
exit "${RESULT:-0}"
"""
    )
    for tool in (gh, uv):
        tool.chmod(0o700)

    def run(**settings):
        p = subprocess.run(
            [ROOT / "scripts/allocate.sh"],
            cwd=tmp_path,
            env=env | settings,
            text=True,
            capture_output=True,
            timeout=15,
        )
        assert "synthetic-private-detail" not in p.stdout + p.stderr
        assert not (tmp_path / "summary").exists()
        assert not (tmp_path / "public-output").exists()
        assert not (tmp_path / "ledger").exists()
        return p.returncode

    return run, git, remote


@pytest.mark.parametrize(("mode", "status"), [("dry-run", 0), ("publish", 3)])
def test_only_monthly_accounting_reaches_private_git(
    accounting, tmp_path, mode, status
):
    run, git, remote = accounting
    assert run(MODE=mode, RESULT=str(status)) == status
    assert ("--dry-run" in (tmp_path / "args").read_text()) == (mode == "dry-run")
    assert git("-C", remote, "ls-tree", "-r", "--name-only", "HEAD").split() == [
        "ledger/2026-08.json",
        "ledger/2026-09.json",
    ]
    assert git("-C", remote, "show", "HEAD:ledger/2026-09.json") == (
        "synthetic-private-detail"
    )


@pytest.mark.parametrize("bad", [{"PRIVATE": "false"}, {"REPO_ID": "123"}])
def test_refuse_public_or_replaced_store(accounting, tmp_path, bad):
    run, git, remote = accounting
    before = git("-C", remote, "rev-parse", "HEAD")
    assert run(**bad) != 0
    assert not (tmp_path / "args").exists()
    assert git("-C", remote, "rev-parse", "HEAD") == before


def test_quiet_tick_and_missing_result(accounting):
    run, git, remote = accounting
    before = git("-C", remote, "rev-parse", "HEAD")
    assert run(CHANGED="false") == 0
    assert run(OMIT="1") == 1
    assert run(CHANGED="invalid") != 0
    assert git("-C", remote, "rev-parse", "HEAD") == before


def test_relative_state_home_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", "inside")
    args = build_parser().parse_args(["allocate"])
    assert Path(args.ledger_dir) == tmp_path / ".local/state/runtime-scheduler/ledger"


def test_private_push_failure_does_not_expose_stderr(accounting):
    run, git, remote = accounting
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho synthetic-private-detail >&2\nexit 1\n")
    hook.chmod(0o700)
    before = git("-C", remote, "rev-parse", "HEAD")
    assert run() != 0
    assert git("-C", remote, "rev-parse", "HEAD") == before


def test_ignored_new_month_cannot_disappear_silently(accounting, tmp_path):
    run, git, remote = accounting
    (tmp_path / ".gitconfig").write_text(
        "[core]\n  excludesFile = " + str(tmp_path / "exclude") + "\n"
    )
    (tmp_path / "exclude").write_text("*.json\n")
    before = git("-C", remote, "rev-parse", "HEAD")
    assert run() == 1
    assert git("-C", remote, "rev-parse", "HEAD") == before
    (tmp_path / "exclude").write_text("")
    assert run() == 0
    assert git("-C", remote, "rev-parse", "HEAD") != before
