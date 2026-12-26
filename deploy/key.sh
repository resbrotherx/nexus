#!/bin/sh
# Run on the server as root: shows the access key, or makes a new one.
set -e
FILE="${NEXUS_ENV:-/srv/nexus/.env}"
case "$1" in
    show) ;;
    new)
        sed -i "s/^NEXUS_API_KEY=.*/NEXUS_API_KEY=$(openssl rand -hex 24)/" "$FILE"
        systemctl restart nexus
        echo "New key saved. The old key no longer works." >&2 ;;
    *) echo "Use: key.sh show, or key.sh new" >&2; exit 2 ;;
esac
sed -n 's/^NEXUS_API_KEY=//p' "$FILE"
