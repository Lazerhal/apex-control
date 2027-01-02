# ComfyUI for image generation

What makes the images of `src/images.py`. What it does for APEX, its queue and its limits: the main
README, "Image generation". Here: setting it up, updating it, and why these programs.

- It listens on `127.0.0.1:8188`, for this PC only. Never expose it: it has no password.
- It runs only while images are made. A call to that address starts it, and 10 seconds after the last one it
  ends, which gives the card's memory back.
- It has no internet and sees none of your files but its own folder, `~/.local/share/apex-images`, which it
  can only read (`apex-comfyui.service`). No add-on nodes are installed or loaded, and ComfyUI's paid nodes
  are off.

## Setting it up (once)

It needs Python 3.12, an NVIDIA driver of version 580 or newer (`nvidia-smi` shows yours) and 25 GB of room.

1. Get ComfyUI, its packages and the model. About 16.3 GB to download, without sudo. If it breaks off, run
   it again: it goes on where it was. It ends with the card's name.

   ```sh
   bash ~/repos/apex-control/infra/images/setup.sh
   ```

   | What | From | Size |
   |---|---|---|
   | ComfyUI v0.50.0, at commit `908b255` | github.com/Comfy-Org/ComfyUI | small |
   | 107 Python packages, PyTorch 2.15 among them | pypi.org | 4.0 GB |
   | `z_image_turbo_int8_convrot.safetensors` | huggingface.co/Comfy-Org/z_image_turbo | 6.2 GB |
   | `qwen_3_4b_fp8_mixed.safetensors` | the same | 5.6 GB |
   | `ae.safetensors` | the same | 0.3 GB |

   Each is one fixed version, checked against its SHA-256 sum (`requirements.txt`, `models.txt`) or its
   commit before it is used. Anything else is refused.

2. Put its three units in place:

   ```sh
   cd ~/repos/apex-control && sudo cp infra/images/apex-images.socket infra/images/apex-images.service infra/images/apex-comfyui.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now apex-images.socket
   ```

3. Put `IMAGE_GENERATION=true` in APEX's `.env`, then `sudo systemctl restart apex-api`.

4. Make one. It says what it waits for, and ends with `ok: made in ... seconds`. The first takes longest: the
   model is read from disk.

   ```sh
   cd ~/repos/apex-control && .venv/bin/python -m src.images "A red apple on a wooden table, morning light"
   ```

5. Measure it, so that the GPU broker counts right, at a time when nothing else uses the card: no game, no night
   work, and no question to APEX until you are done. This takes Ollama's models off the card and then shows the
   memory in use. Make four images on the dashboard's Images page, then press Ctrl+C. The most it used less what
   it showed before the images goes in `MODEL_BYTES` (`src/gpu_broker.py`) as `z-image-turbo`, which has an
   estimate of 10 GB until then. If "before" is over 4000 MiB, a model was still on the card: start again.

   ```sh
   ollama ps | awk 'NR>1{print $1}' | xargs -rn1 ollama stop; sleep 10
   nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits --loop-ms=500 | awk 'NR==1{b=$1} $1>m{m=$1} {printf "\rbefore %d MiB, most %d MiB ", b, m; fflush()}'
   ```

The service runs as a user of its own, so `ls -l /dev/dxg` must show `crw-rw-rw-`, as WSL makes it.

When it doesn't work: `journalctl -u apex-comfyui -n 50` says why, and `bash infra/images/setup.sh --check`
whether all its files are there and right. After several failed starts systemd may have closed the address:
`sudo systemctl restart apex-images.socket` opens it again.

To take it away: `IMAGE_GENERATION=false`, `sudo systemctl disable --now apex-images.socket`, and delete
`~/.local/share/apex-images`. The images are somewhere else (`~/.local/state/apex/images`) and stay.

## Updating

ComfyUI brings out a version about every week, and none is needed for what APEX uses. When there is a reason
(a security fix, another model), change `TAG` and `COMMIT` in `setup.sh` and make `requirements.txt` again
from ComfyUI's own `requirements.txt` at that version: work it out to exact versions with their sums
(`uv pip compile --no-build --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux_2_28`),
and keep the sums of the files for 64-bit Linux. Then run `setup.sh`. The version before stays beside the new one until you delete
it (`comfyui-v...`, `venv-...`).

## Why ComfyUI

| | ComfyUI | Fooocus |
|---|---|---|
| Upkeep | a version about every week | its README: "Limited Long-Term Support (LTS) with Bug Fixes Only", and "There are no current plans to migrate to or incorporate newer model architectures" |
| Models | the newer ones too | Stable Diffusion XL only |
| An API | its own, over HTTP | none of its own to speak of: its web page's |
| Licence | GPL-3.0 | GPL-3.0 |

The GPL is about passing the program itself on. APEX only calls it, unchanged, on this PC, and the images are
not part of the program.

## Why Z-Image Turbo

It makes a good image in 8 steps, fits this card with room to spare, writes words in an image better than most, and
may be used for a business. Its page on Hugging Face (<https://huggingface.co/Tongyi-MAI/Z-Image-Turbo>, read on
January 1, 2027) says "License: apache-2.0" and that it "fits comfortably within 16G VRAM consumer devices". The
files above are ComfyUI's own copy of it, with the same licence. The Apache License 2.0 grants "a perpetual,
worldwide, non-exclusive, no-charge, royalty-free, irrevocable copyright license" and doesn't leave out business use.

The 8-bit files are used, not the full ones (12.3 and 8 GB): what Windows and the browser hold on the card then
doesn't get in the way, and ComfyUI has a template of its own for them.

The runner-up is FLUX.2 [klein] 4B, also Apache 2.0 and about as fast. Its page says that it takes about 13 GB, that
"text rendered may be inaccurate or subject to distortion", and it lists uses that aren't allowed. Left out for their
licences: FLUX.2 [dev] and [klein] 9B (not for business use on your own PC), and Ideogram 4. Qwen-Image is Apache 2.0
too, but too big for this card.
