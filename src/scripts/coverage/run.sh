#!/bin/bash
# Runs check.py, which the orb passes inline in COVERAGE_CHECK_PY. A bash step rather than
# a `shell: python3` one, because only bash sources $BASH_ENV, where toolbelt/get_pr_info
# exported GITHUB_PR_BASE_BRANCH and GITHUB_PR_LABELS.
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
  echo "check_coverage needs python3 (3.10 or later) in the job's image, e.g. cimg/python." >&2
  exit 2
fi

if [ -n "${COVERAGE_SKIP_LABEL:-}" ] && [[ ",${GITHUB_PR_LABELS:-}," == *",${COVERAGE_SKIP_LABEL},"* ]]; then
  export COVERAGE_SKIP="the PR has the \`${COVERAGE_SKIP_LABEL}\` label"
else
  # The branch to diff against: the parameter, else the PR's base, else the config's baseRef,
  # with check.py's own default. Empty only when the config is unreadable, which check.py reports.
  BASE=${COVERAGE_BASE_BRANCH:-${GITHUB_PR_BASE_BRANCH:-}}
  if [ -z "$BASE" ]; then
    BASE=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("baseRef") or "origin/main")' \
      "${COVERAGE_CONFIG:-coverage.json}" 2>/dev/null || true)
  fi
  if [ -n "$BASE" ]; then
    # The refspec needs the bare branch name; baseRef is written origin/<branch>.
    BASE=${BASE#origin/}
    # The merge base needs the branch's history, which a shallow clone lacks.
    if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
      git fetch --quiet --unshallow origin || echo "Could not unshallow the clone" >&2
    fi
    # A failed fetch is left to check.py, which reports the unknown base as a setup error.
    git fetch --force --quiet origin "+refs/heads/$BASE:refs/remotes/origin/$BASE" \
      || echo "Could not fetch the base branch $BASE" >&2
    export COVERAGE_BASE="origin/$BASE"
    echo "Changed lines are computed against $COVERAGE_BASE"
  fi
  if [ -z "${COVERAGE_BLOB_URL:-}" ] && [[ "${CIRCLE_REPOSITORY_URL:-}" == *github.com* ]]; then
    export COVERAGE_BLOB_URL="https://github.com/$CIRCLE_PROJECT_USERNAME/$CIRCLE_PROJECT_REPONAME/blob/$CIRCLE_SHA1"
  fi
fi

SCRIPT_DIR=$(mktemp -d)
printf '%s\n' "$COVERAGE_CHECK_PY" > "$SCRIPT_DIR/check.py"
# Keep the script's 30+ KB out of the environment of git, which check.py runs.
unset COVERAGE_CHECK_PY

set +e
python3 "$SCRIPT_DIR/check.py"
STATUS=$?
set -e

# toolbelt/github_status falls back to this description when given none. It pastes it raw
# into '...' and into JSON: safe, as check.py strips quotes and backslashes from it.
if [ -n "${COVERAGE_STATUS_FILE:-}" ] && [ -s "$COVERAGE_STATUS_FILE" ]; then
  printf 'export GITHUB_STATUS_DESCRIPTION=%q\n' "$(head -n 1 "$COVERAGE_STATUS_FILE")" >> "${BASH_ENV:-/dev/null}"
fi
exit "$STATUS"
