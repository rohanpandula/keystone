"""Tower-side route inspection. Emit only the expected path labels and connections."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor


def run(*args):
    return subprocess.check_output(
        ["docker", *args], timeout=5, text=True, stderr=subprocess.DEVNULL
    )


def stream(container, port, name):
    try:
        obj = json.loads(
            run(
                "exec",
                container,
                "curl",
                "-fsS",
                "--max-time",
                "3",
                f"http://127.0.0.1:{port}/api/streams",
            )
        )
        feed = obj[name]
        # Configuration-only producer entries can exist even when the relay is idle.
        active = {
            p["id"]: p["bytes_recv"]
            for p in feed.get("producers") or []
            if "id" in p and isinstance(p.get("bytes_recv"), int)
        }
        from_protect = bool(active) and all(
            p.get("remote_addr", "").startswith("192.0.2.1:7441")
            for p in feed.get("producers") or []
            if p.get("id") in active
        )
        viewers = obj.get("front_homekit", {}).get("consumers") or []
        return (
            active,
            feed.get("consumers") or [],
            time.monotonic(),
            from_protect,
            any(p.get("remote_addr", "").startswith("192.0.2.5:") for p in viewers),
        )
    except (KeyError, ValueError, subprocess.SubprocessError):
        return None


def rate(before, after):
    if not before or not after or not before[0] or before[0].keys() != after[0].keys():
        return None
    elapsed = after[2] - before[2]
    delta = sum(after[0].values()) - sum(before[0].values())
    if elapsed > 0 and delta >= 0:
        return round(delta * 8 / elapsed / 1_000_000, 2)


def routes():
    lines = run("top", "camera-transcoder", "-eo", "pid,args").splitlines()

    def source(path, feed):
        for line in lines:
            if "ffmpeg " in line and (":8554/" + path) in line:
                if (":8554/" + feed) in line and "-c copy" in line:
                    return "M4"
                if "h264_nvenc" in line:
                    return "Tower"
        return None

    targets = [
        ("go2rtc", 1984, "reolink_mini"),
        ("go2rtc-onvif", 8081, "unifi_stream"),
        ("go2rtc-display", 1984, "yard"),
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        before = list(pool.map(lambda args: stream(*args), targets))
        time.sleep(1.2)
        after = list(pool.map(lambda args: stream(*args), targets))
    front, port, nest = after
    return dict(
        mbps=[rate(x, y) for x, y in zip(before, after)],
        inputs=len(front[0]) if front else None,
        readers=len(front[1]) if front else None,
        fromProtect=front[3] if front else None,
        scrypted=front[4] if front else None,
        front=source("unifi_stream", "mini_unifi"),
        nest=source("nest_in", "mini_nest"),
        port=None
        if port is None
        else any(p.get("remote_addr", "").startswith("192.0.2.6:") for p in port[1]),
        displays=None if nest is None else len(nest[1]),
    )


if __name__ == "__main__":
    print(json.dumps(routes()))
