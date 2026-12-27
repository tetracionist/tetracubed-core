"""The link to the tetracubed-core mod.

The mod POSTs a report every few seconds and gets back any waiting commands, so
game servers never need an open port or a fixed address.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from loguru import logger
from pydantic import BaseModel, Field

import mods as server_mods
import updates
from worlds import World

MOD_RELEASE = "https://api.github.com/repos/tetracionist/tetracubed-core/releases/latest"
ONLINE_SECONDS = 45     # no report for this long means offline
PRIVATE = {"problem", "result", "stopped", "updated"}  # events that aren't news for Discord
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
    mod_version: str = Field(default="", max_length=32)  # sent from 0.5.0, which also reports clean stops
    modules: list[str] = Field(default=[], max_length=20)  # what's switched on in the mod's settings, from 0.5.0
    events: list[Event] = Field(default=[], max_length=200)
    mods: list[server_mods.Mod] | None = Field(default=None, max_length=500)  # sent once per server start, from 0.5.2


class NotConnected(Exception):
    pass


@dataclass
class Health:
    """What the reports say about how a server is doing."""
    slow_since: float | None = None
    slow_told: bool = False
    full_since: float | None = None
    full_told: bool = False
    stopped: bool = False   # its last report said it was shutting down
    reports_stops: bool = False


LAG_MS = 50             # a tick should take under this: Minecraft runs 20 a second
MEMORY_FULL = 0.95
TROUBLE_AFTER = 3 * 60  # only say so once it has lasted this long

SEEN_FILE = Path.home() / ".config/tetracubed/seen.json"  # world -> when its mod first and last connected
REFUSED_EVERY = 10 * 60

_seen_cache: dict[str, dict] = {}
_refused: dict[str, float] = {}
_reports: dict[str, tuple[float, Report]] = {}
_health: dict[str, Health] = {}
_allowed: dict[str, dict[str, bool]] = {}  # world -> the modules its mod last said were on
_asked: dict[str, tuple[threading.Event, list[str]]] = {}  # questions waiting for the mod's answer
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


def _remember(name: str) -> None:
    """Keep when this server's mod first and last connected, so it's known while it's off."""
    now = time.time()
    seen = _read_seen()
    known = seen.get(name)
    if known and now - known["last"] < 60:
        return  # often enough
    if not known:
        logger.info(f"🔗 {name}'s mod connected for the first time")
    seen[name] = {"first": known["first"] if known else now, "last": now}
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen))
    _seen_cache.update(seen)


def _read_seen() -> dict:
    if not _seen_cache:
        try:
            _seen_cache.update(json.loads(SEEN_FILE.read_text()))
        except (OSError, ValueError):
            pass
    return _seen_cache


def connected(name: str) -> dict | None:
    """{"first": ..., "last": ...} as Unix times, or None if its mod has never connected."""
    return _read_seen().get(name)


def refused(token: str, worlds: dict[str, World]) -> None:
    """A mod sent a code that isn't valid. Worth knowing, as neither side sees it otherwise,
    but anyone can send these, so say it rarely and never repeat what was sent."""
    name = token.partition(".")[0]
    who = f"as {name}" if name in worlds else "with an unknown code"
    now = time.monotonic()
    if now - _refused.get(who, -REFUSED_EVERY) >= REFUSED_EVERY:
        _refused[who] = now
        hint = ". Its code is out of date: send its owner a new one" if name in worlds else ""
        logger.warning(f"A mod tried to connect {who} and was refused{hint}")


