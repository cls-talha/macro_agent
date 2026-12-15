import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .evidence import Item


def now():
    return datetime.now(timezone.utc)


def iso(stamp):
    return stamp.astimezone(timezone.utc).isoformat()


HIGH = re.compile(r"\b(rate (?:cut|hike|decision)|(?:raises?|cuts?|hikes?|raised|lowered) (?:interest )?rates|emergency|intervention)\b", re.I)
INJECTION = re.compile(r"ignore (?:all |the |your )?(?:previous|prior|system) instructions|<\|im_start\|>", re.I)


class Store:
    def __init__(self, memory=False):
        url = None if memory else os.getenv("DATABASE_URL")
        self.pg = bool(url)
        if url:
            import psycopg
            self.db = psycopg.connect(url)
        else:
            path = Path(os.getenv("MACRO_DB", "data/desk.sqlite"))
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(":memory:" if memory else path, timeout=30)
        for ddl in [
            "items(id text primary key, kind text, published text, received text, payload text)",
            "exa_lookup(currency text primary key, checked text not null, items text)",
            "refresh_activity(origin text primary key, updated text not null, events text not null)",
            "research_index(name text primary key, digest text not null)",
            "health(source text primary key, checked text, latest text, error text)",
            "scores(id text primary key, level text, reason text, method text)",
            "alerts(story text primary key, item_id text, sent text)",
            "release_text(id text primary key, fetched text, body text)",
            "reviewed_news(id text primary key)",
            "briefs(slot text primary key, content text)",
            "vectors(id text primary key, fingerprint text, embedding text)",
        ]:
            self.sql("create table if not exists " + ddl)
        if self.pg:
            self.sql("create table if not exists research_pdfs(name text primary key, metadata text not null, content bytea not null)")
        if self.pg and os.getenv("EMBED_MODEL"):
            self.sql("create extension if not exists vector")
            self.sql("alter table vectors add column if not exists native_embedding vector")
        self.db.commit()

    def sql(self, stmt, args=()):
        return self.db.execute(stmt.replace("?", "%s") if self.pg else stmt, args)

    def put(self, item):
        stamp = iso(item.received_at or now())
        item.received_at = datetime.fromisoformat(stamp)
        self.sql("""insert into items values(?,?,?,?,?) on conflict(id) do update set
                    kind=excluded.kind,payload=excluded.payload, published=excluded.published""",
                 (item.id,item.kind,iso(item.published_at),stamp,item.model_dump_json()))
        if item.kind != "news":
            return
        from .impact import classify
        level,reason,method = classify(item)
        self.sql("""insert into scores values(?,?,?,?) on conflict(id) do update set
                    level=excluded.level,reason=excluded.reason,method=excluded.method""",
                 (item.id,level,reason,method))
        if level == "high":
            story = " ".join(re.findall(r"\w+", item.title.casefold()))
            if model := os.getenv("EMBED_MODEL"):
                from .analysis import vector
                from datetime import timedelta
                start = iso(item.published_at-timedelta(days=1))
                candidates = self.sql("""select i.payload from alerts a join items i on i.id=a.item_id
                                         where i.published between ? and ? and i.id<>?""",
                                      (start,iso(item.published_at),item.id)).fetchall()
                v = vector(self,item,item.title,model)
                for payload, in candidates:
                    other = Item.model_validate_json(payload)
                    if not set(item.currencies).intersection(other.currencies):
                        continue
                    w = vector(self,other,other.title,model)
                    if sum(a*b for a,b in zip(v,w))/(math.hypot(*v)*math.hypot(*w) or 1) >= 0.94:
                        return
            self.sql("insert into alerts values(?,?,null) on conflict(story) do nothing",(story,item.id))

    def records(self, end=None, upcoming_days=0):
        end = end or now()
        upcoming = iso(end+timedelta(days=upcoming_days))
        end = iso(end)
        for payload, received in self.sql("select payload,received from items where (published<=? or (kind='calendar' and published<=?)) and received<=? order by published desc,id", (end,upcoming,end)):
            item = Item.model_validate_json(payload)
            item.received_at = datetime.fromisoformat(received)
            if item.in_coverage():
                item.currencies = item.covered_currencies()
                yield item

    def ingest(self, name, collect):
        latest = None
        count = 0
        err = ""
        try:
            for item in collect():
                if not item.in_coverage():
                    continue
                item.currencies = item.covered_currencies()
                self.put(item)
                stamp = iso(item.published_at)
                latest = max(latest or stamp,stamp)
                count += 1
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            count = 0
            latest = None
            err = f"{type(exc).__name__}: {exc}"
        self.sql("""insert into health values(?,?,?,?) on conflict(source) do update set
                    checked=excluded.checked,latest=coalesce(excluded.latest,health.latest),error=excluded.error""",
                 (name,iso(now()),latest,err))
        self.db.commit()
        return count, err
