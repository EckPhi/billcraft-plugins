#!/usr/bin/env python3
"""Fail if a built Wasm package needs a BillCraft version that has no public release yet.

The package tests accept BillCraft's main branch in place of an unreleased version. Publishing such a
package could leave a plugin without any release that current BillCraft versions can install.
"""
import argparse
import importlib
import json
from pathlib import Path
import subprocess
import sys

minimum_versions = importlib.import_module("select-billcraft-versions").minimum_versions


def unreleased(minimums, releases):
    public = {release["tag_name"] for release in releases if not release["draft"] and not release["prerelease"]}
    return [version for version in minimums if f"v{version}" not in public]


def read_releases():
    result = subprocess.run(["gh", "api", "--paginate", "--slurp", "repos/EckPhi/billcraft/releases?per_page=100"],
                            check=True, stdout=subprocess.PIPE, text=True)
    return [release for page in json.loads(result.stdout) for release in page]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("packages", type=Path, help="directory containing the built ZIP files")
    args = parser.parse_args()
    missing = unreleased(minimum_versions(args.packages), read_releases())
    if missing:
        sys.exit(f"error: BillCraft {', '.join(missing)} has no public release. "
                 "Run this workflow again after the release.")


if __name__ == "__main__":
    main()
