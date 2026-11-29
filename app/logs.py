from datetime import UTC, datetime
import json
import logging


logger = logging.getLogger("easydrop")


def configure_logs() -> None:
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def event(kind: str, **fields) -> None:
    logger.info(json.dumps({
        "time": datetime.now(UTC).isoformat(), "event": kind, **fields,
    }, default=str, ensure_ascii=False))
