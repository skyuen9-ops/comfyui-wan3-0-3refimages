#!/usr/bin/env python3
"""Upscale low-res (e.g. 480p) videos to 1080p through a running ComfyUI server.

Drop videos into INPUT_DIR, collect <name>_1080p.mp4 from OUTPUT_DIR.

Each video is split into chunks of N frames. Every chunk is sent to ComfyUI
as one prompt (Real-ESRGAN upscale -> lanczos resize -> h264), so memory use
stays flat for long videos, progress is reported per chunk, and an
interrupted job resumes from the last finished chunk. When all chunks are
done they are joined losslessly and the original audio is muxed back in.

Only the Python standard library is used, plus ffmpeg/ffprobe on PATH.
"""

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
UPSCALE_HOME = os.environ.get("UPSCALE_HOME", "/workspace/upscale")

# Extensions VHS_LoadVideoPath accepts directly; anything else is normalised first.
NATIVE_EXTS = {".mp4", ".mov", ".mkv", ".webm"}
VIDEO_EXTS = NATIVE_EXTS | {".avi", ".m4v", ".mpg", ".mpeg", ".wmv", ".flv", ".ts", ".3gp"}
COPYABLE_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac"}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def fmt_secs(s):
    s = int(max(0, s))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def bar(frac, width=30):
    filled = int(round(frac * width))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def run(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{res.stderr[-2000:]}")
    return res.stdout


# --------------------------------------------------------------------------- probing

def probe(path):
    """Return dict with width, height (display, rotation/SAR applied), fps, frames, audio codec."""
    out = json.loads(run([
        "ffprobe", "-v", "error", "-count_packets", "-show_streams", "-show_format",
        "-of", "json", path,
    ]))
    vstreams = [s for s in out["streams"] if s.get("codec_type") == "video"
                and not s.get("disposition", {}).get("attached_pic")]
    if not vstreams:
        raise RuntimeError("no video stream found")
    v = vstreams[0]
    astreams = [s for s in out["streams"] if s.get("codec_type") == "audio"]

    w, h = int(v["width"]), int(v["height"])
    sar = v.get("sample_aspect_ratio", "1:1")
    try:
        num, den = (int(x) for x in sar.split(":"))
        sar_f = Fraction(num, den) if num and den else Fraction(1)
    except ValueError:
        sar_f = Fraction(1)

    rotation = 0
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            rotation = int(float(sd["rotation"]))
    rotation = int(v.get("tags", {}).get("rotate", rotation)) % 360

    r_rate = Fraction(v.get("r_frame_rate", "0/1"))
    avg_rate = Fraction(v.get("avg_frame_rate", "0/1")) if v.get("avg_frame_rate", "0/0") != "0/0" else r_rate
    fps = avg_rate or r_rate
    if not fps:
        raise RuntimeError("could not determine frame rate")
    vfr = bool(r_rate and avg_rate and abs(float(r_rate) - float(avg_rate)) / float(avg_rate) > 0.01)

    frames = int(v.get("nb_read_packets") or v.get("nb_frames") or 0)
    if not frames:
        dur = float(v.get("duration") or out["format"].get("duration") or 0)
        frames = int(round(dur * float(fps)))

    return {
        "width": w, "height": h, "sar": sar_f, "rotation": rotation,
        "fps": fps, "vfr": vfr, "frames": frames,
        "audio_codec": astreams[0].get("codec_name") if astreams else None,
    }


def target_size(info, short_side):
    """Output size: short side = short_side, aspect preserved, width/height multiples of 8 (even)."""
    dw = info["width"] * info["sar"]
    dh = Fraction(info["height"])
    if info["rotation"] in (90, 270):
        dw, dh = dh, dw
    if dw >= dh:
        th = short_side
        tw = int(round(dw * short_side / dh / 8)) * 8
    else:
        tw = short_side
        th = int(round(dh * short_side / dw / 8)) * 8
    return tw, th


# --------------------------------------------------------------------------- ComfyUI API

class Comfy:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.local_dirs = set()  # ComfyUI output folders we moved chunks out of

    def _req(self, path, data=None, timeout=30):
        req = urllib.request.Request(self.url + path)
        if data is not None:
            req.data = json.dumps(data).encode()
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def get_json(self, path):
        return json.loads(self._req(path))

    def wait_ready(self, timeout=600):
        start = time.time()
        while True:
            try:
                self.get_json("/system_stats")
                return
            except (urllib.error.URLError, ConnectionError, OSError):
                if time.time() - start > timeout:
                    raise RuntimeError(f"ComfyUI not reachable at {self.url}")
                time.sleep(3)

    def check_nodes(self, model):
        info = self.get_json("/object_info/UpscaleModelLoader")
        models = info["UpscaleModelLoader"]["input"]["required"]["model_name"]
        models = models[1]["options"] if models[0] == "COMBO" else models[0]
        if model not in models:
            raise RuntimeError(f"upscale model '{model}' not found in ComfyUI (have: {models})")
        for node in ("VHS_LoadVideoPath", "VHS_VideoCombine"):
            if not self.get_json(f"/object_info/{node}"):
                raise RuntimeError(f"ComfyUI node {node} missing - install ComfyUI-VideoHelperSuite")

    def queue(self, prompt):
        try:
            return json.loads(self._req("/prompt", {"prompt": prompt}))["prompt_id"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"ComfyUI rejected prompt: {e.read().decode()[:2000]}")

    def wait(self, prompt_id, poll=1.0):
        while True:
            hist = self.get_json(f"/history/{prompt_id}")
            if prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    msgs = [m for m in status.get("messages", []) if m[0] == "execution_error"]
                    detail = msgs[0][1].get("exception_message", "") if msgs else json.dumps(status)[:1000]
                    raise RuntimeError(f"ComfyUI execution error: {detail}")
                if status.get("completed", True):
                    return entry["outputs"]
            time.sleep(poll)

    def fetch(self, fileinfo, dest):
        """Move the saved file locally if ComfyUI is on this machine, otherwise download it."""
        full = fileinfo.get("fullpath")
        if full and os.path.exists(full):
            shutil.move(full, dest)
            self.local_dirs.add(os.path.dirname(full))
            return
        q = urllib.parse.urlencode({"filename": fileinfo["filename"],
                                    "subfolder": fileinfo.get("subfolder", ""),
                                    "type": fileinfo.get("type", "output")})
        with open(dest + ".part", "wb") as f:
            f.write(self._req(f"/view?{q}", timeout=600))
        os.replace(dest + ".part", dest)


# --------------------------------------------------------------------------- pipeline

def normalise(src, info, work):
    """Re-encode inputs VHS can't load reliably (odd container, rotation, VFR) to a CFR mp4."""
    ext = os.path.splitext(src)[1].lower()
    if ext in NATIVE_EXTS and not info["rotation"] and not info["vfr"]:
        return src, info
    dst = os.path.join(work, "source_normalised.mp4")
    if not os.path.exists(dst):
        log(f"  normalising input (container={ext}, rotation={info['rotation']}, vfr={info['vfr']})")
        run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v:0",
             "-fps_mode", "cfr", "-r", str(info["fps"]),
             "-c:v", "libx264", "-preset", "fast", "-crf", "10", "-pix_fmt", "yuv420p",
             dst + ".tmp.mp4"])
        os.replace(dst + ".tmp.mp4", dst)
    return dst, probe(dst)


