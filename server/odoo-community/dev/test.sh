#!/usr/bin/env bash
# Runs all tests of the module against a disposable Odoo.
set -euo pipefail

dev="$(cd "$(dirname "$0")" && pwd)"
folder="$(mktemp -d)"
settings="$folder/settings.json"
trap '"$dev/stop.sh" "$settings"; rm -rf "$folder"' EXIT

"$dev/start.sh" "$settings"
container="$(docker ps -q --filter "label=billcraft-odoo-dev=$settings" --filter "ancestor=odoo:18.0-20261215")"
echo "Odoo tests" >&2
docker exec "$container" /entrypoint.sh odoo -d tests -i billcraft_connector --without-demo=all \
    --test-tags /billcraft_connector --stop-after-init --http-port 8070 --max-cron-threads=0 --log-level=warn \
    --log-handler odoo.tests.result:INFO
echo "Simultaneous requests" >&2
python3 "$dev/test_concurrency.py" "$settings"
echo "Server protocol" >&2
python3 "$dev/../../../scripts/test-erp-server.py" odoo-community "$settings"
