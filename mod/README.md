# Tetracubed Core mod

A server-side Fabric mod that connects a Minecraft server to the Tetracubed API. Players don't install anything. Built for every stable Minecraft release from **26.2** up; [download](https://github.com/tetracionist/tetracubed-core/releases) the jar that ends in your server's version.

| Module | What it does |
|---|---|
| `status` | Reports players, idle time, tick time and memory |
| `announcements` | Sends ready, join, leave, death and advancement messages to Discord |
| `sessions` | Posts a recap when the server stops or has been empty for 5 minutes |
| `safe_stop` | Before a stop: counts down, disconnects players, saves, then tells the API |
| `backups` | Uploads the world's changed files to S3 when the API asks |
| `sharing` | Lets the world be hosted on ECS while this server is off. Off unless you turn it on |
| `commands` | Lets the API change this server's whitelist, and nothing else. Off unless you turn it on |
| `ops` | Lets the API make a player an operator, or stop them being one. Off unless you turn it on |
| `restore` | Lets a backup be restored from Discord. Off unless you turn it on |
| `updates` | Downloads newer versions of this mod. On unless you turn it off |

## How it works

```
Minecraft events ─> modules ─> ApiLink ──(every 5s: status + events)──> tetracubed-api ─> Discord
                       ^                                                      │
                       └──────────────── commands in the reply ───────────────┘
```

- `ApiLink` is the only class that uses the network. The mod always connects outwards, so no ports are opened.
- The connection is encrypted, and `OnlyTrust` accepts only the API's own certificate, recognised by the fingerprint in the code.
- Networking has its own thread. If the API is down, the game carries on and events are sent later.
- Each module is one class with a `register(ApiLink)` method, listed in `TetracubedCore.MODULES`.
- Use `link.everySecond(...)` for timers, not tick events: Minecraft stops ticking when it has been empty for a minute.

## Setup

**On ECS:** nothing to do. Once `PUBLIC_ADDRESS` is set on the API, each world gets the mod and its code when it starts.

**Anywhere else:** link the server and get its code, either with `/link-server` in Discord or by adding it to the API's `worlds.json` with `"external": true` and calling `GET /worlds/<name>/mod-code`. Put the mod and Fabric API in the server's `mods` folder and start it. Then type `tetracubed link <code>` in the server console, or have an operator type `/tetracubed link <code>` in game. It replies whether it connected, and there's no restart. `tetracubed status` checks it again later, and the same command swaps in a new code. You can also put the code in `config/tetracubed/config.json` as `"code"` before starting, or use Docker Compose:

```yaml
services:
  minecraft:
    image: itzg/minecraft-server
    ports: ["25565:25565"]
    environment:
      EULA: "TRUE"
      TYPE: FABRIC
      VERSION: "26.2"
      MEMORY: 4G
      MODRINTH_PROJECTS: fabric-api
      MODS: https://github.com/tetracionist/tetracubed-core/releases/download/<tag>/<file>.jar
      TETRACUBED_CODE: ${TETRACUBED_CODE}
    volumes: ["./data:/data"]
    stop_grace_period: 2m
    restart: unless-stopped
```

## Moving between worlds

The API can run one small world as a hub. Everyone who joins it is shown a menu of the worlds the API hosts; choosing one hands them over, starting it first if it's off. Only the hub's operators and the players on its whitelist can start a world, because a start costs money. On any other world the API hosts, `/tetracubed hub` sends a player back.

It uses Minecraft's own `transfer`, so players need nothing installed. A server only receives players this way with `accepts-transfers=true` in `server.properties`, which the API sets on the worlds it hosts. Servers hosted elsewhere are never in the menu.

## Sharing a world

For a world that's sometimes hosted on ECS. Turn it on by adding `"sharing": true` to `modules` in `config/tetracubed/config.json`.

