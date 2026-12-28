"""Hosting someone else's world: only one side runs it at a time.

Two entries in worlds.json make a shared world: its home (`external`), and one on
ECS that `shares` it. The mod asks here before Minecraft opens the world, and
uploads the finished world when it closes. Whoever `holds` the world has the only
up-to-date copy, so nobody else may open it until their upload is safely stored.

Home has priority: if ECS has the world, it's told to hand it back.
"""
import os
import threading

from botocore.exceptions import ClientError
from loguru import logger
from pydantic import BaseModel, Field

import backups
import operations
from worlds import World


class NotYours(backups.BackupError):
    pass


class Record(BaseModel):
    holder: str | None = None
    version: int = 0            # goes up by one with every finished upload
    file: str | None = None     # that version's backup
    # What a server needs in order to run it, as of the last time it was home.
    minecraft: str | None = None
    content: list[str] = []     # mods that add blocks, items or creatures
    whitelist: bool = False


class Opening(BaseModel):
    """What the mod says about itself and its copy of the world."""
    version: int | None = None  # None: this copy has never been shared
    held: bool = False          # it was opened and hasn't been uploaded since
    minecraft: str = Field(max_length=64)
    mods: list[str] = Field(default=[], max_length=2000)
    running: bool = False       # it was opened while this API was offline
    problem: str = Field(default="", max_length=500)  # why the last answer couldn't be used


_lock = threading.Lock()  # one decision at a time; only this process writes records
_logged: dict[str, str] = {}  # the last line for each world, as the mod asks every few seconds


def home_name(world: World) -> str:
    return world.shares or world.name


def _load(name: str) -> Record:
    s3, bucket = backups._s3()
    try:
        return Record.model_validate_json(s3.get_object(Bucket=bucket, Key=f"{name}/sharing.json")["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchKey":
            return Record()
        raise  # never mistake "couldn't read" for "nobody has it"


def _save(name: str, record: Record) -> None:
    s3, bucket = backups._s3()
    s3.put_object(Bucket=bucket, Key=f"{name}/sharing.json", Body=record.model_dump_json().encode())


def _log(name: str, message: str) -> None:
    if _logged.get(name) != message:
        _logged[name] = message
        logger.info(f"{name} {message}")


def open_world(world: World, worlds: dict[str, World], copy: Opening) -> dict:
    """May this server open the world? If not now, the mod asks again shortly."""
    name = home_name(world)
    with _lock:
        record = _load(name)
        if copy.problem:
            _log(name, f"can't be opened by {world.name} yet: {copy.problem}")
        if record.holder == world.name and copy.held:
            return {"open": True, "version": record.version}  # it crashed, or its upload failed
        if copy.running:
            return _claim(world, record, copy)

        if record.holder not in (None, world.name):
            reason = _hand_back(worlds[record.holder]) if world.external else "it's open at home"
        elif world.external:
            reason = None
        else:
            reason = _unsuitable(record, copy) or _closing(world)
        if reason:
            if not world.external and not _closing(world):
                _log(name, f"can't run on ECS: {reason}. Stopping it.")
                _submit(world, "stop")
            return {"open": False, "reason": reason}

        reply = {"open": True, "version": record.version, "whitelist": record.whitelist}
        if record.file and copy.version != record.version:
            reply["download"] = True  # the mod then asks for the files and links
            backups.grant(world, record.file)
            if copy.held:
                _log(name, f"was played in two places. Using version {record.version}; {world.name}'s "
                           "own copy is kept in its server folder")
        record.holder = world.name
        _save(name, record)
        _log(name, "is open at home" if world.external else "is open on ECS")
        return reply


def _claim(world: World, record: Record, copy: Opening) -> dict:
    """Home opened the world while this API was offline. That's fine if nobody else
    has touched it. Otherwise it plays on, but its copy can't become the shared one."""
    name = home_name(world)
    if record.holder not in (None, world.name) or (record.version and copy.version != record.version):
        _log(name, f"was opened by {world.name} while this API was offline, but that copy isn't the newest. "
                   "It plays on, and what's built there stays in that server's own copy")
        return {"open": False, "reason": "this copy isn't the newest"}
    record.holder = world.name
    _save(name, record)
    _log(name, "is open at home")
    return {"open": True, "version": record.version}


def _unsuitable(record: Record, copy: Opening) -> str | None:
    if not record.version:
        return "it hasn't been shared from home yet"
    if record.minecraft != copy.minecraft:
        return f"it needs Minecraft {record.minecraft}, not {copy.minecraft}"
    # Minecraft deletes blocks and items it doesn't recognise.
    if missing := sorted(set(record.content) - set(copy.mods)):
        return f"these mods are missing: {', '.join(missing)}"
    return None


def _closing(world: World) -> str | None:
    last = operations.latest(world.name)
    return "it's shutting down" if last and last.action in ("pause", "stop") else None


def _hand_back(holder: World) -> str:
    last = operations.latest(holder.name)
    if last and last.done.is_set() and last.action in ("pause", "stop"):
        _log(home_name(holder), f"wasn't handed back when {holder.name} closed. Start {holder.name} again to retry.")
        return f"{holder.name} closed without handing it back"
    _submit(holder, "pause")
    return f"{holder.name} is handing it back"


def _submit(world: World, action: str) -> None:
    try:
        operations.submit(world, action)
    except operations.Busy:
        pass  # still starting; the mod keeps asking


def minecraft_version(world: World) -> str | None:
    """The Minecraft version the shared world was last open under at home."""
    return _load(home_name(world)).minecraft


def check_start(world: World) -> None:
    """Don't spend 10 minutes starting a server that won't be allowed to open the world."""
    if not world.shares:
        return
    if not os.getenv("PUBLIC_ADDRESS"):
        raise NotYours("Set PUBLIC_ADDRESS first: a shared world needs the mod connected")
    record = _load(world.shares)
    if record.holder == world.shares:
        raise NotYours(f"{world.shares} is open at home. If that server is off, its last upload "
                       "didn't finish: start it, then stop it with /stop")
    if not record.version:
        raise NotYours(f"{world.shares} hasn't been shared from home yet")


def check_holder(world: World) -> None:
    if _load(home_name(world)).holder != world.name:
        raise NotYours(f"{world.name} doesn't have this world")


def uploaded(world: World, file: str, minecraft: str, content: list[str], whitelist: bool) -> int:
    """The world is safely stored, so anyone may open it now."""
    name = home_name(world)
    with _lock:
        record = _load(name)
        if record.holder != world.name:
            raise NotYours(f"{world.name} doesn't have this world")
        record.holder, record.file, record.version = None, file, record.version + 1
        if world.external:
            record.minecraft, record.content, record.whitelist = minecraft, content, whitelist
        _save(name, record)
    _log(name, f"is saved and free to open (version {record.version})")
    return record.version


def held_elsewhere(world: World, worlds: dict[str, World]) -> bool:
    """Another server has this world open. Asks it to hand the world back."""
    with _lock:
        record = _load(home_name(world))
        if record.holder in (None, world.name):
            return False
        _hand_back(worlds[record.holder])
        return True


def restored(world: World) -> int | None:
    """Home has replaced its world with a backup. If the world is shared, home now
    holds the only up-to-date copy, as if it had just been played there."""
    name = home_name(world)
    with _lock:
        record = _load(name)
        if not record.version:
            return None
        record.holder = world.name
        _save(name, record)
        return record.version


def release(world: World) -> None:
    """A person decided to give up on the holder's copy and go back to the last upload."""
    name = home_name(world)
    with _lock:
        record = _load(name)
        record.holder = None
        _save(name, record)
