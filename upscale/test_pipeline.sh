#!/usr/bin/env bash
# End-to-end test of the upscaler against a running ComfyUI (start it with start.sh first).
#
#   bash upscale/test_pipeline.sh
#
# Generates short synthetic 480p clips, upscales them, and checks:
#   - output resolution (16:9 -> 1920x1080, 4:3 -> 1440x1080)
#   - frame count matches the source (no frames lost at chunk boundaries)
#   - frames are in the right order (PSNR vs. source beats a 1-frame shift)
#   - audio is carried over when the source has it
# Uses a separate scratch folder, so it never touches /workspace/upscale/input or output.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMFY_URL="${COMFY_URL:-http://127.0.0.1:${COMFY_PORT:-8188}}"
MODEL="${UPSCALE_MODEL:-RealESRGAN_x4plus.pth}"
T="$(mktemp -d "${TMPDIR:-/tmp}/upscale-test.XXXXXX")"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/input"

# 30 frames, chunk size 8 -> 4 chunks incl. a partial one, so chunk joins are exercised
ffmpeg -v error -f lavfi -i testsrc2=size=854x480:rate=30:duration=1 -f lavfi -i sine=frequency=440:duration=1 \
  -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest "$T/input/wide_audio.mp4"
ffmpeg -v error -f lavfi -i testsrc2=size=640x480:rate=25:duration=0.4 -c:v mpeg4 -q:v 2 "$T/input/old_4x3.avi"

UPSCALE_HOME="$T" python3 "$HERE/upscale.py" --comfy-url "$COMFY_URL" --model "$MODEL" --chunk 8

fail=0
check() {  # name expected_w expected_h expect_audio
  local src out w h frames sframes audio aligned shifted
  src="$(ls "$T/input/$1".*)"; out="$T/output/$1_1080p.mp4"
  [ -f "$out" ] || { echo "FAIL $1: no output"; fail=1; return; }
  IFS=x read -r w h < <(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$out")
  frames=$(ffprobe -v error -select_streams v:0 -count_frames -show_entries stream=nb_read_frames -of csv=p=0 "$out")
  sframes=$(ffprobe -v error -select_streams v:0 -count_frames -show_entries stream=nb_read_frames -of csv=p=0 "$src")
  audio=$(ffprobe -v error -select_streams a -show_entries stream=codec_name -of csv=p=0 "$out" | head -1)
  local sw sh
  IFS=x read -r sw sh < <(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$src")
  psnr() {  # $1 = frames to drop from the upscaled video before comparing
    ffmpeg -v info -i "$out" -i "$src" -filter_complex \
      "[0:v]scale=$sw:$sh:flags=area,trim=start_frame=$1,setpts=PTS-STARTPTS[a];[1:v]setpts=PTS-STARTPTS[b];[a][b]psnr" \
      -f null - 2>&1 | sed -n 's/.*average:\([0-9.]*\).*/\1/p'
  }
  aligned=$(psnr 0); shifted=$(psnr 1)
  local ok=1
  [ "$w" = "$2" ] && [ "$h" = "$3" ] || { echo "FAIL $1: size ${w}x${h}, expected $2x$3"; ok=0; }
  [ "$frames" = "$sframes" ] || { echo "FAIL $1: $frames frames, source has $sframes"; ok=0; }
  if [ "$4" = yes ] && [ -z "$audio" ]; then echo "FAIL $1: audio missing"; ok=0; fi
  if [ "$4" = no ] && [ -n "$audio" ]; then echo "FAIL $1: unexpected audio"; ok=0; fi
  python3 -c "import sys; sys.exit(0 if float('$aligned') > float('$shifted') + 0.5 else 1)" \
    || { echo "FAIL $1: frames out of order (psnr aligned=$aligned shifted=$shifted)"; ok=0; }
  [ $ok = 1 ] && echo "PASS $1: ${w}x${h}, $frames/$sframes frames, audio=${audio:-none}, psnr aligned=$aligned dB vs shifted=$shifted dB"
  [ $ok = 1 ] || fail=1
}
check wide_audio 1920 1080 yes
check old_4x3   1440 1080 no

[ $fail = 0 ] && echo "ALL TESTS PASSED" || { echo "TESTS FAILED"; exit 1; }
