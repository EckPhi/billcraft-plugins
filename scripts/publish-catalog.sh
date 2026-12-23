#!/usr/bin/env bash
set -euo pipefail

output=$(cd "$1" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
previous="$scratch/previous"
mkdir "$previous"

catalog_head=$(bash scripts/read-catalog-history.sh "$previous")
pending_ref=refs/heads/catalog-pending
pending_head=$(git ls-remote origin "$pending_ref" | cut -f 1)

promote() {
    local candidate_dir=$1 candidate_commit=$2
    python3 scripts/publish-catalog-releases.py --dist "$candidate_dir" --previous "$previous" \
      --index "$candidate_dir/catalog.json"
    git push origin "$candidate_commit:refs/heads/catalog"
}

if [[ -n "$pending_head" && "$pending_head" != "$catalog_head" ]]; then
    # Include the parent so Git can verify a fast-forward when resuming publication.
    git fetch --depth=2 origin "$pending_ref"
    pending_head=$(git rev-parse FETCH_HEAD)
    parent=$(git rev-parse "$pending_head^")
    if [[ "$parent" != "$catalog_head" ]]; then
        echo "The pending catalog was staged against a different published commit." >&2
        exit 1
    fi
    pending="$scratch/pending"
    mkdir "$pending"
    git archive "$pending_head" | tar -x -C "$pending"
    # Use the settings the candidate was built with. The current ones may have changed since.
    python3 scripts/build-catalog-index.py --dist "$pending" --previous "$previous" --config "$pending" \
      --output "$scratch/rebuilt.json"
    if ! cmp -s "$scratch/rebuilt.json" "$pending/catalog.json"; then
        echo "The pending catalog does not match the published history and staged packages." >&2
        exit 1
    fi
    promote "$pending" "$pending_head"
    catalog_head=$pending_head
    previous=$pending
fi

python3 scripts/build-catalog-index.py --dist "$output" --previous "$previous" --output "$output/catalog.json"
if cmp -s "$output/catalog.json" "$previous/catalog.json" \
    && diff -qr "$output/plugins" "$previous/plugins" >/dev/null \
    && diff -qr "$output/plugins-v2" "$previous/plugins-v2" >/dev/null; then
    exit 0
fi
python3 scripts/publish-catalog-releases.py --prepare --dist "$output" --previous "$previous" --index "$output/catalog.json"

cp catalog-compatibility.json catalog-removed.json "$output/"
git_dir=$(git rev-parse --absolute-git-dir)
# Build the generated tree without replacing the workflow checkout or its index.
GIT_INDEX_FILE="$scratch/index" git -C "$output" --git-dir="$git_dir" --work-tree="$output" add -f -- \
  plugins plugins-v2 catalog.json catalog.json.sigstore.json catalog-compatibility.json catalog-removed.json
tree=$(GIT_INDEX_FILE="$scratch/index" git write-tree)
candidate=$(git -c user.name='github-actions[bot]' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  commit-tree "$tree" -p "$catalog_head" -m "Publish catalog from $GITHUB_SHA")
git push origin "$candidate:$pending_ref"
promote "$output" "$candidate"
