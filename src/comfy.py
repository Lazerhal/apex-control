"""ComfyUI, the program that makes images on this PC's GPU (infra/images): the calls APEX makes to it.

It listens on this PC only and runs only while it is called: the first call starts it (systemd's
socket), and it ends about 10 seconds after the last connection closes, which also gives back the card
memory it holds. So one Comfy is opened for one turn on the GPU and closed at its end.

Who may use the GPU, and when, is not decided here: src/images.py takes the turn.
"""
import asyncio
import logging
import struct
import time
import zlib

import httpx

logger = logging.getLogger(__name__)

URL = "http://127.0.0.1:8188"
# Z-Image Turbo: the files infra/images/setup.sh gets, and the settings ComfyUI's own template for
# it has (image_z_image_turbo_int8.json). It was made for 8 steps and takes no negative prompt
DIFFUSION = "z_image_turbo_int8_convrot.safetensors"
TEXT_ENCODER = "qwen_3_4b_fp8_mixed.safetensors"
VAE = "ae.safetensors"
STEPS, CFG, SAMPLER, SCHEDULER, SHIFT = 8, 1.0, "res_multistep", "simple", 3.0
FULL, SMALL = "full", "small"  # the nodes that give the image, and a small copy for lists

START_SECONDS = 240   # as long as its service may take to start
NOBODY_SECONDS = 10   # how long nobody may listen at its address, as while systemd opens it again
MAKE_SECONDS = 300    # one image, with the model read from a cold disk before the first
POLL_SECONDS = 1.0
CALL_SECONDS = 30
MAX_IMAGE_BYTES = 40 * 2**20
PNG = b"\x89PNG\r\n\x1a\n"
# What a picture needs to be drawn. Anything else in a PNG is words about it, such as the prompt
KEPT_CHUNKS = {b"IHDR", b"PLTE", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"IDAT", b"IEND"}


class ComfyError(Exception):
    """No image came. The message is safe to show and to store: it never holds the prompt."""


class NotRunning(ComfyError):
    """ComfyUI did not start, or went away."""


class NoMemory(ComfyError):
    """The card had too little memory left, as when another program took some meanwhile."""


def small_size(width: int, height: int) -> tuple[int, int]:
    """About 400 pixels on the long side, in the same shape."""
    return round(width * 3 / 8), round(height * 3 / 8)


def graph(prompt: str, width: int, height: int, seed: int) -> dict:
    """The work for one image, as ComfyUI's API takes it."""
    small_width, small_height = small_size(width, height)
    nodes = {
        "model": ("UNETLoader", {"unet_name": DIFFUSION, "weight_dtype": "default"}),
        "text": ("CLIPLoader", {"clip_name": TEXT_ENCODER, "type": "lumina2", "device": "default"}),
        "vae": ("VAELoader", {"vae_name": VAE}),
        "prompt": ("CLIPTextEncode", {"clip": ["text", 0], "text": prompt}),
        "nothing": ("ConditioningZeroOut", {"conditioning": ["prompt", 0]}),
        "canvas": ("EmptySD3LatentImage", {"width": width, "height": height, "batch_size": 1}),
        "shifted": ("ModelSamplingAuraFlow", {"model": ["model", 0], "shift": SHIFT}),
        "sampled": ("KSampler", {
            "model": ["shifted", 0], "positive": ["prompt", 0], "negative": ["nothing", 0],
            "latent_image": ["canvas", 0], "seed": seed, "steps": STEPS, "cfg": CFG,
            "sampler_name": SAMPLER, "scheduler": SCHEDULER, "denoise": 1.0}),
        "image": ("VAEDecode", {"samples": ["sampled", 0], "vae": ["vae", 0]}),
        "smaller": ("ImageScale", {"image": ["image", 0], "upscale_method": "area", "crop": "disabled",
                                   "width": small_width, "height": small_height}),
        # Into ComfyUI's temp folder, which goes when it ends
        FULL: ("PreviewImage", {"images": ["image", 0]}),
        SMALL: ("PreviewImage", {"images": ["smaller", 0]}),
    }
    return {name: {"class_type": kind, "inputs": inputs} for name, (kind, inputs) in nodes.items()}


def clean_png(data: bytes, width: int, height: int) -> bytes:
    """The picture alone: a whole PNG of the size asked for, without any words kept beside it. An image
    goes on a website, and its prompt has no business there."""
    def broken():
        return ComfyError("ComfyUI gave something that is not the image asked for")
    if not data.startswith(PNG):
        raise broken()
    out, at, last = [PNG], len(PNG), b""
    while at + 12 <= len(data) and last != b"IEND":
        length = struct.unpack(">I", data[at:at + 4])[0]
        end = at + 12 + length
        last = data[at + 4:at + 8]
        if end > len(data) or zlib.crc32(data[at + 4:end - 4]) != struct.unpack(">I", data[end - 4:end])[0]:
            raise broken()
        if at == len(PNG) and (last != b"IHDR" or length != 13
                               or struct.unpack(">II", data[at + 8:at + 16]) != (width, height)):
            raise broken()
        if last in KEPT_CHUNKS:
            out.append(data[at:end])
        at = end
    if last != b"IEND":
        raise broken()
    return b"".join(out)


