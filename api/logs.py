"""Recent log lines, kept in memory for the Discord bot to copy to a private channel."""
import time
from collections import deque

from loguru import logger

_lines: deque[dict] = deque(maxlen=500)


def _keep(message) -> None:
    record = message.record
    # Times make good ids: they keep going up when the API restarts.
    line_id = max(int(time.time() * 1e6), _lines[-1]["id"] + 1 if _lines else 0)
    # Only the message, never the traceback, which can hold more than we'd want to share.
    _lines.append({"id": line_id, "level": record["level"].name, "text": record["message"][:1000]})


def start() -> None:
    logger.add(_keep, level="INFO")


def since(line_id: int) -> list[dict]:
    return [line for line in list(_lines) if line["id"] > line_id]
