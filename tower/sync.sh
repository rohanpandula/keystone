#!/bin/bash
# Run from an authenticated developer machine, never the Docker host.
set -eu
repo=${1:?Pass owner/keystone}
[[ "$repo" != seeARMS/keystone ]]
[[ $(gh api "repos/$repo" --jq .parent.full_name) == seeARMS/keystone ]]
gh repo sync "$repo" --source seeARMS/keystone --branch main
gh api -X POST "repos/$repo/merges" -f base=codex/tower -f head=main --silent
echo "$(date) upstream merged"
