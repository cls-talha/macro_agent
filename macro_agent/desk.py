import argparse
import json
import os
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from .backtest import replay
from .analysis import brief, select
from .collectors import fetch, sources
from .evidence import Item
from .store import HIGH, INJECTION, Store, iso, now


def sync(db, config):
    failed = False
    for name, collect in sources(config, db):
        count, error = db.ingest(name, collect)
        print(name, error or f"{count} records", flush=True)
        failed |= bool(error)
        if os.getenv("REDIS_URL"):
            from redis import Redis
            try:
                Redis.from_url(os.environ["REDIS_URL"],socket_timeout=3).xadd(
                    "macro:ingest",{"source":name,"count":count,"error":error},maxlen=5000)
            except Exception as exc:
                print("Redis stream unavailable:",type(exc).__name__,flush=True)
    return failed


def alerts(db, cfg):
    start = iso(now()-timedelta(hours=1))
    available = cfg["alerts_per_hour"] - db.sql("select count(*) from alerts where sent>=?",(start,)).fetchone()[0]
    cutoff = iso(now()-timedelta(minutes=cfg["max_alert_age_minutes"]))
    rows = db.sql("""select a.story,i.payload,i.received from alerts a join items i on i.id=a.item_id
                     where a.sent is null and i.published>=? order by i.published desc""",
                  (cutoff,)).fetchall()
    for story,payload,received in rows:
        item = Item.model_validate_json(payload)
        if available <= 0:
            break
        if not item.in_coverage():
            continue
        available -= 1
        delay = int((datetime.fromisoformat(received)-item.published_at).total_seconds())
        label = "" if item.source in cfg["trusted_sources"] else "[Unverified] "
        message = f"{label}{item.title}\n{item.source}\n{item.url or ''}\nArrival delay {delay}s"
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        fetch(f"https://api.telegram.org/bot{token}/sendMessage",
              json.dumps({"chat_id":os.environ["TELEGRAM_CHAT_ID"],"text":message}).encode(),
              {"Content-Type":"application/json"})
        db.sql("update alerts set sent=? where story=?",(iso(now()),story))
        db.db.commit()


def scheduled(db,cfg,provider):
    stamp = now().astimezone(ZoneInfo(cfg["timezone"]))
    if stamp.hour < cfg["brief_hour"]:
        return
    periods = {"daily":1}
    if stamp.weekday()==4:
        periods["weekly"]=7
    for currency in cfg["currencies"]:
        for period,days in periods.items():
            slot = f"{stamp.date()} {currency} {period}"
            if not db.sql("select 1 from briefs where slot=?",(slot,)).fetchone():
                content = brief(db,currency,"Summarize developments, positioning and conflicts.",days,provider)
                db.sql("insert into briefs values(?,?) on conflict(slot) do nothing",(slot,content))
                db.db.commit()


def health(db, cfg):
    active = {name for name,_ in sources(cfg)}
    rows = {row[0]:row[1:] for row in db.sql("select * from health")}
    for source in sorted(active):
        if source not in rows:
            yield f"{source}: never synced"
            continue
        checked,latest,error = rows[source]
        limit = 10 if source.startswith(("cot_","commodity_")) else 1
        stale = (datetime.fromisoformat(checked)<now()-timedelta(days=1) or not latest
                 or datetime.fromisoformat(latest)<now()-timedelta(days=limit))
        status = "ERROR "+error if error else ("STALE" if stale else "OK")
        yield f"{source}: {status} | checked {checked} | latest {latest}"


def main():
    load_dotenv(".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("action",choices=["sync","brief","evidence","worker","health","alerts","replay"])
    parser.add_argument("--currency",default="JPY",type=str.upper)
    parser.add_argument("--provider",default="local")
    parser.add_argument("--days",type=int,default=7)
    parser.add_argument("--question",default="What changed and where do the sources disagree?")
    parser.add_argument("--labels",type=Path)
    parser.add_argument("--with-briefs",action="store_true")
    args = parser.parse_args()
    cfg = tomllib.loads(Path("desk.toml").read_text())
    if args.currency in {"INR", "CNY", "CNH"}:
        parser.error("This economy is outside the agent’s coverage.")
    db = Store()
    if args.action=="sync":
        raise SystemExit(int(sync(db,cfg)))
    if args.action=="health":
        for line in health(db,cfg):
            print(line)
    elif args.action=="evidence":
        for i in select(db,args.currency,args.question,args.days,now()):
            print(json.dumps({"id":i.id,"source":i.source,"title":i.title,"page":i.page,"url":i.url,"facts":i.facts()},ensure_ascii=False))
    elif args.action=="brief":
        print(brief(db,args.currency,args.question,args.days,args.provider))
    elif args.action=="alerts":
        alerts(db,cfg)
    elif args.action=="replay":
        if not args.labels:
            parser.error("replay requires --labels FILE")
        print(json.dumps(replay(args.labels,cfg,args.provider,args.currency,args.with_briefs),indent=2))
    elif args.action=="worker":
        while True:
            sync(db,cfg)
            for line in health(db,cfg):
                if ": OK |" not in line:
                    print(line,flush=True)
            if os.getenv("TELEGRAM_BOT_TOKEN"):
                try:
                    alerts(db,cfg)
                except Exception as exc:
                    print("Telegram delivery failed:", type(exc).__name__,flush=True)
            try:
                scheduled(db,cfg,args.provider)
            except Exception as exc:
                print("Brief generation failed:",type(exc).__name__,flush=True)
            time.sleep(60*cfg["poll_minutes"])


if __name__=="__main__":
    main()
