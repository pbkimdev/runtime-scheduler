#!/usr/bin/env bash
set -euo pipefail
umask 077
# Git and vendor failures can include private names in either output stream.
exec >/dev/null 2>&1

repository=pbkimdev/runtime-scheduler-ledger
url="https://github.com/$repository.git"
accounting=$(mktemp -d "${RUNNER_TEMP:?}/accounting.XXXXXXXX")
git_auth=(-c credential.helper= -c 'credential.helper=!gh auth git-credential')

verify_destination() {
  gh api "repos/$repository" |
    jq -e '.id == 1512427736 and .private == true'
}

verify_destination
git "${git_auth[@]}" clone --quiet --depth=1 --branch main "$url" "$accounting"
ledger="$accounting/ledger"
[[ -d "$ledger" && ! -L "$ledger" ]]
git -C "$accounting" "${git_auth[@]}" push --quiet --dry-run origin HEAD:main

args=(--ledger-dir "$ledger")
case "${MODE:?}" in
  dry-run) args+=(--dry-run) ;;
  publish) ;;
  *) exit 2 ;;
esac

unset GITHUB_STEP_SUMMARY
export GITHUB_OUTPUT="$accounting/.git/allocator-output"
status=0
uv run --frozen scheduler allocate "${args[@]}" || status=$?

# Recover the cursor even if publishing routes failed after the ledger write.
if grep -qx 'ledger_changed=true' "$GITHUB_OUTPUT"; then
  cd "$accounting"
  git add -- ledger/[0-9][0-9][0-9][0-9]-[0-9][0-9].json
  if ! git diff --cached --quiet; then
    bot="41898282+github-actions[bot]"
    git -c user.name="github-actions[bot]" -c user.email="$bot@users.noreply.github.com" \
      commit --quiet -m "Update monthly accounting"
    verify_destination
    git "${git_auth[@]}" push --quiet origin HEAD:main
  fi
elif [[ "$status" == 0 ]] && ! grep -qx 'ledger_changed=false' "$GITHUB_OUTPUT"; then
  exit 1
fi
exit "$status"
