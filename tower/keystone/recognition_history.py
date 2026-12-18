"""Local historical recognition on genuine Protect indexImages requests.

No independent event writes, no names and no cloud path. Restore the usual
search callback whenever this optional addition cannot be run.
"""

import asyncio
import logging
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from .lpr import build_lpr_inference_payload
from .native_face import build_face_inference_payload, deduplicate_event_faces

STATE = Path("/data/state")
CAMERAS = {"000000000000000000000002": "door", "000000000000000000000001": "crop"}
CUTOFF = 1750000000000
LOG = logging.getLogger("keystone.history_local")


def selection(body, ready):
    if body.get("ramType") != "multipleImages" or body.get("camera") not in CAMERAS:
        return
    start = body.get("start")
    if not body.get("event") or type(start) is not int or not 10**12 <= start <= CUTOFF:
        return
    types = {str(e.get("objectType", "")).lower() for e in body.get("images", [])}
    for (_, tracker, ms, entry), _ in ready:
        obj = str(entry.get("objectType", "")).lower()
        if obj not in ("vehicle", "person") or not start <= ms <= min(
            CUTOFF - 1200, start + 300000
        ):
            continue
        if obj == "person" and "face" not in types:
            yield "face", ms
        if obj == "vehicle" and "licenseplate" not in types:
            yield "plate", ms


def database():
    db = sqlite3.connect(STATE / "recognition-pilot.sqlite3", timeout=1)
    db.execute("""CREATE TABLE IF NOT EXISTS samples (
        event TEXT PRIMARY KEY, camera TEXT, ms INTEGER, kind TEXT,
        status TEXT, frames INTEGER DEFAULT 0, detected INTEGER DEFAULT 0,
        created INTEGER DEFAULT (unixepoch()))""")
    return db


def reserve(db, body, ready, mode):
    # The queue is serial. Reserve before fetching so reconnects never resend.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (
            db.execute(
                "SELECT count(*) FROM samples WHERE status IN ('http401','http403')"
            ).fetchone()[0]
            >= 2
        ):
            return
        # Avoid duplicating results if the controller resubmits with a new request UUID.
        for kind, ms in selection(body, ready):
            if db.execute(
                "SELECT 1 FROM samples WHERE camera=? AND ms=? AND kind=? AND status IN ('accepted','sending','unconfirmed')",
                (CAMERAS[body["camera"]], ms, kind),
            ).fetchone():
                continue
            n, sent = db.execute(
                """SELECT count(*),sum(status IN
                ('sending','accepted','unconfirmed')) FROM samples WHERE kind=?""",
                (kind,),
            ).fetchone()
            if mode == "faces":
                if kind == "plate" and sent:
                    continue
                if db.execute(
                    "SELECT count(*) FROM samples WHERE status='unconfirmed' AND kind=?",
                    (kind,),
                ).fetchone()[0]:
                    continue
            elif sent or n >= (2 if mode == "sample" else 30 if kind == "face" else 15):
                continue
            res = db.execute(
                "INSERT OR IGNORE INTO samples(event,camera,ms,kind,status) VALUES(?,?,?,?,?)",
                (body["event"], CAMERAS[body["camera"]], ms, kind, "reserved"),
            )
            if res.rowcount:
                return kind, ms


async def extract(worker, body, ms):
    from .worker import _VIDEO_EXPORT_PATH, _EndOfClipFrame

    cam = body["camera"]
    start = max(ms - 600, body["start"])
    end = min(ms + 1200, CUTOFF)
    params = urlencode(dict(camera=cam, start=start, end=end, channel=0, format="mp4"))
    clip = await worker._fetch_bytes(
        worker.media_origin + _VIDEO_EXPORT_PATH + "?" + params
    )
    frames = []
    for ts in (ms - 400, ms, ms + 450):
        if ts < start or ts >= end:
            continue
        data = await worker._extract_frame(clip, (ts - start) / 1000, max_side=2560)
        if not isinstance(data, _EndOfClipFrame):
            frames.append((ts, data, []))
    return frames


async def analyze(worker, body, kind, ms):
    cam, event = body["camera"], body["event"]
    frames = await extract(worker, body, ms)
    if not frames:
        return 0, 0, None
    if kind == "face":
        result = await worker.faces.analyze_frames(
            frames, rotations=worker._camera_face_scan_rotations(cam)
        )
        tracks = deduplicate_event_faces(result.faces)
        part = (
            build_face_inference_payload(cam, event, tracks, infer_ms=result.elapsed_ms)
            if tracks
            else None
        )
    else:
        result = await worker.lpr.analyze_frames(frames)
        # A real, high confidence plate only. Never insert guessed text or link
        # to a vehicle without matching original geometry.
        plates = [
            p for p in result.plates if p.confidence >= 0.9 and p.text and p.crop_jpeg
        ]
        part = (
            build_lpr_inference_payload(cam, event, plates, infer_ms=result.infer_ms)
            if len(plates) == 1
            else None
        )
    return result.frames_scanned, result.detections, part


async def historical_callback(worker, job, ready, payload):
    db = part = None
    body = job.payload
    event = body.get("event")

    def update(status, frames=0, detected=0):
        with db:
            db.execute(
                "UPDATE samples SET status=?,frames=?,detected=? WHERE event=?",
                (status, frames, detected, event),
            )

    try:
        mode_file = STATE / "recognition-mode"
        mode = mode_file.read_text().strip() if mode_file.is_file() else ""
        if (
            mode in ("sample", "pilot", "faces")
            and worker.faces_active
            and worker.lpr_active
            and worker.config.lpr.reader == "local"
            and worker.media_origin == "https://192.0.2.1:7444"
            and job.res_url.startswith(worker.media_origin + "/internal/aiprocessors/")
            and event == payload.get("eventId")
            and body.get("camera") == payload.get("cameraId")
        ):
            db = database()
            choice = reserve(db, body, ready, mode)
            if choice:
                kind, ms = choice
                try:
                    frames, detected, part = await asyncio.wait_for(
                        analyze(worker, body, kind, ms), 15
                    )
                    send = bool(
                        part
                        and mode in ("pilot", "faces")
                        and mode_file.read_text().strip() == mode
                    )
                    update(
                        "sending" if send else "qualified" if part else "scanned",
                        frames,
                        detected,
                    )
                    if send:
                        extra, images = part
                        try:
                            await worker._post_ram_callback(
                                job.res_url,
                                payload,
                                images=images,
                                extra_json_parts={
                                    "face" if kind == "face" else "lpr": extra
                                },
                            )
                        except Exception:
                            update("unconfirmed", frames, detected)
                            LOG.warning(
                                "Historical %s pilot not confirmed, using regular callback",
                                kind,
                            )
                        else:
                            try:
                                update("accepted", frames, detected)
                            except sqlite3.Error:
                                LOG.warning(
                                    "Historical acknowledgement could not be recorded"
                                )
                            return
                except Exception as exc:
                    code = getattr(exc, "status", 0)
                    update(f"http{code}" if code else type(exc).__name__)
    except Exception as exc:
        LOG.warning("History recognition skipped (%s)", type(exc).__name__)
    finally:
        if db is not None:
            db.close()
    await worker._post_ram_callback(job.res_url, payload)
