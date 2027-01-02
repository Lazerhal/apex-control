"""Runs inside the sandbox of pages.py: starts the site, answers its API calls with made-up data and
has Chrome take a picture of each page. Only the standard library: nothing of APEX is in there.

    python3 look_inside.py job.json out/

The site is code nobody has reviewed yet. It runs here with no network, no home folder and none of
APEX's settings; what comes out is out/<n>.png and out/result.json, which pages.py takes as untrusted.
"""
import base64
import http.client
import json
import os
import re
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DAY = re.compile(r"(\d{4}-\d\d-\d\d)([T ][\d:.]+(?:Z|[+-]\d\d:?\d\d)?)?")
OUTPUT_KEPT = 3000  # characters of a build's or server's last words
MAX_FILE_BYTES = 512 * 1024 * 1024  # of anything written in here: a build's output, a picture, a log
MAX_BODY_BYTES = 32 * 1024 * 1024   # of what the site answers or a page sends
# A stream that opens and says nothing. A real one would never end, and Chrome takes the picture once
# the page has nothing left to load
OPEN_STREAM = """window.EventSource=class{constructor(url){this.url=url;this.readyState=1;
setTimeout(()=>{if(this.onopen)this.onopen(new Event("open"))},0)}
addEventListener(kind,run){if(kind==="open")setTimeout(()=>run(new Event("open")),0)}
removeEventListener(){}close(){this.readyState=2}};"""
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding"}


class Failed(Exception):
    """The site can't be pictured. The message goes on the PR, after pages.py made it safe."""


def fresh(value, made: datetime, now: datetime):
    """The made-up answer with its dates and times moved along: what happened a minute before it was
    made happened a minute ago, and nothing of it is still to come."""
    if isinstance(value, dict):
        return {name: fresh(item, made, now) for name, item in value.items()}
    if isinstance(value, list):
        return [fresh(item, made, now) for item in value]
    if isinstance(value, str) and (found := DAY.fullmatch(value)):
        try:
            if not found[2]:
                return (date.fromisoformat(value) + (now.date() - made.date())).isoformat()
            moved = (moment(value) + (now - made)).isoformat(sep=value[10])
            return moved.replace("+00:00", "Z") if value.endswith("Z") else moved
        except (ValueError, OverflowError):
            return value
    return value


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))  # Python 3.10 knows no Z


def answer_to(path: str, answers: dict):
    """The answer kept for this path, or None. {id} in a kept path stands for any one part."""
    if path in answers:
        return answers[path]
    for kept, answer in answers.items():
        if "{" in kept and re.fullmatch(re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(kept)), path):
            return answer
    return None


class Front(ThreadingHTTPServer):
    """What Chrome opens: the site, with the API's part of it answered here."""
    daemon_threads = True

    def __init__(self, job: dict, answers: dict, pictures: dict[str, str] | None = None):
        """pictures: what the API would answer with a PNG, in base64."""
        self.job, self.answers, self.pictures = job, answers, pictures or {}
        self.missing: set[str] = set()  # asked for and not kept, since the last page
        super().__init__(("127.0.0.1", job["front_port"]), Handler)


