# Tetracubed Core mod

A server-side Fabric mod that connects a Minecraft server to the Tetracubed API. Players don't install anything. Built for Minecraft 1.21.10.

| Module | What it does |
|---|---|
| `status` | Reports players, idle time, tick time and memory |
| `announcements` | Sends ready, join, leave, death and advancement messages to Discord |
| `sessions` | Posts a recap when the server stops or has been empty for 5 minutes |
| `safe_stop` | Before a stop: counts down, disconnects players, saves, then tells the API |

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
      VERSION: "1.21.10"
      MEMORY: 4G
      MODRINTH_PROJECTS: fabric-api
      MODS: https://github.com/tetracionist/tetracubed-core/releases/download/<tag>/<file>.jar
      TETRACUBED_API_URL: https://your-api
      TETRACUBED_TOKEN: ${TETRACUBED_TOKEN}
    volumes: ["./data:/data"]
    stop_grace_period: 2m
    restart: unless-stopped
```

Turn modules off in `config/tetracubed/config.json`. Keep the token private.

## Build

```bash
./gradlew build    # needs Java 21; the jar lands in build/libs/
```

Pushing a tag such as `mod-v0.1.0` publishes the jar as a GitHub release.
