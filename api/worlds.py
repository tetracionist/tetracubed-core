"""The list of worlds, read from worlds.json.

Anything a world leaves out falls back to an environment variable and then to
the shared Pulumi ESC config (see config/config.py).
"""
import json
import os
import re
import secrets
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULT_WORLD = os.getenv("DEFAULT_WORLD", "tetracubed")
WORLDS_FILE = Path(__file__).parent / "worlds.json"
# Settings changed while running, such as from Discord. They win over worlds.json,
# and live outside the app folder, which every deploy overwrites.
CHANGES_FILE = Path.home() / ".config/tetracubed/changes.json"
# setting -> (smallest, largest, whether it's for worlds we host or servers hosted elsewhere)
CHANGEABLE = {
    "pause_minutes": (0, 24 * 60, "hosted"),   # 0 = never
    "keep_paused_days": (0, 365, "hosted"),    # 0 = forever
    "backup_hours": (0, 7 * 24, "external"),   # 0 = off
}
# Servers hosted elsewhere that were linked while running, such as from Discord.
LINKED_FILE = Path.home() / ".config/tetracubed/linked.json"
MAX_LINKED = 20
NAME = r"[a-z][a-z0-9-]{0,19}"


class World(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo should fail, not be ignored

    name: str
    external: bool = False          # hosted elsewhere: reports in, can't be started here
    linked: bool = False            # added while running (see link), not in worlds.json
    address_env: str | None = None  # external only: variable holding its address, kept out of this public file
    shares: str | None = None       # runs this external world here when it isn't open at home
    s3_prefix: str = ""             # defaults to /worlds/<name>/
    hostname: str | None = None     # No-IP hostname
    cpu: int | None = None
    memory: int | None = None
    minecraft_version: str | None = None
    max_players: int | None = None
    motd: str | None = None
    difficulty: str | None = None
    startup_commands: list[str] | None = None
    modrinth_projects: list[str] | None = None
    mods: list[str] = []            # extra .jar URLs; tetracubed-core is added automatically
    pause_minutes: int = 15         # pause when empty this long; 0 turns it off
    keep_paused_days: int = 7       # then stop fully, which deletes its storage; 0 = never
    auto_stop_minutes: int | None = None  # stop when empty this long; needs the mod
    backup_hours: int | None = None       # back up this often, if anyone has played
    backup_max_gb: int = 20
    backup_upload_mbps: int = 10          # keeps an upload from lagging players
    token_version: int = 1          # bump to revoke the mod's token

    @property
    def stack_name(self) -> str:
        return f"world-{self.name}"


def load_worlds(path: Path = WORLDS_FILE) -> dict[str, World]:
    worlds, prefixes, hostnames = {}, {}, {}
    for name, settings in json.loads(path.read_text()).items():
        if not re.fullmatch(NAME, name):
            raise ValueError(f"Invalid world name: {name!r}")
        world = World(name=name, **settings)
        world.s3_prefix = "/" + (world.s3_prefix or f"worlds/{name}").strip("/")
        if not world.s3_prefix.endswith("/"):
            world.s3_prefix += "/"

        # Two worlds sharing a folder would overwrite each other's saves.
        for seen, value in ((prefixes, world.s3_prefix), (hostnames, world.hostname)):
            if value and value in seen:
                raise ValueError(f"{name} and {seen[value]} both use {value}")
            seen[value] = name
        worlds[name] = world
    for name, settings in _read(LINKED_FILE).items():
        if name not in worlds:  # worlds.json wins if it has since gained that name
            worlds[name] = World(name=name, external=True, linked=True, s3_prefix=f"/worlds/{name}/", **settings)
    for name, changed in _changes().items():
        for setting, value in changed.items():
            if name in worlds and setting in CHANGEABLE:
                setattr(worlds[name], setting, value)
    for world in worlds.values():
        if world.shares and not (world.shares in worlds and worlds[world.shares].external):
            raise ValueError(f"{world.name} can only share an external world")
    return worlds


def _read(file: Path) -> dict[str, dict]:
    try:
        return json.loads(file.read_text())
    except (OSError, ValueError):
        return {}


def _write(file: Path, contents: dict) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(contents, indent=2))


def _changes() -> dict[str, dict]:
    return _read(CHANGES_FILE)


def link(worlds: dict[str, World], name: str) -> World:
    """Add a server hosted elsewhere, so its mod can connect. Kept across restarts and deploys."""
    if not re.fullmatch(NAME, name):
        raise ValueError("A name is up to 20 lowercase letters, numbers and dashes, starting with a letter")
    if name in worlds:
        raise ValueError(f"There's already a world called {name}")
    linked = _read(LINKED_FILE)
    if len(linked) >= MAX_LINKED:
        raise ValueError(f"{MAX_LINKED} servers are linked already. Unlink one first")
    # A random version, so linking the same name again gives a new token.
    linked[name] = {"token_version": secrets.randbelow(2**62) + 2}
    _write(LINKED_FILE, linked)
    worlds[name] = World(name=name, external=True, linked=True, s3_prefix=f"/worlds/{name}/", **linked[name])
    return worlds[name]


def unlink(worlds: dict[str, World], name: str) -> None:
    """Forget a linked server. Its token stops working at once. Its backups are kept."""
    if name not in worlds or not worlds[name].linked:
        raise ValueError(f"{name} wasn't linked this way, so it can't be unlinked")
    if any(world.shares == name for world in worlds.values()):
        raise ValueError(f"{name} is shared with a world on ECS")
    for file in (LINKED_FILE, CHANGES_FILE):
        contents = _read(file)
        if contents.pop(name, None) is not None:
            _write(file, contents)
    del worlds[name]


def change(world: World, setting: str, value) -> None:
    """Change a setting now, and keep it across restarts and deploys."""
    if setting not in CHANGEABLE:
        raise ValueError(f"{setting} can't be changed while running")
    smallest, largest, kind = CHANGEABLE[setting]
    if (kind == "external") != world.external:
        raise ValueError(f"{setting} doesn't apply to {world.name}")
    if isinstance(value, bool) or not isinstance(value, int) or not smallest <= value <= largest:
        raise ValueError(f"{setting} must be a whole number from {smallest} to {largest}")
    changes = _changes()
    changes.setdefault(world.name, {})[setting] = value
    _write(CHANGES_FILE, changes)
    setattr(world, setting, value)
