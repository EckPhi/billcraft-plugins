#!/usr/bin/env bash
set -euo pipefail

# The publisher may bootstrap from this reviewed pre-index catalog snapshot only.
bootstrap=e3dd8a116ce81024236466f609b341133a0279e7
destination=$1
git fetch --depth=1 origin refs/heads/catalog >&2
head=$(git rev-parse FETCH_HEAD)
git archive "$head" | tar -x -C "$destination"
if [[ -f "$destination/catalog.json" ]]; then
    cosign verify-blob --bundle "$destination/catalog.json.sigstore.json" \
      --certificate-identity 'https://github.com/EckPhi/billcraft-plugins/.github/workflows/wasm-catalog.yml@refs/heads/main' \
      --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
      --certificate-github-workflow-repository 'EckPhi/billcraft-plugins' "$destination/catalog.json" >&2
elif [[ "$head" != "$bootstrap" ]]; then
    echo "Missing signed catalog index. Refusing to bootstrap from $head" >&2
    exit 1
fi
printf '%s\n' "$head"
