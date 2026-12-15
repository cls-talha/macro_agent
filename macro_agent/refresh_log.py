"""Collection activity shared by the polling worker and Streamlit sessions."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
import time
from urllib.parse import urlsplit

# Labels stay readable in Cloud logs and systemd journals without ANSI support.
COLORS = {"CHECK": 36, "FETCH": 34, "INDEX": 35, "SAVED": 32, "DONE": 32,
          "SKIP": 90, "WAIT": 33, "WARN": 33, "ERROR": 31}
LEVELS = {"WARN": logging.WARNING, "ERROR": logging.ERROR}
_session = ContextVar("collection_log", default=None)
logger = logging.getLogger("macro_agent.collection")


class ConsoleFormatter(logging.Formatter):
    def format(self, record):
        line = super().format(record)
        if "NO_COLOR" not in os.environ and (sys.stderr.isatty() or os.getenv("FORCE_COLOR") == "1"):
            return f"\033[{COLORS.get(record.stage, 0)}m{line}\033[0m"
        return line


if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(ConsoleFormatter("%(asctime)s %(stage)-5s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def source_label(name):
    # Feed URLs can contain account identifiers, signed paths or query credentials.
    if name.startswith(("http://", "https://")):
        return urlsplit(name).hostname or "publisher feed"
    return name


def activity(stage, message):
    message = re.sub(r"[\x00-\x1f\x7f]", " ", message)[:350]
    logger.log(LEVELS.get(stage, logging.INFO), message, extra={"stage": stage})
    sink = _session.get()
    if sink:
        sink({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "stage": stage, "message": message})


@contextmanager
def capture(db, origin, progress=None, on_event=None):
    # A bounded tail for the dashboard. The terminal receives the entire run.
    events = deque(maxlen=500)
    def record(event):
        events.append(event)
        if progress:
            progress(event["message"])
        if on_event:
            on_event(event)
    last_write = None
    def checkpoint(force=False):
        # Called only between source transactions. Streamlit can read worker progress
        # from the shared database while a long-running publisher check is underway.
        nonlocal last_write
        clock = time.monotonic()
        if not events or (not force and last_write is not None and clock - last_write < 3):
            return
        last_write = clock
        try:
            db.sql("""insert into refresh_activity(origin, updated, events) values (?,?,?)
                      on conflict(origin) do update set updated=excluded.updated, events=excluded.events""",
                   (origin, events[-1]["time"], json.dumps(list(events))))
            db.db.commit()
        except Exception as exc:
            db.db.rollback()
            logger.warning("Could not save activity log (%s)", type(exc).__name__, extra={"stage": "WARN"})

    token = _session.set(record)
    try:
        yield checkpoint
    except BaseException as exc:
        db.db.rollback()
        activity("ERROR", f"Refresh stopped ({type(exc).__name__})")
        raise
    finally:
        _session.reset(token)
        checkpoint(force=True)