def upscale_file(comfy, src, args):
    name = os.path.splitext(os.path.basename(src))[0]
    out_path = os.path.join(args.output_dir, f"{name}_{args.height}p.mp4")
    if os.path.exists(out_path) and not args.force:
        log(f"skip {os.path.basename(src)}: {out_path} already exists")
        return out_path

    info = probe(src)
    tw, th = target_size(info, args.height)
    work = os.path.join(args.work_dir, f"{name}__{args.model}__c{args.chunk}__{tw}x{th}")
    os.makedirs(work, exist_ok=True)
    load_path, linfo = normalise(src, info, work)
    total = linfo["frames"]
    fps = linfo["fps"]
    n_chunks = (total + args.chunk - 1) // args.chunk

    log(f"=== {os.path.basename(src)}: {info['width']}x{info['height']} @ {float(fps):.3f} fps, "
        f"{total} frames -> {tw}x{th}  ({n_chunks} chunks of {args.chunk}, model {args.model})")

    with open(os.path.join(HERE, "workflow_api.json")) as f:
        template = json.load(f)

    chunk_files = []
    done_frames = 0
    t0 = time.time()
    processed_frames = 0  # frames processed in this run (for speed/ETA)
    for i in range(n_chunks):
        skip = i * args.chunk
        cap = min(args.chunk, total - skip)
        chunk_path = os.path.join(work, f"chunk_{i:05d}.mp4")
        chunk_files.append(chunk_path)
        if not os.path.exists(chunk_path):
            wf = copy.deepcopy(template)
            wf["1"]["inputs"]["model_name"] = args.model
            wf["2"]["inputs"].update(video=load_path, skip_first_frames=skip, frame_load_cap=cap)
            wf["4"]["inputs"].update(width=tw, height=th)
            wf["5"]["inputs"].update(frame_rate=float(fps), crf=args.crf,
                                     filename_prefix=f"upscale_tmp/{name}/chunk_{i:05d}")
            outputs = comfy.wait(comfy.queue(wf))
            files = outputs.get("5", {}).get("gifs", [])
            if not files:
                raise RuntimeError(f"chunk {i}: ComfyUI produced no video output")
            comfy.fetch(files[-1], chunk_path)
            processed_frames += cap
        done_frames += cap
        elapsed = time.time() - t0
        speed = processed_frames / elapsed if elapsed > 0 and processed_frames else 0
        eta = (total - done_frames) / speed if speed else 0
        frac = done_frames / total if total else 1
        log(f"  {bar(frac)} {frac*100:5.1f}%  chunk {i+1}/{n_chunks}  frames {done_frames}/{total}  "
            f"{speed:.2f} fps  elapsed {fmt_secs(elapsed)}  ETA {fmt_secs(eta)}")

    log("  joining chunks + muxing original audio ...")
    list_file = os.path.join(work, "chunks.txt")
    with open(list_file, "w") as f:
        for c in chunk_files:
            f.write("file '" + c.replace("'", "'\\''") + "'\n")
    tmp_out = os.path.join(args.output_dir, f".{name}_{args.height}p.partial.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_file]
    if info["audio_codec"]:
        acodec = ["copy"] if info["audio_codec"] in COPYABLE_AUDIO else ["aac", "-b:a", "192k"]
        cmd += ["-i", src, "-map", "0:v:0", "-map", "1:a:0", "-c:a", *acodec]
    else:
        cmd += ["-map", "0:v:0"]
    cmd += ["-c:v", "copy", "-movflags", "+faststart", tmp_out]
    run(cmd)

    result = probe(tmp_out)
    if (result["width"], result["height"]) != (tw, th):
        raise RuntimeError(f"output is {result['width']}x{result['height']}, expected {tw}x{th}")
    if abs(result["frames"] - total) > 1:
        log(f"  WARNING: output has {result['frames']} frames, source had {total}")
    os.replace(tmp_out, out_path)
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
        for d in comfy.local_dirs:  # leftover preview PNGs in ComfyUI's output/upscale_tmp/<name>
            if os.path.basename(d) == name:
                shutil.rmtree(d, ignore_errors=True)
    log(f"  DONE -> {out_path}  ({result['width']}x{result['height']}, {result['frames']} frames, "
        f"audio={'yes' if result['audio_codec'] else 'no'}, took {fmt_secs(time.time() - t0)})")
    return out_path


def list_inputs(input_dir):
    files = []
    for fn in sorted(os.listdir(input_dir)):
        p = os.path.join(input_dir, fn)
        if fn.startswith(".") or not os.path.isfile(p):
            continue
        if os.path.splitext(fn)[1].lower() in VIDEO_EXTS:
            files.append(p)
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", help="specific videos to process (default: everything in --input-dir)")
    ap.add_argument("--comfy-url", default=os.environ.get("COMFY_URL", "http://127.0.0.1:8188"))
    ap.add_argument("--input-dir", default=os.path.join(UPSCALE_HOME, "input"))
    ap.add_argument("--output-dir", default=os.path.join(UPSCALE_HOME, "output"))
    ap.add_argument("--work-dir", default=os.path.join(UPSCALE_HOME, ".work"))
    ap.add_argument("--model", default=os.environ.get("UPSCALE_MODEL", "RealESRGAN_x4plus.pth"))
    ap.add_argument("--height", type=int, default=int(os.environ.get("UPSCALE_HEIGHT", 1080)),
                    help="target short side in pixels (default 1080)")
    ap.add_argument("--chunk", type=int, default=int(os.environ.get("UPSCALE_CHUNK", 48)),
                    help="frames per ComfyUI job (lower = less RAM, more frequent progress)")
    ap.add_argument("--crf", type=int, default=int(os.environ.get("UPSCALE_CRF", 16)),
                    help="h264 quality, lower = better/larger (default 16)")
    ap.add_argument("--watch", action="store_true", help="keep running and process new files as they appear")
    ap.add_argument("--interval", type=float, default=10, help="watch-mode scan interval in seconds")
    ap.add_argument("--force", action="store_true", help="re-process even if the output exists")
    ap.add_argument("--keep-work", action="store_true", help="keep intermediate chunks")
    args = ap.parse_args()

    for d in (args.input_dir, args.output_dir, args.work_dir):
        os.makedirs(d, exist_ok=True)

    comfy = Comfy(args.comfy_url)
    log(f"waiting for ComfyUI at {args.comfy_url} ...")
    comfy.wait_ready()
    comfy.check_nodes(args.model)
    log(f"ComfyUI ready. input: {args.input_dir}  output: {args.output_dir}")

    if args.files:
        failed = 0
        for f in args.files:
            try:
                upscale_file(comfy, os.path.abspath(f), args)
            except Exception as e:  # keep going with the other files
                failed += 1
                log(f"  FAILED {f}: {e}")
        sys.exit(1 if failed else 0)

    sizes, handled = {}, {}  # handled: path -> (size, mtime) already processed or failed
    idle_logged = False
    failures = 0
    while True:
        pending = []
        for p in list_inputs(args.input_dir):
            st = os.stat(p)
            sig = (st.st_size, st.st_mtime)
            name = os.path.splitext(os.path.basename(p))[0]
            if os.path.exists(os.path.join(args.output_dir, f"{name}_{args.height}p.mp4")) and not args.force:
                continue
            if handled.get(p) == sig:
                continue
            # in watch mode wait until the file stops growing (upload finished)
            if args.watch and sizes.get(p) != sig:
                sizes[p] = sig
                continue
            pending.append((p, sig))
        for p, sig in pending:
            idle_logged = False
            handled[p] = sig
            try:
                upscale_file(comfy, p, args)
            except Exception as e:
                failures += 1
                log(f"  FAILED {os.path.basename(p)}: {e}")
                log("  (fix the problem or re-upload the file to retry)")
        if not args.watch:
            sys.exit(1 if failures else 0)
        if not pending and not idle_logged:
            log(f"idle - waiting for videos in {args.input_dir}")
            idle_logged = True
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
