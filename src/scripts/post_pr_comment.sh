#!/bin/bash

set -eo pipefail

# With fail_on_error false, a problem (no token, a GitHub API error) is reported but leaves
# the job's outcome alone.
fail() {
  echo "$1" >&2
  if [ "$FAIL_ON_ERROR" = false ] || [ "$FAIL_ON_ERROR" = 0 ]; then
    echo "Continuing: fail_on_error is false" >&2
    exit 0
  fi
  exit 1
}
trap 'fail "Posting the PR comment failed"' ERR

if [ -n "$COMMENT_FILE" ] && [ -f "$COMMENT_FILE" ]; then
  echo "COMMENT_FILE: $COMMENT_FILE"
  COMMENT=$(cat "$COMMENT_FILE")
fi

if [ -z "$COMMENT" ]; then
  echo "No comment provided, skipping comment"
  exit 0
fi

if ! (command -v jq >/dev/null 2>&1); then
  fail "This command requires jq to be installed"
fi

if [ -z "$CIRCLE_BRANCH" ]; then
  echo "No Branch detected, tag pipelines will not have a PR."
  exit 0
fi

if [ -z "$GITHUB_TOKEN" ]; then
  fail "This command requires a GITHUB_TOKEN env var"
fi

API_GITHUB="https://api.github.com/repos/$CIRCLE_PROJECT_USERNAME/$CIRCLE_PROJECT_REPONAME"

github_api() {
  curl -sSf --retry 3 -H "Authorization: token $GITHUB_TOKEN" -H "Accept: application/vnd.github+json" "$@"
}

# Get the associated PR number
PR_HEAD=$(jq -rn --arg head "$CIRCLE_PROJECT_USERNAME:$CIRCLE_BRANCH" '$head | @uri')
PR_NUMBER=$(github_api "$API_GITHUB/pulls?state=open&per_page=1&head=$PR_HEAD" | jq -r '.[0].number // empty')

if [ -z "$PR_NUMBER" ]; then
  echo "No associated PR"
  if [ "$FAIL_WITHOUT_PR" = true ] || [ "$FAIL_WITHOUT_PR" = 1 ]; then
    exit 1
  fi
  exit 0
fi

echo "PR_NUMBER: $PR_NUMBER"
FULL_COMMENT_TAG=""
COMMENT_ID=""

echo "$COMMENT" > body.md

if [ -n "$COMMENT_TAG" ]; then
  echo "COMMENT_TAG: $COMMENT_TAG"
  FULL_COMMENT_TAG="<!-- toolbelt/post_pr_comment ${COMMENT_TAG} -->"
  # Look through every page: a long-lived PR easily has more than 100 comments.
  PAGE=1
  while [ -z "$COMMENT_ID" ] && [ "$PAGE" -le 20 ]; do
    COMMENTS=$(github_api "$API_GITHUB/issues/$PR_NUMBER/comments?per_page=100&page=$PAGE")
    COMMENT_ID=$(printf "%s" "$COMMENTS" | jq -r --arg tag "$FULL_COMMENT_TAG" '[.[] | select(.body | contains($tag))][0].id // empty')
    if [ "$(printf "%s" "$COMMENTS" | jq length)" -lt 100 ]; then
      break
    fi
    PAGE=$((PAGE + 1))
  done
  printf "\n%s" "$FULL_COMMENT_TAG" >> body.md
fi

if [ -z "${COMMENT_ID}" ]; then
  if [ -n "$COMMENT_TAG" ]; then
    echo "No comment tagged \`$COMMENT_TAG\` found, creating new comment"
  else
    echo "Creating new comment"
  fi
  jq -Rs '{body: .}' body.md |
    github_api -X POST -H "Content-Type: application/json" -d @- "$API_GITHUB/issues/$PR_NUMBER/comments" >/dev/null
else
  echo "Updating comment"
  echo "COMMENT_ID: $COMMENT_ID"
  jq -Rs '{body: .}' body.md |
    github_api -X PATCH -H "Content-Type: application/json" -d @- "$API_GITHUB/issues/comments/$COMMENT_ID" >/dev/null
fi
