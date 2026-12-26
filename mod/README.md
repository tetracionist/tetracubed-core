# Tetracubed Core mod

A server-side Fabric mod that connects a Minecraft server to the Tetracubed API. Players don't install anything. Built for Minecraft **1.21.10** and every stable release from **26.2** up; [download](https://github.com/tetracionist/tetracubed-core/releases) the jar that ends in your server's version.

| Module | What it does |
|---|---|
| `status` | Reports players, idle time, tick time and memory |
| `announcements` | Sends ready, join, leave, death and advancement messages to Discord |
| `sessions` | Posts a recap when the server stops or has been empty for 5 minutes |
| `safe_stop` | Before a stop: counts down, disconnects players, saves, then tells the API |
| `backups` | Uploads a zip of the world to S3 when the API asks |

## How it works

```
Minecraft events ─> modules ─> ApiLink ──(every 5s: status + events)──> tetracubed-api ─> Discord
                       ^                                                      │
                       └──────────────── commands in the reply ───────────────┘
```

- `ApiLink` is the only class that uses the network. The mod always connects outwards, so no ports are opened.
- Networking has its own thread. If the API is down, the game carries on and events are sent later.
- Each module is one class with a `register(ApiLink)` method, listed in `TetracubedCore.MODULES`.
- Use `link.everySecond(...)` for timers, not tick events: Minecraft stops ticking when it has been empty for a minute.

## Setup

**On ECS:** add the released jar's URL to the world's `mods` in `worlds.json`, and set `PUBLIC_API_URL` on the API. The token is supplied automatically.

**Anywhere else:** add the server to `worlds.json` with `"external": true`, get its token from `GET /worlds/<name>/mod-token`, then either edit `config/tetracubed/config.json` or use Docker Compose:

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
      TETRACUBED_API_URL: https://your-api
      TETRACUBED_TOKEN: ${TETRACUBED_TOKEN}
    volumes: ["./data:/data"]
    stop_grace_period: 2m
    restart: unless-stopped
```

## Backups

Turned on per world with `backup_hours` in the API's `worlds.json`. The mod saves the world, pauses saving while it zips, then uploads using short-lived links, so this server never has AWS keys. An upload is limited to `backup_upload_mbps` so players don't lag, and it needs free disk space for a second copy of the world.

**Included:** the world, whitelist, ops and player bans. **Not included:** mods, `config/` and `server.properties` (they can contain passwords), and Distant Horizons' cache.

**To restore:** stop the server, move the old `world` folder somewhere safe, unzip the backup into the server folder, then start again with the same mods and Minecraft version.

## Settings

Turn modules off in `config/tetracubed/config.json`. Keep the token private.

## Build

Needs Java 25 (plus Java 21 to test 1.21.10), `jq` and Python.

```bash
./build.sh 26.2          # the jar lands in build/libs/
./build.sh 26.2 --test   # also boot a real server with it and check it works
./build.sh --list        # every supported version
```

`OLDEST` and `ALSO` in `build.sh` set which versions are supported.

## Releases

Bump `mod_version` in `gradle.properties` and merge to `main`. GitHub Actions builds and tests a jar for every supported version, then creates the tag and a release with the ones that pass. Merging without a bump doesn't release anything.

It also checks daily for new Minecraft versions and adds a tested jar to the latest release. If the mod doesn't work on a new version, no jar is published and the run fails, which means the code needs updating. That includes versions Fabric API doesn't support yet, which normally sort themselves out within days.
