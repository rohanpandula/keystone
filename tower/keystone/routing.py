"""Camera-scoped caption routing. CLIP and all Protect callbacks stay local."""

import asyncio
import base64
import io
import json
import logging
import os
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path

from PIL import Image
from .vlm import VisionClient
from . import live_luna

LOG = logging.getLogger("keystone.routing")
OUTDOOR = frozenset(filter(None, os.getenv("OUTDOOR_CAMERA_IDS", "").split(",")))
DB = Path("/data/state/outdoor-history.sqlite3")


class RoutedVision(VisionClient):
    """Use Luna for outdoor events and keep fallback and recognition on Tower."""

    def __init__(self, config, **kwargs):
        if (
            config.provider != "ollama"
            or config.base_url.rstrip("/") != "http://198.51.100.1:11434"
        ):
            raise ValueError("Keystone captions must use Tower Ollama")
        super().__init__(config, **kwargs)
        self.backup = VisionClient(replace(config, model="gemma4:12b-it-qat"))

    async def describe(self, images, **kwargs):
        camera = kwargs.get("camera_id")
        # On-demand summaries and unknown cameras stay on Tower. Never export
        # local identity hints, recognized plates, crops, or arbitrary prompts.
        live = (
            self.enabled
            and not kwargs.get("summary_only")
            and live_luna.enabled(camera)
            and self.config.allows_camera(camera)
        )
        if not live:
            return await self._local(images, **kwargs)
        start = time.monotonic()
        result, reason, usage = await live_luna.remote_caption(camera, images)
        route = "luna"
        try:
            if result is not None:
                return result
            route = "qwen"
            try:
                return await super().describe(images, **kwargs)
            except Exception:
                route = "gemma"
                try:
                    return await self.backup.describe(images, **kwargs)
                except Exception:
                    route = "failed"
                    raise
        finally:
            live_luna.record(camera, route, reason, usage, start)

    async def _local(self, images, **kwargs):
        try:
            return await super().describe(images, **kwargs)
        except Exception as exc:
            if not self.enabled or not self.config.allows_camera(
                kwargs.get("camera_id")
            ):
                raise
            LOG.warning(
                "Tower Qwen failed (%s), trying local Gemma", type(exc).__name__
            )
            return await self.backup.describe(images, **kwargs)

    async def close(self):
        await asyncio.gather(super().close(), self.backup.close())


def connect():
    db = sqlite3.connect(DB, timeout=4)
    db.execute("""CREATE TABLE IF NOT EXISTS history (
        event TEXT PRIMARY KEY, camera TEXT NOT NULL, start_ms INTEGER,
        jpeg BLOB, caption TEXT, delivered INTEGER DEFAULT 0)""")
    return db


def record_delivery(payload):
    if payload.get("description"):
        try:
            with connect() as db:
                db.execute(
                    "UPDATE history SET delivered=1 WHERE event=? AND camera=?",
                    (payload["eventId"], payload["cameraId"]),
                )
        except sqlite3.Error:
            LOG.exception("Could not record caption receipt")


def thumbnail(data):
    # Re-encode only pixels, without source metadata.
    with Image.open(io.BytesIO(data)) as im:
        im.thumbnail((512, 512))
        out = io.BytesIO()
        im.convert("RGB").save(out, format="JPEG", quality=88)
        return out.getvalue()


# For the separate historical importer, preserve the original cutoff. No inferred dates, seconds,
# future events, or newly configured cameras beyond the existing allowlist.
IMPORT_END_MS = min(int(os.getenv("HISTORY_THROUGH_MS", "0")), 1750000000000)


def eligible(body):
    if body.get("camera") not in OUTDOOR or not body.get("event"):
        return False
    stamps = [
        body.get(field) for field in ("start", "keyMoment", "end") if body.get(field)
    ]
    return bool(stamps) and all(
        isinstance(t, int) and 10**12 <= t <= IMPORT_END_MS for t in stamps
    )


