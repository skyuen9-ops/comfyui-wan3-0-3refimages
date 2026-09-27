#!/usr/bin/env bash
# One command to set up and run the 480p -> 1080p upscaler on a RunPod pod.
#
#   bash upscale/start.sh
#
# Put videos in:   /workspace/upscale/input/
# Collect from:    /workspace/upscale/output/<name>_1080p.mp4
# Progress:        tail -f /workspace/upscale/upscale.log   (or the ComfyUI web UI, port 8188)
#
# Safe to re-run: every step is skipped when already done. The upscaler keeps
# running in the background after you close the terminal.
#
# Optional environment overrides:
#   UPSCALE_HOME   base folder (default /workspace/upscale)
#   COMFYUI_DIR    existing ComfyUI install (auto-detected otherwise)
#   COMFY_PYTHON   python used to run ComfyUI (auto-detected otherwise)
#   COMFY_PORT     ComfyUI port (default 8188)
#   COMFY_ARGS     extra ComfyUI args (e.g. --cpu for testing)
#   UPSCALE_MODEL  RealESRGAN_x4plus.pth (default, best), RealESRGAN_x2plus.pth or
#                  realesr-general-x4v3.pth (fastest)
#   UPSCALE_CHUNK  frames per ComfyUI job (default 48)
set -euo pipefail
export PIP_ROOT_USER_ACTION=ignore

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UPSCALE_HOME="${UPSCALE_HOME:-/workspace/upscale}"
COMFY_PORT="${COMFY_PORT:-8188}"
COMFY_URL="http://127.0.0.1:${COMFY_PORT}"
export UPSCALE_HOME

say() { echo -e "\033[1;36m[upscale]\033[0m $*"; }

mkdir -p "$UPSCALE_HOME/input" "$UPSCALE_HOME/output"

# ---------------------------------------------------------------- ffmpeg
if ! command -v ffmpeg >/dev/null || ! command -v ffprobe >/dev/null; then
  say "installing ffmpeg ..."
  SUDO=""; [ "$(id -u)" != 0 ] && SUDO="sudo"
  $SUDO apt-get update -qq && $SUDO apt-get install -y -qq ffmpeg >/dev/null
fi

# ---------------------------------------------------------------- locate ComfyUI
RUNNING_PID=""
for pid in $(pgrep -f "main.py" 2>/dev/null || true); do
  cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
  if [ -n "$cwd" ] && [ -f "$cwd/main.py" ] && [ -f "$cwd/folder_paths.py" ]; then
    RUNNING_PID="$pid"
    COMFYUI_DIR="${COMFYUI_DIR:-$cwd}"
    # argv[0] keeps the venv path (/proc/pid/exe would resolve to the base interpreter)
    exe="$(tr '\0' '\n' <"/proc/$pid/cmdline" | head -1)"
    case "$exe" in
      /*) ;;
      */*) exe="$cwd/$exe" ;;
      *) exe="$(command -v "$exe" || readlink "/proc/$pid/exe")" ;;
    esac
    COMFY_PYTHON="${COMFY_PYTHON:-$exe}"
    break
  fi
done

if [ -z "${COMFYUI_DIR:-}" ]; then
  for d in /workspace/ComfyUI /workspace/runpod-slim/ComfyUI /workspace/comfyui /comfyui /ComfyUI; do
    if [ -f "$d/main.py" ] && [ -f "$d/folder_paths.py" ]; then COMFYUI_DIR="$d"; break; fi
  done
fi

if [ -z "${COMFYUI_DIR:-}" ]; then
  COMFYUI_DIR=/workspace/ComfyUI
  say "no ComfyUI found - installing into $COMFYUI_DIR ..."
  git clone -q https://github.com/comfyanonymous/ComfyUI "$COMFYUI_DIR"
  NEW_INSTALL=1
fi

if [ -z "${COMFY_PYTHON:-}" ]; then
  for p in "$COMFYUI_DIR/venv/bin/python" "$COMFYUI_DIR/.venv/bin/python" "$(dirname "$COMFYUI_DIR")/.venv/bin/python"; do
    if [ -x "$p" ]; then COMFY_PYTHON="$p"; break; fi
  done
  COMFY_PYTHON="${COMFY_PYTHON:-$(command -v python3)}"
fi
say "ComfyUI: $COMFYUI_DIR  (python: $COMFY_PYTHON)"