class Handler(BaseHTTPRequestHandler):
    server: Front
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def say(self, status: int, body: bytes, headers: list[tuple[str, str]]):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MAX_BODY_BYTES:
            self.close_connection = True
            return self.say(413, b"", [])
        sent = self.rfile.read(length) if length else None
        path, under = urlsplit(self.path).path, self.server.job["api"]
        if path == under or path.startswith(under + "/"):
            return self.api(path[len(under):])
        self.site(sent)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = handle_any

    def api(self, path: str):
        reads = self.command in ("GET", "HEAD")
        if reads and (picture := answer_to(path, self.server.pictures)):
            return self.say(200, base64.b64decode(picture), [("Content-Type", "image/png")])
        found = answer_to(path, self.server.answers) if reads else None
        if found is None:
            self.server.missing.add(f"{self.command} {path}")
            return self.say(404, b'{"detail": "No made-up answer"}', [("Content-Type", "application/json")])
        self.say(200, json.dumps(found).encode(), [("Content-Type", "application/json")])

    def site(self, sent: bytes | None):
        headers = {name: value for name, value in self.headers.items()
                   if name.lower() not in HOP_BY_HOP | {"host", "accept-encoding"}}
        site = http.client.HTTPConnection("127.0.0.1", self.server.job["port"], timeout=60)
        try:
            site.request(self.command, self.path, body=sent,
                         headers={**headers, "Host": f"127.0.0.1:{self.server.job['front_port']}"})
            res = site.getresponse()
            body = res.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                return self.say(502, b"The site answered with too much", [("Content-Type", "text/plain")])
        except (OSError, http.client.HTTPException):
            return self.say(502, b"The site did not answer", [("Content-Type", "text/plain")])
        finally:
            site.close()
        if (res.headers.get_content_type() or "") == "text/html":
            # Signed in, and with streams that never end replaced, before any of the page's own code
            stored = "".join(f"localStorage.setItem({json.dumps(name)},{json.dumps(value)});"
                             for name, value in self.server.job["storage"].items())
            body = re.sub(rb"(<head[^>]*>)", lambda m: m[1] + b"<script>" + (OPEN_STREAM + stored).encode() + b"</script>",
                          body, count=1)
        self.say(res.status, body, [(name, value) for name, value in res.getheaders()
                                    if name.lower() not in HOP_BY_HOP])


def run(command: list[str], seconds: float) -> tuple[int | None, str]:
    """(exit code or None when it took too long, its last words)."""
    with tempfile.TemporaryFile() as said:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=said, stderr=said,
                                   start_new_session=True)
        try:
            code = process.wait(seconds)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            stop(process)
        return code, last_words(said)


def last_words(said) -> str:
    size = said.seek(0, os.SEEK_END)
    said.seek(max(0, size - OUTPUT_KEPT))
    return said.read().decode(errors="replace")


def stop(process: subprocess.Popen) -> None:
    """The program and all it started."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def up(port: int) -> bool:
    try:
        site = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        site.request("HEAD", "/")
        site.getresponse()
        return True
    except (OSError, http.client.HTTPException):
        return False


def look(job: dict, out: Path) -> list[dict]:
    kept = json.loads(Path(job["answers"]).read_text())
    answers = fresh(kept["answers"], moment(kept["made_up_at"]), datetime.now(timezone.utc))
    if job["build"]:
        code, said = run(job["build"], job["build_seconds"])
        if code != 0:
            took = f"took longer than {job['build_seconds']} seconds to build" if code is None \
                else f"did not build (exit code {code})"
            raise Failed(f"The site {took}. Its last words:\n{said}")
    pages = []
    with tempfile.TemporaryFile() as said:
        site = subprocess.Popen(job["serve"], stdin=subprocess.DEVNULL, stdout=said, stderr=said,
                                start_new_session=True)
        try:
            until = time.monotonic() + job["start_seconds"]
            while not up(job["port"]):
                if site.poll() is not None or time.monotonic() > until:
                    raise Failed(f"The site did not start. Its last words:\n{last_words(said)}")
                time.sleep(0.5)
            with Front(job, answers, kept.get("pictures")) as front:
                threading.Thread(target=front.serve_forever, daemon=True).start()
                for number, page in enumerate(job["pages"]):
                    front.missing = set()
                    run(page["chrome"], job["picture_seconds"])
                    taken = (out / f"{number}.png").is_file()
                    pages.append({"path": page["path"], "file": f"{number}.png" if taken else None,
                                  "missing": sorted(front.missing)[:10]})
                front.shutdown()
        finally:
            stop(site)
    return pages


def hold_back() -> None:
    """For this and all it starts: no file grows without end, and when the PC runs out of memory, this
    is what the system stops first, not APEX."""
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    most = MAX_FILE_BYTES if hard == resource.RLIM_INFINITY else min(MAX_FILE_BYTES, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (most, most))
    try:
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass  # the limits on time are left


def main(argv: list[str]) -> int:
    job, out = json.loads(Path(argv[0]).read_text()), Path(argv[1])
    try:
        result = {"pages": look(job, out), "problem": None}
    except Failed as e:
        result = {"pages": [], "problem": str(e)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        result = {"pages": [], "problem": f"The pages could not be opened ({type(e).__name__})"}
    (out / "result.json").write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    hold_back()
    print(datetime.now().isoformat(timespec="seconds"), "started", flush=True)
    sys.exit(main(sys.argv[1:]))
