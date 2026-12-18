"""Exercises pilot gates and fallback without any real camera or network."""

import asyncio
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from keystone import recognition_history as rh


async def test():
    origin = "https://192.0.2.1:7444"
    worker = NS(
        faces_active=True,
        lpr_active=True,
        config=NS(lpr=NS(reader="local")),
        media_origin=origin,
        _post_ram_callback=AsyncMock(),
    )
    cam = next(iter(rh.CAMERAS))
    body = dict(
        camera=cam,
        event="example",
        ramType="multipleImages",
        start=rh.CUTOFF - 5000,
        images=[dict(objectType="person")],
    )
    ready = [((None, 3, body["start"], body["images"][0]), b"")]
    job = NS(payload=body, res_url=origin + "/internal/aiprocessors/recognize-anything")
    payload = dict(cameraId=cam, eventId=body["event"])
    with (
        TemporaryDirectory() as path,
        patch.object(rh, "STATE", Path(path)),
        patch.object(
            rh,
            "analyze",
            AsyncMock(return_value=(3, 1, ({"test": 1}, [("test", b"")]))),
        ) as scan,
    ):
        mode = Path(path) / "recognition-mode"

        async def run(event, extra=False):
            body["event"] = payload["eventId"] = event
            post = worker._post_ram_callback
            post.reset_mock()
            await rh.historical_callback(worker, job, ready, payload)
            assert post.await_count == 1
            assert bool(post.await_args.kwargs.get("extra_json_parts")) == extra

        await run("off")
        mode.write_text("sample")
        await run("preview")
        mode.write_text("pilot")
        with patch.dict(body, camera="indoor"), patch.dict(payload, cameraId="indoor"):
            await run("indoor")
        with patch.dict(body, start=rh.CUTOFF + 5):
            await run("future")
        assert scan.await_count == 1
        await run("send", True)
        await run("send")
        await run("next")
        assert scan.await_count == 2
        body["images"][0]["objectType"] = "vehicle"
        scan.side_effect = TimeoutError()
        await run("timedout")
        scan.side_effect = None
        await run("plate", True)
        await run("done")
        assert scan.await_count == 4
        mode.write_text("faces")
        await run("duplicate-plate")
        body["images"][0]["objectType"] = "person"
        await run("same-time")
        ready[0] = ((None, 3, body["start"] + 999, body["images"][0]), b"")
        await run("eligible-face", True)
        await run("already-processed")
        assert scan.await_count == 5
    print("Recognition pilot tests passed")


asyncio.run(test())
