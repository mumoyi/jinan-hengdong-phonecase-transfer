#!/usr/bin/env bash
set -euo pipefail
release=/opt/dysku-deploy-jinan-20261111-01
cd /opt/dysku
test "$(docker compose -f docker-compose.cloud.yml config --images)" = dysku-admin:latest
python3 "$release/apply_cloud_patch.py" check /opt/dysku
docker exec -i dysku-admin-1 python - <<'PY'
from pathlib import Path
import os, sqlite3
from app.config import DB_PATH
with sqlite3.connect(DB_PATH) as source:
    active=source.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running')").fetchone()[0]
    if active:raise SystemExit('DEPLOYMENT_WAIT: collection tasks are active')
    folder=Path('/app/data/.jinan-backups/20261111-01')
    folder.mkdir(mode=0o700,parents=True,exist_ok=False)
    target=folder/'app.db'
    with sqlite3.connect(target) as backup:
        source.backup(backup)
        assert backup.execute('PRAGMA quick_check').fetchone()[0]=='ok'
    os.chmod(target,0o600)
    print('DATABASE_BACKUP_OK; active collection tasks=0')
PY
python3 "$release/apply_cloud_patch.py" apply /opt/dysku
trap 'code=$?; if [ "$code" -ne 0 ]; then bash "$release/ROLLBACK.sh"; fi; exit "$code"' EXIT
docker tag dysku-admin:jinan-desktop-20261111-01 dysku-admin:latest
docker compose -f docker-compose.cloud.yml up -d --no-build --force-recreate admin
ready=0
for attempt in $(seq 1 15); do
  if docker exec dysku-admin-1 python -c 'import urllib.request,json; h=json.load(urllib.request.urlopen("http://127.0.0.1:8787/api/health",timeout=2)); s=json.load(urllib.request.urlopen("http://127.0.0.1:8787/open/openapi.json",timeout=2)); assert "/desktop/login" in s["paths"]; assert "idempotency_key" in s["components"]["schemas"]["OpenTaskIn"]["properties"]' 2>/dev/null; then
    ready=1
    break
  fi
  sleep 2
done
test "$ready" = 1
docker exec dysku-admin-1 python -c 'import sqlite3; from app.config import DB_PATH; c=sqlite3.connect(DB_PATH); assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok"; assert c.execute("SELECT name FROM sqlite_master WHERE name=?",("desktop_task_requests",)).fetchone(); print("DATABASE_MIGRATION_OK; tasks="+str(c.execute("SELECT count(*) FROM tasks").fetchone()[0]))'
trap - EXIT
echo 'PRODUCTION_DEPLOYED: desktop auth and collection idempotency ready'
