"""Single-flight, camera-scoped relay. Media exists only in memory on Tower."""

import asyncio
import base64
import fcntl
import io
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from PIL import Image
from .vlm import parse_vision_output

APPROVED = frozenset(
    {
        "000000000000000000000003",
        "000000000000000000000004",
        "000000000000000000000001",
        "000000000000000000000002",
    }
)
SOCKET = Path("/tmp/keystone-live.sock")
READY = Path("/tmp/keystone-live.ready")
DB = Path("/data/state/live-usage.sqlite3")
LOG = logging.getLogger("keystone.live_luna")


def enabled(camera):
    return (
        os.getenv("LUNA_LIVE") == "1"
        and camera in APPROVED
        and camera in os.getenv("OUTDOOR_CAMERA_IDS", "").split(",")
    )


def online():
    try:
        return SOCKET.is_socket() and 0 <= time.time() - READY.stat().st_mtime < 14
    except OSError:
        return False


def thumbnail(data):
    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((640, 640))
        out = io.BytesIO()
        clean = image.convert("RGB")
        clean.info.clear()
        clean.save(out, "JPEG", quality=86)
        return base64.b64encode(out.getvalue()).decode("ascii")


def record(camera, route, reason, usage, start):
    # No event IDs, pictures, labels, or captions in the ledger.
    try:
        fields = (
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "output_tokens",
        )
        counts = [None] * 4
        if isinstance(usage, dict):
            ns = [usage.get(k, 0) for k in fields]
            if (
                "input_tokens" in usage
                and "output_tokens" in usage
                and all(type(n) is int and 0 <= n < 10000000 for n in ns)
                and ns[1] + ns[2] <= ns[0]
            ):
                counts = ns
        db = sqlite3.connect(DB, timeout=0.4)
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS calls(
                    ms INTEGER, camera TEXT, route TEXT, reason TEXT,
                    input INTEGER,cached INTEGER,writes INTEGER,output INTEGER,elapsed INTEGER)""")
                db.execute(
                    "INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        int(time.time() * 1000),
                        camera,
                        route,
                        reason,
                        *counts,
                        int(1000 * (time.monotonic() - start)),
                    ),
                )
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        LOG.warning("Live caption accounting unavailable")


async def ask(camera, images):
    if not enabled(camera) or not images or not online():
        return {"error": "offline"}
    job = dict(
        id=secrets.token_hex(12),
        camera=camera,
        frames=[thumbnail(frame) for frame in images[:3]],
    )
    reader, writer = await asyncio.open_unix_connection(str(SOCKET))
    try:
        writer.write(json.dumps(job).encode() + b"\n")
        await writer.drain()
        result = json.loads(await reader.readline())
        if result.get("id") != job["id"]:
            raise ValueError("request mismatch")
        return result
    finally:
        writer.close()
        await writer.wait_closed()


async def remote_caption(camera, images):
    reason = "unavailable"
    usage = None
    try:
        reply = await asyncio.wait_for(ask(camera, images), timeout=25)
        usage = reply.get("usage")
        if reply.get("error") in (
            "offline",
            "busy",
            "timeout",
            "cooldown",
            "quota",
            "cli",
            "invalid",
            "unavailable",
        ):
            reason = reply["error"]
        else:
            raw = reply["caption"]
            if (
                not isinstance(raw.get("description"), str)
                or not raw["description"].strip()
            ):
                raise ValueError("missing caption")
            parsed = parse_vision_output(json.dumps(raw))
            if not parsed.description.strip():
                raise ValueError("empty caption")
            return parsed, "ok", usage
    except asyncio.TimeoutError:
        reason = "timeout"
    except Exception as exc:
        LOG.warning("Live CLI unavailable (%s), using Tower", type(exc).__name__)
    return None, reason, usage


async def relay():
    if os.getenv("LUNA_LIVE") != "1":
        return
    os.umask(0o077)
    lock = open("/tmp/keystone-live.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    SOCKET.unlink(missing_ok=True)
    READY.unlink(missing_ok=True)
    ch = asyncio.StreamReader(limit=65536)
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(ch), sys.stdin.buffer
    )
    flight = asyncio.Lock()
    broken = asyncio.Event()

    async def exchange(job, timeout):
        try:
            print(json.dumps(job), flush=True)
            result = json.loads(await asyncio.wait_for(ch.readline(), timeout))
            if result.get("id") != job["id"]:
                raise ValueError("mismatched response")
            READY.touch()
            return result
        except Exception:
            broken.set()
            raise

    async def client(reader, writer):
        try:
            job = json.loads(await asyncio.wait_for(reader.readline(), 4))
            if not enabled(job["camera"]) or set(job) != {"camera", "frames", "id"}:
                return
            if flight.locked():
                result = dict(id=job["id"], error="busy")
            else:
                async with flight:
                    result = await exchange(job, 23)
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def pulse():
        while not broken.is_set():
            async with flight:
                if not (
                    await exchange({"ping": True, "id": secrets.token_hex(12)}, 5)
                ).get("pong"):
                    broken.set()
            await asyncio.sleep(5)

    server = await asyncio.start_unix_server(client, path=str(SOCKET), limit=3000000)
    task = asyncio.create_task(pulse())
    try:
        async with server:
            await broken.wait()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        SOCKET.unlink(missing_ok=True)
        READY.unlink(missing_ok=True)
        lock.close()


if __name__ == "__main__":
    asyncio.run(relay())
