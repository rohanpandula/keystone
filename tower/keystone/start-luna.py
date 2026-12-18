"""Start the one-time backfill companion in the current Mac login session."""

import os
import plistlib
import subprocess
from pathlib import Path

label = "local.keystone.luna-backfill"
domain = f"gui/{os.getuid()}"
run = Path.home() / "Library/Application Support/Keystone"
run.mkdir(mode=0o700, parents=True, exist_ok=True)
path = run / (label + ".plist")
logs = Path.home() / "Library/Logs"
config = dict(
    Label=label,
    ProgramArguments=[
        "/opt/homebrew/bin/python3",
        str(Path(__file__).with_name("luna.py").resolve()),
    ],
    StandardOutPath=str(logs / "keystone-luna.log"),
    StandardErrorPath=str(logs / "keystone-luna-error.log"),
    RunAtLoad=True,
    KeepAlive=False,
    Umask=0o077,
)
path.write_bytes(plistlib.dumps(config))
subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
