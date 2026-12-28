#!/usr/bin/env bash
set -euo pipefail

SERIAL="${IS01_SERIAL:-}"
ADB_ARGS=()
if [ -n "$SERIAL" ]; then ADB_ARGS=(-s "$SERIAL"); fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DTV_SRC="${SCRIPT_DIR}/dtvstream.c"
DTV_BIN_LOCAL="${SCRIPT_DIR}/dtvstream"
DTV_BIN_REMOTE="/data/local/tmp/dtvstream"
MIC_SRC="${SCRIPT_DIR}/micstream.c"
MIC_BIN_LOCAL="${SCRIPT_DIR}/micstream"
MIC_BIN_REMOTE="/data/local/tmp/micstream"
GUI_SRC="${SCRIPT_DIR}/IS01TV.swift"
GUI_BIN="${SCRIPT_DIR}/IS01TV"

CH="25"
QUALITY="metalfx"
LAN_PORT="8088"
VID_PORT="15557"
CTRL_PORT="15558"
AUDIO_PORT="15559"
NO_HOME=0
NO_MIC=0

while [ "$#" -gt 0 ]; do
  arg="$1"
  case "$arg" in
    --ch)       CH="$2"; shift ;;
    --ch=*)     CH="${arg#--ch=}" ;;
    --quality)  QUALITY="$2"; shift ;;
    --quality=*) QUALITY="${arg#--quality=}" ;;
    --ai)       QUALITY="ai" ;;
    --fast)     QUALITY="fast" ;;
    --raw)      QUALITY="raw" ;;
    --port)     LAN_PORT="$2"; shift ;;
    --port=*)   LAN_PORT="${arg#--port=}" ;;
    --no-home)  NO_HOME=1 ;;
    --no-mic)   NO_MIC=1 ;;
    -h|--help)
      echo "Usage: ./lan_watch.sh [--ch <13..62>] [--quality <fast|metalfx|ai|raw>] [--ai|--fast|--raw] [--port <8088>] [--no-home] [--no-mic]"
      echo "  Headless LAN MJPEG server (no window on Mac) for viewing IS01 OneSeg from smartphones."
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
  shift
done

if ! [[ "$CH" =~ ^[0-9]+$ ]] || [ "$CH" -lt 13 ] || [ "$CH" -gt 62 ]; then
  echo "Invalid --ch value: ${CH} (must be 13..62)" >&2
  exit 1
fi

if ! adb "${ADB_ARGS[@]}" get-state >/dev/null 2>&1; then
  echo "IS01${SERIAL:+ (${SERIAL})} が見つかりません。USB接続を確認してください。" >&2
  exit 1
fi

if [ ! -x "$DTV_BIN_LOCAL" ] || [ "$DTV_SRC" -nt "$DTV_BIN_LOCAL" ]; then
  python3 "${SCRIPT_DIR}/build_arm_elf.py" "$DTV_SRC" "$DTV_BIN_LOCAL"
fi
LOCAL_SIZE="$(wc -c < "$DTV_BIN_LOCAL" | tr -d ' ')"
REMOTE_SIZE="$(adb "${ADB_ARGS[@]}" shell "ls -l ${DTV_BIN_REMOTE}" 2>/dev/null | awk '{print $4}' | tr -d '\r' || true)"
if [ "$REMOTE_SIZE" != "$LOCAL_SIZE" ]; then
  echo "Uploading dtvstream (${LOCAL_SIZE} bytes) to IS01..."
  adb "${ADB_ARGS[@]}" push "$DTV_BIN_LOCAL" "$DTV_BIN_REMOTE" >/dev/null
  adb "${ADB_ARGS[@]}" shell "chmod 755 ${DTV_BIN_REMOTE}"
fi

if [ "$NO_MIC" -eq 0 ]; then
  if [ ! -x "$MIC_BIN_LOCAL" ] || [ "$MIC_SRC" -nt "$MIC_BIN_LOCAL" ]; then
    python3 "${SCRIPT_DIR}/build_arm_elf.py" "$MIC_SRC" "$MIC_BIN_LOCAL"
  fi
  MIC_LOCAL_SIZE="$(wc -c < "$MIC_BIN_LOCAL" | tr -d ' ')"
  MIC_REMOTE_SIZE="$(adb "${ADB_ARGS[@]}" shell "ls -l ${MIC_BIN_REMOTE}" 2>/dev/null | awk '{print $4}' | tr -d '\r' || true)"
  if [ "$MIC_REMOTE_SIZE" != "$MIC_LOCAL_SIZE" ]; then
    echo "Uploading micstream (${MIC_LOCAL_SIZE} bytes) to IS01..."
    adb "${ADB_ARGS[@]}" push "$MIC_BIN_LOCAL" "$MIC_BIN_REMOTE" >/dev/null
    adb "${ADB_ARGS[@]}" shell "chmod 755 ${MIC_BIN_REMOTE}"
  fi
fi

