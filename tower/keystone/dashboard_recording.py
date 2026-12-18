"""Check the existing Protect export and send one silent preview to the local dashboard."""

import asyncio
import base64
import json
import logging
import os
import subprocess
import time
from urllib.parse import urlencode

# A recording check must not allocate another copy of the CUDA models.
os.environ["KEYSTONE_ACCEL_PROVIDER"] = "cpu"
from keystone.history_sample import local_worker  # noqa: E402
from keystone.worker import MediaFetchError, _VIDEO_EXPORT_PATH  # noqa: E402

CAMERA = "000000000000000000000001"


def preview(f=None):
    # Reuse the export. If Protect can't export, sample the shared crop relay,
    # never the physical camera. The relay cannot verify a recording.
    if f is not None:
        f.seek(0)
        source = ["-i", f"/proc/self/fd/{f.fileno()}"]
    else:
        source = [
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "4000000",
            "-i",
            "rtsp://192.0.2.2:8554/unifi_stream",
        ]
    with os.fdopen(os.memfd_create("front-preview"), "w+b") as dest:
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-loglevel",
            "error",
            "-threads",
            "2",
            *source,
            "-map",
            "0:v:0",
            "-map_metadata",
            "-1",
            "-t",
            "12" if f is not None else "6",
            "-an",
            "-vf",
            "fps=8,scale=640:360,setsar=1",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            f"/proc/self/fd/{dest.fileno()}",
        ]
        subprocess.run(
            cmd,
            capture_output=True,
            pass_fds=(f.fileno(), dest.fileno()) if f is not None else (dest.fileno(),),
            timeout=13,
            check=True,
        )
        dest.seek(0)
        body = dest.read(2_000_001)
        if 512 < len(body) <= 2_000_000:
            return base64.b64encode(body).decode("ascii")


async def verify():
    # Give the NVR time to finalize the newest recording.
    async with local_worker() as worker:
        # Protect can return 404 for short intervals near segment boundaries.
        # The second request widens the window around the same recent footage.
        worker._export_retry_delays = (0.0,)
        anchor = int(time.time() - 85) * 1000
        for pad in (0, 9000):
            start = anchor - pad
            params = urlencode(
                dict(camera=CAMERA, start=start, end=anchor + 12000 + pad, format="mp4")
            )
            try:
                body, _ = await asyncio.wait_for(
                    worker._fetch_media(
                        worker.media_origin + _VIDEO_EXPORT_PATH + "?" + params
                    ),
                    timeout=9,
                )
                break
            except TimeoutError:
                continue
            except MediaFetchError as exc:
                if exc.status != 404:
                    raise
        else:
            return dict(state="missing", checked=int(time.time() * 1000))
    with os.fdopen(os.memfd_create("protect-check"), "wb") as f:
        f.write(body)
        f.flush()
        f.seek(0)
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "2",
            "-i",
            f"/proc/self/fd/{f.fileno()}",
            "-t",
            "12",
            "-vf",
            r"select=eq(pict_type\,I),scale=320:180,format=gray",
            "-vsync",
            "0",
            "-f",
            "framemd5",
            "-",
        ]
        result = subprocess.run(
            cmd, capture_output=True, pass_fds=(f.fileno(),), timeout=14, check=True
        )
        try:
            clip = preview(f)
        except (OSError, subprocess.SubprocessError):
            clip = None
    frames = [
        line.split(b",")[-1]
        for line in result.stdout.splitlines()
        if line and not line.startswith(b"#")
    ]
    n = len(frames)
    distinct = len(set(frames))
    state = "unknown"
    if n >= 6 and not result.stderr:
        state = (
            "changing"
            if distinct >= n * 0.75
            else "frozen"
            if distinct == 1
            else "repeating"
        )
    return dict(
        state=state,
        clip=clip,
        widened=bool(pad),
        unique=distinct,
        frames=n,
        sample=start,
        checked=int(time.time() * 1000),
    )


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(asyncio.wait_for(verify(), timeout=32))
    except Exception:
        result = dict(state="unknown", checked=int(time.time() * 1000))
    if not result.get("frames") and not result.get("clip"):
        try:
            started = int(time.time() * 1000)
            clip = preview()
            if clip:
                result.update(clip=clip, relayAt=started)
        except (OSError, subprocess.SubprocessError):
            pass
    print(json.dumps(result))
