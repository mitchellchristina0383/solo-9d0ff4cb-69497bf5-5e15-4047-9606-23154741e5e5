#!/bin/sh
# 容器入口：先确保旧库样例存在（幂等），再启动 API
set -e

python scripts/seed_legacy.py

# 可选：容器启动后自动开始后台回填（默认关闭，便于在 /docs 手动分批演示）
if [ "${AUTO_START_BACKFILL:-false}" = "true" ]; then
  (
    # 等 uvicorn 就绪后调用管理接口启动后台回填线程
    python - <<'PY' &
import time
import urllib.request

for _ in range(60):
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=1)
        break
    except Exception:
        time.sleep(0.5)
req = urllib.request.Request(
    "http://127.0.0.1:8000/api/admin/backfill/start", method="POST"
)
urllib.request.urlopen(req, timeout=5).read()
print("[entrypoint] 后台自动回填已启动")
PY
  )
fi

exec uvicorn app.main:app --host 0.0.0.0 --port 8000
