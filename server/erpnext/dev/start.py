#!/usr/bin/env python3
"""Start a disposable ERPNext with the app and synthetic data. Writes its settings to a JSON file."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

DEV = Path(__file__).resolve().parent
# Each checkout gets its own containers.
PROJECT = "billcraft-erpnext-" + hashlib.sha256(str(DEV).encode()).hexdigest()[:8]
COMPOSE = ["docker", "compose", "-p", PROJECT, "-f", str(DEV / "compose.yml")]
EXEC = [*COMPOSE, "exec", "-T", "erpnext"]
MODULE = "apps/billcraft_connector/dev"
ADMIN = [*EXEC, "env/bin/python", f"{MODULE}/admin.py"]
SERVER = ["env/bin/gunicorn", "--chdir=sites", "--bind=0.0.0.0:8000", "--workers=2", "--threads=4",
          "--worker-class=gthread", "--timeout=120", "frappe.app:application"]


def run(command, **options):
    return subprocess.run(command, check=True, text=True, **options)


def main():
    if len(sys.argv) != 2:
        sys.exit(f"Usage: {sys.argv[0]} <settings.json>")
    run([*COMPOSE, "up", "--detach", "--wait"])
    run([*EXEC, "bash", f"{MODULE}/setup.sh"])
    seeded = run([*ADMIN, "seed"], stdout=subprocess.PIPE).stdout
    run([*COMPOSE, "exec", "--detach", "erpnext", *SERVER])
    address = run([*COMPOSE, "port", "erpnext", "8000"], stdout=subprocess.PIPE).stdout.strip()
    settings = {
        "base_url": f"http://{address}",
        **json.loads(seeded.splitlines()[-1]),
        "invoice_post_command": [*ADMIN, "post"],
        "invoice_edit_command": [*ADMIN, "edit"],
        "invoice_cancel_command": [*ADMIN, "cancel"],
        "invoice_delete_command": [*ADMIN, "delete"],
        "bank_payment_command": [*ADMIN, "bank_payment"],
        "bank_undo_command": [*ADMIN, "bank_undo"],
        "assign_command": [*ADMIN, "assign"],
        "unassign_command": [*ADMIN, "unassign"],
        "rename_vendor_command": [*ADMIN, "rename_vendor"],
        "suppliers_command": [*ADMIN, "suppliers"],
        "upload_command": [*ADMIN, "upload"],
        "upload_state_command": [*ADMIN, "upload_state"],
    }
    for _ in range(60):
        try:
            urlopen(settings["base_url"] + "/api/method/ping", timeout=10).close()
            break
        except (URLError, ConnectionError):
            time.sleep(1)
    else:
        sys.exit("ERPNext did not start.")
    Path(sys.argv[1]).write_text(json.dumps(settings, indent=2))


if __name__ == "__main__":
    main()