class Comfy:
    """One turn's calls: `async with Comfy() as comfy`. Closing it lets ComfyUI end."""

    def __init__(self, url: str = URL, transport=None, poll_seconds: float = POLL_SECONDS,
                 start_seconds: float = START_SECONDS, make_seconds: float = MAKE_SECONDS):
        self.poll_seconds, self.start_seconds, self.make_seconds = poll_seconds, start_seconds, make_seconds
        self._client = httpx.AsyncClient(base_url=f"{url}/api", transport=transport, trust_env=False,
                                         timeout=CALL_SECONDS)

    async def __aenter__(self) -> "Comfy":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def start(self) -> None:
        """Returns once it answers. The first call waits while systemd starts it."""
        deadline = time.monotonic() + self.start_seconds
        refused = None  # since when nobody listens
        while True:
            try:
                left = max(1.0, deadline - time.monotonic())
                response = await self._client.get("/system_stats", timeout=left)
                if response.status_code == 200:
                    return
                why = f"it answers with an error ({response.status_code})"
            except httpx.ConnectError:
                refused = refused or time.monotonic()
                if time.monotonic() >= min(deadline, refused + NOBODY_SECONDS):
                    raise NotRunning("The image service isn't there: 127.0.0.1:8188 takes no calls "
                                     "(infra/images/README.md)") from None
                await asyncio.sleep(self.poll_seconds)
                continue
            except httpx.HTTPError as e:
                why = type(e).__name__
            refused = None
            if time.monotonic() >= deadline:
                raise NotRunning(f"The image service did not start ({why}). On the PC, "
                                 "`journalctl -u apex-comfyui -n 50` says why")
            await asyncio.sleep(self.poll_seconds)

    async def make(self, prompt: str, width: int, height: int, seed: int) -> dict[str, bytes]:
        """One image and its small copy, as PNG: {FULL: ..., SMALL: ...}."""
        try:
            async with asyncio.timeout(self.make_seconds):
                answer = await self._client.post("/prompt", json={"prompt": graph(prompt, width, height, seed)})
                if answer.status_code == 400:
                    raise ComfyError(f"ComfyUI refused the work: {_refusal(answer)}. "
                                     "Run infra/images/setup.sh --check")
                answer.raise_for_status()
                images = await self._finished(str(answer.json()["prompt_id"]))
                return {FULL: clean_png(await self._image(images[FULL]), width, height),
                        SMALL: clean_png(await self._image(images[SMALL]), *small_size(width, height))}
        except TimeoutError:
            raise ComfyError(f"The image took longer than {self.make_seconds:.0f} seconds") from None
        except httpx.HTTPStatusError as e:
            raise ComfyError(f"ComfyUI answered with an error ({e.response.status_code})") from None
        except httpx.HTTPError as e:
            raise NotRunning(f"The image service went away while it worked ({type(e).__name__})") from None
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            raise ComfyError(f"ComfyUI gave an answer APEX can't read ({type(e).__name__})") from None

    async def _finished(self, prompt_id: str) -> dict[str, dict]:
        """Waits for the work to end. Where its images are, by node."""
        while True:
            # Before the history, where a job goes once it ends: it is in one of the two, unless ComfyUI
            # ended and systemd started a new one, which knows nothing of it
            queue = await self._client.get("/queue")
            queue.raise_for_status()
            jobs = queue.json()
            known = any(job[1] == prompt_id for job in jobs["queue_running"] + jobs["queue_pending"])
            response = await self._client.get(f"/history/{prompt_id}")
            response.raise_for_status()
            entry = response.json().get(prompt_id)
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") != "success":
                    raise _failure(status)
                return {node: entry["outputs"][node]["images"][0] for node in (FULL, SMALL)}
            if not known:
                raise NotRunning("The image service started again while it worked")
            await asyncio.sleep(self.poll_seconds)

    async def _image(self, where: dict) -> bytes:
        parts, size = [], 0
        async with self._client.stream("GET", "/view", params={
                "filename": where["filename"], "subfolder": where.get("subfolder", ""),
                "type": where["type"]}) as response:
            response.raise_for_status()
            async for part in response.aiter_bytes():
                size += len(part)
                if size > MAX_IMAGE_BYTES:
                    raise ComfyError("ComfyUI gave an image that is too big")
                parts.append(part)
        return b"".join(parts)

    async def stop(self) -> None:
        """Stops what it works on and lets go of the card's memory. Never raises: when it doesn't
        answer, it ends by itself once this is closed."""
        for path, body in (("/interrupt", {}), ("/free", {"unload_models": True, "free_memory": True})):
            try:
                await self._client.post(path, json=body, timeout=5)
            except httpx.HTTPError as e:
                logger.info("ComfyUI did not take %s (%s)", path, type(e).__name__)


def _short(value) -> str:
    return " ".join(str(value).split())[:80]


def _refusal(response: httpx.Response) -> str:
    """Why work was refused: the kind of error and the names of what it is about, never a value,
    which could be the prompt."""
    try:
        body = response.json()
        kinds = {_short(f"{node.get('class_type')}: {error.get('type')} {(error.get('extra_info') or {}).get('input_name') or ''}")
                 for node in (body.get("node_errors") or {}).values() for error in node.get("errors") or []}
        return "; ".join(sorted(kinds))[:200] or _short(body["error"]["type"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return "no reason given"


def _failure(status: dict) -> ComfyError:
    """Why work failed: the kind of error and where, never its text, which could hold the prompt."""
    for message in status.get("messages") or []:
        if isinstance(message, (list, tuple)) and len(message) == 2 and isinstance(message[1], dict):
            kind, about = message
            if kind == "execution_interrupted":
                return ComfyError("The image was stopped")
            if kind == "execution_error":
                error = _short(about.get("exception_type") or "error")
                # Not every part of PyTorch has a kind of its own for it
                if "OutOfMemory" in error or "out of memory" in str(about.get("exception_message")).lower():
                    return NoMemory("The graphics card ran out of memory")
                return ComfyError(f"ComfyUI failed in {_short(about.get('node_type') or 'a step')} ({error})")
    return ComfyError("ComfyUI failed without saying why")
