#!/usr/bin/env python3
"""Build a versioned catalog from the current assets and a verified prior index."""
import argparse
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZipFile

REPOSITORY = "EckPhi/billcraft-plugins"
ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)
REMOVED = re.compile(rf"[a-z][a-z0-9-]{{0,79}}(@{VERSION.pattern})?", re.ASCII)


def version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError(f"Expected a stable version, got {value!r}")
    return tuple(map(int, value.split(".")))


def assets(directory):
    seen = set()
    for path in sorted([*(directory / "plugins-v2").glob("*.zip"), *(directory / "plugins").glob("*.json")]):
        if path.suffix == ".zip":
            with ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") not in {"exporter", "supplier-data-provider", "financial-integration", "ocr-provider"}:
                raise ValueError(f"Unexpected Wasm plugin kind in {path}")
            if any(type(manifest.get(field)) is not int or manifest[field] < 1
                   for field in ("schemaVersion", "contractVersion", "wasmAbiVersion")):
                raise ValueError(f"Invalid Wasm compatibility fields in {path}")
        else:
            manifest = json.loads(path.read_bytes())
            if manifest.get("kind", "invoice-collector") != "invoice-collector":
                raise ValueError(f"Unexpected collector plugin kind in {path}")
            if manifest.get("schemaVersion", 1) != 1 or any(
                field in manifest for field in ("contractVersion", "wasmAbiVersion")
            ):
                raise ValueError(f"Invalid collector compatibility fields in {path}")
        plugin_id = manifest["id"]
        if (plugin_id != path.stem or not re.fullmatch(r"[a-z][a-z0-9-]{0,79}", plugin_id)
                or plugin_id in seen or not manifest["name"].strip()):
            raise ValueError(f"Invalid or duplicate plugin identity in {path}")
        version(manifest["version"])
        seen.add(plugin_id)
        yield path, manifest


def read_removed(path):
    removed = json.loads(path.read_bytes())
    if not isinstance(removed, list) or not all(
        isinstance(entry, str) and REMOVED.fullmatch(entry) for entry in removed
    ):
        raise ValueError(f"{path.name} must be a list of plugin IDs, or releases such as vendor@1.0.0")
    return frozenset(removed)


def build_index(directory, previous=None, legacy=None, removed=frozenset()):
    if previous and previous["schemaVersion"] != 1:
        raise ValueError("Unsupported previous index schema")
    previous_plugins = [] if previous is None else previous["plugins"]
    plugins = {p["id"]: {**p, "releases": p["releases"].copy()} for p in previous_plugins
               if p["id"] not in removed}
    latest = {} if legacy is None else {m["id"]: (p, m) for p, m in assets(legacy)}
    for path, manifest in assets(directory):
        plugin_id, release_version = manifest["id"], manifest["version"]
        if plugin_id in removed:
            raise ValueError(f"{plugin_id} is listed in catalog-removed.json but still has a package")
        if f"{plugin_id}@{release_version}" in removed:
            raise ValueError(f"{plugin_id} {release_version} is listed in catalog-removed.json but still has a package")
        kind = manifest.get("kind", "invoice-collector")
        floor = manifest.get("minBillCraftVersion")
        try:
            version(floor)
        except ValueError as error:
            raise ValueError(f"{plugin_id} needs minBillCraftVersion in its manifest. {error}") from error
        blob = path.read_bytes()
        release = {
            "version": release_version,
            "minBillCraftVersion": floor,
            "packageSchemaVersion": manifest.get("schemaVersion", 1),
            "downloadUrl": f"https://github.com/{REPOSITORY}/releases/download/{plugin_id}-v{release_version}/{path.name}",
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
        for field in ("contractVersion", "wasmAbiVersion"):
            if field in manifest:
                release[field] = manifest[field]
        if plugin_id in latest:
            old_path, old_manifest = latest[plugin_id]
            old_version = old_manifest["version"]
            if version(release_version) < version(old_version):
                raise ValueError(f"{plugin_id} would downgrade from {old_version}")
            if release_version == old_version and old_path.read_bytes() != blob:
                raise ValueError(f"{plugin_id} needs a version bump")
        plugin = plugins.setdefault(plugin_id, {"id": plugin_id, "kind": kind, "releases": []})
        if plugin["kind"] != kind:
            raise ValueError(f"{plugin_id} changed kind")
        history = plugin["releases"]
        # Removed releases still count, so their versions are not reused.
        used = [r["version"] for r in history]
        used += [entry.split("@")[1] for entry in removed if entry.startswith(f"{plugin_id}@")]
        if used and version(release_version) < max(map(version, used)):
            raise ValueError(f"{plugin_id} would downgrade from the current release")
        existing = next((r for r in history if r["version"] == release_version), None)
        if existing and existing != release:
            raise ValueError(f"{plugin_id} needs a version bump")
        if not existing:
            history.append(release)
            history.sort(key=lambda r: version(r["version"]), reverse=True)
        plugin["name"] = manifest["name"]
    for plugin_id, plugin in plugins.items():
        plugin["releases"] = [r for r in plugin["releases"] if f'{plugin_id}@{r["version"]}' not in removed]
        if not plugin["releases"]:
            raise ValueError(f"{plugin_id} has no releases left. List its ID in catalog-removed.json instead")
    result = [plugins[plugin_id] for plugin_id in sorted(plugins)]
    generation = 1 if previous is None else previous["generation"] + (result != previous_plugins)
    return {"schemaVersion": 1, "generation": generation, "plugins": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True, help="directory with the verified prior index and its packages")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=ROOT,
                        help="directory with catalog-removed.json")
    args = parser.parse_args()
    prior = args.previous / "catalog.json"
    previous = json.loads(prior.read_bytes()) if prior.is_file() else None
    removed = read_removed(args.config / "catalog-removed.json")
    index = build_index(args.dist, previous, args.previous if previous else None, removed)
    args.output.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
