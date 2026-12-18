"""Pipe dashboard_metrics.py then this file to the Keystone Python interpreter, as a module."""

import time
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path
import sqlite3
from keystone import live_luna as ll


def test(usage):
    with (
        TemporaryDirectory() as tmp,
        patch.object(ll, "DB", Path(tmp) / "live-usage.sqlite3"),
        patch.dict(usage.__globals__, {"STATE": Path(tmp)}),
    ):
        cam = next(iter(ll.APPROVED))
        for route, reason, tokens in [
            (
                "luna",
                "ok",
                {"input_tokens": 16073, "cached_input_tokens": 0, "output_tokens": 41},
            ),
            (
                "luna",
                "ok",
                {
                    "input_tokens": 15000,
                    "cached_input_tokens": 10000,
                    "cache_write_input_tokens": 1000,
                    "output_tokens": 45,
                },
            ),
            ("qwen", "offline", None),
            ("gemma", "timeout", None),
        ]:
            ll.record(cam, route, reason, tokens, time.monotonic())
        a = usage()
        assert abs(a["usd"] - 0.0022753) < 1e-10, a["usd"]
        assert (
            a["luna"] == 2
            and a["qwen"] == a["gemma"] == a["missing"] == 1
            and a["metered"] == 2
        )
        assert a["by_camera"][cam]["fallback"] == 2
        with sqlite3.connect(ll.DB) as db:
            db.execute("update calls set ms=1000")
        assert usage()["usd"] == 0
        print("Cost, missing usage, camera attribution and month rollover passed")


test(globals()["live_costs"])
