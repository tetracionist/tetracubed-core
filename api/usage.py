"""How long each world we host has been on this month, and roughly what that cost.

Only the server itself is counted. Storage (EFS while paused, S3) is a few cents
a month and isn't included.
"""
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from worlds import World

FILE = Path.home() / ".config/tetracubed/usage.json"  # {"2026-12": {"tetracubed": seconds on}}

# Fargate on Arm in London (eu-west-2), in US dollars an hour. Prices change: check
# https://aws.amazon.com/fargate/pricing/ before relying on the total.
VCPU_HOUR = 0.03725
GB_HOUR = 0.00409
IPV4_HOUR = 0.005
# What a world gets if worlds.json doesn't say (see config/config.py). ESC can
# override these too, which can't be seen from here, so the cost is an estimate.
DEFAULT_CPU, DEFAULT_MEMORY = 4096, 16384

_lock = threading.Lock()


def _read() -> dict:
    try:
        return json.loads(FILE.read_text())
    except (OSError, ValueError):
        return {}


def _month() -> str:
    return f"{datetime.now(timezone.utc):%Y-%m}"


def add(world: World, seconds: float) -> None:
    with _lock:
        usage = _read()
        month = usage.setdefault(_month(), {})
        month[world.name] = month.get(world.name, 0) + seconds
        FILE.parent.mkdir(parents=True, exist_ok=True)
        FILE.write_text(json.dumps(usage))


def hourly_cost(world: World) -> float:
    cpu = world.cpu or int(os.getenv("ECS_TASK_CPU") or DEFAULT_CPU)
    memory = world.memory or int(os.getenv("ECS_TASK_MEMORY") or DEFAULT_MEMORY)
    return cpu / 1024 * VCPU_HOUR + memory / 1024 * GB_HOUR + IPV4_HOUR


def this_month(world: World) -> dict:
    hours = _read().get(_month(), {}).get(world.name, 0) / 3600
    return {"hours": round(hours, 1), "cost": round(hours * hourly_cost(world), 2), "an_hour": round(hourly_cost(world), 3)}
