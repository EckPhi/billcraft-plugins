#!/usr/bin/env python3
"""Run BillCraft's contract tests against every built ERP adapter.

All adapters use the same server protocol, so they must all pass the same synthetic transcript.
BillCraft's own host and validators run the packages. No requests leave this computer.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

TRANSCRIPT = Path(__file__).resolve().parents[1] / "tests/fixtures/financial/transcript.json"
TEST = "financial::tests::external_adapter_conformance"


def adapters(folder):
    found = []
    for path in sorted(folder.resolve().glob("*.zip")):
        with ZipFile(path) as archive:
            if json.loads(archive.read("manifest.json")).get("kind") == "financial-integration":
                found.append(path)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("billcraft", type=Path, help="BillCraft source checkout")
    parser.add_argument("packages", type=Path, help="directory containing the built ZIP files")
    args = parser.parse_args()
    packages = adapters(args.packages)
    if not packages:
        sys.exit(f"error: No ERP adapters found in {args.packages}")
    failed = []
    for package in packages:
        print(f"Testing {package.name}", flush=True)
        result = subprocess.run(
            ["cargo", "test", "--locked", "--no-default-features", "--bin", "billcraft", TEST, "--",
             "--exact", "--ignored"],
            cwd=args.billcraft, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "BILLCRAFT_FINANCIAL_TEST_PACKAGE": str(package),
                 "BILLCRAFT_FINANCIAL_TEST_TRANSCRIPT": str(TRANSCRIPT)})
        print(result.stdout, flush=True)
        # A renamed test would otherwise pass without running.
        if result.returncode or "1 passed" not in result.stdout:
            failed.append(package.name)
    if failed:
        sys.exit(f"error: The contract tests failed for {', '.join(failed)}")


if __name__ == "__main__":
    main()
