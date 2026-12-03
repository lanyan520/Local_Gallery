#!/usr/bin/env bash
# 本地图库 · 一键启动
# 用法：./start.sh    （首次请先跑 python3 scripts/init_folders.py）
set -e

cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 $PY，请先安装 Python 3.10 或以上：https://www.python.org/downloads/"
  exit 1
fi

if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 版本太低（需要 3.10+），当前是 $("$PY" -V 2>&1)"
  exit 1
fi

PORT=$("$PY" - <<'EOF'
import json
try:
    print(json.load(open("config.json", encoding="utf-8")).get("port", 8791))
except Exception:
    print(8791)
EOF
)

# 端口被占（多半是上次没关干净）就先清掉，否则新服务起不来
if lsof -ti tcp:"$PORT" >/dev/null 2>&1; then
  echo "端口 $PORT 已被占用，正在结束旧进程…"
  lsof -ti tcp:"$PORT" | xargs kill -9 2>/dev/null || true
  sleep 1
fi

if [ ! -d images ] || [ -z "$(ls -A images 2>/dev/null | grep -v '^\.gitkeep$')" ]; then
  echo "提示：images/ 还是空的，先跑一次 python3 scripts/init_folders.py 会有完整分类目录"
fi

echo "本地图库 → http://127.0.0.1:$PORT"
( sleep 1.2; open "http://127.0.0.1:$PORT" 2>/dev/null || true ) &

exec "$PY" server.py
