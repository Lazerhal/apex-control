"""Gives APEX, Hermes and the nightly GPU backlog their own keys: limited to the models below and to a
budget, unlike the master key.

Runs inside the litellm container, which has the keys in its environment; prints none of them.
Running it again updates the keys' limits. After a key has changed there, it registers the new one
and the old one stops working.
"""
import json
import os
import sys
import urllib.error
import urllib.request

URL = "http://127.0.0.1:4000"
KEYS = [
    {"env": "LITELLM_APEX_KEY", "key_alias": "apex",
     "models": ["local", "vision", "agent", "embed", "nemotron"],
     "allowed_routes": ["/v1/chat/completions", "/v1/embeddings", "/v1/models"],
     # All of them are free today. This stops a paid one added later from running away
     "max_budget": 5, "budget_duration": "30d"},
    # Hermes gets the model on this PC only, so nothing it is told can leave through here
    {"env": "LITELLM_HERMES_KEY", "key_alias": "hermes", "models": ["agent"],
     "allowed_routes": ["/v1/chat/completions", "/v1/models"],
     "max_budget": 1, "budget_duration": "30d"},
    # The nightly GPU backlog's (src/gpu_backlog/claude.py), and the only one that opens a paid model.
    # Its budget is for good: no duration, so it never starts again from 0. APEX's own limits are
    # below it; this one holds if they fail. Optional: without the key there is no way to Claude
    {"env": "LITELLM_CLAUDE_KEY", "key_alias": "claude", "models": ["claude"],
     "allowed_routes": ["/v1/chat/completions"], "max_budget": 2, "optional": True},
]


def call(path: str, body: dict) -> int:
    request = urllib.request.Request(
        URL + path, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {os.environ['LITELLM_MASTER_KEY']}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code  # the body may repeat the key


def register(key: dict) -> str:
    """What went wrong, or nothing."""
    body = {"key": os.environ[key["env"]],
            **{name: value for name, value in key.items() if name not in ("env", "optional")}}
    status = call("/key/update", body)
    if status == 404:  # LiteLLM doesn't know this key: it is the first one, or a new one
        status = call("/key/delete", {"key_aliases": [key["key_alias"]]})
        if status not in (200, 404):
            return f"the old key could not be removed ({status})"
        status = call("/key/generate", body)
    return "" if status == 200 else f"failed ({status})"


def main() -> int:
    failures, seen = 0, {os.environ.get("LITELLM_MASTER_KEY")}
    for key in KEYS:
        if key.get("optional") and not os.environ.get(key["env"]):
            # One that was there before is not to go on opening its model. 404: there was none
            status = call("/key/delete", {"key_aliases": [key["key_alias"]]})
            gone = status in (200, 404)
            print(f"{key['key_alias']}: " + ("not set up" if gone else
                                             f"not set up, but the old key could not be removed ({status})"))
            failures += not gone
            continue
        value = os.environ[key["env"]]
        # Registered twice, a key would keep only the last one's limits
        problem = "the same key as another one: make a new one" if value in seen else register(key)
        seen.add(value)
        print(f"{key['key_alias']}: {problem or 'ready'}")
        failures += bool(problem)
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
