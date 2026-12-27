"""The one part of the API that faces the internet: /mod/*, for tetracubed-core mods.

It has its own port and certificate. Nobody vouches for the certificate; instead,
the code pasted into the mod holds its fingerprint, and the mod trusts nothing
else. So there's no domain to buy, and nobody can pretend to be this API.
"""
import hashlib
import os
import ssl
import subprocess
import tempfile
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from loguru import logger

from mod_link import mod_token
from worlds import World

# Outside the app folder, which every deploy overwrites. Losing this file means
# sending everyone a new code.
CERTIFICATE = Path.home() / ".config/tetracubed/mod-link.pem"
MAX_BODY = 8_000_000  # a big world's list of files


def certificate() -> Path:
    if not CERTIFICATE.exists():
        CERTIFICATE.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=CERTIFICATE.parent) as folder:  # readable only by us
            new = Path(folder) / "new.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                 "-nodes", "-days", "36500", "-subj", "/CN=tetracubed", "-keyout", new, "-out", f"{folder}/cert"],
                check=True, capture_output=True,
            )
            new.write_text(new.read_text() + Path(folder, "cert").read_text())
            new.chmod(0o600)
            new.replace(CERTIFICATE)
    return CERTIFICATE


def mod_code(world: World) -> str:
    """Everything a mod needs: where the API is, how to recognise it, and the
    world's token. Keep it private."""
    pem = certificate().read_text()
    der = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE"):])
    return f"{os.environ['PUBLIC_ADDRESS']}/{hashlib.sha256(der).hexdigest()}/{mod_token(world)}"


class SmallBodies:
    """Refuse big requests before reading them, as anyone can send one."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] != "GET":
            length = dict(scope["headers"]).get(b"content-length", b"")
            if not length.isdigit() or int(length) > MAX_BODY:
                await send({"type": "http.response.start", "status": 413, "headers": [(b"connection", b"close")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


def start(app: FastAPI) -> uvicorn.Server | None:
    address = os.getenv("PUBLIC_ADDRESS")
    if not address:
        return None
    try:
        server = uvicorn.Server(uvicorn.Config(
            SmallBodies(app), host="0.0.0.0", port=int(address.rpartition(":")[2]), log_level="warning",
            ssl_certfile=certificate(), limit_concurrency=30, lifespan="off",
            # Longer than the 30 seconds a mod keeps an idle connection, so it's always the
            # mod that closes it. Otherwise a request can be sent just as we hang up.
            timeout_keep_alive=65,
        ))
    except Exception as e:  # the rest of the API must still start
        logger.error(f"Mods can't connect. PUBLIC_ADDRESS must look like 1.2.3.4:8443 ({type(e).__name__}: {e})")
        return None
    threading.Thread(target=server.run, daemon=True).start()
    return server
