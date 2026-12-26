"""Who's playing on a server.

The mod knows everyone by name, so its report comes first. Without it, we ask
Minecraft directly, the way its server list does, which may leave names out.
"""
import re
import time

from mcstatus import JavaServer
from pydantic import BaseModel

import mod_link
from worlds import World

FRESH = 60  # reuse an answer for this long, so the bot and the watcher share one


class Players(BaseModel):
    online: int
    max: int
    names: list[str]
    version: str | None = None
    motd: str | None = None


_answers: dict[str, tuple[float, str, Players | None]] = {}


def ping(address: str) -> Players:
    status = JavaServer.lookup(address, timeout=5).status()
    # Some servers put adverts or blanks in the list of names.
    names = [p.name for p in status.players.sample or [] if re.fullmatch(r"\w{1,16}", p.name, re.ASCII)]
    return Players(
        online=status.players.online, max=status.players.max, names=names,
        version=status.version.name, motd=status.motd.to_plain(),
    )


def reachable(world: World, address: str) -> Players | None:
    """Ask Minecraft now. None if it doesn't answer. The error is dropped because
    it contains the address, which may be someone's home."""
    try:
        answer = ping(address)
    except Exception:
        answer = None
    _answers[world.name] = (time.monotonic(), address, answer)
    return answer


def current(world: World, address: str | None) -> Players | None:
    """The best answer available, or None if the server can't be reached."""
    answer = None
    if address:
        asked, asked_address, answer = _answers.get(world.name, (0, None, None))
        if asked_address != address or time.monotonic() - asked >= FRESH:
            answer = reachable(world, address)
    return with_mod(world, answer)


def with_mod(world: World, answer: Players | None) -> Players | None:
    report = mod_link.current(world.name)
    if not report:
        return answer
    base = answer or Players(online=0, max=report.max_players, names=[])
    return base.model_copy(update={"online": len(report.players), "names": report.players})
