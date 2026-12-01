#!/bin/bash

set -eo pipefail

if [ -n "$COMMENT_FILE" ] && [ -f "$COMMENT_FILE" ]; then
  echo "COMMENT_FILE: $COMMENT_FILE"
  COMMENT=$(cat "$COMMENT_FILE")
fi

if [ -z "$COMMENT" ]; then
  echo "No comment provided, skipping comment"
  exit 0
fi

if ! (command -v jq >/dev/null 2>&1); then
  echo "This command requires jq to be installed"
  exit 1
fi

if [ -z "$CIRCLE_BRANCH" ]; then
  echo "No Branch detected, tag pipelines will not have a PR."
  exit 0
fi

if [ -z "$GITHUB_TOKEN" ]; then
  echo "This command requires a GITHUB_TOKEN env var"
  exit 1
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
  exit "$FAIL_WITHOUT_PR"
fi

echo "PR_NUMBER: $PR_NUMBER"
FULL_COMMENT_TAG=""
COMMENT_ID=""

echo "$COMMENT" > body.md

if [ -n "$COMMENT_TAG" ]; then
  echo "COMMENT_TAG: $COMMENT_TAG"
  FULL_COMMENT_TAG="<!-- toolbelt/post_pr_comment ${COMMENT_TAG} -->"
  COMMENT_ID=$(
    github_api "$API_GITHUB/issues/$PR_NUMBER/comments?per_page=100" |
      jq -r --arg tag "$FULL_COMMENT_TAG" '[.[] | select(.body | contains($tag))][0].id // empty'
  )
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
