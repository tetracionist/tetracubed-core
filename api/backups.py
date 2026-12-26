"""World backups to S3 for servers hosted elsewhere, uploaded by the mod.

The API decides when a backup is due and hands out short-lived upload links, so
the other server never holds AWS keys and can't list, replace or delete backups:

    API: "backup" command -> mod zips the world -> begin -> part, part... -> finish

Objects are <world>/<daily|weekly|shared>-<time>.zip in a bucket of their own.
"shared" ones are uploaded when a shared world closes (see sharing.py).
"""
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import boto3
from loguru import logger

import mod_link
import operations
import provision
from worlds import World

PART_SIZE = 32 * 1024 * 1024
LINK_SECONDS = 15 * 60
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
    upload: dict | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_states: dict[str, State] = {}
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
                    ["pulumi", "env", "open", provision.ESC_ENVIRONMENT, "--format", "json"],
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
            region = os.getenv("AWS_REGION") or "eu-west-2"
            client = boto3.client("s3", region_name=region, **keys)
            _aws = (time.monotonic(), client, _bucket())
        return _aws[1], _aws[2]


def _bucket() -> str:
    find = lambda: provision.outputs(provision.existing_stack("backups")).get("bucket")
    if not find():
        result = operations.provision("backups")
        if result.get("error"):
            raise RuntimeError(result["error"])
    return find()


def list_backups(world: World) -> list[dict]:
    """Newest first."""
    s3, bucket = _s3()
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{world.shares or world.name}/")
    found = [
        {
            "name": item["Key"].split("/")[-1],
            "kind": item["Key"].split("/")[-1].partition("-")[0],
            "time": item["LastModified"],
            "size_mb": round(item["Size"] / 1e6, 1),
        }
        for page in pages for item in page.get("Contents", []) if item["Key"].endswith(".zip")
    ]
    return sorted(found, key=lambda backup: backup["time"], reverse=True)


def download_link(world: World, name: str) -> str:
    if name not in [backup["name"] for backup in list_backups(world)]:
        raise BackupError("No such backup")
    return link(f"{world.name}/{name}")


def link(key: str) -> str:
    s3, bucket = _s3()
    return s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=LINK_SECONDS)


# --- Scheduling -------------------------------------------------------------

def on_report(world: World, report: mod_link.Report) -> None:
    """Called with every report from the mod: queue a backup if one is due."""
    if not world.backup_hours:
        return
    s = state(world)
    now = datetime.now(timezone.utc)
    with s.lock:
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
        raise BackupError(f"Backups aren't turned on for {world.name}")
    if not mod_link.current(world.name):
        raise BackupError(f"{world.name} isn't online")
    s = state(world)
    with s.lock:
        _ask(world, s)


def _ask(world: World, s: State) -> None:
    s.asked = True
    mod_link.queue(world.name, {"type": "backup", "upload_mbps": world.backup_upload_mbps})


# --- Uploading (called by the mod) ------------------------------------------

def begin(world: World, size: int, shared: bool = False) -> dict:
    s = state(world)
    folder = world.shares or world.name
    with s.lock:
        # Only when asked: a leaked token can't be used to push out good backups.
        if not s.asked and not shared:
            raise BackupError("No backup was requested")
        if not 0 < size <= world.backup_max_gb * 1e9:
            raise BackupError(f"Backup is {size / 1e9:.1f} GB; the limit is {world.backup_max_gb} GB")
        s3, bucket = _s3()
        # Clear anything that never finished: S3 charges for it but doesn't list it.
        unfinished = s3.list_multipart_uploads(Bucket=bucket, Prefix=f"{folder}/")
        for old in unfinished.get("Uploads", []):
            s3.abort_multipart_upload(Bucket=bucket, Key=old["Key"], UploadId=old["UploadId"])

        now = datetime.now(timezone.utc)
        weekly = [b["time"] for b in list_backups(world) if b["kind"] == "weekly"]
        kind = "shared" if shared else "weekly" if not weekly or now - weekly[0] >= timedelta(days=7) else "daily"
        key = f"{folder}/{kind}-{now:%Y-%m-%dT%H-%M-%S}.zip"
        upload_id = s3.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType="application/zip"
        )["UploadId"]
        s.upload = {"Key": key, "UploadId": upload_id, "size": size, "kind": kind}
        s.asked = False
        s.played = False
        return {"part_size": PART_SIZE}


def part_link(world: World, number: int) -> str:
    upload = _current(state(world))
    offset = (number - 1) * PART_SIZE
    if number < 1 or offset >= upload["size"]:
        raise BackupError("No such part")
    s3, bucket = _s3()
    return s3.generate_presigned_url("upload_part", ExpiresIn=LINK_SECONDS, Params={
        "Bucket": bucket, "Key": upload["Key"], "UploadId": upload["UploadId"], "PartNumber": number,
        # Signed into the link, so it can't be used to send more than was agreed.
        "ContentLength": min(PART_SIZE, upload["size"] - offset),
    })


def finish(world: World, etags: list[str]) -> str:
    """Returns the name of the stored file."""
    s = state(world)
    with s.lock:
        upload = _current(s)
        s3, bucket = _s3()
        s3.complete_multipart_upload(
            Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"],
            MultipartUpload={"Parts": [
                {"PartNumber": number, "ETag": etag} for number, etag in enumerate(etags, 1)
            ]},
        )
        s.upload = None
        s.asked = False
        stored = s3.head_object(Bucket=bucket, Key=upload["Key"])["ContentLength"]
        if stored != upload["size"]:
            s3.delete_object(Bucket=bucket, Key=upload["Key"])
            s.played = True
            raise BackupError(f"Upload is incomplete: {stored} of {upload['size']} bytes")
        s.last = datetime.now(timezone.utc)

        # Old backups go by count, not age, so a server that's off for a month
        # keeps its history. Only ever done after a new one is safely stored.
        same_kind = [b for b in list_backups(world) if b["kind"] == upload["kind"]]
        for old in same_kind[KEEP[upload["kind"]]:]:
            s3.delete_object(Bucket=bucket, Key=f"{world.shares or world.name}/{old['name']}")
    logger.info(f"{world.name}: {upload['kind']} copy saved ({upload['size'] / 1e6:,.0f} MB)")
    return upload["Key"].split("/")[-1]


def _current(s: State) -> dict:
    if not s.upload:
        raise BackupError("No upload in progress")
    return s.upload

