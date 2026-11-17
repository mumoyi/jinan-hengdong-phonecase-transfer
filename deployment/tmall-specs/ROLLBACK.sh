#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "$0")" && pwd)"
python3 "$here/apply_bundle.py" rollback "${1:?desktop or cloud}" "${2:?source root}" --bundle "$here/MODIFIED_FILE.zip"
