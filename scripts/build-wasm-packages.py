#!/usr/bin/env python3
"""Build the BillCraft Wasm catalog with Rust 1.93.0 and wasm32-unknown-unknown."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
TARGET = "wasm32-unknown-unknown"
# Each plugin is built in a workspace of its own that also contains the shared crates. Cargo then
# identifies them by relative paths, so the location of the checkout does not change the modules.
# The shared crates are not members, so the plugin's lockfile does not need their dev dependencies.
WORKSPACE = """[workspace]
resolver = "2"
members = ["src/{plugin}"]
exclude = ["shared"]

[profile.release]
opt-level = "s"
lto = true
strip = true
panic = "abort"
"""
PLUGIN_FILES = ("manifest.json", "Cargo.toml", "Cargo.lock", "src/lib.rs")
REQUIRED_FIELDS = ("name", "version", "minBillCraftVersion", "kind",
                   "schemaVersion", "contractVersion", "wasmAbiVersion")
MAX_MODULE = 1024 * 1024


def parse_version(version):
    match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version, re.ASCII)
    if not match:
        raise ValueError(f"Version {version!r} must look like 1.2.3")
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


def rust_flags(root):
    """Keep machine-specific paths out of the modules, so moving the sources or Cargo home changes nothing."""
    cargo_home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo").resolve()
    return "\x1f".join(f"--remap-path-prefix={path}={name}"
                       for path, name in [(root, "/src"), (cargo_home, "/cargo")])


def check_manifest(path, manifest):
    missing = [field for field in REQUIRED_FIELDS if manifest.get(field) is None]
    if missing:
        raise ValueError(f"{path} is incomplete. Missing: {', '.join(missing)}")
    for field in ("version", "minBillCraftVersion"):
        try:
            parse_version(str(manifest[field]))
        except ValueError as error:
            raise ValueError(f"{path} has an invalid {field}. {error}") from error


def discover(source):
    """Return the folder and manifest of every plugin in source."""
    plugins = []
    for folder in sorted(path for path in source.iterdir() if path.is_dir()):
        missing = [name for name in PLUGIN_FILES if not (folder / name).is_file()]
        if missing:
            raise ValueError(f"Plugin folder {folder} is incomplete. Missing: {', '.join(missing)}")
        try:
            manifest = json.loads((folder / "manifest.json").read_text())
        except ValueError as error:
            raise ValueError(f"{folder / 'manifest.json'} is not valid JSON: {error}") from error
        plugin_id = manifest.get("id") if isinstance(manifest, dict) else None
        if plugin_id != folder.name:
            raise ValueError(f"Plugin folder {folder} does not match its manifest ID {plugin_id!r}")
        check_manifest(folder / "manifest.json", manifest)
        plugins.append((folder, manifest))
    if not plugins:
        raise ValueError(f"No plugin folders found in {source}")
    return plugins


def cargo(*args, **kwargs):
    return subprocess.run([os.environ.get("CARGO", "cargo"), *args], check=True, **kwargs)


def crate_name(folder):
    """Return the name that Cargo gives the plugin's module."""
    metadata = json.loads(cargo(
        "metadata", "--no-deps", "--format-version", "1", "--manifest-path", str(folder / "Cargo.toml"),
        stdout=subprocess.PIPE,
    ).stdout)
    names = [target["name"] for package in metadata["packages"] for target in package["targets"]
             if "cdylib" in target["crate_types"]]
    if len(names) != 1:
        raise ValueError(f"{folder / 'Cargo.toml'} must define exactly one cdylib target, found {len(names)}")
    return names[0].replace("-", "_")


def build(workspace, target, folder):
    crate = crate_name(folder)
    staged = workspace / "src" / folder.name
    shutil.copytree(folder, staged, ignore=shutil.ignore_patterns("target"))
    (workspace / "Cargo.toml").write_text(WORKSPACE.format(plugin=folder.name))
    shutil.copyfile(folder / "Cargo.lock", workspace / "Cargo.lock")
    cargo(
        "build", "--locked", "--release", "--target", TARGET, "--manifest-path", str(staged / "Cargo.toml"),
        env={**os.environ, "CARGO_TARGET_DIR": str(target), "CARGO_ENCODED_RUSTFLAGS": rust_flags(workspace)},
    )
    return (target / TARGET / "release" / f"{crate}.wasm").read_bytes()


def build_packages(source, shared, output, previous=None):
    plugins = discover(source)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="billcraft-wasm-build-") as directory:
        workspace = Path(directory).resolve() / "workspace"
        shutil.copytree(shared, workspace / "shared", ignore=shutil.ignore_patterns("target"))
        for folder, manifest in plugins:
            archive = output / f"{folder.name}.zip"
            write_package(archive, manifest, build(workspace, workspace.with_name("target"), folder))
            if previous:
                check_version(previous / archive.name, archive)


def test_crates(source, shared):
    """Run the native unit tests of every plugin and shared crate."""
    folders = [path.parent for path in sorted(shared.glob("*/Cargo.toml"))]
    folders += [folder for folder, _ in discover(source)]
    with tempfile.TemporaryDirectory(prefix="billcraft-wasm-test-") as target:
        for folder in folders:
            print(f"Testing {folder.name}", flush=True)
            cargo("test", "--locked", "--manifest-path", str(folder / "Cargo.toml"),
                  env={**os.environ, "CARGO_TARGET_DIR": target})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--previous", type=Path, help="directory containing the previous plugins-v2 archives")
    parser.add_argument("--test", action="store_true", help="run the Rust unit tests instead of building packages")
    args = parser.parse_args()
    try:
        if args.test:
            test_crates(ROOT / "src", ROOT / "shared")
        else:
            build_packages(ROOT / "src", ROOT / "shared", args.output.resolve() / "plugins-v2", args.previous)
    except ValueError as error:
        sys.exit(f"error: {error}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"error: {' '.join(error.cmd)} failed with status {error.returncode}")


if __name__ == "__main__":
    main()
