#!/usr/bin/env bash
# Runs all tests of the module against a disposable Odoo.
set -euo pipefail

dev="$(cd "$(dirname "$0")" && pwd)"
folder="$(mktemp -d)"
settings="$folder/settings.json"
trap '"$dev/stop.sh" "$settings"; rm -rf "$folder"' EXIT

"$dev/start.sh" "$settings"
container="$(docker ps -q --filter "label=billcraft-odoo-dev=$settings" --filter "ancestor=odoo:20.0-20261215")"
database="$(docker ps -q --filter "label=billcraft-odoo-dev=$settings" --filter "ancestor=postgres:16.16")"
docker exec "$database" createdb -U odoo -T tests more
docker exec "$container" cp -r /var/lib/odoo/filestore/tests /var/lib/odoo/filestore/more
docker exec "$container" /entrypoint.sh odoo -d tests -u billcraft_connector --test-tags /billcraft_connector \
    --stop-after-init --http-port 8070 --max-cron-threads=0 --log-level=warn --log-handler odoo.tests.result:INFO \
    > "$folder/odoo.log" 2>&1 &
native=$!
# Purchase orders and Peppol also create vendor bills, but the module works without them.
docker exec "$container" /entrypoint.sh odoo -d more -i purchase,account_peppol -u billcraft_connector \
    --test-tags /billcraft_connector:TestRouting --stop-after-init --http-port 8071 --max-cron-threads=0 \
    --log-level=warn --log-handler odoo.tests.result:INFO > "$folder/more.log" 2>&1 &
more=$!
# The other tests use another database, so they can run meanwhile.
echo "Simultaneous requests" >&2
python3 "$dev/test_concurrency.py" "$settings" || failed=1
echo "Server protocol" >&2
python3 "$dev/../../../scripts/test-erp-server.py" odoo-community "$settings" || failed=1
echo "Odoo tests" >&2
wait "$native" || failed=1
cat "$folder/odoo.log"
echo "Odoo tests with purchase and Peppol" >&2
wait "$more" || failed=1
cat "$folder/more.log"
# A worker process serves one request at a time, so waiting requests need more care than with threads.
echo "Waiting requests with worker processes" >&2
ODOO_SERVER_OPTIONS=--workers=3 "$dev/start.sh" "$settings"
python3 "$dev/test_concurrency.py" "$settings" LiveTests || failed=1
exit "${failed:-0}"
