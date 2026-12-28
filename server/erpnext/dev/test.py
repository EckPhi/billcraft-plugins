#!/usr/bin/env python3
"""Run test_native.py in the container of start.py. Takes the settings file, and optionally test names."""
from pathlib import Path
import subprocess
import sys

from start import EXEC, MODULE

if len(sys.argv) < 2:
    sys.exit(f"Usage: {sys.argv[0]} <settings.json> [NativeTests.test_name ...]")
command = ["env/bin/python", f"{MODULE}/test_native.py", Path(sys.argv[1]).read_text(), *sys.argv[2:]]
sys.exit(subprocess.run([*EXEC, *command]).returncode)
