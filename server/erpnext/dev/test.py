#!/usr/bin/env python3
"""Run the tests in the container of start.py. Takes the settings file, and optionally test names."""
from pathlib import Path
import subprocess
import sys

from start import EXEC, MODULE

if len(sys.argv) < 2:
    sys.exit(f"Usage: {sys.argv[0]} <settings.json> [NativeTests.test_name RoutingTests.test_name ChangeTests.test_name LiveTests.test_name LinkTests.test_name VendorTests.test_name PageTests.test_name MatchingTests.test_name CreditNoteTests.test_name ...]")
names = sys.argv[2:]
failed = False
for script, tests in (("test_native.py", "NativeTests"), ("test_routing.py", "RoutingTests"),
                      ("test_changes.py", "ChangeTests"), ("test_live.py", "LiveTests"), ("test_links.py", "LinkTests"), ("test_vendors.py", "VendorTests"), ("test_page.py", "PageTests"),
                      ("test_matching.py", "MatchingTests"), ("test_credit_notes.py", "CreditNoteTests")):
    chosen = [name for name in names if name.startswith(tests)]
    if names and not chosen:
        continue
    command = ["env/bin/python", f"{MODULE}/{script}", Path(sys.argv[1]).read_text(), *chosen]
    failed |= subprocess.run([*EXEC, *command]).returncode != 0
sys.exit(failed)
