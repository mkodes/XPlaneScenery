"""Small networking helpers."""

from __future__ import annotations

import threading


def run_interruptible(fn, cancel: threading.Event | None, poll: float = 0.25):
    """Run a blocking call (e.g. a long HTTP request) so that `cancel` can abandon it immediately."""
    if cancel is None:
        return fn()
    box = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:   # re-raised in the caller's thread
            box["error"] = exc

    th = threading.Thread(target=target, daemon=True)
    th.start()
    while th.is_alive():
        th.join(poll)
        if cancel.is_set() and th.is_alive():
            raise InterruptedError
    if "error" in box:
        raise box["error"]
    return box["value"]
