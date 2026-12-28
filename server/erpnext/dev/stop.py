#!/usr/bin/env python3
"""Remove the disposable ERPNext of this checkout with its data."""
from start import COMPOSE, run

run([*COMPOSE, "down", "--volumes", "--timeout", "2"])
