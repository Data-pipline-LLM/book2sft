"""Supervise independent queue consumers inside one service container."""

import logging
import os
import signal
import subprocess
import sys
import time

MODULE = "chunker_worker"
PREFIX = "CHUNKER"
POLL_INTERVAL_SECONDS = 0.5
RESTART_BASE_SECONDS = 0.5
RESTART_MAX_SECONDS = 30.0
STABLE_RUN_SECONDS = 60.0

logger = logging.getLogger(__name__)


def _worker_env(index):
    env = os.environ.copy()
    suffix = "" if index == 0 else "-" + str(index)
    outbox = os.getenv(PREFIX + "_OUTBOX_DB", "/data/outbox.sqlite")
    identity = os.getenv("LLM_RPC_ID_FILE", "/data/llm-rpc-id")
    env[PREFIX + "_OUTBOX_DB"] = (
        outbox if index == 0 else outbox.removesuffix(".sqlite") + suffix + ".sqlite"
    )
    env["LLM_RPC_ID_FILE"] = identity + suffix
    env["LLM_RPC_PORT"] = str(8765 + index)
    return env


def _restart_delay(failures):
    exponent = min(max(0, failures - 1), 10)
    return min(RESTART_MAX_SECONDS, RESTART_BASE_SECONDS * (2**exponent))


def _stop_children(slots):
    children = [slot["child"] for slot in slots if slot["child"] is not None]
    for child in children:
        try:
            if child.poll() is None:
                child.terminate()
        except OSError:
            logger.exception("%s failed to terminate worker cleanly", PREFIX)
    for child in children:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except OSError:
                logger.exception("%s failed to kill worker", PREFIX)
            child.wait()
        except OSError:
            logger.exception("%s failed while waiting for worker", PREFIX)


def main():
    count = int(os.getenv(PREFIX + "_PROCESSES", "1"))
    if not 1 <= count <= 32:
        raise ValueError(PREFIX + "_PROCESSES must be 1..32")
    slots = [
        {
            "index": index,
            "env": _worker_env(index),
            "child": None,
            "started_at": 0.0,
            "failures": 0,
            "restart_at": 0.0,
        }
        for index in range(count)
    ]
    stopping = False

    def request_stop(_signal=None, _frame=None):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    def start(slot, now):
        try:
            slot["child"] = subprocess.Popen(
                [sys.executable, "-m", MODULE + ".worker"], env=slot["env"]
            )
            slot["started_at"] = now
        except OSError:
            slot["child"] = None
            slot["failures"] += 1
            delay = _restart_delay(slot["failures"])
            slot["restart_at"] = now + delay
            logger.exception(
                "%s worker %d failed to start; retrying in %.1fs",
                PREFIX,
                slot["index"],
                delay,
            )

    try:
        now = time.monotonic()
        for slot in slots:
            start(slot, now)
        while not stopping:
            now = time.monotonic()
            for slot in slots:
                child = slot["child"]
                if child is not None:
                    code = child.poll()
                    if code is None:
                        continue
                    uptime = now - slot["started_at"]
                    slot["child"] = None
                    slot["failures"] = (
                        0 if uptime >= STABLE_RUN_SECONDS else slot["failures"] + 1
                    )
                    delay = _restart_delay(slot["failures"])
                    slot["restart_at"] = now + delay
                    logger.error(
                        "%s worker %d exited with code %s after %.1fs; restarting in %.1fs",
                        PREFIX,
                        slot["index"],
                        code,
                        uptime,
                        delay,
                    )
                if slot["child"] is None and now >= slot["restart_at"]:
                    start(slot, now)
            if not stopping:
                time.sleep(POLL_INTERVAL_SECONDS)
    finally:
        _stop_children(slots)


if __name__ == "__main__":
    main()
