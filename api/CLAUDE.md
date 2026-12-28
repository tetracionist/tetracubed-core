# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with the API. Run commands from this folder.

## What this is

A FastAPI service that provisions and tears down a Minecraft server on AWS on demand. Starting a world runs the equivalent of `pulumi up` on that world's stack through Pulumi's Automation API; stopping it runs `pulumi destroy`. Several worlds can run at once.

## Commands

Uses `uv` for Python deps (Python 3.13+). No linter, no build step.

```bash
uv sync                                    # install deps
uv run uvicorn main:app --reload           # run the API locally
uv run python -m unittest discover tests   # tests (no AWS or Pulumi login needed)
uv run python provision.py start sandbox   # start/stop a world without the API
uv run python provision.py base            # apply changes to the shared base stack
uv run python provision.py bucket          # adopt the worlds' bucket: keep versions, clear old ones
```

Pulumi state is in **Pulumi Cloud**, in the project `tetracubed`, and settings and secrets come from an ESC environment: `tetracubed/prod` or `tetracubed/dev` if one exists and is complete, otherwise the original `tetracubed-api/dev` (`provision.esc_environment`). Setting names are read with either project's prefix. You must be logged into Pulumi; AWS credentials are supplied by ESC.

## Architecture

| File | Job |
|---|---|
| `main.py` | HTTP endpoints and auth |
| `worlds.json` / `worlds.py` | The list of worlds and their settings |
| `operations.py` | Runs `provision.py` as a background process, one operation per world |
| `provision.py` | Pulumi programs, plus start/pause/stop |
| `watcher.py` | Remembers what's running, pauses empty worlds, and repairs a crashed one's address |
| `players.py` | Who's playing: from the mod if it's connected, otherwise by asking Minecraft |
| `mod_link.py` | Reports from, and commands to, the `tetracubed-core` mod |
| `mod_server.py` | The public, encrypted port that mods connect to |
| `sharing.py` | Hosting someone else's world here: who has it, and which copy is newest |
| `usage.py` | How long each hosted world has been on this month, and an estimate of the cost |
| `updates.py` | Tells mods on other people's servers when a newer version is out |
| `logs.py` | Recent log lines, for the bot to copy to a private Discord channel |
| `mods.py` | What mods each server has, and which of them exist nowhere else |
| `backups.py` | S3 backups for servers hosted elsewhere, synced by the mod |
| `infrastructure/` | Pulumi components and dynamic providers |

**Why a process per operation:** Pulumi calls block for many minutes, and separate processes keep one world's settings from leaking into another. Only one runs at a time, because the server is small; the rest wait their turn. Operation state is in memory, so run a single uvicorn worker. Restarting the API (a deploy does this) kills any start/stop in progress.

**Stacks:** `base` holds the network, cluster and roles and is never destroyed. `worlds-bucket` adopts the bucket worlds are saved to, which was made by hand: it imports it, refuses to delete it, leaves it behind if removed from the code, and manages only its versioning and lifecycle rule. It's applied by hand with `provision.py bucket`, so a failure there can't stop a world starting. `backups` holds the backup bucket (protected, created automatically the first time a backup is due). Each world is `world-<name>`. The project used to be called `tetracubed-api`: `open_stack` and `existing_stack` move a stack over from it the first time it's needed, keeping everything in it, so always reach stacks through those two. ESC settings are read under either project's name (`config.Esc`). `PULUMI_STACK_NAME` (default `dev`) is the old single stack: `/stop` on the default world still cleans it up, and `/start` won't run alongside it.

### Lifecycle

Starting and stopping move world data as well as infrastructure, using Pulumi **dynamic providers** that do real work in `create`/`delete`:

| Order on start | Resource | On start | On stop (reverse order) |
|---|---|---|---|
| 1 | `s3-to-efs-auto` | Load world from S3 | nothing |
| 2 | `efs-to-s3-auto` | nothing | Save world to S3 |
| 3 | `ecs-service-manager` | Scale to 1, get public IP | Scale to 0, wait until fully STOPPED |
| 4 | `ddns-update` | Point No-IP at the IP | nothing |

