# 480p → 1080p Video Upscaler (ComfyUI on a RunPod Pod)

| | Path on the pod |
|---|---|
| **Put low-res videos here** | `/workspace/upscale/input/` |
| **Collect 1080p videos here** | `/workspace/upscale/output/<name>_1080p.mp4` |
| **Watch progress** | `tail -f /workspace/upscale/upscale.log`, or the Queue panel in ComfyUI (port 8188) |

The upscaler watches the input folder. New files are picked up automatically
once they finish uploading, so you can keep adding videos.

## One-time setup on the pod

1. Create a **GPU Pod** on RunPod (any NVIDIA GPU; a 24 GB card like the RTX 4090/A5000 is plenty).
   Use the **ComfyUI** template or any **RunPod PyTorch** template, and keep the `/workspace` volume.
   To watch progress in ComfyUI, expose HTTP port `8188`.
2. Open a terminal on the pod (Connect → Web Terminal or Jupyter → Terminal) and run:

   ```bash
   cd /workspace
   git clone -b claude/video-upscaling-480-1080p-bvqgrd https://github.com/skyuen9-ops/comfyui-wan3-0-3refimages
   bash comfyui-wan3-0-3refimages/upscale/start.sh
   ```

   The repo is private, so `git clone` asks for your GitHub username and a
   [personal access token](https://github.com/settings/tokens) as the password.
   Another option is to upload the `upscale/` folder through Jupyter and run
   `bash upscale/start.sh`.

`start.sh` is safe to run again, for example after a pod restart. Each run it:
- installs `ffmpeg` if it's missing
- finds the ComfyUI install that's already there, or installs one to `/workspace/ComfyUI` if there isn't one
- installs the ComfyUI-VideoHelperSuite custom node, restarting ComfyUI if it has to
- downloads the Real-ESRGAN upscale models (~150 MB, from GitHub)
- starts the upscaler in the background, so it keeps running after you close the terminal, then shows the progress log

Pressing Ctrl+C only stops the log view. The upscaling keeps going.

## Getting files in and out

- **Jupyter** (port 8888): open `workspace/upscale/input`, drag your videos in,
  then download the results from `workspace/upscale/output`.
- **runpodctl**: `runpodctl send clip.mp4` on your computer, then
  `cd /workspace/upscale/input && runpodctl receive <code>` on the pod. This works the other way round too.
- **scp/rsync** over the pod's SSH port.

Supported inputs: mp4, mov, mkv, webm, avi, m4v, mpg, wmv, flv, ts, 3gp.

## Progress output

```
02:10:04 === wide_audio.mp4: 854x480 @ 30.000 fps, 30 frames -> 1920x1080  (4 chunks of 8, model realesr-general-x4v3.pth)
02:10:26   [########----------------------]  26.7%  chunk 1/4  frames 8/30  0.36 fps  elapsed 0m22s  ETA 1m00s
02:10:48   [################--------------]  53.3%  chunk 2/4  frames 16/30  0.36 fps  elapsed 0m44s  ETA 0m38s
...
02:11:27   DONE -> /workspace/upscale/output/wide_audio_1080p.mp4  (1920x1080, 30 frames, audio=yes, took 1m23s)
```
(These numbers are from a CPU-only test machine. A GPU is many times faster.)

## Testing

With the upscaler set up, run:

```bash
bash /workspace/comfyui-wan3-0-3refimages/upscale/test_pipeline.sh
```

It makes two short synthetic 480p clips (16:9 with audio, and a 4:3 `.avi` without audio),
upscales them in a scratch folder, and checks:
- the output size (1920x1080 and 1440x1080)
- that the frame count matches the source, so no frames are lost where chunks join
- that the frames are in the right order
- that audio is kept

It ends with `ALL TESTS PASSED`. It doesn't touch your input or output folders.

## Options

Set these before `start.sh`, e.g. `UPSCALE_MODEL=realesr-general-x4v3.pth bash upscale/start.sh`.
If the upscaler is already running, stop it first with `kill $(cat /workspace/upscale/upscale.pid)`.

| Variable | Default | Meaning |
|---|---|---|
| `UPSCALE_MODEL` | `RealESRGAN_x4plus.pth` | Best quality. `RealESRGAN_x2plus.pth` is faster. `realesr-general-x4v3.pth` is fastest (roughly 5–10×) and good for long videos. |
| `UPSCALE_HEIGHT` | `1080` | Target size of the short side (portrait videos become 1080 wide) |
| `UPSCALE_CHUNK` | `48` | Frames per ComfyUI job. Lower it if the pod runs out of RAM or VRAM. |
| `UPSCALE_CRF` | `16` | h264 quality. Lower means better quality and bigger files. |
| `UPSCALE_HOME` | `/workspace/upscale` | Base folder for input, output and logs |
| `COMFY_PORT` | `8188` | ComfyUI port |

To process one file without the watcher: `python3 upscale/upscale.py /path/to/video.mp4`.

## How it works

`upscale.py` sends each video to ComfyUI in chunks of frames, using the graph in
[`workflow_api.json`](workflow_api.json):

`Load Video (Path)` → `Load Upscale Model` + `Upscale Image (using Model)` (Real-ESRGAN) → `Upscale Image` (lanczos to exactly 1080p) → `Video Combine` (h264)

- Aspect ratio is kept: 16:9 becomes 1920×1080 and 4:3 becomes 1440×1080. Anamorphic, rotated and variable-frame-rate sources are normalised first.
- Chunking keeps memory use flat for long videos and shows progress after every chunk.
  If the pod restarts partway through, run `start.sh` again and the video picks up from the last finished chunk.
- At the end, the chunks are joined without re-encoding and the **original audio** is added back.
- Finished videos are skipped. Delete the output file to redo one.

## Troubleshooting

- **Nothing happens after I upload:** the watcher waits about 10 s after a file stops growing before it starts. Check `tail -f /workspace/upscale/upscale.log`.
- **`FAILED ...` in the log:** the reason is on the same line. ComfyUI's own log is `/workspace/upscale/comfyui.log`. Re-uploading or touching the file retries it.
- **Out of memory:** use a smaller chunk size, e.g. `UPSCALE_CHUNK=16`.
- **Stop everything:** `kill $(cat /workspace/upscale/upscale.pid)`
