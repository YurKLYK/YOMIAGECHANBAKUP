#!/bin/sh
# Root-only: install the secret-free staged API bundle. It never restarts services.
set -eu

bundle=/home/minecraftadmin/YOMIAGE/yomiage-bot/migration-work/release-staging/api-server-source.tar.gz
[ -f "$bundle" ] || { echo "Build the API bundle first." >&2; exit 1; }
stamp=$(date +%Y%m%d-%H%M%S)
backup=/opt/yomiage-api-backups/manual-$stamp
mkdir -p "$backup"
cp -a /opt/yomiage-api/api_server /opt/yomiage-api/src "$backup"/
[ ! -d /opt/yomiage-api/locales ] || cp -a /opt/yomiage-api/locales "$backup"/
tar -xzf "$bundle" -C /opt/yomiage-api
chown -R root:root /opt/yomiage-api/api_server /opt/yomiage-api/src
chmod 0644 /opt/yomiage-api/api_server/*.py /opt/yomiage-api/src/*.py
chmod 0644 /opt/yomiage-api/locales/*.json
echo "Applied source. Restart yomiage-api.service separately when ready. Backup: $backup"
