"""Read-only video sample from the adopted AI Key's indexed outdoor events.

Run inside Keystone on Tower. No callback, face names, plate text or media output.
"""

import asyncio
import collections
import logging
import os
import sqlite3
import sys
from contextlib import asynccontextmanager

from urllib.parse import parse_qs, urlencode, urlsplit
from keystone.config import load_config
from keystone.app import KeystoneRuntime
from keystone.worker import WorkerService
from keystone.tls import load_or_pin_fingerprint, build_client_ssl_context
from keystone.recognition_history import CUTOFF, CAMERAS, STATE, analyze


class SampleWorker(WorkerService):
    """Give the recorder a longer export window for separate read-only tests."""

    async def _fetch_bytes(self, url):
        from keystone.worker import _VIDEO_EXPORT_PATH

        parsed = urlsplit(url)
        if parsed.path != _VIDEO_EXPORT_PATH or not url.startswith(
            self.media_origin + "/"
        ):
            raise ValueError("unexpected media URL")
        q = parse_qs(parsed.query)
        start = int(q["start"][0])
        cam = q["camera"][0]
        if cam not in CAMERAS or not 10**12 <= start < CUTOFF - 2000:
            raise ValueError("not a historical camera event")
        params = urlencode(
            dict(camera=cam, start=start, end=min(start + 15000, CUTOFF), format="mp4")
        )
        return await super()._fetch_bytes(
            self.media_origin + _VIDEO_EXPORT_PATH + "?" + params
        )


@asynccontextmanager
async def local_worker():
    cfg = load_config("/data/config.yaml").resolve_defaults()
    assert cfg.controller.host == "192.0.2.1" and cfg.controller.media_port == 7444
    assert cfg.lpr.reader == "local" and cfg.lpr.enabled and cfg.faces.enabled
    cfg.lpr.auto_download = cfg.faces.auto_download = False
    runtime = KeystoneRuntime(cfg)
    assert runtime.store.adopted
    pin, _ = load_or_pin_fingerprint(
        STATE,
        "control",
        cfg.controller.host,
        cfg.controller.control_port,
        auto_pin=False,
    )
    tls = build_client_ssl_context(STATE / "device.crt", STATE / "device.key")
    worker = SampleWorker(
        cfg,
        runtime.store,
        runtime.vision,
        runtime.embedder,
        runtime.vocab,
        runtime.notifier,
        client_ssl_context=tls,
        media_fingerprint=pin,
        faces=runtime.faces,
        lpr=runtime.lpr,
    )
    await worker.faces.prepare()
    await worker.lpr.prepare()
    await worker.start()
    try:
        yield worker
    finally:
        await worker.stop()
        runtime.history.close()


async def main(n):
    logging.disable(logging.CRITICAL)
    os.nice(10)
    db = sqlite3.connect("file:/data/state/outdoor-history.sqlite3?mode=ro", uri=True)
    async with local_worker() as worker:
        for kind, phrase in [("face", "%person%"), ("plate", "%car %")]:
            if len(sys.argv) > 2 and sys.argv[2] != kind:
                continue
            stats = collections.Counter()
            for event, cam, ms in db.execute(
                """SELECT event,camera,start_ms FROM history
              WHERE camera IN (?,?) AND start_ms BETWEEN 1000000000000 AND ?
              AND (caption LIKE ? OR caption LIKE ?) ORDER BY start_ms DESC LIMIT ? OFFSET ?""",
                (
                    *CAMERAS,
                    CUTOFF - 5000,
                    phrase,
                    "%vehicle%" if kind == "plate" else "%standing%",
                    n,
                    int(sys.argv[3]) if len(sys.argv) > 3 else 0,
                ),
            ):
                try:
                    frames, detected, part = await asyncio.wait_for(
                        analyze(
                            worker,
                            dict(camera=cam, event=event, start=ms),
                            kind,
                            ms + 1300,
                        ),
                        15,
                    )
                except Exception as exc:
                    print(
                        "Sample stopped:",
                        type(exc).__name__,
                        getattr(exc, "status", None),
                        flush=True,
                    )
                    return
                stats.update(
                    events=1,
                    frames=frames,
                    detected=detected,
                    qualified=int(bool(part)),
                )
                if part:
                    break
                await asyncio.sleep(0.4)
            print(kind, dict(stats), flush=True)


if __name__ == "__main__":
    asyncio.run(main(min(15, max(1, int(sys.argv[1])))))
