#!/usr/bin/env bash
set -euo pipefail

SOURCE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
TARGET="/root/newapi-manual/inject"
BACKUP="/root/newapi-manual/backups/pricing-sidecar-$(date +%Y%m%d_%H%M%S)"
mkdir -p "$BACKUP"
chmod 700 "$BACKUP"
cp -a /root/newapi.sh "$BACKUP/newapi.sh"
cp -a /usr/local/bin/newapi "$BACKUP/newapi-installed"
cp -a "$TARGET" "$BACKUP/inject"
python3 - "$BACKUP/one-api.db" <<'PY'
from contextlib import closing
import os
import sqlite3
import sys
with closing(sqlite3.connect("/root/new-api/data/one-api.db", timeout=30)) as source:
    with closing(sqlite3.connect(sys.argv[1])) as destination:
        source.backup(destination)
os.chmod(sys.argv[1], 0o600)
print("SQLite backup complete")
PY

for name in pricing_sync.py configure_pricing_sync.py model_status_server.py model_status_nav.js nginx_nav_patch.py about.html; do
  install -m 644 "$SOURCE/$name" "$TARGET/$name"
done
install -m 755 "$SOURCE/newapi.sh" /root/newapi.sh
bash -n /root/newapi.sh
python3 -m py_compile "$TARGET/pricing_sync.py" "$TARGET/configure_pricing_sync.py" "$TARGET/model_status_server.py"
python3 -m py_compile "$TARGET/nginx_nav_patch.py"
python3 "$TARGET/build_model_status_page.py" "$TARGET/about.html" "$TARGET/model-status.html"
/root/newapi.sh deploy
/root/newapi.sh pricing setup
printf 'Backup: %s\n' "$BACKUP"