if [ ! -x "$GUI_BIN" ] || [ "$GUI_SRC" -nt "$GUI_BIN" ]; then
  echo "Building IS01TV headless LAN server..."
  /usr/bin/swiftc -swift-version 5 -O \
    -framework Cocoa -framework QuartzCore -framework Metal -framework MetalFX \
    -framework MetalPerformanceShaders -framework MetalPerformanceShadersGraph \
    -framework CoreImage -framework ImageIO -framework UniformTypeIdentifiers \
    "$GUI_SRC" -o "$GUI_BIN"
fi

ADB_PID=""
MIC_PID=""
CLEANED=0
cleanup() {
  if [ "$CLEANED" -eq 1 ]; then
    return
  fi
  CLEANED=1
  if [ -n "$MIC_PID" ]; then
    kill "$MIC_PID" >/dev/null 2>&1 || true
    wait "$MIC_PID" >/dev/null 2>&1 || true
  fi
  python3 -c '
import socket
for cmd in (b"audio 0\n", b"quit\n"):
    try:
        with socket.create_connection(("127.0.0.1", 15558), timeout=1.2) as s:
            s.settimeout(1.2)
            s.sendall(cmd)
            try:
                s.recv(16)
            except Exception:
                pass
    except Exception:
        pass
' >/dev/null 2>&1 || true
  if [ -n "$ADB_PID" ]; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if ! kill -0 "$ADB_PID" >/dev/null 2>&1; then
        break
      fi
      sleep 0.2
    done
    kill "$ADB_PID" >/dev/null 2>&1 || true
    wait "$ADB_PID" >/dev/null 2>&1 || true
  fi
  if [ "$NO_MIC" -eq 0 ]; then
    REMOTE_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream|micstream/{print $2}' | tr -d '\r' || true)"
  else
    REMOTE_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream/{print $2}' | tr -d '\r' || true)"
  fi
  KILLED_REMOTE=0
  for p in $REMOTE_PIDS; do
    KILLED_REMOTE=1
    adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
  done
  if [ "$KILLED_REMOTE" -eq 1 ]; then
    adb "${ADB_ARGS[@]}" shell "${DTV_BIN_REMOTE} ${CH} s" >/dev/null 2>&1 || true
  fi
  adb "${ADB_ARGS[@]}" forward --remove "tcp:${VID_PORT}" >/dev/null 2>&1 || true
  adb "${ADB_ARGS[@]}" forward --remove "tcp:${CTRL_PORT}" >/dev/null 2>&1 || true
  if [ "$NO_MIC" -eq 0 ]; then
    adb "${ADB_ARGS[@]}" forward --remove "tcp:${AUDIO_PORT}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

if [ "$NO_MIC" -eq 0 ]; then
  OLD_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream|micstream/{print $2}' | tr -d '\r' || true)"
else
  OLD_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream/{print $2}' | tr -d '\r' || true)"
fi
for p in $OLD_PIDS; do
  adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
done

adb "${ADB_ARGS[@]}" forward "tcp:${VID_PORT}" "tcp:${VID_PORT}" >/dev/null
adb "${ADB_ARGS[@]}" forward "tcp:${CTRL_PORT}" "tcp:${CTRL_PORT}" >/dev/null
if [ "$NO_MIC" -eq 0 ]; then
  adb "${ADB_ARGS[@]}" forward "tcp:${AUDIO_PORT}" "tcp:${AUDIO_PORT}" >/dev/null
fi

if [ "$NO_HOME" -eq 0 ]; then
  # Send official OneSeg app to background so lid-close onPause won't send dtv_StopVideo
  adb "${ADB_ARGS[@]}" shell "am start -a android.intent.action.MAIN -c android.intent.category.HOME" >/dev/null 2>&1 || true
fi

if [ "$NO_MIC" -eq 0 ]; then
  echo "Starting dtvstream (ch ${CH}) and micstream on IS01..."
else
  echo "Starting dtvstream (ch ${CH}, no-mic) on IS01..."
fi
adb "${ADB_ARGS[@]}" shell "${DTV_BIN_REMOTE} ${CH}" >/dev/null 2>&1 &
ADB_PID=$!
if [ "$NO_MIC" -eq 0 ]; then
  adb "${ADB_ARGS[@]}" shell "${MIC_BIN_REMOTE}" >/dev/null 2>&1 &
  MIC_PID=$!
  AUDIO_PORT_ARG="$AUDIO_PORT"
else
  AUDIO_PORT_ARG="0"
fi

sleep 0.8
if ! kill -0 "$ADB_PID" >/dev/null 2>&1; then
  echo "dtvstream の起動に失敗しました。" >&2
  exit 1
fi

LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '127.0.0.1')"
echo "=========================================="
echo "スマホからアクセス: http://${LAN_IP}:${LAN_PORT}/"
echo "停止: Ctrl+C"
echo "=========================================="

"$GUI_BIN" \
  --headless \
  --lan \
  --lan-port "$LAN_PORT" \
  --port "$VID_PORT" \
  --ctrl-port "$CTRL_PORT" \
  --audio-port "$AUDIO_PORT_ARG" \
  --ch "$CH" \
  --quality "$QUALITY" \
  --in-size 320x180 \
  --render-size 960x540 \
  ${SERIAL:+--serial "$SERIAL"}
