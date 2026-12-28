import json
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from dotenv import load_dotenv

load_dotenv()
# Deploy logs are public, and by default loguru prints the values of variables,
# secrets included, in tracebacks. Set before it loads; provision.py inherits it.
os.environ["LOGURU_DIAGNOSE"] = "NO"

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jwt.exceptions import InvalidTokenError
from pwdlib import PasswordHash
from loguru import logger
from pydantic import BaseModel, Field

import backups
import logs
import mod_link
import mods
import mod_server
import operations
import players
import provision
import sharing
import updates
import usage
import watcher
import worlds
from worlds import DEFAULT_WORLD, World, load_worlds

ACCESS_TOKEN_EXPIRE_MINUTES = 30


class Token(BaseModel):
    access_token: str
    token_type: str


class TokenData(BaseModel):
    username: str | None = None


class User(BaseModel):
    username: str
    email: str | None = None
    full_name: str | None = None
    disabled: bool | None = None


class UserInDB(User):
    hashed_password: str


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


@asynccontextmanager
async def lifespan(_: FastAPI):
    logs.start()
    threading.Thread(target=watcher.run, args=(WORLDS,), daemon=True).start()
    mod_server.start(mod_app)
    yield


app = FastAPI(lifespan=lifespan)
mod_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)  # public, see mod_server.py


def get_user(username: str):
    db = json.loads(os.getenv("USERS_DB"))
    if username in db:
        user_dict = db[username]
        return UserInDB(**user_dict)

def authenticate_user(username, password):
    users_db = json.loads(os.getenv("USERS_DB"))

    if username not in users_db.keys():
        return False

    password_hash = PasswordHash.recommended()

    if password_hash.verify(password, users_db[username]["hashed_password"]) is False:
        return False

    return UserInDB(**users_db[username])


def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, os.getenv("JWT_SECRET_KEY"), algorithm="HS256")
    return encoded_jwt


@app.post("/token")
async def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> Token:
    user = authenticate_user(form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return Token(access_token=access_token, token_type="bearer")

async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, os.getenv("JWT_SECRET_KEY"), algorithms=["HS256"])
        username = payload.get("sub")
        if username is None:
            raise credentials_exception
        token_data = TokenData(username=username)
    except InvalidTokenError:
        raise credentials_exception
    user = get_user(username=token_data.username)
    if user is None:
        raise credentials_exception
    return user


# --- Worlds -----------------------------------------------------------------
# Plain `def` on purpose: these block, and FastAPI runs them in a thread pool.

WORLDS = load_worlds()
LoggedIn = Depends(get_current_user)


def find_world(name: str) -> World:
    if name not in WORLDS:
        raise HTTPException(status_code=404, detail=f"No world called '{name}'")
    return WORLDS[name]


def submit(world: World, action: str) -> operations.Operation:
    if world.external:
        raise HTTPException(status_code=400, detail=f"{world.name} isn't hosted here")
    try:
        return operations.submit(world, action)
    except operations.Busy as e:
        raise HTTPException(status_code=409, detail=str(e))


def describe(world: World) -> dict:
    operation = operations.latest(world.name)
    report = mod_link.current(world.name)
    known, playing = watcher.Status(), None

    if operation and not operation.done.is_set():
        state = {"start": "starting", "pause": "pausing", "stop": "stopping"}[operation.action]
    elif world.external:
        address = os.getenv(world.address_env or "")
        playing = players.current(world, address)
        # Unknown only when it's meant to have an address and none is set. A linked
        # server has none on purpose: it's known through its mod alone.
        state = "running" if playing else "unknown" if world.address_env and not address else "stopped"
    else:
        known = watcher.refresh(world, time.monotonic()).status or known
        if known.address:
            playing = players.current(world, known.address)
        state = "failed" if operation and operation.error else known.state
    return {
        "name": world.name,
        "state": state,
        "external": world.external,
        "linked": world.linked,
        # On AWS: what it was set up with. Each is None where it uses the usual setting.
        "setup": None if world.external else {
            "minecraft_version": world.minecraft_version, "seed": world.seed, "mods": world.modrinth_projects},
        "hub": world.hub,
        "shares": world.shares,  # on AWS: the self-hosted server whose world this runs
        "shared_by": next((other.name for other in WORLDS.values() if other.shares == world.name), None),
        "removable": world.name != DEFAULT_WORLD,
        "error": operation.error if operation else None,
        "last_backup": backups.state(world).last,
        "backup_hours": world.backup_hours,
        "connected": mod_link.connected(world.name),
        "mods": mods.count(world.name),  # how many, as its mod last reported. GET /worlds/<name>/mods lists them  # when its mod first and last got through
        "mod": {"version": report.mod_version, "newer": updates.available(report.mod_version)}
        if report and report.mod_version else None,
        "restore": backups.pending_restore(world, look_up=False),
        "usage": None if world.external else usage.this_month(world),
        # What can be changed while running, for the bot's menu.
        "settings": {
            setting: getattr(world, setting) or 0
            for setting, (_, _, kind) in worlds.CHANGEABLE.items() if (kind == "external") == world.external
        },
        # Never an external server's: it may be someone's home.
        "address": world.hostname or known.hostname or known.address,
        "players": playing,  # None: not answering, or still starting up
        "live": report.model_dump(exclude={"events"}) if report else None,
    }