- **When this server starts**, the mod checks with the API before Minecraft opens the world. If ECS has it, players there get a 5-minute warning, ECS uploads what changed, and this server downloads it. The start waits for that.
- **When this server stops**, it uploads what changed after the final save, so wait for the window to close by itself.
- **On ECS**, the world only opens with the same Minecraft version and the same content mods. The whitelist and bans are copied over; ops are not.
- **If the API can't be reached**, the world opens after 30 seconds anyway, and nothing is uploaded until it's back.
- A world that might hold changes nobody else has is never deleted. It's moved to `world-before-<time>` in the server folder.

## Restoring from Discord

Off unless you add `"restore": true` to `modules` in `config/tetracubed/config.json`. Once it's on, a backup can be chosen from the bot's dashboard. The mod puts it in place the next time this server starts, before Minecraft opens the world. The world it replaces is moved to `world-before-<time>` in the server folder, not deleted. The whitelist, ops and bans are left as they are.

## Console

The mod stays quiet. Problems go to the API's log, not this server's console, and an unreachable API never stops the server or fills the log. It says once that it has connected, once if the API then goes out of reach for a minute, and once when it's back. Or once that it hasn't managed to after a minute. Beyond that, the only lines it prints are a config file it can't read, a missing code, one line while it waits for the newest world, and one when it restores a backup.

## Backups

Turned on per world with `backup_hours` in the API's `worlds.json`. The mod saves the world and works out which files have changed since the last backup. It uploads only those, using short-lived links, so this server never has AWS keys. Uploads are limited to `backup_upload_mbps` so players don't lag. The first backup sends everything; after that it needs free disk space only for the files that changed.

**Mods.** When the server starts, the mod tells the API which mods are in the `mods` folder: each one's name, version, file name and a fingerprint of the jar. The API looks them up on Modrinth. A jar that Modrinth doesn't have, such as one you wrote yourself, may exist nowhere else, so backups include a copy of it. Other jars aren't uploaded, and nothing from `config` is. A mod is never installed from a backup: the copy is only there for a person to fetch.

**Included:** the world, whitelist, ops and player bans. **Not included:** mods, `config/` and `server.properties` (they can contain passwords), and Distant Horizons' cache.

**To restore:** on a computer that's logged in to Pulumi, run `uv run python backups.py <world> <backup> <folder>` in `api/` (`GET /worlds/<world>/backups` lists them). Then stop the server, move the old `world` folder somewhere safe, copy the folder's contents into the server folder (a `mods` folder in it holds any mods that were backed up), and start again with the same mods and Minecraft version.

## Updates

When a newer version is released for your Minecraft version, the mod downloads it into `mods` next to the running one, and says so once in the console. Nothing changes until the server next restarts: Fabric then loads the newer jar, and that one deletes the older copy.

It only downloads from this project's GitHub releases, and only keeps a file that matches the fingerprint the API sent, so a damaged or swapped download is thrown away. That doesn't protect against a bad release being published in the first place. To update by hand instead, set `"updates": false` in `modules`.

## What other people can do to this server

`sharing`, `commands`, `ops` and `restore` let someone with access to the API change this server or its world, so they stay off until you turn them on in `modules`. Everything else only reports or uploads, apart from `updates`, which replaces this mod with a newer version of itself. Worlds the API hosts itself have `commands`, `ops` and `restore` turned on for them.

## Settings

Turn modules off in `config/tetracubed/config.json`. Changes to modules take effect at the next start, and `sharing` only starts on a server that was already linked when it started. Keep the code private: it contains this world's token.

## Build

Needs Java 25, `jq` and Python.

```bash
./build.sh 26.2          # the jar lands in build/libs/
./build.sh 26.2 --test   # also boot a real server with it and check it works
./build.sh --list        # every supported version
```

`OLDEST` in `build.sh` sets the oldest supported version.

## Releases

Bump `mod_version` in `gradle.properties` and merge to `main`. GitHub Actions builds and tests a jar for every supported version, then creates the tag and a release with the ones that pass. Merging without a bump doesn't release anything.

It also checks daily for new Minecraft versions and adds a tested jar to the latest release. If the mod doesn't work on a new version, no jar is published and the run fails, which means the code needs updating. That includes versions Fabric API doesn't support yet, which normally sort themselves out within days.