def receive(world: World, report: Report) -> list[dict]:
    _reports[world.name] = (time.monotonic(), report)
    _remember(world.name)
    if any(event.type == "ready_to_stop" for event in report.events):
        if waiting := _ready_to_stop.get(world.name):
            waiting.set()
    for event in report.events:
        if event.type == "problem":  # the mod never logs these itself
            logger.warning(f"{world.name}: {event.message}")
        elif event.type == "result":
            asked, _, answer = event.message.partition("\n")
            if asked in _asked:
                _asked[asked][1].append(answer)
                _asked[asked][0].set()
    if report.mods is not None:
        server_mods.reported(world.name, report.mods)
    _check_health(world.name, report, time.monotonic())
    for event in report.events:
        if event.type == "updated":
            updates.downloaded(world.name, event.message)
    if report.mod_version and world.external:  # worlds hosted here fetch the newest mod at every start
        if update := updates.check(world.name, report.mod_version, "updates" in report.modules):
            queue(world.name, update)
    # One post per report keeps messages in order. Discord allows 2000 characters.
    if lines := [event.message for event in report.events if event.message and event.type not in PRIVATE]:
        notify(f"**{world.name}**\n{chr(10).join(lines)}"[:2000])
    return _commands.pop(world.name, [])


def _check_health(name: str, report: Report, now: float) -> None:
    """Warn in the log when a server has been struggling for a while, once each time."""
    health = _health.setdefault(name, Health())
    health.stopped = any(event.type == "stopped" for event in report.events)
    health.reports_stops = bool(report.mod_version)
    if report.modules:  # every report from 0.5.0 on. Remembered after it goes offline, as a restore is asked for then
        _allowed[name] = {module: True for module in report.modules}

    # Tick time is only meaningful while someone is on: an empty server stops ticking.
    if report.players and report.tick_ms > LAG_MS:
        health.slow_since = health.slow_since or now
        if not health.slow_told and now - health.slow_since >= TROUBLE_AFTER:
            health.slow_told = True
            logger.warning(
                f"🐌 {name} is lagging: {report.tick_ms:.0f} ms a tick with {len(report.players)} playing "
                f"(smooth is under {LAG_MS}). Memory: {report.memory_used_mb} of {report.memory_max_mb} MB")
    else:
        if health.slow_told:
            logger.info(f"{name} is running smoothly again")
        health.slow_since, health.slow_told = None, False

    full = report.memory_max_mb and report.memory_used_mb / report.memory_max_mb
    if full >= MEMORY_FULL:
        health.full_since = health.full_since or now
        if not health.full_told and now - health.full_since >= TROUBLE_AFTER:
            health.full_told = True
            logger.warning(f"🧠 {name} is nearly out of memory: {report.memory_used_mb} of {report.memory_max_mb} MB")
    elif full < MEMORY_FULL - 0.1:
        health.full_since, health.full_told = None, False


def went_quiet(name: str) -> bool:
    """It stopped reporting without saying it was shutting down: a crash, or a lost
    connection. Only known for mods new enough to report a clean stop."""
    health = _health.get(name)
    return bool(health and health.reports_stops and not health.stopped)


def allows(name: str, module: str) -> bool | None:
    """Whether that server's owner has switched a module on. None if we haven't heard."""
    return _allowed[name].get(module, False) if name in _allowed else None


def ask(name: str, command: str, timeout: float = 20, module: str = "commands") -> str:
    """Have the mod run a server command, and return what the server said.
    `module` is what that server's owner must have switched on for it."""
    if not current(name):
        raise NotConnected(f"{name} isn't online with its mod connected")
    if allows(name, module) is False:
        raise NotConnected(f"{name}'s owner hasn't turned this on. It's \"{module}\" in the mod's settings")
    asked = secrets.token_hex(8)
    done, answer = _asked[asked] = (threading.Event(), [])
    queue(name, {"type": "run", "id": asked, "command": command})  # sent with its next report
    try:
        if not done.wait(timeout):
            raise TimeoutError(f"{name} didn't answer. Its mod may be older than 0.5.0")
        return answer[0]
    finally:
        del _asked[asked]


def current(name: str) -> Report | None:
    received, report = _reports.get(name, (0, None))
    return report if report and time.monotonic() - received < ONLINE_SECONDS else None


def forget(name: str) -> None:
    """A world that no longer exists."""
    seen = _read_seen()
    if seen.pop(name, None):
        SEEN_FILE.write_text(json.dumps(seen))
    for state in (_reports, _commands, _health, _allowed):
        state.pop(name, None)
    server_mods.forget(name)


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
