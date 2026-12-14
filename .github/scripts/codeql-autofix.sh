#!/usr/bin/env bash
# Asks Copilot Autofix for a fix to every CodeQL alert that is open on main and still open on dev,
# commits the fixes to one branch made from the analysed main commit, and opens a pull request into
# dev with them. Run weekly by .github/workflows/codeql.yml, right after it has analysed main.
#
# Nothing is merged: every fix is a suggestion that someone reviews, like any other pull request.
set -euo pipefail

repo=$GITHUB_REPOSITORY
scanning="repos/${repo}/code-scanning"
server=$GITHUB_SERVER_URL
run_url="${server}/${repo}/actions/runs/${GITHUB_RUN_ID}"
today=$(date -u +%F)
branch="fix/codeql-autofix-${today}"
prefix="fix/codeql-autofix-"

summary() { echo "$*" >> "$GITHUB_STEP_SUMMARY"; echo "$*"; }

# An earlier week's pull request still open: leave it be. Its fixes may be under review or edited,
# and a second one would repeat them. Once it is merged, those alerts are fixed on dev and skipped.
earlier=$(gh pr list --base dev --state open --limit 200 --json number,headRefName \
  --jq "[.[] | select(.headRefName | startswith(\"${prefix}\")) | .number] | first // empty")
if [ -n "$earlier" ]; then
  summary "CodeQL autofix pull request #${earlier} is still open, so no new one this week."
  exit 0
fi

# CodeQL's open alerts on main (numbers, so plain word splitting is safe).
main_list=$(gh api --paginate \
  "${scanning}/alerts?state=open&ref=refs/heads/main&tool_name=CodeQL&per_page=100" --jq '.[].number')
read -ra on_main <<< "${main_list//$'\n'/ }"

# Of those, the ones still open on dev. An alert fixed on dev is waiting for the next release, not
# for a fix. Without a dev analysis yet (the first week), nothing can be told apart, so all stay.
dev_analyses=$(gh api "${scanning}/analyses?ref=refs/heads/dev&tool_name=CodeQL&per_page=1" \
  --jq 'length' 2>/dev/null) || dev_analyses=0
if [ "$dev_analyses" = 0 ]; then
  alerts=("${on_main[@]}")
else
  on_dev=" $(gh api --paginate \
    "${scanning}/alerts?state=open&ref=refs/heads/dev&tool_name=CodeQL&per_page=100" \
    --jq '.[].number' | tr '\n' ' ') "
  alerts=()
  for n in "${on_main[@]}"; do
    if [[ $on_dev == *" $n "* ]]; then alerts+=("$n"); fi
  done
fi

if [ ${#alerts[@]} = 0 ]; then
  summary "No CodeQL alert is open on both main and dev."
  exit 0
fi
echo "Alerts to fix: ${alerts[*]}"

declare -A reason  # alert -> why it got no fix

# Ask for every fix first, so they are generated side by side. A fix that already exists for the
# alert is returned as it is (200) instead of being made again.
for n in "${alerts[@]}"; do
  if ! out=$(gh api -X POST "${scanning}/alerts/${n}/autofix" --jq '.status' 2>&1); then
    reason[$n]="Autofix refused: ${out##*$'\n'}"
  fi
done

# Wait for them, up to 20 minutes in all.
declare -A status
deadline=$((SECONDS + 1200))
while :; do
  pending=0
  for n in "${alerts[@]}"; do
    if [ -n "${reason[$n]:-}" ] || [ "${status[$n]:-pending}" != pending ]; then continue; fi
    status[$n]=$(gh api "${scanning}/alerts/${n}/autofix" --jq '.status' 2>/dev/null) || status[$n]=pending
    if [ "${status[$n]}" = pending ]; then pending=$((pending + 1)); fi
  done
  if [ "$pending" = 0 ]; then break; fi
  if [ $SECONDS -ge $deadline ]; then
    echo "::warning::${pending} autofixes were still being generated after 20 minutes"
    break
  fi
  sleep 15
done

# The branch starts at the commit that was analysed, so each fix applies to the code it was made for.
# A branch left from an earlier run today has no open pull request (checked above): start it again.
if ! gh api --silent -X POST "repos/${repo}/git/refs" \
  -f ref="refs/heads/${branch}" -f sha="$GITHUB_SHA" 2>/dev/null; then
  gh api --silent -X PATCH "repos/${repo}/git/refs/heads/${branch}" -f sha="$GITHUB_SHA" -F force=true
fi

fixed=()
for n in "${alerts[@]}"; do
  if [ -n "${reason[$n]:-}" ]; then continue; fi
  case ${status[$n]:-pending} in
    success) ;;
    pending) reason[$n]="Autofix did not finish in time"; continue ;;
    *) reason[$n]="Autofix found no fix (${status[$n]})"; continue ;;
  esac
  rule=$(gh api "${scanning}/alerts/${n}" --jq '.rule.description')
  if out=$(gh api -X POST "${scanning}/alerts/${n}/autofix/commits" \
    -f target_ref="refs/heads/${branch}" \
    -f message="CodeQL alert #${n}: ${rule} (Copilot Autofix)" 2>&1); then
    fixed+=("$n")
  else
    # Usually an earlier fix on this branch changed the same lines. Next week's run tries again.
    reason[$n]="Could not be committed: ${out##*$'\n'}"
  fi
done

line() {  # alert -> "- [#n](url) rule-id in path:line"
  gh api "${scanning}/alerts/$1" --jq \
    "\"- [#\(.number)](${server}/${repo}/security/code-scanning/\(.number)) \`\(.rule.id)\` in \`\(.most_recent_instance.location.path):\(.most_recent_instance.location.start_line)\`\""
}

if [ ${#fixed[@]} = 0 ]; then
  gh api --silent -X DELETE "repos/${repo}/git/refs/heads/${branch}"
  summary "Copilot Autofix had no fix to commit for ${#alerts[@]} alerts."
  for n in "${alerts[@]}"; do summary "$(line "$n") — ${reason[$n]}"; done
  exit 0
fi

body=$(
  echo "Copilot Autofix's fixes for the CodeQL alerts open on \`main\` (${GITHUB_SHA::8}) and still open on \`dev\`, one commit per alert. Opened by the weekly [CodeQL run](${run_url})."
  echo
  echo "**Every fix is a suggestion.** Read each commit as you would a person's, and revert the ones that are wrong or change behaviour. An alert that is a false positive is better dismissed on its alert page, with the reason, than fixed."
  echo
  echo "1. Click **Approve workflows to run** in the merge box, so CI and CodeQL run."
  echo "2. The branch starts from \`main\`. If \`dev\` has changed the same lines since the release, resolve the conflicts."
  echo "3. Review, approve, and **Squash and merge**."
  echo
  echo "No new pull request is opened while this one is open."
  echo
  echo "### Fixed (${#fixed[@]})"
  for n in "${fixed[@]}"; do line "$n"; done
  if [ ${#reason[@]} -gt 0 ]; then
    echo
    echo "### Not fixed (${#reason[@]})"
    for n in "${alerts[@]}"; do
      if [ -n "${reason[$n]:-}" ]; then echo "$(line "$n") — ${reason[$n]}"; fi
    done
  fi
)

url=$(gh pr create --base dev --head "$branch" \
  --title "CodeQL: Copilot Autofix for ${#fixed[@]} alerts on main (${today})" --body "$body")
summary "Opened ${url}"

# GitHub starts no pull_request_target run for a pull request GITHUB_TOKEN opened, so branch-policy
# would never post branch-flow and in-sync on it. See sync-main-to-dev.yml.
gh workflow run branch-policy.yml --ref main
