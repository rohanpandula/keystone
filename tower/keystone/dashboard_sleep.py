"""Run inside the existing logger. Never return images, credentials, notes or child IDs."""

import json
import time
from datetime import datetime
from urllib.parse import urlencode

import sleep_logger as s


def ms(value):
    return int(value * 1000) if value else None


def state():
    current = s.validated_state(json.loads(s.STATE.read_bytes()))
    source = current.get("source", "home")
    automatic = s.auto_enabled() and not s.DRY_RUN
    signal, deadline = "unknown", None
    if automatic:
        try:
            signal, deadline = s.travel_signal()
        except Exception:
            pass
    availability = {}
    for key, profile in s.sources().items():
        try:
            availability[key] = s.usable(profile[0])
        except Exception:
            availability[key] = None
    try:
        status, start, end = s.timer()
    except Exception:
        status, start, end = "unavailable", None, None
    latest = {}
    files = sorted((s.DATA / "observations").glob("*.jsonl"))
    for path in reversed(files[-2:]):
        for line in reversed(path.read_bytes().splitlines()[-2:]):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("source", "home") == source and row["timestamp"] >= current.get(
                "switched_at", 0
            ):
                latest = row
                break
        if latest:
            break
    label = latest.get("label")
    return dict(
        source=source,
        automatic=automatic,
        hold_home=current.get("hold_home", False),
        travel_signal=signal,
        home_after=ms(deadline),
        delay_minutes=s.HOME_DELAY // 60,
        availability=availability,
        status=status,
        start=ms(start),
        end=ms(end),
        observed=ms(latest.get("timestamp")),
        label=label if label in ("asleep", "awake", "empty") else "unsure",
        owned=current["owned"],
        tracking=bool(current["start"]),
        pending=len(current["pending"]),
        reviews=len(current["reviews"]),
        streak=current["run"],
        required=s.ASLEEP_CHECKS,
        interval=s.INTERVAL,
        switching=s.SWITCH.exists(),
        live=not s.DRY_RUN,
        updated=ms(time.time()),
    )


def history():
    now = time.time()
    query = urlencode({"start": s.iso(now - 71 * 3600), "end": s.iso(now)})
    rows = json.loads(s.ha(f"/api/calendars/{s.SLEEP_CALENDAR}?{query}"))
    spans = set()
    for row in rows:
        if row.get("kind") != "sleep" and not (row.get("summary") or "").startswith(
            ("💤", "Sleep (")
        ):
            continue
        a, b = (
            datetime.fromisoformat(row[k]["dateTime"]).timestamp()
            for k in ("start", "end")
        )
        if a < b <= now and b >= now - 48 * 3600:
            spans.add((ms(a), ms(b)))
    return {"sleeps": sorted(spans, reverse=True)}


def get(opts):
    if opts.get("action") == "switch":
        return dict(result=s.request_source(opts["target"], opts["from"]))
    if opts.get("action") == "history":
        return history()
    return state()


if __name__ == "__main__":
    print(json.dumps(get(globals().get("OPTIONS", {}))))
