"""Runs provision.py in the background, one operation per world at a time."""
import json
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

import mod_link
from worlds import World


class Busy(Exception):
    pass


@dataclass
class Operation:
    action: str
    done: threading.Event = field(default_factory=threading.Event)
    result: dict = field(default_factory=dict)

    @property
    def error(self) -> str | None:
        return self.result.get("error")


# For the log, which the bot copies to Discord.
DOING = {"start": "starting", "pause": "pausing", "stop": "stopping"}
DONE = {
    "start": "▶️ {} has started",
    "pause": "⏸️ {} is paused, and its world is saved",
    "stop": "⏹️ {} is stopped, and its world is saved",
}

_latest: dict[str, Operation] = {}
_lock = threading.Lock()
_pulumi = threading.Lock()  # one Pulumi job at a time: it's heavy, and the server is small


def latest(name: str) -> Operation | None:
    return _latest.get(name)


def submit(world: World, action: str) -> Operation:
    """Start an operation, or join it if the same one is already running."""
    with _lock:
        current = _latest.get(world.name)
        if current and not current.done.is_set():
            if current.action == action:
                return current
            raise Busy(f"{world.name} is busy: {current.action} in progress")
        operation = _latest[world.name] = Operation(action)
    threading.Thread(target=_run, args=(world, operation), daemon=True).start()
    return operation


def _run(world: World, operation: Operation) -> None:
    logger.info(f"⏳ {world.name} is {DOING[operation.action]}")
    try:
        if operation.action in ("pause", "stop"):
            mod_link.prepare_stop(world.name, shared=bool(world.shares))
        operation.result = provision(operation.action, world.name)
    except Exception as e:
        operation.result = {"error": str(e)}
    finally:
        operation.done.set()
    if operation.error:
        logger.error(f"{world.name}: {operation.action} failed: {operation.error[-800:]}")
    elif operation.action != "start" and "isn't running" in operation.result.get("message", ""):
        logger.info(f"{world.name} was already off, so there was nothing to {operation.action}")
    else:
        logger.info(DONE[operation.action].format(world.name))


def provision(action: str, *args: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        result = Path(tmp) / "result.json"
        script = Path(__file__).with_name("provision.py")
        with _pulumi:
            process = subprocess.run([sys.executable, str(script), action, *args, "--result", str(result)])
        if not result.exists():
            return {"error": f"{action} was interrupted (exit code {process.returncode})"}
        return json.loads(result.read_text())
