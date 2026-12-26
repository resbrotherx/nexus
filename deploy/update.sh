#!/bin/sh
# Run on the server as root: gets the newest code from GitHub and restarts Nexus.
set -e
cd /srv/nexus/app
# Start again after getting the code: this script may have changed too.
if [ "$1" != pulled ]; then
    git pull --ff-only origin main
    exec deploy/update.sh pulled
fi
/srv/nexus/venv/bin/pip install -q -r requirements.txt
PLAYWRIGHT_BROWSERS_PATH=/srv/nexus/browsers /srv/nexus/venv/bin/playwright install --only-shell chromium
cp deploy/nexus.service /etc/systemd/system/nexus.service
systemctl daemon-reload
systemctl restart nexus
systemctl --no-pager --lines=0 status nexus
