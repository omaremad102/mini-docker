#!/usr/bin/python3
"""Sleep or use CPU for the approved number of seconds."""

import sys
import time


mode, seconds = sys.argv[1:]
duration = int(seconds)
if mode == "sleep":
    time.sleep(duration)
else:
    deadline = time.monotonic() + duration
    value = 1
    while time.monotonic() < deadline:
        value = (value * 1664525 + 1013904223) % 2**32