if [ "${NEW_INSTALL:-0}" = 1 ]; then
  "$COMFY_PYTHON" -m pip install -q -r "$COMFYUI_DIR/requirements.txt"
fi

# ---------------------------------------------------------------- custom node + models
VHS_DIR="$COMFYUI_DIR/custom_nodes/ComfyUI-VideoHelperSuite"
if [ ! -d "$VHS_DIR" ]; then
  say "installing ComfyUI-VideoHelperSuite ..."
  git clone -q https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite "$VHS_DIR"
fi
"$COMFY_PYTHON" -m pip install -q -r "$VHS_DIR/requirements.txt" 2>&1 | grep -v -i "notice" || true

MODELS_DIR="$COMFYUI_DIR/models/upscale_models"
mkdir -p "$MODELS_DIR"
fetch_model() {
  if [ ! -s "$MODELS_DIR/$1" ]; then
    say "downloading $1 ..."
    curl -fsSL -o "$MODELS_DIR/$1.part" "$2" && mv "$MODELS_DIR/$1.part" "$MODELS_DIR/$1"
  fi
}
fetch_model RealESRGAN_x4plus.pth     https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth
fetch_model RealESRGAN_x2plus.pth     https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth
fetch_model realesr-general-x4v3.pth  https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth

# ---------------------------------------------------------------- ComfyUI server
comfy_up()  { curl -fs "$COMFY_URL/system_stats" >/dev/null 2>&1; }
comfy_has_vhs() { curl -fs "$COMFY_URL/object_info/VHS_LoadVideoPath" 2>/dev/null | grep -q VHS_LoadVideoPath; }

if comfy_up && ! comfy_has_vhs; then
  say "restarting ComfyUI so it loads the video nodes ..."
  if [ -z "$RUNNING_PID" ]; then
    say "ComfyUI on port $COMFY_PORT lacks VideoHelperSuite and I can't find its process - restart it manually"; exit 1
  fi
  kill "$RUNNING_PID" || true
  for _ in $(seq 30); do comfy_up || break; sleep 1; done
fi
if ! comfy_up; then
  say "starting ComfyUI on port $COMFY_PORT (log: $UPSCALE_HOME/comfyui.log) ..."
  pushd "$COMFYUI_DIR" >/dev/null
  nohup "$COMFY_PYTHON" main.py --listen 0.0.0.0 --port "$COMFY_PORT" ${COMFY_ARGS:-} >"$UPSCALE_HOME/comfyui.log" 2>&1 &
  COMFY_PID=$!
  popd >/dev/null
  for _ in $(seq 300); do comfy_up && break; kill -0 "$COMFY_PID" 2>/dev/null || break; sleep 2; done
  comfy_up || { say "ComfyUI failed to start, see $UPSCALE_HOME/comfyui.log"; tail -30 "$UPSCALE_HOME/comfyui.log"; exit 1; }
fi
for _ in $(seq 30); do comfy_has_vhs && break; sleep 2; done
comfy_has_vhs || { say "ComfyUI is running but VideoHelperSuite did not load - see $UPSCALE_HOME/comfyui.log"; exit 1; }
say "ComfyUI ready at $COMFY_URL"

# ---------------------------------------------------------------- upscaler (background, survives terminal close)
PIDFILE="$UPSCALE_HOME/upscale.pid"
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  say "upscaler already running (pid $(cat "$PIDFILE"))"
else
  nohup python3 -u "$HERE/upscale.py" --watch --comfy-url "$COMFY_URL" >>"$UPSCALE_HOME/upscale.log" 2>&1 &
  echo $! >"$PIDFILE"
  say "upscaler started (pid $!)"
fi

cat <<EOF

  ==============================================================
   PUT 480p VIDEOS IN:   $UPSCALE_HOME/input/
   COLLECT 1080p FROM:   $UPSCALE_HOME/output/<name>_1080p.mp4

   Progress:  tail -f $UPSCALE_HOME/upscale.log
              or open ComfyUI (port $COMFY_PORT) -> Queue panel
   Stop:      kill \$(cat $PIDFILE)
  ==============================================================

EOF

if [ "${NO_TAIL:-0}" != 1 ]; then
  say "showing progress (Ctrl+C stops watching; upscaling keeps running) ..."
  exec tail -n 20 -f "$UPSCALE_HOME/upscale.log"
fi
