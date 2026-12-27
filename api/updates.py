"""Keeping mods on other people's servers up to date.

A mod reports its version. If a newer one has been released for its Minecraft
version, the server is told to download it. One whose owner has turned updates
off is only mentioned in the log. The new jar takes over when that server next restarts.

The mod only downloads from this project's GitHub releases, and checks the file
against the SHA-256 sent here, so a damaged or swapped download is refused.
"""
import hashlib
import threading
import time

import requests
from loguru import logger

RELEASE = "https://api.github.com/repos/tetracionist/tetracubed-core/releases/latest"
REFRESH = 60 * 60       # how often to ask GitHub what's newest
OFFER_AGAIN = 60 * 60   # if a server was told and still hasn't got it

_lock = threading.Lock()
_newest: dict[str, dict] = {}       # Minecraft version -> {"version", "file", "url", "sha256"}
_fetched: float | None = None
_fetching = False
_said: dict[str, tuple[str, float]] = {}  # world -> (the version it was told about, when)
_downloaded: dict[str, str] = {}    # world -> a version it has, waiting for its restart


def number(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split(".") if part.isdigit())


def _fetch() -> None:
    global _fetched, _fetching
    try:
        release = requests.get(RELEASE, timeout=15)
        release.raise_for_status()
        release = release.json()
        version = release["tag_name"].removeprefix("mod-v")
        found = {}
        for asset in release["assets"]:
            name = asset["name"]
            if not name.endswith(".jar") or "+" not in name:
                continue
            minecraft = name.rsplit("+", 1)[1].removesuffix(".jar")
            known = _newest.get(minecraft)
            if known and known["file"] == name:
                found[minecraft] = known  # already hashed
                continue
            jar = requests.get(asset["browser_download_url"], timeout=60)
            jar.raise_for_status()
            found[minecraft] = {
                "version": version, "file": name, "url": asset["browser_download_url"],
                "sha256": hashlib.sha256(jar.content).hexdigest(),
            }
        with _lock:
            _newest.clear()
            _newest.update(found)
    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning(f"Couldn't check for a newer mod ({type(e).__name__})")
    finally:
        _fetched = time.monotonic()
        _fetching = False


def newest(minecraft: str) -> dict | None:
    """The newest released mod for that Minecraft version, from memory. GitHub is
    asked in the background, as this is called for every report."""
    global _fetching
    with _lock:
        if not _fetching and (_fetched is None or time.monotonic() - _fetched > REFRESH):
            _fetching = True
            threading.Thread(target=_fetch, daemon=True).start()
        return _newest.get(minecraft)


def check(world: str, mod_version: str, opted_in: bool) -> dict | None:
    """Called with each report. Returns a command for the mod if it should download now."""
    running, _, minecraft = mod_version.partition("+")
    offer = newest(minecraft)
    if not offer or number(offer["version"]) <= number(running):
        _said.pop(world, None)
        _downloaded.pop(world, None)
        return None
    if _downloaded.get(world) == offer["version"]:
        return None  # it has it, and is waiting for a restart
    told, when = _said.get(world, ("", 0))
    now = time.monotonic()
    if told == offer["version"] and (not opted_in or now - when < OFFER_AGAIN):
        return None
    _said[world] = (offer["version"], now)
    if not opted_in:
        logger.info(f"{world} is on mod {running}, and {offer['version']} is out. Its owner can swap the jar, "
                    "or turn \"updates\" back on in the mod's settings")
        return None
    return {"type": "update", **offer}


def downloaded(world: str, version: str) -> None:
    _downloaded[world] = version
    logger.info(f"⬇️ {world} has downloaded mod {version}. It takes over when that server next restarts")


def available(mod_version: str) -> str | None:
    """A newer version than this one, if there is one. For showing in Discord."""
    running, _, minecraft = mod_version.partition("+")
    offer = newest(minecraft)
    return offer["version"] if offer and number(offer["version"]) > number(running) else None
