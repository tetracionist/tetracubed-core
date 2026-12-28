"""World backups to S3 for servers hosted elsewhere, synced by the mod.

Only files that have changed are uploaded. Each file is stored once, under the
SHA-256 of its contents, and a backup is a small list of the files it holds:

    <world>/files/<sha256>                      a file's contents, never overwritten
    <world>/<daily|weekly|shared>-<time>.json   one backup: {path: [sha256, size]}

The API decides when a backup is due and hands out short-lived links, so the other
server never holds AWS keys and can't list, replace or delete anything:

    API: "backup" command -> mod lists its files -> begin (which are new?) ->
    links, uploads... -> finish

"shared" ones are made when a shared world closes (see sharing.py).

To get one back by hand:  uv run python backups.py <world> <backup> <folder>
"""
import base64
import json
import os
import re
import sys
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from loguru import logger

import mod_link
import mods
import operations
import provision
from worlds import World

LINK_SECONDS = 15 * 60
MAX_FILES = 60_000
UNUSED_AFTER = timedelta(days=1)  # leave files alone this long: an upload may be in progress
PLAYER_LISTS = {"whitelist.json", "ops.json", "banned-players.json"}
RETRY = timedelta(hours=1)
KEEP = {"daily": 7, "weekly": 4, "shared": 5}


class BackupError(Exception):
    """A request that isn't allowed right now."""


@dataclass
class State:
    last: datetime | None = None        # newest backup in S3
    loaded: bool = False                # have we looked in S3 yet?
    next_try: datetime = datetime.min.replace(tzinfo=timezone.utc)
    played: bool = True                 # anyone online since the last backup?
    asked: bool = False                 # is the mod allowed to start one?
    jars: list = field(default_factory=list)  # the mods it was asked to include
    upload: dict | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_states: dict[str, State] = {}
_files: dict[str, dict] = {}  # backups already read from S3
_grants: dict[str, str] = {}  # world -> the backup its mod may download right now
_restores: dict[str, str | None] = {}  # world -> backup waiting to be restored; missing = not looked up yet
_aws_lock = threading.Lock()
_aws: tuple[float, object, str] | None = None


def state(world: World) -> State:
    return _states.setdefault(world.name, State())


# --- AWS access -------------------------------------------------------------

def _s3():
    """An S3 client and the bucket name. AWS keys come from Pulumi ESC and expire,
    so fetch new ones every 20 minutes."""
    global _aws
    with _aws_lock:
        if not _aws or time.monotonic() - _aws[0] > 20 * 60:
            keys = {}
            if not os.getenv("AWS_ACCESS_KEY_ID"):
                opened = subprocess.run(
                    ["pulumi", "env", "open", provision.esc_environment(), "--format", "json"],
                    capture_output=True, text=True, timeout=60,
                )
                if opened.returncode:
                    raise RuntimeError(f"Couldn't open the ESC environment: {opened.stderr[-300:]}")
                env = json.loads(opened.stdout).get("environmentVariables", {})
                keys = {
                    "aws_access_key_id": env["AWS_ACCESS_KEY_ID"],
                    "aws_secret_access_key": env["AWS_SECRET_ACCESS_KEY"],
                    "aws_session_token": env.get("AWS_SESSION_TOKEN"),
                }
            bucket = _bucket()
            region = os.getenv("AWS_REGION") or "eu-west-2"
            try:  # where the bucket really is, in case it isn't where this API is set to work
                found = boto3.client("s3", region_name=region, **keys).get_bucket_location(Bucket=bucket)
                region = found.get("LocationConstraint") or "us-east-1"
            except ClientError:
                pass  # not allowed to ask, so trust the setting
            _aws = (time.monotonic(), _client(region, keys), bucket)
        return _aws[1], _aws[2]