@app.get("/worlds", dependencies=[LoggedIn])
def list_worlds():
    return [describe(world) for world in list(WORLDS.values())]


class NewWorld(BaseModel):
    name: str = Field(max_length=40)
    hosted: bool = False  # on our AWS, rather than a server hosted elsewhere
    size: str | None = Field(default=None, max_length=10)
    minecraft_version: str | None = Field(default=None, max_length=20)
    shares: str | None = Field(default=None, max_length=40)  # on AWS: run this self-hosted server's world while it's off
    seed: str | None = Field(default=None, max_length=64)    # on AWS: what the new world is generated from
    # On AWS: its Modrinth mods, by name. Empty for plain Minecraft. Left out, it gets the default world's.
    mods: list[str] | None = Field(default=None, max_length=40)
    hub: bool = False  # on AWS: the small world players join first, to choose another from its menu


@app.post("/worlds", status_code=201, dependencies=[LoggedIn])
def add_world(new: NewWorld):
    """Add a world on AWS, or link a server hosted elsewhere, which returns the code for its mod."""
    if not (new.hosted and not new.hub) and not os.getenv("PUBLIC_ADDRESS"):
        raise HTTPException(status_code=409, detail="Set PUBLIC_ADDRESS first, such as 1.2.3.4:8443")
    if new.mods and (problem := mods.unavailable(new.mods, new.minecraft_version)):
        raise HTTPException(status_code=400, detail=problem)
    try:
        world = worlds.add(WORLDS, new.name, new.hosted, new.size, new.minecraft_version, new.shares, new.seed, new.mods, new.hub)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if world.external:
        logger.info(f"{world.name} was linked. It's online once its mod connects")
        return {"name": world.name, "hosted": False, "code": mod_server.mod_code(world)}
    cost = usage.hourly_cost(world)
    sharing_ = f", to run {world.shares}'s world while that server is off" if world.shares else ""
    if world.hub:
        logger.info(f"{world.name} was added as the hub (about ${cost:.2f} an hour while it's on)")
        return {"name": world.name, "hosted": True, "hub": True, "an_hour": round(cost, 3)}
    logger.info(f"{world.name} was added on AWS ({new.size}, about ${cost:.2f} an hour while it's on){sharing_}")
    return {"name": world.name, "hosted": True, "an_hour": round(cost, 3), "shares": world.shares,
            "minecraft_version": world.minecraft_version, "seed": world.seed, "mods": world.modrinth_projects}


