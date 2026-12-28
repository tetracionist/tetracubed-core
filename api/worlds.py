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
# Worlds added while running, such as from Discord: ones we host, and servers hosted elsewhere.
LINKED_FILE = Path.home() / ".config/tetracubed/linked.json"
MAX_LINKED = 20
BACKUP_HOURS = 24  # how often a server hosted elsewhere is backed up, unless it's changed
# Worlds from worlds.json that were removed while running. They come back if added again.
REMOVED_FILE = Path.home() / ".config/tetracubed/removed.json"
MAX_HOSTED = 5  # of those, how many may be on AWS: each one costs money while it's on
# Fargate only allows certain pairings of CPU and memory.
SIZES = {
    "small": {"cpu": 1024, "memory": 4096},
    "medium": {"cpu": 2048, "memory": 8192},
    "large": {"cpu": 4096, "memory": 16384},
}
HUB_SIZE = {"cpu": 1024, "memory": 2048}  # the smallest that runs Minecraft comfortably
NAME = r"[a-z][a-z0-9-]{0,19}"
MOD = r"[A-Za-z0-9][A-Za-z0-9_.!+\-]{0,63}(:[A-Za-z0-9_.+\-]{1,64})?"  # a Modrinth project, and optionally a version of it
MAX_MODS = 40