def _client(region: str, keys: dict):
    """Links must name the bucket's own region. S3's general address answers a new
    bucket with a redirect (HTTP 307) for its first hours, and an upload can't follow one."""
    return boto3.client(
        "s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com", **keys,
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def _bucket() -> str:
    find = lambda: provision.outputs(provision.existing_stack("backups")).get("bucket")
    if not find():
        result = operations.provision("backups")
        if result.get("error"):
            raise RuntimeError(result["error"])
    return find()


def folder(world: World) -> str:
    """A shared world's two servers keep their files together."""
    return world.shares or world.name


def _objects(prefix: str) -> dict[str, dict]:
    s3, bucket = _s3()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    return {item["Key"]: item for page in pages for item in page.get("Contents", [])}


def list_backups(world: World) -> list[dict]:
    """Newest first."""
    found = []
    for key, item in _objects(f"{folder(world)}/").items():
        name = key.split("/", 1)[1]
        if name.endswith(".json") and name.partition("-")[0] in KEEP:
            found.append({"name": name, "kind": name.partition("-")[0], "time": item["LastModified"]})
    return sorted(found, key=lambda backup: backup["time"], reverse=True)


def files_in(world: World, name: str) -> dict[str, list]:
    """The files a backup holds: {path: [sha256, size]}. Backups never change, so remember them."""
    key = f"{folder(world)}/{name}"
    if key not in _files:
        if not re.fullmatch(r"(daily|weekly|shared)-[0-9T-]+\.json", name):
            raise BackupError("No such backup")
        s3, bucket = _s3()
        try:
            _files[key] = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        except s3.exceptions.NoSuchKey:
            raise BackupError("No such backup")
    return _files[key]


def world_files(world: World, name: str) -> dict[str, list]:
    """What a server may install from a backup: the world and player lists, never
    the mods kept beside them. Those are only for a person to fetch by hand."""
    return {path: entry for path, entry in files_in(world, name).items() if not path.startswith("mods/")}


def download_links(world: World, name: str, hashes: list[str]) -> dict[str, str]:
    held = {entry[0] for entry in world_files(world, name).values()}
    if not held.issuperset(hashes):
        raise BackupError("That file isn't in this backup")
    s3, bucket = _s3()
    return {
        sha: s3.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": f"{folder(world)}/files/{sha}"}, ExpiresIn=LINK_SECONDS)
        for sha in hashes
    }


def grant(world: World, name: str) -> None:
    """Let this world's mod download that backup's files."""
    _grants[world.name] = name


def granted(world: World) -> str:
    if world.name not in _grants:
        raise BackupError("Nothing to download")
    return _grants[world.name]


# --- Restoring -----------------------------------------------------------------
# A person picks a backup; the mod installs it the next time its server starts,
# because a world can't be swapped while it's open.

def pending_restore(world: World, look_up: bool = True) -> str | None:
    if world.name not in _restores:
        if not look_up:
            return None
        s3, bucket = _s3()
        try:
            found = json.loads(s3.get_object(Bucket=bucket, Key=f"{folder(world)}/restore.json")["Body"].read())
            _restores[world.name] = found["backup"]
        except s3.exceptions.NoSuchKey:
            _restores[world.name] = None
    return _restores[world.name]


def request_restore(world: World, name: str | None) -> None:
    """Ask for a backup to be restored at the next start. None cancels."""
    s3, bucket = _s3()
    if name is None:
        s3.delete_object(Bucket=bucket, Key=f"{folder(world)}/restore.json")
    else:
        files_in(world, name)  # refuses a backup that doesn't exist
        s3.put_object(Bucket=bucket, Key=f"{folder(world)}/restore.json", Body=json.dumps({"backup": name}).encode())
    _restores[world.name] = name


# --- Scheduling -------------------------------------------------------------

def on_report(world: World, report: mod_link.Report) -> None:
    """Called with every report from the mod: queue a backup if one is due."""
    if not world.backup_hours:
        return
    s = state(world)
    now = datetime.now(timezone.utc)
    # Reports arrive every few seconds and must never wait: if something else is
    # busy with this world's backups, the next report will do.
    if not s.lock.acquire(blocking=False):
        return
    try:
        s.played = s.played or bool(report.players)
        if now < s.next_try:
            return
        if s.loaded:
            due = not s.last or now - s.last >= timedelta(hours=world.backup_hours)
            # An upload still open by now has failed, so that play isn't backed up yet.
            if due and (s.played or s.upload):
                s.next_try = now + RETRY
                _ask(world, s)
            return
        s.next_try = now + RETRY  # pushed back to now once loading succeeds
    finally:
        s.lock.release()
    threading.Thread(target=_load, args=(world, s), daemon=True).start()


def _load(world: World, s: State) -> None:
    try:
        backups = list_backups(world)
    except Exception as e:
        logger.exception(f"{world.name}: can't read backups")
        return
    with s.lock:
        s.last = backups[0]["time"] if backups else None
        s.loaded = True
        s.next_try = datetime.now(timezone.utc)


def request(world: World) -> None:
    """A person asked for a backup now."""
    if not world.backup_hours:
        raise BackupError(f"Backups are switched off for {world.name}. Choose how often in its settings first")
    if not mod_link.current(world.name):
        raise BackupError(f"{world.name} isn't online")
    s = state(world)
    with s.lock:
        _ask(world, s)


def _ask(world: World, s: State) -> None:
    s.asked = True
    # Mods that exist nowhere else. Mods before 0.5.2 ignore this.
    s.jars = mods.to_back_up(world.name)
    mod_link.queue(world.name, {"type": "backup", "upload_mbps": world.backup_upload_mbps, "jars": s.jars})


# --- Uploading (called by the mod) ------------------------------------------

def _check(files: dict[str, list], world: World, jars: list[str] = ()) -> None:
    if not 0 < len(files) <= MAX_FILES:
        raise BackupError(f"A backup holds between 1 and {MAX_FILES} files")
    for path, (sha, size) in files.items():
        parts = path.split("/")
        safe = len(path) <= 300 and "\\" not in path and all(part and part not in (".", "..") for part in parts)
        jar = len(parts) == 2 and parts[0] == "mods" and parts[1] in jars  # only the ones asked for
        if not safe or not (parts[0] == "world" and len(parts) > 1 or path in PLAYER_LISTS or jar):
            raise BackupError(f"Not a world file: {path[:100]}")
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or size < 0:
            raise BackupError(f"Bad details for {path[:100]}")
    size = sum(size for _, size in files.values())
    if size > world.backup_max_gb * 1e9:
        raise BackupError(f"Backup is {size / 1e9:.1f} GB; the limit is {world.backup_max_gb} GB")


def begin(world: World, files: dict[str, list], shared: bool = False) -> dict:
    """Agree what a backup will hold. Returns the files S3 doesn't have yet."""
    s = state(world)
    # Only when asked: a leaked token can't be used to push out good backups.
    if not s.asked and not shared:
        raise BackupError("No backup was requested")
    _check(files, world, [] if shared else s.jars)
    # Asking S3 can take minutes the first time, while the bucket is created, so
    # it's done before taking the lock. Holding it would stall every report.
    stored = _objects(f"{folder(world)}/files/")
    weekly = [b["time"] for b in list_backups(world) if b["kind"] == "weekly"]
    with s.lock:
        if not s.asked and not shared:
            raise BackupError("No backup was requested")
        missing = {
            sha: size for sha, size in files.values() if f"{folder(world)}/files/{sha}" not in stored
        }
        now = datetime.now(timezone.utc)
        kind = "shared" if shared else "weekly" if not weekly or now - weekly[0] >= timedelta(days=7) else "daily"
        s.upload = {"files": files, "missing": missing, "kind": kind}
        s.asked = False
        s.played = False
        return {"upload": sorted(missing)}


def upload_links(world: World, hashes: list[str]) -> dict[str, str]:
    upload = _current(state(world))
    if not upload["missing"].keys() >= set(hashes):
        raise BackupError("That file isn't part of this backup")
    s3, bucket = _s3()
    return {
        sha: s3.generate_presigned_url("put_object", ExpiresIn=LINK_SECONDS, Params={
            "Bucket": bucket, "Key": f"{folder(world)}/files/{sha}",
            # Both signed into the link: S3 refuses anything but the agreed contents.
            "ContentLength": upload["missing"][sha],
            "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha)).decode(),
        })
        for sha in hashes
    }


def finish(world: World) -> str:
    """Record the backup once every file is safely stored. Returns its name."""
    s = state(world)
    _current(s)
    s3, bucket = _s3()
    stored = _objects(f"{folder(world)}/files/")  # before the lock, so reports never wait on S3
    with s.lock:
        upload = _current(s)
        s.upload = None
        for path, (sha, size) in upload["files"].items():
            found = stored.get(f"{folder(world)}/files/{sha}")
            if not found or found["Size"] != size:
                s.played = True
                raise BackupError(f"Upload is incomplete: {path} is missing")
        name = f"{upload['kind']}-{datetime.now(timezone.utc):%Y-%m-%dT%H-%M-%S}.json"
        s3.put_object(Bucket=bucket, Key=f"{folder(world)}/{name}", Body=json.dumps(upload["files"]).encode())
        _files[f"{folder(world)}/{name}"] = upload["files"]
        s.last = datetime.now(timezone.utc)
        try:
            _tidy(world, upload["kind"], stored)
        except Exception as e:  # the backup itself is safe
            logger.warning(f"{world.name}: couldn't remove old backups ({type(e).__name__})")
    # Not part of the backup, so it's done afterwards and can't hold the server up.
    threading.Thread(target=mirror, args=(world, upload["files"]), daemon=True).start()
    size = sum(size for _, size in upload["files"].values())
    sent = sum(upload["missing"].values())
    logger.info(f"{world.name}: {upload['kind']} copy saved ({size / 1e6:,.0f} MB, {sent / 1e6:,.0f} MB of it new)")
    return name


# --- A copy to look at ----------------------------------------------------------
# Backups are stored by fingerprint, which is what makes them small and quick but
# unreadable in the S3 console. So the newest one is also laid out under
# <world>/latest/ with its real file names. S3 copies the files itself, and only
# the ones that changed, so nothing is uploaded twice. Restores never read it.

_mirroring: set[str] = set()
COPY_LIMIT = 5 * 1024**3  # the most S3 copies in one request


def mirror(world: World, files: dict[str, list]) -> None:
    name = folder(world)
    if name in _mirroring:
        return  # the next backup will catch up
    _mirroring.add(name)
    try:
        s3, bucket = _s3()
        try:
            before = json.loads(s3.get_object(Bucket=bucket, Key=f"{name}/latest.json")["Body"].read())
        except Exception:
            before = {}
        there = _objects(f"{name}/latest/")
        changed = [
            path for path, entry in files.items()
            if before.get(path) != list(entry) or f"{name}/latest/{path}" not in there
        ]
        skipped = [path for path in changed if files[path][1] > COPY_LIMIT]

        def copy(path: str) -> None:
            s3.copy_object(Bucket=bucket, Key=f"{name}/latest/{path}",
                           CopySource={"Bucket": bucket, "Key": f"{name}/files/{files[path][0]}"})
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(copy, [path for path in changed if path not in skipped]))
        gone = [key for key in there if key.removeprefix(f"{name}/latest/") not in files]
        for start in range(0, len(gone), 1000):
            s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": key} for key in gone[start:start + 1000]]})
        kept = {path: list(entry) for path, entry in files.items() if path not in skipped}
        s3.put_object(Bucket=bucket, Key=f"{name}/latest.json", Body=json.dumps(kept).encode())
        if skipped:
            logger.warning(f"{world.name}: {len(skipped)} files are too big to show under latest/. They're still backed up")
    except Exception as e:  # only a convenience: the backup itself is already safe
        logger.warning(f"{world.name}: couldn't update the copy under latest/ ({type(e).__name__})")
    finally:
        _mirroring.discard(name)


