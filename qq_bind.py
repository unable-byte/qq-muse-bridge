#!/usr/bin/env python3
"""Open a 10-minute owner-binding window. The first C2C sender in the
window becomes the bound owner (see qq_gateway.handle_event)."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qq_common import DATA_DIR  # noqa: E402

DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "bind_window.txt").write_text(str(time.time()), encoding="utf-8")
print("BIND_WAITING:600 - send the bot any QQ private message within 10 minutes to bind as owner")