Rules that protect world data:
- The `depends_on` chain must keep that order. Saving before the server has stopped loses progress.
- `efs-to-s3-auto` depends on the load, so a world that failed to load is never saved over the good copy.
- If a save fails, the destroy stops and EFS is kept. Never make a failed save non-fatal.
- `DataSyncExecutionProvider.update` must keep the recorded values. Pulumi's default `update` erases them, and the next stop then skips the save and deletes the world.
- Wait for tasks to be `STOPPED`; the `services_stable` waiter returns while Minecraft is still saving.
- `STOP_DURATION` must stay below the container's `stopTimeout` (120, Fargate's maximum).
- `aws.ecs.Service` stays at `desired_count=0`; `EcsServiceManager` does the scaling.
- Starting a running world only updates the service manager and DNS (to repair the address after a crash). A full update could replace the container under the players.
- Providers are pickled **by module path** into stack state. Don't move or rename `infrastructure/*/*_provider.py` or their classes while a world is running.

Servers' console output goes to the CloudWatch log group `/ecs/minecraft`, which the container creates itself. After each start, `provision.expire_logs` sets it to delete after 30 days. That's best effort, and needs `logs:PutRetentionPolicy`.

### Pausing

`pause` deletes only `ddns-update`, `ecs-service-manager` and `efs-to-s3-auto`. That stops the server and saves to S3 but keeps EFS, so the next start skips the download. A paused world has no save step, so a later `stop` just deletes the storage.

`watcher.py` runs inside the API and checks each running server every minute:
- Empty for `pause_minutes` (default 15, 0 = off): pause.
- Unreachable for 5 minutes: run `start`, which finds a crashed server's new address. Unreachable for 30: pause. A server with `enable-status=false` looks unreachable, so leave that on.
- Paused for `keep_paused_days` (default 7, 0 = never): stop fully.

### Worlds

