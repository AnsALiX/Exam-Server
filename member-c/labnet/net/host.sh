#!/usr/bin/env bash
# Runs in the server and the clients: sets the routes, then starts the given command.
# Owner: Member C
#
# Internal networks have no default route, and we add none. Each container learns only the
# way to its counterpart. ROUTES is a list of network@router.
set -euo pipefail
source "$(dirname "$0")/offload.sh"

offload_off
for route in $ROUTES; do
    ip route replace "${route%@*}" via "${route#*@}"
done
touch /tmp/ready # for the health check
exec "$@"
