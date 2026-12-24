#!/usr/bin/env python3
"""Print the BillCraft versions to test the built Wasm packages with, as a GitHub Actions matrix.

Each package is tested with its minBillCraftVersion and with BillCraft's main branch. Until a
minimum version is tagged, main stands in for it, but only while main still has that version.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
from zipfile import ZipFile

REPOSITORY = "https://github.com/EckPhi/billcraft.git"


def minimum_versions(packages):
    versions = set()
    for path in packages.glob("*.zip"):
        with ZipFile(path) as archive:
            versions.add(json.loads(archive.read("manifest.json"))["minBillCraftVersion"])
    if not versions:
        raise ValueError(f"No packages found in {packages}")
    return sorted(versions, key=lambda version: [int(part) for part in version.split(".")])


def select(minimums, tags, main_commit, main_version):
    """Return one matrix entry per build. `minimum` limits a run to the packages that declare it."""
    entries = []
    for version in minimums:
        tag = f"v{version}"
        if tag in tags:
            entries.append({"name": version, "ref": f"refs/tags/{tag}", "release_tag": tag, "minimum": version})
        elif version != main_version:
            raise ValueError(f"BillCraft has no tag {tag}, and its main branch has version {main_version}")
        # Otherwise the run with main, which tests every package, also covers the minimum version.
    return [*entries, {"name": "main", "ref": main_commit, "release_tag": "", "minimum": ""}]


def git(*args):
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, text=True).stdout


def read_repository(url):
    """Return the tags, and the commit and version of the main branch."""
    tags = {line.split("refs/tags/", 1)[1] for line in git("ls-remote", "--tags", "--refs", url).splitlines()}
    with tempfile.TemporaryDirectory() as directory:
        git("clone", "--quiet", "--depth", "1", "--branch", "main", "--no-checkout", url, directory)
        commit = git("-C", directory, "rev-parse", "HEAD").strip()
        cargo = tomllib.loads(git("-C", directory, "show", "HEAD:Cargo.toml"))
    return tags, commit, cargo["package"]["version"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", type=Path, help="directory containing the built ZIP files")
    parser.add_argument("--repository", default=REPOSITORY)
    args = parser.parse_args()
    try:
        entries = select(minimum_versions(args.packages), *read_repository(args.repository))
    except ValueError as error:
        sys.exit(f"error: {error}")
    print(json.dumps(entries))


if __name__ == "__main__":
    main()
