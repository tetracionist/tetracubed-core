# Tetracubed Core

Runs Tetracubed's Minecraft worlds on demand. It has two halves:

- [`mod/`](mod/) – the mod inside each Minecraft server. It reports who's playing and backs up the world.
- [`api/`](api/) – the API that starts, pauses and stops worlds on AWS.

The Discord bot is in [tetracubed-fox](https://github.com/tetracionist/tetracubed-fox), and only talks to the API.

`tetracubed-core/` is the original infrastructure, replaced by `api/`.
