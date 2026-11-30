import logging

from gateway.database.connection import SessionLocal
from gateway.database.models import RequestLog

log = logging.getLogger("gateway.requests")


def log_request(**fields) -> None:
    """Writes one usage record. Runs as a background task, after the response is already sent."""
    try:
        with SessionLocal() as db:
            db.add(RequestLog(**fields))
            db.commit()
    except Exception:
        # Losing a log row must never break a request
        log.exception("Could not write request log")