class World(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo should fail, not be ignored

    name: str
    external: bool = False          # hosted elsewhere: reports in, can't be started here
    linked: bool = False            # added while running (see add), not in worlds.json
    address_env: str | None = None  # external only: variable holding its address, kept out of this public file
    shares: str | None = None       # runs this external world here when it isn't open at home
    hub: bool = False               # the small world players join first, to choose another from its menu
    s3_prefix: str = ""             # defaults to /worlds/<name>/
    hostname: str | None = None     # No-IP hostname
    cpu: int | None = None
    memory: int | None = None
    minecraft_version: str | None = None
    seed: str | None = None         # only used when the world is first created
    max_players: int | None = None
    motd: str | None = None
    difficulty: str | None = None
    startup_commands: list[str] | None = None
    modrinth_projects: list[str] | None = None
    mods: list[str] = []            # extra .jar URLs; tetracubed-core is added automatically
    pause_minutes: int = 15         # pause when empty this long; 0 turns it off
    keep_paused_days: int = 7       # then stop fully, which deletes its storage; 0 = never
    auto_stop_minutes: int | None = None  # stop when empty this long; needs the mod
    # Back up this often, if anyone has played. 0 = off. A server hosted elsewhere
    # that doesn't say gets BACKUP_HOURS: its world is saved nowhere else.
    backup_hours: int | None = None
    backup_max_gb: int = 20
    backup_upload_mbps: int = 10          # keeps an upload from lagging players
    token_version: int = 1          # bump to revoke the mod's token

    @property
    def stack_name(self) -> str:
        return f"world-{self.name}"


def load_worlds(path: Path | None = None, removed: bool = False) -> dict[str, World]:
    """Every world. Ones from worlds.json that were removed while running are left
    out, unless `removed` asks for them."""
    path = path or WORLDS_FILE
    worlds, prefixes, hostnames = {}, {}, {}
    hidden = set() if removed else set(_read(REMOVED_FILE))
    for name, settings in json.loads(path.read_text()).items():
        if name in hidden:
            continue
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
            worlds[name] = _added(name, settings)
    for name, changed in _changes().items():
        for setting, value in changed.items():
            if name in worlds and setting in CHANGEABLE:
                setattr(worlds[name], setting, value)
    for world in worlds.values():
        if world.external and world.backup_hours is None:
            world.backup_hours = BACKUP_HOURS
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


def _added(name: str, settings: dict) -> World:
    hosted = settings.get("hosted", False)
    kept = {key: value for key, value in settings.items() if key != "hosted"}
    if not hosted:
        kept.setdefault("backup_hours", BACKUP_HOURS)
    return World(name=name, external=not hosted, linked=True, s3_prefix=f"/worlds/{name}/", **kept)


def add(worlds: dict[str, World], name: str, hosted: bool = False, size: str | None = None,
        minecraft_version: str | None = None, shares: str | None = None,
        seed: str | None = None, mods: list[str] | None = None, hub: bool = False) -> World:
    """Add a world while running: one we host on AWS, or a server hosted elsewhere
    whose mod can then connect. Kept across restarts and deploys. One on AWS can
    be given a server hosted elsewhere to share: it then runs that server's world
    whenever the server itself is off."""
    if not re.fullmatch(NAME, name):
        raise ValueError("A name is up to 20 lowercase letters, numbers and dashes, starting with a letter")
    if name in worlds:
        raise ValueError(f"There's already a world called {name}")
    if hub:
        hosted = True
        if shares or seed or mods:
            raise ValueError("The hub is a small world of its own on AWS")
        if taken := next((world.name for world in worlds.values() if world.hub), None):
            raise ValueError(f"{taken} is already the hub")
        size = "hub"
    if shares:
        if not hosted:
            raise ValueError("Only a world on AWS can run another server's world")
        if shares not in worlds or not worlds[shares].external:
            raise ValueError(f"{shares} isn't a server hosted elsewhere")
        if taken := next((world.name for world in worlds.values() if world.shares == shares), None):
            raise ValueError(f"{taken} already runs {shares}'s world on AWS")
    removed = _read(REMOVED_FILE)
    if name in removed:
        # One from worlds.json that was removed: put it back exactly as it was.
        del removed[name]
        _write(REMOVED_FILE, removed)
        worlds[name] = load_worlds(removed=True)[name]
        return worlds[name]
    added = _read(LINKED_FILE)
    if len(added) >= MAX_LINKED:
        raise ValueError(f"{MAX_LINKED} worlds have been added already. Remove one first")
    # A random version, so adding the same name again gives its mod a new token.
    settings: dict = {"token_version": secrets.randbelow(2**62) + 2}
    if hosted:
        if sum(1 for other in added.values() if other.get("hosted")) >= MAX_HOSTED:
            raise ValueError(f"{MAX_HOSTED} worlds on AWS have been added already. Remove one first")
        if size not in SIZES and not hub:
            raise ValueError(f"Choose a size: {', '.join(SIZES)}")
        if minecraft_version and not re.fullmatch(r"[0-9][0-9a-z.\-]{0,19}", minecraft_version):
            raise ValueError("That doesn't look like a Minecraft version, such as 26.2")
        settings |= {"hosted": True, **(HUB_SIZE if hub else SIZES[size])}
        if hub:
            # An empty flat world with nothing in it but the menu, so it needs very little.
            settings |= {"hub": True, "modrinth_projects": [], "startup_commands": []}
        if minecraft_version:
            settings["minecraft_version"] = minecraft_version
        if shares:
            settings["shares"] = shares
        if seed:
            if shares:
                raise ValueError(f"{shares}'s world already exists, so it can't be given a seed")
            if not re.fullmatch(r"[^\x00-\x1f]{1,64}", seed):
                raise ValueError("A seed is up to 64 characters")
            settings["seed"] = seed
        if mods is not None:
            # Its own mods, which may be none at all. Left unsaid, a new world gets the
            # default world's mods and startup game rules from ESC.
            if shares:
                raise ValueError(f"It gets its mods from {shares}")
            if len(mods) > MAX_MODS or not all(re.fullmatch(MOD, mod) for mod in mods):
                raise ValueError(f"Mods are named as Modrinth does, such as lithium or lithium:mc1.21-0.13.0, up to {MAX_MODS}")
            settings |= {"modrinth_projects": list(dict.fromkeys(mods)), "startup_commands": []}
    added[name] = settings
    _write(LINKED_FILE, added)
    worlds[name] = _added(name, settings)
    return worlds[name]


def remove(worlds: dict[str, World], name: str) -> None:
    """Take a world off the list. Its mod's token stops working at once. What it saved
    to S3 is kept, so adding the same name again brings it back."""
    if name not in worlds:
        raise ValueError(f"There's no world called {name}")
    if name == DEFAULT_WORLD:
        raise ValueError(f"{name} is the main world, which everything defaults to, so it can't be removed")
    sharing = [world.name for world in worlds.values() if world.shares == name]
    if sharing:
        raise ValueError(f"{sharing[0]} runs this world on AWS. Remove that one first")
    if not worlds[name].linked:
        # It's in worlds.json, which can't be edited from here, so remember to leave it out.
        removed = _read(REMOVED_FILE)
        removed[name] = {}
        _write(REMOVED_FILE, removed)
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
