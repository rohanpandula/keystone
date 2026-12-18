#!/opt/homebrew/bin/python3
"""Serve the local camera dashboard and the original Keystone UI on this Mac."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

PORT = 8088
HOST = f"127.0.0.1:{PORT}"
URL = "http://" + HOST
ASSETS = Path(__file__).resolve().parent / "keystone"
CUSTOM = {
    "/home/sleep",
    "/home/sleep/history",
    "/",
    "/classic",
    "/home/summary",
    "/home/events",
    "/home/recording",
}
ALLOWED = re.compile(
    r"/(?:healthz|metrics|api/(?:status|activity|history|events(?:/[a-zA-Z0-9_-]+/(?:frames|clip\.mp4))?))?"
)
# One SSH channel for the polling UI. The remote program only speaks to
# Keystone's private HTTP server. The browser cannot provide a shell command.
REMOTE = """
import sys,json,http.client
for line in sys.stdin:
    c=http.client.HTTPConnection("127.0.0.1",8088, timeout=12)
    try:
        c.request("GET",json.loads(line))
        r=c.getresponse()
        data=r.read()
        print(json.dumps([r.status,r.getheader("Content-Type","application/octet-stream"),len(data)]),flush=True)
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except Exception:
        break
    finally:
        c.close()
"""
lock = threading.Lock()
process = None
last_read = time.monotonic()
sample_lock = threading.Lock()
sample_cache = None
data_lock = threading.BoundedSemaphore(3)


def inspect_tower(script, options=None):
    # The SSH command is fixed. User filters are data on stdin, never shell arguments.
    remote = (
        "python3 -"
        if script == "routes"
        else "docker exec -iu keystone keystone python3 -"
    )
    if script == "sleep":
        remote = "docker exec -iw /app sleep-logger python3 -B -"
    source = (ASSETS / ("dashboard_" + script + ".py")).read_text()
    if options:
        source = "OPTIONS=" + repr(options) + "\n" + source
    with data_lock:
        r = subprocess.run(
            [
                "/usr/bin/ssh",
                "-T",
                "-oBatchMode=yes",
                "-oConnectTimeout=6",
                "root@192.0.2.4",
                remote,
            ],
            input=source,
            text=True,
            timeout=50 if script in ("recording", "sleep") else 15,
            check=True,
            capture_output=True,
        )
    return json.loads(r.stdout)


def home(path, query):
    global sample_cache
    if path == "/":
        return 200, "text/html; charset=utf-8", (ASSETS / "dashboard.html").read_bytes()
    if path == "/classic":
        return fetch("/")
    args = {k: v[0][:140] for k, v in parse_qs(query, max_num_fields=8).items()}
    if path == "/home/recording":
        with sample_lock:
            age = time.time() - (sample_cache or {}).get("checked", 0) / 1000
            ttl = (
                30
                if args.get("fresh") == "1"
                or (sample_cache or {}).get("state") == "unknown"
                else 300
            )
            if age >= ttl or age < 0:
                sample_cache = inspect_tower("recording")
            obj = sample_cache
    elif path in ("/home/sleep", "/home/sleep/history"):
        obj = inspect_tower(
            "sleep", {"action": "history" if path.endswith("/history") else "state"}
        )
    elif path == "/home/events":
        if (
            args.get("source") not in ("activity", "luna", "hits")
            or not args.get("offset", "0").isdigit()
        ):
            return 400, "text/plain", b"Invalid filter"
        obj = inspect_tower("metrics", args)
    else:
        obj = inspect_tower("metrics")
        try:
            obj["routes"] = inspect_tower("routes")
        except (OSError, ValueError, subprocess.SubprocessError):
            obj["routes"] = {}
    return 200, "application/json", json.dumps(obj).encode()


def stop():
    global process
    if process:
        process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process = None


def fetch(path):
    global process
    with lock:
        for _ in range(2):
            if not process or process.poll() is not None:
                process = subprocess.Popen(
                    [
                        "/usr/bin/ssh",
                        "-T",
                        "-oBatchMode=yes",
                        "-oConnectTimeout=6",
                        "-oServerAliveInterval=8",
                        "-oServerAliveCountMax=2",
                        "root@192.0.2.4",
                        shlex.join(
                            [
                                "docker",
                                "exec",
                                "-i",
                                "-u",
                                "keystone",
                                "keystone",
                                "python3",
                                "-u",
                                "-c",
                                REMOTE,
                            ]
                        ),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            try:
                process.stdin.write((json.dumps(path) + "\n").encode())
                process.stdin.flush()
                status, mime, n = json.loads(process.stdout.readline())
                data = process.stdout.read(n)
                if len(data) == n:
                    return status, mime, data
            except (ValueError, OSError):
                pass
            stop()
        return (
            502,
            "text/plain",
            b"Keystone on Tower is unavailable. Reload to reconnect.",
        )


class Dashboard(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        global last_read
        if self.path != "/home/sleep/camera":
            return self.send_error(404)
        if (
            self.headers.get("Host") != HOST
            or self.headers.get("Origin") != URL
            or self.headers.get("Sec-Fetch-Site") not in ("same-origin", None)
            or self.headers.get("Content-Type") != "application/json"
            or self.headers.get("X-Keystone-Action") != "select-camera"
            or self.headers.get("Transfer-Encoding")
        ):
            return self.send_error(403)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 1 <= n <= 128:
                raise ValueError()
            args = json.loads(self.rfile.read(n))
            if args not in (
                {"from": "home", "target": "travel"},
                {"from": "travel", "target": "home"},
            ):
                raise ValueError()
        except (ValueError, TypeError):
            return self.send_error(400)
        last_read = time.monotonic()
        try:
            reply = inspect_tower("sleep", dict(action="switch", **args))
            self.respond(200, "application/json", json.dumps(reply).encode())
        except (OSError, ValueError, subprocess.SubprocessError):
            self.respond(502, "application/json", b'{"result":"uncertain"}')

    def do_GET(self):
        global last_read
        navigation = (
            self.path in ("/", "/classic")
            and self.headers.get("Sec-Fetch-Mode") == "navigate"
            and self.headers.get("Sec-Fetch-Dest") == "document"
        )
        if self.headers.get("Host") != HOST or (
            not navigation
            and (
                self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")
                or self.headers.get("Origin") not in (None, URL)
            )
        ):
            return self.send_error(403)
        path, _, query = self.path.partition("?")
        if path not in CUSTOM and not ALLOWED.fullmatch(path):
            return self.send_error(404)
        last_read = time.monotonic()
        try:
            status, mime, data = (
                home(path, query) if path in CUSTOM else fetch(self.path)
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            status, mime, data = (
                502,
                "text/plain",
                b"Could not read Tower. Retry in a moment.",
            )
        self.respond(status, mime, data)

    def respond(self, status, mime, data):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; connect-src 'self'",
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Local-Keystone", "dashboard")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionError, TimeoutError):
            pass


def main():
    os.umask(0o077)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Dashboard)
    except OSError:
        c = http.client.HTTPConnection(HOST, timeout=5)
        c.request("GET", "/healthz")
        if c.getresponse().getheader("X-Local-Keystone") != "dashboard":
            raise SystemExit("Local port 8088 is in use by another app.")
        subprocess.run(["/usr/bin/open", URL], check=True)
        return
    print(
        f"Keystone on {URL} — closes after 30 idle minutes. Ctrl+C to stop.", flush=True
    )
    server.timeout = 5
    try:
        if "--serve" not in sys.argv:
            subprocess.run(["/usr/bin/open", URL], check=True)
        while time.monotonic() - last_read < 1800:
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        with lock:
            stop()


if __name__ == "__main__":
    main()
