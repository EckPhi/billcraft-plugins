#!/usr/bin/env python3
"""Run BillCraft's contract tests against every built ERP adapter.

All adapters use the same server protocol, so they must all pass the same synthetic transcript.
BillCraft's own host and validators run the packages. No requests leave this computer.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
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
    command = ["cargo", "test", "--locked", "--no-default-features", "--bin", "billcraft"]
    if subprocess.run([*command, "--no-run"], cwd=args.billcraft).returncode:
        sys.exit("error: Could not build BillCraft's tests")

    def run(package):
        return subprocess.run(
            [*command, TEST, "--", "--exact", "--ignored"],
            cwd=args.billcraft, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "BILLCRAFT_FINANCIAL_TEST_PACKAGE": str(package),
                 "BILLCRAFT_FINANCIAL_TEST_TRANSCRIPT": str(TRANSCRIPT)})

    failed = []
    # Most of the time goes into compiling the Wasm module for every case, on one core.
    with ThreadPoolExecutor(2) as pool:
        for package, result in zip(packages, pool.map(run, packages)):
            print(f"{package.name}\n{result.stdout}", flush=True)
            # A renamed test would otherwise pass without running.
            if result.returncode or "1 passed" not in result.stdout:
                failed.append(package.name)
    if failed:
        sys.exit(f"error: The contract tests failed for {', '.join(failed)}")


if __name__ == "__main__":
    main()
