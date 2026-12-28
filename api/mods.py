"""What mods each server has, as its Tetracubed Core reports them.

Each jar is looked up on Modrinth by its hash. One that Modrinth doesn't have may
exist nowhere but that server, so it's added to the server's backups. The rest can
be downloaded again, so they aren't.
"""

import json
import threading
import time
from pathlib import Path

import requests
from loguru import logger
from pydantic import BaseModel, Field

FILE = Path.home() / ".config/tetracubed/mods.json"
MODRINTH = "https://api.modrinth.com/v2/version_files"
RETRY = 3600  # seconds before asking Modrinth again about a list it couldn't check
OURS = "tetracubed-core"  # released on GitHub, so never needs backing up

_lock = threading.Lock()
_known: dict[str, dict] = {}  # world -> {"mods": [...], "checked": when Modrinth last answered, "tried": when asked}
_loaded = False


class Mod(BaseModel):
    id: str = Field(max_length=64)
    name: str = Field(max_length=100)
    version: str = Field(max_length=64)
    file: str = Field(pattern=r"^[^/\\\x00-\x1f]{1,150}\.jar$")
    sha1: str = Field(pattern=r"^[0-9a-f]{40}$")


def _all() -> dict[str, dict]:
    global _loaded
    if not _loaded:
        try:
            _known.update(json.loads(FILE.read_text()))
        except (OSError, ValueError):
            pass
        _loaded = True
    return _known


def _save() -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(_known))


def reported(world: str, mods: list[Mod]) -> None:
    """The mod sends its list once each time its server starts."""
    with _lock:
        before = {mod["sha1"]: mod for mod in _all().get(world, {}).get("mods", [])}
        listed = []
        for mod in sorted(mods, key=lambda mod: mod.name.lower()):
            entry = mod.model_dump()
            # Keep what Modrinth said about a jar that hasn't changed.
            entry["modrinth"] = before.get(mod.sha1, {}).get("modrinth")
            listed.append(entry)
        unchecked = any(mod["modrinth"] is None for mod in listed)
        _known[world] = {"mods": listed, "tried": 0 if unchecked else time.time()}
        _save()
    check(world)


def check(world: str) -> None:
    """Ask Modrinth about jars it hasn't been asked about yet, without holding anything up."""
    with _lock:
        entry = _all().get(world)
        if not entry or time.time() - entry.get("tried", 0) < RETRY:
            return
        if all(mod["modrinth"] is not None for mod in entry["mods"]):
            return
        entry["tried"] = time.time()
    threading.Thread(target=_look_up, args=(world,), daemon=True).start()


def _look_up(world: str) -> None:
    with _lock:
        hashes = [mod["sha1"] for mod in _known.get(world, {}).get("mods", []) if mod["modrinth"] is None]
    try:
        reply = requests.post(MODRINTH, json={"hashes": hashes, "algorithm": "sha1"}, timeout=20,
                              headers={"User-Agent": "tetracubed-core"})
        reply.raise_for_status()
        found = reply.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"{world}: couldn't ask Modrinth about its mods ({type(e).__name__})")
        return
    with _lock:
        for mod in _known.get(world, {}).get("mods", []):
            if mod["modrinth"] is None and mod["sha1"] in hashes:
                version = found.get(mod["sha1"])
                # False = Modrinth doesn't have it. Otherwise where to download it again.
                mod["modrinth"] = {"project": version["project_id"], "version": version["id"]} if version else False
        _save()
        custom = [mod["name"] for mod in _known.get(world, {}).get("mods", []) if _custom(mod)]
    if custom:
        logger.info(f"{world}: {', '.join(custom)} can't be downloaded anywhere, so backups will keep a copy")


def _custom(mod: dict) -> bool:
    return mod["modrinth"] is False and mod["id"] != OURS


def of(world: str) -> list[dict] | None:
    """Its mods, each with `source`: modrinth, github (ours), custom, or unknown
    while Modrinth hasn't answered. None if its mod has never sent a list."""
    with _lock:
        entry = _all().get(world)
        if not entry:
            return None
        return [
            {"id": mod["id"], "name": mod["name"], "version": mod["version"], "file": mod["file"],
             "source": "github" if mod["id"] == OURS else "unknown" if mod["modrinth"] is None
             else "modrinth" if mod["modrinth"] else "custom"}
            for mod in entry["mods"]
        ]


def count(world: str) -> int | None:
    with _lock:
        entry = _all().get(world)
        return len(entry["mods"]) if entry else None


def to_back_up(world: str) -> list[str]:
    """The jars that exist nowhere else, by file name."""
    check(world)
    with _lock:
        return [mod["file"] for mod in _all().get(world, {}).get("mods", []) if _custom(mod)]


def for_a_twin(world: str) -> tuple[list[str], list[str]]:
    """What a world on AWS needs in order to run this server's world: its mods as
    Modrinth `project:version` pairs, so it gets exactly the same ones, and the
    names of any that Modrinth doesn't have. Ours and Fabric API are left out,
    because every world we host is given those anyway."""
    check(world)
    with _lock:
        found = [mod for mod in _all().get(world, {}).get("mods", []) if mod["id"] not in (OURS, "fabric-api")]
    return (
        [f"{mod['modrinth']['project']}:{mod['modrinth']['version']}" for mod in found if mod["modrinth"]],
        [mod["name"] for mod in found if not mod["modrinth"]],
    )


def unavailable(names: list[str], minecraft: str | None) -> str | None:
    """Why a world can't be given these mods, if Modrinth says so: one it doesn't
    have, or one with no Fabric version for that Minecraft. A mod like that stops
    the server starting, minutes into a start that costs money. If Modrinth can't
    be asked, nothing is assumed and the mods are accepted."""
    for name in names:
        project = name.split(":")[0]
        try:
            params = {"loaders": '["fabric"]'}
            if minecraft:
                params["game_versions"] = json.dumps([minecraft])
            reply = requests.get(f"https://api.modrinth.com/v2/project/{project}/version", params=params,
                                 timeout=10, headers={"User-Agent": "tetracubed-core"})
            if reply.status_code == 404:
                return f"Modrinth has no mod called {project}. Use the name from the end of its page's address"
            if reply.ok and not reply.json():
                return f"{project} has no Fabric version" + (f" for Minecraft {minecraft}" if minecraft else "")
        except (requests.RequestException, ValueError):
            return None
    return None


def forget(world: str) -> None:
    with _lock:
        if _all().pop(world, None):
            _save()