async def historical_caption(worker, body, ready):
    cam, event = body.get("camera"), body.get("event")
    if not eligible(body) or not ready or os.getenv("LUNA_BACKFILL") != "1":
        return ""
    try:
        db = connect()

        def lookup():
            return db.execute(
                "SELECT caption FROM history WHERE event=? AND camera=?", (event, cam)
            ).fetchone()

        if lookup() is None:
            # The retro worker is serial. Look ahead within Protect's own batch
            # so one Codex request can cover several independent detections.
            rows = [
                (
                    event,
                    cam,
                    body.get("start") or body.get("keyMoment"),
                    thumbnail(ready[0][1]),
                )
            ]

            async def preview(b):
                if not eligible(b):
                    return
                if db.execute(
                    "SELECT 1 FROM history WHERE event=?", (b["event"],)
                ).fetchone():
                    return
                entries = [b] if b.get("ramType") == "image" else b.get("images") or []
                for entry in entries:
                    if isinstance(entry, dict) and (
                        url := worker._retro_image_url(entry)
                    ):
                        data = await worker._fetch_thumbnail(url)
                        if data:
                            rows.append(
                                (
                                    b["event"],
                                    b["camera"],
                                    b.get("start") or b.get("keyMoment"),
                                    thumbnail(data),
                                )
                            )
                            return

            queue = list(worker._queue._queue) + list(worker._retro_queue._queue)
            unique = {event}
            candidates = []
            for job in queue:
                if (
                    job.operation in ("describeImage", "indexImages")
                    and eligible(job.payload)
                    and job.payload["event"] not in unique
                ):
                    candidates.append(job.payload)
                    unique.add(job.payload["event"])
                    if len(candidates) == 11:
                        break
            for pos in range(0, len(candidates), 3):
                await asyncio.gather(
                    *(preview(b) for b in candidates[pos : pos + 3]),
                    return_exceptions=True,
                )
            with db:
                db.executemany(
                    "INSERT OR IGNORE INTO history(event,camera,start_ms,jpeg) VALUES (?,?,?,?)",
                    rows,
                )
        # No internet or Mac dependency for live events. Keep a durable
        # local queue for missed history, and never block CLIP indefinitely.
        deadline = time.monotonic() + 70
        while (row := lookup()) and row[0] is None and time.monotonic() < deadline:
            if (
                not Path("/tmp/luna-ready").exists()
                or time.time() - Path("/tmp/luna-ready").stat().st_mtime > 100
            ):
                break
            await asyncio.sleep(0.4)
        if row and row[0]:
            return row[0]
    except Exception:
        LOG.exception("Historical caption unavailable, preserving CLIP indexing")
    finally:
        if "db" in locals():
            db.close()
    return ""


def exchange():
    # Run only via the Mac's existing SSH connection. No public listener.
    db = connect()
    while True:
        Path("/tmp/luna-ready").touch()
        rows = [
            r
            for r in db.execute(
                "SELECT rowid,camera,jpeg FROM history WHERE caption IS NULL AND start_ms BETWEEN 1000000000000 AND ? ORDER BY rowid LIMIT 12",
                (IMPORT_END_MS if os.getenv("LUNA_BACKFILL") == "1" else 0,),
            )
            if r[1] in OUTDOOR
        ]
        print(
            json.dumps(
                [[i, cam, base64.b64encode(img).decode()] for i, cam, img in rows]
            ),
            flush=True,
        )
        line = sys.stdin.readline()
        if not line:
            return
        result = json.loads(line)
        if rows:
            assert len(result) == len(rows)
            with db:
                for (i, cam, _), caption in zip(rows, result, strict=True):
                    if (
                        not isinstance(caption, str)
                        or not 1 <= len(caption.strip()) <= 400
                    ):
                        raise ValueError("invalid caption")
                    db.execute(
                        "UPDATE history SET jpeg=NULL,caption=? WHERE rowid=? AND camera=? AND caption IS NULL",
                        (caption.strip(), i, cam),
                    )
            print("saved", flush=True)
        else:
            time.sleep(2)


if __name__ == "__main__":
    exchange()
