"""Point-in-time replay in a separate in-memory database."""
import json
import statistics
from collections import deque
from datetime import datetime, time, timedelta, timezone

from .analysis import brief
from .evidence import Item
from .store import Store, iso


def replay(path, config, provider, currency, run_briefs):
    db = Store(memory=True)
    rows = sorted(json.loads(path.read_text()),key=lambda r:datetime.fromisoformat(r["received_at"]))
    sent = deque()
    tp = fp = missed = 0
    delays = []
    reports = []
    moves = []
    day = None

    def close_day(day):
        cutoff = datetime.combine(day,time.max,timezone.utc)
        for period in ([1,7] if day.weekday()==4 else [1]):
            summary = brief(db,currency,"Summarize developments and disagreements.",period,provider,cutoff)
            reports.append({"as_of":iso(cutoff),"days":period,"brief":summary,
                            "observed_moves":list(moves)})

    for row in rows:
        i = Item.model_validate(row["item"])
        stamp = datetime.fromisoformat(row["received_at"])
        if stamp.tzinfo is None or stamp < i.published_at or type(row["important"]) is not bool:
            raise ValueError("Labels require a boolean and timezone-aware receipt after publication.")
        stamp = stamp.astimezone(timezone.utc)
        if day and day!=stamp.date():
            if run_briefs:
                close_day(day)
            moves.clear()
        day = stamp.date()
        i.received_at = stamp
        db.put(i)
        while sent and sent[0]<=stamp-timedelta(hours=1):
            sent.popleft()
        delay = (stamp-i.published_at).total_seconds()
        eligible = db.sql("select story from alerts where item_id=? and sent is null",(i.id,)).fetchone()
        hit = bool(eligible and delay<=config["max_alert_age_minutes"]*60 and len(sent)<config["alerts_per_hour"])
        if hit:
            db.sql("update alerts set sent=? where story=?",(iso(stamp),eligible[0]))
            sent.append(stamp)
            delays.append(delay)
        db.db.commit()
        tp += hit and row["important"]
        fp += hit and not row["important"]
        missed += not hit and row["important"]
        if move := row.get("observed_move"):
            moves.append({"item_id":i.id,"move":move,"alerted":hit})
    if day and run_briefs:
        close_day(day)
    db.db.close()
    return {"true_positive":tp,"false_positive":fp,"missed":missed,
            "precision":tp/(tp+fp) if tp+fp else None,"recall":tp/(tp+missed) if tp+missed else None,
            "median_arrival_seconds":statistics.median(delays) if delays else None,"briefs":reports}
