"""Supervise independent queue consumers inside one service container."""

import os
import signal
import subprocess
import sys
import time

MODULE = "chunker_worker"
PREFIX = "CHUNKER"


def main():
    count = int(os.getenv(PREFIX + "_PROCESSES", "1"))
    if not 1 <= count <= 32:
        raise ValueError(PREFIX + "_PROCESSES must be 1..32")
    children = []

    def stop(_signal=None, _frame=None):
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for index in range(count):
            env = os.environ.copy()
            suffix = "" if index == 0 else "-" + str(index)
            outbox = os.getenv(PREFIX + "_OUTBOX_DB", "/data/outbox.sqlite")
            identity = os.getenv("LLM_RPC_ID_FILE", "/data/llm-rpc-id")
            env[PREFIX + "_OUTBOX_DB"] = (
                outbox
                if index == 0
                else outbox.removesuffix(".sqlite") + suffix + ".sqlite"
            )
            env["LLM_RPC_ID_FILE"] = identity + suffix
            env["LLM_RPC_PORT"] = str(8765 + index)
            children.append(
                subprocess.Popen([sys.executable, "-m", MODULE + ".worker"], env=env)
            )
        while all(child.poll() is None for child in children):
            time.sleep(0.5)
    finally:
        stop()
    raise SystemExit(1)


if __name__ == "__main__":
    main()
