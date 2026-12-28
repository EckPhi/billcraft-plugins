# BillCraft plugin catalog

The generated `catalog` branch carries `catalog.json` and `catalog.json.sigstore.json`.
Both are published in one commit after the versioned assets are available. The branch also
carries the existing directory layout for clients that predate the signed index.

## Index schema 1

| Field | Meaning |
| --- | --- |
| `schemaVersion` | Index structure version, currently `1`. |
| `generation` | Positive integer that increases with every change to the index. |
| `plugins` | Array of entries with a unique, stable manifest `id`, a display `name`, a `kind`, and `releases`. |
| `kind` | Currently `invoice-collector`, `supplier-data-provider`, or `exporter`. Later kinds can be added, see [Index compatibility](#index-compatibility). |
| `releases[].version` | Stable SemVer, unique within a plugin. |
| `releases[].minBillCraftVersion` | Minimum compatible BillCraft version, from the required field of the same name in the plugin's manifest. |
| `releases[].packageSchemaVersion` | Plugin manifest schema version. Legacy collectors default to `1`. |
| `releases[].contractVersion` and `releases[].wasmAbiVersion` | Required for Wasm packages and omitted for invoice collectors. |
| `releases[].downloadUrl` | HTTPS URL of the GitHub release asset under tag `<id>-v<version>`. |
| `releases[].sha256` | Lowercase SHA-256 digest of the complete download, as 64 hex digits. |

Release metadata and asset bytes are immutable once published. Bump the plugin version for
changes to the package or release compatibility. Each Wasm ZIP contains exactly
`manifest.json` and raw `plugin.wasm`. Collector assets remain JSON definitions. The
signature bundle URL is the exact asset URL with `.sigstore.json` appended.

## Index compatibility

Released BillCraft versions keep reading this index, so it must stay readable for them. These
rules match the reader introduced in
[EckPhi/billcraft#67](https://github.com/EckPhi/billcraft/pull/67). It skips entries that it does
not understand:

- A plugin of an unknown `kind` is listed as incompatible and cannot be installed.
- A release in an unknown format, or with an unexpected `downloadUrl` or an invalid `sha256`, is
  not offered. The plugin's other releases stay available.
- If two releases of a plugin have the same `version`, neither is offered.

It rejects the whole index if:

- the signature is invalid or the `schemaVersion` is unsupported
- `generation` is invalid, goes backwards, or stays the same after a change
- a plugin has an invalid or duplicate `id`, or lacks `name`, `kind`, or `releases`

BillCraft then keeps using its last verified index. A new installation has none, so its official
store does not load.

| Index change | What to publish |
| --- | --- |
| Add an optional field to the index, a plugin, or a release | Nothing else. Older versions ignore it. |
| Add a plugin kind | Set `minBillCraftVersion` on its releases to the first BillCraft release that supports the kind. |
| Add a release with a new package schema, contract, or ABI version, other release fields, or a different asset | Set `minBillCraftVersion` to the first BillCraft release that supports it. |
| Remove or rename `generation`, `plugins`, a plugin's `id`, `name`, `kind`, or `releases`, or a release's `version` or `minBillCraftVersion`, or change its type | A new index `schemaVersion`. |
| Change the meaning of an existing field | A new index `schemaVersion`. |

Every release needs a stable `version` and `minBillCraftVersion`, whatever its kind or format.
Older versions read them to show "Requires BillCraft X or later". They ignore new fields, so do
not rely on one to restrict a release that they can already install.

Increase `generation` with every change, including additive ones. `scripts/build-catalog-index.py`
does this only when the `plugins` array changes, so extend it before adding a top-level field. It
also accepts only the current kinds and needs an update before a new one can be published.

Publish an index with a new `schemaVersion` at a new URL, and keep the current one available for
released versions. They also depend on the current index URL and the publisher identity below, and
reject an index larger than 2 MiB.

## Removing a plugin or a release

The index keeps every plugin that it has listed, even if its source is missing from a build. To
remove one, delete its source and add its ID to `catalog-removed.json`. The build fails if a listed
ID still has a package.

To remove single releases, add each one as `<id>@<version>`, for example `gisa-v1@0.1.2`. The
plugin needs at least one other release, and the build fails if a listed version is the current one.
BillCraft offers the newest compatible release, so also list older releases that should not be
offered instead. If the remaining releases need a newer BillCraft, older versions name the version to
install. Installed copies of a removed release keep working.

A removal takes effect on a server after its next successful catalog refresh. If the refresh fails,
BillCraft shows a warning and uses the last index it verified. The server can then still install a
removed release that this index lists.

Keep the entries in the list and do not reuse a removed ID or version. The GitHub releases stay
available for existing links.

## Publishing and verifying

The `.github/workflows/wasm-catalog.yml` workflow on `refs/heads/main` signs both release
assets and the raw index with Cosign and the GitHub Actions OIDC identity. Consumers pin the
issuer `https://token.actions.githubusercontent.com` and the certificate identity
`https://github.com/EckPhi/billcraft-plugins/.github/workflows/wasm-catalog.yml@refs/heads/main`.
They verify the Sigstore bundles before trusting the index or running an artifact.

The packages are published only after the `test-packages` job has installed and run the same ZIP
files in BillCraft. See [Test the packages in BillCraft](README.md#test-the-packages-in-billcraft).
The `publish` job also stops if a package needs a BillCraft version without a public GitHub release.
Nothing in the catalog changes then, and later commits are not published either. After BillCraft is
released, run the whole workflow again so that the packages are also tested with that release.

Enable immutable releases in the repository settings to have GitHub enforce asset and tag
immutability. The publisher signs and stages each complete candidate on the `catalog-pending` branch
before making any releases public. It creates draft releases, attaches the asset and bundle,
and verifies the anonymously downloadable bytes after publishing. Only then does it advance
the `catalog` branch to the staged commit. If a run stops, the next run finishes publishing
the staged candidate before preparing a new one. The candidate includes the
`catalog-removed.json` it was built with, so later changes to this file do not affect its
recovery. The run verifies and reuses matching assets and keeps all previously indexed releases.

Each run verifies the prior signed index before using its release history, and stops if the
`catalog` branch has none.