Settings resolve as `worlds.json`, then environment variable, then ESC (`config/config.py`). The few in `worlds.CHANGEABLE` can also be changed while running (`PUT /worlds/<name>/settings`, used by the bot's menu), each within a fixed range; those are kept in `~/.config/tetracubed/changes.json` and win over `worlds.json`. Each world's saves are in `/worlds/<name>/` in the bucket. The default world's used to be at the top of the bucket and were moved by hand. Only paths in `SAVED_PATHS` (`infrastructure/data/datasync.py`) survive a stop. A world added from Discord can be given a Minecraft version, a seed (only used when the world is first created) and its own Modrinth mods, which are checked with Modrinth first. Given mods, even none, it gets no startup commands either; given neither, it falls back to ESC, which holds the default world's. `external: true` is a server hosted elsewhere, which can't be started here. `shares: <name>` on a world we host makes it run that server's world while the server is off (see `sharing.py`); it can be set when a world is added from Discord. Such a world is set up like that server, not from ESC (`provision.match_home`): the Minecraft version the world was last handed over under, the mods that server reported (those Modrinth has, at the same versions), and no startup commands. ESC's gameplay settings describe the default world, and must never be applied to someone else's. Worlds can also be added while running (`POST /worlds`, used by the bot, and `DELETE /worlds/<name>`), and live in `~/.config/tetracubed/linked.json`. One hosted elsewhere has no address and is known only through its mod. One on AWS gets a size from `worlds.SIZES`, and can only be removed once it's fully stopped, because removing only forgets it: anything left on AWS would keep running with nothing able to stop it. Its S3 folder is kept, so adding the same name again brings the world back. Worlds from `worlds.json` can be removed the same way, except the default one: their names go in `~/.config/tetracubed/removed.json`, and adding one again restores it exactly as `worlds.json` has it. `address_env` names the variable holding its address. Never return or log that address, including through connection errors: it may be someone's home, and the deploy logs are public.

### The hub

One hosted world can be the hub (`hub: true`, added from Discord): a tiny empty world players join first. Its mod shows a menu of the worlds we host, from `POST /mod/hub/worlds`, and hands a player over with Minecraft's own `transfer`, which every hosted world accepts (`ACCEPTS_TRANSFERS`). Choosing one that's off asks `POST /mod/hub/start`, allowed only for the hub's operators and the players on its whitelist, because a start costs money. Both endpoints answer only the hub's own token. A self-hosted server is never offered: its address isn't ours to give out. While a hub exists, the shared No-IP hostname is the hub's, not the default world's, and every other world's mod is told where the hub is so `tetracubed hub` can send a player back.

### Installing the mod

When `PUBLIC_ADDRESS` is set, starting a world adds the newest `tetracubed-core` release jar that matches its `minecraft_version` (normally set in ESC), plus `fabric-api` if it's missing. With no matching jar, including when the version is unset or `LATEST`, the world starts without the mod.

### The link to mods

With `PUBLIC_ADDRESS` set (such as `1.2.3.4:8443`), `mod_server.py` serves `mod_app`, which has only the `/mod/*` routes, on that port. Everything else stays on `app`: never add a route to `mod_app` that isn't for mods. A mod is set up with one code, `address/certificate fingerprint/token`, from `GET /worlds/<name>/mod-code`; worlds on ECS get theirs as `TETRACUBED_CODE`. The mod trusts only that fingerprint, so the certificate in `~/.config/tetracubed/mod-link.pem` must survive deploys, or everyone needs a new code.

### Sharing a world

A world on ECS with `shares: <external world>` runs that world while it isn't open at home. `sharing.json` in the backups bucket records who holds it and the newest version. Rules that protect the world:
- Whoever holds it has the only up-to-date copy. Nobody else may open it until their upload is stored, and a start on ECS is refused while home holds it.
- Home has priority: when it asks, ECS gets a 5-minute warning, uploads, and pauses.
- ECS only opens it with the same Minecraft version and every mod that adds blocks, items or creatures, because Minecraft deletes what it doesn't recognise.
- If this API is offline, home opens its own copy after 30 seconds rather than refusing to start. If that copy turns out not to be the newest, it's never uploaded and is kept on that server when the newest is downloaded.
- A record that can't be read is an error, never "nobody has it".
- `POST /worlds/<name>/release` is the last resort when the holder can't upload: everyone goes back to the last upload.

### Commands, restores and health

- **Opt-in.** `commands` (the whitelist) and `restore` change someone's server, so the mod leaves them off unless its owner turns them on. The mod reports which modules are on, and the API refuses with an explanation when one isn't. Worlds hosted here get both through `TETRACUBED_ENABLE`. Backups are on by default.
- **Has it linked?** A failed link is otherwise invisible to both sides. The API keeps when each mod first and last connected in `~/.config/tetracubed/seen.json` (`connected` in a world's status), logs a first connection, and logs a refused code at most every 10 minutes, without repeating what was sent. The mod tells its own console once whether it has connected.
- **Updates.** `updates.py` asks GitHub hourly for the newest mod and hashes each jar. Each server is sent an `update` command with the link and SHA-256, unless its owner has turned `updates` off, in which case it's mentioned once in the log. The mod only downloads from this project's releases and checks the hash, and the new jar takes over at its next restart. Worlds hosted here aren't sent this: they fetch the newest mod at every start.
- **Commands.** `mod_link.ask` has the mod run a server command and waits for the answer, which arrives as a `result` event. The mod only runs commands on its own short list (the whitelist), whatever is asked.
- **Restores.** `PUT /worlds/<name>/restore` records a backup to restore in S3. The mod asks at every start, before the world opens, installs it, and keeps the world it replaced. For a shared world, home then holds the newest copy. A restore waits if ECS has the world open.
- **Downloads.** A mod may only download the one backup it has been granted (`backups.grant`): a shared world it was just told to open, or a restore that has begun.
- **Health.** Each report is checked for lag (over 50 ms a tick while someone is playing) and nearly full memory. A warning is logged once it has lasted 3 minutes, and once per episode. A server that stops reporting without a `stopped` event is logged as a possible crash; mods before 0.5.0 don't send that event, so theirs are never called crashes.
- **Cost.** The watcher adds the time each hosted world is running to `~/.config/tetracubed/usage.json`. Prices are constants in `usage.py`. It's an estimate: ESC can change a world's size without this knowing.

### Logs

The mod never writes problems to its server's console. It sends them as `problem` events, which are logged here. `GET /logs?after=<id>` gives the bot recent lines, including servers coming online and going offline (`watcher.announce`). Only messages are kept, never tracebacks. Player-facing news (joins, deaths, ready) still goes to `DISCORD_WEBHOOK_URL`.

### Backups

A server hosted elsewhere is backed up every 24 hours unless `backup_hours` says otherwise (0 turns them off). Worlds on AWS aren't: they're saved to S3 each time they pause or stop. The API asks the mod for a backup when one is due and someone has played. Each file is stored once in S3 under the SHA-256 of its contents, and a backup is a JSON list of the files it holds, so only changed files are uploaded. The API issues a presigned link per file, so other people's servers never hold AWS keys. Rules worth keeping:
- A server's mod reports its mods once per start (`mods.py`, kept in `~/.config/tetracubed/mods.json`). Each jar is looked up on Modrinth by hash, and only one Modrinth doesn't have is asked for in the next backup, as `mods/<file>`. `backups.world_files` leaves those out of everything handed to a mod: a jar from a backup must never be installed on someone's server by the API.
- The newest backup is also laid out under `<world>/latest/` with its real file names (`backups.mirror`), copied inside S3 and only where it changed. It's for people to look at and download. Nothing reads it back, and a failure there never fails a backup.
- An upload is accepted only if the API asked for it, so a leaked mod token can't push out good backups.
- Stored files are never overwritten: a link is only issued for contents S3 doesn't have, and S3 checks the contents against the hash.
- A backup is recorded only after every file it lists is in S3.
- Old backups are removed by count (7 daily, 4 weekly, 5 shared), never by age, and only after a new one is recorded. Files that no remaining backup uses are then deleted, but not ones under a day old, which may belong to an upload in progress.
- AWS keys come from opening the ESC environment, which must expose `AWS_ACCESS_KEY_ID` etc. as `environmentVariables`. Its role needs to manage the bucket (`tetracubed-backups-*`) and its objects.

Restoring is manual: `uv run python backups.py <world> <backup> <folder>` downloads one; the rest of the steps are in the mod's README.

`GET /worlds/<name>` is where the bot gets status and players, so it never contacts a game server itself. It answers from the watcher's memory, because Pulumi is slow.

The `/tetracubed/*` endpoints are for the current Discord bot: default world only, and they wait for the result.

## Deployment

`.github/workflows/api.yml` tests every change, then deploys `main` to the Oracle server, but only when the repository variable `DEPLOY_API` is `true`. It copies this folder to `REMOTE_DIR` (default `/home/tetracubed-fox/tetracubed-api`), writes `.env` from GitHub secrets, and restarts the `tetracubed-api` systemd user service. `setup-user.sh` sets up a new server.

After deploying, the workflow tries the mod port from GitHub and notes whether it could be reached. It never prints the address.

The server folder, service and ESC environment are still called `tetracubed-api`. The Pulumi project is `tetracubed`; if it's ever renamed again, stacks must be moved the way `provision.bring_over` does, or running worlds are lost track of.

## Auth model

Users come from a `USERS_DB` env var containing a JSON object of `{username: {hashed_password, ...}}`. `JWT_SECRET_KEY` signs tokens (HS256, 30-minute expiry). There is no user store, no registration endpoint, no refresh — adding one means changing the source of `USERS_DB`, not adding a database.

Mod tokens are separate: an HMAC of the world name using `JWT_SECRET_KEY`, accepted only by `/mod/*`. Bump `token_version` in `worlds.json` to revoke one.
