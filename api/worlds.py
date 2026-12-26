"""The list of worlds, read from worlds.json.

Anything a world leaves out falls back to an environment variable and then to
the shared Pulumi ESC config (see config/config.py).
"""
import json
import os
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULT_WORLD = os.getenv("DEFAULT_WORLD", "tetracubed")
WORLDS_FILE = Path(__file__).parent / "worlds.json"


class World(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo should fail, not be ignored

    name: str
    external: bool = False          # hosted elsewhere: reports in, can't be started here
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
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,19}", name):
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
    for world in worlds.values():
        if world.shares and not (world.shares in worlds and worlds[world.shares].external):
            raise ValueError(f"{world.name} can only share an external world")
    return worlds
