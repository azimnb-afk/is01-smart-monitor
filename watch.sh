#!/usr/bin/env bash
set -euo pipefail

SERIAL="${IS01_SERIAL:-}"
ADB_ARGS=()
if [ -n "$SERIAL" ]; then ADB_ARGS=(-s "$SERIAL"); fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
FB_BIN_LOCAL="${SCRIPT_DIR}/fbstream"
FB_BIN_REMOTE="/data/local/tmp/fbstream"
DTV_SRC="${SCRIPT_DIR}/dtvstream.c"
DTV_BIN_LOCAL="${SCRIPT_DIR}/dtvstream"
DTV_BIN_REMOTE="/data/local/tmp/dtvstream"
MIC_SRC="${SCRIPT_DIR}/micstream.c"
MIC_BIN_LOCAL="${SCRIPT_DIR}/micstream"
MIC_BIN_REMOTE="/data/local/tmp/micstream"
AUDIO_PORT=0
GUI_SRC="${SCRIPT_DIR}/IS01TV.swift"
GUI_BIN="${SCRIPT_DIR}/IS01TV"

ENGINE="dtv"
MODE="oneseg"
CH="27"
QUALITY=""
LAN=0
LAN_PORT=""
RAW=0
LAUNCH=0
USE_FFPLAY=0
SCALE_ARG=""
SIZE_ARG=""

while [ "$#" -gt 0 ]; do
  arg="$1"
  case "$arg" in
    --fb)     ENGINE="fb" ;;
    --dtv)    ENGINE="dtv" ;;
    --full)   MODE="full"; ENGINE="fb" ;;
    --fast)   QUALITY="fast" ;;
    --ai)     QUALITY="ai" ;;
    --raw)    RAW=1; QUALITY="raw" ;;
    --lan)    LAN=1 ;;
    --lan-port)
      if [ "$#" -lt 2 ]; then
        echo "Missing value for --lan-port" >&2
        exit 1
      fi
      LAN=1
      LAN_PORT="$2"
      shift
      ;;
    --lan-port=*)
      LAN=1
      LAN_PORT="${arg#--lan-port=}"
      ;;
    --quality)
      if [ "$#" -lt 2 ]; then
        echo "Missing value for --quality" >&2
        exit 1
      fi
      QUALITY="$2"
      shift
      ;;
    --quality=*)
      QUALITY="${arg#--quality=}"
      ;;
    --launch) LAUNCH=1 ;;
    --ffplay) USE_FFPLAY=1 ;;
    --ch)
      if [ "$#" -lt 2 ]; then
        echo "Missing value for --ch" >&2
        exit 1
      fi
      CH="$2"
      shift
      ;;
    --ch=*)
      CH="${arg#--ch=}"
      ;;
    --scale)
      if [ "$#" -lt 2 ]; then
        echo "Missing value for --scale" >&2
        exit 1
      fi
      SCALE_ARG="$2"
      shift
      ;;
    --scale=*)
      SCALE_ARG="${arg#--scale=}"
      ;;
    --size)
      if [ "$#" -lt 2 ]; then
        echo "Missing value for --size" >&2
        exit 1
      fi
      SIZE_ARG="$2"
      shift
      ;;
    --size=*)
      SIZE_ARG="${arg#--size=}"
      ;;
    -h|--help)
      echo "Usage: ./watch.sh [--ch <13..62>] [--quality <fast|metalfx|ai|raw>] [--fast|--ai|--raw] [--fb] [--full] [--scale <val>] [--size <WxH>] [--ffplay]"
      echo "  (default)          Route B: direct dtv.server NV21 stream -> native Metal/MetalFX viewer"
      echo "  --ch <num>         Initial physical UHF channel for Route B (default: 27 NHK-G Tokyo)"
      echo "  --quality <mode>   fast (ultra-low latency), metalfx (default), ai (Real-ESRGAN 4x 720p), raw"
      echo "  --fast / --ai      Shortcuts for --quality fast / --quality ai"
      echo "  --raw              Shortcut for --quality raw (no enhancement)"
      echo "  --lan              Enable LAN MJPEG server for smartphone viewing (default port 8088)"
      echo "  --lan-port <num>   LAN HTTP port (implies --lan)"
      echo "  --fb               Route A: legacy framebuffer capture (/dev/graphics/fb0)"
      echo "  --full             Route A full screen 480x240 -> 960x480 (port 15556)"
      echo "  --scale <val>      Initial scale vs base size (e.g. 50, 50%, 0.5, 75, 150)"
      echo "  --size <WxH>       Initial window size directly (e.g. 480x270, 640x360)"
      echo "  --launch           (Route A) Wake IS01 screen and launch OneSeg TVPlayer first"
      echo "  --ffplay           Use ffplay instead of native IS01TV app"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
  shift