@app.delete("/worlds/{name}", dependencies=[LoggedIn])
def remove_world(name: str):
    world = find_world(name)
    if not world.external:
        # Removing it only forgets it, so whatever is still on AWS would be left
        # running, and costing money, with nothing able to stop it.
        state = describe(world)["state"]
        if state != "stopped":
            raise HTTPException(status_code=409, detail=(
                f"{name} is {state}. Stop it first, so nothing is left on AWS"
                if state != "unknown" else f"Can't tell whether {name} is off, so it isn't safe to remove yet"))
    try:
        worlds.remove(WORLDS, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    mod_link.forget(name)
    logger.info(f"{name} was removed")
    return {"message": f"{name} is removed. What it saved to S3 is kept"}


@app.get("/worlds/{name}", dependencies=[LoggedIn])
def get_world(name: str):
    return describe(find_world(name))


@app.post("/worlds/{name}/start", status_code=202, dependencies=[LoggedIn])
def start_world(name: str):
    world = find_world(name)
    sharing.check_start(world)
    submit(world, "start")
    return {"message": f"{name} is starting"}


@app.post("/worlds/{name}/pause", status_code=202, dependencies=[LoggedIn])
def pause_world(name: str):
    submit(find_world(name), "pause")
    return {"message": f"{name} is pausing"}


@app.post("/worlds/{name}/stop", status_code=202, dependencies=[LoggedIn])
def stop_world(name: str):
    submit(find_world(name), "stop")
    return {"message": f"{name} is stopping"}


@app.exception_handler(backups.BackupError)
@mod_app.exception_handler(backups.BackupError)
def backup_refused(request: Request, error: backups.BackupError):
    return JSONResponse({"detail": str(error)}, status_code=409)


@app.get("/worlds/{name}/backups", dependencies=[LoggedIn])
def list_backups(name: str):
    return backups.list_backups(find_world(name))


@app.post("/worlds/{name}/backups", status_code=202, dependencies=[LoggedIn])
def request_backup(name: str):
    backups.request(find_world(name))
    return {"message": f"{name} is backing up"}


class BackupSchedule(BaseModel):
    hours: int = Field(ge=1, le=168)


class Restore(BaseModel):
    backup: str | None = Field(max_length=64)  # None cancels


@app.put("/worlds/{name}/restore", dependencies=[LoggedIn])
def request_restore(name: str, restore: Restore):
    """Restore a backup the next time that server starts. Its current world is kept beside it."""
    world = find_world(name)
    if not world.external:
        raise HTTPException(status_code=400, detail=f"{name} is hosted here, so it has no backups to restore")
    if restore.backup and mod_link.allows(name, "restore") is False:
        raise HTTPException(status_code=409, detail=(
            f"{name}'s owner hasn't turned this on. It's \"restore\" in the mod's settings"))
    backups.request_restore(world, restore.backup)
    if restore.backup:
        logger.info(f"{name} will be restored to {restore.backup} the next time its server starts")
        return {"message": f"{name} will be restored to {restore.backup} the next time its server starts"}
    logger.info(f"{name}: the restore was cancelled")
    return {"message": "The restore is cancelled"}


class WhitelistChange(BaseModel):
    action: Literal["add", "remove", "list", "on", "off"]
    player: str = Field(default="", pattern=r"^[A-Za-z0-9_]{0,16}$")


@app.post("/worlds/{name}/whitelist", dependencies=[LoggedIn])
def change_whitelist(name: str, change: WhitelistChange):
    """Done by the mod on the running server, so the server has to be online."""
    world = find_world(name)
    command = f"whitelist {change.action}"
    if change.action in ("add", "remove"):
        if not change.player:
            raise HTTPException(status_code=400, detail="Which player?")
        command += f" {change.player}"
    try:
        answer = mod_link.ask(world.name, command)
    except mod_link.NotConnected as e:
        raise HTTPException(status_code=409, detail=str(e))
    except TimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e))
    if change.action != "list":
        logger.info(f"{name}: {command}: {answer}")
    return {"message": answer}


class OpsChange(BaseModel):
    action: Literal["add", "remove", "list"]
    player: str = Field(default="", pattern=r"^[A-Za-z0-9_]{0,16}$")


@app.post("/worlds/{name}/ops", dependencies=[LoggedIn])
def change_ops(name: str, change: OpsChange):
    """Who is an operator, changed by the mod on the running server. The server's
    owner must have switched on "ops", which is separate from the whitelist."""
    world = find_world(name)
    if change.action != "list" and not change.player:
        raise HTTPException(status_code=400, detail="Which player?")
    command = {"add": f"op {change.player}", "remove": f"deop {change.player}", "list": "ops"}[change.action]
    try:
        answer = mod_link.ask(world.name, command, module="ops")
    except mod_link.NotConnected as e:
        raise HTTPException(status_code=409, detail=str(e))
    except TimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e))
    if answer == "This mod doesn't run that command":
        raise HTTPException(status_code=409, detail=f"{name} needs Tetracubed Core 0.5.4 or newer for this")
    if change.action != "list":
        logger.info(f"{name}: {command}: {answer}")  # always logged: an operator can do anything on that server
    return {"message": answer}


class Setting(BaseModel):
    setting: str = Field(max_length=40)
    value: int


@app.get("/worlds/{name}/mods", dependencies=[LoggedIn])
def list_mods(name: str):
    """The mods a server had when it last started, and where each can be downloaded."""
    found = mods.of(find_world(name).name)
    if found is None:
        raise HTTPException(status_code=404, detail=f"{name}'s mod hasn't sent its list. That needs Tetracubed Core 0.5.2 or newer")
    return {"mods": found}


