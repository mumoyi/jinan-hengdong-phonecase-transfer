#!/usr/bin/env bash
set -euo pipefail
stage=/opt/dysku-tmall-1.0.15
cd /opt/dysku
python3 "$stage/apply_bundle.py" check cloud /opt/dysku
docker exec -i dysku-admin-1 python - <<'PY'
import sqlite3
from pathlib import Path
from app.config import DB_PATH
with sqlite3.connect(DB_PATH) as c:
    active=c.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running')").fetchone()[0]
    if active:raise SystemExit('DEPLOYMENT_WAIT: active collection tasks='+str(active))
    target=Path('/app/data/.tmall-1.0.15-backup')
    target.mkdir(exist_ok=False)
    with sqlite3.connect(target/'before.db') as backup:
        c.backup(backup)
        assert backup.execute('PRAGMA quick_check').fetchone()[0]=='ok'
    print('DATABASE_BACKUP_OK')
PY
docker tag dysku-admin:latest dysku-admin:before-tmall-1.0.15
python3 "$stage/apply_bundle.py" apply cloud /opt/dysku
rollback_on_error() {
  result=$?
  if [ "$result" -ne 0 ]; then
    python3 "$stage/apply_bundle.py" rollback cloud /opt/dysku
    docker tag dysku-admin:before-tmall-1.0.15 dysku-admin:latest
    docker compose -f docker-compose.cloud.yml up -d --no-build --force-recreate admin
  fi
  exit "$result"
}
trap rollback_on_error EXIT
docker compose -f docker-compose.cloud.yml build admin
docker run --rm -e AGENT_HOME=/tmp/tmall-contract-tests -v /opt/dysku/tests:/checks:ro dysku-admin:latest python -m unittest discover -s /checks -v
docker compose -f docker-compose.cloud.yml up -d --no-build --force-recreate admin
ready=0
for attempt in $(seq 1 20); do
  if docker exec dysku-admin-1 python -c 'import json,urllib.request;json.load(urllib.request.urlopen("http://127.0.0.1:8787/api/health",timeout=2));s=json.load(urllib.request.urlopen("http://127.0.0.1:8787/open/openapi.json",timeout=2));assert "structured_specs" in s["components"]["schemas"]["ResultOut"]["properties"]' 2>/dev/null; then
    ready=1
    break
  fi
  sleep 2
done
test "$ready" = 1
docker exec dysku-admin-1 python -c 'import sqlite3;from app.config import DB_PATH;c=sqlite3.connect(DB_PATH);assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok";assert "structured_specs_json" in [r[1] for r in c.execute("PRAGMA table_info(tasks)")];print("DATABASE_AND_CONTRACT_OK")'
chmod +x "$stage/ROLLBACK.sh"
trap - EXIT
echo PRODUCTION_TMALL_SPECS_DEPLOYED
