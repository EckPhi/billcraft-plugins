#!/usr/bin/env bash
# Starts a disposable Odoo with the module and synthetic data, and writes its settings to a JSON file.
# Usage: start.sh <settings.json>
set -euo pipefail

mkdir -p "$(dirname "$1")"
settings="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
dev="$(cd "$(dirname "$0")" && pwd)"
name="billcraft-odoo-$(openssl rand -hex 4)"
password="$(openssl rand -hex 16)"
# stop.sh finds everything by this label.
label="billcraft-odoo-dev=$settings"
# For example --workers=3. Without it, Odoo serves each request in a thread.
options="-d billcraft --proxy-mode --db-filter=^billcraft\$ --max-cron-threads=0"
server="$options ${ODOO_SERVER_OPTIONS:-}"
trap '"$dev/stop.sh" "$settings"' ERR

"$dev/stop.sh" "$settings"
docker network create --label "$label" "$name" > /dev/null
docker run -d --name "$name-db" --network "$name" --label "$label" \
    -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo -e POSTGRES_DB=postgres \
    postgres:16.16 > /dev/null
docker run -d --name "$name" --network "$name" --label "$label" -p 127.0.0.1::8069 -e HOST="$name-db" \
    -v "$dev/../billcraft_connector:/mnt/extra-addons/billcraft_connector:ro" \
    --entrypoint sleep odoo:20.0-20261215 infinity > /dev/null

echo "Installing the module" >&2
docker exec "$name" /entrypoint.sh odoo $options -i billcraft_connector --without-demo=True --stop-after-init \
    --log-level=warn
# An installed copy for the module's own tests.
docker exec "$name-db" createdb -U odoo -T billcraft tests
docker exec "$name" cp -r /var/lib/odoo/filestore/billcraft /var/lib/odoo/filestore/tests
# The last line of the output is the JSON with the synthetic records. Odoo warns about flushing fields
# while it loads the charts of accounts, also without this module.
seed="$(docker exec -i -e ADMIN_PASSWORD="$password" "$name" /entrypoint.sh odoo shell $options --no-http \
    --log-level=error < "$dev/seed.py" | tail -n 1)"
docker exec -d "$name" sh -c "/entrypoint.sh odoo $server > /tmp/odoo.log 2>&1"

base_url="http://$(docker port "$name" 8069/tcp | head -n 1)"
for _ in $(seq 60); do
    if curl -sf -o /dev/null "$base_url/web/login"; then ready=1; break; fi
    sleep 1
done
if [ -z "${ready:-}" ]; then
    docker exec "$name" tail -n 50 /tmp/odoo.log >&2
    false
fi
python3 - "$settings" "$base_url" "$dev/admin.py" "$password" "$seed" "$name-db" <<'PYTHON'
import json
import sys

path, base_url, admin, password, seed, database = sys.argv[1:]
command = [sys.executable, admin, base_url, password]
with open(path, "w") as file:
    json.dump({"base_url": base_url, **json.loads(seed), "invoice_post_command": [*command, "post"],
               "bank_payment_command": [*command, "bank_payment"], "bank_undo_command": [*command, "bank_undo"],
               "assign_command": [*command, "assign"], "unassign_command": [*command, "unassign"],
               "invoice_edit_command": [*command, "edit"], "invoice_cancel_command": [*command, "cancel"],
               "invoice_delete_command": [*command, "delete"], "rename_vendor_command": [*command, "rename_vendor"],
               "suppliers_command": [*command, "suppliers"],
               "upload_command": [*command, "upload"], "upload_state_command": [*command, "upload_state"],
               "sql_command": ["docker", "exec", "-i", database, "psql", "-U", "odoo", "-d", "billcraft", "-qAt",
                               "-v", "ON_ERROR_STOP=1"]},
              file, indent=2)
PYTHON
echo "$base_url (container $name, log in /tmp/odoo.log)" >&2
