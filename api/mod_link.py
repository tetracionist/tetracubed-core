"""The link to the tetracubed-core mod.

The mod POSTs a report every few seconds and gets back any waiting commands, so
game servers never need an open port or a fixed address.
"""
import hashlib
import hmac
import os
import threading
import time

import requests
from loguru import logger
from pydantic import BaseModel, Field

from worlds import World

MOD_RELEASE = "https://api.github.com/repos/tetracionist/tetracubed-core/releases/latest"
ONLINE_SECONDS = 45     # no report for this long means offline
STOP_WARNING = 30       # countdown shown to players
HAND_BACK_WARNING = 5 * 60  # the same, when a shared world's owner wants it back
HAND_BACK = 45 * 60     # longest a shared world may take to upload


class Event(BaseModel):
    type: str = Field(max_length=32)
    message: str = Field(default="", max_length=1500)


class Report(BaseModel):
    players: list[str] = Field(default=[], max_length=200)
    max_players: int = 0
    idle_seconds: int = 0
    tick_ms: float = 0
    memory_used_mb: int = 0
    memory_max_mb: int = 0
    events: list[Event] = Field(default=[], max_length=200)


_reports: dict[str, tuple[float, Report]] = {}
_commands: dict[str, list[dict]] = {}
_ready_to_stop: dict[str, threading.Event] = {}


def mod_token(world: World) -> str:
    """Derived rather than stored. Bump token_version in worlds.json to revoke."""
    message = f"mod:{world.name}:{world.token_version}".encode()
    signature = hmac.new(os.environ["JWT_SECRET_KEY"].encode(), message, hashlib.sha256)
    return f"{world.name}.{signature.hexdigest()}"


def mod_jar(minecraft_version: str | None) -> str | None:
    """The newest released mod jar for this Minecraft version. None if there isn't
    one: a world should still start without the mod, and a dead link would stop it."""
    try:
        response = requests.get(MOD_RELEASE, timeout=10)
        response.raise_for_status()
        for asset in response.json()["assets"]:
            if asset["name"].endswith(f"+{minecraft_version}.jar"):
                return asset["browser_download_url"]
        logger.warning(f"No tetracubed-core jar for Minecraft {minecraft_version}; starting without it")
    except (requests.RequestException, KeyError) as e:
        logger.warning(f"Couldn't look up the tetracubed-core mod ({type(e).__name__}); starting without it")
    return None


def authenticate(token: str, worlds: dict[str, World]) -> World | None:
    world = worlds.get(token.partition(".")[0])
    if world and hmac.compare_digest(token.encode(), mod_token(world).encode()):
        return world
    return None


def receive(world: World, report: Report) -> list[dict]:
    _reports[world.name] = (time.monotonic(), report)
    if any(event.type == "ready_to_stop" for event in report.events):
        if waiting := _ready_to_stop.get(world.name):
            waiting.set()
    for event in report.events:
        if event.type == "problem":  # the mod never logs these itself
            logger.warning(f"{world.name}: {event.message}")
    # One post per report keeps messages in order. Discord allows 2000 characters.
    if lines := [event.message for event in report.events if event.message and event.type != "problem"]:
        notify(f"**{world.name}**\n{chr(10).join(lines)}"[:2000])
    return _commands.pop(world.name, [])


def current(name: str) -> Report | None:
    received, report = _reports.get(name, (0, None))
    return report if report and time.monotonic() - received < ONLINE_SECONDS else None


def forget(name: str) -> None:
    """A world that no longer exists."""
    for state in (_reports, _commands):
        state.pop(name, None)


def queue(name: str, command: dict) -> None:
    """Sent in reply to the mod's next report."""
    _commands.setdefault(name, []).append(command)


def prepare_stop(name: str, shared: bool = False) -> None:
    """Have the mod warn players and save, and upload the world if it's shared.
    Best effort: a stop never depends on it."""
    if not current(name):
        return
    ready = _ready_to_stop[name] = threading.Event()
    seconds = HAND_BACK_WARNING if shared else STOP_WARNING
    queue(name, {"type": "prepare_stop", "seconds": seconds} | ({"shared": True} if shared else {}))
    if not ready.wait(seconds + 60 + (HAND_BACK if shared else 0)):
        logger.warning(f"{name}: the mod didn't confirm its save; stopping anyway")
    _ready_to_stop.pop(name, None)
    _reports.pop(name, None)


def notify(message: str) -> None:
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        return

    def send():
        try:
            requests.post(
                url, json={"content": message, "allowed_mentions": {"parse": []}}, timeout=10
            ).raise_for_status()
        except requests.RequestException as e:
            # Not the exception text: it contains the webhook URL, which is a secret.
            logger.warning(f"Discord notification failed: {type(e).__name__}")

    threading.Thread(target=send, daemon=True).start()
