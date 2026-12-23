#!/usr/bin/env python3
"""Build the BillCraft Wasm catalog with Rust 1.93.0 and wasm32-unknown-unknown."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
TARGET = "wasm32-unknown-unknown"
PROVIDERS = {"gisa-v1": "local_gisa_v1", "firmenbuch-hvd": "firmenbuch_hvd"}
MAX_MODULE = 1024 * 1024


def parse_version(version):
    match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version, re.ASCII)
    if not match:
        raise ValueError(f"Package version {version!r} must look like 1.2.3")
    return tuple(int(part) for part in match.groups())


def write_package(destination, manifest, module):
    parse_version(manifest["version"])
    if not module.startswith(b"\0asm\x01\0\0\0") or len(module) > MAX_MODULE:
        raise ValueError(f"{destination.name} has an invalid or oversized Wasm module")
    manifest = {**manifest, "wasm": {"sha256": hashlib.sha256(module).hexdigest()}}
    data = json.dumps(manifest, ensure_ascii=False, indent=2).encode() + b"\n"
    if len(data) > 64 * 1024:
        raise ValueError(f"{destination.name} manifest exceeds BillCraft's size limit")
    with ZipFile(destination, "w") as archive:
        for name, contents in [("manifest.json", data), ("plugin.wasm", module)]:
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, contents)


def check_version(previous, candidate):
    if not previous.exists():
        return
    with ZipFile(previous) as old_archive, ZipFile(candidate) as new_archive:
        old_manifest = json.loads(old_archive.read("manifest.json"))
        new_manifest = json.loads(new_archive.read("manifest.json"))
        old_version, new_version = old_manifest["version"], new_manifest["version"]
        if parse_version(new_version) < parse_version(old_version):
            raise ValueError(f"{candidate.name} would go back from {old_version} to {new_version}. "
                             "Publish the change under a newer version.")
        if old_version == new_version and old_manifest != new_manifest:
            raise ValueError(f"{candidate.name} changed. Bump version in its source manifest before rebuilding.")


def rust_flags():
    """Keep machine-specific paths out of the modules, so moving the checkout or Cargo home changes nothing."""
    cargo_home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo").resolve()
    return "\x1f".join(f"--remap-path-prefix={path}={name}"
                       for path, name in [(ROOT, "/src"), (cargo_home, "/cargo")])


def build(target, source, crate, builder_env=None):
    subprocess.run(
        [os.environ.get("CARGO", "cargo"), "build", "--locked", "--release",
         "--target", TARGET, "--manifest-path", str(source / "Cargo.toml")],
        env={**os.environ, "CARGO_TARGET_DIR": str(target),
             "CARGO_ENCODED_RUSTFLAGS": rust_flags(), **(builder_env or {})},
        check=True,
    )
    return (target / TARGET / "release" / f"{crate}.wasm").read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--previous", type=Path, help="directory containing the previous plugins-v2 archives")
    args = parser.parse_args()
    output = args.output.resolve() / "plugins-v2"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="billcraft-wasm-build-") as directory:
        target = Path(directory)
        for name, crate in PROVIDERS.items():
            source = ROOT / "providers" / name
            manifest = json.loads((source / "manifest.json").read_text())
            capabilities = json.loads((source / "capabilities.json").read_text())
            if manifest["capabilities"] != capabilities or manifest["id"] != name:
                raise ValueError(f"{name} capabilities or ID differ from the manifest")
            write_package(output / f"{name}.zip", manifest, build(target, source, crate))
        source = ROOT / "exporters"
        for path in sorted((source / "manifests").glob("billcraft-*.json")):
            manifest = json.loads(path.read_text())
            if manifest["id"] != path.stem:
                raise ValueError(f"{path.name} does not match the exporter ID")
            name = path.stem.removeprefix("billcraft-")
            module = build(target, source, "billcraft_exporter_guest", {"BILLCRAFT_EXPORTER": name})
            write_package(output / f"{path.stem}.zip", manifest, module)
    if args.previous:
        for archive in output.glob("*.zip"):
            check_version(args.previous / archive.name, archive)


if __name__ == "__main__":
    main()
