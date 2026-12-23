# BillCraft plugin catalog

The generated `catalog` branch carries `catalog.json` and `catalog.json.sigstore.json`.
Both are published in one commit after the versioned assets are available. The branch also
carries the existing directory layout for clients that predate the signed index.

## Index schema 1

| Field | Meaning |
| --- | --- |
| `schemaVersion` | Index structure version, currently `1`. |
| `generation` | Positive integer that increases when this index changes. |
| `plugins` | Array of entries with a unique, stable manifest `id`, a display `name`, a `kind`, and `releases`. |
| `kind` | `invoice-collector`, `supplier-data-provider`, or `exporter`. |
| `releases[].version` | Stable SemVer, unique within a plugin. |
| `releases[].minBillCraftVersion` | Minimum compatible BillCraft version. The bootstrap floors are in `catalog-compatibility.json`. New packages may declare the same field in their manifest. |
| `releases[].packageSchemaVersion` | Plugin manifest schema version. Legacy collectors default to `1`. |
| `releases[].contractVersion` and `releases[].wasmAbiVersion` | Required for Wasm packages and omitted for invoice collectors. |
| `releases[].downloadUrl` | HTTPS URL of the GitHub release asset under tag `<id>-v<version>`. |
| `releases[].sha256` | Lowercase SHA-256 digest of the complete download, as 64 hex digits. |

Release metadata and asset bytes are immutable once published. Bump the plugin version for
changes to the package or release compatibility. Each Wasm ZIP contains exactly
`manifest.json` and raw `plugin.wasm`. Collector assets remain JSON definitions. The
signature bundle URL is the exact asset URL with `.sigstore.json` appended.

## Publishing and verifying

The `.github/workflows/wasm-catalog.yml` workflow on `refs/heads/main` signs both release
assets and the raw index with Cosign and the GitHub Actions OIDC identity. Consumers pin the
issuer `https://token.actions.githubusercontent.com` and the certificate identity
`https://github.com/EckPhi/billcraft-plugins/.github/workflows/wasm-catalog.yml@refs/heads/main`.
They verify the Sigstore bundles before trusting the index or running an artifact.

Enable immutable releases in the repository settings to have GitHub enforce asset and tag
immutability. The publisher signs and stages each complete candidate on the `catalog-pending` branch
before making any releases public. It creates draft releases, attaches the asset and bundle,
and verifies the anonymously downloadable bytes after publishing. Only then does it advance
the `catalog` branch to the staged commit. If a run stops, the next run finishes publishing
the staged candidate before preparing a new one. It verifies and reuses matching assets and
keeps all previously indexed releases.

The first index starts from the reviewed legacy snapshot pinned in
`scripts/read-catalog-history.sh` and the current build. Later jobs verify the prior signed
index before using its release history.
