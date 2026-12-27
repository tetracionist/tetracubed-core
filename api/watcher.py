"""Pauses worlds nobody is playing on, so a forgotten server doesn't run up a bill.

Checks each running server once a minute. Works without the mod (see players.py).
"""
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from loguru import logger

import mod_link
import operations
import players
import provision
import usage
from worlds import DEFAULT_WORLD, World

CHECK_SECONDS = 60
REFRESH = 10 * 60       # how often to ask Pulumi what's running; it's slow
REFRESH_FAILED = 2 * 60
REPAIR_AFTER = 5 * 60   # unreachable: a crashed server comes back on a new address
GIVE_UP_AFTER = 30 * 60  # still unreachable: pause it, since nobody can join anyway
MISSES = 3              # checks in a row before a server counts as offline
RETRY = 60 * 60         # after a failed pause or stop


@dataclass
class Status:
    state: str = "unknown"  # running, paused, stopped, or unknown if Pulumi didn't answer
    address: str | None = None
    hostname: str | None = None
    paused_since: datetime | None = None
    legacy: bool = False    # on the old single stack, which can't pause


@dataclass
class Watch:
    operation: operations.Operation | None = None  # the last one we've seen
    status: Status | None = None
    refresh_at: float = 0
    counted_at: float | None = None  # when its running time was last added up
    empty_since: float | None = None
    unreachable_since: float | None = None
    repaired: bool = False
    wait_until: float = 0


_watches: dict[str, Watch] = {}
_missed: dict[str, int] = {}  # checks missed in a row
_lock = threading.Lock()  # one Pulumi question at a time; this runs on a small server


def run(worlds: dict[str, World]) -> None:
    while True:
        for world in list(worlds.values()):  # servers can be linked while this runs
            try:
                if not world.external:
                    check(world, time.monotonic())
                announce(world)
            except Exception as e:
                # Never let one world's problem stop the others being watched.
                logger.warning(f"Couldn't check {world.name}: {str(e)[-300:]}")
        time.sleep(CHECK_SECONDS)


def announce(world: World) -> None:
    """Log a server coming online or going offline. The first look only takes note,
    so restarting this API doesn't announce servers that were already on."""
    if world.external:
        address = os.getenv(world.address_env or "")
    else:
        status = _watches[world.name].status
        address = status.address if status else None
    online = players.current(world, address) is not None
    if online:
        if _missed.get(world.name, 0) >= MISSES:
            logger.info(f"🟢 {world.name} is online")
        _missed[world.name] = 0
    else:
        _missed[world.name] = _missed.get(world.name, MISSES) + 1
        if _missed[world.name] == MISSES:
            last = operations.latest(world.name)
            closing = last and last.action in ("pause", "stop")
            if mod_link.went_quiet(world.name) and not closing:
                logger.warning(f"💥 {world.name} went offline without shutting down. It may have crashed, or lost its connection")
            else:
                logger.info(f"🔴 {world.name} is offline")


def ask_pulumi(world: World) -> Status:
    stack = provision.existing_stack(world.stack_name)
    state = provision.world_state(stack)
    if state == "running":
        found = provision.outputs(stack)
        return Status(state, found.get("public_ip"), found.get("hostname"))
    if state == "paused":
        # Pulumi remembers when its last operation ended, so this survives a restart.
        info = stack.info()
        ended = info.end_time.replace(tzinfo=timezone.utc) if info and info.end_time else None
        return Status(state, paused_since=ended)
    if world.name == DEFAULT_WORLD:
        found = provision.outputs(provision.existing_stack(provision.LEGACY_STACK))
        if address := found.get("public_ip"):
            return Status("running", address, found.get("hostname"), legacy=True)
    return Status("stopped")


def refresh(world: World, now: float) -> Watch:
    """What's running, from memory if we asked recently. While an operation is in
    progress the answer is out of date, and is asked for again once it's done."""
    with _lock:
        watch = _watches.setdefault(world.name, Watch())
        operation = operations.latest(world.name)
        if operation is not watch.operation:  # someone started, paused or stopped it
            watch = _watches[world.name] = Watch(operation=operation)
        if operation and not operation.done.is_set():
            watch.refresh_at = 0
        elif now >= watch.refresh_at:
            try:
                watch.status = ask_pulumi(world)
                watch.refresh_at = now + REFRESH
            except Exception as e:
                logger.warning(f"Couldn't ask Pulumi about {world.name}: {str(e)[-300:]}")
                watch.status = Status()
                watch.refresh_at = now + REFRESH_FAILED
        return watch


def check(world: World, now: float) -> None:
    watch = refresh(world, now)
    if watch.operation and not watch.operation.done.is_set():
        watch.counted_at = None
        return
    status = watch.status
    if status.state == "running":
        # For the monthly total. A long gap means this wasn't watching, so don't guess.
        usage.add(world, min(now - (watch.counted_at or now), 2 * CHECK_SECONDS))
        watch.counted_at = now
    else:
        watch.counted_at = None
    if status.legacy or now < watch.wait_until:
        return

    if status.state == "running" and world.pause_minutes:
        check_running(world, watch, now)
    elif status.state == "paused" and world.keep_paused_days and status.paused_since:
        if datetime.now(timezone.utc) - status.paused_since >= timedelta(days=world.keep_paused_days):
            act(world, watch, "stop", now, f"has been paused for {world.keep_paused_days} days. Its world is safe in S3")


def check_running(world: World, watch: Watch, now: float) -> None:
    answer = players.reachable(world, watch.status.address)
    playing = players.with_mod(world, answer)

    if answer:
        watch.unreachable_since, watch.repaired = None, False
    else:
        # The mod still reporting means it's up, but players may have a dead address.
        watch.unreachable_since = watch.unreachable_since or now
        down = now - watch.unreachable_since
        if not playing and down >= GIVE_UP_AFTER:
            act(world, watch, "pause", now, "hasn't responded for 30 minutes")
            return
        if down >= REPAIR_AFTER and not watch.repaired:
            watch.repaired = True
            act(world, watch, "start", now)  # on a running world, only repairs its address
            return

    if not playing or playing.online:
        watch.empty_since = None
        return
    watch.empty_since = watch.empty_since or now
    if now - watch.empty_since >= world.pause_minutes * 60:
        act(world, watch, "pause", now, f"has been empty for {world.pause_minutes} minutes")


def act(world: World, watch: Watch, action: str, now: float, reason: str = "") -> None:
    try:
        watch.operation = operations.submit(world, action)
    except operations.Busy:
        return
    watch.refresh_at = 0
    if reason:
        logger.info(f"{world.name} {reason}, so it's being {'paused' if action == 'pause' else 'stopped'} automatically")
    else:
        logger.info(f"{world.name} isn't answering, so its address is being checked")
    if reason:
        watch.wait_until = now + RETRY  # only matters if it fails
        mod_link.notify(f"**{world.name}** {reason}, so it's being {'paused' if action == 'pause' else 'stopped'}.")
