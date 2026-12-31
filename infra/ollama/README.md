# Ollama settings

`apex.conf` is a systemd drop-in: it adds settings to the installed `ollama.service` without changing
that file, so an Ollama update leaves it alone.

## Put it in place

This restarts Ollama, so do it while no local model is answering:

```sh
cd ~/repos/apex-control && sudo mkdir -p /etc/systemd/system/ollama.service.d && sudo cp infra/ollama/apex.conf /etc/systemd/system/ollama.service.d/apex.conf && sudo systemctl daemon-reload && sudo systemctl restart ollama
```

Check it: `systemctl show ollama -p Environment` lists the five `OLLAMA_` settings. After a question to
the local model, `ollama ps` shows `100% GPU` and about 30 minutes under `UNTIL`.

To undo it, delete `/etc/systemd/system/ollama.service.d/apex.conf`, then run `sudo systemctl
daemon-reload && sudo systemctl restart ollama`.

## Why these settings

Measured on 2026-12-19 with Ollama 0.40.18 on an RTX 4070 Ti SUPER (16 GB), one run each, with a
context of 16384 tokens per question. About 1.5 GB of the card was already in use by Windows.

| Model | Settings | GPU memory | One question | Two at once, together |
|---|---|---|---|---|
| qwen3:14b | defaults | 11.4 GB | 60 tokens/s | 46 to 55 tokens/s |
| qwen3:14b | `q8_0`, 1 slot | 10.2 GB | 59 tokens/s | 56 tokens/s |
| **qwen3:14b** | **`q8_0`, 2 slots** | **11.6 GB** | **59 tokens/s** | **99 tokens/s** |
| qwen3:14b | `q8_0`, 3 slots | 13.0 GB | 59 tokens/s | 98 tokens/s |
| qwen3:14b | `q8_0`, 4 slots | does not fit | 47 tokens/s | 37 tokens/s |
| gpt-oss:20b | defaults | 12.8 GB | 122 tokens/s | 117 tokens/s |
| **gpt-oss:20b** | **`q8_0`, 2 slots** | **12.8 GB** | **121 tokens/s** | **182 tokens/s** |
| gpt-oss:20b, 64K context | `q8_0`, 2 slots | 14.3 GB | 120 tokens/s | 185 tokens/s |

The last row is how Hermes uses it (`../hermes`). It nearly fills the card: if answers get slow, check
that `ollama ps` still says `100% GPU`.

- With one slot, a second question waits for the first. Four questions at once gain next to nothing
  from a third slot (105 against 101 tokens/s), which costs 1.4 GB more.
- With four slots part of qwen3:14b moves to the processor, and everything gets slower.
- Every setting passed the same six small checks, two of them with a prompt of about 8,000 tokens. That
  is a smoke test, not proof that `q8_0` never changes an answer.
- Flash attention was already on by itself. It is set here because `q8_0` depends on it.
- Loading took 4 to 13 seconds, and 82 seconds for the first load of the day, probably from a cold
  disk. `OLLAMA_KEEP_ALIVE` spares most questions that wait; Ollama's own default is 5 minutes.

`qwen3-vl:8b-instruct` (`vision`, for pictures) is not measured yet. `MODEL_BYTES` in
`src/gpu_broker.py` counts on 10.5 GB. To measure it, send Austin a large screenshot, run `ollama ps`
right after, and put its size there.

A bigger `num_ctx` in `../litellm/app/config.yaml` costs memory twice, once per slot: measure again
before raising it.
