"""Read-only dashboard queries. Run as keystone inside Tower's container."""

import json
import sqlite3
import time
from pathlib import Path

STATE = Path("/data/state")
CAMERAS = {
    "000000000000000000000001": "Front Camera (Cropped)",
    "000000000000000000000002": "Doorbell",
    "000000000000000000000003": "Front Camera",
    "000000000000000000000004": "Side Floodlight",
    "000000000000000000000005": "G6 Instant",
    "000000000000000000000006": "G3 Instant",
}


def read(name):
    return sqlite3.connect(f"file:{STATE}/{name}.sqlite3?mode=ro", uri=True, timeout=2)


def live_costs():
    """Current Pacific month. Price CLI metering as Standard Luna API traffic."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from keystone import live_luna

    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    month = int(
        now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    today = int(
        now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    info = dict(
        month=now.strftime("%B %Y"),
        online=live_luna.online(),
        enabled=any(live_luna.enabled(c) for c in CAMERAS),
        luna=0,
        qwen=0,
        gemma=0,
        failed=0,
        metered=0,
        missing=0,
        input=0,
        cached=0,
        writes=0,
        output=0,
        usd=0,
        today_usd=0,
        by_camera={},
        latest=None,
    )
    if not live_luna.DB.exists():
        return info
    # USD per million. Cached reads and cache writes are included in input.
    # Use integer units of $0.001 / million to avoid rounding tiny charges per event.
    cost = day_cost = 0
    with read("live-usage") as db:
        for ms, cam, route, reason, inp, cached, writes, output in db.execute(
            """
            SELECT ms,camera,route,reason,input,cached,writes,output
            FROM calls WHERE ms>=? ORDER BY ms""",
            (month,),
        ):
            info[route] += 1
            info["latest"] = dict(ms=ms, cam=cam, route=route, reason=reason)
            c = info["by_camera"].setdefault(
                cam, dict(luna=0, fallback=0, failed=0, units=0)
            )
            c[route if route in ("luna", "failed") else "fallback"] += 1
            if inp is None:
                if reason not in ("offline", "cooldown", "busy"):
                    info["missing"] += 1
                continue
            info["metered"] += 1
            for name, val in zip(
                ("input", "cached", "writes", "output"), (inp, cached, writes, output)
            ):
                info[name] += val
            units = (
                100 * (inp - cached - writes)
                + 10 * cached
                + 125 * writes
                + 500 * output
            )
            c["units"] += units
            cost += units
            if ms >= today:
                day_cost += units
    info.update(usd=cost / 1e9, today_usd=day_cost / 1e9)
    return info


def overview():
    now = int(time.time() * 1000)
    hour = 3600000
    cameras = {
        k: dict(name=name, hourly=[0] * 24, latest=None) for k, name in CAMERAS.items()
    }
    out = dict(timestamp=now, cameras=cameras)
    with read("activity") as db:
        # Use stored caption timestamps, never a running counter or the Luna archive.
        for cam, ago, count, latest in db.execute(
            """
            SELECT camera_id, (? - timestamp) / ? AS ago, count(*), max(timestamp)
            FROM activity WHERE timestamp > ? AND timestamp<=? AND kind='caption'
            GROUP BY camera_id,ago""",
            (now, hour, now - 24 * hour, now),
        ):
            if cam in cameras and 0 <= ago < 24:
                c = cameras[cam]
                c["hourly"][23 - ago] = count
                c["latest"] = max(c["latest"] or 0, latest)
    try:
        with read("outdoor-history") as db:
            out["luna"] = dict(
                zip(
                    ("total", "saved", "delivered", "waiting"),
                    db.execute("""
                SELECT count(*),count(caption),coalesce(sum(delivered),0),count(*)-count(caption)
                FROM history""").fetchone(),
                )
            )
            for cam, count in db.execute(
                "SELECT camera,count(caption) FROM history GROUP BY camera"
            ):
                if cam in cameras:
                    cameras[cam]["archive"] = count
    except sqlite3.Error:
        out["luna"] = None
    try:
        with read("recognition-archive") as db:
            out["archive"] = dict(
                zip(
                    ("total", "frames", "faces", "plates", "incomplete"),
                    db.execute("""
                SELECT count(*),coalesce(sum(frames),0),count(*) filter(where faces>0),
                count(*) filter(where plates!=''),count(*) filter(where status!='done') FROM results""").fetchone(),
                )
            )
    except sqlite3.Error:
        out["archive"] = None
    try:
        out["live"] = live_costs()
    except (OSError, ImportError, sqlite3.Error, KeyError):
        out["live"] = None
    return out


def events(opts):
    # Fixed SQL fragments only. User input remains a bound value (including wildcard characters).
    mode = opts.get("source", "activity")
    db_name, sql = {
        "activity": (
            "activity",
            """SELECT camera_id cam, timestamp ms, json_extract(payload,'$.description') caption,
            json_extract(payload,'$.protectCallbackDelivered') delivered, null faces, null plates
            FROM activity WHERE kind='caption'""",
        ),
        "luna": (
            "outdoor-history",
            """SELECT camera cam,start_ms ms,caption,delivered,null faces,null plates
            FROM history WHERE caption IS NOT NULL""",
        ),
        "hits": (
            "recognition-archive",
            """SELECT camera cam,ms,'' caption,null delivered,faces,plates!='' plates
            FROM results WHERE faces>0 OR plates!=''""",
        ),
    }[mode]
    query = f" FROM ({sql}) WHERE 1=1"
    values = []
    if opts.get("camera"):
        query += " AND cam=?"
        values.append(opts["camera"])
    if opts.get("q"):
        query += " AND instr(lower(caption),lower(?))>0"
        values.append(opts["q"])
    if opts.get("type") in ("faces", "plates") and mode == "hits":
        query += " AND " + opts["type"] + ">0"
    with read(db_name) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        total = db.execute("SELECT count(*)" + query, values).fetchone()[0]
        offset = max(0, int(opts.get("offset", 0)))
        rows = db.execute(
            "SELECT *" + query + " ORDER BY ms DESC,cam,caption LIMIT 20 OFFSET ?",
            [*values, offset],
        )
        return dict(total=total, rows=[dict(r) for r in rows])


if __name__ == "__main__":
    options = globals().get("OPTIONS", {})
    print(json.dumps(events(options) if options else overview(), separators=(",", ":")))
