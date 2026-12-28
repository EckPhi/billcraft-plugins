#!/bin/bash
# Runs in the ERPNext container. Installs the app as the README describes, on a new site.
set -euo pipefail
cd /home/frappe/frappe-bench
bench set-config -g db_host db
for name in cache queue socketio; do bench set-config -g "redis_$name" redis://redis:6379; done
uv pip install --quiet --python env/bin/python --no-deps -e apps/billcraft_connector
printf 'frappe\nerpnext\nbillcraft_connector\n' > sites/apps.txt
# Frappe finds the site by the host name of the request.
bench new-site 127.0.0.1 --mariadb-user-host-login-scope='%' --db-root-password disposable \
  --admin-password disposable --install-app erpnext
bench --site 127.0.0.1 install-app billcraft_connector
# Lets the app itself answer when a file is larger than 25 MiB.
bench --site 127.0.0.1 set-config max_file_size 27262976
