"""The voice memo worker: faster-whisper in a process of its own, so the API can stop it.

src/voice.py runs it once per step, and kills it if it takes too long or the memo is given up on.
Its card memory goes when the process ends. Only the standard library and faster-whisper are
imported: nothing of APEX's settings, database or keys.

  python -m src.voice_worker download <model>                     -> {"path": ...}
  python -m src.voice_worker transcribe <path> <device> <language> -> {"text", "seconds", "language"}

transcribe reads the memo's bytes from stdin. Each prints one JSON line on stdout; on failure it
prints {"error": <type>} (only the type: a message could hold a path), or {"refused": <message>}
for a memo that is refused, and exits with 1.
"""
import io
import json
import os
import sys

MAX_SECONDS = 300     # as in src/voice.py
MAX_WORDS_CHARS = 4000


class Refused(Exception):
    pass


def download(model: str) -> str:
    """The model's folder: a folder given as is, else from the Hugging Face cache, downloaded
    into it the first time."""
    if os.path.isdir(model):
        return model
    from faster_whisper.utils import download_model
    try:
        return download_model(model, local_files_only=True)
    except Exception:
        return download_model(model)


def length(data: bytes) -> float | None:
    """The memo's length in seconds, without decoding it: from the container, or else from its
    packets' times, read only until the memo is known to be too long."""
    import av
    with av.open(io.BytesIO(data), mode="r") as container:
        if container.duration:
            return container.duration / 1_000_000  # av.time_base
        stream = next(iter(container.streams.audio), None)
        if stream is None or not stream.time_base:
            return None
        if stream.duration:
            return float(stream.duration * stream.time_base)
        end = None
        for packet in container.demux(stream):
            if packet.pts is None:
                continue
            end = max(end or 0.0, float((packet.pts + (packet.duration or 0)) * stream.time_base))
            if end > MAX_SECONDS + 5:
                break
        return end


def transcribe(data: bytes, path: str, device: str, language: str | None) -> dict:
    # Refused before anything is decoded or loaded: a long or unknown length could run for minutes
    seconds = length(data)
    if seconds is None:
        raise Refused("Couldn't tell how long the memo is")
    if seconds > MAX_SECONDS + 5:
        raise Refused(f"The memo is longer than {MAX_SECONDS // 60} minutes")
    from faster_whisper import WhisperModel
    compute = "int8_float16" if device == "cuda" else "int8"
    model = WhisperModel(path, device=device, compute_type=compute, local_files_only=True)
    segments, info = model.transcribe(io.BytesIO(data), language=language or None, beam_size=5,
                                      vad_filter=True, condition_on_previous_text=False)
    # Known before any words are worked out: the segments come one by one
    if info.duration and info.duration > MAX_SECONDS + 5:
        raise Refused(f"The memo is longer than {MAX_SECONDS // 60} minutes")
    words = " ".join(" ".join(segment.text.strip() for segment in segments).split())
    return {"text": words[:MAX_WORDS_CHARS], "seconds": float(info.duration or 0),
            "language": info.language}


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["download"] and len(argv) == 2:
            out = {"path": download(argv[1])}
        elif argv[:1] == ["transcribe"] and len(argv) == 4:
            out = transcribe(sys.stdin.buffer.read(), argv[1], argv[2], argv[3] or None)
        else:
            out, code = {"error": "usage"}, 2
            print(json.dumps(out), flush=True)
            return code
    except Refused as e:
        print(json.dumps({"refused": str(e)}), flush=True)
        return 1
    except Exception as e:
        print(json.dumps({"error": type(e).__name__}), flush=True)
        return 1
    print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
