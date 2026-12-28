#!/usr/bin/env bash
# Removes everything that start.sh created for this settings file.
# Usage: stop.sh <settings.json>
set -euo pipefail

folder="$(cd "$(dirname "$1")" && pwd)"
settings="$folder/$(basename "$1")"
label="label=billcraft-odoo-dev=$settings"
containers="$(docker ps -aq --filter "$label")"
if [ -n "$containers" ]; then docker rm -fv $containers > /dev/null; fi
networks="$(docker network ls -q --filter "$label")"
if [ -n "$networks" ]; then docker network rm $networks > /dev/null; fi
rm -f "$settings"