@app.put("/worlds/{name}/settings", dependencies=[LoggedIn])
def change_setting(name: str, change: Setting):
    """Change one of worlds.CHANGEABLE. Takes effect at once, and is kept across deploys."""
    world = find_world(name)
    try:
        worlds.change(world, change.setting, change.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(f"{name}: {change.setting} is now {change.value}")
    return {"message": f"{name}: {change.setting} is now {change.value}"}


@app.put("/worlds/{name}/backup-hours", dependencies=[LoggedIn])
def set_backup_hours(name: str, schedule: BackupSchedule):
    """How often to back up, if anyone has played. Kept across deploys."""
    world = find_world(name)
    worlds.change(world, "backup_hours", schedule.hours)
    logger.info(f"{name}: backs up every {schedule.hours} hours from now on")
    return {"message": f"{name} now backs up every {schedule.hours} hours"}


@app.get("/logs", dependencies=[LoggedIn])
def get_logs(after: int = 0):
    """For the bot, which copies them to a private Discord channel."""
    return logs.since(after)


# --- tetracubed-core mod ----------------------------------------------------

def mod_world(token: Annotated[str, Depends(oauth2_scheme)]) -> World:
    world = mod_link.authenticate(token, WORLDS)
    if not world:
        mod_link.refused(token, WORLDS)
        raise HTTPException(status_code=401, detail="Invalid mod token")
    return world


ModWorld = Annotated[World, Depends(mod_world)]


@mod_app.post("/mod/report")
def mod_report(report: mod_link.Report, world: ModWorld):
    backups.on_report(world, report)
    last = operations.latest(world.name)
    # If a stop failed, leave it for a person rather than retrying on every report.
    stopping = last and last.action == "stop"
    if world.auto_stop_minutes and not stopping and report.idle_seconds >= world.auto_stop_minutes * 60:
        try:
            submit(world, "stop")
        except HTTPException:
            pass  # hosted elsewhere, or still starting
    reply = {"commands": mod_link.receive(world, report)}
    if not world.external and not world.hub:
        reply["hub"] = hub_address()  # for "tetracubed hub", which sends a player back
    return reply


# --- The hub: a small world whose menu hands players to the others -------------

def hub_world() -> World | None:
    return next((world for world in WORLDS.values() if world.hub), None)


def hub_address() -> str | None:
    """Where the hub is, if it's on and its mod is answering."""
    hub = hub_world()
    if not hub or not mod_link.current(hub.name):
        return None
    known = watcher.refresh(hub, time.monotonic()).status
    return (hub.hostname or known.hostname or known.address) if known and known.state == "running" else None


def as_hub(world: ModWorld) -> World:
    if not world.hub:
        raise HTTPException(status_code=403, detail="Only the hub may ask that")
    return world


FromHub = Annotated[World, Depends(as_hub)]


@mod_app.post("/mod/hub/worlds")
def hub_worlds(hub: FromHub):
    """What the hub's menu offers: each world we host, and whether a player can be sent there now."""
    offered = []
    for world in WORLDS.values():
        if world.external or world.hub:
            continue  # a self-hosted server's address is never given out
        about = describe(world)
        ready = about["state"] == "running" and about["players"] is not None and bool(about["address"])
        if ready:
            words = f"{about['players']['online']} playing"
        elif about["state"] in ("running", "starting"):
            words = "starting"
        elif about["state"] in ("pausing", "stopping"):
            words = "switching off"
        else:
            words = "off"
        offered.append({"name": world.name, "about": words, "ready": ready, "address": about["address"] if ready else None})
    return {"worlds": offered}


class HubStart(BaseModel):
    world: str = Field(max_length=40)
    player: str = Field(pattern=r"^[A-Za-z0-9_]{1,16}$")
    trusted: bool = False  # an operator of the hub, or on its whitelist


@mod_app.post("/mod/hub/start")
def hub_start(asked: HubStart, hub: FromHub):
    """A player in the hub chose a world that's off. Starting one costs money, so
    only players the hub trusts may: its operators, and those on its whitelist."""
    world = WORLDS.get(asked.world)
    if not world or world.external or world.hub:
        return {"message": f"There's no world called {asked.world}."}
    state = describe(world)["state"]
    if state in ("running", "starting"):
        return {"message": f"{world.name} is starting. You'll be sent there when it's ready."}
    if not asked.trusted:
        return {"message": f"{world.name} is off. Ask someone on the hub's whitelist to start it, or ask in Discord."}
    try:
        sharing.check_start(world)
        submit(world, "start")
    except sharing.NotYours as e:
        return {"message": f"{world.name} can't start: {e}"}
    except HTTPException as e:
        return {"message": f"{world.name} can't start right now: {e.detail}"}
    logger.info(f"{asked.player} asked from the hub for {world.name} to be started")
    return {"message": f"Starting {world.name}. It takes a few minutes, and you'll be sent there when it's ready."}


@mod_app.post("/mod/world/open")
def open_world(copy: sharing.Opening, world: ModWorld):
    return sharing.open_world(world, WORLDS, copy)


class BackupBegin(BaseModel):
    files: dict[str, tuple[str, int]]  # path -> sha256, size
    shared: bool = False  # the finished world, now that it's closed


class Hashes(BaseModel):
    hashes: list[str] = Field(max_length=1000)


class BackupFinish(BaseModel):
    shared: bool = False
    minecraft: str = Field(default="", max_length=64)
    content: list[str] = Field(default=[], max_length=2000)
    whitelist: bool = False


@mod_app.post("/mod/backup/begin")
def backup_begin(body: BackupBegin, world: ModWorld):
    if body.shared:
        sharing.check_holder(world)
    return backups.begin(world, body.files, body.shared)


@mod_app.post("/mod/backup/links")
def backup_links(body: Hashes, world: ModWorld):
    return {"links": backups.upload_links(world, body.hashes)}


@mod_app.post("/mod/backup/finish")
def backup_finish(body: BackupFinish, world: ModWorld):
    if body.shared:
        sharing.check_holder(world)
    name = backups.finish(world)
    if not body.shared:
        return {}
    return {"version": sharing.uploaded(world, name, body.minecraft, body.content, body.whitelist)}


@mod_app.post("/mod/world/files")
def world_files(world: ModWorld):
    """The world a server has just been told to download: a shared one, or a backup being restored."""
    return {"files": backups.world_files(world, backups.granted(world))}


@mod_app.post("/mod/world/links")
def world_links(body: Hashes, world: ModWorld):
    return {"links": backups.download_links(world, backups.granted(world), body.hashes)}


@mod_app.post("/mod/restore/begin")
def restore_begin(world: ModWorld):
    """Asked by the mod each time its server starts, before the world opens."""
    backup = backups.pending_restore(world) if world.external else None
    if not backup:
        return {"restore": False}
    if sharing.held_elsewhere(world, WORLDS):
        logger.info(f"{world.name} will be restored once its world is handed back, at the start after this one")
        return {"restore": False}
    backups.grant(world, backup)
    return {"restore": True}


@mod_app.post("/mod/restore/done")
def restore_done(world: ModWorld):
    backup = backups.pending_restore(world)
    backups.request_restore(world, None)
    version = sharing.restored(world)
    logger.info(f"⏪ {world.name} was restored to {backup}. The world it replaced is kept in its server folder")
    return {} if version is None else {"version": version}


@app.post("/worlds/{name}/release", dependencies=[LoggedIn])
def release_world(name: str):
    """Last resort, if whoever has a shared world can't upload it: go back to the last upload."""
    sharing.release(find_world(name))
    return {"message": "Anyone can open it now, from the last upload"}


@app.get("/worlds/{name}/mod-code", dependencies=[LoggedIn])
def get_mod_code(name: str):
    """To paste into a mod on a server hosted elsewhere. ECS worlds get theirs automatically."""
    world = find_world(name)
    if not os.getenv("PUBLIC_ADDRESS"):
        raise HTTPException(status_code=409, detail="Set PUBLIC_ADDRESS first, such as 1.2.3.4:8443")
    return {"code": mod_server.mod_code(world)}


# --- Used by the current Discord bot: default world, waits for the result ----

def run_default(action: str) -> dict:
    operation = submit(find_world(DEFAULT_WORLD), action)
    operation.done.wait()
    if operation.error:
        raise HTTPException(status_code=500, detail=operation.error)
    return operation.result


@app.post("/tetracubed/start", dependencies=[LoggedIn])
def tetracubed_start():
    return run_default("start")


@app.post("/tetracubed/pause", dependencies=[LoggedIn])
def tetracubed_pause():
    return run_default("pause")


@app.post("/tetracubed/stop", dependencies=[LoggedIn])
def tetracubed_stop():
    return run_default("stop")


@app.get("/tetracubed/resources", dependencies=[LoggedIn])
def show_resources():
    world = find_world(DEFAULT_WORLD)
    return {"stack_name": world.stack_name, "outputs": provision.world_outputs(world)}