done

if [ -n "$SCALE_ARG" ] && [ -n "$SIZE_ARG" ]; then
  echo "Use either --scale or --size, not both." >&2
  exit 1
fi

if ! [[ "$CH" =~ ^[0-9]+$ ]] || [ "$CH" -lt 13 ] || [ "$CH" -gt 62 ]; then
  echo "Invalid --ch value: ${CH} (must be 13..62)" >&2
  exit 1
fi

CTRL_PORT=0
if [ "$ENGINE" = "dtv" ]; then
  PORT=15557
  CTRL_PORT=15558
  VIDEO_SIZE="320x180"
  BASE_W=960
  BASE_H=540
  TITLE="IS01 ワンセグTV"
elif [ "$MODE" = "full" ]; then
  PORT=15556
  VIDEO_SIZE="480x240"
  BASE_W=960
  BASE_H=480
  REMOTE_ARG="full"
  TITLE="IS01 全画面"
else
  PORT=15555
  VIDEO_SIZE="320x180"
  BASE_W=960
  BASE_H=540
  REMOTE_ARG=""
  TITLE="IS01 ワンセグTV"
fi

read -r OUT_W OUT_H < <(python3 -c '
import re, sys
base_w, base_h, scale_arg, size_arg = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
def even(v):
    return max(16, int(round(v / 2.0)) * 2)
if size_arg:
    m = re.fullmatch(r"(\d+)[xX](\d+)", size_arg.strip())
    if not m:
        sys.stderr.write(f"Invalid --size value: {size_arg}\n")
        sys.exit(1)
    w, h = even(int(m.group(1))), even(int(m.group(2)))
elif scale_arg:
    s = scale_arg.strip()
    is_pct = s.endswith("%")
    try:
        val = float(s[:-1] if is_pct else s)
    except ValueError:
        sys.stderr.write(f"Invalid --scale value: {scale_arg}\n")
        sys.exit(1)
    if val <= 0:
        sys.stderr.write(f"--scale must be positive: {scale_arg}\n")
        sys.exit(1)
    factor = (val / 100.0) if (is_pct or val > 2.0) else val
    w, h = even(base_w * factor), even(base_h * factor)
else:
    w, h = base_w, base_h
print(w, h)
' "$BASE_W" "$BASE_H" "$SCALE_ARG" "$SIZE_ARG")

if [ "$MODE" = "full" ]; then
  VF_ENHANCED="scale=${OUT_W}:${OUT_H}:flags=lanczos,unsharp=3:3:0.5:3:3:0.0"
else
  VF_ENHANCED="hqdn3d=1.5:1.5:3:3,scale=${OUT_W}:${OUT_H}:flags=lanczos,unsharp=5:5:0.8:3:3:0.0,eq=contrast=1.04:saturation=1.08"
fi

# Check IS01 connection
if ! adb "${ADB_ARGS[@]}" get-state >/dev/null 2>&1; then
  echo "IS01${SERIAL:+ (${SERIAL})} が見つかりません。USB接続を確認してください。" >&2
  exit 1
fi

ADB_PID=""
MIC_PID=""
cleanup() {
  if [ -n "$MIC_PID" ]; then
    kill "$MIC_PID" >/dev/null 2>&1 || true
    wait "$MIC_PID" >/dev/null 2>&1 || true
  fi
  if [ "$ENGINE" = "dtv" ]; then
    python3 -c '
import socket
try:
    with socket.create_connection(("127.0.0.1", 15558), timeout=1.5) as s:
        s.settimeout(1.5)
        s.sendall(b"quit\n")
        s.recv(16)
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
    REMOTE_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream|micstream/{print $2}' | tr -d '\r' || true)"
    for p in $REMOTE_PIDS; do
      adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
    done
    adb "${ADB_ARGS[@]}" forward --remove "tcp:${PORT}" >/dev/null 2>&1 || true
    adb "${ADB_ARGS[@]}" forward --remove "tcp:${CTRL_PORT}" >/dev/null 2>&1 || true
    if [ "$AUDIO_PORT" -gt 0 ]; then
      adb "${ADB_ARGS[@]}" forward --remove "tcp:${AUDIO_PORT}" >/dev/null 2>&1 || true
    fi
  else
    if [ -n "$ADB_PID" ]; then
      kill "$ADB_PID" >/dev/null 2>&1 || true
      wait "$ADB_PID" >/dev/null 2>&1 || true
    fi
    REMOTE_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/fbstream/{print $2}' | tr -d '\r' || true)"
    for p in $REMOTE_PIDS; do
      adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
    done
    adb "${ADB_ARGS[@]}" forward --remove "tcp:${PORT}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

if [ "$ENGINE" = "dtv" ]; then
  if [ ! -x "$DTV_BIN_LOCAL" ] || [ "$DTV_SRC" -nt "$DTV_BIN_LOCAL" ]; then
    echo "Building dtvstream..."
    python3 "${SCRIPT_DIR}/build_arm_elf.py" "$DTV_SRC" "$DTV_BIN_LOCAL"
  fi
  LOCAL_SIZE="$(wc -c < "$DTV_BIN_LOCAL" | tr -d ' ')"
  REMOTE_SIZE="$(adb "${ADB_ARGS[@]}" shell "ls -l ${DTV_BIN_REMOTE}" 2>/dev/null | awk '{print $4}' | tr -d '\r' || true)"
  if [ "$REMOTE_SIZE" != "$LOCAL_SIZE" ]; then
    echo "Uploading dtvstream (${LOCAL_SIZE} bytes) to IS01..."
    adb "${ADB_ARGS[@]}" push "$DTV_BIN_LOCAL" "$DTV_BIN_REMOTE" >/dev/null
    adb "${ADB_ARGS[@]}" shell "chmod 755 ${DTV_BIN_REMOTE}"
  fi

  OLD_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/dtvstream/{print $2}' | tr -d '\r' || true)"
  for p in $OLD_PIDS; do
    adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
  done

  adb "${ADB_ARGS[@]}" forward "tcp:${PORT}" "tcp:${PORT}" >/dev/null
  adb "${ADB_ARGS[@]}" forward "tcp:${CTRL_PORT}" "tcp:${CTRL_PORT}" >/dev/null

  # Send official OneSeg app to background so lid-close onPause won't send dtv_StopVideo
  adb "${ADB_ARGS[@]}" shell "am start -a android.intent.action.MAIN -c android.intent.category.HOME" >/dev/null 2>&1 || true

  echo "Starting dtvstream (Route B, ch ${CH}, ports ${PORT}/${CTRL_PORT}) on IS01..."
  adb "${ADB_ARGS[@]}" shell "${DTV_BIN_REMOTE} ${CH}" >/dev/null 2>&1 &
  ADB_PID=$!

  sleep 0.8
  if ! kill -0 "$ADB_PID" >/dev/null 2>&1; then
    echo "dtvstream の起動に失敗しました。" >&2
    exit 1
  fi

  AUDIO_PORT=15559
  if [ ! -x "$MIC_BIN_LOCAL" ] || [ "$MIC_SRC" -nt "$MIC_BIN_LOCAL" ]; then
    echo "Building micstream..."
    python3 "${SCRIPT_DIR}/build_arm_elf.py" "$MIC_SRC" "$MIC_BIN_LOCAL"
  fi
  MIC_LOCAL_SIZE="$(wc -c < "$MIC_BIN_LOCAL" | tr -d ' ')"
  MIC_REMOTE_SIZE="$(adb "${ADB_ARGS[@]}" shell "ls -l ${MIC_BIN_REMOTE}" 2>/dev/null | awk '{print $4}' | tr -d '\r' || true)"
  if [ "$MIC_REMOTE_SIZE" != "$MIC_LOCAL_SIZE" ]; then
    echo "Uploading micstream (${MIC_LOCAL_SIZE} bytes) to IS01..."
    adb "${ADB_ARGS[@]}" push "$MIC_BIN_LOCAL" "$MIC_BIN_REMOTE" >/dev/null
    adb "${ADB_ARGS[@]}" shell "chmod 755 ${MIC_BIN_REMOTE}"
  fi
  OLD_MIC_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/micstream/{print $2}' | tr -d '\r' || true)"
  for p in $OLD_MIC_PIDS; do
    adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
  done
  adb "${ADB_ARGS[@]}" forward "tcp:${AUDIO_PORT}" "tcp:${AUDIO_PORT}" >/dev/null
  adb "${ADB_ARGS[@]}" shell "${MIC_BIN_REMOTE}" >/dev/null 2>&1 &
  MIC_PID=$!
else
  if [ ! -x "$FB_BIN_LOCAL" ]; then
    python3 "${SCRIPT_DIR}/build_arm_elf.py"
  fi
  LOCAL_SIZE="$(wc -c < "$FB_BIN_LOCAL" | tr -d ' ')"
  REMOTE_SIZE="$(adb "${ADB_ARGS[@]}" shell "ls -l ${FB_BIN_REMOTE}" 2>/dev/null | awk '{print $4}' | tr -d '\r' || true)"
  if [ "$REMOTE_SIZE" != "$LOCAL_SIZE" ]; then
    echo "Uploading fbstream (${LOCAL_SIZE} bytes) to IS01..."
    adb "${ADB_ARGS[@]}" push "$FB_BIN_LOCAL" "$FB_BIN_REMOTE" >/dev/null
    adb "${ADB_ARGS[@]}" shell "chmod 755 ${FB_BIN_REMOTE}"
  fi

  if [ "$LAUNCH" -eq 1 ]; then
    echo "Launching OneSeg TVPlayer on IS01..."
    adb "${ADB_ARGS[@]}" shell "input keyevent 82" >/dev/null 2>&1 || true
    adb "${ADB_ARGS[@]}" shell "am start -n jp.co.fsi.fs1seg.app/.tvapplication.tvplayer.TVPlayer" >/dev/null
    sleep 2
  fi

  OLD_PIDS="$(adb "${ADB_ARGS[@]}" shell "ps" 2>/dev/null | awk '/fbstream/{print $2}' | tr -d '\r' || true)"
  for p in $OLD_PIDS; do
    adb "${ADB_ARGS[@]}" shell "kill ${p}" >/dev/null 2>&1 || true
  done

  adb "${ADB_ARGS[@]}" forward "tcp:${PORT}" "tcp:${PORT}" >/dev/null

  echo "Starting fbstream (Route A, ${MODE}, port ${PORT}) on IS01..."
  if [ -n "$REMOTE_ARG" ]; then
    adb "${ADB_ARGS[@]}" shell "${FB_BIN_REMOTE} ${REMOTE_ARG}" >/dev/null 2>&1 &
  else
    adb "${ADB_ARGS[@]}" shell "${FB_BIN_REMOTE}" >/dev/null 2>&1 &
  fi
  ADB_PID=$!

  sleep 0.6
  if ! kill -0 "$ADB_PID" >/dev/null 2>&1; then
    echo "fbstream の起動に失敗しました。" >&2
    exit 1
  fi
fi

if [ "$USE_FFPLAY" -eq 1 ]; then
  FFPLAY_ARGS=(
    -window_title "$TITLE"
    -x "$OUT_W"
    -y "$OUT_H"
    -fflags nobuffer
    -flags low_delay
    -framedrop
    -f rawvideo
    -pixel_format yuv420p
    -video_size "$VIDEO_SIZE"
    -framerate 15
  )
  if [ "$RAW" -eq 0 ]; then
    FFPLAY_ARGS+=(-vf "$VF_ENHANCED")
  fi
  FFPLAY_ARGS+=("tcp://127.0.0.1:${PORT}")
  echo "Starting ffplay (${TITLE}, ${OUT_W}x${OUT_H})... Close the window or press Q to stop."
  ffplay "${FFPLAY_ARGS[@]}"
else
  if [ ! -x "$GUI_BIN" ] || [ "$GUI_SRC" -nt "$GUI_BIN" ]; then
    echo "Building IS01TV native Metal viewer..."
    /usr/bin/swiftc -swift-version 5 -O \
      -framework Cocoa -framework QuartzCore -framework Metal -framework MetalFX \
      -framework MetalPerformanceShaders -framework MetalPerformanceShadersGraph \
      -framework CoreImage -framework ImageIO -framework UniformTypeIdentifiers \
      "$GUI_SRC" -o "$GUI_BIN"
  fi
  GUI_ARGS=(
    --port "$PORT"
    --in-size "$VIDEO_SIZE"
    --render-size "${BASE_W}x${BASE_H}"
    --init-size "${OUT_W}x${OUT_H}"
    ${SERIAL:+--serial "$SERIAL"}
    --title "$TITLE"
  )
  if [ "$CTRL_PORT" -gt 0 ]; then
    GUI_ARGS+=(--ctrl-port "$CTRL_PORT" --ch "$CH")
  fi
  if [ "$AUDIO_PORT" -gt 0 ]; then
    GUI_ARGS+=(--audio-port "$AUDIO_PORT")
  fi
  if [ "$MODE" = "full" ]; then
    GUI_ARGS+=(--full)
  fi
  if [ -n "$QUALITY" ]; then
    GUI_ARGS+=(--quality "$QUALITY")
  elif [ "$RAW" -eq 1 ]; then
    GUI_ARGS+=(--raw)
  fi
  if [ "$LAN" -eq 1 ]; then
    GUI_ARGS+=(--lan)
    if [ -n "$LAN_PORT" ]; then
      GUI_ARGS+=(--lan-port "$LAN_PORT")
    fi
  fi
  echo "Starting IS01TV (${TITLE}, ${OUT_W}x${OUT_H}, quality=${QUALITY:-metalfx})... Right-click for menu, M quality, W LAN, Q quit."
  "$GUI_BIN" "${GUI_ARGS[@]}"
fi
