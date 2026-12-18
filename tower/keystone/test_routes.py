"""Run inside the deployed container. No network or real frames needed."""

import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path
from keystone import live_luna
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from keystone.config import load_config
from keystone.routing import OUTDOOR, RoutedVision, VisionClient, eligible


async def test():
    os.environ["LUNA_LIVE"] = "0"
    vision = RoutedVision(load_config().resolve_defaults().vision)
    outdoor = "000000000000000000000002"
    assert outdoor in OUTDOOR
    local = SimpleNamespace(description="local")
    assert not hasattr(vision, "remote")
    try:
        RoutedVision(replace(vision.config, base_url="https://example.invalid"))
    except ValueError:
        pass
    else:
        raise AssertionError("nonlocal vision URL accepted")
    backup = SimpleNamespace(description="backup")
    frames = [b"synthetic"]
    with patch.object(
        VisionClient, "describe", AsyncMock(return_value=local)
    ) as primary:
        vision.backup.describe = AsyncMock(return_value=backup)
        for cam in (
            None,
            "",
            "unknown",
            "000000000000000000000005",
            "000000000000000000000006",
        ):
            assert await vision.describe(frames, camera_id=cam) is local
            assert not eligible(dict(camera=cam, event="old", start=1700000000000))
        assert eligible(dict(camera=outdoor, event="old", start=1700000000000))
        assert not eligible(dict(camera=outdoor, event="future", start=2000000000000))
        for stamp in (0, None, 1750000001, 1750000000001):
            assert not eligible(
                dict(camera=outdoor, event="000000000000000000000002", start=stamp)
            )
        assert not eligible(
            dict(camera=outdoor, event="old", start=1700000000000, end=1750000000001)
        )
        for cam in OUTDOOR:
            assert await vision.describe(frames, camera_id=cam) is local
        primary.side_effect = ConnectionError
        for cam in [outdoor, "unknown"]:
            assert await vision.describe(frames, camera_id=cam) is backup
        assert vision.backup.config.base_url == vision.config.base_url
        assert vision.backup.config.provider == "ollama"
        primary.side_effect = None
        os.environ["LUNA_LIVE"] = "1"
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(live_luna, "DB", Path(temp) / "test.sqlite3"),
            patch.object(live_luna, "ask", AsyncMock()) as ask,
        ):
            ask.return_value = {
                "caption": {"description": "Blue test object.", "tags": ["blue"]},
                "usage": {
                    "input_tokens": 15000,
                    "cached_input_tokens": 10000,
                    "cache_write_input_tokens": 1000,
                    "output_tokens": 45,
                },
            }
            for cam in [
                None,
                "",
                "unknown",
                "000000000000000000000005",
                "000000000000000000000006",
            ]:
                assert await vision.describe(frames, camera_id=cam) is local
            assert (
                await vision.describe(frames, camera_id=outdoor, summary_only=True)
                is local
            )
            ask.assert_not_called()
            for cam in OUTDOOR:
                result = await vision.describe(
                    frames,
                    camera_id=cam,
                    people=["test-name"],
                    vehicles=["test-plate"],
                    hint="local only",
                )
                ask.assert_awaited_with(cam, frames)
                assert result.description == "Blue test object."
            for failure in (
                {"error": "offline"},
                {"error": "quota"},
                {"error": "timeout"},
                {"error": "busy"},
                {"caption": {"description": ""}},
            ):
                ask.return_value = failure
                assert await vision.describe(frames, camera_id=outdoor) is local
            ask.side_effect = asyncio.TimeoutError
            assert await vision.describe(frames, camera_id=outdoor) is local
            primary.side_effect = ConnectionError
            assert await vision.describe(frames, camera_id=outdoor) is backup
            with sqlite3.connect(live_luna.DB) as db:
                assert dict(
                    db.execute("select route,count(*) from calls group by route")
                ) == {"qwen": 6, "gemma": 1, "luna": 4}
                assert db.execute(
                    "select sum(input),sum(cached),sum(writes),sum(output) from calls"
                ).fetchone() == (60000, 40000, 4000, 180)
    await vision.close()
    print(
        "Outdoor-only Luna, local privacy, CLI failures, token totals, historical cutoff and two fallbacks passed"
    )


asyncio.run(test())
