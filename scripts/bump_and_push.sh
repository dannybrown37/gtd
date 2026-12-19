#!/usr/bin/env bash
# Release the checked-out commit: bump the version, tag it, push both.
# Usage: scripts/bump_and_push.sh <branch>
set -euo pipefail

branch="${1:?usage: bump_and_push.sh <branch>}"
start="$(git rev-parse HEAD)"

# Ask the remote: actions/checkout rewrites origin/<branch> to the run's commit.
branch_moved() {
    local tip
    tip="$(git ls-remote --exit-code origin "refs/heads/$branch")" || exit 1
    [[ "${tip%%[[:space:]]*}" != "$start" ]]
}

leave_to_newer_run() {
    echo "::notice::$branch moved past $start; the newest commit's run releases."
    exit 0
}

if branch_moved; then leave_to_newer_run; fi

# 21: no commit since the last tag calls for a release.
uv run cz --no-raise 21 bump --yes
if [[ "$(git rev-parse HEAD)" == "$start" ]]; then exit 0; fi
tag="$(git describe --tags --exact-match HEAD)"

# cz bumps pyproject.toml only; fold the matching uv.lock into the same commit.
uv lock
if ! git diff --quiet -- uv.lock; then
    git tag -d "$tag"
    git add uv.lock
    git commit --amend --no-edit
    git tag "$tag"
fi

# --atomic: a tag without its branch commit still publishes, and blocks every
# later bump.
if ! git push --atomic origin "HEAD:refs/heads/$branch" "refs/tags/$tag"; then
    if branch_moved; then leave_to_newer_run; fi
    exit 1
fi
