#!/usr/bin/env bash
set -euo pipefail

SERIAL="${IS01_SERIAL:-}"
ADB_ARGS=()
if [ -n "$SERIAL" ]; then ADB_ARGS=(-s "$SERIAL"); fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVER="${SCRIPT_DIR}/is01_muse_server.py"
PY_BIN="${PY_BIN:-python3}"
PORT="8098"
OPEN_IS01=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift ;;
    --no-open) OPEN_IS01=0 ;;
    -h|--help)
      echo "Usage: ./start_is01_muse.sh [--port 8098] [--no-open]"
      exit 0
      ;;
  esac
  shift
done

if ! command -v "$PY_BIN" >/dev/null 2>&1 && [ ! -x "$PY_BIN" ]; then
  echo "python not found: $PY_BIN" >&2
  exit 1
fi

LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '127.0.0.1')"
URL="http://${LAN_IP}:${PORT}/"

if [ "$OPEN_IS01" -eq 1 ]; then
  (
    sleep 1.2
    if adb "${ADB_ARGS[@]}" get-state >/dev/null 2>&1; then
      echo "[start_is01_muse] Waking IS01 and opening ${URL}"
      adb "${ADB_ARGS[@]}" shell "input keyevent 82" >/dev/null 2>&1 || true
      sleep 1.5
      adb "${ADB_ARGS[@]}" shell "am start -n jp.local.is01muse/.MainActivity -a android.intent.action.VIEW -d '${URL}'" >/dev/null 2>&1 || \
        adb "${ADB_ARGS[@]}" shell "am start -n com.android.browser/.BrowserActivity -a android.intent.action.VIEW -d '${URL}'" >/dev/null 2>&1 || true
    else
      echo "[start_is01_muse] IS01${SERIAL:+ (${SERIAL})} not connected; skipping auto-open." >&2
    fi
  ) &
fi

echo "=========================================="
echo "IS01 Echo-Muse: ${URL}"
echo "  Page 1 (Muse):    ${URL}?tab=muse"
echo "  Page 2 (ワンセグ): ${URL}?tab=tv"
echo "  Page 3 (Mac状況):  ${URL}?tab=sys"
echo "停止: Ctrl+C"
echo "=========================================="

exec "$PY_BIN" "$SERVER" --port "$PORT"
