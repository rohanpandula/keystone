"""One-time, resumable Tower-only pass over events whose Protect callbacks have closed.

No write to Protect. Keep only timestamps, counts and high-confidence plate
text for local lookup. Never retain frames, face crops, embeddings or names.
"""

import asyncio
import fcntl
import json
import logging
import os
import sqlite3
import time
import urllib.request

from keystone.history_sample import local_worker
from keystone.recognition_history import (
    CAMERAS,
    CUTOFF,
    STATE,
    extract,
    deduplicate_event_faces,
)

STOP = STATE / "pause-recognition"
ARCHIVE = STATE / "recognition-archive.sqlite3"


def busy():
    with urllib.request.urlopen("http://127.0.0.1:8088/api/status", timeout=4) as r:
        info = json.load(r)
    return not info["control"]["connected"] or info["worker"]["liveQueued"] > 2


async def scan(w, event, cam, ms):
    data = await extract(w, dict(camera=cam, event=event, start=ms), ms + 1300)
    if not data:
        return (0, 0, "", "no-frames")
    faces = await w.faces.analyze_frames(
        data, rotations=w._camera_face_scan_rotations(cam)
    )
    plates = await w.lpr.analyze_frames(data)
    if w.lpr.last_error or not faces.frames_scanned or not plates.frames_scanned:
        raise RuntimeError("local model unavailable")
    reads = {
        p.text for p in plates.plates if p.confidence >= 0.9 and p.text and p.crop_jpeg
    }
    return (
        len(data),
        len(deduplicate_event_faces(faces.faces)),
        " ".join(sorted(reads)),
        "done",
    )


async def run():
    os.umask(0o077)
    os.nice(15)
    logging.disable(logging.CRITICAL)
    lock = (STATE / "recognition.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = sqlite3.connect(ARCHIVE, timeout=4)
    db.execute("""CREATE TABLE IF NOT EXISTS results (
        event TEXT PRIMARY KEY,camera TEXT,ms INTEGER,frames INTEGER,faces INTEGER,
        plates TEXT,status TEXT,updated INTEGER)""")
    source = sqlite3.connect(
        "file:/data/state/outdoor-history.sqlite3?mode=ro", uri=True
    )
    # Only previously completed, eligible outdoor records. Freeze the worklist.
    rows = source.execute(
        """SELECT event,camera,start_ms FROM history
        WHERE camera IN (?,?) AND start_ms BETWEEN 1000000000000 AND ?
        AND caption IS NOT NULL ORDER BY start_ms DESC""",
        (*CAMERAS, CUTOFF - 2100),
    ).fetchall()
    source.close()
    failures = 0
    async with local_worker() as w:
        for event, cam, ms in rows:
            if db.execute(
                "SELECT 1 FROM results WHERE event=? AND status='done'", (event,)
            ).fetchone():
                continue
            if STOP.exists():
                break
            while busy():
                if STOP.exists():
                    return
                await asyncio.sleep(8)
            try:
                outcome = await asyncio.wait_for(scan(w, event, cam, ms), 30)
                failures = 0 if outcome[0] else failures + 1
            except Exception as exc:
                failures += 1
                code = getattr(exc, "status", 0)
                outcome = (0, 0, "", f"http{code}" if code else type(exc).__name__)
                if code in (401, 403):
                    failures = 4
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?)",
                    (event, cam, ms, *outcome, int(time.time())),
                )
            if failures >= 4:
                break
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(run())
