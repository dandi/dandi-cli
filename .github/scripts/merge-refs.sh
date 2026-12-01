#!/usr/bin/env bash
# Merge pull requests and/or branches of a GitHub repository into the HEAD of
# the clone of it in the current directory.  Used by the "development setup"
# runs of .github/workflows/run-tests.yml; see "Development setups" in
# DEVELOPMENT.md.
#
# Usage: merge-refs.sh OWNER/REPO REF...
#
# A REF is a pull request number (optionally prefixed with "#") or the name of
# a branch in OWNER/REPO (anything all digits is taken for a pull request).  The refs are merged in the order given.  A pull
# request already merged into the repository's default branch is skipped with
# a warning (its squashed commit would likely conflict with its own head); a
# pull request closed without merging and a merge conflict are errors.
#
# Needs `gh` (and GH_TOKEN, in GitHub Actions) to look up pull requests.

set -eu -o pipefail

if [ $# -lt 2 ]; then
    echo "Usage: $0 OWNER/REPO REF..." >&2
    exit 2
fi

repo=$1
shift
url=https://github.com/$repo

merge() {
    git -c user.name="dandi-cli CI" -c user.email="ci@dandi-cli.invalid" \
        merge --no-ff --no-edit "$@"
}

merged=()
for ref in "$@"; do
    ref=${ref#\#}
    if [[ $ref =~ ^[0-9]+$ ]]; then
        name="$repo#$ref"
        IFS=$'\t' read -r state was_merged base default_branch < <(
            gh api "repos/$repo/pulls/$ref" \
                --jq '[.state, .merged, .base.ref, .base.repo.default_branch] | @tsv'
        )
        if [ "$was_merged" = true ] && [ "$base" = "$default_branch" ]; then
            echo "::warning::$name is merged into $default_branch already:" \
                "drop it from the development setup"
            continue
        elif [ "$state" != open ] && [ "$was_merged" != true ]; then
            echo "::error::$name was closed without merging:" \
                "drop it from the development setup"
            exit 1
        fi
        spec="refs/pull/$ref/head"
    else
        name="$repo@$ref"
        spec="refs/heads/$ref"
    fi
    git fetch --quiet "$url" "$spec"
    sha=$(git rev-parse FETCH_HEAD)
    echo "::group::Merging $name ($sha)"
    if ! merge -m "Merge $name for testing" FETCH_HEAD; then
        conflicts=$(git diff --name-only --diff-filter=U | tr '\n' ' ')
        echo "::endgroup::"
        echo "::error::$name ($sha) does not merge into $(git rev-parse HEAD)" \
            "(${merged[*]:+with ${merged[*]} merged; }conflicts in: $conflicts)." \
            "Rebase or stack the pull requests so that they combine cleanly."
        git merge --abort
        exit 1
    fi
    echo "::endgroup::"
    merged+=("$name")
done

echo "$repo: testing $(git rev-parse HEAD)${merged[*]:+ with ${merged[*]} merged}"
