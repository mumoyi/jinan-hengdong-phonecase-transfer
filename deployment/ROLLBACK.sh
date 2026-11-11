#!/usr/bin/env bash
set -euo pipefail
release=/opt/dysku-deploy-jinan-20261111-01
cd /opt/dysku
python3 "$release/apply_cloud_patch.py" rollback /opt/dysku
docker tag dysku-admin:jinan-before-20261111-01 dysku-admin:latest
docker compose -f docker-compose.cloud.yml up -d --no-build --force-recreate admin
echo 'PRODUCTION_ROLLBACK_STARTED: previous source/image restored; database retained'