def _tidy(world: World, kind: str, stored: dict[str, dict]) -> None:
    """Old backups go by count, not age, so a server that's off for a month keeps
    its history. Then remove the files no remaining backup uses. Only ever done
    after a new backup is safely stored."""
    s3, bucket = _s3()
    kept = list_backups(world)
    for old in [b for b in kept if b["kind"] == kind][KEEP[kind]:]:
        s3.delete_object(Bucket=bucket, Key=f"{folder(world)}/{old['name']}")
        kept.remove(old)
    used = {entry[0] for backup in kept for entry in files_in(world, backup["name"]).values()}
    recent = datetime.now(timezone.utc) - UNUSED_AFTER
    unused = [
        key for key, item in stored.items()
        if key.rsplit("/", 1)[1] not in used and item["LastModified"] < recent
    ]
    for start in range(0, len(unused), 1000):
        s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": key} for key in unused[start:start + 1000]]})


def _current(s: State) -> dict:
    if not s.upload:
        raise BackupError("No upload in progress")
    return s.upload


# --- Getting one back by hand -------------------------------------------------

def download(world: World, name: str, target: str) -> None:
    s3, bucket = _s3()
    for path, (sha, _) in files_in(world, name).items():
        file = os.path.join(target, path)
        os.makedirs(os.path.dirname(file), exist_ok=True)
        s3.download_file(bucket, f"{folder(world)}/files/{sha}", file)
    print(f"{name} is in {target}")


if __name__ == "__main__":
    from worlds import load_worlds

    if len(sys.argv) != 4:
        sys.exit("usage: backups.py <world> <backup> <folder>   (GET /worlds/<world>/backups lists them)")
    download(load_worlds()[sys.argv[1]], sys.argv[2], sys.argv[3])
