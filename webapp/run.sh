#!/bin/zsh
cd "$(dirname "$0")"
PORT="${EBOOK_READER_WEB_PORT:-8765}"
if curl -s -m 1 "http://127.0.0.1:${PORT}/api/shelf" >/dev/null 2>&1; then
  echo "WeRead reader already running at http://127.0.0.1:${PORT}"
  while true; do sleep 3600; done
fi
exec /usr/bin/python3 server.py
